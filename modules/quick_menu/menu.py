"""
QuickMenuWidget — NVIDIA APP-style full-height side panel.

Slides in from the right edge of the screen. Monochrome palette,
row-based layout matching NVIDIA APP's aesthetic.
"""
from __future__ import annotations

import ctypes
import os
import time

from PyQt6.QtCore import (
    Qt, QPropertyAnimation, QEasingCurve, QTimer, QPoint, QEvent, QRectF,
    pyqtSignal,
)
from PyQt6.QtGui import (
    QPainter, QColor, QBrush, QPen, QPainterPath, QFont, QPixmap,
)
from PyQt6.QtWidgets import (
    QApplication, QHBoxLayout, QLabel, QPushButton, QStackedWidget,
    QVBoxLayout, QWidget,
)

from modules.gallery import scanner as _scanner
from modules.gallery import thumbnailer as _thumbnailer
from modules.gallery.dnd import drag_threshold, start_video_drag
from modules.gallery.panel import _draw_image_glyph, show_tile_context_menu

# ---------------------------------------------------------------------------
# Palette  (NVIDIA APP — dark charcoal, no colour accents)
# ---------------------------------------------------------------------------

_C_BG    = QColor(38,  38,  38,  255)   # #262626
_C_HOVER = QColor(255, 255, 255, 14)
_C_SEP   = QColor(255, 255, 255, 20)

_F       = "font-family: 'Segoe UI', sans-serif;"
_WIDTH   = 420
_ANIM_MS = 250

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


# ---------------------------------------------------------------------------
# Backdrop
# ---------------------------------------------------------------------------

class _Backdrop(QWidget):
    """Nearly-invisible full-screen window placed behind the menu panel.

    Without WS_EX_TRANSPARENT the window intercepts WM_SETCURSOR for the
    entire screen, so Qt can show the arrow cursor everywhere while the menu
    is open — not just over the 420 px panel.  alpha=1 (1/255) is invisible
    to the eye but non-zero, which keeps hit-testing alive.
    Clicking anywhere outside the panel closes the menu.
    """

    def __init__(self, on_click) -> None:
        super().__init__(None)
        self._on_click = on_click
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setCursor(Qt.CursorShape.ArrowCursor)

    def show_on(self, geometry) -> None:
        self.setGeometry(geometry)
        self.show()
        try:
            hwnd = int(self.winId())
            u = ctypes.windll.user32
            ex = u.GetWindowLongW(hwnd, _GWL_EXSTYLE)
            # LAYERED + TOOLWINDOW + NOACTIVATE — deliberately NO WS_EX_TRANSPARENT
            ex |= _WS_EX_LAYERED | _WS_EX_TOOLWINDOW | _WS_EX_NOACTIVATE
            ex &= ~_WS_EX_TRANSPARENT
            u.SetWindowLongW(hwnd, _GWL_EXSTYLE, ex)
        except Exception:
            pass

    def set_passthrough(self, on: bool) -> None:
        """Temporarily make the backdrop click-through so it stops intercepting
        WindowFromPoint hit-tests during an external drag operation — otherwise
        every drop target shows the 'blocked' cursor because the OS sees the
        backdrop on top of them."""
        if not self.isVisible():
            return
        try:
            hwnd = int(self.winId())
            u = ctypes.windll.user32
            ex = u.GetWindowLongW(hwnd, _GWL_EXSTYLE)
            if on:
                ex |= _WS_EX_TRANSPARENT
            else:
                ex &= ~_WS_EX_TRANSPARENT
            u.SetWindowLongW(hwnd, _GWL_EXSTYLE, ex)
        except Exception:
            pass

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        # alpha=1: invisible to the eye, but non-zero keeps hit-testing alive
        p.fillRect(self.rect(), QColor(0, 0, 0, 1))
        p.end()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._on_click()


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

def _draw_compress_arc(p: "QPainter", w: int, h: int, pct: int) -> None:
    from PyQt6.QtCore import QRectF
    cx, cy, r = w // 2, h // 2, 18
    # Dark semi-transparent overlay
    p.setBrush(QBrush(QColor(0, 0, 0, 150)))
    p.setPen(Qt.PenStyle.NoPen)
    p.drawRoundedRect(QRectF(0, 0, w, h), 4, 4)
    # Track ring
    track_pen = QPen(QColor(255, 255, 255, 35), 3, Qt.PenStyle.SolidLine,
                     Qt.PenCapStyle.RoundCap)
    p.setPen(track_pen)
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.drawEllipse(cx - r, cy - r, r * 2, r * 2)
    # Progress arc
    if pct > 0:
        arc_pen = QPen(QColor(76, 175, 80, 230), 3, Qt.PenStyle.SolidLine,
                       Qt.PenCapStyle.RoundCap)
        p.setPen(arc_pen)
        span = -int(pct / 100 * 360 * 16)
        p.drawArc(cx - r, cy - r, r * 2, r * 2, 90 * 16, span)
    # Percentage text
    label = f"{pct}%" if pct >= 0 else "…"
    font = QFont("Segoe UI", 8)
    font.setWeight(QFont.Weight.Medium)
    p.setFont(font)
    p.setPen(QPen(QColor(255, 255, 255, 220)))
    p.drawText(QRectF(0, 0, w, h), Qt.AlignmentFlag.AlignCenter, label)


# ---------------------------------------------------------------------------
# Icon — minimal QPainter-drawn, 22×22
# ---------------------------------------------------------------------------

class _Icon(QWidget):
    _S = 22

    def __init__(self, kind: str) -> None:
        super().__init__()
        self.setFixedSize(self._S, self._S)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self._kind   = kind
        self._active = False

    def set_active(self, v: bool) -> None:
        if self._active != v:
            self._active = v
            self.update()

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        a   = 215 if self._active else 155
        pen = QPen(QColor(255, 255, 255, a), 1.5,
                   Qt.PenStyle.SolidLine,
                   Qt.PenCapStyle.RoundCap,
                   Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)

        if self._kind == "record":
            # Camera body (left part) + viewfinder notch (right triangle)
            p.drawRoundedRect(1, 7, 13, 9, 2, 2)       # body: (1,7)→(14,16)
            p.drawLine(14, 9,  21, 7)                   # notch top
            p.drawLine(21, 7,  21, 16)                  # notch right
            p.drawLine(21, 16, 14, 14)                  # notch bottom

        elif self._kind == "replay":
            from PyQt6.QtCore import QRectF
            # Arc: 45° → 315° (clockwise on screen), centre (11,11) r=9
            p.drawArc(QRectF(2, 2, 18, 18), 45 * 16, 270 * 16)
            # Arc END is at 315° ≈ (17, 17); clockwise direction there = upper-right
            # Barbs extend lower-left from tip so arrow points upper-right
            p.drawLine(17, 17, 13, 18)
            p.drawLine(17, 17, 15, 21)

        elif self._kind == "save":
            # Shaft runs all the way to the arrow tip so there's no gap
            p.drawLine(11, 2, 11, 16)                   # shaft to tip
            p.drawLine(6, 10, 11, 16)                   # left arm
            p.drawLine(16, 10, 11, 16)                  # right arm
            p.drawLine(3, 20, 19, 20)                   # tray

        elif self._kind == "folder":
            path = QPainterPath()
            path.moveTo(2, 10); path.lineTo(2, 7)       # tab: left side up
            path.lineTo(8, 7);  path.lineTo(11, 10)     # tab: top + diagonal
            p.drawPath(path)
            p.drawRoundedRect(2, 10, 18, 10, 2, 2)      # body (matches tab bottom)

        p.end()


# ---------------------------------------------------------------------------
# Gallery strip (horizontal thumbnail scroll embedded at top of panel)
# ---------------------------------------------------------------------------

_STRIP_THUMB_W = 106
_STRIP_THUMB_H = 60
_STRIP_GAP     = 6
_STRIP_N       = 3   # visible thumbnails


_STRIP_HOVER_MS = 400    # dwell before the preview takes over
_STRIP_SCRUB_MS = 450    # frame-to-frame step
_STRIP_SCRUB_N  = 8


def _draw_corner_text(p: QPainter, text: str, at: QRectF, left: bool) -> None:
    """Small pill of text over a thumbnail, anchored to a corner."""
    font = QFont("Segoe UI", 8)
    font.setWeight(QFont.Weight.Medium)
    p.setFont(font)
    fm = p.fontMetrics()
    tw, th = fm.horizontalAdvance(text), fm.height()
    x = at.x() if left else at.right() - (tw + 8)
    y = at.y() if left else at.y() - (th + 2)
    p.setBrush(QBrush(QColor(0, 0, 0, 160)))
    p.setPen(Qt.PenStyle.NoPen)
    p.drawRoundedRect(QRectF(x, y, tw + 8, th + 2), 3, 3)
    p.setPen(QPen(QColor(255, 255, 255, 220)))
    p.drawText(int(x + 4), int(y + th - 1), text)


def _draw_image_badge(p: QPainter, at: QRectF) -> None:
    p.setBrush(QBrush(QColor(0, 0, 0, 160)))
    p.setPen(Qt.PenStyle.NoPen)
    p.drawRoundedRect(at.adjusted(-3, -3, 3, 3), 3, 3)
    _draw_image_glyph(p, at, alpha=225, width=1.1)


class _StripThumb(QWidget):
    # ffmpeg scrub frames arrive on a worker thread — bounce them onto Qt's.
    frames_arrived = pyqtSignal(str, object)

    def __init__(self, on_play, on_changed=None) -> None:
        super().__init__()
        self.setFixedSize(_STRIP_THUMB_W, _STRIP_THUMB_H)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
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
        self.update()

    def leaveEvent(self, _) -> None:
        self._hovered = False
        self._stop_preview()
        self.update()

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
        self._hovered = False
        self.update()

    def mouseReleaseEvent(self, e) -> None:
        if e.button() != Qt.MouseButton.LeftButton:
            return
        was_click = (self._press_pos is not None) and not self._drag_started
        self._press_pos = None
        if was_click and self._video and self._on_play:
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
        rect = QRectF(0, 0, _STRIP_THUMB_W, _STRIP_THUMB_H)
        clip = QPainterPath()
        clip.addRoundedRect(rect, 4, 4)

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
                p.setBrush(QBrush(QColor(22, 22, 22)))
                p.setPen(Qt.PenStyle.NoPen)
                p.drawPath(clip)

            is_image = self._kind() == "image"
            pending  = bool(self._video.get("pending"))

            # A still has no duration to show — mark what it is instead.
            if is_image:
                _draw_image_badge(p, QRectF(4, 4, 15, 13))
            else:
                dur = self._video.get("duration_str", "")
                if dur:
                    _draw_corner_text(p, dur, QRectF(4, 4, 0, 0), left=True)

            size_b = self._video.get("size_bytes", 0)
            if size_b and not pending:
                _draw_corner_text(
                    p, _scanner.fmt_size(size_b),
                    QRectF(0, _STRIP_THUMB_H - 4, _STRIP_THUMB_W - 4, 0),
                    left=False)
        else:
            p.setBrush(QBrush(QColor(22, 22, 22)))
            p.setPen(Qt.PenStyle.NoPen)
            p.drawPath(clip)

        if self._hovered and self._video:
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(QColor(255, 255, 255, 80), 1.5))
            p.drawRoundedRect(rect.adjusted(1, 1, -1, -1), 4, 4)

        # Compress progress arc overlay
        if self._video and self._compressing:
            _draw_compress_arc(p, _STRIP_THUMB_W, _STRIP_THUMB_H, self._compress_pct)
        p.end()


class _GalleryStrip(QWidget):
    H = _STRIP_THUMB_H + 18

    def __init__(self) -> None:
        super().__init__()
        self.setFixedHeight(self.H)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self._on_open: callable = lambda: None
        self._on_play: callable = lambda v: None
        self._on_changed: callable = lambda action, v, new_path: None
        self._videos:  list[dict] = []

        lay = QHBoxLayout(self)
        lay.setContentsMargins(10, 9, 10, 9)
        lay.setSpacing(_STRIP_GAP)

        self._thumbs = [_StripThumb(self._play, self._changed)
                        for _ in range(_STRIP_N)]
        for t in self._thumbs:
            lay.addWidget(t)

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
            t.set_video(self._videos[i] if i < len(self._videos) else None)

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


class _GalleryHeader(QWidget):
    H = 44

    def __init__(self) -> None:
        super().__init__()
        self.setFixedHeight(self.H)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self._cb      = lambda: None
        self._hovered = False

        lay = QHBoxLayout(self)
        lay.setContentsMargins(18, 0, 18, 0)

        lbl = QLabel("Gallery")
        lbl.setStyleSheet(
            f"color: rgba(255,255,255,180); font-size: 12px; font-weight: 600; {_F}")
        arrow = QLabel("›")
        arrow.setStyleSheet(
            f"color: rgba(255,255,255,100); font-size: 14px; {_F}")
        lay.addWidget(lbl)
        lay.addStretch()
        lay.addWidget(arrow)

    def set_callback(self, cb) -> None:
        self._cb = cb

    def enterEvent(self, _) -> None:
        self._hovered = True
        self.update()

    def leaveEvent(self, _) -> None:
        self._hovered = False
        self.update()

    def mousePressEvent(self, e) -> None:
        if e.button() == Qt.MouseButton.LeftButton:
            self._cb()

    def paintEvent(self, _) -> None:
        if self._hovered:
            p = QPainter(self)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QBrush(_C_HOVER))
            p.drawRect(self.rect())
            p.end()


# ---------------------------------------------------------------------------
# Sub-row — indented child action with hierarchy connector
# ---------------------------------------------------------------------------

class _SubRow(QWidget):
    H = 54

    def __init__(self, kind: str, title: str, sub: str = "", on_click=None) -> None:
        super().__init__()
        self.setFixedHeight(self.H)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self._cb      = on_click
        self._hovered = False
        self._pressed = False

        lay = QHBoxLayout(self)
        lay.setContentsMargins(46, 0, 18, 0)   # indented so icon ≈ below parent text
        lay.setSpacing(0)

        self._icon = _Icon(kind)
        lay.addWidget(self._icon)
        lay.addSpacing(14)

        col = QVBoxLayout()
        col.setSpacing(2)
        col.setAlignment(Qt.AlignmentFlag.AlignVCenter)

        self._title_lbl = QLabel(title)
        self._title_lbl.setStyleSheet(
            f"color: rgba(255,255,255,175); font-size: 12px; font-weight: 500; {_F}")
        col.addWidget(self._title_lbl)

        self._sub_lbl = QLabel(sub)
        self._sub_lbl.setStyleSheet(
            f"color: rgba(255,255,255,80); font-size: 11px; {_F}")
        self._sub_lbl.setVisible(bool(sub))
        col.addWidget(self._sub_lbl)

        lay.addLayout(col, 1)

        self._right_lbl = QLabel("")
        self._right_lbl.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self._right_lbl.setStyleSheet(
            f"color: rgba(255,255,255,110); font-size: 12px; {_F}")
        lay.addWidget(self._right_lbl)

    def set_sub(self, text: str) -> None:
        self._sub_lbl.setText(text)
        self._sub_lbl.setVisible(bool(text))

    def enterEvent(self, _) -> None:
        self._hovered = True
        self.update()

    def leaveEvent(self, _) -> None:
        self._hovered = False
        self.update()

    def mousePressEvent(self, e) -> None:
        if e.button() == Qt.MouseButton.LeftButton:
            self._pressed = True

    def mouseReleaseEvent(self, e) -> None:
        # Activating on release, not on press, is what makes a misaimed click
        # recoverable: hold the button, slide off the row, let go, nothing runs.
        if e.button() != Qt.MouseButton.LeftButton:
            return
        pressed, self._pressed = self._pressed, False
        if pressed and self.rect().contains(e.position().toPoint()) and self._cb:
            self._cb()

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        if self._hovered:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QBrush(_C_HOVER))
            p.drawRect(0, 0, self.width(), self.height())
        # L-connector: vertical from parent down, then horizontal to content
        connector_x = 29          # x-centre of parent's icon (margin 18 + icon half 11)
        mid_y       = self.H // 2
        pen = QPen(QColor(255, 255, 255, 38), 1.5,
                   Qt.PenStyle.SolidLine,
                   Qt.PenCapStyle.RoundCap,
                   Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        p.drawLine(connector_x, 0,     connector_x, mid_y)  # vertical
        p.drawLine(connector_x, mid_y, 46,          mid_y)  # horizontal to icon
        p.end()


# ---------------------------------------------------------------------------
# Separator
# ---------------------------------------------------------------------------

class _Sep(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.setFixedHeight(1)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setPen(QPen(_C_SEP, 1))
        p.drawLine(0, 0, self.width(), 0)
        p.end()


# ---------------------------------------------------------------------------
# Row widget
# ---------------------------------------------------------------------------

class _Row(QWidget):
    H = 70

    # ── inline two-step confirmation (destructive rows) ──────────────────────
    CF_DEAD_MS  = 250    # clicks ignored right after arming — kills double-clicks
    CF_TTL_MS   = 4000   # silence means "no": the row reverts on its own
    _CF_BTN_W   = 96
    _CF_BTN_H   = 34
    _CF_GAP     = 8
    _CF_PAD     = 18
    _CF_ACCENT  = QColor(255, 176, 60)

    def __init__(self, kind: str, title: str, sub: str = "",
                 on_click=None) -> None:
        super().__init__()
        self.setFixedHeight(self.H)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self._cb      = on_click
        self._hovered = False
        self._pressed = False

        self._cf_on       = False
        self._cf_question = ""
        self._cf_yes      = ""
        self._cf_no       = ""
        self._cf_on_yes   = None
        self._cf_on_no    = None
        self._cf_yes_right = True    # destructive button hugs the right edge
        self._cf_armed_at = 0.0
        self._cf_press: str | None = None   # "yes" | "no" | "bg" | None
        self._cf_hot:   str | None = None
        self._cf_tick: QTimer | None = None
        self._cf_cursor = Qt.CursorShape.PointingHandCursor
        self._cf_last_x: int | None = None   # x of the click that armed us

        lay = QHBoxLayout(self)
        lay.setContentsMargins(18, 0, 18, 0)
        lay.setSpacing(0)

        self._icon = _Icon(kind)
        lay.addWidget(self._icon)
        lay.addSpacing(16)

        col = QVBoxLayout()
        col.setSpacing(3)
        col.setAlignment(Qt.AlignmentFlag.AlignVCenter)

        self._title_lbl = QLabel(title)
        self._title_lbl.setStyleSheet(
            f"color: rgba(255,255,255,215); font-size: 13px; font-weight: 500; {_F}")
        col.addWidget(self._title_lbl)

        self._sub_lbl = QLabel(sub)
        self._sub_lbl.setStyleSheet(
            f"color: rgba(255,255,255,95); font-size: 11px; {_F}")
        self._sub_lbl.setVisible(bool(sub))
        col.addWidget(self._sub_lbl)

        lay.addLayout(col, 1)
        lay.addSpacing(10)

        self._right_lbl = QLabel("")
        self._right_lbl.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self._right_lbl.setStyleSheet(
            f"color: rgba(255,255,255,110); font-size: 12px; {_F}")
        lay.addWidget(self._right_lbl)

    def set_sub(self, text: str) -> None:
        self._sub_lbl.setText(text)
        # A state push from OBS must not un-hide the labels the confirm covers
        self._sub_lbl.setVisible(bool(text) and not self._cf_on)

    def set_right(self, text: str, bright: bool = False) -> None:
        self._right_lbl.setText(text)
        alpha = 200 if bright else 110
        self._right_lbl.setStyleSheet(
            f"color: rgba(255,255,255,{alpha}); font-size: 12px; {_F}")

    def set_icon_active(self, v: bool) -> None:
        self._icon.set_active(v)

    def enterEvent(self, _) -> None:
        self._hovered = True
        self.update()

    def leaveEvent(self, _) -> None:
        self._hovered = False
        if self._cf_on:
            self._cf_hot = None
            self._cf_sync_cursor()
        self.update()

    # ── confirmation ─────────────────────────────────────────────────────────

    def arm_confirm(self, question: str, yes_text: str, no_text: str,
                    on_yes, on_no=None, away_from: int | None = None) -> None:
        """Turn the row into an inline "are you sure?" with two hit targets.

        ``away_from`` is the x of the click that armed the row; the destructive
        button is laid out in the opposite half so the pointer that just fired
        never rests on it.  Defaults to the x of the last click on this row.
        """
        ax = away_from if away_from is not None else self._cf_last_x
        self._cf_yes_right = True if ax is None else ax < self.width() / 2
        self._cf_question  = question
        self._cf_yes       = yes_text
        self._cf_no        = no_text
        self._cf_on_yes    = on_yes
        self._cf_on_no     = on_no
        self._cf_armed_at  = time.monotonic()
        self._cf_press     = None
        self._cf_hot       = None
        self._cf_on        = True

        self._set_content_visible(False)
        self.setMouseTracking(True)
        self._cf_sync_cursor()
        if self._cf_tick is None:
            self._cf_tick = QTimer(self)
            self._cf_tick.setInterval(50)
            self._cf_tick.timeout.connect(self._cf_on_tick)
        self._cf_tick.start()
        self.update()

    def is_confirming(self) -> bool:
        return self._cf_on

    def cancel_confirm(self) -> None:
        self._cf_reset(notify=True)

    def _cf_reset(self, notify: bool) -> None:
        if not self._cf_on:
            return
        self._cf_on = False
        if self._cf_tick is not None:
            self._cf_tick.stop()
        self.setMouseTracking(False)
        self._cf_cursor = Qt.CursorShape.PointingHandCursor
        self.setCursor(self._cf_cursor)
        self._set_content_visible(True)
        on_no = self._cf_on_no
        self._cf_on_yes = self._cf_on_no = None
        self._cf_press  = self._cf_hot  = None
        self.update()
        if notify and on_no:
            on_no()

    def _cf_on_tick(self) -> None:
        if not self._cf_on:
            return
        if self._cf_elapsed_ms() >= self.CF_TTL_MS:
            self.cancel_confirm()
            return
        self._cf_sync_cursor()
        self.update()

    def _cf_elapsed_ms(self) -> float:
        return (time.monotonic() - self._cf_armed_at) * 1000.0

    def _cf_live(self) -> bool:
        return self._cf_elapsed_ms() >= self.CF_DEAD_MS

    def _cf_sync_cursor(self) -> None:
        want = (Qt.CursorShape.PointingHandCursor
                if self._cf_on and self._cf_hot and self._cf_live()
                else Qt.CursorShape.ArrowCursor)
        if want != self._cf_cursor:
            self._cf_cursor = want
            self.setCursor(want)

    def _set_content_visible(self, on: bool) -> None:
        self._icon.setVisible(on)
        self._title_lbl.setVisible(on)
        self._sub_lbl.setVisible(on and bool(self._sub_lbl.text()))
        self._right_lbl.setVisible(on)

    def _cf_rects(self):
        from PyQt6.QtCore import QRect
        y = (self.H - self._CF_BTN_H) // 2
        w = self.width()
        if self._cf_yes_right:
            yes_x = w - self._CF_PAD - self._CF_BTN_W
            no_x  = yes_x - self._CF_GAP - self._CF_BTN_W
        else:
            yes_x = self._CF_PAD
            no_x  = yes_x + self._CF_BTN_W + self._CF_GAP
        return (QRect(yes_x, y, self._CF_BTN_W, self._CF_BTN_H),
                QRect(no_x,  y, self._CF_BTN_W, self._CF_BTN_H))

    def _cf_hit(self, pos) -> str | None:
        yes_r, no_r = self._cf_rects()
        if yes_r.contains(pos):
            return "yes"
        if no_r.contains(pos):
            return "no"
        return None

    def _cf_release(self, pos) -> None:
        armed, self._cf_press = self._cf_press, None
        if armed is None or not self._cf_live():
            return
        if (self._cf_hit(pos) or "bg") != armed:
            return                      # slid off the target — no decision made
        if armed == "yes":
            cb = self._cf_on_yes
            self._cf_reset(notify=False)
            if cb:
                cb()
        else:
            self.cancel_confirm()       # "no" and a miss inside the row both back out

    # ── input ────────────────────────────────────────────────────────────────

    def mousePressEvent(self, e) -> None:
        if e.button() != Qt.MouseButton.LeftButton:
            return
        if self._cf_on:
            # During the dead time the press is dropped, so the release that
            # follows finds no armed target and cannot decide anything.
            self._cf_press = ((self._cf_hit(e.position().toPoint()) or "bg")
                              if self._cf_live() else None)
            return
        self._pressed = True

    def mouseReleaseEvent(self, e) -> None:
        # Activating on release, not on press, is what makes a misaimed click
        # recoverable: hold the button, slide off the row, let go, nothing runs.
        if e.button() != Qt.MouseButton.LeftButton:
            return
        if self._cf_on:
            self._cf_release(e.position().toPoint())
            return
        pressed, self._pressed = self._pressed, False
        if not pressed:
            return
        pos = e.position().toPoint()
        if not self.rect().contains(pos):
            return
        self._cf_last_x = pos.x()
        if self._cb:
            self._cb()

    def mouseMoveEvent(self, e) -> None:
        if not self._cf_on:
            return
        hot = self._cf_hit(e.position().toPoint())
        if hot != self._cf_hot:
            self._cf_hot = hot
            self._cf_sync_cursor()
            self.update()

    # ── paint ────────────────────────────────────────────────────────────────

    def paintEvent(self, _) -> None:
        if self._cf_on:
            self._cf_paint()
            return
        if self._hovered:
            p = QPainter(self)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QBrush(_C_HOVER))
            p.drawRect(0, 0, self.width(), self.height())
            p.end()

    def _cf_paint(self) -> None:
        from PyQt6.QtCore import QRectF
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = self.width(), self.height()
        live = self._cf_live()
        a    = self._CF_ACCENT

        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(QColor(a.red(), a.green(), a.blue(), 16)))
        p.drawRect(0, 0, w, h)
        p.setBrush(QBrush(QColor(a.red(), a.green(), a.blue(), 205)))
        p.drawRect(0, 0, 3, h)

        yes_r, no_r = self._cf_rects()
        if self._cf_yes_right:
            tx0, tx1 = self._CF_PAD + 8, no_r.x() - 12
            align = Qt.AlignmentFlag.AlignLeft
        else:
            tx0, tx1 = no_r.right() + 12, w - self._CF_PAD
            align = Qt.AlignmentFlag.AlignRight

        font = QFont("Segoe UI", 10)
        font.setWeight(QFont.Weight.DemiBold)
        p.setFont(font)
        p.setPen(QPen(QColor(255, 255, 255, 235)))
        p.drawText(QRectF(tx0, 0, max(0, tx1 - tx0), h),
                   align | Qt.AlignmentFlag.AlignVCenter, self._cf_question)

        self._cf_paint_btn(p, no_r,  self._cf_no,  live, False)
        self._cf_paint_btn(p, yes_r, self._cf_yes, live, True)

        # Time left before the row gives up and reverts on its own
        left = 1.0 - self._cf_elapsed_ms() / self.CF_TTL_MS
        if left > 0:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QBrush(QColor(a.red(), a.green(), a.blue(), 90)))
            p.drawRect(QRectF(0, h - 2, w * left, 2))
        p.end()

    def _cf_paint_btn(self, p, r, text: str, live: bool, destructive: bool) -> None:
        from PyQt6.QtCore import QRectF
        hot = live and self._cf_hot == ("yes" if destructive else "no")
        # The dead time is drawn, not merely enforced: dimmed buttons say "not yet"
        k = 1.0 if live else 0.40
        if destructive:
            bg     = QColor(196,  68,  58, int((150 if hot else  96) * k))
            border = QColor(238, 118, 104, int((190 if hot else 130) * k))
            fg     = QColor(255, 228, 224, int(240 * k))
        else:
            bg     = QColor(255, 255, 255, int(( 40 if hot else  22) * k))
            border = QColor(255, 255, 255, int(( 85 if hot else  50) * k))
            fg     = QColor(255, 255, 255, int(230 * k))

        rr = QRectF(r)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(bg))
        p.drawRoundedRect(rr, 5, 5)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(border, 1))
        p.drawRoundedRect(rr.adjusted(0.5, 0.5, -0.5, -0.5), 5, 5)

        font = QFont("Segoe UI", 9)
        font.setWeight(QFont.Weight.DemiBold)
        p.setFont(font)
        p.setPen(QPen(fg))
        p.drawText(rr, Qt.AlignmentFlag.AlignCenter, text)


# ---------------------------------------------------------------------------
# QuickMenuWidget
# ---------------------------------------------------------------------------

class QuickMenuWidget(QWidget):
    """
    Full-height overlay panel anchored to the screen's right edge.
    Slides in / out with a QPropertyAnimation on pos.
    """

    def __init__(
        self,
        monitor: int = 0,
        on_toggle_recording=None,
        on_toggle_replay=None,
        on_save_replay=None,
        on_open_recordings=None,
    ) -> None:
        super().__init__(None)
        self._monitor     = monitor
        self._cb_rec      = on_toggle_recording or (lambda: None)
        self._cb_rpl      = on_toggle_replay    or (lambda: None)
        self._cb_save     = on_save_replay      or (lambda: None)
        self._cb_open_rec = on_open_recordings  or (lambda: None)

        self._rec_active = False
        self._rec_paused = False
        self._rpl_active = False
        self._rec_start: float | None = None
        self._rec_accum: float = 0.0

        self._visible_target  = False
        self._autoclose_armed = False
        self._anim: QPropertyAnimation | None = None
        self._companions: list = []         # keep menu alive when focused
        self._linked_companions: list = []  # also closed when menu closes
        self._cursor_extra: int = 0         # ShowCursor(True) calls to undo on close
        self._drag_active: bool = False     # suspends autoclose while a DnD is in flight
        self._backdrop = _Backdrop(self.hide_menu)

        self._setup_window()
        self._build_ui()

        self._tick = QTimer(self)
        self._tick.setInterval(1000)
        self._tick.timeout.connect(self._update_timer)

        self._focus_poll = QTimer(self)
        self._focus_poll.setInterval(150)
        self._focus_poll.timeout.connect(self._poll_focus)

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
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self._stack = QStackedWidget()
        self._stack.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        root.addWidget(self._stack)

        # ── Page 0: main ─────────────────────────────────────────────────
        p0 = QWidget()
        p0.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        lay0 = QVBoxLayout(p0)
        lay0.setContentsMargins(0, 0, 0, 0)
        lay0.setSpacing(0)
        self._stack.addWidget(p0)

        # Header
        hdr = QWidget()
        hdr.setFixedHeight(58)
        hdr.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        hl = QHBoxLayout(hdr)
        hl.setContentsMargins(18, 0, 12, 0)
        hl.setSpacing(0)

        brand = QLabel("OBSPlay")
        brand.setStyleSheet(
            f"color: rgba(255,255,255,220); font-size: 15px; font-weight: 600; {_F}")
        self._hotkey_hint = QLabel("")
        self._hotkey_hint.setStyleSheet(
            f"color: rgba(255,255,255,55); font-size: 11px; {_F}")

        close = QPushButton("✕")
        close.setFixedSize(32, 32)
        close.setCursor(Qt.CursorShape.PointingHandCursor)
        close.setStyleSheet(f"""
            QPushButton {{ background: transparent; color: rgba(255,255,255,100);
                           border: none; font-size: 12px; {_F} }}
            QPushButton:hover {{ color: rgba(255,255,255,220);
                                 background: rgba(255,255,255,18);
                                 border-radius: 4px; }}
        """)
        close.clicked.connect(self.hide_menu)

        hl.addWidget(brand)
        hl.addSpacing(10)
        hl.addWidget(self._hotkey_hint)
        hl.addStretch()
        hl.addWidget(close)
        lay0.addWidget(hdr)
        lay0.addWidget(_Sep())

        # Gallery section
        self._gallery_hdr   = _GalleryHeader()
        self._gallery_strip = _GalleryStrip()
        lay0.addWidget(self._gallery_hdr)
        lay0.addWidget(self._gallery_strip)
        lay0.addWidget(_Sep())

        # Record row
        self._rec_row = _Row("record", "Record", "Start recording",
                             on_click=self._elsewhere(self._cb_rec))
        lay0.addWidget(self._rec_row)
        lay0.addWidget(_Sep())

        # Instant Replay row
        self._rpl_row = _Row("replay", "Instant Replay", "Toggle replay buffer",
                             on_click=self._on_replay_clicked)
        lay0.addWidget(self._rpl_row)

        self._rpl_sep = _Sep()
        lay0.addWidget(self._rpl_sep)

        self._save_row = _SubRow("save", "Save Replay", "Save current replay",
                                 on_click=self._elsewhere(self._on_save_clicked))
        self._save_sep = _Sep()
        lay0.addWidget(self._save_row)
        lay0.addWidget(self._save_sep)
        self._save_row.setVisible(False)
        self._save_sep.setVisible(False)

        # Open Recordings Folder row
        lay0.addWidget(_Row("folder", "Open Recordings Folder",
                            on_click=self._elsewhere(self._open_recordings)))
        lay0.addStretch(1)

    # ── replay buffer: one click on, two clicks off ──────────────────────────

    def _on_replay_clicked(self) -> None:
        """Starting the buffer costs one click; stopping it asks first.

        Losing the buffer is silent and unrecoverable — the clip you meant to
        keep simply never existed — and this row sits directly above Save
        Replay, so a miss by one row turns "keep that" into "throw it away".
        Only the destructive direction is gated.
        """
        if not self._rpl_active:
            self._cb_rpl()
            return
        self._rpl_row.arm_confirm(
            question = "Stop the replay buffer?",
            yes_text = "Stop",
            no_text  = "Keep",
            on_yes   = self._cb_rpl,
        )

    def _elsewhere(self, fn):
        """Wrap a row action so acting on any other row drops a pending
        confirmation instead of leaving it armed behind the user's back."""
        def run() -> None:
            self._rpl_row.cancel_confirm()
            fn()
        return run

    def keyPressEvent(self, event) -> None:
        if (event.key() == Qt.Key.Key_Escape
                and self._rpl_row.is_confirming()):
            self._rpl_row.cancel_confirm()
            return
        super().keyPressEvent(event)

    def mousePressEvent(self, event) -> None:
        # Reaches here only for clicks on the panel's own background — the rows
        # eat their own presses — so treat it as "clicked away".
        self._rpl_row.cancel_confirm()
        super().mousePressEvent(event)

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
        self.setFixedHeight(h)
        self.move(hidden)
        if not self.isVisible():
            self.show()

        # Show backdrop first (below menu in z-order), then raise menu above it.
        # The backdrop intercepts WM_SETCURSOR for the whole screen so the
        # cursor is visible everywhere, not just over the 420 px panel.
        self._backdrop.show_on(self._get_screen().geometry())
        self._slide(hidden, shown)
        self.raise_()  # ensure menu panel is above the backdrop
        self._cursor_extra = _force_foreground(int(self.winId()))
        QTimer.singleShot(_ANIM_MS + 50, self._arm_autoclose)

    def set_on_show(self, cb) -> None:
        self._on_show_cb = cb

    def hide_menu(self, force: bool = False) -> None:
        if not self._visible_target:
            return
        self._visible_target  = False
        self._autoclose_armed = False
        # A row left armed would greet the next open with a live "Stop" button
        # under the cursor — exactly the one-click loss this guards against.
        self._rpl_row.cancel_confirm()
        self._focus_poll.stop()
        self._backdrop.hide()
        _restore_cursor(self._cursor_extra)
        self._cursor_extra = 0

        for w in self._linked_companions:
            if w is not None and w.isVisible():
                closer = getattr(w, "close_player", None)
                if callable(closer):
                    closer(force=force)
                else:
                    w.hide()

        shown, hidden, _ = self._positions()
        self._slide(shown, hidden, on_done=self.hide)

    def _slide(self, start: QPoint, end: QPoint, on_done=None) -> None:
        if self._anim is not None:
            self._anim.stop()
            self._anim = None
        a = QPropertyAnimation(self, b"pos")
        a.setDuration(_ANIM_MS)
        a.setStartValue(start)
        a.setEndValue(end)
        slide_in = end.x() < start.x()
        a.setEasingCurve(
            QEasingCurve.Type.OutCubic if slide_in else QEasingCurve.Type.InCubic)
        if on_done:
            QTimer.singleShot(_ANIM_MS + 20, on_done)
        a.start()
        self._anim = a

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

    def _on_save_clicked(self) -> None:
        self._cb_save()
        self._save_row.set_sub("Saving.")
        self._save_dot_n = 0
        if not hasattr(self, "_save_spin"):
            self._save_spin = QTimer(self)
            self._save_spin.setInterval(350)
            self._save_spin.timeout.connect(self._tick_save_spin)
        self._save_spin.start()

    def _tick_save_spin(self) -> None:
        self._save_dot_n = (self._save_dot_n + 1) % 3
        self._save_row.set_sub("Saving" + "." * (self._save_dot_n + 1))

    def notify_replay_saved(self) -> None:
        if hasattr(self, "_save_spin"):
            self._save_spin.stop()
        self._save_row.set_sub("Saved!")
        QTimer.singleShot(2500, lambda: self._save_row.set_sub("Save current replay"))

    def _open_recordings(self) -> None:
        # Menu currently has foreground (user just clicked).  Grant ASFW_ANY so
        # the explorer.exe that OBS spawns via UDP can take foreground itself —
        # otherwise it opens behind whatever was visible before the menu.
        try:
            ctypes.windll.user32.AllowSetForegroundWindow(0xFFFFFFFF)
        except Exception:
            pass
        self._cb_open_rec()
        self.hide_menu()

    def update_monitor(self, monitor: int) -> None:
        self._monitor = monitor

    def set_gallery_handlers(self, on_open, on_play, on_changed=None) -> None:
        self._gallery_hdr.set_callback(on_open)
        self._gallery_strip.set_callbacks(on_open, on_play, on_changed)

    def update_gallery_videos(self, videos: list) -> None:
        self._gallery_strip.set_videos(videos)

    def add_companion(self, win) -> None:
        """Windows that should keep the quick menu alive when focused."""
        self._companions.append(win)

    def add_linked_companion(self, win) -> None:
        """Like add_companion, but also gets hidden when the menu closes."""
        self._companions.append(win)
        self._linked_companions.append(win)

    def update_hotkey_hint(self, s: str) -> None:
        self._hotkey_hint.setText(s)

    # ── state ────────────────────────────────────────────────────────────────

    def set_state(
        self,
        rec_active: bool, rec_paused: bool, rpl_active: bool,
        rec_start: float | None, rec_accum: float,
    ) -> None:
        self._rec_active = rec_active
        self._rec_paused = rec_paused
        self._rpl_active = rpl_active
        self._rec_start  = rec_start
        self._rec_accum  = rec_accum
        self._refresh()

    def _refresh(self) -> None:
        # Recording row
        self._rec_row.set_icon_active(self._rec_active)
        if self._rec_active:
            self._rec_row.set_sub(
                "Recording paused" if self._rec_paused else "Click to stop")
        else:
            self._rec_row.set_sub("Start recording")

        self._update_timer()

        if self._rec_active and not self._rec_paused and self._rec_start:
            if not self._tick.isActive():
                self._tick.start()
        else:
            self._tick.stop()

        # Replay row
        self._rpl_row.set_icon_active(self._rpl_active)
        if self._rpl_active:
            self._rpl_row.set_sub("Click to stop replay buffer")
            self._rpl_row.set_right("Active", bright=True)
        else:
            # The buffer stopped some other way (hotkey, OBS itself) — the
            # question on screen is now about something that already happened.
            self._rpl_row.cancel_confirm()
            self._rpl_row.set_sub("Toggle replay buffer")
            self._rpl_row.set_right("Inactive")

        show_save = self._rpl_active
        self._save_row.setVisible(show_save)
        self._save_sep.setVisible(show_save)
        self._rpl_sep.setVisible(not show_save)

    def _update_timer(self) -> None:
        if not self._rec_active:
            self._rec_row.set_right("")
            return
        if self._rec_paused:
            total = int(self._rec_accum)
        else:
            run   = (time.time() - self._rec_start) if self._rec_start else 0.0
            total = int(self._rec_accum + run)
        h, m, s = total // 3600, (total % 3600) // 60, total % 60
        self._rec_row.set_right(f"{h:02d}:{m:02d}:{s:02d}",
                                bright=not self._rec_paused)

    # ── paint ────────────────────────────────────────────────────────────────

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(_C_BG))
        p.drawRect(0, 0, self.width(), self.height())
        p.end()
