"""
Audio-track rows of the editor timeline, under the filmstrip.

One _AudioTrackLane per audio stream:

    [keep ✓]  Track N · meta        [ ~~~~ waveform ~~~~ ]

The waveform is drawn natively (QPainter) so it themes with the rest of the
editor (lime accent #C6F432), shades silent regions, syncs a playhead with
playback, dims the area outside the trim selection, and seeks on click/drag —
mirroring the conventions in player._Scrubber.

This module is imported by player.py, so it must not import from it; the small
button/toggle widgets it needs are defined locally.
"""
from __future__ import annotations

from PyQt6.QtCore import Qt, QRectF, QPointF, pyqtSignal
from PyQt6.QtGui import QPainter, QColor, QPen, QBrush, QPainterPath
from PyQt6.QtWidgets import QWidget, QHBoxLayout, QVBoxLayout, QLabel

_GREEN      = QColor(198, 244, 50)
_GREEN_DIM  = QColor(198, 244, 50, 90)
_GREY       = QColor(255, 255, 255, 50)
_GREY_FAINT = QColor(255, 255, 255, 22)
_F          = "font-family: 'Segoe UI', sans-serif;"

LANE_H = 42


def _short(label: str) -> str:
    try:
        from core.track_names import short_label
        return short_label(label)
    except Exception:
        return label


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
            pen = QPen(QColor(11, 13, 16), 2.0,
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
        self._gain = 1.0

    # ── data ───────────────────────────────────────────────────────────────
    def set_peaks(self, peaks: list[float]) -> None:
        self._peaks   = peaks or []
        self._loading = False
        # Scale each track to its own loudest moment: game audio, a quiet
        # microphone and a whisper of app audio all show their shape instead
        # of a flat line.  The floor stops a near-silent track's hiss from
        # being blown up to full height.
        top = max(self._peaks) if self._peaks else 0.0
        self._gain = 1.0 / max(top, 0.08)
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
        half = (h / 2.0) - 2.0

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
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        # Bars, 2 px wide with a 1 px gap, mirrored around the centre line —
        # each the loudest moment of its slice, scaled by the track's gain.
        step = 3
        for x in range(0, w, step):
            i0 = x * n // w
            i1 = max(i0 + 1, (x + step) * n // w)
            seg = self._peaks[i0:i1]
            raw = max(seg) if seg else 0.0
            amp = min(1.0, raw * self._gain)
            if raw < _SILENCE_THR:
                p.setBrush(QBrush(quiet))
                p.drawRect(QRectF(x, cy - 1, 2, 2))
            else:
                bar = max(1.5, amp * half)
                p.setBrush(QBrush(body))
                p.drawRoundedRect(QRectF(x, cy - bar, 2, bar * 2), 1, 1)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, False)

        # The selection dim and the playhead are drawn once across every row
        # by the player's timeline overlay (player._TimelineOverlay).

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
        name = track.get("title") or f"Track {self._ai + 1}"
        ch = track.get("channels", 0)
        kind = "stereo" if ch == 2 else ("mono" if ch == 1 else (f"{ch} ch" if ch else ""))
        # What OBS routed here ("Discord") leads; the stream name and layout
        # drop to a faint second line.  Without OBS names: one line as before.
        source = (track.get("source") or "").strip()
        meta = " · ".join(x for x in (name, kind) if x)
        wrap = QWidget(); wrap.setFixedWidth(118)
        info = QVBoxLayout(wrap); info.setContentsMargins(0, 0, 0, 0); info.setSpacing(0)
        info.addStretch(1)
        if source:
            title = QLabel()
            title.setStyleSheet(
                f"color: rgba(242,244,245,230); font-size: 12.5px; background: transparent; {_F}")
            title.ensurePolished()      # stylesheet font before measuring
            title.setText(title.fontMetrics().elidedText(_short(source), Qt.TextElideMode.ElideRight, 118))
            sub = QLabel()
            sub.setStyleSheet(f"color: #7F8790; font-size: 11px; background: transparent; {_F}")
            sub.ensurePolished()
            sub.setText(sub.fontMetrics().elidedText(meta, Qt.TextElideMode.ElideRight, 118))
            info.addWidget(title)
            info.addWidget(sub)
            wrap.setToolTip(f"{source}\n{meta}")
        else:
            title = QLabel(f"{name}" + (f" <span style='color:#7F8790'>· {kind}</span>" if kind else ""))
            title.setTextFormat(Qt.TextFormat.RichText)
            title.setStyleSheet(
                f"color: rgba(242,244,245,230); font-size: 12.5px; background: transparent; {_F}")
            info.addWidget(title)
            wrap.setToolTip(name)
        info.addStretch(1)
        lay.addWidget(wrap, 0)

        self._wave = _WaveformView()
        self._wave.seek.connect(self.seek)
        lay.addWidget(self._wave, 1)

        # Right gutter: 30 + the 10 px layout spacing + 2 px margin = the 42 px
        # the filmstrip row keeps (player._TL_TAIL_W + _RS_PAD), so every row
        # of the timeline shares one time axis.  The player narrows it by the
        # list's scrollbar width when there are more lanes than fit.
        self._tail = QWidget()
        self._tail.setFixedWidth(30)
        lay.addWidget(self._tail)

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

    def set_tail(self, width: int) -> None:
        self._tail.setFixedWidth(max(0, width))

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
