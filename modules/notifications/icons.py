"""
SVG-style icons drawn via QPainter. No external image files.
All icons are 20x20 px, drawn on transparent backgrounds.
"""
import math
from PyQt6.QtGui import QPainter, QColor, QPen, QBrush, QPainterPath
from PyQt6.QtCore import Qt, QRectF, QPointF
from PyQt6.QtWidgets import QWidget


# Colour constants
_GREEN = QColor("#76B900")
_GRAY = QColor("#808080")
_RED = QColor("#E53935")
_YELLOW = QColor("#FFC107")
_WHITE = QColor("#FFFFFF")

ICON_SIZE = 20


def draw_replay_on(painter: QPainter, x: float, y: float) -> None:
    """Circular arrow (↻) in NVIDIA green."""
    _draw_circular_arrow(painter, x, y, _GREEN)


def draw_replay_off(painter: QPainter, x: float, y: float) -> None:
    """Circular arrow (↻) in grey."""
    _draw_circular_arrow(painter, x, y, _GRAY)


def draw_checkmark(painter: QPainter, x: float, y: float) -> None:
    """Checkmark inside circle in NVIDIA green."""
    _draw_circle_outline(painter, x, y, _GREEN)
    _draw_checkmark_inner(painter, x, y, _GREEN)


def draw_record_on(painter: QPainter, x: float, y: float) -> None:
    """Filled circle (●) in red."""
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setBrush(QBrush(_RED))
    painter.setPen(Qt.PenStyle.NoPen)
    r = ICON_SIZE / 2
    painter.drawEllipse(QRectF(x + 1, y + 1, ICON_SIZE - 2, ICON_SIZE - 2))


def draw_record_paused(painter: QPainter, x: float, y: float) -> None:
    """Two vertical bars (❚❚) in yellow."""
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setBrush(QBrush(_YELLOW))
    painter.setPen(Qt.PenStyle.NoPen)
    bar_w = 4.0
    bar_h = 14.0
    top = y + (ICON_SIZE - bar_h) / 2
    painter.drawRoundedRect(QRectF(x + 3, top, bar_w, bar_h), 1.5, 1.5)
    painter.drawRoundedRect(QRectF(x + 3 + bar_w + 3, top, bar_w, bar_h), 1.5, 1.5)


def draw_connected(painter: QPainter, x: float, y: float) -> None:
    """Simple chain-link in white to indicate OBS connected."""
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    pen = QPen(_WHITE, 2.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    # Two interlocking oval links
    cx, cy = x + ICON_SIZE / 2, y + ICON_SIZE / 2
    painter.drawEllipse(QRectF(x + 2, cy - 5, 8, 8))
    painter.drawEllipse(QRectF(x + ICON_SIZE - 10, cy - 3, 8, 8))


def draw_audio(painter: QPainter, x: float, y: float) -> None:
    """Equalizer bars in green — used for App Audio Capture notifications."""
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setBrush(QBrush(_GREEN))
    painter.setPen(Qt.PenStyle.NoPen)
    cx = x + ICON_SIZE / 2
    cy = y + ICON_SIZE / 2
    # Four bars with heights: 7, 14, 11, 5  — equalizer silhouette
    heights = [7.0, 14.0, 11.0, 5.0]
    bar_w = 2.5
    gap = 2.0
    total_w = len(heights) * bar_w + (len(heights) - 1) * gap
    bx = cx - total_w / 2
    for bh in heights:
        painter.drawRoundedRect(QRectF(bx, cy - bh / 2, bar_w, bh), 1.2, 1.2)
        bx += bar_w + gap


def draw_disconnected(painter: QPainter, x: float, y: float) -> None:
    """Broken chain icon in gray."""
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    pen = QPen(_GRAY, 2.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    cx = x + ICON_SIZE / 2
    cy = y + ICON_SIZE / 2
    # diagonal slash indicating break
    painter.drawLine(QPointF(x + 4, y + 4), QPointF(x + 16, y + 16))
    painter.drawEllipse(QRectF(x + 2, y + 2, 8, 8))
    painter.drawEllipse(QRectF(x + 10, y + 10, 8, 8))


def draw_folder(painter: QPainter, x: float, y: float) -> None:
    """Folder icon in white — used for Smart Folders notifications."""
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    pen = QPen(_WHITE, 1.8, Qt.PenStyle.SolidLine,
               Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    s = float(ICON_SIZE)
    # Main body
    painter.drawRoundedRect(QRectF(x + 1, y + s * 0.38, s - 2, s * 0.56), 2, 2)
    # Tab on top-left
    path = QPainterPath()
    path.moveTo(x + 1,         y + s * 0.38)
    path.lineTo(x + 1,         y + s * 0.18)
    path.lineTo(x + s * 0.42,  y + s * 0.18)
    path.lineTo(x + s * 0.52,  y + s * 0.38)
    painter.drawPath(path)


# ------------------------------------------------------------------
# Internal helpers
# ------------------------------------------------------------------

def _draw_circular_arrow(painter: QPainter, x: float, y: float, color: QColor) -> None:
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    pen = QPen(color, 2.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)

    # Arc: ~300 degrees (from ~-30° to ~270°, clockwise in Qt coords)
    rect = QRectF(x + 2, y + 2, ICON_SIZE - 4, ICON_SIZE - 4)
    # Qt drawArc: angles in 1/16 degree, counter-clockwise
    # We want a 300-degree arc starting from top-right (~60°)
    start_angle = 60 * 16   # 60°
    span_angle = 300 * 16   # 300° span
    painter.drawArc(rect, start_angle, span_angle)

    # Arrowhead at the end of the arc (at ~60° + 300° = 360° ≡ 0°... actually at start)
    # The arc goes from 60° counterclockwise 300° → ends at 60° - 300° = -240° ≡ 120°
    # Let's compute the tip position (end of arc in Qt coords = 120° from right = 150° standard)
    # Actually simpler: draw a small arrowhead near the start point at 60°
    r = (ICON_SIZE - 4) / 2
    cx_c = x + ICON_SIZE / 2
    cy_c = y + ICON_SIZE / 2

    # Tip at 60° (Qt: y-axis inverted)
    tip_rad = math.radians(60)
    tx = cx_c + r * math.cos(tip_rad)
    ty = cy_c - r * math.sin(tip_rad)

    # Arrow head: two short lines
    head_len = 4.0
    painter.setBrush(QBrush(color))
    painter.setPen(Qt.PenStyle.NoPen)
    path = QPainterPath()
    path.moveTo(tx, ty)
    # Arrow pointing roughly "into" the arc direction
    angle1 = math.radians(60 + 90 + 25)
    angle2 = math.radians(60 + 90 - 25)
    path.lineTo(tx + head_len * math.cos(angle1), ty - head_len * math.sin(angle1))
    path.lineTo(tx + head_len * math.cos(angle2), ty - head_len * math.sin(angle2))
    path.closeSubpath()
    painter.drawPath(path)


def _draw_circle_outline(painter: QPainter, x: float, y: float, color: QColor) -> None:
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    pen = QPen(color, 2.0)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.drawEllipse(QRectF(x + 1.5, y + 1.5, ICON_SIZE - 3, ICON_SIZE - 3))


def _draw_checkmark_inner(painter: QPainter, x: float, y: float, color: QColor) -> None:
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    pen = QPen(color, 2.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    cx = x + ICON_SIZE / 2
    cy = y + ICON_SIZE / 2
    # Checkmark: left-bottom leg and right-up leg
    path = QPainterPath()
    path.moveTo(cx - 5, cy)
    path.lineTo(cx - 1.5, cy + 4)
    path.lineTo(cx + 5.5, cy - 5)
    painter.drawPath(path)
