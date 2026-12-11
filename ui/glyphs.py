"""Stroke icons on a 24-unit grid, painted with QPainter.

Every glyph is described in the same 24×24 space the mockups use, then scaled
into whatever rect the caller passes — so one set of shapes serves the 16 px
toolbar buttons and the 40 px notification wells alike.
"""
from __future__ import annotations

from PyQt6.QtCore import QPointF, QRectF, Qt
from PyQt6.QtGui import QColor, QIcon, QPainter, QPainterPath, QPen, QPixmap


def glyph_icon(name: str, color: str | QColor, px: int = 16, width: float = 2.0) -> QIcon:
    """Render a vector glyph into a crisp 2x DPR ``QIcon``."""
    pm = QPixmap(px * 2, px * 2)
    pm.setDevicePixelRatio(2.0)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    draw(p, name, QRectF(0, 0, px, px), QColor(color) if isinstance(color, str) else color, width)
    p.end()
    return QIcon(pm)


def _path(*segments) -> QPainterPath:
    """segments: ("M", x, y) / ("L", x, y) / ("Z",) — just enough SVG."""
    p = QPainterPath()
    for seg in segments:
        op = seg[0]
        if op == "M":
            p.moveTo(seg[1], seg[2])
        elif op == "L":
            p.lineTo(seg[1], seg[2])
        elif op == "Z":
            p.closeSubpath()
    return p


def _lines(*pts) -> QPainterPath:
    p = QPainterPath()
    p.moveTo(*pts[0])
    for pt in pts[1:]:
        p.lineTo(*pt)
    return p


def draw(p: QPainter, name: str, rect: QRectF, color: QColor,
         width: float = 2.0) -> None:
    """Paint glyph ``name`` scaled into ``rect``.  ``width`` is in 24-unit
    space, so it scales with the icon like an SVG stroke would."""
    p.save()
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.translate(rect.x(), rect.y())
    k = min(rect.width(), rect.height()) / 24.0
    p.scale(k, k)
    pen = QPen(color, width, Qt.PenStyle.SolidLine,
               Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)
    fn = _GLYPHS.get(name)
    if fn is not None:
        fn(p, color)
    p.restore()


def _close(p, _c):
    p.drawLine(QPointF(6, 6), QPointF(18, 18))
    p.drawLine(QPointF(18, 6), QPointF(6, 18))


def _back(p, _c):
    p.drawPath(_lines((15, 5), (8, 12), (15, 19)))


def _check(p, _c):
    p.drawPath(_lines((5, 12.5), (9.5, 17), (19, 7.5)))


def _camera(p, _c):
    p.drawPath(_path(("M", 4, 8), ("L", 7, 8), ("L", 9, 5), ("L", 15, 5),
                     ("L", 17, 8), ("L", 20, 8), ("L", 20, 19), ("L", 4, 19), ("Z",)))
    p.drawEllipse(QPointF(12, 13), 3.5, 3.5)


def _grid(p, _c):
    for x, y in ((4, 4), (13, 4), (4, 13), (13, 13)):
        p.drawRoundedRect(QRectF(x, y, 7, 7), 1.5, 1.5)


def _folder(p, _c):
    path = QPainterPath()
    path.moveTo(3.5, 7.5)
    path.quadTo(3.5, 5.5, 5.5, 5.5)
    path.lineTo(9.5, 5.5)
    path.lineTo(11.5, 8)
    path.lineTo(18.5, 8)
    path.quadTo(20.5, 8, 20.5, 10)
    path.lineTo(20.5, 17.5)
    path.quadTo(20.5, 19.5, 18.5, 19.5)
    path.lineTo(5.5, 19.5)
    path.quadTo(3.5, 19.5, 3.5, 17.5)
    path.closeSubpath()
    p.drawPath(path)


def _sliders(p, _c):
    p.drawLine(QPointF(4, 7), QPointF(14, 7))
    p.drawLine(QPointF(18, 7), QPointF(20, 7))
    p.drawLine(QPointF(4, 17), QPointF(6, 17))
    p.drawLine(QPointF(10, 17), QPointF(20, 17))
    p.drawEllipse(QPointF(16, 7), 2, 2)
    p.drawEllipse(QPointF(8, 17), 2, 2)


def _download(p, _c):
    p.drawLine(QPointF(12, 4), QPointF(12, 15))
    p.drawPath(_lines((7, 10), (12, 15), (17, 10)))
    p.drawLine(QPointF(5, 20), QPointF(19, 20))


def _scissors(p, _c):
    p.drawEllipse(QPointF(6, 6), 2.5, 2.5)
    p.drawEllipse(QPointF(6, 18), 2.5, 2.5)
    p.drawLine(QPointF(8, 7.5), QPointF(20, 18))
    p.drawLine(QPointF(8, 16.5), QPointF(20, 6))


def _music(p, _c):
    p.drawPath(_lines((9, 18), (9, 6), (19, 4), (19, 16)))
    p.drawEllipse(QPointF(6.5, 18), 2.5, 2.5)
    p.drawEllipse(QPointF(16.5, 16), 2.5, 2.5)


def _search(p, _c):
    p.drawEllipse(QPointF(11, 11), 6.5, 6.5)
    p.drawLine(QPointF(16, 16), QPointF(20, 20))


def _expand(p, _c):
    p.drawPath(_lines((4, 9), (4, 4), (9, 4)))
    p.drawPath(_lines((20, 9), (20, 4), (15, 4)))
    p.drawPath(_lines((4, 15), (4, 20), (9, 20)))
    p.drawPath(_lines((20, 15), (20, 20), (15, 20)))


def _restart(p, _c):
    p.drawArc(QRectF(4, 4, 16, 16), 30 * 16, 300 * 16)
    p.drawPath(_lines((20, 4), (20, 8.5), (15.5, 8.5)))


def _play(p, c):
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(c)
    p.drawPath(_path(("M", 7, 5), ("L", 19, 12), ("L", 7, 19), ("Z",)))


def _pause(p, c):
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(c)
    p.drawRoundedRect(QRectF(6, 5, 4, 14), 1, 1)
    p.drawRoundedRect(QRectF(14, 5, 4, 14), 1, 1)


def _volume(p, c):
    p.drawPath(_path(("M", 4, 9.5), ("L", 8, 9.5), ("L", 13, 5), ("L", 13, 19),
                     ("L", 8, 14.5), ("L", 4, 14.5), ("Z",)))
    p.drawArc(QRectF(11, 8, 8, 8), -60 * 16, 120 * 16)


def _volume_off(p, _c):
    p.drawPath(_path(("M", 4, 9.5), ("L", 8, 9.5), ("L", 13, 5), ("L", 13, 19),
                     ("L", 8, 14.5), ("L", 4, 14.5), ("Z",)))
    p.drawLine(QPointF(16.5, 9.5), QPointF(21, 14.5))
    p.drawLine(QPointF(21, 9.5), QPointF(16.5, 14.5))


def _mic(p, _c):
    p.drawRoundedRect(QRectF(9, 3.5, 6, 10.5), 3, 3)
    p.drawArc(QRectF(6, 7.5, 12, 10), 180 * 16, 180 * 16)
    p.drawLine(QPointF(12, 17.5), QPointF(12, 20.5))
    p.drawLine(QPointF(9, 20.5), QPointF(15, 20.5))


def _mic_off(p, c):
    _mic(p, c)
    p.drawLine(QPointF(4.5, 4.5), QPointF(19.5, 19.5))


def _pin(p, _c):
    p.drawPath(_path(("M", 9, 4), ("L", 15, 4), ("L", 14, 10), ("L", 17.5, 13.5),
                     ("L", 6.5, 13.5), ("L", 10, 10), ("Z",)))
    p.drawLine(QPointF(12, 13.5), QPointF(12, 20.5))


def _lock(p, _c):
    p.drawRoundedRect(QRectF(5.5, 11, 13, 9.5), 2.5, 2.5)
    p.drawArc(QRectF(8, 4.5, 8, 10), 0, 180 * 16)
    p.drawLine(QPointF(8, 9.5), QPointF(8, 11))
    p.drawLine(QPointF(16, 9.5), QPointF(16, 11))


def _unlock(p, _c):
    p.drawRoundedRect(QRectF(5.5, 11, 13, 9.5), 2.5, 2.5)
    p.drawArc(QRectF(8, 4.5, 8, 10), 20 * 16, 160 * 16)
    p.drawLine(QPointF(8, 9.5), QPointF(8, 11))


def _chevron_down(p, _c):
    p.drawPath(_lines((6.5, 9.5), (12, 15), (17.5, 9.5)))


def _star(p, c):
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(c)
    p.drawPath(_path(("M", 12, 3.5), ("L", 14.6, 8.9), ("L", 20.5, 9.7),
                     ("L", 16.2, 13.8), ("L", 17.2, 19.6), ("L", 12, 16.9),
                     ("L", 6.8, 19.6), ("L", 7.8, 13.8), ("L", 3.5, 9.7),
                     ("L", 9.4, 8.9), ("Z",)))


def _logo(p, c):
    # Replay mark: three-quarter loop with an arrow and a play triangle inside
    p.drawArc(QRectF(4, 4, 16, 16), 135 * 16, -315 * 16)
    p.drawPath(_lines((4, 4), (4, 8), (8, 8)))
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(c)
    p.drawPath(_path(("M", 10, 9), ("L", 15, 12), ("L", 10, 15), ("Z",)))


def _film(p, _c):
    p.drawRoundedRect(QRectF(3.5, 5, 17, 14), 2, 2)
    p.drawLine(QPointF(3.5, 9), QPointF(20.5, 9))
    p.drawLine(QPointF(3.5, 15), QPointF(20.5, 15))
    for x in (8, 12, 16):
        p.drawLine(QPointF(x, 5), QPointF(x, 9))
        p.drawLine(QPointF(x, 15), QPointF(x, 19))


def _image(p, _c):
    p.drawRoundedRect(QRectF(4, 5, 16, 14), 2, 2)
    p.drawPath(_lines((4, 16), (9, 11), (13, 15), (16, 12), (20, 16)))
    p.drawEllipse(QPointF(15.5, 9), 1.3, 1.3)


_GLYPHS = {
    "close": _close, "back": _back, "check": _check, "camera": _camera,
    "grid": _grid, "folder": _folder, "sliders": _sliders,
    "download": _download, "scissors": _scissors, "music": _music,
    "search": _search, "expand": _expand, "restart": _restart,
    "play": _play, "pause": _pause, "volume": _volume, "volume_off": _volume_off,
    "mic": _mic, "mic_off": _mic_off, "pin": _pin, "lock": _lock, "unlock": _unlock,
    "chevron_down": _chevron_down,
    "star": _star, "logo": _logo, "film": _film, "image": _image,
}
