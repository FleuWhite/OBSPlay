"""Out-of-process hand-off used by installed OBSPlay updates.

The helper is compiled as a small standalone executable. OBSPlay copies it to
its writable update directory, starts it, and exits. Only after the parent has
released the single-instance mutex does the helper run Inno Setup; after a
successful install it starts the new application binary.
"""
from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes
import hashlib
import os
import re
import subprocess
import sys

_SYNCHRONIZE = 0x00100000
_WAIT_OBJECT_0 = 0
_WAIT_MS = 120_000
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_DETACHED_PROCESS = getattr(subprocess, "DETACHED_PROCESS", 0)
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_INSTALLER_NAME_RE = re.compile(r"^obsplay-setup-[0-9a-zA-Z._-]+\.exe$", re.IGNORECASE)
_MAX_INSTALLER_BYTES = 512 * 1024 * 1024

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel32.OpenProcess.argtypes = [
    ctypes.wintypes.DWORD, ctypes.wintypes.BOOL, ctypes.wintypes.DWORD,
]
_kernel32.OpenProcess.restype = ctypes.wintypes.HANDLE
_kernel32.WaitForSingleObject.argtypes = [ctypes.wintypes.HANDLE, ctypes.wintypes.DWORD]
_kernel32.WaitForSingleObject.restype = ctypes.wintypes.DWORD
_kernel32.CloseHandle.argtypes = [ctypes.wintypes.HANDLE]
_kernel32.CloseHandle.restype = ctypes.wintypes.BOOL

_GENERIC_READ = 0x80000000
_FILE_SHARE_READ = 0x00000001
_OPEN_EXISTING = 3
_FILE_ATTRIBUTE_NORMAL = 0x80
_INVALID_HANDLE_VALUE = ctypes.wintypes.HANDLE(-1).value
_kernel32.CreateFileW.argtypes = [
    ctypes.wintypes.LPCWSTR, ctypes.wintypes.DWORD, ctypes.wintypes.DWORD,
    ctypes.c_void_p, ctypes.wintypes.DWORD, ctypes.wintypes.DWORD,
    ctypes.wintypes.HANDLE,
]
_kernel32.CreateFileW.restype = ctypes.wintypes.HANDLE

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_user32.MessageBoxW.argtypes = [
    ctypes.wintypes.HWND, ctypes.wintypes.LPCWSTR,
    ctypes.wintypes.LPCWSTR, ctypes.wintypes.UINT,
]
_user32.MessageBoxW.restype = ctypes.c_int


def _message(text: str) -> None:
    try:
        _user32.MessageBoxW(None, text, "OBSPlay update", 0x10)
    except Exception:
        pass


def _wait_for_parent(pid: int) -> bool:
    """Wait for the exact already-running parent process, not for a PID poll."""
    if pid <= 0:
        return True
    handle = _kernel32.OpenProcess(_SYNCHRONIZE, False, int(pid))
    if not handle:
        # It exited before OpenProcess, which is the state we need.
        return True
    try:
        return _kernel32.WaitForSingleObject(handle, _WAIT_MS) == _WAIT_OBJECT_0
    finally:
        _kernel32.CloseHandle(handle)


def _updates_root() -> str:
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.realpath(os.path.join(base, "OBSPlay", "updates"))


def _validate_installer_path(value: str) -> str:
    raw = os.path.abspath(value)
    if os.path.islink(raw) or not os.path.isfile(raw):
        raise ValueError(f"Installer does not exist: {raw}")
    real = os.path.realpath(raw)
    root = _updates_root()
    try:
        common = os.path.commonpath([root, real])
    except ValueError as exc:
        raise ValueError("Installer must reside in the OBSPlay updates directory") from exc
    if os.path.normcase(common) != os.path.normcase(root):
        raise ValueError("Installer must reside in the OBSPlay updates directory")
    if not _INSTALLER_NAME_RE.fullmatch(os.path.basename(real)):
        raise ValueError("Unexpected installer filename")
    return real


def _validate_restart_path(value: str) -> str:
    raw = os.path.abspath(value)
    if os.path.islink(raw):
        raise ValueError("Refusing to restart through a symbolic link")
    if os.path.basename(raw).lower() != "obsplay.exe":
        raise ValueError("Unexpected restart target")
    return raw


def _open_write_locked(path: str):
    """Open ``path`` for reading while denying writers and deletion.

    Kept open from the checksum until Inno Setup exits, so the file that was
    verified is the file that runs: nothing can swap it in between.  Running
    it is still allowed, since execute access counts as read for sharing.
    """
    import msvcrt
    handle = _kernel32.CreateFileW(
        path, _GENERIC_READ, _FILE_SHARE_READ, None,
        _OPEN_EXISTING, _FILE_ATTRIBUTE_NORMAL, None,
    )
    if not handle or handle == _INVALID_HANDLE_VALUE:
        raise OSError(ctypes.get_last_error(), "Could not lock the installer", path)
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY)
    except OSError:
        _kernel32.CloseHandle(handle)
        raise
    return os.fdopen(fd, "rb")


def _verify_installer_integrity(handle, expected_sha256: str, expected_size: int) -> None:
    digest = hashlib.sha256()
    total = 0
    while True:
        chunk = handle.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > _MAX_INSTALLER_BYTES:
            raise ValueError("Installer exceeds maximum permitted size")
        digest.update(chunk)
    if expected_size > 0 and total != expected_size:
        raise ValueError("Installer size changed before execution")
    if digest.hexdigest().lower() != expected_sha256.lower():
        raise ValueError("Installer SHA-256 verification failed")


def main() -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--parent-pid", type=int, required=True)
    parser.add_argument("--installer", required=True)
    parser.add_argument("--expected-sha256", required=True)
    parser.add_argument("--expected-size", type=int, default=0)
    parser.add_argument("--restart", required=True)
    args = parser.parse_args()

    expected_sha256 = args.expected_sha256.strip().lower()
    if not _SHA256_RE.fullmatch(expected_sha256):
        _message("Invalid update checksum parameter.")
        return 2

    try:
        installer = _validate_installer_path(args.installer)
        restart = _validate_restart_path(args.restart)
    except ValueError as exc:
        _message(str(exc))
        return 2

    if not _wait_for_parent(args.parent_pid):
        _message(
            "OBSPlay did not close in time, so the update was cancelled. "
            "Your current version was not changed."
        )
        return 3

    try:
        locked = _open_write_locked(installer)
    except OSError as exc:
        _message(f"Update verification failed. Your current version was not changed.\n\n{exc}")
        return 4
    with locked:
        try:
            _verify_installer_integrity(locked, expected_sha256, args.expected_size)
        except (OSError, ValueError) as exc:
            _message(f"Update verification failed. Your current version was not changed.\n\n{exc}")
            return 4
        return _run_installer(installer, restart)


def _run_installer(installer: str, restart: str) -> int:
    command = [
        installer,
        "/VERYSILENT",
        "/SUPPRESSMSGBOXES",
        "/NORESTART",
        "/CLOSEAPPLICATIONS",
    ]
    try:
        completed = subprocess.run(command, check=False)
    except OSError as exc:
        _message(f"Could not start the OBSPlay installer.\n\n{exc}")
        return 4

    if completed.returncode != 0:
        _message(
            "The OBSPlay update did not complete. Your settings were kept.\n\n"
            f"Installer exit code: {completed.returncode}"
        )
        return completed.returncode or 5

    if not os.path.isfile(restart) or os.path.islink(restart):
        _message(
            "OBSPlay was updated, but the new application could not be found.\n\n"
            f"Expected location: {restart}"
        )
        return 6

    try:
        subprocess.Popen(
            [restart],
            close_fds=True,
            creationflags=_DETACHED_PROCESS | _CREATE_NO_WINDOW,
        )
    except OSError as exc:
        _message(f"OBSPlay was updated but could not be restarted.\n\n{exc}")
        return 7
    return 0


if __name__ == "__main__":
    sys.exit(main())
