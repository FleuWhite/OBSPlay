"""
IndicatorWidget — small persistent corner dot(s) showing OBS recording state.
CompressIndicator — separate pill showing compression progress.
"""
from __future__ import annotations

import ctypes

from PyQt6.QtCore import (
    Qt, QPoint, QPropertyAnimation, QEasingCurve, pyqtProperty, QRectF,
)
from PyQt6.QtGui import QPainter, QColor, QFont, QPen, QBrush
from PyQt6.QtWidgets import QApplication, QWidget

# ---------------------------------------------------------------------------
# Design constants
# ---------------------------------------------------------------------------

_DOT_GAP = 4
_PADDING = 4

_COLOR_REPLAY    = QColor("#76B900")
_COLOR_RECORDING = QColor("#E53935")
_COLOR_PAUSED    = QColor("#FFC107")
_BG_COLOR        = QColor(0, 0, 0, int(0.45 * 255))

_ANIM_MS = 150

# ---------------------------------------------------------------------------
# Win32 click-through
# ---------------------------------------------------------------------------

_GWL_EXSTYLE      = -20
_WS_EX_LAYERED    = 0x00080000
_WS_EX_TRANSPARENT = 0x00000020
_WS_EX_TOOLWINDOW  = 0x00000080
_WS_EX_NOACTIVATE  = 0x08000000


def _apply_click_through(hwnd: int) -> None:
    try:
        ex = ctypes.windll.user32.GetWindowLongW(hwnd, _GWL_EXSTYLE)
        ex |= _WS_EX_LAYERED | _WS_EX_TRANSPARENT | _WS_EX_TOOLWINDOW | _WS_EX_NOACTIVATE
        ctypes.windll.user32.SetWindowLongW(hwnd, _GWL_EXSTYLE, ex)
    except Exception:
        pass


def _screen_geometry(monitor: int):
    screens = QApplication.screens()
    if monitor < len(screens):
        return screens[monitor].availableGeometry()
    return QApplication.primaryScreen().availableGeometry()


# ---------------------------------------------------------------------------
# IndicatorWidget — recording/replay dots
# ---------------------------------------------------------------------------

class IndicatorWidget(QWidget):
    def __init__(
        self,
        monitor: int = 0,
        position: str = "top-right",
        margin: int = 8,
        dot_size: int = 14,
        opacity_pct: int = 80,
    ):
        super().__init__(None)

        self._monitor     = monitor
        self._position    = position
        self._margin      = margin
        self._dot_size    = dot_size
        self._opacity_pct = opacity_pct / 100.0

        self._replay_active    = False
        self._recording_active = False
        self._recording_paused = False
        self._dots: list[QColor] = []

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setWindowOpacity(0.0)

        self._anim: QPropertyAnimation | None = None
        self._visible_target = False
        self._refresh()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def set_state(self, replay_active, recording_active, recording_paused) -> None:
        self._replay_active    = replay_active
        self._recording_active = recording_active
        self._recording_paused = recording_paused
        self._refresh()

    def update_settings(self, monitor, position, margin, dot_size, opacity_pct) -> None:
        self._monitor     = monitor
        self._position    = position
        self._margin      = margin
        self._dot_size    = dot_size
        self._opacity_pct = opacity_pct / 100.0
        self._refresh()

    def current_height(self) -> int:
        return self.height()

    # ------------------------------------------------------------------
    # Qt property for animation
    # ------------------------------------------------------------------

    def _get_opacity(self) -> float:
        return self.windowOpacity()

    def _set_opacity(self, v: float) -> None:
        self.setWindowOpacity(v)

    opacity = pyqtProperty(float, fget=_get_opacity, fset=_set_opacity)

    def show(self) -> None:
        super().show()
        _apply_click_through(int(self.winId()))

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _compute_dots(self) -> list[QColor]:
        dots: list[QColor] = []
        if self._replay_active:
            dots.append(_COLOR_REPLAY)
        if self._recording_active:
            dots.append(_COLOR_PAUSED if self._recording_paused else _COLOR_RECORDING)
        return dots

    def _widget_size(self, n_dots: int) -> tuple[int, int]:
        bg_size = self._dot_size + 8
        w = bg_size + _PADDING * 2
        h = (bg_size + _PADDING * 2 if n_dots <= 1
             else bg_size * n_dots + _DOT_GAP * (n_dots - 1) + _PADDING * 2)
        return w, h

    def _compute_position(self, w: int, h: int) -> QPoint:
        g = _screen_geometry(self._monitor)
        m = self._margin
        pos = self._position
        if pos == "top-right":
            return QPoint(g.x() + g.width() - w - m, g.y() + m)
        elif pos == "top-left":
            return QPoint(g.x() + m, g.y() + m)
        elif pos == "bottom-right":
            return QPoint(g.x() + g.width() - w - m, g.y() + g.height() - h - m)
        elif pos == "bottom-left":
            return QPoint(g.x() + m, g.y() + g.height() - h - m)
        return QPoint(g.x() + g.width() - w - m, g.y() + m)

    def _refresh(self) -> None:
        new_dots = self._compute_dots()
        should_show = len(new_dots) > 0
        self._dots = new_dots

        n = max(len(new_dots), 1)
        w, h = self._widget_size(n)
        self.setFixedSize(w, h)
        self.move(self._compute_position(w, h))
        self.update()

        if should_show and not self._visible_target:
            self._visible_target = True
            self._fade(True)
        elif not should_show and self._visible_target:
            self._visible_target = False
            self._fade(False)

    def _fade(self, fade_in: bool) -> None:
        if self._anim is not None:
            self._anim.stop()
            self._anim = None
        current = self.windowOpacity()
        target  = self._opacity_pct if fade_in else 0.0
        if fade_in and not self.isVisible():
            self.show()
        anim = QPropertyAnimation(self, b"opacity")
        anim.setDuration(_ANIM_MS)
        anim.setStartValue(current)
        anim.setEndValue(target)
        anim.setEasingCurve(
            QEasingCurve.Type.OutCubic if fade_in else QEasingCurve.Type.InCubic)
        if not fade_in:
            anim.finished.connect(self.hide)
        anim.start()
        self._anim = anim

    def paintEvent(self, _event) -> None:
        if not self._dots:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        bg_diam = self._dot_size + 8
        dot_d   = self._dot_size
        for i, color in enumerate(self._dots):
            cx = _PADDING + bg_diam // 2
            cy = _PADDING + bg_diam // 2 + i * (bg_diam + _DOT_GAP)
            p.setBrush(_BG_COLOR)
            p.setPen(Qt.PenStyle.NoPen)
            p.drawEllipse(cx - bg_diam // 2, cy - bg_diam // 2, bg_diam, bg_diam)
            p.setBrush(color)
            p.setPen(Qt.PenStyle.NoPen)
            p.drawEllipse(cx - dot_d // 2, cy - dot_d // 2, dot_d, dot_d)
        p.end()


# ---------------------------------------------------------------------------
# CompressIndicator — separate pill for compress progress
# ---------------------------------------------------------------------------

_PILL_W = 88
_PILL_H = 36
_PILL_GAP = 6          # gap between dots widget and this pill
_ARC_R  = 10           # radius of the progress arc inside the pill
_GREEN = QColor(76, 175, 80)


class CompressIndicator(QWidget):
    """Standalone pill that shows compression progress, separate from the dots."""

    def __init__(
        self,
        monitor: int = 0,
        position: str = "top-right",
        margin: int = 8,
    ):
        super().__init__(None)
        self._monitor  = monitor
        self._position = position
        self._margin   = margin
        self._pct: int = -1
        self._dots_h   = 0    # height of the IndicatorWidget to offset below/above it

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setFixedSize(_PILL_W, _PILL_H)
        self.setWindowOpacity(0.0)

        self._anim: QPropertyAnimation | None = None
        self._visible_target = False

        # Cached paint resources — allocated once after QApplication exists
        self._track_pen = QPen(QColor(255, 255, 255, 35), 2.5,
                               Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
        self._arc_pen_dim = QPen(QColor(76, 175, 80, 200), 2.5,
                                 Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
        self._arc_pen = QPen(_GREEN, 2.5,
                             Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
        self._compress_font = QFont("Segoe UI", 13)
        self._compress_font.setWeight(QFont.Weight.Medium)
        self._pct_text_pen = QPen(QColor(255, 255, 255, 215))

    def show(self) -> None:
        super().show()
        _apply_click_through(int(self.winId()))

    def _get_opacity(self) -> float:
        return self.windowOpacity()

    def _set_opacity(self, v: float) -> None:
        self.setWindowOpacity(v)

    opacity = pyqtProperty(float, fget=_get_opacity, fset=_set_opacity)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def set_dots_height(self, h: int) -> None:
        self._dots_h = h
        self._reposition()

    def set_compress(self, pct: int | None) -> None:
        if pct is None:
            if self._visible_target:
                self._visible_target = False
                self._fade(False)
        else:
            self._pct = pct
            self.update()
            if not self._visible_target:
                self._visible_target = True
                self._reposition()
                self._fade(True)

    def update_settings(self, monitor: int, position: str, margin: int) -> None:
        self._monitor  = monitor
        self._position = position
        self._margin   = margin
        self._reposition()

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _reposition(self) -> None:
        g = _screen_geometry(self._monitor)
        m = self._margin
        w, h = _PILL_W, _PILL_H
        pos = self._position

        if "right" in pos:
            x = g.x() + g.width() - w - m
        else:
            x = g.x() + m

        if "top" in pos:
            y = g.y() + m + (self._dots_h + _PILL_GAP if self._dots_h else 0)
        else:
            y = g.y() + g.height() - h - m - (self._dots_h + _PILL_GAP if self._dots_h else 0)

        self.move(x, y)

    def _fade(self, fade_in: bool) -> None:
        if self._anim is not None:
            self._anim.stop()
            self._anim = None
        if fade_in and not self.isVisible():
            self.show()
        target = 0.95 if fade_in else 0.0
        anim = QPropertyAnimation(self, b"opacity")
        anim.setDuration(_ANIM_MS)
        anim.setStartValue(self.windowOpacity())
        anim.setEndValue(target)
        anim.setEasingCurve(
            QEasingCurve.Type.OutCubic if fade_in else QEasingCurve.Type.InCubic)
        if not fade_in:
            anim.finished.connect(self.hide)
        anim.start()
        self._anim = anim

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        # Background pill — same dark style as the dots widget
        p.setBrush(QBrush(QColor(0, 0, 0, int(0.45 * 255))))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawRoundedRect(QRectF(0, 0, _PILL_W, _PILL_H), 7, 7)

        # ── Mini progress arc (left side) ──────────────────────────────
        # Icon area: left 36px, centred vertically
        cx = 18.0
        cy = _PILL_H / 2.0
        r  = float(_ARC_R)

        # Track ring
        p.setPen(self._track_pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawEllipse(QRectF(cx - r, cy - r, r * 2, r * 2))

        # Progress arc — clockwise from 12 o'clock
        if self._pct < 0:
            p.setPen(self._arc_pen_dim)
            p.drawArc(QRectF(cx - r, cy - r, r * 2, r * 2),
                      90 * 16, -100 * 16)
        else:
            span = -int(self._pct / 100 * 360 * 16)
            p.setPen(self._arc_pen)
            p.drawArc(QRectF(cx - r, cy - r, r * 2, r * 2),
                      90 * 16, span)

        # ── Percentage text (right side) ───────────────────────────────
        pct_str = f"{self._pct}%" if self._pct >= 0 else "…"
        p.setFont(self._compress_font)
        p.setPen(self._pct_text_pen)
        # Right portion: from x=36 to end, centred vertically
        p.drawText(QRectF(36, 0, _PILL_W - 36, _PILL_H),
                   Qt.AlignmentFlag.AlignCenter, pct_str)

        p.end()
