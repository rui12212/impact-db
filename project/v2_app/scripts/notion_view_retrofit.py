"""既存のマイページの Timeline を、写真が主役のカードに差し替える。

  # 下見（**何も書かない**）。自分のページ1枚で試す
  docker compose -f docker/v2.local.yml exec app \
      python project/v2_app/scripts/notion_view_retrofit.py --page <page_id>

  # 実行
  … notion_view_retrofit.py --page <page_id> --yes

  # 在籍中の先生ぜんぶ（--page を付けなければ全員）
  … notion_view_retrofit.py
  … notion_view_retrofit.py --yes

**なぜ要るか**
`build()`（新しい先生のマイページ）は 2026-12-17 に
`cover="property", cover_property="Image"` を入れた。だが**既存の先生の
ページは古い設定のまま**で、作り直さない限り写真が出ない。

🔴 **ビューは後から書き換えられる**（2026-12-17 に実機で確認）。

    PATCH /v1/views/<view_id>  { "configuration": … }  → 200
    読み戻すと cover が入っている

→ **`--rebuild` は要らない。** ページの中身も並び順も壊さずに、
Timeline のビューだけ差し替えられる。

⚠️ **Quick Memo の位置問題（quick-notes.md §7-1）はこれでは直らない。**
あれは `child_database` ブロックの**位置**の話で、`PATCH /views` では
ブロックは動かせない。A-26 待ちのまま。

🔴 **view id と block id は別物。** 等しいこともあるが、等しくないことも
ある（2026-12-17 に両方を観測した）。だから
`GET /v1/views?data_source_id=…` で一覧し、各ビューの
**`parent.database_id`**（= リンクドビューのブロック id）で対応づける。
`GET /views/<block_id>` が通ることに頼ると、黙って対象を外す。
"""

from __future__ import annotations

import argparse
import asyncio
import logging
from typing import Any, Dict, List, Optional, Tuple

import httpx

log = logging.getLogger("impactdb.v2")

# 差し替える対象のビュー名。**この名前のものだけ**を触る
VIEW_NAME = "Timeline"


async def view_map(c: httpx.AsyncClient, ds_id: str) -> Dict[str, Tuple[str, str]]:
    """{ブロックid: (ビューid, ビュー名)}。**1回だけ引いて使い回す。**

    ページごとに `GET /views/<block_id>` を投げると、1人あたり12回
    （マイページには他のセクションのビューも並ぶ）になる。
    データソース単位で引けば**全先生ぶんで1〜2回**で済む。
    """
    from v2_app.scripts.notion_page_create import API

    out: Dict[str, Tuple[str, str]] = {}
    res = await c.get(f"{API}/views?data_source_id={ds_id}")
    res.raise_for_status()

    for item in res.json().get("results", []):
        got = await c.get(f"{API}/views/{item['id']}")
        if got.status_code >= 300:
            log.warning("ビューを読めない view=%s", item["id"])
            continue
        view = got.json()
        parent = view.get("parent") or {}
        block = parent.get("database_id")
        if not block:
            # ページ直下ではないビュー（元DBの既定ビューなど）
            continue
        name = view.get("name")
        if isinstance(name, list):
            name = "".join(t.get("plain_text", "") for t in name)
        out[block] = (view["id"], name or "")
    return out


async def child_databases(c: httpx.AsyncClient, page_id: str) -> List[str]:
    """ページ直下の child_database ブロックを、ページ順に。"""
    from v2_app.scripts.notion_page_create import API

    ids: List[str] = []
    cursor: Optional[str] = None
    while True:
        q = f"?start_cursor={cursor}" if cursor else ""
        res = await c.get(f"{API}/blocks/{page_id}/children{q}")
        res.raise_for_status()
        body = res.json()
        ids += [b["id"] for b in body["results"] if b["type"] == "child_database"]
        if not body.get("has_more"):
            return ids
        cursor = body["next_cursor"]


async def retrofit_page(
    c: httpx.AsyncClient,
    page_id: str,
    label: str,
    vmap: Dict[str, Tuple[str, str]],
    want: Dict[str, Any],
    *,
    apply: bool,
) -> str:
    """1ページ分。何をしたかを1行で返す。"""
    from v2_app.scripts.notion_page_create import API

    blocks = await child_databases(c, page_id)
    targets = [
        (block, vmap[block][0])
        for block in blocks
        if block in vmap and vmap[block][1] == VIEW_NAME
    ]

    if not targets:
        return f"  ⏭  {label}: {VIEW_NAME} が見つからない（child_database {len(blocks)}個）"
    if len(targets) > 1:
        # 1ページに同名のビューが2つある = 作り直しの残骸がある
        return f"  🔴 {label}: {VIEW_NAME} が {len(targets)}個ある。手で確認してから"

    block, view_id = targets[0]
    if not apply:
        return f"  →  {label}: view={view_id[:8]} を差し替える予定"

    res = await c.patch(f"{API}/views/{view_id}", json={"configuration": want})
    if res.status_code >= 300:
        return f"  🔴 {label}: PATCH 失敗 {res.status_code} {res.json().get('message','')[:80]}"

    # ⚠️ **200 は効いた証拠にならない。** 読み戻して確かめる
    got = await c.get(f"{API}/views/{view_id}")
    cover = (got.json().get("configuration") or {}).get("cover")
    if not cover or cover.get("type") != "property":
        return f"  🔴 {label}: 書けたが cover が入っていない（{cover}）"
    return f"  ✏️  {label}: 差し替えた view={view_id[:8]}"


async def main() -> int:
    from v2_app.core import page_layout as pl
    from v2_app.core.config import DB_DAILY_LEARNING
    from v2_app.scripts.notion_page_create import (
        _headers,
        data_source_id,
        gallery_card,
        prop_ids,
        teachers,
    )

    parser = argparse.ArgumentParser()
    parser.add_argument("--page", help="このページ1枚だけ（試す時に使う）")
    parser.add_argument(
        "--yes", action="store_true", help="🔴 これを付けた時だけ書き換える"
    )
    args = parser.parse_args()

    if not args.yes:
        print("🔴 下見です。書き換えません（実行するには --yes）")

    async with httpx.AsyncClient(timeout=60, headers=_headers()) as c:
        ds_daily = await data_source_id(c, DB_DAILY_LEARNING)
        p_daily = await prop_ids(c, ds_daily)

        # 🔴 **build() と同じ式にする。** 2か所に書くと片方だけ直る
        want = gallery_card(
            p_daily, "Date", cover="property", cover_property="Image"
        )
        print(f"入れる cover = {want.get('cover')}")

        vmap = await view_map(c, ds_daily)
        print(f"Daily Learning を参照するビュー = {len(vmap)}個\n")

        if args.page:
            pages = [(args.page, args.page[:8])]
        else:
            # 🔴 **`teachers()` が返す `mypage` は URL。** id ではない。
            # 既存のバッチ（ai_summary / keywords / research_question）は
            # すべて `pl.page_id_from_url` を通している。**同じ形に揃える。**
            # ⚠️ マイページがまだ無い先生は URL が空なので飛ばす
            pages = []
            for t in await teachers():
                page_id = pl.page_id_from_url(t.get("mypage") or "")
                if not page_id:
                    print(f"  ⏭  {t.get('name')}: マイページが無い")
                    continue
                pages.append((page_id, t.get("name") or page_id[:8]))

        lines = [
            await retrofit_page(c, pid, label, vmap, want, apply=args.yes)
            for pid, label in pages
        ]

    for line in lines:
        print(line)

    done = sum(1 for x in lines if x.lstrip().startswith(("✏️", "→")))
    bad = sum(1 for x in lines if "🔴" in x)
    print()
    print(f"=== {'差し替えた' if args.yes else '差し替える予定'} {done}件 / "
          f"要確認 {bad}件 / 対象ページ {len(lines)}枚 ===")
    if not args.yes:
        print("実行するには --yes を付ける")
    return 1 if bad else 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    raise SystemExit(asyncio.run(main()))
