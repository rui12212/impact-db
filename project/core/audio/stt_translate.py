from core.audio.audio_preprocess import preprocess_for_stt
from core.audio.stt_chunking import ms_to_ts, split_wav_to_chunks
from openai import OpenAI
import os,logging, time
from typing import Optional, Tuple, List
import requests
import mimetypes
from elevenlabs.client import ElevenLabs
from google import genai
from google.genai import types
from core.gemini_quota import check_and_increment, GeminiQuotaExceeded


STT_MODEL = os.getenv("STT_MODEL", "gemini")
TRANSLATE_MODEL = os.getenv("TRANSLATE_MODEL", "openai")

OPEN_API_KEY = os.getenv('OPENAI_API_KEY')
oai = OpenAI(api_key = OPEN_API_KEY)
logging.basicConfig(level=logging.INFO)
log = logging.getLogger('impactdb'
)


def oai_transcribe(file_path: str, description: Optional[str]=None) -> str:
    # 1 前処理（VADはまず無効で全文残す）
    # 2 30s + 1.5s overlapでチャンク化
    # 3 チャンクごとにWhisperへ
    # 4 連結（タイムスタンプもつける）

    # 1前処理
    wav = preprocess_for_stt(file_path)
    # 2チャンク化
    chunks = split_wav_to_chunks(wav, chunk_ms=30_000, overlap_ms=0)
    # 3 チャンクごとにWhisperへ
    texts = []
    for idx, (cpath, s_ms, e_ms) in  enumerate(chunks, start=1):
        with open(cpath, 'rb') as f :
          tr = oai.audio.transcriptions.create(
              model="gpt-4o-transcribe",
              file=f,
              prompt=description,
          )
        chunk_text = getattr(tr, "text", "") or ""
        # 区切りをつけて連結する場合
        # texts.append(f"[{ms_to_ts(s_ms)}-{ms_to_ts(e_ms)}] {chunk_text}")
        # 区切りなしで連結
        texts.append(f"{chunk_text}")
    
    full_text = "\n".join(texts).strip()
    return full_text #0.9


# 英訳のプロンプト（2026-12-07 全面改訂）。
#
# 🔴 **元は `'you translate khmer to clear Eng'` の1行だけだった。**
# 「訳すものが無い時」を指示していなかったため、クメール語が無いと
# **「翻訳すべきクメール語がありません」のような説明文**が返り、
# それが Notion の Memo_eng に入った（2026-12-07 実機で発生）。
#
# 🔴 **本来は英訳を1か所に集めるべき。** いま V2 の翻訳は
# ここ（OpenAI）と v2_app/core/stt_gemini.py の translate_to_en（Gemini）の
# **2経路に分かれていて、同じ指示を2か所で書いている。**
# あちらは同じ罠を2回踏んで（2026-10-26 / 2026-11-23）直したのに、
# その学びがここに反映されていなかった。**これは意図ではなく負債。**
# → 一本化は .claude/topics/v3/v3-todo.md #11
_SYSTEM_TRANSLATE_EN = """You return a teacher's classroom note in English.

Follow exactly two rules:
1. Any part that is NOT English -- usually Khmer, sometimes Japanese --
   translate it into English.
2. Any part that is already English -- copy it through unchanged.

Return nothing but the result of those two rules.
- No preamble, no explanation, no notes, no quotes, no apology.
- Never add a sentence about what you did or did not translate.
  If the whole note is already English, just copy it through (rule 2).
- Do not summarise, shorten or rephrase. Translate everything.
- Keep the original order, line breaks, and section headings
  such as [Typed] and [Voice].
"""


def oai_translate_km_to_en(text: str) -> str:
    """英語以外を英訳する。英語はそのまま残す。

    🔴 **必ず文字列を返す。** 全部英語ならルール2で素通しされ、
    同じ文が返る。失敗したら元のテキストを返す。

    ⚠️ **「訳すものが無い時に None を返す」は入れていない**（2026-12-07 判断）。
    余計な説明文が入るのが問題だったが、それはプロンプトで直った。
    None を足すと返り値が3通りになり、呼び出し元ごとに解釈を分ける
    必要が出る。**素通しで十分。**

    ⚠️ **名前に km が入っているが、クメール語専用ではない。**
    日本語が混ざることもある（V2 の打ち込みがここを通る）。
    名前は呼び出し元と揃えるために変えていない。
    """
    if not text or not text.strip():
        return text
    try:
        msgs = [
            {"role": "system", "content": _SYSTEM_TRANSLATE_EN},
            {"role": "user", "content": text},
        ]
        # ⚠️ モデルは **main 側の変更（c2dbdd55）を採る。** こちらは
        # gpt-5-mini のままプロンプトだけ直していたが、main で
        # gpt-4.1 に変える判断が後から入っている。**プロンプトの改訂と
        # モデルの選択は別の話**なので、両方残す
        r = oai.chat.completions.create(model="gpt-4.1", messages=msgs)
        return (r.choices[0].message.content or "").strip() or text
    except Exception as e:
        # ⚠️ **元のテキストを返す。** 以前は return が無く **None が返って**
        # いて、「失敗」と「訳すものが無い」が区別できなかった
        log.warning(f"OpenAI Translate failed: {e}")
        return text


def portfolio_translate_note_km_to_en(text:str,model:str) -> str:
    try:

        if "gemini" in model: 
            check_and_increment()
            GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
            client = genai.Client(api_key=GEMINI_API_KEY)
            rs = client.models.generate_content(
                model=model,
                config=types.GenerateContentConfig(
                    system_instruction="You are an excellent translator. Please return the text according to the following conditions:① Do not change anything written in English.② Translate only the parts written in Khmer into English.③ Even if parts of the text do not make sense when read as a whole, do not alter the meaning of the sentences. Do not summarize what is written.④ Return the text in the exact order of the original.",
                ),
                contents=[text]
            )
            return rs.text.strip()
        
        else:
            msgs = [
            {'role': 'system', 'content': 'You are an excellent translator. Please return the text according to the following conditions:① Do not change anything written in English.② Translate only the parts written in Khmer into English.③ Even if parts of the text do not make sense when read as a whole, do not alter the meaning of the sentences. Do not summarize what is written.④ Return the text in the exact order of the original.'},
            {'role': 'user', 'content': text}
            ]
            r= oai.chat.completions.create(model=model,messages=msgs)
            en = r.choices[0].message.content.strip()
            return en
    except Exception as e:
        log.warning(f"OpenAI Translate failed: {e}")



# common helper (HTTP Polling)
def _poll_json(
        url: str,
        headers: dict,
        *,
        interval_sec: float = 2.5,
        timeout_sec: float = 180.0,
) -> dict:
    start = time.time()
    while True:
        r = requests.get(url, headers=headers, timeout=60)
        r.raise_for_status()
        data = r.json()

        status = (data.get("status") or "").lower()
        if status in ("completed", "done"):
            return data
        if status in ("error", "failed", "cancelled","canceled"):
            raise RuntimeError(f"Polling failed: status={status}, body={data}")
        
        if time.time() - start > timeout_sec:
            raise TimeoutError(f"Polling timeout: {url}")
        
        time.sleep(interval_sec)

# 1) AssemblyAI: Khmer->Eng
ASSEMBLYAI_API_KEY = os.getenv("ASSEMBLYAI_API_KEY")

def transcribe_assemblyai_km_to_en(file_path: str) -> tuple[str, float]:
    
    if not ASSEMBLYAI_API_KEY:
        raise RuntimeError("AssemblyAI_API_KEY is not set")
    
    wav = preprocess_for_stt(file_path)
    chunks = split_wav_to_chunks(wav, chunk_ms=30_000, overlap_ms=1_500)
    headers = {"Authorization": ASSEMBLYAI_API_KEY}

    en_texts: List[str] = []
    km_texts: List[str] = []
    confs: List[float] = []

    for idx, (cpath, s_ms, e_ms) in enumerate(chunks, start=1):
        # 1:upload
        with open(cpath, "rb") as f:
            up = requests.post(
                "https://api.assemblyai.com/v2/upload",
                headers=headers,
                data=f,
                timeout=120,
            )
        up.raise_for_status()
        audio_url = up.json()["upload_url"]

        # 2:transcribe + translate in one request
        body = {
            "audio_url": audio_url,
            "language_code": "km",
            "speech_understanding": {
                "request": {
                    "translation": {
                        "target_languages": ["en"],
                        "formal": False
                    }
                }
            }
        }

        res = requests.post(
            "https://api.assemblyai.com/v2/transcript",
            headers = {**headers, "Content-Type": "application/json"},
            json=body,
            timeout=60,
        )
        res.raise_for_status()
        tid = res.json()["id"]

        tr = _poll_json(
            f"https://api.assemblyai.com/v2/transcript/{tid}",
            headers=headers,
            timeout_sec=300,
        )

        km = tr.get("text") or ""
        km_texts.append(f"[{ms_to_ts(s_ms)}-{ms_to_ts(e_ms)}] {km.strip()}")

        en = (tr.get("translated_texts") or {}).get("en") or tr.get("text") or ""
        en_texts.append(f"[{ms_to_ts(s_ms)}-{ms_to_ts(e_ms)}] {en.strip()}")

        # c = tr.get("confidence")
        # if isinstance(c, (int,float)):
        #     confs.append(float(c))
    km_full_text = "\n".join(km_texts).strip()
    en_full_text = "\n".join(en_texts).strip()
    # avg_conf = sum(confs) / len(confs) if confs else 0.0
    return km_full_text, en_full_text # avg_conf


# 2: Gladia:upload -> pre-recorded(translation=true, target=["en"]) -> poll
GLADIA_API_KEY = os.getenv("GLADIA_API_KEY")

def _guess_mime(path:str) -> str:
    mt, _ = mimetypes.guess_type(path)
    return mt or "audio/wav" #default is wav, since the chunk is wav

def _raise_with_body(r: requests.Response, label: str) -> None:
    try:
        r.raise_for_status()
    except requests.HTTPError as e:
        body = ""
        try:
            body = r.text
        except Exception:
            body = "<failed to read body>"
        raise RuntimeError(f"{label} failed: {e} / status={r.status_code} / body={body}") from e

def transcribe_gladia_km_to_en(file_path: str) -> tuple[str, float]:
    
    if not GLADIA_API_KEY:
        raise RuntimeError("GLADIA_API_KEY is not set")
    
    wav = preprocess_for_stt(file_path)
    chunks = split_wav_to_chunks(wav, chunk_ms=30_000, overlap_ms=1_500)

    headers = {"x-gladia-key":GLADIA_API_KEY,
               "accept":"application/json",
    }
    
    km_texts: List[str] = []
    en_texts: List[str] = []

    for idx, (cpath, s_ms, e_ms) in enumerate(chunks, start=1):
        # 0: zero byte check
        size = os.path.getsize(cpath)
        if size <= 0:
            raise RuntimeError(f"Chunk file is empty: {cpath}")

        filename = os.path.basename(cpath)
        if not filename.lower().endswith(".wav"):
            filename = filename + ".wav"

        # 1 upload (multipart/form-data)
        with open(cpath, "rb") as f:
            up = requests.post(
                "https://api.gladia.io/v2/upload",
                headers=headers,
                files={"audio": (filename, f, "audio/wav")},
                timeout=120,
            )

        up.raise_for_status()

        # Check the Error from the body
        if up.status_code != 200:
            _raise_with_body(up, "Gladia upload")

        audio_url = up.json()["audio_url"]
        if not audio_url:
            raise RuntimeError(f"Upload response missing audio_url: {up.text}")

        # 2 start pre-recorded job (translation enabled)
        body = {
            "audio_url": audio_url,
            "language_config": {
                "languages": ["km"],
                "code_switching": False
            },
            "translation": True,
            "translation_config": {
                "model": "base",
                "target_languages": ["en"],
                "context_adaptation": False,
                "informal": False,
            },
            "diarization": False,
            "subtitles": False,
        }
        
        job = requests.post(
            "https://api.gladia.io/v2/pre-recorded",
            headers={**headers, "Content-Type": "application/json"},
            json=body,
            timeout=60,
        )

        job.raise_for_status()

        # check the job response & Error
        if job.status_code not in (200,201):
            _raise_with_body(job, "Gladia pre-recorded init")

        job_id = job.json()["id"]
        if not job_id:
            raise RuntimeError(f"Pre-recorded init response missing id: {job.text}")

        result_url = f"https://api.gladia.io/v2/pre-recorded/{job_id}"

        # 3 poll result
        data = _poll_json(result_url, headers=headers, timeout_sec=300)

        # Km_sst
        km = ""
        try:
            km = (
              data.get("result", {})
              .get("transcription", {})
              .get("full_transcript", "")
            ) or ""
        except Exception:
            km = ""
    
        # Eng_translation result location (per API reference)
        en = ""
        try:
            en = (
                data.get("result", {})
                .get("translation", {})
                .get("results", [{}])[0]
                .get("full_transcript", "")
            ) or ""
        except Exception:
            en = ""

        km = km.strip()
        en = en.strip()
        
        # fallback: transcription full_transcript
        if not en:
            en = km
        
        km_texts.append(f"[{ms_to_ts(s_ms)}-{ms_to_ts(e_ms)}] {km}")
        en_texts.append(f"[{ms_to_ts(s_ms)}-{ms_to_ts(e_ms)}] {en}")
    
    km_full_text = "\n".join(km_texts).strip()
    en_full_text = "\n".join(en_texts).strip()
    return km_full_text, en_full_text, # 0.0

# 3 ElevenLabs Speech Translation SDK: Khmer -> Eng
ELEVENLABS_API_KEY = os.getenv("ELEVENLABS_API_KEY")
eleven = ElevenLabs(api_key=ELEVENLABS_API_KEY)

def transcribe_elevenlabs_km(file_path: str) -> str:
    if not ELEVENLABS_API_KEY:
        raise RuntimeError("ELEVENLABS_API_KEY is not set")
    
    # 1 preprocess
    wav = preprocess_for_stt(file_path)
    chunks = split_wav_to_chunks(wav, chunk_ms=30_000, overlap_ms=1_500)

    # 2 STT of each chunk
    texts = []
    # probs = []

    for idx, (cpath, s_ms, e_ms) in enumerate(chunks, start=1):
        with open(cpath, "rb") as f:
            tr = eleven.speech_to_text.convert(
                file=f,
                model_id="scribe_v1",
                language_code="khm",
                diarize=False,
                tag_audio_events=False,
            )
        
        chunk_text = getattr(tr, "text", None) or (tr.get("text") if isinstance(tr, dict) else "") or ""
        texts.append(f"[{ms_to_ts(s_ms)}-{ms_to_ts(e_ms)}] {chunk_text.strip()}")
        
        # lp = getattr(tr, "language_probability", None) or (tr.get("language_probability") if isinstance(tr, dict) else None)
        # if isinstance(lp, (int, float)):
        #     probs.append(float(lp))
    
    km_full_text = "\n".join(texts).strip()
    # avg_prob = sum(probs) / len(probs) if probs else 0.0
    return km_full_text # avg_prob


def transcribe_gemini_km(file_path: str) -> str:
    check_and_increment()
    GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
    if not GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY is not set")

    client = genai.Client(api_key=GEMINI_API_KEY)
    
    wav = preprocess_for_stt(file_path)
    chunks = split_wav_to_chunks(wav, chunk_ms=30_000, overlap_ms=1_500)

    texts :List[str] = []
    for idx, (cpath, s_ms, e_ms) in enumerate(chunks, start=1):
        with open(cpath, "rb") as f:
            audio_data=f.read()
            tr = client.models.generate_content(
                model="gemini-2.5-pro", 
                contents=[
                    "Please transcribe the content of this audio verbatim in the language spoken (Khmer). Translation is not required.",
                    # client.files.upload(file=f),
                    {
                        "inline_data": {
                            "data": audio_data,
                            "mime_type": "audio/wav"
                        }
                    }
                ]
            )
        chunk_text = getattr(tr, "text", "")
        texts.append(f"[{ms_to_ts(s_ms)}-{ms_to_ts(e_ms)}] {chunk_text}")
    
    full_text = "\n".join(texts).strip()
    return full_text

def translate_gemini_km_to_en(km_text: str) -> str:
    check_and_increment()
    GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
    if not GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY is not set")
    try:
      client = genai.Client(api_key=GEMINI_API_KEY)
      rs = client.models.generate_content(
          model="gemini-2.5-pro",
          config=types.GenerateContentConfig(
            system_instruction="You are an advanced Cambodian interpreter. Please translate the given text in to accurate English. Return str",
          ),
          contents=[km_text]
          )
      en = rs.text.strip()
      return en
    except Exception as e:
        log.warning(f"Gemini Translate failed: {e}")

def detect_language(file_path: str, model_name: str = "gemini") -> str:
    """
    音声ファイルの言語を検出する（最初のチャンクで判定）

    Args:
        file_path: 音声ファイルのパス
        model_name: 使用するモデル ("gemini", "oai")

    Returns:
        "km" (Khmer) または "en" (English)
    """
    wav = preprocess_for_stt(file_path)
    chunks = split_wav_to_chunks(wav, chunk_ms=30_000, overlap_ms=1_500)

    if not chunks:
        log.warning("No chunks available for language detection, defaulting to 'km'")
        return "km"

    # 最初のチャンクのみ使用
    first_chunk_path, _, _ = chunks[0]

    if model_name == "gemini":
        check_and_increment()
        GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
        if not GEMINI_API_KEY:
            raise RuntimeError("GEMINI_API_KEY is not set")

        client = genai.Client(api_key=GEMINI_API_KEY)

        with open(first_chunk_path, "rb") as f:
            audio_data = f.read()
            response = client.models.generate_content(
                model="gemini-2.5-pro",
                contents=[
                    "Listen to this audio and identify the language. "
                    "Reply with ONLY 'km' if the language is Khmer/Cambodian, "
                    "or 'en' if the language is English. "
                    "Do not include any other text.",
                    {
                        "inline_data": {
                            "data": audio_data,
                            "mime_type": "audio/wav"
                        }
                    }
                ]
            )

        detected = getattr(response, "text", "").strip().lower()
        if detected in ("km", "en"):
            log.info(f"Language detected: {detected}")
            return detected
        else:
            log.warning(f"Unexpected language detection result: {detected}, defaulting to 'km'")
            return "km"

    elif model_name == "oai":
        # OpenAI Whisper の言語検出
        with open(first_chunk_path, 'rb') as f:
            tr = oai.audio.transcriptions.create(
                model="gpt-4o-transcribe",
                file=f,
                prompt="Detect the language of this audio."
            )
        # Whisperは言語を自動検出するが、明示的な言語コードは返さない
        # テキスト内容から推測する簡易実装
        text = getattr(tr, "text", "") or ""
        # Khmer文字が含まれていればKhmer
        if any('\u1780' <= c <= '\u17FF' for c in text):
            log.info("Language detected: km (Khmer script found)")
            return "km"
        else:
            log.info("Language detected: en (no Khmer script found)")
            return "en"

    else:
        log.warning(f"Unsupported model for language detection: {model_name}, defaulting to 'km'")
        return "km"


def transcribe_gemini_en(file_path: str) -> str:
    """
    英語音声の文字起こし（Gemini使用）
    チャンク分割・タイムスタンプ付き
    """
    check_and_increment()
    GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
    if not GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY is not set")

    client = genai.Client(api_key=GEMINI_API_KEY)

    wav = preprocess_for_stt(file_path)
    chunks = split_wav_to_chunks(wav, chunk_ms=30_000, overlap_ms=1_500)

    texts: List[str] = []
    for idx, (cpath, s_ms, e_ms) in enumerate(chunks, start=1):
        with open(cpath, "rb") as f:
            audio_data = f.read()
            tr = client.models.generate_content(
                model="gemini-2.5-pro",
                contents=[
                    "Please transcribe the content of this audio verbatim in English.",
                    {
                        "inline_data": {
                            "data": audio_data,
                            "mime_type": "audio/wav"
                        }
                    }
                ]
            )
        chunk_text = getattr(tr, "text", "")
        texts.append(f"[{ms_to_ts(s_ms)}-{ms_to_ts(e_ms)}] {chunk_text}")

    full_text = "\n".join(texts).strip()
    return full_text

def decide_transcribe_model(
    file_path: str,
    model_name: str = None,
    stt_model: str = None,
    translate_model: str = None
) -> tuple[str, str]:

    stt_model = stt_model or model_name or STT_MODEL
    translate_model = translate_model or TRANSLATE_MODEL

    log.info(f"STT model: {stt_model} | Translate model: {translate_model}")

    try:
        #Transcribe
        if stt_model == "assemblyai":
            return transcribe_assemblyai_km_to_en(file_path)

        if stt_model == "gladia":
            return transcribe_gladia_km_to_en(file_path)

        if stt_model == "oai":
            stt_km = oai_transcribe(file_path)

        elif stt_model == "elevenlabs":
            stt_km = transcribe_elevenlabs_km(file_path)

        elif stt_model == "gemini":
            stt_km = transcribe_gemini_km(file_path)

        else:
            log.warning(f"Unknown STT model: {stt_model}")
            return "No Khmer", "No Eng"

        #Translation
        if translate_model == "gemini":
            translated_en = translate_gemini_km_to_en(stt_km)
        else:  
            translated_en = oai_translate_km_to_en(stt_km)

        return stt_km, translated_en

    except Exception as e:
        raise RuntimeError(f"STT & Translation failed: {e}")


# def decide_transcribe_model(file_path: str, model_name: str = None, stt_model: str = None, translate_model: str = None) -> tuple[str, str]:

#     stt_model = stt_model or model_name or STT_MODEL
#     translate_model = translate_model or TRANSLATE_MODEL

#     log.info(f"stt model:{stt_model} | translate model:{translate_model}")

#     try:
#       if stt_model == "oai":
#           stt_km =  oai_transcribe(file_path)
#           translated_to_en = oai_translate_km_to_en(stt_km)
#           return stt_km, translated_to_en
      
#       if stt_model == "assemblyai":
#          stt_km, translated_en_text = transcribe_assemblyai_km_to_en(file_path)
#          return stt_km, translated_en_text

#       if stt_model == "gladia":
#           stt_km, translated_en_text = transcribe_gladia_km_to_en(file_path)
#           return stt_km, translated_en_text
    
#       if stt_model == "elevenlabs":
#           stt_km = transcribe_elevenlabs_km(file_path)
#           translated_to_en = oai_translate_km_to_en(stt_km)
#           return stt_km, translated_to_en
      
#       if stt_model == "gemini":
#           stt_km = transcribe_gemini_km(file_path)
#           translated_to_en = oai_translate_km_to_en(stt_km)
#           return stt_km, translated_to_en
          
#       return "No Khmer", "No Eng"
    

      
    
#     except Exception as e:
#         raise RuntimeError(f"STT&Translation failed: {e}")
    


