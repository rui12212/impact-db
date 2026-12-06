"""Quick Memo。Notion の Quick Memo DB に書く。

授業中に写真・音声・動画・文字を放り込む箱。**Bot は会話しない。**
→ .claude/topics/v3/quick-notes.md

⚠️ **必須項目はゼロ。空のレコードも許可する**（2026-12-01 判断）。
   先生に自由に放り込ませるのが目的で、煩わしさを極限まで無くしたい。
   空が増えすぎたと分かった時点で対応する。

🔴 **`source` を "ai" にしてはいけない。** base._save_background は
   source="ai" の項目が1つでもあると make_summary と make_keywords を
   呼ぶ。このモードには Summary も Keywords も無いので、
   **LLM を2回無駄に叩いて結果を捨てる。**
   英訳は handler.before_save の中で入れる。
"""
from __future__ import annotations

from typing import Any, Dict, List

from v2_app.core.config import DB_MEMO

DB_ID = DB_MEMO

# menu.pyでNow you are on --と送るため
OPENING: Dict[str, str] = {
    "en": "Send photos, voice or text. Press Finish when you are done.",
    # 仮訳（開発側）。§11 の対照表が届いたら差し替える
    "km": "សូមផ្ញើរូបថត សំឡេង ឬអត្ថបទ។ ចុច Finish ពេលរួចរាល់។",
}

FIELDS: List[Dict[str, Any]] = [
    # ⚠️ required は全部 False。質問もしないので question は持たない
    {
        "key": "title",
        "label": "Title",
        "source": "ask",
        "required": False,
        "notion_prop": "Title",
        "notion_type": "title",
    },
    {
        # 🔴 保存時に組み立てる（handler.before_save）。
        # 届いた順に追記してはいけない。文字起こしは数十秒かかるので、
        # その間に打ったものが先頭に来て**順序が逆転する**
        "key": "memo_org",
        "label": "Memo",
        "source": "ask",
        "required": False,
        "notion_prop": "Memo_org",
        "notion_type": "rich_text",
    },
    {
        # 打ち込みと caption だけ。届くたびに足す
        "key": "text_org",
        "label": "Typed",
        "source": "ask",
        "required": False,
        "notion_prop": "Text_org",
        "notion_type": "rich_text",
    },
    {
        # 🔴 base._transcribe_later が _append_if_present でここに足す。
        # キー名を変えると**文字起こしが静かに捨てられる**（N-5 と同じ事故）
        "key": "audio_stt_org",
        "label": "Voice",
        "source": "ask",
        "required": False,
        "notion_prop": "Audio_stt_org",
        "notion_type": "rich_text",
    },
    {
        # 🔴 memo_org の英訳。handler.before_save で入れる。
        # base が渡してくる translated_en（音声の分だけ）は使わない。
        # あれを使うと**打ち込み分が欠けた英語**になる
        "key": "memo_eng",
        "label": "Memo (English)",
        "source": "ask",
        "required": False,
        "notion_prop": "Memo_eng",
        "notion_type": "rich_text",
    },
    {
        "key": "date", "source": "auto", "notion_prop": "Date", "notion_type": "date"
    },
    {
        "key": "teacher",
        "source": "auto",
        "notion_prop": "Teacher",
        "notion_type": "relation",
    },
    {
        "key": "school",
        "source": "auto",
        "notion_prop": "School",
        "notion_type": "relation",
    },
    {
        "key": "external_id",
        "source": "auto",
        "notion_prop": "ExternalID",
        "notion_type": "rich_text",
    },
    {
        "key": "image",
        "source": "media",
        "media_kind": "photo",
        "notion_prop": "Image",
        "notion_type": "files",
    },
    {
        "key": "video",
        "source": "media",
        "media_kind": "video",
        "notion_prop": "Video",
        "notion_type": "files",
    },
    {
        "key": "audio",
        "source": "media",
        "media_kind": "voice",
        "notion_prop": "Audio",
        "notion_type": "files",
    },
    {
        "key": "files",
        "source": "media",
        "media_kind": "document",
        "notion_prop": "Files",
        "notion_type": "files",
    },
]
