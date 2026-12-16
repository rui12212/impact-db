"""言語コードの扱いを1箇所にまとめる。

→ modify/2026-10-20-japanese-input-language-design.md

**使うのは音声の言語判定の結果を扱うとき。**
`stt.detect_lang()` が返したコードを正規化し、プロンプトに渡す
言語名に変換する。

⚠️ **先生ごとに言語を保存しない**（2026-10-21決定）。

    Telegram の送信メッセージ   英語＋クメール語で**固定**（先方決定 1-16）
    打ち込んだ文               そのまま保存する。言語を見ない
    音声                      **中身から判定する**
    8分類                     何語であれ英訳を渡す
    AIサマリー                 **記録と同じ言語で書く**（先方決定 1-15）

    → どこにも「保存した言語」が要らないので、`User.Language` を持たない。
      持たなくて済むものを持つと、設定画面と運用がそのぶん増える。
"""

from __future__ import annotations

import logging
import re
from typing import Optional

log = logging.getLogger("impactdb.v2")

# 対応する言語。ここに無いものは既定に落とす
SUPPORTED = ("km", "en", "ja")
DEFAULT = "km"

# プロンプトに渡す言語名。LLMには英語で指示する
NAMES = {
    "km": "Khmer",
    "en": "English",
    "ja": "Japanese",
}

def normalize(value: Optional[str]) -> str:
    """'ja-JP' や 'JA' を 'ja' にする。対応外なら空。

    LLMが 'Japanese' や 'ja-JP' のような形で返してくることがあるので、
    判定結果はここを通してから使う。
    """
    if not value:
        return ""

    text = value.strip().lower()

    # 言語名で返ってきた場合（'Khmer' / 'japanese' など）
    for code, english in NAMES.items():
        if text == english.lower():
            return code

    code = text.replace("_", "-").split("-")[0]
    return code if code in SUPPORTED else ""


def name(lang: Optional[str]) -> str:
    """プロンプトに入れる言語名。'Khmer' / 'English' / 'Japanese'"""
    return NAMES.get(normalize(lang) or DEFAULT, NAMES[DEFAULT])


# 文字の範囲で言語を見分ける。
#   クメール文字      U+1780–U+17FF
#   ひらがな          U+3040–U+309F
#   カタカナ          U+30A0–U+30FF
#   漢字（CJK統合）    U+4E00–U+9FFF
_KM = re.compile(r"[ក-៿]")
_JA = re.compile(r"[぀-ゟ゠-ヿ]")
_CJK = re.compile(r"[一-鿿]")


def guess_from_text(text: str) -> str:
    """書かれている文字から言語を見分ける。'km' / 'ja' / 'en'。

    **LLMを使わない。** AIサマリーを「記録と同じ言語」で書くために、
    記録の文字を数えるだけ（2026-10-21決定）。

    ⚠️ ひらがな・カタカナが無い漢字だけの文は中国語と区別できないが、
    この用途では問題にならない（先生は日本語かクメール語か英語で書く）。

    判定できなければ英語とみなす。英語なら英訳のままで出せばよく、
    外した時の害が小さい。
    """
    if not text:
        return "en"

    km = len(_KM.findall(text))
    ja = len(_JA.findall(text)) + len(_CJK.findall(text))

    if km == 0 and ja == 0:
        return "en"
    return "km" if km >= ja else "ja"


# タイ文字 U+0E00–U+0E7F。
# 🔴 **クメール文字（U+1780–U+17FF）とは範囲が重ならない。** だから
# 「タイ文字が出た＝クメール語ではない」を文字だけで確実に言える
_THAI = re.compile(r"[฀-๿]")


def looks_unsupported(text: str) -> bool:
    """対応していない文字体系が混ざっているか（2026-12-07追加）。

    先生が話すのは **km / ja / en の3つだけ**（SUPPORTED）。
    それ以外の文字が出たら**文字起こしの誤認**なので、やり直す根拠になる。

    🔴 **実際に起きた**: クメール語の音声が**タイ語として起こされていた。**
    件数は多くないが、誤認すると英訳もタイ語からの訳になるため、
    記録が丸ごと別の内容になる。

    ⚠️ **なぜ事前に防げないか。** 動いているプロバイダは ElevenLabs Scribe で、
    `language_code` は**1言語しか取らない。** 「km か ja か en のどれか」
    という指定が API の形として存在しないので、**事後に見て直すしかない。**
    （Gemini 側はプロンプトで3言語を明記できる → V3）

    ⚠️ いま見ているのはタイ文字だけ。他の誤認が出たらここに足す。
    **判定を増やす時はここ1か所。**
    """
    if not text:
        return False
    return bool(_THAI.search(text))


# 文字体系の見分け（2026-12-17追加）。
# ⚠️ **かなと漢字は1つの組にする。** 漢字だけの日本語（「学習記録」など）と
# かな混じりの日本語を**別物と判定してしまう**ため。
# その代わり「日本語の本文に中国語の見出し」は見抜けない。
# 🔴 **誤検知で正しい見出しを作り直す方が害が大きい**ので、こちらを採る。
_SCRIPTS = {
    "latin":      re.compile(r"[A-Za-z]"),
    "cjk":        re.compile(r"[぀-ヿ一-鿿]"),
    "khmer":      re.compile(r"[ក-៿]"),
    "hangul":     re.compile(r"[가-힯]"),
    "thai":       re.compile(r"[฀-๿]"),
    "bengali":    re.compile(r"[ঀ-৿]"),
    "devanagari": re.compile(r"[ऀ-ॿ]"),
    "arabic":     re.compile(r"[؀-ۿ]"),
    "cyrillic":   re.compile(r"[Ѐ-ӿ]"),
}


def scripts(text: str) -> set:
    """その文に出てくる文字体系の名前。数字と記号だけなら空。"""
    return {name for name, rx in _SCRIPTS.items() if rx.search(text or "")}


def adds_script(text: str, source: str) -> bool:
    """`text` が `source` に無い文字体系を持ち込んでいるか（2026-12-17追加）。

    🔴 **使い所: LLM が「入力と同じ言語で返す」を守ったかの検算。**
    2026-12-17、`aaa` / `today excited` という英語の本文に対して
    **ベンガル語・韓国語・中国語**の見出しが作られ、本番に3件入った。
    文字体系を比べるだけで、LLM を使わずに見抜ける。

    🔴 **「共有しているか」で見てはいけない。** 見出しは本文の単語を
    そのまま拾うので、`AAA / অনুশীলন` のように**ラテン文字を含んだまま
    別の文字体系が混ざる。** 共有を条件にすると、これが素通りする
    （2026-12-17 に実際にすり抜けた）。

    ⚠️ **ラテン文字が増えるのは許す。** 先生は固有名詞や教科名を
    英語で書くので（`Math / ការបង្រៀន`）、ラテン文字の追加を
    不一致と呼ぶと**正しい見出しを壊す。**

    ⚠️ **source が数字・記号だけなら False。** 比べようがないものを
    「不一致」と呼ばない。
    """
    src = scripts(source)
    if not src:
        return False
    return bool(scripts(text) - src - {"latin"})
