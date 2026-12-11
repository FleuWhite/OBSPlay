"""
Notifications module — subscribes to OBS events and shows notification pills.
"""
from __future__ import annotations

import os

from PyQt6.QtCore import QObject, pyqtSignal, Qt

from core.config import Config
from core.event_bus import EventBus
from modules.notifications.notification import NotificationStack, _LONG_DURATION_EVENTS


class _Bridge(QObject):
    """Lives in the Qt main thread; signal emission is thread-safe."""
    show = pyqtSignal(str, bool, str, str)  # event, long_duration, title, detail


def _file_detail(path: str) -> str:
    """'name.mp4 · 412 MB' — the size is skipped if the file already moved."""
    if not path:
        return ""
    name = os.path.basename(path)
    try:
        from modules.gallery.scanner import fmt_size
        return f"{name} · {fmt_size(os.path.getsize(path))}"
    except OSError:
        return name


class NotificationsModule:
    def __init__(self, config: Config, bus: EventBus, overlay=None):
        self._config = config
        self._bus = bus
        self._stack: NotificationStack | None = None
        self._subscriptions: list[tuple[str, callable]] = []
        self._bridge = _Bridge()

    def start(self) -> None:
        cfg = self._config.get("notifications")
        if not cfg.get("enabled", True):
            return

        self._stack = NotificationStack(
            monitor=cfg.get("monitor", 0),
            position=cfg.get("position", "top-right"),
            margin=cfg.get("margin", 20),
            display_ms=cfg.get("display_duration_ms", 3000),
            anim_ms=cfg.get("animation_duration_ms", 300),
            opacity=cfg.get("opacity", 90),
            font_size=cfg.get("font_size", 14),
        )

        # Connect signal to slot — always runs on Qt main thread
        self._bridge.show.connect(self._on_show, Qt.ConnectionType.QueuedConnection)

        events_cfg = cfg.get("events", {})
        event_map = {
            "obs.replay_buffer_started": "replay_buffer_started",
            "obs.replay_buffer_saved":   "replay_buffer_saved",
            "obs.replay_buffer_stopped": "replay_buffer_stopped",
            "obs.recording_started":     "recording_started",
            "obs.recording_stopped":     "recording_stopped",
            "obs.recording_paused":      "recording_paused",
            "obs.connected":             None,
            "obs.disconnected":          None,
            "obs.aac_switched":          "aac_switched",
            "obs.file_organized":        None,  # always show when SmartFolders fires it
            "obs.mic_restored":          None,
            "obs.mic_drifted":           None,
        }

        for obs_event, cfg_key in event_map.items():
            if cfg_key is None or events_cfg.get(cfg_key, True):
                handler = self._make_handler(obs_event)
                self._bus.subscribe(obs_event, handler)
                self._subscriptions.append((obs_event, handler))

        # Gallery compress done notification
        def _on_compress_done(**kw):
            if not kw.get("ok", True):
                return  # don't notify on failure
            self._bridge.show.emit("gallery.compress_done", False, "",
                                   kw.get("filename", ""))
        self._bus.subscribe("gallery.compress_done", _on_compress_done)
        self._subscriptions.append(("gallery.compress_done", _on_compress_done))

        # Gallery trim done notification
        def _on_trim_done(**kw):
            if not kw.get("ok", True):
                return
            self._bridge.show.emit("gallery.trim_done", False, "",
                                   kw.get("filename", ""))
        self._bus.subscribe("gallery.trim_done", _on_trim_done)
        self._subscriptions.append(("gallery.trim_done", _on_trim_done))

        # Frame grabbed from the player
        def _on_frame_saved(**kw):
            self._bridge.show.emit("gallery.frame_saved", False, "",
                                   kw.get("filename", ""))
        self._bus.subscribe("gallery.frame_saved", _on_frame_saved)
        self._subscriptions.append(("gallery.frame_saved", _on_frame_saved))

        self._config.on_change(self._on_config_change)

    def stop(self) -> None:
        for event, handler in self._subscriptions:
            self._bus.unsubscribe(event, handler)
        self._subscriptions.clear()

    def show_test(self) -> None:
        """A sample "Replay saved" toast for the settings window.

        Goes straight to the stack instead of through the bus, so nothing
        else (gallery, smart folders) mistakes it for a real save.
        """
        self._bridge.show.emit("obs.replay_buffer_saved", False, "",
                               "Test notification · this is where clips are announced")
        cfg = self._config.get("notifications")
        if cfg.get("sound_enabled", True):
            self._play_sound(cfg.get("sound_file", "assets/notify.wav"))

    def _make_handler(self, event: str):
        def handler(**kwargs):
            long = event in _LONG_DURATION_EVENTS
            label, sub = "", ""
            if event == "obs.aac_switched":
                exe = kwargs.get("exe", "")
                name = exe.rsplit(".", 1)[0] if "." in exe else exe
                label = f"App audio: {name}" if name else "App audio changed"
                sub = "Follows the focused app"
            elif event == "obs.file_organized":
                game = kwargs.get("game", "")
                label = f"Saved to {game}" if game else "File organized"
                sub = os.path.basename(kwargs.get("dest", "") or kwargs.get("path", "") or "")
            elif event == "obs.mic_restored":
                sub = kwargs.get("name", "")
            elif event == "obs.mic_drifted":
                pinned = kwargs.get("pinned", "")
                current = kwargs.get("current", "")
                sub = f"{pinned} offline · using {current}" if pinned else current
            elif event in ("obs.replay_buffer_saved", "obs.recording_stopped"):
                sub = _file_detail(kwargs.get("path", ""))
            elif event == "obs.disconnected":
                sub = "Reconnecting…"
            # Thread-safe: emit signal, slot runs on Qt main thread
            self._bridge.show.emit(event, long, label, sub)

            cfg = self._config.get("notifications")
            if cfg.get("sound_enabled", True) and event in ("obs.replay_buffer_saved", "obs.recording_stopped"):
                self._play_sound(cfg.get("sound_file", "assets/notify.wav"))

        return handler

    def _on_show(self, event: str, long: bool, label: str, sub: str) -> None:
        if self._stack:
            self._stack.show_notification(event, long, label=label, sub=sub)

    def _play_sound(self, path: str) -> None:
        if not os.path.isabs(path):
            base = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            path = os.path.join(base, path)
        if not os.path.exists(path):
            return
        try:
            import winsound
            winsound.PlaySound(path, winsound.SND_FILENAME | winsound.SND_ASYNC)
        except Exception:
            pass

    def _on_config_change(self) -> None:
        if self._stack is None:
            return
        cfg = self._config.get("notifications")
        from PyQt6.QtCore import QTimer
        QTimer.singleShot(0, lambda: self._stack and self._stack.update_settings(
            monitor=cfg.get("monitor", 0),
            position=cfg.get("position", "top-right"),
            margin=cfg.get("margin", 20),
            display_ms=cfg.get("display_duration_ms", 3000),
            anim_ms=cfg.get("animation_duration_ms", 300),
            opacity=cfg.get("opacity", 90),
            font_size=cfg.get("font_size", 14),
        ))
