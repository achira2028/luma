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
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from PySide6.QtCore import (
    QAbstractNativeEventFilter,
    QPointF,
    QRect,
    QRectF,
    QSize,
    Qt,
    QThread,
    Signal,
)
from PySide6.QtGui import QColor, QFont, QIcon, QPainter, QPainterPath, QPen, QPixmap, QPolygonF
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QColorDialog,
    QComboBox,
    QDialog,
    QFontComboBox,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QSlider,
    QStackedWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from capture_ocr import (
    OCREngineError,
    ScreenOCREngine,
    is_valid_subtitle_text,
)
from overlay import SubtitleOverlay
from selector import RegionSelector
from translator import (
    DEFAULT_OLLAMA_MODEL,
    DEFAULT_OLLAMA_URL,
    TONE_PRESETS,
    TRANSLATION_MODES,
    GeminiTranslator,
    OllamaTranslator,
    SubtitleDebouncer,
    TranslatorAPIError,
    TranslatorConfigError,
    _BaseSubtitleTranslator,
    get_app_dir,
    is_similar_text,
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

    p.end()
    return QIcon(px)


class TranslationWorker(QThread):
    """Runs screen capture, OCR, debounce, and Gemini translation off the UI thread."""

    subtitle_ready = Signal(str)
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

                    latest_ocr_text = ocr_text if is_valid_subtitle_text(ocr_text) else ""

                # Apply mode-configured debounce + fuzzy matching before calling API
                stable_text = self._debouncer.update(latest_ocr_text, now=now)

                if stable_text is not None and not self._should_stop():
                    if not stable_text:
                        if last_displayed_ocr:
                            last_displayed_ocr = ""
                            self.subtitle_ready.emit("")
                            self.status_changed.emit("Idle")
                    elif not is_similar_text(stable_text, last_displayed_ocr, self._fuzzy_ratio):
                        self.status_changed.emit("Translating")
                        try:
                            translated, _from_cache = self._translator.translate(
                                stable_text, source_lang=self._source_lang
                            )
                            if self._should_stop():
                                break
                            last_displayed_ocr = stable_text
                            self.subtitle_ready.emit(translated)
                            self.preview_updated.emit(stable_text, translated)
                            self.stats_updated.emit(
                                self._translator.api_call_count,
                                self._translator.cache_hit_count,
                            )
                            self.warning_emitted.emit("")
                            self.status_changed.emit("Ready")
                        except TranslatorAPIError as exc:
                            if self._should_stop():
                                break
                            self.warning_emitted.emit(str(exc))
                            self.status_changed.emit("Error")
                            self._stop_event.wait(1.2)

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
        self._subtitle_style: Dict[str, Any] = dict(DEFAULT_STYLE)
        self._provider: str = "gemini"  # "gemini" or "ollama"
        self._ollama_model: str = DEFAULT_OLLAMA_MODEL
        self._ollama_url: str = DEFAULT_OLLAMA_URL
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
        self._try_init_translator(show_dialog=False)
        self.adjustSize()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        _enable_windows_dark_titlebar(int(self.winId()))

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

        # Quick Cover Mode toggle + Custom Style Dialog button
        style_row = QHBoxLayout()
        style_row.setSpacing(8)

        self._cover_quick_chk = QCheckBox("ปิดทับซับเดิมเต็มกรอบ")
        self._cover_quick_chk.setObjectName("quickChk")
        self._cover_quick_chk.setToolTip("ขยายพื้นหลังซับให้เต็มกรอบที่เลือก เพื่อปิดซับภาษาเดิมมิด 100%")
        self._cover_quick_chk.toggled.connect(self._on_quick_cover_toggled)
        style_row.addWidget(self._cover_quick_chk, 1)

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
        root.addWidget(transcript_box)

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
            QComboBox QAbstractItemView {
                background-color: #222226;
                color: #f0f0f0;
                border: 1px solid #383842;
                selection-background-color: #2563eb;
                outline: none;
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

    def _open_style_dialog(self) -> None:
        # Show preview temporarily if nothing is currently displayed so user sees changes live
        auto_preview = not self._is_running() and not self._preview_active and not self._move_mode
        if auto_preview:
            self._overlay.set_subtitle("ตัวอย่างซับไตเติล Luma — ปรับฟอนต์ สี และขอบได้ทันที")

        dlg = SubtitleStyleDialog(self._subtitle_style, parent=self)
        dlg.style_changed.connect(
            lambda st: self._apply_subtitle_style(st, auto_bump_opacity=True)
        )
        dlg.exec()

        if auto_preview:
            self._overlay.clear_subtitle()

    def _switch_tab(self, tab_id: int) -> None:
        self._pages.setCurrentIndex(tab_id)
        self.adjustSize()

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
        self._try_init_translator(show_dialog=False)
        self._persist_settings()

    def _persist_settings(self) -> None:
        if self._loading_settings:
            return
        data: Dict[str, Any] = {
            "source_lang": str(self._lang_combo.currentData()),
            "mode": self._current_mode,
            "tone": str(self._tone_combo.currentData()),
            "provider": self._provider,
            "ollama_model": self._ollama_model,
            "ollama_url": self._ollama_url,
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

            if isinstance(saved.get("ollama_model"), str) and saved["ollama_model"].strip():
                self._ollama_model = saved["ollama_model"].strip()
            if isinstance(saved.get("ollama_url"), str) and saved["ollama_url"].strip():
                self._ollama_url = saved["ollama_url"].strip()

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

    def _toggle_preview(self, checked: bool) -> None:
        self._preview_active = checked
        if checked:
            if self._is_running():
                self._stop_translation()
            self._overlay.set_subtitle("ตัวอย่างซับไตเติล Luma — ปรับขนาดฟอนต์และตำแหน่งได้เลย")
        else:
            self._overlay.clear_subtitle()

    def _show_warning(self, message: str) -> None:
        if message:
            self._warning_label.setText(message)
            self._warning_frame.show()
        else:
            self._warning_frame.hide()
        self.adjustSize()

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
            )
            self._update_api_key_state(True)
            self._show_warning("")
            return True

        try:
            self._translator = GeminiTranslator(tone=tone)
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

        self._overlay.clear_subtitle()
        self._reset_toggle_button()
        self._set_status_badge("Idle")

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
        self._overlay.clear_subtitle()
        QMessageBox.warning(self, "เกิดข้อผิดพลาดระหว่างทำงาน", message)

    def _on_subtitle_ready(self, text: str) -> None:
        if self._overlay_hidden_by_hotkey:
            self._overlay._text = (text or "").strip()
            self._overlay.hide()
            return
        self._overlay.set_subtitle(text)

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
        if self._worker is not None:
            self._worker.update_language(lang)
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
            if self._try_init_translator(show_dialog=True):
                QMessageBox.information(
                    self,
                    "บันทึกสำเร็จ",
                    "บันทึก GEMINI_API_KEY เรียบร้อยแล้ว",
                )
        except Exception as exc:
            QMessageBox.critical(self, "บันทึกไม่สำเร็จ", f"ไม่สามารถบันทึก .env ได้: {exc}")

    def closeEvent(self, event) -> None:  # noqa: N802
        self._unregister_global_hotkeys()
        self._stop_translation()
        for worker in list(self._stopping_workers):
            worker.stop()
            worker.wait(1000)
        self._overlay.close()
        self._selector.close()
        super().closeEvent(event)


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
    icon = _load_app_icon()
    if not icon.isNull():
        app.setWindowIcon(icon)

    window = ControlPanel()
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
