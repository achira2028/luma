"""Full-screen translucent Region Selector for choosing the subtitle capture box."""

from __future__ import annotations

from typing import Dict, Optional

from PySide6.QtCore import QPoint, QRect, Qt, Signal
from PySide6.QtGui import QColor, QFont, QGuiApplication, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QWidget


class RegionSelector(QWidget):
    """Translucent full-screen overlay that lets the user drag-select a subtitle box."""

    # Emits (physical_capture_region_dict, logical_QRect)
    region_selected = Signal(dict, QRect)
    selection_cancelled = Signal()

    MIN_WIDTH = 24
    MIN_HEIGHT = 16

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

        self._origin: Optional[QPoint] = None
        self._current: Optional[QPoint] = None
        self._dragging: bool = False
        self._virtual_geo: QRect = self._compute_virtual_geometry()
        self._hint_text = (
            "คลิกค้างแล้วลากครอบกรอบซับไตเติล (แนะนำให้ลากสูงพอสำหรับซับ 2 บรรทัด)  |  กด ESC เพื่อยกเลิก"
        )

    @staticmethod
    def _compute_virtual_geometry() -> QRect:
        screens = QGuiApplication.screens()
        if not screens:
            return QRect(0, 0, 1920, 1080)
        geo = QRect(screens[0].geometry())
        for screen in screens[1:]:
            geo = geo.united(screen.geometry())
        return geo

    def start_selection(self) -> None:
        """Show the full-screen selector across all connected monitors."""
        self._origin = None
        self._current = None
        self._dragging = False
        self._virtual_geo = self._compute_virtual_geometry()
        self.setGeometry(self._virtual_geo)
        self.show()
        self.raise_()
        self.activateWindow()

    def _current_local_rect(self) -> QRect:
        if self._origin is None or self._current is None:
            return QRect()
        return QRect(self._origin, self._current).normalized()

    def _to_physical_region(self, logical_rect: QRect) -> Dict[str, int]:
        """Convert Qt logical QRect to physical screen pixels for mss."""
        center = logical_rect.center()
        screen = QGuiApplication.screenAt(center) or QGuiApplication.primaryScreen()
        if screen is None:
            return {
                "left": logical_rect.x(),
                "top": logical_rect.y(),
                "width": logical_rect.width(),
                "height": logical_rect.height(),
            }

        dpr = float(screen.devicePixelRatio())
        s_geo = screen.geometry()

        phys_left = int(round(s_geo.x() + (logical_rect.x() - s_geo.x()) * dpr))
        phys_top = int(round(s_geo.y() + (logical_rect.y() - s_geo.y()) * dpr))
        phys_width = max(1, int(round(logical_rect.width() * dpr)))
        phys_height = max(1, int(round(logical_rect.height() * dpr)))

        return {
            "left": phys_left,
            "top": phys_top,
            "width": phys_width,
            "height": phys_height,
        }

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self._origin = event.position().toPoint()
            self._current = self._origin
            self._dragging = True
            self.update()
        elif event.button() == Qt.MouseButton.RightButton:
            self._cancel()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._dragging:
            self._current = event.position().toPoint()
            self.update()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() != Qt.MouseButton.LeftButton or not self._dragging:
            return

        self._dragging = False
        self._current = event.position().toPoint()
        local_rect = self._current_local_rect()

        if local_rect.width() < self.MIN_WIDTH or local_rect.height() < self.MIN_HEIGHT:
            # Ignore tiny accidental clicks; keep selector open
            self._origin = None
            self._current = None
            self.update()
            return

        global_top_left = self.mapToGlobal(local_rect.topLeft())
        logical_rect = QRect(global_top_left, local_rect.size())
        physical_region = self._to_physical_region(logical_rect)

        self.hide()
        self.region_selected.emit(physical_region, logical_rect)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if event.key() == Qt.Key.Key_Escape:
            self._cancel()
        else:
            super().keyPressEvent(event)

    def _cancel(self) -> None:
        self._dragging = False
        self._origin = None
        self._current = None
        self.hide()
        self.selection_cancelled.emit()

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        full_rect = self.rect()
        sel_rect = self._current_local_rect()

        # Dimmed screen with clear cutout inside selection rectangle
        dim_path = QPainterPath()
        dim_path.addRect(full_rect)
        if not sel_rect.isEmpty():
            cutout = QPainterPath()
            cutout.addRect(sel_rect)
            dim_path = dim_path.subtracted(cutout)

        painter.fillPath(dim_path, QColor(0, 0, 0, 120))

        # Top instruction banner on primary screen
        primary = QGuiApplication.primaryScreen()
        if primary is not None:
            p_geo = primary.geometry()
            banner_top_left = self.mapFromGlobal(p_geo.topLeft())
            banner_w = min(760, p_geo.width() - 40)
            banner_x = banner_top_left.x() + (p_geo.width() - banner_w) // 2
            banner_y = banner_top_left.y() + 28
        else:
            banner_w = 720
            banner_x = (full_rect.width() - banner_w) // 2
            banner_y = 28

        banner_rect = QRect(banner_x, banner_y, banner_w, 42)
        painter.setBrush(QColor(18, 22, 30, 225))
        painter.setPen(QPen(QColor(56, 189, 248, 200), 1.5))
        painter.drawRoundedRect(banner_rect, 8, 8)

        painter.setFont(QFont("Segoe UI", 10, QFont.Weight.DemiBold))
        painter.setPen(QColor(255, 255, 255))
        painter.drawText(banner_rect, Qt.AlignmentFlag.AlignCenter, self._hint_text)

        # Draw selection border and dimension badge
        if not sel_rect.isEmpty():
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QColor(56, 189, 248), 2.5))
            painter.drawRect(sel_rect)

            dim_text = f"{sel_rect.width()} × {sel_rect.height()} px"
            badge_w = 130
            badge_h = 26
            badge_x = sel_rect.x()
            badge_y = sel_rect.y() - badge_h - 6
            if badge_y < 8:
                badge_y = sel_rect.bottom() + 6

            badge_rect = QRect(badge_x, badge_y, badge_w, badge_h)
            painter.setBrush(QColor(15, 23, 42, 220))
            painter.setPen(QPen(QColor(56, 189, 248), 1))
            painter.drawRoundedRect(badge_rect, 5, 5)
            painter.setPen(QColor(255, 255, 255))
            painter.drawText(badge_rect, Qt.AlignmentFlag.AlignCenter, dim_text)

        painter.end()
