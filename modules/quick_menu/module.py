"""
QuickMenuModule — state tracking for the quick-access overlay.

Architecture:
- The global hotkey is owned by core.hotkeys.HotkeyManager; its callback fires
  on the hotkey pump thread and emits _Bridge.toggle_menu (thread-safe signal).
- OBS state events from EventBus (websocket thread) update internal state
  variables, then emit _Bridge.state_changed to push them to the Qt main thread.
- The QuickMenuWidget (Qt main thread) is driven entirely via signals.

Hotkey string format: "ctrl+shift+z", "ctrl+alt+f10", etc.
"""
from __future__ import annotations

import time

from PyQt6.QtCore import QObject, pyqtSignal, Qt, QTimer

from core.config import Config
from core.event_bus import EventBus
from modules.quick_menu.menu import QuickMenuWidget


# ---------------------------------------------------------------------------
# Thread-safe bridge
# ---------------------------------------------------------------------------

class _Bridge(QObject):
    toggle_menu   = pyqtSignal()
    replay_saved  = pyqtSignal()
    connected     = pyqtSignal(bool)
    # rec_active, rec_paused, rpl_active, rec_start (float|None), rec_accum (float),
    # rpl_start (float|None — None when the buffer predates our connection)
    state_changed = pyqtSignal(bool, bool, bool, object, float, object)


# ---------------------------------------------------------------------------
# QuickMenuModule
# ---------------------------------------------------------------------------

class QuickMenuModule:
    """
    Manages the QuickMenuWidget lifecycle, hotkey registration, and state.

    ``obs_client`` must expose a ``send_command(cmd: str)`` method; the
    obs-websocket client provides it.  ``hotkeys`` is a shared
    :class:`core.hotkeys.HotkeyManager` that owns the overlay's global binding.
    """

    def __init__(self, config: Config, bus: EventBus, obs_client, hotkeys=None,
                 on_open_settings=None):
        self._config     = config
        self._bus        = bus
        self._obs_client = obs_client
        self._hotkeys    = hotkeys
        self._on_open_settings = on_open_settings
        self._widget: QuickMenuWidget | None = None
        self._bridge     = _Bridge()
        self._subs: list[tuple[str, callable]] = []

        self._toggle_override = None   # callable set by GalleryModule

        # OBS state (mutated from IPC thread, consumed via signal on Qt thread)
        self._rec_active = False
        self._rec_paused = False
        self._rpl_active = False
        self._rec_start:  float | None = None
        self._rec_accum:  float = 0.0
        self._rpl_start:  float | None = None
        self._connected_at = 0.0

    # ------------------------------------------------------------------ lifecycle

    def start(self) -> None:
        cfg = self._config.get("quick_menu") or {}
        if not cfg.get("enabled", True):
            return

        monitor     = cfg.get("monitor", 0)
        hotkey_str  = cfg.get("hotkey", "ctrl+shift+z")

        self._widget = QuickMenuWidget(
            monitor              = monitor,
            on_toggle_recording  = lambda: self._obs_client.send_command("toggle_recording"),
            on_toggle_replay     = lambda: self._obs_client.send_command("toggle_replay_buffer"),
            on_save_replay       = lambda: self._obs_client.send_command("save_replay"),
            on_open_recordings   = lambda: self._obs_client.send_command("open_recordings"),
            on_open_settings     = self._on_open_settings,
        )
        self._widget.update_hotkey_hint(hotkey_str)
        self._apply_config_to_widget()

        self._bridge.toggle_menu.connect(
            self._on_toggle,
            Qt.ConnectionType.QueuedConnection,
        )
        self._bridge.state_changed.connect(
            self._apply_state,
            Qt.ConnectionType.QueuedConnection,
        )

        self._bridge.replay_saved.connect(
            self._on_replay_saved_qt,
            Qt.ConnectionType.QueuedConnection,
        )
        self._bridge.connected.connect(
            self._widget.set_connected,
            Qt.ConnectionType.QueuedConnection,
        )

        handlers = {
            "obs.recording_started":     self._on_rec_started,
            "obs.recording_stopped":     self._on_rec_stopped,
            "obs.recording_paused":      self._on_rec_paused,
            "obs.recording_unpaused":    self._on_rec_unpaused,
            "obs.replay_buffer_started": self._on_rpl_started,
            "obs.replay_buffer_stopped": self._on_rpl_stopped,
            "obs.replay_buffer_saved":   self._on_rpl_saved,
            "obs.connected":             self._on_connected,
            "obs.disconnected":          self._on_disconnected,
        }
        for ev, h in handlers.items():
            self._bus.subscribe(ev, h)
            self._subs.append((ev, h))

        self._config.on_change(self._on_config_change)

        if self._hotkeys is not None:
            self._hotkeys.bind(hotkey_str, self._bridge.toggle_menu.emit, "Quick Menu")

    def stop(self) -> None:
        for ev, h in self._subs:
            self._bus.unsubscribe(ev, h)
        self._subs.clear()
        if self._widget is not None:
            QTimer.singleShot(0, self._widget.deleteLater)
            self._widget = None

    # ------------------------------------------------------------------ EventBus handlers (websocket thread)

    def _emit_state(self) -> None:
        self._bridge.state_changed.emit(
            self._rec_active,
            self._rec_paused,
            self._rpl_active,
            self._rec_start,
            self._rec_accum,
            self._rpl_start,
        )

    def _on_rec_started(self, **_) -> None:
        self._rec_active = True
        self._rec_paused = False
        self._rec_start  = time.time()
        self._rec_accum  = 0.0
        self._emit_state()

    def _on_rec_stopped(self, **_) -> None:
        self._rec_active = False
        self._rec_paused = False
        self._rec_start  = None
        self._rec_accum  = 0.0
        self._emit_state()

    def _on_rec_paused(self, **_) -> None:
        if self._rec_start is not None:
            self._rec_accum += time.time() - self._rec_start
            self._rec_start  = None
        self._rec_paused = True
        self._emit_state()

    def _on_rec_unpaused(self, **_) -> None:
        self._rec_paused = False
        self._rec_start  = time.time()
        self._emit_state()

    def _on_rpl_started(self, **_) -> None:
        self._rpl_active = True
        # Right after connecting, OBS replays its current output state: a
        # buffer reported then was already running, for an unknown time.
        fresh = time.time() - self._connected_at > 3.0
        self._rpl_start = time.time() if fresh else None
        self._emit_state()

    def _on_rpl_stopped(self, **_) -> None:
        self._rpl_active = False
        self._rpl_start = None
        self._emit_state()

    def _on_rpl_saved(self, **_) -> None:
        self._bridge.replay_saved.emit()

    def _on_replay_saved_qt(self) -> None:
        if self._widget is not None:
            self._widget.notify_replay_saved()

    def _on_connected(self, **_) -> None:
        # OBSWebSocket replays the current output state right after obs.connected
        self._connected_at = time.time()
        self._bridge.connected.emit(True)
        self._emit_state()

    def _on_disconnected(self, **_) -> None:
        self._bridge.connected.emit(False)

    # ------------------------------------------------------------------ Qt-thread slot

    def _apply_state(
        self,
        rec_active: bool,
        rec_paused: bool,
        rpl_active: bool,
        rec_start,          # float | None (pyqtSignal object type)
        rec_accum:  float,
        rpl_start,          # float | None
    ) -> None:
        if self._widget is not None:
            self._widget.set_state(rec_active, rec_paused, rpl_active,
                                   rec_start, rec_accum, rpl_start)

    # ------------------------------------------------------------------ config change

    def set_toggle_override(self, fn) -> None:
        self._toggle_override = fn

    def _on_toggle(self) -> None:
        if self._toggle_override:
            self._toggle_override()
        elif self._widget:
            self._widget.toggle()

    def _apply_config_to_widget(self) -> None:
        if self._widget is None:
            return
        keys = self._config.get("hotkeys") or {}
        self._widget.set_action_hotkeys(keys.get("save_replay", "alt+f10"),
                                        keys.get("toggle_recording", "alt+f9"))
        recording = self._config.get("recording") or {}
        self._widget.set_replay_length(recording.get("replay_seconds", 300))

    def _on_config_change(self) -> None:
        if self._widget is None:
            return
        cfg = self._config.get("quick_menu") or {}
        monitor = cfg.get("monitor", 0)

        def apply() -> None:
            if self._widget:
                self._widget.update_monitor(monitor)
                self._apply_config_to_widget()
        QTimer.singleShot(0, apply)
