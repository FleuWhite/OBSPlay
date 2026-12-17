"""
QuickMenuWidget — full-height side panel, the overlay's front door.

Slides in from the right edge over a dimmed screen.  Top to bottom: the
Instant Replay card (what Save will keep, Save, hold-to-disable), the record
card, quick actions, the three most recent clips and the library meter.
"""
from __future__ import annotations

import math
import os
import shutil
import time

from PyQt6 import sip
from PyQt6.QtCore import (
    Qt, QEasingCurve, QTimer, QPoint, QPointF, QRect, QSize,
    QEvent, QRectF, QElapsedTimer, pyqtSignal,
)
from PyQt6.QtGui import (
    QAction, QPainter, QColor, QBrush, QPen, QPainterPath, QFont, QFontMetrics, QPixmap,
)
from PyQt6.QtWidgets import (
    QApplication, QFrame, QGridLayout, QHBoxLayout,
    QLabel, QMenu, QScrollArea, QSizePolicy, QVBoxLayout, QWidget,
)

from modules.gallery import scanner as _scanner
from core import winapi as _winapi
from modules.gallery import thumbnailer as _thumbnailer
from modules.gallery.dnd import drag_threshold, start_video_drag
from modules.gallery.panel import (
    _draw_compress_arc, _draw_image_glyph, _draw_preview_selection,
    show_tile_context_menu,
)
from ui import anim, glyphs, tokens as T, zoom
from ui.backdrop import Backdrop as _Backdrop, IN_MS as _IN_MS, OUT_MS as _OUT_MS

_W        = QFont.Weight
_WIDTH    = 440
_PAD      = 24
_HOLD_MS  = 1200         # how long "Hold to disable" must be held

# Motion, after the mockup.  Its cubic-bezier(.16,1,.3,1) is exactly
# easeOutExpo; CSS `ease` on the short control transitions reads as OutCubic.
_EXPO       = QEasingCurve.Type.OutExpo
_HOVER_MS   = 200        # background / border colour transition
_PRESS_MS   = 140        # lift and press-scale transition
_BLEED      = 1          # px above and below a button's body: room for the lift
_PRESS_SCALE = 0.97
_RISE_MS, _RISE_DY, _RISE_DELAY, _RISE_STAGGER = 700, 16, 100, 70

# ---------------------------------------------------------------------------
# Win32
# ---------------------------------------------------------------------------

def _apply_flags(hwnd: int) -> None:
    _winapi.apply_window_exstyle(hwnd, _winapi.WS_EX_LAYERED | _winapi.WS_EX_TOOLWINDOW)


# ---------------------------------------------------------------------------
# Small building blocks
# ---------------------------------------------------------------------------

def _label(text: str, px: float, color: str, weight: int = 400,
           mono: bool = False, extra: str = "") -> QLabel:
    lbl = QLabel(text)
    lbl.setStyleSheet(
        f"color: {color}; background: transparent; {T.css_font(px, weight, mono)} {extra}")
    return lbl


def _pretty_keys(hotkey: str) -> list[str]:
    names = {"ctrl": "Ctrl", "control": "Ctrl", "alt": "Alt", "shift": "Shift",
             "win": "Win", "super": "Win", "space": "Space", "esc": "Esc"}
    out = []
    for part in (hotkey or "").split("+"):
        part = part.strip()
        if not part:
            continue
        out.append(names.get(part.lower(), part.upper() if len(part) <= 3 else part.title()))
    return out


def _mix(a: QColor, b: QColor, t: float) -> QColor:
    """Colour ``t`` of the way from ``a`` to ``b`` (alpha included)."""
    t = max(0.0, min(1.0, t))
    return QColor(round(a.red() + (b.red() - a.red()) * t),
                  round(a.green() + (b.green() - a.green()) * t),
                  round(a.blue() + (b.blue() - a.blue()) * t),
                  round(a.alpha() + (b.alpha() - a.alpha()) * t))


def _apply_motion(p: QPainter, body: QRectF, hover: float, press: float,
                  lift: float = 1.0) -> None:
    """The mockup's ``.btn``: hover lifts ``lift`` px, press settles back
    down and scales to .97 around the centre."""
    dy = -lift * hover * (1.0 - press)
    s = 1.0 - (1.0 - _PRESS_SCALE) * press
    if dy == 0.0 and s == 1.0:
        return
    c = body.center()
    p.translate(c.x(), c.y() + dy)
    p.scale(s, s)
    p.translate(-c.x(), -c.y())


class _Keys:
    """A hotkey drawn as keycaps — measured and painted by whoever hosts it,
    so a button can move and scale its keycaps together with its body.
    ``on_lime`` is the variant that sits inside a primary button."""

    H = 22

    def __init__(self, hotkey: str = "", on_lime: bool = False) -> None:
        self.on_lime = on_lime
        self.font = T.font(11, _W.Medium, mono=True)
        self.keys: list[str] = []
        self.width = 0
        self.set(hotkey)

    def set(self, hotkey: str) -> None:
        self.keys = _pretty_keys(hotkey)
        self.width = self._measure() if self.keys else 0

    def _measure(self) -> int:
        fm = QFontMetrics(self.font)
        if self.on_lime:
            return fm.horizontalAdvance(" ".join(self.keys)) + 12
        return sum(fm.horizontalAdvance(k) + 12 for k in self.keys) + 4 * max(0, len(self.keys) - 1)

    def paint(self, p: QPainter, x0: float, y0: float) -> None:
        if not self.keys:
            return
        p.save()
        p.setFont(self.font)
        fm = p.fontMetrics()
        if self.on_lime:
            r = QRectF(x0, y0 + 1, self.width, self.H - 2)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(11, 13, 16, 32))
            p.drawRoundedRect(r, 5, 5)
            p.setPen(T.qc(T.ON_LIME))
            p.drawText(r, Qt.AlignmentFlag.AlignCenter, " ".join(self.keys))
        else:
            x = x0
            for k in self.keys:
                w = fm.horizontalAdvance(k) + 12
                r = QRectF(x + 0.5, y0 + 0.5, w - 1, self.H - 1)
                p.setPen(QPen(T.white(32), 1))
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawRoundedRect(r, 5, 5)
                p.setPen(T.qc(T.TEXT_DIM))
                p.drawText(r, Qt.AlignmentFlag.AlignCenter, k)
                x += w + 4
        p.restore()


class _KeyCaps(QWidget):
    """Standalone keycaps (the menu hotkey in the header)."""

    def __init__(self, hotkey: str = "", on_lime: bool = False) -> None:
        super().__init__()
        self._k = _Keys("", on_lime)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.set_keys(hotkey)

    def set_keys(self, hotkey: str) -> None:
        self._k.set(hotkey)
        self.setVisible(bool(self._k.keys))
        self.setFixedSize(max(1, self._k.width), _Keys.H)
        self.update()

    def paintEvent(self, _) -> None:
        if not self._k.keys:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        self._k.paint(p, 0, 0)
        p.end()


class _Pressable(QWidget):
    """Painted control that fires on release inside its rect — a misaimed
    click is recoverable by sliding off before letting go.

    Hover and press are eased values (``_hv``, ``_pv``) so colours fade and
    the body lifts / presses in instead of snapping.  The widget is
    ``_BLEED`` px taller than its body on each side so the 1 px hover lift
    is not clipped; ``_body()`` is where the visible control sits.
    """

    clicked = pyqtSignal()

    def __init__(self) -> None:
        super().__init__()
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self._hover = False
        self._down = False
        self._hv = anim.Hover(self, _HOVER_MS)
        self._pv = anim.Hover(self, _PRESS_MS)

    def set_body_height(self, h: int) -> None:
        self.setFixedHeight(h + 2 * _BLEED)

    def _body(self) -> QRectF:
        return QRectF(0, _BLEED, self.width(), self.height() - 2 * _BLEED)

    def _motion(self, p: QPainter) -> None:
        _apply_motion(p, self._body(), self._hv.v, self._pv.v)

    def enterEvent(self, _) -> None:
        self._hover = True
        self._hv.to(1.0)

    def leaveEvent(self, _) -> None:
        self._hover = False
        self._hv.to(0.0)

    def hideEvent(self, _) -> None:
        # No hover tween may survive the menu closing under the cursor.
        self._hover = self._down = False
        self._hv.set(0.0)
        self._pv.set(0.0)

    def mousePressEvent(self, e) -> None:
        if e.button() == Qt.MouseButton.LeftButton:
            self._down = True
            self._pv.to(1.0)

    def mouseReleaseEvent(self, e) -> None:
        if e.button() != Qt.MouseButton.LeftButton:
            return
        was, self._down = self._down, False
        self._pv.to(0.0)
        if was and self.rect().contains(e.position().toPoint()):
            self.clicked.emit()


class _IconButton(_Pressable):
    def __init__(self, glyph: str, size: int = 44, label: str = "") -> None:
        super().__init__()
        self._glyph = glyph
        self.setFixedSize(size, size + 2 * _BLEED)
        self.setAccessibleName(label)
        self.setToolTip(label)

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        self._motion(p)
        body = self._body()
        hv, pv = self._hv.v, self._pv.v
        if hv > 0.0:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(T.white(round(hv * (22 + 12 * pv))))
            p.drawRoundedRect(body, 12, 12)
        s = 18
        glyphs.draw(p, self._glyph,
                    QRectF(body.x() + (body.width() - s) / 2,
                           body.y() + (body.height() - s) / 2, s, s),
                    _mix(T.qc(T.TEXT_DIM), T.qc(T.TEXT), hv), 2.0)
        p.end()


class _PrimaryButton(_Pressable):
    """Fixed label and status slots; the busy arc morphs into the done tick."""

    _MORPH_MS = 450
    _ICON_SIZE = 18
    _CONTENT_GAP = 10

    def __init__(self, text: str, hotkey: str = "", height: int = 52) -> None:
        super().__init__()
        self._text = text
        self._state = "idle"          # idle | busy | done
        self._busy_text = self._done_text = text
        self.set_body_height(height)
        self.setMinimumWidth(120)
        self.setAccessibleName(text)
        self._font = T.font(15, _W.DemiBold)
        self._keys = _Keys(hotkey, on_lime=True)
        self._sweep = anim.precise_timer(self)
        self._sweep.timeout.connect(self.update)
        self._t0 = time.monotonic()
        self._morph_t = 1.0
        self._morph_tw = None
        self._morph_angle = -90.0

    def set_hotkey(self, hotkey: str) -> None:
        self._keys.set(hotkey)
        self.update()

    def set_texts(self, busy: str, done: str) -> None:
        self._busy_text, self._done_text = busy, done

    def set_state(self, state: str) -> None:
        prev, self._state = self._state, state
        if prev == state:
            return
        if state == "done":
            self._morph_angle = self._spinner_angle() if prev == "busy" else -90.0
        if state == "busy":
            self._t0 = time.monotonic()
            if self.isVisible():
                self._sweep.start()
        else:
            self._sweep.stop()
        if self._morph_tw is not None:
            self._morph_tw.stop()
            self._morph_tw = None
        self._morph_t = 1.0
        if state == "done" and self.isVisible():
            self._morph_t = 0.0

            def step(t: float) -> None:
                self._morph_t = t
                self.update()
            self._morph_tw = anim.tween(
                self._MORPH_MS, step, QEasingCurve.Type.InOutCubic)
        self.setAccessibleName({"idle": self._text, "busy": self._busy_text,
                                "done": self._done_text}[state])
        self.update()

    def state(self) -> str:
        return self._state

    # The spinner is per-frame work only while the button is on screen.
    def showEvent(self, _) -> None:
        if self._state == "busy":
            self._sweep.start()

    def hideEvent(self, e) -> None:
        super().hideEvent(e)
        self._sweep.stop()
        if self._morph_tw is not None:
            self._morph_tw.stop()
            self._morph_tw = None
        self._morph_t = 1.0

    def _keys_shown(self) -> bool:
        return self._state == "idle" and bool(self._keys.keys)

    def _spinner_angle(self) -> float:
        return -90.0 + ((time.monotonic() - self._t0) / 0.9 % 1.0) * 360.0

    def _status_path(self) -> QPainterPath:
        """Resample both shapes along their strokes for a continuous morph."""
        morph = self._morph_t if self._state == "done" else 0.0
        angle = self._morph_angle if self._state == "done" else self._spinner_angle()
        start, joint, end = QPointF(3, 9), QPointF(7, 13), QPointF(15, 5)
        first = math.hypot(joint.x() - start.x(), joint.y() - start.y())
        second = math.hypot(end.x() - joint.x(), end.y() - joint.y())
        path = QPainterPath()
        for i in range(49):
            u = i / 48.0
            theta = math.radians(angle + 280.0 * u)
            arc = QPointF(9 + 7 * math.cos(theta), 9 + 7 * math.sin(theta))
            distance = u * (first + second)
            tick = (start + (joint - start) * (distance / first)
                    if distance <= first else
                    joint + (end - joint) * ((distance - first) / second))
            point = arc * (1.0 - morph) + tick * morph
            if i == 0:
                path.moveTo(point)
            else:
                path.lineTo(point)
        return path

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        self._motion(p)
        r = self._body()
        path = QPainterPath()
        path.addRoundedRect(r, T.RADIUS_CTRL, T.RADIUS_CTRL)
        hv = self._hv.v if self._state == "idle" else 0.0
        bg = _mix(T.qc(T.LIME), T.qc(T.LIME_HOVER), hv)
        if self._pv.v > 0.0:
            bg = _mix(bg, bg.darker(108), self._pv.v)
        p.fillPath(path, bg)

        p.setFont(self._font)
        p.setPen(T.qc(T.ON_LIME))
        fm = QFontMetrics(self._font)
        # Reserve the longest label and the shortcut/icon slot in every state.
        # A label change never recentres text or pushes its neighbour.
        tw = max(fm.horizontalAdvance(text)
                 for text in (self._text, self._busy_text, self._done_text))
        sw = max(self._ICON_SIZE, self._keys.width)
        x0 = r.left() + (r.width() - tw - self._CONTENT_GAP - sw) / 2
        status_x = x0 + tw + self._CONTENT_GAP
        text = {"idle": self._text, "busy": self._busy_text,
                "done": self._done_text}[self._state]
        p.drawText(QRectF(x0, r.top(), tw + 2, r.height()),
                   Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, text)
        if self._keys_shown():
            self._keys.paint(p, status_x + (sw - self._keys.width) / 2,
                             r.top() + (r.height() - _Keys.H) / 2)
        elif self._state != "idle":
            p.save()
            p.translate(status_x + (sw - self._ICON_SIZE) / 2,
                        r.top() + (r.height() - self._ICON_SIZE) / 2)
            p.setPen(QPen(T.qc(T.ON_LIME), 2.0, Qt.PenStyle.SolidLine,
                          Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawPath(self._status_path())
            p.restore()
        p.end()


class _GhostButton(_Pressable):
    """Outlined button.  Text and keycaps are painted, not child widgets, so
    they lift and press-scale together with the body."""

    _ML, _MR, _GAP = 16, 14, 8

    def __init__(self, text: str, hotkey: str = "", height: int = 44,
                 radius: float = 12, px: float = 13) -> None:
        super().__init__()
        self._text = text
        self._radius = radius
        self._font = T.font(px, _W.Medium)
        self._keys = _Keys(hotkey)
        self.set_body_height(height)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.setAccessibleName(text)

    def set_text(self, text: str) -> None:
        if text == self._text:
            return
        self._text = text
        self.setAccessibleName(text)
        self.updateGeometry()
        self.update()

    def set_hotkey(self, hotkey: str) -> None:
        self._keys.set(hotkey)
        self.updateGeometry()
        self.update()

    def sizeHint(self) -> QSize:
        w = self._ML + QFontMetrics(self._font).horizontalAdvance(self._text) + self._MR
        if self._keys.keys:
            w += self._GAP + self._keys.width
        return QSize(w, self.height())

    def minimumSizeHint(self) -> QSize:
        return self.sizeHint()

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        self._motion(p)
        body = self._body()
        hv, pv = self._hv.v, self._pv.v
        r = body.adjusted(0.5, 0.5, -0.5, -0.5)
        p.setBrush(T.white(round(13 + 13 * hv + 10 * pv)))
        p.setPen(QPen(T.white(round(30 + 16 * hv)), 1))
        p.drawRoundedRect(r, self._radius, self._radius)
        p.setFont(self._font)
        p.setPen(T.qc(T.TEXT))
        tw = QFontMetrics(self._font).horizontalAdvance(self._text)
        p.drawText(QRectF(self._ML, body.top(), tw + 2, body.height()),
                   Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, self._text)
        if self._keys.keys:
            self._keys.paint(p, self._ML + tw + self._GAP,
                             int(body.top() + (body.height() - _Keys.H) // 2))
        p.end()


class _HoldButton(QWidget):
    """Destructive action that needs a sustained press.

    The fill grows while the button is held; letting go, sliding off or the
    menu closing before it is full cancels and the fill drains back.  A
    single click — or a double one — can no longer throw the buffer away,
    which is the whole point: losing the buffer is silent and unrecoverable.
    """

    held = pyqtSignal()

    def __init__(self, text: str, holding_text: str) -> None:
        super().__init__()
        self._text = text
        self._holding_text = holding_text
        self._progress = 0.0
        self._holding = False
        self._hover = False
        self._clock = QElapsedTimer()
        self._tick = anim.precise_timer(self)
        self._tick.timeout.connect(self._step)
        self._hv = anim.Hover(self, _HOVER_MS)
        self._pv = anim.Hover(self, _PRESS_MS)
        self._font = T.font(13, _W.Medium)
        self.setFixedHeight(52 + 2 * _BLEED)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName(text)
        self.setToolTip(f"Hold for {_HOLD_MS / 1000:g} s")

    def cancel(self) -> None:
        self._pv.to(0.0)
        if self._holding:
            self._holding = False
            self._tick.start()      # drain
            self.update()

    def enterEvent(self, _) -> None:
        self._hover = True
        self._hv.to(1.0)

    def leaveEvent(self, _) -> None:
        self._hover = False
        self._hv.to(0.0)
        self.cancel()

    def hideEvent(self, _) -> None:
        self._hover = False
        self._hv.set(0.0)
        self._pv.set(0.0)

    def mousePressEvent(self, e) -> None:
        if e.button() != Qt.MouseButton.LeftButton:
            return
        self._holding = True
        self._clock.start()
        self._base = self._progress
        self._tick.start()
        self._pv.to(1.0)
        self.update()

    def mouseReleaseEvent(self, e) -> None:
        if e.button() == Qt.MouseButton.LeftButton:
            self.cancel()

    def _step(self) -> None:
        if self._holding:
            self._progress = min(1.0, self._base + self._clock.elapsed() / _HOLD_MS)
            if self._progress >= 1.0:
                self._holding = False
                self._tick.stop()
                self._progress = 0.0
                self.update()
                self.held.emit()
                return
        else:
            # drain in ~0.2 s whatever the frame rate
            self._progress = max(0.0, self._progress - anim.frame_ms() / 200.0)
            if self._progress <= 0.0:
                self._tick.stop()
        self.update()

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        body = QRectF(0, _BLEED, self.width(), self.height() - 2 * _BLEED)
        _apply_motion(p, body, self._hv.v, self._pv.v)
        hv = self._hv.v
        r = body.adjusted(0.5, 0.5, -0.5, -0.5)
        path = QPainterPath()
        path.addRoundedRect(r, T.RADIUS_CTRL, T.RADIUS_CTRL)
        p.fillPath(path, T.white(round(13 + 13 * hv)))
        if self._progress > 0:
            p.save()
            p.setClipPath(path)
            p.fillRect(QRectF(body.left(), body.top(), r.width() * self._progress, r.height()),
                       T.qc(T.CORAL, 84))
            p.restore()
        p.setPen(QPen(T.white(round(30 + 16 * hv)), 1))
        p.drawPath(path)
        p.setFont(self._font)
        p.setPen(T.qc(T.TEXT))
        p.drawText(r, Qt.AlignmentFlag.AlignCenter,
                   self._holding_text if self._holding else self._text)
        p.end()


class _StateChip(QWidget):
    """LIVE (pulsing) / OFF pill next to the card title."""

    def __init__(self, clock) -> None:
        super().__init__()
        self._live = False
        self._clock = clock
        self.setFixedSize(58, 22)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    def set_live(self, live: bool) -> None:
        self._live = live
        self.setFixedWidth(58 if live else 42)
        self.update()

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(self.rect())
        p.setPen(Qt.PenStyle.NoPen)
        p.setFont(T.font(11, _W.DemiBold))
        if self._live:
            p.setBrush(T.qc(T.LIME, 31))
            p.drawRoundedRect(r, 11, 11)
            # ping: an expanding, fading ring around the dot every 1.6 s
            ph = (self._clock() % 1.6) / 1.6
            c = r.left() + 11
            p.setBrush(T.qc(T.LIME, int(150 * (1 - ph))))
            rad = 3.5 + 5 * ph
            p.drawEllipse(QRectF(c - rad, 11 - rad, rad * 2, rad * 2))
            p.setBrush(T.qc(T.LIME))
            p.drawEllipse(QRectF(c - 3.5, 7.5, 7, 7))
            p.setPen(T.qc(T.LIME))
            p.drawText(r.adjusted(20, 0, 0, 0),
                       Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, "LIVE")
        else:
            p.setBrush(T.white(18))
            p.drawRoundedRect(r, 11, 11)
            p.setPen(T.qc(T.TEXT_DIM))
            p.drawText(r, Qt.AlignmentFlag.AlignCenter, "OFF")
        p.end()


class _BufferBar(QWidget):
    """What Save will keep: a strip of the last N minutes ending at "now".

    The fill grows leftwards from "now" as the buffer accumulates and the
    stripes drift left — old footage falls off the far end.  Ticks split the
    configured length into thirds.
    """

    _BAR_H = 44

    def __init__(self, clock) -> None:
        super().__init__()
        self._clock = clock
        self._active = False
        self._kept = 0.0
        self._max = 300.0
        self._frac = 0.0          # fill width actually drawn (0..1)
        self._frac_tw = None
        self.setFixedHeight(self._BAR_H + 22)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    def set_values(self, active: bool, kept_s: float, max_s: float,
                   animate: bool = False) -> None:
        """``animate`` eases the fill to its new width over 1 s, linear —
        the mockup's ``transition: width 1s linear``.  With the 1 s refresh
        tick that turns the per-second steps into continuous growth."""
        self._active, self._kept, self._max = active, kept_s, max(1.0, max_s)
        target = max(0.0, min(1.0, kept_s / self._max)) if active else 0.0
        if self._frac_tw is not None:
            self._frac_tw.stop()
            self._frac_tw = None
        if (animate and active and self.isVisible()
                and abs(target - self._frac) > 1e-4):
            start = self._frac

            def step(p: float) -> None:
                self._frac = anim.lerp(start, target, p)
                self.update()
            self._frac_tw = anim.tween(1000, step, QEasingCurve.Type.Linear)
        else:
            self._frac = target
        self.update()

    def settle(self) -> None:
        """Jump the fill to where it is heading (the menu is going away)."""
        if self._frac_tw is not None:
            self._frac_tw.stop()
            self._frac_tw = None
        self._frac = (max(0.0, min(1.0, self._kept / self._max))
                      if self._active else 0.0)

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        w = float(self.width())
        bar = QRectF(0.5, 0.5, w - 1, self._BAR_H - 1)
        track = QPainterPath()
        track.addRoundedRect(bar, 12, 12)
        p.fillPath(track, T.white(9))
        p.setPen(QPen(T.white(16), 1))
        p.drawPath(track)
        if self._active:
            p.setPen(QPen(T.white(18), 1))
            for k in (1, 2):
                x = round(w * k / 3) + 0.5
                p.drawLine(QRectF(x, 1, 0, self._BAR_H - 2).topLeft(),
                           QRectF(x, 1, 0, self._BAR_H - 2).bottomLeft())
        if self._active:
            frac = self._frac
            fill = QRectF(w - w * frac, 0, w * frac, self._BAR_H)
            p.save()
            p.setClipPath(track)
            p.setClipRect(fill, Qt.ClipOperation.IntersectClip)
            p.fillRect(fill, T.qc(T.LIME, 36))
            # stripes at -45°, drifting left 12 px every 0.7 s
            off = (self._clock() / 0.7 * 12) % 12
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(T.qc(T.LIME, 56))
            h = self._BAR_H
            x = fill.left() - h - off
            while x < fill.right() + 12:
                stripe = QPainterPath()
                stripe.moveTo(x, h)
                stripe.lineTo(x + h, 0)
                stripe.lineTo(x + h + 6, 0)
                stripe.lineTo(x + 6, h)
                stripe.closeSubpath()
                p.drawPath(stripe)
                x += 12
            p.restore()
            # "now" head with a slow glow
            glow = 0.5 + 0.5 * math.sin(self._clock() / 1.4 * 2 * math.pi)
            head = QRectF(w - 9, 7, 3, self._BAR_H - 14)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(T.qc(T.LIME, int(40 + 60 * glow)))
            p.drawRoundedRect(head.adjusted(-3, -2, 3, 2), 4, 4)
            p.setBrush(T.qc(T.LIME))
            p.drawRoundedRect(head, 1.5, 1.5)
        else:
            p.setFont(T.font(12))
            p.setPen(T.qc(T.TEXT_FAINT))
            p.drawText(bar, Qt.AlignmentFlag.AlignCenter, "Nothing is being kept")

        # time axis
        p.setFont(T.font(11, mono=True))
        y = QRectF(0, self._BAR_H + 5, w, 16)
        m = self._max
        marks = (("−" + T.fmt_clock(m), 0.0), ("−" + T.fmt_clock(m * 2 / 3), 1 / 3),
                 ("−" + T.fmt_clock(m / 3), 2 / 3))
        p.setPen(T.qc(T.TEXT_FAINT))
        for text, frac in marks:
            if frac == 0.0:
                p.drawText(y, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop, text)
            else:
                cx = w * frac
                p.drawText(QRectF(cx - 40, y.top(), 80, 16),
                           Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop, text)
        p.setPen(T.qc(T.LIME if self._active else T.TEXT_FAINT))
        p.drawText(y, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignTop, "now")
        p.end()


class _Card(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        p.setBrush(T.qc(T.SURFACE))
        p.setPen(QPen(T.white(18), 1))
        p.drawRoundedRect(r, T.RADIUS_CARD, T.RADIUS_CARD)
        p.end()


class _RecDot(QWidget):
    """Coral ring with a dot that squares up and pings while recording."""

    def __init__(self, clock) -> None:
        super().__init__()
        self._clock = clock
        self._rec = False
        self._paused = False
        # 0 = circle (radius 8), 1 = rounded square (radius 3); eased over
        # .3 s like the mockup's `transition: border-radius .3s ease`
        self._sq = anim.Hover(self, 300)
        self.setFixedSize(44, 44)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    def set_state(self, rec: bool, paused: bool, animate: bool = False) -> None:
        self._rec, self._paused = rec, paused
        target = 1.0 if rec else 0.0
        if animate and self.isVisible():
            self._sq.to(target)
        else:
            self._sq.set(target)
        self.update()

    def hideEvent(self, _) -> None:
        self._sq.set(1.0 if self._rec else 0.0)

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        col = T.qc(T.AMBER if self._paused else T.CORAL)
        c = QRectF(2, 2, 40, 40)
        if self._rec and not self._paused:
            ph = (self._clock() % 1.6) / 1.6
            p.setPen(QPen(T.qc(T.CORAL, int(140 * (1 - ph))), 1.5 + 2 * ph))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawEllipse(c.adjusted(-ph * 3, -ph * 3, ph * 3, ph * 3))
        p.setPen(QPen(col, 2))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawEllipse(c.adjusted(1, 1, -1, -1))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(col)
        if self._paused:
            p.drawRoundedRect(QRectF(16, 15, 4, 14), 1, 1)
            p.drawRoundedRect(QRectF(24, 15, 4, 14), 1, 1)
        else:
            rad = 8 - 5 * self._sq.v
            p.drawRoundedRect(QRectF(14, 14, 16, 16), rad, rad)
        p.end()


class _ActionTile(_Pressable):
    def __init__(self, glyph: str, text: str) -> None:
        super().__init__()
        self._glyph, self._text = glyph, text
        self._font = T.font(12)
        # the icon's own 2 px lift: .25 s on the mockup's expo curve
        self._icon = anim.Hover(self, 250, _EXPO)
        self.set_body_height(76)
        self.setAccessibleName(text)

    def enterEvent(self, e) -> None:
        super().enterEvent(e)
        self._icon.to(1.0)

    def leaveEvent(self, e) -> None:
        super().leaveEvent(e)
        self._icon.to(0.0)

    def hideEvent(self, e) -> None:
        super().hideEvent(e)
        self._icon.set(0.0)

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        self._motion(p)
        body = self._body()
        hv = self._hv.v
        r = body.adjusted(0.5, 0.5, -0.5, -0.5)
        p.setBrush(T.white(round(10 + 10 * hv)))
        p.setPen(QPen(T.white(round(18 + 22 * hv)), 1))
        p.drawRoundedRect(r, T.RADIUS_CTRL, T.RADIUS_CTRL)
        glyphs.draw(p, self._glyph,
                    QRectF(r.center().x() - 10, body.top() + 18 - 2 * self._icon.v, 20, 20),
                    _mix(T.qc(T.TEXT_2), T.qc(T.TEXT), hv), 1.8)
        p.setFont(self._font)
        p.setPen(T.qc(T.TEXT_2))
        p.drawText(QRectF(0, body.top() + 46, r.width(), 18),
                   Qt.AlignmentFlag.AlignHCenter, self._text)
        p.end()


class _Logo(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.setFixedSize(32, 32)

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(T.qc(T.LIME))
        p.drawRoundedRect(QRectF(0, 0, 32, 32), 9, 9)
        glyphs.draw(p, "logo", QRectF(7, 7, 18, 18), T.qc(T.ON_LIME), 2.4)
        p.end()


class _StatusDot(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self._on = False
        self.setFixedSize(6, 6)

    def set_on(self, on: bool) -> None:
        self._on = on
        self.update()

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(T.qc(T.LIME) if self._on else T.qc(T.AMBER))
        p.drawEllipse(QRectF(0, 0, 6, 6))
        p.end()


class _ClickLabel(QLabel):
    clicked = pyqtSignal()

    def __init__(self, text: str) -> None:
        super().__init__(text)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._base = f"background: transparent; {T.css_font(12, 500)}"
        self.setStyleSheet(f"color: {T.LIME}; {self._base}")

    def enterEvent(self, _) -> None:
        self.setStyleSheet(f"color: {T.LIME_HOVER}; {self._base}")

    def leaveEvent(self, _) -> None:
        self.setStyleSheet(f"color: {T.LIME}; {self._base}")

    def mouseReleaseEvent(self, e) -> None:
        if e.button() == Qt.MouseButton.LeftButton and self.rect().contains(e.position().toPoint()):
            self.clicked.emit()


class _LibraryMeter(QWidget):
    """Clips vs. what is left on the disk they live on."""

    def __init__(self) -> None:
        super().__init__()
        self._clips = 0
        self._free = 0
        self._drive = ""
        self.setFixedHeight(42)

    def set_values(self, clips_bytes: int, free_bytes: int, drive: str) -> None:
        self._clips, self._free, self._drive = clips_bytes, free_bytes, drive
        self.update()

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        w = float(self.width())
        p.setFont(T.font(12))
        p.setPen(T.qc(T.TEXT_DIM))
        p.drawText(QRectF(0, 0, w, 18), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                   "Library")
        right = _scanner.fmt_size(self._clips) if self._clips else "—"
        tail = (f"  ·  {_scanner.fmt_size(self._free)} free on {self._drive}"
                if self._free else "")
        p.setFont(T.font(12, mono=True))
        fm = p.fontMetrics()
        tw = fm.horizontalAdvance(tail)
        p.setPen(T.qc(T.TEXT_FAINT))
        p.drawText(QRectF(0, 0, w, 18), Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, tail)
        p.setPen(T.qc(T.TEXT))
        p.drawText(QRectF(0, 0, w - tw, 18),
                   Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, right)

        bar = QRectF(0, 28, w, 6)
        path = QPainterPath()
        path.addRoundedRect(bar, 3, 3)
        p.fillPath(path, T.white(18))
        total = self._clips + self._free
        if total > 0 and self._clips:
            frac = self._clips / total
            p.save()
            p.setClipPath(path)
            col = T.qc(T.AMBER) if self._free and self._free < 0.1 * total else T.qc(T.NEUTRAL_FILL)
            p.fillRect(QRectF(0, 28, w * frac, 6), col)
            p.restore()
        p.end()


# ---------------------------------------------------------------------------
# Gallery strip — the three most recent clips
# ---------------------------------------------------------------------------

_STRIP_THUMB_W = 124
_STRIP_THUMB_H = 70
_STRIP_GAP     = 10
_STRIP_COLS    = 3
_STRIP_MAX_ROWS = 3
_STRIP_N       = _STRIP_COLS * _STRIP_MAX_ROWS   # max visible thumbnails (3x3)
_THUMB_R       = 10

_STRIP_HOVER_MS = 400    # dwell before the preview takes over
_STRIP_SCRUB_MS = 450    # frame-to-frame step
_STRIP_SCRUB_N  = 8
_STRIP_LIFT     = 4      # px the thumb rises on hover (room kept above it)
_STRIP_LIFT_MS  = 300
_SCAN_PERIOD    = 1.2    # s per sweep of the hover light band
_SCAN_W         = 0.24   # band width, fraction of the thumb


def _draw_corner_text(p: QPainter, text: str, at: QRectF, left: bool) -> None:
    """Small pill of text over a thumbnail, anchored to a corner."""
    p.setFont(T.font(10.5, _W.Medium, mono=True))
    fm = p.fontMetrics()
    tw, th = fm.horizontalAdvance(text), fm.height()
    x = at.x() if left else at.right() - (tw + 10)
    y = at.y() - (th + 2)
    p.setBrush(QBrush(QColor(0, 0, 0, 168)))
    p.setPen(Qt.PenStyle.NoPen)
    p.drawRoundedRect(QRectF(x, y, tw + 10, th + 2), 4, 4)
    p.setPen(QPen(T.qc(T.TEXT)))
    p.drawText(QRectF(x, y, tw + 10, th + 2), Qt.AlignmentFlag.AlignCenter, text)


def _draw_image_badge(p: QPainter, at: QRectF) -> None:
    p.setBrush(QBrush(QColor(0, 0, 0, 168)))
    p.setPen(Qt.PenStyle.NoPen)
    p.drawRoundedRect(at.adjusted(-3, -3, 3, 3), 4, 4)
    _draw_image_glyph(p, at, alpha=225, width=1.1)


def _ago(mtime: float) -> str:
    d = max(0, time.time() - (mtime or 0))
    if d < 60:
        return "just now"
    if d < 3600:
        return f"{int(d // 60)} min ago"
    if d < 86400:
        return f"{int(d // 3600)} h ago"
    days = int(d // 86400)
    return "yesterday" if days == 1 else f"{days} days ago"


def _caption(video: dict | None) -> str:
    if not video:
        return ""
    if video.get("pending"):
        return "Exporting…"
    if video.get("kind", "video") == "image":
        what = "Frame"
    else:
        what = video.get("game") or (
            "Replay" if video.get("filename", "").lower().startswith("replay") else "Clip")
    return f"{what} · {_ago(video.get('mtime', 0))}"


class _StripThumb(QWidget):
    # ffmpeg scrub frames arrive on a worker thread — bounce them onto Qt's.
    frames_arrived = pyqtSignal(str, object)

    def __init__(self, on_play, on_changed=None) -> None:
        super().__init__()
        # _STRIP_LIFT px of headroom: the thumb rests at the bottom and rises
        # into it on hover, so the lift is never clipped.
        self.setFixedSize(_STRIP_THUMB_W, _STRIP_THUMB_H + _STRIP_LIFT)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._lift = anim.Hover(self, _STRIP_LIFT_MS, _EXPO)
        # The light band sweeping across the thumb — runs only while hovered.
        self._scan = anim.precise_timer(self)
        self._scan.timeout.connect(self.update)
        self._scan_t0 = 0.0
        self._on_play      = on_play
        self._on_changed   = on_changed
        self._scaled: QPixmap | None = None   # PERF: scaled once, not per paint
        self._scaled_src = None
        self._frames: list = []
        self._frame_i    = 0
        self._frames_for = ""
        self._hover_timer = QTimer(self)
        self._hover_timer.setSingleShot(True)
        self._hover_timer.setInterval(_STRIP_HOVER_MS)
        self._hover_timer.timeout.connect(self._start_preview)
        self._scrub_timer = QTimer(self)
        self._scrub_timer.setInterval(_STRIP_SCRUB_MS)
        self._scrub_timer.timeout.connect(self._advance_preview)
        self.frames_arrived.connect(self._on_frames)
        self._video:  dict | None = None
        self._hovered      = False
        self._selected     = False
        self._compressing  = False
        self._compress_pct = -1
        self._press_pos: QPoint | None = None
        self._drag_started = False

    def set_video(self, video: dict | None) -> None:
        self._video = video
        self._scaled = None            # thumbnail changed — drop the scaled copy
        self._scaled_src = None
        self._stop_preview()
        self.update()

    def set_selected(self, selected: bool) -> None:
        if self._selected != selected:
            self._selected = selected
            self.setAccessibleDescription("Open in preview" if selected else "")
            self.update()

    def set_compress(self, active: bool, pct: int) -> None:
        self._compressing  = active
        self._compress_pct = pct
        self.update()

    def _kind(self) -> str:
        # The synthetic export tile carries no "kind" — default it.
        return (self._video or {}).get("kind", "video")

    def _previewable(self) -> bool:
        return bool(self._video
                    and not self._video.get("pending")
                    and self._kind() == "video"
                    and os.path.exists(self._video.get("path", "") or ""))

    def enterEvent(self, _) -> None:
        self._hovered = True
        if self._previewable():
            self._hover_timer.start()
            _thumbnailer.prefetch_poster(self._video.get("path", ""))
        if self._video:
            self._lift.to(1.0)
            self._scan_t0 = time.monotonic()
            self._scan.start()
        self.update()

    def leaveEvent(self, _) -> None:
        self._unhover()

    def hideEvent(self, _) -> None:
        # The menu can close under the cursor without a leave event.
        self._unhover(snap=True)

    def _unhover(self, snap: bool = False) -> None:
        self._hovered = False
        self._stop_preview()
        self._scan.stop()
        if snap:
            self._lift.set(0.0)
        else:
            self._lift.to(0.0)
        self.update()

    def _thumb_y(self) -> float:
        return _STRIP_LIFT * (1.0 - self._lift.v)

    def _thumb_global_rect(self, _w=None) -> QRect:
        return QRect(self.mapToGlobal(QPoint(0, round(self._thumb_y()))),
                     QSize(_STRIP_THUMB_W, _STRIP_THUMB_H))

    # ── hover scrub ──────────────────────────────────────────────────────────

    def _start_preview(self) -> None:
        if not (self._hovered and self._previewable()):
            return
        path = self._video.get("path", "")
        if self._frames and self._frames_for == path:
            self._scrub_timer.start()
            return
        _thumbnailer.request_scrub_frames(
            path, _STRIP_SCRUB_N,
            lambda p, frames: self.frames_arrived.emit(p, frames))

    def _on_frames(self, path: str, frames) -> None:
        if (not self._hovered or not self._video
                or self._video.get("path", "") != path):
            return                      # unhovered or reassigned while ffmpeg ran
        self._frames     = [px for px in map(_thumbnailer.to_pixmap, frames or [])
                            if px is not None]
        self._frames_for = path
        self._frame_i    = 0
        if self._hovered and self._frames:
            self._scrub_timer.start()
            self.update()

    def _advance_preview(self) -> None:
        if not (self._hovered and self._frames):
            self._stop_preview()
            return
        self._frame_i = (self._frame_i + 1) % len(self._frames)
        self.update()

    def _stop_preview(self) -> None:
        self._hover_timer.stop()
        self._scrub_timer.stop()
        self._frame_i = 0
        # The strip is cached on disk; holding 8 decoded frames per tile for
        # the whole session is not worth the instant re-hover.
        self._frames = []
        self._frames_for = ""

    def contextMenuEvent(self, e) -> None:
        if not self._video:
            return
        show_tile_context_menu(self, self._video, e.globalPos(),
                               on_open=self._on_play,
                               on_changed=self._on_changed)

    def mousePressEvent(self, e) -> None:
        if e.button() == Qt.MouseButton.LeftButton and self._video:
            self._press_pos = e.position().toPoint()
            self._drag_started = False

    def mouseMoveEvent(self, e) -> None:
        if not (e.buttons() & Qt.MouseButton.LeftButton):
            return
        if self._press_pos is None or self._drag_started or not self._video:
            return
        if self._video.get("pending"):
            return          # half-written export — refuse to drag it anywhere
        if (e.position().toPoint() - self._press_pos).manhattanLength() < drag_threshold():
            return
        self._drag_started = True
        setter = getattr(self.window(), "set_drag_active", None)
        if setter:
            setter(True)
        try:
            start_video_drag(self, self._video)
        finally:
            if setter:
                setter(False)
        self._unhover()

    def mouseReleaseEvent(self, e) -> None:
        if e.button() != Qt.MouseButton.LeftButton:
            return
        was_click = (self._press_pos is not None) and not self._drag_started
        self._press_pos = None
        if was_click and self._video and self._on_play:
            zoom.remember_origin(self, self._video.get("path", ""),
                                 rect_fn=self._thumb_global_rect)
            self._on_play(self._video)

    def _preview_frame(self):
        if self._hovered and self._frames and self._scrub_timer.isActive():
            return self._frames[self._frame_i % len(self._frames)]
        return None

    def _scaled_for(self, px):
        """Scale once per source pixmap — this runs inside paintEvent, and the
        tile repaints on every hover, progress tick and preview step."""
        if px is None or px.isNull():
            return None
        if self._scaled is not None and self._scaled_src is px:
            return self._scaled
        scaled = px.scaled(
            _STRIP_THUMB_W, _STRIP_THUMB_H,
            Qt.AspectRatioMode.KeepAspectRatioByExpanding,
            Qt.TransformationMode.SmoothTransformation,
        )
        self._scaled     = scaled
        self._scaled_src = px
        return scaled

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.translate(0, self._thumb_y())
        rect = QRectF(0, 0, _STRIP_THUMB_W, _STRIP_THUMB_H)
        clip = QPainterPath()
        clip.addRoundedRect(rect, _THUMB_R, _THUMB_R)

        if self._video:
            src = self._preview_frame() or self._video.get("pixmap")
            scaled = self._scaled_for(src)
            if scaled is not None:
                sx = (scaled.width()  - _STRIP_THUMB_W) // 2
                sy = (scaled.height() - _STRIP_THUMB_H) // 2
                p.setClipPath(clip)
                p.drawPixmap(-sx, -sy, scaled)
                p.setClipping(False)
            else:
                p.fillPath(clip, QColor(28, 32, 38))

            # hover: a soft light band sweeping left -> right (mockup .scan)
            if self._hovered and self._scan.isActive() and not self._compressing:
                bw = _STRIP_THUMB_W * _SCAN_W
                ph = ((time.monotonic() - self._scan_t0) / _SCAN_PERIOD) % 1.0
                x = -1.2 * bw + ph * 5.4 * bw          # translateX(-120% -> 420%)
                p.save()
                p.setClipPath(clip)
                p.fillRect(QRectF(x, 0, bw, _STRIP_THUMB_H), T.white(31))
                p.restore()

            # A still has no duration to show — mark what it is instead.
            if self._kind() == "image":
                _draw_image_badge(p, QRectF(8, _STRIP_THUMB_H - 21, 15, 13))
            elif not self._video.get("pending"):
                dur = self._video.get("duration_str", "")
                if dur:
                    _draw_corner_text(p, dur, QRectF(6, _STRIP_THUMB_H - 6, 0, 0), left=True)

            # hover scrub: a thin progress line along the bottom
            if self._preview_frame() is not None and self._frames:
                frac = (self._frame_i + 1) / len(self._frames)
                p.fillRect(QRectF(0, _STRIP_THUMB_H - 3, _STRIP_THUMB_W * frac, 3), T.qc(T.LIME))
        else:
            p.fillPath(clip, T.white(8))

        if self._lift.v > 0.0 and self._video and not self._selected:
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(T.white(round(90 * self._lift.v)), 1.5))
            p.drawRoundedRect(rect.adjusted(1, 1, -1, -1), _THUMB_R, _THUMB_R)

        if self._video and self._compressing:
            _draw_compress_arc(p, _STRIP_THUMB_W, _STRIP_THUMB_H, self._compress_pct, _THUMB_R)
        if self._video and self._selected:
            _draw_preview_selection(p, rect)
        p.end()


class _TabLabel(QWidget):
    """Subtle section-header tab ('RECENT' / 'STARRED') with animated hover."""

    clicked = pyqtSignal()

    def __init__(self, text: str, active: bool = False) -> None:
        super().__init__()
        self._text = text
        self._active = active
        self._down = False
        self._hv = anim.Hover(self, _HOVER_MS)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self._font = T.font(12, _W.DemiBold)
        self._font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 0.9)
        self._resize()

    def _resize(self) -> None:
        fm = QFontMetrics(self._font)
        self.setFixedSize(fm.horizontalAdvance(self._text) + 4, 22)

    def set_text(self, text: str) -> None:
        if text != self._text:
            self._text = text
            self._resize()
            self.update()

    def set_active(self, active: bool) -> None:
        if self._active != active:
            self._active = active
            self.update()

    def enterEvent(self, _) -> None:
        self._hv.to(1.0)

    def leaveEvent(self, _) -> None:
        self._hv.to(0.0)

    def hideEvent(self, _) -> None:
        self._down = False
        self._hv.set(0.0)

    def mousePressEvent(self, e) -> None:
        if e.button() == Qt.MouseButton.LeftButton:
            self._down = True

    def mouseReleaseEvent(self, e) -> None:
        if e.button() != Qt.MouseButton.LeftButton:
            return
        was, self._down = self._down, False
        if was and self.rect().contains(e.position().toPoint()):
            self.clicked.emit()

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setFont(self._font)
        col = (T.qc(T.TEXT) if self._active
               else _mix(T.qc(T.TEXT_FAINT), T.qc(T.TEXT_2), self._hv.v))
        p.setPen(col)
        p.drawText(QRectF(0, 0, self.width(), self.height() - 3),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, self._text)
        if self._active:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(T.qc(T.LIME))
            p.drawRoundedRect(QRectF(0, self.height() - 2, max(12.0, self.width() - 4), 2), 1, 1)
        p.end()


class _GalleryStrip(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self._on_open: callable = lambda: None
        self._on_play: callable = lambda v: None
        self._on_changed: callable = lambda action, v, new_path: None
        self._videos:  list[dict] = []
        self._preview_path: str | None = None
        self._max_rows: int = 2
        self._empty_text: str = ""

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self._grid_wrap = QWidget()
        self._grid_wrap.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        grid = QGridLayout(self._grid_wrap)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(_STRIP_GAP)
        grid.setVerticalSpacing(10)

        self._cells: list[QWidget] = []
        self._thumbs: list[_StripThumb] = []
        self._captions: list[QLabel] = []
        for idx in range(_STRIP_N):
            cell_w = QWidget()
            cell_w.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
            cell = QVBoxLayout(cell_w)
            cell.setContentsMargins(0, 0, 0, 0)
            # 6 px under the thumb at rest; the thumb widget's extra height
            # is headroom above it for the hover lift.
            cell.setSpacing(6)
            t = _StripThumb(self._play, self._changed)
            cap = _label("", 12, T.TEXT, 500)
            cap.setFixedWidth(_STRIP_THUMB_W)
            cell.addWidget(t)
            cell.addWidget(cap)
            r, c = divmod(idx, _STRIP_COLS)
            grid.addWidget(cell_w, r, c)
            self._cells.append(cell_w)
            self._thumbs.append(t)
            self._captions.append(cap)
        outer.addWidget(self._grid_wrap)

        self._empty_lbl = _label("", 12, T.TEXT_FAINT)
        self._empty_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._empty_lbl.setFixedHeight(76)
        self._empty_lbl.setVisible(False)
        outer.addWidget(self._empty_lbl)
        self._refresh()

    def set_max_rows(self, rows: int) -> None:
        clamped = max(1, min(_STRIP_MAX_ROWS, int(rows)))
        if clamped != self._max_rows:
            self._max_rows = clamped
            self._refresh()

    def capacity(self) -> int:
        return self._max_rows * _STRIP_COLS

    def set_callbacks(self, on_open, on_play, on_changed=None) -> None:
        self._on_open = on_open
        self._on_play = on_play
        if on_changed:
            self._on_changed = on_changed
        for t in self._thumbs:
            t._on_play = on_play

    def _changed(self, action: str, video: dict,
                 new_path: str | None) -> str | None:
        # Delete's preflight uses the return value to veto removal while an
        # export still owns the file. Dropping it here turned that useful error
        # into a misleading SHFileOperation error 32.
        return self._on_changed(action, video, new_path)

    def set_videos(self, videos: list[dict], empty_text: str = "") -> None:
        self._videos = list(videos[:self.capacity()])
        self._empty_text = empty_text
        self._refresh()
        # Clear compress flags on reassigned thumbs; GalleryModule re-applies if needed
        for t in self._thumbs:
            t._compressing  = False
            t._compress_pct = -1

    def _play(self, video: dict) -> None:
        self._on_play(video)

    def _refresh(self) -> None:
        show_empty = bool(self._empty_text and not self._videos)
        self._empty_lbl.setText(self._empty_text)
        self._empty_lbl.setVisible(show_empty)
        self._grid_wrap.setVisible(not show_empty)
        if show_empty:
            return

        needed_rows = max(1, min(self._max_rows, (len(self._videos) + _STRIP_COLS - 1) // _STRIP_COLS))
        visible_slots = needed_rows * _STRIP_COLS
        for i, (cell_w, t, cap) in enumerate(zip(self._cells, self._thumbs, self._captions)):
            shown = i < visible_slots
            cell_w.setVisible(shown)
            v = self._videos[i] if (shown and i < len(self._videos)) else None
            t.set_video(v)
            text = _caption(v)
            fm = cap.fontMetrics()
            cap.setText(fm.elidedText(text, Qt.TextElideMode.ElideRight, _STRIP_THUMB_W))
            colour = T.TEXT_DIM if (v or {}).get("pending") else T.TEXT
            cap.setStyleSheet(f"color: {colour}; background: transparent; {T.css_font(12, 500)}")
        self.set_preview_path(self._preview_path)

    def set_preview_path(self, path: str | None) -> None:
        self._preview_path = path
        norm = os.path.normcase(os.path.normpath(path)) if path else None
        for t in self._thumbs:
            video = t._video or {}
            vp = os.path.normcase(os.path.normpath(video.get("path", "") or ""))
            t.set_selected(bool(norm and norm == vp and not video.get("pending")
                                and video.get("kind", "video") == "video"))

    def set_compress(self, path: str | None, pct: int) -> None:
        norm = os.path.normcase(os.path.normpath(path)) if path else None
        for t in self._thumbs:
            if t._video:
                vp = os.path.normcase(os.path.normpath(t._video.get("path", "") or ""))
                t.set_compress(bool(norm and vp and norm == vp), pct)
            else:
                t.set_compress(False, pct)


# ---------------------------------------------------------------------------
# Cards
# ---------------------------------------------------------------------------

class _ReplayCard(_Card):
    def __init__(self, clock) -> None:
        super().__init__()
        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 18, 18, 16)
        lay.setSpacing(0)

        top = QHBoxLayout()
        top.setSpacing(10)
        top.addWidget(_label("Instant Replay", 14, T.TEXT, 600))
        self.chip = _StateChip(clock)
        top.addWidget(self.chip)
        top.addStretch(1)
        lay.addLayout(top)
        lay.addSpacing(14)

        cap = QHBoxLayout()
        cap.setSpacing(6)
        self._cap_lead = _label("Save will keep the last", 13, T.TEXT_DIM)
        self._cap_val = _label("0:00", 13, T.TEXT, 600, mono=True)
        self._cap_max = _label("max 5:00", 12, T.TEXT_FAINT, mono=True)
        cap.addWidget(self._cap_lead)
        cap.addWidget(self._cap_val)
        cap.addStretch(1)
        cap.addWidget(self._cap_max)
        lay.addLayout(cap)
        lay.addSpacing(10)

        self.bar = _BufferBar(clock)
        lay.addWidget(self.bar)
        lay.addSpacing(12 - _BLEED)       # buttons carry _BLEED px of lift room

        self._on_row = QWidget()
        orow = QHBoxLayout(self._on_row)
        orow.setContentsMargins(0, 0, 0, 0)
        orow.setSpacing(10)
        self.save_btn = _PrimaryButton("Save replay")
        self.save_btn.set_texts("Saving…", "Saved")
        self.hold_btn = _HoldButton("Hold to disable", "Keep holding…")
        self.hold_btn.setFixedWidth(150)
        orow.addWidget(self.save_btn, 1)
        orow.addWidget(self.hold_btn)
        lay.addWidget(self._on_row)

        self.on_btn = _PrimaryButton("Turn on Instant Replay")
        lay.addWidget(self.on_btn)

        self._hint = _label("", 12, T.TEXT_FAINT,
                            extra=f"line-height: 140%; padding-top: {10 - _BLEED}px;")
        self._hint.setWordWrap(True)
        lay.addWidget(self._hint)

    def set_values(self, active: bool, kept_s: float, max_s: float,
                   animate: bool = False) -> None:
        self.chip.set_live(active)
        self._on_row.setVisible(active)
        self.on_btn.setVisible(not active)
        self._cap_lead.setText("Save will keep the last" if active else "Instant Replay is off")
        self._cap_val.setVisible(active)
        self._cap_val.setText(T.fmt_clock(kept_s))
        self._cap_max.setText(f"max {T.fmt_clock(max_s)}")
        self.bar.set_values(active, kept_s, max_s, animate)
        self._hint.setVisible(not active)
        if not active:
            self._hint.setText(
                f"Keeps the last {T.fmt_clock(max_s)} in memory, ready to save.")


class _RecordCard(_Card):
    def __init__(self, clock) -> None:
        super().__init__()
        self.setFixedHeight(76)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(16, 0, 14, 0)
        lay.setSpacing(14)
        self.dot = _RecDot(clock)
        lay.addWidget(self.dot)
        col = QVBoxLayout()
        col.setSpacing(3)
        col.setAlignment(Qt.AlignmentFlag.AlignVCenter)
        col.addWidget(_label("Record", 14, T.TEXT, 600))
        self.sub = _label("Full session to disk", 12, T.TEXT_DIM)
        col.addWidget(self.sub)
        lay.addLayout(col, 1)
        self.btn = _GhostButton("Start")
        lay.addWidget(self.btn)

    def set_values(self, active: bool, paused: bool, elapsed: float,
                   animate: bool = False) -> None:
        self.dot.set_state(active, paused, animate)
        if not active:
            self.sub.setText("Full session to disk")
            self.sub.setStyleSheet(f"color: {T.TEXT_DIM}; background: transparent; {T.css_font(12)}")
        elif paused:
            self.sub.setText(f"Paused · {T.fmt_hms(elapsed)}")
            self.sub.setStyleSheet(f"color: {T.AMBER}; background: transparent; {T.css_font(13, 500, mono=True)}")
        else:
            self.sub.setText(f"● {T.fmt_hms(elapsed)}")
            self.sub.setStyleSheet(f"color: {T.CORAL_TEXT}; background: transparent; {T.css_font(13, 500, mono=True)}")
        self.btn.set_text("Stop" if active else "Start")


# ---------------------------------------------------------------------------
# Audio mixer card + microphone device switcher & drift guard
# ---------------------------------------------------------------------------

def _mul_to_fader(mul: float) -> float:
    return 0.0 if mul <= 0.0 else min(1.0, mul) ** (1.0 / 3.0)


def _fader_to_mul(pos: float) -> float:
    p = max(0.0, min(1.0, pos))
    return p * p * p


def _mul_to_meter(mul: float) -> float:
    """Map linear peak amplitude to a 0..1 logarithmic VU meter (-60..0 dB)."""
    if mul <= 1e-3:
        return 0.0
    db = 20.0 * math.log10(mul)
    return max(0.0, min(1.0, (db + 60.0) / 60.0))


def _fmt_db(muted: bool, mul: float, db: float) -> str:
    if muted:
        return "MUTED"
    if mul <= 1e-5 or db <= -96.0:
        return "-∞ dB"
    if abs(db) < 0.05:
        return "0.0 dB"
    return f"{db:+.1f} dB" if db > 0.0 else f"{db:.1f} dB"


def _short_device_name(name: str) -> str:
    """Trim redundant Windows prefixes like 'Microphone (USB Audio Device)' -> 'USB Audio Device'."""
    s = (name or "").strip()
    if s.startswith("Microphone (") and s.endswith(")") and len(s) > 14:
        return s[len("Microphone ("):-1].strip()
    if s.startswith("Микрофон (") and s.endswith(")") and len(s) > 12:
        return s[len("Микрофон ("):-1].strip()
    return s or "Default"


class _AudioMuteBtn(_Pressable):
    def __init__(self, is_mic: bool) -> None:
        super().__init__()
        self._is_mic = is_mic
        self._muted = False
        self.setFixedSize(30, 30 + 2 * _BLEED)

    def set_muted(self, muted: bool) -> None:
        if self._muted != muted:
            self._muted = muted
            self.setToolTip("Unmute" if muted else "Mute")
            self.update()

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        self._motion(p)
        body = self._body()
        hv = self._hv.v
        if self._muted:
            bg = _mix(T.qc(T.CORAL, 34), T.qc(T.CORAL, 54), hv)
            border = T.qc(T.CORAL, 115)
            fg = T.qc(T.CORAL_TEXT)
            glyph = "mic_off" if self._is_mic else "volume_off"
        else:
            bg = T.white(round(10 + 12 * hv))
            border = T.white(round(18 + 20 * hv))
            fg = _mix(T.qc(T.TEXT_2), T.qc(T.TEXT), hv)
            glyph = "mic" if self._is_mic else "volume"
        p.setPen(QPen(border, 1))
        p.setBrush(bg)
        p.drawRoundedRect(body.adjusted(0.5, 0.5, -0.5, -0.5), 9, 9)
        s = 15
        glyphs.draw(
            p, glyph,
            QRectF(body.x() + (body.width() - s) / 2,
                   body.y() + (body.height() - s) / 2, s, s),
            fg, 2.0,
        )
        p.end()


class _AudioFader(QWidget):
    """OBS cubic-curve volume fader with smooth hover/drag and wheel support."""

    value_changed = pyqtSignal(float, float)   # mul, db (live UI readout)
    committed     = pyqtSignal(float)          # mul (sent to OBS, throttled)

    def __init__(self, is_mic: bool) -> None:
        super().__init__()
        self._is_mic = is_mic
        self._pos = 1.0
        self._muted = False
        self._dragging = False
        self._hv = anim.Hover(self, _HOVER_MS)
        self._pending_mul: float | None = None
        self._throttle = QTimer(self)
        self._throttle.setSingleShot(True)
        self._throttle.setInterval(35)
        self._throttle.timeout.connect(self._flush_commit)
        self.setFixedHeight(16)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)

    def is_dragging(self) -> bool:
        return self._dragging

    def set_value(self, mul: float, muted: bool) -> None:
        self._muted = muted
        if not self._dragging:
            self._pos = _mul_to_fader(mul)
        self.update()

    def set_muted(self, muted: bool) -> None:
        if self._muted != muted:
            self._muted = muted
            self.update()

    def _x_to_pos(self, x: float) -> float:
        pad = 8.0
        w = max(1.0, self.width() - 2 * pad)
        return max(0.0, min(1.0, (x - pad) / w))

    def _apply_pos(self, pos: float, immediate: bool = False) -> None:
        self._pos = max(0.0, min(1.0, pos))
        mul = _fader_to_mul(self._pos)
        db = -100.0 if mul <= 1e-5 else 20.0 * math.log10(mul)
        self.update()
        self.value_changed.emit(mul, db)
        self._pending_mul = mul
        if immediate:
            self._throttle.stop()
            self._flush_commit()
        elif not self._throttle.isActive():
            self._throttle.start()

    def _flush_commit(self) -> None:
        if self._pending_mul is not None:
            mul, self._pending_mul = self._pending_mul, None
            self.committed.emit(mul)

    def enterEvent(self, _) -> None:
        self._hv.to(1.0)

    def leaveEvent(self, _) -> None:
        if not self._dragging:
            self._hv.to(0.0)

    def hideEvent(self, _) -> None:
        self._dragging = False
        self._throttle.stop()
        self._pending_mul = None
        self._hv.set(0.0)

    def mousePressEvent(self, e) -> None:
        if e.button() == Qt.MouseButton.LeftButton:
            self._dragging = True
            self._apply_pos(self._x_to_pos(e.position().x()))

    def mouseMoveEvent(self, e) -> None:
        if self._dragging:
            self._apply_pos(self._x_to_pos(e.position().x()))

    def mouseReleaseEvent(self, e) -> None:
        if e.button() == Qt.MouseButton.LeftButton and self._dragging:
            self._dragging = False
            self._apply_pos(self._x_to_pos(e.position().x()), immediate=True)
            if not self.rect().contains(e.position().toPoint()):
                self._hv.to(0.0)

    def wheelEvent(self, e) -> None:
        delta = e.angleDelta().y()
        if delta:
            step = 0.05 if delta > 0 else -0.05
            self._apply_pos(self._pos + step, immediate=True)
            e.accept()

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        pad = 8.0
        cy = self.height() / 2.0
        w = max(1.0, self.width() - 2 * pad)
        track = QRectF(pad, cy - 2.0, w, 4.0)

        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(T.white(22))
        p.drawRoundedRect(track, 2.0, 2.0)

        fill_w = w * self._pos
        if fill_w > 0.5:
            if self._muted:
                col = T.white(52)
            elif self._is_mic:
                col = T.qc(T.LIME)
            else:
                col = T.qc(T.TEXT_2)
            p.setBrush(col)
            p.drawRoundedRect(QRectF(pad, cy - 2.0, fill_w, 4.0), 2.0, 2.0)

        hx = pad + fill_w
        r = 4.8 + 1.2 * (1.0 if self._dragging else self._hv.v)
        p.setBrush(QColor(11, 13, 16, 170))
        p.drawEllipse(QPointF(hx, cy), r + 1.4, r + 1.4)
        p.setBrush(T.qc(T.TEXT_DIM) if self._muted else T.qc(T.TEXT))
        p.drawEllipse(QPointF(hx, cy), r, r)
        p.end()


class _AudioLevelMeter(QWidget):
    """Visual-only OBS VU envelope (-60..0 dB), stepped by the menu clock."""

    _ATTACK_S = 0.045
    _RELEASE_S = 0.18
    _INPUT_TIMEOUT_S = 0.20
    _PEAK_ATTACK_S = 0.030
    _PEAK_HOLD_S = 0.45
    _PEAK_DECAY_PER_S = 1.1

    def __init__(self) -> None:
        super().__init__()
        self._target = 0.0
        self._last_input_at: float | None = None
        self._level = 0.0        # displayed 0..1
        self._peak_target = 0.0
        self._peak = 0.0         # peak hold 0..1
        self._peak_until = 0.0
        self._muted = False
        self.setFixedHeight(4)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)

    def set_muted(self, muted: bool) -> None:
        if self._muted != muted:
            self._muted = muted
            self.update()

    def push_level(self, mul: float) -> None:
        val = _mul_to_meter(mul)
        now = time.monotonic()
        self._target = val
        self._last_input_at = now
        if val >= self._peak_target:
            self._peak_target = val
            self._peak_until = now + self._PEAK_HOLD_S

    def reset(self) -> None:
        changed = self._level > 0.0 or self._peak > 0.0
        self._target = self._level = self._peak_target = self._peak = 0.0
        self._last_input_at = None
        self._peak_until = 0.0
        if changed:
            self.update()

    def tick(self, dt: float) -> None:
        now = time.monotonic()
        dt = max(0.0, dt)
        if (self._last_input_at is not None
                and now - self._last_input_at > self._INPUT_TIMEOUT_S):
            self._target = 0.0

        previous = self._level, self._peak
        # Follow the newest sample rather than draining between OBS packets.
        # Exponential interpolation keeps the response independent of refresh rate.
        tau = self._ATTACK_S if self._target > self._level else self._RELEASE_S
        self._level += (self._target - self._level) * -math.expm1(-dt / tau)
        if self._target == 0.0 and self._level < 0.001:
            self._level = 0.0

        if now >= self._peak_until:
            self._peak_target = max(
                self._level, self._peak_target - self._PEAK_DECAY_PER_S * dt)
        self._peak += (self._peak_target - self._peak) * -math.expm1(-dt / self._PEAK_ATTACK_S)
        self._peak = max(self._level, self._peak)
        if self._peak_target == 0.0 and self._peak < 0.001:
            self._peak = 0.0
        if (self._level, self._peak) != previous:
            self.update()

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        pad = 8.0
        w = max(1.0, self.width() - 2 * pad)
        h = float(self.height())
        track = QRectF(pad, 0.0, w, h)
        clip = QPainterPath()
        clip.addRoundedRect(track, h / 2.0, h / 2.0)

        p.setPen(Qt.PenStyle.NoPen)
        p.fillPath(clip, T.white(14))

        if self._level > 0.004:
            p.save()
            p.setClipPath(clip)
            fill_w = w * self._level
            if self._muted:
                p.fillRect(QRectF(pad, 0.0, fill_w, h), T.white(68))
            else:
                # OBS-style zones in OBSPlay's palette:
                # 0..70% (-60..-18 dB) lime, 70..88% (-18..-7 dB) amber, 88..100% coral
                z1 = min(fill_w, w * 0.70)
                if z1 > 0:
                    p.fillRect(QRectF(pad, 0.0, z1, h), T.qc(T.LIME, 225))
                if fill_w > w * 0.70:
                    z2 = min(fill_w, w * 0.88) - w * 0.70
                    if z2 > 0:
                        p.fillRect(QRectF(pad + w * 0.70, 0.0, z2, h), T.qc(T.AMBER, 235))
                if fill_w > w * 0.88:
                    z3 = fill_w - w * 0.88
                    if z3 > 0:
                        p.fillRect(QRectF(pad + w * 0.88, 0.0, z3, h), T.qc(T.CORAL, 240))
            p.restore()

        if self._peak > 0.02:
            px = pad + w * self._peak
            col = (T.white(95) if self._muted
                   else T.qc(T.CORAL if self._peak > 0.88
                             else (T.AMBER if self._peak > 0.70 else T.LIME)))
            p.fillRect(QRectF(px - 1.0, 0.0, 2.0, h), col)
        p.end()


class _MicDevicePill(_Pressable):
    """Clickable microphone device selector living directly inside a Mic row."""

    def __init__(self) -> None:
        super().__init__()
        self._text = "Default"
        self._warning = False
        self._font = T.font(11.5, _W.Medium)
        self.set_body_height(26)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMinimumWidth(90)

    def set_device(self, text: str, warning: bool = False, tooltip: str = "") -> None:
        self._text = _short_device_name(text)
        self._warning = warning
        self.setToolTip(tooltip or f"Microphone device: {text}")
        self.update()

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        self._motion(p)
        body = self._body()
        hv = self._hv.v
        if self._warning:
            bg = _mix(T.qc(T.AMBER, 24), T.qc(T.AMBER, 42), hv)
            border = T.qc(T.AMBER, 130)
            fg = T.qc(T.AMBER)
        else:
            bg = T.white(round(9 + 12 * hv))
            border = T.white(round(20 + 20 * hv))
            fg = _mix(T.qc(T.TEXT_2), T.qc(T.TEXT), hv)
        p.setPen(QPen(border, 1))
        p.setBrush(bg)
        p.drawRoundedRect(body.adjusted(0.5, 0.5, -0.5, -0.5), 8, 8)

        cy = body.center().y()
        glyphs.draw(p, "chevron_down", QRectF(body.right() - 18, cy - 6, 12, 12), fg, 2.0)

        p.setFont(self._font)
        p.setPen(fg)
        text_r = QRectF(body.x() + 9, body.y(), max(10.0, body.width() - 30), body.height())
        elided = QFontMetrics(self._font).elidedText(
            self._text, Qt.TextElideMode.ElideRight, int(text_r.width()))
        p.drawText(text_r, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, elided)
        p.end()


class _LockMicBtn(_Pressable):
    """Explicit Lock/Locked toggle for keeping OBS on the chosen microphone."""

    def __init__(self) -> None:
        super().__init__()
        self._locked = False
        self._font = T.font(11, _W.DemiBold)
        self.set_body_height(26)
        self._sync_width()

    def _label_text(self) -> str:
        return "Locked" if self._locked else "Lock"

    def _sync_width(self) -> None:
        fm = QFontMetrics(self._font)
        w = 8 + 12 + 5 + fm.horizontalAdvance(self._label_text()) + 9
        self.setFixedWidth(w)

    def set_locked(self, locked: bool, locked_name: str = "") -> None:
        self._locked = locked
        self._sync_width()
        self.setToolTip(
            f"Locked to {locked_name} — automatically switches OBS back if it changes. Click to unlock."
            if locked and locked_name
            else ("Locked — automatically restores this mic if OBS switches away. Click to unlock."
                  if locked
                  else "Lock this microphone so OBSPlay switches OBS back if Windows changes it")
        )
        self.update()

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        self._motion(p)
        body = self._body()
        hv = self._hv.v
        if self._locked:
            bg = _mix(T.qc(T.LIME, 26), T.qc(T.LIME, 44), hv)
            border = T.qc(T.LIME, 115)
            fg = T.qc(T.LIME)
            glyph = "lock"
        else:
            bg = T.white(round(9 + 12 * hv))
            border = T.white(round(20 + 20 * hv))
            fg = _mix(T.qc(T.TEXT_DIM), T.qc(T.TEXT), hv)
            glyph = "unlock"
        p.setPen(QPen(border, 1))
        p.setBrush(bg)
        p.drawRoundedRect(body.adjusted(0.5, 0.5, -0.5, -0.5), 8, 8)
        cy = body.center().y()
        glyphs.draw(p, glyph, QRectF(body.x() + 8, cy - 6, 12, 12), fg, 2.0)
        p.setFont(self._font)
        p.setPen(fg)
        p.drawText(
            QRectF(body.x() + 24, body.y(), body.width() - 31, body.height()),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            self._label_text(),
        )
        p.end()


class _AmberMiniBtn(_Pressable):
    def __init__(self, text: str) -> None:
        super().__init__()
        self._text = text
        self._font = T.font(11, _W.DemiBold)
        fm = QFontMetrics(self._font)
        self.setFixedSize(fm.horizontalAdvance(text) + 18, 22 + 2 * _BLEED)

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        self._motion(p)
        body = self._body()
        bg = _mix(T.qc(T.AMBER), T.qc(T.AMBER).lighter(112), self._hv.v)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(bg)
        p.drawRoundedRect(body, 6, 6)
        p.setFont(self._font)
        p.setPen(T.qc(T.ON_AMBER))
        p.drawText(body, Qt.AlignmentFlag.AlignCenter, self._text)
        p.end()


class _MicAlertBanner(QWidget):
    restore_clicked = pyqtSignal()

    def __init__(self) -> None:
        super().__init__()
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(9, 5, 7, 5)
        lay.setSpacing(8)
        self._lbl = _label("", 11, T.AMBER_TEXT, 500)
        self._lbl.setWordWrap(True)
        lay.addWidget(self._lbl, 1)
        self._restore = _AmberMiniBtn("Restore")
        self._restore.clicked.connect(self.restore_clicked.emit)
        lay.addWidget(self._restore)
        self.setVisible(False)

    def set_alert(self, message: str, can_restore: bool) -> None:
        self._lbl.setText(message)
        self._restore.setVisible(can_restore)
        self.setVisible(bool(message))

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        p.setPen(QPen(T.qc(T.AMBER, 95), 1))
        p.setBrush(T.qc(T.AMBER, 22))
        p.drawRoundedRect(r, 8, 8)
        p.end()


class _AudioRow(QWidget):
    """One OBS audio channel: mute button, volume fader, live VU level meter,
    and (for microphone inputs) its own inline device picker + Lock control."""

    def __init__(
        self,
        item: dict,
        on_mute,
        on_volume,
        on_select_device=None,
        on_toggle_lock=None,
        on_restore_mic=None,
    ) -> None:
        super().__init__()
        self.input_name = item["name"]
        self._item = dict(item)
        self._is_mic = bool(item.get("is_mic"))
        self._muted = bool(item.get("muted"))
        self._mul = float(item.get("volume_mul", 1.0))
        self._db = float(item.get("volume_db", 0.0))
        self._on_mute = on_mute
        self._on_volume = on_volume
        self._on_select_device = on_select_device or (lambda n, i, dn: None)
        self._on_toggle_lock = on_toggle_lock or (lambda n, i, dn: None)
        self._on_restore_mic = on_restore_mic or (lambda: None)
        self._pinned_cfg: dict = {}
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)

        outer = QVBoxLayout(self)
        if self._is_mic:
            outer.setContentsMargins(10, 9, 10, 9)
            outer.setSpacing(8)
        else:
            outer.setContentsMargins(10, 2, 10, 2)
            outer.setSpacing(0)

        top_row = QHBoxLayout()
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.setSpacing(10)

        self._mute_btn = _AudioMuteBtn(self._is_mic)
        self._mute_btn.clicked.connect(self._toggle_mute)
        top_row.addWidget(self._mute_btn, 0, Qt.AlignmentFlag.AlignTop)

        col = QVBoxLayout()
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(2)

        hdr = QHBoxLayout()
        hdr.setContentsMargins(0, 0, 0, 0)
        hdr.setSpacing(6)
        self._name_lbl = _label(item.get("label") or self.input_name, 12, T.TEXT, 500)
        self._name_lbl.setToolTip(self.input_name)
        hdr.addWidget(self._name_lbl, 1)
        self._db_lbl = _label("", 11, T.TEXT_DIM, 500, mono=True)
        hdr.addWidget(self._db_lbl)
        col.addLayout(hdr)

        self._fader = _AudioFader(self._is_mic)
        self._fader.value_changed.connect(self._on_fader_preview)
        self._fader.committed.connect(lambda m: self._on_volume(self.input_name, m))
        col.addWidget(self._fader)

        self._meter = _AudioLevelMeter()
        col.addWidget(self._meter)
        top_row.addLayout(col, 1)
        outer.addLayout(top_row)

        self._mic_pill: _MicDevicePill | None = None
        self._lock_btn: _LockMicBtn | None = None
        self._alert: _MicAlertBanner | None = None
        if self._is_mic:
            dev_row = QHBoxLayout()
            dev_row.setContentsMargins(0, 0, 0, 0)
            dev_row.setSpacing(6)
            self._mic_pill = _MicDevicePill()
            self._mic_pill.clicked.connect(self._open_mic_menu)
            dev_row.addWidget(self._mic_pill, 1)
            self._lock_btn = _LockMicBtn()
            self._lock_btn.clicked.connect(self._click_lock)
            dev_row.addWidget(self._lock_btn)
            outer.addLayout(dev_row)

            self._alert = _MicAlertBanner()
            self._alert.restore_clicked.connect(lambda: self._on_restore_mic())
            outer.addWidget(self._alert)

        self.apply_item(item, {})

    def paintEvent(self, _) -> None:
        if not self._is_mic:
            return
        # Subtle container visually ties the device picker & lock strictly to Mic.
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        p.setPen(QPen(T.white(14), 1))
        p.setBrush(T.white(6))
        p.drawRoundedRect(r, 12, 12)
        p.end()

    def _toggle_mute(self) -> None:
        self._muted = not self._muted
        self._sync_labels()
        self._mute_btn.set_muted(self._muted)
        self._fader.set_muted(self._muted)
        self._meter.set_muted(self._muted)
        self._on_mute(self.input_name, self._muted)

    def _on_fader_preview(self, mul: float, db: float) -> None:
        self._mul = mul
        self._db = db
        self._sync_labels()

    def apply_item(self, item: dict, pinned_cfg: dict) -> None:
        self._item = dict(item)
        self._pinned_cfg = dict(pinned_cfg or {})
        self.apply_state(
            bool(item.get("muted")),
            float(item.get("volume_mul", 1.0)),
            float(item.get("volume_db", 0.0)),
        )
        if self._is_mic:
            self._refresh_mic_controls()

    def apply_state(self, muted: bool, mul: float, db: float) -> None:
        self._muted = muted
        if not self._fader.is_dragging():
            self._mul = mul
            self._db = db
        self._mute_btn.set_muted(muted)
        self._fader.set_value(self._mul, muted)
        self._meter.set_muted(muted)
        self._sync_labels()

    def apply_mute(self, muted: bool) -> None:
        self._muted = muted
        self._mute_btn.set_muted(muted)
        self._fader.set_muted(muted)
        self._meter.set_muted(muted)
        self._sync_labels()

    def apply_volume(self, mul: float, db: float) -> None:
        if self._fader.is_dragging():
            return
        self._mul = mul
        self._db = db
        self._fader.set_value(mul, self._muted)
        self._sync_labels()

    def push_level(self, mul: float) -> None:
        self._meter.push_level(mul)

    def tick_meter(self, dt: float) -> None:
        self._meter.tick(dt)

    def reset_meter(self) -> None:
        self._meter.reset()

    def _sync_labels(self) -> None:
        name_col = T.TEXT_FAINT if self._muted else T.TEXT
        self._name_lbl.setStyleSheet(
            f"color: {name_col}; background: transparent; {T.css_font(12, 500)}")
        db_col = T.CORAL_TEXT if self._muted else T.TEXT_DIM
        self._db_lbl.setText(_fmt_db(self._muted, self._mul, self._db))
        self._db_lbl.setStyleSheet(
            f"color: {db_col}; background: transparent; {T.css_font(11, 500, mono=True)}")

    def _is_locked_for_this_row(self) -> bool:
        pinned_id = self._pinned_cfg.get("pinned_mic_id", "")
        if not pinned_id:
            return False
        pinned_input = self._pinned_cfg.get("pinned_mic_input", "")
        return (not pinned_input) or (pinned_input == self.input_name)

    def _refresh_mic_controls(self) -> None:
        if self._mic_pill is None or self._lock_btn is None or self._alert is None:
            return
        cur_id = self._item.get("device_id", "")
        cur_name = self._item.get("device_name", "") or "Default"
        devices = self._item.get("devices") or []
        locked = self._is_locked_for_this_row()
        pinned_id = self._pinned_cfg.get("pinned_mic_id", "") if locked else ""
        pinned_name = (self._pinned_cfg.get("pinned_mic_name", "") or pinned_id) if locked else ""
        drifted = locked and (cur_id != pinned_id)
        can_restore = drifted and any(
            d.get("id") == pinned_id and d.get("enabled", True) for d in devices
        )

        self._mic_pill.set_device(
            cur_name,
            warning=drifted,
            tooltip=f"{self.input_name} device: {cur_name}",
        )
        self._lock_btn.set_locked(locked, _short_device_name(pinned_name) if locked else "")

        if drifted:
            short_pin = _short_device_name(pinned_name)
            if can_restore:
                self._alert.set_alert(f"OBS switched mic · locked: {short_pin}", True)
            else:
                self._alert.set_alert(f"{short_pin} offline · using {_short_device_name(cur_name)}", False)
        else:
            self._alert.set_alert("", False)

    def _click_lock(self) -> None:
        self._on_toggle_lock(
            self.input_name,
            self._item.get("device_id", ""),
            self._item.get("device_name", ""),
        )

    def _open_mic_menu(self) -> None:
        devices = self._item.get("devices") or []
        if not devices or self._mic_pill is None:
            return
        cur_id = self._item.get("device_id", "")
        locked = self._is_locked_for_this_row()
        pinned_id = self._pinned_cfg.get("pinned_mic_id", "") if locked else ""

        # Parented to the window, not the row: an OBS input update while the
        # menu is open rebuilds the rows, and a row deleted inside exec()
        # would take its own menu down with it.
        host = self.window()
        menu = QMenu(host)
        menu.setStyleSheet(f"""
            QMenu {{
                background: {T.SURFACE_2};
                border: 1px solid rgba(255,255,255,28);
                border-radius: 10px;
                padding: 5px;
                color: {T.TEXT};
                {T.css_font(12, 500)}
            }}
            QMenu::item {{
                padding: 7px 14px 7px 10px;
                border-radius: 6px;
            }}
            QMenu::item:selected {{
                background: rgba(198,244,50,24);
                color: {T.TEXT};
            }}
            QMenu::item:disabled {{
                color: {T.TEXT_FAINT};
            }}
            QMenu::separator {{
                height: 1px;
                background: rgba(255,255,255,18);
                margin: 5px 8px;
            }}
        """)

        for dev in devices:
            dev_id = dev.get("id", "")
            dev_name = dev.get("name", "") or dev_id
            enabled = bool(dev.get("enabled", True))
            prefix = "✓  " if dev_id == cur_id else "    "
            suffix = "  (locked)" if pinned_id and dev_id == pinned_id else ""
            if not enabled:
                suffix += "  [offline]"
            act = QAction(f"{prefix}{dev_name}{suffix}", menu)
            act.setEnabled(enabled)
            act.triggered.connect(
                lambda _=False, n=self.input_name, i=dev_id, dn=dev_name:
                    self._on_select_device(n, i, dn)
            )
            menu.addAction(act)

        menu.addSeparator()
        lock_label = ("✓  Auto-restore if OBS switches mic"
                      if locked else "    Auto-restore if OBS switches mic")
        lock_act = QAction(lock_label, menu)
        lock_act.triggered.connect(lambda _=False: self._click_lock())
        menu.addAction(lock_act)

        setter = getattr(host, "set_modal_active", None)
        if callable(setter):
            setter(True)
        try:
            pos = self._mic_pill.mapToGlobal(QPoint(0, self._mic_pill.height() + 4))
            menu.exec(pos)
        finally:
            menu.deleteLater()
            if not sip.isdeleted(host):
                if callable(setter):
                    setter(False)
                if host.isVisible():
                    host.activateWindow()
                    host.setFocus()


class _AudioCard(_Card):
    """OBS Audio mixer card: per-source mute, volume fader, live VU level bar,
    and inline device picker + auto-restore lock on microphone rows."""

    _MAX_SCROLL_H = 340

    def __init__(self) -> None:
        super().__init__()
        self._on_mute = lambda name, muted: None
        self._on_volume = lambda name, mul: None
        self._on_select_device = lambda name, dev_id, dev_name: None
        self._on_toggle_pin = lambda name, dev_id, dev_name: None
        self._on_restore_mic = lambda: None

        self._inputs: list[dict] = []
        self._rows: dict[str, _AudioRow] = {}
        self._row_order: tuple[str, ...] = ()
        self._pinned_cfg: dict = {}
        self._connected = False
        self._last_tick = time.monotonic()

        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 15, 18, 15)
        lay.setSpacing(10)

        lay.addWidget(_label("Audio", 14, T.TEXT, 600))

        self._rows_box = QWidget()
        self._rows_box.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self._rows_lay = QVBoxLayout(self._rows_box)
        self._rows_lay.setContentsMargins(0, 0, 0, 0)
        self._rows_lay.setSpacing(8)

        self._rows_scroll = QScrollArea()
        self._rows_scroll.setWidget(self._rows_box)
        self._rows_scroll.setWidgetResizable(True)
        self._rows_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._rows_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._rows_scroll.setStyleSheet("""
            QScrollArea, QScrollArea > QWidget > QWidget { background: transparent; }
            QScrollBar:vertical { background: transparent; width: 5px; margin: 0; }
            QScrollBar::handle:vertical { background: rgba(255,255,255,36);
                border-radius: 2px; min-height: 20px; }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
        """)
        self._rows_scroll.setVisible(False)
        lay.addWidget(self._rows_scroll)

        self._empty = _label("Waiting for OBS audio…", 12, T.TEXT_FAINT)
        lay.addWidget(self._empty)

    def set_handlers(
        self,
        on_mute=None,
        on_volume=None,
        on_select_device=None,
        on_toggle_pin=None,
        on_restore_mic=None,
    ) -> None:
        if on_mute:
            self._on_mute = on_mute
        if on_volume:
            self._on_volume = on_volume
        if on_select_device:
            self._on_select_device = on_select_device
        if on_toggle_pin:
            self._on_toggle_pin = on_toggle_pin
        if on_restore_mic:
            self._on_restore_mic = on_restore_mic
        for row in self._rows.values():
            row._on_mute = self._on_mute
            row._on_volume = self._on_volume
            row._on_select_device = self._on_select_device
            row._on_toggle_lock = self._on_toggle_pin
            row._on_restore_mic = self._on_restore_mic

    def set_connected(self, connected: bool) -> None:
        self._connected = connected
        if not connected:
            self.reset_meters()
            self._empty.setText("Waiting for OBS audio…")
            if not self._rows:
                self._empty.setVisible(True)
                self._rows_scroll.setVisible(False)

    def set_inputs(self, inputs: list[dict], pinned_cfg: dict | None = None) -> None:
        self._inputs = list(inputs or [])
        if pinned_cfg is not None:
            self._pinned_cfg = dict(pinned_cfg)

        order = tuple((i["name"], bool(i.get("is_mic"))) for i in self._inputs)
        if order != self._row_order:
            for row in self._rows.values():
                self._rows_lay.removeWidget(row)
                row.deleteLater()
            self._rows.clear()
            for item in self._inputs:
                row = _AudioRow(
                    item,
                    self._on_mute,
                    self._on_volume,
                    on_select_device=self._on_select_device,
                    on_toggle_lock=self._on_toggle_pin,
                    on_restore_mic=self._on_restore_mic,
                )
                row.apply_item(item, self._pinned_cfg)
                self._rows_lay.addWidget(row)
                self._rows[item["name"]] = row
            self._row_order = order
        else:
            for item in self._inputs:
                row = self._rows.get(item["name"])
                if row is not None:
                    row.apply_item(item, self._pinned_cfg)

        if self._inputs:
            self._rows_lay.activate()
            content_h = self._rows_box.sizeHint().height()
            self._rows_scroll.setFixedHeight(min(self._MAX_SCROLL_H, max(44, content_h)))
            self._rows_scroll.setVisible(True)
            self._empty.setVisible(False)
        else:
            self._rows_scroll.setVisible(False)
            self._empty.setText("No audio sources in OBS" if self._connected else "Waiting for OBS audio…")
            self._empty.setVisible(True)

    def update_mute(self, input_name: str, muted: bool) -> None:
        row = self._rows.get(input_name)
        if row is not None:
            row.apply_mute(muted)

    def update_volume(self, input_name: str, volume_mul: float, volume_db: float) -> None:
        row = self._rows.get(input_name)
        if row is not None:
            row.apply_volume(volume_mul, volume_db)

    def update_levels(self, levels: dict[str, float]) -> None:
        for name, peak in levels.items():
            row = self._rows.get(name)
            if row is not None:
                row.push_level(peak)

    def tick_meters(self) -> None:
        now = time.monotonic()
        dt = min(0.1, max(0.0, now - self._last_tick))
        self._last_tick = now
        for row in self._rows.values():
            row.tick_meter(dt)

    def reset_meters(self) -> None:
        self._last_tick = time.monotonic()
        for row in self._rows.values():
            row.reset_meter()


# ---------------------------------------------------------------------------
# QuickMenuWidget
# ---------------------------------------------------------------------------

class QuickMenuWidget(QWidget):
    """
    Full-height overlay panel anchored to the screen's right edge.
    Slides in / out on the display-rate clock (ui/anim.py).
    """

    def __init__(
        self,
        monitor: int = 0,
        on_toggle_recording=None,
        on_toggle_replay=None,
        on_save_replay=None,
        on_open_recordings=None,
        on_open_settings=None,
    ) -> None:
        super().__init__(None)
        self._monitor     = monitor
        self._cb_rec      = on_toggle_recording or (lambda: None)
        self._cb_rpl      = on_toggle_replay    or (lambda: None)
        self._cb_save     = on_save_replay      or (lambda: None)
        self._cb_open_rec = on_open_recordings  or (lambda: None)
        self._cb_settings = on_open_settings    or (lambda: None)
        self._cb_gallery  = lambda: None

        self._rec_active = False
        self._rec_paused = False
        self._rpl_active = False
        self._rec_start: float | None = None
        self._rec_accum: float = 0.0
        self._rpl_start: float | None = None
        self._replay_max = 300.0
        self._connected = False

        self._visible_target  = False
        self._autoclose_armed = False
        self._anim = None
        self._reveal = None                 # anim.rise handle of the cards
        self._companions: list = []         # keep menu alive when focused
        self._linked_companions: list = []  # also closed when menu closes
        self._cursor_extra: int = 0         # ShowCursor(True) calls to undo on close
        self._drag_active: bool = False     # suspends autoclose while a DnD is in flight
        self._modal_depth: int = 0          # suspends autoclose while a popup menu is open
        self._all_videos: list = []
        self._clip_filter: str = "recent"   # "recent" | "starred"
        self._is_starred = lambda path: False
        self._on_show_cbs: list = []
        self._on_hide_cbs: list = []
        self._backdrop = _Backdrop(self.hide_menu)
        self._t0 = time.monotonic()

        self._setup_window()
        self._build_ui()

        # One clock drives every looping animation, at the monitor's refresh
        # rate, and only while the menu is visible.
        self._frame = anim.precise_timer(self)
        self._frame.timeout.connect(self._on_frame)

        self._tick = QTimer(self)
        self._tick.setInterval(1000)
        self._tick.timeout.connect(self._refresh_live)

        self._save_reset = QTimer(self)
        self._save_reset.setSingleShot(True)
        self._save_reset.timeout.connect(lambda: self._replay.save_btn.set_state("idle"))

        self._focus_poll = QTimer(self)
        self._focus_poll.setInterval(150)
        self._focus_poll.timeout.connect(self._poll_focus)

        self._refresh()

    def _clock(self) -> float:
        return time.monotonic() - self._t0

    # ── window ───────────────────────────────────────────────────────────────

    def _get_screen(self):
        screens = QApplication.screens()
        return (screens[self._monitor]
                if self._monitor < len(screens)
                else QApplication.primaryScreen())

    def _setup_window(self) -> None:
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setWindowOpacity(1.0)
        self.setFixedWidth(_WIDTH)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)   # so Esc reaches keyPressEvent

    def show(self) -> None:
        super().show()
        _apply_flags(int(self.winId()))

    # ── UI ───────────────────────────────────────────────────────────────────

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(1, 0, 0, 0)     # 1 px for the left hairline
        root.setSpacing(0)

        # Header
        hdr = QWidget()
        hdr.setFixedHeight(76)
        hl = QHBoxLayout(hdr)
        hl.setContentsMargins(_PAD, 0, 16, 0)
        hl.setSpacing(12)
        hl.addWidget(_Logo())
        title_col = QVBoxLayout()
        title_col.setSpacing(3)
        title_col.setAlignment(Qt.AlignmentFlag.AlignVCenter)
        title_col.addWidget(_label("OBSPlay", 15, T.TEXT, 600))
        status = QHBoxLayout()
        status.setSpacing(6)
        self._status_dot = _StatusDot()
        self._status_lbl = _label("Waiting for OBS", 12, T.TEXT_DIM)
        status.addWidget(self._status_dot, 0, Qt.AlignmentFlag.AlignVCenter)
        status.addWidget(self._status_lbl)
        status.addStretch(1)
        title_col.addLayout(status)
        hl.addLayout(title_col, 1)
        self._menu_keys = _KeyCaps("")
        hl.addWidget(self._menu_keys)
        close = _IconButton("close", 44, "Close")
        close.clicked.connect(self.hide_menu)
        hl.addWidget(close)
        root.addWidget(hdr)

        # Body — scrolls on short screens instead of squashing the cards
        body = QWidget()
        bl = QVBoxLayout(body)
        bl.setContentsMargins(_PAD, 0, _PAD, 12)
        # 14 px between blocks; the action tiles carry _BLEED px of lift room
        # on each side, so the gaps around them are that much narrower.
        bl.setSpacing(0)

        self._replay = _ReplayCard(self._clock)
        self._replay.save_btn.clicked.connect(self._on_save_clicked)
        self._replay.hold_btn.held.connect(self._cb_rpl)
        self._replay.on_btn.clicked.connect(self._cb_rpl)
        bl.addWidget(self._replay)
        bl.addSpacing(14)

        self._record = _RecordCard(self._clock)
        self._record.btn.clicked.connect(self._cb_rec)
        bl.addWidget(self._record)
        bl.addSpacing(14 - _BLEED)

        actions = QWidget()
        al = QGridLayout(actions)
        al.setContentsMargins(0, 0, 0, 0)
        al.setHorizontalSpacing(8)
        for i, (g, text, fn) in enumerate((
                ("grid", "Gallery", lambda: self._cb_gallery()),
                ("folder", "Recordings", self._open_recordings),
                ("sliders", "Settings", self._open_settings))):
            tile = _ActionTile(g, text)
            tile.clicked.connect(fn)
            al.addWidget(tile, 0, i)
        bl.addWidget(actions)
        bl.addSpacing(14 - _BLEED)

        self._audio = _AudioCard()
        bl.addWidget(self._audio)
        bl.addSpacing(14)

        recent = QWidget()
        rl = QVBoxLayout(recent)
        rl.setContentsMargins(0, 4, 0, 0)
        rl.setSpacing(10 - _STRIP_LIFT)     # the thumbs keep lift headroom on top
        rh = QHBoxLayout()
        rh.setSpacing(14)
        self._tab_recent = _TabLabel("RECENT", active=True)
        self._tab_recent.clicked.connect(lambda: self._set_clip_filter("recent"))
        rh.addWidget(self._tab_recent)
        self._tab_starred = _TabLabel("STARRED", active=False)
        self._tab_starred.clicked.connect(lambda: self._set_clip_filter("starred"))
        rh.addWidget(self._tab_starred)
        rh.addStretch(1)
        self._all_link = _ClickLabel("All clips  →")
        self._all_link.clicked.connect(lambda: self._cb_gallery())
        rh.addWidget(self._all_link)
        rl.addLayout(rh)
        self._gallery_strip = _GalleryStrip()
        rl.addWidget(self._gallery_strip)
        bl.addWidget(recent)
        bl.addStretch(1)

        scroll = QScrollArea()
        scroll.setWidget(body)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setStyleSheet("QScrollArea, QScrollArea > QWidget > QWidget { background: transparent; }")
        root.addWidget(scroll, 1)

        # Footer
        foot = QWidget()
        fl = QVBoxLayout(foot)
        fl.setContentsMargins(_PAD, 16, _PAD, 20)
        self._library = _LibraryMeter()
        fl.addWidget(self._library)
        root.addWidget(foot)
        self._footer = foot

        self._reveal_targets = [self._replay, self._record, actions, self._audio, recent, foot]

    # ── actions ──────────────────────────────────────────────────────────────

    def _on_save_clicked(self) -> None:
        if self._replay.save_btn.state() == "busy":
            return
        self._cb_save()
        self._replay.save_btn.set_state("busy")
        # OBS normally answers within a second; never leave the button spinning
        self._save_reset.start(8000)

    def notify_replay_saved(self) -> None:
        self._replay.save_btn.set_state("done")
        self._save_reset.start(2200)

    def _open_recordings(self) -> None:
        # Menu currently has foreground (user just clicked).  Grant ASFW_ANY so
        # the explorer.exe that OBS spawns can take foreground itself —
        # otherwise it opens behind whatever was visible before the menu.
        _winapi.allow_set_foreground()
        self._cb_open_rec()
        self.hide_menu()

    def _open_settings(self) -> None:
        _winapi.allow_set_foreground()
        self.hide_menu()
        self._cb_settings()

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Escape:
            self.hide_menu()
            return
        super().keyPressEvent(event)

    # ── show / hide ──────────────────────────────────────────────────────────

    def toggle(self) -> None:
        if self._visible_target:
            self.hide_menu()
        else:
            self.show_menu()

    def _positions(self):
        g = self._get_screen().availableGeometry()
        shown  = QPoint(g.x() + g.width() - _WIDTH, g.y())
        hidden = QPoint(g.x() + g.width(),           g.y())
        return shown, hidden, g.height()

    def show_menu(self) -> None:
        if self._visible_target:
            return
        self._visible_target  = True
        self._autoclose_armed = False

        shown, hidden, h = self._positions()
        self._gallery_strip.set_max_rows(3 if h >= 1220 else (2 if h >= 920 else 1))

        # Refresh gallery strip & audio mixer with latest data before showing
        for cb in list(self._on_show_cbs):
            try:
                cb()
            except Exception as exc:
                print(f"[QuickMenu] on-show callback failed: {exc}")
        self._apply_clip_strip()

        self._end_reveal()          # re-opened mid slide-out: settle the last one
        self.setFixedHeight(h)
        self.move(hidden)
        self._refresh()
        if not self.isVisible():
            self.show()
        # Still inside this call, so nothing has been painted yet: the cards
        # get their offset and zero opacity before the first frame.
        self._start_reveal()

        # Show backdrop first (below menu in z-order), then raise menu above it.
        # The backdrop intercepts WM_SETCURSOR for the whole screen so the
        # cursor is visible everywhere, not just over the panel.
        self._backdrop.show_on(self._get_screen().geometry())
        # Focus-loss autoclose arms once the slide-in has landed.
        self._slide(hidden, shown, _IN_MS, on_done=self._arm_autoclose)
        self.raise_()  # ensure menu panel is above the backdrop
        self._cursor_extra = _winapi.force_foreground(int(self.winId()))
        self._frame.start()

    def add_on_show(self, cb) -> None:
        if cb not in self._on_show_cbs:
            self._on_show_cbs.append(cb)

    def add_on_hide(self, cb) -> None:
        if cb not in self._on_hide_cbs:
            self._on_hide_cbs.append(cb)

    def hide_menu(self, force: bool = False) -> None:
        if not self._visible_target:
            return
        self._visible_target  = False
        self._autoclose_armed = False
        self._modal_depth     = 0
        for cb in list(self._on_hide_cbs):
            try:
                cb()
            except Exception as exc:
                print(f"[QuickMenu] on-hide callback failed: {exc}")
        # A hold in progress must not finish after the menu is gone
        self._replay.hold_btn.cancel()
        self._focus_poll.stop()
        self._backdrop.dismiss()
        _winapi.restore_cursor(self._cursor_extra)
        self._cursor_extra = 0

        for w in self._linked_companions:
            if w is not None and w.isVisible():
                closer = getattr(w, "close_player", None)
                if callable(closer):
                    # Closing the overlay always takes the player with it, even
                    # mid-export: jobs keep running without the window (status
                    # capsule, gallery tile and a toast report them).  Only the
                    # *automatic* close on focus loss waits for a busy player.
                    closer(force=True)
                else:
                    w.hide()

        shown, hidden, _ = self._positions()
        self._slide(shown, hidden, _OUT_MS, on_done=self._after_hide)

    def _after_hide(self) -> None:
        if not self._visible_target:
            self._frame.stop()
            self._tick.stop()       # labels are refreshed again on show
            self._end_reveal()
            self._replay.bar.settle()
            self._audio.reset_meters()
            self.hide()

    def _slide(self, start: QPoint, end: QPoint, ms: int, on_done=None) -> None:
        if self._anim is not None:
            self._anim.stop()
            self._anim = None
        slide_in = end.x() < start.x()
        self._anim = anim.tween(
            ms, lambda p: self.move(anim.lerp_point(start, end, p)),
            QEasingCurve.Type.OutQuart if slide_in else QEasingCurve.Type.InCubic,
            on_done)

    def _start_reveal(self) -> None:
        """Cards rise 16 px into place and fade in, one after another, while
        the panel slides in (mockup `.rise .d1–.d5`)."""
        self._end_reveal()
        self._reveal = anim.rise(
            self._reveal_targets, dy=_RISE_DY, ms=_RISE_MS,
            stagger=_RISE_STAGGER, delay=_RISE_DELAY, easing=_EXPO)

    def _end_reveal(self) -> None:
        # stop() snaps every card home and drops its opacity effect — effects
        # re-render the whole subtree offscreen and must not linger.
        handle, self._reveal = self._reveal, None
        if handle is not None:
            handle.stop()

    def _arm_autoclose(self) -> None:
        if self._visible_target:
            self._autoclose_armed = True
            self._focus_poll.start()

    def _companion_active(self) -> bool:
        return any(w is not None and w.isVisible() and w.isActiveWindow()
                   for w in self._companions)

    def _any_companion_busy(self) -> bool:
        for w in self._linked_companions:
            busy = getattr(w, "is_busy", None)
            if callable(busy) and busy():
                return True
        return False

    def _autoclose_suspended(self) -> bool:
        return self._drag_active or self._modal_depth > 0

    def _poll_focus(self) -> None:
        if self._visible_target and self._autoclose_armed and not self._autoclose_suspended():
            if not self.isActiveWindow() and not self._companion_active():
                if not self._any_companion_busy():
                    self.hide_menu()

    def changeEvent(self, event) -> None:
        if (event.type() == QEvent.Type.WindowDeactivate
                and self._visible_target and self._autoclose_armed
                and not self._autoclose_suspended()
                and not self._companion_active()
                and not self._any_companion_busy()):
            self.hide_menu()
        super().changeEvent(event)

    def set_drag_active(self, active: bool) -> None:
        """Called by gallery-strip thumbs while a drag is in flight so the
        menu's focus-loss autoclose doesn't trigger mid-drag, and so the
        full-screen backdrop temporarily becomes click-through (otherwise
        every drop target reports 'blocked' because the OS hit-tests the
        backdrop above them)."""
        self._drag_active = active
        self._backdrop.set_passthrough(active)

    def set_modal_active(self, active: bool) -> None:
        """Suspend focus-loss autoclose while a popup menu (e.g. mic device
        picker or tile context menu) is open above the quick menu."""
        self._modal_depth = max(0, self._modal_depth + (1 if active else -1))

    # ── public setters ───────────────────────────────────────────────────────

    def update_monitor(self, monitor: int) -> None:
        self._monitor = monitor

    def set_gallery_handlers(self, on_open, on_play, on_changed=None) -> None:
        self._cb_gallery = on_open
        self._gallery_strip.set_callbacks(on_open, on_play, on_changed)

    def set_star_checker(self, is_starred) -> None:
        self._is_starred = is_starred or (lambda _p: False)
        self._apply_clip_strip()

    def set_audio_handlers(
        self,
        on_mute=None,
        on_volume=None,
        on_select_device=None,
        on_toggle_pin=None,
        on_restore_mic=None,
    ) -> None:
        self._audio.set_handlers(
            on_mute=on_mute,
            on_volume=on_volume,
            on_select_device=on_select_device,
            on_toggle_pin=on_toggle_pin,
            on_restore_mic=on_restore_mic,
        )

    def set_audio_inputs(self, inputs: list[dict], pinned_cfg: dict | None = None) -> None:
        self._audio.set_inputs(inputs, pinned_cfg)

    def update_audio_mute(self, input_name: str, muted: bool) -> None:
        self._audio.update_mute(input_name, muted)

    def update_audio_volume(self, input_name: str, volume_mul: float, volume_db: float) -> None:
        self._audio.update_volume(input_name, volume_mul, volume_db)

    def update_audio_levels(self, levels: dict) -> None:
        self._audio.update_levels(levels)

    def _set_clip_filter(self, mode: str) -> None:
        if mode == self._clip_filter:
            return
        self._clip_filter = mode
        self._tab_recent.set_active(mode == "recent")
        self._tab_starred.set_active(mode == "starred")
        self._apply_clip_strip()

    def _apply_clip_strip(self) -> None:
        starred = [
            v for v in self._all_videos
            if not v.get("pending") and self._is_starred(v.get("path", ""))
        ]
        self._tab_starred.set_text(f"STARRED · {len(starred)}" if starred else "STARRED")
        if self._clip_filter == "starred":
            self._gallery_strip.set_videos(starred, empty_text="No starred clips yet")
        else:
            self._gallery_strip.set_videos(self._all_videos, empty_text="")

    def update_gallery_videos(self, videos: list) -> None:
        self._all_videos = list(videos or [])
        self._apply_clip_strip()
        real = [v for v in self._all_videos if not v.get("pending")]
        self._all_link.setText(f"All {len(real)} clips  →" if real else "Gallery  →")
        clips = sum(int(v.get("size_bytes", 0) or 0) for v in real)
        free, drive = 0, ""
        if real:
            path = real[0].get("path", "")
            drive = os.path.splitdrive(path)[0] or os.path.dirname(path)
            try:
                free = shutil.disk_usage(os.path.dirname(path) or path).free
            except OSError:
                free = 0
        self._library.set_values(clips, free, drive)

    def add_companion(self, win) -> None:
        """Windows that should keep the quick menu alive when focused."""
        self._companions.append(win)

    def add_linked_companion(self, win) -> None:
        """Like add_companion, but also gets hidden when the menu closes."""
        self._companions.append(win)
        self._linked_companions.append(win)

    def update_hotkey_hint(self, s: str) -> None:
        self._menu_keys.set_keys(s)

    def set_action_hotkeys(self, save_replay: str, toggle_recording: str) -> None:
        self._replay.save_btn.set_hotkey(save_replay)
        self._record.btn.set_hotkey(toggle_recording)

    def set_replay_length(self, seconds: float) -> None:
        self._replay_max = float(seconds or 300)
        self._refresh_live()

    def set_connected(self, connected: bool) -> None:
        self._connected = connected
        self._status_dot.set_on(connected)
        self._status_lbl.setText("OBS connected · profile OBSPlay" if connected
                                 else "Waiting for OBS")
        self._audio.set_connected(connected)

    # ── state ────────────────────────────────────────────────────────────────

    def set_state(
        self,
        rec_active: bool, rec_paused: bool, rpl_active: bool,
        rec_start: float | None, rec_accum: float,
        rpl_start: float | None = None,
    ) -> None:
        if rpl_active and not self._rpl_active:
            self._replay.save_btn.set_state("idle")
        if not rpl_active:
            # The buffer stopped some other way (hotkey, OBS itself) — a hold
            # in progress is now about something that already happened.
            self._replay.hold_btn.cancel()
        self._rec_active = rec_active
        self._rec_paused = rec_paused
        self._rpl_active = rpl_active
        self._rec_start  = rec_start
        self._rec_accum  = rec_accum
        self._rpl_start  = rpl_start
        self._refresh()

    def _buffer_kept(self) -> float:
        if not self._rpl_active:
            return 0.0
        if self._rpl_start is None:
            return self._replay_max     # started before we connected: assume full
        return min(self._replay_max, max(0.0, time.time() - self._rpl_start))

    def _rec_elapsed(self) -> float:
        if not self._rec_active:
            return 0.0
        if self._rec_paused or not self._rec_start:
            return self._rec_accum
        return self._rec_accum + (time.time() - self._rec_start)

    def _refresh(self) -> None:
        self._refresh_live()
        live = (self._rec_active and not self._rec_paused) or (
            self._rpl_active and self._buffer_kept() < self._replay_max)
        # the 1 s label tick only matters while someone can see the labels
        if live and self._visible_target and not self._tick.isActive():
            self._tick.start()

    def _refresh_live(self) -> None:
        # Transitions only while the menu is open; hidden, state just snaps.
        animate = self._visible_target
        self._replay.set_values(self._rpl_active, self._buffer_kept(),
                                self._replay_max, animate)
        self._record.set_values(self._rec_active, self._rec_paused,
                                self._rec_elapsed(), animate)
        idle = not (self._rec_active and not self._rec_paused) and not (
            self._rpl_active and self._buffer_kept() < self._replay_max)
        if idle:
            self._tick.stop()

    def _on_frame(self) -> None:
        if self._rpl_active:
            self._replay.bar.update()
            self._replay.chip.update()
        if self._rec_active and not self._rec_paused:
            self._record.dot.update()
        self._audio.tick_meters()

    # ── paint ────────────────────────────────────────────────────────────────

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.fillRect(self.rect(), T.qc(T.PANEL, T.PANEL_ALPHA))
        p.fillRect(QRectF(0, 0, 1, self.height()), T.white(20))
        if hasattr(self, "_footer"):
            y = self._footer.geometry().top()
            p.fillRect(QRectF(_PAD, y, self.width() - 2 * _PAD, 1), T.white(18))
        p.end()
