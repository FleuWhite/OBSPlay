"""
Audio-track lane widgets for the video editor's "Audio" tab.

One _AudioTrackLane per audio stream:

    [keep ✓]  Track N · meta        [ ~~~~ waveform ~~~~ ]        [solo]

The waveform is drawn natively (QPainter) so it themes with the rest of the
editor (green accent #4CAF50), shades silent regions, syncs a playhead with
playback, dims the area outside the trim selection, and seeks on click/drag —
mirroring the conventions in player._Scrubber.

This module is imported by player.py, so it must not import from it; the small
button/toggle widgets it needs are defined locally.
"""
from __future__ import annotations

from PyQt6.QtCore import Qt, QRectF, QPointF, pyqtSignal
from PyQt6.QtGui import QPainter, QColor, QPen, QBrush, QPainterPath
from PyQt6.QtWidgets import QWidget, QHBoxLayout, QVBoxLayout, QLabel

_GREEN      = QColor(76, 175, 80)
_GREEN_DIM  = QColor(76, 175, 80, 110)
_GREY       = QColor(255, 255, 255, 50)
_GREY_FAINT = QColor(255, 255, 255, 22)
_F          = "font-family: 'Segoe UI', sans-serif;"

LANE_H = 48


def _fmt_ms(ms: int) -> str:
    s = max(0, ms) // 1000
    return f"{s // 60:02d}:{s % 60:02d}"


# ---------------------------------------------------------------------------
# Keep toggle — custom rounded checkbox (matches the hand-drawn aesthetic)
# ---------------------------------------------------------------------------

class _KeepToggle(QWidget):
    toggled = pyqtSignal(bool)

    def __init__(self, checked: bool = True) -> None:
        super().__init__()
        self.setFixedSize(20, 20)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._checked = checked

    def is_checked(self) -> bool:
        return self._checked

    def set_checked(self, v: bool) -> None:
        if self._checked != v:
            self._checked = v
            self.update()

    def mousePressEvent(self, e) -> None:
        if e.button() == Qt.MouseButton.LeftButton:
            self._checked = not self._checked
            self.update()
            self.toggled.emit(self._checked)

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        box = QRectF(2, 2, 16, 16)
        if self._checked:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QBrush(_GREEN))
            p.drawRoundedRect(box, 4, 4)
            pen = QPen(QColor(255, 255, 255, 235), 2.0,
                       Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap,
                       Qt.PenJoinStyle.RoundJoin)
            p.setPen(pen)
            p.drawLine(QPointF(6, 10), QPointF(9, 13))
            p.drawLine(QPointF(9, 13), QPointF(14, 6.5))
        else:
            p.setPen(QPen(QColor(255, 255, 255, 70), 1.5))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRoundedRect(box, 4, 4)
        p.end()


# ---------------------------------------------------------------------------
# Solo button — headphones icon, checkable
# ---------------------------------------------------------------------------

class _SoloBtn(QWidget):
    toggled = pyqtSignal(bool)

    def __init__(self) -> None:
        super().__init__()
        self.setFixedSize(30, 30)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip("Listen to this track in the preview")
        self._active  = False
        self._hovered = False

    def set_active(self, v: bool) -> None:
        if self._active != v:
            self._active = v
            self.update()

    def enterEvent(self, _) -> None:
        self._hovered = True; self.update()

    def leaveEvent(self, _) -> None:
        self._hovered = False; self.update()

    def mousePressEvent(self, e) -> None:
        if e.button() == Qt.MouseButton.LeftButton:
            self.toggled.emit(True)      # request: listen to this track

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        cx, cy = self.width() / 2.0, self.height() / 2.0
        if not self.isEnabled():
            col = QColor(255, 255, 255, 45)        # muted / excluded
        elif self._active:
            col = _GREEN
        else:
            col = QColor(255, 255, 255, 235 if self._hovered else 150)
        pen = QPen(col, 1.7, Qt.PenStyle.SolidLine,
                   Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        # Headband arc
        p.drawArc(QRectF(cx - 7, cy - 8, 14, 14), 20 * 16, 140 * 16)
        # Ear cups
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(col))
        p.drawRoundedRect(QRectF(cx - 8.5, cy - 1, 4, 8), 1.6, 1.6)
        p.drawRoundedRect(QRectF(cx + 4.5, cy - 1, 4, 8), 1.6, 1.6)
        p.end()


# ---------------------------------------------------------------------------
# Waveform view
# ---------------------------------------------------------------------------

_SILENCE_THR = 0.02


class _WaveformView(QWidget):
    seek = pyqtSignal(int)

    def __init__(self) -> None:
        super().__init__()
        self.setMinimumHeight(LANE_H - 12)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setMouseTracking(True)
        self._peaks: list[float] = []
        self._loading = True
        self._kept    = True
        self._dur_ms  = 0
        self._pos_ms  = 0
        self._trim_in_ms  = -1
        self._trim_out_ms = -1
        self._hover_x = -1
        self._dragging = False

    # ── data ───────────────────────────────────────────────────────────────
    def set_peaks(self, peaks: list[float]) -> None:
        self._peaks   = peaks or []
        self._loading = False
        self.update()

    def set_failed(self) -> None:
        self._peaks = []
        self._loading = False
        self.update()

    def set_kept(self, v: bool) -> None:
        self._kept = v
        self.update()

    def set_duration(self, ms: int) -> None:
        self._dur_ms = ms; self.update()

    def set_position(self, ms: int) -> None:
        self._pos_ms = ms
        if not self._dragging:
            self.update()

    def set_trim(self, in_ms: int, out_ms: int) -> None:
        self._trim_in_ms, self._trim_out_ms = in_ms, out_ms
        self.update()

    def clear_trim(self) -> None:
        self._trim_in_ms = self._trim_out_ms = -1
        self.update()

    # ── interaction ──────────────────────────────────────────────────────────
    def _ms_at(self, x: float) -> int:
        w = max(1, self.width())
        return int(max(0.0, min(1.0, x / w)) * self._dur_ms)

    def mousePressEvent(self, e) -> None:
        if e.button() == Qt.MouseButton.LeftButton and self._dur_ms > 0:
            self._dragging = True
            self.seek.emit(self._ms_at(e.position().x()))

    def mouseMoveEvent(self, e) -> None:
        self._hover_x = int(e.position().x())
        if self._dragging and self._dur_ms > 0:
            self.seek.emit(self._ms_at(self._hover_x))
        self.setToolTip(_fmt_ms(self._ms_at(self._hover_x)) if self._dur_ms else "")
        self.update()

    def mouseReleaseEvent(self, _) -> None:
        self._dragging = False

    def leaveEvent(self, _) -> None:
        self._hover_x = -1
        self.update()

    # ── paint ─────────────────────────────────────────────────────────────────
    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        w, h = self.width(), self.height()
        cy = h / 2.0
        half = (h / 2.0) - 3.0

        # baseline
        p.setPen(QPen(QColor(255, 255, 255, 22), 1))
        p.drawLine(0, int(cy), w, int(cy))

        if self._loading:
            p.setPen(QPen(QColor(255, 255, 255, 70), 1, Qt.PenStyle.DashLine))
            p.drawLine(0, int(cy), w, int(cy))
            p.setPen(QColor(255, 255, 255, 110))
            p.setFont(self.font())
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "analysing…")
            p.end()
            return

        if not self._peaks:
            p.setPen(QColor(255, 255, 255, 70))
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "no waveform")
            p.end()
            return

        n = len(self._peaks)
        body  = _GREEN if self._kept else _GREY
        quiet = _GREEN_DIM if self._kept else _GREY_FAINT
        p.setPen(Qt.PenStyle.NoPen)

        # one vertical bar per pixel column; bucket = max over the columns' span
        for x in range(w):
            i0 = x * n // w
            i1 = max(i0 + 1, (x + 1) * n // w)
            seg = self._peaks[i0:i1]
            peak = max(seg) if seg else 0.0
            bar = peak * half
            if peak < _SILENCE_THR:
                # render silence as a faint sliver so gaps read clearly
                p.setBrush(QBrush(quiet))
                p.drawRect(x, int(cy) - 1, 1, 2)
            else:
                p.setBrush(QBrush(body))
                p.drawRect(QRectF(x, cy - bar, 1, bar * 2))

        # dim outside the trim selection
        if self._trim_in_ms >= 0 and self._dur_ms > 0:
            p.setBrush(QBrush(QColor(0, 0, 0, 120)))
            in_x  = int(w * self._trim_in_ms  / self._dur_ms)
            out_x = int(w * self._trim_out_ms / self._dur_ms)
            if in_x > 0:
                p.drawRect(0, 0, in_x, h)
            if out_x < w:
                p.drawRect(out_x, 0, w - out_x, h)

        # playhead
        if self._dur_ms > 0:
            px = int(w * self._pos_ms / self._dur_ms)
            p.setPen(QPen(QColor(255, 255, 255, 210), 1))
            p.drawLine(px, 0, px, h)

        # hover guide
        if self._hover_x >= 0 and not self._dragging:
            p.setPen(QPen(QColor(255, 255, 255, 90), 1))
            p.drawLine(self._hover_x, 0, self._hover_x, h)
        p.end()


# ---------------------------------------------------------------------------
# One lane
# ---------------------------------------------------------------------------

class _AudioTrackLane(QWidget):
    keep_changed = pyqtSignal(int, bool)   # audio_index, kept
    solo_changed = pyqtSignal(int, bool)   # audio_index, active
    seek         = pyqtSignal(int)         # ms

    def __init__(self, track: dict) -> None:
        super().__init__()
        self._track = track
        self._ai = track["audio_index"]
        self.setFixedHeight(LANE_H)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(2, 4, 2, 4)
        lay.setSpacing(10)

        self._keep = _KeepToggle(True)
        self._keep.toggled.connect(lambda v: self.keep_changed.emit(self._ai, v))
        lay.addWidget(self._keep, 0, Qt.AlignmentFlag.AlignVCenter)

        # Label column
        info = QVBoxLayout(); info.setSpacing(0); info.setContentsMargins(0, 0, 0, 0)
        title = QLabel(track.get("title") or f"Track {self._ai + 1}")
        title.setStyleSheet(
            f"color: rgba(255,255,255,210); font-size: 12px; font-weight: 600; "
            f"background: transparent; {_F}")
        ch = track.get("channels", 0)
        meta = QLabel(f"{'stereo' if ch == 2 else (str(ch) + 'ch' if ch else '—')}")
        meta.setStyleSheet(
            f"color: rgba(255,255,255,90); font-size: 10px; background: transparent; {_F}")
        info.addWidget(title)
        info.addWidget(meta)
        wrap = QWidget(); wrap.setFixedWidth(118); wrap.setLayout(info)
        lay.addWidget(wrap, 0)

        self._wave = _WaveformView()
        self._wave.seek.connect(self.seek)
        lay.addWidget(self._wave, 1)

        self._solo = _SoloBtn()
        self._solo.toggled.connect(lambda v: self.solo_changed.emit(self._ai, v))
        lay.addWidget(self._solo, 0, Qt.AlignmentFlag.AlignVCenter)

    # ── delegated API ─────────────────────────────────────────────────────────
    @property
    def audio_index(self) -> int:
        return self._ai

    def is_kept(self) -> bool:
        return self._keep.is_checked()

    def set_kept(self, v: bool) -> None:
        self._keep.set_checked(v)
        self._wave.set_kept(v)

    def set_keep_enabled(self, enabled: bool) -> None:
        # used to lock the last remaining kept track so it can't be unchecked
        self._keep.setEnabled(enabled)

    def set_solo_active(self, v: bool) -> None:
        self._solo.set_active(v)

    def set_listen_enabled(self, v: bool) -> None:
        # excluded tracks are silent in the preview -> their listen button is disabled
        self._solo.setEnabled(v)

    def set_peaks(self, peaks: list[float]) -> None:
        self._wave.set_peaks(peaks)

    def set_failed(self) -> None:
        self._wave.set_failed()

    def set_duration(self, ms: int) -> None:
        self._wave.set_duration(ms)

    def set_position(self, ms: int) -> None:
        self._wave.set_position(ms)

    def set_trim(self, in_ms: int, out_ms: int) -> None:
        self._wave.set_trim(in_ms, out_ms)

    def clear_trim(self) -> None:
        self._wave.clear_trim()
