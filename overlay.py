"""Click-through Subtitle Overlay with SetWindowDisplayAffinity, Cover Mode & full text styling."""

from __future__ import annotations

import ctypes
import math
import sys
from typing import Callable, Optional

from PySide6.QtCore import QPoint, QRect, QRectF, Qt, Signal
from PySide6.QtGui import (
    QAbstractTextDocumentLayout,
    QColor,
    QFont,
    QPainter,
    QPainterPath,
    QPalette,
    QPen,
    QTextDocument,
    QTextOption,
)
from PySide6.QtWidgets import QApplication, QWidget


# Windows API constants
WDA_EXCLUDEFROMCAPTURE = 0x00000011
GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_NOACTIVATE = 0x08000000


def _apply_windows_overlay_flags(hwnd: int) -> bool:
    """Exclude window from screen capture (mss) and reinforce click-through on Windows."""
    if sys.platform != "win32" or not hwnd:
        return False

    user32 = ctypes.windll.user32
    ok = False
    try:
        res = user32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)
        ok = bool(res)
    except Exception:
        ok = False

    try:
        get_long = getattr(user32, "GetWindowLongPtrW", user32.GetWindowLongW)
        set_long = getattr(user32, "SetWindowLongPtrW", user32.SetWindowLongW)
        style = get_long(hwnd, GWL_EXSTYLE)
        new_style = style | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE
        set_long(hwnd, GWL_EXSTYLE, new_style)
    except Exception:
        pass

    return ok


def _exclude_from_capture_only(hwnd: int) -> None:
    """Hide drag handle from mss without making it click-through."""
    if sys.platform != "win32" or not hwnd:
        return
    try:
        ctypes.windll.user32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)
    except Exception:
        pass


class _OverlayDragHandle(QWidget):
    """Dedicated interactive window for dragging the subtitle position smoothly on Windows."""

    def __init__(
        self,
        on_moved: Callable[[QPoint], None],
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._on_moved = on_moved
        self._dragging = False
        self._drag_offset = QPoint()
        self._display_text = "ลากกล่องนี้เพื่อย้ายตำแหน่งซับ"
        self._font = QFont("Tahoma", 24)
        self._font.setBold(True)
        self._text_color = QColor("#ffffff")

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setWindowOpacity(0.92)
        self.setCursor(Qt.CursorShape.SizeAllCursor)
        self.setStyleSheet("background-color: #141414;")

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        _exclude_from_capture_only(int(self.winId()))

    def configure(
        self,
        geo: QRect,
        text: str,
        font: QFont,
        text_color: QColor,
    ) -> None:
        self._display_text = text or "ลากกล่องนี้เพื่อย้ายตำแหน่งซับ"
        self._font = QFont(font)
        self._text_color = QColor(text_color)
        self.setGeometry(geo)
        self.update()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self._dragging = True
            self._drag_offset = event.globalPosition().toPoint() - self.pos()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._dragging and (event.buttons() & Qt.MouseButton.LeftButton):
            target = event.globalPosition().toPoint() - self._drag_offset
            self.move(target)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if self._dragging and event.button() == Qt.MouseButton.LeftButton:
            self._dragging = False
            self._on_moved(self.geometry().center())
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

        rect = QRectF(self.rect()).adjusted(1.5, 1.5, -1.5, -1.5)
        painter.fillRect(self.rect(), QColor(18, 18, 18))

        pen = QPen(QColor(59, 130, 246), 2.5, Qt.PenStyle.DashLine)
        painter.setPen(pen)
        painter.drawRoundedRect(rect, 6.0, 6.0)

        hint_font = QFont("Segoe UI", 9, QFont.Weight.DemiBold)
        painter.setFont(hint_font)
        painter.setPen(QColor(147, 197, 253))
        painter.drawText(
            QRect(10, 4, self.width() - 20, 18),
            int(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter),
            "คลิกค้างแล้วลากเพื่อย้ายตำแหน่งซับ (กด 'ล็อกซับ' เมื่อเสร็จ)",
        )

        painter.setFont(self._font)
        painter.setPen(self._text_color)
        painter.drawText(
            self.rect().adjusted(16, 24, -16, -8),
            int(
                Qt.AlignmentFlag.AlignHCenter
                | Qt.AlignmentFlag.AlignVCenter
                | Qt.TextFlag.TextWordWrap
            ),
            self._display_text,
        )
        painter.end()


class SubtitleOverlay(QWidget):
    """Frameless, always-on-top, click-through subtitle overlay hidden from mss."""

    position_changed = Signal(int, int)

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowTransparentForInput
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

        self._text: str = ""
        self._original_text: str = ""
        self._bilingual_mode: bool = False

        # Typography & visual style properties
        self._font_family: str = "Tahoma"
        self._font_size: int = 26
        self._font_bold: bool = True
        self._font_italic: bool = False
        self._text_color: QColor = QColor("#ffffff")
        self._outline_color: QColor = QColor("#000000")
        self._outline_width: int = 2  # 0..4 px
        self._bg_color: QColor = QColor("#000000")
        self._bg_opacity: int = 70  # 0..100 percent
        self._bg_radius: int = 10  # 0..24 px
        self._alignment: str = "center"  # "left", "center", "right"
        self._cover_mode: bool = False

        # Positioning
        self._vertical_offset: int = 0
        self._target_rect: Optional[QRect] = None
        self._custom_center: Optional[QPoint] = None
        self._affinity_applied: bool = False
        self._move_mode: bool = False
        self._pad_x: int = 20
        self._pad_y: int = 10

        self._drag_handle = _OverlayDragHandle(on_moved=self._handle_drag_finished)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._ensure_display_affinity()

    def closeEvent(self, event) -> None:  # noqa: N802
        self._drag_handle.close()
        super().closeEvent(event)

    def _ensure_display_affinity(self) -> None:
        hwnd = int(self.winId())
        if hwnd and not self._affinity_applied:
            self._affinity_applied = _apply_windows_overlay_flags(hwnd)

    def _handle_drag_finished(self, new_center: QPoint) -> None:
        base_y = new_center.y() - self._vertical_offset
        self._custom_center = QPoint(new_center.x(), base_y)
        self.position_changed.emit(new_center.x(), base_y)

    def _refresh_visual(self) -> None:
        if self._move_mode:
            preview = self._text or "ตัวอย่างตำแหน่งซับไตเติล Luma"
            self._drag_handle.configure(
                self._compute_geometry(preview, extra_height=22),
                preview,
                self._build_font(),
                self._text_color,
            )
        elif self._text:
            self._relayout()
            self.update()

    def set_move_mode(self, enabled: bool) -> None:
        """Show dedicated interactive drag handle to reposition the subtitle freely."""
        if self._move_mode == enabled:
            return
        self._move_mode = enabled

        if enabled:
            self.hide()
            preview = self._text or "ตัวอย่างตำแหน่งซับไตเติล Luma"
            geo = self._compute_geometry(preview, extra_height=22)
            self._drag_handle.configure(geo, preview, self._build_font(), self._text_color)
            self._drag_handle.show()
            self._drag_handle.raise_()
            self._drag_handle.activateWindow()
        else:
            self._drag_handle.hide()
            if self._text:
                self._relayout()
                self.show()
                self._ensure_display_affinity()
                self.update()

    def set_region(self, logical_rect: QRect, reset_custom_pos: bool = False) -> None:
        self._target_rect = QRect(logical_rect)
        if reset_custom_pos:
            self._custom_center = None
        self._refresh_visual()

    def set_custom_center(self, x: Optional[int], y: Optional[int]) -> None:
        if x is None or y is None:
            self._custom_center = None
        else:
            self._custom_center = QPoint(int(x), int(y))
        self._refresh_visual()

    def set_font_family(self, family: str) -> None:
        if family:
            self._font_family = family
            self._refresh_visual()

    def set_font_size(self, size: int) -> None:
        self._font_size = max(12, min(72, int(size)))
        self._refresh_visual()

    def set_font_bold(self, bold: bool) -> None:
        self._font_bold = bool(bold)
        self._refresh_visual()

    def set_font_italic(self, italic: bool) -> None:
        self._font_italic = bool(italic)
        self._refresh_visual()

    def set_text_color(self, hex_color: str) -> None:
        c = QColor(hex_color)
        if c.isValid():
            self._text_color = c
            self._refresh_visual()

    def set_outline_color(self, hex_color: str) -> None:
        c = QColor(hex_color)
        if c.isValid():
            self._outline_color = c
            if self.isVisible():
                self.update()

    def set_outline_width(self, width: int) -> None:
        self._outline_width = max(0, min(4, int(width)))
        if self.isVisible():
            self.update()

    def set_bg_color(self, hex_color: str) -> None:
        c = QColor(hex_color)
        if c.isValid():
            self._bg_color = c
            if self.isVisible():
                self.update()

    def set_bg_opacity(self, opacity_percent: int) -> None:
        self._bg_opacity = max(0, min(100, int(opacity_percent)))
        if self.isVisible():
            self.update()

    def set_bg_radius(self, radius: int) -> None:
        self._bg_radius = max(0, min(24, int(radius)))
        if self.isVisible():
            self.update()

    def set_alignment(self, alignment: str) -> None:
        if alignment in ("left", "center", "right"):
            self._alignment = alignment
            if self.isVisible():
                self.update()

    def set_cover_mode(self, enabled: bool) -> None:
        """When enabled, expand background box to cover the entire captured subtitle region."""
        self._cover_mode = bool(enabled)
        self._refresh_visual()

    def set_bilingual_mode(self, enabled: bool) -> None:
        """When enabled, render the original OCR subtitle above the Thai translation."""
        self._bilingual_mode = bool(enabled)
        self._refresh_visual()

    def set_vertical_offset(self, offset_px: int) -> None:
        self._vertical_offset = int(offset_px)
        self._refresh_visual()

    def set_subtitle(self, text: str, original_text: str = "") -> None:
        """Update displayed subtitle text; auto-hides when empty."""
        cleaned = (text or "").strip()
        if not cleaned:
            self._text = ""
            self._original_text = ""
            self.hide()
            return

        self._text = cleaned
        self._original_text = (original_text or "").strip()
        if self._move_mode:
            self._refresh_visual()
            return

        self._relayout()
        if not self.isVisible():
            self.show()
            self._ensure_display_affinity()
        self.update()

    def clear_subtitle(self) -> None:
        self.set_subtitle("", "")

    def _build_font(self) -> QFont:
        font = QFont(self._font_family, self._font_size)
        font.setFamilies([self._font_family, "Tahoma", "Leelawadee UI", "Segoe UI", "sans-serif"])
        font.setBold(self._font_bold)
        font.setItalic(self._font_italic)
        return font

    def _build_original_font(self) -> QFont:
        orig_size = max(11, int(round(self._font_size * 0.68)))
        font = QFont(self._font_family, orig_size)
        font.setFamilies([self._font_family, "Segoe UI", "Tahoma", "sans-serif"])
        font.setBold(False)
        font.setItalic(self._font_italic)
        return font

    def _h_align_flag(self) -> Qt.AlignmentFlag:
        if self._alignment == "left":
            return Qt.AlignmentFlag.AlignLeft
        if self._alignment == "right":
            return Qt.AlignmentFlag.AlignRight
        return Qt.AlignmentFlag.AlignHCenter

    def _build_text_doc(
        self,
        text: str,
        max_text_width: float,
        font: Optional[QFont] = None,
    ) -> QTextDocument:
        """Build a QTextDocument with proper Thai word-boundary wrapping."""
        doc = QTextDocument()
        doc.setDocumentMargin(0)
        doc.setDefaultFont(font if font is not None else self._build_font())
        opt = QTextOption()
        opt.setAlignment(self._h_align_flag())
        opt.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        doc.setDefaultTextOption(opt)
        doc.setTextWidth(max_text_width)
        doc.setPlainText(text)
        return doc

    def _compute_geometry(self, text: str, extra_height: int = 0) -> QRect:
        screen = (
            QApplication.screenAt(self._custom_center)
            if self._custom_center is not None
            else (
                QApplication.screenAt(self._target_rect.center())
                if self._target_rect is not None
                else QApplication.primaryScreen()
            )
        ) or QApplication.primaryScreen()
        # Use full screen.geometry() (not availableGeometry) so overlay can cover
        # subtitles at the very bottom of fullscreen videos (where the taskbar sits).
        screen_geo = screen.geometry() if screen else QRect(0, 0, 1280, 720)

        outline_pad = max(2, self._outline_width + 2)
        pad_x = self._pad_x + outline_pad
        pad_y = self._pad_y + outline_pad + 4  # extra room for Thai tone marks / lower vowels

        max_allowed_w = max(360, int(screen_geo.width() * 0.85))
        if self._target_rect is not None and self._target_rect.width() > 0:
            # Allow slightly wider than capture box if needed so Thai wraps naturally
            target_w = max(self._target_rect.width(), 420)
            max_text_width = min(max_allowed_w - pad_x * 2, max(320, target_w - pad_x * 2))
        else:
            max_text_width = int(screen_geo.width() * 0.72) - pad_x * 2

        doc = self._build_text_doc(text, float(max_text_width))
        measured_w = math.ceil(doc.idealWidth()) + 8  # room for bold/italic overhang
        measured_h = math.ceil(doc.size().height()) + 6

        if self._bilingual_mode and self._original_text and extra_height == 0:
            orig_doc = self._build_text_doc(
                self._original_text,
                float(max_text_width),
                font=self._build_original_font(),
            )
            measured_w = max(measured_w, math.ceil(orig_doc.idealWidth()) + 8)
            measured_h += math.ceil(orig_doc.size().height()) + 6

        text_box_w = min(max_text_width + pad_x * 2, measured_w + pad_x * 2)
        text_box_h = measured_h + pad_y * 2 + extra_height

        # Cover Mode: span at least the full width & height of the selected subtitle region
        if self._cover_mode and self._target_rect is not None:
            box_w = max(self._target_rect.width(), text_box_w)
            box_h = max(self._target_rect.height() + extra_height, text_box_h)
        else:
            box_w = max(text_box_w, 340 if extra_height else 120)
            box_h = text_box_h

        if self._custom_center is not None:
            center_x = self._custom_center.x()
            center_y = self._custom_center.y() + self._vertical_offset
            x = int(center_x - box_w / 2)
            y = int(center_y - box_h / 2)
        elif self._target_rect is not None:
            center_x = self._target_rect.center().x()
            center_y = self._target_rect.center().y() + self._vertical_offset
            x = int(center_x - box_w / 2)
            y = int(center_y - box_h / 2)
        else:
            x = int(screen_geo.center().x() - box_w / 2)
            y = int(screen_geo.bottom() - box_h - 80 + self._vertical_offset)

        # Keep overlay fully inside full screen bounds so edges never clip off-screen
        x = max(screen_geo.left() + 2, min(x, screen_geo.right() - box_w - 2))
        y = max(screen_geo.top() + 2, min(y, screen_geo.bottom() - box_h - 2))

        return QRect(x, y, box_w, box_h)

    def _relayout(self) -> None:
        if not self._text:
            return
        self.setGeometry(self._compute_geometry(self._text))

    @staticmethod
    def _draw_doc(painter: QPainter, doc: QTextDocument, x: float, y: float, color: QColor) -> None:
        painter.save()
        painter.translate(x, y)
        ctx = QAbstractTextDocumentLayout.PaintContext()
        ctx.palette.setColor(QPalette.ColorRole.Text, color)
        doc.documentLayout().draw(painter, ctx)
        painter.restore()

    def paintEvent(self, event) -> None:  # noqa: N802
        if not self._text:
            return

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

        rect = QRectF(self.rect()).adjusted(1, 1, -1, -1)

        # Semi-transparent or solid rounded background box
        alpha = int(round((self._bg_opacity / 100.0) * 255))
        if alpha > 0:
            bg = QColor(self._bg_color)
            bg.setAlpha(alpha)
            bg_path = QPainterPath()
            bg_path.addRoundedRect(rect, float(self._bg_radius), float(self._bg_radius))
            painter.fillPath(bg_path, bg)

        outline_pad = max(2, self._outline_width + 2)
        pad_x = self._pad_x + outline_pad
        avail_w = max(60.0, float(self.width() - pad_x * 2))

        doc = self._build_text_doc(self._text, avail_w)
        doc_h = doc.size().height()
        origin_x = float(pad_x)

        show_orig = self._bilingual_mode and bool(self._original_text)
        orig_doc: Optional[QTextDocument] = None
        orig_h = 0.0
        gap = 4.0 if show_orig else 0.0
        if show_orig:
            orig_doc = self._build_text_doc(
                self._original_text,
                avail_w,
                font=self._build_original_font(),
            )
            orig_h = orig_doc.size().height()

        total_h = orig_h + gap + doc_h
        start_y = max(float(outline_pad + 2), (self.height() - total_h) / 2.0)

        w = self._outline_width
        if orig_doc is not None:
            if w > 0:
                ow = max(1, min(w, 2))
                outline_orig = QColor(self._outline_color)
                outline_orig.setAlpha(215)
                for dx, dy in ((-ow, 0), (ow, 0), (0, -ow), (0, ow), (ow, ow)):
                    self._draw_doc(painter, orig_doc, origin_x + dx, start_y + dy, outline_orig)
            orig_color = QColor("#d4d4d8")
            self._draw_doc(painter, orig_doc, origin_x, start_y, orig_color)

        origin_y = start_y + orig_h + gap

        # Crisp outline + drop shadow around subtitle text
        if w > 0:
            outline = QColor(self._outline_color)
            outline.setAlpha(235)
            offsets = (
                (-w, 0), (w, 0), (0, -w), (0, w),
                (-w, -w), (w, -w), (-w, w), (w, w),
                (w, w + 1),
            )
            for dx, dy in offsets:
                self._draw_doc(painter, doc, origin_x + dx, origin_y + dy, outline)

        # Main subtitle text
        self._draw_doc(painter, doc, origin_x, origin_y, self._text_color)
        painter.end()
