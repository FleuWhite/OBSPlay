"""
Status Indicator module — subscribes to OBS events and drives IndicatorWidget.

Uses the same _Bridge (QObject + pyqtSignal) pattern as NotificationsModule
so that signal emission from the IPC thread is safe and the slot always runs
on the Qt main thread.
"""
from __future__ import annotations

from PyQt6.QtCore import QObject, pyqtSignal, Qt, QTimer

from core.config import Config
from core.event_bus import EventBus
from modules.status_indicator.indicator import IndicatorWidget, CompressIndicator


class _Bridge(QObject):
    """Lives on the Qt main thread; signal emission is thread-safe."""
    state_changed     = pyqtSignal(bool, bool, bool)  # replay, recording, paused
    compress_progress = pyqtSignal(int)
    compress_done     = pyqtSignal()


class StatusIndicatorModule:
    def __init__(self, config: Config, bus: EventBus):
        self._config = config
        self._bus    = bus
        self._widget: IndicatorWidget | None = None
        self._compress_widget: CompressIndicator | None = None
        self._subscriptions: list[tuple[str, callable]] = []
        self._bridge = _Bridge()

        # Current state (mutated from IPC thread, read on Qt thread via signal)
        self._replay_active    = False
        self._recording_active = False
        self._recording_paused = False

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self) -> None:
        cfg = self._config.get("status_indicator")
        if not cfg.get("enabled", True):
            return

        self._widget = IndicatorWidget(
            monitor     = cfg.get("monitor",   0),
            position    = cfg.get("position",  "top-right"),
            margin      = cfg.get("margin",    8),
            dot_size    = cfg.get("dot_size",  14),
            opacity_pct = cfg.get("opacity",   80),
        )
        self._compress_widget = CompressIndicator(
            monitor  = cfg.get("monitor",  0),
            position = cfg.get("position", "top-right"),
            margin   = cfg.get("margin",   8),
        )
        self._compress_widget.set_dots_height(self._widget.height())

        # Connect bridge signals → Qt-thread slots
        self._bridge.state_changed.connect(
            self._on_state_changed, Qt.ConnectionType.QueuedConnection)
        self._bridge.compress_progress.connect(self._on_compress_progress_qt)
        self._bridge.compress_done.connect(self._on_compress_done_qt)

        # Subscribe to EventBus events
        event_handlers = {
            "obs.replay_buffer_started": self._on_replay_started,
            "obs.replay_buffer_stopped": self._on_replay_stopped,
            "obs.recording_started":     self._on_recording_started,
            "obs.recording_stopped":     self._on_recording_stopped,
            "obs.recording_paused":      self._on_recording_paused,
            "obs.connected":             self._on_connected,
        }
        for event, handler in event_handlers.items():
            self._bus.subscribe(event, handler)
            self._subscriptions.append((event, handler))

        def _on_compress_progress(**kw):
            self._bridge.compress_progress.emit(kw.get("pct", 0))

        def _on_compress_done(**_kw):
            self._bridge.compress_done.emit()

        self._bus.subscribe("gallery.compress_progress", _on_compress_progress)
        self._bus.subscribe("gallery.compress_done",     _on_compress_done)
        self._bus.subscribe("gallery.trim_progress",     _on_compress_progress)
        self._bus.subscribe("gallery.trim_done",         _on_compress_done)
        self._subscriptions.append(("gallery.compress_progress", _on_compress_progress))
        self._subscriptions.append(("gallery.compress_done",     _on_compress_done))
        self._subscriptions.append(("gallery.trim_progress",     _on_compress_progress))
        self._subscriptions.append(("gallery.trim_done",         _on_compress_done))

        self._config.on_change(self._on_config_change)

    def stop(self) -> None:
        for event, handler in self._subscriptions:
            self._bus.unsubscribe(event, handler)
        self._subscriptions.clear()
        if self._widget is not None:
            QTimer.singleShot(0, self._widget.deleteLater)
            self._widget = None
        if self._compress_widget is not None:
            QTimer.singleShot(0, self._compress_widget.deleteLater)
            self._compress_widget = None

    # ------------------------------------------------------------------
    # EventBus handlers (called from IPC / background thread)
    # ------------------------------------------------------------------

    def _emit_state(self) -> None:
        """Thread-safe: pack current state into the signal."""
        self._bridge.state_changed.emit(
            self._replay_active,
            self._recording_active,
            self._recording_paused,
        )

    def _on_replay_started(self, **_kwargs) -> None:
        self._replay_active = True
        self._emit_state()

    def _on_replay_stopped(self, **_kwargs) -> None:
        self._replay_active = False
        self._emit_state()

    def _on_recording_started(self, **_kwargs) -> None:
        self._recording_active = True
        self._recording_paused = False
        self._emit_state()

    def _on_recording_stopped(self, **_kwargs) -> None:
        self._recording_active = False
        self._recording_paused = False
        self._emit_state()

    def _on_recording_paused(self, **_kwargs) -> None:
        self._recording_paused = True
        self._emit_state()

    def _on_connected(self, **_kwargs) -> None:
        # OBSWebSocket replays the current output state right after obs.connected,
        # so we just make sure the widget is in the correct initial state.
        self._emit_state()

    # ------------------------------------------------------------------
    # Qt-thread slot
    # ------------------------------------------------------------------

    def _on_state_changed(
        self,
        replay_active: bool,
        recording_active: bool,
        recording_paused: bool,
    ) -> None:
        if self._widget is not None:
            self._widget.set_state(replay_active, recording_active, recording_paused)

    def _on_compress_progress_qt(self, pct: int) -> None:
        if self._compress_widget is not None:
            if self._widget is not None:
                self._compress_widget.set_dots_height(self._widget.current_height())
            self._compress_widget.set_compress(pct)

    def _on_compress_done_qt(self) -> None:
        if self._compress_widget is not None:
            self._compress_widget.set_compress(None)

    # ------------------------------------------------------------------
    # Config change
    # ------------------------------------------------------------------

    def _on_config_change(self) -> None:
        if self._widget is None:
            return
        cfg = self._config.get("status_indicator")
        def _apply():
            if self._widget:
                self._widget.update_settings(
                    monitor     = cfg.get("monitor",  0),
                    position    = cfg.get("position", "top-right"),
                    margin      = cfg.get("margin",   8),
                    dot_size    = cfg.get("dot_size", 14),
                    opacity_pct = cfg.get("opacity",  80),
                )
            if self._compress_widget:
                self._compress_widget.update_settings(
                    monitor  = cfg.get("monitor",  0),
                    position = cfg.get("position", "top-right"),
                    margin   = cfg.get("margin",   8),
                )
        QTimer.singleShot(0, _apply)
