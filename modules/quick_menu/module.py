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

import threading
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
    audio_inputs  = pyqtSignal(list, dict)
    audio_mute    = pyqtSignal(str, bool)
    audio_volume  = pyqtSignal(str, float, float)
    audio_levels  = pyqtSignal(dict)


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

        # OBS state (mutated from the websocket thread, consumed via signal on Qt thread)
        self._rec_active = False
        self._rec_paused = False
        self._rpl_active = False
        self._rec_start:  float | None = None
        self._rec_accum:  float = 0.0
        self._rpl_start:  float | None = None
        self._connected_at = 0.0

        # Audio mixer + mic-drift guard state
        self._audio_lock = threading.Lock()
        self._audio_refreshing = False
        self._audio_requeue = False
        self._cached_inputs: list[dict] = []
        self._last_mic_restore_at = 0.0
        self._mic_offline_notified = False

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
        self._widget.set_audio_handlers(
            on_mute=self._on_audio_mute,
            on_volume=self._on_audio_volume,
            on_select_device=self._on_select_mic_device,
            on_toggle_pin=self._on_toggle_mic_pin,
            on_restore_mic=self._on_restore_mic,
        )
        self._widget.add_on_show(self._on_menu_shown)
        self._widget.add_on_hide(self._on_menu_hidden)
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
        self._bridge.audio_inputs.connect(
            self._widget.set_audio_inputs,
            Qt.ConnectionType.QueuedConnection,
        )
        self._bridge.audio_mute.connect(
            self._widget.update_audio_mute,
            Qt.ConnectionType.QueuedConnection,
        )
        self._bridge.audio_volume.connect(
            self._widget.update_audio_volume,
            Qt.ConnectionType.QueuedConnection,
        )
        self._bridge.audio_levels.connect(
            self._widget.update_audio_levels,
            Qt.ConnectionType.QueuedConnection,
        )

        handlers = {
            "obs.recording_started":      self._on_rec_started,
            "obs.recording_stopped":      self._on_rec_stopped,
            "obs.recording_paused":       self._on_rec_paused,
            "obs.recording_unpaused":     self._on_rec_unpaused,
            "obs.replay_buffer_started":  self._on_rpl_started,
            "obs.replay_buffer_stopped":  self._on_rpl_stopped,
            "obs.replay_buffer_saved":    self._on_rpl_saved,
            "obs.connected":              self._on_connected,
            "obs.disconnected":           self._on_disconnected,
            "obs.input_mute_changed":     self._on_input_mute_changed,
            "obs.input_volume_changed":   self._on_input_volume_changed,
            "obs.input_settings_changed": self._on_input_settings_changed,
            "obs.inputs_changed":         self._on_inputs_changed,
            "obs.volume_meters":          self._on_volume_meters,
        }
        for ev, h in handlers.items():
            self._bus.subscribe(ev, h)
            self._subs.append((ev, h))

        self._config.on_change(self._on_config_change)

        if self._hotkeys is not None:
            self._hotkeys.bind(hotkey_str, self._bridge.toggle_menu.emit, "Quick Menu")

    def stop(self) -> None:
        self._set_meters_enabled(False)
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
        self._schedule_audio_refresh()

    def _on_disconnected(self, **_) -> None:
        # OBS sends no *_stopped events when it exits or crashes; on reconnect
        # it replays only the outputs that are running.  Start from idle.
        self._rec_active = False
        self._rec_paused = False
        self._rpl_active = False
        self._rec_start  = None
        self._rec_accum  = 0.0
        self._rpl_start  = None
        self._bridge.connected.emit(False)
        self._emit_state()

    def _on_input_mute_changed(self, input_name: str = "", muted: bool = False, **_) -> None:
        if not input_name:
            return
        with self._audio_lock:
            for item in self._cached_inputs:
                if item.get("name") == input_name:
                    item["muted"] = bool(muted)
                    break
        self._bridge.audio_mute.emit(input_name, bool(muted))

    def _on_input_volume_changed(
        self,
        input_name: str = "",
        volume_mul: float = 1.0,
        volume_db: float = 0.0,
        **_,
    ) -> None:
        if not input_name:
            return
        with self._audio_lock:
            for item in self._cached_inputs:
                if item.get("name") == input_name:
                    item["volume_mul"] = float(volume_mul)
                    item["volume_db"] = float(volume_db)
                    break
        self._bridge.audio_volume.emit(input_name, float(volume_mul), float(volume_db))

    def _on_input_settings_changed(self, input_name: str = "", settings: dict | None = None, **_) -> None:
        if settings and "device_id" in settings:
            self._schedule_audio_refresh()
            return
        with self._audio_lock:
            is_known_mic = any(
                i.get("name") == input_name and i.get("is_mic")
                for i in self._cached_inputs
            )
        if is_known_mic:
            self._schedule_audio_refresh()

    def _on_inputs_changed(self, **_) -> None:
        self._schedule_audio_refresh()

    def _on_volume_meters(self, levels: dict | None = None, **_) -> None:
        if levels:
            self._bridge.audio_levels.emit(levels)

    def _set_meters_enabled(self, enabled: bool) -> None:
        self._obs_client.set_volume_meters_enabled(enabled)

    def _on_menu_shown(self) -> None:
        self._set_meters_enabled(True)
        self._schedule_audio_refresh()

    def _on_menu_hidden(self) -> None:
        self._set_meters_enabled(False)

    # ------------------------------------------------------------------ Audio mixer + mic guard

    def _audio_cfg(self) -> dict:
        return dict(self._config.get("audio") or {})

    def _schedule_audio_refresh(self, delay_s: float = 0.0) -> None:
        if self._obs_client is None or not self._obs_client.connected:
            return
        with self._audio_lock:
            if self._audio_refreshing:
                self._audio_requeue = True
                return
            self._audio_refreshing = True

        def _worker() -> None:
            try:
                if delay_s > 0:
                    time.sleep(delay_s)
                inputs = self._obs_client.audio_inputs() or []
                restored = self._check_mic_guard(inputs)
                with self._audio_lock:
                    self._cached_inputs = [dict(i) for i in inputs]
                self._bridge.audio_inputs.emit(inputs, self._audio_cfg())
                if restored:
                    # Confirm OBS accepted the device switch shortly after.
                    time.sleep(0.6)
                    confirmed = self._obs_client.audio_inputs() or []
                    with self._audio_lock:
                        self._cached_inputs = [dict(i) for i in confirmed]
                    self._bridge.audio_inputs.emit(confirmed, self._audio_cfg())
            except Exception as exc:
                print(f"[QuickMenu] audio refresh failed: {exc}")
            finally:
                with self._audio_lock:
                    self._audio_refreshing = False
                    requeue = self._audio_requeue
                    self._audio_requeue = False
                if requeue:
                    self._schedule_audio_refresh(delay_s=0.15)

        threading.Thread(target=_worker, daemon=True, name="AudioMixerSync").start()

    def _check_mic_guard(self, inputs: list[dict]) -> bool:
        """Detect when OBS switched away from the pinned microphone and
        auto-restore it if available (rate-limited to avoid loops)."""
        cfg = self._audio_cfg()
        pinned_id = cfg.get("pinned_mic_id", "")
        if not pinned_id:
            self._mic_offline_notified = False
            return False

        pinned_input = cfg.get("pinned_mic_input", "")
        pinned_name = cfg.get("pinned_mic_name", "") or pinned_id
        auto_restore = bool(cfg.get("auto_restore_mic", True))

        mics = [i for i in inputs if i.get("is_mic")]
        if not mics:
            return False
        if pinned_input:
            mic = next((m for m in mics if m["name"] == pinned_input), None)
            if mic is None:
                # The pinned input was renamed or removed in OBS.  Repointing
                # some other mic input at the pinned device every 5 s would
                # be worse than doing nothing; just say the pin is lost once.
                if not self._mic_offline_notified:
                    self._mic_offline_notified = True
                    self._bus.emit("obs.mic_drifted", pinned=pinned_name,
                                   current="input not found")
                return False
        else:
            mic = mics[0]
        if mic.get("device_id") == pinned_id:
            self._mic_offline_notified = False
            return False

        devices = mic.get("devices") or []
        available = next(
            (d for d in devices if d.get("id") == pinned_id and d.get("enabled", True)),
            None,
        )
        if available is not None and auto_restore:
            now = time.monotonic()
            if now - self._last_mic_restore_at >= 5.0:
                self._last_mic_restore_at = now
                self._mic_offline_notified = False
                self._obs_client.set_input_device(mic["name"], pinned_id)
                resolved = available.get("name") or pinned_name
                mic["device_id"] = pinned_id
                mic["device_name"] = resolved
                self._bus.emit("obs.mic_restored", name=resolved)
                return True
        elif available is None and not self._mic_offline_notified:
            self._mic_offline_notified = True
            self._bus.emit(
                "obs.mic_drifted",
                pinned=pinned_name,
                current=mic.get("device_name", "") or "Default",
            )
        return False

    def _on_audio_mute(self, input_name: str, muted: bool) -> None:
        self._obs_client.set_input_mute(input_name, muted)

    def _on_audio_volume(self, input_name: str, volume_mul: float) -> None:
        self._obs_client.set_input_volume(input_name, volume_mul)

    def _on_select_mic_device(self, input_name: str, device_id: str, device_name: str) -> None:
        self._obs_client.set_input_device(input_name, device_id)
        if device_id and device_id != "default":
            self._config.update("audio", {
                "pinned_mic_input": input_name,
                "pinned_mic_id": device_id,
                "pinned_mic_name": device_name or device_id,
            })
        else:
            self._config.update("audio", {
                "pinned_mic_input": "",
                "pinned_mic_id": "",
                "pinned_mic_name": "",
            })
        self._config.save()
        self._mic_offline_notified = False
        with self._audio_lock:
            for item in self._cached_inputs:
                if item.get("name") == input_name:
                    item["device_id"] = device_id
                    item["device_name"] = device_name or "Default"
            snap = [dict(i) for i in self._cached_inputs]
        if self._widget is not None:
            self._widget.set_audio_inputs(snap, self._audio_cfg())
        self._schedule_audio_refresh(delay_s=0.35)

    def _on_toggle_mic_pin(self, input_name: str, device_id: str, device_name: str) -> None:
        cfg = self._audio_cfg()
        if cfg.get("pinned_mic_id"):
            self._config.update("audio", {
                "pinned_mic_input": "",
                "pinned_mic_id": "",
                "pinned_mic_name": "",
            })
        else:
            self._config.update("audio", {
                "pinned_mic_input": input_name,
                "pinned_mic_id": device_id,
                "pinned_mic_name": device_name or device_id,
            })
        self._config.save()
        self._mic_offline_notified = False
        with self._audio_lock:
            snap = [dict(i) for i in self._cached_inputs]
        if self._widget is not None:
            self._widget.set_audio_inputs(snap, self._audio_cfg())

    def _on_restore_mic(self) -> None:
        cfg = self._audio_cfg()
        pinned_id = cfg.get("pinned_mic_id", "")
        if not pinned_id:
            return
        with self._audio_lock:
            mics = [i for i in self._cached_inputs if i.get("is_mic")]
        target_name = cfg.get("pinned_mic_input", "")
        if not target_name or not any(m["name"] == target_name for m in mics):
            target_name = mics[0]["name"] if mics else ""
        if not target_name:
            return
        self._obs_client.set_input_device(target_name, pinned_id)
        self._last_mic_restore_at = time.monotonic()
        self._schedule_audio_refresh(delay_s=0.35)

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
