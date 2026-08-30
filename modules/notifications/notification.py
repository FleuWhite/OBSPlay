"""
Notification widget + stack manager.
Each NotificationWidget is a top-level Tool window so that
setWindowOpacity() and Win32 click-through work correctly.
"""
from __future__ import annotations

import ctypes
from typing import Callable

from PyQt6.QtCore import (
    Qt, QPoint, QRectF, QTimer, QPropertyAnimation, QEasingCurve,
    QParallelAnimationGroup, pyqtProperty,
)
from PyQt6.QtGui import (
    QPainter, QColor, QBrush, QPen, QPainterPath, QFont,
)
from PyQt6.QtWidgets import QApplication, QWidget

from modules.notifications import icons as _icons

# ------------------------------------------------------------------
# Design constants
# ------------------------------------------------------------------
NOTIF_WIDTH = 320
NOTIF_HEIGHT = 56
NOTIF_RADIUS = 8
PADDING_H = 12
ICON_AREA = 36
ICON_SIZE = _icons.ICON_SIZE
ICON_MARGIN = 12
NOTIF_GAP = 8
MAX_STACK = 3

BG_COLOR = QColor(30, 30, 30, int(0.92 * 255))
ICON_BG_COLOR = QColor(255, 255, 255, int(0.10 * 255))
TEXT_COLOR = QColor(255, 255, 255)

# ------------------------------------------------------------------
# Win32 click-through
# ------------------------------------------------------------------
_GWL_EXSTYLE  = -20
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


# ------------------------------------------------------------------
# Event map
# ------------------------------------------------------------------
_EVENT_MAP: dict[str, tuple[str, Callable]] = {
    "obs.replay_buffer_started": ("Instant Replay is on",  _icons.draw_replay_on),
    "obs.replay_buffer_saved":   ("Replay saved",          _icons.draw_checkmark),
    "obs.replay_buffer_stopped": ("Instant Replay is off", _icons.draw_replay_off),
    "obs.recording_started":     ("Recording started",     _icons.draw_record_on),
    "obs.recording_stopped":     ("Recording saved",       _icons.draw_checkmark),
    "obs.recording_paused":      ("Recording paused",      _icons.draw_record_paused),
    "obs.connected":             ("Connected to OBS",      _icons.draw_connected),
    "obs.disconnected":          ("OBS Disconnected",      _icons.draw_disconnected),
    "obs.aac_switched":          ("App audio",             _icons.draw_audio),
    "obs.file_organized":        ("File organized",        _icons.draw_folder),
    "gallery.compress_done":     ("Compression complete",  _icons.draw_checkmark),
    "gallery.trim_done":          ("Trim complete",         _icons.draw_checkmark),
}

_LONG_DURATION_EVENTS = {"obs.disconnected"}


# ------------------------------------------------------------------
# NotificationWidget — top-level transparent window
# ------------------------------------------------------------------

class NotificationWidget(QWidget):
    def __init__(self, event: str, font_size: int, opacity_pct: int, label: str = ""):
        # No parent → top-level window → setWindowOpacity works
        super().__init__(None)

        default_text, draw_fn = _EVENT_MAP.get(event, ("Event: " + event, _icons.draw_checkmark))
        self._text = label if label else default_text
        self._draw_icon = draw_fn
        self._font_size = font_size
        self._opacity_pct = opacity_pct / 100.0

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setFixedSize(NOTIF_WIDTH, NOTIF_HEIGHT)
        self.setWindowOpacity(0.0)
        self.entering = True  # True while enter animation is running

        # Cached font — allocated once per widget instead of on every paint
        self._font = QFont("Segoe UI", self._font_size)
        self._font.setWeight(QFont.Weight.Medium)

    def show(self) -> None:
        super().show()
        _apply_click_through(int(self.winId()))

    # ---- Qt properties for animation ----

    def _get_opacity(self) -> float:
        return self.windowOpacity()

    def _set_opacity(self, v: float) -> None:
        self.setWindowOpacity(v)

    opacity = pyqtProperty(float, fget=_get_opacity, fset=_set_opacity)

    def _get_pos_x(self) -> int:
        return self.x()

    def _set_pos_x(self, v: int) -> None:
        self.move(v, self.y())

    pos_x = pyqtProperty(int, fget=_get_pos_x, fset=_set_pos_x)

    # ---- Painting ----

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        # Background pill
        bg = QColor(BG_COLOR)
        bg.setAlphaF(BG_COLOR.alphaF() * self._opacity_pct)
        p.setBrush(QBrush(bg))
        p.setPen(Qt.PenStyle.NoPen)
        path = QPainterPath()
        path.addRoundedRect(QRectF(0, 0, NOTIF_WIDTH, NOTIF_HEIGHT), NOTIF_RADIUS, NOTIF_RADIUS)
        p.drawPath(path)

        # Icon container
        icon_x = float(PADDING_H)
        icon_y = (NOTIF_HEIGHT - ICON_AREA) / 2.0
        p.setBrush(QBrush(ICON_BG_COLOR))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawEllipse(QRectF(icon_x, icon_y, ICON_AREA, ICON_AREA))

        # Icon
        self._draw_icon(p, icon_x + (ICON_AREA - ICON_SIZE) / 2,
                           icon_y + (ICON_AREA - ICON_SIZE) / 2)

        # Text
        p.setFont(self._font)
        p.setPen(QPen(TEXT_COLOR))
        text_x = PADDING_H + ICON_AREA + ICON_MARGIN
        p.drawText(QRectF(text_x, 0, NOTIF_WIDTH - text_x - PADDING_H, NOTIF_HEIGHT),
                   Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                   self._text)
        p.end()


# ------------------------------------------------------------------
# NotificationStack
# ------------------------------------------------------------------

class NotificationStack:
    def __init__(
        self,
        monitor: int,
        position: str,
        margin: int,
        display_ms: int,
        anim_ms: int,
        opacity: int,
        font_size: int,
    ):
        self._monitor = monitor
        self._position = position
        self._margin = margin
        self._display_ms = display_ms
        self._anim_ms = anim_ms
        self._opacity = opacity
        self._font_size = font_size
        self._stack: list[NotificationWidget] = []

    # ------------------------------------------------------------------
    # Public
    # ------------------------------------------------------------------

    def show_notification(self, event: str, long_duration: bool = False, label: str = "") -> None:
        if len(self._stack) >= MAX_STACK:
            self._dismiss(self._stack[0], animate=False)

        w = NotificationWidget(event, self._font_size, self._opacity, label=label)
        self._stack.append(w)

        target = self._target_pos(len(self._stack) - 1)
        w.move(target)
        w.show()
        self._animate_enter(w, target)

        duration = 5000 if long_duration else self._display_ms
        QTimer.singleShot(duration, lambda: self._dismiss(w))

    def update_settings(self, monitor: int, position: str, margin: int,
                        display_ms: int, anim_ms: int, opacity: int, font_size: int) -> None:
        self._monitor = monitor
        self._position = position
        self._margin = margin
        self._display_ms = display_ms
        self._anim_ms = anim_ms
        self._opacity = opacity
        self._font_size = font_size
        self._layout_all(animate=False)

    # ------------------------------------------------------------------
    # Positioning  (screen coordinates — top-level windows use these)
    # ------------------------------------------------------------------

    def _screen_geometry(self):
        screens = QApplication.screens()
        if self._monitor < len(screens):
            return screens[self._monitor].availableGeometry()
        return QApplication.primaryScreen().availableGeometry()

    def _target_pos(self, index: int) -> QPoint:
        g = self._screen_geometry()
        slot_h = NOTIF_HEIGHT + NOTIF_GAP
        pos = self._position

        if pos == "top-right":
            x = g.x() + g.width() - NOTIF_WIDTH - self._margin
            y = g.y() + self._margin + index * slot_h
        elif pos == "top-left":
            x = g.x() + self._margin
            y = g.y() + self._margin + index * slot_h
        elif pos == "bottom-right":
            count = len(self._stack)
            x = g.x() + g.width() - NOTIF_WIDTH - self._margin
            y = g.y() + g.height() - self._margin - (count - index) * slot_h
        elif pos == "bottom-left":
            count = len(self._stack)
            x = g.x() + self._margin
            y = g.y() + g.height() - self._margin - (count - index) * slot_h
        else:
            x = g.x() + g.width() - NOTIF_WIDTH - self._margin
            y = g.y() + self._margin + index * slot_h

        return QPoint(x, y)

    def _layout_all(self, animate: bool = True) -> None:
        for i, w in enumerate(self._stack):
            target = self._target_pos(i)
            if animate and not w.entering:
                # Don't touch entering widgets — their enter animation owns pos_x and opacity
                self._animate_move(w, target)
            else:
                w.move(target)

    # ------------------------------------------------------------------
    # Animations
    # ------------------------------------------------------------------

    @staticmethod
    def _stop_anim(w: NotificationWidget, attr: str) -> None:
        anim = getattr(w, attr, None)
        if anim is not None:
            anim.stop()
            setattr(w, attr, None)

    def _animate_enter(self, w: NotificationWidget, target: QPoint) -> None:
        self._stop_anim(w, "_enter_anim")
        right_offset = 30 if "right" in self._position else -30
        w.move(target.x() + right_offset, target.y())

        # No parent on animations — avoids Qt ownership/conflict issues
        anim_x = QPropertyAnimation(w, b"pos_x")
        anim_x.setDuration(self._anim_ms)
        anim_x.setStartValue(target.x() + right_offset)
        anim_x.setEndValue(target.x())
        anim_x.setEasingCurve(QEasingCurve.Type.OutCubic)

        anim_op = QPropertyAnimation(w, b"opacity")
        anim_op.setDuration(self._anim_ms)
        anim_op.setStartValue(0.0)
        anim_op.setEndValue(1.0)
        anim_op.setEasingCurve(QEasingCurve.Type.OutCubic)

        group = QParallelAnimationGroup()
        group.addAnimation(anim_x)
        group.addAnimation(anim_op)
        group.finished.connect(lambda: setattr(w, "entering", False))
        group.start()
        w._enter_anim = group  # keep alive via attribute

    def _animate_exit(self, w: NotificationWidget, on_done: Callable) -> None:
        # Stop enter animation so opacity/pos_x are not contested
        self._stop_anim(w, "_enter_anim")
        w.entering = False
        dur = max(int(self._anim_ms * 0.8), 150)
        right_offset = 20 if "right" in self._position else -20

        anim_x = QPropertyAnimation(w, b"pos_x")
        anim_x.setDuration(dur)
        anim_x.setStartValue(w.x())
        anim_x.setEndValue(w.x() + right_offset)
        anim_x.setEasingCurve(QEasingCurve.Type.InCubic)

        anim_op = QPropertyAnimation(w, b"opacity")
        anim_op.setDuration(dur)
        anim_op.setStartValue(w.windowOpacity())
        anim_op.setEndValue(0.0)
        anim_op.setEasingCurve(QEasingCurve.Type.InCubic)

        group = QParallelAnimationGroup()
        group.addAnimation(anim_x)
        group.addAnimation(anim_op)
        group.start()
        w._exit_anim = group  # keep alive via attribute

        # QTimer is more reliable than group.finished for cleanup
        called = [False]
        def _safe_done():
            if not called[0]:
                called[0] = True
                on_done()
        QTimer.singleShot(dur + 20, _safe_done)

    def _animate_move(self, w: NotificationWidget, target: QPoint) -> None:
        self._stop_anim(w, "_move_anim")
        anim = QPropertyAnimation(w, b"pos_x")
        anim.setDuration(200)
        anim.setStartValue(w.x())
        anim.setEndValue(target.x())
        anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        anim.start()
        w._move_anim = anim  # keep alive via attribute
        w.move(w.x(), target.y())

    # ------------------------------------------------------------------
    # Dismiss
    # ------------------------------------------------------------------

    def _dismiss(self, w: NotificationWidget, animate: bool = True) -> None:
        if w not in self._stack:
            return

        def _cleanup():
            if w in self._stack:
                self._stack.remove(w)
            w.hide()
            w.deleteLater()
            self._layout_all(animate=True)

        if animate:
            self._animate_exit(w, _cleanup)
        else:
            _cleanup()
