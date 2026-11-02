"""Full-screen dimmer that sits behind the overlay panels.

Shared by the quick menu and the gallery so both open over the same dimmed
screen and both give the game its input back the moment they start closing.
"""
from __future__ import annotations

import ctypes

from PyQt6.QtCore import QEasingCurve, Qt

from ui import anim
from PyQt6.QtGui import QColor, QPainter
from PyQt6.QtWidgets import QWidget

IN_MS = 320
OUT_MS = 220
_DIM_MAX = 110          # alpha at full dim (≈ 43 %)

_GWL_EXSTYLE        = -20
_WS_EX_LAYERED      = 0x00080000
_WS_EX_TOOLWINDOW   = 0x00000080
_WS_EX_NOACTIVATE   = 0x08000000
_WS_EX_TRANSPARENT  = 0x00000020


class Backdrop(QWidget):
    """Full-screen window behind the panel: dims the game and eats clicks.

    Without WS_EX_TRANSPARENT the window intercepts WM_SETCURSOR for the
    entire screen, so Qt can show the arrow cursor everywhere while the menu
    is open — not just over the panel.  Even at zero dim it paints alpha 1
    (1/255): invisible, but non-zero keeps hit-testing alive.
    Clicking anywhere outside the panel closes the menu.
    """

    def __init__(self, on_click) -> None:
        super().__init__(None)
        self._on_click = on_click
        self._dim = 0.0
        self._anim = None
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
        self.fade_to(1.0, IN_MS)

    def dismiss(self) -> None:
        """Fade the dim out, then hide.  Click-through during the fade so the
        game gets its input back the moment the menu starts closing."""
        if not self.isVisible():
            return
        self.set_passthrough(True)
        self.fade_to(0.0, OUT_MS, on_done=self.hide)

    def fade_to(self, target: float, ms: int, on_done=None) -> None:
        if self._anim is not None:
            self._anim.stop()
        start = self._dim
        done = (lambda: self._dim <= 0.01 and on_done()) if on_done else None
        self._anim = anim.tween(ms, lambda p: self._set_dim(anim.lerp(start, target, p)),
                                QEasingCurve.Type.OutCubic, done)

    def _set_dim(self, v) -> None:
        self._dim = float(v)
        self.update()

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
        p.fillRect(self.rect(), QColor(4, 5, 7, 1 + int(self._dim * _DIM_MAX)))
        p.end()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._on_click()
