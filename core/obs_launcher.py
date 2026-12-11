"""
Start, stop and supervise the OBS process.

OBSPlay owns OBS's lifecycle: the user launches OBSPlay, OBS comes up with the
replay buffer already running, and neither ever needs to be started by hand.
OBS opens as a normal window rather than hidden in the tray.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes
import subprocess
import time

from core import obs_locator, obs_setup, winapi

_NO_WIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_WM_CLOSE = 0x0010

_EnumWindowsProc = ctypes.WINFUNCTYPE(
    ctypes.wintypes.BOOL, ctypes.wintypes.HWND, ctypes.wintypes.LPARAM
)

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_user32.GetWindowThreadProcessId.argtypes = [
    ctypes.wintypes.HWND, ctypes.POINTER(ctypes.wintypes.DWORD),
]
_user32.GetWindowThreadProcessId.restype = ctypes.wintypes.DWORD
_user32.EnumWindows.argtypes = [_EnumWindowsProc, ctypes.wintypes.LPARAM]
_user32.EnumWindows.restype = ctypes.wintypes.BOOL
_user32.PostMessageW.argtypes = [
    ctypes.wintypes.HWND, ctypes.wintypes.UINT,
    ctypes.wintypes.WPARAM, ctypes.wintypes.LPARAM,
]
_user32.PostMessageW.restype = ctypes.wintypes.BOOL


def _top_level_windows_for(pids: set[int]) -> list[int]:
    """Top-level window handles belonging to any of these processes."""
    handles: list[int] = []

    def _callback(hwnd, _lparam):
        pid = ctypes.wintypes.DWORD()
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value in pids:
            handles.append(int(hwnd))
        return True

    _user32.EnumWindows(_EnumWindowsProc(_callback), 0)
    return handles


def launch(
    start_replay_buffer: bool = True,
    minimize_to_tray: bool = False,
    profile: str | None = obs_setup.PROFILE_NAME,
    collection: str | None = None,
) -> subprocess.Popen | None:
    """Start OBS. Returns None if OBS is missing or already running."""
    if obs_locator.is_obs_running():
        return None

    exe = obs_locator.find_obs_exe()
    bin_dir = obs_locator.obs_bin_dir()
    if not exe or not bin_dir:
        return None

    args = [exe]
    if start_replay_buffer:
        args.append("--startreplaybuffer")
    if minimize_to_tray:
        args.append("--minimize-to-tray")
    # Without this, an OBS that previously crashed opens a modal "start in safe
    # mode?" prompt that nobody is around to answer.
    args.append("--disable-shutdown-check")
    if profile:
        args += ["--profile", profile]
    if collection:
        args += ["--collection", collection]

    # OBS resolves its plugin and data paths relative to the working directory,
    # so it must be launched from bin/64bit.
    with winapi.plain_dll_search():
        return subprocess.Popen(
            args,
            cwd=bin_dir,
            creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | _NO_WIN,
        )


def request_close() -> bool:
    """Ask OBS to exit the way clicking the X would. Returns False if not running.

    A clean WM_CLOSE matters: OBS flushes its configuration on exit, and killing
    it instead would roll back settings we just wrote.
    """
    pids = set(obs_locator.obs_pids())
    if not pids:
        return False
    for hwnd in _top_level_windows_for(pids):
        _user32.PostMessageW(hwnd, _WM_CLOSE, 0, 0)
    return True


def wait_until_stopped(timeout: float = 25.0) -> bool:
    """Block until no obs64.exe remains, or the timeout expires."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not obs_locator.is_obs_running():
            return True
        time.sleep(0.25)
    return not obs_locator.is_obs_running()


def stop(timeout: float = 25.0) -> bool:
    """Close OBS and wait for it to actually exit."""
    if not request_close():
        return True
    return wait_until_stopped(timeout)


def restart(**launch_kwargs) -> subprocess.Popen | None:
    """Close OBS, wait for the process to release its config, then start it again.

    Raises RuntimeError when OBS does not exit (it asks "stop recording?" or
    hangs): launching anyway would put a second obs64.exe next to the live one.
    """
    if not stop():
        raise RuntimeError("OBS did not close. Close it manually and try again.")
    # OBS writes its ini files during shutdown; give the last flush a moment to
    # land before anything reads or rewrites them.
    time.sleep(0.5)
    return launch(**launch_kwargs)


def is_running() -> bool:
    return obs_locator.is_obs_running()
