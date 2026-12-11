"""
Settings window, after the Settings mockup: a sidebar of sections, a search
field, and each section as a grid of cards.

There is no Save button.  Every change is written to config.json after a
short debounce (and the running modules are told right away through
``Config.notify_watchers``).  Recording settings belong to OBS:

- the recordings folder and the replay length are pushed live through
  obs-websocket (``SetRecordDirectory`` / ``SetProfileParameter``);
- quality and frame rate live in the profile's encoder files, which OBS only
  reads at startup — changing them raises the amber restart banner instead of
  restarting OBS under the user.  "Restart OBS" writes the profile
  (``obs_setup.write_profile``) and then restarts OBS; "Later" hides the
  banner and keeps the change pending.
"""
from __future__ import annotations

import os
import threading
import time

from PyQt6.QtCore import QEasingCurve, QObject, QRectF, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QFontMetrics, QKeySequence, QPainter, QPalette, QPen, QShortcut
from PyQt6.QtWidgets import (
    QAbstractButton, QButtonGroup, QFileDialog, QFrame, QHBoxLayout, QLineEdit,
    QPushButton, QScrollArea, QSizePolicy, QSpinBox, QStackedWidget, QVBoxLayout, QWidget,
)

from core import bootstrap, obs_launcher, obs_setup, winapi
from core.config import Config
from core.version import APP_VERSION, REPOSITORY_URL
from ui import anim, glyphs
from ui import tokens as T
from ui.controls import (
    Card, Disclosure, HotkeyEdit, ScreenPicker, Segmented, Switch, label,
)
from ui.theme import STYLESHEET

_QUALITIES = (("balanced", "Balanced"), ("high", "High"), ("small", "Space saver"))
_QUALITY_NAMES = dict(_QUALITIES)
_REPLAY_LENGTHS = ((30, "30 s"), (60, "1 m"), (180, "3 m"), (300, "5 m"), (600, "10 m"))
_FPS = ((30, "30"), (60, "60"), (120, "120"))
_SHOW_FOR = ((2000, "2 s"), (3000, "3 s"), (5000, "5 s"), (8000, "8 s"))
_QUOTAS = ((0, "Off"), (100, "100 GB"), (250, "250 GB"), (500, "500 GB"), (1000, "1 TB"))
_CLEANUP = tuple((d, f"{d} days") for d in (7, 14, 30, 60, 90))
_TRACKS = tuple((i, str(i)) for i in range(1, 7))

_PAGES = ("Recording", "Hotkeys", "Overlay", "Gallery & storage",
          "Smart folders & audio", "About & updates")
_P_RECORDING, _P_HOTKEYS, _P_OVERLAY, _P_GALLERY, _P_AUTO, _P_ABOUT = range(6)

# Motion, after the mockup: cubic-bezier(.16,1,.3,1) ~ OutQuart
_EASE = QEasingCurve.Type.OutQuart
_RISE_MS, _RISE_DY, _RISE_STAGGER = 700, 14, 80
_BANNER_MS = 600
_SAVE_DEBOUNCE_MS = 400
_TWO_COLUMNS_MIN = 820          # card-area width below which the grid is one column


def _with_current(options, current, fmt) -> list:
    """Keep a hand-edited config value selectable instead of snapping it."""
    options = list(options)
    if current not in [v for v, _l in options]:
        options.append((current, fmt(current)))
        options.sort(key=lambda o: o[0])
    return options


def _button(text: str, kind: str = "secondary") -> QPushButton:
    b = QPushButton(text)
    b.setCursor(Qt.CursorShape.PointingHandCursor)
    styles = {
        "secondary": (f"background: rgba(255,255,255,10); border: 1px solid rgba(255,255,255,31);"
                      f" color: {T.TEXT};", "background: rgba(255,255,255,22);"),
        "ghost": (f"background: transparent; border: none; color: {T.AMBER_TEXT};",
                  "background: rgba(255,181,61,20);"),
        "amber": (f"background: {T.AMBER}; border: none; color: {T.ON_AMBER};",
                  "background: #FFC766;"),
        "primary": (f"background: {T.LIME}; border: none; color: {T.ON_LIME};",
                    f"background: {T.LIME_HOVER};"),
    }
    base, hover = styles[kind]
    weight = 600 if kind in ("amber", "primary") else 400
    b.setStyleSheet(
        f"QPushButton {{ {base} border-radius: 11px; padding: 0 16px; min-height: 40px;"
        f" {T.css_font(13, weight)} }}"
        f" QPushButton:hover {{ {hover} }}"
        f" QPushButton:disabled {{ color: {T.TEXT_FAINT}; }}")
    return b


def _spin(minimum: int, maximum: int, value: int, suffix: str = "") -> QSpinBox:
    spin = QSpinBox()
    spin.setRange(minimum, maximum)
    spin.setValue(int(value))
    if suffix:
        spin.setSuffix(suffix)
    spin.setFixedWidth(108)
    spin.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
    return spin


# ── worker -> UI ────────────────────────────────────────────────────────────

class _Bridge(QObject):
    """Results of websocket/profile work done off the UI thread."""
    folder_applied = pyqtSignal(bool)      # True: live in OBS; False: after restart
    profile_written = pyqtSignal(str)      # "" or an error
    restart_done = pyqtSignal(str, dict)   # (error, applied_target)


# ── sidebar ─────────────────────────────────────────────────────────────────

class _NavItem(QAbstractButton):
    """40 px rounded row; active = white .07 behind bright text."""

    def __init__(self, text: str, badge: str = "", parent=None) -> None:
        super().__init__(parent)
        self.setText(text)
        self._badge = badge
        self._count: int | None = None
        self._dim = False
        self._dot = False
        self._hover = anim.Hover(self, ms=200)
        self._active = anim.Hover(self, ms=200)
        self.setCheckable(True)
        self.toggled.connect(lambda on: self._active.to(1.0 if on else 0.0))
        self.setFixedHeight(40)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.setAccessibleName(text)

    def set_search(self, count: int | None) -> None:
        self._count = count
        self._dim = count == 0
        self.update()

    def set_dot(self, on: bool) -> None:
        self._dot = on
        self.update()

    def enterEvent(self, e) -> None:
        self._hover.to(1.0)
        super().enterEvent(e)

    def leaveEvent(self, e) -> None:
        self._hover.to(0.0)
        super().leaveEvent(e)

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(self.rect())
        a, h = self._active.v, self._hover.v
        bg = max(18 * a, 15 * h)
        if bg > 0.5:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(T.white(round(bg)))
            p.drawRoundedRect(r, 10, 10)
        col = T.mix(T.qc(T.TEXT_DIM), T.qc(T.TEXT), max(a, h))
        if self._dim and a < 0.5:
            col = T.qc(T.TEXT_FAINT, 150)
        font = T.font(13.5)
        p.setFont(font)
        p.setPen(col)
        fm = QFontMetrics(font)
        p.drawText(QRectF(12, 0, r.width() - 12, r.height()),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, self.text())
        x = 12 + fm.horizontalAdvance(self.text()) + 8
        if self._badge:
            bf = T.font(10.5, T.weight(600))
            bw = QFontMetrics(bf).horizontalAdvance(self._badge) + 12
            br = QRectF(x, r.center().y() - 8, bw, 16)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(T.qc(T.LIME, 36))
            p.drawRoundedRect(br, 8, 8)
            p.setFont(bf)
            p.setPen(T.qc(T.LIME))
            p.drawText(br, Qt.AlignmentFlag.AlignCenter, self._badge)
        if self._dot:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(T.qc(T.AMBER))
            p.drawEllipse(QRectF(r.right() - 18, r.center().y() - 3.5, 7, 7))
        elif self._count:
            cf = T.font(11.5, mono=True)
            text = str(self._count)
            cw = max(20, QFontMetrics(cf).horizontalAdvance(text) + 12)
            cr = QRectF(r.right() - 10 - cw, r.center().y() - 9, cw, 18)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(T.qc(T.LIME, 36))
            p.drawRoundedRect(cr, 9, 9)
            p.setFont(cf)
            p.setPen(T.qc(T.LIME))
            p.drawText(cr, Qt.AlignmentFlag.AlignCenter, text)
        p.end()


class _LogoRow(QWidget):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setFixedHeight(28 + 18)

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        tile = QRectF(10, 0, 28, 28)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(T.qc(T.LIME))
        p.drawRoundedRect(tile, 8, 8)
        glyphs.draw(p, "logo", QRectF(16, 6, 16, 16), T.qc(T.ON_LIME), 2.4)
        p.setFont(T.font(15, T.weight(600)))
        p.setPen(T.qc(T.TEXT))
        p.drawText(QRectF(48, 0, self.width() - 48, 28),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, "Settings")
        p.end()


class _StatusCard(QWidget):
    """Bottom of the sidebar: is OBS there, which profile, which version."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._connected = False
        self.setFixedHeight(62)
        self._sync_name()

    def set_connected(self, on: bool) -> None:
        if on != self._connected:
            self._connected = on
            self._sync_name()
            self.update()

    def _sync_name(self) -> None:
        self.setAccessibleName("OBS connected" if self._connected else "OBS not connected")

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(self.rect())
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(T.white(8))
        p.drawRoundedRect(r, 12, 12)
        p.setBrush(T.qc(T.LIME) if self._connected else T.qc(T.AMBER))
        p.drawEllipse(QRectF(12, 17.5, 7, 7))
        p.setFont(T.font(12.5))
        p.setPen(T.qc(T.TEXT))
        p.drawText(QRectF(26, 12, r.width() - 34, 18),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                   "OBS connected" if self._connected else "OBS not connected")
        p.setFont(T.font(11.5, mono=True))
        p.setPen(T.qc(T.TEXT_FAINT))
        p.drawText(QRectF(12, 33, r.width() - 20, 16),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                   f"Profile {obs_setup.PROFILE_NAME} · v{APP_VERSION}")
        p.end()


class _Sidebar(QWidget):
    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.fillRect(self.rect(), T.qc(T.SIDEBAR))
        p.fillRect(QRectF(self.width() - 1, 0, 1, self.height()), T.white(15))
        p.end()


# ── header ──────────────────────────────────────────────────────────────────

class _SearchEdit(QLineEdit):
    escaped = pyqtSignal()

    def keyPressEvent(self, e) -> None:
        if e.key() == Qt.Key.Key_Escape:
            if self.text():
                self.clear()
            else:
                self.clearFocus()
            self.escaped.emit()
            return
        super().keyPressEvent(e)


class _SearchBox(QWidget):
    """44 px field, radius 12, search glyph, placeholder from the mockup."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setFixedHeight(44)
        self._focus = anim.Hover(self, ms=200)
        self.edit = _SearchEdit(self)
        self.edit.setPlaceholderText("Search settings — try “fps” or “sound”")
        self.edit.setFrame(False)
        self.edit.setStyleSheet(
            f"QLineEdit {{ background: transparent; border: none; padding: 0;"
            f" {T.css_font(14)} color: {T.TEXT}; selection-background-color: {T.LIME};"
            f" selection-color: {T.ON_LIME}; }}")
        pal = self.edit.palette()
        pal.setColor(QPalette.ColorRole.PlaceholderText, T.qc(T.TEXT_FAINT))
        self.edit.setPalette(pal)
        self.edit.setAccessibleName("Search settings")
        self.edit.installEventFilter(self)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(40, 0, 14, 0)
        lay.addWidget(self.edit)
        self.setCursor(Qt.CursorShape.IBeamCursor)

    def eventFilter(self, obj, e) -> bool:
        if obj is self.edit:
            if e.type() == e.Type.FocusIn:
                self._focus.to(1.0)
            elif e.type() == e.Type.FocusOut:
                self._focus.to(0.0)
        return False

    def mousePressEvent(self, e) -> None:
        self.edit.setFocus()

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        f = self._focus.v
        p.setPen(QPen(T.mix(T.white(20), T.qc(T.LIME, 115), f), 1))
        p.setBrush(T.white(round(13 + 5 * f)))
        p.drawRoundedRect(r, 12, 12)
        glyphs.draw(p, "search", QRectF(14, 14, 16, 16), T.qc(T.TEXT_DIM), 2.0)
        p.end()


class _SavedBadge(QWidget):
    """"✓ Saved automatically" — pulses lime for a moment after each save."""

    _TEXT = "Saved automatically"

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.v = 0.0
        self._tw = None
        fm = QFontMetrics(T.font(12.5))
        self.setFixedSize(fm.horizontalAdvance(self._TEXT) + 22 + 24, 30)
        self.setAccessibleName(self._TEXT)

    def flash(self) -> None:
        if self._tw is not None:
            self._tw.stop()

        def step(p: float) -> None:
            # up quickly, then a slow fade
            self.v = min(1.0, p / 0.12) if p < 0.12 else 1.0 - (p - 0.12) / 0.88
            self.update()
        self._tw = anim.tween(1400, step, QEasingCurve.Type.Linear)

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        v = QEasingCurve(QEasingCurve.Type.OutCubic).valueForProgress(max(0.0, self.v))
        if v > 0.01:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(T.qc(T.LIME, round(26 * v)))
            p.drawRoundedRect(QRectF(self.rect()), 15, 15)
        k = 1 + 0.2 * v
        c = QRectF(12 + 7.5 - 7.5 * k, 15 - 7.5 * k, 15 * k, 15 * k)
        glyphs.draw(p, "check", c, T.qc(T.LIME), 2.4)
        p.setFont(T.font(12.5))
        p.setPen(T.mix(T.qc(T.TEXT_DIM), T.qc(T.LIME), v))
        p.drawText(QRectF(34, 0, self.width() - 34, self.height()),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, self._TEXT)
        p.end()


# ── content ─────────────────────────────────────────────────────────────────

class _Row(QWidget):
    """Label (+ optional sub line) on the left, the control on the right —
    or under it with ``stacked``.  ``hover`` gives the hotkey rows their
    white .03 tint."""

    def __init__(self, title: str, control: QWidget | None = None, sub: str = "",
                 sub_color: str = T.TEXT_FAINT, hover: bool = False, min_h: int = 36,
                 stacked: bool = False, parent=None) -> None:
        super().__init__(parent)
        self.control = control
        self._hover_on = hover
        self._hover = anim.Hover(self, ms=200)
        self._sub_default = (sub, sub_color)
        texts = QVBoxLayout()
        texts.setContentsMargins(0, 0, 0, 0)
        texts.setSpacing(2)
        self.title = label(title, 14)
        texts.addWidget(self.title)
        self.sub = label(sub, 12, 400, sub_color, wrap=True)
        self.sub.setVisible(bool(sub))
        texts.addWidget(self.sub)
        pad = 8 if hover else 0
        if stacked:
            lay = QVBoxLayout(self)
            lay.setContentsMargins(pad, 0, pad, 0)
            lay.setSpacing(10)
            lay.addLayout(texts)
            if control is not None:
                lay.addWidget(control)          # fixed-size controls stay left
        else:
            lay = QHBoxLayout(self)
            lay.setContentsMargins(pad, 0, pad, 0)
            lay.setSpacing(12)
            texts.setAlignment(Qt.AlignmentFlag.AlignVCenter)
            lay.addLayout(texts, 1)
            if control is not None:
                lay.addWidget(control, 0, Qt.AlignmentFlag.AlignVCenter)
        self.setMinimumHeight(min_h)

    def set_sub(self, text: str | None, color: str | None = None) -> None:
        """``None`` restores the row's own sub line."""
        if text is None:
            text, color = self._sub_default
        self.sub.setText(text)
        self.sub.setStyleSheet(f"{T.css_font(12)} color: {color or T.TEXT_FAINT};"
                               f" background: transparent;")
        self.sub.setVisible(bool(text))

    def enterEvent(self, e) -> None:
        if self._hover_on:
            self._hover.to(1.0)
        super().enterEvent(e)

    def leaveEvent(self, e) -> None:
        if self._hover_on:
            self._hover.to(0.0)
        super().leaveEvent(e)

    def paintEvent(self, _) -> None:
        if self._hover.v <= 0.01:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(T.white(round(8 * self._hover.v)))
        p.drawRoundedRect(QRectF(self.rect()), 10, 10)
        p.end()


class _PathLabel(QWidget):
    """A mono path, elided in the middle so both the drive and the last
    folder stay readable."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._path = ""
        self.setFixedHeight(20)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def set_path(self, path: str) -> None:
        self._path = path
        self.setToolTip(path)
        self.setAccessibleName(path)
        self.update()

    def text(self) -> str:
        return self._path

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        font = T.font(12.5, mono=True)
        p.setFont(font)
        p.setPen(T.qc(T.TEXT_2))
        shown = QFontMetrics(font).elidedText(self._path, Qt.TextElideMode.ElideMiddle,
                                              self.width())
        p.drawText(QRectF(self.rect()), Qt.AlignmentFlag.AlignLeft
                   | Qt.AlignmentFlag.AlignVCenter, shown)
        p.end()


class _CardGrid(QWidget):
    """Two columns of cards, one when the window is narrow.  Each card has a
    preferred column; cards hidden by search drop out and the rest reflow."""

    def __init__(self, before_relayout=None, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("root")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self._before = before_relayout
        self.cards: list[tuple[Card, int]] = []
        self._cols = 0
        outer = QVBoxLayout(self)
        outer.setContentsMargins(28, 2, 28, 28)
        outer.setSpacing(18)
        row = QHBoxLayout()
        row.setSpacing(18)
        self._col_w = []
        self._col_l = []
        for _ in range(2):
            w = QWidget()
            lay = QVBoxLayout(w)
            lay.setContentsMargins(0, 0, 0, 0)
            lay.setSpacing(18)
            row.addWidget(w, 1, Qt.AlignmentFlag.AlignTop)
            self._col_w.append(w)
            self._col_l.append(lay)
        outer.addLayout(row)
        self.empty = label("", 14, 400, T.TEXT_DIM, wrap=True)
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty.setMinimumHeight(160)
        self.empty.hide()
        outer.addWidget(self.empty)
        outer.addStretch(1)

    def add(self, card: Card, col: int = 0) -> Card:
        self.cards.append((card, col))
        self._col_l[0].addWidget(card)
        return card

    def visible_cards(self) -> list[Card]:
        return [c for c, _col in self.cards if not c.isHidden()]

    def _wanted_cols(self) -> int:
        return 2 if self.width() - 56 >= _TWO_COLUMNS_MIN else 1

    def relayout(self, force: bool = False) -> None:
        cols = self._wanted_cols()
        if cols == self._cols and not force:
            return
        if self._before:
            self._before()
        self._cols = cols
        for lay in self._col_l:
            while lay.count():
                lay.takeAt(0)
        visible = [(c, col) for c, col in self.cards if not c.isHidden()]
        if cols == 2 and visible and all(col == 1 for _c, col in visible):
            visible = [(c, 0) for c, _col in visible]
        place = {id(c): (col if cols == 2 else 0) for c, col in visible}
        for c, col in self.cards:
            target = place.get(id(c), col if cols == 2 else 0)
            self._col_l[target].addWidget(c)
        for lay in self._col_l:
            lay.addStretch(1)
        self._col_w[1].setVisible(cols == 2)

    def resizeEvent(self, e) -> None:
        super().resizeEvent(e)
        # Deferred: a resize can arrive while an opacity effect is rendering
        # this subtree, and relayout() settles (removes) those effects.
        if self._wanted_cols() != self._cols:
            QTimer.singleShot(0, self.relayout)


class _RestartBanner(QWidget):
    """Amber "restart needed" strip from the mockup."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(18, 14, 14, 14)
        lay.setSpacing(14)
        lay.addSpacing(20 + 14)                 # the painted restart glyph + gap
        texts = QVBoxLayout()
        texts.setSpacing(2)
        self.title = label("", 14, 600)
        self.sub = label("OBS applies it after a restart. The replay buffer will be cleared.",
                         13, 400, T.AMBER_TEXT, wrap=True)
        texts.addWidget(self.title)
        texts.addWidget(self.sub)
        lay.addLayout(texts, 1)
        self.later = _button("Later", "ghost")
        self.restart = _button("Restart OBS", "amber")
        lay.addWidget(self.later)
        lay.addWidget(self.restart)
        self.setAccessibleName("Restart needed")

    def set_busy(self, busy: bool) -> None:
        self.later.setEnabled(not busy)
        self.restart.setEnabled(not busy)
        self.restart.setText("Restarting…" if busy else "Restart OBS")

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(QPen(T.qc(T.AMBER, 77), 1))
        p.setBrush(T.qc("#1F1B12"))
        p.drawRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), 14, 14)
        cy = self.height() / 2
        glyphs.draw(p, "restart", QRectF(18, cy - 10, 20, 20), T.qc(T.AMBER), 2.0)
        p.end()


class _BannerSlot(QWidget):
    """Holds the banner at the bottom; its height animates so the banner
    slides up from the window edge while the pages above give way."""

    def __init__(self, banner: _RestartBanner, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("root")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.banner = banner
        banner.setParent(self)
        self.setFixedHeight(0)

    def full_height(self) -> int:
        return 18 + self._banner_h() + 22

    def _banner_h(self) -> int:
        w = max(200, self.width() - 56)
        lay = self.banner.layout()
        h = lay.totalHeightForWidth(w) if lay.hasHeightForWidth() else lay.totalSizeHint().height()
        return max(68, h)

    def resizeEvent(self, e) -> None:
        super().resizeEvent(e)
        self.banner.setGeometry(28, 18, max(200, self.width() - 56), self._banner_h())


# ── window ──────────────────────────────────────────────────────────────────

class SettingsWindow(QWidget):
    """One instance at a time, raised rather than duplicated."""

    _instance: "SettingsWindow | None" = None

    @classmethod
    def show_singleton(cls, config: Config, ws, on_check_updates=None,
                       on_test_notification=None) -> "SettingsWindow":
        if cls._instance is None:
            cls._instance = cls(config, ws, on_check_updates=on_check_updates,
                                on_test_notification=on_test_notification)
        else:
            if on_check_updates is not None:
                cls._instance._on_check_updates = on_check_updates
            if on_test_notification is not None:
                cls._instance._on_test_notification = on_test_notification
                cls._instance._test_button.setEnabled(True)
        window = cls._instance
        window.show()
        window.raise_()
        window.activateWindow()
        return window

    @classmethod
    def close_singleton(cls) -> None:
        inst = cls._instance
        cls._instance = None
        if inst is None:
            return
        try:
            inst._flush()
            inst._status_timer.stop()
            inst._stop_page_motion()
            inst.close()
            inst.deleteLater()
        except RuntimeError:
            pass

    def __init__(self, config: Config, ws, on_check_updates=None,
                 on_test_notification=None) -> None:
        super().__init__()
        self._config = config
        self._ws = ws
        self._on_check_updates = on_check_updates
        self._on_test_notification = on_test_notification

        self.setWindowTitle("OBSPlay Settings")
        self.setObjectName("root")
        self.setStyleSheet(STYLESHEET)
        self.setMinimumSize(1000, 680)
        self.resize(1200, 800)

        self._page_anims: list = []
        self._banner_tw = None
        self._first_show = True
        self._grids: list[_CardGrid] = []
        self._nav: list[_NavItem] = []

        self._bridge = _Bridge()
        self._bridge.folder_applied.connect(self._on_folder_applied)
        self._bridge.profile_written.connect(self._on_profile_written)
        self._bridge.restart_done.connect(self._on_restart_done)
        self._profile_lock = threading.Lock()
        self._restarting = False

        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(_SAVE_DEBOUNCE_MS)
        self._save_timer.timeout.connect(self._commit)
        self._status_timer = QTimer(self)
        self._status_timer.setInterval(1000)
        self._status_timer.timeout.connect(self._poll_status)

        recording = self._config.get("recording") or {}
        folder = self._config.get("gallery", "recordings_path", "") or ""
        # What OBS is running with right now.  Quality and fps differ from it
        # only while a restart is pending.
        self._obs_running = {
            "quality": recording.get("quality", obs_setup.DEFAULT_QUALITY),
            "fps": recording.get("fps", 60),
        }
        self._applied = {"folder": folder,
                         "replay_seconds": recording.get("replay_seconds", 300)}
        self._pending: dict = {}
        self._banner_dismissed = False

        self._build()
        self._last_values = self._collect()
        self._hotkeys_at_start = dict(self._last_values["hotkeys"],
                                      quick_menu=self._last_values["quick_menu"]["hotkey"])
        QShortcut(QKeySequence("Ctrl+F"), self, activated=self._focus_search)

    # ------------------------------------------------------------------ layout

    def _build(self) -> None:
        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # sidebar
        side = _Sidebar()
        side.setFixedWidth(240)
        sl = QVBoxLayout(side)
        sl.setContentsMargins(14, 22, 14, 22)
        sl.setSpacing(4)
        sl.addWidget(_LogoRow())
        group = QButtonGroup(self)
        group.setExclusive(True)
        for i, name in enumerate(_PAGES):
            item = _NavItem(name)
            group.addButton(item, i)
            sl.addWidget(item)
            self._nav.append(item)
        sl.addStretch(1)
        self._status_card = _StatusCard()
        sl.addWidget(self._status_card)
        root.addWidget(side)

        # right column
        right = QWidget()
        right.setObjectName("root")
        rl = QVBoxLayout(right)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.setSpacing(0)

        self._header = QWidget()
        self._header.setObjectName("root")
        hl = QHBoxLayout(self._header)
        hl.setContentsMargins(28, 22, 28, 18)
        hl.setSpacing(14)
        self._search = _SearchBox()
        self._search.edit.textChanged.connect(self._apply_search)
        hl.addWidget(self._search, 1)
        self._saved = _SavedBadge()
        hl.addWidget(self._saved)
        rl.addWidget(self._header)

        self._pages = QStackedWidget()
        for builder in (self._recording_page, self._hotkeys_page, self._overlay_page,
                        self._gallery_page, self._automation_page, self._about_page):
            grid = _CardGrid(before_relayout=self._stop_page_motion)
            builder(grid)
            self._grids.append(grid)
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setFrameShape(QFrame.Shape.NoFrame)
            scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            scroll.setWidget(grid)
            self._pages.addWidget(scroll)
        rl.addWidget(self._pages, 1)

        self._banner = _RestartBanner()
        self._banner.later.clicked.connect(self._banner_later)
        self._banner.restart.clicked.connect(self._restart_obs)
        self._banner_slot = _BannerSlot(self._banner)
        rl.addWidget(self._banner_slot)
        root.addWidget(right, 1)

        group.idClicked.connect(self._go_to)
        self._nav[0].setChecked(True)

    # --- helpers

    def _row(self, card: Card, title: str, control=None, sub: str = "",
             keywords: str = "", **kw) -> _Row:
        row = _Row(title, control, sub, **kw)
        card.add(row, " ".join((title, sub, keywords)))
        return row

    def _touch(self, *_args) -> None:
        self._save_timer.start()

    # --- Recording

    def _recording_page(self, grid: _CardGrid) -> None:
        recording = self._config.get("recording") or {}

        files = grid.add(Card("Files", "Clips, recordings and saved frames land here.",
                              "folder path directory location"), 0)
        box = QWidget()
        bl = QHBoxLayout(box)
        bl.setContentsMargins(0, 0, 0, 0)
        bl.setSpacing(10)
        self._folder = QLineEdit(self._config.get("gallery", "recordings_path", "") or "")
        self._folder.setPlaceholderText("Choose a folder")
        self._folder.setMinimumHeight(40)
        self._folder.editingFinished.connect(self._touch)
        bl.addWidget(self._folder, 1)
        browse = _button("Browse…")
        browse.clicked.connect(self._pick_folder)
        bl.addWidget(browse)
        self._folder_row = self._row(files, "Save clips to", None,
                                     "Smart folders sort them into a folder per game.",
                                     "folder path directory location save", stacked=True)
        files.add(box, "folder path directory location save clips browse")

        quality = grid.add(Card("Quality", "Written to the OBSPlay profile in OBS.",
                                "encoder video"), 1)
        self._quality = Segmented(_with_current(_QUALITIES,
                                                recording.get("quality", obs_setup.DEFAULT_QUALITY),
                                                str),
                                  recording.get("quality", obs_setup.DEFAULT_QUALITY))
        self._quality.changed.connect(self._touch)
        self._row(quality, "Quality", self._quality, "Needs an OBS restart",
                  "bitrate encoder balanced high space saver size")
        replay = recording.get("replay_seconds", 300)
        self._replay_length = Segmented(
            _with_current(_REPLAY_LENGTHS, replay, lambda s: f"{s} s"), replay)
        self._replay_length.changed.connect(self._touch)
        self._row(quality, "Replay length", self._replay_length, "Applies right away",
                  "instant replay buffer seconds minutes duration")
        fps = recording.get("fps", 60)
        self._fps = Segmented(_with_current(_FPS, fps, str), fps)
        self._fps.changed.connect(self._touch)
        self._row(quality, "Frame rate", self._fps, "Needs an OBS restart",
                  "fps framerate frames per second")

    # --- Hotkeys

    def _hotkeys_page(self, grid: _CardGrid) -> None:
        hotkeys = self._config.get("hotkeys") or {}
        quick_menu = self._config.get("quick_menu") or {}
        card = grid.add(Card("Hotkeys", "Click a shortcut, then press the keys.",
                             "shortcuts keys keyboard bindings"), 0)
        card.body.setSpacing(4)

        def hk_row(title, edit: HotkeyEdit, sub="", sub_color=T.TEXT_FAINT, keywords=""):
            row = self._row(card, title, edit, sub, keywords, sub_color=sub_color,
                            hover=True, min_h=52)
            hint = "Esc cancels · Backspace clears" if edit._allow_empty else "Esc cancels"
            edit.listening.connect(
                lambda on, r=row, h=hint: r.set_sub(h, T.TEXT_FAINT) if on else r.set_sub(None))
            edit.changed.connect(self._touch)
            return row

        self._hk_save = HotkeyEdit(hotkeys.get("save_replay", "alt+f10"))
        hk_row("Save replay", self._hk_save, keywords="clip instant replay")
        self._hk_record = HotkeyEdit(hotkeys.get("toggle_recording", "alt+f9"))
        hk_row("Start / stop recording", self._hk_record, keywords="record rec")
        self._hk_replay = HotkeyEdit(hotkeys.get("toggle_replay_buffer", ""))
        hk_row("Toggle Instant Replay", self._hk_replay,
               "Turns the buffer off without the hold", T.AMBER, "replay buffer on off")
        self._qm_hotkey = HotkeyEdit(quick_menu.get("hotkey", "ctrl+shift+z"), allow_empty=False)
        hk_row("Quick menu", self._qm_hotkey, keywords="overlay panel menu open")
        self._hotkey_note = label("Shortcuts apply after OBSPlay restarts.", 12, 400,
                                  T.TEXT_FAINT, wrap=True)
        self._hotkey_note.setContentsMargins(8, 8, 8, 0)
        card.add(self._hotkey_note, "restart apply")

        tips = grid.add(Card("Good to know", "How shortcuts are recorded.",
                             "shortcuts hotkeys keys"), 1)
        for text in (
            "A shortcut needs Ctrl, Alt, Shift or Win — an F-key works on its own — "
            "so it never fires while you type.",
            "Keys are read by position, so any keyboard layout records the same shortcut.",
            "Toggle Instant Replay is empty by default. In the quick menu turning the "
            "buffer off needs a 1.2 s hold; the shortcut skips that.",
        ):
            tip = label(text, 13, 400, T.TEXT_2, wrap=True)
            tips.add(tip, text)

    # --- Overlay

    def _overlay_page(self, grid: _CardGrid) -> None:
        notifications = self._config.get("notifications") or {}
        card = grid.add(Card("Notifications", "Pick a screen and a corner.",
                             "toast toasts popup alerts"), 0)
        card.body.setSpacing(14)
        self._notif_picker = ScreenPicker(notifications.get("monitor", 0),
                                          notifications.get("position", "top-right"))
        self._notif_picker.changed.connect(self._touch)
        card.add(self._notif_picker, "monitor screen display corner position")
        dur = notifications.get("display_duration_ms", 3000)
        self._notif_duration = Segmented(
            _with_current(_SHOW_FOR, dur, lambda ms: f"{ms / 1000:g} s"), dur)
        self._notif_duration.changed.connect(self._touch)
        self._row(card, "Show for", self._notif_duration, keywords="duration display time seconds")
        self._notif_sound = Switch(notifications.get("sound_enabled", True))
        self._notif_sound.toggled.connect(self._touch)
        self._row(card, "Sound on save", self._notif_sound, keywords="sound audio beep chime")
        self._notif_enabled = Switch(notifications.get("enabled", True))
        self._notif_enabled.toggled.connect(self._touch)
        self._row(card, "Enabled", self._notif_enabled, "Applies after OBSPlay restarts",
                  "notifications on off show")

        adv = Disclosure("Advanced")
        self._notif_margin = _spin(0, 200, notifications.get("margin", 20), " px")
        self._notif_opacity = _spin(10, 100, notifications.get("opacity", 90), " %")
        self._notif_font = _spin(8, 32, notifications.get("font_size", 14), " px")
        for title, spin in (("Margin", self._notif_margin), ("Opacity", self._notif_opacity),
                            ("Font size", self._notif_font)):
            spin.valueChanged.connect(self._touch)
            adv.body.addWidget(_Row(title, spin))
        adv.about_to_toggle.connect(self._stop_page_motion)
        card.add(adv, "advanced margin opacity transparency font size text")

        self._test_button = _button("Show a test notification")
        self._test_button.clicked.connect(self._test_notification)
        self._test_button.setEnabled(self._on_test_notification is not None)
        card.add(self._test_button, "test preview try notification toast")

        indicator = self._config.get("status_indicator") or {}
        capsule = grid.add(Card("Status capsule", "Replay · REC timer · export progress.",
                                "indicator status dot"), 1)
        capsule.body.setSpacing(14)
        self._si_enabled = Switch(indicator.get("enabled", True))
        self._si_enabled.toggled.connect(self._touch)
        self._row(capsule, "Enabled", self._si_enabled, "Applies after OBSPlay restarts",
                  "capsule on off show")
        self._si_picker = ScreenPicker(indicator.get("monitor", 0),
                                       indicator.get("position", "top-right"), compact=True)
        self._si_picker.changed.connect(self._touch)
        capsule.add(self._si_picker, "monitor screen display corner position")
        self._si_opacity = _spin(10, 100, indicator.get("opacity", 80), " %")
        self._si_opacity.valueChanged.connect(self._touch)
        self._row(capsule, "Opacity", self._si_opacity, keywords="transparency")
        adv = Disclosure("Advanced")
        self._si_margin = _spin(0, 100, indicator.get("margin", 8), " px")
        self._si_dot = _spin(6, 32, indicator.get("dot_size", 14), " px")
        for title, spin in (("Margin", self._si_margin), ("Dot size", self._si_dot)):
            spin.valueChanged.connect(self._touch)
            adv.body.addWidget(_Row(title, spin))
        adv.about_to_toggle.connect(self._stop_page_motion)
        capsule.add(adv, "advanced margin dot size")

        quick_menu = self._config.get("quick_menu") or {}
        qm = grid.add(Card("Quick menu", "The overlay panel; its shortcut is under Hotkeys.",
                           "overlay panel menu"), 1)
        qm.body.setSpacing(14)
        self._qm_enabled = Switch(quick_menu.get("enabled", True))
        self._qm_enabled.toggled.connect(self._touch)
        self._row(qm, "Enabled", self._qm_enabled, "Applies after OBSPlay restarts",
                  "quick menu on off")
        self._qm_picker = ScreenPicker(quick_menu.get("monitor", 0), corners=False, compact=True)
        self._qm_picker.changed.connect(self._touch)
        qm.add(self._qm_picker, "monitor screen display")

    # --- Gallery & storage

    def _gallery_page(self, grid: _CardGrid) -> None:
        gallery = self._config.get("gallery") or {}
        storage = grid.add(Card("Storage", "Keep an eye on how big the library gets.",
                                "quota disk space size limit clean cleanup"), 0)
        storage.body.setSpacing(16)
        quota = int(gallery.get("quota_gb", 0) or 0)
        self._quota = Segmented(_with_current(_QUOTAS, quota, lambda g: f"{g} GB"), quota)
        self._quota.changed.connect(self._touch)
        self._row(storage, "Library size limit", self._quota,
                  "The gallery shows how much of it is used.",
                  "quota disk space gb tb size limit", stacked=True)
        days = int(gallery.get("cleanup_days", 30) or 30)
        self._cleanup = Segmented(_with_current(_CLEANUP, days, lambda d: f"{d} days"), days)
        self._cleanup.changed.connect(self._touch)
        self._row(storage, "Suggest clean-up for unstarred clips older than",
                  self._cleanup, keywords="cleanup clean old days age delete star",
                  stacked=True)
        note = label("Clips are never deleted automatically — the gallery only "
                     "offers a list to review.", 12, 400, T.TEXT_FAINT, wrap=True)
        storage.add(note, "delete automatically review")

        library = grid.add(Card("Library", "The gallery reads clips from this folder.",
                                "library folder recordings"), 1)
        library.body.setSpacing(14)
        self._library_path = _PathLabel()
        self._row(library, "Recordings folder", self._library_path,
                  keywords="folder path directory location", stacked=True)
        buttons = QWidget()
        bl = QHBoxLayout(buttons)
        bl.setContentsMargins(0, 0, 0, 0)
        bl.setSpacing(10)
        open_button = _button("Open folder")
        open_button.clicked.connect(self._open_folder)
        change = _button("Change…")
        change.clicked.connect(self._pick_folder)
        bl.addWidget(open_button)
        bl.addWidget(change)
        bl.addStretch(1)
        library.add(buttons, "open folder change browse explorer")
        self._sync_library_folder()

    # --- Smart folders & audio

    def _automation_page(self, grid: _CardGrid) -> None:
        smart = self._config.get("smart_folders") or {}
        sf = grid.add(Card("Smart folders", "Moves each clip into a folder named after the game.",
                           "sort organize game folders"), 0)
        sf.body.setSpacing(14)
        self._sf_enabled = Switch(smart.get("enabled", True))
        self._sf_enabled.toggled.connect(self._touch)
        self._row(sf, "Sort clips by game", self._sf_enabled, keywords="smart folders organize")
        self._sf_replays = Switch(smart.get("organize_replays", True))
        self._sf_replays.toggled.connect(self._touch)
        self._row(sf, "Sort saved replays too", self._sf_replays,
                  keywords="instant replay organize")

        app_audio = self._config.get("app_audio_capture") or {}
        aac = grid.add(Card("App audio capture",
                            "Records the focused app's sound on a track of its own.",
                            "sound audio application capture track"), 1)
        aac.body.setSpacing(14)
        self._aac_enabled = Switch(app_audio.get("enabled", False))
        self._aac_enabled.toggled.connect(self._touch)
        self._row(aac, "Follow the focused app", self._aac_enabled,
                  "Turning it on takes effect after OBSPlay restarts", "enable on off")
        track = int(app_audio.get("track", 5))
        self._aac_track = Segmented(_with_current(_TRACKS, track, str), track)
        self._aac_track.changed.connect(self._touch)
        self._row(aac, "Audio track", self._aac_track, keywords="track number channel")
        self._aac_debounce = _spin(3, 120, app_audio.get("debounce", 8), " s")
        self._aac_debounce.valueChanged.connect(self._touch)
        self._row(aac, "Switch delay", self._aac_debounce,
                  "How long an app must stay focused", "debounce seconds wait")
        self._aac_source = QLineEdit(app_audio.get("source_name", "App Audio (Auto)"))
        self._aac_source.setFixedWidth(200)
        self._aac_source.editingFinished.connect(self._touch)
        self._row(aac, "Source name", self._aac_source, keywords="obs source name")
        self._aac_notify = Switch(app_audio.get("notify", True))
        self._aac_notify.toggled.connect(self._touch)
        self._row(aac, "Notify on switch", self._aac_notify,
                  keywords="notification toast alert")

    # --- About

    def _about_page(self, grid: _CardGrid) -> None:
        about = grid.add(Card("OBSPlay", f"Version {APP_VERSION}", "about version license"), 0)
        about.body.setSpacing(12)
        description = label("Instant replay, recording overlay and clip gallery powered by "
                            "OBS Studio.", 13, 400, T.TEXT_2, wrap=True)
        about.add(description, "about description obs studio")
        legal = label('OBSPlay is free software distributed under GPLv3. '
                      f'<a href="{REPOSITORY_URL}" style="color:{T.LIME}">'
                      'Source code and license</a>', 13, 400, T.TEXT_2, wrap=True)
        legal.setOpenExternalLinks(True)
        legal.setTextFormat(Qt.TextFormat.RichText)
        about.add(legal, "license gpl source code github")

        updates = grid.add(Card("Updates", "Updates are signed and checked before they install.",
                                "update upgrade new version release"), 1)
        check = _button("Check for updates…", "primary")
        check.clicked.connect(self._check_updates)
        row = QWidget()
        rl = QHBoxLayout(row)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.addWidget(check)
        rl.addStretch(1)
        updates.add(row, "check for updates")

    # ------------------------------------------------------------------ motion

    def _stop_page_motion(self) -> None:
        for handle in self._page_anims:
            handle.stop()               # anim.rise handles settle on stop()
        self._page_anims = []

    def _animate_page(self, with_header: bool = False) -> None:
        """The current page's cards rise in, staggered (.08 s apart)."""
        self._stop_page_motion()
        if not self.isVisible():
            return
        grid = self._grids[self._pages.currentIndex()]
        grid.relayout(force=True)
        grid.layout().activate()
        for w in grid._col_w:
            w.layout().activate()
        items = ([self._header] if with_header else []) + grid.visible_cards()
        handle = anim.rise(items, dy=_RISE_DY, ms=_RISE_MS, stagger=_RISE_STAGGER,
                           delay=0, easing=_EASE)
        if handle is not None:
            self._page_anims.append(handle)

    def _go_to(self, index: int, animate: bool = True) -> None:
        if not self._nav[index].isChecked():
            self._nav[index].setChecked(True)
        if index == self._pages.currentIndex():
            return
        self._pages.setCurrentIndex(index)
        self._grids[index].relayout(force=True)
        if animate:
            self._animate_page()

    def showEvent(self, e) -> None:
        super().showEvent(e)
        if e.spontaneous():
            return
        self._poll_status()
        self._status_timer.start()
        if not self._save_timer.isActive():
            self._refresh_folder()
        self._animate_page(with_header=self._first_show)
        self._first_show = False

    def hideEvent(self, e) -> None:
        super().hideEvent(e)
        if e.spontaneous():
            return
        self._status_timer.stop()
        self._stop_page_motion()
        if self._save_timer.isActive():
            self._commit()

    def closeEvent(self, e) -> None:
        if self._save_timer.isActive():
            self._commit()
        super().closeEvent(e)

    def resizeEvent(self, e) -> None:
        # rise() restores the positions it saw at the start; a resize mid-way
        # would leave them stale, so settle now and let the layout re-place.
        if self._page_anims:
            self._stop_page_motion()
        super().resizeEvent(e)
        if self._banner_slot.height() > 0 and (self._banner_tw is None
                                               or not self._banner_tw.is_running()):
            self._banner_slot.setFixedHeight(self._banner_slot.full_height())

    def keyPressEvent(self, e) -> None:
        if e.key() == Qt.Key.Key_Escape and self._search.edit.text():
            self._search.edit.clear()
            return
        super().keyPressEvent(e)

    # ------------------------------------------------------------------ status

    def _poll_status(self) -> None:
        try:
            connected = bool(self._ws.connected)
        except Exception:                                   # noqa: BLE001
            connected = False
        self._status_card.set_connected(connected)

    # ------------------------------------------------------------------ search

    def _focus_search(self) -> None:
        self._search.edit.setFocus()
        self._search.edit.selectAll()

    def _apply_search(self, text: str) -> None:
        query = text.strip().lower()
        tokens = query.split()

        def hit(s: str) -> bool:
            return all(t in s for t in tokens)

        counts = []
        self._stop_page_motion()
        for grid in self._grids:
            count = 0
            for card, _col in grid.cards:
                card_hit = not tokens or hit(card.search_text)
                any_row = False
                for widget, search in card.entries:
                    show = card_hit or hit(search)
                    widget.setVisible(show)
                    if show and not card_hit:
                        count += 1
                        any_row = True
                        if isinstance(widget, Disclosure):
                            widget.set_open(True)
                if card_hit and tokens:
                    count += 1
                card.setVisible(card_hit or any_row)
            grid.empty.hide()
            grid.relayout(force=True)
            counts.append(count)

        for item, count in zip(self._nav, counts):
            item.set_search(count if tokens else None)
        if not tokens:
            return
        current = self._pages.currentIndex()
        if counts[current] == 0:
            first = next((i for i, c in enumerate(counts) if c), None)
            if first is not None:
                self._go_to(first, animate=False)
            else:
                grid = self._grids[current]
                grid.empty.setText(f"Nothing matches “{text.strip()}”.")
                grid.empty.show()

    # ------------------------------------------------------------------ actions

    def _pick_folder(self) -> None:
        start = self._folder.text() or os.path.expanduser("~")
        chosen = QFileDialog.getExistingDirectory(self, "Choose where to save clips", start)
        if chosen:
            self._folder.setText(os.path.normpath(chosen))
            self._touch()

    def _open_folder(self) -> None:
        folder = self._folder.text().strip()
        if folder:
            winapi.open_directory_in_explorer(folder)

    def _refresh_folder(self) -> None:
        """OBS may have moved the folder (the app syncs it from OBS on connect)."""
        folder = self._config.get("gallery", "recordings_path", "") or ""
        if folder and folder != self._folder.text() and not self._folder.hasFocus():
            self._folder.setText(folder)
            self._applied["folder"] = folder
            self._last_values = self._collect()
            self._sync_library_folder()

    def _sync_library_folder(self) -> None:
        folder = self._folder.text().strip()
        self._library_path.set_path(folder or "Not set yet")

    def _check_updates(self) -> None:
        if self._on_check_updates:
            self._on_check_updates()

    def _test_notification(self) -> None:
        if self._on_test_notification is None:
            return
        self._flush()
        # watchers apply settings through a 0 ms singleShot; fire after them
        QTimer.singleShot(60, self._on_test_notification)

    def _flush(self) -> None:
        if self._save_timer.isActive():
            self._commit()

    # ------------------------------------------------------------------ autosave

    def _collect(self) -> dict:
        folder = self._folder.text().strip()
        return {
            "notifications": {
                "enabled": self._notif_enabled.isChecked(),
                "position": self._notif_picker.corner(),
                "monitor": self._notif_picker.monitor(),
                "margin": self._notif_margin.value(),
                "display_duration_ms": self._notif_duration.value(),
                "opacity": self._notif_opacity.value(),
                "font_size": self._notif_font.value(),
                "sound_enabled": self._notif_sound.isChecked(),
            },
            "status_indicator": {
                "enabled": self._si_enabled.isChecked(),
                "position": self._si_picker.corner(),
                "monitor": self._si_picker.monitor(),
                "margin": self._si_margin.value(),
                "dot_size": self._si_dot.value(),
                "opacity": self._si_opacity.value(),
            },
            "quick_menu": {
                "enabled": self._qm_enabled.isChecked(),
                "hotkey": self._qm_hotkey.text().strip() or "ctrl+shift+z",
                "monitor": self._qm_picker.monitor(),
            },
            "hotkeys": {
                "save_replay": self._hk_save.text().strip(),
                "toggle_recording": self._hk_record.text().strip(),
                "toggle_replay_buffer": self._hk_replay.text().strip(),
            },
            "smart_folders": {
                "enabled": self._sf_enabled.isChecked(),
                "organize_replays": self._sf_replays.isChecked(),
            },
            "app_audio_capture": {
                "enabled": self._aac_enabled.isChecked(),
                "track": self._aac_track.value(),
                "debounce": self._aac_debounce.value(),
                "source_name": self._aac_source.text().strip() or "App Audio (Auto)",
                "notify": self._aac_notify.isChecked(),
            },
            "recording": {
                "quality": self._quality.value(),
                "replay_seconds": self._replay_length.value(),
                "fps": self._fps.value(),
            },
            "gallery": {
                "recordings_path": folder,
                "quota_gb": self._quota.value(),
                "cleanup_days": self._cleanup.value(),
            },
        }

    def _commit(self) -> None:
        self._save_timer.stop()
        values = self._collect()
        if values == self._last_values:
            return
        self._last_values = values
        for section, section_values in values.items():
            self._config.update(section, section_values)
        self._config.save()
        # save() re-baselines the poller's mtime, so tell the modules directly
        self._config.notify_watchers()
        self._saved.flash()
        self._sync_library_folder()
        self._apply_recording(values)
        self._sync_hotkey_note(values)

    def _sync_hotkey_note(self, values: dict) -> None:
        now = dict(values["hotkeys"], quick_menu=values["quick_menu"]["hotkey"])
        if now != self._hotkeys_at_start:
            self._hotkey_note.setText("Restart OBSPlay to use the new shortcuts.")
            self._hotkey_note.setStyleSheet(f"{T.css_font(12)} color: {T.AMBER};"
                                            " background: transparent;")
        else:
            self._hotkey_note.setText("Shortcuts apply after OBSPlay restarts.")
            self._hotkey_note.setStyleSheet(f"{T.css_font(12)} color: {T.TEXT_FAINT};"
                                            " background: transparent;")

    # ------------------------------------------------------------------ OBS

    def _apply_recording(self, values: dict) -> None:
        """Folder and replay length go to OBS live; quality and fps wait for
        a restart the user agrees to."""
        recording = values["recording"]
        folder = values["gallery"]["recordings_path"]
        try:
            connected = bool(self._ws.connected)
        except Exception:                                   # noqa: BLE001
            connected = False
        write_profile = False

        if folder != self._applied["folder"]:
            self._applied["folder"] = folder
            if folder and connected:
                ws = self._ws

                def push(f=folder) -> None:
                    try:
                        ok = ws.request("SetRecordDirectory", {"recordDirectory": f}) is not None
                    except Exception:                       # noqa: BLE001
                        ok = False
                    # Older obs-websocket has no SetRecordDirectory: the profile
                    # file covers it at the next start.
                    self._bridge.folder_applied.emit(ok)
                threading.Thread(target=push, daemon=True, name="SettingsRecordDir").start()
            elif folder:
                write_profile = True
                self._folder_row.set_sub("OBS isn't connected — it picks the folder up "
                                         "when it starts.", T.AMBER)

        if recording["replay_seconds"] != self._applied["replay_seconds"]:
            self._applied["replay_seconds"] = recording["replay_seconds"]
            if connected:
                # Live; update both RecRBTime and the RAM cap RecRBSize so
                # lengthening the buffer does not get clipped at the old cap.
                width, height = obs_setup.primary_resolution()
                rb_mb = obs_setup.replay_buffer_megabytes(
                    width, height, int(recording["replay_seconds"]),
                )
                self._ws.request("SetProfileParameter", {
                    "parameterCategory": "AdvOut",
                    "parameterName": "RecRBTime",
                    "parameterValue": str(recording["replay_seconds"]),
                }, wait=False)
                self._ws.request("SetProfileParameter", {
                    "parameterCategory": "AdvOut",
                    "parameterName": "RecRBSize",
                    "parameterValue": str(rb_mb),
                }, wait=False)
            else:
                write_profile = True

        if write_profile:
            self._write_profile_async(values)

        pending = {k: recording[k] for k in ("quality", "fps")
                   if recording[k] != self._obs_running[k]}
        if pending != self._pending:
            self._pending = pending
            self._banner_dismissed = False
            self._config.set("recording", "profile_dirty", bool(pending))
            self._config.save()
            self._sync_banner()

    def _profile_args(self, values: dict) -> dict:
        recording = values["recording"]
        folder = values["gallery"]["recordings_path"]
        return {
            "recordings_dir": folder or bootstrap.default_recordings_dir(),
            "quality": recording["quality"],
            "fps": recording["fps"],
            "replay_seconds": recording["replay_seconds"],
        }

    def _write_profile_async(self, values: dict) -> None:
        """Write the OBS profile if OBS is closed; otherwise mark it dirty so
        the next OBS restart applies it instead of OBS overwriting it on exit."""
        args = self._profile_args(values)

        def job() -> None:
            error = ""
            try:
                if obs_launcher.is_running():
                    self._config.set("recording", "profile_dirty", True)
                    self._config.save()
                else:
                    with self._profile_lock:
                        obs_setup.write_profile(**args)
                    self._config.set("recording", "profile_dirty", False)
                    self._config.save()
            except Exception as exc:                        # noqa: BLE001
                error = str(exc)
            self._bridge.profile_written.emit(error)
        threading.Thread(target=job, daemon=True, name="SettingsWriteProfile").start()

    def _on_folder_applied(self, live: bool) -> None:
        if live:
            self._folder_row.set_sub(None)
        else:
            self._folder_row.set_sub("This OBS applies the folder after a restart.", T.AMBER)
            self._write_profile_async(self._collect())

    def _on_profile_written(self, error: str) -> None:
        if error:
            self._folder_row.set_sub(f"The OBS profile could not be updated: {error}", T.AMBER)

    # --- the restart banner

    def _sync_banner(self) -> None:
        self._nav[_P_RECORDING].set_dot(bool(self._pending) and self._banner_dismissed)
        if not self._pending or self._banner_dismissed:
            self._slide_banner(False)
            return
        parts = []
        if "quality" in self._pending:
            parts.append(f"Quality set to {_QUALITY_NAMES.get(self._pending['quality'], self._pending['quality'])}")
        if "fps" in self._pending:
            parts.append(f"Frame rate set to {self._pending['fps']} fps")
        self._banner.title.setText(" · ".join(parts))
        self._banner.sub.setText("OBS applies it after a restart. The replay buffer will be cleared.")
        self._banner.sub.setStyleSheet(f"{T.css_font(13)} color: {T.AMBER_TEXT}; background: transparent;")
        self._slide_banner(True)

    def _slide_banner(self, show: bool) -> None:
        slot = self._banner_slot
        target = slot.full_height() if show else 0
        if self._banner_tw is not None:
            self._banner_tw.stop()
        start = slot.height()
        if start == target:
            return
        if not self.isVisible():
            slot.setFixedHeight(target)
            return
        self._stop_page_motion()

        def step(p: float) -> None:
            slot.setFixedHeight(max(0, round(anim.lerp(start, target, p))))
        self._banner_tw = anim.tween(_BANNER_MS if show else 320, step,
                                     _EASE if show else QEasingCurve.Type.InOutCubic)

    def _banner_later(self) -> None:
        self._banner_dismissed = True
        self._sync_banner()

    def _restart_obs(self) -> None:
        if self._restarting:
            return
        self._flush()
        values = self._collect()
        args = self._profile_args(values)
        target = {"quality": args["quality"], "fps": args["fps"]}
        self._restarting = True
        self._banner.set_busy(True)

        def job() -> None:
            error = ""
            # OBS holds its profile in memory and flushes it during WM_CLOSE,
            # so stop OBS completely BEFORE writing basic.ini / recordEncoder.json.
            try:
                if obs_launcher.is_running():
                    if not obs_launcher.stop():
                        error = "OBS did not close in time. Close it manually and try again."
                    else:
                        time.sleep(0.5)
            except Exception as exc:                        # noqa: BLE001
                error = f"OBS could not be stopped: {exc}"
            if not error:
                try:
                    with self._profile_lock:
                        obs_setup.write_profile(**args)
                except Exception as exc:                    # noqa: BLE001
                    error = f"The OBS profile could not be updated: {exc}"
            if not error:
                try:
                    obs_launcher.launch()
                except Exception as exc:                    # noqa: BLE001
                    error = f"OBS could not be restarted: {exc}"
            self._bridge.restart_done.emit(error, target)
        threading.Thread(target=job, daemon=True, name="SettingsRestartOBS").start()

    def _on_restart_done(self, error: str, target: dict) -> None:
        self._restarting = False
        self._banner.set_busy(False)
        if error:
            self._banner.sub.setText(error)
            self._banner.sub.setStyleSheet(f"{T.css_font(13)} color: {T.AMBER};"
                                           " background: transparent;")
            return
        self._obs_running.update(target)
        recording = self._collect()["recording"]
        self._pending = {k: recording[k] for k in ("quality", "fps")
                         if recording[k] != self._obs_running[k]}
        self._config.set("recording", "profile_dirty", bool(self._pending))
        self._config.save()
        self._banner_dismissed = False
        self._sync_banner()
