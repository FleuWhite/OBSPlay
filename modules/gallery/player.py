"""
VideoPlayer — floating window with video playback and basic editing (trim / compress).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time as _time_mod

from PyQt6.QtCore import (
    Qt, QObject, QTimer, QUrl, QEvent, QProcess, pyqtSignal, QRectF, QPointF, QPoint,
)
from PyQt6.QtGui import (
    QPainter, QColor, QPen, QBrush, QFont, QPainterPath, QPixmap, QPalette,
    QPolygon, QShortcut, QKeySequence,
)
from PyQt6.QtWidgets import (
    QApplication, QHBoxLayout, QLabel,
    QProgressBar, QPushButton,
    QScrollArea, QSlider, QStackedWidget, QVBoxLayout, QWidget,
)

try:
    from PyQt6.QtMultimedia import QMediaPlayer, QAudioOutput, QMediaMetaData
    from PyQt6.QtMultimediaWidgets import QVideoWidget
    _HAS_MM = True
except ImportError:
    _HAS_MM = False

from modules.gallery import scanner as _scanner
from modules.gallery import audio_tracks as _audio
from modules.gallery import thumbnailer as _thumbnailer
from modules.gallery.track_lane import _AudioTrackLane, LANE_H
from modules.gallery.thumbnailer import _find_ffmpeg
from core import winapi as _winapi

_NO_WIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_BG     = QColor(20, 20, 20)
_HDR_BG = QColor(26, 26, 26)
_BAR_BG = QColor(26, 26, 26)
_EDT_BG = QColor(18, 18, 18)
_F      = "font-family: 'Segoe UI', sans-serif;"
_EDIT_H = 200
_AUDIO_HDR = 92                 # chrome above the lanes (margins + tabs + hint)
_AUDIO_MAX_LANES = 5            # lanes shown before the list scrolls
_QWIDGETSIZE_MAX = 16777215     # Qt's QWIDGETSIZE_MAX — undoes setFixedSize()
_SEEK_STEP_S = 5.0              # arrow-key jump
_QUEUE_H = 26                   # export-queue strip inside the edit panel
_SEEK_STEP_MS = 5000            # arrow-key jump
_SCRUB_SEEK_INTERVAL_MS = 33     # coalesced preview seeks (~30 fps)
_SCRUB_PREVIEW_QUANTUM_MS = 200  # nearby positions share a cached preview
_SCRUB_PREVIEW_CACHE_SIZE = 16
_PLAYBACK_RATES = (0.1, 0.25, 0.5, 0.75, 1.0, 1.25, 1.5, 2.0,
                   3.0, 4.0, 6.0, 8.0, 10.0)
_TIME_RE = re.compile(rb"time=(\d+):(\d+):([\d.]+)")


def _fmt_ms(ms: int) -> str:
    s = ms // 1000
    m, s = divmod(s, 60)
    h, m = divmod(m, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


# ---------------------------------------------------------------------------
# Export-path helpers — trim/compress write into <recordings_root>/<subdir>/
# instead of prompting the user with a file dialog.
# ---------------------------------------------------------------------------

_CONFIG_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "config.json",
)


def _recordings_root(source_path: str) -> str:
    """Return the OBS recordings root, falling back to the source's parent."""
    try:
        with open(_CONFIG_PATH, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        root = (cfg.get("gallery") or {}).get("recordings_path", "")
        if root and os.path.isdir(root):
            return root
    except Exception:
        pass
    return os.path.dirname(source_path)


def _ensure_export_dir(source_path: str, subname: str) -> str:
    root = _recordings_root(source_path)
    folder = os.path.join(root, subname)
    os.makedirs(folder, exist_ok=True)
    return folder


def _unique_export_path(folder: str, basename: str, suffix: str,
                        ext: str = ".mp4") -> str:
    """Pick <folder>/<basename>_<suffix><ext>, appending _1, _2… on collision."""
    base = f"{basename}_{suffix}"
    candidate = os.path.join(folder, base + ext)
    i = 1
    while os.path.exists(candidate):
        candidate = os.path.join(folder, f"{base}_{i}{ext}")
        i += 1
    return candidate


def _terminate_proc(proc: subprocess.Popen) -> None:
    """Stop an ffmpeg run — terminate(), escalating to kill() if it lingers."""
    try:
        proc.terminate()
        proc.wait(timeout=3)
    except Exception:
        try:
            proc.kill()
            proc.wait(timeout=2)
        except Exception:
            pass


def _solid_bg(w: QWidget, c: QColor = _BG) -> None:
    w.setAutoFillBackground(True)
    pal = w.palette()
    pal.setColor(QPalette.ColorRole.Window, c)
    pal.setColor(QPalette.ColorRole.Base,   c)
    w.setPalette(pal)


# ---------------------------------------------------------------------------
# Hand-drawn icon button
# ---------------------------------------------------------------------------

class _IBtn(QWidget):
    clicked = pyqtSignal()

    def __init__(self, kind: str, size: int = 34) -> None:
        super().__init__()
        self.setFixedSize(size, size)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._kind    = kind
        self._hovered = False

    def set_kind(self, kind: str) -> None:
        if self._kind != kind:
            self._kind = kind
            self.update()

    def enterEvent(self, _) -> None:
        self._hovered = True
        self.update()

    def leaveEvent(self, _) -> None:
        self._hovered = False
        self.update()

    def mousePressEvent(self, e) -> None:
        if e.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        s  = self.width()
        cx, cy = s / 2.0, s / 2.0
        a = 240 if self._hovered else 175

        pen = QPen(QColor(255, 255, 255, a), 1.6,
                   Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap,
                   Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)

        if self._kind == "play":
            path = QPainterPath()
            path.moveTo(cx - 5, cy - 9)
            path.lineTo(cx - 5, cy + 9)
            path.lineTo(cx + 9, cy)
            path.closeSubpath()
            p.fillPath(path, QColor(255, 255, 255, a))

        elif self._kind == "pause":
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QBrush(QColor(255, 255, 255, a)))
            p.drawRoundedRect(QRectF(cx - 7, cy - 9, 5, 18), 1.5, 1.5)
            p.drawRoundedRect(QRectF(cx + 2,  cy - 9, 5, 18), 1.5, 1.5)

        elif self._kind == "volume":
            path = QPainterPath()
            path.moveTo(cx - 7, cy - 3)
            path.lineTo(cx - 3, cy - 3)
            path.lineTo(cx + 2, cy - 8)
            path.lineTo(cx + 2, cy + 8)
            path.lineTo(cx - 3, cy + 3)
            path.lineTo(cx - 7, cy + 3)
            path.closeSubpath()
            p.fillPath(path, QColor(255, 255, 255, a))
            p.setPen(pen)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawArc(QRectF(cx + 3, cy - 4, 5, 8), -60 * 16, 120 * 16)
            p.drawArc(QRectF(cx + 5, cy - 7, 7, 14), -60 * 16, 120 * 16)

        elif self._kind == "mute":
            path = QPainterPath()
            path.moveTo(cx - 7, cy - 3)
            path.lineTo(cx - 3, cy - 3)
            path.lineTo(cx + 2, cy - 8)
            path.lineTo(cx + 2, cy + 8)
            path.lineTo(cx - 3, cy + 3)
            path.lineTo(cx - 7, cy + 3)
            path.closeSubpath()
            p.fillPath(path, QColor(255, 255, 255, a))
            p.setPen(pen)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawLine(QPointF(cx + 4, cy - 5), QPointF(cx + 10, cy + 5))
            p.drawLine(QPointF(cx + 10, cy - 5), QPointF(cx + 4, cy + 5))

        elif self._kind == "folder":
            p.setPen(pen)
            path = QPainterPath()
            path.moveTo(cx - 9, cy - 1)
            path.lineTo(cx - 9, cy - 5)
            path.lineTo(cx - 2, cy - 5)
            path.lineTo(cx + 1, cy - 1)
            p.drawPath(path)
            p.drawRoundedRect(QRectF(cx - 9, cy - 1, 18, 10), 2, 2)

        elif self._kind == "scissors":
            # Upright scissors: two finger rings at the bottom, blades crossing
            # above them.  Kept inside ±9 of the centre so the glyph carries the
            # same optical weight as play/folder/expand and never clips.
            p.setPen(pen)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawEllipse(QRectF(cx - 8, cy + 3, 6, 6))
            p.drawEllipse(QRectF(cx + 2, cy + 3, 6, 6))
            p.drawLine(QPointF(cx - 2.9, cy + 3.9), QPointF(cx + 3.6, cy - 9))
            p.drawLine(QPointF(cx + 2.9, cy + 3.9), QPointF(cx - 3.6, cy - 9))
            # Pivot rivet where the blades meet
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QBrush(QColor(255, 255, 255, a)))
            p.drawEllipse(QRectF(cx - 1.3, cy - 3.2, 2.6, 2.6))

        elif self._kind == "camera":
            p.setPen(pen)
            hump = QPainterPath()
            hump.moveTo(cx - 4.5, cy - 4)
            hump.lineTo(cx - 3,   cy - 7.5)
            hump.lineTo(cx + 3,   cy - 7.5)
            hump.lineTo(cx + 4.5, cy - 4)
            p.drawPath(hump)
            p.drawRoundedRect(QRectF(cx - 9, cy - 4, 18, 12), 2.5, 2.5)
            p.drawEllipse(QRectF(cx - 3.4, cy - 1.4, 6.8, 6.8))

        elif self._kind == "close":
            p.setPen(pen)
            p.drawLine(QPointF(cx - 6, cy - 6), QPointF(cx + 6, cy + 6))
            p.drawLine(QPointF(cx + 6, cy - 6), QPointF(cx - 6, cy + 6))

        elif self._kind == "camera":
            p.setPen(pen)
            p.setBrush(Qt.BrushStyle.NoBrush)
            # Body with the little viewfinder bump, then the lens
            path = QPainterPath()
            path.moveTo(cx - 3.5, cy - 6)
            path.lineTo(cx - 2.5, cy - 8)
            path.lineTo(cx + 2.5, cy - 8)
            path.lineTo(cx + 3.5, cy - 6)
            p.drawPath(path)
            p.drawRoundedRect(QRectF(cx - 9, cy - 6, 18, 13), 2.5, 2.5)
            p.drawEllipse(QRectF(cx - 3.5, cy - 3.5, 7, 7))

        elif self._kind in ("expand", "collapse"):
            # Four L-shaped corners.  "expand" points them outward (enter
            # fullscreen), "collapse" tucks them inward (leave fullscreen).
            p.setPen(pen)
            out = self._kind == "expand"
            far, near = (9, 4) if out else (4, 9)
            for sx, sy in ((-1, -1), (1, -1), (1, 1), (-1, 1)):
                path = QPainterPath()
                path.moveTo(cx + sx * far,  cy + sy * near)
                path.lineTo(cx + sx * far,  cy + sy * far)
                path.lineTo(cx + sx * near, cy + sy * far)
                p.drawPath(path)

        p.end()


# ---------------------------------------------------------------------------
# Progress scrubber
# ---------------------------------------------------------------------------

class _Scrubber(QWidget):
    seek         = pyqtSignal(int)
    seek_started = pyqtSignal()
    seek_ended   = pyqtSignal()

    def __init__(self) -> None:
        super().__init__()
        self.setFixedHeight(18)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._pos_ms      = 0
        self._dur_ms      = 0
        self._dragging    = False
        self._hover_x     = -1
        self._trim_in_ms  = -1
        self._trim_out_ms = -1

    def set_position(self, ms: int) -> None:
        if not self._dragging:
            self._pos_ms = ms
            self.update()

    def set_duration(self, ms: int) -> None:
        self._dur_ms = ms
        self.update()

    def set_trim(self, in_ms: int, out_ms: int) -> None:
        """Confine the playhead to [in_ms, out_ms] and mark the range on screen.

        A set range is always a hard limit: the caller only sets it while the
        Trim tab is on screen, where everything outside the selection is dead.
        """
        self._trim_in_ms  = in_ms
        self._trim_out_ms = out_ms
        self._pos_ms = self._clamp(self._pos_ms)
        self.update()

    def clear_trim(self) -> None:
        self._trim_in_ms  = -1
        self._trim_out_ms = -1
        self.update()

    def is_restricted(self) -> bool:
        return self._trim_in_ms >= 0 and self._dur_ms > 0

    def _clamp(self, ms: int) -> int:
        if self.is_restricted():
            return max(self._trim_in_ms, min(self._trim_out_ms, ms))
        return ms

    def _frac(self) -> float:
        return self._pos_ms / self._dur_ms if self._dur_ms > 0 else 0.0

    def _frac_at(self, x: float) -> float:
        return max(0.0, min(1.0, x / self.width()))

    def _ms_at(self, x: float) -> int:
        return self._clamp(int(self._frac_at(x) * self._dur_ms))

    def mousePressEvent(self, e) -> None:
        if e.button() == Qt.MouseButton.LeftButton:
            self._dragging = True
            self._pos_ms = self._ms_at(e.position().x())
            self.update()
            self.seek_started.emit()
            self.seek.emit(self._pos_ms)

    def mouseMoveEvent(self, e) -> None:
        self._hover_x = int(e.position().x())
        if self._dragging:
            self._pos_ms = self._ms_at(self._hover_x)
            self.update()
            self.seek.emit(self._pos_ms)
        else:
            self.update()

    def mouseReleaseEvent(self, _) -> None:
        was_dragging = self._dragging
        self._dragging = False
        if was_dragging:
            self.seek_ended.emit()

    def leaveEvent(self, _) -> None:
        self._hover_x = -1
        self.update()

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        cy = self.height() // 2
        w  = self.width()
        h  = self.height()
        restricted = self.is_restricted()
        in_x  = int(w * self._trim_in_ms  / self._dur_ms) if restricted else 0
        out_x = int(w * self._trim_out_ms / self._dur_ms) if restricted else w

        # Track
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(QColor(255, 255, 255, 35)))
        p.drawRoundedRect(0, cy - 2, w, 4, 2, 2)

        # Filled portion — measured from the range start, so the bar reads as
        # progress through the selection rather than through the whole clip.
        filled = int(w * self._frac())
        if filled > in_x:
            p.setBrush(QBrush(QColor(76, 175, 80)))
            p.drawRoundedRect(in_x, cy - 2, filled - in_x, 4, 2, 2)

        if restricted:
            # Dead zones: dim the full strip height, not just the 4px track —
            # the greyed-out area is where clicks and drags refuse to go.
            p.setBrush(QBrush(QColor(0, 0, 0, 150)))
            if in_x > 0:
                p.drawRect(0, 0, in_x, h)
            if out_x < w:
                p.drawRect(out_x, 0, w - out_x, h)

            # Boundary posts with a flag pointing into the live range
            for mx, inward in ((in_x, 1), (out_x, -1)):
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QBrush(QColor(255, 255, 255, 215)))
                p.drawRect(mx - 1, 0, 2, h)
                p.drawPolygon(QPolygon([
                    QPoint(mx, 0), QPoint(mx + inward * 6, 0), QPoint(mx, 6)]))

        # Playhead handle
        if self._hover_x >= 0 or self._dragging:
            hx = int(w * self._frac())
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QBrush(QColor(255, 255, 255, 240)))
            p.drawEllipse(hx - 7, cy - 7, 14, 14)
        p.end()


# ---------------------------------------------------------------------------
# Range scrubber — trim in/out selection
# ---------------------------------------------------------------------------

_RS_PAD = 7   # horizontal padding so handles don't clip at edges


class _RangeScrubber(QWidget):
    handle_moved = pyqtSignal(int)   # ms position of the dragged handle

    def __init__(self) -> None:
        super().__init__()
        self.setFixedHeight(22)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._dur_ms = 0
        self._in_ms  = 0
        self._out_ms = 0
        self._pos_ms = 0
        self._drag   = None   # "in" | "out" | None

    def set_duration(self, ms: int) -> None:
        self._dur_ms = ms
        self._in_ms  = 0
        self._out_ms = ms
        self.update()

    def set_position(self, ms: int) -> None:
        self._pos_ms = ms
        self.update()

    def set_in(self, ms: int) -> None:
        self._in_ms = max(0, min(ms, max(0, self._out_ms - 500)))
        self.update()

    def set_out(self, ms: int) -> None:
        self._out_ms = min(self._dur_ms, max(self._in_ms + 500, ms))
        self.update()

    def get_in(self)  -> int: return self._in_ms
    def get_out(self) -> int: return self._out_ms

    def _track_w(self) -> int:
        return max(1, self.width() - 2 * _RS_PAD)

    def _ms_to_x(self, ms: int) -> float:
        return _RS_PAD + (ms / self._dur_ms * self._track_w() if self._dur_ms else 0.0)

    def _x_to_ms(self, x: float) -> int:
        frac = max(0.0, min(1.0, (x - _RS_PAD) / self._track_w()))
        return int(frac * self._dur_ms)

    def mousePressEvent(self, e) -> None:
        if not self._dur_ms:
            return
        x     = e.position().x()
        in_x  = self._ms_to_x(self._in_ms)
        out_x = self._ms_to_x(self._out_ms)
        self._drag = "in" if abs(x - in_x) <= abs(x - out_x) else "out"
        self._move_drag(x)

    def mouseMoveEvent(self, e) -> None:
        if self._drag:
            self._move_drag(e.position().x())

    def mouseReleaseEvent(self, _) -> None:
        self._drag = None

    def _move_drag(self, x: float) -> None:
        ms = self._x_to_ms(x)
        if self._drag == "in":
            self.set_in(ms)
            self.handle_moved.emit(self._in_ms)
        else:
            self.set_out(ms)
            self.handle_moved.emit(self._out_ms)

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        cy = self.height() // 2
        w  = self.width()

        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(QColor(255, 255, 255, 28)))
        p.drawRoundedRect(_RS_PAD, cy - 2, w - 2 * _RS_PAD, 4, 2, 2)

        if self._dur_ms > 0:
            in_x  = int(self._ms_to_x(self._in_ms))
            out_x = int(self._ms_to_x(self._out_ms))

            # Selected range
            p.setBrush(QBrush(QColor(76, 175, 80, 160)))
            p.drawRect(in_x, cy - 2, out_x - in_x, 4)

            # Playhead
            px = int(self._ms_to_x(self._pos_ms))
            p.setBrush(QBrush(QColor(255, 255, 255, 150)))
            p.drawRect(px - 1, cy - 7, 2, 14)

            # Handles
            for hx in (in_x, out_x):
                p.setBrush(QBrush(QColor(255, 255, 255)))
                p.drawEllipse(hx - 6, cy - 6, 12, 12)
        p.end()


# ---------------------------------------------------------------------------
# Edit panel (trim + compress tabs)
# ---------------------------------------------------------------------------

# (label, crf, size_factor_vs_source, quality_note, shakal_opts)
# size_factor: empirical ratio of output size to source for OBS recordings
# x264 CRF re-encode of NVENC/high-bitrate source — calibrated conservatively (lean high)
# shakal_opts: extra degradation for the meme "Shakal" preset, or None.
#   "vf" -> ffmpeg video filter (downscale);  "ab"/"ar" -> crunched audio bitrate / rate
_PRESETS = [
    ("Sharp",    18, 0.45,  "near-lossless", None),
    ("Balanced", 26, 0.12,  "good quality",  None),
    ("Compact",  32, 0.055, "smaller file",  None),
    # Shakal: deep-fried meme quality. Downscale to 360p (smooth bilinear, not blocky)
    # + a high quantizer, and lightly crunch the audio — degraded but still watchable.
    ("Shakal",   40, 0.03,  "deep-fried",
        {"vf": "scale=-2:360", "ab": "64k", "ar": "32000"}),
]

# Trim-only stream-copy mode.  It deliberately stays out of _PRESETS because
# those entries are also used by Compress, where a no-reencode mode makes no
# sense.  None is the sentinel stored in _trim_crf for this mode.
_INSTA_TRIM_LABEL = "Insta"
_INSTA_TRIM_NOTE = "instant · original quality · no re-encode"


def _shakal_opts(crf: int) -> dict | None:
    """Extra degradation options for the preset identified by ``crf``, if any."""
    for _, c, _, _, opts in _PRESETS:
        if c == crf:
            return opts
    return None


class _ExportJob:
    """One queued ffmpeg export.

    Everything except the output path is snapshotted when the job is queued, so
    later edits to the trim handles or track selection can't rewrite a job that
    is already waiting.  The path is picked at start instead: two identical jobs
    queued back to back would otherwise both resolve to the same free filename.
    """

    def __init__(self, kind: str, src: str, subdir: str, suffix: str,
                 dur_s: float, label: str, build_args) -> None:
        self.kind      = kind      # "trim" | "compress"
        self.src       = src
        self.subdir    = subdir    # <recordings_root>/<subdir>/
        self.suffix    = suffix    # filename suffix
        self.dur_s     = dur_s     # output duration — drives the progress %
        self.label     = label     # "Trimming" / "Compressing"
        self.build     = build_args   # (out_path) -> ffmpeg argv after "-y"
        self.out       = ""
        self.proc: "subprocess.Popen | None" = None
        self.thread: "threading.Thread | None" = None
        self.kill_job_handle: "int | None" = None
        self.cancelled = False


class _EditPanel(QWidget):
    # Signals for thread-safe UI updates from background threads
    _sig_status      = pyqtSignal(str)
    _sig_progress    = pyqtSignal(int)
    _sig_export_done = pyqtSignal(str, bool, str)  # message, ok, path  (compress)
    _sig_trim_progress = pyqtSignal(int)           # pct  (trim)
    _sig_trim_done   = pyqtSignal(str, bool, str)  # message, ok, path  (trim)
    _sig_job_done    = pyqtSignal(object, bool)    # _ExportJob, ok
    _sig_tracks      = pyqtSignal(str, list)       # path, list[track dict]
    _sig_peaks       = pyqtSignal(str, int, list)  # path, audio_index, peaks

    def __init__(self, player: "VideoPlayer") -> None:
        super().__init__()
        self.setFixedHeight(_EDIT_H)
        _solid_bg(self, _EDT_BG)
        self._player        = player
        self._crf           = 26
        self._compress_path = ""   # SOURCE being exported (drives the in-player bar)
        self._export_out    = ""   # DESTINATION file (drives the gallery tile)

        # Export queue — one ffmpeg at a time, the rest wait their turn
        self._queue: list[_ExportJob] = []
        self._active: "_ExportJob | None" = None

        # Audio-track state
        self._tracks: list[dict] = []
        self._lanes:  list[_AudioTrackLane] = []
        self._tracks_path = ""             # path the current lanes belong to
        self._solo_ai: int | None = None   # audio_index currently soloed in preview
        self._peaks_in_flight = 0          # running peak-extraction ffmpeg jobs
        # The playhead seeds the trim-in point once per loaded video.  Moving
        # between edit tabs must not overwrite the selection the user already
        # saw or adjusted.
        self._trim_in_initialized = False

        self._sig_status.connect(self._apply_status)
        self._sig_progress.connect(self._apply_progress)
        self._sig_export_done.connect(self._apply_done)
        self._sig_trim_progress.connect(self._apply_trim_progress)
        self._sig_trim_done.connect(self._apply_trim_done)
        self._sig_job_done.connect(self._on_job_done)
        self._sig_tracks.connect(self._on_tracks_ready)
        self._sig_peaks.connect(self._on_peaks_ready)

        self._build()

    # ── build ────────────────────────────────────────────────────────────────

    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 10, 16, 10)
        root.setSpacing(8)

        # Divider at top
        div = QWidget(); div.setFixedHeight(1)
        _solid_bg(div, QColor(255, 255, 255, 14))
        root.addWidget(div)

        # Tab row + status label
        tab_row = QHBoxLayout()
        tab_row.setSpacing(4)
        tab_row.setContentsMargins(0, 0, 0, 0)

        self._tab_trim  = self._tab_btn("Trim", True)
        self._tab_comp  = self._tab_btn("Compress", False)
        self._tab_audio = self._tab_btn("Audio", False)
        self._tab_trim.clicked.connect(lambda: self._switch(0))
        self._tab_comp.clicked.connect(lambda: self._switch(1))
        self._tab_audio.clicked.connect(lambda: self._switch(2))
        tab_row.addWidget(self._tab_trim)
        tab_row.addWidget(self._tab_comp)
        tab_row.addWidget(self._tab_audio)
        tab_row.addStretch()

        self._status_lbl = QLabel("")
        self._status_lbl.setStyleSheet(
            f"color: rgba(255,255,255,150); font-size: 11px; background: transparent; {_F}")
        tab_row.addWidget(self._status_lbl)
        root.addLayout(tab_row)

        self._queue_bar = self._build_queue_bar()
        self._queue_bar.setVisible(False)
        root.addWidget(self._queue_bar)

        # Content stack
        self._stack = QStackedWidget()
        _solid_bg(self._stack, _EDT_BG)
        self._stack.addWidget(self._build_trim_page())
        self._stack.addWidget(self._build_compress_page())
        self._stack.addWidget(self._build_audio_page())
        root.addWidget(self._stack, 1)

    def _build_queue_bar(self) -> QWidget:
        bar = QWidget()
        bar.setFixedHeight(_QUEUE_H)
        _solid_bg(bar, _EDT_BG)
        lay = QHBoxLayout(bar)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)

        self._queue_lbl = QLabel("")
        self._queue_lbl.setStyleSheet(
            f"color: rgba(255,255,255,190); font-size: 11px; background: transparent; {_F}")
        lay.addWidget(self._queue_lbl, 1)

        self._btn_clear_queue = QPushButton("Clear queue")
        self._btn_clear_queue.setFixedHeight(22)
        self._btn_clear_queue.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_clear_queue.setStyleSheet(self._ghost_style())
        self._btn_clear_queue.clicked.connect(self._cancel_queued)
        lay.addWidget(self._btn_clear_queue)

        self._btn_cancel = QPushButton("✕  Cancel export")
        self._btn_cancel.setFixedHeight(22)
        self._btn_cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_cancel.setStyleSheet(self._danger_style())
        self._btn_cancel.clicked.connect(self._cancel_active)
        lay.addWidget(self._btn_cancel)
        return bar

    def _tab_btn(self, label: str, active: bool) -> QPushButton:
        btn = QPushButton(label)
        btn.setFixedHeight(24)
        btn.setCheckable(True)
        btn.setChecked(active)
        self._refresh_tab_style(btn, active)
        return btn

    def _refresh_tab_style(self, btn: QPushButton, active: bool) -> None:
        btn.setStyleSheet(f"""
            QPushButton {{
                background: {'rgba(255,255,255,16)' if active else 'transparent'};
                border: 1px solid rgba(255,255,255,{'30' if active else '12'});
                border-radius: 4px;
                color: rgba(255,255,255,{'210' if active else '110'});
                font-size: 11px; padding: 0 12px; {_F}
            }}
            QPushButton:hover {{
                background: rgba(255,255,255,20);
                color: rgba(255,255,255,200);
            }}
        """)

    def _switch(self, index: int) -> None:
        previous = self._stack.currentIndex()
        self._stack.setCurrentIndex(index)
        if index == 0 and previous != 0 and self.isVisible():
            self.initialize_trim_in_from_position(self._player.current_position_ms())
        self._refresh_tab_style(self._tab_trim,  index == 0)
        self._refresh_tab_style(self._tab_comp,  index == 1)
        self._refresh_tab_style(self._tab_audio, index == 2)
        self._player._sync_scrubber_trim()
        if index == 2:
            self._sync_lane_trim()
        # Audio tab needs more vertical room than trim/compress
        self.setFixedHeight(self.preferred_height())
        self._player._resize_for_edit()

    # ── Trim page ─────────────────────────────────────────────────────────────

    def _build_trim_page(self) -> QWidget:
        page = QWidget(); _solid_bg(page, _EDT_BG)
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 4, 0, 0)
        lay.setSpacing(6)

        self._range_scrubber = _RangeScrubber()
        self._range_scrubber.handle_moved.connect(self._on_handle_moved)
        lay.addWidget(self._range_scrubber)

        # Quality preset row
        preset_row = QHBoxLayout(); preset_row.setSpacing(6)
        self._trim_preset_btns: list[tuple[QPushButton, int | None]] = []
        trim_presets = [(_INSTA_TRIM_LABEL, None)] + [
            (label, crf) for label, crf, *_ in _PRESETS
        ]
        for label, crf in trim_presets:
            btn = QPushButton(label)
            btn.setFixedHeight(26)
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _, c=crf: self._select_trim_preset(c))
            self._trim_preset_btns.append((btn, crf))
            preset_row.addWidget(btn)
        preset_row.addStretch()
        lay.addLayout(preset_row)

        self._trim_desc = QLabel("near-lossless")
        self._trim_desc.setStyleSheet(
            f"color: rgba(255,255,255,90); font-size: 11px; background: transparent; {_F}")
        lay.addWidget(self._trim_desc)
        self._trim_crf = 18
        self._select_trim_preset(18)  # default: Sharp

        # Export row
        exp = QHBoxLayout()
        self._trim_dur_lbl = QLabel("Duration: 00:00")
        self._trim_dur_lbl.setStyleSheet(
            f"color: rgba(255,255,255,90); font-size: 11px; background: transparent; {_F}")
        btn_exp = QPushButton("Export Trim")
        btn_exp.setFixedHeight(28)
        btn_exp.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_exp.setStyleSheet(self._accent_style())
        btn_exp.clicked.connect(self._do_trim)
        exp.addWidget(self._trim_dur_lbl)
        exp.addStretch()
        exp.addWidget(btn_exp)
        lay.addLayout(exp)

        return page

    # ── Compress page ─────────────────────────────────────────────────────────

    def _build_compress_page(self) -> QWidget:
        page = QWidget(); _solid_bg(page, _EDT_BG)
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 4, 0, 0)
        lay.setSpacing(6)

        # Preset buttons
        preset_row = QHBoxLayout(); preset_row.setSpacing(6)
        self._preset_btns: list[tuple[QPushButton, int]] = []
        for label, crf, *_ in _PRESETS:
            btn = QPushButton(label)
            btn.setFixedHeight(26)
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _, c=crf: self._select_preset(c))
            self._preset_btns.append((btn, crf))
            preset_row.addWidget(btn)
        preset_row.addStretch()
        lay.addLayout(preset_row)

        # Description — must exist before _select_preset
        self._comp_desc = QLabel("good quality")
        self._comp_desc.setStyleSheet(
            f"color: rgba(255,255,255,90); font-size: 11px; background: transparent; {_F}")
        lay.addWidget(self._comp_desc)
        self._size_estimates: dict[int, int] = {}  # crf → MB
        self._select_preset(26)  # default: Balanced

        # Progress bar (full-width, shown during export)
        self._prog_bar = QProgressBar()
        self._prog_bar.setFixedHeight(10)
        self._prog_bar.setRange(0, 100)
        self._prog_bar.setValue(0)
        self._prog_bar.setTextVisible(False)
        self._prog_bar.setStyleSheet("""
            QProgressBar {
                background: rgba(255,255,255,20);
                border: none; border-radius: 5px;
            }
            QProgressBar::chunk {
                background: rgba(76,175,80,220); border-radius: 5px;
            }
        """)
        self._prog_bar.setVisible(False)
        lay.addWidget(self._prog_bar)

        # Hint — visible only during export
        self._hint_lbl = QLabel("You can close this window — export continues in the background")
        self._hint_lbl.setStyleSheet(
            f"color: rgba(255,255,255,160); font-size: 12px; background: transparent; {_F}")
        self._hint_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._hint_lbl.setVisible(False)
        lay.addWidget(self._hint_lbl)

        # Export button row
        bot = QHBoxLayout(); bot.setSpacing(10)
        bot.addStretch()
        self._btn_exp = QPushButton("Export Compressed")
        self._btn_exp.setFixedHeight(28)
        self._btn_exp.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_exp.setStyleSheet(self._accent_style())
        self._btn_exp.clicked.connect(self._do_compress)
        bot.addWidget(self._btn_exp)
        lay.addLayout(bot)

        return page

    # ── Audio page ──────────────────────────────────────────────────────────

    def _build_audio_page(self) -> QWidget:
        page = QWidget(); _solid_bg(page, _EDT_BG)
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 4, 0, 0)
        lay.setSpacing(6)

        self._audio_hint = QLabel("Analysing audio tracks…")
        self._audio_hint.setStyleSheet(
            f"color: rgba(255,255,255,120); font-size: 11px; background: transparent; {_F}")
        lay.addWidget(self._audio_hint)

        self._lanes_box = QWidget(); _solid_bg(self._lanes_box, _EDT_BG)
        self._lanes_lay = QVBoxLayout(self._lanes_box)
        self._lanes_lay.setContentsMargins(0, 0, 6, 0)
        self._lanes_lay.setSpacing(1)
        self._lanes_lay.addStretch()

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(self._lanes_box)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setStyleSheet("""
            QScrollArea { background: transparent; border: none; }
            QScrollBar:vertical { background: transparent; width: 8px; margin: 0; }
            QScrollBar::handle:vertical { background: rgba(255,255,255,40);
                border-radius: 4px; min-height: 24px; }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
        """)
        lay.addWidget(scroll, 1)
        return page

    def preferred_height(self) -> int:
        """Audio tab needs room for the lanes; trim/compress use the fixed height."""
        extra = (_QUEUE_H + 8) if self._queue_bar.isVisible() else 0
        if self._stack.currentIndex() != 2:
            return _EDIT_H + extra
        shown = min(max(1, len(self._lanes)), _AUDIO_MAX_LANES)
        return _AUDIO_HDR + shown * LANE_H + 10 + extra

    # ── Track loading (called from VideoPlayer.load) ──────────────────────────

    def load_tracks(self, path: str, dur_ms: int) -> None:
        self._tracks      = []
        self._solo_ai     = None
        self._tracks_path = path
        self._clear_lanes()
        self._audio_hint.setText("Analysing audio tracks…")
        self._tab_audio.setEnabled(True)

        def _work():
            tracks = _audio.probe_tracks(path)
            self._sig_tracks.emit(path, tracks)
        threading.Thread(target=_work, daemon=True, name="ProbeTracks").start()

    def _clear_lanes(self) -> None:
        for lane in self._lanes:
            self._lanes_lay.removeWidget(lane)
            lane.deleteLater()
        self._lanes.clear()

    def _on_tracks_ready(self, path: str, tracks: list) -> None:
        if path != self._tracks_path:
            return                       # a newer video loaded meanwhile
        self._tracks = tracks
        self._clear_lanes()

        if not tracks:
            self._audio_hint.setText("No audio tracks in this file")
            self._tab_audio.setEnabled(False)
            if self._stack.currentIndex() == 2:
                self._switch(0)
            return

        self._tab_audio.setEnabled(True)
        dur = self._range_scrubber._dur_ms
        for t in tracks:
            lane = _AudioTrackLane(t)
            lane.set_duration(dur)
            lane.keep_changed.connect(self._on_keep_changed)
            lane.solo_changed.connect(self._on_solo_changed)
            lane.seek.connect(self._on_lane_seek)
            self._lanes_lay.insertWidget(self._lanes_lay.count() - 1, lane)
            self._lanes.append(lane)
        self._sync_lane_trim()
        self._update_keep_lock()
        self._refresh_audio_preview()
        self.setFixedHeight(self.preferred_height())
        self._player._resize_for_edit()

        dur_s = dur / 1000.0
        self._peaks_in_flight = len(tracks)
        for t in tracks:
            ai = t["audio_index"]

            def _work(ai=ai, p=path, ds=dur_s):
                env = _audio.extract_peaks(p, ai, ds)
                self._sig_peaks.emit(p, ai, (env or {}).get("peaks", []))
            threading.Thread(target=_work, daemon=True, name=f"Peaks{ai}").start()

    def _on_peaks_ready(self, path: str, audio_index: int, peaks: list) -> None:
        if path != self._tracks_path:
            return
        self._peaks_in_flight = max(0, self._peaks_in_flight - 1)
        # Once extraction is fully done, it's safe to switch the preview track.
        if self._peaks_in_flight == 0:
            self.reapply_audible()
        for lane in self._lanes:
            if lane.audio_index == audio_index:
                if peaks:
                    lane.set_peaks(peaks)
                else:
                    lane.set_failed()
                break

    def _on_lane_seek(self, ms: int) -> None:
        if self._player._player:
            self._player._player.setPosition(ms)
        self.set_lane_position(ms)

    def _on_keep_changed(self, audio_index: int, kept: bool) -> None:
        for lane in self._lanes:
            if lane.audio_index == audio_index:
                lane.set_kept(kept)
                break
        # if the track we were listening to was just excluded, drop the solo pin
        if not kept and self._solo_ai == audio_index:
            self._solo_ai = None
        self._update_keep_lock()
        self._refresh_audio_preview()

    def _update_keep_lock(self) -> None:
        """Every track may be excluded; an empty selection exports no audio."""
        for lane in self._lanes:
            lane.set_keep_enabled(True)

    def _on_solo_changed(self, audio_index: int, _active: bool) -> None:
        # Headphone acts as a radio "listen to this track" selector.
        self._solo_ai = audio_index
        self._refresh_audio_preview()

    def reapply_audible(self) -> None:
        """Re-route preview audio once the media is loaded (audioTracks now exist)."""
        if self._lanes:
            self._player.apply_solo(self._current_audible())

    def peaks_in_flight(self) -> int:
        return self._peaks_in_flight

    def _current_audible(self) -> "int | None":
        """Which single track the preview should play (Qt plays one track at a time)."""
        kept = [l.audio_index for l in self._lanes if l.is_kept()]
        if not kept:
            return None
        if self._solo_ai in kept:
            return self._solo_ai
        return kept[0]

    def _refresh_audio_preview(self) -> None:
        """Route preview audio to a kept track and reflect it in the lane UI + hint."""
        audible = self._current_audible()
        for lane in self._lanes:
            kept = lane.is_kept()
            lane.set_listen_enabled(kept)
            lane.set_solo_active(kept and lane.audio_index == audible)
        self._player.apply_solo(audible)

        n_kept = sum(1 for l in self._lanes if l.is_kept())
        total  = len(self._lanes)
        if audible is None:
            self._audio_hint.setText("Select at least one track to keep")
        else:
            name = next((l for l in self._lanes if l.audio_index == audible), None)
            listening = name._track.get("title") if name else f"Track {audible + 1}"
            if n_kept == total:
                exp = "export keeps all tracks separate"
            elif n_kept == 1:
                exp = "export keeps this track only"
            else:
                exp = f"export mixes {n_kept} tracks into one"
            self._audio_hint.setText(f"\U0001F3A7 Preview: {listening}   ·   {exp}")

    def _sync_lane_trim(self) -> None:
        in_ms  = self._range_scrubber.get_in()
        out_ms = self._range_scrubber.get_out()
        for lane in self._lanes:
            lane.set_trim(in_ms, out_ms)

    def set_lane_position(self, ms: int) -> None:
        for lane in self._lanes:
            lane.set_position(ms)

    def solo_audio_index(self) -> "int | None":
        return self._solo_ai

    # ── ffmpeg audio mapping (shared by trim + compress) ──────────────────────

    def _build_audio_args(self, reencode_audio: bool,
                          shakal: dict | None = None) -> list[str]:
        """
        Build the audio portion of an ffmpeg command from the kept tracks:
          * no track info        -> legacy default (encode default audio to aac)
          * no tracks kept       -> video only, with audio explicitly disabled
          * all tracks kept      -> keep every stream as-is, separate (copy)
          * exactly one kept     -> map just that stream
          * a subset (>= 2) kept -> mix the selected streams into one stereo track

        ``shakal`` (dict with "ab"/"ar") forces a low-bitrate, downsampled aac
        re-encode on every branch — even the copy ones — to crunch the audio.
        """
        if shakal:
            aenc = ["-c:a", "aac", "-b:a", shakal["ab"], "-ar", shakal["ar"]]
        else:
            aenc = None

        if not self._tracks:
            return aenc or ["-c:a", "aac", "-b:a", "128k"]

        kept = sorted(l.audio_index for l in self._lanes if l.is_kept())
        if not kept:
            return ["-map", "0:v:0", "-an"]

        if len(kept) == len(self._tracks):
            # User kept everything -> export as-is, tracks stay separate
            tail = aenc or ["-c:a", "copy"]
            return ["-map", "0:v:0", "-map", "0:a"] + tail

        if len(kept) == 1:
            args = ["-map", "0:v:0", "-map", f"0:a:{kept[0]}"]
            if aenc:
                return args + aenc
            return args + (["-c:a", "aac", "-b:a", "192k"] if reencode_audio
                           else ["-c:a", "copy"])

        # Subset of >= 2 tracks -> mix into a single stereo track.
        # normalize=0 keeps full loudness (default amix divides by input count).
        inputs = "".join(f"[0:a:{k}]" for k in kept)
        fc = f"{inputs}amix=inputs={len(kept)}:normalize=0[aout]"
        tail = aenc or ["-c:a", "aac", "-b:a", "192k"]
        return ["-filter_complex", fc, "-map", "0:v:0", "-map", "[aout]"] + tail

    # ── Styles ────────────────────────────────────────────────────────────────

    def _ghost_style(self) -> str:
        return f"""
            QPushButton {{
                background: rgba(255,255,255,10);
                border: 1px solid rgba(255,255,255,22);
                border-radius: 4px; color: rgba(255,255,255,170);
                font-size: 11px; padding: 0 10px; {_F}
            }}
            QPushButton:hover {{
                background: rgba(255,255,255,20);
                color: rgba(255,255,255,230);
            }}
        """

    def _accent_style(self) -> str:
        return f"""
            QPushButton {{
                background: rgba(76,175,80,150);
                border: 1px solid rgba(76,175,80,70);
                border-radius: 4px; color: rgba(255,255,255,230);
                font-size: 12px; font-weight: 600; padding: 0 14px; {_F}
            }}
            QPushButton:hover {{ background: rgba(76,175,80,210); }}
            QPushButton:disabled {{ background: rgba(76,175,80,55);
                                    color: rgba(255,255,255,80); }}
        """

    def _danger_style(self) -> str:
        return f"""
            QPushButton {{
                background: rgba(200,60,55,140);
                border: 1px solid rgba(200,60,55,90);
                border-radius: 4px; color: rgba(255,255,255,235);
                font-size: 11px; font-weight: 600; padding: 0 10px; {_F}
            }}
            QPushButton:hover {{ background: rgba(220,70,60,210); }}
        """

    def _preset_style(self, active: bool) -> str:
        return f"""
            QPushButton {{
                background: {'rgba(76,175,80,130)' if active else 'rgba(255,255,255,10)'};
                border: 1px solid {'rgba(76,175,80,70)' if active else 'rgba(255,255,255,18)'};
                border-radius: 4px;
                color: rgba(255,255,255,{'220' if active else '140'});
                font-size: 11px; padding: 0 10px; {_F}
            }}
            QPushButton:hover {{ background: rgba(255,255,255,20); }}
        """

    # ── Preset selection ──────────────────────────────────────────────────────

    def _select_trim_preset(self, crf: int | None) -> None:
        self._trim_crf = crf
        for btn, c in self._trim_preset_btns:
            btn.setChecked(c == crf)
            btn.setStyleSheet(self._preset_style(c == crf))
        if crf is None:
            self._trim_desc.setText(_INSTA_TRIM_NOTE)
            return
        for _, c, _, note, *_ in _PRESETS:
            if c == crf:
                self._trim_desc.setText(note)
                break

    def _select_preset(self, crf: int) -> None:
        self._crf = crf
        for btn, c in self._preset_btns:
            btn.setChecked(c == crf)
            btn.setStyleSheet(self._preset_style(c == crf))
        self._refresh_desc()

    def _refresh_desc(self) -> None:
        for label, crf, factor, note, *_ in _PRESETS:
            if crf == self._crf:
                mb = self._size_estimates.get(crf)
                if mb:
                    self._comp_desc.setText(f"~{mb} MB  ·  {note}")
                else:
                    self._comp_desc.setText(note)
                break

    def _update_size_estimates(self) -> None:
        info = self._player._video_info
        size = info.get("size_bytes", 0)
        dur_s = (self._player._player.duration() / 1000.0
                 if self._player._player else 0.0)
        if size <= 0 or dur_s <= 0:
            return
        src_bps = size * 8 / dur_s
        audio_bps = 128_000
        for _, crf, factor, *_ in _PRESETS:
            out_bytes = (src_bps * factor + audio_bps) * dur_s / 8
            self._size_estimates[crf] = max(1, int(out_bytes / 1_000_000))
        self._refresh_desc()

    # ── Public sync API ───────────────────────────────────────────────────────

    def set_duration(self, ms: int) -> None:
        self._range_scrubber.set_duration(ms)
        self._update_dur_label()
        self._update_size_estimates()
        for lane in self._lanes:
            lane.set_duration(ms)
        self._sync_lane_trim()

    def reset_trim(self) -> None:
        rs = self._range_scrubber
        rs._in_ms  = 0
        rs._out_ms = rs._dur_ms
        self._trim_in_initialized = False
        rs.update()
        self._update_dur_label()
        self._player._sync_scrubber_trim()
        self._sync_lane_trim()

    def initialize_trim_in_from_position(self, ms: int) -> None:
        """Seed trim-in from the playhead once for the currently loaded video."""
        if self._trim_in_initialized or self._range_scrubber._dur_ms <= 0:
            return
        self.set_trim_in_from_position(ms)
        self._trim_in_initialized = True

    def set_trim_in_from_position(self, ms: int) -> None:
        """Arm the trim range at the frame the user is currently viewing."""
        rs = self._range_scrubber
        if rs._dur_ms <= 0:
            return
        ms = max(0, min(ms, rs._dur_ms))
        # Keep a usable range when an old out point sits at/before the new in.
        if ms > rs.get_out() - 500:
            rs.set_out(rs._dur_ms)
        rs.set_in(ms)
        self._update_dur_label()
        self._sync_lane_trim()

    def set_position(self, ms: int) -> None:
        self._range_scrubber.set_position(ms)

    def get_trim_in(self)  -> int: return self._range_scrubber.get_in()
    def get_trim_out(self) -> int: return self._range_scrubber.get_out()
    def is_trim_active(self) -> bool: return self._stack.currentIndex() == 0

    def _on_handle_moved(self, ms: int) -> None:
        if self._player._player:
            self._player._player.setPosition(ms)
        self._update_dur_label()
        self._player._sync_scrubber_trim()
        self._sync_lane_trim()

    def _update_dur_label(self) -> None:
        dur = self._range_scrubber.get_out() - self._range_scrubber.get_in()
        self._trim_dur_lbl.setText(f"Duration: {_fmt_ms(dur)}")

    def _do_trim(self) -> None:
        path = self._player._video_info.get("path", "")
        if not path:
            return

        in_s  = self._range_scrubber.get_in()  / 1000.0
        dur_s = self._range_scrubber.get_out() / 1000.0 - in_s
        crf   = self._trim_crf
        insta = crf is None
        shakal = None if insta else _shakal_opts(crf)
        extra_vargs = ["-vf", shakal["vf"]] if shakal else []
        # Trimming doesn't need to re-encode audio unless we have to mix tracks
        # (or we're crunching it for the Shakal preset)
        if insta and not self._tracks:
            # Track probing is asynchronous.  Preserve every audio stream even
            # if the user exports before the Audio tab has finished loading.
            audio_args = ["-map", "0:v:0", "-map", "0:a?", "-c:a", "copy"]
        else:
            audio_args = self._build_audio_args(reencode_audio=False, shakal=shakal)

        def _args(out: str) -> list[str]:
            prefix = ["-ss", str(in_s), "-t", str(dur_s), "-i", path]
            if insta:
                # MP4's edit list keeps the pre-keyframe decode packets hidden,
                # so playback starts at the requested timestamp while the
                # underlying video stream remains byte-for-byte copied.
                return prefix + ["-c:v", "copy"] + audio_args + [out]
            return (prefix
                    + ["-c:v", "libx264", "-preset", "ultrafast", "-crf", str(crf)]
                    + extra_vargs + audio_args + [out])

        self._enqueue(_ExportJob("trim", path, "trimmed", "trimmed",
                                 dur_s, "Trimming", _args))

    # ── Compress actions ──────────────────────────────────────────────────────

    def _do_compress(self) -> None:
        path = self._player._video_info.get("path", "")
        if not path:
            return

        # Preset name in filename (e.g. video_balanced.mp4)
        preset_name = next(
            (lbl.lower() for lbl, crf, *_ in _PRESETS if crf == self._crf),
            "compressed",
        )
        dur_s = (self._player._player.duration() / 1000.0
                 if self._player._player else 0)
        crf = self._crf
        shakal = _shakal_opts(crf)
        extra_vargs = ["-vf", shakal["vf"]] if shakal else []
        audio_args = self._build_audio_args(reencode_audio=True, shakal=shakal)

        def _args(out: str) -> list[str]:
            return (["-i", path, "-c:v", "libx264", "-crf", str(crf),
                     "-preset", "fast"]
                    + extra_vargs + audio_args + [out])

        self._enqueue(_ExportJob("compress", path, "compressed", preset_name,
                                 dur_s, "Compressing", _args))

    # ── Export queue ──────────────────────────────────────────────────────────

    def _enqueue(self, job: _ExportJob) -> None:
        self._queue.append(job)
        if self._active is None:
            self._start_next()
        else:
            self._refresh_queue_bar()

    def _start_next(self) -> None:
        if self._active is not None or not self._queue:
            self._refresh_queue_bar()
            return
        job = self._queue.pop(0)
        self._active = job

        folder   = _ensure_export_dir(job.src, job.subdir)
        basename = os.path.splitext(os.path.basename(job.src))[0]
        job.out  = _unique_export_path(folder, basename, job.suffix)
        self._compress_path = job.src     # source — keeps the in-player bar bound
        self._export_out    = job.out
        self._announce_export(job.out, job.src, job.dur_s)

        if job.kind == "compress":
            self._prog_bar.setRange(0, 0)   # indeterminate pulse
            self._prog_bar.setValue(0)
            self._prog_bar.setVisible(True)
            self._hint_lbl.setVisible(True)
        self._status_lbl.setText(f"{job.label}…")
        self._refresh_queue_bar()
        job.thread = threading.Thread(target=self._run_job, args=(job,), daemon=True,
                                      name=f"Export{job.kind}")
        job.thread.start()

    def _run_job(self, job: _ExportJob) -> None:
        """ffmpeg worker — background thread, talks back over signals only."""
        ff = _find_ffmpeg()
        ok = False
        if ff and ff != "NOT_FOUND":
            try:
                proc = subprocess.Popen(
                    [ff, "-y"] + job.build(job.out),
                    stderr=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    creationflags=_NO_WIN,
                )
                job.proc = proc
                job.kill_job_handle = _winapi.attach_kill_on_close_job(proc._handle)
                if job.cancelled:      # cancelled in the gap before the spawn
                    _terminate_proc(proc)
                buf = b""
                start_wall = _time_mod.time()
                while True:
                    chunk = proc.stderr.read(512)
                    if not chunk:
                        break
                    buf += chunk
                    parts = buf.replace(b"\r", b"\n").split(b"\n")
                    buf = parts[-1]
                    for part in parts[:-1]:
                        m = _TIME_RE.search(part)
                        if m and job.dur_s > 0:
                            elapsed = (int(m.group(1)) * 3600
                                       + int(m.group(2)) * 60
                                       + float(m.group(3)))
                            pct = min(99, int(elapsed / job.dur_s * 100))
                            wall = _time_mod.time() - start_wall
                            if pct > 0:
                                eta_s = int(wall / pct * (100 - pct))
                                eta_str = _fmt_ms(eta_s * 1000) if eta_s >= 5 else ""
                                status = f"{job.label}… {pct}%"
                                if eta_str:
                                    status += f"  ·  ETA {eta_str}"
                            else:
                                status = f"{job.label}…"
                            self._sig_status.emit(status)
                            if job.kind == "compress":
                                self._sig_progress.emit(pct)
                            else:
                                self._sig_trim_progress.emit(pct)
                proc.wait()
                ok = (proc.returncode == 0 and not job.cancelled)
            except Exception:
                pass
            finally:
                _winapi.close_handle(job.kill_job_handle)
                job.kill_job_handle = None
        if job.cancelled:
            # A half-written mp4 would show up in the gallery as a real clip.
            try:
                if job.out and os.path.exists(job.out):
                    os.remove(job.out)
            except OSError:
                pass
        self._sig_job_done.emit(job, ok)

    def _on_job_done(self, job: _ExportJob, ok: bool) -> None:
        self._active = None
        job.proc = None
        if job.cancelled:
            msg = "Export cancelled"
        elif job.kind == "compress":
            msg = "Compressed!" if ok else "Compression failed"
        else:
            msg = "Trim saved!" if ok else "Trim failed"
        # The outward callbacks stay exactly as before — the gallery drops its
        # progress tile on ok=False, which is also how a cancel is reported.
        if job.kind == "compress":
            self._apply_progress(100 if ok else 0)
            self._apply_done(msg, ok, job.out)
        else:
            self._apply_trim_progress(100 if ok else 0)
            self._apply_trim_done(msg, ok, job.out)
        self._start_next()

    def _cancel_active(self) -> None:
        job = self._active
        if job is None:
            return
        job.cancelled = True
        self._status_lbl.setText("Cancelling…")
        self._refresh_queue_bar()
        proc = job.proc
        if proc is not None:
            threading.Thread(target=_terminate_proc, args=(proc,), daemon=True,
                             name="ExportCancel").start()

    def _cancel_queued(self) -> None:
        # Waiting jobs were never announced to the gallery, so there is no tile
        # to take down — dropping them is enough.
        for job in self._queue:
            job.cancelled = True
        self._queue.clear()
        self._refresh_queue_bar()

    def _refresh_queue_bar(self) -> None:
        waiting = len(self._queue)
        want = self._active is not None or waiting > 0
        if want:
            if self._active is not None:
                name = os.path.basename(self._active.out or self._active.src)
                head = ("Cancelling…" if self._active.cancelled
                        else f"{self._active.label}  {name}")
            else:
                head = "Waiting…"
            self._queue_lbl.setText(
                head + (f"   ·   {waiting} queued" if waiting else ""))
            self._btn_cancel.setVisible(self._active is not None
                                        and not self._active.cancelled)
            self._btn_clear_queue.setVisible(waiting > 0)
            self._btn_clear_queue.setText(f"Clear queue ({waiting})")
        if want != self._queue_bar.isVisible():
            self._queue_bar.setVisible(want)
            self.setFixedHeight(self.preferred_height())
            self._player._resize_for_edit()

    # ── Signal slots (Qt-thread) ──────────────────────────────────────────────

    def is_busy(self) -> bool:
        """True while anything is exporting or waiting to — the gallery's
        autoclose polls this so it can't pull the player out from under a job."""
        return self._active is not None or bool(self._queue)

    def shutdown(self) -> None:
        """Synchronously stop exports so no ffmpeg survives application exit."""
        for queued in self._queue:
            queued.cancelled = True
        self._queue.clear()

        job = self._active
        if job is None:
            return
        job.cancelled = True
        if job.proc is not None:
            _terminate_proc(job.proc)
        if job.thread is not None and job.thread is not threading.current_thread():
            job.thread.join(timeout=6)
        # Cover the small spawn race where shutdown ran before job.proc was set.
        if job.proc is not None and job.proc.poll() is None:
            _terminate_proc(job.proc)
        try:
            if job.out and os.path.exists(job.out):
                os.remove(job.out)
        except OSError:
            pass

    def uses_path(self, path: str) -> bool:
        """Whether an active/queued export still needs this source or output."""
        if not path:
            return False
        target = os.path.normcase(os.path.abspath(path))
        jobs = ([self._active] if self._active is not None else []) + self._queue
        return any(
            candidate and os.path.normcase(os.path.abspath(candidate)) == target
            for job in jobs
            for candidate in (job.src, job.out)
        )

    def is_compressing(self) -> bool:
        return self._active is not None

    def on_video_changed(self, new_path: str) -> None:
        """Called when VideoPlayer loads a different video while compression is running."""
        if self._active is None:
            return
        same = bool(
            self._compress_path and new_path and
            os.path.normcase(os.path.normpath(new_path)) ==
            os.path.normcase(os.path.normpath(self._compress_path))
        )
        self._prog_bar.setVisible(same)
        self._hint_lbl.setVisible(same)
        self._status_lbl.setText("" if same else "Exporting in background…")

    def _announce_export(self, out_path: str, src_path: str, duration_s: float) -> None:
        """Tell the gallery a new file is being written, so it can show a
        placeholder tile for it instead of marking up the source clip."""
        cb = getattr(self._player, "_export_start_cb", None)
        if cb:
            cb(out_path, src_path, float(duration_s or 0.0))

    def _apply_status(self, msg: str) -> None:
        self._status_lbl.setText(msg)

    def _apply_progress(self, pct: int) -> None:
        if self._prog_bar.maximum() == 0:
            self._prog_bar.setRange(0, 100)
        self._prog_bar.setValue(pct)
        # Show/hide progress depending on whether user is viewing the compressed file
        current = self._player._video_info.get("path", "")
        viewing_it = bool(
            self._compress_path and current and
            os.path.normcase(os.path.normpath(current)) ==
            os.path.normcase(os.path.normpath(self._compress_path))
        )
        self._prog_bar.setVisible(viewing_it)
        self._hint_lbl.setVisible(viewing_it)
        if not viewing_it and not self._status_lbl.text().startswith("Exporting"):
            self._status_lbl.setText("Exporting in background…")
        # Notify GalleryModule so it can refresh tiles and publish to bus.
        # The tile being filled is the OUTPUT file, not the source.
        cb = getattr(self._player, "_compress_progress_cb", None)
        if cb:
            cb(self._export_out, pct)

    def _apply_done(self, msg: str, ok: bool, out_path: str) -> None:
        self._status_lbl.setText(msg)
        self._prog_bar.setRange(0, 100)
        self._prog_bar.setValue(100 if ok else 0)
        self._btn_exp.setEnabled(True)
        self._btn_exp.setText("Export Compressed")
        self._hint_lbl.setVisible(False)
        QTimer.singleShot(2000, lambda: self._prog_bar.setVisible(False))
        QTimer.singleShot(3000, lambda: self._status_lbl.setText(""))
        cb = getattr(self._player, "_compress_done_cb", None)
        if cb:
            cb(out_path, ok)

    def _apply_trim_progress(self, pct: int) -> None:
        # Trim has no in-player progress bar; route to gallery tiles / status
        # indicator, tagged with the output file the trim is producing.
        cb = getattr(self._player, "_trim_progress_cb", None)
        if cb:
            cb(self._export_out, pct)

    def _apply_trim_done(self, msg: str, ok: bool, out_path: str) -> None:
        self._status_lbl.setText(msg)
        QTimer.singleShot(3000, lambda: self._status_lbl.setText(""))
        cb = getattr(self._player, "_trim_done_cb", None)
        if cb:
            cb(out_path, ok)


# ---------------------------------------------------------------------------
# Poster label — shows thumbnail before first play
# ---------------------------------------------------------------------------

class _PosterLabel(QWidget):
    clicked        = pyqtSignal()
    double_clicked = pyqtSignal()

    def __init__(self) -> None:
        super().__init__()
        _solid_bg(self, QColor(0, 0, 0))
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._px: QPixmap | None = None

    def set_pixmap(self, px: QPixmap | None) -> None:
        self._px = px
        self.update()

    def mouseReleaseEvent(self, e) -> None:
        if e.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()

    def mouseDoubleClickEvent(self, e) -> None:
        if e.button() == Qt.MouseButton.LeftButton:
            self.double_clicked.emit()

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(0, 0, 0))
        if self._px and not self._px.isNull():
            scaled = self._px.scaled(
                self.size(),
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            x = (self.width()  - scaled.width())  // 2
            y = (self.height() - scaled.height()) // 2
            p.drawPixmap(x, y, scaled)
        p.end()


# ---------------------------------------------------------------------------
# Native playback HUD — separate window so QVideoWidget cannot cover it
# ---------------------------------------------------------------------------

class _PlaybackOverlay(QWidget):
    def __init__(self) -> None:
        super().__init__(
            None,
            Qt.WindowType.ToolTip
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.WindowDoesNotAcceptFocus
            | Qt.WindowType.WindowTransparentForInput,
        )
        self._text = ""
        self.setFixedSize(104, 104)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)

    def setText(self, text: str) -> None:
        self._text = text
        self.update()

    def text(self) -> str:
        return self._text

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        circle = QRectF(self.rect()).adjusted(1.0, 1.0, -1.0, -1.0)
        p.setPen(QPen(QColor(255, 255, 255, 45), 1))
        p.setBrush(QBrush(QColor(0, 0, 0, 175)))
        p.drawEllipse(circle)
        font = QFont("Segoe UI")
        font.setPixelSize(24)
        font.setWeight(QFont.Weight.Bold)
        p.setFont(font)
        p.setPen(QColor(255, 255, 255))
        p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, self._text)
        p.end()


# ---------------------------------------------------------------------------
# VideoPlayer
# ---------------------------------------------------------------------------

class _FrameBridge(QObject):
    """ffmpeg runs off the Qt thread; the result comes back through here."""
    done = pyqtSignal(str, bool)   # out_path, ok


class _PosterBridge(QObject):
    ready = pyqtSignal(str, object)   # path, QPixmap|None


class VideoPlayer(QWidget):
    def __init__(self, parent=None) -> None:
        super().__init__(
            parent,
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowStaysOnTopHint,
        )
        _solid_bg(self, _BG)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        QShortcut(QKeySequence(Qt.Key.Key_Space), self, activated=self._toggle_play)
        QShortcut(QKeySequence(Qt.Key.Key_F), self, activated=self._toggle_fullscreen)
        QShortcut(QKeySequence(Qt.Key.Key_Escape), self, activated=self._on_escape)
        self._step_shortcuts: list[QShortcut] = []

        def _repeat_shortcut(sequence: QKeySequence, callback) -> None:
            shortcut = QShortcut(sequence, self, activated=callback)
            shortcut.setAutoRepeat(True)
            self._step_shortcuts.append(shortcut)

        _repeat_shortcut(QKeySequence(Qt.Key.Key_Left),
                         lambda: self._step_seconds(-_SEEK_STEP_S))
        _repeat_shortcut(QKeySequence(Qt.Key.Key_Right),
                         lambda: self._step_seconds(_SEEK_STEP_S))
        # Frame-step keys live on the same physical keys in EN and RU layouts:
        # comma/period become Б/Ю.  Register both produced symbols, including
        # their shifted < > / Б Ю variants, because QShortcut is layout-aware.
        frame_back_keys = (
            QKeySequence(Qt.Key.Key_Comma), QKeySequence(Qt.Key.Key_Less),
            QKeySequence(chr(0x0411)), QKeySequence(f"Shift+{chr(0x0411)}"),
        )
        frame_forward_keys = (
            QKeySequence(Qt.Key.Key_Period), QKeySequence(Qt.Key.Key_Greater),
            QKeySequence(chr(0x042E)), QKeySequence(f"Shift+{chr(0x042E)}"),
        )
        for sequence in frame_back_keys:
            _repeat_shortcut(sequence, lambda: self._step_frame(False))
        for sequence in frame_forward_keys:
            _repeat_shortcut(sequence, lambda: self._step_frame(True))
        self._fullscreen   = False
        self._pre_fs_geom  = None    # windowed geometry to restore on exit
        self._pre_fs_edit  = False   # edit panel was open before going fullscreen
        self._frame_bridge = _FrameBridge()
        self._frame_bridge.done.connect(self._on_frame_saved)
        self._poster_bridge = _PosterBridge()
        self._poster_bridge.ready.connect(self._on_poster_ready)
        self._poster_path = ""
        self._video_info: dict = {}
        self._player:  "QMediaPlayer | None" = None
        self._audio:   "QAudioOutput | None" = None
        self._pos_timer = QTimer(self)
        self._pos_timer.setInterval(200)
        self._pos_timer.timeout.connect(self._tick)
        self._base_w = 0
        self._compress_progress_cb = None
        self._compress_done_cb     = None
        self._trim_progress_cb     = None
        self._trim_done_cb         = None
        self._export_start_cb      = None
        self._frame_saved_cb       = None
        self._base_h = 0
        self._scrubbing        = False
        self._was_playing      = False
        self._pending_seek_ms  = -1
        self._last_scrub_seek_ms = -1
        self._keyboard_seek_ms = -1
        self._last_keyboard_seek_at = 0.0
        self._keyboard_seek_in_flight = False
        self._keyboard_seek_sent_ms = -1
        self._keyboard_seek_pending_ms = -1
        self._keyboard_seek_frame_pending = False
        self._keyboard_seek_flush_timer = QTimer(self)
        self._keyboard_seek_flush_timer.setSingleShot(True)
        self._keyboard_seek_flush_timer.setInterval(34)
        self._keyboard_seek_flush_timer.timeout.connect(
            self._flush_keyboard_seek_after_frame)
        self._keyboard_seek_watchdog = QTimer(self)
        self._keyboard_seek_watchdog.setSingleShot(True)
        self._keyboard_seek_watchdog.setInterval(2500)
        self._keyboard_seek_watchdog.timeout.connect(self._keyboard_seek_timed_out)
        self._seek_timer = QTimer(self)
        self._seek_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._seek_timer.setInterval(_SCRUB_SEEK_INTERVAL_MS)
        self._seek_timer.timeout.connect(self._flush_pending_seek)
        self._playback_rate = 1.0
        self._scrub_preview_target_ms = -1
        self._scrub_preview_running_ms = -1
        self._scrub_preview_path = ""
        self._scrub_preview_cache: dict[tuple[str, int], QPixmap] = {}
        self._scrub_process = QProcess(self)
        self._scrub_process.setProcessChannelMode(
            QProcess.ProcessChannelMode.SeparateChannels)
        self._scrub_process.finished.connect(self._on_scrub_preview_finished)
        self._build_ui()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # ── Header ──────────────────────────────────────────────────
        hdr = QWidget(); hdr.setFixedHeight(56)
        self._hdr = hdr
        _solid_bg(hdr, _HDR_BG)
        hl = QHBoxLayout(hdr)
        hl.setContentsMargins(18, 0, 12, 0)

        left = QVBoxLayout(); left.setSpacing(2)
        self._title_lbl = QLabel("—")
        self._title_lbl.setStyleSheet(
            f"color: rgba(255,255,255,220); font-size: 14px; font-weight: 600; "
            f"background: transparent; {_F}")
        self._file_lbl = QLabel("")
        self._file_lbl.setStyleSheet(
            f"color: rgba(255,255,255,100); font-size: 11px; background: transparent; {_F}")
        left.addWidget(self._title_lbl)
        left.addWidget(self._file_lbl)

        self._meta_lbl = QLabel("")
        self._meta_lbl.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self._meta_lbl.setStyleSheet(
            f"color: rgba(255,255,255,80); font-size: 11px; background: transparent; {_F}")

        close_btn = _IBtn("close", 32)
        close_btn.clicked.connect(lambda: self.close_player(force=True))

        hl.addLayout(left, 1)
        hl.addWidget(self._meta_lbl)
        hl.addSpacing(10)
        hl.addWidget(close_btn)
        root.addWidget(hdr)

        # ── Video area ───────────────────────────────────────────────
        self._stack = QStackedWidget()
        _solid_bg(self._stack, QColor(0, 0, 0))
        self._stack.installEventFilter(self)

        self._poster = _PosterLabel()
        self._poster.installEventFilter(self)
        self._poster.clicked.connect(self._toggle_play)
        self._poster.double_clicked.connect(self._toggle_fullscreen)
        self._stack.addWidget(self._poster)

        if _HAS_MM:
            self._video_widget = QVideoWidget()
            _solid_bg(self._video_widget, QColor(0, 0, 0))
            self._video_widget.installEventFilter(self)
            self._video_widget.videoSink().videoFrameChanged.connect(
                self._on_video_frame_changed)
            self._stack.addWidget(self._video_widget)
        else:
            msg = QLabel("Install PyQt6-Qt6Multimedia for in-app playback.\n"
                         "Press ▶ to open in system player.")
            msg.setAlignment(Qt.AlignmentFlag.AlignCenter)
            msg.setStyleSheet(
                f"color: rgba(255,255,255,90); font-size: 13px; "
                f"background: transparent; {_F}")
            self._stack.addWidget(msg)

        self._stack.setCurrentIndex(0)

        self._speed_overlay = _PlaybackOverlay()
        self._speed_overlay.setText("1×")
        self._speed_overlay.hide()
        self._speed_overlay_timer = QTimer(self)
        self._speed_overlay_timer.setSingleShot(True)
        self._speed_overlay_timer.setInterval(900)
        self._speed_overlay_timer.timeout.connect(self._speed_overlay.hide)

        root.addWidget(self._stack, 1)

        # ── Controls bar ─────────────────────────────────────────────
        bar = QWidget(); bar.setFixedHeight(52)
        _solid_bg(bar, _BAR_BG)
        bl = QHBoxLayout(bar)
        bl.setContentsMargins(14, 0, 14, 0)
        bl.setSpacing(10)

        self._play_btn = _IBtn("play", 36)
        self._play_btn.clicked.connect(self._toggle_play)
        bl.addWidget(self._play_btn)

        self._scrubber = _Scrubber()
        self._scrubber.seek.connect(self._on_seek)
        self._scrubber.seek_started.connect(self._on_seek_start)
        self._scrubber.seek_ended.connect(self._on_seek_end)
        bl.addWidget(self._scrubber, 1)

        self._time_lbl = QLabel("00:00 / 00:00")
        self._time_lbl.setStyleSheet(
            f"color: rgba(255,255,255,140); font-size: 11px; "
            f"min-width: 96px; background: transparent; {_F}")
        bl.addWidget(self._time_lbl)

        self._speed_lbl = QLabel("1×")
        self._speed_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._speed_lbl.setFixedWidth(42)
        self._speed_lbl.setToolTip(
            "Mouse wheel over the video: playback speed 0.1×–10×")
        self._speed_lbl.setStyleSheet(
            f"color: rgba(255,255,255,180); font-size: 11px; font-weight: 600; "
            f"background: rgba(255,255,255,12); border-radius: 5px; padding: 3px; {_F}")
        bl.addWidget(self._speed_lbl)

        self._vol_btn = _IBtn("volume", 34)
        self._vol_btn.clicked.connect(self._toggle_mute)
        bl.addWidget(self._vol_btn)

        self._vol_slider = QSlider(Qt.Orientation.Horizontal)
        self._vol_slider.setRange(0, 100)
        self._vol_slider.setValue(80)
        self._vol_slider.setFixedWidth(80)
        self._vol_slider.setStyleSheet("""
            QSlider::groove:horizontal {
                height: 3px; background: rgba(255,255,255,40); border-radius: 2px; }
            QSlider::sub-page:horizontal {
                background: rgba(255,255,255,160); border-radius: 2px; }
            QSlider::handle:horizontal {
                width: 10px; height: 10px; margin: -4px 0;
                background: white; border-radius: 5px; }
        """)
        self._vol_slider.valueChanged.connect(self._on_volume)
        bl.addWidget(self._vol_slider)

        self._folder_btn = _IBtn("folder", 34)
        self._folder_btn.clicked.connect(self._open_folder)
        bl.addWidget(self._folder_btn)

        self._frame_btn = _IBtn("camera", 34)
        self._frame_btn.clicked.connect(self._save_frame)
        bl.addWidget(self._frame_btn)

        # Edit toggle button
        self._edit_btn = _IBtn("scissors", 34)
        self._edit_btn.clicked.connect(self._toggle_edit)
        bl.addWidget(self._edit_btn)

        self._fs_btn = _IBtn("expand", 34)
        self._fs_btn.clicked.connect(self._toggle_fullscreen)
        bl.addWidget(self._fs_btn)

        root.addWidget(bar)

        # ── Edit panel (hidden by default) ───────────────────────────
        self._edit_panel = _EditPanel(self)
        self._edit_panel.setVisible(False)
        root.addWidget(self._edit_panel)

    # ── Geometry ──────────────────────────────────────────────────────────────

    def _fit_to_screen(self) -> None:
        if self._fullscreen:
            return
        screen = QApplication.primaryScreen()
        g = screen.availableGeometry()
        self._base_w = min(1280, int(g.width()  * 0.72))
        self._base_h = min(820,  int(g.height() * 0.82))
        extra = self._edit_panel.preferred_height() if self._edit_panel.isVisible() else 0
        h = self._base_h + extra
        self.setFixedSize(self._base_w, h)
        self.move(g.x() + (g.width()  - self._base_w) // 2,
                  g.y() + (g.height() - h) // 2)

    def _toggle_edit(self) -> None:
        if self._fullscreen:
            # Trim/compress needs the windowed layout — drop out of fullscreen
            # with the edit panel open instead of cramming it over the video.
            self._pre_fs_edit = True
            if self._edit_panel.is_trim_active():
                self._edit_panel.initialize_trim_in_from_position(
                    self.current_position_ms())
            self._exit_fullscreen()
            self._sync_scrubber_trim()
            return
        opening = not self._edit_panel.isVisible()
        if opening and self._edit_panel.is_trim_active():
            self._edit_panel.initialize_trim_in_from_position(
                self.current_position_ms())
        self._edit_panel.setVisible(opening)
        # Closing the panel hands the whole clip back; opening it re-arms the
        # selection, so the scrubber has to be told either way.
        self._sync_scrubber_trim()
        self._resize_for_edit()

    def _resize_for_edit(self) -> None:
        """Resize the window to fit the edit panel's current preferred height."""
        if self._fullscreen or self._base_w <= 0:
            return
        g = QApplication.primaryScreen().availableGeometry()
        extra = self._edit_panel.preferred_height() if self._edit_panel.isVisible() else 0
        h = min(self._base_h + extra, int(g.height() * 0.95))
        self.setFixedSize(self._base_w, h)
        self.move(self.x(), g.y() + (g.height() - h) // 2)

    # ── Fullscreen ────────────────────────────────────────────────────────────

    def _toggle_fullscreen(self) -> None:
        if self._fullscreen:
            self._exit_fullscreen()
        else:
            self._enter_fullscreen()

    def _enter_fullscreen(self) -> None:
        """Span the whole screen the player currently sits on.

        Geometry is set by hand rather than via showFullScreen(): the window is
        frameless + always-on-top already, so it covers the taskbar anyway, and
        this avoids Qt's fullscreen state fighting the setFixedSize() calls the
        windowed layout depends on.
        """
        if self._fullscreen:
            return
        screen = self.screen() or QApplication.primaryScreen()
        self._pre_fs_geom = self.geometry()
        self._pre_fs_edit = self._edit_panel.isVisible()
        self._edit_panel.setVisible(False)
        self._hdr.setVisible(False)
        self._fullscreen = True
        self._fs_btn.set_kind("collapse")

        # setFixedSize() clamped min == max — release it before resizing.
        self.setMinimumSize(0, 0)
        self.setMaximumSize(_QWIDGETSIZE_MAX, _QWIDGETSIZE_MAX)
        self.setGeometry(screen.geometry())
        self.raise_()
        self.activateWindow()

    def _exit_fullscreen(self) -> None:
        if not self._fullscreen:
            return
        self._fullscreen = False
        self._fs_btn.set_kind("expand")
        self._hdr.setVisible(True)
        self._edit_panel.setVisible(self._pre_fs_edit)

        g = self._pre_fs_geom
        if g is not None:
            self.setFixedSize(g.width(), g.height())
            self.move(g.x(), g.y())
        else:
            self._fit_to_screen()
        if self._edit_panel.isVisible():
            self._resize_for_edit()
        self._pre_fs_edit = False
        self.raise_()
        self.activateWindow()

    def _on_escape(self) -> None:
        """Esc leaves fullscreen; in windowed mode it is a no-op so it can't
        surprise-close a player the user is mid-trim on."""
        if self._fullscreen:
            self._exit_fullscreen()

    def apply_solo(self, audio_index: "int | None") -> None:
        """
        Route preview audio to one track by switching the active audio track.

        setActiveAudioTrack is deferred to a clean event-loop tick: calling it
        synchronously from inside a Qt callback (mediaStatusChanged, a queued
        cross-thread slot, …) intermittently crashes the FFmpeg media backend.
        """
        # QMediaPlayer uses -1 to disable every audio stream.  This is also the
        # preview state when the export selection contains no kept tracks.
        idx = -1 if audio_index is None else audio_index

        def _do() -> None:
            if self._player is None:
                return
            # Switching the active track while peak-extraction ffmpeg jobs are
            # running races the media backend and crashes it — wait them out.
            if self._edit_panel.peaks_in_flight() > 0:
                QTimer.singleShot(150, _do)
                return
            try:
                tracks = self._player.audioTracks()
            except Exception:
                return
            if idx == -1 or (tracks and 0 <= idx < len(tracks)):
                self._player.setActiveAudioTrack(idx)

        QTimer.singleShot(0, _do)

    def _on_media_status(self, status) -> None:
        # audioTracks() is only populated once the media is loaded; re-apply the
        # chosen preview track then (the source switch right after setSource is too early).
        if _HAS_MM and status == QMediaPlayer.MediaStatus.LoadedMedia:
            self._edit_panel.reapply_audible()

    # ── Load & show ───────────────────────────────────────────────────────────

    def load(self, video: dict) -> None:
        self._video_info = video
        self._keyboard_seek_ms = -1
        self._last_keyboard_seek_at = 0.0
        self._keyboard_seek_in_flight = False
        self._keyboard_seek_sent_ms = -1
        self._keyboard_seek_pending_ms = -1
        self._keyboard_seek_frame_pending = False
        self._keyboard_seek_flush_timer.stop()
        self._keyboard_seek_watchdog.stop()
        path  = video.get("path", "")
        game  = video.get("game", "") or "Recording"
        fname = video.get("filename", os.path.basename(path))
        size  = _scanner.fmt_size(video.get("size_bytes", 0))

        self._title_lbl.setText(game)
        self._file_lbl.setText(fname)
        self._meta_lbl.setText(size)

        # Gallery thumbnails are 360 px now, so they only serve as an instant
        # stand-in; the sharp poster is fetched off-thread and swapped in.
        px: QPixmap | None = video.get("pixmap")
        self._poster.set_pixmap(px)
        self._poster_path = path
        self._stack.setCurrentIndex(0)
        self._scrub_preview_target_ms = -1
        self._scrub_preview_running_ms = -1
        self._scrub_preview_path = path
        self._scrub_preview_cache.clear()
        if self._scrub_process.state() != QProcess.ProcessState.NotRunning:
            self._scrub_process.kill()
        _thumbnailer.request_poster(path, self._poster_bridge.ready.emit)

        # If compression is running, update the edit panel to reflect which file we're viewing
        if self._edit_panel.is_compressing():
            self._edit_panel.on_video_changed(path)

        if not path or not os.path.exists(path):
            self._title_lbl.setText("File not found")
            self._file_lbl.setText("Gallery is updating, try again")
            self._play_btn.set_kind("play")
            return

        if _HAS_MM:
            if self._player is None:
                self._player = QMediaPlayer()
                self._audio  = QAudioOutput()
                self._player.setAudioOutput(self._audio)
                self._player.setVideoOutput(self._video_widget)
                self._player.positionChanged.connect(self._on_position)
                self._player.durationChanged.connect(self._on_duration)
                self._player.playbackStateChanged.connect(self._on_state)
                self._player.mediaStatusChanged.connect(self._on_media_status)
                self._player.errorOccurred.connect(self._on_media_error)
            self._player.stop()
            self._player.setSource(QUrl())                    # force unload → guarantees durationChanged on reload
            self._player.setSource(QUrl.fromLocalFile(path))
            self._audio.setVolume(self._vol_slider.value() / 100.0)
            self._player.setPlaybackRate(self._playback_rate)

        self._play_btn.set_kind("play")
        self._scrubber.set_position(0)
        # Pre-populate duration from scanner cache so scrubber works even
        # when QMediaPlayer doesn't re-emit durationChanged for the same source
        known_ms = int(video.get("duration_s", 0) * 1000)
        self._scrubber.set_duration(known_ms)
        self._edit_panel.set_position(0)
        if known_ms > 0:
            self._edit_panel.set_duration(known_ms)
        self._edit_panel.reset_trim()
        self._edit_panel.load_tracks(path, known_ms)
        if self._edit_panel.isVisible():
            self._edit_panel.setVisible(False)
            self.setFixedSize(self._base_w, self._base_h)
        self._time_lbl.setText("00:00 / 00:00")

    def show_for(self, video: dict) -> None:
        self._fit_to_screen()
        self.load(video)
        self.show()
        self.raise_()
        self.activateWindow()

    # ── Public API ────────────────────────────────────────────────────────────

    def set_compress_callbacks(self, on_progress, on_done) -> None:
        self._compress_progress_cb = on_progress
        self._compress_done_cb     = on_done

    def set_frame_saved_callback(self, on_saved) -> None:
        """on_saved(png_path) — a still was written and the gallery should pick
        it up.  Deliberately separate from the export callbacks: a frame save
        must not touch the progress tile of an export running at the same time."""
        self._frame_saved_cb = on_saved

    def set_export_start_callback(self, on_start) -> None:
        """on_start(out_path, src_path, duration_s) — fires when a trim or
        compress begins, before any progress arrives."""
        self._export_start_cb = on_start

    def set_trim_callback(self, on_progress, on_done) -> None:
        self._trim_progress_cb = on_progress
        self._trim_done_cb     = on_done

    def is_busy(self) -> bool:
        return self._edit_panel is not None and self._edit_panel.is_busy()

    def shutdown(self) -> None:
        self._edit_panel.shutdown()
        self.close_player(force=True)

    def release_file(self, path: str) -> str | None:
        """Unload ``path`` before a Windows rename/recycle operation.

        Returns an error string only when an export still owns the file.
        """
        if not path:
            return None
        if self._edit_panel.uses_path(path):
            return "File is being used by an active or queued export"
        current = self._video_info.get("path", "")
        if (current and
                os.path.normcase(os.path.abspath(current)) ==
                os.path.normcase(os.path.abspath(path))):
            self.close_player(force=True)
            self._video_info = {}
        return None

    # ── Playback ──────────────────────────────────────────────────────────────

    def current_position_ms(self) -> int:
        """Position represented by the UI, including an in-progress scrub."""
        return max(0, self._scrubber._pos_ms)

    def close_player(self, force: bool = False) -> None:
        if not force and self._edit_panel and self._edit_panel.is_busy():
            return
        # Leave fullscreen first so the next clip opens windowed again.
        self._exit_fullscreen()
        self._scrubbing = False
        self._seek_timer.stop()
        if self._scrub_process.state() != QProcess.ProcessState.NotRunning:
            self._scrub_process.kill()
            self._scrub_process.waitForFinished(1000)
        if self._player:
            # stop()/hide() is not enough on Windows: the FFmpeg media backend
            # retains the source handle, causing SHFileOperation error 32.
            self._player.stop()
            self._player.setSource(QUrl())
        self._speed_overlay_timer.stop()
        self._speed_overlay.hide()
        self._keyboard_seek_in_flight = False
        self._keyboard_seek_pending_ms = -1
        self._keyboard_seek_frame_pending = False
        self._keyboard_seek_flush_timer.stop()
        self._keyboard_seek_watchdog.stop()
        self._pos_timer.stop()
        self.hide()

    def _sync_scrubber_trim(self) -> None:
        """Mirror the trim selection onto the main scrubber.

        Called whenever the selection or the active edit tab changes: outside
        the Trim tab the whole clip is live again, so the restriction lifts.
        """
        panel = self._edit_panel
        if panel.isVisible() and panel.is_trim_active():
            out = panel.get_trim_out()
            if out > 0:
                self._scrubber.set_trim(panel.get_trim_in(), out)
                return
        self._scrubber.clear_trim()

    def _playback_bounds(self) -> tuple[int, int]:
        """Range the playhead may occupy: the trim selection while the Trim tab
        is up, the whole clip otherwise."""
        if self._edit_panel.isVisible() and self._edit_panel.is_trim_active():
            out = self._edit_panel.get_trim_out()
            if out > 0:
                return self._edit_panel.get_trim_in(), out
        dur = self._player.duration() if self._player else 0
        return 0, max(0, dur)

    def _seek_to(self, ms: int) -> int:
        """Single seek entry point — everything outside the range is dead, so
        a seek lands on the nearest edge rather than escaping the selection."""
        if self._player is None:
            return max(0, ms)
        lo, hi = self._playback_bounds()
        if hi > lo:
            ms = max(lo, min(hi, ms))
        ms = max(0, ms)
        self._player.setPosition(ms)
        return ms

    def _clamp_seek_ms(self, ms: int) -> int:
        lo, hi = self._playback_bounds()
        if hi > lo:
            ms = max(lo, min(hi, ms))
        return max(0, ms)

    def _step_seconds(self, seconds: float, show_overlay: bool = True) -> None:
        if self._player is None:
            return
        delta_ms = int(round(seconds * 1000))
        self._queue_keyboard_step(delta_ms, frame_step=not show_overlay)
        if show_overlay:
            sign = "+" if seconds > 0 else "−"
            self._show_center_overlay(f"{sign}{abs(seconds):g}\nsec")

    def _queue_keyboard_step(self, delta_ms: int, frame_step: bool) -> None:
        """Serialize held-key seeks at the decoder's actual frame cadence.

        Repeated setPosition() calls cancel one another in the Windows media
        backend.  While a frame is being decoded, frame stepping retains only
        one adjacent step; five-second jumps accumulate into one latest target.
        """
        busy = (self._keyboard_seek_in_flight
                or self._keyboard_seek_flush_timer.isActive())
        if busy:
            if frame_step:
                if self._keyboard_seek_frame_pending:
                    return
                base = self._keyboard_seek_sent_ms
                self._keyboard_seek_frame_pending = True
            else:
                base = (self._keyboard_seek_pending_ms
                        if self._keyboard_seek_pending_ms >= 0
                        else self._keyboard_seek_sent_ms)
            self._keyboard_seek_pending_ms = self._clamp_seek_ms(base + delta_ms)
            self._keyboard_seek_ms = self._keyboard_seek_pending_ms
            return

        target = self._clamp_seek_ms(self._player.position() + delta_ms)
        self._keyboard_seek_ms = target
        self._start_keyboard_seek(target)

    def _start_keyboard_seek(self, ms: int) -> None:
        if self._player is None:
            return
        current = self._player.position()
        self._keyboard_seek_sent_ms = ms
        if ms == current:
            self._keyboard_seek_in_flight = False
            return
        self._keyboard_seek_in_flight = True
        self._player.setPosition(ms)
        self._keyboard_seek_watchdog.start()

    def _on_video_frame_changed(self, _frame) -> None:
        if not self._keyboard_seek_in_flight:
            return
        self._keyboard_seek_watchdog.stop()
        # Leave one paint interval before issuing another seek; otherwise the
        # newly decoded frame can itself be replaced before QVideoWidget paints.
        if not self._keyboard_seek_flush_timer.isActive():
            self._keyboard_seek_flush_timer.start()

    def _flush_keyboard_seek_after_frame(self) -> None:
        if self._keyboard_seek_pending_ms >= 0:
            target = self._keyboard_seek_pending_ms
            self._keyboard_seek_pending_ms = -1
            self._keyboard_seek_frame_pending = False
            self._keyboard_seek_in_flight = False
            self._start_keyboard_seek(target)
        else:
            self._keyboard_seek_in_flight = False
            self._keyboard_seek_frame_pending = False

    def _keyboard_seek_timed_out(self) -> None:
        """Recover if the backend fails to emit a frame for a seek."""
        self._keyboard_seek_in_flight = False
        self._keyboard_seek_flush_timer.stop()
        self._flush_keyboard_seek_after_frame()

    def _step_frame(self, forward: bool) -> None:
        """No frame index from QMediaPlayer, so step by a nominal 60 fps tick —
        close enough to walk to a specific moment, which is what this is for."""
        if self._player is None:
            return
        was_playing = self._player.isPlaying()
        if was_playing:
            self._player.pause()
        self._step_seconds((1.0 / 60.0) * (1 if forward else -1),
                           show_overlay=False)

    def _toggle_play(self) -> None:
        if not _HAS_MM:
            os.startfile(self._video_info.get("path", ""))
            return
        if self._player is None:
            return
        if self._player.isPlaying():
            self._player.pause()
        else:
            # Position can only sit outside the range right after the Trim tab
            # opens; every other path clamps, so this never yanks the playhead
            # out from under the user mid-session.
            lo, hi = self._playback_bounds()
            pos = self._player.position()
            if hi > lo and not (lo <= pos < hi):
                self._player.setPosition(lo)
            self._player.play()
            self._pos_timer.start()

    def _toggle_mute(self) -> None:
        if self._audio:
            muted = self._audio.isMuted()
            self._audio.setMuted(not muted)
            self._vol_btn.set_kind("mute" if not muted else "volume")

    def _on_state(self, state) -> None:
        playing = (state == QMediaPlayer.PlaybackState.PlayingState)
        self._play_btn.set_kind("pause" if playing else "play")
        if playing:
            if self._scrubbing:
                # setPosition during scrub can auto-trigger playback — suppress it
                QTimer.singleShot(0, self._player.pause)
                return
            self._stack.setCurrentIndex(1)
        if not playing and not self._scrubbing:
            self._pos_timer.stop()

    def _on_position(self, ms: int) -> None:
        if self._scrubbing:
            # The backend can acknowledge an older coalesced seek after the
            # pointer has already moved on.  Keep the controls on the pointer's
            # current position instead of making them jump backwards briefly.
            ms = self._scrubber._pos_ms
        self._scrubber.set_position(ms)
        self._update_time(ms)
        if self._edit_panel.isVisible():
            self._edit_panel.set_position(ms)
            self._edit_panel.set_lane_position(ms)
            if self._edit_panel.is_trim_active() and self._player and self._player.isPlaying():
                trim_out = self._edit_panel.get_trim_out()
                if trim_out > 0 and ms >= trim_out:
                    # Stop on the out point instead of looping: the end of the
                    # selection is exactly what the user is trying to judge.
                    self._player.pause()
                    self._player.setPosition(trim_out)

    def _on_duration(self, ms: int) -> None:
        if ms <= 0:
            return
        self._scrubber.set_duration(ms)
        self._edit_panel.set_duration(ms)

    def _on_seek_start(self) -> None:
        self._scrubbing = True
        self._pending_seek_ms = -1
        self._last_scrub_seek_ms = -1
        if self._player:
            self._was_playing = self._player.isPlaying()
            if self._was_playing:
                self._player.pause()
        # QMediaPlayer can spend hundreds of milliseconds decoding from the
        # previous keyframe on long-GOP recordings.  During a drag we show a
        # cheap ffmpeg preview here and seek the real player only on release.
        if _HAS_MM:
            self._stack.setCurrentWidget(self._poster)
        self._seek_timer.start()

    def _on_seek_end(self) -> None:
        self._seek_timer.stop()
        final_ms = self._pending_seek_ms
        self._scrubbing = False
        if self._player and final_ms >= 0:
            self._player.setPosition(final_ms)
        self._pending_seek_ms = -1
        path = self._video_info.get("path", "")
        QTimer.singleShot(120, lambda: self._finish_scrub_display(path))
        if self._was_playing and self._player:
            self._player.play()
            self._pos_timer.start()
        self._was_playing = False
        self._last_scrub_seek_ms = -1

    def _flush_pending_seek(self) -> None:
        if self._scrubbing and self._pending_seek_ms >= 0:
            self._queue_scrub_preview(self._pending_seek_ms)

    def _on_seek(self, ms: int) -> None:
        if self._scrubbing:
            self._pending_seek_ms = ms
            if self._last_scrub_seek_ms < 0:
                self._last_scrub_seek_ms = ms
                self._queue_scrub_preview(ms)
            self._update_time(ms)
            if self._edit_panel.isVisible():
                self._edit_panel.set_position(ms)
                self._edit_panel.set_lane_position(ms)
        elif self._player:
            self._player.setPosition(ms)

    def _preview_key_ms(self, ms: int) -> int:
        q = _SCRUB_PREVIEW_QUANTUM_MS
        return max(0, int(round(ms / q) * q))

    def _queue_scrub_preview(self, ms: int) -> None:
        """Show a cached frame or ask one reusable ffmpeg process for latest.

        The process is deliberately single-flight: mouse movement replaces the
        pending timestamp instead of building a decoder queue.
        """
        path = self._video_info.get("path", "")
        if not path or not os.path.exists(path):
            return
        key_ms = self._preview_key_ms(ms)
        cached = self._scrub_preview_cache.get((path, key_ms))
        if cached is not None:
            self._poster.set_pixmap(cached)
            self._stack.setCurrentWidget(self._poster)
            return
        self._scrub_preview_target_ms = key_ms
        if self._scrub_process.state() == QProcess.ProcessState.NotRunning:
            self._start_scrub_preview()

    def _start_scrub_preview(self) -> None:
        if not self._scrubbing or self._scrub_preview_target_ms < 0:
            return
        ffmpeg = _find_ffmpeg()
        path = self._video_info.get("path", "")
        if not ffmpeg or not path:
            return
        ms = self._scrub_preview_target_ms
        self._scrub_preview_running_ms = ms
        self._scrub_preview_target_ms = -1
        self._scrub_preview_path = path
        self._scrub_process.setProgram(ffmpeg)
        self._scrub_process.setArguments([
            "-hide_banner", "-loglevel", "error",
            # A scrub preview favours latency over frame-perfect accuracy.  By
            # decoding keyframes only, huge OBS recordings respond much faster;
            # the real player performs the exact seek when the mouse is released.
            "-skip_frame", "nokey", "-ss", f"{ms / 1000.0:.3f}", "-i", path,
            "-map", "0:v:0", "-an", "-sn", "-frames:v", "1",
            "-vf", "scale=960:-2", "-q:v", "5",
            "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1",
        ])
        self._scrub_process.start()

    def _on_scrub_preview_finished(self, *_args) -> None:
        data = bytes(self._scrub_process.readAllStandardOutput())
        path = self._scrub_preview_path
        ms = self._scrub_preview_running_ms
        self._scrub_preview_running_ms = -1
        px = QPixmap()
        if data and px.loadFromData(data) and path == self._video_info.get("path", ""):
            key = (path, ms)
            self._scrub_preview_cache[key] = px
            while len(self._scrub_preview_cache) > _SCRUB_PREVIEW_CACHE_SIZE:
                self._scrub_preview_cache.pop(next(iter(self._scrub_preview_cache)))
            if self._scrubbing:
                # Even if the pointer moved while ffmpeg was working, this is
                # newer visual feedback than the frame currently on screen.
                # The next single-flight request is already the latest target.
                self._poster.set_pixmap(px)
                self._stack.setCurrentWidget(self._poster)
        if self._scrubbing and self._scrub_preview_target_ms >= 0:
            self._start_scrub_preview()

    def _finish_scrub_display(self, path: str) -> None:
        if (not self._scrubbing and path == self._video_info.get("path", "")
                and _HAS_MM):
            self._stack.setCurrentIndex(1)

    def _on_volume(self, v: int) -> None:
        if self._audio:
            self._audio.setVolume(v / 100.0)

    def _change_playback_rate(self, direction: int) -> None:
        current_i = min(
            range(len(_PLAYBACK_RATES)),
            key=lambda i: abs(_PLAYBACK_RATES[i] - self._playback_rate),
        )
        new_i = max(0, min(len(_PLAYBACK_RATES) - 1,
                           current_i + (1 if direction > 0 else -1)))
        self._playback_rate = _PLAYBACK_RATES[new_i]
        if self._player:
            self._player.setPlaybackRate(self._playback_rate)
        self._speed_lbl.setText(f"{self._playback_rate:g}×")
        self._show_speed_overlay()

    def _show_speed_overlay(self) -> None:
        self._show_center_overlay(f"{self._playback_rate:g}×")

    def _show_center_overlay(self, text: str) -> None:
        self._speed_overlay.setText(text)
        self._position_speed_overlay()
        self._speed_overlay.show()
        self._speed_overlay.raise_()
        # Restarting the single-shot keeps the latest value visible while the
        # wheel is moving, then hides it shortly after the user stops.
        self._speed_overlay_timer.start()

    def _position_speed_overlay(self) -> None:
        if not hasattr(self, "_speed_overlay"):
            return
        origin = self._stack.mapToGlobal(QPoint(0, 0))
        x = origin.x() + (self._stack.width() - self._speed_overlay.width()) // 2
        y = origin.y() + (self._stack.height() - self._speed_overlay.height()) // 2
        self._speed_overlay.move(x, y)

    def _on_media_error(self, error, error_string: str = "") -> None:
        self._file_lbl.setText(f"Playback error: {error_string or error}")

    def _tick(self) -> None:
        if self._player:
            self._update_time(self._player.position())

    def _update_time(self, pos_ms: int) -> None:
        def _fmt(ms):
            s = ms // 1000
            return f"{s // 60:02d}:{s % 60:02d}"
        dur = self._player.duration() if self._player else 0
        self._time_lbl.setText(f"{_fmt(pos_ms)} / {_fmt(dur)}")

    def _save_frame(self) -> None:
        """Write the frame on screen to PNG at the source's full resolution.

        Saved next to the recordings as a still, so it turns up in the gallery
        alongside the clip it came from.
        """
        path = self._video_info.get("path", "")
        if not path or not os.path.exists(path):
            return
        pos_ms = self._player.position() if self._player else 0
        pos_s  = max(0.0, pos_ms / 1000.0)

        folder   = _ensure_export_dir(path, "screenshots")
        basename = os.path.splitext(os.path.basename(path))[0]
        stamp    = f"frame_{int(pos_s) // 60:02d}{int(pos_s) % 60:02d}"
        out      = _unique_export_path(folder, basename, stamp)
        out      = os.path.splitext(out)[0] + ".png"

        self._file_lbl.setText("Saving frame…")

        def _work() -> None:
            ff = _find_ffmpeg()
            ok = False
            if ff and ff != "NOT_FOUND":
                try:
                    r = subprocess.run(
                        [ff, "-y", "-ss", f"{pos_s:.3f}", "-i", path,
                         "-frames:v", "1", out],
                        capture_output=True, timeout=60, creationflags=_NO_WIN,
                    )
                    ok = r.returncode == 0 and os.path.exists(out)
                except Exception:
                    ok = False
            self._frame_bridge.done.emit(out, ok)

        threading.Thread(target=_work, daemon=True, name="FrameExport").start()

    def _on_frame_saved(self, out_path: str, ok: bool) -> None:
        self._file_lbl.setText(
            f"Frame saved: {os.path.basename(out_path)}" if ok else "Frame export failed")
        QTimer.singleShot(3000, self._restore_file_label)
        if ok and self._frame_saved_cb:
            self._frame_saved_cb(out_path)

    def _on_poster_ready(self, path: str, px) -> None:
        # The user may have moved on to another clip while ffmpeg worked.
        if px is not None and path == self._poster_path:
            self._poster.set_pixmap(px)

    def _restore_file_label(self) -> None:
        self._file_lbl.setText(os.path.basename(self._video_info.get("path", "")))

    def _open_folder(self) -> None:
        path = self._video_info.get("path", "")
        if not path or not os.path.exists(path):
            return
        norm = os.path.normpath(path)
        subprocess.Popen(f'explorer /select,"{norm}"', shell=True)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if self._fullscreen:
            return
        if self._edit_panel.isVisible() and self._base_h > 0:
            self._edit_panel.setVisible(False)
            self.setFixedSize(self._base_w, self._base_h)

    def eventFilter(self, obj, event) -> bool:
        if obj is self._stack and event.type() == QEvent.Type.Resize:
            self._position_speed_overlay()
        if obj in (getattr(self, "_video_widget", None), self._poster):
            if event.type() == QEvent.Type.Wheel:
                delta = event.angleDelta().y()
                if delta:
                    self._change_playback_rate(delta)
                    event.accept()
                    return True
            if (event.type() == QEvent.Type.MouseButtonDblClick
                    and event.button() == Qt.MouseButton.LeftButton):
                self._toggle_fullscreen()
                return True
            if (event.type() == QEvent.Type.MouseButtonRelease
                    and event.button() == Qt.MouseButton.LeftButton):
                self._toggle_play()
                return True
        return super().eventFilter(obj, event)
