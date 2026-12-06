"""Quick Memo の入口。**会話ループを base.py と共有しない。**

授業中に写真・音声・動画・文字を放り込む箱。溜めている間 Bot は何も返さない。
→ .claude/topics/v3/quick-notes.md

**base から借りるもの**（会話ループ以外は借りる。自前で書き直すと
10月に潰したバグを再発させる）:
  start_transcribe    文字起こしを裏に回す
  _append_if_present  schema にあるキーに「足す」
  _is_audio           ファイル添付の音声も音声として扱う
  _save               連打ロック・Saved・裏保存・2通目・Start 復帰
                      （中で wait_transcribing が走る）

⚠️ base の private（`_` 付き）を呼んでいる。本来よくないが、
   **base.py を無変更に保つ**ことを優先した（既存4モードへの波及をゼロにする）。
"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Dict, Optional
from zoneinfo import ZoneInfo
import dataclasses
import logging

from v2_app.apps import base
from v2_app.apps.memo.schema import DB_ID, FIELDS
from v2_app.core import media, session, telegram
from v2_app.router.dispatcher import Incoming

log = logging.getLogger("impactdb.v2")

# 🔴 registry._SPECS と menu.MODES のキーと一致させる。
# ずれると Redis の別のキーに書き、base._save が別のセッションを消す
ROUTE = "memo"

# 確認カードの callback_data
SAVE = "memo:save"
CONTINUE = "memo:continue"

TEXTS: Dict[str, Dict[str, str]] = {
    "confirm": {
        "en": "Save and finish, or keep adding?",
        # 仮訳（開発側）。§11 の対照表が届いたら差し替える
        "km": "រក្សាទុកនិងបញ្ចប់ ឬបន្ថែមទៀត?",
    },
    "btn_save": {"en": "Save", "km": "រក្សាទុក"},
    "btn_continue": {"en": "Continue", "km": "បន្តទៀត"},
    "continued": {
        "en": "Keep adding. Press Finish when you are done.",
        # 仮訳（開発側）。§11 の対照表が届いたら差し替える
        "km": "បន្ថែមបានទៀត។ ចុច Finish ពេលរួចរាល់។",
    },
}


def t(key: str) -> str:
    """画面に出す文。英語とクメール語を改行で並べる（他モードと同じ形）。"""
    pair = TEXTS.get(key, {})
    en, km = pair.get("en", ""), pair.get("km", "")
    return f"{en}\n{km}" if km else en


def _btn(key: str) -> str:
    """ボタンの文字。英語 / クメール語 を1行に並べる（他モードと同じ形）。"""
    pair = TEXTS.get(key, {})
    en, km = pair.get("en", ""), pair.get("km", "")
    return f"{en} / {km}" if km else en


def _media_key(inc: Incoming) -> Optional[str]:
    """このメディアを入れる項目のキー。

    🔴 **音声を先に判定する**（base._media_key_for との違い）。
    あちらは `inc.kind` で先に引くので、`Files` を持つモードでは
    **mp3 をファイル添付すると `Files` に入り、文字起こしもされない。**
    → base 側は今回直さない（既存モードの挙動が変わるため）。V3 に記録済み

    🔴 **`document` は mime で振り直す**（2026-12-07 実機で発覚）。
    Telegram の「ファイルとして送信」で送られた写真は `kind=photo` ではなく
    **`kind=document` で届く。** `kind` だけで振ると中身が画像でも `Files` に
    落ち、**`Image` が空になってマイページのカードのカバーも空になる。**
    先生は**どちらの送り方もする**ので、操作ミスではなく振り分けの穴。

    ⚠️ **`.heic` は残る課題。** iPhone から「ファイルとして送信」すると
    `image/heic` で届く。ここでは `Image` に入れるが、**Notion が HEIC を
    描けるかは未確認。** 描けない場合、HEIC が先頭に来たメモだけカバーが
    空のままになる。本筋は R2 に上げる前に JPEG へ変換すること（V3）
    """
    if base._is_audio(inc):
        return "audio"

    if inc.kind == "document":
        # パラメータ（`; charset=…` など）は落としてから見る
        ctype = (inc.mime_type or "").split(";")[0].strip().lower()
        if ctype.startswith("image/"):
            return "image"
        if ctype.startswith("video/"):
            return "video"
        # mime が空、または画像・動画でないものは素直に Files へ
        return "files"

    return {"photo": "image", "video": "video"}.get(inc.kind)


async def _store(inc: Incoming) -> None:
    """R2 に上げて、URL を filled に足す。**返事はしない。**

    🔴 **upload のあと、filled の読み書きの間に `await` を入れてはいけない。**
    単一スレッドのイベントループで、この区間に中断点が無いことだけが
    並行アップロード（アルバムは1枚ずつ別の update で届く）から
    データを守っている。1行足すと写真が静かに消え始める。
    → https://claude.ai/artifact/GbvzShbJcUU7PWqWMBuu7E
    """
    key = _media_key(inc)
    if not key:
        log.info("[memo] 入れる項目が無い kind=%s", inc.kind)
        return

    url = await telegram.get_file_url(inc.file_id)
    try:
        # ⚠️ **await を忘れない。** 忘れるとコルーチンがそのまま URL として
        # 保存され、json.dumps で落ちる
        public_url = await media.upload_from_url(
            url,
            app=ROUTE,
            telegram_id=inc.telegram_id,
            kind=inc.kind,
            content_type=inc.mime_type,
        )
    except Exception:
        # ⚠️ **段を断定しない。** upload_from_url は
        # 「Telegram から取得」→「R2 に書く」の2段で、どちらで落ちたか
        # ここでは区別できない。
        # 🔴 2026-12-07 に実際に落ちたのは**取得側**（media.py:158 の
        # client.get で TLS ハンドシェイクが切れた）。だがログが
        # 「R2へのアップロードに失敗」と書いてあったため、**R2 を疑って
        # 時間を使った。** 断定するログは次に読む人を迷わせる
        log.exception("[memo] メディアの取り込みに失敗 kind=%s", inc.kind)
        return

    # --- ここから await なし（割り込み不可の区間）---
    filled = (session.get_session(ROUTE, inc.telegram_id) or {}).get("filled", {})
    have = filled.get(key) or []
    if not isinstance(have, list):
        have = [have]
    session.update_filled(ROUTE, inc.telegram_id, {key: have + [public_url]})
    # --- ここまで await なし ---

    log.info("[memo] %s に1件足した（計 %d件）", key, len(have) + 1)


async def _confirm(inc: Incoming) -> None:
    """Finish が押された時の確認カード。**インラインキーボード。**"""
    rows = [[(_btn("btn_save"), SAVE), (_btn("btn_continue"), CONTINUE)]]
    await telegram.send_message(
        inc.chat_id, t("confirm"), reply_markup=telegram.inline_keyboard(rows)
    )


async def before_save(inc: Incoming, user: Dict[str, Any]) -> None:
    """保存の直前。**wait_transcribing の後に走る**ので本文は完成している。

    ① Title    = 日時
    ② Memo_org = [Typed] + text_org + [Voice] + audio_stt_org
    ③ Memo_eng = Memo_org の英訳

    🔴 **②を「届いた順の追記」で作ってはいけない。** 文字起こしは数十秒
    かかるので、その間に打ったものが先頭に来て**順序が逆転する。**
    ここで1回だけ組み立てれば決定的で、打ち込みと音声も混ざらない。

    ⚠️ 見出しは英語（[Typed] / [Voice]）。Memo_eng が見出しごと
    英訳されても自然に読めるようにするため。

    🔴 キー名は schema の `key` と完全に一致させる。ずれると
    `update_filled` が黙って捨てて、**Memo_org と Memo_eng が永久に空になる**
    （Daily Learning で英訳を失っていた N-5 と同じ事故）。
    """
    from v2_app.core import categorize

    filled = (session.get_session(ROUTE, inc.telegram_id) or {}).get("filled", {})

    # ⚠️ f-string の中で同じ引用符を使わない（Python 3.12 未満では構文エラー）
    parts = []
    typed = filled.get("text_org")
    voice = filled.get("audio_stt_org")
    if typed:
        parts.append(f"[Typed]\n{typed}")
    if voice:
        parts.append(f"[Voice]\n{voice}")
    memo_org = "\n\n".join(parts)

    values: Dict[str, Any] = {
        # ⚠️ 写真だけのメモでも必ず入れる。空だと Notion の一覧で行を見分けられない
        "title": datetime.now(ZoneInfo("Asia/Phnom_Penh")).strftime("%Y-%m-%d %H:%M"),
    }
    if memo_org:
        values["memo_org"] = memo_org
        # ⚠️ Gemini の月次上限を食わないよう OpenAI を使う（categorize と同じ理由）
        values["memo_eng"] = await categorize.to_english(memo_org)

    session.update_filled(ROUTE, inc.telegram_id, values)


async def after_save(inc: Incoming, user: Dict[str, Any], page_id: str) -> None:
    """① 1枚目の写真をレコードのカバー画像にする
    ② マイページに Quick Memo のセクションが無ければ足す

    ⚠️ **①の「送信順の1枚目」ではない。** 並行アップロードなので完了順になる。
    順序の保証は外すと決めた（2026-12-01）。
    ⚠️ 動画しか無い場合はカバーにできない（Notion のカバーは画像のみ）。
    ⚠️ **どちらも失敗しても保存は成功のままにする。** 記録の本体ではない
    """
    # --- ① レコードのカバー画像 ---
    filled = (session.get_session(ROUTE, inc.telegram_id) or {}).get("filled", {})
    images = filled.get("image") or []
    if images:
        try:
            from v2_app.core.notion_client import get_notion

            await get_notion().pages.update(
                page_id=page_id,
                cover={"type": "external", "external": {"url": images[0]}},
            )
            log.info("[memo] カバー画像を設定した page=%s", page_id)
        except Exception:
            log.warning("[memo] カバー画像の設定に失敗 page=%s", page_id)

    # --- ② マイページのセクション ---
    #
    # 🔴 **リンクドビューなので、作るのは1回だけ。** 以降は新しいメモが
    # Notion 側で自動的に出るので、ここは「あるか見るだけ」で帰る。
    # → .claude/topics/v3/quick-notes.md §7-2
    #
    # ⚠️ マイページがまだ無い先生（作成中）はスキップする。
    # 夜のバッチか次の保存で入る
    mypage = (session.get_user(inc.telegram_id) or user).get("mypage") or ""
    if not mypage:
        return

    try:
        # TODO: ensure_quick_memo は core 側に移す。
        # apps がスクリプトを import しているのは向きとして不自然
        # （router/menu.py の ensure_by_user_id と同じ借り方）
        from v2_app.core import page_layout as pl
        from v2_app.scripts.notion_page_create import ensure_quick_memo

        page = pl.page_id_from_url(mypage)
        if not page:
            return
        await ensure_quick_memo(page, user.get("notion_page_id", ""))
    except Exception:
        log.warning("[memo] マイページのセクション追加に失敗 mypage=%s", mypage)


async def handle(inc: Incoming, user: Dict[str, Any]) -> None:
    """Quick Memo の本体。**溜めるだけ。返事をしない。**

    ⚠️ Telegram は「1メッセージ ＝ 1 update」で届ける。**キャプション付きの
    写真は1つの update に両方入る**（`inc.has_media` が真で `inc.text` も入る）。
    だから has_media の枝の中で `inc.text` も見る。最後の return が無いと
    下のテキスト枝にも落ちて、**キャプションが2回足される。**
    """
    from v2_app.router import menu

    if session.get_session(ROUTE, inc.telegram_id) is None:
        session.new_session(ROUTE, inc.telegram_id, FIELDS)

    # 🔴 route の TTL を延ばす（R-1）。このモードは会話しないので
    # append_history を呼ばない。そこが route の TTL を延ばしている
    # 唯一の場所なので、これをしないと**中身は生きているのに
    # route だけが3日で切れて、溜めたものに手が届かなくなる**
    session.set_route(inc.telegram_id, ROUTE)

    # --- 確認カードのボタン ---
    if inc.is_callback:
        if inc.text == CONTINUE:
            # 何もしない。モードに留まる。Finish キーボードも残っている
            log.info("[memo] Continue")
            await telegram.send_message(inc.chat_id, t("continued"))
            return
        if inc.text == SAVE:
            # ⚠️ inc.message_id は Bot のカードなので、_save が
            # editMessageText で書き換えてよい（押し直しの入口を1つ減らす）
            await base._save(
                dataclasses.replace(inc, message_id=None),
                user,
                route=ROUTE,
                fields=FIELDS,
                db_id=DB_ID,
                # Slack には流さない（6-d。断片が大量に流れるとチャンネルが埋まる）
                post_to_slack=False,
                before_save=before_save,
                after_save=after_save,
                done_markup=telegram.remove_reply_keyboard(),
            )
        return

    # --- Finish（リプライキーボードのラベルが普通のメッセージとして届く）---
    #
    # 🔴 **横取りを忘れると、ラベルの文字列が本文として保存される。**
    # Start ボタンで同じ事故が設計段階で見つかっている
    if inc.kind == "text" and menu.is_finish_button(inc.text):
        log.info("[memo] Finish -> 確認カード")
        await _confirm(inc)
        return

    # --- 溜める。ここから先は何も返さない ---
    if inc.has_media:
        await _store(inc)

        if base._is_audio(inc):
            # 🔴 accumulate="" にする。base._transcribe_later は accumulate が
            # 空なら本文への追記をせず、_append_if_present で audio_stt_org に
            # だけ入れる。memo_org は保存時に組み立てるので、ここで
            # 流し込ませたくない
            base.start_transcribe(inc, FIELDS, ROUTE, accumulate="")

        # 写真や動画の caption は「打ち込み」として扱う
        if inc.text:
            base._append_if_present(
                ROUTE, inc.telegram_id, FIELDS, {"text_org": inc.text}
            )
        return

    if inc.kind == "text" and inc.text:
        base._append_if_present(
            ROUTE, inc.telegram_id, FIELDS, {"text_org": inc.text}
        )
