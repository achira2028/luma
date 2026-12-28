"""Subtitle translators (Gemini Cloud & Local Ollama) with debounce, fuzzy matching, rolling context & cache."""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from collections import OrderedDict, deque
from difflib import SequenceMatcher
from pathlib import Path
from typing import Deque, Dict, List, Optional, Tuple

from dotenv import dotenv_values, load_dotenv, set_key
from google import genai
from google.genai import types


def get_app_dir() -> Path:
    """Return the directory containing the .exe (when frozen) or source files."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def get_env_path() -> Path:
    """Return the .env file path next to the executable or project root."""
    return get_app_dir() / ".env"


def save_api_key(api_key: str, env_path: Optional[str] = None) -> Path:
    """Save GEMINI_API_KEY into .env next to the app and return the file path."""
    target = Path(env_path) if env_path else get_env_path()
    if not target.exists():
        target.write_text("", encoding="utf-8")
    set_key(str(target), "GEMINI_API_KEY", api_key.strip(), quote_mode="never")
    return target


def get_env_gemini_model() -> str:
    """Return GEMINI_MODEL from .env (or the environment), or "" when it is not set."""
    value = dotenv_values(get_env_path()).get("GEMINI_MODEL") or os.getenv("GEMINI_MODEL")
    return (value or "").strip()


BASE_SYSTEM_PROMPT = (
    "แปลบทพูดในภาพยนตร์หรือซีรีส์นี้เป็นภาษาไทยให้เป็นธรรมชาติ สละสลวย "
    "เหมือนซับไตเติลหนังมืออาชีพ กระชับอ่านทัน ตอบเฉพาะคำแปลเท่านั้น ไม่ต้องอธิบายเพิ่มเติม"
)

TONE_PRESETS: Dict[str, Dict[str, str]] = {
    "general": {
        "label": "ทั่วไป (ซีรีส์/หนัง)",
        "instruction": BASE_SYSTEM_PROMPT,
    },
    "period": {
        "label": "พีเรียด / ย้อนยุค",
        "instruction": (
            BASE_SYSTEM_PROMPT
            + " ใช้สำนวนและสรรพนามแบบละครย้อนยุค/จีน-เกาหลีโบราณให้เหมาะสม (เช่น ข้า, เจ้า, ท่าน, ใต้เท้า, ฝ่าบาท, ขอรับ/เพคะ)"
        ),
    },
    "anime": {
        "label": "อนิเมะ / คอมเมดี้",
        "instruction": (
            BASE_SYSTEM_PROMPT
            + " ใช้ภาษาพูดแบบอนิเมะ/วัยรุ่นที่สนุก กระชับ ตรงอารมณ์ตัวละคร ไม่แข็งเป็นทางการ"
        ),
    },
    "raw": {
        "label": "ดิบ / แอ็กชัน (หยาบ-ถึงอารมณ์)",
        "instruction": (
            BASE_SYSTEM_PROMPT
            + " ใช้ภาษาพูดแบบดิบเถื่อนถึงอารมณ์เหมือนซับหนังแอ็กชัน/แก๊งสเตอร์เรต R ในโรงหนัง "
            "ใช้สรรพนามกันเองและหยาบได้เต็มที่ตามอารมณ์ตัวละคร (เช่น กู, มึง, ไอ้, แม่ง) "
            "หากต้นฉบับมีคำสบถหรือด่าทอ ให้แปลเป็นคำสบถภาษาไทยที่หนักและตรงอารมณ์จริง (เช่น เชี่ย, เหี้ย, สัตว์, ชิบหาย, ไอ้เวร, ไอ้ระยำ) "
            "ห้ามเกลาให้สุภาพหรือลดความแรงของคำพูดเด็ดขาด"
        ),
    },
}

# Fastest, lowest-cost current model for high-frequency real-time subtitle translation
DEFAULT_MODEL = "gemini-3.5-flash-lite"
GEMINI_MODEL_PRESETS: List[Tuple[str, str]] = [
    ("gemini-3.5-flash-lite", "gemini-3.5-flash-lite (เร็ว/ประหยัด)"),
    ("gemini-3.5-flash", "gemini-3.5-flash (สมดุล/แม่นยำ)"),
]
# Models Google shut down on 2026-12-01 -> replacement for previously saved settings
RETIRED_GEMINI_MODELS: Dict[str, str] = {
    "gemini-2.5-flash": "gemini-3.5-flash-lite",
    "gemini-2.5-pro": "gemini-3.5-flash",
}
# Models that accept thinking_level "minimal"; every other text model accepts "low"
_MINIMAL_THINKING_PREFIXES = (
    "gemini-3.6-flash",
    "gemini-3.5-flash",
    "gemini-3.1-flash-lite",
    "gemini-3-flash",
)
DEFAULT_OLLAMA_URL = "http://localhost:11434"
DEFAULT_OLLAMA_MODEL = "qwen2.5:7b"
OLLAMA_MODEL_PRESETS: List[str] = [
    "qwen2.5:7b",
    "qwen2.5:14b",
    "llama3.1:8b",
    "gemma3:12b",
]


def parse_glossary(glossary_text: str) -> List[Tuple[str, str]]:
    """Parse user glossary text (one 'source = target' entry per line) into clean pairs."""
    entries: List[Tuple[str, str]] = []
    if not glossary_text:
        return entries

    for raw_line in glossary_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        sep = None
        for candidate in ("=>", "->", "=", ":"):
            if candidate in line:
                sep = candidate
                break
        if sep is None:
            continue
        src, dst = line.split(sep, 1)
        src = src.strip()
        dst = dst.strip()
        if src and dst:
            entries.append((src, dst))
    return entries

LANGUAGE_NAMES = {
    "en": "English",
    "ja": "Japanese",
    "ko": "Korean",
    "zh-Hans": "Simplified Chinese",
    "zh-Hant": "Traditional Chinese",
}

# Speed vs Economy presets
TRANSLATION_MODES: Dict[str, Dict[str, object]] = {
    "fast": {
        "label": "ไว (Fast)",
        "debounce_sec": 0.14,
        "ocr_interval_sec": 0.14,
        "poll_ms": 70,
        "fuzzy_ratio": 0.92,
    },
    "balanced": {
        "label": "สมดุล (Balanced)",
        "debounce_sec": 0.20,
        "ocr_interval_sec": 0.18,
        "poll_ms": 90,
        "fuzzy_ratio": 0.88,
    },
    "economy": {
        "label": "ประหยัด (Economy)",
        "debounce_sec": 0.35,
        "ocr_interval_sec": 0.30,
        "poll_ms": 130,
        "fuzzy_ratio": 0.82,
    },
}


def is_similar_text(a: str, b: str, threshold: float = 0.88) -> bool:
    """Return True if two OCR strings are identical or fuzzy-similar above threshold."""
    if a == b:
        return True
    if not a or not b:
        return False
    if min(len(a), len(b)) < 8:
        return False
    return SequenceMatcher(None, a.lower(), b.lower()).ratio() >= threshold


def _fold_ocr_text(text: str) -> str:
    """Drop case, spacing, punctuation and look-alike glyphs that OCR commonly confuses."""
    folded = text.lower().replace("|", "l")
    folded = "".join(ch for ch in folded if ch.isalnum())
    return folded.replace("i", "l").replace("1", "l").replace("0", "o")


def is_same_text(a: str, b: str) -> bool:
    """Return True if two OCR strings are the same line apart from trivial OCR noise."""
    if a == b:
        return True
    folded = _fold_ocr_text(a)
    return bool(folded) and folded == _fold_ocr_text(b)


class TranslatorConfigError(RuntimeError):
    """Raised when translator configuration (e.g. API key) is missing or invalid."""


class TranslatorAPIError(RuntimeError):
    """Raised when the translation backend call fails."""


class TranslatorAuthError(TranslatorAPIError):
    """Raised when the API key is rejected; retrying cannot succeed."""


class SubtitleDebouncer:
    """Waits until OCR text stays stable (fuzzy-aware) for `delay_seconds` before emitting."""

    def __init__(self, delay_seconds: float = 0.25, fuzzy_threshold: float = 0.88) -> None:
        self.delay_seconds = delay_seconds
        self.fuzzy_threshold = fuzzy_threshold
        self._pending_text: Optional[str] = None
        self._pending_since: float = 0.0
        self._last_emitted: Optional[str] = None

    def set_config(self, delay_seconds: float, fuzzy_threshold: float) -> None:
        self.delay_seconds = delay_seconds
        self.fuzzy_threshold = fuzzy_threshold

    def reset(self) -> None:
        self._pending_text = None
        self._pending_since = 0.0
        self._last_emitted = None

    def clear_last_emitted(self) -> None:
        """Allow the current pending subtitle to be emitted again (e.g. after a transient API error)."""
        self._last_emitted = None

    def update(self, text: str, now: Optional[float] = None) -> Optional[str]:
        current_time = time.monotonic() if now is None else now

        # What is already on screen: drop any half-stabilized misread of it
        if self._last_emitted is not None and is_same_text(text, self._last_emitted):
            self._pending_text = text
            self._pending_since = current_time
            return None

        # Close to the emitted line but not the same: either OCR jitter or a real change
        # ("can" -> "can't"). Require this exact reading to hold longer before emitting it.
        is_revision = self._last_emitted is not None and is_similar_text(
            text, self._last_emitted, self.fuzzy_threshold
        )

        if self._pending_text is None or not (
            is_same_text(text, self._pending_text)
            or (
                not is_revision
                and is_similar_text(text, self._pending_text, self.fuzzy_threshold)
            )
        ):
            self._pending_text = text
            self._pending_since = current_time
            return None

        # Prefer the longer/more complete OCR read if it grew while stabilizing
        if len(text) >= len(self._pending_text):
            self._pending_text = text

        delay = max(self.delay_seconds * 2, 0.4) if is_revision else self.delay_seconds
        if (current_time - self._pending_since) >= delay:
            self._last_emitted = self._pending_text
            return self._last_emitted

        return None


class _BaseSubtitleTranslator:
    """Shared LRU cache, rolling 3-line dialogue context, and prompt builder."""

    def __init__(
        self,
        max_cache_size: int = 2000,
        context_window: int = 3,
        tone: str = "general",
        glossary: str = "",
    ) -> None:
        self.max_cache_size = max_cache_size
        self.tone = tone if tone in TONE_PRESETS else "general"
        self._glossary_text: str = glossary or ""
        self._glossary_entries: List[Tuple[str, str]] = parse_glossary(self._glossary_text)
        self._cache: OrderedDict[Tuple[str, str, str], str] = OrderedDict()
        self._history: Deque[Tuple[str, str]] = deque(maxlen=max(0, context_window))
        self.api_call_count: int = 0
        self.cache_hit_count: int = 0

    def set_tone(self, tone: str) -> None:
        if tone in TONE_PRESETS:
            self.tone = tone

    def set_glossary(self, glossary: str) -> None:
        new_text = glossary or ""
        new_entries = parse_glossary(new_text)
        if new_entries != self._glossary_entries:
            self._cache.clear()
        self._glossary_text = new_text
        self._glossary_entries = new_entries

    def clear_cache(self) -> None:
        self._cache.clear()

    def clear_context(self) -> None:
        self._history.clear()

    def _system_instruction(self) -> str:
        base = TONE_PRESETS.get(self.tone, TONE_PRESETS["general"])["instruction"]
        if not self._glossary_entries:
            return base
        lines = "\n".join(f"- {src} => {dst}" for src, dst in self._glossary_entries)
        return (
            f"{base}\n\n"
            "พจนานุกรมชื่อตัวละครและศัพท์เฉพาะ (บังคับใช้คำแปลต่อไปนี้ให้ตรงกันทุกครั้งที่พบ):\n"
            f"{lines}"
        )

    def _record_history(self, source: str, translated: str) -> None:
        if not source or not translated:
            return
        if self._history and self._history[-1][0] == source:
            return
        self._history.append((source, translated))

    def _build_prompt(self, cleaned: str, source_lang: str) -> str:
        lang_label = LANGUAGE_NAMES.get(source_lang, source_lang)
        if self._history:
            ctx_lines = "\n".join(f"- {orig} => {th}" for orig, th in self._history)
            return (
                f"ภาษาต้นฉบับ: {lang_label}\n"
                f"บริบทก่อนหน้า (ใช้อ้างอิงสรรพนามและน้ำเสียงเท่านั้น ห้ามแปลซ้ำ):\n{ctx_lines}\n\n"
                f"บทพูดปัจจุบันที่ต้องแปล:\n{cleaned}"
            )
        return f"ภาษาต้นฉบับ: {lang_label}\nบทพูด:\n{cleaned}"

    def _call_backend(self, prompt: str, system_instruction: str) -> str:
        raise NotImplementedError

    def translate(self, text: str, source_lang: str = "en") -> Tuple[str, bool]:
        cleaned = text.strip()
        if not cleaned:
            return "", True

        cache_key = (source_lang, self.tone, cleaned)
        if cache_key in self._cache:
            self._cache.move_to_end(cache_key)
            self.cache_hit_count += 1
            cached_val = self._cache[cache_key]
            self._record_history(cleaned, cached_val)
            return cached_val, True

        prompt = self._build_prompt(cleaned, source_lang)
        translated = self._call_backend(prompt, self._system_instruction()).strip()
        self.api_call_count += 1

        if translated:
            self._cache[cache_key] = translated
            self._cache.move_to_end(cache_key)
            if len(self._cache) > self.max_cache_size:
                self._cache.popitem(last=False)
            self._record_history(cleaned, translated)

        return translated, False


class GeminiTranslator(_BaseSubtitleTranslator):
    """Translates subtitle lines using Google Gemini API (google-genai)."""

    def __init__(
        self,
        env_path: Optional[str] = None,
        model_name: Optional[str] = None,
        max_cache_size: int = 2000,
        timeout_seconds: float = 10.0,
        context_window: int = 3,
        tone: str = "general",
        glossary: str = "",
    ) -> None:
        super().__init__(
            max_cache_size=max_cache_size,
            context_window=context_window,
            tone=tone,
            glossary=glossary,
        )
        resolved_env = Path(env_path) if env_path else get_env_path()
        load_dotenv(dotenv_path=resolved_env, override=True)

        api_key = (os.getenv("GEMINI_API_KEY") or "").strip()
        if not api_key or api_key == "your_api_key_here":
            raise TranslatorConfigError(
                "ไม่พบ GEMINI_API_KEY ในไฟล์ .env กรุณากดปุ่มไอคอนกุญแจเพื่อใส่ API Key ของคุณ"
            )

        self.model_name = (
            model_name
            or (os.getenv("GEMINI_MODEL") or "").strip()
            or DEFAULT_MODEL
        )
        self.timeout_seconds = timeout_seconds
        # The SDK's own retries sleep inside the call (30s+ on a 429), freezing subtitles
        # with no warning. Fail right away and let TranslationWorker back off instead.
        self._client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(retry_options=types.HttpRetryOptions(attempts=1)),
        )

    def _call_backend(self, prompt: str, system_instruction: str) -> str:
        try:
            interaction = self._client.interactions.create(
                model=self.model_name,
                input=prompt,
                system_instruction=system_instruction,
                generation_config={
                    "temperature": 0.2,
                    "max_output_tokens": 1024,
                    "thinking_level": self._thinking_level(),
                },
                store=False,
                timeout=self.timeout_seconds,
            )
        except Exception as exc:
            error_type = TranslatorAuthError if self._is_auth_error(exc) else TranslatorAPIError
            raise error_type(self._format_api_error(exc)) from exc
        output_text = (getattr(interaction, "output_text", None) or "").strip()
        if not output_text:
            status = getattr(interaction, "status", None)
            errors = getattr(interaction, "errors", None)
            detail = f"status={status}" if status else "empty response"
            if errors:
                detail += f", errors={errors}"
            raise TranslatorAPIError(f"Gemini ไม่ส่งคำแปลกลับมา ({detail})")
        return output_text

    def _thinking_level(self) -> str:
        name = self.model_name.removeprefix("models/")
        return "minimal" if name.startswith(_MINIMAL_THINKING_PREFIXES) else "low"

    @staticmethod
    def _is_auth_error(exc: Exception) -> bool:
        # An invalid Gemini key is reported as HTTP 400, so check the message as well
        if getattr(exc, "status_code", None) in (401, 403) or getattr(exc, "code", None) in (401, 403):
            return True
        lower = str(exc).lower()
        return "api key not valid" in lower or "api_key_invalid" in lower

    @staticmethod
    def _format_api_error(exc: Exception) -> str:
        msg = str(exc).strip()
        short_msg = msg if len(msg) <= 180 else msg[:180] + "..."
        lower = msg.lower()
        if any(tok in lower for tok in ("api_key", "api key", "401", "403", "unauthorized", "permission")):
            return f"API Key ไม่ถูกต้องหรือไม่มีสิทธิ์ใช้งาน กรุณาตรวจสอบ GEMINI_API_KEY ({short_msg})"
        if any(tok in lower for tok in ("429", "quota", "rate limit", "resource_exhausted")):
            return f"เกินโควตาหรือ Rate Limit ของ Gemini API กรุณารอสักครู่ ({short_msg})"
        if any(tok in lower for tok in ("connect", "timeout", "dns", "network", "name resolution", "getaddrinfo", "ssl", "certificate")):
            return f"ไม่สามารถเชื่อมต่ออินเทอร์เน็ตหรือ Gemini API ได้ ({short_msg})"
        return f"เกิดข้อผิดพลาดจาก Gemini API: {short_msg}"


class OllamaTranslator(_BaseSubtitleTranslator):
    """Translates subtitle lines locally via Ollama REST API (100% free & offline)."""

    def __init__(
        self,
        model_name: str = DEFAULT_OLLAMA_MODEL,
        base_url: str = DEFAULT_OLLAMA_URL,
        max_cache_size: int = 2000,
        timeout_seconds: float = 30.0,
        context_window: int = 3,
        tone: str = "general",
        glossary: str = "",
    ) -> None:
        super().__init__(
            max_cache_size=max_cache_size,
            context_window=context_window,
            tone=tone,
            glossary=glossary,
        )
        self.model_name = (model_name or DEFAULT_OLLAMA_MODEL).strip()
        self.base_url = (base_url or DEFAULT_OLLAMA_URL).strip().rstrip("/")
        self.timeout_seconds = timeout_seconds

    def _call_backend(self, prompt: str, system_instruction: str) -> str:
        url = f"{self.base_url}/api/chat"
        payload = {
            "model": self.model_name,
            "stream": False,
            "options": {"temperature": 0.2, "num_predict": 512},
            "messages": [
                {"role": "system", "content": system_instruction},
                {"role": "user", "content": prompt},
            ],
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_seconds) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="ignore")[:140]
            except Exception:
                pass
            if exc.code == 404:
                raise TranslatorAPIError(
                    f"ไม่พบโมเดล '{self.model_name}' ใน Ollama กรุณารัน: ollama pull {self.model_name}"
                ) from exc
            raise TranslatorAPIError(f"Ollama Error ({exc.code}): {detail or exc}") from exc
        except Exception as exc:
            raise TranslatorAPIError(
                f"เชื่อมต่อ Ollama ({self.base_url}) ไม่ได้ — กรุณาเปิดโปรแกรม Ollama ก่อน ({exc})"
            ) from exc

        msg = body.get("message") or {}
        return str(msg.get("content", "") or "")
