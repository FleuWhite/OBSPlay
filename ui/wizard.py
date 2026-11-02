"""
First-run wizard.

The whole point of OBSPlay's exe is that a friend can double-click it and be
recording, so this asks the smallest set of questions that cannot be guessed —
where clips go and how big they should be — then does everything else itself.

Setup runs on a worker thread: it closes OBS, rewrites configuration and starts
OBS again, which takes several seconds and must not freeze the window.

Visually it follows the shared design system (ui.tokens / ui.theme): cards on
SURFACE, lime for the positive state and the primary action, amber for "OBS
needs your attention".  The choice controls are painted QAbstractButtons in an
exclusive QButtonGroup, so they get radio-button keyboard behaviour (Tab into
the group, arrow keys move the selection, Space selects) and a checked state
that screen readers announce, for free.
"""
from __future__ import annotations

import os

import time

from PyQt6.QtCore import QEasingCurve, QPointF, QRectF, QSize, Qt, QThread, pyqtSignal
from PyQt6.QtGui import QColor, QFont, QIcon, QPainter, QPainterPath, QPen, QPixmap
from PyQt6.QtWidgets import (
    QAbstractButton, QButtonGroup, QCheckBox, QDialog, QFileDialog,
    QGraphicsOpacityEffect, QHBoxLayout, QLabel, QLineEdit, QPushButton,
    QSizePolicy, QStyle, QStyleOptionButton, QVBoxLayout, QWidget,
)

from core import autostart, bootstrap, obs_locator, obs_setup
from ui import anim, glyphs
from ui import tokens as T
from ui.theme import BORDER, ERROR, STYLESHEET

# (name, note, value) — name and note are shown on separate lines of a card.
_QUALITY_CHOICES = (
    ("Balanced", "Good quality, sensible file size", "balanced"),
    ("High", "Best quality, largest files", "high"),
    ("Space saver", "Smallest files", "small"),
)

_REPLAY_CHOICES = (
    ("30 seconds", 30),
    ("1 minute", 60),
    ("3 minutes", 180),
    ("5 minutes", 300),
    ("10 minutes", 600),
)
_DEFAULT_REPLAY_INDEX = 3


def _local_style() -> str:
    """Additions to the shared stylesheet that only the wizard needs.

    Built on demand: css_font() asks QFontDatabase for the families, which
    needs a QApplication — and this module is imported before one exists.
    """
    return f"""
QLabel#section {{
    color: {T.TEXT_2};
    {T.css_font(12, 600)}
}}
QLabel#cardTitle {{
    color: {T.TEXT};
    {T.css_font(14, 600)}
}}
QLabel#cardBody {{
    color: {T.TEXT_DIM};
    {T.css_font(12)}
}}
QLabel#cardWarn {{
    color: {T.AMBER_TEXT};
    {T.css_font(12)}
}}
QLabel#mono {{
    color: {T.TEXT_FAINT};
    {T.css_font(11.5, mono=True)}
}}
QLabel#note {{
    background: rgba(255,255,255,6);
    border: 1px solid rgba(255,255,255,18);
    border-radius: 12px;
    color: {T.TEXT_DIM};
    padding: 10px 14px;
    {T.css_font(12)}
}}
QLabel#error {{
    background: {T.rgba(ERROR, 0.08)};
    border: 1px solid {T.rgba(ERROR, 0.32)};
    border-radius: 12px;
    padding: 10px 14px;
}}
QLabel#progress {{
    color: {T.TEXT_2};
    {T.css_font(12)}
}}
QPushButton#ghost {{
    background: transparent;
    border: 1px solid transparent;
    color: {T.TEXT_DIM};
}}
QPushButton#ghost:hover {{
    background: rgba(255,255,255,13);
    color: {T.TEXT};
}}
QPushButton#ghost:disabled {{ color: {T.TEXT_FAINT}; }}
QPushButton:focus, QPushButton#ghost:focus {{ border-color: rgba(198,244,50,140); }}
QPushButton#primary:focus {{ border: 2px solid rgba(255,255,255,200); }}
QPushButton#small {{ padding: 7px 14px; font-size: 12.5px; }}
QLineEdit:disabled {{ color: {T.TEXT_FAINT}; }}
QCheckBox:disabled {{ color: {T.TEXT_FAINT}; }}
QCheckBox::indicator:focus {{ border-color: rgba(198,244,50,160); }}
QCheckBox::indicator:checked:disabled {{
    background: rgba(198,244,50,90);
    border-color: rgba(198,244,50,0);
}}
"""


class _SetupWorker(QThread):
    progress = pyqtSignal(str)
    finished_ok = pyqtSignal(dict)
    failed = pyqtSignal(str)

    def __init__(self, recordings_dir: str, quality: str, replay_seconds: int) -> None:
        super().__init__()
        self._recordings_dir = recordings_dir
        self._quality = quality
        self._replay_seconds = replay_seconds

    def run(self) -> None:
        try:
            result = bootstrap.run_full_setup(
                recordings_dir=self._recordings_dir,
                quality=self._quality,
                replay_seconds=self._replay_seconds,
                progress=self.progress.emit,
            )
        except bootstrap.SetupError as exc:
            self.failed.emit(str(exc))
        except Exception as exc:                     # noqa: BLE001 — surface anything
            self.failed.emit(f"Unexpected error: {exc}")
        else:
            self.finished_ok.emit(result)


# ───────────────────────────────────────────────────────────── painted pieces


def _keyboard_focus(w: QWidget) -> bool:
    """Focus rings only after the user has navigated with the keyboard, the
    way native Windows controls behave — otherwise the control that happens to
    get initial focus would open the window already outlined."""
    return w.hasFocus() and w.window().testAttribute(
        Qt.WidgetAttribute.WA_KeyboardFocusChange)


class _CheckBox(QCheckBox):
    """Theme checkbox plus a drawn tick — a bare lime square reads as "on"
    only if you already know the convention."""

    def paintEvent(self, e) -> None:
        super().paintEvent(e)
        if not self.isChecked():
            return
        opt = QStyleOptionButton()
        self.initStyleOption(opt)
        r = QRectF(self.style().subElementRect(
            QStyle.SubElement.SE_CheckBoxIndicator, opt, self))
        p = QPainter(self)
        if not self.isEnabled():
            p.setOpacity(0.55)
        glyphs.draw(p, "check", r.adjusted(2, 2, -2, -2), T.qc(T.ON_LIME), 3.0)
        p.end()


class _LogoBadge(QWidget):
    """Lime rounded square with the replay mark — same badge as the quick menu."""

    def __init__(self, size: int = 40) -> None:
        super().__init__()
        self._s = size
        self.setFixedSize(size, size)

    def paintEvent(self, _) -> None:
        s = self._s
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(T.qc(T.LIME))
        p.drawRoundedRect(QRectF(0, 0, s, s), s * 0.28, s * 0.28)
        inset = s * 0.22
        glyphs.draw(p, "logo", QRectF(inset, inset, s - 2 * inset, s - 2 * inset),
                    T.qc(T.ON_LIME), 2.4)
        p.end()


class _StatusMark(QWidget):
    """Round well: lime check when OBS is usable, amber "!" when it is not."""

    def __init__(self) -> None:
        super().__init__()
        self._ok = True
        self.setFixedSize(36, 36)

    def set_ok(self, ok: bool) -> None:
        self._ok = ok
        self.update()

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        tone = T.LIME if self._ok else T.AMBER
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(T.qc(tone, 34))
        p.drawEllipse(QRectF(0, 0, 36, 36))
        if self._ok:
            glyphs.draw(p, "check", QRectF(8, 8, 20, 20), T.qc(tone), 2.6)
        else:
            pen = QPen(T.qc(tone), 2.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
            p.setPen(pen)
            p.drawLine(QPointF(18, 10.5), QPointF(18, 19.5))
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(T.qc(tone))
            p.drawEllipse(QPointF(18, 25), 1.7, 1.7)
        p.end()


class _Card(QWidget):
    """SURFACE card with a hairline border; the border turns amber on "warn"."""

    def __init__(self) -> None:
        super().__init__()
        self._warn = False
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)

    def set_warn(self, warn: bool) -> None:
        self._warn = warn
        self.update()

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        if self._warn:
            p.setBrush(T.qc("#1A1712"))
            p.setPen(QPen(T.qc(T.AMBER, 90), 1))
        else:
            p.setBrush(T.qc(T.SURFACE))
            p.setPen(QPen(T.white(18), 1))
        p.drawRoundedRect(r, T.RADIUS_CARD - 2, T.RADIUS_CARD - 2)
        p.end()


class _QualityCard(QAbstractButton):
    """Radio-style option: dot + name on top, a wrapped note below."""

    def __init__(self, name: str, note: str) -> None:
        super().__init__()
        self._name, self._note = name, note
        self.setText(name)
        self.setCheckable(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setAccessibleName(f"{name} quality")
        self.setAccessibleDescription(note)
        self.setToolTip(note)
        self.setMinimumHeight(80)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def sizeHint(self) -> QSize:
        return QSize(160, 80)

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        if not self.isEnabled():
            p.setOpacity(0.5)
        r = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        lime = T.qc(T.LIME)
        hover = self.underMouse() and self.isEnabled()
        checked = self.isChecked()
        if checked:
            p.setBrush(T.qc(T.LIME, 18))
            p.setPen(QPen(lime, 1.2))
        else:
            p.setBrush(T.white(12 if hover else 5))
            p.setPen(QPen(T.white(46 if hover else 22), 1))
        p.drawRoundedRect(r, 12, 12)
        if _keyboard_focus(self):
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(T.qc(T.LIME_HOVER if checked else T.LIME, 170), 2))
            p.drawRoundedRect(r.adjusted(1.5, 1.5, -1.5, -1.5), 10.5, 10.5)

        # radio dot
        c = QPointF(r.left() + 21, r.top() + 22)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(lime if checked else T.white(90), 1.6))
        p.drawEllipse(c, 7, 7)
        if checked:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(lime)
            p.drawEllipse(c, 3.6, 3.6)

        p.setFont(T.font(13.5, QFont.Weight.DemiBold))
        p.setPen(T.qc(T.TEXT))
        p.drawText(QRectF(r.left() + 38, r.top() + 11, r.width() - 46, 22),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, self._name)
        p.setFont(T.font(12))
        p.setPen(T.qc(T.TEXT_DIM))
        p.drawText(QRectF(r.left() + 14, r.top() + 38, r.width() - 26, r.height() - 44),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop
                   | Qt.TextFlag.TextWordWrap, self._note)
        p.end()


class _Segment(QAbstractButton):
    """One cell of the segmented control."""

    def __init__(self, label: str, group_name: str) -> None:
        super().__init__()
        self.setText(label)
        self.setCheckable(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setAccessibleName(f"{group_name}: {label}")
        self.setMinimumHeight(34)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def sizeHint(self) -> QSize:
        return QSize(96, 34)

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        if not self.isEnabled():
            p.setOpacity(0.5)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        checked = self.isChecked()
        hover = self.underMouse() and self.isEnabled()
        if checked:
            p.setBrush(T.qc(T.LIME, 30))
            p.setPen(QPen(T.qc(T.LIME, 150), 1))
            p.drawRoundedRect(r, 9, 9)
        elif hover:
            p.setBrush(T.white(12))
            p.setPen(Qt.PenStyle.NoPen)
            p.drawRoundedRect(r, 9, 9)
        if _keyboard_focus(self):
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(T.qc(T.LIME, 190), 1.6))
            p.drawRoundedRect(r.adjusted(1, 1, -1, -1), 8, 8)
        p.setFont(T.font(12.5, QFont.Weight.DemiBold if checked else QFont.Weight.Normal))
        p.setPen(T.qc(T.LIME) if checked else T.qc(T.TEXT if hover else T.TEXT_DIM))
        p.drawText(r, Qt.AlignmentFlag.AlignCenter, self.text())
        p.end()


class _ChoiceRow(QWidget):
    """Exclusive row of painted buttons with a combo-like index API."""

    changed = pyqtSignal(int)

    def __init__(self, buttons: list[QAbstractButton], track: bool,
                 accessible_name: str, spacing: int) -> None:
        super().__init__()
        self._track = track
        self.setAccessibleName(accessible_name)
        self._group = QButtonGroup(self)
        self._group.setExclusive(True)
        row = QHBoxLayout(self)
        pad = 3 if track else 0
        row.setContentsMargins(pad, pad, pad, pad)
        row.setSpacing(spacing)
        for i, b in enumerate(buttons):
            self._group.addButton(b, i)
            row.addWidget(b, 1)
        self._group.idToggled.connect(self._on_toggled)

    def _on_toggled(self, index: int, on: bool) -> None:
        if not on:
            return
        # Radio semantics: Tab stops once, on the selected option; arrows move
        # within the row.  Qt only re-applies this on clicks, not on a
        # programmatic setChecked, so keep it in step here for both.
        for b in self._group.buttons():
            b.setFocusPolicy(Qt.FocusPolicy.StrongFocus if self._group.id(b) == index
                             else Qt.FocusPolicy.ClickFocus)
        self.changed.emit(index)

    def current_index(self) -> int:
        return max(0, self._group.checkedId())

    def set_current_index(self, index: int) -> None:
        b = self._group.button(index)
        if b is not None:
            b.setChecked(True)

    def buttons(self) -> list[QAbstractButton]:
        return self._group.buttons()

    def paintEvent(self, _) -> None:
        if not self._track:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        p.setBrush(T.white(8))
        p.setPen(QPen(QColor(BORDER), 1))
        p.drawRoundedRect(r, 12, 12)
        p.end()


class _ActivityBar(QWidget):
    """Thin indeterminate bar: a lime segment sweeping across a faint track.

    Runs only while visible — the frame timer starts in showEvent and stops in
    hideEvent, so a finished or failed setup leaves nothing ticking.  The timer
    is parented to the bar, so destroying the dialog stops it too.

    Stepped by a display-rate timer (ui.anim), not QVariantAnimation, whose
    fixed 60 Hz clock judders on faster monitors.  The phase is computed from
    elapsed time, so a late or dropped frame never slows the sweep down.
    """

    _PERIOD_MS = 1400

    def __init__(self) -> None:
        super().__init__()
        self._phase = 0.0
        self._t0 = 0.0
        self._curve = QEasingCurve(QEasingCurve.Type.InOutCubic)
        self.setFixedHeight(4)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setAccessibleName("Setting up")
        self._timer = anim.precise_timer(self)
        self._timer.timeout.connect(self._tick)

    def is_running(self) -> bool:
        return self._timer.isActive()

    def _tick(self) -> None:
        elapsed = (time.perf_counter() - self._t0) * 1000.0
        self._phase = self._curve.valueForProgress((elapsed % self._PERIOD_MS) / self._PERIOD_MS)
        self.update()

    def showEvent(self, e) -> None:
        super().showEvent(e)
        if not self._timer.isActive():
            self._t0 = time.perf_counter()
            self._phase = 0.0
            self._timer.start()

    def hideEvent(self, e) -> None:
        self._timer.stop()
        super().hideEvent(e)

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(self.rect())
        rad = r.height() / 2
        clip = QPainterPath()
        clip.addRoundedRect(r, rad, rad)
        p.setClipPath(clip)
        p.fillRect(r, T.white(18))
        seg = r.width() * 0.3
        x = -seg + self._phase * (r.width() + seg)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(T.qc(T.LIME))
        p.drawRoundedRect(QRectF(x, 0, seg, r.height()), rad, rad)
        p.end()


def _glyph_icon(name: str, color: str, px: int = 16) -> QIcon:
    pm = QPixmap(px * 2, px * 2)
    pm.setDevicePixelRatio(2.0)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    glyphs.draw(p, name, QRectF(0, 0, px, px), T.qc(color), 2.0)
    p.end()
    return QIcon(pm)


def _section(text: str) -> QLabel:
    label = QLabel(text)
    label.setObjectName("section")
    return label


# ───────────────────────────────────────────────────────────── the dialog


class SetupWizard(QDialog):
    """Returns Accepted with ``result_info`` populated once OBS is configured."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("OBSPlay Setup")
        self.setStyleSheet(STYLESHEET + _local_style())
        self.setMinimumWidth(600)
        self.resize(640, 720)
        self.setWindowFlag(Qt.WindowType.WindowContextHelpButtonHint, False)

        self.result_info: dict = {}
        self._worker: _SetupWorker | None = None
        self._found_obs = False

        self._entrance: list[QWidget] = []
        self._entrance_tween: anim.Tween | None = None
        self._entered = False

        self._build()
        self._detect_obs()

    # ------------------------------------------------------------------ layout

    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(32, 28, 32, 24)
        root.setSpacing(16)

        # --- header ---
        header = QWidget()
        hrow = QHBoxLayout(header)
        hrow.setContentsMargins(0, 0, 0, 4)
        hrow.setSpacing(14)
        hrow.addWidget(_LogoBadge(44), 0, Qt.AlignmentFlag.AlignTop)
        htext = QVBoxLayout()
        htext.setContentsMargins(0, 0, 0, 0)
        htext.setSpacing(2)
        title = QLabel("OBSPlay")
        title.setObjectName("title")
        title.setStyleSheet("font-size: 24px; font-weight: 600;")
        htext.addWidget(title)
        subtitle = QLabel("Instant replays and recording for OBS — set up in one click.")
        subtitle.setObjectName("subtitle")
        subtitle.setWordWrap(True)
        htext.addWidget(subtitle)
        hrow.addLayout(htext, 1)
        root.addWidget(header)
        self._entrance.append(header)

        # --- OBS status card ---
        self._obs_card = _Card()
        orow = QHBoxLayout(self._obs_card)
        orow.setContentsMargins(16, 14, 16, 14)
        orow.setSpacing(14)
        self._status_mark = _StatusMark()
        orow.addWidget(self._status_mark, 0, Qt.AlignmentFlag.AlignTop)
        otext = QVBoxLayout()
        otext.setContentsMargins(0, 0, 0, 0)
        otext.setSpacing(3)
        self._obs_heading = QLabel()
        self._obs_heading.setObjectName("cardTitle")
        otext.addWidget(self._obs_heading)
        self._obs_status = QLabel()
        self._obs_status.setObjectName("mono")
        self._obs_status.setWordWrap(True)
        self._obs_status.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse)
        otext.addWidget(self._obs_status)
        orow.addLayout(otext, 1)

        # Only appears when automatic detection comes up empty — OBS can live on
        # another drive, inside a Steam library, or as a portable unzip.
        self._locate_button = QPushButton("Locate OBS…")
        self._locate_button.setObjectName("small")
        self._locate_button.setIcon(_glyph_icon("search", T.TEXT))
        self._locate_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._locate_button.clicked.connect(self._locate_obs)
        self._locate_button.hide()
        orow.addWidget(self._locate_button, 0, Qt.AlignmentFlag.AlignTop)
        root.addWidget(self._obs_card)
        self._entrance.append(self._obs_card)

        # --- clip settings card ---
        clips = _Card()
        col = QVBoxLayout(clips)
        col.setContentsMargins(20, 18, 20, 20)
        col.setSpacing(8)

        col.addWidget(_section("Save clips to"))
        folder_row = QHBoxLayout()
        folder_row.setSpacing(8)
        self._folder_edit = QLineEdit(bootstrap.default_recordings_dir())
        self._folder_edit.setAccessibleName("Save clips to")
        self._folder_edit.textChanged.connect(self._folder_edit.setToolTip)
        self._folder_edit.setToolTip(self._folder_edit.text())
        folder_row.addWidget(self._folder_edit, 1)
        self._browse_button = QPushButton("Browse…")
        self._browse_button.setIcon(_glyph_icon("folder", T.TEXT))
        self._browse_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._browse_button.setAccessibleName("Browse for clips folder")
        self._browse_button.clicked.connect(self._pick_folder)
        folder_row.addWidget(self._browse_button)
        col.addLayout(folder_row)

        col.addSpacing(10)
        col.addWidget(_section("Recording quality"))
        self._quality_choice = _ChoiceRow(
            [_QualityCard(name, note) for name, note, _ in _QUALITY_CHOICES],
            track=False, accessible_name="Recording quality", spacing=10)
        self._quality_choice.set_current_index(0)
        col.addWidget(self._quality_choice)

        col.addSpacing(10)
        col.addWidget(_section("Instant replay length"))
        self._replay_choice = _ChoiceRow(
            [_Segment(label, "Instant replay length") for label, _ in _REPLAY_CHOICES],
            track=True, accessible_name="Instant replay length", spacing=3)
        self._replay_choice.set_current_index(_DEFAULT_REPLAY_INDEX)
        col.addWidget(self._replay_choice)
        root.addWidget(clips)
        self._entrance.append(clips)

        # --- startup + profile note ---
        extras = QWidget()
        ecol = QVBoxLayout(extras)
        ecol.setContentsMargins(4, 0, 0, 0)
        ecol.setSpacing(10)
        self._autostart_check = _CheckBox("Start OBSPlay when Windows starts")
        self._autostart_check.setChecked(True)
        self._autostart_check.setCursor(Qt.CursorShape.PointingHandCursor)
        ecol.addWidget(self._autostart_check)
        note = QLabel(
            "OBSPlay creates its own OBS profile called “OBSPlay”, so any setup "
            "you already have is left untouched. OBS will restart once to apply it."
        )
        note.setObjectName("note")
        note.setWordWrap(True)
        ecol.addWidget(note)
        root.addWidget(extras)
        self._entrance.append(extras)

        root.addStretch(1)

        # --- error ---
        self._error_label = QLabel("")
        self._error_label.setObjectName("error")
        self._error_label.setWordWrap(True)
        self._error_label.hide()
        root.addWidget(self._error_label)

        # --- footer: progress on the left, actions on the right ---
        footer = QWidget()
        frow = QHBoxLayout(footer)
        frow.setContentsMargins(0, 0, 0, 0)
        frow.setSpacing(10)

        self._progress_box = QWidget()
        pcol = QVBoxLayout(self._progress_box)
        pcol.setContentsMargins(0, 0, 0, 0)
        pcol.setSpacing(8)
        self._progress_label = QLabel("")
        self._progress_label.setObjectName("progress")
        self._progress_label.setWordWrap(True)
        pcol.addWidget(self._progress_label)
        self._progress_bar = _ActivityBar()
        pcol.addWidget(self._progress_bar)
        self._progress_box.hide()
        frow.addWidget(self._progress_box, 1)
        self._footer_stretch = QWidget()       # holds the buttons right when idle
        self._footer_stretch.setSizePolicy(QSizePolicy.Policy.Expanding,
                                           QSizePolicy.Policy.Preferred)
        frow.addWidget(self._footer_stretch, 1)
        frow.addSpacing(8)

        self._cancel_button = QPushButton("Cancel")
        self._cancel_button.setObjectName("ghost")
        self._cancel_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._cancel_button.clicked.connect(self.reject)
        frow.addWidget(self._cancel_button)
        self._start_button = QPushButton("Set up and start")
        self._start_button.setObjectName("primary")
        self._start_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._start_button.setDefault(True)
        self._start_button.clicked.connect(self._start_setup)
        frow.addWidget(self._start_button)
        root.addWidget(footer)
        self._entrance.append(footer)

    def _set_progress_visible(self, visible: bool) -> None:
        self._progress_box.setVisible(visible)
        self._footer_stretch.setVisible(not visible)

    # ------------------------------------------------------------------ entrance

    def showEvent(self, e) -> None:
        super().showEvent(e)
        if not self._entered:
            self._entered = True
            self._play_entrance()

    def _play_entrance(self) -> None:
        """Fade the blocks in one after another, then drop the effects —
        a QGraphicsOpacityEffect left in place renders the widget offscreen
        on every repaint for nothing.

        One linear tween spans the whole stagger and each block reads its own
        eased slice of it; a block's effect is dropped the frame it reaches
        full opacity, and anything left is dropped when the tween ends."""
        dur, step, lead = 260, 70, 30
        ease = QEasingCurve(QEasingCurve.Type.OutCubic)
        pending: list[tuple[QWidget, QGraphicsOpacityEffect, int]] = []
        for i, w in enumerate(self._entrance):
            effect = QGraphicsOpacityEffect(w)
            effect.setOpacity(0.0)
            w.setGraphicsEffect(effect)
            pending.append((w, effect, lead + i * step))
        total = lead + (len(pending) - 1) * step + dur if pending else 1

        def frame(p: float) -> None:
            t = p * total
            for item in list(pending):
                w, effect, delay = item
                k = (t - delay) / dur
                if k <= 0.0:
                    continue
                if k >= 1.0:
                    pending.remove(item)
                    self._drop_effect(w)
                else:
                    effect.setOpacity(ease.valueForProgress(k))

        def done() -> None:
            for w, _effect, _delay in pending:
                self._drop_effect(w)
            pending.clear()
            self._entrance_tween = None

        self._entrance_tween = anim.tween(total, frame, QEasingCurve.Type.Linear, done)

    @staticmethod
    def _drop_effect(widget: QWidget) -> None:
        try:
            widget.setGraphicsEffect(None)
        except RuntimeError:
            pass   # dialog already gone

    # ------------------------------------------------------------------ detection

    def _detect_obs(self) -> None:
        obs_locator.invalidate_cache()
        try:
            version = bootstrap.check_obs()
        except bootstrap.SetupError as exc:
            if isinstance(exc, bootstrap.ObsNotFound):
                heading = "OBS Studio not found"
            elif isinstance(exc, bootstrap.ObsTooOld):
                heading = "This OBS can't be used"
            else:
                heading = "OBS needs attention"
            self._set_obs_state(False, heading, str(exc))
            self._locate_button.show()
            self._start_button.setEnabled(False)
            self._found_obs = False
            return

        install = obs_locator.find_install_dir() or ""
        self._set_obs_state(True, f"Found OBS {version[0]}.{version[1]}.{version[2]}",
                            install)
        self._locate_button.hide()
        self._start_button.setEnabled(True)
        self._found_obs = True

    def _set_obs_state(self, ok: bool, heading: str, detail: str) -> None:
        self._status_mark.set_ok(ok)
        self._obs_card.set_warn(not ok)
        self._obs_heading.setText(heading)
        self._obs_status.setText(detail)
        self._obs_status.setVisible(bool(detail))
        self._set_status_style("mono" if ok else "cardWarn")
        self._obs_card.setAccessibleName(f"{heading}. {detail}" if detail else heading)

    def _set_status_style(self, name: str) -> None:
        self._obs_status.setObjectName(name)
        # Qt only re-evaluates stylesheet selectors after the object name
        # changes if the widget is explicitly re-polished.
        self._obs_status.style().unpolish(self._obs_status)
        self._obs_status.style().polish(self._obs_status)

    def _locate_obs(self) -> None:
        """Let the user point at obs64.exe when detection failed."""
        chosen, _ = QFileDialog.getOpenFileName(
            self, "Select obs64.exe", os.environ.get("ProgramFiles", "C:\\"),
            "OBS Studio (obs64.exe)",
        )
        if not chosen:
            return
        if not obs_locator.looks_like_install(chosen):
            self._show_error(
                "That does not look like an OBS installation. Pick obs64.exe from "
                "the OBS folder — usually bin\\64bit\\obs64.exe."
            )
            return
        self._error_label.hide()
        obs_locator.set_manual_path(chosen)
        self._detect_obs()

    def _pick_folder(self) -> None:
        start = self._folder_edit.text() or os.path.expanduser("~")
        chosen = QFileDialog.getExistingDirectory(self, "Choose where to save clips", start)
        if chosen:
            self._folder_edit.setText(os.path.normpath(chosen))

    # ------------------------------------------------------------------ running

    def _start_setup(self) -> None:
        folder = self._folder_edit.text().strip()
        if not folder:
            self._show_error("Choose a folder for your clips.")
            return
        try:
            os.makedirs(folder, exist_ok=True)
        except OSError as exc:
            self._show_error(f"Cannot use that folder: {exc}")
            return

        self._error_label.hide()
        self._set_inputs_enabled(False)
        self._progress_label.setText("Getting ready…")
        self._set_progress_visible(True)

        quality = _QUALITY_CHOICES[self._quality_choice.current_index()][2]
        replay_seconds = _REPLAY_CHOICES[self._replay_choice.current_index()][1]

        self._worker = _SetupWorker(folder, quality, replay_seconds)
        self._worker.progress.connect(self._progress_label.setText)
        self._worker.finished_ok.connect(self._on_success)
        self._worker.failed.connect(self._on_failure)
        self._worker.start()

    def _on_success(self, result: dict) -> None:
        self._set_progress_visible(False)
        autostart.set_enabled(self._autostart_check.isChecked())
        result["recordings_dir"] = self._folder_edit.text().strip()
        result["autostart"] = self._autostart_check.isChecked()
        # Remember a hand-picked location so later launches skip detection.
        result["obs_path"] = obs_locator.get_manual_path() or ""
        self.result_info = result
        self.accept()

    def _on_failure(self, message: str) -> None:
        self._set_progress_visible(False)
        self._set_inputs_enabled(True)
        self._show_error(message)

    def _show_error(self, message: str) -> None:
        self._error_label.setText(message)
        self._error_label.show()

    def _set_inputs_enabled(self, enabled: bool) -> None:
        # Browse and Locate are included: either one could change the folder
        # or the OBS install underneath a setup that is already running.
        for widget in (self._folder_edit, self._browse_button, self._locate_button,
                       self._quality_choice, self._replay_choice,
                       self._autostart_check, self._start_button):
            widget.setEnabled(enabled)
        self._cancel_button.setEnabled(enabled)

    # ------------------------------------------------------------------ teardown

    def reject(self) -> None:
        if self._worker is not None and self._worker.isRunning():
            return   # mid-setup: closing now would leave OBS half-configured
        super().reject()


def profile_summary(result: dict) -> str:
    """One-line description of what setup produced, for the completion notice."""
    profile = result.get("profile") or {}
    encoder = profile.get("encoder", "")
    friendly = {
        "obs_nvenc_h264_tex": "NVIDIA NVENC",
        "jim_nvenc": "NVIDIA NVENC",
        "h264_texture_amf": "AMD AMF",
        "obs_qsv11_v2": "Intel QuickSync",
        "obs_qsv11": "Intel QuickSync",
        "obs_x264": "CPU (x264)",
    }.get(encoder, encoder)
    width = profile.get("width", 0)
    height = profile.get("height", 0)
    fps = profile.get("fps", 60)
    if width and height:
        return f"{width}×{height} @ {fps} fps · {friendly}"
    return friendly or obs_setup.PROFILE_NAME
