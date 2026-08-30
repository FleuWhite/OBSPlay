"""
Standard drag-and-drop helper for video thumbnails.

start_video_drag() initiates a QDrag with file URLs (text/uri-list +
text/plain), so any drag-aware target — DaVinci Resolve, Premiere,
Windows Explorer, browsers — accepts the drop and treats it as a file.

The drag pixmap is a polished rounded thumbnail card with a soft drop
shadow, designed to look good on top of any background.
"""
from __future__ import annotations

import os

from PyQt6.QtCore import QMimeData, QRectF, QUrl, Qt
from PyQt6.QtGui import (
    QBrush, QColor, QDrag, QFont, QPainter, QPainterPath, QPen, QPixmap,
)
from PyQt6.QtWidgets import QApplication, QWidget


_CARD_W = 220
_CARD_H = 124
_SHADOW = 10        # px of soft drop-shadow padding around the card
_RADIUS = 8


def _make_drag_pixmap(video: dict) -> QPixmap:
    """Render the card shown under the cursor while dragging."""
    total_w = _CARD_W + _SHADOW * 2
    total_h = _CARD_H + _SHADOW * 2 + 4

    px = QPixmap(total_w, total_h)
    px.setDevicePixelRatio(1.0)
    px.fill(QColor(0, 0, 0, 0))

    p = QPainter(px)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)

    # Soft drop shadow: concentric rounded rects with falling alpha.
    p.setPen(Qt.PenStyle.NoPen)
    for i in range(_SHADOW, 0, -1):
        alpha = int(70 * (1.0 - (i - 1) / _SHADOW) ** 2)
        if alpha <= 0:
            continue
        p.setBrush(QBrush(QColor(0, 0, 0, alpha)))
        p.drawRoundedRect(
            QRectF(_SHADOW - i, _SHADOW - i + 3,
                   _CARD_W + 2 * i, _CARD_H + 2 * i),
            _RADIUS + i, _RADIUS + i,
        )

    card_rect = QRectF(_SHADOW, _SHADOW, _CARD_W, _CARD_H)

    # Base fill (visible if thumbnail is missing).
    p.setBrush(QBrush(QColor(22, 22, 22)))
    p.setPen(Qt.PenStyle.NoPen)
    p.drawRoundedRect(card_rect, _RADIUS, _RADIUS)

    # Thumbnail clipped to rounded card.
    src: QPixmap | None = video.get("pixmap")
    clip = QPainterPath()
    clip.addRoundedRect(card_rect, _RADIUS, _RADIUS)
    p.save()
    p.setClipPath(clip)
    if src and not src.isNull():
        scaled = src.scaled(
            _CARD_W, _CARD_H,
            Qt.AspectRatioMode.KeepAspectRatioByExpanding,
            Qt.TransformationMode.SmoothTransformation,
        )
        sx = (scaled.width()  - _CARD_W) // 2
        sy = (scaled.height() - _CARD_H) // 2
        p.drawPixmap(int(_SHADOW - sx), int(_SHADOW - sy), scaled)

    # Bottom gradient strip for filename legibility (still clipped).
    grad_h = 38
    grad_rect = QRectF(_SHADOW, _SHADOW + _CARD_H - grad_h,
                       _CARD_W, grad_h)
    p.fillRect(grad_rect, QColor(0, 0, 0, 0))
    p.setBrush(QBrush(QColor(0, 0, 0, 170)))
    p.drawRect(grad_rect)
    p.restore()

    # Inner highlight stroke for crisp definition.
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.setPen(QPen(QColor(255, 255, 255, 55), 1.0))
    p.drawRoundedRect(card_rect.adjusted(0.5, 0.5, -0.5, -0.5),
                      _RADIUS, _RADIUS)

    # Duration pill (top-right).
    dur = video.get("duration_str", "")
    if dur:
        font = QFont("Segoe UI", 9)
        font.setWeight(QFont.Weight.DemiBold)
        p.setFont(font)
        fm = p.fontMetrics()
        tw = fm.horizontalAdvance(dur)
        th = fm.height()
        pill = QRectF(_SHADOW + _CARD_W - tw - 22,
                      _SHADOW + 8, tw + 12, th + 2)
        p.setBrush(QBrush(QColor(0, 0, 0, 190)))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawRoundedRect(pill, 4, 4)
        p.setPen(QPen(QColor(255, 255, 255, 235)))
        p.drawText(pill, Qt.AlignmentFlag.AlignCenter, dur)

    # Filename — sits on top of the gradient strip.
    fname = video.get("filename") or os.path.basename(video.get("path", ""))
    if fname:
        font = QFont("Segoe UI", 9)
        font.setWeight(QFont.Weight.Medium)
        p.setFont(font)
        fm = p.fontMetrics()
        elided = fm.elidedText(
            fname, Qt.TextElideMode.ElideMiddle, _CARD_W - 24)
        p.setPen(QPen(QColor(255, 255, 255, 235)))
        p.drawText(
            QRectF(_SHADOW + 12, _SHADOW + _CARD_H - grad_h,
                   _CARD_W - 24, grad_h),
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
            elided,
        )

    p.end()
    return px


def drag_threshold() -> int:
    return QApplication.startDragDistance()


def start_video_drag(widget: QWidget, video: dict) -> bool:
    """Initiate a standard file drag. Returns True if drag was started.

    The MIME payload contains the video file's URL — universally accepted
    by drop targets that handle external files (NLEs, Explorer, browsers).
    """
    path = video.get("path", "")
    if not path or not os.path.exists(path):
        return False

    norm = os.path.normpath(path)
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(norm)])
    mime.setText(norm)

    drag = QDrag(widget)
    drag.setMimeData(mime)

    pix = _make_drag_pixmap(video)
    drag.setPixmap(pix)
    drag.setHotSpot(pix.rect().center())

    drag.exec(Qt.DropAction.CopyAction)
    return True
