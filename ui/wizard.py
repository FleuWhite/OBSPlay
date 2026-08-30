"""
First-run wizard.

The whole point of OBSPlay's exe is that a friend can double-click it and be
recording, so this asks the smallest set of questions that cannot be guessed —
where clips go and how big they should be — then does everything else itself.

Setup runs on a worker thread: it closes OBS, rewrites configuration and starts
OBS again, which takes several seconds and must not freeze the window.
"""
from __future__ import annotations

import os

from PyQt6.QtCore import Qt, QThread, pyqtSignal
from PyQt6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QFileDialog, QHBoxLayout, QLabel,
    QLineEdit, QProgressBar, QPushButton, QVBoxLayout,
)

from core import autostart, bootstrap, obs_locator, obs_setup
from ui.theme import STYLESHEET

_QUALITY_CHOICES = (
    ("Balanced — good quality, sensible file size", "balanced"),
    ("High — best quality, largest files", "high"),
    ("Space saver — smallest files", "small"),
)

_REPLAY_CHOICES = (
    ("30 seconds", 30),
    ("1 minute", 60),
    ("3 minutes", 180),
    ("5 minutes", 300),
    ("10 minutes", 600),
)
_DEFAULT_REPLAY_INDEX = 3


class _SetupWorker(QThread):
    progress = pyqtSignal(str)
    finished_ok = pyqtSignal(dict)
    failed = pyqtSignal(str)

    def __init__(self, recordings_dir: str, quality: str, replay_seconds: int) -> None:
        super().__init__()
        self._recordings_dir = recordings_dir
        self._quality = quality
        self._replay_seconds = replay_seconds

    def run(self) -> None:
        try:
            result = bootstrap.run_full_setup(
                recordings_dir=self._recordings_dir,
                quality=self._quality,
                replay_seconds=self._replay_seconds,
                progress=self.progress.emit,
            )
        except bootstrap.SetupError as exc:
            self.failed.emit(str(exc))
        except Exception as exc:                     # noqa: BLE001 — surface anything
            self.failed.emit(f"Unexpected error: {exc}")
        else:
            self.finished_ok.emit(result)


class SetupWizard(QDialog):
    """Returns Accepted with ``result_info`` populated once OBS is configured."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("OBSPlay Setup")
        self.setStyleSheet(STYLESHEET)
        self.setMinimumWidth(520)
        self.setWindowFlag(Qt.WindowType.WindowContextHelpButtonHint, False)

        self.result_info: dict = {}
        self._worker: _SetupWorker | None = None
        self._found_obs = False

        self._build()
        self._detect_obs()

    # ------------------------------------------------------------------ layout

    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(28, 24, 28, 22)
        root.setSpacing(14)

        title = QLabel("OBSPlay")
        title.setObjectName("title")
        root.addWidget(title)

        subtitle = QLabel("Instant replays and recording for OBS — set up in one click.")
        subtitle.setObjectName("subtitle")
        subtitle.setWordWrap(True)
        root.addWidget(subtitle)

        self._obs_status = QLabel()
        self._obs_status.setWordWrap(True)
        root.addWidget(self._obs_status)

        # Only appears when automatic detection comes up empty — OBS can live on
        # another drive, inside a Steam library, or as a portable unzip.
        self._locate_button = QPushButton("Locate OBS…")
        self._locate_button.clicked.connect(self._locate_obs)
        self._locate_button.hide()
        root.addWidget(self._locate_button)

        root.addSpacing(4)

        # --- recordings folder ---
        root.addWidget(QLabel("Save clips to"))
        folder_row = QHBoxLayout()
        folder_row.setSpacing(8)
        self._folder_edit = QLineEdit(bootstrap.default_recordings_dir())
        folder_row.addWidget(self._folder_edit, 1)
        browse = QPushButton("Browse…")
        browse.clicked.connect(self._pick_folder)
        folder_row.addWidget(browse)
        root.addLayout(folder_row)

        # --- quality ---
        root.addWidget(QLabel("Recording quality"))
        self._quality_combo = QComboBox()
        for label, _ in _QUALITY_CHOICES:
            self._quality_combo.addItem(label)
        root.addWidget(self._quality_combo)

        # --- replay length ---
        root.addWidget(QLabel("Instant replay length"))
        self._replay_combo = QComboBox()
        for label, _ in _REPLAY_CHOICES:
            self._replay_combo.addItem(label)
        self._replay_combo.setCurrentIndex(_DEFAULT_REPLAY_INDEX)
        root.addWidget(self._replay_combo)

        self._autostart_check = QCheckBox("Start OBSPlay when Windows starts")
        self._autostart_check.setChecked(True)
        root.addWidget(self._autostart_check)

        note = QLabel(
            "OBSPlay creates its own OBS profile called “OBSPlay”, so any setup "
            "you already have is left untouched. OBS will restart once to apply it."
        )
        note.setObjectName("hint")
        note.setWordWrap(True)
        root.addWidget(note)

        # --- progress ---
        self._progress_label = QLabel("")
        self._progress_label.setObjectName("hint")
        self._progress_label.setWordWrap(True)
        self._progress_label.hide()
        root.addWidget(self._progress_label)

        self._progress_bar = QProgressBar()
        self._progress_bar.setRange(0, 0)   # indeterminate
        self._progress_bar.hide()
        root.addWidget(self._progress_bar)

        self._error_label = QLabel("")
        self._error_label.setObjectName("error")
        self._error_label.setWordWrap(True)
        self._error_label.hide()
        root.addWidget(self._error_label)

        root.addStretch(1)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self._cancel_button = QPushButton("Cancel")
        self._cancel_button.clicked.connect(self.reject)
        buttons.addWidget(self._cancel_button)
        self._start_button = QPushButton("Set up and start")
        self._start_button.setObjectName("primary")
        self._start_button.setDefault(True)
        self._start_button.clicked.connect(self._start_setup)
        buttons.addWidget(self._start_button)
        root.addLayout(buttons)

    # ------------------------------------------------------------------ detection

    def _detect_obs(self) -> None:
        obs_locator.invalidate_cache()
        try:
            version = bootstrap.check_obs()
        except bootstrap.SetupError as exc:
            self._set_status_style("error")
            self._obs_status.setText(str(exc))
            self._locate_button.show()
            self._start_button.setEnabled(False)
            self._found_obs = False
            return

        install = obs_locator.find_install_dir() or ""
        self._set_status_style("hint")
        self._obs_status.setText(
            f"Found OBS {version[0]}.{version[1]}.{version[2]}  ·  {install}"
        )
        self._locate_button.hide()
        self._start_button.setEnabled(True)
        self._found_obs = True

    def _set_status_style(self, name: str) -> None:
        self._obs_status.setObjectName(name)
        # Qt only re-evaluates stylesheet selectors after the object name
        # changes if the widget is explicitly re-polished.
        self._obs_status.style().unpolish(self._obs_status)
        self._obs_status.style().polish(self._obs_status)

    def _locate_obs(self) -> None:
        """Let the user point at obs64.exe when detection failed."""
        chosen, _ = QFileDialog.getOpenFileName(
            self, "Select obs64.exe", os.environ.get("ProgramFiles", "C:\\"),
            "OBS Studio (obs64.exe)",
        )
        if not chosen:
            return
        if not obs_locator.looks_like_install(chosen):
            self._show_error(
                "That does not look like an OBS installation. Pick obs64.exe from "
                "the OBS folder — usually bin\\64bit\\obs64.exe."
            )
            return
        self._error_label.hide()
        obs_locator.set_manual_path(chosen)
        self._detect_obs()

    def _pick_folder(self) -> None:
        start = self._folder_edit.text() or os.path.expanduser("~")
        chosen = QFileDialog.getExistingDirectory(self, "Choose where to save clips", start)
        if chosen:
            self._folder_edit.setText(os.path.normpath(chosen))

    # ------------------------------------------------------------------ running

    def _start_setup(self) -> None:
        folder = self._folder_edit.text().strip()
        if not folder:
            self._show_error("Choose a folder for your clips.")
            return
        try:
            os.makedirs(folder, exist_ok=True)
        except OSError as exc:
            self._show_error(f"Cannot use that folder: {exc}")
            return

        self._error_label.hide()
        self._set_inputs_enabled(False)
        self._progress_label.show()
        self._progress_bar.show()

        quality = _QUALITY_CHOICES[self._quality_combo.currentIndex()][1]
        replay_seconds = _REPLAY_CHOICES[self._replay_combo.currentIndex()][1]

        self._worker = _SetupWorker(folder, quality, replay_seconds)
        self._worker.progress.connect(self._progress_label.setText)
        self._worker.finished_ok.connect(self._on_success)
        self._worker.failed.connect(self._on_failure)
        self._worker.start()

    def _on_success(self, result: dict) -> None:
        autostart.set_enabled(self._autostart_check.isChecked())
        result["recordings_dir"] = self._folder_edit.text().strip()
        result["autostart"] = self._autostart_check.isChecked()
        # Remember a hand-picked location so later launches skip detection.
        result["obs_path"] = obs_locator.get_manual_path() or ""
        self.result_info = result
        self.accept()

    def _on_failure(self, message: str) -> None:
        self._progress_bar.hide()
        self._progress_label.hide()
        self._set_inputs_enabled(True)
        self._show_error(message)

    def _show_error(self, message: str) -> None:
        self._error_label.setText(message)
        self._error_label.show()

    def _set_inputs_enabled(self, enabled: bool) -> None:
        for widget in (self._folder_edit, self._quality_combo, self._replay_combo,
                       self._autostart_check, self._start_button):
            widget.setEnabled(enabled)

    # ------------------------------------------------------------------ teardown

    def reject(self) -> None:
        if self._worker is not None and self._worker.isRunning():
            return   # mid-setup: closing now would leave OBS half-configured
        super().reject()


def profile_summary(result: dict) -> str:
    """One-line description of what setup produced, for the completion notice."""
    profile = result.get("profile") or {}
    encoder = profile.get("encoder", "")
    friendly = {
        "obs_nvenc_h264_tex": "NVIDIA NVENC",
        "jim_nvenc": "NVIDIA NVENC",
        "h264_texture_amf": "AMD AMF",
        "obs_qsv11_v2": "Intel QuickSync",
        "obs_qsv11": "Intel QuickSync",
        "obs_x264": "CPU (x264)",
    }.get(encoder, encoder)
    width = profile.get("width", 0)
    height = profile.get("height", 0)
    fps = profile.get("fps", 60)
    if width and height:
        return f"{width}×{height} @ {fps} fps · {friendly}"
    return friendly or obs_setup.PROFILE_NAME
