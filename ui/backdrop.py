"""Full-screen dimmer that sits behind the overlay panels.

Shared by the quick menu and the gallery so both open over the same dimmed
screen and both give the game its input back the moment they start closing.
"""
from __future__ import annotations

from PyQt6.QtCore import QEasingCurve, Qt
from PyQt6.QtGui import QColor, QPainter
from PyQt6.QtWidgets import QWidget

from core import winapi
from ui import anim

IN_MS = 320
OUT_MS = 220
_DIM_MAX = 110          # alpha at full dim (≈ 43 %)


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
        # LAYERED + TOOLWINDOW + NOACTIVATE — deliberately NO WS_EX_TRANSPARENT
        winapi.apply_window_exstyle(
            int(self.winId()),
            add_flags=(
                winapi.WS_EX_LAYERED
                | winapi.WS_EX_TOOLWINDOW
                | winapi.WS_EX_NOACTIVATE
            ),
            remove_flags=winapi.WS_EX_TRANSPARENT,
        )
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

        def _done() -> None:
            if on_done is not None and self._dim <= 0.01:
                on_done()

        self._anim = anim.tween(
            ms,
            lambda p: self._set_dim(anim.lerp(start, target, p)),
            QEasingCurve.Type.OutCubic,
            _done if on_done is not None else None,
        )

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
        winapi.apply_window_exstyle(
            int(self.winId()),
            add_flags=winapi.WS_EX_TRANSPARENT if on else 0,
            remove_flags=0 if on else winapi.WS_EX_TRANSPARENT,
        )

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(4, 5, 7, 1 + int(self._dim * _DIM_MAX)))
        p.end()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._on_click()
