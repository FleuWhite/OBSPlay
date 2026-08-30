"""Out-of-process hand-off used by installed OBSPlay updates.

The helper is compiled as a small standalone executable. OBSPlay copies it to
its writable update directory, starts it, and exits. Only after the parent has
released the single-instance mutex does the helper run Inno Setup; after a
successful install it starts the new application binary.
"""
from __future__ import annotations

import argparse
import ctypes
import os
import subprocess
import sys

_SYNCHRONIZE = 0x00100000
_WAIT_OBJECT_0 = 0
_WAIT_MS = 120_000
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_DETACHED_PROCESS = getattr(subprocess, "DETACHED_PROCESS", 0)


def _message(text: str) -> None:
    try:
        ctypes.windll.user32.MessageBoxW(None, text, "OBSPlay update", 0x10)
    except Exception:
        pass


def _wait_for_parent(pid: int) -> bool:
    """Wait for the exact already-running parent process, not for a PID poll."""
    if pid <= 0:
        return True
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(_SYNCHRONIZE, False, pid)
    if not handle:
        # It exited before OpenProcess, which is the state we need.
        return True
    try:
        return kernel32.WaitForSingleObject(handle, _WAIT_MS) == _WAIT_OBJECT_0
    finally:
        kernel32.CloseHandle(handle)


def _existing_file(value: str, label: str) -> str:
    path = os.path.abspath(value)
    if not os.path.isfile(path):
        raise ValueError(f"{label} does not exist: {path}")
    return path


def main() -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--parent-pid", type=int, required=True)
    parser.add_argument("--installer", required=True)
    parser.add_argument("--restart", required=True)
    args = parser.parse_args()

    try:
        installer = _existing_file(args.installer, "Installer")
        restart = os.path.abspath(args.restart)
    except ValueError as exc:
        _message(str(exc))
        return 2

    if not _wait_for_parent(args.parent_pid):
        _message(
            "OBSPlay did not close in time, so the update was cancelled. "
            "Your current version was not changed."
        )
        return 3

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

    if not os.path.isfile(restart):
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
