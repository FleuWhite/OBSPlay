"""
Smart Folders — file away each recording under a folder named after the game.

Ported out of the OBS script.  The one real simplification: obs-websocket hands
us the output path directly in the RecordStateChanged / ReplayBufferSaved event,
so the old "scan the directory for the newest video file" guesswork is gone.

The game name is locked when recording *starts*, not when it stops — by the time
a clip is saved the player may well have alt-tabbed to a browser.
"""
from __future__ import annotations

import os
import threading
import unicodedata

from PyQt6.QtCore import QTimer

from core.config import Config
from core.event_bus import EventBus
from core.fileops import move_file
from core.winapi import get_foreground_app

# Executables that are never the game being recorded.
_EXE_BLOCKLIST = frozenset({
    "obs64.exe", "obs32.exe", "obs.exe",
    "obsplay.exe",
    "python.exe", "pythonw.exe", "python3.exe",
    "python3.11.exe", "python3.12.exe", "python3.13.exe",
    "explorer.exe", "shellexperiencehost.exe", "searchhost.exe",
    "searchui.exe", "textinputhost.exe", "startmenuexperiencehost.exe",
    "applicationframehost.exe", "systemsettings.exe", "lockapp.exe",
    "cmd.exe", "powershell.exe", "pwsh.exe", "windowsterminal.exe",
    "code.exe", "devenv.exe", "rider64.exe",
    "taskmgr.exe", "mmc.exe", "dllhost.exe",
})

# Apps whose window title is a document or chat name rather than the app's.
_EXE_NAME_OVERRIDES = {
    "discord.exe": "Discord",
    "telegram.exe": "Telegram",
    "whatsapp.exe": "WhatsApp",
    "brave.exe": "Brave",
    "browser.exe": "Browser",
    "chrome.exe": "Google Chrome",
    "firefox.exe": "Firefox",
    "msedge.exe": "Microsoft Edge",
    "opera.exe": "Opera",
    "opera_gx.exe": "Opera GX",
    "vivaldi.exe": "Vivaldi",
    "yandex.exe": "Yandex Browser",
}

_TITLE_IGNORE = frozenset({
    "", "Desktop", "Program Manager", "Task Switching",
    "Windows Default Lock Screen", "Microsoft Text Input Application",
    "OBSPlay",
})

_POLL_MS = 2000
_SETTLE_DELAY = 1.5                            # let OBS finish closing the file
_RETRY_DELAYS = (1.0, 2.0, 2.0, 3.0, 3.0, 3.0)  # WinError 32 backoff
_UNKNOWN = "Unknown Game"
_MAX_NAME = 80
_VIDEO_EXTS = frozenset((".mp4", ".mkv", ".mov", ".flv", ".ts", ".m4v"))
# Device names Windows refuses as a folder name, with or without an extension.
_RESERVED = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)


def sanitize(name: str) -> str:
    """Turn a window title into a folder name Windows will accept."""
    name = unicodedata.normalize("NFKC", name or "")
    # Some games decorate their titles with zero-width formatting characters.
    name = "".join(ch for ch in name if unicodedata.category(ch) not in ("Cc", "Cf"))
    for ch in r'\/:*?"<>|':
        name = name.replace(ch, "")
    name = " ".join(name.split()).strip(" .")
    name = name[:_MAX_NAME].rstrip(" .")
    if name.split(".")[0].upper() in _RESERVED:
        name = f"{name}_"
    return name or _UNKNOWN


def game_from_app(app: dict) -> str | None:
    """Folder name for a foreground app, or None if it should be ignored."""
    exe = (app.get("exe") or "").strip().lower()
    title = (app.get("title") or "").strip()
    if exe in _EXE_BLOCKLIST:
        return None
    if exe in _EXE_NAME_OVERRIDES:
        return sanitize(_EXE_NAME_OVERRIDES[exe])
    if title and title not in _TITLE_IGNORE:
        return sanitize(title)
    stem = os.path.splitext(app.get("exe") or "")[0]
    return sanitize(stem.title()) if stem else None


class SmartFoldersModule:
    def __init__(self, config: Config, bus: EventBus) -> None:
        self._config = config
        self._bus = bus
        self._subs: list[tuple[str, callable]] = []
        self._timer: QTimer | None = None

        self._last_game = ""      # newest non-system foreground app
        self._locked_game: str | None = None   # game at the moment recording began
        self._pending: set[threading.Timer] = set()
        self._pending_lock = threading.Lock()

    # ------------------------------------------------------------------ lifecycle

    def start(self) -> None:
        if not self._enabled():
            return

        handlers = {
            "obs.recording_started": self._on_recording_started,
            "obs.recording_stopped": self._on_recording_stopped,
            "obs.replay_buffer_saved": self._on_replay_saved,
            "obs.disconnected": self._on_disconnected,
        }
        for event, handler in handlers.items():
            self._bus.subscribe(event, handler)
            self._subs.append((event, handler))

        # Cheap Win32 call, so polling on the Qt thread costs nothing.
        self._timer = QTimer()
        self._timer.timeout.connect(self._poll_foreground)
        self._timer.start(_POLL_MS)

    def stop(self) -> None:
        for event, handler in self._subs:
            self._bus.unsubscribe(event, handler)
        self._subs.clear()
        if self._timer is not None:
            self._timer.stop()
            self._timer = None
        # Moves not started yet are dropped; the clip simply stays where OBS
        # wrote it.  A move already running finishes on its daemon thread.
        with self._pending_lock:
            for t in self._pending:
                t.cancel()
            self._pending.clear()

    # ------------------------------------------------------------------ config

    def _enabled(self) -> bool:
        return bool((self._config.get("smart_folders") or {}).get("enabled", True))

    def _organize_replays(self) -> bool:
        return bool((self._config.get("smart_folders") or {}).get("organize_replays", True))

    # ------------------------------------------------------------------ game tracking

    def _poll_foreground(self) -> None:
        if not self._enabled():
            return
        app = get_foreground_app()
        if not app:
            return
        name = game_from_app(app)
        if name:
            self._last_game = name

    def _current_game(self) -> str:
        # Ask Windows first: the poll runs every 2 s, so right after an
        # alt-tab into a new game _last_game still names the previous one.
        # It stays the fallback while the overlay or a system window is in front.
        app = get_foreground_app()
        name = game_from_app(app) if app else None
        return name or self._last_game or _UNKNOWN

    # ------------------------------------------------------------------ event handlers

    def _on_recording_started(self, **_) -> None:
        if not self._enabled():
            return
        self._locked_game = self._current_game()

    def _on_recording_stopped(self, path: str = "", **_) -> None:
        if not self._enabled():
            return
        game, self._locked_game = self._locked_game, None
        if path:
            self._schedule_move(path, game or self._current_game())

    def _on_disconnected(self, **_) -> None:
        # OBS exited or crashed mid-recording: no recording_stopped will come.
        self._locked_game = None

    def _on_replay_saved(self, path: str = "", **_) -> None:
        if not self._enabled() or not self._organize_replays():
            return
        if path:
            self._schedule_move(path, self._locked_game or self._current_game())

    # ------------------------------------------------------------------ moving

    def _schedule_move(self, path: str, game: str) -> None:
        def _run() -> None:
            with self._pending_lock:
                self._pending.discard(timer)
            self._move(path, game)

        timer = threading.Timer(_SETTLE_DELAY, _run)
        # Daemon: a clip saved right before Quit must not keep the process
        # (and its single-instance mutex) alive through the retry back-off.
        timer.daemon = True
        with self._pending_lock:
            self._pending.add(timer)
        timer.start()

    def _inside_recordings(self, path: str) -> bool:
        root = ((self._config.get("gallery") or {}).get("recordings_path") or "").strip()
        if not root:
            return True                 # not synced from OBS yet: nothing to compare
        try:
            real_root = os.path.normcase(os.path.realpath(root))
            real_path = os.path.normcase(os.path.realpath(path))
            return os.path.commonpath([real_root, real_path]) == real_root
        except ValueError:              # different drives
            return False

    def _move(self, path: str, game: str) -> None:
        """Move the finished file into its game folder, retrying while OBS holds it."""
        if not path or os.path.islink(path) or not os.path.isfile(path):
            print(f"[SmartFolders] file not found: {path}")
            return
        if os.path.splitext(path)[1].lower() not in _VIDEO_EXTS:
            print(f"[SmartFolders] not a recording, left in place: {path}")
            return
        if not self._inside_recordings(path):
            # The path comes over the websocket; never move files OBS did
            # not write into the recordings folder.
            print(f"[SmartFolders] outside the recordings folder, left in place: {path}")
            return

        game = sanitize(game)
        dest_dir = os.path.join(os.path.dirname(path), game)
        try:
            os.makedirs(dest_dir, exist_ok=True)
        except OSError as exc:
            print(f"[SmartFolders] cannot create {dest_dir}: {exc}")
            return

        # os.rename under the hood, never shutil.move: see core/fileops.py.
        ok, dest, msg = move_file(path, dest_dir, retry_delays=_RETRY_DELAYS)
        if not ok:
            print(f"[SmartFolders] move failed for {os.path.basename(path)}: {msg}")
            return
        if msg:
            print(f"[SmartFolders] {os.path.basename(path)}: {msg}")

        print(f"[SmartFolders] {os.path.basename(path)} -> {game}/")
        # src lets the gallery carry a star along with the file.
        self._bus.emit("obs.file_organized", game=game, path=dest, src=path)
