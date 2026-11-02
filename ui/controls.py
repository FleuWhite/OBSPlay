"""Painted controls for the settings window and the wizard.

Plain QCheckBox / QComboBox / QSpinBox did these badly: hotkeys typed as free
text, corners as raw keys like "top-right", monitors as a bare 0–15 number,
on/off as a tick box.  Everything here is painted from ui.tokens and animated
through ui.anim, so it moves at the monitor's rate like the overlays do.

- ``HotkeyEdit``   — keycaps; click to listen, Esc cancels, Backspace clears;
- ``Switch``       — 44×26 pill switch with an eased knob;
- ``Segmented``    — a row of options with a sliding selection pill;
- ``Card``         — the rounded settings card with a title and subtitle;
- ``ScreenPicker`` — one proportional tile per monitor, four corners inside
  the selected one and a looping mini toast in the chosen corner;
- ``Disclosure``   — a collapsed "Advanced" section.
"""
from __future__ import annotations

import math
import time

from PyQt6.QtCore import QEasingCurve, QEvent, QPointF, QRectF, QSize, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QFontMetrics, QPainter, QPen
from PyQt6.QtWidgets import (
    QAbstractButton, QApplication, QLabel, QSizePolicy, QVBoxLayout, QWidget,
)

from core import hotkeys as _hk
from ui import anim, glyphs
from ui import tokens as T

# virtual-key -> config name, built from the parser's own tables so anything
# captured here is something core.hotkeys can register.
_VK_NAMES: dict[int, str] = {}
for _table in (_hk._VK_LETTERS, _hk._VK_DIGITS, _hk._VK_SPECIAL):
    for _name, _vk in _table.items():
        # prefer the short spelling ("del" over "delete")
        if _vk not in _VK_NAMES or len(_name) < len(_VK_NAMES[_vk]):
            _VK_NAMES[_vk] = _name
_MOD_VKS = {0x10, 0x11, 0x12, 0x5B, 0x5C, 0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5}

# cubic-bezier(.16,1,.3,1) from the mockups ~ OutQuart
_EASE = QEasingCurve.Type.OutQuart


def _caps(hotkey: str) -> list[str]:
    names = {"ctrl": "Ctrl", "alt": "Alt", "shift": "Shift", "win": "Win",
             "space": "Space", "esc": "Esc", "del": "Del", "ins": "Ins",
             "pgup": "PgUp", "pgdn": "PgDn", "prtsc": "PrtSc", "home": "Home", "end": "End"}
    return [names.get(p, p.upper()) for p in (hotkey or "").split("+") if p]


def mix(a: QColor, b: QColor, t: float) -> QColor:
    t = max(0.0, min(1.0, t))
    return QColor(round(a.red() + (b.red() - a.red()) * t),
                  round(a.green() + (b.green() - a.green()) * t),
                  round(a.blue() + (b.blue() - a.blue()) * t),
                  round(a.alpha() + (b.alpha() - a.alpha()) * t))


def draw_keycap(p: QPainter, cap: str, x: float, cy: float, lime: bool = False) -> float:
    """The mockup's ``.kbd``: 26 px tall, radius 7, #22262C, a 1 px border
    that is 2 px at the bottom, mono 12 px.  Returns the cap's width."""
    font = T.font(12, mono=True)
    fm = QFontMetrics(font)
    w = fm.horizontalAdvance(cap) + 16
    kr = QRectF(x, cy - 13, w, 26)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(T.qc(T.LIME, 102) if lime else T.white(31))
    p.drawRoundedRect(kr, 7, 7)
    p.setBrush(T.qc(T.KEYCAP))
    p.drawRoundedRect(kr.adjusted(1, 1, -1, -2), 6, 6)
    p.setPen(T.qc(T.TEXT))
    p.setFont(font)
    p.drawText(kr.adjusted(0, 0, 0, -1), Qt.AlignmentFlag.AlignCenter, cap)
    return w


def keycaps_width(caps: list[str]) -> float:
    fm = QFontMetrics(T.font(12, mono=True))
    return sum(fm.horizontalAdvance(c) + 16 for c in caps) + 5 * max(0, len(caps) - 1)


# ── HotkeyEdit ──────────────────────────────────────────────────────────────

class HotkeyEdit(QAbstractButton):
    """Keycaps; click, then press the shortcut.  Esc cancels, Backspace clears.

    Keys are read by virtual-key code, so the result is the same on any
    keyboard layout (a Russian layout still records "ctrl+shift+z").

    While listening the button glows like the mockup's ``.listening``: a 1 px
    lime outline plus a soft ring that breathes 4 → 8 px over 1.6 s, then
    "Press a key" and a blinking caret.  The ring is painted inside the
    widget, so it keeps a ``_M`` px margin around the visible button.
    """

    changed = pyqtSignal(str)
    listening = pyqtSignal(bool)
    _PULSE_S = 1.6
    _M = 7                  # room for the ring
    _H = 38                 # visible button height

    def __init__(self, hotkey: str = "", allow_empty: bool = True, parent=None) -> None:
        super().__init__(parent)
        self._value = hotkey or ""
        self._allow_empty = allow_empty
        self._listening = False
        self._mods: list[str] = []
        self._hover = anim.Hover(self, ms=200)
        # Display-rate repaint while listening; the glow is a function of
        # elapsed time, so its speed does not depend on the frame rate.
        self._pulse = anim.precise_timer(self)
        self._pulse.timeout.connect(self.update)
        self._pulse_t0 = 0.0
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setFixedHeight(self._H + 2 * self._M)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.clicked.connect(self._start)
        self._sync()

    # QLineEdit-compatible surface for the settings code
    def text(self) -> str:
        return self._value

    def setText(self, value: str) -> None:
        self._value = value or ""
        self._sync()

    def is_listening(self) -> bool:
        return self._listening

    def _sync(self) -> None:
        self.setAccessibleName(
            "Recording a new shortcut" if self._listening
            else f"Shortcut {' '.join(_caps(self._value)) or 'not set'}, click to change")
        if self._listening:
            fm = QFontMetrics(T.font(12.5))
            mods = _caps("+".join(self._mods))
            w = 24 + (keycaps_width(mods) + 6 if mods else 0) \
                + fm.horizontalAdvance("Press a key") + 6
        elif self._value:
            w = keycaps_width(_caps(self._value)) + 12
        else:
            w = QFontMetrics(T.font(12.5)).horizontalAdvance("Not set") + 28
        self.setFixedWidth(round(max(64, w)) + 2 * self._M)
        self.update()

    def _start(self) -> None:
        if self._listening:
            return
        self._listening = True
        self._mods = []
        self._pulse_t0 = time.perf_counter()
        self._pulse.start()
        self.setFocus(Qt.FocusReason.OtherFocusReason)
        self._sync()
        self.listening.emit(True)

    def cancel(self) -> None:
        if self._listening:
            self._stop()

    def _stop(self) -> None:
        self._listening = False
        self._mods = []
        self._pulse.stop()
        self._sync()
        self.listening.emit(False)

    def focusOutEvent(self, e) -> None:
        if self._listening:
            self._stop()
        super().focusOutEvent(e)

    def enterEvent(self, e) -> None:
        self._hover.to(1.0)
        super().enterEvent(e)

    def leaveEvent(self, e) -> None:
        self._hover.to(0.0)
        super().leaveEvent(e)

    def hideEvent(self, e) -> None:
        if self._listening:
            self._stop()
        super().hideEvent(e)

    def keyPressEvent(self, e) -> None:
        if not self._listening:
            if e.key() in (Qt.Key.Key_Space, Qt.Key.Key_Return, Qt.Key.Key_Enter):
                self._start()
                return
            super().keyPressEvent(e)
            return
        vk = e.nativeVirtualKey()
        mods = []
        m = e.modifiers()
        if m & Qt.KeyboardModifier.ControlModifier:
            mods.append("ctrl")
        if m & Qt.KeyboardModifier.AltModifier:
            mods.append("alt")
        if m & Qt.KeyboardModifier.ShiftModifier:
            mods.append("shift")
        if m & Qt.KeyboardModifier.MetaModifier:
            mods.append("win")
        if vk in _MOD_VKS or e.key() in (Qt.Key.Key_Control, Qt.Key.Key_Alt,
                                         Qt.Key.Key_Shift, Qt.Key.Key_Meta):
            self._mods = mods
            self._sync()
            return
        if e.key() == Qt.Key.Key_Escape and not mods:
            self._stop()
            return
        if e.key() == Qt.Key.Key_Backspace and not mods:
            if self._allow_empty and self._value:
                self._value = ""
                self._stop()
                self.changed.emit("")
            else:
                self._stop()
            return
        name = _VK_NAMES.get(vk)
        if name is None:
            return                      # a key core.hotkeys cannot register
        if not mods and not name.startswith("f"):
            return                      # a bare letter would fire while typing
        value = "+".join(mods + [name])
        changed = value != self._value
        self._value = value
        self._stop()
        if changed:
            self.changed.emit(value)

    def keyReleaseEvent(self, e) -> None:
        if self._listening:
            m = e.modifiers()
            self._mods = [n for n, f in (("ctrl", Qt.KeyboardModifier.ControlModifier),
                                         ("alt", Qt.KeyboardModifier.AltModifier),
                                         ("shift", Qt.KeyboardModifier.ShiftModifier),
                                         ("win", Qt.KeyboardModifier.MetaModifier)) if m & f]
            self._sync()
        super().keyReleaseEvent(e)

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        M = self._M
        r = QRectF(self.rect()).adjusted(M, M, -M, -M)
        cy = r.center().y()
        if self._listening:
            elapsed = time.perf_counter() - self._pulse_t0
            s = 0.5 - 0.5 * math.cos(elapsed / self._PULSE_S * 2 * math.pi)  # 0..1..0
            ring = 4 + 4 * s
            alpha = 0.2 + (0.04 - 0.2) * s
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(T.qc(T.LIME, round(255 * alpha)), ring))
            p.drawRoundedRect(r.adjusted(-ring / 2, -ring / 2, ring / 2, ring / 2),
                              10 + ring / 2, 10 + ring / 2)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(T.qc(T.LIME, 15))
            p.drawRoundedRect(r, 10, 10)
            p.setPen(QPen(T.qc(T.LIME), 1))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRoundedRect(r.adjusted(0.5, 0.5, -0.5, -0.5), 10, 10)
            x = r.left() + 12
            for cap in _caps("+".join(self._mods)):
                x += draw_keycap(p, cap, x, cy, lime=True) + 5
            if self._mods:
                x += 1
            font = T.font(12.5)
            p.setFont(font)
            p.setPen(T.qc(T.LIME))
            tw = QFontMetrics(font).horizontalAdvance("Press a key")
            p.drawText(QRectF(x, r.top(), tw + 2, r.height()),
                       Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                       "Press a key")
            if elapsed % 1.0 < 0.5:                        # caret: 1 s, steps(1)
                p.fillRect(QRectF(x + tw + 3, cy - 8, 1, 16), T.qc(T.LIME))
        else:
            h = max(self._hover.v, 1.0 if self.hasFocus() else 0.0)
            if h > 0:
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(T.white(round(14 * h)))
                p.drawRoundedRect(r, 10, 10)
            caps = _caps(self._value)
            if not caps:
                p.setFont(T.font(12.5))
                p.setPen(QPen(T.white(40), 1, Qt.PenStyle.DashLine))
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawRoundedRect(r.adjusted(6.5, 6.5, -6.5, -6.5), 7, 7)
                p.setPen(T.qc(T.TEXT_FAINT))
                p.drawText(r, Qt.AlignmentFlag.AlignCenter, "Not set")
            x = r.left() + 6
            for cap in caps:
                x += draw_keycap(p, cap, x, cy) + 5
        p.end()


# ── Switch ──────────────────────────────────────────────────────────────────

class Switch(QAbstractButton):
    """44×26 pill switch: lime when on, the knob eases across."""

    def __init__(self, checked: bool = False, parent=None) -> None:
        super().__init__(parent)
        self._pos = anim.Hover(self, ms=260, easing=_EASE)
        self._hover = anim.Hover(self, ms=160)
        self._kb_focus = False
        self.setCheckable(True)
        self.setChecked(bool(checked))
        self._pos.set(1.0 if checked else 0.0)
        self.toggled.connect(lambda on: self._pos.to(1.0 if on else 0.0))
        self.setFixedSize(44, 26)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    def sizeHint(self) -> QSize:
        return QSize(44, 26)

    def enterEvent(self, e) -> None:
        self._hover.to(1.0)
        super().enterEvent(e)

    def leaveEvent(self, e) -> None:
        self._hover.to(0.0)
        super().leaveEvent(e)

    def focusInEvent(self, e) -> None:
        self._kb_focus = e.reason() in (Qt.FocusReason.TabFocusReason,
                                        Qt.FocusReason.BacktabFocusReason)
        super().focusInEvent(e)

    def focusOutEvent(self, e) -> None:
        self._kb_focus = False
        super().focusOutEvent(e)

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        v, h = self._pos.v, self._hover.v
        r = QRectF(self.rect())
        off = T.white(round(31 + 14 * h))
        on = T.qc(T.LIME_HOVER) if h > 0.5 else T.qc(T.LIME)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(mix(off, on, v))
        p.drawRoundedRect(r, 13, 13)
        if self._kb_focus:
            p.setPen(QPen(T.qc(T.LIME, 150), 1.5))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRoundedRect(r.adjusted(0.75, 0.75, -0.75, -0.75), 12.25, 12.25)
            p.setPen(Qt.PenStyle.NoPen)
        x = 3 + v * (r.width() - 6 - 20)
        p.setBrush(mix(T.qc(T.TEXT_2), T.qc(T.ON_LIME), v))
        p.drawEllipse(QRectF(x, 3, 20, 20))
        p.end()


# ── Segmented ───────────────────────────────────────────────────────────────

class Segmented(QWidget):
    """A row of options with one selection pill that slides between them.

    ``options`` is an iterable of ``(value, label)``.  ``changed`` carries the
    new value.  ``value()`` / ``currentData()`` read it back.
    """

    changed = pyqtSignal(object)
    _PAD, _H = 3, 32

    def __init__(self, options, value=None, parent=None) -> None:
        super().__init__(parent)
        self._opts = [tuple(o) for o in options]
        values = [o[0] for o in self._opts]
        self._idx = values.index(value) if value in values else 0
        self._pill = float(self._idx)
        self._tw = None
        self._hot = -1
        self._hot_v = anim.Hover(self, ms=160)
        self._kb_focus = False
        fm = QFontMetrics(T.font(12.5))
        self._w = [fm.horizontalAdvance(label) + 24 for _v, label in self._opts]
        self._x = []
        x = self._PAD
        for w in self._w:
            self._x.append(x)
            x += w
        self.setFixedSize(x + self._PAD, self._H + 2 * self._PAD)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._sync_name()

    def value(self):
        return self._opts[self._idx][0]

    currentData = value

    def labels(self) -> list[str]:
        return [label for _v, label in self._opts]

    def setValue(self, value, animate: bool = False) -> None:
        values = [o[0] for o in self._opts]
        if value in values:
            self._select(values.index(value), emit=False, animate=animate)

    def _sync_name(self) -> None:
        self.setAccessibleName(f"{self._opts[self._idx][1]} selected")

    def _rect(self, i: int) -> QRectF:
        return QRectF(self._x[i], self._PAD, self._w[i], self._H)

    def _select(self, i: int, emit: bool = True, animate: bool = True) -> None:
        if i == self._idx:
            return
        self._idx = i
        self._sync_name()
        if self._tw is not None:
            self._tw.stop()
        if animate and self.isVisible():
            start = self._pill

            def step(p: float) -> None:
                self._pill = anim.lerp(start, float(i), p)
                self.update()
            self._tw = anim.tween(300, step, _EASE)
        else:
            self._pill = float(i)
            self.update()
        if emit:
            self.changed.emit(self.value())

    def _hit(self, pos) -> int:
        for i in range(len(self._opts)):
            if self._rect(i).contains(pos):
                return i
        return -1

    def mouseMoveEvent(self, e) -> None:
        hot = self._hit(e.position())
        if hot != self._hot:
            self._hot = hot
            self._hot_v.set(0.0)
            self._hot_v.to(1.0 if hot >= 0 else 0.0)

    def leaveEvent(self, _) -> None:
        self._hot_v.to(0.0)

    def mouseReleaseEvent(self, e) -> None:
        i = self._hit(e.position())
        if i >= 0:
            self._select(i)

    def focusInEvent(self, e) -> None:
        self._kb_focus = e.reason() in (Qt.FocusReason.TabFocusReason,
                                        Qt.FocusReason.BacktabFocusReason)
        self.update()
        super().focusInEvent(e)

    def focusOutEvent(self, e) -> None:
        self._kb_focus = False
        self.update()
        super().focusOutEvent(e)

    def keyPressEvent(self, e) -> None:
        if e.key() == Qt.Key.Key_Left and self._idx > 0:
            self._kb_focus = True
            self._select(self._idx - 1)
        elif e.key() == Qt.Key.Key_Right and self._idx < len(self._opts) - 1:
            self._kb_focus = True
            self._select(self._idx + 1)
        else:
            super().keyPressEvent(e)

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(T.white(13))
        p.drawRoundedRect(QRectF(self.rect()), 10, 10)
        if 0 <= self._hot < len(self._opts) and self._hot != self._idx and self._hot_v.v > 0:
            p.setBrush(T.white(round(10 * self._hot_v.v)))
            p.drawRoundedRect(self._rect(self._hot), 7, 7)
        # the pill, interpolated between the two neighbouring slots
        lo = max(0, min(len(self._opts) - 1, math.floor(self._pill)))
        hi = min(len(self._opts) - 1, lo + 1)
        f = self._pill - lo
        a, b = self._rect(lo), self._rect(hi)
        pill = QRectF(anim.lerp(a.left(), b.left(), f), a.top(),
                      anim.lerp(a.width(), b.width(), f), a.height())
        p.setBrush(T.white(31))
        p.drawRoundedRect(pill, 7, 7)
        if self._kb_focus and self.hasFocus():
            p.setPen(QPen(T.qc(T.LIME, 150), 1.2))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRoundedRect(pill.adjusted(0.6, 0.6, -0.6, -0.6), 7, 7)
        p.setFont(T.font(12.5))
        dim, full = T.qc(T.TEXT_DIM), T.qc(T.TEXT)
        for i, (_v, label) in enumerate(self._opts):
            k = max(0.0, 1.0 - abs(self._pill - i))
            if i == self._hot:
                k = max(k, 0.6 * self._hot_v.v)
            p.setPen(mix(dim, full, k))
            p.drawText(self._rect(i), Qt.AlignmentFlag.AlignCenter, label)
        p.end()


# ── Card ────────────────────────────────────────────────────────────────────

def label(text: str, px: int = 13, weight: int = 400, color: str = T.TEXT,
          mono: bool = False, wrap: bool = False) -> QLabel:
    """A QLabel with its own font/colour stylesheet.  Integer px only: Qt's
    stylesheet parser silently drops fractional pixel sizes."""
    lab = QLabel(text)
    lab.setStyleSheet(f"{T.css_font(int(px), weight, mono)} color: {color}; background: transparent;")
    lab.setWordWrap(wrap)
    return lab


class Card(QWidget):
    """Rounded #16191E card, 1 px hairline, 20 px padding; title 15 px
    semibold and a 12.5 px dim subtitle.  Add content with ``add()``; each
    piece may carry search text, which the settings window filters on."""

    def __init__(self, title: str, subtitle: str = "", keywords: str = "",
                 parent=None) -> None:
        super().__init__(parent)
        self.title = title
        self.search_text = " ".join((title, subtitle, keywords)).lower()
        self.entries: list[tuple[QWidget, str]] = []
        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 20, 20, 20)
        lay.setSpacing(0)
        self._title = label(title, 15, 600)
        lay.addWidget(self._title)
        if subtitle:
            self._sub = label(subtitle, 13, 400, T.TEXT_DIM, wrap=True)
            lay.addSpacing(4)
            lay.addWidget(self._sub)
        lay.addSpacing(14)
        self.body = QVBoxLayout()
        self.body.setContentsMargins(0, 0, 0, 0)
        self.body.setSpacing(14)
        lay.addLayout(self.body)
        lay.addStretch(1)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)

    def add(self, widget: QWidget, search: str = "", spacing_before: int = 0):
        if spacing_before:
            self.body.addSpacing(spacing_before)
        self.body.addWidget(widget)
        self.entries.append((widget, search.lower()))
        return widget

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(QPen(T.white(18), 1))
        p.setBrush(T.qc(T.SURFACE))
        p.drawRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5),
                          T.RADIUS_CARD, T.RADIUS_CARD)
        p.end()


# ── Disclosure ──────────────────────────────────────────────────────────────

class _DisclosureHeader(QAbstractButton):
    def __init__(self, text: str, parent=None) -> None:
        super().__init__(parent)
        self.setText(text)
        self.setCheckable(True)
        self._open = anim.Hover(self, ms=240, easing=_EASE)
        self._hover = anim.Hover(self, ms=160)
        self.toggled.connect(lambda on: self._open.to(1.0 if on else 0.0))
        self.setFixedHeight(32)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    def sizeHint(self) -> QSize:
        return QSize(QFontMetrics(T.font(12.5)).horizontalAdvance(self.text()) + 40, 32)

    def enterEvent(self, e) -> None:
        self._hover.to(1.0)
        super().enterEvent(e)

    def leaveEvent(self, e) -> None:
        self._hover.to(0.0)
        super().leaveEvent(e)

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        col = mix(T.qc(T.TEXT_DIM), T.qc(T.TEXT), self._hover.v)
        # chevron: points right when closed, down when open
        p.save()
        p.translate(9, 16)
        p.rotate(180 + 90 * self._open.v)
        glyphs.draw(p, "back", QRectF(-7, -7, 14, 14), col, 2.2)
        p.restore()
        p.setFont(T.font(12.5, T_weight(600)))
        p.setPen(col)
        p.drawText(QRectF(24, 0, self.width() - 24, self.height()),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, self.text())
        p.end()


class Disclosure(QWidget):
    """A header ("Advanced") that shows or hides the rows under it.

    ``about_to_toggle`` fires before the content changes size, so a parent
    running ``anim.rise`` can settle first (rise restores the positions it
    captured, which would be stale once the card grows)."""

    about_to_toggle = pyqtSignal()

    def __init__(self, text: str = "Advanced", parent=None) -> None:
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)
        self.header = _DisclosureHeader(text)
        lay.addWidget(self.header, 0, Qt.AlignmentFlag.AlignLeft)
        self.content = QWidget()
        self.body = QVBoxLayout(self.content)
        self.body.setContentsMargins(0, 0, 0, 0)
        self.body.setSpacing(10)
        self.content.hide()
        lay.addWidget(self.content)
        self.header.toggled.connect(self._set_open)

    def _set_open(self, on: bool) -> None:
        self.about_to_toggle.emit()
        self.content.setVisible(on)
        if on:
            # rise() puts every row back where it was when it started.  Right
            # now the card hasn't grown yet, so the rows sit squeezed into the
            # old height — capturing that left them overlapping for good.
            QTimer.singleShot(0, self._rise_rows)

    def _rise_rows(self) -> None:
        if not self.content.isVisible():
            return
        # let every layout up the chain take the new height first
        QApplication.sendPostedEvents(None, QEvent.Type.LayoutRequest)
        rows = [self.body.itemAt(i).widget() for i in range(self.body.count())]
        anim.rise([w for w in rows if w is not None], dy=8, ms=420, stagger=40,
                  delay=0, easing=_EASE)

    def set_open(self, on: bool) -> None:
        self.header.setChecked(on)

    def is_open(self) -> bool:
        return self.header.isChecked()


# ── ScreenPicker ────────────────────────────────────────────────────────────

def screen_infos() -> list[tuple[int, int, bool]]:
    """(width, height, is_primary) in physical pixels, in QApplication order —
    the same index the overlays use for their ``monitor`` setting."""
    primary = QApplication.primaryScreen()
    out = []
    for s in QApplication.screens():
        g = s.geometry()
        dpr = s.devicePixelRatio()
        out.append((round(g.width() * dpr), round(g.height() * dpr), s is primary))
    return out or [(1920, 1080, True)]


class ScreenPicker(QWidget):
    """Monitors as proportional screen tiles; the chosen corner of the chosen
    screen holds a mini toast that slides in and out on a 4 s loop.

    ``corners=False`` makes it a monitor-only picker.  ``compact`` shrinks the
    largest tile from 236×133 to 168×95.  Getters: ``monitor()`` (also
    ``value()``) and ``corner()`` (also ``currentData()``).
    """

    changed = pyqtSignal()
    _CORNERS = ("top-left", "top-right", "bottom-left", "bottom-right")
    _LOOP_S = 4.0
    _CAPTION = 24          # gap + caption line under each tile

    def __init__(self, monitor: int = 0, corner: str = "top-right",
                 corners: bool = True, compact: bool = False, parent=None) -> None:
        super().__init__(parent)
        self._infos = screen_infos()
        self._missing = monitor >= len(self._infos)
        if self._missing:
            # Remember a monitor that is unplugged right now rather than
            # silently moving the overlay off it.
            self._infos = self._infos + [(1920, 1080, False)] * (monitor + 1 - len(self._infos))
        self._monitor = max(0, int(monitor))
        self._corner = corner if corner in self._CORNERS else "top-right"
        self._corners = corners
        self._compact = compact
        self._base = (168.0, 95.0) if compact else (236.0, 133.0)
        self._gap = 12 if compact else 14
        self._hot_screen = -1
        self._hot_corner: str | None = None
        self._corner_hover = {c: anim.Hover(self, ms=200) for c in self._CORNERS}
        self._screen_hover = anim.Hover(self, ms=200)
        self._sel_v = anim.Hover(self, ms=320, easing=_EASE)
        self._sel_v.set(1.0)
        self._kb_focus = False
        self._t0 = time.perf_counter()
        self._loop = anim.precise_timer(self)
        self._loop.timeout.connect(self._tick)
        self._was_moving = True
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(round(self._base[1]) + 4 + self._CAPTION)
        self.setMinimumWidth(round(self._base[0] * 0.7))
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setAccessibleName("Monitor and corner" if corners else "Monitor")
        self._sync_name()

    # ---- getters (QComboBox / QSpinBox compatible surface)
    def monitor(self) -> int:
        return self._monitor

    value = monitor

    def corner(self) -> str:
        return self._corner

    currentData = corner

    def set_monitor(self, index: int) -> None:
        if 0 <= index < len(self._infos) and index != self._monitor:
            self._monitor = index
            self._sel_v.set(0.0)
            self._sel_v.to(1.0)
            self._restart_loop()
            self._sync_name()
            self.changed.emit()

    def set_corner(self, corner: str) -> None:
        if corner in self._CORNERS and corner != self._corner:
            self._corner = corner
            self._restart_loop()
            self._sync_name()
            self.changed.emit()
            self.update()

    def sizeHint(self) -> QSize:
        return QSize(round(self._natural_width()), self.height())

    def _sync_name(self) -> None:
        text = f"Monitor {self._monitor + 1}"
        if self._corners:
            text += ", " + self._corner.replace("-", " ")
        self.setAccessibleDescription(text)

    # ---- geometry
    def _natural_scale(self) -> float:
        mw = max(w for w, _h, _p in self._infos)
        mh = max(h for _w, h, _p in self._infos)
        return min(self._base[0] / mw, self._base[1] / mh)

    def _natural_width(self) -> float:
        s = self._natural_scale()
        return sum(w * s for w, _h, _p in self._infos) + self._gap * (len(self._infos) - 1) + 4

    def _tiles(self) -> list[QRectF]:
        s = self._natural_scale()
        avail = self.width() - 4
        total = self._natural_width() - 4
        if total > avail > 0:
            s *= avail / total
        bottom = self.height() - self._CAPTION - 2
        x = 2.0
        out = []
        for w, h, _p in self._infos:
            tw, th = w * s, h * s
            out.append(QRectF(x, bottom - th, tw, th))
            x += tw + self._gap
        return out

    def _corner_size(self) -> tuple[float, float]:
        return (14.0, 6.0) if self._compact else (18.0, 8.0)

    def _corner_rect(self, tile: QRectF, corner: str) -> QRectF:
        s, m = self._corner_size()
        x = tile.left() + m if "left" in corner else tile.right() - m - s
        y = tile.top() + m if "top" in corner else tile.bottom() - m - s
        return QRectF(x, y, s, s)

    def _hit(self, pos: QPointF) -> tuple[int, str | None]:
        tiles = self._tiles()
        if self._corners and self._monitor < len(tiles):
            tile = tiles[self._monitor]
            for c in self._CORNERS:
                if self._corner_rect(tile, c).adjusted(-8, -6, 8, 6).contains(pos):
                    return self._monitor, c
        for i, t in enumerate(tiles):
            if t.adjusted(-2, -2, 2, self._CAPTION).contains(pos):
                return i, None
        return -1, None

    # ---- loop
    def _restart_loop(self) -> None:
        self._t0 = time.perf_counter()
        self._was_moving = True
        self.update()

    def _phase(self) -> float:
        return ((time.perf_counter() - self._t0) / self._LOOP_S) % 1.0

    @staticmethod
    def _moving(ph: float) -> bool:
        return 0.09 <= ph <= 0.19 or 0.74 <= ph <= 0.86

    def _tick(self) -> None:
        moving = self._moving(self._phase())
        if moving or self._was_moving:
            self.update()             # one more frame to land on the rest pose
        self._was_moving = moving

    def showEvent(self, e) -> None:
        super().showEvent(e)
        if self._corners:
            self._loop.start()

    def hideEvent(self, e) -> None:
        super().hideEvent(e)
        self._loop.stop()

    def _toast_state(self) -> tuple[float, float]:
        """(opacity, x offset) of the mini toast — the mockup's @keyframes mini."""
        ph = self._phase()
        ease = QEasingCurve(_EASE)
        if ph < 0.10:
            return 0.0, 8.0
        if ph < 0.18:
            e = ease.valueForProgress((ph - 0.10) / 0.08)
            return e, 8.0 * (1 - e)
        if ph < 0.75:
            return 1.0, 0.0
        if ph < 0.85:
            e = ease.valueForProgress((ph - 0.75) / 0.10)
            return 1 - e, 6.0 * e
        return 0.0, 6.0

    # ---- input
    def mouseMoveEvent(self, e) -> None:
        screen, corner = self._hit(e.position())
        if corner != self._hot_corner:
            if self._hot_corner:
                self._corner_hover[self._hot_corner].to(0.0)
            if corner:
                self._corner_hover[corner].to(1.0)
            self._hot_corner = corner
        hot = screen if (corner is None and screen != self._monitor) else -1
        if hot != self._hot_screen:
            self._hot_screen = hot
            self._screen_hover.set(0.0)
            self._screen_hover.to(1.0 if hot >= 0 else 0.0)
        self.update()

    def leaveEvent(self, _) -> None:
        if self._hot_corner:
            self._corner_hover[self._hot_corner].to(0.0)
        self._hot_corner = None
        self._hot_screen = -1
        self._screen_hover.to(0.0)

    def mouseReleaseEvent(self, e) -> None:
        screen, corner = self._hit(e.position())
        if corner:
            self.set_corner(corner)
        elif screen >= 0:
            self.set_monitor(screen)

    def focusInEvent(self, e) -> None:
        self._kb_focus = e.reason() in (Qt.FocusReason.TabFocusReason,
                                        Qt.FocusReason.BacktabFocusReason)
        self.update()
        super().focusInEvent(e)

    def focusOutEvent(self, e) -> None:
        self._kb_focus = False
        self.update()
        super().focusOutEvent(e)

    def keyPressEvent(self, e) -> None:
        k = e.key()
        v = self._corner
        if Qt.Key.Key_1 <= k <= Qt.Key.Key_9:
            self.set_monitor(k - Qt.Key.Key_1)
            return
        if k == Qt.Key.Key_PageDown or (not self._corners and k == Qt.Key.Key_Right):
            self.set_monitor((self._monitor + 1) % len(self._infos))
            return
        if k == Qt.Key.Key_PageUp or (not self._corners and k == Qt.Key.Key_Left):
            self.set_monitor((self._monitor - 1) % len(self._infos))
            return
        if not self._corners:
            super().keyPressEvent(e)
            return
        if k == Qt.Key.Key_Left:
            v = v.replace("right", "left")
        elif k == Qt.Key.Key_Right:
            v = v.replace("left", "right")
        elif k == Qt.Key.Key_Up:
            v = v.replace("bottom", "top")
        elif k == Qt.Key.Key_Down:
            v = v.replace("top", "bottom")
        else:
            super().keyPressEvent(e)
            return
        self._kb_focus = True
        self.set_corner(v)

    # ---- paint
    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        tiles = self._tiles()
        n_real = len(screen_infos()) if not self._missing else len(self._infos) - 1
        for i, tile in enumerate(tiles):
            sel = i == self._monitor
            missing = self._missing and i >= n_real
            radius = 10 if tile.height() > 110 else 8
            p.setBrush(T.qc("#0E1116"))
            if sel:
                p.setPen(QPen(T.qc(T.LIME), 2))
                p.drawRoundedRect(tile.adjusted(1, 1, -1, -1), radius, radius)
            else:
                hv = self._screen_hover.v if i == self._hot_screen else 0.0
                pen = QPen(T.white(round(36 + 40 * hv)), 1)
                if missing:
                    pen.setStyle(Qt.PenStyle.DashLine)
                p.setPen(pen)
                p.drawRoundedRect(tile.adjusted(0.5, 0.5, -0.5, -0.5), radius, radius)
            # big faint number
            num_px = max(12, round(tile.height() * (0.165 if sel else 0.21)))
            p.setFont(T.font(num_px, T_weight(600), mono=True))
            p.setPen(T.white(46))
            p.drawText(tile, Qt.AlignmentFlag.AlignCenter, str(i + 1))
            # caption
            w, h, primary = self._infos[i]
            cap = "not connected" if missing else f"{w}×{h}" + (" · main" if primary else "")
            p.setFont(T.font(11.5, mono=True))
            p.setPen(T.qc(T.TEXT_2) if sel else T.qc(T.TEXT_FAINT))
            p.drawText(QRectF(tile.left() - 20, tile.bottom() + 6, tile.width() + 40, 16),
                       Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop, cap)
            if sel and self._corners:
                self._paint_corners(p, tile)
        if self._kb_focus and self.hasFocus() and self._monitor < len(tiles):
            t = tiles[self._monitor]
            p.setPen(QPen(T.qc(T.LIME, 90), 1))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRoundedRect(t.adjusted(-3, -3, 3, 3), 12, 12)
        p.end()

    def _paint_corners(self, p: QPainter, tile: QRectF) -> None:
        size, margin = self._corner_size()
        for c in self._CORNERS:
            cr = self._corner_rect(tile, c)
            hv = self._corner_hover[c].v
            if c == self._corner:
                # a faint lime square keeps the choice visible while the toast is out
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(T.qc(T.LIME, 40))
                p.drawRoundedRect(cr, 5, 5)
                continue
            k = 1 + 0.15 * hv
            c_ = cr.center()
            r = QRectF(c_.x() - size * k / 2, c_.y() - size * k / 2, size * k, size * k)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(mix(T.white(31), T.qc(T.LIME, 128), hv))
            p.drawRoundedRect(r, 5, 5)
        # the mini toast
        opacity, dx = self._toast_state()
        if opacity <= 0.01:
            return
        scale = 0.78 if self._compact else 1.0
        tw, th = 92 * scale, 22 * scale
        left = "left" in self._corner
        x = tile.left() + margin if left else tile.right() - margin - tw
        x += -dx if left else dx
        y = tile.top() + margin if "top" in self._corner else tile.bottom() - margin - th
        p.save()
        p.setOpacity(opacity)
        toast = QRectF(x, y, tw, th)
        p.setPen(QPen(T.white(36), 1))
        p.setBrush(T.qc(T.KEYCAP))
        p.drawRoundedRect(toast.adjusted(0.5, 0.5, -0.5, -0.5), 6 * scale, 6 * scale)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(T.qc(T.LIME))
        d = 9 * scale
        p.drawEllipse(QRectF(toast.left() + 6 * scale, toast.center().y() - d / 2, d, d))
        p.setBrush(T.white(89))
        bx = toast.left() + 6 * scale + d + 5 * scale
        p.drawRoundedRect(QRectF(bx, toast.center().y() - 2 * scale,
                                 toast.right() - 6 * scale - bx, 4 * scale), 2, 2)
        p.restore()


def T_weight(w: int):
    from PyQt6.QtGui import QFont
    return {400: QFont.Weight.Normal, 500: QFont.Weight.Medium,
            600: QFont.Weight.DemiBold, 700: QFont.Weight.Bold}.get(w, QFont.Weight.Normal)
