"""
GalleryPanel — full-height side panel.
Videos grouped by month when sorted by date, flat list for every other sort.
Search, folder filter chips, and segmented sort control. Grid wraps automatically.
"""
from __future__ import annotations

import ctypes
import html
import math
import os
import threading
import time
from typing import Callable

from PyQt6.QtCore import (
    Qt, QEvent, QObject, QPoint, QEasingCurve, QTimer, QRectF,
    QRect, QSize, pyqtSignal,
)
from PyQt6 import sip
from PyQt6.QtGui import (
    QFontMetrics,
    QPainter, QColor, QBrush, QPen, QPainterPath, QPixmap,
    QFont, QPalette, QRegion,
)
from PyQt6.QtWidgets import (
    QSizePolicy,
    QApplication, QFileDialog, QGraphicsEffect, QGraphicsOpacityEffect,
    QGridLayout, QHBoxLayout, QLabel, QLineEdit, QMenu, QPushButton, QScrollArea,
    QVBoxLayout, QWidget,
)

from core import fileops
from modules.gallery import scanner as _scanner
from modules.gallery import stars as _stars
from modules.gallery import thumbnailer as _thumbnailer
from modules.gallery.dnd import drag_threshold, start_video_drag
from ui import anim, glyphs, tokens as T, zoom
from ui.backdrop import Backdrop as _Backdrop

_BG      = QColor(T.SIDEBAR)
_F       = "font-family: 'Segoe UI Variable Text', 'Segoe UI', sans-serif;"
_WIDTH   = 580
_ANIM_MS = 300
_PAD     = 24
_THUMB_W = 169
_THUMB_H = 96
_LABEL_H = 44
_THUMB_GAP = 12
_COLS    = 3
_THUMB_R = 12

# Motion — the mockup's cubic-bezier(.16,1,.3,1) is close to OutQuart
_EASE          = QEasingCurve.Type.OutQuart
_LIFT          = 3        # hover lift of the thumbnail; reserved as top padding
_HOVER_MS      = 300
_ENTER_MS      = 600      # tile entrance: translateY(12) scale(.97) + fade
_ENTER_DY      = 12
_ENTER_ROW_MS  = 70       # rows follow each other…
_ENTER_COL_MS  = 35       # …and tiles within a row ripple left to right
_ENTER_CAP     = 60       # safety cap; in practice: every tile on screen
_RISE_MS       = 700      # filter block / empty state: translateY(14) + fade
_PULSE_S       = 1.8      # keyboard focus ring breathing period
_BULK_DY       = 24

# Hover preview
_HOVER_DELAY_MS = 400
_SCRUB_COUNT    = 8
_SCRUB_STEP_MS  = 450

# Hover motion from the mockup: the eight segment bars along the top of the
# thumb light up one after another (seg, 3.6 s cycle, steps: each bar is
# grey for the first 12 % of its own cycle, lime after) and a soft light band
# sweeps across (sweep, 1.4 s linear, translateX -120 % -> 480 % of a band
# 20 % of the thumb wide).  One panel timer drives the hovered tile.
_SEG_COUNT   = 8
_SEG_CYCLE_S = 3.6
_SEG_STEP_S  = 0.45
_SEG_DARK    = 0.12
_SWEEP_S     = 1.4
_SWEEP_W     = 0.20

# Chip value of the "Starred" filter — not a folder name a game could have.
_STARRED = "<starred>"   # < > cannot appear in a Windows folder name
_RING_WARN = 0.75             # storage ring turns amber from 75 % of the quota

_SORT_MODES = (
    ("Newest",   "date"),
    ("Largest",  "size"),
    ("Longest",  "duration"),
    ("A–Z",      "name"),
)


# ───────────────────────────── file operations ──────────────────────────────

_FO_DELETE          = 3
_FOF_SILENT         = 0x0004
_FOF_NOCONFIRMATION = 0x0010
_FOF_ALLOWUNDO      = 0x0040
_FOF_NOERRORUI      = 0x0400


class _SHFILEOPSTRUCTW(ctypes.Structure):
    # Natural alignment (56 bytes on x64).  _pack_ = 1 would shrink it to 50
    # and SHFileOperationW would read pFrom from the wrong offset.
    _fields_ = [
        ("hwnd",                  ctypes.c_void_p),
        ("wFunc",                 ctypes.c_uint),
        ("pFrom",                 ctypes.c_wchar_p),
        ("pTo",                   ctypes.c_wchar_p),
        ("fFlags",                ctypes.c_ushort),
        ("fAnyOperationsAborted", ctypes.c_int),
        ("hNameMappings",         ctypes.c_void_p),
        ("lpszProgressTitle",     ctypes.c_wchar_p),
    ]


_shell32 = ctypes.WinDLL("shell32", use_last_error=True)
_shell32.SHFileOperationW.argtypes = [ctypes.POINTER(_SHFILEOPSTRUCTW)]
_shell32.SHFileOperationW.restype = ctypes.c_int


def move_to_trash(path: str) -> tuple[bool, str]:
    """Recycle-bin delete via the shell. Returns (ok, error message).

    Never falls back to os.remove: if the shell refuses, the file stays put
    rather than being destroyed behind the user's back.
    """
    if not path:
        return False, "Empty path"
    full = os.path.abspath(path)
    if not os.path.exists(full):
        return False, "File not found"

    op = _SHFILEOPSTRUCTW()
    op.hwnd  = None
    op.wFunc = _FO_DELETE
    op.pFrom = full + "\0\0"        # SHFileOperation wants a double-NUL list
    op.pTo   = None
    op.fFlags = (_FOF_ALLOWUNDO | _FOF_NOCONFIRMATION
                 | _FOF_SILENT | _FOF_NOERRORUI)
    try:
        rc = _shell32.SHFileOperationW(ctypes.byref(op))
    except Exception as exc:
        return False, str(exc)
    if rc != 0:
        return False, f"Shell error {rc}"
    if op.fAnyOperationsAborted:
        return False, "Cancelled"
    if os.path.exists(full):
        return False, "File is still there"
    return True, ""


_INVALID_CHARS = '<>:"/\\|?*'
_RESERVED = frozenset(
    ["CON", "PRN", "AUX", "NUL"]
    + [f"COM{i}" for i in range(1, 10)]
    + [f"LPT{i}" for i in range(1, 10)]
)


def validate_stem(stem: str) -> str | None:
    """Windows filename rules. Returns an error message, or None if valid."""
    s = (stem or "").strip()
    if not s:
        return "Name cannot be empty"
    bad = sorted({c for c in s if c in _INVALID_CHARS})
    if bad:
        return "Not allowed: " + " ".join(bad)
    if any(ord(c) < 32 for c in s):
        return "Control characters are not allowed"
    if s != s.rstrip(". "):
        return "Name cannot end with a dot or a space"
    if s.split(".")[0].upper() in _RESERVED:
        return f"'{s}' is a reserved Windows name"
    if len(s) > 200:
        return "Name is too long"
    return None


def rename_file(path: str, new_stem: str) -> tuple[bool, str, str]:
    """Rename keeping the original extension. Returns (ok, new_path, error)."""
    err = validate_stem(new_stem)
    if err:
        return False, "", err
    if not os.path.exists(path):
        return False, "", "File not found"
    folder = os.path.dirname(path)
    ext    = os.path.splitext(os.path.basename(path))[1]
    target = os.path.join(folder, new_stem.strip() + ext)
    if os.path.normcase(target) == os.path.normcase(path):
        return True, path, ""           # unchanged — treat as success, no-op
    if os.path.exists(target):
        return False, "", "A file with that name already exists"
    try:
        os.rename(path, target)
    except OSError as exc:
        return False, "", getattr(exc, "strerror", None) or str(exc)
    return True, target, ""


# ───────────────────────── autoclose suspension ─────────────────────────────

def _suspend_autoclose(widget: QWidget | None, on: bool) -> None:
    """Freeze the host overlay's focus-loss autoclose while a menu or sheet
    is up — same escape hatch the drag code uses."""
    if widget is None or sip.isdeleted(widget):
        return
    host = widget.window()
    if host is None or sip.isdeleted(host):
        return
    setter = (getattr(host, "set_modal_active", None)
              or getattr(host, "set_drag_active", None))
    if callable(setter):
        try:
            setter(on)
        except Exception:
            pass


# ──────────────────────────────── painting ──────────────────────────────────

def _draw_compress_arc(p: QPainter, w: int, h: int, pct: int,
                       radius: float = 10) -> None:
    """Shared export/compress progress ring overlay (strip thumbs + panel tiles)."""
    cx, cy, r = w / 2, h / 2, 15.0
    p.setBrush(QBrush(QColor(12, 14, 17, 205)))
    p.setPen(Qt.PenStyle.NoPen)
    p.drawRoundedRect(QRectF(0, 0, w, h), radius, radius)
    ring = QRectF(cx - r - 18, cy - r, r * 2, r * 2)
    p.setPen(QPen(T.white(26), 3, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.drawEllipse(ring)
    if pct > 0:
        p.setPen(QPen(T.qc(T.LIME), 3, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawArc(ring, 90 * 16, -int(pct / 100 * 360 * 16))
    p.setFont(T.font(12, QFont.Weight.Medium, mono=True))
    p.setPen(T.qc(T.LIME))
    label = f"{pct}%" if pct >= 0 else "…"
    p.drawText(QRectF(ring.right() + 8, 0, w - ring.right() - 8, h),
               Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, label)


def _draw_image_glyph(p: QPainter, rect: QRectF, alpha: int = 225,
                      width: float = 1.2) -> None:
    """Photo icon — frame, sun, mountain ridge — in the project's line style."""
    p.setPen(QPen(QColor(255, 255, 255, alpha), width,
                  Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap,
                  Qt.PenJoinStyle.RoundJoin))
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.drawRoundedRect(rect, 2, 2)

    w, h = rect.width(), rect.height()
    p.drawEllipse(QRectF(rect.x() + w * 0.18, rect.y() + h * 0.18,
                         w * 0.20, h * 0.20))
    ridge = QPainterPath()
    ridge.moveTo(rect.x() + w * 0.10, rect.bottom() - h * 0.14)
    ridge.lineTo(rect.x() + w * 0.38, rect.y() + h * 0.46)
    ridge.lineTo(rect.x() + w * 0.56, rect.bottom() - h * 0.32)
    ridge.lineTo(rect.x() + w * 0.70, rect.y() + h * 0.58)
    ridge.lineTo(rect.x() + w * 0.92, rect.bottom() - h * 0.14)
    p.drawPath(ridge)


def _draw_chip(p: QPainter, x: float, y: float, text: str,
               align_right: float | None = None) -> None:
    """Dark pill with small text. align_right pins the right edge instead."""
    p.setFont(T.font(11, QFont.Weight.Medium, mono=True))
    fm = p.fontMetrics()
    tw = fm.horizontalAdvance(text)
    th = fm.height()
    w  = tw + 12
    if align_right is not None:
        x = align_right - w
    p.setBrush(QBrush(QColor(0, 0, 0, 168)))
    p.setPen(Qt.PenStyle.NoPen)
    p.drawRoundedRect(QRectF(x, y, w, th + 2), 5, 5)
    p.setPen(QPen(T.qc(T.TEXT)))
    p.drawText(QRectF(x, y, w, th + 2), Qt.AlignmentFlag.AlignCenter, text)


def _short_size(size_bytes: float) -> str:
    """Compact size as the mockup prints it: 871 MB, 3.1 MB, 1.2 GB, 41 GB."""
    mb = max(0.0, float(size_bytes)) / (1024 * 1024)
    if mb >= 1000:
        gb = mb / 1024
        return f"{gb:.0f} GB" if gb >= 10 else f"{gb:.1f} GB"
    return f"{mb:.1f} MB" if mb < 10 else f"{mb:.0f} MB"


def _solid_bg(widget: QWidget, color: QColor = _BG) -> None:
    widget.setAutoFillBackground(True)
    pal = widget.palette()
    pal.setColor(QPalette.ColorRole.Window, color)
    pal.setColor(QPalette.ColorRole.Base,   color)
    widget.setPalette(pal)


# ──────────────────────────────── motion helpers ────────────────────────────

class _PopEffect(QGraphicsEffect):
    """Scale + opacity for a laid-out widget tree (the sheet's card): the
    live content is drawn scaled about its centre.  Lives only for the length
    of the pop and is removed again — effects render the subtree offscreen."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._scale = 1.0
        self._opacity = 1.0

    def set_state(self, scale: float, opacity: float) -> None:
        self._scale, self._opacity = scale, opacity
        self.update()

    def draw(self, p: QPainter) -> None:
        pm, off = self.sourcePixmap(Qt.CoordinateSystem.LogicalCoordinates)
        if pm.isNull():
            return
        size = pm.deviceIndependentSize()
        cx, cy = off.x() + size.width() / 2, off.y() + size.height() / 2
        p.save()
        p.setOpacity(p.opacity() * max(0.0, min(1.0, self._opacity)))
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        p.translate(cx, cy)
        p.scale(self._scale, self._scale)
        p.translate(-cx, -cy)
        p.drawPixmap(off, pm)
        p.restore()


class _FadeGhost(QWidget):
    """A snapshot that fades out in place of a widget that is already gone —
    the real widget hides at once, so focus and input handling are exactly
    what they were without the fade."""

    def __init__(self, host: QWidget, pm: QPixmap, geo: QRect, ms: int) -> None:
        super().__init__(host)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._pm = pm
        self._o = 1.0
        self.setGeometry(geo)
        self.show()
        self.raise_()
        anim.tween(ms, self._step, QEasingCurve.Type.OutCubic, self.deleteLater)

    def _step(self, p: float) -> None:
        self._o = 1.0 - p
        self.update()

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setOpacity(self._o)
        p.drawPixmap(0, 0, self._pm)
        p.end()


def _settle(handle) -> None:
    if handle is not None:
        handle.stop()


# ─────────────────────────── in-window modal sheet ──────────────────────────

class _ModalSheet(QWidget):
    """Confirmation / rename dialog that lives *inside* the overlay window.

    A real dialog is a separate top-level window: it either sinks behind the
    always-on-top overlay, or takes activation away from it — and the panel
    closes itself the moment it stops being the active window.  A child widget
    covering the panel keeps activation exactly where it already is.
    """

    def __init__(self, host: QWidget, title: str, message: str = "",
                 ok_text: str = "OK", danger: bool = False,
                 initial_text: str | None = None,
                 validator: Callable[[str], str | None] | None = None,
                 on_accept: Callable[[str | None], str | None] | None = None) -> None:
        super().__init__(host)
        self._host      = host
        self._validator = validator
        self._on_accept = on_accept
        self._closed    = False
        self._suspended = False
        self._dim       = 1.0          # backdrop opacity, animated on present
        self._pop       = None
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

        self._card = QWidget(self)
        self._card.setObjectName("sheet")
        self._card.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self._card.setStyleSheet(
            f"QWidget#sheet {{ background: {T.SURFACE_2}; border: 1px solid rgba(255,255,255,30);"
            " border-radius: 16px; }")
        lay = QVBoxLayout(self._card)
        lay.setContentsMargins(20, 18, 20, 16)
        lay.setSpacing(10)

        t = QLabel(title)
        t.setTextFormat(Qt.TextFormat.PlainText)
        t.setStyleSheet(
            f"color: rgba(255,255,255,225); font-size: 14px; font-weight: 600; "
            f"background: transparent; {_F}")
        lay.addWidget(t)

        if message:
            m = QLabel(message)
            m.setTextFormat(Qt.TextFormat.PlainText)
            m.setWordWrap(True)
            m.setStyleSheet(
                f"color: rgba(255,255,255,140); font-size: 12px; "
                f"background: transparent; {_F}")
            lay.addWidget(m)

        self._edit: QLineEdit | None = None
        if initial_text is not None:
            self._edit = QLineEdit(initial_text)
            self._edit.setFixedHeight(30)
            self._edit.setStyleSheet(f"""
                QLineEdit {{
                    background: rgba(255,255,255,12);
                    border: 1px solid rgba(255,255,255,32);
                    border-radius: 5px; padding: 0 8px;
                    color: rgba(255,255,255,225); font-size: 12px; {_F}
                }}
                QLineEdit:focus {{ border-color: rgba(198,244,50,150); }}
            """)
            self._edit.textChanged.connect(self._revalidate)
            self._edit.returnPressed.connect(self._accept)
            lay.addWidget(self._edit)

        self._err = QLabel("")
        self._err.setTextFormat(Qt.TextFormat.PlainText)
        self._err.setWordWrap(True)
        self._err.setVisible(False)
        self._err.setStyleSheet(
            f"color: rgba(244,120,110,220); font-size: 11px; "
            f"background: transparent; {_F}")
        lay.addWidget(self._err)

        row = QHBoxLayout()
        row.setSpacing(8)
        row.addStretch()

        cancel = QPushButton("Cancel")
        cancel.setFixedHeight(36)
        cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        cancel.setStyleSheet(f"""
            QPushButton {{
                background: rgba(255,255,255,10);
                border: 1px solid rgba(255,255,255,22);
                border-radius: 10px; color: rgba(255,255,255,190);
                font-size: 13px; padding: 0 16px; {_F}
            }}
            QPushButton:hover {{ background: rgba(255,255,255,22);
                                 color: rgba(255,255,255,230); }}
        """)
        cancel.clicked.connect(self.dismiss)
        row.addWidget(cancel)

        if danger:
            ok_css = ("background: rgba(255,92,64,46); border: 1px solid rgba(255,92,64,110);"
                      f" color: {T.CORAL_TEXT};")
            hover_css = "background: rgba(255,92,64,80);"
        else:
            ok_css = f"background: {T.LIME}; border: none; color: {T.ON_LIME};"
            hover_css = f"background: {T.LIME_HOVER};"
        self._ok = QPushButton(ok_text)
        self._ok.setFixedHeight(36)
        self._ok.setCursor(Qt.CursorShape.PointingHandCursor)
        self._ok.setStyleSheet(f"""
            QPushButton {{
                {ok_css}
                border-radius: 10px; font-size: 13px; font-weight: 600; padding: 0 16px; {_F}
            }}
            QPushButton:hover {{ {hover_css} }}
            QPushButton:disabled {{ background: rgba(255,255,255,14); color: rgba(255,255,255,80); }}
        """)
        self._ok.clicked.connect(self._accept)
        row.addWidget(self._ok)
        lay.addLayout(row)

        self._revalidate()

    # ── lifecycle ────────────────────────────────────────────────────────────

    def present(self) -> None:
        previous = getattr(self._host, "_active_sheet", None)
        if previous is not None and previous is not self:
            previous.dismiss()
        self._host._active_sheet = self

        _suspend_autoclose(self, True)
        self._suspended = True
        self._host.installEventFilter(self)
        self._sync_geometry()
        self._dim = 0.0
        eff = _PopEffect(self._card)
        eff.set_state(0.96, 0.0)
        self._card.setGraphicsEffect(eff)
        self.show()
        self.raise_()
        if self._edit is not None:
            self._edit.setFocus()
            self._edit.selectAll()
        else:
            self.setFocus()
        self._pop = anim.tween(250, self._pop_step, _EASE, self._pop_done)

    def _pop_step(self, p: float) -> None:
        self._dim = p
        eff = self._card.graphicsEffect()
        if isinstance(eff, _PopEffect):
            eff.set_state(anim.lerp(0.96, 1.0, p), p)
        self.update()

    def _pop_done(self) -> None:
        self._dim = 1.0
        self._card.setGraphicsEffect(None)
        self.update()

    def _fade_out(self) -> None:
        """Leave a fading snapshot behind; the sheet itself goes right away."""
        host = self._host
        if host is None or sip.isdeleted(host) or not self.isVisible() or not host.isVisible():
            return
        dpr = self.devicePixelRatioF()
        pm = QPixmap(round(self.width() * dpr), round(self.height() * dpr))
        pm.setDevicePixelRatio(dpr)
        pm.fill(Qt.GlobalColor.transparent)
        # No DrawWindowBackground: the dim must stay translucent.
        self.render(pm, QPoint(), QRegion(), QWidget.RenderFlag.DrawChildren)
        _FadeGhost(host, pm, self.geometry(), 140)

    def dismiss(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._host.removeEventFilter(self)
        except Exception:
            pass
        if getattr(self._host, "_active_sheet", None) is self:
            self._host._active_sheet = None
        if self._pop is not None:
            self._pop.stop()
        try:
            self._fade_out()
        except RuntimeError:
            pass
        self.hide()
        if self._suspended:
            self._suspended = False
            host = self._host
            # Let the deactivate event that a closing popup may queue drain
            # first, otherwise the panel autocloses right behind the sheet.
            if host is not None and not sip.isdeleted(host):
                anim.later(180, host, lambda h=host: _suspend_autoclose(h, False))
        self.deleteLater()

    def eventFilter(self, obj, event):
        if obj is self._host and event.type() in (
                QEvent.Type.Resize, QEvent.Type.Show):
            self._sync_geometry()
        return False

    def _sync_geometry(self) -> None:
        self.setGeometry(self._host.rect())
        cw = max(240, min(380, self.width() - 48))
        self._card.setFixedWidth(cw)
        self._card.adjustSize()
        self._card.move((self.width() - cw) // 2,
                        max(16, (self.height() - self._card.height()) // 3))

    def resizeEvent(self, _) -> None:
        cw = self._card.width()
        self._card.move((self.width() - cw) // 2,
                        max(16, (self.height() - self._card.height()) // 3))

    # ── behaviour ────────────────────────────────────────────────────────────

    def _revalidate(self) -> None:
        if self._validator is None or self._edit is None:
            return
        err = self._validator(self._edit.text())
        self._set_error(err)
        self._ok.setEnabled(err is None)

    def _set_error(self, err: str | None) -> None:
        self._err.setText(err or "")
        self._err.setVisible(bool(err))
        self._sync_geometry()

    def _accept(self) -> None:
        if not self._ok.isEnabled():
            return
        text = self._edit.text() if self._edit is not None else None
        if self._on_accept is None:
            self.dismiss()
            return
        err = self._on_accept(text)
        if err:
            self._set_error(err)     # keep the sheet up so the user can retry
            return
        self.dismiss()

    def keyPressEvent(self, e) -> None:
        if e.key() == Qt.Key.Key_Escape:
            self.dismiss()
            e.accept()
            return
        if e.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self._accept()
            e.accept()
            return
        super().keyPressEvent(e)

    # Swallow input aimed at the panel underneath.
    def mousePressEvent(self, e) -> None:
        e.accept()

    def mouseReleaseEvent(self, e) -> None:
        e.accept()

    def wheelEvent(self, e) -> None:
        e.accept()

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(0, 0, 0, round(150 * self._dim)))
        p.end()


# ───────────────────────────── context menu ─────────────────────────────────

_MENU_QSS = f"""
    QMenu {{
        background: rgb(50,50,50);
        border: 1px solid rgba(255,255,255,28);
        color: rgba(255,255,255,190);
        font-size: 12px; padding: 4px; {_F}
    }}
    QMenu::item {{ padding: 6px 24px 6px 12px; border-radius: 4px; }}
    QMenu::item:selected {{ background: rgba(255,255,255,22);
                            color: rgba(255,255,255,235); }}
    QMenu::item:disabled {{ color: rgba(255,255,255,70); }}
    QMenu::separator {{ height: 1px; background: rgba(255,255,255,20);
                        margin: 4px 8px; }}
"""


def confirm_delete(widget: QWidget, video: dict,
                   on_changed: Callable | None = None,
                   on_done: Callable | None = None) -> None:
    """Ask, then recycle-bin the file. Runs entirely inside the host window."""
    path  = video.get("path", "") or ""
    fname = video.get("filename") or os.path.basename(path)

    def _accept(_text):
        if on_changed:
            # QMediaPlayer keeps a Windows file handle even after stop()/hide().
            # Give the gallery owner a chance to unload this exact source before
            # SHFileOperation tries to move it to the Recycle Bin.
            err = on_changed("releasing", video, None)
            if err:
                return f"Could not delete: {err}"
        ok, err = move_to_trash(path)
        if not ok:
            return f"Could not delete: {err}"
        if on_changed:
            on_changed("deleted", video, None)
        if on_done:
            on_done()
        return None

    sheet = _ModalSheet(
        widget.window(),
        title   = "Delete file?",
        message = f"{fname}\n\nIt will be moved to the Recycle Bin.",
        ok_text = "Delete",
        danger  = True,
        on_accept = _accept,
    )
    sheet.present()


def confirm_delete_many(widget: QWidget, videos: list[dict],
                        on_changed: Callable | None = None, on_done=None,
                        title: str | None = None, message: str | None = None,
                        ok_text: str | None = None) -> _ModalSheet | None:
    """One confirmation for a whole selection; each file goes to the Recycle
    Bin on its own, so one locked file does not keep the rest.

    title / message / ok_text override the wording (the storage card's
    clean-up review); with an override even a single file gets this sheet."""
    videos = [v for v in videos if not v.get("pending")]
    if not videos:
        return None
    custom = title is not None or message is not None or ok_text is not None
    if len(videos) == 1 and not custom:
        confirm_delete(widget, videos[0], on_changed, on_done=on_done)
        return None
    names = [v.get("filename") or os.path.basename(v.get("path", "")) for v in videos]
    listed = "\n".join(names[:3]) + (f"\n…and {len(names) - 3} more" if len(names) > 3 else "")
    total = sum(int(v.get("size_bytes") or 0) for v in videos)

    def _accept(_text):
        failed: list[str] = []
        for v in list(videos):
            if on_changed:
                err = on_changed("releasing", v, None)
                if err:
                    failed.append(f"{os.path.basename(v.get('path', ''))}: {err}")
                    continue
            ok, err = move_to_trash(v.get("path", ""))
            if not ok:
                failed.append(f"{os.path.basename(v.get('path', ''))}: {err}")
                continue
            videos.remove(v)
            if on_changed:
                on_changed("deleted", v, None)
        if on_done:
            on_done()
        if failed:
            return f"Could not delete {len(failed)}: " + failed[0]
        return None

    sheet = _ModalSheet(
        widget.window(),
        title   = title or f"Delete {len(videos)} files?",
        message = (message if message is not None else
                   f"{listed}\n\n{_scanner.fmt_size(total)} will be moved to the Recycle Bin."),
        ok_text = ok_text or f"Delete {len(videos)}",
        danger  = True,
        on_accept = _accept,
    )
    sheet.present()
    return sheet


def prompt_rename(widget: QWidget, video: dict,
                  on_changed: Callable | None = None) -> None:
    path = video.get("path", "") or ""
    stem, ext = os.path.splitext(os.path.basename(path))

    def _accept(text):
        if on_changed:
            err = on_changed("releasing", video, None)
            if err:
                return f"Could not rename: {err}"
        ok, new_path, err = rename_file(path, text or "")
        if not ok:
            return err
        if on_changed:
            on_changed("renamed", video, new_path)
        return None

    sheet = _ModalSheet(
        widget.window(),
        title        = "Rename",
        message      = f"The {ext} extension is kept.",
        ok_text      = "Rename",
        initial_text = stem,
        validator    = validate_stem,
        on_accept    = _accept,
    )
    sheet.present()


def show_tile_context_menu(widget: QWidget, video: dict, global_pos: QPoint,
                           on_open: Callable | None = None,
                           on_changed: Callable | None = None) -> None:
    """Right-click menu shared by every gallery tile.

    on_changed(action, video, new_path) — action is "releasing", "deleted",
    or "renamed".  "releasing" may return an error string to veto deletion.
    """
    if not video or video.get("pending"):
        return                      # ffmpeg is still writing this file
    path   = video.get("path", "") or ""
    exists = bool(path) and os.path.exists(path)

    host = widget.window() if widget is not None else None
    menu = QMenu(widget)
    menu.setStyleSheet(_MENU_QSS)
    try:
        # The overlay is always-on-top; a plain popup can end up underneath it.
        menu.setWindowFlags(menu.windowFlags()
                            | Qt.WindowType.WindowStaysOnTopHint)
    except Exception:
        pass

    a_open = menu.addAction("Open")
    a_show = menu.addAction("Show in folder")
    a_copy = menu.addAction("Copy path")
    menu.addSeparator()
    a_ren  = menu.addAction("Rename")
    a_del  = menu.addAction("Delete")
    for act in (a_open, a_ren, a_del):
        act.setEnabled(exists)
    a_show.setEnabled(bool(path))
    a_copy.setEnabled(bool(path))

    _suspend_autoclose(host, True)
    try:
        chosen = menu.exec(global_pos)
    finally:
        menu.deleteLater()
        if host is not None and not sip.isdeleted(host):
            anim.later(180, host, lambda h=host: _suspend_autoclose(h, False))

    if chosen is None:
        return
    if chosen is a_open and on_open:
        on_open(video)
    elif chosen is a_show:
        fileops.show_in_folder(path)
    elif chosen is a_copy:
        cb = QApplication.clipboard()
        if cb:
            cb.setText(os.path.normpath(path))
    elif chosen is a_ren:
        prompt_rename(widget, video, on_changed)
    elif chosen is a_del:
        confirm_delete(widget, video, on_changed)


# ──────────────────────────────── thumbnail ─────────────────────────────────

def _draw_preview_selection(p: QPainter, rect: QRectF) -> None:
    """Keep the open clip visible against both light and dark thumbnails."""
    p.save()
    p.setBrush(Qt.BrushStyle.NoBrush)
    border = rect.adjusted(2, 2, -2, -2)
    p.setPen(QPen(QColor(0, 0, 0, 190), 4))
    p.drawRoundedRect(border, 4, 4)
    p.setPen(QPen(QColor(255, 255, 255, 240), 2))
    p.drawRoundedRect(border, 4, 4)

    # A persistent play badge distinguishes selection from the hover outline.
    badge = QRectF(rect.right() - 24, rect.top() + 6, 18, 18)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor(255, 255, 255, 240))
    p.drawRoundedRect(badge, 4, 4)
    glyph = QPainterPath()
    glyph.moveTo(badge.left() + 7, badge.top() + 5)
    glyph.lineTo(badge.left() + 13, badge.top() + 9)
    glyph.lineTo(badge.left() + 7, badge.top() + 13)
    glyph.closeSubpath()
    p.fillPath(glyph, QColor(22, 22, 22))
    p.restore()


class _ThumbCard(QWidget):
    # ffmpeg scrub frames arrive on a worker thread — bounce them onto Qt's.
    frames_arrived = pyqtSignal(str, object)

    def __init__(self, video: dict, on_play: Callable,
                 on_changed: Callable | None = None,
                 on_select: Callable | None = None,
                 stars: "_stars.StarStore | None" = None,
                 on_hover: Callable | None = None) -> None:
        super().__init__()
        # _LIFT px of headroom on top: the thumbnail rests there and rises
        # into it on hover, so the lift never clips.
        self.setFixedSize(_THUMB_W, _LIFT + _THUMB_H + _LABEL_H)
        self._on_select  = on_select   # (card, "toggle" | "range") -> None
        self._stars      = stars       # looked up at paint time, not stored per dict
        self._on_hover   = on_hover    # (card, bool) -> panel drives the seg/sweep clock
        self._hover_t0   = 0.0
        self._seg_t      = 0.0
        self._checked    = False       # part of the multi-selection
        self._focused    = False       # keyboard focus ring
        self._selecting  = False       # panel has a selection: show every circle
        self._press_mods = Qt.KeyboardModifier.NoModifier
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        _solid_bg(self)
        self._video        = video
        self._on_play      = on_play
        self._on_changed   = on_changed
        self._hovered      = False
        self._selected     = False
        self._compressing  = False
        self._compress_pct = -1
        self._press_pos: QPoint | None = None
        self._drag_started = False

        # Eased state for painting (ui/anim.Hover — repaint while moving)
        self._hov   = anim.Hover(self, _HOVER_MS, _EASE)       # lift + outline
        self._circ  = anim.Hover(self, 200)                    # selection circle
        self._chk   = anim.Hover(self, 300, _EASE)             # check badge pop
        self._enter = 1.0          # entrance progress, driven by the panel
        self._state_seen = False

        self._tw = _THUMB_W
        self._th = _THUMB_H
        self._scaled: QPixmap | None = None
        self._scaled_key: tuple = ()

        self._frames: list[QPixmap] = []
        self._frames_path  = ""
        self._request_path = ""
        self._frame_i      = 0

        self._hover_timer = QTimer(self)
        self._hover_timer.setSingleShot(True)
        self._hover_timer.setInterval(_HOVER_DELAY_MS)
        self._hover_timer.timeout.connect(self._start_preview)

        self._scrub_timer = QTimer(self)
        self._scrub_timer.setInterval(_SCRUB_STEP_MS)
        self._scrub_timer.timeout.connect(self._next_frame)

        self.frames_arrived.connect(self._on_frames)

    # ── data ─────────────────────────────────────────────────────────────────

    def set_video(self, video: dict) -> None:
        changed_file = (video or {}).get("path") != (self._video or {}).get("path")
        self._video = video
        self._invalidate_scaled()
        if changed_file:
            self._end_preview()
            self._frames = []
            self._frames_path = ""
            self._request_path = ""
        self.update()

    def set_selected(self, selected: bool) -> None:
        if self._selected != selected:
            self._selected = selected
            self.setAccessibleDescription("Open in preview" if selected else "")
            self.update()

    def set_compress(self, active: bool, pct: int) -> None:
        self._compressing  = active
        self._compress_pct = pct
        self.update()

    def _invalidate_scaled(self) -> None:
        self._scaled = None
        self._scaled_key = ()

    def resizeEvent(self, _) -> None:
        self._tw = max(1, self.width())
        self._th = max(1, self.height() - _LABEL_H - _LIFT)
        self._invalidate_scaled()

    # ── motion ───────────────────────────────────────────────────────────────

    def set_enter(self, e: float) -> None:
        if e != self._enter:
            self._enter = e
            self.update()

    def _thumb_y(self) -> float:
        """Top of the thumbnail: resting at _LIFT, lifted to 0 on hover."""
        return _LIFT * (1.0 - self._hov.v)

    def _set_hover(self, on: bool) -> None:
        if on and not self._hovered:
            self._hover_t0 = time.perf_counter()
        self._hovered = on
        self._hov.to(1.0 if on else 0.0)
        self._sync_circle(False)
        if self._on_hover is not None:
            try:
                self._on_hover(self, on)
            except RuntimeError:
                pass

    def is_starred(self) -> bool:
        if self._stars is None or self._is_pending():
            return False
        return self._stars.is_starred((self._video or {}).get("path", ""))

    def _sync_circle(self, instant: bool) -> None:
        show = 1.0 if (self._hovered or self._selecting or self._checked) else 0.0
        if instant:
            self._circ.set(show)
        else:
            self._circ.to(show)

    def _kind(self) -> str:
        # The synthetic export tile has no "kind" — default it.
        return (self._video or {}).get("kind", "video")

    def _is_pending(self) -> bool:
        return bool((self._video or {}).get("pending"))

    # ── hover preview ────────────────────────────────────────────────────────

    def _previewable(self) -> bool:
        v = self._video or {}
        return (bool(v.get("path")) and not self._is_pending()
                and self._kind() == "video")

    def _start_preview(self) -> None:
        if not self._hovered or not self._previewable():
            return
        path = self._video.get("path", "")
        if self._frames and self._frames_path == path:
            self._begin_scrub()
            return
        if self._request_path == path:
            return                      # already in flight
        self._request_path = path
        try:
            _thumbnailer.request_scrub_frames(path, _SCRUB_COUNT, self._deliver_frames)
        except Exception:
            self._request_path = ""

    def _deliver_frames(self, path: str, frames) -> None:
        """Called from the thumbnailer's worker thread."""
        try:
            self.frames_arrived.emit(path, list(frames or []))
        except RuntimeError:
            pass                        # card was destroyed while ffmpeg ran

    def _on_frames(self, path: str, frames) -> None:
        if self._request_path == path:
            self._request_path = ""
        if not self._hovered or path != (self._video or {}).get("path", ""):
            return
        good = []
        for f in (frames or []):
            px = _thumbnailer.to_pixmap(f)
            if px is not None:
                good.append(px)
        if not good:
            return
        self._frames = good
        self._frames_path = path
        self._begin_scrub()

    def _begin_scrub(self) -> None:
        self._frame_i = 0
        self._invalidate_scaled()
        self._scrub_timer.start()
        self.update()

    def _next_frame(self) -> None:
        if not self._hovered or not self._frames:
            self._end_preview()
            return
        self._frame_i = (self._frame_i + 1) % len(self._frames)
        self._invalidate_scaled()
        self.update()

    def _end_preview(self, clear_frames: bool = True) -> None:
        self._hover_timer.stop()
        if self._scrub_timer.isActive():
            self._scrub_timer.stop()
            self._invalidate_scaled()
        if clear_frames and self._frames:
            # Release scrub QPixmaps once unhovered/hidden; they stay fast on
            # disk so re-hovering reloads without re-running ffmpeg.
            self._frames.clear()
            self._frames_path = ""
            self._invalidate_scaled()

    def _preview_frame(self) -> QPixmap | None:
        if self._hovered and self._frames and self._scrub_timer.isActive():
            return self._frames[self._frame_i % len(self._frames)]
        return None

    # ── mouse ────────────────────────────────────────────────────────────────

    def enterEvent(self, _) -> None:
        self._set_hover(True)
        if self._previewable():
            _thumbnailer.prefetch_poster(self._video.get("path", ""))
            self._hover_timer.start()
        self.update()

    def leaveEvent(self, _) -> None:
        self._set_hover(False)
        self._end_preview()
        self.update()

    def set_selection_state(self, checked: bool, focused: bool, selecting: bool) -> None:
        first, self._state_seen = not self._state_seen, True
        if (checked, focused, selecting) != (self._checked, self._focused, self._selecting):
            was_checked = self._checked
            self._checked, self._focused, self._selecting = checked, focused, selecting
            # Fresh tiles and tiles nobody can see take the new state at once
            # (Ctrl+A on 260 clips must not start 260 tweens).
            instant = first or self.visibleRegion().isEmpty()
            if checked != was_checked:
                if instant:
                    self._chk.set(1.0 if checked else 0.0)
                elif checked:
                    self._chk.set(0.0)
                    self._chk.to(1.0, 300)
                else:
                    self._chk.to(0.0, 200)
            self._sync_circle(instant)
            self.update()

    def _circle_rect(self) -> QRectF:
        return QRectF(6, 6 + self._thumb_y(), 30, 30)

    def mousePressEvent(self, e) -> None:
        if e.button() == Qt.MouseButton.LeftButton:
            self._press_pos = e.position().toPoint()
            self._press_mods = e.modifiers()
            self._drag_started = False

    def mouseMoveEvent(self, e) -> None:
        if not (e.buttons() & Qt.MouseButton.LeftButton):
            return
        if self._press_pos is None or self._drag_started or not self._video:
            return
        if self._is_pending():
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
        self._set_hover(False)
        self._end_preview()
        self.update()

    def mouseReleaseEvent(self, e) -> None:
        if e.button() != Qt.MouseButton.LeftButton:
            return
        was_click = (self._press_pos is not None) and not self._drag_started
        press, self._press_pos = self._press_pos, None
        if not (was_click and self._video):
            return
        mods = self._press_mods
        if self._on_select and not self._is_pending():
            if mods & Qt.KeyboardModifier.ShiftModifier:
                self._on_select(self, "range")
                return
            if (mods & Qt.KeyboardModifier.ControlModifier or self._selecting
                    or self._circle_rect().contains(press.toPointF())):
                self._on_select(self, "toggle")
                return
        if self._on_play:
            self._open()

    def _open(self) -> None:
        if self._is_pending():
            return
        zoom.remember_origin(
            self, self._video.get("path", ""),
            # where the thumbnail is drawn right now: lifted when hovered,
            # resting _LIFT px lower otherwise (Enter key, fly-back on close)
            lambda w: QRect(w.mapToGlobal(QPoint(0, round(w._thumb_y()))), QSize(w._tw, w._th)))
        self._on_play(self._video)

    def contextMenuEvent(self, e) -> None:
        if not self._video or self._is_pending():
            e.ignore()
            return
        self._end_preview()
        self._set_hover(False)
        self.update()
        show_tile_context_menu(self, self._video, e.globalPos(),
                               on_open=self._on_play,
                               on_changed=self._on_changed)
        e.accept()

    # ── paint ────────────────────────────────────────────────────────────────

    def _scaled_for(self, src: QPixmap) -> QPixmap:
        """Scaling a full-size frame is expensive; keep the last result so
        hover repaints and progress ticks don't redo it every paintEvent."""
        key = (src.cacheKey(), self._tw, self._th)
        if self._scaled is None or self._scaled_key != key:
            self._scaled = src.scaled(
                self._tw, self._th,
                Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                Qt.TransformationMode.SmoothTransformation)
            self._scaled_key = key
        return self._scaled

    def _meta(self) -> str:
        v = self._video or {}
        if self._is_pending():
            return ""
        parts = []
        if v.get("game"):
            parts.append(v["game"])
        dt = v.get("mtime_dt")
        if dt is not None:
            parts.append(dt.strftime("%b %d · %H:%M").replace(" 0", " "))
        size_b = v.get("size_bytes") or 0
        if size_b and not parts:
            parts.append(_scanner.fmt_size(size_b))
        return "  ·  ".join(parts)

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        # Entrance: translateY(12px) scale(.97) + fade, painted rather than
        # moved, so geometry (hit-testing, arrow-key neighbours) never shifts.
        if self._enter < 1.0:
            e = max(0.0, self._enter)
            if e <= 0.0:
                p.end()
                return
            p.setOpacity(e)
            cx, cy = self.width() / 2, self.height() / 2
            sc = 0.97 + 0.03 * e
            p.translate(cx, cy + _ENTER_DY * (1.0 - e))
            p.scale(sc, sc)
            p.translate(-cx, -cy)

        tw, th = self._tw, self._th
        r_thumb = QRectF(0, 0, tw, th)
        clip = QPainterPath()
        clip.addRoundedRect(r_thumb, _THUMB_R, _THUMB_R)
        is_image = self._kind() == "image"

        # Everything on the thumbnail rides the hover lift.
        p.save()
        p.translate(0, self._thumb_y())

        src = self._preview_frame() or self._video.get("pixmap")
        if isinstance(src, QPixmap) and not src.isNull():
            scaled = self._scaled_for(src)
            sx = (scaled.width()  - tw) // 2
            sy = (scaled.height() - th) // 2
            p.setClipPath(clip)
            p.drawPixmap(-sx, -sy, scaled)
            p.setClipping(False)
        else:
            p.fillPath(clip, QColor(26, 30, 36))
            if is_image:
                gw, gh = 30.0, 24.0
                _draw_image_glyph(p, QRectF((tw - gw) / 2, (th - gh) / 2, gw, gh),
                                  alpha=70, width=1.4)

        hv = self._hov.v
        # Hover sweep: a soft light band crossing the thumb (under the chips)
        if hv > 0.01 and self._hovered and not self._is_pending():
            t = time.perf_counter() - self._hover_t0
            bw = tw * _SWEEP_W
            x = (-1.2 + 6.0 * ((t % _SWEEP_S) / _SWEEP_S)) * bw
            p.save()
            p.setClipPath(clip)
            p.fillRect(QRectF(x, 0, bw, th), T.white(round(26 * min(1.0, hv))))
            p.restore()

        # Bottom-left: duration for clips, a photo badge for saved frames.
        # Bottom-right: file size.  A pending export has neither yet.
        chip_y = th - 26
        if is_image:
            p.setBrush(QBrush(QColor(0, 0, 0, 168)))
            p.setPen(Qt.PenStyle.NoPen)
            p.drawRoundedRect(QRectF(8, chip_y, 26, 19), 5, 5)
            _draw_image_glyph(p, QRectF(13, chip_y + 4, 16, 11))
        elif not self._is_pending():
            dur = self._video.get("duration_str", "")
            if dur:
                _draw_chip(p, 8, chip_y, dur)
        if not self._is_pending():
            size_b = self._video.get("size_bytes") or 0
            if size_b > 0:
                _draw_chip(p, 0, chip_y, _scanner.fmt_size(size_b), align_right=tw - 8)

        # Hover segments: eight bars along the top light up lime one after
        # another (the mockup's seg keyframes); they fade with the hover.
        if hv > 0.01 and self._previewable():
            if self._hovered:
                self._seg_t = time.perf_counter() - self._hover_t0
            t = self._seg_t          # frozen while the bars fade out
            n = _SEG_COUNT
            seg_w = (tw - 16 - 3 * (n - 1)) / n
            p.save()
            p.setOpacity(p.opacity() * min(1.0, hv))
            p.setPen(Qt.PenStyle.NoPen)
            for i in range(n):
                local = t - i * _SEG_STEP_S
                lit = local >= 0 and (local % _SEG_CYCLE_S) >= _SEG_DARK * _SEG_CYCLE_S
                p.setBrush(T.qc(T.LIME) if lit else T.white(64))
                p.drawRoundedRect(QRectF(8 + i * (seg_w + 3), 8, seg_w, 3), 1.5, 1.5)
            p.restore()

        # Starred: amber star, top right (16 px at 9 / 9) — left of the
        # play badge when this clip is the one open in the player.
        if self.is_starred():
            sx = tw - 9 - 16 - (24 if self._selected else 0)
            star = QRectF(sx, 9, 16, 16)
            glyphs.draw(p, "star", star.translated(0, 1), QColor(0, 0, 0, 110))
            glyphs.draw(p, "star", star, T.qc(T.AMBER))

        if hv > 0.01 and not self._selected and not self._compressing and not self._checked:
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(T.white(round(110 * hv)), 1.5))
            p.drawRoundedRect(r_thumb.adjusted(0.75, 0.75, -0.75, -0.75), _THUMB_R, _THUMB_R)

        # Compress progress arc overlay
        if self._compressing:
            _draw_compress_arc(p, tw, th, self._compress_pct, _THUMB_R)
            p.setPen(QPen(T.qc(T.LIME, 90), 1, Qt.PenStyle.DashLine))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRoundedRect(r_thumb.adjusted(0.5, 0.5, -0.5, -0.5), _THUMB_R, _THUMB_R)

        if self._selected:
            _draw_preview_selection(p, r_thumb)

        # Multi-selection: lime ring + circle; keyboard focus: breathing ring
        kv = self._chk.v
        if kv > 0.01:
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(T.qc(T.LIME, round(255 * min(1.0, kv))), 2.5))
            p.drawRoundedRect(r_thumb.adjusted(1.25, 1.25, -1.25, -1.25), _THUMB_R, _THUMB_R)
        if self._focused:
            self._paint_focus(p, r_thumb, clip)
        cv = self._circ.v
        if self._on_select and not self._is_pending() and (cv > 0.01 or kv > 0.01):
            c = QRectF(6, 6, 30, 30).center()     # painter is already lifted
            ring_a = cv * (1.0 - kv)
            if ring_a > 0.01:
                p.setBrush(QColor(0, 0, 0, round(110 * ring_a)))
                p.setPen(QPen(QColor(255, 255, 255, round(220 * ring_a)), 2))
                p.drawEllipse(c, 10, 10)
            if kv > 0.01:
                # The check badge pops: scale .4 -> 1 with the same curve
                p.save()
                p.setOpacity(p.opacity() * min(1.0, kv))
                sc = 0.4 + 0.6 * kv
                p.translate(c)
                p.scale(sc, sc)
                p.translate(-c)
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(T.qc(T.LIME))
                p.drawEllipse(c, 11, 11)
                glyphs.draw(p, "check", QRectF(c.x() - 7, c.y() - 7, 14, 14),
                            T.qc(T.ON_LIME), 3.2)
                p.restore()
        p.restore()

        # Caption: name, then where/when — fixed, the lift leaves it alone
        cap_y = _LIFT + th
        fname = self._video.get("filename", "")
        if self._is_pending():
            fname = "Exporting…"
        if fname:
            p.setFont(T.font(12.5, QFont.Weight.Medium))
            p.setPen(T.qc(T.TEXT if not self._is_pending() else T.TEXT_DIM))
            stem = os.path.splitext(fname)[0] if not self._is_pending() else fname
            elided = p.fontMetrics().elidedText(stem, Qt.TextElideMode.ElideRight, tw)
            p.drawText(QRectF(0, cap_y + 8, tw, 18),
                       Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, elided)
        meta = self._meta()
        if meta:
            p.setFont(T.font(11.5))
            p.setPen(T.qc(T.TEXT_FAINT))
            elided = p.fontMetrics().elidedText(meta, Qt.TextElideMode.ElideRight, tw)
            p.drawText(QRectF(0, cap_y + 26, tw, 16),
                       Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, elided)
        p.end()

    def _paint_focus(self, p: QPainter, r_thumb: QRectF, clip: QPainterPath) -> None:
        """2 px lime ring with a glow breathing 6 -> 9 px and fading
        (focusPulse, 1.8 s ease-in-out).  The glow is kept on the thumbnail:
        the tile has no room outside it.  The panel's pulse timer repaints
        the focused tile while the ring is on screen."""
        ph = 0.5 - 0.5 * math.cos(2 * math.pi * ((time.perf_counter() % _PULSE_S) / _PULSE_S))
        spread = 6.0 + 3.0 * ph
        alpha = 0.18 + (0.05 - 0.18) * ph
        ring = r_thumb.adjusted(4, 4, -4, -4)
        rad = _THUMB_R - 3
        p.save()
        p.setClipPath(clip)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(T.qc(T.LIME, round(255 * alpha)), 2 * spread - 2))
        p.drawRoundedRect(ring, rad, rad)
        p.restore()
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(QColor(0, 0, 0, 160), 4))
        p.drawRoundedRect(ring, rad, rad)
        p.setPen(QPen(T.qc(T.LIME), 2))
        p.drawRoundedRect(ring, rad, rad)


class _TileGroup(QWidget):
    """A grid of tiles under an optional header (month name, or none when the
    list is sorted by something other than date)."""

    def __init__(self, label: str, videos: list[dict], on_play: Callable,
                 on_changed: Callable | None = None,
                 on_select: Callable | None = None,
                 stars: "_stars.StarStore | None" = None,
                 on_hover: Callable | None = None) -> None:
        super().__init__()
        _solid_bg(self)
        self._cards: list[_ThumbCard] = []
        self._on_play    = on_play
        self._on_changed = on_changed
        self._on_select  = on_select
        self._stars      = stars
        self._on_hover   = on_hover

        # Tiles carry _LIFT px of hover headroom on top; take it back out of
        # the spacing so the resting rhythm is unchanged.
        lay = QVBoxLayout(self)
        lay.setContentsMargins(_PAD, 10 if label else 10 - _LIFT, _PAD, 10)
        lay.setSpacing(12 - _LIFT)

        if label:
            hdr = QLabel(label)
            hdr.setStyleSheet(
                f"color: {T.TEXT_FAINT}; letter-spacing: 1px; background: transparent; "
                f"{T.css_font(11, 700)}")
            lay.addWidget(hdr)

        self._grid_widget = QWidget()
        _solid_bg(self._grid_widget)
        self._grid_lay = QGridLayout(self._grid_widget)
        self._grid_lay.setContentsMargins(0, 0, 0, 0)
        self._grid_lay.setHorizontalSpacing(_THUMB_GAP)
        self._grid_lay.setVerticalSpacing(16 - _LIFT)
        self._grid_lay.setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        lay.addWidget(self._grid_widget)

        self._set_cards(videos)

    def _set_cards(self, videos: list[dict]) -> None:
        for c in self._cards:
            c.deleteLater()
        self._cards.clear()
        while self._grid_lay.count():
            item = self._grid_lay.takeAt(0)
            if item.widget():
                item.widget().setParent(None)
        for i, v in enumerate(videos):
            c = _ThumbCard(v, self._on_play, self._on_changed, self._on_select,
                           self._stars, self._on_hover)
            self._cards.append(c)
            self._grid_lay.addWidget(c, i // _COLS, i % _COLS)

    def refresh_pixmaps(self, path_map: dict) -> None:
        for c in self._cards:
            v = path_map.get(c._video["path"])
            if v:
                c.set_video(v)

    def set_preview_path(self, path: str | None) -> None:
        norm = os.path.normcase(os.path.normpath(path)) if path else None
        for c in self._cards:
            video = c._video
            vp = os.path.normcase(os.path.normpath(video.get("path", "") or ""))
            c.set_selected(bool(norm and norm == vp and not video.get("pending")
                                and video.get("kind", "video") == "video"))

    def set_compress(self, path: str | None, pct: int) -> None:
        norm = os.path.normcase(os.path.normpath(path)) if path else None
        for c in self._cards:
            vp = os.path.normcase(os.path.normpath(c._video.get("path", "") or ""))
            c.set_compress(bool(norm and vp and norm == vp), pct)

    def repaint_tiles(self) -> None:
        for c in self._cards:
            c.update()


class _GlyphButton(QPushButton):
    """Icon-only rounded hover button (header back/close and bulk-bar clear)."""

    def __init__(self, glyph: str, label: str, size: int = 44, radius: int = 12,
                 glyph_px: int = 18, hover_alpha: int = 22,
                 obj_name: str = "") -> None:
        super().__init__()
        self._glyph = glyph
        self._radius = radius
        self._glyph_px = glyph_px
        self._hover_alpha = hover_alpha
        if obj_name:
            self.setObjectName(obj_name)
        self.setFixedSize(size, size)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName(label)
        if not obj_name:
            self.setToolTip(label)
        self.setFlat(True)

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        hot = self.underMouse()
        if hot:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(T.white(34 if self.isDown() else self._hover_alpha))
            p.drawRoundedRect(QRectF(self.rect()), self._radius, self._radius)
        inset = (self.width() - self._glyph_px) / 2.0
        glyphs.draw(p, self._glyph, QRectF(inset, inset, self._glyph_px, self._glyph_px),
                    T.qc(T.TEXT if hot else T.TEXT_DIM), 2.0)
        p.end()


class _BulkBar(QWidget):
    """Floating toolbar for the multi-selection, docked to the panel bottom:
    "N selected · size", Star, Compress, Move to…, Delete, clear (mockup)."""

    def __init__(self, host: QWidget, on_star, on_compress, on_move,
                 on_delete, on_clear) -> None:
        super().__init__(host)
        self.setObjectName("bulk")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.setStyleSheet(
            f"QWidget#bulk {{ background: {T.SURFACE_2}; border: 1px solid rgba(255,255,255,31);"
            " border-radius: 16px; }"
            " QPushButton { min-height: 38px; max-height: 38px; padding: 0 12px; border: none;"
            f" border-radius: 10px; background: rgba(255,255,255,15); color: {T.TEXT}; {T.css_font(12)} }}"
            " QPushButton:hover { background: rgba(255,255,255,26); }"
            " QPushButton:disabled { color: rgba(255,255,255,80); background: rgba(255,255,255,8); }"
            f" QPushButton#danger {{ background: {T.rgba(T.CORAL, 0.16)};"
            f" color: {T.CORAL_TEXT}; font-weight: 500; }}"
            f" QPushButton#danger:hover {{ background: {T.rgba(T.CORAL, 0.29)}; }}"
            " QPushButton#x { background: transparent; padding: 0; }")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(16, 8, 8, 8)
        lay.setSpacing(8)
        self._lbl = QLabel("")
        self._lbl.setTextFormat(Qt.TextFormat.RichText)
        self._lbl.setStyleSheet(f"color: {T.TEXT}; background: transparent; {T.css_font(13, 600)}")
        lay.addWidget(self._lbl)
        lay.addSpacing(6)
        self.btn_star     = QPushButton("Star")
        self.btn_compress = QPushButton("Compress")
        self.btn_move     = QPushButton("Move to\u2026")
        self.btn_delete   = QPushButton("Delete")
        self.btn_delete.setObjectName("danger")
        self.btn_clear    = _GlyphButton(
            "close", "Clear selection", size=38, radius=10, glyph_px=16,
            hover_alpha=26, obj_name="x",
        )
        self.btn_clear.setToolTip("Clear selection (Esc)")
        self.btn_star.setToolTip("Star (S)")
        self.btn_compress.setToolTip("Compress with the Balanced preset")
        self.btn_delete.setToolTip("Move to the Recycle Bin (Del)")
        for b, fn in ((self.btn_star, on_star), (self.btn_compress, on_compress),
                      (self.btn_move, on_move), (self.btn_delete, on_delete),
                      (self.btn_clear, on_clear)):
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            b.clicked.connect(fn)
            lay.addWidget(b)
        self.hide()
        self._anim = None
        self._shown = False         # target state; the bar may still be fading

    def set_summary(self, count: int, size_bytes: int, all_starred: bool = False,
                    can_compress: bool = True) -> None:
        self._lbl.setText(
            f"{count} selected <span style='color:{T.TEXT_DIM}; font-weight:400; "
            f"font-family:\"{T.mono_family()}\";'>"
            f"· {_short_size(size_bytes)}</span>")
        self.btn_star.setText("Unstar" if all_starred else "Star")
        self.btn_compress.setEnabled(can_compress)
        self.adjustSize()

    def _target(self) -> tuple[int, int]:
        host = self.parentWidget()
        x = (host.width() - self.width()) // 2
        # sit above the 46 px keyboard-hint footer
        return x, host.height() - self.height() - 46 - 14

    def _animating(self) -> bool:
        return self._anim is not None and self._anim.is_running()

    def _transition(self, show: bool) -> None:
        """barUp: slide 24 px + fade in (.45 s); the reverse, quicker, out.
        Re-targeting mid-flight continues from the current offset/opacity."""
        _settle(self._anim)
        was_visible = self.isVisible()
        eff = self.graphicsEffect()
        if not isinstance(eff, QGraphicsOpacityEffect):
            eff = QGraphicsOpacityEffect(self)
            eff.setOpacity(1.0 if (was_visible and not show) else 0.0)
            self.setGraphicsEffect(eff)
        x, y = self._target()
        off0 = float(self.y() - y) if was_visible else float(_BULK_DY)
        off1 = 0.0 if show else float(_BULK_DY)
        o0, o1 = eff.opacity(), (1.0 if show else 0.0)
        if not was_visible:
            self.move(x, y + round(off0))
            self.show()
        self.raise_()

        def step(p: float) -> None:
            tx, ty = self._target()
            eff.setOpacity(anim.lerp(o0, o1, p))
            self.move(tx, round(ty + anim.lerp(off0, off1, p)))

        def done() -> None:
            self.setGraphicsEffect(None)
            if not show:
                self.hide()
        self._anim = anim.tween(450 if show else 220, step,
                                _EASE if show else QEasingCurve.Type.InCubic, done)

    def place(self, show: bool) -> None:
        self.resize(self.sizeHint())
        if show:
            if not self._shown:
                self._shown = True
                self._transition(True)
            else:
                if not self._animating():
                    self.move(*self._target())
                self.raise_()
        elif self._shown:
            self._shown = False
            self._transition(False)


class _SearchGlyph(QWidget):
    """Magnifier painted inside the search field's left padding."""

    def __init__(self, field: QLineEdit) -> None:
        super().__init__(field)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setGeometry(14, 14, 16, 16)

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        glyphs.draw(p, "search", QRectF(0, 0, 16, 16), T.qc(T.TEXT_DIM), 2.0)
        p.end()


class _Keycap(QLabel):
    """The "/" hint at the right end of the search field (mono 11 px, 1 px
    hairline, radius 5).  Hidden while there is text: the clear button takes
    that spot."""

    def __init__(self, field: QLineEdit, text: str = "/") -> None:
        super().__init__(text, field)
        self._field = field
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setStyleSheet(
            f"color: {T.TEXT_DIM}; background: transparent; padding: 1px 6px;"
            f" border: 1px solid rgba(255,255,255,31); border-radius: 5px; {T.css_font(11, mono=True)}")
        self.adjustSize()
        field.textChanged.connect(lambda t: self.setVisible(not t))
        field.installEventFilter(self)
        self._place()

    def _place(self) -> None:
        f = self._field
        self.move(f.width() - self.width() - 14, (f.height() - self.height()) // 2)

    def eventFilter(self, obj, event) -> bool:
        if obj is self._field and event.type() == QEvent.Type.Resize:
            self._place()
        return False


class _StorageRing(QWidget):
    """36 px quota ring: track + arc for used / quota (amber from 75 %)."""

    def __init__(self) -> None:
        super().__init__()
        self.setFixedSize(36, 36)
        self._frac = 0.0
        self._warn = False

    def set_state(self, frac: float, warn: bool) -> None:
        self._frac, self._warn = max(0.0, min(1.0, frac)), warn
        self.update()

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(4, 4, 28, 28)                     # r = 14, stroke 4
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(T.white(26), 4))
        p.drawEllipse(r)
        if self._frac > 0.001:
            col = T.qc(T.AMBER) if self._warn else T.qc(T.NEUTRAL_FILL)
            p.setPen(QPen(col, 4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawArc(r, 90 * 16, -round(360 * 16 * self._frac))
        p.end()


class _StorageCard(QWidget):
    """Quota card under the chips: ring, "NN% of your Q GB quota", what a
    clean-up could free, and a Review button.  Shown only when a quota is
    set (gallery.quota_gb > 0).  It never deletes anything by itself —
    Review opens a confirmation sheet."""

    def __init__(self, on_review) -> None:
        super().__init__()
        self.setObjectName("storage")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(14)
        self.ring = _StorageRing()
        lay.addWidget(self.ring, 0, Qt.AlignmentFlag.AlignVCenter)
        col = QVBoxLayout()
        col.setSpacing(3)
        self.title = QLabel("")
        self.title.setTextFormat(Qt.TextFormat.PlainText)
        self.title.setStyleSheet(f"color: {T.TEXT}; background: transparent; border: none; {T.css_font(13, 600)}")
        self.sub = QLabel("")
        self.sub.setTextFormat(Qt.TextFormat.PlainText)
        self.sub.setWordWrap(True)
        self.sub.setStyleSheet(f"color: {T.TEXT_DIM}; background: transparent; border: none; {T.css_font(12)}")
        col.addWidget(self.title)
        col.addWidget(self.sub)
        lay.addLayout(col, 1)
        self.review = QPushButton("Review")
        self.review.setCursor(Qt.CursorShape.PointingHandCursor)
        self.review.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.review.setStyleSheet(
            "QPushButton { min-height: 36px; max-height: 36px; padding: 0 14px; border-radius: 10px;"
            " border: 1px solid rgba(255,255,255,36); background: rgba(255,255,255,13);"
            f" color: {T.TEXT}; {T.css_font(12, 500)} }}"
            " QPushButton:hover { background: rgba(255,255,255,26); }")
        self.review.clicked.connect(on_review)
        lay.addWidget(self.review, 0, Qt.AlignmentFlag.AlignVCenter)
        self._warn = None
        self.set_warn(False)

    def set_warn(self, warn: bool) -> None:
        if warn == self._warn:
            return
        self._warn = warn
        if warn:      # rgba(255,181,61,.07) / .18 — the mockup's amber card
            css = (f"background: {T.rgba(T.AMBER, 0.07)};"
                   f" border: 1px solid {T.rgba(T.AMBER, 0.18)};")
        else:
            css = "background: rgba(255,255,255,10); border: 1px solid rgba(255,255,255,20);"
        self.setStyleSheet(f"QWidget#storage {{ {css} border-radius: 14px; }}")


class _MoveBridge(QObject):
    """Results of the "Move to…" worker thread, delivered on the Qt thread."""
    moved    = pyqtSignal(object, str, str)    # video, new path ("" = failed), message
    finished = pyqtSignal()


def _quota_label(gb: float) -> str:
    return f"{gb:g} GB" if gb < 1024 else f"{gb / 1024:.3g} TB"


class GalleryPanel(QWidget):
    def __init__(self, monitor: int = 0, on_close=None, on_play=None,
                 on_changed=None, stars: "_stars.StarStore | None" = None,
                 on_compress=None) -> None:
        super().__init__(None)
        self._monitor        = monitor
        self._on_close       = on_close  or (lambda: None)
        self._on_play        = on_play   or (lambda v: None)
        self._on_changed     = on_changed or (lambda action, v, new_path: None)
        self._on_compress    = on_compress     # (video) -> None: queue one compress
        # In-memory when nobody passes the persistent store (offscreen checks)
        self._stars          = stars if stars is not None else _stars.StarStore(None)
        self._quota_gb:     float = 0.0
        self._cleanup_days: int   = 30
        self._moving = False
        self._move_failed: list[str] = []
        self._visible_target  = False
        self._anim = None
        self._all_videos:    list[dict] = []
        self._active_folder: str = "All"
        self._sort_mode:     str = "date"
        self._groups:        list[_TileGroup] = []
        self._preview_path: str | None = None
        self._compress_path: str | None = None
        self._compress_pct:  int = -1
        self._drag_active:   bool = False
        self._modal_depth:   int = 0
        self._active_sheet:  _ModalSheet | None = None
        self._autoclose_armed: bool = False
        self._companions:    list = []   # keep panel alive when focused
        self._linked_companions: list = []  # also closed when panel closes
        self._backdrop = _Backdrop(self._on_backdrop_click)
        # Multi-selection and keyboard focus, both keyed by file path so they
        # survive the grid being rebuilt by a rescan or a sort change.
        self._sel: set[str] = set()
        self._focus_path: str | None = None
        self._anchor_path: str | None = None
        self._kb_focus = False          # show the focus ring only after a key

        self._focus_poll = QTimer(self)
        self._focus_poll.setInterval(150)
        self._focus_poll.timeout.connect(self._poll_focus)

        # Motion: tile entrance, open rise, focus-ring pulse.  All of it stops
        # when the panel hides (hideEvent); the pulse runs only while a
        # keyboard focus ring is actually on screen.
        self._enter_anim = None
        self._enter_gen = 0
        self._rise_anim = None
        self._focus_card = None
        self._pulse = anim.precise_timer(self)
        self._pulse.timeout.connect(self._pulse_tick)
        # Tile hover motion (segment bars + sweep): one clock, only while a
        # tile is hovered and the panel is on screen.
        self._hover_card = None
        self._motion = anim.precise_timer(self)
        self._motion.timeout.connect(self._motion_tick)

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setFixedWidth(_WIDTH)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        _solid_bg(self)
        self._bulk: _BulkBar | None = None
        self._storage: _StorageCard | None = None
        self._search: QLineEdit | None = None
        self._build_ui()
        self._bulk = _BulkBar(self, self._star_selection, self._compress_selection,
                              self._move_selection, self._delete_selection,
                              self._clear_selection)
        self._move_bridge = _MoveBridge(self)
        self._move_bridge.moved.connect(self._on_file_moved)
        self._move_bridge.finished.connect(self._on_move_finished)

    def set_monitor(self, monitor: int) -> None:
        self._monitor = max(0, int(monitor))

    def shutdown(self) -> None:
        self._teardown()
        self._stop_entrance()
        _settle(self._rise_anim)
        self._rise_anim = None
        if self._anim is not None:
            self._anim.stop()
            self._anim = None
        self.hide()
        if self._backdrop is not None and not sip.isdeleted(self._backdrop):
            self._backdrop.hide()
            self._backdrop.deleteLater()
            self._backdrop = None

    def _get_screen(self):
        screens = QApplication.screens()
        return (screens[self._monitor]
                if self._monitor < len(screens)
                else QApplication.primaryScreen())

    def _positions(self):
        g = self._get_screen().availableGeometry()
        shown  = QPoint(g.x() + g.width() - _WIDTH, g.y())
        hidden = QPoint(g.x() + g.width(),           g.y())
        return shown, hidden, g.height()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # ── Header ──────────────────────────────────────────────────
        hdr = QWidget()
        hdr.setFixedHeight(76)
        _solid_bg(hdr)
        hl = QHBoxLayout(hdr)
        hl.setContentsMargins(12, 0, 16, 0)
        hl.setSpacing(8)

        back = _GlyphButton("back", "Back to quick menu")
        back.clicked.connect(self.hide_panel)
        title_col = QVBoxLayout()
        title_col.setSpacing(2)
        title_col.setAlignment(Qt.AlignmentFlag.AlignVCenter)
        title = QLabel("Gallery")
        title.setStyleSheet(f"color: {T.TEXT}; background: transparent; {T.css_font(17, 600)}")
        self._count_lbl = QLabel("")
        self._count_lbl.setStyleSheet(
            f"color: {T.TEXT_DIM}; background: transparent; {T.css_font(12, mono=True)}")
        title_col.addWidget(title)
        title_col.addWidget(self._count_lbl)
        close = _GlyphButton("close", "Close")
        close.clicked.connect(self.hide_panel)

        hl.addWidget(back)
        hl.addLayout(title_col, 1)
        hl.addWidget(close)
        root.addWidget(hdr)

        # ── Search, game chips, sort ────────────────────────────────
        self._filter_bar = QWidget()
        _solid_bg(self._filter_bar)
        fl = QVBoxLayout(self._filter_bar)
        fl.setContentsMargins(_PAD, 0, _PAD, 14)
        fl.setSpacing(12)

        self._search = QLineEdit()
        self._search.setPlaceholderText("Search by name or game")
        self._search.setAccessibleName("Search clips")
        self._search.setClearButtonEnabled(True)
        self._search.setFixedHeight(44)
        self._search.setStyleSheet(
            "QLineEdit { background: rgba(255,255,255,13); border: 1px solid rgba(255,255,255,20);"
            " border-radius: 12px; padding: 0 40px 0 38px;"
            f" color: {T.TEXT}; {T.css_font(14)}"
            f" selection-background-color: {T.LIME}; selection-color: {T.ON_LIME}; }}"
            " QLineEdit:focus { border-color: rgba(198,244,50,120); }")
        self._search.textChanged.connect(lambda _t: self._rebuild_grid(animate=True))
        _SearchGlyph(self._search)
        self._keycap = _Keycap(self._search)
        fl.addWidget(self._search)

        row = QHBoxLayout()
        row.setSpacing(8)
        self._chips_lay = QHBoxLayout()
        self._chips_lay.setSpacing(8)
        row.addLayout(self._chips_lay)
        row.addStretch(1)
        seg = QWidget()
        self._seg = seg
        seg.setObjectName("seg")
        seg.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        seg.setStyleSheet(
            "QWidget#seg { background: rgba(255,255,255,13); border-radius: 10px; }"
            " QPushButton { min-height: 26px; max-height: 26px; padding: 0 10px; border: none;"
            f" border-radius: 7px; background: transparent; color: {T.TEXT_DIM}; {T.css_font(12)} }}"
            f" QPushButton:hover {{ color: {T.TEXT}; }}"
            f" QPushButton:checked {{ background: rgba(255,255,255,31); color: {T.TEXT}; }}")
        sl = QHBoxLayout(seg)
        sl.setContentsMargins(3, 3, 3, 3)
        sl.setSpacing(0)
        self._sort_btns: list[QPushButton] = []
        for label, mode in _SORT_MODES:
            b = QPushButton(label)
            b.setCheckable(True)
            b.setAutoExclusive(True)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setChecked(mode == self._sort_mode)
            b.clicked.connect(lambda _c, m=mode: self._on_sort_mode(m))
            sl.addWidget(b)
            self._sort_btns.append(b)
        row.addWidget(seg)
        fl.addLayout(row)
        root.addWidget(self._filter_bar)
        self._chip_btns: list[QPushButton] = []

        # ── Storage quota card (only with gallery.quota_gb > 0) ──────
        self._storage_wrap = QWidget()
        _solid_bg(self._storage_wrap)
        sw = QVBoxLayout(self._storage_wrap)
        sw.setContentsMargins(_PAD, 0, _PAD, 14)
        sw.setSpacing(0)
        self._storage = _StorageCard(self._review_cleanup)
        sw.addWidget(self._storage)
        self._storage_wrap.hide()
        root.addWidget(self._storage_wrap)

        # ── Scroll area ──────────────────────────────────────────
        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        _solid_bg(self._scroll)
        _solid_bg(self._scroll.viewport())
        self._scroll.setStyleSheet("""
            QScrollArea, QAbstractScrollArea { border: none; }
            QScrollBar:vertical {
                background: transparent; width: 6px; border: none; margin: 4px 2px; }
            QScrollBar::handle:vertical {
                background: rgba(255,255,255,40); border-radius: 2px; min-height: 24px; }
            QScrollBar::handle:vertical:hover { background: rgba(255,255,255,70); }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
        """)

        self._content = QWidget()
        _solid_bg(self._content)
        self._content_lay = QVBoxLayout(self._content)
        self._content_lay.setContentsMargins(0, 4, 0, 16)
        self._content_lay.setSpacing(0)
        self._content_lay.addStretch()

        self._scroll.setWidget(self._content)
        root.addWidget(self._scroll, 1)

        hint = QLabel(
            f"<span style='color:{T.TEXT_2}'>\u2190 \u2192 \u2191 \u2193</span> move &nbsp;&nbsp;"
            f"<span style='color:{T.TEXT_2}'>Space</span> select &nbsp;&nbsp;"
            f"<span style='color:{T.TEXT_2}'>Shift</span> range &nbsp;&nbsp;"
            f"<span style='color:{T.TEXT_2}'>Enter</span> open &nbsp;&nbsp;"
            f"<span style='color:{T.TEXT_2}'>S</span> star &nbsp;&nbsp;"
            f"<span style='color:{T.TEXT_2}'>Del</span> to Recycle Bin")
        hint.setTextFormat(Qt.TextFormat.RichText)
        self._hint = hint
        hint.setFixedHeight(46)
        hint.setStyleSheet(
            f"color: {T.TEXT_FAINT}; background: {T.SIDEBAR}; border-top: 1px solid rgba(255,255,255,18);"
            f" padding: 0 {_PAD}px; {T.css_font(12)}")
        root.addWidget(hint)
        self._search.installEventFilter(self)

    # ── Public API ───────────────────────────────────────────────────────────

    def set_videos(self, videos: list[dict]) -> None:
        self._all_videos = list(videos)
        self._rebuild_filter()
        self._rebuild_grid()

    def update_pixmaps(self, videos: list[dict]) -> None:
        path_map = {v["path"]: v for v in videos}
        for grp in self._groups:
            grp.refresh_pixmaps(path_map)

    def set_preview_path(self, path: str | None) -> None:
        self._preview_path = path
        for grp in self._groups:
            grp.set_preview_path(path)

    def set_compress(self, path: str | None, pct: int) -> None:
        self._compress_path = path
        self._compress_pct  = pct
        for grp in self._groups:
            grp.set_compress(path, pct)

    def repaint_tiles(self) -> None:
        for grp in self._groups:
            grp.repaint_tiles()

    @property
    def stars(self) -> "_stars.StarStore":
        return self._stars

    def set_storage_policy(self, quota_gb, cleanup_days) -> None:
        """gallery.quota_gb / gallery.cleanup_days from the config.  A quota
        of 0 hides the storage card."""
        try:
            q = float(quota_gb or 0)
        except (TypeError, ValueError):
            q = 0.0
        try:
            d = int(cleanup_days)
        except (TypeError, ValueError):
            d = 30
        self._quota_gb = max(0.0, q)
        self._cleanup_days = max(1, d)
        self._refresh_storage()

    # ── Folder filter / sort ──────────────────────────────────────────────────

    @staticmethod
    def _chip_qss() -> str:
        # Built on demand: css_font() asks QFontDatabase, which only works once
        # a QApplication exists — and obsplay.py imports this module before that.
        return (
            "QPushButton { min-height: 30px; max-height: 30px; padding: 0 12px; border-radius: 15px;"
            " border: 1px solid rgba(255,255,255,26); background: transparent;"
            f" color: {T.TEXT_2}; {T.css_font(12)} }}"
            " QPushButton:hover { border-color: rgba(255,255,255,56); }"
            f" QPushButton:checked {{ background: {T.LIME}; border-color: {T.LIME};"
            f" color: {T.ON_LIME}; font-weight: 600; }}")

    def _rebuild_filter(self) -> None:
        counts: dict[str, int] = {}
        for v in self._all_videos:
            g = v.get("game", "")
            if g and not v.get("pending"):
                counts[g] = counts.get(g, 0) + 1
        # The busiest folders get a chip; the rest are a search away.
        games = sorted(counts, key=lambda g: -counts[g])[:3]
        if self._active_folder not in ("All", _STARRED) and self._active_folder not in counts:
            self._active_folder = "All"

        for b in self._chip_btns:
            # Out of the layout now, not when deleteLater runs: a star toggle
            # rebuilds the row again before the event loop gets a turn.
            self._chips_lay.removeWidget(b)
            b.hide()
            b.deleteLater()
        self._chip_btns.clear()
        finished = [v for v in self._all_videos if not v.get("pending")]
        total = len(finished)
        n_star = self._stars.count_in(v.get("path", "") for v in finished)
        if total:
            fm = QFontMetrics(T.font(12.5))

            def chip_w(text: str) -> int:
                return fm.horizontalAdvance(text) + 28 + 8

            def add_chip(value: str, text: str, tip: str) -> None:
                b = QPushButton(text)
                b.setToolTip(f"<span style='white-space:pre'>{html.escape(tip)}</span>")
                b.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
                b.setProperty("folder", value)
                b.setCheckable(True)
                b.setCursor(Qt.CursorShape.PointingHandCursor)
                b.setStyleSheet(self._chip_qss())
                b.setChecked(value == self._active_folder)
                b.clicked.connect(lambda _c, f=value: self._on_folder_changed(f))
                self._chips_lay.addWidget(b)
                self._chip_btns.append(b)

            star_text = f"Starred  {n_star}"
            # "Starred" always closes the row, so its width is reserved first
            room = (_WIDTH - 2 * _PAD - self._seg.sizeHint().width() - 16) - chip_w(star_text)
            used = 0
            for name, n in [("All", total)] + [(g, counts[g]) for g in games]:
                # "Minecraft 26.3 - Singleplayer" -> "Minecraft 26.3…"; the
                # full name is in the tooltip and the search finds it.
                label = fm.elidedText(name, Qt.TextElideMode.ElideRight, 78)
                text = f"{label}  {n}"
                width = chip_w(text)
                if name != "All" and used + width > room:
                    break                     # a chip that doesn't fit whole is left out
                used += width
                add_chip(name, text, name)
            add_chip(_STARRED, star_text, "Starred clips (S stars the selection)")
        self._filter_bar.setVisible(bool(self._all_videos))

        size = sum(int(v.get("size_bytes") or 0) for v in finished)
        self._count_lbl.setText(
            f"{total} clip{'s' if total != 1 else ''} · {_scanner.fmt_size(size)}" if total else "")
        self._refresh_storage()

    def _on_folder_changed(self, text: str) -> None:
        self._active_folder = text
        for b in self._chip_btns:
            b.setChecked(b.property("folder") == text)
        self._rebuild_grid(animate=True)

    def _on_sort_mode(self, mode: str) -> None:
        if mode != self._sort_mode:
            self._sort_mode = mode
            self._rebuild_grid(animate=True)

    def _filtered(self) -> list[dict]:
        vids = self._all_videos
        if self._active_folder == _STARRED:
            vids = [v for v in vids if not v.get("pending")
                    and self._stars.is_starred(v.get("path", ""))]
        elif self._active_folder != "All":
            vids = [v for v in vids if v.get("game", "") == self._active_folder]
        q = self._search.text().strip().lower()
        if q:
            vids = [v for v in vids if v.get("pending")
                    or q in (v.get("filename") or "").lower()
                    or q in (v.get("game") or "").lower()]
        return vids

    def _sorted(self, videos: list[dict]) -> list[dict]:
        mode = self._sort_mode
        if mode == "size":
            key = lambda v: (not v.get("pending"), -(v.get("size_bytes") or 0))
        elif mode == "duration":
            key = lambda v: (not v.get("pending"), -(v.get("duration_s") or 0.0))
        elif mode == "name":
            key = lambda v: (not v.get("pending"), (v.get("filename") or "").lower())
        else:
            key = lambda v: (not v.get("pending"), -(v.get("mtime") or 0.0))
        # An in-flight export always stays first: it is the thing the user is
        # currently waiting on, whatever the sort says.
        return sorted(videos, key=key)

    # ── Grid rebuild ──────────────────────────────────────────────────────────

    def _rebuild_grid(self, keep_scroll: bool = False, animate: bool = False) -> None:
        """animate: tiles enter staggered -- only for a filter/sort/search
        change the user just made.  Rescans and keep_scroll rebuilds (rename,
        delete) swap the grid in place."""
        bar = self._scroll.verticalScrollBar()
        offset = bar.value() if keep_scroll else 0
        animate = animate and not keep_scroll and self.isVisible()
        self._stop_entrance()

        for grp in self._groups:
            grp.deleteLater()
        self._groups.clear()
        while self._content_lay.count() > 1:
            item = self._content_lay.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

        videos = self._sorted(self._filtered())
        if not videos:
            searching = bool(self._search.text().strip())
            if searching:
                text = "Nothing matches that search."
            elif self._active_folder == _STARRED:
                text = "No starred clips yet. Press S on a clip to star it."
            else:
                text = "No recordings yet."
            lbl = QLabel(text)
            lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            lbl.setFixedHeight(96)
            lbl.setStyleSheet(
                f"color: {T.TEXT_FAINT}; background: transparent; {T.css_font(13)}")
            self._content_lay.insertWidget(0, lbl)
            self._focus_card = None
            self._sync_selection()
            self._update_pulse()
            if animate:
                self._start_entrance()
            return

        if self._sort_mode == "date":
            by_month: dict[str, list] = {}
            for v in videos:
                key = v["mtime_dt"].strftime("%B %Y")
                by_month.setdefault(key, []).append(v)
            batches = [(m.upper(), vids) for m, vids in by_month.items()]
        else:
            # Month headers only make sense on a chronological list.
            batches = [("", videos)]

        for label, vids in batches:
            grp = _TileGroup(label, vids, self._on_play, self._on_tile_changed,
                             self._on_card_select, self._stars, self._on_card_hover)
            grp.set_preview_path(self._preview_path)
            self._groups.append(grp)
            self._content_lay.insertWidget(self._content_lay.count() - 1, grp)

        # Re-apply compress state to freshly created tiles
        if self._compress_path:
            self.set_compress(self._compress_path, self._compress_pct)
        self._sync_selection()

        if keep_scroll and offset:
            QTimer.singleShot(0, lambda: bar.setValue(min(offset, bar.maximum())))
        if animate:
            self._start_entrance()

    # -- Motion ---------------------------------------------------------------

    def _stop_entrance(self) -> None:
        self._enter_gen += 1            # a queued _run_entrance becomes stale
        _settle(self._enter_anim)
        self._enter_anim = None

    def _start_entrance(self, delay: int = 0) -> None:
        """Hide the new tiles now (no flash of the final grid), pick the ones
        in view once the layout has settled, and stagger those in."""
        self._stop_entrance()
        for c in self._all_cards():
            c.set_enter(0.0)
        gen = self._enter_gen
        QTimer.singleShot(0, lambda: self._run_entrance(gen, delay))

    def _in_view_cards(self) -> list:
        # New groups are shown by a queued call and only then take space in
        # the layout; settle it explicitly before measuring.
        self._content_lay.activate()
        for g in self._groups:
            g.layout().activate()
            g._grid_lay.activate()
        # Everything that is on screen animates — a tall panel shows 20+
        # tiles, and animating only some of them read as "half loaded".
        # Tiles below the fold are simply there when scrolled to.
        vp = self._scroll.viewport()
        picked = []
        for c in self._all_cards():
            if len(picked) >= _ENTER_CAP:
                break
            y = c.mapTo(vp, QPoint(0, 0)).y()
            if y + c.height() > 0 and y < vp.height():
                picked.append(c)
        return picked

    def _run_entrance(self, gen: int, delay: int) -> None:
        if gen != self._enter_gen:
            return
        cards = self._all_cards()
        if not self.isVisible():
            for c in cards:
                c.set_enter(1.0)
            return
        if not cards:
            # Empty state: the message rises like the rest of the content
            items = [self._content_lay.itemAt(i).widget()
                     for i in range(self._content_lay.count())]
            labels = [w for w in items if isinstance(w, QLabel)]
            self._content_lay.activate()
            self._enter_anim = anim.rise(labels, dy=14, ms=_RISE_MS, delay=delay,
                                         stagger=0, easing=_EASE)
            return
        picked = self._in_view_cards()
        chosen = set(map(id, picked))
        for c in cards:
            if id(c) not in chosen:
                c.set_enter(1.0)        # out of view: just be there
        # Stagger by grid position: rows in sequence, a short ripple across
        # each row — one wave down the screen whatever the month grouping.
        vp = self._scroll.viewport()
        ys = sorted({c.mapTo(vp, QPoint(0, 0)).y() for c in picked})
        xs = sorted({c.mapTo(vp, QPoint(0, 0)).x() for c in picked})
        offsets = []
        for c in picked:
            pt = c.mapTo(vp, QPoint(0, 0))
            offsets.append(ys.index(pt.y()) * _ENTER_ROW_MS + xs.index(pt.x()) * _ENTER_COL_MS)
        total = delay + (max(offsets) if offsets else 0) + _ENTER_MS
        curve = QEasingCurve(_EASE)

        def step(p: float) -> None:
            t = p * total
            for i, c in enumerate(picked):
                if sip.isdeleted(c):
                    continue
                k = (t - delay - offsets[i]) / _ENTER_MS
                c.set_enter(0.0 if k <= 0 else 1.0 if k >= 1 else curve.valueForProgress(k))

        def settle() -> None:
            for c in picked:
                if not sip.isdeleted(c):
                    c.set_enter(1.0)

        handle = anim.tween(total, step, QEasingCurve.Type.Linear, settle)
        _stop = handle.stop

        def stop_and_settle() -> None:
            _stop()
            settle()
        handle.stop = stop_and_settle
        self._enter_anim = handle

    def _open_motion(self) -> None:
        """Panel opening: the search/filter block rises (.08 s), the tiles
        follow from .14 s."""
        _settle(self._rise_anim)
        self._rise_anim = None
        risers = [w for w in (self._filter_bar, self._storage_wrap) if w.isVisible()]
        if risers:
            self._rise_anim = anim.rise(risers, dy=14, ms=_RISE_MS,
                                        delay=80, stagger=60, easing=_EASE)
        self._start_entrance(delay=140)

    def _update_pulse(self) -> None:
        card = self._focus_card
        want = (self.isVisible() and card is not None and not sip.isdeleted(card)
                and card._focused)
        if want and not self._pulse.isActive():
            self._pulse.start()
        elif not want and self._pulse.isActive():
            self._pulse.stop()

    def _pulse_tick(self) -> None:
        card = self._focus_card
        if card is None or sip.isdeleted(card) or not card._focused or not self.isVisible():
            self._pulse.stop()
            return
        card.update()

    def _on_card_hover(self, card, on: bool) -> None:
        if on:
            self._hover_card = card
            if self.isVisible() and not self._motion.isActive():
                self._motion.start()
        elif card is self._hover_card:
            self._hover_card = None
            self._motion.stop()

    def _motion_tick(self) -> None:
        card = self._hover_card
        if (card is None or sip.isdeleted(card) or not card._hovered
                or not self.isVisible()):
            self._hover_card = None
            self._motion.stop()
            return
        card.update()

    def showEvent(self, e) -> None:
        super().showEvent(e)
        self._update_pulse()

    def hideEvent(self, e) -> None:
        super().hideEvent(e)
        self._pulse.stop()
        self._motion.stop()
        self._hover_card = None
        for card in self._all_cards():
            if not sip.isdeleted(card):
                card._end_preview(clear_frames=True)
        self._stop_entrance()
        _settle(self._rise_anim)
        self._rise_anim = None

    # ── Tile file operations ──────────────────────────────────────────────────

    def _on_tile_changed(self, action: str, video: dict,
                         new_path: str | None) -> str | None:
        """A tile deleted or renamed its file — drop/patch it locally so the
        stale tile is gone immediately, then let the owner rescan."""
        if action == "releasing":
            try:
                return self._on_changed(action, video, new_path)
            except Exception as exc:
                return str(exc)

        path = video.get("path", "")
        if action == "deleted":
            self._stars.forget(path)
            self._all_videos = [v for v in self._all_videos
                                if v.get("path") != path]
        elif action in ("renamed", "moved") and new_path:
            self._stars.rename(path, new_path)
            for v in self._all_videos:
                if v.get("path") == path:
                    v["path"]     = new_path
                    v["filename"] = os.path.basename(new_path)
                    break
        self._rebuild_grid(keep_scroll=True)
        self._refresh_storage()
        try:
            self._on_changed(action, video, new_path)
        except Exception as exc:
            print(f"[GalleryPanel] on_changed handler failed: {exc}")
        return None

    # ── Slide animation ───────────────────────────────────────────────────

    def show_panel(self) -> None:
        if self._visible_target:
            return
        self._visible_target = True
        self._autoclose_armed = False
        shown, hidden, h = self._positions()
        self.setFixedHeight(h)
        self.move(hidden)
        if not self.isVisible():
            self.show()
        if self._backdrop is not None:
            self._backdrop.show_on(self._get_screen().geometry())
        # Focus-loss autoclose arms once the slide-in has landed.
        self._slide(hidden, shown, on_done=self._arm_autoclose)
        self._open_motion()
        self.raise_()  # ensure panel sits above the backdrop
        self.activateWindow()
        self.setFocus()

    def _finish_hide(self) -> None:
        self.hide()
        self._on_close()

    def hide_panel(self) -> None:
        if not self._visible_target:
            return
        self._teardown()
        shown, hidden, _ = self._positions()
        self._slide(shown, hidden, on_done=self._finish_hide)

    def close_silent(self) -> None:
        """Hide without triggering the on_close callback (no quick menu reopen)."""
        if not self._visible_target:
            return
        self._teardown()
        shown, hidden, _ = self._positions()
        self._slide(shown, hidden, on_done=self.hide)

    def _teardown(self) -> None:
        """Shared shutdown for every close path: stop autoclose, drop the
        backdrop, and close linked companions (the video player) so the panel
        never leaves an orphaned window on screen."""
        self._visible_target  = False
        self._autoclose_armed = False
        self._focus_poll.stop()
        if self._active_sheet is not None:
            self._active_sheet.dismiss()
        self._modal_depth = 0
        if self._backdrop is not None:
            self._backdrop.dismiss()
        for w in self._linked_companions:
            if w is not None and w.isVisible():
                closer = getattr(w, "close_player", None)
                if callable(closer):
                    # Closing the overlay always takes the player with it, even
                    # mid-export: jobs keep running without the window (status
                    # capsule, gallery tile and a toast report them).  Only the
                    # *automatic* close on focus loss waits for a busy player.
                    closer(force=True)
                else:
                    w.hide()

    def _on_backdrop_click(self) -> None:
        """Clicks outside the panel dismiss the gallery entirely (no menu reopen)."""
        self.close_silent()

    def set_drag_active(self, active: bool) -> None:
        """Called by gallery thumbs during external DnD so the backdrop's
        screen-wide hit-test stops blocking drop targets, and so the
        focus-loss autoclose doesn't trigger mid-drag."""
        self._drag_active = active
        self._backdrop.set_passthrough(active)

    def set_modal_active(self, active: bool) -> None:
        """Same autoclose freeze as a drag, minus the backdrop passthrough —
        used while a context menu or a confirmation sheet is open.  Counted,
        because a menu can hand over to a sheet before it finishes closing."""
        self._modal_depth = max(0, self._modal_depth + (1 if active else -1))

    def _autoclose_suspended(self) -> bool:
        return self._drag_active or self._modal_depth > 0

    # ── Autoclose on focus loss (alt-tab, click outside, etc.) ─────────────

    def add_companion(self, win) -> None:
        """Windows that should keep the panel alive while focused
        (e.g. the video player opened from a card)."""
        self._companions.append(win)

    def add_linked_companion(self, win) -> None:
        """Like add_companion, but also gets closed when the panel closes."""
        self._companions.append(win)
        self._linked_companions.append(win)

    def _companion_active(self) -> bool:
        return any(w is not None and w.isVisible() and w.isActiveWindow()
                   for w in self._companions)

    def _any_companion_busy(self) -> bool:
        for w in self._companions:
            busy = getattr(w, "is_busy", None)
            if callable(busy) and busy():
                return True
        return False

    def _arm_autoclose(self) -> None:
        if self._visible_target:
            self.raise_()
            self.activateWindow()
            self._autoclose_armed = True
            self._focus_poll.start()

    def _poll_focus(self) -> None:
        if (self._visible_target and self._autoclose_armed
                and not self._autoclose_suspended()):
            if (not self.isActiveWindow()
                    and not self._companion_active()
                    and not self._any_companion_busy()):
                self.close_silent()

    def changeEvent(self, event) -> None:
        if (event.type() == QEvent.Type.WindowDeactivate
                and self._visible_target and self._autoclose_armed
                and not self._autoclose_suspended()
                and not self._companion_active()
                and not self._any_companion_busy()):
            self.close_silent()
        super().changeEvent(event)

    # ── Multi-selection ──────────────────────────────────────────────────────

    def _all_cards(self) -> list:
        return [c for g in self._groups for c in g._cards]

    def _card_for(self, path: str | None):
        if not path:
            return None
        return next((c for c in self._all_cards() if c._video.get("path") == path), None)

    def _on_card_select(self, card, mode: str) -> None:
        path = card._video.get("path", "")
        self._kb_focus = False
        if mode == "range" and self._anchor_path:
            cards = [c for c in self._all_cards() if not c._is_pending()]
            paths = [c._video.get("path") for c in cards]
            if self._anchor_path in paths and path in paths:
                i, j = sorted((paths.index(self._anchor_path), paths.index(path)))
                self._sel.update(paths[i:j + 1])
        else:
            if path in self._sel:
                self._sel.discard(path)
            else:
                self._sel.add(path)
            self._anchor_path = path
        self._focus_path = path
        self._sync_selection()

    def _clear_selection(self) -> None:
        self._sel.clear()
        self._anchor_path = None
        self._sync_selection()

    def _selected_videos(self) -> list[dict]:
        return [v for v in self._all_videos
                if v.get("path") in self._sel and not v.get("pending")]

    def _sync_selection(self) -> None:
        # Anything can hold the focus ring; only finished files can be selected
        self._sel &= {v.get("path") for v in self._all_videos if not v.get("pending")}
        if self._focus_path not in {v.get("path") for v in self._all_videos}:
            self._focus_path = None
        selecting = bool(self._sel)
        self._focus_card = None
        for c in self._all_cards():
            p = c._video.get("path")
            focused = self._kb_focus and p == self._focus_path
            c.set_selection_state(p in self._sel, focused, selecting)
            if focused:
                self._focus_card = c
        self._update_pulse()
        vids = self._selected_videos()
        if vids:
            self._bulk.set_summary(
                len(vids), sum(int(v.get("size_bytes") or 0) for v in vids),
                all_starred=all(self._stars.is_starred(v.get("path", "")) for v in vids),
                can_compress=any(v.get("kind", "video") == "video" for v in vids))
        self._bulk.place(bool(vids))

    # ── Bulk actions: star, compress, move, clean-up ─────────────────────────

    def _star_targets(self) -> list[dict]:
        vids = self._selected_videos()
        if not vids:
            card = self._card_for(self._focus_path)
            if card is not None and not card._is_pending():
                vids = [card._video]
        return vids

    def _star_selection(self) -> None:
        """Star every target; unstar them only when all already are."""
        vids = self._star_targets()
        if not vids:
            return
        paths = [v.get("path", "") for v in vids]
        all_on = all(self._stars.is_starred(p) for p in paths)
        self._stars.set_many(paths, not all_on)
        self._stars_changed()

    def _stars_changed(self) -> None:
        self._rebuild_filter()                 # Starred count, clean-up estimate
        if self._active_folder == _STARRED:
            self._rebuild_grid(keep_scroll=True)
        else:
            self.repaint_tiles()
            self._sync_selection()             # Star <-> Unstar label

    def _compress_selection(self) -> None:
        """Queue a Balanced compress per selected clip through the player's
        export queue (on_compress); frames and unfinished exports are skipped."""
        vids = [v for v in self._selected_videos() if v.get("kind", "video") == "video"]
        if not vids or self._on_compress is None:
            return
        for v in vids:
            try:
                self._on_compress(v)
            except Exception as exc:
                print(f"[Gallery] compress failed to queue: {exc}")
        self._clear_selection()

    def _pick_folder(self, start: str) -> str:
        # The dialog takes activation away from the panel: freeze autoclose
        # while it is up, exactly like a context menu or a sheet.
        _suspend_autoclose(self, True)
        try:
            folder = QFileDialog.getExistingDirectory(self, "Move to\u2026", start or "")
        finally:
            QTimer.singleShot(180, lambda: _suspend_autoclose(self, False))
        if self._visible_target:
            self.raise_()
            self.activateWindow()
        return folder or ""

    def _move_selection(self) -> None:
        vids = self._selected_videos()
        if not vids or self._moving:
            return
        folder = self._pick_folder(os.path.dirname(vids[0].get("path", "")))
        if not folder:
            return
        # Release on the Qt thread: the player may hold one of these files.
        ready, failed = [], []
        for v in vids:
            err = self._on_tile_changed("releasing", v, None)
            if err:
                failed.append(f"{v.get('filename') or os.path.basename(v.get('path', ''))}: {err}")
            else:
                ready.append(v)
        self._move_failed = failed
        if not ready:
            self._on_move_finished()
            return
        # A cross-volume move copies gigabytes — never on the UI thread.
        self._moving = True
        threading.Thread(target=self._move_worker, args=(ready, folder),
                         daemon=True, name="GalleryMove").start()

    def _move_worker(self, vids: list[dict], folder: str) -> None:
        for v in vids:
            ok, new, msg = fileops.move_file(v.get("path", ""), folder)
            self._move_bridge.moved.emit(v, new if ok else "", msg or "")
        self._move_bridge.finished.emit()

    def _on_file_moved(self, video: dict, new_path: str, msg: str) -> None:
        old = video.get("path", "")
        name = video.get("filename") or os.path.basename(old)
        if not new_path:
            self._move_failed.append(f"{name}: {msg or 'could not move'}")
            return
        if msg:
            self._move_failed.append(f"{name}: {msg}")
        if os.path.normcase(new_path) == os.path.normcase(old):
            return
        self._stars.rename(old, new_path)
        self._sel.discard(old)
        for v in self._all_videos:
            if v.get("path") == old:
                v["path"]     = new_path
                v["filename"] = os.path.basename(new_path)
                break
        try:
            # The owner patches its list and rescans; send the old path along.
            self._on_changed("moved", dict(video, path=old), new_path)
        except Exception as exc:
            print(f"[GalleryPanel] move notify failed: {exc}")

    def _on_move_finished(self) -> None:
        self._moving = False
        self._rebuild_filter()
        self._rebuild_grid(keep_scroll=True)
        failed, self._move_failed = self._move_failed, []
        if failed:
            listed = "\n".join(failed[:3]) + (f"\n…and {len(failed) - 3} more" if len(failed) > 3 else "")
            _ModalSheet(self, title=f"Could not move {len(failed)} file{'s' if len(failed) != 1 else ''}",
                        message=listed, ok_text="OK").present()

    def _cleanup_candidates(self) -> list[dict]:
        """Unstarred, finished clips older than gallery.cleanup_days."""
        cutoff = time.time() - self._cleanup_days * 86400
        return [v for v in self._all_videos
                if not v.get("pending")
                and float(v.get("mtime") or 0) < cutoff
                and not self._stars.is_starred(v.get("path", ""))]

    def _refresh_storage(self) -> None:
        if self._storage is None:
            return
        show = self._quota_gb > 0
        self._storage_wrap.setVisible(show)
        if not show:
            return
        used = sum(int(v.get("size_bytes") or 0) for v in self._all_videos if not v.get("pending"))
        frac = used / (self._quota_gb * 1024 ** 3)
        warn = frac >= _RING_WARN
        self._storage_pct = round(frac * 100)
        self._storage.ring.set_state(frac, warn)
        self._storage.set_warn(warn)
        self._storage.title.setText(
            f"{self._storage_pct}% of your {_quota_label(self._quota_gb)} quota")
        cands = self._cleanup_candidates()
        d = self._cleanup_days
        days = f"{d} day{'s' if d != 1 else ''}"
        if cands:
            free = sum(int(v.get("size_bytes") or 0) for v in cands)
            self._storage.sub.setText(
                f"Clean-up can free {_short_size(free)}: unstarred replays older than {days}.")
        else:
            self._storage.sub.setText(
                f"Nothing to clean up: no unstarred clips older than {days}.")
        self._storage.review.setVisible(bool(cands))

    def _review_cleanup(self) -> None:
        """Clean-up is always a review: list the candidates and ask.  Nothing
        is ever recycled without this confirmation."""
        vids = sorted(self._cleanup_candidates(), key=lambda v: float(v.get("mtime") or 0))
        if not vids:
            return
        n, d = len(vids), self._cleanup_days
        total = sum(int(v.get("size_bytes") or 0) for v in vids)
        def _line(v: dict) -> str:
            stem = os.path.splitext(v.get("filename") or os.path.basename(v.get("path", "")))[0]
            if len(stem) > 38:
                stem = stem[:37] + "…"
            return f"{stem}  ·  {_short_size(int(v.get('size_bytes') or 0))}"
        lines = [_line(v) for v in vids[:4]]
        if n > 4:
            lines.append(f"…and {n - 4} more")
        # Short lines: the sheet's label does not grow for word-wrapped text.
        msg = ("\n".join(lines)
               + f"\n\n{_short_size(total)} in unstarred clips older than"
               f" {d} day{'s' if d != 1 else ''}.\nStarred clips are never included.")
        confirm_delete_many(self, vids, self._on_tile_changed, on_done=self._sync_selection,
                            title=f"Clean up {n} clip{'s' if n != 1 else ''}?",
                            message=msg, ok_text=f"Move {n} to Recycle Bin")

    def _delete_selection(self) -> None:
        vids = self._selected_videos()
        if not vids:
            card = self._card_for(self._focus_path)
            if card is None or card._is_pending():
                return
            vids = [card._video]
        confirm_delete_many(self, vids, self._on_tile_changed, on_done=self._sync_selection)

    def resizeEvent(self, e) -> None:
        super().resizeEvent(e)
        if self._bulk is not None and self._bulk._shown:
            self._bulk.place(True)

    # ── Keyboard ─────────────────────────────────────────────────────────────

    def eventFilter(self, obj, event) -> bool:
        if self._search is not None and obj is self._search and event.type() == QEvent.Type.KeyPress:
            if event.key() in (Qt.Key.Key_Down, Qt.Key.Key_Escape):
                # Leave the search field for the grid
                self.setFocus()
                if event.key() == Qt.Key.Key_Down:
                    self._move_focus("first")
                return True
        return super().eventFilter(obj, event)

    def _move_focus(self, direction: str) -> None:
        cards = self._all_cards()
        if not cards:
            return
        cur = self._card_for(self._focus_path)
        if cur is None or direction == "first":
            target = cards[0]
        else:
            # Spatial move: tiles live in separate month grids, so neighbours
            # are found by position rather than by index arithmetic.
            here = cur.mapTo(self._content, QPoint(0, 0))
            best, best_d = None, None
            for c in cards:
                if c is cur:
                    continue
                pt = c.mapTo(self._content, QPoint(0, 0))
                dx, dy = pt.x() - here.x(), pt.y() - here.y()
                if direction == "left" and not (dy == 0 and dx < 0):
                    continue
                if direction == "right" and not (dy == 0 and dx > 0):
                    continue
                if direction == "up" and dy >= 0:
                    continue
                if direction == "down" and dy <= 0:
                    continue
                d = (abs(dy) * 4 + abs(dx)) if direction in ("up", "down") else abs(dx)
                if best_d is None or d < best_d:
                    best, best_d = c, d
            if best is None and direction in ("left", "right"):
                i = cards.index(cur) + (-1 if direction == "left" else 1)
                best = cards[i] if 0 <= i < len(cards) else None
            target = best or cur
        self._focus_path = target._video.get("path")
        self._kb_focus = True
        self._scroll.ensureWidgetVisible(target, 0, 60)
        self._sync_selection()

    def keyPressEvent(self, e) -> None:
        k, mods = e.key(), e.modifiers()
        moves = {Qt.Key.Key_Left: "left", Qt.Key.Key_Right: "right",
                 Qt.Key.Key_Up: "up", Qt.Key.Key_Down: "down"}
        if k in moves:
            prev = self._focus_path
            self._move_focus(moves[k])
            if mods & Qt.KeyboardModifier.ShiftModifier and self._focus_path:
                if self._anchor_path is None:
                    self._anchor_path = prev or self._focus_path
                card = self._card_for(self._focus_path)
                if card is not None and not card._is_pending():
                    self._on_card_select(card, "range")
                    self._kb_focus = True
                    self._sync_selection()
            return
        card = self._card_for(self._focus_path)
        if k == Qt.Key.Key_Space and card is not None and not card._is_pending():
            self._on_card_select(card, "toggle")
            self._kb_focus = True
            self._sync_selection()
        elif k in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and card is not None:
            card._open()
        elif k == Qt.Key.Key_Delete:
            self._delete_selection()
        elif k == Qt.Key.Key_S and not (mods & (Qt.KeyboardModifier.ControlModifier
                                                | Qt.KeyboardModifier.AltModifier)):
            self._star_selection()
        elif k == Qt.Key.Key_A and mods & Qt.KeyboardModifier.ControlModifier:
            self._sel = {c._video.get("path") for c in self._all_cards() if not c._is_pending()}
            self._sync_selection()
        elif k == Qt.Key.Key_Slash or (k == Qt.Key.Key_F and mods & Qt.KeyboardModifier.ControlModifier):
            self._search.setFocus()
            self._search.selectAll()
        elif k == Qt.Key.Key_Escape:
            if self._sel:
                self._clear_selection()
            else:
                self.hide_panel()
        else:
            super().keyPressEvent(e)
            return
        e.accept()

    def _slide(self, start: QPoint, end: QPoint, on_done=None) -> None:
        if self._anim:
            self._anim.stop()
        self._anim = anim.tween(
            _ANIM_MS, lambda p: self.move(anim.lerp_point(start, end, p)),
            QEasingCurve.Type.OutQuart if end.x() < start.x() else QEasingCurve.Type.InCubic,
            on_done)

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(_BG))
        p.drawRect(self.rect())
        p.end()
