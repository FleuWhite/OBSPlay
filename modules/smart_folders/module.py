"""
Smart Folders — file away each recording under a folder named after the game.

Ported out of the OBS script.  The one real simplification: obs-websocket hands
us the output path directly in the RecordStateChanged / ReplayBufferSaved event,
so the old "scan the directory for the newest video file" guesswork is gone.

The game name is locked when recording *starts*, not when it stops — by the time
a clip is saved the player may well have alt-tabbed to a browser.
"""
from __future__ import annotations

import errno
import os
import shutil
import threading
import time
import unicodedata

from PyQt6.QtCore import QTimer

from core.config import Config
from core.event_bus import EventBus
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


def sanitize(name: str) -> str:
    """Turn a window title into a folder name Windows will accept."""
    name = unicodedata.normalize("NFKC", name or "")
    # Some games decorate their titles with zero-width formatting characters.
    name = "".join(ch for ch in name if unicodedata.category(ch) not in ("Cc", "Cf"))
    for ch in r'\/:*?"<>|':
        name = name.replace(ch, "")
    name = " ".join(name.split()).strip(" .")
    return name or _UNKNOWN


def _free_path(dest: str) -> str:
    """Never overwrite an existing clip: os.replace would silently destroy it."""
    if not os.path.exists(dest):
        return dest
    stem, ext = os.path.splitext(dest)
    i = 1
    while os.path.exists(f"{stem}_{i}{ext}"):
        i += 1
    return f"{stem}_{i}{ext}"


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

    # ------------------------------------------------------------------ lifecycle

    def start(self) -> None:
        if not self._enabled():
            return

        handlers = {
            "obs.recording_started": self._on_recording_started,
            "obs.recording_stopped": self._on_recording_stopped,
            "obs.replay_buffer_saved": self._on_replay_saved,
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
        if self._last_game:
            return self._last_game
        app = get_foreground_app()
        if not app:
            return _UNKNOWN
        return game_from_app(app) or _UNKNOWN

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

    def _on_replay_saved(self, path: str = "", **_) -> None:
        if not self._enabled() or not self._organize_replays():
            return
        if path:
            self._schedule_move(path, self._locked_game or self._current_game())

    # ------------------------------------------------------------------ moving

    def _schedule_move(self, path: str, game: str) -> None:
        threading.Timer(_SETTLE_DELAY, lambda: self._move(path, game)).start()

    def _move(self, path: str, game: str) -> None:
        """Move the finished file into its game folder, retrying while OBS holds it."""
        if not path or not os.path.isfile(path):
            print(f"[SmartFolders] file not found: {path}")
            return

        game = sanitize(game)
        dest_dir = os.path.join(os.path.dirname(path), game)
        try:
            os.makedirs(dest_dir, exist_ok=True)
        except OSError as exc:
            print(f"[SmartFolders] cannot create {dest_dir}: {exc}")
            return
        dest = _free_path(os.path.join(dest_dir, os.path.basename(path)))

        for attempt, delay in enumerate((0.0,) + _RETRY_DELAYS):
            if delay:
                time.sleep(delay)
            try:
                # os.replace, not shutil.move: shutil falls back to copy2 the
                # moment os.rename raises, and on Windows a recording OBS has
                # not finished closing raises WinError 32 — so the fallback
                # copies gigabytes and then fails to unlink the locked source,
                # leaving the clip in both places.  A rename either works or
                # costs nothing, which is exactly what a retry loop wants.
                os.replace(path, dest)
            except OSError as exc:
                if getattr(exc, "winerror", None) == 32 and attempt < len(_RETRY_DELAYS):
                    continue
                if getattr(exc, "errno", None) == errno.EXDEV:
                    if self._move_across_volumes(path, dest):
                        break
                    return
                print(f"[SmartFolders] move failed: {exc}")
                return
            break
        else:
            print(f"[SmartFolders] gave up: {os.path.basename(path)} stayed locked")
            return

        print(f"[SmartFolders] {os.path.basename(path)} -> {game}/")
        self._bus.emit("obs.file_organized", game=game, path=dest)

    def _move_across_volumes(self, path: str, dest: str) -> bool:
        """Copy to another drive, then drop the source. Only reached when the
        recordings folder and its game subfolder really are on different
        volumes — a rename cannot cross that boundary."""
        staging = dest + ".part"
        try:
            shutil.copy2(path, staging)
            os.replace(staging, dest)
        except OSError as exc:
            print(f"[SmartFolders] cross-volume copy failed: {exc}")
            for leftover in (staging,):
                try:
                    os.remove(leftover)
                except OSError:
                    pass
            return False

        for attempt, delay in enumerate((0.0,) + _RETRY_DELAYS):
            if delay:
                time.sleep(delay)
            try:
                os.remove(path)
                return True
            except OSError as exc:
                if getattr(exc, "winerror", None) == 32 and attempt < len(_RETRY_DELAYS):
                    continue
                # The copy is in place; a source we cannot delete is a leak, so
                # say so loudly rather than pretending the move succeeded.
                print(f"[SmartFolders] copied but could not remove source: {exc}")
                return True
        return True
