"""Shared-element zoom between a thumbnail and the player window.

Clicking a tile records where it is (``remember_origin``).  When the player
opens it asks for that origin and runs a ghost — a frameless window painting
the clip's thumbnail — from the tile's rect up to the video area; the real
player fades in underneath as the ghost lands.  Closing runs the same ghost
back down into the tile, if that tile is still on screen.

The ghost is its own top-level window rather than an animation of the player
itself: resizing a QVideoWidget every frame stutters, a pixmap does not.
"""
from __future__ import annotations

import os
import time
import weakref

from PyQt6 import sip
from PyQt6.QtCore import (
    QEasingCurve, QPoint, QRect, QRectF, Qt, QTimer,
)
from PyQt6.QtGui import QColor, QPainter, QPainterPath, QPixmap
from PyQt6.QtWidgets import QWidget

from ui import anim, tokens as T

OPEN_MS = 340
CLOSE_MS = 280
_ORIGIN_TTL = 2.0       # an origin older than this belongs to some other click

_origin: dict = {"path": "", "widget": None, "rect_fn": None, "at": 0.0}


def _norm(path: str) -> str:
    return os.path.normcase(os.path.normpath(path or ""))


def remember_origin(widget: QWidget, path: str, rect_fn=None) -> None:
    """Called by a tile right before it asks the player to open ``path``.
    ``rect_fn(widget) -> QRect`` (global) narrows the rect to the thumbnail
    part of the tile; by default the whole widget is used."""
    _origin.update(
        path=_norm(path),
        widget=weakref.ref(widget) if widget is not None else None,
        rect_fn=rect_fn,
        at=time.monotonic(),
    )


def origin_rect(path: str, fresh_only: bool = True) -> QRect | None:
    """Global rect of the tile ``path`` was opened from, if it is still alive
    and visible.  ``fresh_only`` restricts it to a click that just happened."""
    if _norm(path) != _origin["path"]:
        return None
    if fresh_only and time.monotonic() - _origin["at"] > _ORIGIN_TTL:
        return None
    ref = _origin["widget"]
    w = ref() if ref is not None else None
    if w is None or sip.isdeleted(w):
        _origin["widget"] = None
        return None
    if not w.isVisible():
        return None
    fn = _origin["rect_fn"]
    if fn is not None:
        return fn(w)
    return QRect(w.mapToGlobal(QPoint(0, 0)), w.size())


def _fit_rect(img_w: float, img_h: float, box: QRectF, cover: bool) -> QRectF:
    """Where an img_w×img_h picture lands in ``box``: filling it (cover, as a
    tile shows it) or whole with bars (contain, as the player shows it)."""
    if img_w <= 0 or img_h <= 0 or box.width() <= 0 or box.height() <= 0:
        return QRectF(box)
    k = (max if cover else min)(box.width() / img_w, box.height() / img_h)
    w, h = img_w * k, img_h * k
    return QRectF(box.center().x() - w / 2, box.center().y() - h / 2, w, h)


class _Ghost(QWidget):
    """Stand-in that morphs between a tile and the player window.

    It paints the window's dark body, the black video area inside it
    (``inner``, global coords) and the clip's frame in that area — cropped to
    fill at the tile end (``fit`` 0) and letterboxed like the player's poster
    at the window end (``fit`` 1) — so both ends match pixel for pixel what
    is really on screen there.
    """

    def __init__(self, pixmap: QPixmap | None, on_press=None) -> None:
        super().__init__(None)
        # The ghost must never become the active window: the gallery overlay
        # closes when focus leaves it, and the player closes with it.  A plain
        # Tool window gets activated by a click (WA_TransparentForMouseEvents
        # only filters Qt's dispatch, Windows still hit-tests the window).
        # Without a press handler the ghost is fully click-through; with one
        # it takes clicks but never activation.
        flags = (Qt.WindowType.FramelessWindowHint
                 | Qt.WindowType.WindowStaysOnTopHint
                 | Qt.WindowType.Tool
                 | Qt.WindowType.WindowDoesNotAcceptFocus)
        if on_press is None:
            flags |= Qt.WindowType.WindowTransparentForInput
            self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setWindowFlags(flags)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self._on_press = on_press
        self._px = pixmap if pixmap is not None and not pixmap.isNull() else None
        self._radius = 12.0
        self._alpha = 1.0
        self._inner = QRect()          # video area, global
        self._fit = 0.0
        self._chrome: QPixmap | None = None   # snapshot of the real window
        self._chrome_a = 0.0

    def mousePressEvent(self, e) -> None:
        if self._on_press is not None and e.button() == Qt.MouseButton.LeftButton:
            self._on_press()
        e.accept()

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        p.setOpacity(self._alpha)
        r = QRectF(self.rect())
        clip = QPainterPath()
        clip.addRoundedRect(r, self._radius, self._radius)
        p.setClipPath(clip)
        p.fillRect(r, QColor(T.WINDOW))
        if self._chrome is not None and self._chrome_a > 0.001:
            # The real window's header, transport and timeline, scaled to the
            # ghost: they surface during the flight instead of popping in.
            p.save()
            p.setOpacity(self._alpha * self._chrome_a)
            p.drawPixmap(r, self._chrome, QRectF(self._chrome.rect()))
            p.restore()
        inner = QRectF(self._inner.translated(-self.x(), -self.y())) if not self._inner.isNull() else r
        p.fillRect(inner, QColor(0, 0, 0))
        if self._px is not None:
            iw, ih = self._px.width(), self._px.height()
            cover = _fit_rect(iw, ih, inner, True)
            contain = _fit_rect(iw, ih, inner, False)
            t = self._fit
            dest = QRectF(cover.x() + (contain.x() - cover.x()) * t,
                          cover.y() + (contain.y() - cover.y()) * t,
                          cover.width() + (contain.width() - cover.width()) * t,
                          cover.height() + (contain.height() - cover.height()) * t)
            p.setClipRect(inner, Qt.ClipOperation.IntersectClip)
            p.drawPixmap(dest, self._px, QRectF(self._px.rect()))
        p.end()


_live: list = []        # keep ghosts and their animations alive


def run(pixmap: QPixmap | None, start: QRect, end: QRect, ms: int,
        radius_from: float, radius_to: float, fade_out: bool = False,
        on_land=None, inner_from: QRect | None = None, inner_to: QRect | None = None,
        fit_from: float = 0.0, fit_to: float = 0.0, linger_ms: int = 0,
        chrome: QPixmap | None = None, chrome_in: bool = True,
        on_press=None) -> None:
    """Fly a ghost from ``start`` to ``end`` (global rects).

    ``inner_from`` / ``inner_to`` are where the picture sits (default: the
    whole ghost); ``fit_*`` blend cover (0) → contain (1).  ``linger_ms``
    keeps the ghost for a short cross-fade after landing, so the real window
    underneath takes over without a hard cut.  ``chrome`` is a snapshot of
    the window: it fades in over the second half of an opening flight
    (``chrome_in``) or out over the first half of a closing one.

    ``on_press`` makes the ghost clickable (it still never takes focus): a
    click during the flight is held and delivered right after ``on_land``,
    a click while it lingers is delivered at once.  Without it the ghost is
    click-through.
    """
    landed = [False]
    pressed = [False]

    def press() -> None:
        if landed[0]:
            on_press()
        else:
            pressed[0] = True

    g = _Ghost(pixmap, press if on_press is not None else None)
    in_a = QRect(inner_from) if inner_from is not None else QRect(start)
    in_b = QRect(inner_to) if inner_to is not None else QRect(end)
    g.setGeometry(start)
    g._inner = in_a
    g._fit = fit_from
    g._radius = radius_from
    g._chrome = chrome if chrome is not None and not chrome.isNull() else None
    g._chrome_a = 0.0 if chrome_in else 1.0
    g.show()
    g.raise_()

    def step(t: float) -> None:
        if sip.isdeleted(g):
            return
        g.setGeometry(anim.lerp_rect(start, end, t))
        g._inner = anim.lerp_rect(in_a, in_b, t)
        g._fit = fit_from + (fit_to - fit_from) * t
        g._radius = radius_from + (radius_to - radius_from) * t
        if g._chrome is not None:
            g._chrome_a = (max(0.0, (t - 0.45) / 0.55) if chrome_in
                           else max(0.0, 1.0 - t / 0.45))
        if fade_out:
            g._alpha = 1.0 if t < 0.7 else max(0.0, 1.0 - (t - 0.7) / 0.3)
        g.update()

    entry = [g, None]

    def _fade_step(p: float) -> None:
        if not sip.isdeleted(g):
            g._alpha = 1.0 - p
            g.update()

    def land() -> None:
        if not sip.isdeleted(g):
            g.raise_()                 # stay above the window it hands over to
        try:
            if on_land:
                on_land()
            landed[0] = True
            if pressed[0] and on_press is not None:
                on_press()
        except Exception as exc:
            print(f"[Zoom] on_land callback failed: {exc}")
        finally:
            if linger_ms > 0 and not sip.isdeleted(g):
                entry[1] = anim.tween(
                    linger_ms, _fade_step, QEasingCurve.Type.OutCubic, finish,
                )
            else:
                QTimer.singleShot(0, finish)

    def finish() -> None:
        if entry in _live:
            _live.remove(entry)
        if entry[1] is not None:
            entry[1].stop()
        if not sip.isdeleted(g):
            g.hide()
            g.deleteLater()

    _live.append(entry)
    # Stepped by the display-rate clock (ui/anim.py), lands exactly at ms.
    entry[1] = anim.tween(ms, step, QEasingCurve.Type.OutQuart if not fade_out
                          else QEasingCurve.Type.InOutCubic, land)
