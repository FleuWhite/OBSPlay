"""
Start-with-Windows registration.

Uses the per-user Run key: no elevation, and it disappears with the user
profile rather than lingering machine-wide.
"""
from __future__ import annotations

import os
import sys
import winreg

from core import paths

_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
_VALUE_NAME = "OBSPlay"


def _command() -> str:
    """The command Windows should run at logon."""
    if paths.is_packaged():
        return f'"{sys.executable}"'
    script = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "obsplay.py")
    # pythonw keeps the autostart from flashing a console window at logon.
    launcher = sys.executable.replace("python.exe", "pythonw.exe")
    return f'"{launcher}" "{script}"'


def is_enabled() -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY) as key:
            value, _ = winreg.QueryValueEx(key, _VALUE_NAME)
    except OSError:
        return False
    return bool(value)


def enable() -> bool:
    try:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, _RUN_KEY) as key:
            winreg.SetValueEx(key, _VALUE_NAME, 0, winreg.REG_SZ, _command())
        return True
    except OSError as exc:
        print(f"[Autostart] could not enable: {exc}")
        return False


def disable() -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, _VALUE_NAME)
        return True
    except FileNotFoundError:
        return True
    except OSError as exc:
        print(f"[Autostart] could not disable: {exc}")
        return False


def set_enabled(enabled: bool) -> bool:
    return enable() if enabled else disable()


def repair_command_if_enabled() -> bool:
    """Move a legacy pythonw/source Run entry to the installed executable.

    Only a packaged build repairs: a source run used to point the entry back
    at pythonw + obsplay.py, so autostart flipped between the source tree and
    whatever build ran last (once a stale dist/ build from days earlier).
    """
    if not paths.is_packaged():
        return True
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY) as key:
            value, _ = winreg.QueryValueEx(key, _VALUE_NAME)
    except OSError:
        return True
    expected = _command()
    if str(value).strip() == expected:
        return True
    return enable()
