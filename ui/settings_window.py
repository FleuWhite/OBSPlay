"""
Settings window — the replacement for the OBS script's properties panel.

Overlay settings are written to config.json, which the running modules pick up
through the config poller.  Recording settings belong to OBS, so they go through
obs-websocket where possible (applied immediately) and fall back to a profile
file rewrite plus an OBS restart where not.
"""
from __future__ import annotations

import os

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QCheckBox, QComboBox, QFileDialog, QFormLayout, QGroupBox, QHBoxLayout,
    QLabel, QLineEdit, QPushButton, QSpinBox, QTabWidget, QVBoxLayout, QWidget,
)

from core import obs_launcher, obs_setup
from core.config import Config
from core.version import APP_VERSION, REPOSITORY_URL
from ui.theme import STYLESHEET

_POSITIONS = ("top-right", "top-left", "bottom-right", "bottom-left")

_QUALITIES = (("Balanced", "balanced"), ("High", "high"), ("Space saver", "small"))

_REPLAY_LENGTHS = ((30, "30 seconds"), (60, "1 minute"), (180, "3 minutes"),
                   (300, "5 minutes"), (600, "10 minutes"))


def _group(title: str) -> tuple[QGroupBox, QFormLayout]:
    box = QGroupBox(title)
    form = QFormLayout(box)
    form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
    form.setSpacing(9)
    return box, form


def _spin(minimum: int, maximum: int, value: int, suffix: str = "") -> QSpinBox:
    spin = QSpinBox()
    spin.setRange(minimum, maximum)
    spin.setValue(int(value))
    if suffix:
        spin.setSuffix(suffix)
    return spin


def _combo(options, current) -> QComboBox:
    """options: iterable of (value, label) or plain values."""
    combo = QComboBox()
    for option in options:
        value, label = option if isinstance(option, tuple) else (option, str(option))
        combo.addItem(label, value)
    index = combo.findData(current)
    combo.setCurrentIndex(index if index >= 0 else 0)
    return combo


class SettingsWindow(QWidget):
    """One instance at a time, raised rather than duplicated."""

    _instance: "SettingsWindow | None" = None

    @classmethod
    def show_singleton(cls, config: Config, ws, on_check_updates=None) -> "SettingsWindow":
        if cls._instance is None:
            cls._instance = cls(config, ws, on_check_updates=on_check_updates)
        elif on_check_updates is not None:
            cls._instance._on_check_updates = on_check_updates
        window = cls._instance
        window.show()
        window.raise_()
        window.activateWindow()
        return window

    def __init__(self, config: Config, ws, on_check_updates=None) -> None:
        super().__init__()
        self._config = config
        self._ws = ws
        self._on_check_updates = on_check_updates

        self.setWindowTitle("OBSPlay Settings")
        self.setObjectName("root")
        self.setStyleSheet(STYLESHEET)
        self.setMinimumSize(560, 620)

        self._build()

    # ------------------------------------------------------------------ layout

    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 18, 20, 16)
        root.setSpacing(12)

        tabs = QTabWidget()
        tabs.addTab(self._recording_tab(), "Recording")
        tabs.addTab(self._overlay_tab(), "Overlay")
        tabs.addTab(self._automation_tab(), "Automation")
        tabs.addTab(self._about_tab(), "About")
        root.addWidget(tabs, 1)

        self._status = QLabel("")
        self._status.setObjectName("hint")
        self._status.setWordWrap(True)
        root.addWidget(self._status)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        close_button = QPushButton("Close")
        close_button.clicked.connect(self.close)
        buttons.addWidget(close_button)
        save_button = QPushButton("Save")
        save_button.setObjectName("primary")
        save_button.clicked.connect(self._save)
        buttons.addWidget(save_button)
        root.addLayout(buttons)

    def _about_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setSpacing(12)

        title = QLabel("OBSPlay")
        title.setObjectName("title")
        layout.addWidget(title)
        layout.addWidget(QLabel(f"Version {APP_VERSION}"))

        description = QLabel(
            "Instant replay, recording overlay and clip gallery powered by OBS Studio."
        )
        description.setWordWrap(True)
        layout.addWidget(description)

        legal = QLabel(
            'OBSPlay is free software distributed under GPLv3. '
            f'<a href="{REPOSITORY_URL}">Source code and license</a>'
        )
        legal.setWordWrap(True)
        legal.setOpenExternalLinks(True)
        layout.addWidget(legal)

        check = QPushButton("Check for updates…")
        check.clicked.connect(self._check_updates)
        layout.addWidget(check)
        layout.addStretch(1)
        return page

    def _check_updates(self) -> None:
        if self._on_check_updates:
            self._on_check_updates()

    # --- Recording -----------------------------------------------------

    def _recording_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setSpacing(12)

        box, form = _group("Files")
        folder_row = QHBoxLayout()
        self._folder = QLineEdit(self._config.get("gallery", "recordings_path", "") or "")
        folder_row.addWidget(self._folder, 1)
        browse = QPushButton("Browse…")
        browse.clicked.connect(self._pick_folder)
        folder_row.addWidget(browse)
        wrapper = QWidget()
        wrapper.setLayout(folder_row)
        folder_row.setContentsMargins(0, 0, 0, 0)
        form.addRow("Save clips to", wrapper)
        layout.addWidget(box)

        recording = self._config.get("recording") or {}
        box, form = _group("Quality")
        self._quality = _combo(
            [(value, label) for label, value in _QUALITIES],
            recording.get("quality", obs_setup.DEFAULT_QUALITY),
        )
        form.addRow("Recording quality", self._quality)
        self._replay_length = _combo(_REPLAY_LENGTHS, recording.get("replay_seconds", 300))
        form.addRow("Instant replay length", self._replay_length)
        self._fps = _combo([(30, "30 fps"), (60, "60 fps"), (120, "120 fps")],
                           recording.get("fps", 60))
        form.addRow("Frame rate", self._fps)
        layout.addWidget(box)

        hint = QLabel(
            "Quality and frame rate are written to the OBSPlay profile in OBS. "
            "Changing them restarts OBS so the encoder picks them up."
        )
        hint.setObjectName("hint")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        layout.addStretch(1)
        return page

    # --- Overlay -------------------------------------------------------

    def _overlay_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setSpacing(12)

        notifications = self._config.get("notifications") or {}
        box, form = _group("Notifications")
        self._notif_enabled = QCheckBox()
        self._notif_enabled.setChecked(notifications.get("enabled", True))
        form.addRow("Enabled", self._notif_enabled)
        self._notif_position = _combo(_POSITIONS, notifications.get("position", "top-right"))
        form.addRow("Position", self._notif_position)
        self._notif_monitor = _spin(0, 15, notifications.get("monitor", 0))
        form.addRow("Monitor", self._notif_monitor)
        self._notif_margin = _spin(0, 200, notifications.get("margin", 20), " px")
        form.addRow("Margin", self._notif_margin)
        self._notif_duration = _spin(500, 10000, notifications.get("display_duration_ms", 3000), " ms")
        self._notif_duration.setSingleStep(100)
        form.addRow("Display time", self._notif_duration)
        self._notif_opacity = _spin(10, 100, notifications.get("opacity", 90), " %")
        form.addRow("Opacity", self._notif_opacity)
        self._notif_font = _spin(8, 32, notifications.get("font_size", 14), " px")
        form.addRow("Font size", self._notif_font)
        self._notif_sound = QCheckBox()
        self._notif_sound.setChecked(notifications.get("sound_enabled", True))
        form.addRow("Play a sound", self._notif_sound)
        layout.addWidget(box)

        indicator = self._config.get("status_indicator") or {}
        box, form = _group("Status indicator")
        self._si_enabled = QCheckBox()
        self._si_enabled.setChecked(indicator.get("enabled", True))
        form.addRow("Enabled", self._si_enabled)
        self._si_position = _combo(_POSITIONS, indicator.get("position", "top-right"))
        form.addRow("Position", self._si_position)
        self._si_monitor = _spin(0, 15, indicator.get("monitor", 0))
        form.addRow("Monitor", self._si_monitor)
        self._si_margin = _spin(0, 100, indicator.get("margin", 8), " px")
        form.addRow("Margin", self._si_margin)
        self._si_dot = _spin(6, 32, indicator.get("dot_size", 14), " px")
        form.addRow("Dot size", self._si_dot)
        self._si_opacity = _spin(10, 100, indicator.get("opacity", 80), " %")
        form.addRow("Opacity", self._si_opacity)
        layout.addWidget(box)

        quick_menu = self._config.get("quick_menu") or {}
        box, form = _group("Quick menu")
        self._qm_enabled = QCheckBox()
        self._qm_enabled.setChecked(quick_menu.get("enabled", True))
        form.addRow("Enabled", self._qm_enabled)
        self._qm_hotkey = QLineEdit(quick_menu.get("hotkey", "ctrl+shift+z"))
        form.addRow("Hotkey", self._qm_hotkey)
        self._qm_monitor = _spin(0, 15, quick_menu.get("monitor", 0))
        form.addRow("Monitor", self._qm_monitor)
        layout.addWidget(box)

        layout.addStretch(1)
        return page

    # --- Automation ----------------------------------------------------

    def _automation_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setSpacing(12)

        hotkeys = self._config.get("hotkeys") or {}
        box, form = _group("Hotkeys")
        self._hk_save = QLineEdit(hotkeys.get("save_replay", "alt+f10"))
        form.addRow("Save replay", self._hk_save)
        self._hk_record = QLineEdit(hotkeys.get("toggle_recording", "alt+f9"))
        form.addRow("Start/stop recording", self._hk_record)
        layout.addWidget(box)

        smart = self._config.get("smart_folders") or {}
        box, form = _group("Smart folders")
        self._sf_enabled = QCheckBox()
        self._sf_enabled.setChecked(smart.get("enabled", True))
        form.addRow("Sort clips by game", self._sf_enabled)
        self._sf_replays = QCheckBox()
        self._sf_replays.setChecked(smart.get("organize_replays", True))
        form.addRow("Sort saved replays too", self._sf_replays)
        layout.addWidget(box)

        app_audio = self._config.get("app_audio_capture") or {}
        box, form = _group("App audio capture")
        self._aac_enabled = QCheckBox()
        self._aac_enabled.setChecked(app_audio.get("enabled", False))
        form.addRow("Follow the focused app", self._aac_enabled)
        self._aac_track = _spin(1, 6, app_audio.get("track", 5))
        form.addRow("Audio track", self._aac_track)
        self._aac_debounce = _spin(3, 120, app_audio.get("debounce", 8), " s")
        form.addRow("Switch delay", self._aac_debounce)
        self._aac_source = QLineEdit(app_audio.get("source_name", "App Audio (Auto)"))
        form.addRow("Source name", self._aac_source)
        self._aac_notify = QCheckBox()
        self._aac_notify.setChecked(app_audio.get("notify", True))
        form.addRow("Notify on switch", self._aac_notify)
        layout.addWidget(box)

        hint = QLabel("Hotkey format: ctrl+shift+z, alt+f10, win+g …")
        hint.setObjectName("hint")
        layout.addWidget(hint)

        layout.addStretch(1)
        return page

    # ------------------------------------------------------------------ actions

    def _pick_folder(self) -> None:
        start = self._folder.text() or os.path.expanduser("~")
        chosen = QFileDialog.getExistingDirectory(self, "Choose where to save clips", start)
        if chosen:
            self._folder.setText(os.path.normpath(chosen))

    def _save(self) -> None:
        previous_recording = dict(self._config.get("recording") or {})
        folder = self._folder.text().strip()

        self._config.update("notifications", {
            "enabled": self._notif_enabled.isChecked(),
            "position": self._notif_position.currentData(),
            "monitor": self._notif_monitor.value(),
            "margin": self._notif_margin.value(),
            "display_duration_ms": self._notif_duration.value(),
            "opacity": self._notif_opacity.value(),
            "font_size": self._notif_font.value(),
            "sound_enabled": self._notif_sound.isChecked(),
        })
        self._config.update("status_indicator", {
            "enabled": self._si_enabled.isChecked(),
            "position": self._si_position.currentData(),
            "monitor": self._si_monitor.value(),
            "margin": self._si_margin.value(),
            "dot_size": self._si_dot.value(),
            "opacity": self._si_opacity.value(),
        })
        self._config.update("quick_menu", {
            "enabled": self._qm_enabled.isChecked(),
            "hotkey": self._qm_hotkey.text().strip() or "ctrl+shift+z",
            "monitor": self._qm_monitor.value(),
        })
        self._config.update("hotkeys", {
            "save_replay": self._hk_save.text().strip(),
            "toggle_recording": self._hk_record.text().strip(),
        })
        self._config.update("smart_folders", {
            "enabled": self._sf_enabled.isChecked(),
            "organize_replays": self._sf_replays.isChecked(),
        })
        self._config.update("app_audio_capture", {
            "enabled": self._aac_enabled.isChecked(),
            "track": self._aac_track.value(),
            "debounce": self._aac_debounce.value(),
            "source_name": self._aac_source.text().strip() or "App Audio (Auto)",
            "notify": self._aac_notify.isChecked(),
        })

        recording = {
            "quality": self._quality.currentData(),
            "replay_seconds": self._replay_length.currentData(),
            "fps": self._fps.currentData(),
        }
        self._config.update("recording", recording)
        self._config.update("gallery", {"recordings_path": folder})
        self._config.save()

        self._apply_to_obs(folder, recording, previous_recording)

    def _apply_to_obs(self, folder: str, recording: dict, previous: dict) -> None:
        """Push recording settings into OBS, restarting it only when required."""
        messages: list[str] = []

        if folder and self._ws.connected:
            if self._ws.request("SetRecordDirectory", {"recordDirectory": folder}) is None:
                # Older obs-websocket has no SetRecordDirectory; the profile
                # rewrite below covers it instead.
                messages.append("recording folder will apply after OBS restarts")

        # Encoder settings live in the profile's encoder json, which OBS only
        # reads at startup — so any change here needs a restart to take effect.
        needs_restart = any(
            recording.get(key) != previous.get(key) for key in ("quality", "fps")
        )

        try:
            obs_setup.write_profile(
                recordings_dir=folder or obs_setup.profile_dir() or "",
                quality=recording["quality"],
                fps=recording["fps"],
                replay_seconds=recording["replay_seconds"],
            )
        except Exception as exc:                     # noqa: BLE001
            self._status.setText(f"Saved, but the OBS profile could not be updated: {exc}")
            return

        if needs_restart:
            obs_launcher.restart()
            messages.append("OBS restarted to apply the new quality settings")
        elif self._ws.connected:
            # Replay length can be applied live; the buffer just has to be
            # cycled for the new duration to take hold.
            self._ws.request("SetProfileParameter", {
                "parameterCategory": "AdvOut",
                "parameterName": "RecRBTime",
                "parameterValue": str(recording["replay_seconds"]),
            }, wait=False)

        self._status.setText("Saved. " + ("; ".join(messages) if messages else "Settings applied."))
