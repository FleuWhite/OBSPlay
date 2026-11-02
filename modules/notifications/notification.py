"""
Notification widget + stack manager.
Each NotificationWidget is a top-level Tool window so that
setWindowOpacity() and Win32 click-through work correctly.

Every toast has the same shape — icon well, title, optional detail line, a
thin bar that drains while it is on screen — and its colour says who spoke:
lime is replay/export, coral is recording, amber needs attention, grey is
plain information.
"""
from __future__ import annotations

import ctypes
import math
import time
from typing import Callable

from PyQt6 import sip
from PyQt6.QtCore import Qt, QPoint, QRectF, QTimer, QEasingCurve
from PyQt6.QtGui import QPainter, QColor, QPen, QPainterPath, QFont, QFontMetrics
from PyQt6.QtWidgets import QApplication, QWidget

from ui import anim, glyphs, tokens as T

# ------------------------------------------------------------------
# Design constants
# ------------------------------------------------------------------
NOTIF_WIDTH = 380
NOTIF_HEIGHT = 68          # two lines; single-line toasts use NOTIF_HEIGHT_1
NOTIF_HEIGHT_1 = 60
NOTIF_RADIUS = 16
PADDING_H = 14
ICON_AREA = 40
ICON_MARGIN = 14
NOTIF_GAP = 10
MAX_STACK = 3

# tone -> (well fill, foreground)
_TONES = {
    "lime":  (T.qc(T.LIME, 36), T.qc(T.LIME)),
    "coral": (T.qc(T.CORAL, 41), T.qc(T.CORAL)),
    "amber": (T.qc(T.AMBER, 41), T.qc(T.AMBER)),
    "grey":  (T.white(20), T.qc(T.TEXT_2)),
}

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
# Event map: event -> (default title, tone, icon)
# ------------------------------------------------------------------
_EVENT_MAP: dict[str, tuple[str, str, str]] = {
    "obs.replay_buffer_started": ("Instant Replay is on",  "lime",  "live"),
    "obs.replay_buffer_saved":   ("Replay saved",          "lime",  "check"),
    "obs.replay_buffer_stopped": ("Instant Replay is off", "grey",  "off"),
    "obs.recording_started":     ("Recording started",     "coral", "rec"),
    "obs.recording_stopped":     ("Recording saved",       "coral", "stop"),
    "obs.recording_paused":      ("Recording paused",      "coral", "pause"),
    "obs.connected":             ("Connected to OBS",      "lime",  "check"),
    "obs.disconnected":          ("OBS disconnected",      "amber", "spinner"),
    "obs.aac_switched":          ("App audio",             "grey",  "music"),
    "obs.file_organized":        ("File organized",        "grey",  "folder"),
    "gallery.compress_done":     ("Export finished",       "lime",  "download"),
    "gallery.trim_done":         ("Export finished",       "lime",  "download"),
    "gallery.frame_saved":       ("Frame saved",           "grey",  "camera"),
}

_LONG_DURATION_EVENTS = {"obs.disconnected"}


def _draw_well_icon(p: QPainter, kind: str, rect: QRectF, fg: QColor, t: float) -> None:
    """Icon inside the well.  ``t`` is seconds since the toast appeared."""
    c = rect.center()
    p.setPen(Qt.PenStyle.NoPen)
    if kind == "live":
        ph = (t % 1.6) / 1.6
        p.setBrush(QColor(fg.red(), fg.green(), fg.blue(), int(150 * (1 - ph))))
        r = 5 + 6 * ph
        p.drawEllipse(c, r, r)
        p.setBrush(fg)
        p.drawEllipse(c, 5, 5)
    elif kind == "off":
        p.setPen(QPen(T.qc(T.NEUTRAL_FILL), 2))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawEllipse(c, 5, 5)
    elif kind == "rec":
        a = 0.35 + 0.65 * (0.5 + 0.5 * math.cos(t / 1.1 * 2 * math.pi))
        p.setBrush(QColor(fg.red(), fg.green(), fg.blue(), int(255 * a)))
        p.drawEllipse(c, 6, 6)
    elif kind == "stop":
        p.setBrush(fg)
        p.drawRoundedRect(QRectF(c.x() - 6, c.y() - 6, 12, 12), 3, 3)
    elif kind == "pause":
        p.setBrush(fg)
        p.drawRoundedRect(QRectF(c.x() - 5.5, c.y() - 6.5, 4, 13), 1, 1)
        p.drawRoundedRect(QRectF(c.x() + 1.5, c.y() - 6.5, 4, 13), 1, 1)
    elif kind == "spinner":
        p.setPen(QPen(fg, 2.4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.setBrush(Qt.BrushStyle.NoBrush)
        start = -int((t % 1.0) * 360 * 16)
        p.drawArc(QRectF(c.x() - 8, c.y() - 8, 16, 16), start, 270 * 16)
    else:
        s = 20
        glyphs.draw(p, kind, QRectF(c.x() - s / 2, c.y() - s / 2, s, s), fg, 2.1)


# ------------------------------------------------------------------
# NotificationWidget — top-level transparent window
# ------------------------------------------------------------------

class NotificationWidget(QWidget):
    def __init__(self, event: str, font_size: int, opacity_pct: int,
                 label: str = "", sub: str = "", duration_ms: int = 3000):
        # No parent → top-level window → setWindowOpacity works
        super().__init__(None)

        title, tone, icon = _EVENT_MAP.get(event, (event, "grey", "check"))
        self._title = label or title
        self._sub = sub
        self._well, self._fg = _TONES[tone]
        self._icon = icon
        self._opacity_pct = opacity_pct / 100.0
        self._duration = max(1, duration_ms)
        self._born = time.monotonic()

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setFixedSize(NOTIF_WIDTH, NOTIF_HEIGHT if self._sub else NOTIF_HEIGHT_1)
        self.setWindowOpacity(0.0)
        self.entering = True   # True while enter animation is running
        self.exiting = False   # True once the exit animation has started
        self._enter_anim: anim.Tween | None = None
        self._exit_anim: anim.Tween | None = None
        self._move_anim: anim.Tween | None = None

        # Cached fonts — allocated once per widget instead of on every paint
        self._font = T.font(font_size, QFont.Weight.DemiBold)
        self._sub_font = T.font(12, mono=True)
        fm = QFontMetrics(self._sub_font)
        text_w = NOTIF_WIDTH - (PADDING_H + ICON_AREA + ICON_MARGIN) - PADDING_H
        self._sub = fm.elidedText(self._sub, Qt.TextElideMode.ElideMiddle, text_w)

        # Drives the drain bar, the icon pop and the looping icons
        self._frame = anim.precise_timer(self)
        self._frame.timeout.connect(self.update)

    def show(self) -> None:
        super().show()
        _apply_click_through(int(self.winId()))
        self._born = time.monotonic()
        self._frame.start()

    def hideEvent(self, e) -> None:
        self._frame.stop()
        super().hideEvent(e)

    # ---- Painting ----

    def paintEvent(self, _event) -> None:
        t = time.monotonic() - self._born
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = float(self.width()), float(self.height())

        body = QPainterPath()
        body.addRoundedRect(QRectF(0.5, 0.5, w - 1, h - 1), NOTIF_RADIUS, NOTIF_RADIUS)
        bg = T.qc("#121418")
        bg.setAlphaF(min(1.0, 0.96 * self._opacity_pct / 0.9))
        p.fillPath(body, bg)
        p.setPen(QPen(T.white(24), 1))
        p.drawPath(body)

        # icon well, with a little overshoot pop as the toast lands
        k = min(1.0, max(0.0, (t - 0.08) / 0.42))
        pop = 0.55 + 0.45 * k + 0.15 * math.sin(k * math.pi) if k < 1 else 1.0
        well = QRectF(PADDING_H, (h - ICON_AREA) / 2, ICON_AREA, ICON_AREA)
        p.save()
        p.translate(well.center())
        p.scale(pop, pop)
        p.translate(-well.center())
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(self._well)
        p.drawEllipse(well)
        _draw_well_icon(p, self._icon, well, self._fg, t)
        p.restore()

        tx = PADDING_H + ICON_AREA + ICON_MARGIN
        tw = w - tx - PADDING_H
        p.setPen(T.qc(T.TEXT))
        p.setFont(self._font)
        if self._sub:
            p.drawText(QRectF(tx, h / 2 - 21, tw, 22),
                       Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, self._title)
            p.setFont(self._sub_font)
            p.setPen(T.qc(T.TEXT_DIM))
            p.drawText(QRectF(tx, h / 2 + 2, tw, 18),
                       Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, self._sub)
        else:
            p.drawText(QRectF(tx, 0, tw, h),
                       Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, self._title)

        # time left on screen
        left = max(0.0, 1.0 - t * 1000 / self._duration)
        if left > 0:
            p.save()
            p.setClipPath(body)
            p.fillRect(QRectF(0, h - 2, w * left, 2), self._fg)
            p.restore()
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

    def show_notification(self, event: str, long_duration: bool = False,
                          label: str = "", sub: str = "") -> None:
        if len(self._stack) >= MAX_STACK:
            self._dismiss(self._stack[0], animate=False)

        duration = 5000 if long_duration else self._display_ms
        w = NotificationWidget(event, self._font_size, self._opacity,
                               label=label, sub=sub, duration_ms=duration)
        self._stack.append(w)

        target = self._target_pos(len(self._stack) - 1)
        w.move(target)
        w.show()
        self._animate_enter(w, target)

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
        pos = self._position
        right = "left" not in pos
        x = (g.x() + g.width() - NOTIF_WIDTH - self._margin) if right else g.x() + self._margin
        heights = [w.height() for w in self._stack]
        if "bottom" in pos:
            below = sum(hh + NOTIF_GAP for hh in heights[index:])
            y = g.y() + g.height() - self._margin - below + NOTIF_GAP
        else:
            above = sum(hh + NOTIF_GAP for hh in heights[:index])
            y = g.y() + self._margin + above
        return QPoint(x, y)

    def _layout_all(self, animate: bool = True) -> None:
        for i, w in enumerate(self._stack):
            target = self._target_pos(i)
            if animate and not w.entering:
                # Don't touch entering widgets — their enter animation owns x and opacity
                self._animate_move(w, target)
            else:
                w.move(target)

    # ------------------------------------------------------------------
    # Animations
    # ------------------------------------------------------------------

    @staticmethod
    def _stop_anim(w: NotificationWidget, attr: str) -> None:
        tw = getattr(w, attr, None)
        if tw is not None:
            tw.stop()
            setattr(w, attr, None)

    def _animate_enter(self, w: NotificationWidget, target: QPoint) -> None:
        self._stop_anim(w, "_enter_anim")
        right_offset = 28 if "left" not in self._position else -28
        x0, x1 = target.x() + right_offset, target.x()
        w.move(x0, target.y())
        w.entering = True
        dur = max(self._anim_ms, 380)
        op_dur = dur * 0.7
        ease_x = QEasingCurve(QEasingCurve.Type.OutQuart)
        ease_op = QEasingCurve(QEasingCurve.Type.OutCubic)

        # One linear clock, two curves: x slides over the full duration,
        # opacity reaches 1 at 70 % of it.
        def step(k: float) -> None:
            w.move(round(anim.lerp(x0, x1, ease_x.valueForProgress(k))), w.y())
            w.setWindowOpacity(ease_op.valueForProgress(min(1.0, k * dur / op_dur)))

        def done() -> None:
            w.entering = False
            w._enter_anim = None

        w._enter_anim = anim.tween(dur, step, QEasingCurve.Type.Linear, done)

    def _animate_exit(self, w: NotificationWidget, on_done: Callable) -> None:
        # Stop enter animation so opacity/x are not contested
        self._stop_anim(w, "_enter_anim")
        self._stop_anim(w, "_exit_anim")
        w.entering = False
        w.exiting = True
        dur = max(int(self._anim_ms * 0.8), 180)
        right_offset = 20 if "left" not in self._position else -20
        x0 = w.x()
        x1 = x0 + right_offset
        op0 = w.windowOpacity()

        def step(p: float) -> None:
            w.move(round(anim.lerp(x0, x1, p)), w.y())
            w.setWindowOpacity(anim.lerp(op0, 0.0, p))

        def done() -> None:
            w._exit_anim = None
            on_done()           # idempotent: _dismiss may have cleaned up already

        w._exit_anim = anim.tween(dur, step, QEasingCurve.Type.InCubic, done)

    def _animate_move(self, w: NotificationWidget, target: QPoint) -> None:
        self._stop_anim(w, "_move_anim")
        start = w.pos()

        def step(p: float) -> None:
            pt = anim.lerp_point(start, target, p)
            # an exit slide owns x; the stack shift only moves y then
            w.move(w.x() if w.exiting else pt.x(), pt.y())

        def done() -> None:
            w._move_anim = None

        w._move_anim = anim.tween(260, step, QEasingCurve.Type.OutCubic, done)

    # ------------------------------------------------------------------
    # Dismiss
    # ------------------------------------------------------------------

    def _dismiss(self, w: NotificationWidget, animate: bool = True) -> None:
        if w not in self._stack:
            return
        if animate and w.exiting:
            return              # already sliding out; its on_done cleans up

        def _cleanup():
            # May run twice (exit on_done after an immediate eviction): once only.
            if getattr(w, "_cleaned", False):
                return
            w._cleaned = True
            if w in self._stack:
                self._stack.remove(w)
            if not sip.isdeleted(w):
                for attr in ("_enter_anim", "_exit_anim", "_move_anim"):
                    self._stop_anim(w, attr)
                w.hide()
                w.deleteLater()
            self._layout_all(animate=True)

        if animate:
            self._animate_exit(w, _cleanup)
        else:
            _cleanup()
