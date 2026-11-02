"""
IndicatorWidget — the status capsule in a screen corner.

One pill instead of a stack of dots and a separate export pill.  Segments
slide in and out as state changes:

    [● Replay]  [● 00:12:48]  [◔ 64%]
     lime        coral          export progress

The whole window is click-through; it never takes input.
"""
from __future__ import annotations

import ctypes
import math
import time

from PyQt6 import sip
from PyQt6.QtCore import Qt, QPoint, QEasingCurve, QRectF
from PyQt6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPainterPath, QPen
from PyQt6.QtWidgets import QApplication, QWidget

from ui import anim, tokens as T

_H        = 36          # capsule height
_PAD      = 4
_SEG_H    = _H - 2 * _PAD
_SEG_GAP  = 2
_FADE_MS  = 180
_SEG_TAU  = 0.06        # s; segment width approaches its target exponentially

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
        self._dot         = max(6, min(12, dot_size * 8 // 14))
        self._opacity_pct = opacity_pct / 100.0

        self._replay_active    = False
        self._recording_active = False
        self._recording_paused = False
        self._rec_start: float | None = None
        self._rec_accum = 0.0
        self._export_pct: int | None = None
        self._t0 = time.monotonic()

        # segment -> shown fraction 0..1, eased toward its target every frame
        self._shown  = {"replay": 0.0, "rec": 0.0, "export": 0.0}
        self._target = dict(self._shown)

        self._font_label = T.font(12, QFont.Weight.Medium)
        self._font_mono  = T.font(12, QFont.Weight.Medium, mono=True)

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setWindowOpacity(0.0)

        self._anim: anim.Tween | None = None
        self._visible_target = False

        # Every frame at the display's refresh rate, both for segment
        # transitions and for the idle loops (ping, blink, clock).
        self._frame = anim.precise_timer(self)
        self._frame.timeout.connect(self._on_frame)
        self._last_frame_t = time.perf_counter()
        self._refresh()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def set_state(self, replay_active, recording_active, recording_paused,
                  rec_start: float | None = None, rec_accum: float = 0.0) -> None:
        self._replay_active    = replay_active
        self._recording_active = recording_active
        self._recording_paused = recording_paused
        self._rec_start        = rec_start
        self._rec_accum        = rec_accum
        self._refresh()

    def set_export(self, pct: int | None) -> None:
        self._export_pct = pct
        self._refresh()

    def update_settings(self, monitor, position, margin, dot_size, opacity_pct) -> None:
        self._monitor     = monitor
        self._position    = position
        self._margin      = margin
        self._dot         = max(6, min(12, dot_size * 8 // 14))
        self._opacity_pct = opacity_pct / 100.0
        if self._visible_target:
            self.setWindowOpacity(self._opacity_pct)
        self._layout()

    def show(self) -> None:
        super().show()
        _apply_click_through(int(self.winId()))

    # ------------------------------------------------------------------
    # Geometry
    # ------------------------------------------------------------------

    def _rec_text(self) -> str:
        total = self._rec_accum
        if self._rec_start is not None and not self._recording_paused:
            total += time.time() - self._rec_start
        return T.fmt_hms(total)

    def _export_text(self) -> str:
        pct = self._export_pct
        return f"{pct}%" if pct is not None and pct >= 0 else "…"

    def _seg_width(self, name: str) -> float:
        fm_l, fm_m = QFontMetrics(self._font_label), QFontMetrics(self._font_mono)
        if name == "replay":
            return 9 + self._dot + 7 + fm_l.horizontalAdvance("Replay") + 10
        if name == "rec":
            text = ("Paused " if self._recording_paused else "") + "00:00:00"
            return 9 + self._dot + 7 + fm_m.horizontalAdvance(text) + 10
        return 6 + 20 + 7 + fm_m.horizontalAdvance("100%") + 10

    def _full_width(self) -> float:
        segs = [self._seg_width(n) * f for n, f in self._shown.items() if f > 0.001]
        if not segs:
            return 0.0
        return 2 * _PAD + sum(segs) + _SEG_GAP * (len(segs) - 1)

    def _layout(self) -> None:
        w = max(int(math.ceil(self._full_width())), 2 * _PAD + 1)
        self.setFixedSize(w, _H)
        g = _screen_geometry(self._monitor)
        m = self._margin
        x = g.x() + g.width() - w - m if "left" not in self._position else g.x() + m
        y = g.y() + m if "bottom" not in self._position else g.y() + g.height() - _H - m
        self.move(QPoint(int(x), int(y)))
        self.update()

    # ------------------------------------------------------------------
    # State → animation
    # ------------------------------------------------------------------

    def _refresh(self) -> None:
        self._target = {
            "replay": 1.0 if self._replay_active else 0.0,
            "rec":    1.0 if self._recording_active else 0.0,
            "export": 1.0 if self._export_pct is not None else 0.0,
        }
        should_show = any(v > 0 for v in self._target.values())
        if should_show and not self._visible_target:
            # Appearing from nothing: start at full size, just fade in
            self._shown = {k: v for k, v in self._target.items()}
            self._visible_target = True
            self._layout()
            self._fade(True)
        elif not should_show and self._visible_target:
            self._visible_target = False
            self._fade(False)
        self._kick()

    def _animating(self) -> bool:
        return any(abs(self._shown[k] - self._target[k]) > 0.001 for k in self._shown)

    def _looping(self) -> bool:
        return self._visible_target and (
            self._replay_active or self._recording_active or self._export_pct is not None)

    def _kick(self) -> None:
        if self._animating() or self._looping():
            if not self._frame.isActive():
                self._last_frame_t = time.perf_counter()
                self._frame.setInterval(anim.frame_ms())
                self._frame.start()
        else:
            self._frame.stop()
        self.update()

    def _on_frame(self) -> None:
        now = time.perf_counter()
        dt = min(0.1, max(0.0, now - self._last_frame_t))   # a stall must not jump
        self._last_frame_t = now
        if self._animating():
            a = 1.0 - math.exp(-dt / _SEG_TAU)
            for k in self._shown:
                d = self._target[k] - self._shown[k]
                self._shown[k] = self._target[k] if abs(d) < 0.01 else self._shown[k] + d * a
            if self._visible_target:
                self._layout()
            if not self._animating():
                self._kick()
        self.update()

    def _fade(self, fade_in: bool) -> None:
        if self._anim is not None:
            self._anim.stop()
            self._anim = None
        current = self.windowOpacity()
        target  = self._opacity_pct if fade_in else 0.0
        if fade_in and not self.isVisible():
            self.show()

        def step(p: float) -> None:
            self.setWindowOpacity(anim.lerp(current, target, p))

        def done() -> None:
            if sip.isdeleted(self):
                return
            self._anim = None
            if not fade_in and not self._visible_target:
                self.hide()

        self._anim = anim.tween(
            _FADE_MS, step,
            QEasingCurve.Type.OutCubic if fade_in else QEasingCurve.Type.InCubic,
            done)

    # ------------------------------------------------------------------
    # Paint
    # ------------------------------------------------------------------

    def paintEvent(self, _event) -> None:
        if self.width() <= 2 * _PAD + 1:
            return
        t = time.monotonic() - self._t0
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        body = QRectF(0.5, 0.5, self.width() - 1, _H - 1)
        p.setBrush(QColor(10, 12, 15, 175))
        p.setPen(QPen(T.white(22), 1))
        p.drawRoundedRect(body, _H / 2, _H / 2)

        x = float(_PAD)
        for name in ("replay", "rec", "export"):
            f = self._shown[name]
            if f <= 0.001:
                continue
            sw = self._seg_width(name) * f
            seg = QRectF(x, _PAD, sw, _SEG_H)
            p.save()
            p.setClipRect(seg)
            p.setOpacity(min(1.0, f * 1.4))
            getattr(self, f"_paint_{name}")(p, QRectF(x, _PAD, self._seg_width(name), _SEG_H), t)
            p.restore()
            x += sw + _SEG_GAP
        p.end()

    def _dot_at(self, p: QPainter, cx: float, cy: float, color: QColor, alpha: float = 1.0) -> None:
        c = QColor(color)
        c.setAlphaF(alpha)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(c)
        r = self._dot / 2
        p.drawEllipse(QRectF(cx - r, cy - r, 2 * r, 2 * r))

    def _paint_replay(self, p: QPainter, r: QRectF, t: float) -> None:
        cx, cy = r.left() + 9 + self._dot / 2, r.center().y()
        ph = (t % 1.6) / 1.6
        lime = T.qc(T.LIME)
        ring = QColor(lime)
        ring.setAlphaF(0.55 * (1 - ph))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(ring)
        rr = self._dot / 2 + 4 * ph
        p.drawEllipse(QRectF(cx - rr, cy - rr, 2 * rr, 2 * rr))
        self._dot_at(p, cx, cy, lime)
        p.setFont(self._font_label)
        p.setPen(T.qc(T.TEXT))
        p.drawText(QRectF(cx + self._dot / 2 + 7, r.top(), r.width(), r.height()),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, "Replay")

    def _paint_rec(self, p: QPainter, r: QRectF, t: float) -> None:
        paused = self._recording_paused
        col = T.qc(T.AMBER if paused else T.CORAL)
        bg = QColor(col)
        bg.setAlpha(36)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(bg)
        p.drawRoundedRect(r, _SEG_H / 2, _SEG_H / 2)
        cx, cy = r.left() + 9 + self._dot / 2, r.center().y()
        blink = 1.0 if paused else 0.3 + 0.7 * (0.5 + 0.5 * math.cos(t / 1.1 * 2 * math.pi))
        self._dot_at(p, cx, cy, col, blink)
        p.setFont(self._font_mono)
        p.setPen(T.qc(T.AMBER if paused else T.CORAL_TEXT))
        text = ("Paused " if paused else "") + self._rec_text()
        p.drawText(QRectF(cx + self._dot / 2 + 7, r.top(), r.width(), r.height()),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, text)

    def _paint_export(self, p: QPainter, r: QRectF, t: float) -> None:
        ring = QRectF(r.left() + 6 + 2, r.center().y() - 8, 16, 16)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(T.white(36), 2.6))
        p.drawEllipse(ring)
        p.setPen(QPen(T.qc(T.LIME), 2.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        pct = self._export_pct if self._export_pct is not None else -1
        if pct >= 0:
            p.drawArc(ring, 90 * 16, -int(pct / 100 * 360 * 16))
        else:
            p.drawArc(ring, -int((t % 1.0) * 360 * 16), 100 * 16)
        p.setFont(self._font_mono)
        p.setPen(T.qc(T.TEXT_2))
        p.drawText(QRectF(ring.right() + 7, r.top(), r.width(), r.height()),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                   self._export_text())
