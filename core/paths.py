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
import sys

from core.version import APP_NAME


def resource_root() -> str:
    """Directory holding bundled read-only resources.

    A packaged build keeps resources in PyInstaller's read-only bundle root;
    source runs continue to resolve them from the checkout.  The distinction
    is intentional now that OBSPlay has a supported Windows distribution.
    """
    if is_packaged():
        return os.path.abspath(getattr(sys, "_MEIPASS"))
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def resource_path(*parts: str) -> str:
    return os.path.join(resource_root(), *parts)


def app_dir() -> str:
    """Directory containing the installed executable or source entry point."""
    if is_packaged():
        return os.path.dirname(os.path.abspath(sys.executable))
    return resource_root()


def is_packaged() -> bool:
    return bool(getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"))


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


def backup_dir() -> str:
    path = os.path.join(user_data_dir(), "backups", "obs")
    os.makedirs(path, exist_ok=True)
    return path


def update_dir() -> str:
    path = os.path.join(user_data_dir(), "updates")
    os.makedirs(path, exist_ok=True)
    return path


def cache_dir(*parts: str) -> str:
    """Private per-user cache directory under ``%LOCALAPPDATA%\\OBSPlay\\cache``."""
    path = os.path.join(user_data_dir(), "cache", *parts)
    os.makedirs(path, exist_ok=True)
    return path


# ---------------------------------------------------------------------------
# Bundled tools
# ---------------------------------------------------------------------------

def _tool(name: str) -> str | None:
    """Path to the ffmpeg binary shipped in ``vendor/bin``, or None so callers
    fall back to a PATH lookup."""
    # Both source and packaged runs keep the executables beside their own
    # shared libraries under vendor/bin, isolated from Qt's DLL directory.
    candidate = resource_path("vendor", "bin", name)
    return candidate if os.path.isfile(candidate) else None


def bundled_ffmpeg() -> str | None:
    return _tool("ffmpeg.exe")


def bundled_ffprobe() -> str | None:
    return _tool("ffprobe.exe")
