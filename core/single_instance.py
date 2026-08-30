"""
Single-instance guard.

Two OBSPlay processes would fight over the same global hotkeys and show
duplicate overlays, so the second one exits immediately.  A named mutex is used
rather than a lock file because Windows releases it even if the process is
killed.
"""
from __future__ import annotations

import ctypes

_ERROR_ALREADY_EXISTS = 183

# Global\ makes the guard span terminal-server sessions too.
_MUTEX_NAME = "Global\\OBSPlay_SingleInstance_Mutex"

_handle = None


def acquire() -> bool:
    """True if this process is the only instance; False if one is already running.

    The handle is intentionally kept alive for the process lifetime — releasing
    it is what frees the name.
    """
    global _handle
    if _handle is not None:
        return True

    kernel32 = ctypes.windll.kernel32
    handle = kernel32.CreateMutexW(None, False, _MUTEX_NAME)
    if not handle:
        return True   # cannot tell — better to run than to refuse to start
    if kernel32.GetLastError() == _ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(handle)
        return False

    _handle = handle
    return True
