"""LLM が落ちていた期間の記録を埋め直す。

  # 下見（**何も書かない**）
  docker compose -f docker/v2.prod.yml exec app \
      python project/v2_app/scripts/backfill_ai_fields.py

  # 実行
  docker compose -f docker/v2.prod.yml exec app \
      python project/v2_app/scripts/backfill_ai_fields.py --yes

  # 期間を変える
  … backfill_ai_fields.py --since 2026-12-11 --until 2026-12-17

**なぜ要るか**（2026-12-11〜12-17 の障害）
`gpt-5-mini` が OpenAI 側で停止し（API shutdown 2026-12-11）、
LLM の呼び出しが全部 `model_not_found` の 404 になった。
🔴 **失敗は base.py の try/except に握りつぶされ、保存は続いた。**
記録は残っているが **AI が埋める項目だけが欠けている。**

**Daily Learning**
  Summary / Title … 🔴 **空ではない。** make_summary が例外を拾って
                     **本文の先頭30文字を返す**（summarize.py の fallback）。
                     「埋まって見える」ので、空判定では見落とす
  Keywords        … 空
  Subject         … 空（before_save の pick_subject が落ちた）

**Lesson Study Reflection**
  Category        … 空。🔴 **8分類の LLM 補正は `OPENAI_LLM_MODEL` を
                     V2 と共有している**（categorizer.py:14）。だから
                     同じ停止で一緒に落ちた。
                     10月12件・11月12件は空0件、12月だけ7件空 → 原因は確定

**Quick Memo は対象外。** 英訳が `gpt-4.1`（別経路）を通っていたため無傷。
空の `Memo_eng` は写真だけのメモで、訳す元が無いだけだった
（「本文があるのに英訳が空」は0件、「音声があるのに文字起こしが空」も0件）。

⚠️ **weekly バッチより先に流すこと。** `batch/keywords.py` は各記録の
`Keywords` を数えるだけなので、空のまま weekly を回すと
**その期間が無かったことになったマイページが確定する。**

⚠️ **本番のコンテナの中で動かす。** dev から動かすと
「Notion は本番・OpenAI は dev」という混線になる。

🔴 **欠けている項目だけを作り直す。** 3項目まとめて呼ぶと、
1つ欠けただけの記録で LLM を3回叩くことになる（2026-12-17 指摘）。
"""

from __future__ import annotations

import argparse
import asyncio
import logging
from typing import Any, Dict, List, Optional

log = logging.getLogger("impactdb.v2")

# 直すのはこれだけ。**他のプロパティには触らない**
DAILY_PROPS = ("Summary", "Keywords", "Subject")
LS_PROPS = ("Category", "Comment_eng")


def _plain(prop: Optional[dict]) -> str:
    """title / rich_text を素の文字列にする。"""
    if not prop:
        return ""
    items = prop.get(prop.get("type")) or []
    return "".join(x.get("plain_text", "") for x in items).strip()


def _summary_is_broken(summary: str, note: str) -> bool:
    """Summary を作り直すべきか。**2通りの壊れ方がある。**

    ① **fallback のまま**（LLM が落ちていた期間）
       🔴 空かどうかでは判定できない。fallback は文字列を返すので、
       Notion 上は埋まって見える。`summarize.make_summary` の
       `fallback = (body[:30] or "(untitled)")` と**同じ式**で突き合わせる。

    ② 🔴 **本文と違う言語で書かれている**（2026-12-17 追加）
       `aaa` / `today excited` という英語の本文に対して
       **ベンガル語・韓国語・中国語**の見出しが作られ、本番に3件入った。
       文字体系を比べれば LLM を使わずに見抜ける（`lang.adds_script`）。

    ⚠️ ここを緩めると、**正しく付いている要約まで作り直す**ことになる。
    だから `shares_script` は、どちらかが数字・記号だけなら True を返す。
    """
    from v2_app.core import lang

    if not summary:
        return True
    if summary == "(untitled)":
        return True
    if bool(note) and summary == note[:30]:
        return True
    return bool(note) and lang.adds_script(summary, note)


async def _records(db_id: str, since: str, until: Optional[str]) -> List[dict]:
    """期間で絞って全件取る。

    ⚠️ **`notion.databases.retrieve` で data_source_id を引かない。**
    notion-client 2.5.0 の既定は Notion-Version 2022-06-28 で、
    応答に `data_sources` が入らない（`KeyError: 'data_sources'`）。
    既存のバッチと同じ `query_database` に合わせる。

    ⚠️ **日付が無い記録は取れない。** `Date` で絞るため。
    Lesson Study Reflection に Date が空の記録が2件あり、
    Category も空だが**ここからは漏れる**（2026-12-17 時点・未対応）。
    """
    from v2_app.core.notion_client import query_database

    date: Dict[str, Any] = {"on_or_after": since}
    if until:
        date["on_or_before"] = until

    rows: List[dict] = []
    cursor = None
    while True:
        res = await query_database(
            db_id,
            filter={"property": "Date", "date": date},
            sorts=[{"property": "Date", "direction": "ascending"}],
            page_size=100,
            **({"start_cursor": cursor} if cursor else {}),
        )
        rows += res.get("results", [])
        if not res.get("has_more"):
            return rows
        cursor = res["next_cursor"]



class Tally:
    """数えるだけの入れ物。"""

    def __init__(self) -> None:
        self.fixed = self.skipped = self.failed = self.calls = 0

    def line(self, label: str, wrote: bool) -> str:
        return (f"{label}: {'書き込んだ' if wrote else '書き込む予定'} {self.fixed}件 / "
                f"手を付けない {self.skipped}件 / 失敗 {self.failed}件 / "
                f"LLM 呼び出し {self.calls}回")


# ------------------------------------------------- Daily Learning

async def fix_daily(notion, args, tally: Tally) -> None:
    """Summary / Keywords / Subject の欠けを埋める。"""
    from v2_app.apps.reflection.schema import DB_ID, FIELDS
    from v2_app.core import summarize

    rows = await _records(DB_ID, args.since, args.until)
    print(f"\n=== Daily Learning: {args.since} 以降 {len(rows)}件 ===")

    for pg in rows:
        props = pg["properties"]
        note = _plain(props.get("Note"))
        summary = _plain(props.get("Summary"))
        keywords = props.get("Keywords", {}).get("multi_select") or []
        subject = _plain(props.get("Subject"))

        need = []
        if _summary_is_broken(summary, note):
            need.append("Summary")
        if not keywords:
            need.append("Keywords")
        if not subject:
            need.append("Subject")

        if not need:
            tally.skipped += 1
            continue
        if not note:
            # 本文が無ければ作りようがない（音声だけで文字起こしも空、など）
            print(f"  ⏭  {pg['id'][:8]} 本文が空なので飛ばす")
            tally.skipped += 1
            continue

        # --- 欠けているものだけ作る ---
        values: Dict[str, Any] = {}
        try:
            if "Summary" in need:
                # make_summary は filled から本文を取る（_main_text）。
                # 保存時と同じ経路を通すため note だけ入れて渡す
                values["summary"] = await summarize.make_summary(
                    FIELDS, {"note": note}
                )
                tally.calls += 1
            if "Keywords" in need:
                values["keywords"] = await summarize.make_keywords(note)
                tally.calls += 1
            if "Subject" in need:
                got = await summarize.pick_subject(note)
                tally.calls += 1
                if got:
                    values["subject"] = got
        except Exception as e:
            print(f"  🔴 {pg['id'][:8]} 作り直しに失敗: {e}")
            tally.failed += 1
            continue

        await _write(notion, pg, FIELDS, values, DAILY_PROPS, need, args, tally,
                     show=(("summary", "Summary "), ("keywords", "Keywords"),
                           ("subject", "Subject ")))


# ------------------------------------------- Lesson Study Reflection

async def fix_lesson_study(notion, args, tally: Tally) -> None:
    """Category の欠けを埋める。

    🔴 **handler.before_save と同じ順序を再現する。**
      ① Comment_eng があればそれを分類の入力にする
      ② 無ければ、全部英語なら原文そのまま／でなければ英訳してから
      ③ categorize(original, text_en=analysis)

    ⚠️ 英訳は `lang.guess_from_text` で先に判定する。**文字種を数えるだけで
    LLM を使わない**ので、英語の記録では呼び出しが増えない。
    """
    import asyncio as _asyncio

    from v2_app.apps.lesson_study.schema import DB_ID, FIELDS
    from v2_app.core import categorize, lang, stt_gemini

    rows = await _records(DB_ID, args.since, args.until)
    print(f"\n=== Lesson Study Reflection: {args.since} 以降 {len(rows)}件 ===")

    for pg in rows:
        props = pg["properties"]
        original = _plain(props.get("Comment_org"))
        analysis = _plain(props.get("Comment_eng"))
        category = (props.get("Category", {}) or {}).get("select")

        if category:
            tally.skipped += 1
            continue
        if not original and not analysis:
            print(f"  ⏭  {pg['id'][:8]} コメントが空なので飛ばす")
            tally.skipped += 1
            continue

        need = ["Category"]
        values: Dict[str, Any] = {}
        try:
            if not analysis:
                need.append("Comment_eng")
                if lang.guess_from_text(original) == "en":
                    analysis = original          # LLM を呼ばない
                else:
                    analysis = await _asyncio.to_thread(
                        stt_gemini.translate_to_en, original
                    ) or original
                    tally.calls += 1
                values["comment_eng"] = analysis

            label = await categorize.categorize(original, text_en=analysis)
            tally.calls += 1
        except Exception as e:
            print(f"  🔴 {pg['id'][:8]} 分類に失敗: {e}")
            tally.failed += 1
            continue

        if not label:
            # 確信度が MIN_CONFIDENCE 未満なら categorize は None を返す。
            # **空のままにするのが正しい**（誤った分類が付くよりアドミンが気づける）
            print(f"  ⏭  {pg['id'][:8]} 分類できなかった（確信度が低い）")
            tally.skipped += 1
            continue
        values["category"] = label

        await _write(notion, pg, FIELDS, values, LS_PROPS, need, args, tally,
                     show=(("category", "Category   "),
                           ("comment_eng", "Comment_eng")))


# ------------------------------------------------------------- 書き込み

async def _write(notion, pg, fields, values, allowed, need, args, tally, *, show):
    """作った値を書き戻す。**allowed に挙げたプロパティ以外は触らない。**"""
    from v2_app.core import flow

    # filled に入れた key のぶんだけ props ができる。
    # ⚠️ Note も Date も Teacher もそのまま
    payload = flow.to_notion_props(fields, values)
    payload = {k: v for k, v in payload.items() if k in allowed}
    if not payload:
        tally.skipped += 1
        return

    print(f"  {'✏️ ' if args.yes else '→ '}{pg['id'][:8]} 欠け={','.join(need)}")
    for key, label in show:
        if key in values:
            print(f"       {label}: {str(values[key])[:70]}")

    if not args.yes:
        tally.fixed += 1
        return
    try:
        await notion.pages.update(page_id=pg["id"], properties=payload)
        tally.fixed += 1
    except Exception as e:
        print(f"  🔴 {pg['id'][:8]} 書き込みに失敗: {e}")
        tally.failed += 1


# ---------------------------------------------------------------- main

async def main() -> int:
    from v2_app.core.notion_client import get_notion

    parser = argparse.ArgumentParser()
    parser.add_argument("--since", default="2026-12-11")
    parser.add_argument("--until", default=None)
    parser.add_argument(
        "--only", choices=("daily", "lesson_study"),
        help="片方だけ流す。既定は両方",
    )
    parser.add_argument(
        "--yes", action="store_true",
        help="🔴 これを付けた時だけ Notion に書き込む",
    )
    args = parser.parse_args()

    if not args.yes:
        print("🔴 下見です。書き込みません（実行するには --yes）")

    notion = get_notion()
    totals = []

    if args.only in (None, "daily"):
        t = Tally()
        await fix_daily(notion, args, t)
        totals.append(("Daily Learning         ", t))

    if args.only in (None, "lesson_study"):
        t = Tally()
        await fix_lesson_study(notion, args, t)
        totals.append(("Lesson Study Reflection", t))

    print()
    for label, t in totals:
        print("  " + t.line(label, args.yes))
    if not args.yes:
        print("\n実行するには --yes を付ける")
    return 1 if any(t.failed for _, t in totals) else 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    raise SystemExit(asyncio.run(main()))
