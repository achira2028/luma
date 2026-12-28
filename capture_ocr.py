"""Screen capture (mss), frame change detection (numpy), and Windows OCR (winocr)."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from typing import Dict, Optional, Tuple

import mss
import numpy as np
from PIL import Image

try:
    import winocr
except ImportError:  # pragma: no cover - handled gracefully at runtime
    winocr = None


# Matches any Unicode letter (Latin, CJK, Japanese Kana, Korean Hangul, Thai, etc.)
_LETTER_RE = re.compile(r"[^\W\d_]", re.UNICODE)
_WHITESPACE_RE = re.compile(r"\s+")
# Windows OCR separates Japanese/Chinese characters with spaces; match only those gaps
_CJK = r"[\u3000-\u30ff\u3400-\u9fff\uf900-\ufaff\uff00-\uffef]"
_CJK_GAP_RE = re.compile(rf"(?<={_CJK})\s+(?={_CJK})")


class OCREngineError(RuntimeError):
    """Raised when Windows OCR cannot run (e.g. missing library or language pack)."""


@dataclass
class CaptureResult:
    """Result of capturing a single frame from the target region."""

    image: Image.Image
    changed: bool
    is_black_frame: bool
    diff_score: float


def is_valid_subtitle_text(text: str, min_length: int = 2, lang: str = "en") -> bool:
    """Return True if OCR text is meaningful and not short noise or symbols-only."""
    if not text:
        return False
    cleaned = _WHITESPACE_RE.sub(" ", text).strip()
    effective_min = 1 if lang.startswith(("ja", "ko", "zh")) else min_length
    if len(cleaned) < effective_min:
        return False
    # Skip strings containing only symbols, punctuation, or stray digits
    if not _LETTER_RE.search(cleaned):
        return False
    return True


def normalize_ocr_text(text: str, lang: str = "en") -> str:
    """Clean and normalize OCR text for consistent caching and translation."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return ""
    joined = _WHITESPACE_RE.sub(" ", " ".join(lines)).strip()
    if lang.startswith(("ja", "zh")):
        joined = _CJK_GAP_RE.sub("", joined)
    return joined


def is_ocr_language_available(lang: str) -> bool:
    """Return False only when Windows confirms it has no OCR pack for this language."""
    try:
        from winrt.windows.globalization import Language
        from winrt.windows.media.ocr import OcrEngine

        return bool(OcrEngine.is_language_supported(Language(lang)))
    except Exception:
        # Can't tell: let run_ocr report the actual problem
        return True


def _has_local_change(high_diff: np.ndarray, tile: int = 16, min_pixels: int = 15) -> bool:
    """Detect a change as small as one character ("7" -> "9"), which whole-frame averages miss."""
    height, width = high_diff.shape
    rows = np.add.reduceat(high_diff.astype(np.int32), np.arange(0, height, tile), axis=0)
    tiles = np.add.reduceat(rows, np.arange(0, width, tile), axis=1)
    return bool(tiles.max() >= min_pixels)


class ScreenOCREngine:
    """Captures a screen region with mss, detects pixel changes, and runs winocr."""

    def __init__(
        self,
        diff_threshold: float = 2.0,
        pixel_diff_threshold: int = 25,
        changed_pixel_ratio: float = 0.008,
        black_mean_threshold: float = 1.5,
        black_max_threshold: int = 8,
    ) -> None:
        self.diff_threshold = diff_threshold
        self.pixel_diff_threshold = pixel_diff_threshold
        self.changed_pixel_ratio = changed_pixel_ratio
        self.black_mean_threshold = black_mean_threshold
        self.black_max_threshold = black_max_threshold

        self._sct: Optional[mss.MSS] = None
        self._last_ocr_gray: Optional[np.ndarray] = None
        self._latest_gray: Optional[np.ndarray] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    def _ensure_sct(self) -> mss.MSS:
        if self._sct is None:
            self._sct = mss.MSS()
        return self._sct

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        if self._loop is None or self._loop.is_closed():
            self._loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._loop)
        return self._loop

    def reset(self) -> None:
        """Reset cached frame state (call when starting or changing region)."""
        self._last_ocr_gray = None
        self._latest_gray = None

    def close(self) -> None:
        """Release mss and asyncio loop resources."""
        if self._sct is not None:
            try:
                self._sct.close()
            except Exception:
                pass
            self._sct = None

        if self._loop is not None and not self._loop.is_closed():
            try:
                self._loop.close()
            except Exception:
                pass
            self._loop = None

        self._last_ocr_gray = None
        self._latest_gray = None

    def capture_region(self, region: Dict[str, int]) -> CaptureResult:
        """Capture region via mss and compute grayscale change score with numpy.

        Args:
            region: Dictionary with physical pixel keys 'left', 'top', 'width', 'height'.
        """
        monitor = {
            "left": int(region["left"]),
            "top": int(region["top"]),
            "width": max(1, int(region["width"])),
            "height": max(1, int(region["height"])),
        }

        sct = self._ensure_sct()
        raw = sct.grab(monitor)

        # mss returns BGRA buffer
        bgra = np.asarray(raw, dtype=np.uint8)
        # Fast luminance grayscale conversion: 0.114*B + 0.587*G + 0.299*R
        gray = (
            0.114 * bgra[:, :, 0]
            + 0.587 * bgra[:, :, 1]
            + 0.299 * bgra[:, :, 2]
        ).astype(np.uint8)

        is_black = bool(
            gray.max() <= self.black_max_threshold
            and float(gray.mean()) <= self.black_mean_threshold
        )

        if self._last_ocr_gray is None or self._last_ocr_gray.shape != gray.shape:
            changed = True
            diff_score = 255.0
        else:
            diff = np.abs(gray.astype(np.int16) - self._last_ocr_gray.astype(np.int16))
            diff_score = float(np.mean(diff))
            high_diff = diff >= self.pixel_diff_threshold
            high_diff_ratio = float(np.mean(high_diff))
            changed = (
                diff_score >= self.diff_threshold
                or high_diff_ratio >= self.changed_pixel_ratio
                or _has_local_change(high_diff)
            )

        # Keep latest gray frame; only commit to _last_ocr_gray when OCR actually runs
        # so changes occurring during the OCR throttle window are never silently lost.
        self._latest_gray = gray

        # Convert BGRA to RGB PIL Image for winocr
        pil_image = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
        return CaptureResult(
            image=pil_image,
            changed=changed,
            is_black_frame=is_black,
            diff_score=diff_score,
        )

    def run_ocr(self, image: Image.Image, lang: str = "en") -> str:
        """Run Windows Media OCR on a PIL image and return normalized text."""
        if winocr is None:
            raise OCREngineError(
                "ไม่พบไลบรารี winocr กรุณาติดตั้งด้วยคำสั่ง: pip install winocr"
            )

        if self._latest_gray is not None:
            self._last_ocr_gray = self._latest_gray

        loop = self._ensure_loop()
        try:
            result = loop.run_until_complete(winocr.recognize_pil(image, lang))
        except Exception as exc:
            err_msg = str(exc)
            if "language" in err_msg.lower() or "not supported" in err_msg.lower():
                raise OCREngineError(
                    f"Windows ยังไม่ได้ติดตั้ง Language Pack สำหรับภาษา '{lang}' "
                    "(ไปที่ Settings > Time & language > Language & region เพื่อเพิ่มภาษา)"
                ) from exc
            raise OCREngineError(f"OCR ล้มเหลว ({lang}): {err_msg}") from exc

        extracted = self._extract_text(result)
        return normalize_ocr_text(extracted, lang=lang)

    @staticmethod
    def _extract_text(ocr_result: object) -> str:
        """Extract text cleanly from winocr result (supports dict or object API)."""
        if ocr_result is None:
            return ""
        if isinstance(ocr_result, dict):
            lines = ocr_result.get("lines")
            if isinstance(lines, list) and lines:
                parts = []
                for line in lines:
                    if isinstance(line, dict) and line.get("text"):
                        parts.append(str(line["text"]))
                if parts:
                    return "\n".join(parts)
            return str(ocr_result.get("text", "") or "")

        # Object-style response fallback
        lines_attr = getattr(ocr_result, "lines", None)
        if lines_attr:
            parts = [str(getattr(line, "text", "")) for line in lines_attr]
            parts = [p for p in parts if p]
            if parts:
                return "\n".join(parts)
        return str(getattr(ocr_result, "text", "") or "")
