"""
Start, stop and supervise the OBS process.

OBSPlay owns OBS's lifecycle: the user launches OBSPlay, OBS comes up with the
replay buffer already running, and neither ever needs to be started by hand.
OBS opens as a normal window rather than hidden in the tray.
"""
from __future__ import annotations

import contextlib
import ctypes
import ctypes.wintypes
import os
import subprocess
import sys
import time

from core import obs_locator, obs_setup

_NO_WIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_WM_CLOSE = 0x0010

_EnumWindowsProc = ctypes.WINFUNCTYPE(
    ctypes.wintypes.BOOL, ctypes.wintypes.HWND, ctypes.wintypes.LPARAM
)


def _top_level_windows_for(pids: set[int]) -> list[int]:
    """Top-level window handles belonging to any of these processes."""
    handles: list[int] = []

    def _callback(hwnd, _lparam):
        pid = ctypes.wintypes.DWORD()
        ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value in pids:
            handles.append(hwnd)
        return True

    ctypes.windll.user32.EnumWindows(_EnumWindowsProc(_callback), 0)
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
    with _plain_dll_search():
        return subprocess.Popen(
            args,
            cwd=bin_dir,
            creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | _NO_WIN,
        )


@contextlib.contextmanager
def _plain_dll_search():
    """Start children without the frozen app's DLL directory.

    The PyInstaller bootloader calls SetDllDirectory(_internal), and child
    processes inherit it: OBS then loaded our VCRUNTIME140 DLLs, ran on the
    wrong runtime and kept _internal locked, so a rebuild or upgrade failed
    with "Access is denied" until OBS was closed.
    """
    meipass = getattr(sys, "_MEIPASS", None)
    if not meipass:
        yield
        return
    kernel32 = ctypes.windll.kernel32
    kernel32.SetDllDirectoryW(None)
    try:
        yield
    finally:
        kernel32.SetDllDirectoryW(meipass)


def request_close() -> bool:
    """Ask OBS to exit the way clicking the X would. Returns False if not running.

    A clean WM_CLOSE matters: OBS flushes its configuration on exit, and killing
    it instead would roll back settings we just wrote.
    """
    pids = set(obs_locator.obs_pids())
    if not pids:
        return False
    for hwnd in _top_level_windows_for(pids):
        ctypes.windll.user32.PostMessageW(hwnd, _WM_CLOSE, 0, 0)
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
    """Close OBS, wait for the process to release its config, then start it again."""
    stop()
    # OBS writes its ini files during shutdown; give the last flush a moment to
    # land before anything reads or rewrites them.
    time.sleep(0.5)
    return launch(**launch_kwargs)


def is_running() -> bool:
    return obs_locator.is_obs_running()
