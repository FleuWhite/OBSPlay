"""
GalleryPanel — full-height side panel.
Videos grouped by month when sorted by date, flat list for every other sort.
Folder filter + sort order via dropdowns. Grid wraps into rows automatically.
"""
from __future__ import annotations

import ctypes
import os
import subprocess
from typing import Callable

from PyQt6.QtCore import (
    Qt, QEvent, QPoint, QPropertyAnimation, QEasingCurve, QTimer, QRectF,
    pyqtSignal,
)
from PyQt6.QtGui import (
    QPainter, QColor, QBrush, QPen, QPainterPath, QPixmap,
    QFont, QPalette,
)
from PyQt6.QtWidgets import (
    QApplication, QComboBox, QGridLayout, QHBoxLayout, QLabel, QLineEdit,
    QMenu, QPushButton, QScrollArea, QVBoxLayout, QWidget,
)

from modules.gallery import scanner as _scanner
from modules.gallery import thumbnailer as _thumbnailer
from modules.gallery.dnd import drag_threshold, start_video_drag

_BG      = QColor(38, 38, 38)
_C_SEP   = QColor(255, 255, 255, 20)
_F       = "font-family: 'Segoe UI', sans-serif;"
_WIDTH   = 500
_ANIM_MS = 250
_THUMB_W = 140
_THUMB_H = 78
_LABEL_H = 22
_THUMB_GAP = 6
_COLS    = 3

# Hover preview
_HOVER_DELAY_MS = 400
_SCRUB_COUNT    = 8
_SCRUB_STEP_MS  = 450

_GWL_EXSTYLE       = -20
_WS_EX_LAYERED     = 0x00080000
_WS_EX_TOOLWINDOW  = 0x00000080
_WS_EX_NOACTIVATE  = 0x08000000
_WS_EX_TRANSPARENT = 0x00000020

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_SORT_MODES = (
    ("Newest",   "date"),
    ("Largest",  "size"),
    ("Longest",  "duration"),
    ("Name A-Z", "name"),
)


# ───────────────────────────── file operations ──────────────────────────────

_FO_DELETE          = 3
_FOF_SILENT         = 0x0004
_FOF_NOCONFIRMATION = 0x0010
_FOF_ALLOWUNDO      = 0x0040
_FOF_NOERRORUI      = 0x0400


class _SHFILEOPSTRUCTW(ctypes.Structure):
    # Natural alignment (56 bytes on x64). Forcing _pack_ = 1 shrinks it to 50
    # and SHFileOperationW then reads pFrom off a garbage offset — an access
    # violation, verified on this machine.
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
        rc = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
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


def _show_in_folder(path: str) -> None:
    # The overlay owns the foreground right now; explorer.exe can only raise
    # itself above it if we hand the privilege over first.
    try:
        ctypes.windll.user32.AllowSetForegroundWindow(0xFFFFFFFF)
    except Exception:
        pass
    try:
        if os.path.exists(path):
            subprocess.Popen(["explorer", "/select,", os.path.normpath(path)],
                             creationflags=_NO_WINDOW)
        else:
            folder = os.path.dirname(path)
            if os.path.isdir(folder):
                os.startfile(folder)
    except Exception:
        pass


# ───────────────────────── autoclose suspension ─────────────────────────────

def _suspend_autoclose(widget: QWidget, on: bool) -> None:
    """Freeze the host overlay's focus-loss autoclose while a menu or sheet
    is up — same escape hatch the drag code uses."""
    host = widget.window() if widget is not None else None
    if host is None:
        return
    setter = (getattr(host, "set_modal_active", None)
              or getattr(host, "set_drag_active", None))
    if callable(setter):
        try:
            setter(on)
        except Exception:
            pass


# ──────────────────────────────── painting ──────────────────────────────────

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
    fm = p.fontMetrics()
    tw = fm.horizontalAdvance(text)
    th = fm.height()
    w  = tw + 8
    if align_right is not None:
        x = align_right - w
    p.setBrush(QBrush(QColor(0, 0, 0, 160)))
    p.setPen(Qt.PenStyle.NoPen)
    p.drawRoundedRect(QRectF(x, y, w, th + 2), 3, 3)
    p.setPen(QPen(QColor(255, 255, 255, 230)))
    p.drawText(QRectF(x, y, w, th + 2), Qt.AlignmentFlag.AlignCenter, text)


class _Backdrop(QWidget):
    """Full-screen click-catcher so clicks outside the gallery panel close it.

    alpha=1 keeps the window non-zero (hit-testable) but visually invisible.
    WS_EX_TRANSPARENT is toggled at runtime via set_passthrough() so external
    drag operations can hit-test through to real drop targets.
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
            ex |= _WS_EX_LAYERED | _WS_EX_TOOLWINDOW | _WS_EX_NOACTIVATE
            ex &= ~_WS_EX_TRANSPARENT
            u.SetWindowLongW(hwnd, _GWL_EXSTYLE, ex)
        except Exception:
            pass

    def set_passthrough(self, on: bool) -> None:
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
        p.fillRect(self.rect(), QColor(0, 0, 0, 1))
        p.end()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._on_click()


def _solid_bg(widget: QWidget, color: QColor = _BG) -> None:
    widget.setAutoFillBackground(True)
    pal = widget.palette()
    pal.setColor(QPalette.ColorRole.Window, color)
    pal.setColor(QPalette.ColorRole.Base,   color)
    widget.setPalette(pal)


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
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

        self._card = QWidget(self)
        _solid_bg(self._card, QColor(48, 48, 48))
        lay = QVBoxLayout(self._card)
        lay.setContentsMargins(18, 16, 18, 14)
        lay.setSpacing(10)

        t = QLabel(title)
        t.setStyleSheet(
            f"color: rgba(255,255,255,225); font-size: 14px; font-weight: 600; "
            f"background: transparent; {_F}")
        lay.addWidget(t)

        if message:
            m = QLabel(message)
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
                QLineEdit:focus {{ border-color: rgba(76,175,80,150); }}
            """)
            self._edit.textChanged.connect(self._revalidate)
            self._edit.returnPressed.connect(self._accept)
            lay.addWidget(self._edit)

        self._err = QLabel("")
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
        cancel.setFixedHeight(28)
        cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        cancel.setStyleSheet(f"""
            QPushButton {{
                background: rgba(255,255,255,10);
                border: 1px solid rgba(255,255,255,22);
                border-radius: 4px; color: rgba(255,255,255,170);
                font-size: 12px; padding: 0 14px; {_F}
            }}
            QPushButton:hover {{ background: rgba(255,255,255,22);
                                 color: rgba(255,255,255,230); }}
        """)
        cancel.clicked.connect(self.dismiss)
        row.addWidget(cancel)

        accent = "244,90,80" if danger else "76,175,80"
        self._ok = QPushButton(ok_text)
        self._ok.setFixedHeight(28)
        self._ok.setCursor(Qt.CursorShape.PointingHandCursor)
        self._ok.setStyleSheet(f"""
            QPushButton {{
                background: rgba({accent},150);
                border: 1px solid rgba({accent},70);
                border-radius: 4px; color: rgba(255,255,255,235);
                font-size: 12px; font-weight: 600; padding: 0 14px; {_F}
            }}
            QPushButton:hover {{ background: rgba({accent},215); }}
            QPushButton:disabled {{ background: rgba({accent},55);
                                    color: rgba(255,255,255,80); }}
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
        self.show()
        self.raise_()
        if self._edit is not None:
            self._edit.setFocus()
            self._edit.selectAll()
        else:
            self.setFocus()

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
        self.hide()
        if self._suspended:
            self._suspended = False
            # Let the deactivate event that a closing popup may queue drain
            # first, otherwise the panel autocloses right behind the sheet.
            QTimer.singleShot(180, lambda: _suspend_autoclose(self._host, False))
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
        p.fillRect(self.rect(), QColor(0, 0, 0, 150))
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
                   on_changed: Callable | None = None) -> None:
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


def prompt_rename(widget: QWidget, video: dict,
                  on_changed: Callable | None = None) -> None:
    path = video.get("path", "") or ""
    stem, ext = os.path.splitext(os.path.basename(path))

    def _accept(text):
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

    _suspend_autoclose(widget, True)
    try:
        chosen = menu.exec(global_pos)
    finally:
        QTimer.singleShot(180, lambda: _suspend_autoclose(widget, False))

    if chosen is None:
        return
    if chosen is a_open and on_open:
        on_open(video)
    elif chosen is a_show:
        _show_in_folder(path)
    elif chosen is a_copy:
        cb = QApplication.clipboard()
        if cb:
            cb.setText(os.path.normpath(path))
    elif chosen is a_ren:
        prompt_rename(widget, video, on_changed)
    elif chosen is a_del:
        confirm_delete(widget, video, on_changed)


# ──────────────────────────────── thumbnail ─────────────────────────────────

class _ThumbCard(QWidget):
    # ffmpeg scrub frames arrive on a worker thread — bounce them onto Qt's.
    frames_arrived = pyqtSignal(str, object)

    def __init__(self, video: dict, on_play: Callable,
                 on_changed: Callable | None = None) -> None:
        super().__init__()
        self.setFixedSize(_THUMB_W, _THUMB_H + _LABEL_H)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        _solid_bg(self)
        self._video        = video
        self._on_play      = on_play
        self._on_changed   = on_changed
        self._hovered      = False
        self._compressing  = False
        self._compress_pct = -1
        self._press_pos: QPoint | None = None
        self._drag_started = False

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

    def set_compress(self, active: bool, pct: int) -> None:
        self._compressing  = active
        self._compress_pct = pct
        self.update()

    def _invalidate_scaled(self) -> None:
        self._scaled = None
        self._scaled_key = ()

    def resizeEvent(self, _) -> None:
        self._tw = max(1, self.width())
        self._th = max(1, self.height() - _LABEL_H)
        self._invalidate_scaled()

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
        fn = getattr(_thumbnailer, "request_scrub_frames", None)
        if not callable(fn):
            return                      # thumbnailer without scrub support yet
        self._request_path = path
        try:
            fn(path, _SCRUB_COUNT, self._deliver_frames)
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
        good = [f for f in (frames or [])
                if isinstance(f, QPixmap) and not f.isNull()]
        if not good or path != (self._video or {}).get("path", ""):
            return
        self._frames = good
        self._frames_path = path
        if self._hovered:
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

    def _end_preview(self) -> None:
        self._hover_timer.stop()
        if self._scrub_timer.isActive():
            self._scrub_timer.stop()
            self._invalidate_scaled()

    def _preview_frame(self) -> QPixmap | None:
        if self._hovered and self._frames and self._scrub_timer.isActive():
            return self._frames[self._frame_i % len(self._frames)]
        return None

    # ── mouse ────────────────────────────────────────────────────────────────

    def enterEvent(self, _) -> None:
        self._hovered = True
        if self._previewable():
            self._hover_timer.start()
        self.update()

    def leaveEvent(self, _) -> None:
        self._hovered = False
        self._end_preview()
        self.update()

    def mousePressEvent(self, e) -> None:
        if e.button() == Qt.MouseButton.LeftButton:
            self._press_pos = e.position().toPoint()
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
        self._hovered = False
        self._end_preview()
        self.update()

    def mouseReleaseEvent(self, e) -> None:
        if e.button() != Qt.MouseButton.LeftButton:
            return
        was_click = (self._press_pos is not None) and not self._drag_started
        self._press_pos = None
        if was_click and self._on_play and self._video:
            self._on_play(self._video)

    def contextMenuEvent(self, e) -> None:
        if not self._video or self._is_pending():
            e.ignore()
            return
        self._end_preview()
        self._hovered = False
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

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        tw, th = self._tw, self._th
        r_thumb = QRectF(0, 0, tw, th)
        clip = QPainterPath()
        clip.addRoundedRect(r_thumb, 4, 4)
        is_image = self._kind() == "image"

        src = self._preview_frame() or self._video.get("pixmap")
        if isinstance(src, QPixmap) and not src.isNull():
            scaled = self._scaled_for(src)
            sx = (scaled.width()  - tw) // 2
            sy = (scaled.height() - th) // 2
            p.setClipPath(clip)
            p.drawPixmap(-sx, -sy, scaled)
            p.setClipping(False)
        else:
            p.fillPath(clip, QColor(22, 22, 22))
            if is_image:
                gw, gh = 30.0, 24.0
                _draw_image_glyph(p, QRectF((tw - gw) / 2, (th - gh) / 2, gw, gh),
                                  alpha=70, width=1.4)

        font = QFont("Segoe UI", 8)
        font.setWeight(QFont.Weight.Medium)
        p.setFont(font)

        # Top-left: duration for clips, a photo badge for saved frames.
        if is_image:
            p.setBrush(QBrush(QColor(0, 0, 0, 160)))
            p.setPen(Qt.PenStyle.NoPen)
            p.drawRoundedRect(QRectF(4, 4, 24, 18), 3, 3)
            _draw_image_glyph(p, QRectF(8, 8, 16, 10))
        else:
            dur = self._video.get("duration_str", "")
            if dur:
                _draw_chip(p, 4, 4, dur)

        # Bottom-right: file size — opposite corner so it never fights the
        # duration chip.  A pending export has no meaningful size yet.
        if not self._is_pending():
            size_b = self._video.get("size_bytes") or 0
            if size_b > 0:
                fm = p.fontMetrics()
                _draw_chip(p, 0, th - fm.height() - 6,
                           _scanner.fmt_size(size_b), align_right=tw - 4)

        if self._hovered:
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(QColor(255, 255, 255, 90), 1.5))
            p.drawRoundedRect(r_thumb.adjusted(1, 1, -1, -1), 4, 4)

        # Compress progress arc overlay
        if self._compressing:
            from modules.quick_menu.menu import _draw_compress_arc
            _draw_compress_arc(p, tw, th, self._compress_pct)

        fname = self._video.get("filename", "")
        if fname:
            p.setPen(QPen(QColor(255, 255, 255, 110)))
            f2 = QFont("Segoe UI", 9)
            p.setFont(f2)
            elided = p.fontMetrics().elidedText(
                fname, Qt.TextElideMode.ElideRight, tw)
            p.drawText(QRectF(0, th + 3, tw, 18),
                       Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                       elided)
        p.end()


class _TileGroup(QWidget):
    """A grid of tiles under an optional header (month name, or none when the
    list is sorted by something other than date)."""

    def __init__(self, label: str, videos: list[dict], on_play: Callable,
                 on_changed: Callable | None = None) -> None:
        super().__init__()
        _solid_bg(self)
        self._cards: list[_ThumbCard] = []
        self._on_play    = on_play
        self._on_changed = on_changed

        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 6, 16, 8)
        lay.setSpacing(8)

        if label:
            hdr = QLabel(label)
            hdr.setStyleSheet(
                f"color: rgba(255,255,255,120); font-size: 10px; font-weight: 700; "
                f"letter-spacing: 1px; background: transparent; {_F}")
            lay.addWidget(hdr)

        self._grid_widget = QWidget()
        _solid_bg(self._grid_widget)
        self._grid_lay = QGridLayout(self._grid_widget)
        self._grid_lay.setContentsMargins(0, 0, 0, 0)
        self._grid_lay.setHorizontalSpacing(_THUMB_GAP)
        self._grid_lay.setVerticalSpacing(_THUMB_GAP)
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
            c = _ThumbCard(v, self._on_play, self._on_changed)
            self._cards.append(c)
            self._grid_lay.addWidget(c, i // _COLS, i % _COLS)

    def refresh_pixmaps(self, path_map: dict) -> None:
        for c in self._cards:
            v = path_map.get(c._video["path"])
            if v:
                c.set_video(v)

    def set_compress(self, path: str | None, pct: int) -> None:
        norm = os.path.normcase(os.path.normpath(path)) if path else None
        for c in self._cards:
            vp = os.path.normcase(os.path.normpath(c._video.get("path", "") or ""))
            c.set_compress(bool(norm and vp and norm == vp), pct)

    def repaint_tiles(self) -> None:
        for c in self._cards:
            c.update()


# Kept for anything still importing the old name.
_MonthGroup = _TileGroup


class GalleryPanel(QWidget):
    def __init__(self, monitor: int = 0, on_close=None, on_play=None,
                 on_changed=None) -> None:
        super().__init__(None)
        self._monitor        = monitor
        self._on_close       = on_close  or (lambda: None)
        self._on_play        = on_play   or (lambda v: None)
        self._on_changed     = on_changed or (lambda action, v, new_path: None)
        self._visible_target  = False
        self._anim: QPropertyAnimation | None = None
        self._all_videos:    list[dict] = []
        self._active_folder: str = "All"
        self._sort_mode:     str = "date"
        self._groups:        list[_TileGroup] = []
        self._compress_path: str | None = None
        self._compress_pct:  int = -1
        self._drag_active:   bool = False
        self._modal_depth:   int = 0
        self._active_sheet:  _ModalSheet | None = None
        self._autoclose_armed: bool = False
        self._companions:    list = []   # keep panel alive when focused
        self._linked_companions: list = []  # also closed when panel closes
        self._backdrop = _Backdrop(self._on_backdrop_click)

        self._focus_poll = QTimer(self)
        self._focus_poll.setInterval(150)
        self._focus_poll.timeout.connect(self._poll_focus)

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setFixedWidth(_WIDTH)
        _solid_bg(self)
        self._build_ui()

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

    def _combo_style(self) -> str:
        return f"""
            QComboBox {{
                background: rgba(255,255,255,10);
                border: 1px solid rgba(255,255,255,28);
                border-radius: 6px;
                color: rgba(255,255,255,185);
                font-size: 12px;
                padding: 0px 28px 0px 10px;
                min-width: 80px;
                {_F}
            }}
            QComboBox:hover {{ border-color: rgba(255,255,255,55); }}
            QComboBox::drop-down {{ border: none; width: 24px; }}
            QComboBox::down-arrow {{
                image: none;
                border-left: 4px solid transparent;
                border-right: 4px solid transparent;
                border-top: 5px solid rgba(255,255,255,150);
                width: 0; height: 0;
                margin-right: 8px;
            }}
            QComboBox QAbstractItemView {{
                background: rgb(50, 50, 50);
                border: 1px solid rgba(255,255,255,28);
                color: rgba(255,255,255,185);
                selection-background-color: rgba(255,255,255,20);
                selection-color: rgba(255,255,255,220);
                font-size: 12px;
                outline: 0;
                {_F}
            }}
        """

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # ── Header ──────────────────────────────────────────────────
        hdr = QWidget()
        hdr.setFixedHeight(56)
        _solid_bg(hdr)
        hl = QHBoxLayout(hdr)
        hl.setContentsMargins(12, 0, 12, 0)

        back = QPushButton("←")
        back.setFixedSize(32, 32)
        back.setCursor(Qt.CursorShape.PointingHandCursor)
        back.setStyleSheet(f"""
            QPushButton {{ background: transparent; border: none;
                           color: rgba(255,255,255,160); font-size: 18px; {_F} }}
            QPushButton:hover {{ color: rgba(255,255,255,255); }}
        """)
        back.clicked.connect(self.hide_panel)

        title = QLabel("Gallery")
        title.setStyleSheet(
            f"color: rgba(255,255,255,220); font-size: 15px; font-weight: 600; "
            f"background: transparent; {_F}")

        close = QPushButton("✕")
        close.setFixedSize(32, 32)
        close.setCursor(Qt.CursorShape.PointingHandCursor)
        close.setStyleSheet(f"""
            QPushButton {{ background: transparent; border: none;
                           color: rgba(255,255,255,100); font-size: 12px; {_F} }}
            QPushButton:hover {{ color: rgba(255,255,255,220);
                                 background: rgba(255,255,255,18); border-radius: 4px; }}
        """)
        close.clicked.connect(self.hide_panel)

        hl.addWidget(back)
        hl.addSpacing(4)
        hl.addWidget(title)
        hl.addStretch()
        hl.addWidget(close)
        root.addWidget(hdr)

        # Divider
        div = QWidget()
        div.setFixedHeight(1)
        _solid_bg(div, QColor(255, 255, 255, 20))
        root.addWidget(div)

        # ── Folder filter + sort order ───────────────────────────────
        self._filter_bar = QWidget()
        _solid_bg(self._filter_bar)
        self._filter_bar.setFixedHeight(48)
        fl = QHBoxLayout(self._filter_bar)
        fl.setContentsMargins(16, 10, 16, 10)
        fl.setSpacing(8)

        self._folder_combo = QComboBox()
        self._folder_combo.setFixedHeight(28)
        self._folder_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToContents)
        self._folder_combo.setCursor(Qt.CursorShape.PointingHandCursor)
        self._folder_combo.setStyleSheet(self._combo_style())
        self._folder_combo.currentTextChanged.connect(self._on_folder_changed)
        fl.addWidget(self._folder_combo)

        self._sort_combo = QComboBox()
        self._sort_combo.setFixedHeight(28)
        self._sort_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToContents)
        self._sort_combo.setCursor(Qt.CursorShape.PointingHandCursor)
        self._sort_combo.setStyleSheet(self._combo_style())
        for label, mode in _SORT_MODES:
            self._sort_combo.addItem(label, mode)
        self._sort_combo.currentIndexChanged.connect(self._on_sort_changed)
        fl.addWidget(self._sort_combo)

        fl.addStretch()
        root.addWidget(self._filter_bar)

        # ── Scroll area ──────────────────────────────────────────
        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        _solid_bg(self._scroll)
        _solid_bg(self._scroll.viewport())
        self._scroll.setStyleSheet("""
            QScrollArea, QAbstractScrollArea { border: none; }
            QScrollBar:vertical {
                background: rgba(255,255,255,8); width: 4px; border: none; }
            QScrollBar::handle:vertical {
                background: rgba(255,255,255,45); border-radius: 2px; min-height: 20px; }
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

    # ── Public API ───────────────────────────────────────────────────────────

    def set_videos(self, videos: list[dict]) -> None:
        self._all_videos = list(videos)
        self._rebuild_filter()
        self._rebuild_grid()

    def update_pixmaps(self, videos: list[dict]) -> None:
        path_map = {v["path"]: v for v in videos}
        for grp in self._groups:
            grp.refresh_pixmaps(path_map)

    def set_compress(self, path: str | None, pct: int) -> None:
        self._compress_path = path
        self._compress_pct  = pct
        for grp in self._groups:
            grp.set_compress(path, pct)

    def repaint_tiles(self) -> None:
        for grp in self._groups:
            grp.repaint_tiles()

    # ── Folder filter / sort ──────────────────────────────────────────────────

    def _rebuild_filter(self) -> None:
        folders = sorted({v.get("game", "") for v in self._all_videos if v.get("game", "")})
        self._folder_combo.blockSignals(True)
        self._folder_combo.clear()
        self._folder_combo.addItem("All")
        for f in folders:
            self._folder_combo.addItem(f)
        idx = self._folder_combo.findText(self._active_folder)
        self._folder_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self._folder_combo.blockSignals(False)
        self._folder_combo.setVisible(len(folders) > 0)
        self._filter_bar.setVisible(bool(self._all_videos))

    def _on_folder_changed(self, text: str) -> None:
        self._active_folder = text
        self._rebuild_grid()

    def _on_sort_changed(self, index: int) -> None:
        mode = self._sort_combo.itemData(index)
        if mode:
            self._sort_mode = mode
            self._rebuild_grid()

    def _filtered(self) -> list[dict]:
        if self._active_folder == "All":
            return self._all_videos
        return [v for v in self._all_videos if v.get("game", "") == self._active_folder]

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

    def _rebuild_grid(self, keep_scroll: bool = False) -> None:
        bar = self._scroll.verticalScrollBar()
        offset = bar.value() if keep_scroll else 0

        for grp in self._groups:
            grp.deleteLater()
        self._groups.clear()
        while self._content_lay.count() > 1:
            item = self._content_lay.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

        videos = self._sorted(self._filtered())
        if not videos:
            lbl = QLabel("No recordings found.")
            lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            lbl.setFixedHeight(80)
            lbl.setStyleSheet(
                f"color: rgba(255,255,255,60); font-size: 13px; "
                f"background: transparent; {_F}")
            self._content_lay.insertWidget(0, lbl)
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
            grp = _TileGroup(label, vids, self._on_play, self._on_tile_changed)
            self._groups.append(grp)
            self._content_lay.insertWidget(self._content_lay.count() - 1, grp)

        # Re-apply compress state to freshly created tiles
        if self._compress_path:
            self.set_compress(self._compress_path, self._compress_pct)

        if keep_scroll and offset:
            QTimer.singleShot(0, lambda: bar.setValue(min(offset, bar.maximum())))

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
            self._all_videos = [v for v in self._all_videos
                                if v.get("path") != path]
        elif action == "renamed" and new_path:
            for v in self._all_videos:
                if v.get("path") == path:
                    v["path"]     = new_path
                    v["filename"] = os.path.basename(new_path)
                    break
        self._rebuild_grid(keep_scroll=True)
        try:
            self._on_changed(action, video, new_path)
        except Exception:
            pass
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
        self._backdrop.show_on(self._get_screen().geometry())
        self._slide(hidden, shown)
        self.raise_()  # ensure panel sits above the backdrop
        self.activateWindow()
        QTimer.singleShot(_ANIM_MS + 50, self._arm_autoclose)

    def hide_panel(self, force: bool = False) -> None:
        if not self._visible_target:
            return
        self._teardown(force)
        shown, hidden, _ = self._positions()
        self._slide(shown, hidden, on_done=lambda: (self.hide(), self._on_close()))

    def close_silent(self, force: bool = False) -> None:
        """Hide without triggering the on_close callback (no quick menu reopen)."""
        if not self._visible_target:
            return
        self._teardown(force)
        shown, hidden, _ = self._positions()
        self._slide(shown, hidden, on_done=self.hide)

    def _teardown(self, force: bool = False) -> None:
        """Shared shutdown for every close path: stop autoclose, drop the
        backdrop, and close linked companions (the video player) so the panel
        never leaves an orphaned window on screen."""
        self._visible_target  = False
        self._autoclose_armed = False
        self._focus_poll.stop()
        if self._active_sheet is not None:
            self._active_sheet.dismiss()
        self._modal_depth = 0
        self._backdrop.hide()
        for w in self._linked_companions:
            if w is not None and w.isVisible():
                closer = getattr(w, "close_player", None)
                if callable(closer):
                    closer(force=force)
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

    def _slide(self, start: QPoint, end: QPoint, on_done=None) -> None:
        if self._anim:
            self._anim.stop()
        a = QPropertyAnimation(self, b"pos")
        a.setDuration(_ANIM_MS)
        a.setStartValue(start)
        a.setEndValue(end)
        a.setEasingCurve(
            QEasingCurve.Type.OutCubic if end.x() < start.x()
            else QEasingCurve.Type.InCubic)
        if on_done:
            QTimer.singleShot(_ANIM_MS + 20, on_done)
        a.start()
        self._anim = a

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(_BG))
        p.drawRect(self.rect())
        p.end()
