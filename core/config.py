import json
import os
import threading
from typing import Any, Callable

_DEFAULT_CONFIG = {
    "core": {
        "start_with_obs": True,
        "ipc_port": 4499,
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
    },
}


def _deep_merge(base: dict, override: dict) -> dict:
    result = dict(base)
    for k, v in override.items():
        if k in result and isinstance(result[k], dict) and isinstance(v, dict):
            result[k] = _deep_merge(result[k], v)
        else:
            result[k] = v
    return result


class Config:
    def __init__(self, path: str):
        self._path = os.path.abspath(path)
        self._data: dict = {}
        self._lock = threading.Lock()
        self._watchers: list[Callable] = []
        self._mtime: float = 0.0
        self.load()

    def load(self) -> None:
        with self._lock:
            if os.path.exists(self._path):
                try:
                    with open(self._path, "r", encoding="utf-8") as f:
                        loaded = json.load(f)
                    self._data = _deep_merge(_DEFAULT_CONFIG, loaded)
                    self._mtime = os.path.getmtime(self._path)
                except Exception:
                    self._data = dict(_DEFAULT_CONFIG)
            else:
                self._data = dict(_DEFAULT_CONFIG)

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
        """Write the config out and re-baseline the mtime.

        Re-baselining matters: without it the next poll() would see our own
        write as an external edit and fire every change watcher.
        """
        with self._lock:
            data = json.loads(json.dumps(self._data))
        try:
            os.makedirs(os.path.dirname(self._path), exist_ok=True)
            with open(self._path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            self._mtime = os.path.getmtime(self._path)
        except OSError as e:
            print(f"[Config] Failed to save {self._path}: {e}")

    def notify_watchers(self) -> None:
        """Run change watchers explicitly, after an in-process edit."""
        for cb in self._watchers:
            try:
                cb()
            except Exception:
                pass

    def on_change(self, callback: Callable) -> None:
        self._watchers.append(callback)

    def poll(self) -> None:
        """Call periodically to detect file changes."""
        if not os.path.exists(self._path):
            return
        try:
            mtime = os.path.getmtime(self._path)
        except OSError:
            return
        if mtime != self._mtime:
            self._mtime = mtime
            self.load()
            for cb in self._watchers:
                try:
                    cb()
                except Exception:
                    pass
