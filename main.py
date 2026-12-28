"""Luma — Real-time Movie Subtitle Translator for Windows 11.

Entry point, native-styled Windows 11 Control Panel UI, and background QThread worker:
- selector.py (Region Selector)
- capture_ocr.py (mss + numpy change detection + winocr)
- translator.py (google-genai + .env + 0.2s debounce + RAM cache)
- overlay.py (Click-through Subtitle Overlay with SetWindowDisplayAffinity)
"""

from __future__ import annotations

import ctypes
import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from PySide6.QtCore import (
    QAbstractNativeEventFilter,
    QEvent,
    QPointF,
    QRect,
    QRectF,
    QSize,
    Qt,
    QThread,
    QUrl,
    Signal,
)
from PySide6.QtGui import QAction, QColor, QDesktopServices, QFont, QIcon, QPainter, QPainterPath, QPen, QPixmap, QPolygonF
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QColorDialog,
    QComboBox,
    QDialog,
    QFileDialog,
    QFontComboBox,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QSlider,
    QStackedWidget,
    QSystemTrayIcon,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from capture_ocr import (
    OCREngineError,
    ScreenOCREngine,
    is_ocr_language_available,
    is_valid_subtitle_text,
)
from overlay import SubtitleOverlay
from selector import RegionSelector
from translator import (
    DEFAULT_MODEL,
    DEFAULT_OLLAMA_MODEL,
    DEFAULT_OLLAMA_URL,
    GEMINI_MODEL_PRESETS,
    OLLAMA_MODEL_PRESETS,
    RETIRED_GEMINI_MODELS,
    TONE_PRESETS,
    TRANSLATION_MODES,
    GeminiTranslator,
    OllamaTranslator,
    SubtitleDebouncer,
    TranslatorAPIError,
    TranslatorAuthError,
    TranslatorConfigError,
    _BaseSubtitleTranslator,
    get_app_dir,
    get_env_gemini_model,
    is_same_text,
    parse_glossary,
    save_api_key,
)


# Windows Global Hotkey constants
WM_HOTKEY = 0x0312
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_NOREPEAT = 0x4000
VK_S = 0x53
VK_H = 0x48
HOTKEY_TOGGLE_TRANSLATE = 1001
HOTKEY_TOGGLE_HIDE = 1002


class _MSG(ctypes.Structure):
    _fields_ = [
        ("hwnd", ctypes.c_void_p),
        ("message", ctypes.c_uint),
        ("wParam", ctypes.c_size_t),
        ("lParam", ctypes.c_ssize_t),
        ("time", ctypes.c_uint32),
        ("pt_x", ctypes.c_long),
        ("pt_y", ctypes.c_long),
    ]


class _GlobalHotkeyFilter(QAbstractNativeEventFilter):
    """Intercepts Windows WM_HOTKEY events for Ctrl+Alt+S and Ctrl+Alt+H."""

    def __init__(self, on_toggle_translate, on_toggle_hide) -> None:
        super().__init__()
        self._on_toggle_translate = on_toggle_translate
        self._on_toggle_hide = on_toggle_hide

    def nativeEventFilter(self, event_type, message):  # noqa: N802
        if sys.platform == "win32" and event_type in (b"windows_generic_MSG", b"windows_dispatcher_MSG"):
            try:
                msg = _MSG.from_address(int(message))
                if msg.message == WM_HOTKEY:
                    if msg.wParam == HOTKEY_TOGGLE_TRANSLATE:
                        self._on_toggle_translate()
                        return True, 0
                    if msg.wParam == HOTKEY_TOGGLE_HIDE:
                        self._on_toggle_hide()
                        return True, 0
            except Exception:
                pass
        return False, 0


SETTINGS_FILENAME = "settings.json"


def _settings_path() -> Path:
    return get_app_dir() / SETTINGS_FILENAME


def _load_settings() -> Dict[str, Any]:
    path = _settings_path()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_settings(data: Dict[str, Any]) -> None:
    try:
        _settings_path().write_text(
            json.dumps(data, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception:
        pass


SUPPORTED_LANGUAGES = [
    ("English", "en"),
    ("日本語 (Japanese)", "ja"),
    ("한국어 (Korean)", "ko"),
    ("简体中文 (Chinese Simplified)", "zh-Hans"),
    ("繁體中文 (Chinese Traditional)", "zh-Hant"),
]


def _enable_windows_dark_titlebar(hwnd: int) -> None:
    """Apply native Windows 11 dark titlebar (DWMWA_USE_IMMERSIVE_DARK_MODE)."""
    if sys.platform != "win32" or not hwnd:
        return
    try:
        value = ctypes.c_int(1)
        dwmapi = ctypes.windll.dwmapi
        # 20 is DWMWA_USE_IMMERSIVE_DARK_MODE on Windows 10 2004+ and Windows 11
        dwmapi.DwmSetWindowAttribute(
            ctypes.c_void_p(hwnd),
            ctypes.c_uint(20),
            ctypes.byref(value),
            ctypes.sizeof(value),
        )
    except Exception:
        pass


def _make_vector_icon(kind: str, color: str = "#e5e5e5", size: int = 16) -> QIcon:
    """Render crisp monochrome vector icons (no emojis) via QPainter."""
    dpr = 2
    px = QPixmap(size * dpr, size * dpr)
    px.setDevicePixelRatio(dpr)
    px.fill(Qt.GlobalColor.transparent)

    p = QPainter(px)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    # All icon geometry is authored in a 16x16 coordinate space
    p.scale(size / 16.0, size / 16.0)
    c = QColor(color)
    pen = QPen(c, 1.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)

    if kind == "play":
        p.setBrush(c)
        p.setPen(Qt.PenStyle.NoPen)
        poly = QPolygonF([QPointF(4.2, 2.8), QPointF(13.2, 8.0), QPointF(4.2, 13.2)])
        p.drawPolygon(poly)
    elif kind == "stop":
        p.setBrush(c)
        p.setPen(Qt.PenStyle.NoPen)
        p.drawRoundedRect(QRectF(3.5, 3.5, 9.0, 9.0), 1.8, 1.8)
    elif kind == "crop":
        # Dashed/corner frame for region select
        p.drawLine(QPointF(2.5, 5.5), QPointF(2.5, 2.5))
        p.drawLine(QPointF(2.5, 2.5), QPointF(5.5, 2.5))
        p.drawLine(QPointF(10.5, 2.5), QPointF(13.5, 2.5))
        p.drawLine(QPointF(13.5, 2.5), QPointF(13.5, 5.5))
        p.drawLine(QPointF(2.5, 10.5), QPointF(2.5, 13.5))
        p.drawLine(QPointF(2.5, 13.5), QPointF(5.5, 13.5))
        p.drawLine(QPointF(10.5, 13.5), QPointF(13.5, 13.5))
        p.drawLine(QPointF(13.5, 13.5), QPointF(13.5, 10.5))
        p.drawLine(QPointF(5.5, 8.0), QPointF(10.5, 8.0))
    elif kind == "eye":
        # Crisp almond-shaped eye with pointed corners
        p.setBrush(Qt.BrushStyle.NoBrush)
        path = QPainterPath()
        path.moveTo(1.4, 8.0)
        path.quadTo(8.0, 2.2, 14.6, 8.0)
        path.quadTo(8.0, 13.8, 1.4, 8.0)
        p.drawPath(path)
        p.drawEllipse(QPointF(8.0, 8.0), 2.1, 2.1)
    elif kind == "pin":
        p.drawLine(QPointF(8.0, 14.0), QPointF(8.0, 9.5))
        p.drawLine(QPointF(4.2, 9.5), QPointF(11.8, 9.5))
        p.drawLine(QPointF(5.5, 9.5), QPointF(6.2, 3.5))
        p.drawLine(QPointF(10.5, 9.5), QPointF(9.8, 3.5))
        p.drawLine(QPointF(5.0, 3.5), QPointF(11.0, 3.5))
    elif kind == "key":
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawEllipse(QPointF(5.2, 8.0), 2.8, 2.8)
        p.drawLine(QPointF(8.0, 8.0), QPointF(13.8, 8.0))
        p.drawLine(QPointF(11.5, 8.0), QPointF(11.5, 10.5))
        p.drawLine(QPointF(13.5, 8.0), QPointF(13.5, 10.2))
    elif kind == "reset":
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawArc(QRectF(3.0, 3.0, 10.0, 10.0), 40 * 16, 290 * 16)
        p.drawLine(QPointF(11.2, 3.0), QPointF(12.2, 5.8))
        p.drawLine(QPointF(12.2, 5.8), QPointF(9.4, 5.6))
    elif kind == "move":
        # 4-way move arrows
        p.drawLine(QPointF(8.0, 2.2), QPointF(8.0, 13.8))
        p.drawLine(QPointF(2.2, 8.0), QPointF(13.8, 8.0))
        p.drawLine(QPointF(6.0, 4.2), QPointF(8.0, 2.2))
        p.drawLine(QPointF(10.0, 4.2), QPointF(8.0, 2.2))
        p.drawLine(QPointF(6.0, 11.8), QPointF(8.0, 13.8))
        p.drawLine(QPointF(10.0, 11.8), QPointF(8.0, 13.8))
        p.drawLine(QPointF(4.2, 6.0), QPointF(2.2, 8.0))
        p.drawLine(QPointF(4.2, 10.0), QPointF(2.2, 8.0))
        p.drawLine(QPointF(11.8, 6.0), QPointF(13.8, 8.0))
        p.drawLine(QPointF(11.8, 10.0), QPointF(13.8, 8.0))
    elif kind == "style":
        # Clean sliders/tuning icon
        p.drawLine(QPointF(2.5, 4.5), QPointF(13.5, 4.5))
        p.drawLine(QPointF(2.5, 8.0), QPointF(13.5, 8.0))
        p.drawLine(QPointF(2.5, 11.5), QPointF(13.5, 11.5))
        p.setBrush(c)
        p.drawEllipse(QPointF(5.5, 4.5), 1.6, 1.6)
        p.drawEllipse(QPointF(10.5, 8.0), 1.6, 1.6)
        p.drawEllipse(QPointF(6.8, 11.5), 1.6, 1.6)
    elif kind == "book":
        # Open book / glossary icon
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(QRectF(2.4, 2.8, 5.6, 10.4), 1.2, 1.2)
        p.drawRoundedRect(QRectF(8.0, 2.8, 5.6, 10.4), 1.2, 1.2)
        p.drawLine(QPointF(4.2, 5.8), QPointF(6.2, 5.8))
        p.drawLine(QPointF(9.8, 5.8), QPointF(11.8, 5.8))
        p.drawLine(QPointF(9.8, 8.4), QPointF(11.8, 8.4))
    elif kind == "save":
        # Floppy / bookmark-save icon
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(QRectF(2.5, 2.5, 11.0, 11.0), 1.5, 1.5)
        p.drawRect(QRectF(5.0, 2.5, 6.0, 4.0))
        p.drawRect(QRectF(4.8, 9.0, 6.4, 4.5))
    elif kind == "trash":
        # Minimal trash bin icon
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawLine(QPointF(3.0, 4.5), QPointF(13.0, 4.5))
        p.drawLine(QPointF(6.2, 2.8), QPointF(9.8, 2.8))
        p.drawRoundedRect(QRectF(4.2, 4.5, 7.6, 8.8), 1.2, 1.2)
        p.drawLine(QPointF(6.8, 6.8), QPointF(6.8, 11.0))
        p.drawLine(QPointF(9.2, 6.8), QPointF(9.2, 11.0))

    p.end()
    return QIcon(px)


# Wait after consecutive translation failures: 1.5s, 3s, 6s, ... up to the maximum
RETRY_BASE_SEC = 1.5
RETRY_MAX_SEC = 30.0


class TranslationWorker(QThread):
    """Runs screen capture, OCR, debounce, and Gemini translation off the UI thread."""

    subtitle_ready = Signal(str, str)  # (translated_thai_text, original_ocr_text)
    preview_updated = Signal(str, str)  # (original_ocr_text, translated_thai_text)
    status_changed = Signal(str)  # "Ready", "Translating", "Idle", "Error"
    stats_updated = Signal(int, int)  # (api_calls, cache_hits)
    warning_emitted = Signal(str)
    error_occurred = Signal(str)

    def __init__(
        self,
        region: Dict[str, int],
        source_lang: str,
        translator: _BaseSubtitleTranslator,
        mode: str = "balanced",
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._region = dict(region)
        self._source_lang = source_lang
        self._translator = translator

        preset = TRANSLATION_MODES.get(mode, TRANSLATION_MODES["balanced"])
        self._poll_interval_ms = int(preset["poll_ms"])
        self._ocr_min_interval_sec = float(preset["ocr_interval_sec"])
        self._debounce_sec = float(preset["debounce_sec"])
        self._fuzzy_ratio = float(preset["fuzzy_ratio"])
        self._black_frame_limit = 25  # ~2.5s of pure black frames -> DRM warning
        self._stop_event = threading.Event()
        self._debouncer = SubtitleDebouncer(
            delay_seconds=self._debounce_sec,
            fuzzy_threshold=self._fuzzy_ratio,
        )

    def stop(self) -> None:
        self._stop_event.set()
        self.requestInterruption()

    def _should_stop(self) -> bool:
        return self._stop_event.is_set() or self.isInterruptionRequested()

    def update_language(self, lang: str) -> None:
        self._source_lang = lang
        self._translator.clear_context()

    def update_mode(self, mode: str) -> None:
        preset = TRANSLATION_MODES.get(mode, TRANSLATION_MODES["balanced"])
        self._poll_interval_ms = int(preset["poll_ms"])
        self._ocr_min_interval_sec = float(preset["ocr_interval_sec"])
        self._debounce_sec = float(preset["debounce_sec"])
        self._fuzzy_ratio = float(preset["fuzzy_ratio"])
        self._debouncer.set_config(self._debounce_sec, self._fuzzy_ratio)

    def run(self) -> None:
        engine = ScreenOCREngine()
        self._debouncer.reset()
        self._translator.clear_context()

        last_ocr_time = 0.0
        latest_ocr_text = ""
        last_displayed_ocr = ""
        black_streak = 0
        drm_warned = False
        failure_count = 0
        retry_at = 0.0

        if not self._should_stop():
            self.status_changed.emit("Ready")

        try:
            while not self._should_stop():
                now = time.monotonic()

                try:
                    capture = engine.capture_region(self._region)
                except Exception as exc:
                    if not self._should_stop():
                        self.status_changed.emit("Error")
                        self.error_occurred.emit(f"จับภาพหน้าจอล้มเหลว: {exc}")
                    break

                if self._should_stop():
                    break

                # Detect pure-black frames (common with DRM / Hardware Acceleration)
                if capture.is_black_frame:
                    black_streak += 1
                    if black_streak >= self._black_frame_limit and not drm_warned:
                        drm_warned = True
                        self.warning_emitted.emit(
                            "ตรวจพบภาพสีดำต่อเนื่อง (อาจติด DRM) กรุณาปิด Hardware Acceleration ในเบราว์เซอร์"
                        )
                else:
                    if drm_warned:
                        self.warning_emitted.emit("")
                    black_streak = 0
                    drm_warned = False

                # Only run OCR when pixels actually changed (saves CPU)
                if capture.changed and (now - last_ocr_time) >= self._ocr_min_interval_sec:
                    last_ocr_time = now
                    try:
                        ocr_text = engine.run_ocr(capture.image, lang=self._source_lang)
                    except OCREngineError as exc:
                        if not self._should_stop():
                            self.status_changed.emit("Error")
                            self.error_occurred.emit(str(exc))
                        break

                    if self._should_stop():
                        break

                    latest_ocr_text = (
                        ocr_text if is_valid_subtitle_text(ocr_text, lang=self._source_lang) else ""
                    )

                # Apply mode-configured debounce + fuzzy matching before calling API
                stable_text = self._debouncer.update(latest_ocr_text, now=now)

                if stable_text is not None and not self._should_stop():
                    if not stable_text:
                        if last_displayed_ocr:
                            last_displayed_ocr = ""
                            self.subtitle_ready.emit("", "")
                            self.status_changed.emit("Idle")
                    elif now < retry_at:
                        # Backing off after an API error: keep this line pending, don't call yet
                        self._debouncer.clear_last_emitted()
                    elif not is_same_text(stable_text, last_displayed_ocr):
                        self.status_changed.emit("Translating")
                        self.preview_updated.emit(stable_text, "กำลังแปล...")
                        try:
                            translated, _from_cache = self._translator.translate(
                                stable_text, source_lang=self._source_lang
                            )
                            if self._should_stop():
                                break
                            failure_count = 0
                            last_displayed_ocr = stable_text
                            self.subtitle_ready.emit(translated, stable_text)
                            self.preview_updated.emit(stable_text, translated)
                            self.stats_updated.emit(
                                self._translator.api_call_count,
                                self._translator.cache_hit_count,
                            )
                            self.warning_emitted.emit("")
                            self.status_changed.emit("Ready")
                        except TranslatorAuthError as exc:
                            if not self._should_stop():
                                self.status_changed.emit("Error")
                                self.error_occurred.emit(str(exc))
                            break
                        except TranslatorAPIError as exc:
                            if self._should_stop():
                                break
                            self._debouncer.clear_last_emitted()
                            self.warning_emitted.emit(str(exc))
                            self.status_changed.emit("Error")
                            # Don't leave the previous line's translation up while waiting
                            if last_displayed_ocr:
                                last_displayed_ocr = ""
                                self.subtitle_ready.emit("", "")
                            delay = min(RETRY_BASE_SEC * 2 ** min(failure_count, 10), RETRY_MAX_SEC)
                            failure_count += 1
                            retry_at = time.monotonic() + delay

                self._stop_event.wait(self._poll_interval_ms / 1000.0)
        finally:
            engine.close()


DEFAULT_STYLE: Dict[str, Any] = {
    "font_family": "Tahoma",
    "font_bold": True,
    "font_italic": False,
    "text_color": "#ffffff",
    "outline_color": "#000000",
    "outline_width": 2,
    "bg_color": "#000000",
    "bg_radius": 10,
    "alignment": "center",
    "cover_mode": False,
}


class SubtitleStyleDialog(QDialog):
    """Native Windows 11 dark dialog for customizing subtitle typography and Cover Mode."""

    style_changed = Signal(dict)

    def __init__(self, current_style: Dict[str, Any], parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("ปรับแต่งรูปแบบซับ — Luma")
        self.setFixedWidth(380)
        self._style = dict(DEFAULT_STYLE)
        self._style.update(current_style)

        self._init_ui()
        self._apply_styles()
        self._sync_controls()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        _enable_windows_dark_titlebar(int(self.winId()))

    def _init_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(12)

        # Cover Mode card
        cover_box = QFrame()
        cover_box.setObjectName("surface")
        c_lay = QVBoxLayout(cover_box)
        c_lay.setContentsMargins(12, 10, 12, 10)
        c_lay.setSpacing(3)

        self._cover_chk = QCheckBox("ปิดทับซับเดิมเต็มกรอบ (Cover Mode)")
        self._cover_chk.setObjectName("coverChk")
        self._cover_chk.toggled.connect(self._on_cover_toggled)
        c_lay.addWidget(self._cover_chk)

        cover_hint = QLabel("กางพื้นหลังซับเต็มความกว้างของกรอบที่เลือก เพื่อปิดซับภาษาเดิมให้มิด 100%")
        cover_hint.setObjectName("hintText")
        cover_hint.setWordWrap(True)
        c_lay.addWidget(cover_hint)
        root.addWidget(cover_box)

        # Typography & Colors surface
        box = QFrame()
        box.setObjectName("surface")
        lay = QVBoxLayout(box)
        lay.setContentsMargins(12, 12, 12, 12)
        lay.setSpacing(10)

        # Font family
        font_row = QHBoxLayout()
        font_lbl = QLabel("ฟอนต์ซับ")
        font_lbl.setFixedWidth(88)
        self._font_combo = QFontComboBox()
        self._font_combo.setFixedHeight(30)
        self._font_combo.currentFontChanged.connect(self._on_font_family_changed)
        font_row.addWidget(font_lbl)
        font_row.addWidget(self._font_combo, 1)
        lay.addLayout(font_row)

        # Bold / Italic + Alignment
        bi_row = QHBoxLayout()
        bi_lbl = QLabel("สไตล์ / จัดแนว")
        bi_lbl.setFixedWidth(88)
        self._bold_btn = QPushButton("B")
        self._bold_btn.setObjectName("toggleSmall")
        self._bold_btn.setCheckable(True)
        self._bold_btn.setFixedSize(32, 28)
        self._bold_btn.setStyleSheet("font-weight: 800;")
        self._bold_btn.toggled.connect(self._on_bold_toggled)

        self._italic_btn = QPushButton("I")
        self._italic_btn.setObjectName("toggleSmall")
        self._italic_btn.setCheckable(True)
        self._italic_btn.setFixedSize(32, 28)
        self._italic_btn.setStyleSheet("font-style: italic; font-weight: 600;")
        self._italic_btn.toggled.connect(self._on_italic_toggled)

        self._align_combo = QComboBox()
        self._align_combo.setFixedHeight(28)
        self._align_combo.addItem("กึ่งกลาง", "center")
        self._align_combo.addItem("ชิดซ้าย", "left")
        self._align_combo.addItem("ชิดขวา", "right")
        self._align_combo.currentIndexChanged.connect(self._on_align_changed)

        bi_row.addWidget(bi_lbl)
        bi_row.addWidget(self._bold_btn)
        bi_row.addWidget(self._italic_btn)
        bi_row.addSpacing(4)
        bi_row.addWidget(self._align_combo, 1)
        lay.addLayout(bi_row)

        # Text color swatches + picker
        tc_row = QHBoxLayout()
        tc_lbl = QLabel("สีตัวอักษร")
        tc_lbl.setFixedWidth(88)
        tc_row.addWidget(tc_lbl)

        for hex_c, tip in (
            ("#ffffff", "ขาว"),
            ("#ffe066", "เหลืองหนังโรง"),
            ("#bae6fd", "ฟ้าอ่อน"),
            ("#bbf7d0", "เขียวอ่อน"),
        ):
            sw = QPushButton("")
            sw.setFixedSize(24, 24)
            sw.setToolTip(tip)
            sw.setCursor(Qt.CursorShape.PointingHandCursor)
            sw.setStyleSheet(
                f"background-color: {hex_c}; border: 1px solid #525252; border-radius: 5px;"
            )
            sw.clicked.connect(lambda _=False, c=hex_c: self._set_text_color(c))
            tc_row.addWidget(sw)

        self._text_color_btn = QPushButton("เลือกสี...")
        self._text_color_btn.setObjectName("secondaryBtn")
        self._text_color_btn.setFixedHeight(26)
        self._text_color_btn.clicked.connect(self._pick_text_color)
        tc_row.addWidget(self._text_color_btn, 1)
        lay.addLayout(tc_row)

        # Outline width + color
        ol_row = QHBoxLayout()
        ol_lbl = QLabel("ขอบตัวอักษร")
        ol_lbl.setFixedWidth(88)
        self._outline_slider = QSlider(Qt.Orientation.Horizontal)
        self._outline_slider.setRange(0, 4)
        self._outline_slider.setFixedHeight(22)
        self._outline_slider.valueChanged.connect(self._on_outline_width_changed)
        self._outline_val = QLabel("2 px")
        self._outline_val.setFixedWidth(36)
        self._outline_val.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self._outline_color_btn = QPushButton("")
        self._outline_color_btn.setFixedSize(26, 24)
        self._outline_color_btn.setToolTip("เลือกสีขอบตัวอักษร")
        self._outline_color_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._outline_color_btn.clicked.connect(self._pick_outline_color)
        ol_row.addWidget(ol_lbl)
        ol_row.addWidget(self._outline_slider, 1)
        ol_row.addWidget(self._outline_val)
        ol_row.addWidget(self._outline_color_btn)
        lay.addLayout(ol_row)

        # Background color + corner radius
        bg_row = QHBoxLayout()
        bg_lbl = QLabel("มุมกล่อง / สี")
        bg_lbl.setFixedWidth(88)
        self._radius_slider = QSlider(Qt.Orientation.Horizontal)
        self._radius_slider.setRange(0, 24)
        self._radius_slider.setFixedHeight(22)
        self._radius_slider.valueChanged.connect(self._on_radius_changed)
        self._radius_val = QLabel("10 px")
        self._radius_val.setFixedWidth(36)
        self._radius_val.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self._bg_color_btn = QPushButton("")
        self._bg_color_btn.setFixedSize(26, 24)
        self._bg_color_btn.setToolTip("เลือกสีพื้นหลังกล่องซับ")
        self._bg_color_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._bg_color_btn.clicked.connect(self._pick_bg_color)
        bg_row.addWidget(bg_lbl)
        bg_row.addWidget(self._radius_slider, 1)
        bg_row.addWidget(self._radius_val)
        bg_row.addWidget(self._bg_color_btn)
        lay.addLayout(bg_row)

        root.addWidget(box)

        # Bottom buttons
        btn_row = QHBoxLayout()
        reset_btn = QPushButton("รีเซ็ตค่าเริ่มต้น")
        reset_btn.setObjectName("secondaryBtn")
        reset_btn.setMinimumHeight(32)
        reset_btn.clicked.connect(self._reset_defaults)
        btn_row.addWidget(reset_btn)
        btn_row.addStretch()

        done_btn = QPushButton("เสร็จสิ้น")
        done_btn.setObjectName("primaryBtn")
        done_btn.setMinimumSize(96, 32)
        done_btn.clicked.connect(self.accept)
        btn_row.addWidget(done_btn)
        root.addLayout(btn_row)

    def _apply_styles(self) -> None:
        self.setStyleSheet(
            """
            QDialog {
                background-color: #191919;
                color: #f0f0f0;
                font-family: "Leelawadee UI", "Tahoma", "Segoe UI", sans-serif;
                font-size: 12.5px;
            }
            QFrame#surface {
                background-color: #222222;
                border: 1px solid #2e2e2e;
                border-radius: 8px;
            }
            QLabel {
                background: transparent;
                color: #d4d4d4;
            }
            QLabel#hintText {
                color: #8a8a8a;
                font-size: 11px;
                padding-left: 22px;
            }
            QCheckBox#coverChk {
                color: #f0f0f0;
                font-weight: 600;
                spacing: 8px;
            }
            QComboBox {
                background-color: #1c1c1c;
                color: #f0f0f0;
                border: 1px solid #363636;
                border-radius: 6px;
                padding: 3px 8px;
            }
            QComboBox QAbstractItemView {
                background-color: #222222;
                color: #f0f0f0;
                selection-background-color: #2563eb;
            }
            QPushButton#primaryBtn {
                background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #4f46e5, stop:1 #0ea5e9);
                color: #ffffff;
                border: none;
                border-radius: 7px;
                font-weight: 600;
                padding: 6px 14px;
            }
            QPushButton#primaryBtn:hover {
                background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #6366f1, stop:1 #38bdf8);
            }
            QPushButton#secondaryBtn {
                background-color: #272727;
                color: #e5e5e5;
                border: 1px solid #353535;
                border-radius: 6px;
                padding: 5px 10px;
            }
            QPushButton#secondaryBtn:hover { background-color: #303030; }
            QPushButton#toggleSmall {
                background-color: #272727;
                color: #d4d4d4;
                border: 1px solid #353535;
                border-radius: 5px;
            }
            QPushButton#toggleSmall:checked {
                background-color: #1e3a5f;
                border-color: #3b82f6;
                color: #ffffff;
            }
            QSlider::groove:horizontal {
                height: 4px;
                background: #33333a;
                border-radius: 2px;
            }
            QSlider::sub-page:horizontal {
                background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #6366f1, stop:1 #38bdf8);
                border-radius: 2px;
            }
            QSlider::handle:horizontal {
                background: #f4f4f5;
                border: none;
                width: 14px;
                height: 14px;
                margin: -5px 0;
                border-radius: 7px;
            }
            QSlider::handle:horizontal:hover {
                background: #ffffff;
            }
            """
        )

    def _sync_controls(self) -> None:
        self._cover_chk.blockSignals(True)
        self._cover_chk.setChecked(bool(self._style["cover_mode"]))
        self._cover_chk.blockSignals(False)

        self._font_combo.blockSignals(True)
        self._font_combo.setCurrentFont(QFont(str(self._style["font_family"])))
        self._font_combo.blockSignals(False)

        self._bold_btn.blockSignals(True)
        self._bold_btn.setChecked(bool(self._style["font_bold"]))
        self._bold_btn.blockSignals(False)

        self._italic_btn.blockSignals(True)
        self._italic_btn.setChecked(bool(self._style["font_italic"]))
        self._italic_btn.blockSignals(False)

        self._align_combo.blockSignals(True)
        idx = self._align_combo.findData(self._style["alignment"])
        if idx >= 0:
            self._align_combo.setCurrentIndex(idx)
        self._align_combo.blockSignals(False)

        self._outline_slider.blockSignals(True)
        self._outline_slider.setValue(int(self._style["outline_width"]))
        self._outline_val.setText(f"{self._style['outline_width']} px")
        self._outline_slider.blockSignals(False)

        self._radius_slider.blockSignals(True)
        self._radius_slider.setValue(int(self._style["bg_radius"]))
        self._radius_val.setText(f"{self._style['bg_radius']} px")
        self._radius_slider.blockSignals(False)

        self._refresh_color_buttons()

    def _refresh_color_buttons(self) -> None:
        self._outline_color_btn.setStyleSheet(
            f"background-color: {self._style['outline_color']}; border: 1px solid #666; border-radius: 5px;"
        )
        self._bg_color_btn.setStyleSheet(
            f"background-color: {self._style['bg_color']}; border: 1px solid #666; border-radius: 5px;"
        )

    def _emit_change(self) -> None:
        self.style_changed.emit(dict(self._style))

    def _on_cover_toggled(self, checked: bool) -> None:
        self._style["cover_mode"] = checked
        self._emit_change()

    def _on_font_family_changed(self, font: QFont) -> None:
        self._style["font_family"] = font.family()
        self._emit_change()

    def _on_bold_toggled(self, checked: bool) -> None:
        self._style["font_bold"] = checked
        self._emit_change()

    def _on_italic_toggled(self, checked: bool) -> None:
        self._style["font_italic"] = checked
        self._emit_change()

    def _on_align_changed(self) -> None:
        self._style["alignment"] = str(self._align_combo.currentData())
        self._emit_change()

    def _set_text_color(self, hex_color: str) -> None:
        self._style["text_color"] = hex_color
        self._emit_change()

    def _pick_text_color(self) -> None:
        c = QColorDialog.getColor(QColor(self._style["text_color"]), self, "เลือกสีตัวอักษรซับ")
        if c.isValid():
            self._set_text_color(c.name())

    def _on_outline_width_changed(self, value: int) -> None:
        self._style["outline_width"] = value
        self._outline_val.setText(f"{value} px")
        self._emit_change()

    def _pick_outline_color(self) -> None:
        c = QColorDialog.getColor(QColor(self._style["outline_color"]), self, "เลือกสีขอบตัวอักษร")
        if c.isValid():
            self._style["outline_color"] = c.name()
            self._refresh_color_buttons()
            self._emit_change()

    def _on_radius_changed(self, value: int) -> None:
        self._style["bg_radius"] = value
        self._radius_val.setText(f"{value} px")
        self._emit_change()

    def _pick_bg_color(self) -> None:
        c = QColorDialog.getColor(QColor(self._style["bg_color"]), self, "เลือกสีพื้นหลังกล่องซับ")
        if c.isValid():
            self._style["bg_color"] = c.name()
            self._refresh_color_buttons()
            self._emit_change()

    def _reset_defaults(self) -> None:
        self._style = dict(DEFAULT_STYLE)
        self._sync_controls()
        self._emit_change()


class GlossaryDialog(QDialog):
    """Modal dialog for managing character names & custom terminology glossary."""

    def __init__(self, current_text: str = "", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("พจนานุกรมชื่อตัวละคร / ศัพท์เฉพาะ")
        self.setFixedWidth(440)
        self._init_ui(current_text)
        self._apply_styles()
        self._update_count()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        _enable_windows_dark_titlebar(int(self.winId()))

    def _init_ui(self, current_text: str) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        hint = QLabel(
            "ใส่คำละ 1 บรรทัด รูปแบบ  คำต้นฉบับ = คำแปลไทย  (รองรับ = , -> , => , :)\n"
            "AI จะยึดคำแปลเหล่านี้ให้ตรงกันตลอดเรื่อง (บรรทัดที่ขึ้นต้นด้วย # คือคอมเมนต์)"
        )
        hint.setObjectName("hintLbl")
        hint.setWordWrap(True)
        root.addWidget(hint)

        self._editor = QPlainTextEdit()
        self._editor.setObjectName("glossaryEditor")
        self._editor.setMinimumHeight(210)
        self._editor.setPlaceholderText(
            "# ตัวอย่าง:\n"
            "Gojo Satoru = โกะโจ ซาโตรุ\n"
            "Domain Expansion = กางอาณาเขต\n"
            "Senpai = รุ่นพี่"
        )
        self._editor.setPlainText(current_text or "")
        self._editor.textChanged.connect(self._update_count)
        root.addWidget(self._editor)

        meta_row = QHBoxLayout()
        self._count_lbl = QLabel("พบ 0 คำที่ใช้งานได้")
        self._count_lbl.setObjectName("countLbl")
        meta_row.addWidget(self._count_lbl)
        meta_row.addStretch()

        clear_btn = QPushButton("ล้างทั้งหมด")
        clear_btn.setObjectName("linkBtn")
        clear_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        clear_btn.clicked.connect(self._editor.clear)
        meta_row.addWidget(clear_btn)
        root.addLayout(meta_row)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        btn_row.addStretch()

        cancel_btn = QPushButton("ยกเลิก")
        cancel_btn.setObjectName("secondaryBtn")
        cancel_btn.setFixedHeight(34)
        cancel_btn.setMinimumWidth(84)
        cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(cancel_btn)

        save_btn = QPushButton("บันทึก")
        save_btn.setObjectName("primaryBtn")
        save_btn.setFixedHeight(34)
        save_btn.setMinimumWidth(96)
        save_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        save_btn.clicked.connect(self.accept)
        btn_row.addWidget(save_btn)

        root.addLayout(btn_row)

    def _apply_styles(self) -> None:
        self.setStyleSheet(
            """
            QDialog {
                background-color: #1b1b1f;
                color: #f3f3f3;
                font-family: "Segoe UI", "Tahoma", sans-serif;
            }
            QLabel#hintLbl {
                color: #a1a1aa;
                font-size: 11.5px;
            }
            QLabel#countLbl {
                color: #93c5fd;
                font-size: 11.5px;
            }
            QPlainTextEdit#glossaryEditor {
                background-color: #141418;
                color: #f4f4f5;
                border: 1px solid #30303a;
                border-radius: 8px;
                padding: 8px 10px;
                font-family: "Consolas", "Tahoma", monospace;
                font-size: 12.5px;
                selection-background-color: #2563eb;
            }
            QPlainTextEdit#glossaryEditor:focus {
                border-color: #3b82f6;
            }
            QPushButton#primaryBtn {
                background-color: #2563eb;
                color: #ffffff;
                border: none;
                border-radius: 7px;
                font-size: 12.5px;
                font-weight: 600;
                padding: 0 14px;
            }
            QPushButton#primaryBtn:hover {
                background-color: #3b82f6;
            }
            QPushButton#secondaryBtn {
                background-color: #27272e;
                color: #e4e4e7;
                border: 1px solid #35353f;
                border-radius: 7px;
                font-size: 12.5px;
                padding: 0 12px;
            }
            QPushButton#secondaryBtn:hover {
                background-color: #303039;
            }
            QPushButton#linkBtn {
                background: transparent;
                border: none;
                color: #a1a1aa;
                font-size: 11.5px;
            }
            QPushButton#linkBtn:hover {
                color: #f87171;
            }
            """
        )

    def _update_count(self) -> None:
        count = len(parse_glossary(self._editor.toPlainText()))
        self._count_lbl.setText(f"พบ {count} คำที่ใช้งานได้")

    def glossary_text(self) -> str:
        return self._editor.toPlainText().strip()


def _format_srt_timestamp(seconds: float) -> str:
    ms_total = max(0, int(round(seconds * 1000)))
    hours, rem = divmod(ms_total, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{ms:03d}"


def format_srt(entries: List[Dict[str, Any]], include_original: bool = False) -> str:
    """Export subtitle history entries into standard SubRip (.srt) format."""
    blocks: List[str] = []
    for idx, item in enumerate(entries, start=1):
        start = float(item.get("start_sec", 0.0))
        end = item.get("end_sec")
        if end is None or float(end) <= start + 0.25:
            end_val = start + 3.0
        else:
            end_val = float(end)
        th = str(item.get("translated", "")).strip()
        orig = str(item.get("original", "")).strip()
        if not th:
            continue
        body = f"{orig}\n{th}" if (include_original and orig) else th
        blocks.append(
            f"{idx}\n"
            f"{_format_srt_timestamp(start)} --> {_format_srt_timestamp(end_val)}\n"
            f"{body}"
        )
    return "\n\n".join(blocks) + ("\n" if blocks else "")


def format_txt(entries: List[Dict[str, Any]], include_original: bool = True) -> str:
    """Export subtitle history entries into readable plain text."""
    lines: List[str] = []
    for item in entries:
        wt = str(item.get("wall_time", "")).strip()
        prefix = f"[{wt}] " if wt else ""
        th = str(item.get("translated", "")).strip()
        orig = str(item.get("original", "")).strip()
        if not th:
            continue
        if include_original and orig:
            lines.append(f"{prefix}{orig}\n    {th}")
        else:
            lines.append(f"{prefix}{th}")
    return "\n".join(lines) + ("\n" if lines else "")


class SubtitleHistoryDialog(QDialog):
    """Session subtitle history viewer with .srt and .txt export."""

    history_cleared = Signal()

    def __init__(
        self,
        entries: List[Dict[str, Any]],
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("ประวัติซับไตเติล & Export")
        self.resize(500, 440)
        self._entries = entries
        self._init_ui()
        self._apply_styles()
        self._refresh_view()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        _enable_windows_dark_titlebar(int(self.winId()))

    def _init_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        top_row = QHBoxLayout()
        self._count_lbl = QLabel("ทั้งหมด 0 บรรทัด")
        self._count_lbl.setObjectName("countLbl")
        top_row.addWidget(self._count_lbl)
        top_row.addStretch()

        self._include_orig_chk = QCheckBox("รวมซับต้นฉบับ")
        self._include_orig_chk.setChecked(True)
        self._include_orig_chk.toggled.connect(self._refresh_view)
        top_row.addWidget(self._include_orig_chk)
        root.addLayout(top_row)

        self._viewer = QPlainTextEdit()
        self._viewer.setObjectName("historyViewer")
        self._viewer.setReadOnly(True)
        self._viewer.setPlaceholderText("ยังไม่มีประวัติการแปลในเซสชันนี้")
        root.addWidget(self._viewer, 1)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)

        clear_btn = QPushButton("ล้างประวัติ")
        clear_btn.setObjectName("linkBtn")
        clear_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        clear_btn.clicked.connect(self._clear_history)
        btn_row.addWidget(clear_btn)
        btn_row.addStretch()

        export_txt_btn = QPushButton("Export .txt")
        export_txt_btn.setObjectName("secondaryBtn")
        export_txt_btn.setFixedHeight(34)
        export_txt_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        export_txt_btn.clicked.connect(self._export_txt)
        btn_row.addWidget(export_txt_btn)

        export_srt_btn = QPushButton("Export .srt")
        export_srt_btn.setObjectName("primaryBtn")
        export_srt_btn.setFixedHeight(34)
        export_srt_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        export_srt_btn.clicked.connect(self._export_srt)
        btn_row.addWidget(export_srt_btn)

        close_btn = QPushButton("ปิด")
        close_btn.setObjectName("secondaryBtn")
        close_btn.setFixedHeight(34)
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.clicked.connect(self.accept)
        btn_row.addWidget(close_btn)

        root.addLayout(btn_row)

    def _apply_styles(self) -> None:
        self.setStyleSheet(
            """
            QDialog {
                background-color: #1b1b1f;
                color: #f3f3f3;
                font-family: "Segoe UI", "Tahoma", sans-serif;
            }
            QLabel#countLbl {
                color: #93c5fd;
                font-size: 12px;
            }
            QCheckBox {
                color: #d4d4d8;
                font-size: 12px;
                spacing: 6px;
            }
            QPlainTextEdit#historyViewer {
                background-color: #141418;
                color: #f4f4f5;
                border: 1px solid #30303a;
                border-radius: 8px;
                padding: 8px 10px;
                font-family: "Tahoma", "Segoe UI", sans-serif;
                font-size: 12.5px;
                selection-background-color: #2563eb;
            }
            QPushButton#primaryBtn {
                background-color: #2563eb;
                color: #ffffff;
                border: none;
                border-radius: 7px;
                font-size: 12.5px;
                font-weight: 600;
                padding: 0 14px;
            }
            QPushButton#primaryBtn:hover {
                background-color: #3b82f6;
            }
            QPushButton#secondaryBtn {
                background-color: #27272e;
                color: #e4e4e7;
                border: 1px solid #35353f;
                border-radius: 7px;
                font-size: 12.5px;
                padding: 0 12px;
            }
            QPushButton#secondaryBtn:hover {
                background-color: #303039;
            }
            QPushButton#linkBtn {
                background: transparent;
                border: none;
                color: #a1a1aa;
                font-size: 11.5px;
            }
            QPushButton#linkBtn:hover {
                color: #f87171;
            }
            """
        )

    def _refresh_view(self) -> None:
        self._count_lbl.setText(f"ทั้งหมด {len(self._entries)} บรรทัด")
        self._viewer.setPlainText(
            format_txt(self._entries, include_original=self._include_orig_chk.isChecked())
        )
        sb = self._viewer.verticalScrollBar()
        sb.setValue(sb.maximum())

    def _clear_history(self) -> None:
        if not self._entries:
            return
        self._entries.clear()
        self.history_cleared.emit()
        self._refresh_view()

    def _export_srt(self) -> None:
        if not self._entries:
            QMessageBox.information(self, "ไม่มีข้อมูล", "ยังไม่มีประวัติซับสำหรับส่งออก")
            return
        path, _ = QFileDialog.getSaveFileName(
            self,
            "บันทึกไฟล์ซับไตเติล (.srt)",
            "luma_subtitles.srt",
            "SubRip Subtitle (*.srt)",
        )
        if not path:
            return
        try:
            content = format_srt(
                self._entries,
                include_original=self._include_orig_chk.isChecked(),
            )
            Path(path).write_text(content, encoding="utf-8-sig")
            QMessageBox.information(self, "ส่งออกสำเร็จ", f"บันทึกไฟล์แล้ว:\n{path}")
        except Exception as exc:
            QMessageBox.critical(self, "ส่งออกไม่สำเร็จ", str(exc))

    def _export_txt(self) -> None:
        if not self._entries:
            QMessageBox.information(self, "ไม่มีข้อมูล", "ยังไม่มีประวัติซับสำหรับส่งออก")
            return
        path, _ = QFileDialog.getSaveFileName(
            self,
            "บันทึกประวัติซับ (.txt)",
            "luma_subtitles.txt",
            "Text File (*.txt)",
        )
        if not path:
            return
        try:
            content = format_txt(
                self._entries,
                include_original=self._include_orig_chk.isChecked(),
            )
            Path(path).write_text(content, encoding="utf-8-sig")
            QMessageBox.information(self, "ส่งออกสำเร็จ", f"บันทึกไฟล์แล้ว:\n{path}")
        except Exception as exc:
            QMessageBox.critical(self, "ส่งออกไม่สำเร็จ", str(exc))


class ControlPanel(QMainWindow):
    """Clean, native Windows 11 dark utility UI for Luma."""

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("Luma")
        self.setFixedWidth(404)
        self._pinned = True
        self.setWindowFlags(self.windowFlags() | Qt.WindowType.WindowStaysOnTopHint)

        icon = _load_app_icon()
        if not icon.isNull():
            self.setWindowIcon(icon)

        self._capture_region: Optional[Dict[str, int]] = None
        self._logical_rect: Optional[QRect] = None
        self._overlay_custom_center: Optional[Tuple[int, int]] = None
        self._region_presets: Dict[str, Dict[str, Any]] = {}
        self._bilingual_mode: bool = False
        self._subtitle_history: List[Dict[str, Any]] = []
        self._session_start_mono: Optional[float] = None
        self._subtitle_style: Dict[str, Any] = dict(DEFAULT_STYLE)
        self._provider: str = "gemini"  # "gemini" or "ollama"
        self._gemini_model: str = DEFAULT_MODEL
        self._env_gemini_model: str = ""  # GEMINI_MODEL value last applied from .env
        self._ollama_model: str = DEFAULT_OLLAMA_MODEL
        self._ollama_url: str = DEFAULT_OLLAMA_URL
        self._glossary_text: str = ""
        self._tray_icon: Optional[QSystemTrayIcon] = None
        self._overlay_hidden_by_hotkey: bool = False
        self._hotkeys_registered: bool = False
        self._hotkey_filter: Optional[_GlobalHotkeyFilter] = None
        self._translator: Optional[_BaseSubtitleTranslator] = None
        self._worker: Optional[TranslationWorker] = None
        self._stopping_workers: List[TranslationWorker] = []
        self._preview_active: bool = False
        self._move_mode: bool = False
        self._loading_settings: bool = False
        self._current_mode: str = "balanced"
        self._api_calls: int = 0
        self._cache_hits: int = 0

        self._overlay = SubtitleOverlay()
        self._overlay.position_changed.connect(self._on_overlay_moved)
        self._selector = RegionSelector()
        self._selector.region_selected.connect(self._on_region_selected)
        self._selector.selection_cancelled.connect(self._on_selection_cancelled)

        self._init_ui()
        self._apply_styles()
        self._restore_saved_settings()
        self._apply_env_model()
        self._populate_model_combo()
        self._refresh_preset_combo()
        self._update_glossary_button()
        self._update_history_button()
        self._init_system_tray()
        self._try_init_translator(show_dialog=False)
        self._refresh_language_notice()
        self._fit_height()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        _enable_windows_dark_titlebar(int(self.winId()))
        self._register_global_hotkeys()

    def _fit_height(self) -> None:
        """Resize to fit the content. adjustSize() stops at 2/3 of the screen and squashes rows."""
        layout = self.centralWidget().layout()
        layout.activate()
        self.layout().activate()  # refresh the window's minimum size so it can shrink again
        height = layout.sizeHint().height()
        if layout.hasHeightForWidth():
            height = max(height, layout.totalHeightForWidth(self.width()))
        screen = self.screen()
        if screen is not None:
            height = min(height, screen.availableGeometry().height() - 40)
        self.resize(self.width(), height)

    def changeEvent(self, event) -> None:  # noqa: N802
        super().changeEvent(event)
        # Re-check when the user comes back from installing a pack in Windows Settings
        if (
            event.type() == QEvent.Type.ActivationChange
            and self.isActiveWindow()
            and self._language_frame.isVisible()
        ):
            self._refresh_language_notice()

    def _init_ui(self) -> None:
        central = QWidget()
        central.setObjectName("canvas")
        self.setCentralWidget(central)

        root = QVBoxLayout(central)
        root.setContentsMargins(16, 14, 16, 12)
        root.setSpacing(10)

        # ── Top Toolbar ──────────────────────────────────────────────────────
        top_bar = QHBoxLayout()
        top_bar.setSpacing(6)

        self._status_dot = QLabel("●")
        self._status_dot.setObjectName("statusDot")
        top_bar.addWidget(self._status_dot)

        self._status_text = QLabel("หยุดทำงาน")
        self._status_text.setObjectName("statusText")
        top_bar.addWidget(self._status_text)
        top_bar.addStretch()

        # Clean English-only Provider Toggle (Gemini | Local) — zero Thai glyph crowding
        prov_pill = QFrame()
        prov_pill.setObjectName("segTrack")
        pp_lay = QHBoxLayout(prov_pill)
        pp_lay.setContentsMargins(2, 2, 2, 2)
        pp_lay.setSpacing(2)
        self._prov_group = QButtonGroup(self)
        self._prov_group.setExclusive(True)

        self._prov_gemini_btn = QPushButton("Gemini")
        self._prov_gemini_btn.setObjectName("segBtn")
        self._prov_gemini_btn.setFixedSize(72, 28)
        self._prov_gemini_btn.setCheckable(True)
        self._prov_gemini_btn.setChecked(True)
        self._prov_gemini_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._prov_group.addButton(self._prov_gemini_btn, 0)

        self._prov_ollama_btn = QPushButton("Local")
        self._prov_ollama_btn.setObjectName("segBtn")
        self._prov_ollama_btn.setFixedSize(64, 28)
        self._prov_ollama_btn.setCheckable(True)
        self._prov_ollama_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._prov_group.addButton(self._prov_ollama_btn, 1)

        self._prov_group.idClicked.connect(self._on_provider_seg_clicked)
        pp_lay.addWidget(self._prov_gemini_btn)
        pp_lay.addWidget(self._prov_ollama_btn)
        top_bar.addWidget(prov_pill)

        self._api_key_btn = QToolButton()
        self._api_key_btn.setObjectName("iconBtn")
        self._api_key_btn.setIcon(_make_vector_icon("key", "#b8b8b8", 15))
        self._api_key_btn.setIconSize(QSize(15, 15))
        self._api_key_btn.setToolTip("ตั้งค่า Gemini API Key / โมเดล Ollama")
        self._api_key_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._api_key_btn.clicked.connect(self._open_api_key_dialog)
        top_bar.addWidget(self._api_key_btn)

        self._pin_btn = QToolButton()
        self._pin_btn.setObjectName("iconBtn")
        self._pin_btn.setIcon(_make_vector_icon("pin", "#60a5fa", 15))
        self._pin_btn.setIconSize(QSize(15, 15))
        self._pin_btn.setToolTip("ปักหมุดให้อยู่บนสุด (เปิดอยู่)")
        self._pin_btn.setCheckable(True)
        self._pin_btn.setChecked(True)
        self._pin_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._pin_btn.clicked.connect(self._toggle_pin)
        top_bar.addWidget(self._pin_btn)

        root.addLayout(top_bar)

        # ── Primary Action Block ─────────────────────────────────────────────
        self._toggle_btn = QPushButton("  เริ่มแปลซับ")
        self._toggle_btn.setObjectName("primaryBtn")
        self._toggle_btn.setIcon(_make_vector_icon("play", "#ffffff", 14))
        self._toggle_btn.setIconSize(QSize(14, 14))
        self._toggle_btn.setFixedHeight(42)
        self._toggle_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._toggle_btn.clicked.connect(self._toggle_translation)
        root.addWidget(self._toggle_btn)

        sec_row = QHBoxLayout()
        sec_row.setSpacing(6)

        self._select_btn = QPushButton("กรอบซับ")
        self._select_btn.setObjectName("secondaryBtn")
        self._select_btn.setFixedHeight(34)
        self._select_btn.setToolTip("ลากเลือกตำแหน่งกรอบซับบนหน้าจอ")
        self._select_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._select_btn.clicked.connect(self._open_region_selector)
        sec_row.addWidget(self._select_btn, 1)

        self._move_btn = QPushButton("ย้ายซับ")
        self._move_btn.setObjectName("secondaryBtn")
        self._move_btn.setFixedHeight(34)
        self._move_btn.setCheckable(True)
        self._move_btn.setToolTip("ปลดล็อกเพื่อใช้เมาส์ลากย้ายกล่องซับไปวางตรงไหนก็ได้")
        self._move_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._move_btn.clicked.connect(self._toggle_move_mode)
        sec_row.addWidget(self._move_btn, 1)

        self._preview_btn = QPushButton("ทดสอบ")
        self._preview_btn.setObjectName("secondaryBtn")
        self._preview_btn.setFixedHeight(34)
        self._preview_btn.setCheckable(True)
        self._preview_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._preview_btn.setToolTip("แสดงข้อความตัวอย่างเพื่อปรับฟอนต์โดยไม่เสีย API")
        self._preview_btn.clicked.connect(self._toggle_preview)
        sec_row.addWidget(self._preview_btn, 1)
        root.addLayout(sec_row)

        self._region_label = QLabel("ยังไม่ได้เลือกกรอบซับ")
        self._region_label.setObjectName("mutedMeta")
        self._region_label.setFixedHeight(18)
        root.addWidget(self._region_label)

        # Region Presets Strip (save/switch capture regions per app/site)
        preset_row = QHBoxLayout()
        preset_row.setSpacing(6)

        self._preset_combo = QComboBox()
        self._preset_combo.setFixedHeight(28)
        self._preset_combo.setToolTip("เลือกโปรไฟล์กรอบซับที่บันทึกไว้ (เช่น Netflix, YouTube, เกม)")
        self._preset_combo.activated.connect(self._on_preset_selected)
        preset_row.addWidget(self._preset_combo, 1)

        self._save_preset_btn = QToolButton()
        self._save_preset_btn.setObjectName("iconBtn")
        self._save_preset_btn.setIcon(_make_vector_icon("save", "#b8b8b8", 14))
        self._save_preset_btn.setIconSize(QSize(14, 14))
        self._save_preset_btn.setFixedSize(28, 28)
        self._save_preset_btn.setToolTip("บันทึกกรอบซับปัจจุบันเป็นโปรไฟล์ใหม่")
        self._save_preset_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._save_preset_btn.clicked.connect(self._save_region_preset)
        preset_row.addWidget(self._save_preset_btn)

        self._del_preset_btn = QToolButton()
        self._del_preset_btn.setObjectName("iconBtn")
        self._del_preset_btn.setIcon(_make_vector_icon("trash", "#9e9e9e", 14))
        self._del_preset_btn.setIconSize(QSize(14, 14))
        self._del_preset_btn.setFixedSize(28, 28)
        self._del_preset_btn.setToolTip("ลบโปรไฟล์กรอบซับที่เลือกอยู่")
        self._del_preset_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._del_preset_btn.clicked.connect(self._delete_region_preset)
        preset_row.addWidget(self._del_preset_btn)
        root.addLayout(preset_row)

        # ── Single-Page Studio Settings Surface ──────────────────────────────
        settings_box = QFrame()
        settings_box.setObjectName("surface")
        settings_box.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        s_layout = QVBoxLayout(settings_box)
        s_layout.setContentsMargins(12, 12, 12, 12)
        s_layout.setSpacing(10)

        # 2-Column Language & Tone Dropdowns
        quick_row = QHBoxLayout()
        quick_row.setSpacing(8)

        self._lang_combo = QComboBox()
        self._lang_combo.setFixedHeight(32)
        for label, code in SUPPORTED_LANGUAGES:
            self._lang_combo.addItem(label, code)
        self._lang_combo.currentIndexChanged.connect(self._on_language_changed)
        quick_row.addWidget(self._lang_combo, 1)

        self._tone_combo = QComboBox()
        self._tone_combo.setFixedHeight(32)
        for code in ("general", "period", "anime", "raw"):
            self._tone_combo.addItem(TONE_PRESETS[code]["label"], code)
        self._tone_combo.currentIndexChanged.connect(self._on_tone_changed)
        quick_row.addWidget(self._tone_combo, 1)
        s_layout.addLayout(quick_row)

        # Model Selector + Glossary Button Row
        model_row = QHBoxLayout()
        model_row.setSpacing(8)

        self._model_combo = QComboBox()
        self._model_combo.setFixedHeight(32)
        self._model_combo.setEditable(True)
        self._model_combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self._model_combo.setToolTip("เลือกโมเดล AI หรือพิมพ์ชื่อโมเดลเองแล้วกด Enter")
        self._model_combo.activated.connect(self._on_model_changed)
        if self._model_combo.lineEdit() is not None:
            self._model_combo.lineEdit().editingFinished.connect(self._on_model_changed)
        model_row.addWidget(self._model_combo, 1)

        self._glossary_btn = QPushButton(" พจนานุกรม")
        self._glossary_btn.setObjectName("secondaryBtn")
        self._glossary_btn.setIcon(_make_vector_icon("book", "#d4d4d8", 14))
        self._glossary_btn.setIconSize(QSize(14, 14))
        self._glossary_btn.setFixedHeight(32)
        self._glossary_btn.setToolTip("ตั้งชื่อตัวละครและศัพท์เฉพาะเพื่อให้ AI แปลตรงกันตลอดเรื่อง")
        self._glossary_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._glossary_btn.clicked.connect(self._open_glossary_dialog)
        model_row.addWidget(self._glossary_btn)
        s_layout.addLayout(model_row)

        # Full-Width Speed / Economy Segmented Bar
        mode_pill = QFrame()
        mode_pill.setObjectName("segTrack")
        mp_lay = QHBoxLayout(mode_pill)
        mp_lay.setContentsMargins(3, 3, 3, 3)
        mp_lay.setSpacing(3)
        self._mode_group = QButtonGroup(self)
        self._mode_group.setExclusive(True)
        self._mode_buttons: Dict[str, QPushButton] = {}
        for idx, (code, label) in enumerate((("fast", "ไว"), ("balanced", "สมดุล"), ("economy", "ประหยัด"))):
            btn = QPushButton(label)
            btn.setObjectName("segBtn")
            btn.setFixedHeight(30)
            btn.setCheckable(True)
            btn.setChecked(code == "balanced")
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self._mode_group.addButton(btn, idx)
            self._mode_buttons[code] = btn
            mp_lay.addWidget(btn, 1)
        self._mode_group.idClicked.connect(self._on_mode_seg_clicked)
        s_layout.addWidget(mode_pill)

        s_layout.addWidget(self._make_hairline())

        # Font size
        font_row = QHBoxLayout()
        font_row.setSpacing(8)
        font_lbl = QLabel("ขนาดอักษร")
        font_lbl.setObjectName("fieldLabel")
        font_lbl.setFixedWidth(78)
        self._font_slider = QSlider(Qt.Orientation.Horizontal)
        self._font_slider.setFixedHeight(22)
        self._font_slider.setRange(16, 48)
        self._font_slider.setValue(26)
        self._font_slider.valueChanged.connect(self._on_font_size_changed)
        self._font_value = QLabel("26 px")
        self._font_value.setObjectName("valLabel")
        self._font_value.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self._font_value.setFixedWidth(46)
        font_row.addWidget(font_lbl)
        font_row.addWidget(self._font_slider, 1)
        font_row.addWidget(self._font_value)
        s_layout.addLayout(font_row)

        # Background opacity
        opacity_row = QHBoxLayout()
        opacity_row.setSpacing(8)
        opacity_lbl = QLabel("พื้นหลังซับ")
        opacity_lbl.setObjectName("fieldLabel")
        opacity_lbl.setFixedWidth(78)
        self._opacity_slider = QSlider(Qt.Orientation.Horizontal)
        self._opacity_slider.setFixedHeight(22)
        self._opacity_slider.setRange(0, 100)
        self._opacity_slider.setValue(70)
        self._opacity_slider.valueChanged.connect(self._on_opacity_changed)
        self._opacity_value = QLabel("70%")
        self._opacity_value.setObjectName("valLabel")
        self._opacity_value.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self._opacity_value.setFixedWidth(46)
        opacity_row.addWidget(opacity_lbl)
        opacity_row.addWidget(self._opacity_slider, 1)
        opacity_row.addWidget(self._opacity_value)
        s_layout.addLayout(opacity_row)

        # Vertical offset
        offset_row = QHBoxLayout()
        offset_row.setSpacing(8)
        offset_lbl = QLabel("ขยับขึ้น/ลง")
        offset_lbl.setObjectName("fieldLabel")
        offset_lbl.setFixedWidth(78)
        self._offset_slider = QSlider(Qt.Orientation.Horizontal)
        self._offset_slider.setFixedHeight(22)
        self._offset_slider.setRange(-250, 250)
        self._offset_slider.setValue(0)
        self._offset_slider.valueChanged.connect(self._on_offset_changed)
        self._offset_value = QLabel("0 px")
        self._offset_value.setObjectName("valLabel")
        self._offset_value.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self._offset_value.setFixedWidth(46)
        self._reset_offset_btn = QToolButton()
        self._reset_offset_btn.setObjectName("resetBtn")
        self._reset_offset_btn.setIcon(_make_vector_icon("reset", "#9e9e9e", 13))
        self._reset_offset_btn.setIconSize(QSize(13, 13))
        self._reset_offset_btn.setToolTip("รีเซ็ตตำแหน่งซับกลับไปกลางกรอบเดิม")
        self._reset_offset_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._reset_offset_btn.clicked.connect(self._reset_overlay_position)
        self._reset_offset_btn.hide()
        offset_row.addWidget(offset_lbl)
        offset_row.addWidget(self._offset_slider, 1)
        offset_row.addWidget(self._offset_value)
        offset_row.addWidget(self._reset_offset_btn)
        s_layout.addLayout(offset_row)

        s_layout.addWidget(self._make_hairline())

        # Quick Cover Mode + Bilingual Mode toggles + Custom Style Dialog button
        style_row = QHBoxLayout()
        style_row.setSpacing(8)

        self._cover_quick_chk = QCheckBox("ปิดทับซับเดิม")
        self._cover_quick_chk.setObjectName("quickChk")
        self._cover_quick_chk.setToolTip("ขยายพื้นหลังซับให้เต็มกรอบที่เลือก เพื่อปิดซับภาษาเดิมมิด 100%")
        self._cover_quick_chk.toggled.connect(self._on_quick_cover_toggled)
        style_row.addWidget(self._cover_quick_chk)

        self._bilingual_chk = QCheckBox("2 ภาษา")
        self._bilingual_chk.setObjectName("quickChk")
        self._bilingual_chk.setToolTip("แสดงซับต้นฉบับไว้ด้านบนคู่กับคำแปลภาษาไทย")
        self._bilingual_chk.toggled.connect(self._on_bilingual_toggled)
        style_row.addWidget(self._bilingual_chk)
        style_row.addStretch()

        self._style_btn = QPushButton("ปรับแต่งข้อความ...")
        self._style_btn.setObjectName("secondaryBtn")
        self._style_btn.setFixedHeight(30)
        self._style_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._style_btn.clicked.connect(self._open_style_dialog)
        style_row.addWidget(self._style_btn)
        s_layout.addLayout(style_row)

        root.addWidget(settings_box)

        # ── Compact Live Transcript Strip ────────────────────────────────────
        transcript_box = QFrame()
        transcript_box.setObjectName("surface")
        transcript_box.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        transcript_box.setFixedHeight(72)
        t_layout = QVBoxLayout(transcript_box)
        t_layout.setContentsMargins(12, 8, 12, 8)
        t_layout.setSpacing(3)

        self._last_orig_label = QLabel("ข้อความล่าสุดจะปรากฏที่นี่")
        self._last_orig_label.setObjectName("transcriptOrig")
        self._last_orig_label.setWordWrap(True)
        self._last_orig_label.setMaximumHeight(20)
        t_layout.addWidget(self._last_orig_label)

        self._last_th_label = QLabel("")
        self._last_th_label.setObjectName("transcriptThai")
        self._last_th_label.setWordWrap(True)
        self._last_th_label.setMaximumHeight(36)
        self._last_th_label.hide()
        t_layout.addWidget(self._last_th_label)
        t_layout.addStretch()
        self._transcript_box = transcript_box
        root.addWidget(transcript_box)

        # ── Missing OCR Language Pack Strip ──────────────────────────────────
        self._language_frame = QFrame()
        self._language_frame.setObjectName("warningStrip")
        l_layout = QVBoxLayout(self._language_frame)
        l_layout.setContentsMargins(10, 7, 8, 8)
        l_layout.setSpacing(6)

        self._language_label = QLabel("")
        self._language_label.setObjectName("warningText")
        self._language_label.setWordWrap(True)
        l_layout.addWidget(self._language_label)

        self._language_btn = QPushButton("เปิดหน้าติดตั้งภาษาของ Windows")
        self._language_btn.setObjectName("secondaryBtn")
        self._language_btn.setFixedHeight(28)
        self._language_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._language_btn.clicked.connect(self._open_language_settings)
        l_layout.addWidget(self._language_btn)

        self._language_frame.hide()
        root.addWidget(self._language_frame)

        # ── Quiet Warning Strip ──────────────────────────────────────────────
        self._warning_frame = QFrame()
        self._warning_frame.setObjectName("warningStrip")
        w_layout = QHBoxLayout(self._warning_frame)
        w_layout.setContentsMargins(10, 7, 8, 7)
        w_layout.setSpacing(6)

        self._warning_label = QLabel("")
        self._warning_label.setObjectName("warningText")
        self._warning_label.setWordWrap(True)
        w_layout.addWidget(self._warning_label, 1)

        close_warn = QToolButton()
        close_warn.setObjectName("warnCloseBtn")
        close_warn.setText("×")
        close_warn.clicked.connect(lambda: self._show_warning(""))
        w_layout.addWidget(close_warn, 0, Qt.AlignmentFlag.AlignTop)

        self._warning_frame.hide()
        root.addWidget(self._warning_frame)

        # ── Minimal Footer + Credit ──────────────────────────────────────────
        footer = QHBoxLayout()
        footer.setContentsMargins(2, 0, 2, 0)
        self._stats_label = QLabel("แปล 0 · แคช 0")
        self._stats_label.setObjectName("footerText")
        self._stats_label.setToolTip("คีย์ลัด: Ctrl+Alt+S เริ่ม/หยุดแปล | Ctrl+Alt+H ซ่อน/แสดงซับ")
        footer.addWidget(self._stats_label)
        footer.addStretch()

        credit_lbl = QLabel("Luma v1.0 · Made by achira2028")
        credit_lbl.setObjectName("footerText")
        credit_lbl.setToolTip("คีย์ลัด: Ctrl+Alt+S เริ่ม/หยุดแปล | Ctrl+Alt+H ซ่อน/แสดงซับ")
        footer.addWidget(credit_lbl)
        footer.addStretch()

        self._history_btn = QPushButton("ประวัติ")
        self._history_btn.setObjectName("linkBtn")
        self._history_btn.setToolTip("ดูประวัติซับที่แปลแล้วและส่งออกเป็น .srt / .txt")
        self._history_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._history_btn.clicked.connect(self._open_history_dialog)
        footer.addWidget(self._history_btn)

        clear_btn = QPushButton("ล้างแคช")
        clear_btn.setObjectName("linkBtn")
        clear_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        clear_btn.clicked.connect(self._clear_cache)
        footer.addWidget(clear_btn)
        root.addLayout(footer)

    @staticmethod
    def _make_hairline() -> QFrame:
        line = QFrame()
        line.setFrameShape(QFrame.Shape.HLine)
        line.setObjectName("hairline")
        return line

    def _apply_styles(self) -> None:
        self.setStyleSheet(
            """
            QWidget {
                font-family: "Tahoma", "Leelawadee UI", "Segoe UI", sans-serif;
            }
            QMainWindow, QWidget#canvas {
                background-color: #191919;
                color: #f0f0f0;
                font-size: 13px;
            }
            QLabel {
                background: transparent;
                color: #e5e5e5;
            }
            QLabel#statusDot {
                font-size: 10px;
                padding-right: 2px;
            }
            QLabel#statusText {
                font-size: 12.5px;
                font-weight: 600;
                color: #d4d4d4;
            }
            QLabel#mutedMeta {
                font-size: 11.5px;
                color: #8a8a8a;
                padding-left: 2px;
            }
            QFrame#surface {
                background-color: #222222;
                border: 1px solid #2e2e2e;
                border-radius: 8px;
            }
            QFrame#hairline {
                background-color: #2e2e2e;
                border: none;
                max-height: 1px;
            }
            QLabel#fieldLabel {
                font-size: 12.5px;
                color: #c8c8c8;
            }
            QLabel#valLabel {
                font-size: 12px;
                color: #9e9e9e;
            }
            QCheckBox#quickChk {
                color: #d4d4d8;
                font-size: 12px;
                spacing: 8px;
            }
            QCheckBox#quickChk::indicator {
                width: 15px;
                height: 15px;
                border-radius: 4px;
                border: 1px solid #4a4a52;
                background-color: #161619;
            }
            QCheckBox#quickChk::indicator:hover {
                border-color: #60a5fa;
            }
            QCheckBox#quickChk::indicator:checked {
                background-color: #3b82f6;
                border-color: #3b82f6;
            }
            QLabel#transcriptOrig {
                font-size: 11.5px;
                color: #8a8a8a;
            }
            QLabel#transcriptThai {
                font-size: 13.5px;
                font-weight: 600;
                color: #f3f3f3;
            }
            QLabel#footerText {
                font-size: 11.5px;
                color: #787878;
            }
            QPushButton#primaryBtn {
                background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #4f46e5, stop:1 #0ea5e9);
                color: #ffffff;
                border: none;
                border-radius: 8px;
                font-size: 13.5px;
                font-weight: 600;
                padding: 8px 14px;
            }
            QPushButton#primaryBtn:hover {
                background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #6366f1, stop:1 #38bdf8);
            }
            QPushButton#primaryBtn:pressed {
                background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #4338ca, stop:1 #0284c7);
            }
            QFrame#segTrack {
                background-color: #121215;
                border: 1px solid #2a2a30;
                border-radius: 7px;
            }
            QPushButton#segBtn {
                background-color: transparent;
                color: #8a8a93;
                border: none;
                border-radius: 5px;
                font-family: "Tahoma", "Leelawadee UI", sans-serif;
                font-size: 13px;
                font-weight: 400;
                padding: 0px 14px;
            }
            QPushButton#segBtn:hover {
                color: #e5e5e5;
            }
            QPushButton#segBtn:checked {
                background-color: #2b2b33;
                color: #ffffff;
                font-weight: 700;
            }
            QPushButton#dangerBtn {
                background-color: #c81e1e;
                color: #ffffff;
                border: none;
                border-radius: 7px;
                font-size: 13.5px;
                font-weight: 600;
                padding: 8px 14px;
            }
            QPushButton#dangerBtn:hover {
                background-color: #dc2626;
            }
            QPushButton#dangerBtn:pressed {
                background-color: #991b1b;
            }
            QPushButton#secondaryBtn {
                background-color: #272727;
                color: #e5e5e5;
                border: 1px solid #353535;
                border-radius: 7px;
                font-size: 12.5px;
                font-weight: 500;
                padding: 6px 10px;
            }
            QPushButton#secondaryBtn:hover {
                background-color: #303030;
                border-color: #424242;
            }
            QPushButton#secondaryBtn:checked {
                background-color: #1e3a5f;
                border-color: #3b82f6;
                color: #ffffff;
            }
            QToolButton#iconBtn {
                background-color: transparent;
                border: 1px solid transparent;
                border-radius: 6px;
                padding: 5px;
            }
            QToolButton#iconBtn:hover {
                background-color: #2a2a2a;
                border-color: #363636;
            }
            QToolButton#iconBtn:checked {
                background-color: #262626;
                border-color: #3a3a3a;
            }
            QToolButton#resetBtn {
                background-color: transparent;
                border: none;
                border-radius: 4px;
                padding: 3px;
            }
            QToolButton#resetBtn:hover {
                background-color: #303030;
            }
            QPushButton#linkBtn {
                background: transparent;
                border: none;
                color: #8a8a8a;
                font-size: 11.5px;
                padding: 2px 4px;
            }
            QPushButton#linkBtn:hover {
                color: #e5e5e5;
            }
            QComboBox {
                background-color: #1c1c20;
                color: #f0f0f0;
                border: 1px solid #34343c;
                border-radius: 6px;
                padding: 4px 10px;
                font-size: 12.5px;
            }
            QComboBox:hover {
                border-color: #4f4f5a;
            }
            QComboBox QLineEdit {
                background-color: transparent;
                color: #f0f0f0;
                border: none;
                selection-background-color: #2563eb;
            }
            QComboBox QAbstractItemView {
                background-color: #222226;
                color: #f0f0f0;
                border: 1px solid #383842;
                selection-background-color: #2563eb;
                outline: none;
            }
            QMenu {
                background-color: #222226;
                color: #f0f0f0;
                border: 1px solid #383842;
                border-radius: 6px;
                padding: 4px;
            }
            QMenu::item {
                padding: 6px 18px 6px 12px;
                border-radius: 4px;
            }
            QMenu::item:selected {
                background-color: #2563eb;
                color: #ffffff;
            }
            QMenu::separator {
                height: 1px;
                background: #34343c;
                margin: 4px 6px;
            }
            QSlider::groove:horizontal {
                height: 4px;
                background: #33333a;
                border-radius: 2px;
            }
            QSlider::sub-page:horizontal {
                background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #6366f1, stop:1 #38bdf8);
                border-radius: 2px;
            }
            QSlider::handle:horizontal {
                background: #f4f4f5;
                border: none;
                width: 14px;
                height: 14px;
                margin: -5px 0;
                border-radius: 7px;
            }
            QSlider::handle:horizontal:hover {
                background: #ffffff;
            }
            QFrame#warningStrip {
                background-color: #2c2112;
                border: 1px solid #5c431e;
                border-radius: 7px;
            }
            QLabel#warningText {
                color: #f3d093;
                font-size: 11.5px;
            }
            QToolButton#warnCloseBtn {
                background: transparent;
                border: none;
                color: #c9a66b;
                font-size: 14px;
                padding: 0 3px;
            }
            QToolButton#warnCloseBtn:hover {
                color: #ffffff;
            }
            """
        )
        self._set_status_badge("Idle")

    def _set_status_badge(self, status: str) -> None:
        mapping = {
            "Idle": ("#737373", "หยุดทำงาน"),
            "Ready": ("#22c55e", "พร้อมแปล"),
            "Translating": ("#3b82f6", "กำลังแปล..."),
            "Error": ("#ef4444", "ขัดข้อง"),
        }
        color, label = mapping.get(status, ("#737373", status))
        self._status_dot.setStyleSheet(f"color: {color}; font-size: 10px;")
        self._status_text.setText(label)

    def _toggle_pin(self, checked: bool) -> None:
        self._pinned = checked
        self._pin_btn.setIcon(
            _make_vector_icon("pin", "#60a5fa" if checked else "#8a8a8a", 15)
        )
        self._pin_btn.setToolTip(
            "ปักหมุดให้อยู่บนสุด (เปิดอยู่)" if checked else "ไม่ได้ปักหมุด"
        )
        was_visible = self.isVisible()
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, checked)
        if was_visible:
            self.show()
        self._persist_settings()

    def _toggle_move_mode(self, checked: bool) -> None:
        self._move_mode = checked
        self._move_btn.setText("ล็อกซับ" if checked else "ย้ายซับ")
        self._overlay.set_move_mode(checked)

    def _on_overlay_moved(self, center_x: int, center_y: int) -> None:
        self._overlay_custom_center = (center_x, center_y)
        self._reset_offset_btn.setVisible(True)
        self._persist_settings()

    def _reset_overlay_position(self) -> None:
        self._overlay_custom_center = None
        self._overlay.set_custom_center(None, None)
        self._offset_slider.setValue(0)
        self._reset_offset_btn.setVisible(False)
        self._persist_settings()

    def _apply_subtitle_style(self, style: Dict[str, Any], auto_bump_opacity: bool = False) -> None:
        prev_cover = bool(self._subtitle_style.get("cover_mode", False))
        self._subtitle_style.update(style)

        self._overlay.set_font_family(str(self._subtitle_style["font_family"]))
        self._overlay.set_font_bold(bool(self._subtitle_style["font_bold"]))
        self._overlay.set_font_italic(bool(self._subtitle_style["font_italic"]))
        self._overlay.set_text_color(str(self._subtitle_style["text_color"]))
        self._overlay.set_outline_color(str(self._subtitle_style["outline_color"]))
        self._overlay.set_outline_width(int(self._subtitle_style["outline_width"]))
        self._overlay.set_bg_color(str(self._subtitle_style["bg_color"]))
        self._overlay.set_bg_radius(int(self._subtitle_style["bg_radius"]))
        self._overlay.set_alignment(str(self._subtitle_style["alignment"]))

        cover_on = bool(self._subtitle_style["cover_mode"])
        self._overlay.set_cover_mode(cover_on)

        self._cover_quick_chk.blockSignals(True)
        self._cover_quick_chk.setChecked(cover_on)
        self._cover_quick_chk.blockSignals(False)

        # When turning Cover Mode on for the first time, bump opacity to 100% so it hides old sub cleanly
        if auto_bump_opacity and cover_on and not prev_cover and self._opacity_slider.value() < 95:
            self._opacity_slider.setValue(100)

        self._persist_settings()

    def _on_quick_cover_toggled(self, checked: bool) -> None:
        self._apply_subtitle_style({"cover_mode": checked}, auto_bump_opacity=True)

    def _on_bilingual_toggled(self, checked: bool) -> None:
        self._bilingual_mode = bool(checked)
        self._overlay.set_bilingual_mode(self._bilingual_mode)
        self._persist_settings()

    def _refresh_preset_combo(self, select_name: Optional[str] = None) -> None:
        self._preset_combo.blockSignals(True)
        self._preset_combo.clear()
        self._preset_combo.addItem("โปรไฟล์กรอบซับ...", "")
        for name in sorted(self._region_presets.keys()):
            self._preset_combo.addItem(name, name)
        if select_name:
            idx = self._preset_combo.findData(select_name)
            if idx >= 0:
                self._preset_combo.setCurrentIndex(idx)
        self._del_preset_btn.setEnabled(bool(self._preset_combo.currentData()))
        self._preset_combo.blockSignals(False)

    def _on_preset_selected(self, idx: int) -> None:
        name = str(self._preset_combo.itemData(idx) or "")
        self._del_preset_btn.setEnabled(bool(name))
        if not name or name not in self._region_presets:
            return
        preset = self._region_presets[name]
        region = preset.get("capture_region")
        lrect = preset.get("logical_rect")
        if (
            not isinstance(region, dict)
            or not all(k in region for k in ("left", "top", "width", "height"))
            or not isinstance(lrect, list)
            or len(lrect) != 4
        ):
            return

        was_running = self._is_running()
        if was_running:
            self._stop_translation()

        self._capture_region = {k: int(region[k]) for k in ("left", "top", "width", "height")}
        self._logical_rect = QRect(int(lrect[0]), int(lrect[1]), int(lrect[2]), int(lrect[3]))
        custom = preset.get("overlay_custom_center")
        if isinstance(custom, list) and len(custom) == 2:
            self._overlay_custom_center = (int(custom[0]), int(custom[1]))
            self._overlay.set_region(self._logical_rect, reset_custom_pos=False)
            self._overlay.set_custom_center(int(custom[0]), int(custom[1]))
            self._reset_offset_btn.setVisible(True)
        else:
            self._overlay_custom_center = None
            self._overlay.set_region(self._logical_rect, reset_custom_pos=True)
            self._reset_offset_btn.setVisible(self._offset_slider.value() != 0)

        self._region_label.setText(
            f"กรอบซับ [{name}]: {self._capture_region['width']} × {self._capture_region['height']} px "
            f"ที่ ({self._capture_region['left']}, {self._capture_region['top']})"
        )
        self._region_label.setStyleSheet("color: #a3a3a3; font-size: 11.5px; padding-left: 2px;")
        self._persist_settings()
        if was_running:
            self._start_translation()

    def _save_region_preset(self) -> None:
        if self._capture_region is None or self._logical_rect is None:
            QMessageBox.information(
                self,
                "ยังไม่ได้เลือกกรอบซับ",
                "กรุณากดปุ่ม 'กรอบซับ' เพื่อลากเลือกตำแหน่งก่อนบันทึกโปรไฟล์",
            )
            return
        current_name = str(self._preset_combo.currentData() or "")
        name, ok = QInputDialog.getText(
            self,
            "บันทึกโปรไฟล์กรอบซับ",
            "ตั้งชื่อโปรไฟล์ (เช่น Netflix เต็มจอ, YouTube, เกม):",
            QLineEdit.EchoMode.Normal,
            current_name,
        )
        if not ok or not name.strip():
            return
        cleaned = name.strip()
        self._region_presets[cleaned] = {
            "capture_region": dict(self._capture_region),
            "logical_rect": [
                self._logical_rect.x(),
                self._logical_rect.y(),
                self._logical_rect.width(),
                self._logical_rect.height(),
            ],
            "overlay_custom_center": (
                list(self._overlay_custom_center)
                if self._overlay_custom_center is not None
                else None
            ),
        }
        self._refresh_preset_combo(select_name=cleaned)
        self._persist_settings()

    def _delete_region_preset(self) -> None:
        name = str(self._preset_combo.currentData() or "")
        if not name or name not in self._region_presets:
            return
        del self._region_presets[name]
        self._refresh_preset_combo()
        self._persist_settings()

    def _update_history_button(self) -> None:
        count = len(self._subtitle_history)
        self._history_btn.setText(f"ประวัติ ({count})" if count > 0 else "ประวัติ")

    def _open_history_dialog(self) -> None:
        dlg = SubtitleHistoryDialog(self._subtitle_history, parent=self)
        dlg.history_cleared.connect(self._on_history_cleared)
        dlg.exec()

    def _on_history_cleared(self) -> None:
        self._session_start_mono = None
        self._update_history_button()

    def _open_style_dialog(self) -> None:
        # Show preview temporarily if nothing is currently displayed so user sees changes live
        auto_preview = not self._is_running() and not self._preview_active and not self._move_mode
        if auto_preview:
            self._overlay.set_subtitle(
                "ตัวอย่างซับไตเติล Luma — ปรับฟอนต์ สี และขอบได้ทันที",
                "Luma subtitle preview — customize font, color & outline",
            )

        dlg = SubtitleStyleDialog(self._subtitle_style, parent=self)
        dlg.style_changed.connect(
            lambda st: self._apply_subtitle_style(st, auto_bump_opacity=True)
        )
        dlg.exec()

        if auto_preview:
            self._overlay.clear_subtitle()

    def _switch_tab(self, tab_id: int) -> None:
        self._pages.setCurrentIndex(tab_id)
        self._fit_height()

    def _on_mode_seg_clicked(self, idx: int) -> None:
        codes = ("fast", "balanced", "economy")
        mode = codes[idx] if 0 <= idx < len(codes) else "balanced"
        self._current_mode = mode
        if self._worker is not None:
            self._worker.update_mode(mode)
        self._persist_settings()

    def _on_provider_seg_clicked(self, idx: int) -> None:
        new_provider = "ollama" if idx == 1 else "gemini"
        if new_provider == self._provider:
            return
        if self._is_running():
            self._stop_translation()
        self._provider = new_provider
        self._translator = None
        self._populate_model_combo()
        self._try_init_translator(show_dialog=False)
        self._persist_settings()

    def _populate_model_combo(self) -> None:
        self._model_combo.blockSignals(True)
        self._model_combo.clear()
        if self._provider == "ollama":
            for model_id in OLLAMA_MODEL_PRESETS:
                self._model_combo.addItem(model_id, model_id)
            if self._ollama_model and self._model_combo.findText(self._ollama_model) < 0:
                self._model_combo.insertItem(0, self._ollama_model, self._ollama_model)
            self._model_combo.setCurrentText(self._ollama_model)
            self._model_combo.setToolTip("เลือกโมเดล Local Ollama หรือพิมพ์ชื่อโมเดลแล้วกด Enter")
        else:
            for model_id, desc in GEMINI_MODEL_PRESETS:
                self._model_combo.addItem(model_id, model_id)
                idx = self._model_combo.count() - 1
                self._model_combo.setItemData(idx, desc, Qt.ItemDataRole.ToolTipRole)
            if self._gemini_model and self._model_combo.findText(self._gemini_model) < 0:
                self._model_combo.insertItem(0, self._gemini_model, self._gemini_model)
            self._model_combo.setCurrentText(self._gemini_model)
            self._model_combo.setToolTip("เลือกโมเดล Gemini หรือพิมพ์ชื่อโมเดลเองแล้วกด Enter")
        self._model_combo.blockSignals(False)

    def _on_model_changed(self) -> None:
        chosen = self._model_combo.currentText().strip()
        if not chosen:
            self._populate_model_combo()
            return
        if self._provider == "ollama":
            if chosen == self._ollama_model:
                return
            self._ollama_model = chosen
        else:
            if chosen == self._gemini_model:
                return
            self._gemini_model = chosen

        if self._is_running():
            self._stop_translation()
        self._translator = None
        self._try_init_translator(show_dialog=False)
        self._persist_settings()

    def _update_glossary_button(self) -> None:
        count = len(parse_glossary(self._glossary_text))
        self._glossary_btn.setText(f" พจนานุกรม ({count})" if count > 0 else " พจนานุกรม")

    def _open_glossary_dialog(self) -> None:
        dlg = GlossaryDialog(self._glossary_text, parent=self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self._glossary_text = dlg.glossary_text()
            self._update_glossary_button()
            if self._translator is not None:
                self._translator.set_glossary(self._glossary_text)
            self._persist_settings()

    def _persist_settings(self) -> None:
        if self._loading_settings:
            return
        data: Dict[str, Any] = {
            "source_lang": str(self._lang_combo.currentData()),
            "mode": self._current_mode,
            "tone": str(self._tone_combo.currentData()),
            "provider": self._provider,
            "gemini_model": self._gemini_model,
            "env_gemini_model": self._env_gemini_model,
            "ollama_model": self._ollama_model,
            "ollama_url": self._ollama_url,
            "glossary": self._glossary_text,
            "bilingual_mode": bool(self._bilingual_mode),
            "region_presets": self._region_presets,
            "font_size": int(self._font_slider.value()),
            "bg_opacity": int(self._opacity_slider.value()),
            "vertical_offset": int(self._offset_slider.value()),
            "pinned": bool(self._pinned),
            "subtitle_style": dict(self._subtitle_style),
            "capture_region": self._capture_region,
            "logical_rect": (
                [
                    self._logical_rect.x(),
                    self._logical_rect.y(),
                    self._logical_rect.width(),
                    self._logical_rect.height(),
                ]
                if self._logical_rect is not None
                else None
            ),
            "overlay_custom_center": (
                list(self._overlay_custom_center)
                if self._overlay_custom_center is not None
                else None
            ),
        }
        _save_settings(data)

    def _restore_saved_settings(self) -> None:
        saved = _load_settings()
        if not saved:
            return

        self._loading_settings = True
        try:
            lang = saved.get("source_lang")
            if isinstance(lang, str):
                idx = self._lang_combo.findData(lang)
                if idx >= 0:
                    self._lang_combo.setCurrentIndex(idx)

            mode = saved.get("mode")
            if isinstance(mode, str) and mode in self._mode_buttons:
                self._current_mode = mode
                self._mode_buttons[mode].setChecked(True)

            tone = saved.get("tone")
            if isinstance(tone, str):
                idx = self._tone_combo.findData(tone)
                if idx >= 0:
                    self._tone_combo.setCurrentIndex(idx)

            prov = saved.get("provider")
            if prov in ("gemini", "ollama"):
                self._provider = prov
                if prov == "ollama":
                    self._prov_ollama_btn.setChecked(True)
                else:
                    self._prov_gemini_btn.setChecked(True)

            if isinstance(saved.get("gemini_model"), str) and saved["gemini_model"].strip():
                model = saved["gemini_model"].strip()
                self._gemini_model = RETIRED_GEMINI_MODELS.get(model, model)
            if isinstance(saved.get("env_gemini_model"), str):
                self._env_gemini_model = saved["env_gemini_model"]
            if isinstance(saved.get("ollama_model"), str) and saved["ollama_model"].strip():
                self._ollama_model = saved["ollama_model"].strip()
            if isinstance(saved.get("ollama_url"), str) and saved["ollama_url"].strip():
                self._ollama_url = saved["ollama_url"].strip()
            if isinstance(saved.get("glossary"), str):
                self._glossary_text = saved["glossary"]
            if isinstance(saved.get("bilingual_mode"), bool):
                self._bilingual_mode = saved["bilingual_mode"]
                self._bilingual_chk.setChecked(self._bilingual_mode)
                self._overlay.set_bilingual_mode(self._bilingual_mode)
            if isinstance(saved.get("region_presets"), dict):
                self._region_presets = {
                    str(k): v
                    for k, v in saved["region_presets"].items()
                    if isinstance(k, str) and isinstance(v, dict)
                }

            if isinstance(saved.get("font_size"), int):
                self._font_slider.setValue(saved["font_size"])
            if isinstance(saved.get("bg_opacity"), int):
                self._opacity_slider.setValue(saved["bg_opacity"])
            if isinstance(saved.get("vertical_offset"), int):
                self._offset_slider.setValue(saved["vertical_offset"])

            if isinstance(saved.get("pinned"), bool):
                self._pinned = saved["pinned"]
                self._pin_btn.setChecked(self._pinned)
                self._pin_btn.setIcon(
                    _make_vector_icon("pin", "#60a5fa" if self._pinned else "#8a8a8a", 15)
                )
                self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, self._pinned)

            region = saved.get("capture_region")
            lrect = saved.get("logical_rect")
            if (
                isinstance(region, dict)
                and all(k in region for k in ("left", "top", "width", "height"))
                and isinstance(lrect, list)
                and len(lrect) == 4
            ):
                self._capture_region = {k: int(region[k]) for k in ("left", "top", "width", "height")}
                self._logical_rect = QRect(int(lrect[0]), int(lrect[1]), int(lrect[2]), int(lrect[3]))
                self._overlay.set_region(self._logical_rect)
                self._region_label.setText(
                    f"กรอบซับ: {self._capture_region['width']} × {self._capture_region['height']} px "
                    f"ที่ตำแหน่ง ({self._capture_region['left']}, {self._capture_region['top']})"
                )
                self._region_label.setStyleSheet("color: #a3a3a3; font-size: 11.5px; padding-left: 2px;")

            custom = saved.get("overlay_custom_center")
            if isinstance(custom, list) and len(custom) == 2:
                self._overlay_custom_center = (int(custom[0]), int(custom[1]))
                self._overlay.set_custom_center(int(custom[0]), int(custom[1]))
                self._reset_offset_btn.setVisible(True)

            saved_style = saved.get("subtitle_style")
            if isinstance(saved_style, dict):
                self._apply_subtitle_style(saved_style, auto_bump_opacity=False)
        finally:
            self._loading_settings = False

    def _apply_env_model(self) -> None:
        """Use GEMINI_MODEL when it was added or edited since last run; otherwise keep the UI choice."""
        env_model = get_env_gemini_model()
        if env_model and env_model != self._env_gemini_model:
            self._gemini_model = RETIRED_GEMINI_MODELS.get(env_model, env_model)
        self._env_gemini_model = env_model

    def _refresh_language_notice(self) -> bool:
        """Show or hide the missing-language strip; return True when OCR can read this language."""
        available = is_ocr_language_available(str(self._lang_combo.currentData()))
        if not available:
            self._language_label.setText(
                f"Windows ยังไม่มี OCR สำหรับ {self._lang_combo.currentText()} จึงยังแปลภาษานี้ไม่ได้ "
                "กรุณาเพิ่มภาษานี้ใน Windows (หากเพิ่มแล้วยังเตือนอยู่ ให้ปิดแล้วเปิด Luma ใหม่)"
            )
        self._language_frame.setVisible(not available)
        # Nothing can be translated without OCR, so give the strip this box's space
        self._transcript_box.setVisible(available)
        self._fit_height()
        return available

    def _open_language_settings(self) -> None:
        QDesktopServices.openUrl(QUrl("ms-settings:regionlanguage"))

    def _toggle_preview(self, checked: bool) -> None:
        self._preview_active = checked
        if checked:
            if self._is_running():
                self._stop_translation()
            self._overlay.set_subtitle(
                "ตัวอย่างซับไตเติล Luma — ปรับขนาดฟอนต์และตำแหน่งได้เลย",
                "Luma subtitle preview — adjust font & position",
            )
        else:
            self._overlay.clear_subtitle()

    def _show_warning(self, message: str) -> None:
        if message:
            self._warning_label.setText(message)
            self._warning_frame.show()
        else:
            self._warning_frame.hide()
        self._fit_height()

    def _update_api_key_state(self, configured: bool) -> None:
        if self._provider == "ollama":
            self._api_key_btn.setIcon(_make_vector_icon("key", "#60a5fa", 15))
            self._api_key_btn.setToolTip(
                f"ตั้งค่า Ollama Local (โมเดลปัจจุบัน: {self._ollama_model})"
            )
            return
        self._api_key_btn.setIcon(
            _make_vector_icon("key", "#22c55e" if configured else "#f59e0b", 15)
        )
        self._api_key_btn.setToolTip(
            "API Key พร้อมใช้งาน (คลิกเพื่อเปลี่ยน)" if configured else "ยังไม่ได้ตั้งค่า Gemini API Key (คลิกเพื่อใส่)"
        )

    def _try_init_translator(self, show_dialog: bool = True) -> bool:
        tone = str(self._tone_combo.currentData()) if hasattr(self, "_tone_combo") else "general"
        if self._provider == "ollama":
            self._translator = OllamaTranslator(
                model_name=self._ollama_model,
                base_url=self._ollama_url,
                tone=tone,
                glossary=self._glossary_text,
            )
            self._update_api_key_state(True)
            self._show_warning("")
            return True

        try:
            self._translator = GeminiTranslator(
                model_name=self._gemini_model,
                tone=tone,
                glossary=self._glossary_text,
            )
            self._update_api_key_state(True)
            self._show_warning("")
            return True
        except TranslatorConfigError as exc:
            self._translator = None
            self._update_api_key_state(False)
            self._show_warning(str(exc))
            if show_dialog:
                QMessageBox.warning(self, "ตั้งค่า API Key ไม่ครบถ้วน", str(exc))
            return False
        except Exception as exc:
            self._translator = None
            self._update_api_key_state(False)
            msg = f"ไม่สามารถเริ่มต้น Gemini Translator ได้: {exc}"
            self._show_warning(msg)
            if show_dialog:
                QMessageBox.critical(self, "ข้อผิดพลาด", msg)
            return False

    def _open_region_selector(self) -> None:
        if self._move_mode:
            self._move_btn.setChecked(False)
            self._toggle_move_mode(False)
        if self._preview_active:
            self._preview_btn.setChecked(False)
            self._toggle_preview(False)
        if self._is_running():
            self._stop_translation()

        self.hide()
        self._selector.start_selection()

    def _on_region_selected(self, physical_region: Dict[str, int], logical_rect: QRect) -> None:
        self._capture_region = physical_region
        self._logical_rect = logical_rect
        self._overlay_custom_center = None
        self._overlay.set_region(logical_rect, reset_custom_pos=True)
        self._reset_offset_btn.setVisible(self._offset_slider.value() != 0)

        self._region_label.setText(
            f"กรอบซับ: {physical_region['width']} × {physical_region['height']} px "
            f"ที่ตำแหน่ง ({physical_region['left']}, {physical_region['top']})"
        )
        self._region_label.setStyleSheet("color: #a3a3a3; font-size: 11.5px; padding-left: 2px;")
        self._set_status_badge("Ready")
        self._persist_settings()
        self.show()
        self.raise_()

    def _on_selection_cancelled(self) -> None:
        self.show()
        self.raise_()

    def _is_running(self) -> bool:
        return self._worker is not None and self._worker.isRunning()

    def _toggle_translation(self) -> None:
        if self._is_running():
            self._stop_translation()
        else:
            self._start_translation()

    def _start_translation(self) -> None:
        if self._preview_active:
            self._preview_btn.setChecked(False)
            self._toggle_preview(False)

        if self._capture_region is None:
            QMessageBox.information(
                self,
                "ยังไม่ได้เลือกกรอบซับ",
                "กรุณากดปุ่ม 'เลือกกรอบซับ' เพื่อลากครอบตำแหน่งซับบนหน้าจอก่อนเริ่มแปล",
            )
            return

        if not self._refresh_language_notice():
            QMessageBox.warning(self, "ยังไม่มี OCR ภาษานี้", self._language_label.text())
            return

        if self._translator is None and not self._try_init_translator(show_dialog=True):
            return

        assert self._translator is not None
        source_lang = str(self._lang_combo.currentData())
        mode = self._current_mode

        self._worker = TranslationWorker(
            region=self._capture_region,
            source_lang=source_lang,
            translator=self._translator,
            mode=mode,
            parent=self,
        )
        self._worker.subtitle_ready.connect(self._on_subtitle_ready)
        self._worker.preview_updated.connect(self._on_preview_updated)
        self._worker.status_changed.connect(self._set_status_badge)
        self._worker.stats_updated.connect(self._on_stats_updated)
        self._worker.warning_emitted.connect(self._show_warning)
        self._worker.error_occurred.connect(self._on_worker_error)
        self._worker.finished.connect(self._on_worker_finished)
        self._worker.start()

        self._toggle_btn.setText("  หยุดแปล")
        self._toggle_btn.setIcon(_make_vector_icon("stop", "#ffffff", 13))
        self._toggle_btn.setObjectName("dangerBtn")
        self._toggle_btn.style().unpolish(self._toggle_btn)
        self._toggle_btn.style().polish(self._toggle_btn)
        self._set_status_badge("Ready")

    def _stop_translation(self) -> None:
        worker = self._worker
        self._worker = None

        if worker is not None:
            worker.stop()
            for sig in (
                worker.subtitle_ready,
                worker.preview_updated,
                worker.status_changed,
                worker.stats_updated,
                worker.warning_emitted,
                worker.error_occurred,
                worker.finished,
            ):
                try:
                    sig.disconnect()
                except Exception:
                    pass

            if not worker.wait(500):
                self._stopping_workers.append(worker)
                worker.finished.connect(
                    lambda w=worker: self._cleanup_stopping_worker(w)
                )

        self._close_history_entry()
        self._overlay.clear_subtitle()
        self._reset_toggle_button()
        self._set_status_badge("Idle")

    def has_running_workers(self) -> bool:
        return self._is_running() or any(w.isRunning() for w in self._stopping_workers)

    def _cleanup_stopping_worker(self, worker: TranslationWorker) -> None:
        if worker in self._stopping_workers:
            self._stopping_workers.remove(worker)
        worker.deleteLater()

    def _reset_toggle_button(self) -> None:
        self._toggle_btn.setText("  เริ่มแปลซับ")
        self._toggle_btn.setIcon(_make_vector_icon("play", "#ffffff", 14))
        self._toggle_btn.setObjectName("primaryBtn")
        self._toggle_btn.style().unpolish(self._toggle_btn)
        self._toggle_btn.style().polish(self._toggle_btn)

    def _on_worker_finished(self) -> None:
        self._worker = None
        self._reset_toggle_button()

    def _on_worker_error(self, message: str) -> None:
        self._show_warning(message)
        self._close_history_entry()
        self._overlay.clear_subtitle()
        QMessageBox.warning(self, "เกิดข้อผิดพลาดระหว่างทำงาน", message)

    def _close_history_entry(self) -> None:
        """Set the end time of the subtitle currently on screen, if it is still open."""
        if self._session_start_mono is None or not self._subtitle_history:
            return
        last = self._subtitle_history[-1]
        if last.get("end_sec") is None:
            rel_sec = max(0.0, time.monotonic() - self._session_start_mono)
            last["end_sec"] = max(float(last["start_sec"]) + 0.5, rel_sec)

    def _on_subtitle_ready(self, text: str, original_text: str = "") -> None:
        cleaned = (text or "").strip()
        orig_cleaned = (original_text or "").strip()
        now_mono = time.monotonic()

        if cleaned:
            if self._session_start_mono is None:
                self._session_start_mono = now_mono
            rel_sec = max(0.0, now_mono - self._session_start_mono)
            self._close_history_entry()
            self._subtitle_history.append(
                {
                    "start_sec": rel_sec,
                    "end_sec": None,
                    "original": orig_cleaned,
                    "translated": cleaned,
                    "wall_time": time.strftime("%H:%M:%S"),
                }
            )
            self._update_history_button()
        else:
            self._close_history_entry()

        if self._overlay_hidden_by_hotkey:
            self._overlay._text = cleaned
            self._overlay._original_text = orig_cleaned
            self._overlay.hide()
            return
        self._overlay.set_subtitle(cleaned, orig_cleaned)

    def _on_preview_updated(self, original: str, translated: str) -> None:
        orig_short = original if len(original) <= 64 else original[:61] + "..."
        self._last_orig_label.setText(orig_short)
        if translated:
            th_short = translated if len(translated) <= 95 else translated[:92] + "..."
            self._last_th_label.setText(th_short)
            self._last_th_label.show()
        else:
            self._last_th_label.hide()

    def _on_language_changed(self) -> None:
        lang = str(self._lang_combo.currentData())
        available = self._refresh_language_notice()
        if self._worker is not None:
            if available:
                self._worker.update_language(lang)
            else:
                self._stop_translation()
        self._persist_settings()

    def _on_tone_changed(self) -> None:
        tone = str(self._tone_combo.currentData())
        if self._translator is not None:
            self._translator.set_tone(tone)
        self._persist_settings()

    def _on_font_size_changed(self, value: int) -> None:
        self._font_value.setText(f"{value} px")
        self._overlay.set_font_size(value)
        self._persist_settings()

    def _on_opacity_changed(self, value: int) -> None:
        self._opacity_value.setText(f"{value}%")
        self._overlay.set_bg_opacity(value)
        self._persist_settings()

    def _on_offset_changed(self, value: int) -> None:
        sign = "+" if value > 0 else ""
        self._offset_value.setText(f"{sign}{value} px")
        self._reset_offset_btn.setVisible(value != 0 or self._overlay_custom_center is not None)
        self._overlay.set_vertical_offset(value)
        self._persist_settings()

    def _on_stats_updated(self, api_calls: int, cache_hits: int) -> None:
        self._api_calls = api_calls
        self._cache_hits = cache_hits
        self._stats_label.setText(f"แปล {api_calls} · แคช {cache_hits}")

    def _clear_cache(self) -> None:
        if self._translator is not None:
            self._translator.clear_cache()
            self._show_warning("ล้างแคชเรียบร้อยแล้ว")

    def _open_api_key_dialog(self) -> None:
        if self._provider == "ollama":
            model, ok = QInputDialog.getText(
                self,
                "ตั้งค่า Local AI (Ollama)",
                "ชื่อโมเดลใน Ollama (เช่น qwen2.5:7b, llama3.1:8b):",
                QLineEdit.EchoMode.Normal,
                self._ollama_model,
            )
            if not ok or not model.strip():
                return
            self._ollama_model = model.strip()
            self._populate_model_combo()
            if self._is_running():
                self._stop_translation()
            self._try_init_translator(show_dialog=True)
            self._persist_settings()
            QMessageBox.information(
                self,
                "บันทึกสำเร็จ",
                f"ตั้งค่า Local Ollama เป็นโมเดล '{self._ollama_model}' เรียบร้อยแล้ว",
            )
            return

        key, ok = QInputDialog.getText(
            self,
            "ตั้งค่า Gemini API Key",
            "วาง GEMINI_API_KEY จาก Google AI Studio:",
            QLineEdit.EchoMode.Password,
        )
        if not ok:
            return
        cleaned = key.strip()
        if not cleaned:
            QMessageBox.warning(self, "API Key ว่างเปล่า", "กรุณาใส่ GEMINI_API_KEY ที่ถูกต้อง")
            return
        try:
            save_api_key(cleaned)
            # The running worker holds the old key's client, so restart it with the new one
            was_running = self._is_running()
            if was_running:
                self._stop_translation()
            if self._try_init_translator(show_dialog=True):
                if was_running:
                    self._start_translation()
                QMessageBox.information(
                    self,
                    "บันทึกสำเร็จ",
                    "บันทึก GEMINI_API_KEY เรียบร้อยแล้ว",
                )
        except Exception as exc:
            QMessageBox.critical(self, "บันทึกไม่สำเร็จ", f"ไม่สามารถบันทึก .env ได้: {exc}")

    # ── Global Hotkeys & System Tray ─────────────────────────────────────────
    def _register_global_hotkeys(self) -> None:
        if self._hotkeys_registered or sys.platform != "win32":
            return
        app = QApplication.instance()
        if app is None:
            return
        try:
            user32 = ctypes.windll.user32
            mods = MOD_CONTROL | MOD_ALT | MOD_NOREPEAT
            taken = [
                name
                for name, hotkey_id, key in (
                    ("Ctrl+Alt+S", HOTKEY_TOGGLE_TRANSLATE, VK_S),
                    ("Ctrl+Alt+H", HOTKEY_TOGGLE_HIDE, VK_H),
                )
                if not user32.RegisterHotKey(None, hotkey_id, mods, key)
            ]
            self._hotkey_filter = _GlobalHotkeyFilter(
                on_toggle_translate=self._toggle_translation,
                on_toggle_hide=self._toggle_overlay_visibility,
            )
            app.installNativeEventFilter(self._hotkey_filter)
            self._hotkeys_registered = True
            if taken:
                message = (
                    f"คีย์ลัด {', '.join(taken)} ใช้ไม่ได้ เพราะถูกโปรแกรมอื่นใช้อยู่ "
                    "(หรือเปิด Luma ซ้อนกัน)"
                )
                # Keep an earlier warning, such as a missing API key, visible too
                if not self._warning_frame.isHidden():
                    message = f"{self._warning_label.text()}\n{message}"
                self._show_warning(message)
        except Exception:
            self._hotkeys_registered = False

    def _unregister_global_hotkeys(self) -> None:
        if not self._hotkeys_registered or sys.platform != "win32":
            return
        try:
            user32 = ctypes.windll.user32
            user32.UnregisterHotKey(None, HOTKEY_TOGGLE_TRANSLATE)
            user32.UnregisterHotKey(None, HOTKEY_TOGGLE_HIDE)
        except Exception:
            pass
        app = QApplication.instance()
        if app is not None and self._hotkey_filter is not None:
            try:
                app.removeNativeEventFilter(self._hotkey_filter)
            except Exception:
                pass
        self._hotkey_filter = None
        self._hotkeys_registered = False

    def _toggle_overlay_visibility(self) -> None:
        self._overlay_hidden_by_hotkey = not self._overlay_hidden_by_hotkey
        if self._overlay_hidden_by_hotkey:
            self._overlay.hide()
        else:
            if getattr(self._overlay, "_text", ""):
                self._overlay.set_subtitle(
                    self._overlay._text,
                    getattr(self._overlay, "_original_text", ""),
                )
        self._sync_tray_menu()

    def _init_system_tray(self) -> None:
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return

        icon = self.windowIcon()
        if icon.isNull():
            icon = _make_vector_icon("play", "#3b82f6", 32)

        self._tray_icon = QSystemTrayIcon(icon, self)
        self._tray_icon.setToolTip("Luma — แปลซับไตเติลเรียลไทม์")

        menu = QMenu(self)
        menu.aboutToShow.connect(self._sync_tray_menu)

        self._tray_show_action = QAction("ซ่อนหน้าต่าง Luma", self)
        self._tray_show_action.triggered.connect(self._toggle_window_visibility)
        menu.addAction(self._tray_show_action)

        menu.addSeparator()

        self._tray_toggle_action = QAction("เริ่มแปลซับ (Ctrl+Alt+S)", self)
        self._tray_toggle_action.triggered.connect(self._toggle_translation)
        menu.addAction(self._tray_toggle_action)

        self._tray_hide_sub_action = QAction("ซ่อนซับชั่วคราว (Ctrl+Alt+H)", self)
        self._tray_hide_sub_action.setCheckable(True)
        self._tray_hide_sub_action.triggered.connect(self._toggle_overlay_visibility)
        menu.addAction(self._tray_hide_sub_action)

        glossary_action = QAction("พจนานุกรมศัพท์เฉพาะ...", self)
        glossary_action.triggered.connect(self._open_glossary_from_tray)
        menu.addAction(glossary_action)

        history_action = QAction("ประวัติซับ / Export .srt...", self)
        history_action.triggered.connect(self._open_history_from_tray)
        menu.addAction(history_action)

        menu.addSeparator()

        quit_action = QAction("ออกจากโปรแกรม", self)
        quit_action.triggered.connect(self._quit_application)
        menu.addAction(quit_action)

        self._tray_icon.setContextMenu(menu)
        self._tray_icon.activated.connect(self._on_tray_activated)
        self._tray_icon.show()

    def _sync_tray_menu(self) -> None:
        if self._tray_icon is None:
            return
        self._tray_show_action.setText(
            "ซ่อนหน้าต่าง Luma" if self.isVisible() else "แสดงหน้าต่าง Luma"
        )
        self._tray_toggle_action.setText(
            "หยุดแปล (Ctrl+Alt+S)" if self._is_running() else "เริ่มแปลซับ (Ctrl+Alt+S)"
        )
        self._tray_hide_sub_action.blockSignals(True)
        self._tray_hide_sub_action.setChecked(self._overlay_hidden_by_hotkey)
        self._tray_hide_sub_action.blockSignals(False)

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self._toggle_window_visibility()

    def _toggle_window_visibility(self) -> None:
        if self.isVisible() and not self.isMinimized():
            self.hide()
        else:
            self.showNormal()
            self.raise_()
            self.activateWindow()
        self._sync_tray_menu()

    def _open_glossary_from_tray(self) -> None:
        if not self.isVisible():
            self.showNormal()
        self.raise_()
        self.activateWindow()
        self._open_glossary_dialog()

    def _open_history_from_tray(self) -> None:
        if not self.isVisible():
            self.showNormal()
        self.raise_()
        self.activateWindow()
        self._open_history_dialog()

    def _quit_application(self) -> None:
        self.close()
        app = QApplication.instance()
        if app is not None:
            app.quit()

    def closeEvent(self, event) -> None:  # noqa: N802
        self._unregister_global_hotkeys()
        self._stop_translation()
        for worker in list(self._stopping_workers):
            worker.stop()
            worker.wait(1000)
        self._overlay.close()
        self._selector.close()
        if self._tray_icon is not None:
            self._tray_icon.hide()
        super().closeEvent(event)
        app = QApplication.instance()
        if app is not None:
            app.quit()


def _load_app_icon() -> QIcon:
    """Locate and load app.ico from PyInstaller bundle or project directory."""
    candidates = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "app.ico")
    if getattr(sys, "frozen", False):
        candidates.append(Path(sys.executable).resolve().parent / "app.ico")
    candidates.append(Path(__file__).resolve().parent / "app.ico")

    for path in candidates:
        if path.is_file():
            return QIcon(str(path))
    return QIcon()


def main() -> int:
    if sys.platform == "win32":
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
                "Luma.SubtitleTranslator.1"
            )
        except Exception:
            pass

    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.RoundPreferFloor
    )
    app = QApplication(sys.argv)
    app.setApplicationName("Luma")
    app.setQuitOnLastWindowClosed(False)
    icon = _load_app_icon()
    if not icon.isNull():
        app.setWindowIcon(icon)

    window = ControlPanel()
    window.show()
    exit_code = app.exec()
    if window.has_running_workers():
        # A network call is still blocking a worker; destroying its QThread now would crash.
        # Settings are already on disk, so end the process without the Qt teardown.
        os._exit(exit_code)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
