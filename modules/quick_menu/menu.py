"""
QuickMenuWidget — full-height side panel, the overlay's front door.

Slides in from the right edge over a dimmed screen.  Top to bottom: the
Instant Replay card (what Save will keep, Save, hold-to-disable), the record
card, quick actions, the three most recent clips and the library meter.
"""
from __future__ import annotations

import ctypes
import math
import os
import shutil
import time

from PyQt6.QtCore import (
    Qt, QEasingCurve, QTimer, QPoint, QRect, QSize,
    QEvent, QRectF, QElapsedTimer, pyqtSignal,
)
from PyQt6.QtGui import (
    QPainter, QColor, QBrush, QPen, QPainterPath, QFont, QFontMetrics, QPixmap,
)
from PyQt6.QtWidgets import (
    QApplication, QFrame, QGridLayout, QHBoxLayout,
    QLabel, QScrollArea, QSizePolicy, QVBoxLayout, QWidget,
)

from modules.gallery import scanner as _scanner
from modules.gallery import thumbnailer as _thumbnailer
from modules.gallery.dnd import drag_threshold, start_video_drag
from modules.gallery.panel import (
    _draw_image_glyph, _draw_preview_selection, show_tile_context_menu,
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

_GWL_EXSTYLE        = -20
_WS_EX_LAYERED      = 0x00080000
_WS_EX_TOOLWINDOW   = 0x00000080
_WS_EX_NOACTIVATE   = 0x08000000
_WS_EX_TRANSPARENT  = 0x00000020


def _apply_flags(hwnd: int) -> None:
    try:
        ex = ctypes.windll.user32.GetWindowLongW(hwnd, _GWL_EXSTYLE)
        ex |= _WS_EX_LAYERED | _WS_EX_TOOLWINDOW
        ctypes.windll.user32.SetWindowLongW(hwnd, _GWL_EXSTYLE, ex)
    except Exception:
        pass


_IDC_ARROW = 32512  # standard arrow cursor resource ID


def _force_foreground(hwnd: int) -> int:
    """Bring hwnd to foreground and force cursor visible.

    Games call ShowCursor(False) N times (count goes to -N).  A single
    ShowCursor(True) only brings it to -(N-1), leaving the cursor hidden.
    We loop until the count is non-negative and return the number of extra
    increments so they can be undone when the menu closes.
    """
    extra = 0
    try:
        u = ctypes.windll.user32
        VK_MENU, KEYEVENTF_KEYUP = 0x12, 0x0002
        u.keybd_event(VK_MENU, 0, 0, 0)
        u.SetForegroundWindow(hwnd)
        u.keybd_event(VK_MENU, 0, KEYEVENTF_KEYUP, 0)
        while u.ShowCursor(True) < 0:
            extra += 1
        # Set an explicit arrow shape — games often left SetCursor(NULL) as last call.
        u.SetCursor(u.LoadCursorW(None, _IDC_ARROW))
    except Exception:
        pass
    return extra


def _restore_cursor(extra: int) -> None:
    """Undo the extra ShowCursor(True) calls made when the menu was opened."""
    if extra <= 0:
        return
    try:
        u = ctypes.windll.user32
        for _ in range(extra):
            u.ShowCursor(False)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Compress progress arc helper (shared by strip thumbs and panel tiles)
# ---------------------------------------------------------------------------

def _draw_compress_arc(p: "QPainter", w: int, h: int, pct: int,
                       radius: float = 10) -> None:
    cx, cy, r = w / 2, h / 2, 15.0
    p.setBrush(QBrush(QColor(12, 14, 17, 205)))
    p.setPen(Qt.PenStyle.NoPen)
    p.drawRoundedRect(QRectF(0, 0, w, h), radius, radius)
    ring = QRectF(cx - r - 18, cy - r, r * 2, r * 2)
    p.setPen(QPen(T.white(26), 3, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.drawEllipse(ring)
    if pct > 0:
        p.setPen(QPen(T.qc(T.LIME), 3, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawArc(ring, 90 * 16, -int(pct / 100 * 360 * 16))
    p.setFont(T.font(12, _W.Medium, mono=True))
    p.setPen(T.qc(T.LIME))
    label = f"{pct}%" if pct >= 0 else "…"
    p.drawText(QRectF(ring.right() + 8, 0, w - ring.right() - 8, h),
               Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, label)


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
    """Lime button.  ``busy`` runs a sweep across it; ``done`` shows a tick."""

    _POP_MS = 500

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
        # "done" tick pop: scale .6 -> 1.12 -> 1 with a fade-in (mockup @pop)
        self._pop_t = 1.0
        self._pop_tw = None
        self._pop_curve = QEasingCurve(_EXPO)

    def set_hotkey(self, hotkey: str) -> None:
        self._keys.set(hotkey)
        self.update()

    def set_texts(self, busy: str, done: str) -> None:
        self._busy_text, self._done_text = busy, done

    def set_state(self, state: str) -> None:
        prev, self._state = self._state, state
        if state == "busy":
            self._t0 = time.monotonic()
            if self.isVisible():
                self._sweep.start()
        else:
            self._sweep.stop()
        if self._pop_tw is not None:
            self._pop_tw.stop()
            self._pop_tw = None
        self._pop_t = 1.0
        if state == "done" and prev != "done" and self.isVisible():
            self._pop_t = 0.0

            def step(t: float) -> None:
                self._pop_t = t
                self.update()
            self._pop_tw = anim.tween(self._POP_MS, step, QEasingCurve.Type.Linear)
        self.update()

    def state(self) -> str:
        return self._state

    # The sweep is per-frame work: only while the button is on screen.
    def showEvent(self, _) -> None:
        if self._state == "busy":
            self._sweep.start()

    def hideEvent(self, e) -> None:
        super().hideEvent(e)
        self._sweep.stop()
        if self._pop_tw is not None:
            self._pop_tw.stop()
            self._pop_tw = None
        self._pop_t = 1.0

    def _keys_shown(self) -> bool:
        return self._state == "idle" and bool(self._keys.keys)

    def _pop(self) -> tuple[float, float]:
        """(scale, opacity) of the done tick."""
        t = self._pop_t
        if t >= 1.0:
            return 1.0, 1.0
        if t < 0.6:
            k = self._pop_curve.valueForProgress(t / 0.6)
            return 0.6 + 0.52 * k, k
        k = self._pop_curve.valueForProgress((t - 0.6) / 0.4)
        return 1.12 - 0.12 * k, 1.0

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

        if self._state == "busy":
            p.save()
            p.setClipPath(path)
            span = r.width() * 0.28
            t = ((time.monotonic() - self._t0) / 0.9) % 1.0
            x = -span + t * (r.width() + span * 2)
            p.fillRect(QRectF(x, r.top(), span, r.height()), QColor(255, 255, 255, 95))
            p.restore()

        p.setFont(self._font)
        p.setPen(T.qc(T.ON_LIME))
        fm = QFontMetrics(self._font)
        if self._state == "idle":
            tw = fm.horizontalAdvance(self._text)
            kw = self._keys.width + 10 if self._keys_shown() else 0
            x0 = (r.width() - tw - kw) / 2
            p.drawText(QRectF(x0, r.top(), tw + 2, r.height()),
                       Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                       self._text)
            if kw:
                self._keys.paint(p, int(x0 + tw + 10),
                                 int(r.top() + (r.height() - _Keys.H) // 2))
        elif self._state == "busy":
            p.drawText(r, Qt.AlignmentFlag.AlignCenter, self._busy_text)
        else:
            tw = fm.horizontalAdvance(self._done_text)
            x0 = (r.width() - tw - 26) / 2
            tick = QRectF(x0, r.top() + (r.height() - 18) / 2, 18, 18)
            s, a = self._pop()
            p.save()
            if s != 1.0 or a != 1.0:
                c = tick.center()
                p.translate(c)
                p.scale(s, s)
                p.translate(-c)
                p.setOpacity(a)
            glyphs.draw(p, "check", tick, T.qc(T.ON_LIME), 2.6)
            p.restore()
            p.drawText(QRectF(x0 + 26, r.top(), tw + 2, r.height()),
                       Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                       self._done_text)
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
_STRIP_N       = 3   # visible thumbnails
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
        fn = getattr(_thumbnailer, "request_scrub_frames", None)
        if fn is None:
            return
        fn(path, _STRIP_SCRUB_N,
           lambda p, frames: self.frames_arrived.emit(p, frames))

    def _on_frames(self, path: str, frames) -> None:
        if not self._video or self._video.get("path", "") != path:
            return                      # tile was reassigned while ffmpeg ran
        self._frames     = list(frames or [])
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


class _GalleryStrip(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self._on_open: callable = lambda: None
        self._on_play: callable = lambda v: None
        self._on_changed: callable = lambda action, v, new_path: None
        self._videos:  list[dict] = []
        self._preview_path: str | None = None

        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(_STRIP_GAP)

        self._thumbs: list[_StripThumb] = []
        self._captions: list[QLabel] = []
        for _ in range(_STRIP_N):
            cell = QVBoxLayout()
            # 7 px under the thumb at rest; the thumb widget's extra height
            # is headroom above it for the hover lift.
            cell.setSpacing(7)
            t = _StripThumb(self._play, self._changed)
            cap = _label("", 12, T.TEXT, 500)
            cap.setFixedWidth(_STRIP_THUMB_W)
            cell.addWidget(t)
            cell.addWidget(cap)
            lay.addLayout(cell)
            self._thumbs.append(t)
            self._captions.append(cap)
        lay.addStretch(1)
        self._refresh()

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

    def set_videos(self, videos: list[dict]) -> None:
        self._videos = videos
        self._refresh()
        # Clear compress flags on reassigned thumbs; GalleryModule re-applies if needed
        for t in self._thumbs:
            t._compressing  = False
            t._compress_pct = -1

    def _play(self, video: dict) -> None:
        self._on_play(video)

    def _refresh(self) -> None:
        for i, t in enumerate(self._thumbs):
            v = self._videos[i] if i < len(self._videos) else None
            t.set_video(v)
            cap = self._captions[i]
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

    def refresh_thumbs(self) -> None:
        for t in self._thumbs:
            t.update()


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
        lay.addSpacing(10 - _BLEED)

        self._hint = _label("", 12, T.TEXT_FAINT, extra="line-height: 140%;")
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
        self._hint.setText(
            "Disabling throws the buffer away, so it needs a 1-second hold."
            if active else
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

        recent = QWidget()
        rl = QVBoxLayout(recent)
        rl.setContentsMargins(0, 4, 0, 0)
        rl.setSpacing(10 - _STRIP_LIFT)     # the thumbs keep lift headroom on top
        rh = QHBoxLayout()
        rh.addWidget(_label("RECENT", 12, T.TEXT_DIM, 600, extra="letter-spacing: 1px;"))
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

        self._reveal_targets = [self._replay, self._record, actions, recent, foot]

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
        try:
            ctypes.windll.user32.AllowSetForegroundWindow(0xFFFFFFFF)
        except Exception:
            pass
        self._cb_open_rec()
        self.hide_menu()

    def _open_settings(self) -> None:
        try:
            ctypes.windll.user32.AllowSetForegroundWindow(0xFFFFFFFF)
        except Exception:
            pass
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

        # Refresh gallery strip with latest data before showing
        cb = getattr(self, "_on_show_cb", None)
        if cb:
            cb()

        shown, hidden, h = self._positions()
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
        self._slide(hidden, shown, _IN_MS)
        self.raise_()  # ensure menu panel is above the backdrop
        self._cursor_extra = _force_foreground(int(self.winId()))
        self._frame.start()
        QTimer.singleShot(_IN_MS + 50, self._arm_autoclose)

    def set_on_show(self, cb) -> None:
        self._on_show_cb = cb

    def hide_menu(self, force: bool = False) -> None:
        if not self._visible_target:
            return
        self._visible_target  = False
        self._autoclose_armed = False
        # A hold in progress must not finish after the menu is gone
        self._replay.hold_btn.cancel()
        self._focus_poll.stop()
        self._backdrop.dismiss()
        _restore_cursor(self._cursor_extra)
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
        # anim.rise reads the laid-out positions: flush every pending layout
        # first (show() and _refresh() may just have invalidated some), or a
        # late relayout would hand the cards a different home mid-flight.
        for _ in range(3):
            QApplication.sendPostedEvents(None, QEvent.Type.LayoutRequest)
            self.layout().activate()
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

    def _poll_focus(self) -> None:
        if self._visible_target and self._autoclose_armed and not self._drag_active:
            if not self.isActiveWindow() and not self._companion_active():
                if not self._any_companion_busy():
                    self.hide_menu()

    def changeEvent(self, event) -> None:
        if (event.type() == QEvent.Type.WindowDeactivate
                and self._visible_target and self._autoclose_armed
                and not self._drag_active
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

    # ── public setters ───────────────────────────────────────────────────────

    def update_monitor(self, monitor: int) -> None:
        self._monitor = monitor

    def set_gallery_handlers(self, on_open, on_play, on_changed=None) -> None:
        self._cb_gallery = on_open
        self._gallery_strip.set_callbacks(on_open, on_play, on_changed)

    def update_gallery_videos(self, videos: list) -> None:
        self._gallery_strip.set_videos(videos[:_STRIP_N])
        real = [v for v in videos if not v.get("pending")]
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

    # ── paint ────────────────────────────────────────────────────────────────

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.fillRect(self.rect(), T.qc(T.PANEL, T.PANEL_ALPHA))
        p.fillRect(QRectF(0, 0, 1, self.height()), T.white(20))
        if hasattr(self, "_footer"):
            y = self._footer.geometry().top()
            p.fillRect(QRectF(_PAD, y, self.width() - 2 * _PAD, 1), T.white(18))
        p.end()
