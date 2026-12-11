import copy
import json
import os
import shutil
import tempfile
import threading
from typing import Any, Callable

from core.version import CONFIG_SCHEMA_VERSION

_DEFAULT_CONFIG = {
    "core": {
        "config_schema_version": CONFIG_SCHEMA_VERSION,
    },
    "notifications": {
        "enabled": True,
        "position": "top-right",
        "monitor": 0,
        "margin": 20,
        "display_duration_ms": 3000,
        "animation_duration_ms": 300,
        "opacity": 90,
        "font_size": 14,
        "sound_enabled": True,
        "sound_file": "assets/notify.wav",
        "events": {
            "replay_buffer_started": True,
            "replay_buffer_saved": True,
            "replay_buffer_stopped": True,
            "recording_started": True,
            "recording_stopped": True,
            "recording_paused": True,
        },
    },
    "status_indicator": {
        "enabled": True,
        "position": "top-right",
        "monitor": 0,
        "margin": 8,
        "dot_size": 14,
        "opacity": 80,
    },
    "quick_menu": {
        "enabled": True,
        "hotkey": "ctrl+shift+z",
        "monitor": 0,
    },
    "gallery": {
        "recordings_path": "",
        # Storage quota for the clip library, GB; 0 = no quota (card hidden).
        "quota_gb": 0,
        # Clean-up suggestions: unstarred clips older than this many days.
        # Never deleted automatically — the gallery only offers a review.
        "cleanup_days": 30,
    },
    "audio": {
        "pinned_mic_input": "",
        "pinned_mic_id": "",
        "pinned_mic_name": "",
        "auto_restore_mic": True,
    },
}


def _deep_merge(base: dict, override: dict) -> dict:
    result = copy.deepcopy(base)
    for k, v in override.items():
        if k in result and isinstance(result[k], dict) and isinstance(v, dict):
            result[k] = _deep_merge(result[k], v)
        else:
            result[k] = copy.deepcopy(v)
    return result


def _migrate(data: dict) -> tuple[dict, bool]:
    """Apply explicit, forward-only migrations without resetting user choices."""
    result = _deep_merge({}, data)
    core = result.setdefault("core", {})
    try:
        current = int(core.get("config_schema_version", 0))
    except (TypeError, ValueError):
        current = 0

    changed = False
    if current < 1:
        # Schema 1 formalizes the split between application settings and the
        # independently-versioned OBS profile. Existing keys already have the
        # right meanings, so the migration only records the boundary.
        core["config_schema_version"] = 1
        current = 1
        changed = True

    if current < CONFIG_SCHEMA_VERSION:
        raise RuntimeError(
            f"Missing config migration {current} -> {CONFIG_SCHEMA_VERSION}"
        )
    return result, changed


class Config:
    def __init__(self, path: str):
        self._path = os.path.abspath(path)
        self._data: dict = {}
        self._lock = threading.Lock()
        self._save_lock = threading.Lock()
        self._watchers: list[Callable] = []
        self._mtime: float = 0.0
        self.load()

    def load(self) -> bool:
        """Read the file.  Returns False when it could not be parsed.

        A broken file never replaces settings already in memory: a stray
        comma from a hand edit would otherwise reset every module to defaults
        and the next autosave would write those defaults over the file.  On
        first load the broken file is kept as ``config.json.bad``.
        """
        save_migration = False
        ok = True
        with self._lock:
            if os.path.exists(self._path):
                try:
                    with open(self._path, "r", encoding="utf-8") as f:
                        loaded = json.load(f)
                    if not isinstance(loaded, dict):
                        raise ValueError("config root must be an object")
                    loaded, save_migration = _migrate(loaded)
                    self._data = _deep_merge(_DEFAULT_CONFIG, loaded)
                except (OSError, ValueError) as exc:
                    ok = False
                    print(f"[Config] Could not load {self._path}: {exc}")
                    if not self._data:
                        try:
                            shutil.copy2(self._path, self._path + ".bad")
                        except OSError:
                            pass
                        self._data = _deep_merge(_DEFAULT_CONFIG, {})
                try:
                    # Also on failure, so poll() does not retry every 2 s.
                    self._mtime = os.path.getmtime(self._path)
                except OSError:
                    pass
            else:
                self._data = _deep_merge(_DEFAULT_CONFIG, {})
        if save_migration:
            self.save()
        return ok

    def get(self, section: str, key: str = None, default: Any = None) -> Any:
        with self._lock:
            section_data = self._data.get(section, {})
            if key is None:
                return section_data
            return section_data.get(key, default)

    def set(self, section: str, key: str, value: Any) -> None:
        """Update one key in memory. Call save() to persist."""
        with self._lock:
            self._data.setdefault(section, {})[key] = value

    def update(self, section: str, values: dict) -> None:
        with self._lock:
            self._data.setdefault(section, {}).update(values)

    def save(self) -> None:
        """Write the config out atomically and re-baseline the mtime.

        Re-baselining matters: without it the next poll() would see our own
        write as an external edit and fire every change watcher.
        """
        with self._save_lock:
            with self._lock:
                data = copy.deepcopy(self._data)
            directory = os.path.dirname(self._path) or "."
            temporary: str | None = None
            try:
                os.makedirs(directory, exist_ok=True)
                with tempfile.NamedTemporaryFile(
                    mode="w",
                    encoding="utf-8",
                    dir=directory,
                    prefix=".config_",
                    suffix=".tmp",
                    delete=False,
                ) as f:
                    temporary = f.name
                    json.dump(data, f, indent=2)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(temporary, self._path)
                temporary = None
                with self._lock:
                    self._mtime = os.path.getmtime(self._path)
            except OSError as e:
                print(f"[Config] Failed to save {self._path}: {e}")
                if temporary:
                    try:
                        os.remove(temporary)
                    except OSError:
                        pass

    def notify_watchers(self) -> None:
        """Run change watchers explicitly, after an in-process edit."""
        with self._lock:
            watchers = list(self._watchers)
        for cb in watchers:
            try:
                cb()
            except Exception as exc:
                print(f"[Config] Watcher error: {exc}")

    def on_change(self, callback: Callable) -> None:
        with self._lock:
            if callback not in self._watchers:
                self._watchers.append(callback)

    def remove_watcher(self, callback: Callable) -> None:
        with self._lock:
            try:
                self._watchers.remove(callback)
            except ValueError:
                pass

    def poll(self) -> None:
        """Call periodically to detect external file changes."""
        if not os.path.exists(self._path):
            return
        try:
            mtime = os.path.getmtime(self._path)
        except OSError:
            return
        with self._lock:
            changed = mtime != self._mtime
        if changed and self.load():
            self.notify_watchers()
