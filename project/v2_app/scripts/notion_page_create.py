"""先生ごとのマイページを作る。

  # 親ページを初めて作る（1回だけ。出たIDを env に貼る）
  docker compose -f docker/v2.local.yml exec app \
      python project/v2_app/scripts/notion_page_create.py --init-root

  # 新しい先生の分だけ作る（既にある人は触らない）
  docker compose -f docker/v2.local.yml exec app \
      python project/v2_app/scripts/notion_page_create.py

  # 1人だけ試す
  docker compose -f docker/v2.local.yml exec app \
      python project/v2_app/scripts/notion_page_create.py --only <telegram_id>

  # レイアウトを変えたので全員分を作り直す
  docker compose -f docker/v2.local.yml exec app \
      python project/v2_app/scripts/notion_page_create.py --rebuild

**既定では既にページがある先生を触らない（2026-10-11決定・案C）。**
「新しい先生を追加する」が一番よくある操作なので、それが既存ページを
壊さないようにする。先生が自分でメモを書き足している可能性もある。

作ったページのURLは User.Mypage に書き込む。バッチ（keywords.py /
ai_summary.py）がここを見てブロックを書き換える。

UIは [teacher-mypage.html](../../../.claude/topics/cambodia-hearing/UI/teacher-mypage.html) に寄せる。
**テキストはブロック、カードとグラフはビュー。テーブルは使わない。**
→ dev/2026-10-10.md ステップC

⚠️ Views API は Notion-Version: 2026-03-11 が必須。notion-client 2.5.0 の
   既定は 2022-06-28 なので、ビュー作成だけ httpx で直接叩く。
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from typing import Any, Dict, List, Optional, Tuple

import httpx

from v2_app.core import page_layout as pl
from v2_app.core.config import (
    DB_DAILY_LEARNING,
    DB_LESSON_STUDY_REFLECTION,
    DB_MEMO,
    DB_PRACTICE_EXAMPLE,
    DB_RESEARCH_QUESTION,
    DB_SCHOOL_MEMBER,
    DB_USER,
    NOTION_API_KEY,
)
from v2_app.core.notion_client import get_notion, query_database, update_page

log = logging.getLogger("impactdb.v2")

API = "https://api.notion.com/v1"
VERSION = "2026-03-11"

# page_layout の見出しではないもの（バッチの目印にならない文言）
PAST_QUESTIONS = "Past questions  ·  សំណួរកន្លងមក"

# keywords.py が書き換える時も同じラベルを使う
from v2_app.batch.keywords import L_NOW, L_THEN  # noqa: E402


# --------------------------------------------------------------- ブロック

def rt(
    text: str,
    *,
    bold: bool = False,
    italic: bool = False,
    color: str = "default",
    code: bool = False,
) -> dict:
    return {
        "type": "text",
        "text": {"content": text[:2000]},
        "annotations": {
            "bold": bold,
            "italic": italic,
            "strikethrough": False,
            "underline": False,
            "code": code,
            "color": color,
        },
    }


def blk(kind: str, **payload: Any) -> dict:
    return {"object": "block", "type": kind, kind: payload}


def h1(text: str) -> dict:
    """セクションの区切り。page_layout.find_after がこれで打ち切る。"""
    return blk("heading_1", rich_text=[rt(text)])


def h2(text: str) -> dict:
    return blk("heading_2", rich_text=[rt(text)])


def h3(text: str) -> dict:
    return blk("heading_3", rich_text=[rt(text)])


def para(*items: dict) -> dict:
    return blk("paragraph", rich_text=list(items))


def hint(text: str) -> dict:
    return para(rt(text, color="gray", italic=True))


def callout(text: str, emoji: str, color: str = "gray_background") -> dict:
    return blk(
        "callout",
        rich_text=[rt(text)],
        icon={"type": "emoji", "emoji": emoji},
        color=color,
    )


def quote(*items: dict) -> dict:
    return blk("quote", rich_text=list(items))


def bullet(text: str, *, color: str = "default") -> dict:
    return blk("bulleted_list_item", rich_text=[rt(text, color=color)])


def toggle(text: str, children: List[dict]) -> dict:
    return blk("toggle", rich_text=[rt(text)], children=children)


def columns(*cols: List[dict]) -> dict:
    return blk(
        "column_list", children=[blk("column", children=list(c)) for c in cols]
    )


def divider() -> dict:
    return blk("divider")


# ------------------------------------------------------------------ API

def _headers() -> Dict[str, str]:
    return {
        "Authorization": f"Bearer {NOTION_API_KEY}",
        "Notion-Version": VERSION,
        "Content-Type": "application/json",
    }


async def paginate(db_id: str, **kwargs: Any) -> List[dict]:
    rows: List[dict] = []
    cursor: Optional[str] = None
    while True:
        res = await query_database(
            db_id,
            page_size=100,
            **({"start_cursor": cursor} if cursor else {}),
            **kwargs,
        )
        rows.extend(res.get("results", []))
        if not res.get("has_more"):
            return rows
        cursor = res.get("next_cursor")


async def append(page_id: str, blocks: List[dict]) -> None:
    await get_notion().blocks.children.append(block_id=page_id, children=blocks)


async def append_after(page_id: str, blocks: List[dict], after: str) -> None:
    """**既存ブロックの直後**に挿す（2026-12-07追加）。

    Quick Memo を**ページの真ん中**（AI summary の下、Daily reflections の上）
    に入れるために必要。末尾に足すだけでは置き場所が合わない。
    """
    await get_notion().blocks.children.append(
        block_id=page_id, children=blocks, after=after
    )


async def block_before_heading(page_id: str, english: str) -> Optional[str]:
    """その見出しの**1つ前**のブロックの id。見つからなければ None。

    ⚠️ 返すのが「前」なのは、`append_after` が**直後**に挿すから。
    見出し自身の id を渡すと、見出しの**下**に入ってしまう。

    ⚠️ 照合は英語の先頭一致（page_layout の契約）。クメール語は見ない。
    """
    res = await get_notion().blocks.children.list(block_id=page_id, page_size=100)
    prev: Optional[str] = None
    for block in res.get("results", []):
        if pl.heading_text(block).startswith(english):
            return prev
        prev = block["id"]
    return None


async def has_heading(page_id: str, english: str) -> bool:
    """その見出しが既にあるか。**冪等にするための確認。**"""
    res = await get_notion().blocks.children.list(block_id=page_id, page_size=100)
    return any(
        pl.heading_text(b).startswith(english) for b in res.get("results", [])
    )


async def clear_children(page_id: str) -> int:
    """ページの中身を全部消す。--rebuild のときだけ呼ぶ。

    ⚠️ Notion に一括削除は無い。1件ずつ DELETE する。
    """
    notion = get_notion()
    removed = 0
    while True:
        res = await notion.blocks.children.list(block_id=page_id, page_size=100)
        blocks = res.get("results", [])
        if not blocks:
            return removed
        for block in blocks:
            await notion.blocks.delete(block_id=block["id"])
            removed += 1
        if not res.get("has_more"):
            return removed


async def data_source_id(c: httpx.AsyncClient, db_id: str) -> str:
    res = await c.get(f"{API}/databases/{db_id}")
    res.raise_for_status()
    return res.json()["data_sources"][0]["id"]


async def prop_ids(c: httpx.AsyncClient, ds_id: str) -> Dict[str, str]:
    res = await c.get(f"{API}/data_sources/{ds_id}")
    res.raise_for_status()
    return {k: v["id"] for k, v in res.json()["properties"].items()}


def gallery_card(
    props: Dict[str, str],
    *show: str,
    cover: Optional[str] = None,
    cover_property: str = "",
) -> dict:
    """ギャラリーのカードに出すプロパティを決める configuration。

    タイトルの下に日付などを並べられる。1枚のカードを見れば
    「何を・いつ」が分かる（2026-10-13 ユーザー要望）。

    `cover` を渡すとカードプレビュー（カードの絵）を指定する。
      "page_cover"   … ページのカバー画像。**写真のタイルになる**
      "page_content" … 本文の最初の画像
      "property"     … ファイル系プロパティの画像（別途 property_id が要る）

    ⚠️ **書かなかったプロパティは visible:false になる。**
    配列は全置き換えなので、タイトル（property_id は "title"）も
    毎回明示しないとカードの見出しが消える。

    ⚠️ キーは `properties`。`visible_properties` や `card_properties`
    でも **200が返るが黙って無視される**（2026-10-13に実測）。

    🔴 **カードプレビューのキーは `cover`**（2026-12-07 実測）。
    `card_preview` / `card_cover` / `preview` / `card_size` / `show_cover`
    はすべて **200 を返して黙って無視された。**
    探し方: わざと不正な値（`cover: 12345`）を送ると、知っているキーなら
    Notion が **「should be `"page_cover"`, `"page_content"`, or `"property"`」**
    と正しい形を教えてくれる。知らないキーは 200 で無視される。
    **読み戻して configuration に入っているかを必ず確認すること。**

    🔴 **`cover="property"` には `cover_property` が必須**（2026-12-07 実測）。
    内側のキーは **`property_id`。**
      ・`property` と書いた      → **400 ではなく黙って `page_content` に降格**
      ・`property_id` を省いた   → 同じく `page_content` に降格
    どちらも 200 が返るので、**送った形で安心してはいけない。**

    ⚠️ `prop_ids` が返す id は **URL エンコードされている**（`Image` は
    `%5Dje%3B`）。そのまま送ってよく、Notion 側は `]je;` に戻して保存する。
    読み戻しの値と比べる時は `unquote` しないと一致しない。
    """
    items = [{"property_id": "title", "visible": True}]
    for name in show:
        pid = props.get(name)
        if pid:
            items.append({"property_id": pid, "visible": True})
        else:
            log.warning("カードに出せない（プロパティが無い）: %s", name)

    conf: Dict[str, Any] = {"type": "gallery", "properties": items}
    if cover:
        conf["cover"] = {"type": cover}
        if cover == "property":
            pid = props.get(cover_property)
            if pid:
                conf["cover"]["property_id"] = pid
            else:
                # id が無いまま送ると page_content に黙って降格するので送らない
                log.warning(
                    "カードプレビューに使えない（プロパティが無い）: %s",
                    cover_property,
                )
                conf.pop("cover")
    return conf


async def make_view(
    c: httpx.AsyncClient,
    page_id: str,
    ds_id: str,
    name: str,
    view_type: str,
    *,
    configuration: Optional[dict] = None,
    filter_: Optional[dict] = None,
    sorts: Optional[List[dict]] = None,
    fallback: str = "table",
) -> None:
    body: Dict[str, Any] = {
        "data_source_id": ds_id,
        "name": name,
        "type": view_type,
        "create_database": {"parent": {"type": "page_id", "page_id": page_id}},
    }
    if configuration:
        body["configuration"] = configuration
    if filter_:
        body["filter"] = filter_
    if sorts:
        body["sorts"] = sorts

    # 🔴 **位置は指定できない**（2026-12-07 実測）。`child_database` ブロックは
    # **必ずページの末尾に生える。** `after` を4通りの置き方で試して、
    # どれも効かないことを確認した（quick_memo_section のコメントに一覧）。
    # ブロックを移動する API も無い。並び順を変えたければ `--rebuild`
    res = await c.post(f"{API}/views", json=body)
    if res.status_code < 300:
        return

    log.warning(
        "ビュー作成に失敗 %s (%s): %s",
        name, view_type, res.json().get("message", "")[:140],
    )
    if view_type == fallback:
        return
    body["type"] = fallback
    body.pop("configuration", None)
    res = await c.post(f"{API}/views", json=body)
    if res.status_code >= 300:
        log.warning("フォールバックも失敗 %s", name)


# --------------------------------------------------- Quick Memo のセクション

QUICK_MEMO_VIEW = "Quick memo"


async def quick_memo_section(
    c: httpx.AsyncClient,
    page_id: str,
    ds_memo: str,
    p_memo: Dict[str, str],
    user_id: str,
) -> None:
    """Quick Memo のセクションを作る。

    🔴 **build()（新しい先生）と後挿し（既存の先生）の両方から呼ぶ。**
    ビューの設定を2か所に書くと、片方だけ直る事故が起きる。

    設計 → .claude/topics/v3/quick-notes.md §7

    ⚠️ **リンクドビューであって、文字の書き込みではない。** 一度作れば
    新しいメモは Notion が自動で出すので、以降このコードは動かない。
    AI summary（夜のバッチが本文を書き換える）とは別の方式。

    🔴 **`after` は受け取らない**（2026-12-07 実測で削除）。
    `child_database` ブロックは **必ずページの末尾に生える。** 位置を指定する
    手段が無いことを4通り試して確認した:
      ・トップレベルの `after`                  → 200 だが末尾
      ・`create_database.after`                 → 200 だが末尾
      ・`create_database.parent.after`          → 200 だが末尾
      ・`create_database.parent.type=block_id`  → **400**「page_id であるべき」
    ブロックを移動する API も無い（`PATCH /v1/blocks` は中身だけ）。

    → **見出しもギャラリーも末尾に置く。** 離れている方が悪い。
    設計どおりの位置は、A-26 の後に `--rebuild` を1回流して揃える
    （`build()` には正しい順で入れてある）→ quick-notes.md §7-1
    """
    # 🔴 **Teacher かつ 直近7日。** this_week は使わない（週明けに空になる）
    mine_recent = {
        "and": [
            {"property": "Teacher", "relation": {"contains": user_id}},
            {"property": "Date", "date": {"past_week": {}}},
        ]
    }

    blocks = [
        divider(),
        h1(pl.label(pl.H_QUICK_MEMO)),
        # 🔴 直近1週間しか出ないことを必ず伝える。書かないと
        # 「先週のメモが消えた」と思われる
        callout(f"{pl.MEMO_RECENT_EN}\n{pl.MEMO_RECENT_KM}", "🗂"),
    ]
    await append(page_id, blocks)

    await make_view(
        c, page_id, ds_memo, QUICK_MEMO_VIEW, "gallery",
        # ⚠️ Title が**日時**なので Date は出さない（同じものが2行並ぶ）。
        #
        # 🔴 **カードの絵は `Image` プロパティから取る**（2026-12-07 実機確認）。
        # `page_cover` ではない。レコードのカバーは after_save が入れていて
        # 設定自体は効いているが、**`Image` を直に指す方が良い**:
        #   ・after_save のカバー設定の成否に左右されない
        #   ・**カバーを入れていない過去のメモにも効く**
        configuration=gallery_card(
            p_memo, "Memo_org", cover="property", cover_property="Image"
        ),
        filter_=mine_recent,
        sorts=[{"property": "Date", "direction": "descending"}],
        fallback="list",
    )


async def ensure_quick_memo(page_id: str, user_id: str) -> bool:
    """既存のマイページに Quick Memo を**無ければ1回だけ**足す。

    返り値: 足したか（False = 既にあった／作れなかった）

    🔴 **`--rebuild` は使わない。** あれは子ブロックを全削除するので、
    未移行の授業研究レコードの**カード本文が空になって見える**
    （データは Comment に残るが表示されない）。→ §7-6

    ⚠️ 保存のたびに呼ばれる。**既にあれば Notion の呼び出し1回で帰る。**
    """
    if await has_heading(page_id, pl.H_QUICK_MEMO):
        return False

    # 🔴 **末尾に足す**（2026-12-07）。ギャラリーの位置を指定できないので、
    # 見出しだけ真ん中に入れると**離れて見える。** 揃えるのは
    # A-26 の後の `--rebuild` で → quick-notes.md §7-1
    async with httpx.AsyncClient(timeout=60, headers=_headers()) as c:
        ds_memo = await data_source_id(c, DB_MEMO)
        p_memo = await prop_ids(c, ds_memo)
        await quick_memo_section(c, page_id, ds_memo, p_memo, user_id)

    log.info("Quick Memo のセクションを足した page=%s", page_id)
    return True


# ------------------------------------------------------------- 先生を集める

def _title(page: dict, prop: str) -> str:
    items = page.get("properties", {}).get(prop, {}).get("title", [])
    return "".join(i.get("plain_text", "") for i in items)


def _text(page: dict, prop: str) -> str:
    items = page.get("properties", {}).get(prop, {}).get("rich_text", [])
    return "".join(i.get("plain_text", "") for i in items)


def _url(page: dict, prop: str) -> str:
    return page.get("properties", {}).get(prop, {}).get("url") or ""


def _number(page: dict, prop: str) -> Optional[float]:
    return page.get("properties", {}).get(prop, {}).get("number")


def _rel_ids(page: dict, prop: str) -> List[str]:
    return [
        r["id"] for r in page.get("properties", {}).get(prop, {}).get("relation", [])
    ]


async def teachers() -> List[Dict[str, Any]]:
    """在籍中の先生。(user page, school page id, 学校名) をまとめて返す。"""
    users = {p["id"]: p for p in await paginate(DB_USER)}

    members = await paginate(
        DB_SCHOOL_MEMBER,
        filter={"property": "End Date", "date": {"is_empty": True}},
    )

    out: List[Dict[str, Any]] = []
    for member in members:
        user_ids = _rel_ids(member, "User")
        if not user_ids or user_ids[0] not in users:
            continue
        user = users[user_ids[0]]
        schools = _rel_ids(member, "School")
        out.append(
            {
                "user_id": user["id"],
                "name": _title(user, "Teacher Name") or "Unknown",
                "telegram_id": _number(user, "Telegram User ID"),
                "mypage": _url(user, "Mypage"),
                "school_id": schools[0] if schools else "",
                "member_name": _title(member, "Name"),
            }
        )
    return out


async def current_rq(user_id: str) -> str:
    res = await query_database(
        DB_RESEARCH_QUESTION,
        filter={
            "and": [
                {"property": "Teacher", "relation": {"contains": user_id}},
                {"property": "Is Current", "checkbox": {"equals": True}},
            ]
        },
        sorts=[{"property": "Date", "direction": "descending"}],
        page_size=1,
    )
    rows = res.get("results", [])
    return _title(rows[0], "RQ") if rows else ""


async def past_rqs(user_id: str, limit: int = 6) -> List[Tuple[str, str]]:
    res = await query_database(
        DB_RESEARCH_QUESTION,
        filter={
            "and": [
                {"property": "Teacher", "relation": {"contains": user_id}},
                {"property": "Is Current", "checkbox": {"equals": False}},
            ]
        },
        sorts=[{"property": "Date", "direction": "descending"}],
        page_size=limit,
    )
    out = []
    for row in res.get("results", []):
        date = (row["properties"].get("Date", {}).get("date") or {}).get("start", "")
        out.append((date[:7] if date else "", _title(row, "RQ")))
    return out


# ------------------------------------------------------------- ページを組む

async def build(page_id: str, teacher: Dict[str, Any], school_name: str) -> None:
    user_id = teacher["user_id"]
    mine = {"property": "Teacher", "relation": {"contains": user_id}}

    rq = await current_rq(user_id)
    past = await past_rqs(user_id)

    async with httpx.AsyncClient(timeout=60, headers=_headers()) as c:
        ds_daily = await data_source_id(c, DB_DAILY_LEARNING)
        ds_lsr = await data_source_id(c, DB_LESSON_STUDY_REFLECTION)
        ds_practice = await data_source_id(c, DB_PRACTICE_EXAMPLE)
        ds_memo = await data_source_id(c, DB_MEMO)
        p_lsr = await prop_ids(c, ds_lsr)
        p_daily = await prop_ids(c, ds_daily)
        p_memo = await prop_ids(c, ds_memo)

        # --- ヘッダー ---
        header = [para(rt(teacher["name"], bold=True))]
        if school_name:
            header.append(para(rt(school_name, color="gray")))
        await append(page_id, header)

        # --- 今月のリサーチクエスチョン ---
        # ⚠️ heading_2 がバッチの更新対象。問いが変わると夜に書き換わる
        past_children = (
            [bullet(f"{month}   {text}", color="gray") for month, text in past]
            or [bullet(pl.PLACEHOLDER_EN, color="gray")]
        )
        await append(page_id, [
            divider(),
            h1(pl.label(pl.H_RESEARCH)),
            h2(rq or pl.placeholder()),
            toggle(PAST_QUESTIONS, past_children),
        ])

        # --- AIによる学びのサマリー ---
        await append(page_id, [
            divider(),
            h1(pl.label(pl.H_AI_SUMMARY)),
            hint("generated from your records"),
            # Callout 2つ。1つ目が英語、2つ目がクメール語。
            # ai_summary.py が find_all_after でこの順に書き換える
            callout(pl.PLACEHOLDER_EN, "✨", "blue_background"),
            callout(pl.PLACEHOLDER_KM, "✨", "blue_background"),
            quote(rt("— from your own records", color="gray", italic=True)),
        ])

        # --- Quick Memo ---
        # 🔴 **AI summary の下、Daily reflections の上**（2026-12-07決定）。
        #
        # ⚠️ ここで設計どおりの位置に入るのは、**順番に組み立てているから。**
        # `child_database` は必ず「ページの末尾」に生えるが、この時点の
        # 末尾は AI summary の直後なので、狙った位置と一致する。
        # 🔴 **既存ページへの後挿し（ensure_quick_memo）では同じ手が使えない。**
        # あちらは末尾に置く → quick-notes.md §7-1
        #
        # 後挿しと同じ関数を呼ぶ。ビューの設定を2か所に書かないため
        await quick_memo_section(c, page_id, ds_memo, p_memo, user_id)

        # --- 日々の振り返り ---
        # ⚠️ 見出しの直後の paragraph がキーワードの行。バッチが書き換える
        await append(page_id, [
            divider(),
            h1(pl.label(pl.H_DAILY)),
            para(rt(pl.PLACEHOLDER_EN, color="gray", italic=True)),
            h2(pl.label(pl.H_FOCUS)),
            # Callout 3つ。keywords.py が find_all_after でこの順に書き換える
            #   0: Then / Now（上位キーワードを並べる。LLMを使わない）
            #   1: 分析（英語）  2: 分析（クメール語）
            callout(f"{L_THEN}\n—\n\n{L_NOW}\n—", "🔁"),
            callout(pl.PLACEHOLDER_EN, "🔍"),
            callout(pl.PLACEHOLDER_KM, "🔍"),
        ])

        # --- タイムライン ---
        await append(page_id, [divider(), h1(pl.label(pl.H_TIMELINE))])
        await make_view(
            c, page_id, ds_daily, "Timeline", "gallery",
            # 🔴 **写真を主役にする**（2026-12-17。Quick Memo と同じ作り）。
            # カードの絵は `Image` プロパティから取る。`page_cover` では
            # **設定が通っても Notion が描かない**（→ quick-notes.md §7-5）。
            #
            # ⚠️ **写真が無い記録は絵が空になる。** それで構わない
            # （2026-12-17 ユーザー判断）。文字は Title（= Summary）と
            # Date が出るので、カードとしては成立する
            configuration=gallery_card(
                p_daily, "Date", cover="property", cover_property="Image"
            ),
            filter_=mine,
            sorts=[{"property": "Date", "direction": "descending"}],
            fallback="list",
        )

        # --- 授業研究会の記録 ---
        await append(page_id, [divider(), h1(pl.label(pl.H_LESSON_STUDY))])
        await make_view(
            c, page_id, ds_lsr, "Comment levels by month", "chart",
            configuration={
                "type": "chart",
                "chart_type": "column",
                "x_axis": {
                    "type": "date",
                    "property_id": p_lsr["Date"],
                    "group_by": "month",
                    "sort": {"type": "ascending"},
                },
                "y_axis": {"aggregator": "count"},
                "stack_by": {
                    "type": "select",
                    "property_id": p_lsr["Category"],
                    "sort": {"type": "ascending"},
                },
            },
            filter_=mine,
        )

        # ⚠️ ここは授業研究の「箱」ではなく**自分のリフレクション。**
        # 箱（学校単位の会そのもの）を出していたが、先生が見たいのは
        # 自分が書いたコメントの方（2026-10-13 ユーザー判断）
        await append(page_id, [h2(pl.label(pl.H_SESSIONS))])
        await make_view(
            c, page_id, ds_lsr, "My lesson study reflections", "gallery",
            # ⚠️ **Comment_org を出す**（2026-10-26）。以前はタイトル
            # （AIが作った Summary）と Date だけで、**先生が自分の言葉を
            # カードから読めなかった。** Comment_org は原文なので
            # 「先生が入れた言語でマイページを見られる」方針に合う。
            # 英訳（Comment_eng）は分類の入力なので出さない
            configuration=gallery_card(p_lsr, "Date", "Comment_org"),
            filter_=mine,
            sorts=[{"property": "Date", "direction": "descending"}],
        )

        await append(page_id, [
            h2(pl.label(pl.H_COMPARE)),
            columns(
                [callout(pl.placeholder(), "🕰️")],
                [callout(pl.placeholder(), "🌱")],
            ),
        ])

        # --- 実践例 ---
        await append(page_id, [divider(), h1(pl.label(pl.H_PRACTICE))])
        await make_view(
            c, page_id, ds_practice, "My practices", "gallery",
            filter_=mine,
            sorts=[{"property": "Date", "direction": "descending"}],
        )


# ---------------------------------------------------------------- 親ページ

async def init_root() -> int:
    notion = get_notion()
    root = os.getenv("NOTION_V2_ROOT_PAGE_ID")
    if not root:
        print("NOTION_V2_ROOT_PAGE_ID が未設定です")
        return 1

    page = await notion.pages.create(
        parent={"type": "page_id", "page_id": root},
        icon={"type": "emoji", "emoji": "🌱"},
        properties={"title": {"title": [{"text": {"content": "Teacher Mypages"}}]}},
    )
    page_id = page["id"].replace("-", "")
    print(f"作りました: {page['url']}")
    print("\nenv/v2.local.env に貼ってください:")
    print(f"  NOTION_V2_MYPAGE_ROOT_ID={page_id}")
    print("\nそのあと作り直しが必要です:")
    print("  docker compose -f docker/v2.local.yml up -d --force-recreate app")
    return 0

# --------------------------------------------------------------------- main

async def school_names() -> Dict[str, str]:
    from v2_app.core.config import DB_SCHOOL

    return {p["id"]: _title(p, "School Name") for p in await paginate(DB_SCHOOL)}


async def ensure_school_folder(school_id: str) -> Optional[str]:
    """その学校のマイページを入れるフォルダを返す（無ければ作る）。

    ```
    Teacher Mypages          NOTION_V2_MYPAGE_ROOT_ID
    └ Lab School             ← これ
       ├ Tohei
       └ Sophea
    ```

    **学校ごとに分ける理由**（2026-10-21決定）。外部校が入ってくるので、
    先生が他校のマイページへ行けないようにする。Notion の権限は
    ページの階層に沿って降りるので、**このフォルダに招待すれば
    その学校の中だけが見える。**

    ⚠️ 場所は `School.Mypagefolder`（URL）で覚える。**タイトルで探さない。**
    学校名を変えると別のフォルダを作ってしまう。

    返すのは page id。作れなければ None。冪等。
    """
    from v2_app.core.config import DB_SCHOOL  # noqa: F401

    root = os.getenv("NOTION_V2_MYPAGE_ROOT_ID")
    if not root or not school_id:
        return None

    notion = get_notion()
    school = await notion.pages.retrieve(page_id=school_id)
    existing = _url(school, "Mypagefolder")
    if existing:
        return pl.page_id_from_url(existing) or None

    name = _title(school, "School Name") or "Unknown school"
    page = await notion.pages.create(
        parent={"type": "page_id", "page_id": root},
        icon={"type": "emoji", "emoji": "🏫"},
        properties={"title": {"title": [{"text": {"content": name}}]}},
    )
    await update_page(school_id, {"Mypagefolder": {"url": page["url"]}})
    log.info("マイページのフォルダを作った %s %s", name, page["url"])
    return page["id"]


async def ensure_by_user_id(user_id: str) -> Optional[str]:
    """その先生のマイページが無ければ作る。あれば何もしない。

    返すのは URL（作った / 既にあった）。作れなければ None。

    **所属を選んだ直後に Bot から呼ばれる**（router/menu.py）。
    先生が登録した時点でマイページが存在しないと、見に行く場所が無い。

    冪等。既に Mypage が入っていればNotionに1回も書かない。
    """
    root = os.getenv("NOTION_V2_MYPAGE_ROOT_ID")
    if not root:
        log.warning("NOTION_V2_MYPAGE_ROOT_ID が未設定。マイページを作れない")
        return None

    rows = [t for t in await teachers() if t["user_id"] == user_id]
    if not rows:
        log.info("在籍中の School Member が無い user=%s", user_id)
        return None

    teacher = rows[0]
    if teacher["mypage"]:
        return teacher["mypage"]

    # ⚠️ **学校ごとのフォルダの中に作る**（2026-10-21変更）。
    # 外部校が入ってくるので、先生が他校のマイページへ行けないようにする。
    # フォルダを作れなかった時は root に作る（マイページが無い方が困る）
    parent_id = await ensure_school_folder(teacher["school_id"]) or root

    schools = await school_names()
    notion = get_notion()
    page = await notion.pages.create(
        parent={"type": "page_id", "page_id": parent_id},
        icon={"type": "emoji", "emoji": "🌱"},
        properties={"title": {"title": [{"text": {"content": teacher["name"]}}]}},
    )
    await build(page["id"], teacher, schools.get(teacher["school_id"], ""))
    await update_page(user_id, {"Mypage": {"url": page["url"]}})
    log.info("マイページを作った %s %s", teacher["name"], page["url"])
    return page["url"]


async def refresh_header(user_id: str) -> bool:
    """マイページ先頭の「名前」「学校名」とページタイトルを最新にする。

    **設定モードで名前や学校を変えた直後に裏で呼ばれる**
    （router/menu.py ではなく apps/settings/handler.py）。

    ⚠️ ヘッダーはブロックとして書いてあるので、Notionのリレーションの
    ように自動で追従しない。名前を直しても `--rebuild` するまで
    古いままだった（2026-10-13に発覚）。

    変わっていなければ何も書かない。
    """
    rows = [t for t in await teachers() if t["user_id"] == user_id]
    if not rows:
        return False

    teacher = rows[0]
    page_id = pl.page_id_from_url(teacher["mypage"])
    if not page_id:
        return False

    schools = await school_names()
    school = schools.get(teacher["school_id"], "")

    notion = get_notion()
    res = await notion.blocks.children.list(block_id=page_id, page_size=100)
    header = pl.find_header(res.get("results", []))

    if not header:
        log.warning("ヘッダーの段落が見つからない page=%s", page_id)
        return False

    await notion.blocks.update(
        block_id=header[0],
        paragraph={"rich_text": [rt(teacher["name"], bold=True)]},
    )

    if len(header) > 1:
        await notion.blocks.update(
            block_id=header[1],
            paragraph={"rich_text": [rt(school, color="gray")]},
        )
    elif school:
        # 所属を選ばずに作られたページ。学校名の段落がまだ無い。
        # after を付けて名前のすぐ下に入れる（末尾に付くと最下部に落ちる）
        await notion.blocks.children.append(
            block_id=page_id,
            children=[para(rt(school, color="gray"))],
            after=header[0],
        )

    # ページのタイトルも先生の名前。Notionのサイドバーとリンクに出る
    await notion.pages.update(
        page_id=page_id,
        properties={"title": {"title": [{"text": {"content": teacher["name"]}}]}},
    )

    log.info("マイページのヘッダーを更新 %s / %s", teacher["name"], school)
    return True


async def run(rebuild: bool, only: Optional[int]) -> Dict[str, int]:
    root = os.getenv("NOTION_V2_MYPAGE_ROOT_ID")
    if not root:
        print("NOTION_V2_MYPAGE_ROOT_ID が未設定です。")
        print("まず親ページを作ってください:")
        print("  python project/v2_app/scripts/notion_page_create.py --init-root")
        return {"error": 1}

    notion = get_notion()
    schools = await school_names()
    rows = await teachers()

    if only is not None:
        rows = [t for t in rows if t["telegram_id"] == only]
        if not rows:
            print(f"telegram_id={only} の在籍中の先生が見つかりません")
            return {"error": 1}

    created = rebuilt = skipped = 0

    for teacher in rows:
        name = teacher["name"]
        existing = pl.page_id_from_url(teacher["mypage"])

        if existing and not rebuild:
            print(f"  skip     {name}")
            skipped += 1
            continue

        school_name = schools.get(teacher["school_id"], "")

        if existing:
            n = await clear_children(existing)
            await build(existing, teacher, school_name)
            print(f"  rebuild  {name}  （{n}ブロック削除）")
            rebuilt += 1
            continue

        page = await notion.pages.create(
            parent={"type": "page_id", "page_id": root},
            icon={"type": "emoji", "emoji": "🌱"},
            properties={"title": {"title": [{"text": {"content": name}}]}},
        )
        await build(page["id"], teacher, school_name)
        await update_page(teacher["user_id"], {"Mypage": {"url": page["url"]}})
        print(f"  create   {name}  {page['url']}")
        created += 1

    print(f"\n新規 {created} / 作り直し {rebuilt} / スキップ {skipped}")
    return {"created": created, "rebuilt": rebuilt, "skipped": skipped}


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--init-root", action="store_true", help="親ページを作る")
    parser.add_argument("--rebuild", action="store_true", help="既存ページも作り直す")
    parser.add_argument("--only", type=int, help="この telegram_id の先生だけ")
    args = parser.parse_args()

    if not NOTION_API_KEY:
        print("NOTION_V2_API_KEY が未設定")
        return 1

    if args.init_root:
        return await init_root()

    result = await run(args.rebuild, args.only)
    return 1 if result.get("error") else 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    sys.exit(asyncio.run(main()))
