"""開発用Botの webhook を、手元のトンネルに繋ぎ直す。

  # これ1つで全部やる（トンネルを作り直し → URL → webhook → app 起動）
  python3 project/v2_app/scripts/dev_webhook.py

  # トンネルは触らず、いまの URL に貼り直すだけ
  python3 project/v2_app/scripts/dev_webhook.py --keep-tunnel

  # いま貼ってある先を見るだけ
  python3 project/v2_app/scripts/dev_webhook.py --info

  # 開発Botの webhook を外す（getUpdates で試したい時など）
  python3 project/v2_app/scripts/dev_webhook.py --delete

⚠️ **`python3` で呼ぶ。** macOS には `python` が無い（`command not found`）。

**手元で動かす。** コンテナの中からは docker のログを読めないため。
標準ライブラリだけで動く（pip install は不要）。

既定の動作:
  ① tunnel を**作り直す**（クイックトンネルは放置すると失効する。
     ログに `Unauthorized: Tunnel not found` が出続け、コンテナは
     `running` のままなので `docker compose ps` では気づけない）
  ② cloudflared のログから公開URLを取る
  ③ 🔴 **そのホスト名が DNS に載るまで待つ**（下記）
  ④ env/v2.dev.env のトークンで setWebhook を叩く
  ⑤ app を起動して getWebhookInfo で確認する

🔴 **③を飛ばすと詰まる**（2026-12-03 に実際に起きた）。
   クイックトンネルは作成直後、まだ公開DNSに載っていない。
   そこへ setWebhook を叩くと Telegram 側の DNS が
   「存在しない」をキャッシュし（ネガティブキャッシュ）、
   **以後そのホスト名では何度やっても失敗する。**
   待つより新しいホスト名を取り直す方が速い、という詰み方になる。
   だから**載ったことを確認してから1回だけ叩く。**

⚠️ **本番のBotを触らないための防御が2つ入っている。**
   1. 読む env ファイルは **env/v2.dev.env だけ**（本番は読まない）
   2. トークンが env/v2.prod.env のものと一致したら**中断する**
      （dev の env に本番のトークンが残っていると本番が止まる）
"""

from __future__ import annotations

import argparse
import json
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Dict, Optional

REPO_ROOT = Path(__file__).resolve().parents[3]
DEV_ENV = REPO_ROOT / "env" / "v2.dev.env"
PROD_ENV = REPO_ROOT / "env" / "v2.prod.env"
COMPOSE = REPO_ROOT / "docker" / "v2.local.yml"

WEBHOOK_PATH = "/telegram/v2/webhook"
TUNNEL_SERVICE = "tunnel"
URL_PATTERN = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")

# URL がログに出るまで / DNS に載るまでの待ち方。
# ⚠️ 長く待つより作り直した方が速いので、上限は短くしてある
URL_TRIES, URL_WAIT = 20, 3.0
DNS_TRIES, DNS_WAIT = 25, 3.0


def read_env(path: Path) -> Dict[str, str]:
    """env ファイルを読む。python-dotenv を使わない（依存を増やさない）。"""
    out: Dict[str, str] = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        out[key.strip()] = value.strip()
    return out


def compose(*args: str, timeout: int = 180) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["docker", "compose", "-f", str(COMPOSE), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def recreate_tunnel() -> bool:
    """tunnel を作り直して、新しいホスト名を取れる状態にする。

    ⚠️ **app は作り直さない。** 作り直すと `--reload` の監視が入れ替わる
    だけで得が無く、起動を待つ時間が増える。
    """
    print("tunnel を作り直しています…")
    res = compose("up", "-d", "--force-recreate", TUNNEL_SERVICE)
    if res.returncode != 0:
        print("失敗:", (res.stderr or res.stdout).strip()[:300])
        return False
    return True


def tunnel_url() -> Optional[str]:
    """cloudflared のログから公開URLを取る。

    クイックトンネルはURLをログに出すだけで、APIが無い。
    """
    for _ in range(URL_TRIES):
        res = compose("logs", TUNNEL_SERVICE, timeout=30)
        found = URL_PATTERN.findall(res.stdout + res.stderr)
        if found:
            # 再起動していると複数出る。**最後のものが今のURL**
            return found[-1]
        time.sleep(URL_WAIT)
    return None


def resolves_publicly(host: str) -> bool:
    """公開リゾルバに直接聞く。引けたら True。

    🔴 **`socket.getaddrinfo` を使ってはいけない**（2026-12-17 に判明）。
    あれは**この端末のリゾルバ**に聞く。手元の Mac では
    `*.trycloudflare.com` が**どのサブドメインでも NXDOMAIN** になり、
    公開 DNS には載っているのに永遠に「載っていない」と判定された。
      ・`zzz-test-abc.trycloudflare.com` すら引けない（ワイルドカードなのに）
      ・一方 `nslookup <host> 1.1.1.1` は 104.16.230.132 を返した
    そのせいで**トンネルを作り直し続ける**という詰み方をした。

    ⚠️ **問われているのは Telegram 側が引けるかどうか**であって、
    こちらが引けるかではない。だから**公開リゾルバに聞く。**
    DNS over HTTPS なので増える依存は無い（標準ライブラリだけ）。
    """
    url = (
        "https://cloudflare-dns.com/dns-query"
        f"?name={urllib.parse.quote(host)}&type=A"
    )
    req = urllib.request.Request(url, headers={"Accept": "application/dns-json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as res:
            body = json.loads(res.read().decode())
    except Exception:
        return False
    # Status 0 = NOERROR。Answer に A レコードが入っていれば載っている
    return body.get("Status") == 0 and bool(body.get("Answer"))


def wait_for_dns(host: str) -> bool:
    """🔴 ホスト名が公開 DNS に載るまで待つ。**setWebhook の前に必ず通す。**

    載る前に Telegram へ渡すと、向こうの DNS が「存在しない」を
    キャッシュして、**そのホスト名では以後ずっと失敗する。**
    """
    print(f"DNS に載るのを待っています（{host}）…")
    for i in range(DNS_TRIES):
        if resolves_publicly(host):
            print(f"  載りました（約 {int(i * DNS_WAIT)} 秒）")
            return True
        time.sleep(DNS_WAIT)
    print("  🔴 載りませんでした。もう一度実行して新しいホスト名を取ってください。")
    return False


def call(token: str, method: str, **params) -> dict:
    url = f"https://api.telegram.org/bot{token}/{method}"
    data = urllib.parse.urlencode(params).encode() if params else None
    req = urllib.request.Request(url, data=data)
    try:
        with urllib.request.urlopen(req, timeout=20) as res:
            return json.loads(res.read().decode())
    except urllib.error.HTTPError as e:
        return json.loads(e.read().decode())


def show_info(token: str) -> int:
    info = call(token, "getWebhookInfo").get("result", {})
    print("現在の webhook:")
    print(f"  URL            : {info.get('url') or '（未設定）'}")
    print(f"  保留中のupdate : {info.get('pending_update_count')}")
    if info.get("last_error_message"):
        print(f"  ⚠️ 直近のエラー : {info['last_error_message']}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--info", action="store_true", help="貼ってある先を見るだけ")
    parser.add_argument("--delete", action="store_true", help="webhook を外す")
    parser.add_argument(
        "--keep-tunnel",
        action="store_true",
        help="tunnel を作り直さず、いまの URL に貼り直すだけ",
    )
    args = parser.parse_args()

    dev = read_env(DEV_ENV)
    token = dev.get("V2_TELEGRAM_BOT_TOKEN", "")
    secret = dev.get("V2_TELEGRAM_SECRET_TOKEN", "")

    if not token:
        print(f"V2_TELEGRAM_BOT_TOKEN が {DEV_ENV} にありません")
        return 1

    # ⚠️ 本番のBotを触らない。dev に本番のトークンが残っていたら止める
    prod_token = read_env(PROD_ENV).get("V2_TELEGRAM_BOT_TOKEN", "")
    if prod_token and token == prod_token:
        print("⚠️ 中断しました。")
        print(f"   {DEV_ENV.name} のトークンが **本番と同じ** です。")
        print("   このまま実行すると本番Botの webhook が手元に向き、")
        print("   先生からのメッセージが届かなくなります。")
        print()
        print("   BotFather で開発用Botを作り、トークンを差し替えてください。")
        return 1

    me = call(token, "getMe").get("result", {})
    if not me:
        print("トークンが無効です（getMe が返りませんでした）")
        return 1
    print(f"Bot: @{me.get('username')}（{me.get('first_name')}）")

    if args.info:
        return show_info(token)

    if args.delete:
        res = call(token, "deleteWebhook", drop_pending_updates="false")
        print("削除:", "成功" if res.get("ok") else res)
        return 0 if res.get("ok") else 1

    # --- ① tunnel を作り直す ---
    if not args.keep_tunnel and not recreate_tunnel():
        return 1

    # --- ② URL を取る ---
    url = tunnel_url()
    if not url:
        print("トンネルのURLが見つかりません。tunnel のログを見てください:")
        print(f"  docker compose -f {COMPOSE} logs --tail 20 {TUNNEL_SERVICE}")
        return 1

    host = urllib.parse.urlparse(url).hostname or ""

    # --- ③ 🔴 DNS に載るまで待つ（ここを飛ばすと詰む）---
    if not wait_for_dns(host):
        return 1

    # --- ④ 載った直後に叩く ---
    target = url + WEBHOOK_PATH
    print(f"貼り先: {target}")

    params = {
        "url": target,
        "allowed_updates": json.dumps(["message", "callback_query"]),
        # ⚠️ 開発では捨ててよい。本番のスクリプトと違う判断
        "drop_pending_updates": "true",
    }
    if secret:
        params["secret_token"] = secret

    res = call(token, "setWebhook", **params)
    if not res.get("ok"):
        print("失敗:", res.get("description"))
        if "resolve host" in (res.get("description") or ""):
            print()
            print("🔴 Telegram 側の DNS がまだ追いついていません。")
            print("   **同じホスト名で粘らず、もう一度このスクリプトを実行**して")
            print("   新しいホスト名を取ってください（その方が速い）。")
        return 1

    print("登録しました")

    # --- ⑤ app を起動して確認 ---
    print("app を起動しています…")
    up = compose("up", "-d", "app")
    if up.returncode != 0:
        print("⚠️ app の起動に失敗:", (up.stderr or up.stdout).strip()[:300])
    print()
    return show_info(token)


if __name__ == "__main__":
    sys.exit(main())
