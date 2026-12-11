from typing import Callable

from PyQt6.QtGui import QIcon, QPixmap, QPainter, QColor
from PyQt6.QtWidgets import QSystemTrayIcon, QMenu, QApplication
from PyQt6.QtCore import Qt

from core.version import APP_VERSION
from ui import tokens as T


def _make_tray_icon() -> QIcon:
    size = 16
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setBrush(QColor(T.LIME))
    painter.setPen(Qt.PenStyle.NoPen)
    painter.drawEllipse(1, 1, size - 2, size - 2)
    painter.end()
    return QIcon(pixmap)


class TrayIcon(QSystemTrayIcon):
    """The only always-visible piece of OBSPlay's UI."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._status_action = None
        self._autostart_action = None
        self.setIcon(_make_tray_icon())
        self.setToolTip("OBSPlay")
        self._build_menu()
        self.show()

    def _build_menu(self) -> None:
        menu = QMenu()

        title = menu.addAction(f"OBSPlay  {APP_VERSION}")
        title.setEnabled(False)

        self._status_action = menu.addAction("Status: Waiting for OBS")
        self._status_action.setEnabled(False)

        menu.addSeparator()

        self._settings_action = menu.addAction("Settings…")
        self._recordings_action = menu.addAction("Open recordings folder")
        self._restart_action = menu.addAction("Restart OBS")
        self._update_action = menu.addAction("Check for updates…")

        menu.addSeparator()

        self._autostart_action = menu.addAction("Start with Windows")
        self._autostart_action.setCheckable(True)

        menu.addSeparator()

        self._quit_action = menu.addAction("Quit")
        self._quit_action.triggered.connect(QApplication.quit)

        self._menu = menu
        self.setContextMenu(menu)

    def set_handlers(
        self,
        on_settings: Callable[[], None] | None = None,
        on_open_recordings: Callable[[], None] | None = None,
        on_restart_obs: Callable[[], None] | None = None,
        on_update: Callable[[], None] | None = None,
        on_toggle_autostart: Callable[[bool], None] | None = None,
        on_quit: Callable[[], None] | None = None,
        autostart_enabled: bool = False,
    ) -> None:
        if on_settings:
            self._settings_action.triggered.connect(lambda: on_settings())
            # Double-clicking the tray icon is the habit most people have.
            self.activated.connect(
                lambda reason: on_settings()
                if reason == QSystemTrayIcon.ActivationReason.DoubleClick else None
            )
        if on_open_recordings:
            self._recordings_action.triggered.connect(lambda: on_open_recordings())
        if on_restart_obs:
            self._restart_action.triggered.connect(lambda: on_restart_obs())
        if on_update:
            self._update_action.triggered.connect(lambda: on_update())

        self._autostart_action.setChecked(autostart_enabled)
        if on_toggle_autostart:
            self._autostart_action.toggled.connect(on_toggle_autostart)

        if on_quit:
            self._quit_action.triggered.disconnect()
            self._quit_action.triggered.connect(lambda: on_quit())

    def set_status(self, status: str) -> None:
        if self._status_action:
            self._status_action.setText(f"Status: {status}")
        self.setToolTip(f"OBSPlay — {status}")

    def notify(self, title: str, message: str) -> None:
        self.showMessage(title, message, self.icon(), 6000)

    def set_update_action(self, text: str, enabled: bool = True) -> None:
        self._update_action.setText(text)
        self._update_action.setEnabled(enabled)
