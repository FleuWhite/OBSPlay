"""
OBSPlay — entry point.

Owns the whole experience: configures OBS if needed, keeps it running, connects
over obs-websocket, and drives the overlay modules.  Nothing else has to be
installed or configured by the user beyond OBS itself.

    python obsplay.py            normal run
    python obsplay.py --setup    force the first-run wizard again
    python obsplay.py --test     fire every notification, for visual checks
"""
from __future__ import annotations

import argparse
import os
import sys
import traceback

# Qt's FFmpeg media backend reliably exposes OBS's multiple audio tracks from
# MKV/MP4 (the default Windows Media Foundation backend does not). Must be set
# before QtMultimedia is imported. Falls back gracefully if unavailable.
os.environ.setdefault("QT_MEDIA_BACKEND", "ffmpeg")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from PyQt6.QtCore import QTimer                                  # noqa: E402
from PyQt6.QtWidgets import QApplication, QMessageBox            # noqa: E402

from core import (                                               # noqa: E402
    autostart, bootstrap, obs_launcher, obs_locator, paths, single_instance,
    track_names,
)
from core.config import Config                                   # noqa: E402
from core.event_bus import EventBus                              # noqa: E402
from core.hotkeys import HotkeyManager                           # noqa: E402
from core.obs_ws import OBSWebSocket                             # noqa: E402
from core.tray import TrayIcon                                   # noqa: E402
from core.version import APP_NAME, APP_VERSION, PUBLISHER         # noqa: E402
from core.updates import ReleaseInfo, UpdateService               # noqa: E402
from modules.app_audio.module import AppAudioModule              # noqa: E402
from modules.gallery.module import GalleryModule                 # noqa: E402
from modules.notifications.module import NotificationsModule     # noqa: E402
from modules.quick_menu.module import QuickMenuModule            # noqa: E402
from modules.smart_folders.module import SmartFoldersModule      # noqa: E402
from modules.status_indicator.module import StatusIndicatorModule  # noqa: E402
from ui.wizard import SetupWizard, profile_summary               # noqa: E402

_TEST_EVENTS = (
    "obs.connected", "obs.replay_buffer_started", "obs.replay_buffer_saved",
    "obs.replay_buffer_stopped", "obs.recording_started",
    "obs.recording_paused", "obs.recording_stopped",
)


class OBSPlayApp:
    """Wires the modules together and owns their lifetime."""

    def __init__(self, config: Config, bus: EventBus, connection: dict, first_run: bool) -> None:
        self._config = config
        self._bus = bus
        self._first_run = first_run
        self._provisioned = False

        self._ws = OBSWebSocket(
            bus, port=connection["port"], password=connection["password"]
        )
        self._hotkeys = HotkeyManager()
        self._tray = TrayIcon()
        self._modules: list = []
        self._stopped = False
        self._recording_active = False
        self._pending_release: ReleaseInfo | None = None
        self._downloaded_update = ""
        self._manual_update_check = False
        self._update_checking = False
        self._download_in_progress = False
        self._update_user_visible = False
        self._updates = UpdateService()
        self._updates.available.connect(self._on_update_available)
        self._updates.up_to_date.connect(self._on_updates_current)
        self._updates.failed.connect(self._on_update_failed)
        self._updates.download_progress.connect(self._on_update_progress)
        self._updates.downloaded.connect(self._on_update_downloaded)

    # ------------------------------------------------------------------ startup

    def start(self) -> None:
        self._build_tray_menu()

        notifications = NotificationsModule(self._config, self._bus)
        notifications.start()
        self._notifications = notifications

        status_indicator = StatusIndicatorModule(self._config, self._bus)
        status_indicator.start()

        quick_menu = QuickMenuModule(self._config, self._bus, self._ws, self._hotkeys,
                                     on_open_settings=self._open_settings)
        quick_menu.start()

        gallery = GalleryModule(self._config, self._bus)
        gallery.start(quick_menu)
        self._gallery = gallery

        smart_folders = SmartFoldersModule(self._config, self._bus)
        smart_folders.start()

        app_audio = AppAudioModule(self._config, self._bus, self._ws)
        app_audio.start()

        self._modules = [notifications, status_indicator, quick_menu,
                         gallery, smart_folders, app_audio]

        self._bind_action_hotkeys()
        self._hotkeys.start()

        self._bus.subscribe("obs.connected", lambda **_: self._set_tray_status("Connected"))
        self._bus.subscribe("obs.disconnected", lambda **_: self._set_tray_status("Waiting for OBS"))
        self._bus.subscribe("obs.recording_started", lambda **_: self._set_recording_active(True))
        self._bus.subscribe("obs.recording_stopped", lambda **_: self._set_recording_active(False))
        # Pin OBS's track routing to each saved clip so the editor can name
        # its audio lanes ("Discord", "Mic/Aux") even after the routing changes.
        for event in ("obs.replay_buffer_saved", "obs.recording_stopped"):
            self._bus.subscribe(
                event, lambda path="", **_: track_names.snapshot_async(self._ws, path))

        # Modules reload their settings from disk when this notices a change,
        # which is how the settings window applies edits without a restart.
        self._config_timer = QTimer()
        self._config_timer.timeout.connect(self._config.poll)
        self._config_timer.start(2000)

        self._ws.set_ready_callback(self._on_ws_ready)
        self._ws.start()

        self._update_timer = QTimer()
        self._update_timer.timeout.connect(lambda: self._check_for_updates(False))
        self._update_timer.start(24 * 60 * 60 * 1000)
        if self._updates.enabled:
            QTimer.singleShot(15_000, lambda: self._check_for_updates(False))
        else:
            self._tray.set_update_action("Updates unavailable in this build", False)

    def _bind_action_hotkeys(self) -> None:
        """ShadowPlay-style bindings, owned by us rather than by OBS.

        Registering them here means they keep working no matter which OBS
        profile is loaded, and OBS's own hotkey config is never touched.
        """
        cfg = self._config.get("hotkeys") or {}
        bindings = (
            (cfg.get("save_replay", "alt+f10"), "save_replay", "Save Replay"),
            (cfg.get("toggle_recording", "alt+f9"), "toggle_recording", "Toggle Recording"),
            (cfg.get("toggle_replay_buffer", ""), "toggle_replay_buffer", "Toggle Replay Buffer"),
        )
        for hotkey, command, name in bindings:
            if not hotkey:
                continue
            self._hotkeys.bind(hotkey, lambda c=command: self._ws.send_command(c), name)

    # ------------------------------------------------------------------ websocket ready

    def _on_ws_ready(self) -> None:
        """Runs on a worker thread after each connect; blocking requests are fine."""
        if not self._provisioned:
            self._provisioned = True
            try:
                bootstrap.ensure_scene_collection(self._ws, switch=self._first_run)
            except Exception as exc:                     # noqa: BLE001
                print(f"[OBSPlay] scene provisioning failed: {exc}")

        # OBS is the source of truth for where recordings land — the user may
        # have changed it in OBS directly.
        track_names.refresh(self._ws)

        directory = self._ws.record_directory()
        if directory and directory != self._config.get("gallery", "recordings_path"):
            self._config.set("gallery", "recordings_path", directory)
            self._config.save()
            self._gallery.refresh()

    # ------------------------------------------------------------------ tray

    def _build_tray_menu(self) -> None:
        autostart.repair_command_if_enabled()
        self._tray.set_handlers(
            on_settings=self._open_settings,
            on_open_recordings=lambda: self._ws.send_command("open_recordings"),
            on_restart_obs=self._restart_obs,
            on_update=lambda: self._on_update_action(),
            on_toggle_autostart=autostart.set_enabled,
            on_quit=self._quit,
            autostart_enabled=autostart.is_enabled(),
        )

    def _set_tray_status(self, status: str) -> None:
        QTimer.singleShot(0, lambda: self._tray.set_status(status))

    def _open_settings(self) -> None:
        from ui.settings_window import SettingsWindow
        SettingsWindow.show_singleton(
            self._config, self._ws, on_check_updates=lambda: self._check_for_updates(True),
            on_test_notification=self._notifications.show_test,
        )

    def _restart_obs(self) -> None:
        self._set_tray_status("Restarting OBS…")
        obs_launcher.restart()

    # ------------------------------------------------------------------ updates

    def _set_recording_active(self, active: bool) -> None:
        self._recording_active = active

    def _update_block_reason(self) -> str:
        if getattr(self, "_gallery", None) and self._gallery.is_busy():
            return "A clip export is still running. Finish or cancel it before updating."
        if self._recording_active:
            return "OBS is recording. Stop the recording before updating OBSPlay."
        return ""

    def _check_for_updates(self, manual: bool) -> None:
        if not self._updates.enabled:
            if manual:
                QMessageBox.information(
                    None, "OBSPlay updates",
                    "Automatic updates are not configured for this build.",
                )
            return
        if self._download_in_progress:
            if manual:
                QMessageBox.information(
                    None, "OBSPlay updates", "An update is already downloading."
                )
            return
        if self._update_checking:
            return
        self._update_checking = True
        self._manual_update_check = manual
        self._tray.set_update_action("Checking for updates…", False)
        self._updates.check_async()

    def _on_updates_current(self) -> None:
        self._update_checking = False
        self._tray.set_update_action("Check for updates…", True)
        if self._manual_update_check:
            QMessageBox.information(
                None, "OBSPlay updates", f"OBSPlay {APP_VERSION} is up to date."
            )
        self._manual_update_check = False

    def _on_update_failed(self, message: str) -> None:
        show_error = self._manual_update_check or self._update_user_visible
        self._update_checking = False
        self._download_in_progress = False
        self._update_user_visible = False
        self._tray.set_update_action("Check for updates…", True)
        if show_error:
            QMessageBox.warning(
                None, "Could not check for updates",
                f"Your current version is still safe to use.\n\n{message}",
            )
        else:
            print(f"[Updates] {message}")
        self._manual_update_check = False

    def _on_update_available(self, release: ReleaseInfo) -> None:
        self._update_checking = False
        self._pending_release = release
        self._tray.set_update_action(f"Install update {release.version}…", True)
        if self._manual_update_check:
            self._offer_update(release)
        else:
            self._tray.notify(
                "OBSPlay update available",
                f"Version {release.version} is ready. Open the tray menu to install it.",
            )
        self._manual_update_check = False

    def _on_update_action(self) -> None:
        if self._downloaded_update and self._pending_release:
            self._install_downloaded_update()
        elif self._pending_release:
            self._offer_update(self._pending_release)
        else:
            self._check_for_updates(True)

    def _offer_update(self, release: ReleaseInfo) -> None:
        reason = self._update_block_reason()
        if reason:
            QMessageBox.information(None, "Update ready", reason)
            return
        notes = release.notes or "This update contains improvements and bug fixes."
        answer = QMessageBox.question(
            None,
            f"Install OBSPlay {release.version}?",
            f"{notes}\n\nOBSPlay will restart. Your settings, OBS profile and clips will be kept.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._download_in_progress = True
        self._update_user_visible = True
        self._tray.set_update_action(f"Downloading {release.version}: 0%", False)
        self._updates.download_async(release)

    def _on_update_progress(self, percent: int) -> None:
        version = self._pending_release.version if self._pending_release else ""
        self._tray.set_update_action(f"Downloading {version}: {percent}%", False)

    def _on_update_downloaded(self, release: ReleaseInfo, path: str) -> None:
        self._download_in_progress = False
        self._update_user_visible = False
        self._pending_release = release
        self._downloaded_update = path
        reason = self._update_block_reason()
        if reason:
            self._tray.set_update_action(f"Install update {release.version}…", True)
            self._tray.notify("OBSPlay update downloaded", reason)
            return
        self._install_downloaded_update()

    def _install_downloaded_update(self) -> None:
        reason = self._update_block_reason()
        if reason:
            QMessageBox.information(None, "Cannot update yet", reason)
            return
        try:
            self._updates.launch_installer(self._downloaded_update)
        except Exception as exc:
            QMessageBox.warning(None, "Could not start the update", str(exc))
            return
        self._tray.set_update_action("Installing update…", False)
        # The copied updater helper is now waiting on this process handle. A
        # clean quit releases the global mutex before Inno Setup starts.
        QTimer.singleShot(100, self._quit)

    def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        for module in self._modules:
            try:
                module.stop()
            except Exception:
                pass
        self._hotkeys.stop()
        self._ws.stop()

    def _quit(self) -> None:
        self.stop()
        QApplication.quit()

    def notify(self, title: str, message: str) -> None:
        self._tray.notify(title, message)

    # ------------------------------------------------------------------ testing

    def fire_test_events(self) -> None:
        for index, event in enumerate(_TEST_EVENTS):
            QTimer.singleShot(500 + index * 1200, lambda e=event: self._bus.emit(e))


def _setup_logging() -> None:
    """Send print/traceback output to a log file when there is no console.

    Autostart runs the app under pythonw, which leaves stdout and stderr as
    None — without this, a crash at logon would leave nothing to look at.
    A normal terminal run keeps printing to the terminal.
    """
    if sys.stdout is not None and sys.stderr is not None:
        return
    try:
        log_file = paths.log_path()
        # Truncate rather than rotate: only the current session matters, and an
        # unbounded log on someone else's machine is its own bug.
        if os.path.exists(log_file) and os.path.getsize(log_file) > 2_000_000:
            os.remove(log_file)
        stream = open(log_file, "a", encoding="utf-8", buffering=1)
        sys.stdout = stream
        sys.stderr = stream
    except OSError:
        pass   # logging is a convenience, never a reason to fail startup


def _fatal(message: str) -> None:
    QMessageBox.critical(None, "OBSPlay", message)


def _exit_after_cancelled_setup(wizard) -> None:
    """Leave for good when the user closes the setup wizard.

    A plain ``return`` is not enough: the wizard's QThread can outlive the
    dialog, and a live non-daemon thread blocks interpreter shutdown.  The
    process then lingers with no window while still holding the single-instance
    mutex — after which every later launch exits silently and the app looks
    broken.  Hard-exit instead; there is nothing to flush but a line-buffered log.
    """
    worker = getattr(wizard, "_worker", None)
    if worker is not None:
        try:
            if worker.isRunning():
                worker.wait(3000)
        except Exception:
            pass
    sys.stdout.flush() if sys.stdout else None
    os._exit(0)


def main() -> int:
    parser = argparse.ArgumentParser(description="OBSPlay")
    parser.add_argument("--config", default=None, help="path to config.json")
    parser.add_argument("--setup", action="store_true", help="force the setup wizard")
    parser.add_argument("--test", action="store_true", help="fire test notifications")
    parser.add_argument("--version", action="version", version=f"%(prog)s {APP_VERSION}")
    args = parser.parse_args()

    _setup_logging()

    if not single_instance.acquire():
        return 0   # already running; the tray icon is the user's entry point

    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    app.setApplicationName(APP_NAME)
    app.setApplicationVersion(APP_VERSION)
    app.setOrganizationName(PUBLISHER)

    config = Config(args.config or paths.config_path())
    bus = EventBus()

    # A hand-picked OBS location has to be in place before anything reads OBS's
    # configuration tree, which detection is a prerequisite for.
    obs_locator.set_manual_path(config.get("core", "obs_path", "") or None)

    first_run = args.setup or bootstrap.needs_full_setup(config)
    summary = ""

    if not first_run:
        try:
            connection = bootstrap.ensure_running()
        except bootstrap.ObsNotFound:
            # OBS was moved or uninstalled since setup — fall back to the wizard
            # so the user can point at it again instead of hitting a dead end.
            first_run = True
        except bootstrap.SetupError as exc:
            _fatal(str(exc))
            return 1

    if first_run:
        wizard = SetupWizard()
        if wizard.exec() != int(SetupWizard.DialogCode.Accepted):
            _exit_after_cancelled_setup(wizard)
        info = wizard.result_info
        connection = {"port": info["port"], "password": info["password"]}
        config.set("core", "obs_profile_schema_version", bootstrap.SETUP_VERSION)
        if info.get("obs_path"):
            config.set("core", "obs_path", info["obs_path"])
        config.update("gallery", {"recordings_path": info["recordings_dir"]})
        config.save()
        summary = profile_summary(info)

    obsplay = OBSPlayApp(config, bus, connection, first_run)
    obsplay.start()

    if first_run:
        hotkey = (config.get("quick_menu") or {}).get("hotkey", "ctrl+shift+z")
        obsplay.notify(
            "OBSPlay is ready",
            f"{summary}\nPress {hotkey.upper()} to open the overlay.",
        )
    if args.test:
        obsplay.fire_test_events()

    try:
        return app.exec()
    finally:
        obsplay.stop()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except BaseException:
        traceback.print_exc()
        try:
            _fatal(
                "OBSPlay hit an unexpected error and has to close.\n\n"
                f"Details were written to:\n{paths.log_path()}"
            )
        except Exception:
            pass
        raise
