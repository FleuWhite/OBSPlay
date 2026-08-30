"""
Path resolution.

Two distinct roots:

  * **resources** — read-only files shipped with the app (assets, bundled
    ffmpeg): the project root.
  * **user data** — everything writable (config.json, logs, first-run marker):
    ``%LOCALAPPDATA%\\OBSPlay``, so the app keeps its state even when the
    checkout itself sits somewhere read-only.
"""
from __future__ import annotations

import os
import shutil

APP_NAME = "OBSPlay"


def resource_root() -> str:
    """Directory holding bundled read-only resources."""
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def resource_path(*parts: str) -> str:
    return os.path.join(resource_root(), *parts)


def app_dir() -> str:
    return resource_root()


def user_data_dir() -> str:
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    path = os.path.join(base, APP_NAME)
    os.makedirs(path, exist_ok=True)
    return path


def config_path() -> str:
    """Path to config.json, migrating a legacy side-by-side config on first use."""
    target = os.path.join(user_data_dir(), "config.json")
    if not os.path.exists(target):
        legacy = os.path.join(app_dir(), "config.json")
        if os.path.isfile(legacy):
            try:
                shutil.copy2(legacy, target)
            except OSError:
                pass
    return target


def log_path() -> str:
    return os.path.join(user_data_dir(), "obsplay.log")


# ---------------------------------------------------------------------------
# Bundled tools
# ---------------------------------------------------------------------------

def _tool(name: str) -> str | None:
    """Path to the ffmpeg binary shipped in ``vendor/bin``, or None so callers
    fall back to a PATH lookup."""
    candidate = resource_path("vendor", "bin", name)
    return candidate if os.path.isfile(candidate) else None


def bundled_ffmpeg() -> str | None:
    return _tool("ffmpeg.exe")


def bundled_ffprobe() -> str | None:
    return _tool("ffprobe.exe")
