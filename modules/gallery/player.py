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
    QRect, QEasingCurve,
)
from PyQt6.QtGui import (
    QPainter, QColor, QPen, QBrush, QFont, QPainterPath, QPixmap, QPalette,
    QPolygon, QShortcut, QKeySequence, QCursor,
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
from modules.gallery import preview_mix as _mix
from modules.gallery import thumbnailer as _thumbnailer
from modules.gallery.track_lane import _AudioTrackLane, LANE_H
from modules.gallery.thumbnailer import _find_ffmpeg
from core import fileops as _fileops, paths as _paths, winapi as _winapi
from ui import anim as _anim, tokens as _tok, zoom as _zoom

_NO_WIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_BG     = QColor(14, 16, 19)      # tokens.WINDOW
_HDR_BG = QColor(14, 16, 19)
_EDT_BG = QColor(18, 20, 24)
_F      = "font-family: 'Segoe UI', sans-serif;"
_AUDIO_MAX_LANES = 4            # lanes shown before the list scrolls
_EXPORT_FOLDERS = {"trimmed", "compressed", "screenshots"}   # export subfolders
_SIDEBAR_W = 360                # export panel to the right of the video
_TL_LABEL_W = 148               # timeline label column — lines the filmstrip
_TL_TAIL_W = 30                 # up with the waveforms in track_lane.py (160 / 42 px)
_QWIDGETSIZE_MAX = 16777215     # Qt's QWIDGETSIZE_MAX — undoes setFixedSize()
_SEEK_STEP_S = 5.0              # arrow-key jump
_SCRUB_SEEK_INTERVAL_MS = 33     # coalesced preview seeks (~30 fps)
_SCRUB_PREVIEW_QUANTUM_MS = 200  # nearby positions share a cached preview
_SCRUB_PREVIEW_CACHE_SIZE = 16
_PLAYBACK_RATES = (0.1, 0.25, 0.5, 0.75, 1.0, 1.25, 1.5, 2.0,
                   3.0, 4.0, 6.0, 8.0, 10.0)
_SPACE_HOLD_MS = 220             # hold Space this long -> temporary 2x playback
_SPACE_HOLD_RATE = 2.0
_FS_MOUSE_POLL_MS = 50           # fullscreen cursor motion fallback for native video
_SPEED_LBL_NORMAL = (
    "color: #F2F4F5; font-size: 12px; background: rgba(255,255,255,20);"
    " border-radius: 6px; padding: 3px; font-family: 'Cascadia Mono', Consolas, monospace;"
)
_SPEED_LBL_BOOST = (
    "color: #C6F432; font-size: 12px; background: rgba(198,244,50,28);"
    " border-radius: 6px; padding: 3px; font-family: 'Cascadia Mono', Consolas, monospace;"
)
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

def _recordings_root(source_path: str) -> str:
    """Return the OBS recordings root, falling back to the source's parent."""
    try:
        with open(_paths.config_path(), "r", encoding="utf-8") as f:
            cfg = json.load(f)
        root = (cfg.get("gallery") or {}).get("recordings_path", "")
        if root and os.path.isdir(root):
            return root
    except (OSError, ValueError, AttributeError):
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

        A set range is a hard limit: in the windowed player everything outside
        the selection is dead.  Fullscreen clears it (watching, not editing).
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
            p.setBrush(QBrush(QColor(198, 244, 50)))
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

_RS_PAD = 12  # room for a whole 12 px trim handle at either end


class _RangeScrubber(QWidget):
    """The timeline's main row: filmstrip, playhead, trim handles.

    Clicking or dragging anywhere but a handle seeks (same signals as the
    old thin scrubber); the handles set the export range.  With nothing
    selected the handles are slim and quiet so watching stays clean."""

    handle_moved = pyqtSignal(int)   # ms position of the dragged handle
    changed      = pyqtSignal()      # anything the timeline overlay draws moved
    hovered      = pyqtSignal(int)   # x of the pointer over the strip, -1 = left
    seek         = pyqtSignal(int)
    seek_started = pyqtSignal()
    seek_ended   = pyqtSignal()
    _GRAB = 12                       # px around a handle that grabs it

    def __init__(self) -> None:
        super().__init__()
        self.setFixedHeight(56)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName("Timeline: click to seek, drag the edges to trim")
        self.setToolTip("Click to seek · drag the edges to trim · I / O set them at the playhead")
        self._hover_x = -1
        self._dur_ms = 0
        self._in_ms  = 0
        self._out_ms = 0
        self._pos_ms = 0
        self._drag   = None   # "in" | "out" | None
        self._frames: list[QPixmap] = []
        self._poster: QPixmap | None = None

    def set_frames(self, frames: list, poster: "QPixmap | None" = None) -> None:
        """Filmstrip source: evenly spaced frames, or the poster tiled until
        they arrive."""
        self._frames = [f for f in frames or [] if isinstance(f, QPixmap) and not f.isNull()]
        if poster is not None:
            self._poster = poster
        self.update()

    def set_duration(self, ms: int) -> None:
        self._dur_ms = ms
        self._in_ms  = 0
        self._out_ms = ms
        self.update()
        self.changed.emit()

    def set_position(self, ms: int) -> None:
        self._pos_ms = ms
        self.update()
        self.changed.emit()

    def set_in(self, ms: int) -> None:
        self._in_ms = max(0, min(ms, max(0, self._out_ms - 500)))
        self.update()
        self.changed.emit()

    def set_out(self, ms: int) -> None:
        self._out_ms = min(self._dur_ms, max(self._in_ms + 500, ms))
        self.update()
        self.changed.emit()

    def get_in(self)  -> int: return self._in_ms
    def get_out(self) -> int: return self._out_ms

    def _track_w(self) -> int:
        return max(1, self.width() - 2 * _RS_PAD)

    def _ms_to_x(self, ms: int) -> float:
        return _RS_PAD + (ms / self._dur_ms * self._track_w() if self._dur_ms else 0.0)

    def _x_to_ms(self, x: float) -> int:
        frac = max(0.0, min(1.0, (x - _RS_PAD) / self._track_w()))
        return int(frac * self._dur_ms)

    def is_full(self) -> bool:
        return self._dur_ms <= 0 or (self._in_ms <= 50 and self._out_ms >= self._dur_ms - 50)

    def _near_handle(self, x: float) -> "str | None":
        if not self._dur_ms:
            return None
        din = abs(x - self._ms_to_x(self._in_ms))
        dout = abs(x - self._ms_to_x(self._out_ms))
        if min(din, dout) > self._GRAB:
            return None
        return "in" if din <= dout else "out"

    def _seek_to(self, x: float) -> None:
        ms = self._x_to_ms(x)
        if not self.is_full():
            ms = max(self._in_ms, min(self._out_ms, ms))
        self._pos_ms = ms
        self.update()
        self.changed.emit()
        self.seek.emit(ms)

    def mousePressEvent(self, e) -> None:
        if not self._dur_ms or e.button() != Qt.MouseButton.LeftButton:
            return
        self.hovered.emit(-1)
        x = e.position().x()
        handle = self._near_handle(x)
        if handle:
            self._drag = handle
            self._move_drag(x)
        else:
            self._drag = "seek"
            self.seek_started.emit()
            self._seek_to(x)

    def mouseMoveEvent(self, e) -> None:
        x = e.position().x()
        self._hover_x = int(x)
        if self._drag == "seek":
            self._seek_to(x)
        elif self._drag:
            self._move_drag(x)
        else:
            self.setCursor(Qt.CursorShape.SizeHorCursor if self._near_handle(x)
                           else Qt.CursorShape.PointingHandCursor)
            self.update()
        self.hovered.emit(-1 if self._drag else int(x))

    def mouseReleaseEvent(self, _) -> None:
        was, self._drag = self._drag, None
        if was == "seek":
            self.seek_ended.emit()

    def leaveEvent(self, _) -> None:
        self._hover_x = -1
        self.update()
        self.hovered.emit(-1)

    def strip_rect(self) -> QRectF:
        return QRectF(_RS_PAD, 3, self._track_w(), self.height() - 6)

    def _move_drag(self, x: float) -> None:
        ms = self._x_to_ms(x)
        self.changed.emit()
        if self._drag == "in":
            self.set_in(ms)
            self.handle_moved.emit(self._in_ms)
        else:
            self.set_out(ms)
            self.handle_moved.emit(self._out_ms)

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        h = float(self.height())
        strip = QRectF(_RS_PAD, 3, self._track_w(), h - 6)
        clip = QPainterPath()
        clip.addRoundedRect(strip, 9, 9)

        # filmstrip
        p.save()
        p.setClipPath(clip)
        p.fillRect(strip, QColor(28, 32, 38))
        frames = self._frames or ([self._poster] if self._poster else [])
        if frames:
            cells = max(1, len(self._frames) or int(strip.width() // 100) or 1)
            cw = strip.width() / cells
            for i in range(cells):
                px = frames[i % len(frames)]
                cell = QRectF(strip.left() + i * cw, strip.top(), cw - 1.5, strip.height())
                k = max(cell.width() / px.width(), cell.height() / px.height())
                sw, sh = cell.width() / k, cell.height() / k
                src = QRectF((px.width() - sw) / 2, (px.height() - sh) / 2, sw, sh)
                p.drawPixmap(cell, px, src)
        p.restore()

        if self._dur_ms > 0 and self._hover_x >= 0 and not self._drag:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(255, 255, 255, 90))
            p.drawRect(QRectF(self._hover_x - 0.5, 3, 1, h - 6))
        # Selection frame, handles, dim and playhead: _TimelineOverlay.
        p.end()


# ---------------------------------------------------------------------------
# Edit panel (timeline selection + export presets)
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


def _shakal_opts(crf: int) -> dict | None:
    """Extra degradation options for the preset identified by ``crf``, if any."""
    for _, c, _, _, opts in _PRESETS:
        if c == crf:
            return opts
    return None


class _Osd(QWidget):
    """The transport (play, time, speed, volume, fullscreen) floating over
    the bottom of the video, as in the mockup.

    A window of its own owned by the player: the video surface is native and
    paints over any ordinary child widget.  Owned + no-activate, so it stays
    above the player and clicking it never steals focus (which would trip the
    overlays' autoclose).
    """

    def __init__(self, owner: QWidget, content: QWidget) -> None:
        super().__init__(owner, Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint
                         | Qt.WindowType.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(content)

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(QPen(QColor(255, 255, 255, 22), 1))
        p.setBrush(QColor(10, 12, 15, 190))
        p.drawRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), 14, 14)
        p.end()


class _Corner(QWidget):
    """Rounds one corner of the video: paints the window colour outside a
    quarter circle.  Same reason as _Osd for being a window."""

    R = 16

    def __init__(self, owner: QWidget, which: str) -> None:
        super().__init__(owner, Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint
                         | Qt.WindowType.WindowDoesNotAcceptFocus
                         | Qt.WindowType.WindowTransparentForInput)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.which = which               # "tl" | "tr" | "bl" | "br"
        self.setFixedSize(self.R, self.R)

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = self.R
        cx = r if "l" in self.which else 0
        cy = r if "t" in self.which else 0
        outer = QPainterPath()
        outer.addRect(QRectF(0, 0, r, r))
        hole = QPainterPath()
        hole.addEllipse(QPointF(cx, cy), r, r)
        p.fillPath(outer.subtracted(hole), _BG)
        p.end()


class _TimelineOverlay(QWidget):
    """Everything that spans the whole timeline, drawn once on top of the
    filmstrip and the audio rows: the dim outside the selection, the lime
    selection frame with its handles, dashed guides down through the
    tracks, and one playhead line with its knob.  Mouse-transparent — the
    filmstrip underneath does the hit-testing."""

    def __init__(self, panel: "QWidget", rs: "_RangeScrubber", lanes: QWidget) -> None:
        super().__init__(panel)
        self._rs = rs
        self._lanes = lanes
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        rs.changed.connect(self.update)

    _KNOB = 10                          # room above the strip for the knob

    def place(self) -> None:
        """Cover the filmstrip and the lane list (called after layout)."""
        rs, lanes = self._rs, self._lanes
        top_left = rs.mapTo(self.parentWidget(), QPoint(0, 0))
        bottom = (lanes.mapTo(self.parentWidget(), QPoint(0, lanes.height())).y()
                  if lanes.isVisible() else top_left.y() + rs.height())
        self.setGeometry(top_left.x(), top_left.y() - self._KNOB,
                         rs.width(), bottom - top_left.y() + self._KNOB)
        self.raise_()
        self.update()

    def paintEvent(self, _) -> None:
        rs = self._rs
        if rs._dur_ms <= 0:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        k = self._KNOB
        strip = rs.strip_rect().translated(0, k)
        lanes_top = strip.bottom() + 3 + 8
        bottom = float(self.height())
        x0, x1 = strip.left(), strip.right()
        lime = QColor(198, 244, 50)

        if rs.is_full():
            # Nothing selected: slim, quiet handles at the edges
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(198, 244, 50, 150))
            p.drawRoundedRect(QRectF(x0 + 1, strip.center().y() - 12, 6, 24), 3, 3)
            p.drawRoundedRect(QRectF(x1 - 7, strip.center().y() - 12, 6, 24), 3, 3)
        else:
            in_x, out_x = rs._ms_to_x(rs._in_ms), rs._ms_to_x(rs._out_ms)
            # One dim over every row: the filmstrip (clipped to its corners)…
            clip = QPainterPath()
            clip.addRoundedRect(strip, 9, 9)
            dim = QColor(8, 9, 11, 155)
            p.save()
            p.setClipPath(clip)
            p.fillRect(QRectF(x0, strip.top(), in_x - x0, strip.height()), dim)
            p.fillRect(QRectF(out_x, strip.top(), x1 - out_x, strip.height()), dim)
            p.restore()
            # …and the audio rows below it
            if bottom > lanes_top:
                p.fillRect(QRectF(x0, lanes_top, in_x - x0, bottom - lanes_top), dim)
                p.fillRect(QRectF(out_x, lanes_top, x1 - out_x, bottom - lanes_top), dim)
                pen = QPen(QColor(198, 244, 50, 115), 1, Qt.PenStyle.DashLine)
                p.setPen(pen)
                for gx in (in_x, out_x):
                    p.drawLine(QPointF(gx + 0.5, strip.bottom() + 3), QPointF(gx + 0.5, bottom))
            # Frame and both tabs are ONE shape — an outer rounded rect with the
            # window cut out — so there is no seam or notch where a tab meets
            # the 2 px rails.  Tabs sit outside the selection as in the mockup,
            # but at the very ends of the clip they tuck inside the strip.
            top, bot = strip.top() - 3, strip.bottom() + 3
            lx = max(x0, in_x - 10)
            rx = min(x1 - 14, out_x - 4)
            outer = QRectF(lx, top, rx + 14 - lx, bot - top)
            shape = QPainterPath()
            shape.addRoundedRect(outer, 6, 6)
            window = QRectF(lx + 14, top + 2, rx - lx - 14, bot - top - 4)
            if window.width() > 0:
                hole = QPainterPath()
                hole.addRoundedRect(window, 3, 3)
                shape = shape.subtracted(hole)
            p.setPen(Qt.PenStyle.NoPen)
            p.fillPath(shape, lime)
            p.setBrush(QColor(11, 13, 16))
            cy = (top + bot) / 2
            for tx in (lx, rx):
                p.drawRoundedRect(QRectF(tx + 6, cy - 9, 2, 18), 1, 1)

        # one playhead through every row, knob above the strip
        px = rs._ms_to_x(rs._pos_ms)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(0, 0, 0, 110))
        p.drawRect(QRectF(px - 1.5, 0, 3, bottom))
        p.setBrush(QColor(255, 255, 255))
        p.drawRect(QRectF(px - 1, 2, 2, bottom - 2))
        p.drawRoundedRect(QRectF(px - 6, 0, 12, 12), 3, 3)
        p.end()


class _HoverCard(QWidget):
    """The frame and time under the pointer, floating above the filmstrip.

    A tooltip-type window of its own: the video surface is native and
    would cover an ordinary child widget drawn over it."""

    _W, _H = 176, 128

    def __init__(self) -> None:
        super().__init__(None)
        self.setWindowFlags(Qt.WindowType.ToolTip | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setFixedSize(self._W, self._H)
        self._px: "QPixmap | None" = None
        self._text = ""

    def show_at(self, global_x: int, strip_top_global: int, px, text: str) -> None:
        self._px, self._text = px, text
        self.move(global_x - self._W // 2, strip_top_global - self._H - 12)
        if not self.isVisible():
            self.show()
        self.update()

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        p.setPen(QPen(QColor(255, 255, 255, 30), 1))
        p.setBrush(QColor(31, 35, 42))
        p.drawRoundedRect(r, 12, 12)
        img = QRectF(5, 5, self._W - 10, self._H - 36)
        clip = QPainterPath()
        clip.addRoundedRect(img, 8, 8)
        p.save()
        p.setClipPath(clip)
        p.fillRect(img, QColor(0, 0, 0))
        px = self._px
        if px is not None and not px.isNull():
            k = max(img.width() / px.width(), img.height() / px.height())
            sw, sh = img.width() / k, img.height() / k
            p.drawPixmap(img, px, QRectF((px.width() - sw) / 2, (px.height() - sh) / 2, sw, sh))
        p.restore()
        f = QFont("Consolas", 10)
        p.setFont(f)
        p.setPen(QColor(242, 244, 245))
        p.drawText(QRectF(0, self._H - 30, self._W, 26), Qt.AlignmentFlag.AlignCenter, self._text)
        p.end()


class _PresetCard(QWidget):
    """One quality option in the export panel: radio dot, name, note, estimate."""

    clicked = pyqtSignal()

    def __init__(self, name: str, note: str) -> None:
        super().__init__()
        self._name, self._note, self._est = name, note, ""
        self._checked = False
        self._hover = False
        self.setFixedHeight(52)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName(f"{name}, {note}")

    def set_checked(self, v: bool) -> None:
        self._checked = v
        self.update()

    def set_estimate(self, text: str) -> None:
        self._est = text
        self.update()

    def enterEvent(self, _) -> None:
        self._hover = True
        self.update()

    def leaveEvent(self, _) -> None:
        self._hover = False
        self.update()

    def mouseReleaseEvent(self, e) -> None:
        if e.button() == Qt.MouseButton.LeftButton and self.rect().contains(e.position().toPoint()):
            self.clicked.emit()

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        lime = QColor(198, 244, 50)
        if self._checked:
            p.setBrush(QColor(198, 244, 50, 18))
            p.setPen(QPen(lime, 1))
        else:
            p.setBrush(QColor(255, 255, 255, 12 if self._hover else 5))
            p.setPen(QPen(QColor(255, 255, 255, 46 if self._hover else 22), 1))
        p.drawRoundedRect(r, 12, 12)
        # radio
        c = QPointF(24, r.center().y())
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(lime if self._checked else QColor(255, 255, 255, 90), 1.6))
        p.drawEllipse(c, 7.5, 7.5)
        if self._checked:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(lime)
            p.drawEllipse(c, 3.8, 3.8)
        f = QFont("Segoe UI", 10)
        f.setWeight(QFont.Weight.DemiBold)
        p.setFont(f)
        p.setPen(QColor(242, 244, 245))
        p.drawText(QRectF(44, 7, r.width() - 140, 20),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, self._name)
        f2 = QFont("Segoe UI", 8)
        p.setFont(f2)
        p.setPen(QColor(163, 169, 177))
        p.drawText(QRectF(44, 26, r.width() - 140, 18),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, self._note)
        if self._est:
            fm = QFont("Consolas", 9)
            p.setFont(fm)
            p.setPen(lime if self._checked else QColor(163, 169, 177))
            p.drawText(QRectF(0, 0, r.width() - 16, r.height()),
                       Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, self._est)
        p.end()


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
        # Per output audio stream, the source streams it carries (one = copy,
        # several = amix); None = all copied in order.  Feeds track names.
        self.audio_layout: "list[list[int]] | None" = None


class _EditPanel(QWidget):
    # Signals for thread-safe UI updates from background threads
    _sig_status      = pyqtSignal(str)
    _sig_progress    = pyqtSignal(int)
    _sig_trim_progress = pyqtSignal(int)           # pct  (trim)
    _sig_job_done    = pyqtSignal(object, bool)    # _ExportJob, ok
    _sig_tracks      = pyqtSignal(str, list)       # path, list[track dict]
    _sig_peaks       = pyqtSignal(str, int, list)  # path, audio_index, peaks
    _sig_frames      = pyqtSignal(str, object)     # path, list[QImage] filmstrip

    def __init__(self, player: "VideoPlayer") -> None:
        super().__init__()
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
        self._peaks_in_flight = 0          # running peak-extraction ffmpeg jobs
        # Kept subsets are previewed as the same amix the export renders.
        self._mixer = _mix.PreviewMixer(self)
        self._mixer.ready.connect(self._on_mix_ready)
        self._mix_failed: set[tuple[str, tuple[int, ...]]] = set()
        # The playhead seeds the trim-in point once per loaded video.  Moving
        # between edit tabs must not overwrite the selection the user already
        # saw or adjusted.

        self._sig_status.connect(self._apply_status)
        self._sig_progress.connect(self._apply_progress)
        self._sig_trim_progress.connect(self._apply_trim_progress)
        self._sig_job_done.connect(self._on_job_done)
        self._sig_tracks.connect(self._on_tracks_ready)
        self._sig_peaks.connect(self._on_peaks_ready)
        self._sig_frames.connect(self._on_frames_ready)

        self._build()

    # ── build ────────────────────────────────────────────────────────────────

    def _build(self) -> None:
        """Two halves.  This widget is the timeline under the video — the
        filmstrip with the trim handles, then one waveform row per audio
        track, all on one time axis.  ``self.sidebar`` is the export panel the
        player docks to the right of the video; it lives and dies with this
        widget (see setVisible)."""
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 12, 20, 12)
        root.setSpacing(8)

        head = QHBoxLayout()
        head.setSpacing(12)
        cap = QLabel("TIMELINE")
        cap.setStyleSheet(
            "color: #7F8790; font-size: 11px; font-weight: 700; letter-spacing: 1px; "
            f"background: transparent; {_F}")
        head.addWidget(cap)
        self._range_lbl = QLabel("")
        self._range_lbl.setTextFormat(Qt.TextFormat.RichText)
        self._range_lbl.setStyleSheet(
            "color: #A3A9B1; font-size: 12px; background: transparent; "
            "font-family: 'Cascadia Mono', Consolas, monospace;")
        head.addWidget(self._range_lbl)
        self._clear_btn = QPushButton("Clear")
        self._clear_btn.setToolTip("Back to the whole clip (Esc)")
        self._clear_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._clear_btn.setFixedHeight(22)
        self._clear_btn.setStyleSheet(
            "QPushButton { padding: 0 8px; border: none; border-radius: 6px; background: transparent;"
            f" color: #C6F432; font-size: 12px; {_F} }}"
            " QPushButton:hover { background: rgba(198,244,50,26); }")
        self._clear_btn.clicked.connect(self.reset_trim)
        self._clear_btn.setVisible(False)
        head.addWidget(self._clear_btn)
        head.addStretch(1)
        keys = QLabel(
            "<span style='color:#C9CED4'>I</span> / <span style='color:#C9CED4'>O</span> set in/out"
            " &nbsp;·&nbsp; <span style='color:#C9CED4'>, .</span> frame step"
            " &nbsp;·&nbsp; <span style='color:#C9CED4'>wheel</span> speed")
        keys.setTextFormat(Qt.TextFormat.RichText)
        keys.setStyleSheet(f"color: #7F8790; font-size: 11px; background: transparent; {_F}")
        head.addWidget(keys)
        # Fixed height: "Clear" (22 px) appears only with a selection, and a
        # row that grew with it pushed the filmstrip down under a frame that
        # stayed where it was.
        head_row = QWidget()
        head_row.setFixedHeight(22)
        head.setContentsMargins(0, 0, 0, 0)
        head_row.setLayout(head)
        root.addWidget(head_row)

        video_row = QHBoxLayout()
        video_row.setContentsMargins(0, 0, 0, 0)
        video_row.setSpacing(0)
        vlabel = QLabel("Video")
        vlabel.setFixedWidth(_TL_LABEL_W)
        vlabel.setStyleSheet(
            f"color: rgba(255,255,255,165); font-size: 12px; padding-left: 4px; "
            f"background: transparent; {_F}")
        video_row.addWidget(vlabel)
        self._range_scrubber = _RangeScrubber()
        self._range_scrubber.handle_moved.connect(self._on_handle_moved)
        video_row.addWidget(self._range_scrubber, 1)
        video_row.addSpacing(_TL_TAIL_W)
        root.addLayout(video_row)

        self._lanes_box = QWidget(); _solid_bg(self._lanes_box, _EDT_BG)
        self._lanes_lay = QVBoxLayout(self._lanes_box)
        self._lanes_lay.setContentsMargins(0, 0, 0, 0)
        self._lanes_lay.setSpacing(2)
        self._lanes_lay.addStretch()
        self._lanes_scroll = QScrollArea()
        self._lanes_scroll.setWidgetResizable(True)
        self._lanes_scroll.setWidget(self._lanes_box)
        self._lanes_scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        self._lanes_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._lanes_scroll.setStyleSheet("""
            QScrollArea { background: transparent; border: none; }
            QScrollBar:vertical { background: transparent; width: 6px; margin: 0; }
            QScrollBar::handle:vertical { background: rgba(255,255,255,40);
                border-radius: 3px; min-height: 24px; }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
        """)
        self._audio_hint = QLabel("Analysing audio tracks…")
        self._audio_hint.setStyleSheet(
            f"color: #7F8790; font-size: 11px; background: transparent; {_F}")
        root.addWidget(self._lanes_scroll, 1)
        root.addWidget(self._audio_hint)

        self._overlay = _TimelineOverlay(self, self._range_scrubber, self._lanes_scroll)
        self._card = _HoverCard()
        self._range_scrubber.hovered.connect(self._on_strip_hover)

        self._trim_crf = 26
        self._crf = 26
        self.sidebar = self._build_sidebar()
        self._select_trim_preset(26)  # default: Balanced
        self.setFixedHeight(self.preferred_height())

    def _build_sidebar(self) -> QWidget:
        side = QWidget()
        side.setFixedWidth(_SIDEBAR_W)
        _solid_bg(side, QColor(18, 20, 24))
        side.setVisible(False)
        lay = QVBoxLayout(side)
        lay.setContentsMargins(22, 20, 22, 20)
        lay.setSpacing(10)

        top = QHBoxLayout()
        title = QLabel("Export")
        title.setStyleSheet(
            f"color: #F2F4F5; font-size: 15px; font-weight: 600; background: transparent; {_F}")
        top.addWidget(title)
        top.addStretch(1)
        self._summary_lbl = QLabel("")
        self._summary_lbl.setStyleSheet(
            "color: #A3A9B1; font-size: 12px; background: transparent; "
            "font-family: 'Cascadia Mono', Consolas, monospace;")
        top.addWidget(self._summary_lbl)
        lay.addLayout(top)
        lay.addSpacing(4)

        self._preset_cards: list[tuple[_PresetCard, "int | None"]] = []
        options = [(_INSTA_TRIM_LABEL, None, "Original quality · no re-encode")] + [
            (label, crf, note[:1].upper() + note[1:]) for label, crf, _f, note, _o in _PRESETS]
        for label, crf, note in options:
            card = _PresetCard(label, note)
            card.clicked.connect(lambda c=crf: self._select_trim_preset(c))
            lay.addWidget(card)
            self._preset_cards.append((card, crf))
        lay.addSpacing(6)

        self._btn_exp = QPushButton("Export clip")
        self._btn_exp.setFixedHeight(48)
        self._btn_exp.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_exp.setStyleSheet(self._accent_style())
        self._btn_exp.clicked.connect(self._do_export)
        lay.addWidget(self._btn_exp)
        self._kind_lbl = QLabel("")
        self._kind_lbl.setWordWrap(True)
        self._kind_lbl.setStyleSheet(f"color: #7F8790; font-size: 11px; background: transparent; {_F}")
        lay.addWidget(self._kind_lbl)
        lay.addStretch(1)

        qhead = QHBoxLayout()
        qcap = QLabel("QUEUE")
        qcap.setStyleSheet(
            "color: #7F8790; font-size: 11px; font-weight: 700; letter-spacing: 1px; "
            f"background: transparent; {_F}")
        qhead.addWidget(qcap)
        qhead.addStretch(1)
        qnote = QLabel("Runs even after you close the player")
        qnote.setStyleSheet(f"color: #7F8790; font-size: 11px; background: transparent; {_F}")
        qhead.addWidget(qnote)
        self._queue_head = QWidget()
        self._queue_head.setLayout(qhead)
        qhead.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self._queue_head)

        self._queue_bar = QWidget()
        self._queue_bar.setObjectName("job")
        self._queue_bar.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self._queue_bar.setStyleSheet(
            "QWidget#job { background: rgba(255,255,255,10); border-radius: 12px; }")
        jl = QVBoxLayout(self._queue_bar)
        jl.setContentsMargins(14, 10, 8, 12)
        jl.setSpacing(8)
        jrow = QHBoxLayout()
        jrow.setSpacing(6)
        self._queue_lbl = QLabel("")
        self._queue_lbl.setStyleSheet(
            f"color: #F2F4F5; font-size: 12px; background: transparent; {_F}")
        jrow.addWidget(self._queue_lbl, 1)
        self._job_pct = QLabel("")
        self._job_pct.setStyleSheet(
            "color: #C6F432; font-size: 12px; background: transparent; "
            "font-family: 'Cascadia Mono', Consolas, monospace;")
        jrow.addWidget(self._job_pct)
        self._btn_cancel = QPushButton("\u2715")
        self._btn_cancel.setToolTip("Cancel export")
        self._btn_cancel.setAccessibleName("Cancel export")
        self._btn_cancel.setFixedSize(28, 28)
        self._btn_cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_cancel.setStyleSheet(self._ghost_style())
        self._btn_cancel.clicked.connect(self._cancel_active)
        jrow.addWidget(self._btn_cancel)
        jl.addLayout(jrow)
        self._prog_bar = QProgressBar()
        self._prog_bar.setFixedHeight(4)
        self._prog_bar.setRange(0, 0)
        self._prog_bar.setTextVisible(False)
        self._prog_bar.setStyleSheet("""
            QProgressBar { background: rgba(255,255,255,20); border: none; border-radius: 2px; }
            QProgressBar::chunk { background: #C6F432; border-radius: 2px; }
        """)
        jl.addWidget(self._prog_bar)
        lay.addWidget(self._queue_bar)

        self._waiting_row = QWidget()
        wl = QHBoxLayout(self._waiting_row)
        wl.setContentsMargins(14, 0, 8, 0)
        self._waiting_lbl = QLabel("")
        self._waiting_lbl.setStyleSheet(f"color: #A3A9B1; font-size: 12px; background: transparent; {_F}")
        wl.addWidget(self._waiting_lbl, 1)
        self._btn_clear_queue = QPushButton("Clear")
        self._btn_clear_queue.setFixedHeight(28)
        self._btn_clear_queue.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_clear_queue.setStyleSheet(self._ghost_style())
        self._btn_clear_queue.clicked.connect(self._cancel_queued)
        wl.addWidget(self._btn_clear_queue)
        lay.addWidget(self._waiting_row)

        self._status_lbl = QLabel("")
        self._status_lbl.setWordWrap(True)
        self._status_lbl.setStyleSheet(f"color: #A3A9B1; font-size: 12px; background: transparent; {_F}")
        lay.addWidget(self._status_lbl)

        self._queue_head.setVisible(False)
        self._queue_bar.setVisible(False)
        self._waiting_row.setVisible(False)
        return side

    def preferred_height(self) -> int:
        """Timeline height: header row, filmstrip, the track rows (up to four,
        then the list scrolls) and the preview line."""
        lanes = min(len(self._lanes), _AUDIO_MAX_LANES)
        return 12 + 22 + 8 + 56 + (8 + lanes * (LANE_H + 2) if lanes else 0) + 8 + 16 + 12

    def resizeEvent(self, e) -> None:
        super().resizeEvent(e)
        QTimer.singleShot(0, self._overlay.place)

    def showEvent(self, e) -> None:
        super().showEvent(e)
        QTimer.singleShot(0, self._overlay.place)

    def hideEvent(self, e) -> None:
        super().hideEvent(e)
        self._card.hide()

    def _on_strip_hover(self, x: int) -> None:
        rs = self._range_scrubber
        frames = rs._frames or ([rs._poster] if rs._poster else [])
        if x < 0 or rs._dur_ms <= 0 or not frames or not self.isVisible():
            self._card.hide()
            return
        x = max(rs._ms_to_x(0), min(rs._ms_to_x(rs._dur_ms), x))
        ms = rs._x_to_ms(x)
        frac = ms / rs._dur_ms
        px = frames[min(len(frames) - 1, int(frac * len(frames)))]
        s = ms / 1000.0
        g = rs.mapToGlobal(QPoint(int(x), 3))
        self._card.show_at(g.x(), g.y(), px, f"{int(s // 60)}:{s % 60:05.2f}")

    def set_trim_out_from_position(self, ms: int) -> None:
        rs = self._range_scrubber
        if rs._dur_ms <= 0:
            return
        ms = max(0, min(ms, rs._dur_ms))
        if ms < rs.get_in() + 500:
            rs.set_in(0)
        rs.set_out(ms)
        self._update_dur_label()
        self._player._sync_scrubber_trim()

    # ── Track loading (called from VideoPlayer.load) ──────────────────────────

    def load_tracks(self, path: str, dur_ms: int) -> None:
        self._tracks      = []
        self._tracks_path = path
        self._peaks_in_flight = 0
        self._mixer.clear()                # VideoPlayer.load detached the follower
        self._mix_failed.clear()
        self._clear_lanes()
        self.setFixedHeight(self.preferred_height())
        self._audio_hint.setText("Analysing audio tracks…")
        self._range_scrubber.set_frames([], self._player._video_info.get("pixmap"))
        if path:
            _thumbnailer.request_scrub_frames(
                path, 12, lambda p, frames: self._sig_frames.emit(p, list(frames or [])))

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
            self._update_summary()
            return

        dur = self._range_scrubber._dur_ms
        for t in tracks:
            lane = _AudioTrackLane(t)
            lane.set_duration(dur)
            lane.keep_changed.connect(self._on_keep_changed)
            lane.seek.connect(self._on_lane_seek)
            self._lanes_lay.insertWidget(self._lanes_lay.count() - 1, lane)
            self._lanes.append(lane)
        # More lanes than fit -> the list shows a 6 px scrollbar; take it out
        # of the lanes' right gutter so the waveforms stay on the filmstrip's axis.
        scroll_w = 6 if len(self._lanes) > _AUDIO_MAX_LANES else 0
        for lane in self._lanes:
            lane.set_tail(30 - scroll_w)
        self._refresh_audio_preview()
        self.setFixedHeight(self.preferred_height())
        self._player._resize_for_edit()
        QTimer.singleShot(0, self._overlay.place)
        QTimer.singleShot(400, self._overlay.place)     # after the height animation

        # Counts only this clip's jobs: load_tracks() resets it, and results
        # for a clip the user already left are dropped in _on_peaks_ready.
        self._peaks_in_flight = len(tracks)
        for t in tracks:
            ai = t["audio_index"]

            def _work(ai=ai, p=path):
                env = None
                try:
                    env = _audio.extract_peaks(
                        p, ai, is_stale=lambda: p != self._tracks_path)
                except Exception as exc:
                    print(f"[Player] peak extraction failed: {exc}")
                # Always answer, or the preview would stay muted waiting.
                self._sig_peaks.emit(p, ai, (env or {}).get("peaks", []))
            threading.Thread(target=_work, daemon=True, name=f"Peaks{ai}").start()

    def _on_frames_ready(self, path: str, frames) -> None:
        if path != self._tracks_path:
            return
        pixmaps = [px for px in map(_thumbnailer.to_pixmap, frames or []) if px is not None]
        self._range_scrubber.set_frames(pixmaps)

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
        # Same entry point as every other seek: clamped to the selection, and
        # the playhead overlay follows through positionChanged.
        self._player._seek_to(ms)

    def _on_keep_changed(self, audio_index: int, kept: bool) -> None:
        for lane in self._lanes:
            if lane.audio_index == audio_index:
                lane.set_kept(kept)
                break
        self._refresh_audio_preview()

    def reapply_audible(self) -> None:
        """Re-route preview audio once the media is loaded (audioTracks now exist)."""
        if self._lanes:
            self._refresh_audio_preview()

    def peaks_in_flight(self) -> int:
        return self._peaks_in_flight

    def _preview_plan(self) -> "tuple[int | None, tuple[int, ...]]":
        """What the preview plays: ``(track, ())`` for one stream of the file,
        ``(None, kept)`` for a mix.  It mirrors what an ordinary player will
        play from the export (_build_audio_args):

        * every track kept -> the export keeps them separate and players open
          the first one, so the preview plays the first kept track.  In the
          usual OBS layout that is the master mix (Track 1 = Desktop + Mic,
          where Desktop already carries the game and Discord) and the other
          tracks are stems of the same sound — mixing them all would double it;
        * one kept -> that track;
        * a subset of two or more -> the same amix the export renders.
        """
        kept = [l.audio_index for l in self._lanes if l.is_kept()]
        if not kept:
            return None, ()
        if len(kept) == 1 or len(kept) == len(self._lanes):
            return kept[0], ()
        return None, tuple(kept)

    def _on_mix_ready(self, src: str, indices: tuple, out: str) -> None:
        if src != self._tracks_path:
            return
        if not out:
            self._mix_failed.add((src, tuple(indices)))
        if self._preview_plan()[1] == tuple(indices):
            self._refresh_audio_preview()

    def release_preview_mix(self) -> None:
        """Drop rendered mixes; the player has already let go of them."""
        self._mixer.clear()

    def _track_title(self, audio_index: int) -> str:
        lane = next((l for l in self._lanes if l.audio_index == audio_index), None)
        return lane._track.get("title") if lane else f"Track {audio_index + 1}"

    def _refresh_audio_preview(self) -> None:
        """Route preview audio per _preview_plan and reflect it in the lanes + hint."""
        audible, mix = self._preview_plan()
        src = self._tracks_path
        mix_path = ""
        mixing = failed = False
        if mix:
            mix_path = self._mixer.cached(src, mix)
            if not mix_path:
                failed = (src, mix) in self._mix_failed
                if not failed:
                    self._mixer.request(src, mix)
                    mixing = True
                audible = mix[0]           # until (unless) the mix exists
        else:
            self._mixer.cancel()

        self._player.route_audio(audible, mix_path)

        n_kept = sum(1 for l in self._lanes if l.is_kept())
        total  = len(self._lanes)
        if audible is None and not mix_path:
            self._audio_hint.setText("No track kept — the export will be silent")
        else:
            if mix_path:
                listening = "a mix of " + ", ".join(self._track_title(k) for k in mix)
            elif mixing:
                listening = f"{self._track_title(audible)} while the mix renders…"
            elif failed:
                listening = f"{self._track_title(audible)} (could not mix)"
            else:
                listening = self._track_title(audible)
            if n_kept == total:
                listening += " — what players open"
                exp = "export keeps all tracks separate"
            elif n_kept == 1:
                exp = "export keeps this track only"
            else:
                exp = f"export mixes {n_kept} tracks into one"
            self._audio_hint.setText(f"Preview plays {listening}   ·   {exp}")
        self._update_summary()

    # ── ffmpeg audio mapping (shared by trim + compress) ──────────────────────

    def _build_audio_args(self, reencode_audio: bool,
                          shakal: dict | None = None) -> list[str]:
        """
        Build the audio portion of an ffmpeg command from the kept tracks:
          * no track info        -> encode the default audio stream to aac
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

        # Subset of >= 2 tracks -> mix into a single stereo track, with the
        # same filter the preview renders.
        fc = _mix.amix_filter(tuple(kept))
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
                background: #C6F432; border: none;
                border-radius: 10px; color: #0B0D10;
                font-size: 13px; font-weight: 600; padding: 0 16px; {_F}
            }}
            QPushButton:hover {{ background: #D8FF5C; }}
            QPushButton:disabled {{ background: rgba(198,244,50,45);
                                    color: rgba(255,255,255,90); }}
        """

    # ── Preset selection ──────────────────────────────────────────────────────

    def _select_trim_preset(self, crf: "int | None") -> None:
        """One preset list for everything: Insta stream-copies the selection,
        the rest re-encode it (the whole clip when nothing is trimmed)."""
        self._trim_crf = crf
        if crf is not None:
            self._crf = crf
        for card, c in self._preset_cards:
            card.set_checked(c == crf)
        self._update_size_estimates()

    def _range_ms(self) -> "tuple[int, int, int]":
        rs = self._range_scrubber
        return rs.get_in(), rs.get_out(), rs._dur_ms

    def _is_full_range(self) -> bool:
        a, b, dur = self._range_ms()
        return dur > 0 and a <= 50 and b >= dur - 50

    def _update_size_estimates(self) -> None:
        info = self._player._video_info
        size = info.get("size_bytes", 0) or 0
        a, b, dur_ms = self._range_ms()
        dur_s = dur_ms / 1000.0
        sel_s = max(0.0, (b - a) / 1000.0)
        if size > 0 and dur_s > 0:
            src_bps = size * 8 / dur_s
            for card, crf in self._preset_cards:
                if crf is None:
                    out = size * sel_s / dur_s
                else:
                    factor = next(f for _l, c, f, *_ in _PRESETS if c == crf)
                    out = (src_bps * factor + 128_000) * sel_s / 8
                mb = out / 1_000_000
                card.set_estimate(f"~{mb:.0f} MB" if mb >= 10 else f"~{mb:.1f} MB")
        self._update_summary()

    def _mix_text(self) -> str:
        if not self._lanes:
            return "audio as is" if not self._tracks else "no audio"
        kept = sum(1 for l in self._lanes if l.is_kept())
        if kept == 0:
            return "no audio"
        if kept == len(self._lanes):
            return f"{kept} track{'s' if kept > 1 else ''}"
        return "1 track" if kept == 1 else f"{kept} tracks \u2192 1"

    def _update_summary(self) -> None:
        if not hasattr(self, "_summary_lbl"):
            return
        a, b, _dur = self._range_ms()
        self._summary_lbl.setText(f"{(b - a) / 1000.0:.1f} s · {self._mix_text()}")
        insta = self._trim_crf is None
        if self._is_full_range():
            self._kind_lbl.setText(
                "Whole clip, copied as is." if insta else
                "Whole clip, re-encoded.  Drag the lime handles to export a part.")
        else:
            self._kind_lbl.setText(
                "Selection only, no re-encode — cuts snap to the nearest keyframe."
                if insta else "Selection only, re-encoded.  Esc clears the selection.")

    # ── Public sync API ───────────────────────────────────────────────────────

    def set_duration(self, ms: int) -> None:
        self._range_scrubber.set_duration(ms)
        self._update_dur_label()
        self._update_size_estimates()
        for lane in self._lanes:
            lane.set_duration(ms)

    def reset_trim(self) -> None:
        rs = self._range_scrubber
        rs._in_ms  = 0
        rs._out_ms = rs._dur_ms
        rs.update()
        self._update_dur_label()
        self._player._sync_scrubber_trim()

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

    def set_position(self, ms: int) -> None:
        self._range_scrubber.set_position(ms)      # the overlay follows

    def get_trim_in(self)  -> int: return self._range_scrubber.get_in()
    def get_trim_out(self) -> int: return self._range_scrubber.get_out()

    def _on_handle_moved(self, ms: int) -> None:
        if self._player._player:
            self._player._player.setPosition(ms)
        self._update_dur_label()

        self._player._sync_scrubber_trim()

    def _update_dur_label(self) -> None:
        a, b, dur = self._range_ms()
        full = self._range_scrubber.is_full()
        sel = f"<span style='color:#C6F432'>{(b - a) / 1000.0:.1f} s</span>"
        self._range_lbl.setText(
            f"In <span style='color:#F2F4F5'>{_fmt_ms(a)}</span> · "
            f"Out <span style='color:#F2F4F5'>{_fmt_ms(b)}</span> · {sel}"
            + ("  <span style='color:#7F8790'>whole clip</span>" if full and dur > 0 else ""))
        self._clear_btn.setVisible(not full)
        self._update_size_estimates()
        hook = getattr(self._player, "_on_range_changed", None)
        if hook:
            hook()

    def _do_export(self) -> None:
        """One button: a full-range re-encode is a Compress job (written to
        compressed/); anything else is a Trim job (trimmed/)."""
        if self._trim_crf is not None and self._is_full_range():
            self._crf = self._trim_crf
            self._do_compress()
        else:
            self._do_trim()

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
            # if the user exports before the track lanes have loaded.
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

    def enqueue_compress(self, path: str, duration_s: float = 0.0,
                         preset: str = "balanced") -> bool:
        """Queue a whole-clip compress for a file that is not loaded in the
        player (the gallery's bulk Compress).  Same queue, same folder and
        name rule, same outward callbacks as the Export button — so the
        progress tile, status capsule and toast all work unchanged.

        No track probe here: every audio stream is kept as-is (copied), which
        is what the player's own export does when all tracks stay ticked."""
        entry = next((e for e in _PRESETS if e[0].lower() == (preset or "").lower()), None)
        if entry is None or not path or not os.path.isfile(path):
            return False
        label, crf = entry[0], entry[1]
        shakal = _shakal_opts(crf)
        extra_vargs = ["-vf", shakal["vf"]] if shakal else []
        if shakal:
            audio_args = ["-map", "0:v:0", "-map", "0:a?", "-c:a", "aac",
                          "-b:a", shakal["ab"], "-ar", shakal["ar"]]
        else:
            audio_args = ["-map", "0:v:0", "-map", "0:a?", "-c:a", "copy"]

        def _args(out: str) -> list[str]:
            return (["-i", path, "-c:v", "libx264", "-crf", str(crf),
                     "-preset", "fast"]
                    + extra_vargs + audio_args + [out])

        job = _ExportJob("compress", path, "compressed", label.lower(),
                         float(duration_s or 0.0), "Compressing", _args)
        job.audio_layout = False      # all streams copied, whatever the lanes say
        self._enqueue(job)
        return True

    # ── Export queue ──────────────────────────────────────────────────────────

    def _audio_layout(self) -> "list[list[int]] | None":
        """What _build_audio_args puts in the output, stream by stream."""
        if not self._tracks:
            return None
        kept = sorted(l.audio_index for l in self._lanes if l.is_kept())
        if len(kept) == len(self._tracks):
            return None
        if len(kept) <= 1:
            return [kept] if kept else []
        return [kept]

    def _enqueue(self, job: _ExportJob) -> None:
        if job.audio_layout is False:
            job.audio_layout = None
        elif job.src == self._tracks_path:
            job.audio_layout = self._audio_layout()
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
        try:
            folder = _ensure_export_dir(job.src, job.subdir)
        except OSError as exc:
            # A dead drive must not wedge the queue: skip to the next job.
            print(f"[Export] cannot create {job.subdir} folder: {exc}")
            self._status_lbl.setText("Export failed: folder unavailable")
            self._start_next()
            return
        self._active = job
        basename = os.path.splitext(os.path.basename(job.src))[0]
        job.out  = _unique_export_path(folder, basename, job.suffix)
        self._compress_path = job.src     # source — keeps the in-player bar bound
        self._export_out    = job.out
        self._announce_export(job.out, job.src, job.dur_s)

        self._prog_bar.setRange(0, 0)   # indeterminate until ffmpeg reports
        self._prog_bar.setValue(0)
        self._job_pct.setText("")
        self._status_lbl.setText("")
        self._refresh_queue_bar()
        job.thread = threading.Thread(target=self._run_job, args=(job,), daemon=True,
                                      name=f"Export{job.kind}")
        job.thread.start()

    def _run_job(self, job: _ExportJob) -> None:
        """ffmpeg worker — background thread, talks back over signals only."""
        ff = _find_ffmpeg()
        ok = False
        proc = None
        if ff:
            try:
                proc = subprocess.Popen(
                    [ff, "-protocol_whitelist", "file", "-y"] + job.build(job.out),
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
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                print(f"[Export] ffmpeg run failed: {exc}")
            finally:
                if proc is not None:
                    if proc.poll() is None:
                        _terminate_proc(proc)
                    if proc.stderr:
                        proc.stderr.close()
                _winapi.close_handle(job.kill_job_handle)
                job.kill_job_handle = None
        if not ok:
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
        if ok and not job.cancelled and job.out:
            try:
                from core import track_names
                track_names.derive(job.out, job.src, job.audio_layout)
            except Exception:
                pass
        if job.cancelled:
            msg = "Export cancelled"
        elif job.kind == "compress":
            msg = "Compressed!" if ok else "Compression failed"
        else:
            msg = "Trim saved!" if ok else "Trim failed"
        # The gallery drops its progress tile on ok=False, which is also how a
        # cancel is reported.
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
        active = self._active
        if active is not None:
            name = os.path.basename(active.out or active.src)
            self._queue_lbl.setText("Cancelling…" if active.cancelled
                                    else f"{active.label} · {name}")
            self._btn_cancel.setVisible(not active.cancelled)
        self._queue_bar.setVisible(active is not None)
        self._waiting_lbl.setText(f"{waiting} more queued" if waiting else "")
        self._waiting_row.setVisible(waiting > 0)
        self._btn_clear_queue.setText(f"Clear ({waiting})")
        self._queue_head.setVisible(active is not None or waiting > 0)

    # ── Signal slots (Qt-thread) ──────────────────────────────────────────────

    def is_busy(self) -> bool:
        """True while anything is exporting or waiting to — the gallery's
        autoclose polls this so it can't pull the player out from under a job."""
        return self._active is not None or bool(self._queue)

    def shutdown(self) -> None:
        """Synchronously stop exports so no ffmpeg survives application exit."""
        self._mixer.cancel()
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
        """Called when VideoPlayer loads a different video while an export runs.
        The queue card keeps showing it — it names its own file."""
        self._refresh_queue_bar()

    def _announce_export(self, out_path: str, src_path: str, duration_s: float) -> None:
        """Tell the gallery a new file is being written, so it can show a
        placeholder tile for it instead of marking up the source clip."""
        cb = getattr(self._player, "_export_start_cb", None)
        if cb:
            cb(out_path, src_path, float(duration_s or 0.0))

    def _apply_status(self, msg: str) -> None:
        self._status_lbl.setText(msg)

    def _show_pct(self, pct: int) -> None:
        if self._prog_bar.maximum() == 0 and pct > 0:
            self._prog_bar.setRange(0, 100)
        self._prog_bar.setValue(max(0, pct))
        self._job_pct.setText(f"{pct}%" if pct > 0 else "")

    def _apply_progress(self, pct: int) -> None:
        self._show_pct(pct)
        # Notify GalleryModule so it can refresh tiles and publish to bus.
        # The tile being filled is the OUTPUT file, not the source.
        cb = getattr(self._player, "_compress_progress_cb", None)
        if cb:
            cb(self._export_out, pct)

    def _apply_done(self, msg: str, ok: bool, out_path: str) -> None:
        self._status_lbl.setText(msg)
        QTimer.singleShot(4000, lambda: self._status_lbl.setText(""))
        cb = getattr(self._player, "_compress_done_cb", None)
        if cb:
            cb(out_path, ok)

    def _apply_trim_progress(self, pct: int) -> None:
        # Routed to gallery tiles / status capsule, tagged with the output
        # file the trim is producing — and shown on the queue card here.
        self._show_pct(pct)
        cb = getattr(self._player, "_trim_progress_cb", None)
        if cb:
            cb(self._export_out, pct)

    def _apply_trim_done(self, msg: str, ok: bool, out_path: str) -> None:
        self._status_lbl.setText(msg)
        QTimer.singleShot(4000, lambda: self._status_lbl.setText(""))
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
        self._prev: QPixmap | None = None
        self._mix = 1.0
        self._fade_tw = None

    def set_pixmap(self, px: QPixmap | None, fade: bool = True) -> None:
        """``fade`` cross-fades from the current picture (a sharper poster
        replacing the thumbnail of the same frame)."""
        if self._fade_tw is not None:
            self._fade_tw.stop()
        old = self._px
        self._px = px
        self._prev = old if (fade and old is not None and px is not None
                             and self.isVisible()) else None
        self._mix = 0.0 if self._prev is not None else 1.0
        if self._prev is not None:
            def step(p: float) -> None:
                self._mix = p
                self.update()
            self._fade_tw = _anim.tween(220, step, QEasingCurve.Type.OutCubic,
                                        lambda: setattr(self, "_prev", None))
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
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        layers = ([(self._prev, 1.0)] if self._prev is not None else []) + \
                 [(self._px, self._mix)]
        for px, alpha in layers:
            if px is None or px.isNull() or alpha <= 0:
                continue
            # contain-fit; the zoom ghost (ui/zoom.py) lands on exactly this rect
            k = min(self.width() / px.width(), self.height() / px.height())
            w, h = px.width() * k, px.height() * k
            p.setOpacity(alpha)
            p.drawPixmap(QRectF((self.width() - w) / 2, (self.height() - h) / 2, w, h),
                         px, QRectF(px.rect()))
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
        self._k = 0.0                   # 0 hidden .. 1 fully popped
        self._tw = None
        self.setFixedSize(self._S, self._S)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)

    # Mockup: 88 px rounded square (radius 22), black 60 %, mono 22 px
    # semibold; pops in from scale .85 and shrinks back out.
    _S, _R = 88, 22
    _IN_MS, _OUT_MS = 160, 220

    def setText(self, text: str) -> None:
        self._text = text
        self.update()

    def text(self) -> str:
        return self._text

    def _set_k(self, k: float) -> None:
        self._k = k
        self.setWindowOpacity(k)
        self.update()

    def pop(self, text: str) -> None:
        """Show ``text``; a value change while visible just swaps the text."""
        self.setText(text)
        if self._tw is not None:
            self._tw.stop()
        if not self.isVisible():
            self._set_k(0.0)
            self.show()
        start = self._k
        self._tw = _anim.tween(self._IN_MS, lambda t: self._set_k(_anim.lerp(start, 1.0, t)),
                              QEasingCurve.Type.OutCubic)

    def fade_out(self) -> None:
        if not self.isVisible():
            return
        if self._tw is not None:
            self._tw.stop()
        start = self._k
        self._tw = _anim.tween(self._OUT_MS, lambda t: self._set_k(_anim.lerp(start, 0.0, t)),
                              QEasingCurve.Type.InCubic, on_done=self.hide)

    def hide_now(self) -> None:
        if self._tw is not None:
            self._tw.stop()
        self._k = 0.0
        self.hide()

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        s = 0.85 + 0.15 * self._k
        c = self._S / 2
        p.translate(c, c)
        p.scale(s, s)
        p.translate(-c, -c)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(QColor(0, 0, 0, 153)))
        p.drawRoundedRect(QRectF(self.rect()), self._R, self._R)
        p.setFont(_tok.font(22, QFont.Weight.DemiBold, mono=True))
        p.setPen(QColor(242, 244, 245))
        p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, self._text)
        p.end()


# ---------------------------------------------------------------------------
# VideoPlayer
# ---------------------------------------------------------------------------

class _FrameBridge(QObject):
    """ffmpeg runs off the Qt thread; the result comes back through here."""
    done = pyqtSignal(str, bool)   # out_path, ok


class _PosterBridge(QObject):
    ready = pyqtSignal(str, object)   # path, QImage|None


def _glyph_icon(name: str, size: int = 16) -> "QIcon":
    """A ui/glyphs stroke icon as a QIcon for stylesheet buttons."""
    from PyQt6.QtGui import QIcon
    from ui import glyphs as _glyphs
    px = QPixmap(size * 2, size * 2)
    px.setDevicePixelRatio(2.0)
    px.fill(QColor(0, 0, 0, 0))
    p = QPainter(px)
    _glyphs.draw(p, name, QRectF(0, 0, size, size), QColor(242, 244, 245), 1.8)
    p.end()
    return QIcon(px)


class _Slot(QWidget):
    """Clips one child laid out at its full size (``full()`` -> (w, h)).

    Opening the editor animates the slot from 0 to full while the window
    grows by the same amount, so the video area never changes size and the
    timeline / export panel are pulled out from the window's edges rather
    than squeezed."""

    def __init__(self, child: QWidget, full) -> None:
        super().__init__()
        self._child = child
        self._full = full
        child.setParent(self)
        _solid_bg(self, _EDT_BG)

    def resizeEvent(self, _) -> None:
        self._place()

    def _place(self) -> None:
        # Size only: the child's position belongs to whatever animates it.
        w, h = self._full()
        self._child.resize(w if w > 0 else self.width(), h if h > 0 else self.height())


class _PlayerAppFilter(QObject):
    """Installed on QApplication only while VideoPlayer is visible.

    Captures Space press/release across every child widget (so focused buttons
    or sliders don't consume Space and we get key-release for hold-2x), and
    catches MouseMove over the player and its floating OSD in fullscreen.
    """

    def __init__(self, owner: "VideoPlayer") -> None:
        super().__init__(owner)
        self._owner = owner

    def eventFilter(self, obj, event) -> bool:
        owner = self._owner
        if not owner.isVisible():
            return False
        etype = event.type()
        if obj is owner:
            if etype == QEvent.Type.WindowDeactivate:
                owner._cancel_space_hold()
                owner._sync_satellites()
            elif etype in (QEvent.Type.WindowActivate, QEvent.Type.WindowStateChange):
                _anim.later(0, owner, owner._sync_satellites)
        if etype == QEvent.Type.KeyPress:
            if (event.key() == Qt.Key.Key_Space
                    and not (event.modifiers() & (
                        Qt.KeyboardModifier.ControlModifier
                        | Qt.KeyboardModifier.AltModifier
                        | Qt.KeyboardModifier.MetaModifier))
                    and isinstance(obj, QWidget)
                    and obj.window() is owner):
                return owner._on_space_press(event)
        elif etype == QEvent.Type.KeyRelease:
            if (event.key() == Qt.Key.Key_Space
                    and owner._space_down
                    and isinstance(obj, QWidget)
                    and obj.window() is owner):
                return owner._on_space_release(event)
        elif etype == QEvent.Type.MouseMove and owner._fullscreen:
            if isinstance(obj, QWidget) and obj.window() in (owner, owner._osd):
                owner._osd_wake()
        return False


class VideoPlayer(QWidget):
    preview_changed = pyqtSignal(str)  # empty path when the preview is closed

    def __init__(self, parent=None, monitor: int = 0) -> None:
        super().__init__(
            parent,
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowStaysOnTopHint,
        )
        self._monitor = max(0, int(monitor))
        _solid_bg(self, _BG)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        QShortcut(QKeySequence(Qt.Key.Key_F), self, activated=self._toggle_fullscreen)
        QShortcut(QKeySequence(Qt.Key.Key_Escape), self, activated=self._on_escape)
        QShortcut(QKeySequence(Qt.Key.Key_I), self, activated=self._set_in_here)
        QShortcut(QKeySequence(Qt.Key.Key_O), self, activated=self._set_out_here)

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
        self._frame_bridge = _FrameBridge()
        self._frame_bridge.done.connect(self._on_frame_saved)
        self._poster_bridge = _PosterBridge()
        self._poster_bridge.ready.connect(self._on_poster_ready)
        self._poster_path = ""
        self._video_info: dict = {}
        self._player:  "QMediaPlayer | None" = None
        self._audio:   "QAudioOutput | None" = None
        self._follower: "_mix.AudioFollower | None" = None   # plays mixed previews
        self._user_muted = False
        self._route_pending = False      # muted while an audio switch is deferred
        self._route_seq = 0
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
        self._before_hide_cb       = None
        self._base_h = 0
        self._scrubbing        = False
        self._was_playing      = False
        self._pending_seek_ms  = -1
        self._last_scrub_seek_ms = -1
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
        self._space_down = False
        self._space_boosted = False
        self._space_saved_rate: "float | None" = None
        self._space_started_playback = False
        self._space_hold_timer = QTimer(self)
        self._space_hold_timer.setSingleShot(True)
        self._space_hold_timer.setInterval(_SPACE_HOLD_MS)
        self._space_hold_timer.timeout.connect(self._begin_space_boost)
        self._app_filter = _PlayerAppFilter(self)
        self._app_filter_installed = False
        self._last_fs_cursor_pos = QPoint()
        self._fs_mouse_poll = QTimer(self)
        self._fs_mouse_poll.setInterval(_FS_MOUSE_POLL_MS)
        self._fs_mouse_poll.timeout.connect(self._poll_fs_mouse)
        self._scrub_preview_target_ms = -1
        self._scrub_preview_running_ms = -1
        self._scrub_preview_path = ""
        self._scrub_preview_cache: dict[tuple[str, int], QPixmap] = {}
        self._scrub_process = QProcess(self)
        self._scrub_process.setProcessChannelMode(
            QProcess.ProcessChannelMode.SeparateChannels)
        self._scrub_process.finished.connect(self._on_scrub_preview_finished)
        # Shared kill-on-close job: no orphaned ffmpeg if OBSPlay dies mid-scrub.
        self._scrub_process.started.connect(
            lambda: _winapi.assign_pid_to_shared_job(int(self._scrub_process.processId())))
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
        hl.setContentsMargins(20, 0, 14, 0)
        hl.setSpacing(8)

        back = QPushButton("")
        back.setIcon(_glyph_icon("back", 18))
        back.setFixedSize(40, 40)
        back.setToolTip("Back")
        back.setAccessibleName("Back")
        back.setCursor(Qt.CursorShape.PointingHandCursor)
        back.setStyleSheet(
            "QPushButton { border: none; border-radius: 11px; background: transparent; }"
            " QPushButton:hover { background: rgba(255,255,255,22); }")
        back.clicked.connect(lambda: self.close_player(force=True))
        hl.addWidget(back)

        left = QVBoxLayout(); left.setSpacing(3)
        left.setAlignment(Qt.AlignmentFlag.AlignVCenter)
        self._title_lbl = QLabel("—")
        self._title_lbl.setStyleSheet(
            f"color: #F2F4F5; font-size: 16px; font-weight: 600; background: transparent; {_F}")
        # The second line is the clip's meta (game · length · size); status
        # messages ("Saving frame…") borrow it and _restore_file_label puts
        # the meta back.
        self._file_lbl = QLabel("")
        self._file_lbl.setStyleSheet(
            "color: #A3A9B1; font-size: 12px; background: transparent; "
            "font-family: 'Cascadia Mono', Consolas, monospace;")
        left.addWidget(self._title_lbl)
        left.addWidget(self._file_lbl)
        hl.addLayout(left, 1)


        ghost = (
            "QPushButton { min-height: 38px; max-height: 38px; padding: 0 14px; border-radius: 11px;"
            " border: 1px solid rgba(255,255,255,26); background: rgba(255,255,255,10);"
            f" color: #F2F4F5; font-size: 13px; {_F} }}"
            " QPushButton:hover { background: rgba(255,255,255,24); border-color: rgba(255,255,255,46); }")
        self._frame_btn = QPushButton("  Save frame")
        self._frame_btn.setIcon(_glyph_icon("camera"))
        self._frame_btn.setToolTip("Save the current frame as PNG")
        self._frame_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._frame_btn.setStyleSheet(ghost)
        self._frame_btn.clicked.connect(self._save_frame)
        hl.addWidget(self._frame_btn)

        self._folder_btn = QPushButton("")
        self._folder_btn.setIcon(_glyph_icon("folder"))
        self._folder_btn.setFixedWidth(44)
        self._folder_btn.setToolTip("Show in folder")
        self._folder_btn.setAccessibleName("Show in folder")
        self._folder_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._folder_btn.setStyleSheet(ghost.replace("padding: 0 14px", "padding: 0"))
        self._folder_btn.clicked.connect(self._open_folder)
        hl.addWidget(self._folder_btn)

        close_btn = _IBtn("close", 38)
        close_btn.clicked.connect(lambda: self.close_player(force=True))
        hl.addWidget(close_btn)
        root.addWidget(hdr)

        # ── Video area ───────────────────────────────────────────────
        self._stack = QStackedWidget()
        _solid_bg(self._stack, QColor(0, 0, 0))
        self._stack.installEventFilter(self)

        self._poster = _PosterLabel()
        self._poster.setMouseTracking(True)
        self._poster.installEventFilter(self)
        self._poster.clicked.connect(self._toggle_play)
        self._poster.double_clicked.connect(self._toggle_fullscreen)
        self._stack.addWidget(self._poster)

        if _HAS_MM:
            self._video_widget = QVideoWidget()
            _solid_bg(self._video_widget, QColor(0, 0, 0))
            self._video_widget.setMouseTracking(True)
            self._video_widget.installEventFilter(self)
            self._track_video_mouse()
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
        self._speed_overlay.hide_now()
        self._speed_overlay_timer = QTimer(self)
        self._speed_overlay_timer.setSingleShot(True)
        self._speed_overlay_timer.setInterval(900)
        self._speed_overlay_timer.timeout.connect(self._speed_overlay.fade_out)

        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)
        left = QVBoxLayout()
        left.setContentsMargins(0, 0, 0, 0)
        left.setSpacing(0)
        self._video_box = QWidget()
        _solid_bg(self._video_box, _BG)
        vb = QVBoxLayout(self._video_box)
        vb.setContentsMargins(20, 18, 20, 18)
        vb.addWidget(self._stack)
        left.addWidget(self._video_box, 1)
        body.addLayout(left, 1)
        root.addLayout(body, 1)

        # ── Transport: floats over the bottom of the video (_Osd) ───────
        bar = QWidget(); bar.setFixedHeight(56)
        bar.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        bl = QHBoxLayout(bar)
        bl.setContentsMargins(8, 0, 10, 0)
        bl.setSpacing(10)

        self._play_btn = _IBtn("play", 36)
        self._play_btn.clicked.connect(self._toggle_play)
        bl.addWidget(self._play_btn)

        self._scrubber = _Scrubber()
        self._scrubber.seek.connect(self._on_seek)
        self._scrubber.seek_started.connect(self._on_seek_start)
        self._scrubber.seek_ended.connect(self._on_seek_end)
        bl.addWidget(self._scrubber, 1)

        self._time_lbl = QLabel("0:00.00 / 0:00.00")
        self._time_lbl.setTextFormat(Qt.TextFormat.RichText)
        self._time_lbl.setStyleSheet(
            "color: #F2F4F5; font-size: 13px; min-width: 150px; background: transparent; "
            "font-family: 'Cascadia Mono', Consolas, monospace;")
        bl.addWidget(self._time_lbl)

        bl.addStretch(1)

        self._speed_lbl = QLabel("1×")
        self._speed_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._speed_lbl.setFixedWidth(42)
        self._speed_lbl.setToolTip(
            "Mouse wheel: playback speed 0.1×–10× · Hold Space: 2×")
        self._speed_lbl.setStyleSheet(_SPEED_LBL_NORMAL)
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


        self._fs_btn = _IBtn("expand", 34)
        self._fs_btn.clicked.connect(self._toggle_fullscreen)
        bl.addWidget(self._fs_btn)

        self._bar = bar
        self._osd = _Osd(self, bar)
        self._corners = [_Corner(self, w) for w in ("tl", "tr", "bl", "br")]
        self._osd_timer = QTimer(self)
        self._osd_timer.setSingleShot(True)
        self._osd_timer.setInterval(2000)
        self._osd_timer.timeout.connect(self._osd_idle)
        self._satellites_on = False

        # ── Editor: timeline under the video, export panel on the right ─
        self._edit_panel = _EditPanel(self)
        ep = self._edit_panel
        self._tl_slot = _Slot(ep, lambda: (0, ep.preferred_height()))
        self._side_slot = _Slot(ep.sidebar, lambda: (_SIDEBAR_W, 0))
        self._side_k = 1.0                 # export panel: always beside the video
        self._tl_h = float(ep.preferred_height())
        self._tl_anim = None
        self._side_slot.setVisible(True)
        ep.sidebar.setVisible(True)        # its slot decides whether it shows
        # The thin bar is the seek control only in fullscreen; windowed, the
        # filmstrip timeline is.
        self._scrubber.setVisible(False)
        rs = ep._range_scrubber
        rs.seek_started.connect(self._on_seek_start)
        rs.seek.connect(self._strip_seek)
        rs.seek_ended.connect(self._on_seek_end)
        left.addWidget(self._tl_slot)
        body.addWidget(self._side_slot)

    # ── Geometry ──────────────────────────────────────────────────────────────

    def set_monitor(self, monitor: int) -> None:
        """Open on the same screen as the overlay (quick_menu.monitor)."""
        self._monitor = max(0, int(monitor))

    def _target_screen(self):
        screens = QApplication.screens()
        if self._monitor < len(screens):
            return screens[self._monitor]
        return QApplication.primaryScreen()

    def _fit_to_screen(self) -> None:
        if self._fullscreen:
            return
        g = self._target_screen().availableGeometry()
        self._base_w = min(1280, int(g.width()  * 0.72))
        # The video area takes the clip's own shape (a 21:9 recording gets a
        # wide, short box instead of a 16:9 box with black bars), within the
        # screen: header 56 + top 18 + video + 6 + transport 52.
        video_w = self._base_w - 40
        video_h = round(video_w / max(1.2, min(2.6, getattr(self, "_aspect", 16 / 9))))
        max_h = int(g.height() * 0.95) - self._edit_panel.preferred_height()
        self._base_h = min(56 + 18 + video_h + 18, max_h)
        self._tl_h = float(self._edit_panel.preferred_height())
        self._layout_window()

    def _layout_window(self) -> None:
        """Window = video + transport (base) + timeline below + export panel
        to the right (scaled by how far it is open), centred on the screen.
        The slots grow by exactly what the window grows by, so the video
        area keeps its size while panels slide in."""
        if self._fullscreen or self._base_w <= 0:
            return
        g = self._target_screen().availableGeometry()
        tl = round(self._tl_h) if self._tl_slot.isVisible() else 0
        side = round(_SIDEBAR_W * self._side_k)
        w = min(self._base_w + side, int(g.width() * 0.96))
        h = min(self._base_h + tl, int(g.height() * 0.95))
        self._tl_slot.setFixedHeight(tl)
        self._side_slot.setFixedWidth(side)
        self._side_slot.setVisible(side > 0)
        self.setFixedSize(w, h)
        self.move(g.x() + (g.width() - w) // 2, g.y() + (g.height() - h) // 2)

    def _animate_timeline(self) -> None:
        """Ease the timeline to its new height (audio lanes folded/unfolded,
        tracks arrived)."""
        target = float(self._edit_panel.preferred_height())
        if self._tl_anim is not None:
            self._tl_anim.stop()
        start = self._tl_h
        if not self.isVisible() or abs(target - start) < 1:
            self._tl_h = target
            self._layout_window()
            return

        def step(p: float) -> None:
            self._tl_h = _anim.lerp(start, target, p)
            self._layout_window()
        self._tl_anim = _anim.tween(260, step, QEasingCurve.Type.OutQuart)

    def _resize_for_edit(self) -> None:
        """Kept for the edit panel: its preferred height changed."""
        self._animate_timeline()

    # ── Export panel ─────────────────────────────────────────────────────────

    def _on_range_changed(self) -> None:
        self._sync_scrubber_trim()

    def _set_in_here(self) -> None:
        self._edit_panel.set_trim_in_from_position(self.current_position_ms())
        self._on_range_changed()

    def _set_out_here(self) -> None:
        self._edit_panel.set_trim_out_from_position(self.current_position_ms())
        self._on_range_changed()

    def _strip_seek(self, ms: int) -> None:
        # The filmstrip drives the same scrub pipeline the thin bar does;
        # keep the bar's notion of "where the pointer is" in step with it.
        self._scrubber._pos_ms = ms
        self._on_seek(ms)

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
        windowed layout depends on.  Fullscreen is for watching: the timeline
        and the export panel step aside and the thin seek bar comes back.
        """
        if self._fullscreen:
            return
        screen = self.screen() or QApplication.primaryScreen()
        self._pre_fs_geom = self.geometry()
        if self._tl_anim is not None:
            self._tl_anim.stop()
        self._tl_slot.setVisible(False)
        self._side_slot.setVisible(False)
        self._video_box.layout().setContentsMargins(0, 0, 0, 0)
        self._scrubber.setVisible(True)
        self._hdr.setVisible(False)
        self._fullscreen = True
        self._fs_btn.set_kind("collapse")
        self._sync_scrubber_trim()

        # setFixedSize() clamped min == max — release it before resizing.
        self.setMinimumSize(0, 0)
        self.setMaximumSize(_QWIDGETSIZE_MAX, _QWIDGETSIZE_MAX)
        self.setGeometry(screen.geometry())
        self._last_fs_cursor_pos = QCursor.pos()
        self._track_video_mouse()
        self._fs_mouse_poll.start()
        self.raise_()
        self.activateWindow()
        _anim.later(0, self, lambda: self._set_satellites(True))

    def _exit_fullscreen(self) -> None:
        if not self._fullscreen:
            return
        self._fullscreen = False
        self._fs_mouse_poll.stop()
        self._fs_btn.set_kind("expand")
        self._hdr.setVisible(True)
        self._scrubber.setVisible(False)
        self._video_box.layout().setContentsMargins(20, 18, 20, 18)
        self._tl_slot.setVisible(True)
        self._side_k = 1.0
        self._layout_window()
        self._sync_scrubber_trim()
        self._osd_timer.stop()
        self._set_video_cursor_hidden(False)
        self.raise_()
        self.activateWindow()
        _anim.later(0, self, lambda: self._set_satellites(True))

    def _on_escape(self) -> None:
        """Esc steps back one level: fullscreen -> trim selection -> close player."""
        if self._fullscreen:
            self._exit_fullscreen()
        elif not self._edit_panel._range_scrubber.is_full():
            self._edit_panel.reset_trim()
        else:
            self.close_player(force=True)

    def route_audio(self, audio_index: "int | None", mix_path: str = "") -> None:
        """
        Route preview audio: either one stream of the file (``audio_index``),
        or a rendered mix played by the follower while the file's own audio is
        disabled (``mix_path``).

        setActiveAudioTrack is deferred to a clean event-loop tick: calling it
        synchronously from inside a Qt callback (mediaStatusChanged, a queued
        cross-thread slot, …) intermittently crashes the FFmpeg media backend.
        """
        # QMediaPlayer uses -1 to disable every audio stream.  This is also the
        # preview state when the export selection contains no kept tracks.
        idx = -1 if (mix_path or audio_index is None) else audio_index
        self._route_seq += 1
        seq = self._route_seq
        if not mix_path and self._follower is not None:
            self._follower.detach()

        def _do() -> None:
            if self._player is None or seq != self._route_seq:
                return                   # superseded by a newer route
            # Switching the active track while peak-extraction ffmpeg jobs are
            # running races the media backend and crashes it — wait them out.
            if self._edit_panel.peaks_in_flight() > 0:
                # Until the switch lands the player keeps playing whatever was
                # active before (track 1 on open), so stay silent meanwhile.
                if not self._route_pending and self._player.activeAudioTrack() != idx:
                    self._route_pending = True
                    self._apply_output()
                QTimer.singleShot(150, _do)
                return
            try:
                tracks = self._player.audioTracks()
            except Exception:
                return
            if idx == -1 or (tracks and 0 <= idx < len(tracks)):
                self._player.setActiveAudioTrack(idx)
            if mix_path and self._follower is not None:
                self._follower.attach(mix_path)
            if self._route_pending:
                self._route_pending = False
                self._apply_output()

        QTimer.singleShot(0, _do)

    def _apply_output(self) -> None:
        """Push volume/mute to both the file's audio and the mix follower."""
        volume = self._vol_slider.value() / 100.0
        if self._audio:
            self._audio.setVolume(volume)
            self._audio.setMuted(self._user_muted or self._route_pending)
        if self._follower is not None:
            self._follower.set_output(volume, self._user_muted)

    def _on_media_status(self, status) -> None:
        # audioTracks() is only populated once the media is loaded; re-apply the
        # chosen preview track then (the source switch right after setSource is too early).
        if _HAS_MM and status == QMediaPlayer.MediaStatus.LoadedMedia:
            self._edit_panel.reapply_audible()
            self._add_stream_meta()

    def _add_stream_meta(self) -> None:
        """Resolution and frame rate join the meta line once the media is
        loaded (the mockup's "Some Game · 0:42 · 1920×1080 · 60 fps · 61 MB")."""
        try:
            md = self._player.metaData()
            res = md.value(QMediaMetaData.Key.Resolution)
            fps = md.value(QMediaMetaData.Key.VideoFrameRate)
        except Exception:
            return
        extra = []
        if res is not None and hasattr(res, "width") and res.width() > 0:
            extra.append(f"{res.width()}\u00d7{res.height()}")
        if fps:
            extra.append(f"{round(float(fps))} fps")
        parts = list(getattr(self, "_meta_parts", []))
        if not extra or not parts:
            return
        size = parts.pop()                    # keep the size last
        self._meta_text = "  ·  ".join(parts + extra + [size])
        self._file_lbl.setText(self._meta_text)

    # ── Load & show ───────────────────────────────────────────────────────────

    def load(self, video: dict) -> None:
        self._cancel_space_hold()
        self._video_info = video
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

        dur_s = float(video.get("duration_s", 0) or 0)
        game_name = video.get("game", "")
        if game_name.lower() in _EXPORT_FOLDERS:
            game_name = ""                    # an export subfolder, not a game
        meta = [game_name]
        if dur_s > 0:
            meta.append(f"{int(dur_s // 60)}:{int(dur_s % 60):02d}")
        meta.append(size)
        self._meta_parts = [m for m in meta if m]
        self._meta_text = "  ·  ".join(self._meta_parts)
        self._title_lbl.setText(os.path.splitext(fname)[0] or game)
        self._file_lbl.setText(self._meta_text)

        # Gallery thumbnails are 360 px now, so they only serve as an instant
        # stand-in; the sharp poster is fetched off-thread and swapped in.
        # The sharp poster if tiles already had it made (they prefetch on
        # hover); otherwise the thumbnail now and the poster when ffmpeg is
        # done — that late swap cross-fades instead of popping.
        sharp = _thumbnailer.cached_poster(path) if path else None
        px: QPixmap | None = sharp or video.get("pixmap")
        self._poster.set_pixmap(px, fade=False)
        self._poster_path = path
        # A new clip starts unselected — even one whose file is missing, so a
        # selection from the previous clip can't linger on it.
        self._edit_panel.set_duration(int(video.get("duration_s", 0) * 1000))
        self._edit_panel.reset_trim()
        self._edit_panel.set_position(0)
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

        # Let go of the previous clip first, also when this one is missing:
        # a still-open source or preview mix keeps the file locked (WinError 32).
        if self._player is not None:
            if self._follower is not None:
                self._follower.detach()   # before load_tracks deletes the old clip's mixes
            self._route_seq += 1      # drop routes still waiting on the old clip
            self._route_pending = False
            self._player.stop()
            self._player.setSource(QUrl())    # force unload -> durationChanged fires on reload

        if not path or not os.path.exists(path):
            self._title_lbl.setText("File not found")
            self._file_lbl.setText("Gallery is updating, try again")
            self._edit_panel.load_tracks(path, 0)   # drop the last clip's lanes
            self._play_btn.set_kind("play")
            return

        if _HAS_MM:
            if self._player is None:
                self._player = QMediaPlayer(self)
                self._audio  = QAudioOutput(self)
                self._player.setAudioOutput(self._audio)
                self._player.setVideoOutput(self._video_widget)
                self._player.positionChanged.connect(self._on_position)
                self._player.durationChanged.connect(self._on_duration)
                self._player.playbackStateChanged.connect(self._on_state)
                self._player.mediaStatusChanged.connect(self._on_media_status)
                self._player.errorOccurred.connect(self._on_media_error)
                self._follower = _mix.AudioFollower(self._player, self)
            self._player.setSource(QUrl.fromLocalFile(path))
            self._apply_output()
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
        self._time_lbl.setText("00:00 / 00:00")

    def show_for(self, video: dict) -> None:
        thumb = video.get("pixmap")
        if thumb is not None and not thumb.isNull() and thumb.height() > 0:
            self._aspect = thumb.width() / thumb.height()
        self._fit_to_screen()
        self.load(video)
        origin = None if self.isVisible() else _zoom.origin_rect(video.get("path", ""))
        if origin is not None:
            # The whole window grows out of the clicked tile: the ghost morphs
            # from the tile into the window's exact layout (frame letterboxed
            # in the video area), then the real, already-painted window takes
            # over in one frame and the ghost cross-fades away on top of it.
            self._fade_window(0.0, 0)
            self.show()
            self._set_satellites(False)
            self.layout().activate()          # real geometry before measuring
            _zoom.run(self._ghost_pixmap(video), origin, self.geometry(),
                      _zoom.OPEN_MS, 12, 0,
                      inner_from=origin, inner_to=self._video_area_global(),
                      fit_from=0.0, fit_to=1.0,
                      on_land=self._after_zoom_in, linger_ms=110,
                      chrome=self._snapshot(), on_press=self._ghost_pressed)
        else:
            self._fade_window(1.0, 0)
            self.show()
            _anim.later(0, self, lambda: self._set_satellites(True))
        self.raise_()
        self.activateWindow()
        self.preview_changed.emit(video.get("path", ""))

    def _after_zoom_in(self) -> None:
        """The ghost has landed exactly on the window: show the real one."""
        if not self.isVisible():
            return
        self._fade_window(1.0, 0)
        self._set_satellites(True)

    def _ghost_pressed(self) -> None:
        """A click on the flying preview means "play": the ghost holds it
        until it lands, then the player starts.  Never pauses, so a second
        click during the flight is harmless."""
        if not self.isVisible():
            return
        if self._player is not None and self._player.isPlaying():
            return
        self._toggle_play()

    def _ghost_pixmap(self, video: dict) -> "QPixmap | None":
        """The sharpest frame we already have: the player's poster once it
        is loaded for this clip, else the gallery thumbnail."""
        px = getattr(self._poster, "_px", None)
        if (px is not None and not px.isNull()
                and self._poster_path == video.get("path", "")):
            return px
        return video.get("pixmap")

    # ── satellites: transport OSD and rounded corners over the video ─────────

    def _set_satellites(self, on: bool) -> None:
        """Show the OSD (and, windowed, the corner masks) — only while the
        player itself is fully on screen; the zoom ghost owns the screen
        until then."""
        # Queued fullscreen/zoom callbacks may arrive after focus loss has
        # closed the linked overlay. Owned tool windows can show independently
        # of a hidden owner, so check the player at every entry point.
        self._satellites_on = on and self.isVisible()
        self._sync_satellites()

    def _satellites_allowed(self) -> bool:
        # Some Qt platform plugins activate an owned tool despite the
        # no-activate flags. Moving focus inside this group keeps it alive.
        active = (self.isActiveWindow()
                  or QApplication.activeWindow() in [self._osd, *self._corners])
        return (self._satellites_on and self.isVisible()
                and active and not self.isMinimized())

    def _hide_satellites(self) -> None:
        self._osd_timer.stop()
        self._osd.hide()
        for c in self._corners:
            c.hide()
        self._edit_panel._card.hide()
        self._set_video_cursor_hidden(False)

    def _sync_satellites(self) -> None:
        if not self._satellites_allowed():
            self._hide_satellites()
            return
        self._place_satellites()
        self._osd.show()
        self._osd.raise_()
        for c in self._corners:
            c.setVisible(not self._fullscreen)
            c.raise_()
        if self._fullscreen:
            self._osd_timer.start()

    def _place_satellites(self) -> None:
        if not hasattr(self, "_osd"):
            return
        r = QRect(self._stack.mapToGlobal(QPoint(0, 0)), self._stack.size())
        inset = 16 if not self._fullscreen else 24
        w = r.width() - 2 * inset if not self._fullscreen else min(r.width() - 2 * inset, 1100)
        self._osd.setGeometry(r.center().x() - w // 2, r.bottom() - inset - 56 + 1, w, 56)
        R = _Corner.R
        pos = {"tl": (r.left(), r.top()), "tr": (r.right() - R + 1, r.top()),
               "bl": (r.left(), r.bottom() - R + 1), "br": (r.right() - R + 1, r.bottom() - R + 1)}
        for c in self._corners:
            c.move(*pos[c.which])

    def _snapshot(self) -> QPixmap:
        """The window as it looks with its OSD and rounded corners — the
        zoom ghost carries this, so nothing pops in when it lands."""
        shot = self.grab()
        self._place_satellites()
        p = QPainter(shot)
        for win in [self._osd] + (self._corners if not self._fullscreen else []):
            p.drawPixmap(win.pos() - self.pos(), win.grab())
        p.end()
        return shot

    def _track_video_mouse(self) -> None:
        """Ensure QVideoWidget and its internal child surface(s) emit MouseMove
        even with no mouse button held, so fullscreen controls wake on hover."""
        vw = getattr(self, "_video_widget", None)
        if vw is None:
            return
        vw.setMouseTracking(True)
        for child in vw.findChildren(QWidget):
            child.setMouseTracking(True)

    def _set_video_cursor_hidden(self, hidden: bool) -> None:
        vw = getattr(self, "_video_widget", None)
        if hidden:
            self._stack.setCursor(Qt.CursorShape.BlankCursor)
            self._poster.setCursor(Qt.CursorShape.BlankCursor)
            if vw is not None:
                vw.setCursor(Qt.CursorShape.BlankCursor)
                for child in vw.findChildren(QWidget):
                    child.setCursor(Qt.CursorShape.BlankCursor)
        else:
            self._stack.unsetCursor()
            self._poster.setCursor(Qt.CursorShape.PointingHandCursor)
            if vw is not None:
                vw.unsetCursor()
                for child in vw.findChildren(QWidget):
                    child.unsetCursor()

    def _poll_fs_mouse(self) -> None:
        """Fallback for native video surfaces that swallow WM_MOUSEMOVE."""
        if not (self._fullscreen and self.isVisible()):
            self._fs_mouse_poll.stop()
            return
        pos = QCursor.pos()
        if pos != self._last_fs_cursor_pos:
            self._last_fs_cursor_pos = pos
            if self.geometry().contains(pos):
                self._osd_wake()

    def _osd_idle(self) -> None:
        """Fullscreen: controls and cursor step aside after 2 s of stillness."""
        if not self._fullscreen:
            return
        if not self._satellites_allowed():
            self._hide_satellites()
            return
        if self._osd.underMouse() or self._scrubbing:
            self._osd_timer.start()
            return
        self._osd.hide()
        self._set_video_cursor_hidden(True)

    def _osd_wake(self) -> None:
        if self._fullscreen and self._satellites_allowed():
            self._last_fs_cursor_pos = QCursor.pos()
            if not self._osd.isVisible():
                self._place_satellites()
                self._osd.show()
                self._osd.raise_()
            self._set_video_cursor_hidden(False)
            self._osd_timer.start()

    def moveEvent(self, e) -> None:
        super().moveEvent(e)
        if getattr(self, "_satellites_on", False):
            self._place_satellites()

    def hideEvent(self, e) -> None:
        super().hideEvent(e)
        self._cancel_space_hold()
        self._install_app_filter(False)
        if hasattr(self, "_fs_mouse_poll"):
            self._fs_mouse_poll.stop()
        if hasattr(self, "_osd"):
            self._osd_timer.stop()
            self._set_video_cursor_hidden(False)
            self._set_satellites(False)
            self._edit_panel._card.hide()

    def _video_area_global(self) -> QRect:
        if self.isVisible() and self._stack.width() > 0:
            return QRect(self._stack.mapToGlobal(QPoint(0, 0)), self._stack.size())
        # Not laid out yet — header and control bar have fixed heights
        tl = round(self._tl_h) if self._tl_slot.isVisible() else 0
        return QRect(self.x() + 20, self.y() + 56 + 18,
                     self.width() - round(_SIDEBAR_W * self._side_k) - 40,
                     max(1, self.height() - 56 - 36 - tl))

    def _fade_window(self, target: float, ms: int) -> None:
        anim = getattr(self, "_win_fade", None)
        if anim is not None:
            anim.stop()
        if ms <= 0:
            self.setWindowOpacity(target)
            return
        start = self.windowOpacity()
        self._win_fade = _anim.tween(
            ms, lambda p: self.setWindowOpacity(_anim.lerp(start, target, p)))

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

    def set_before_hide_callback(self, on_before_hide) -> None:
        """Called just before a visible player hides so the parent overlay can
        reclaim foreground focus while this process still owns it."""
        self._before_hide_cb = on_before_hide

    def enqueue_compress(self, path: str, duration_s: float = 0.0,
                         preset: str = "balanced") -> bool:
        """Queue a compress of ``path`` without opening it (gallery bulk
        action).  Returns False if the file or preset is unknown."""
        if self._edit_panel is None:
            return False
        return self._edit_panel.enqueue_compress(path, duration_s, preset)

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
        """Hide the player.  Exports are not affected — they run on without
        the window.  ``force=False`` keeps a busy player open; overlays pass
        True when they close, so overlay and player always go together."""
        if not force and self._edit_panel and self._edit_panel.is_busy():
            return
        was_visible = self.isVisible()
        zoom_args = None
        # Shrink back into the tile the clip came from, if it is still there.
        if was_visible and not self._fullscreen:
            path = self._video_info.get("path", "")
            target = _zoom.origin_rect(path, fresh_only=False)
            if target is not None:
                zoom_args = (
                    self._ghost_pixmap(self._video_info),
                    self.geometry(),
                    target,
                    self._video_area_global(),
                    self._snapshot(),
                )
        # Leave fullscreen first so the next clip opens windowed again.
        self._exit_fullscreen()
        self._cancel_space_hold()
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
        if self._follower is not None:
            self._follower.detach()
        self._route_seq += 1
        self._route_pending = False
        self._edit_panel.release_preview_mix()
        self._speed_overlay_timer.stop()
        self._speed_overlay.hide_now()
        self._keyboard_seek_in_flight = False
        self._keyboard_seek_pending_ms = -1
        self._keyboard_seek_frame_pending = False
        self._keyboard_seek_flush_timer.stop()
        self._keyboard_seek_watchdog.stop()
        self._pos_timer.stop()
        if was_visible and self._before_hide_cb:
            self._before_hide_cb()
        if zoom_args is not None:
            px, geom, target, inner_from, chrome = zoom_args
            _zoom.run(px, geom, target, _zoom.CLOSE_MS, 0, 12, fade_out=True,
                      inner_from=inner_from, inner_to=target,
                      fit_from=1.0, fit_to=0.0, chrome=chrome, chrome_in=False)
        self.hide()
        self._release_frames()
        self.preview_changed.emit("")

    def _release_frames(self) -> None:
        """Drop decoded frames of the closed clip (~40 MB: scrub previews,
        poster, filmstrip).  load() fetches them again, mostly from disk."""
        self._scrub_preview_cache.clear()
        self._poster.set_pixmap(None, fade=False)
        rs = self._edit_panel._range_scrubber
        rs._poster = None
        rs.set_frames([])
        self._edit_panel._card._px = None

    def _sync_scrubber_trim(self) -> None:
        """Mirror the trim selection onto the main scrubber.

        Called whenever the selection changes or the panel is shown or hidden:
        with the panel away (fullscreen) the whole clip is live again.
        """
        panel = self._edit_panel
        if panel.isVisible():
            out = panel.get_trim_out()
            if out > 0:
                self._scrubber.set_trim(panel.get_trim_in(), out)
                return
        self._scrubber.clear_trim()

    def _playback_bounds(self) -> tuple[int, int]:
        """Range the playhead may occupy: the selection while the edit panel
        is shown, the whole clip otherwise."""
        if self._edit_panel.isVisible():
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
            self._show_center_overlay(f"{sign}{abs(seconds):g} s")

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
            return

        target = self._clamp_seek_ms(self._player.position() + delta_ms)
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

    def _start_playback(self) -> None:
        if self._player is None:
            return
        # Position can only sit outside the range right after the panel comes
        # back from fullscreen; every other path clamps, so this never yanks
        # the playhead out from under the user mid-session.
        lo, hi = self._playback_bounds()
        pos = self._player.position()
        if hi > lo and not (lo <= pos < hi):
            self._player.setPosition(lo)
        self._player.play()
        self._pos_timer.start()

    def _toggle_play(self) -> None:
        if not _HAS_MM:
            os.startfile(self._video_info.get("path", ""))
            return
        if self._player is None:
            return
        if self._player.isPlaying():
            self._player.pause()
        else:
            self._start_playback()

    def _on_space_press(self, event) -> bool:
        if event.isAutoRepeat():
            return True
        if not self._space_down:
            self._space_down = True
            self._space_boosted = False
            self._space_hold_timer.start()
        return True

    def _on_space_release(self, event) -> bool:
        if event.isAutoRepeat():
            return True
        if not self._space_down:
            return False
        self._space_hold_timer.stop()
        was_boosted = self._space_boosted
        self._space_down = False
        if was_boosted:
            self._end_space_boost(show_overlay=True)
        else:
            self._toggle_play()
        return True

    def _begin_space_boost(self) -> None:
        if not self._space_down or not self.isVisible():
            return
        if not _HAS_MM or self._player is None:
            return
        self._space_boosted = True
        self._space_saved_rate = self._playback_rate
        self._space_started_playback = False
        if not self._player.isPlaying():
            self._space_started_playback = True
            self._start_playback()
        self._player.setPlaybackRate(_SPACE_HOLD_RATE)
        self._speed_lbl.setText(f"{_SPACE_HOLD_RATE:g}×")
        self._speed_lbl.setStyleSheet(_SPEED_LBL_BOOST)
        self._show_center_overlay(f"{_SPACE_HOLD_RATE:g}×")

    def _end_space_boost(self, show_overlay: bool = False) -> None:
        if not self._space_boosted:
            return
        self._space_boosted = False
        rate = (self._space_saved_rate
                if self._space_saved_rate is not None
                else self._playback_rate)
        self._space_saved_rate = None
        started = self._space_started_playback
        self._space_started_playback = False
        self._playback_rate = rate
        if self._player is not None:
            self._player.setPlaybackRate(rate)
            if started and self._player.isPlaying():
                self._player.pause()
        self._speed_lbl.setText(f"{rate:g}×")
        self._speed_lbl.setStyleSheet(_SPEED_LBL_NORMAL)
        if show_overlay:
            self._show_center_overlay(f"{rate:g}×")

    def _cancel_space_hold(self) -> None:
        if hasattr(self, "_space_hold_timer"):
            self._space_hold_timer.stop()
        self._space_down = False
        if getattr(self, "_space_boosted", False):
            self._end_space_boost(show_overlay=False)

    def _toggle_mute(self) -> None:
        if self._audio:
            self._user_muted = not self._user_muted
            self._apply_output()
            self._vol_btn.set_kind("mute" if self._user_muted else "volume")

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
            if self._player and self._player.isPlaying():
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
        self._cancel_space_hold()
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
            "-protocol_whitelist", "file",
            "-skip_frame", "nokey", "-ss", f"{ms / 1000.0:.3f}",
            "-i", os.path.abspath(path),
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

    def _on_volume(self, _v: int) -> None:
        self._apply_output()

    def _change_playback_rate(self, direction: int) -> None:
        if self._space_boosted:
            self._space_boosted = False
            self._space_saved_rate = None
            self._space_started_playback = False
            self._speed_lbl.setStyleSheet(_SPEED_LBL_NORMAL)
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
        self._position_speed_overlay()
        self._speed_overlay.pop(text)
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
            s = max(0, ms) / 1000.0
            return f"{int(s // 60)}:{s % 60:05.2f}"
        dur = self._player.duration() if self._player else 0
        self._time_lbl.setText(
            f"{_fmt(pos_ms)}<span style='color:#7F8790'> / {_fmt(dur)}</span>")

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

        basename = os.path.splitext(os.path.basename(path))[0]
        stamp    = f"frame_{int(pos_s) // 60:02d}{int(pos_s) % 60:02d}"
        try:
            folder = _ensure_export_dir(path, "screenshots")
        except OSError as exc:
            print(f"[Player] screenshots folder unavailable: {exc}")
            self._on_frame_saved("", False)
            return
        out = _unique_export_path(folder, basename, stamp, ext=".png")

        self._file_lbl.setText("Saving frame…")

        def _work() -> None:
            ff = _find_ffmpeg()
            ok = False
            if ff:
                try:
                    r = _thumbnailer.run_tool(
                        [ff, "-protocol_whitelist", "file", "-y",
                         "-ss", f"{pos_s:.3f}", "-i", os.path.abspath(path),
                         "-frames:v", "1", "-update", "1", out],
                        timeout=60,
                    )
                    ok = r.returncode == 0 and os.path.exists(out)
                except (OSError, subprocess.SubprocessError) as exc:
                    print(f"[Player] frame export failed: {exc}")
            if not ok:
                try:
                    os.remove(out)
                except OSError:
                    pass
            self._frame_bridge.done.emit(out, ok)

        threading.Thread(target=_work, daemon=True, name="FrameExport").start()

    def _on_frame_saved(self, out_path: str, ok: bool) -> None:
        self._file_lbl.setText(
            f"Frame saved: {os.path.basename(out_path)}" if ok else "Frame export failed")
        QTimer.singleShot(3000, self._restore_file_label)
        if ok and self._frame_saved_cb:
            self._frame_saved_cb(out_path)

    def _on_poster_ready(self, path: str, image) -> None:
        # The user may have moved on to another clip while ffmpeg worked.
        if path != self._poster_path:
            return
        px = _thumbnailer.to_pixmap(image)
        if px is not None:
            self._poster.set_pixmap(px)

    def _restore_file_label(self) -> None:
        self._file_lbl.setText(getattr(self, "_meta_text", "")
                               or os.path.basename(self._video_info.get("path", "")))

    def _open_folder(self) -> None:
        path = self._video_info.get("path", "")
        if not path or not os.path.exists(path):
            return
        _fileops.show_in_folder(path)

    def _install_app_filter(self, on: bool) -> None:
        app = QApplication.instance()
        if app is None:
            return
        if on and not self._app_filter_installed:
            app.installEventFilter(self._app_filter)
            self._app_filter_installed = True
        elif not on and self._app_filter_installed:
            app.removeEventFilter(self._app_filter)
            self._app_filter_installed = False

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._install_app_filter(True)
        if self._fullscreen:
            return
        if self._base_h > 0:
            self._layout_window()

    def eventFilter(self, obj, event) -> bool:
        if obj is self._stack and event.type() in (QEvent.Type.Resize, QEvent.Type.Move):
            self._position_speed_overlay()
            if getattr(self, "_satellites_on", False):
                self._place_satellites()
        if (obj is getattr(self, "_video_widget", None)
                and event.type() == QEvent.Type.ChildAdded):
            QTimer.singleShot(0, self._track_video_mouse)
        if (event.type() == QEvent.Type.MouseMove
                and obj in (getattr(self, "_video_widget", None), self._poster)):
            self._osd_wake()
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
