"""
Single-instance guard.

Two OBSPlay processes would fight over the same global hotkeys and show
duplicate overlays, so the second one exits immediately.  A named mutex is used
rather than a lock file because Windows releases it even if the process is
killed.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes

_ERROR_ALREADY_EXISTS = 183

# Local\ scopes single-instance enforcement to the current Windows user session
# so another user on a shared host cannot squat on the mutex or block upgrades.
_MUTEX_NAME = "Local\\OBSPlay_SingleInstance_Mutex"

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel32.CreateMutexW.argtypes = [
    ctypes.c_void_p, ctypes.wintypes.BOOL, ctypes.wintypes.LPCWSTR,
]
_kernel32.CreateMutexW.restype = ctypes.wintypes.HANDLE
_kernel32.CloseHandle.argtypes = [ctypes.wintypes.HANDLE]
_kernel32.CloseHandle.restype = ctypes.wintypes.BOOL

_handle = None


def acquire() -> bool:
    """True if this process is the only instance; False if one is already running.

    The handle is intentionally kept alive for the process lifetime — releasing
    it is what frees the name.
    """
    global _handle
    if _handle is not None:
        return True

    handle = _kernel32.CreateMutexW(None, False, _MUTEX_NAME)
    err = ctypes.get_last_error()
    if not handle:
        return True   # cannot tell — better to run than to refuse to start
    if err == _ERROR_ALREADY_EXISTS:
        _kernel32.CloseHandle(handle)
        return False

    _handle = handle
    return True
