"""
Shared Win32 helpers.

Foreground-window inspection drives two features that used to live in the OBS
script: Smart Folders (which game is being recorded) and App Audio Capture
(which process to capture audio from).

All Win32 calls here go through private ``ctypes.WinDLL`` instances with
explicit 64-bit-safe ``argtypes`` / ``restype`` declarations so we never
truncate 64-bit ``HANDLE``/``HWND`` values or mutate shared ``ctypes.windll``
prototypes.
"""
from __future__ import annotations

import contextlib
import ctypes
import ctypes.wintypes
import os
import subprocess
import sys
import threading

_PROCESS_TERMINATE = 0x0001
_PROCESS_SET_QUOTA = 0x0100
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9

GWL_EXSTYLE = -20
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_LAYERED = 0x00080000
WS_EX_NOACTIVATE = 0x08000000
ASFW_ANY = 0xFFFFFFFF

_COINIT_APARTMENTTHREADED = 0x2
_S_OK = 0x00000000
_S_FALSE = 0x00000001
_RPC_E_CHANGED_MODE = -2147417850  # 0x80010106 as signed HRESULT

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_user32 = ctypes.WinDLL("user32", use_last_error=True)
_shell32 = ctypes.WinDLL("shell32", use_last_error=True)
_ole32 = ctypes.WinDLL("ole32", use_last_error=True)

_kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.wintypes.LPCWSTR]
_kernel32.CreateJobObjectW.restype = ctypes.wintypes.HANDLE
_kernel32.SetInformationJobObject.argtypes = [
    ctypes.wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, ctypes.wintypes.DWORD,
]
_kernel32.SetInformationJobObject.restype = ctypes.wintypes.BOOL
_kernel32.AssignProcessToJobObject.argtypes = [
    ctypes.wintypes.HANDLE, ctypes.wintypes.HANDLE,
]
_kernel32.AssignProcessToJobObject.restype = ctypes.wintypes.BOOL
_kernel32.CloseHandle.argtypes = [ctypes.wintypes.HANDLE]
_kernel32.CloseHandle.restype = ctypes.wintypes.BOOL
_kernel32.OpenProcess.argtypes = [
    ctypes.wintypes.DWORD, ctypes.wintypes.BOOL, ctypes.wintypes.DWORD,
]
_kernel32.OpenProcess.restype = ctypes.wintypes.HANDLE
_kernel32.QueryFullProcessImageNameW.argtypes = [
    ctypes.wintypes.HANDLE, ctypes.wintypes.DWORD, ctypes.wintypes.LPWSTR,
    ctypes.POINTER(ctypes.wintypes.DWORD),
]
_kernel32.QueryFullProcessImageNameW.restype = ctypes.wintypes.BOOL
_kernel32.SetDllDirectoryW.argtypes = [ctypes.wintypes.LPCWSTR]
_kernel32.SetDllDirectoryW.restype = ctypes.wintypes.BOOL

_user32.GetForegroundWindow.argtypes = []
_user32.GetForegroundWindow.restype = ctypes.wintypes.HWND
_user32.GetWindowThreadProcessId.argtypes = [
    ctypes.wintypes.HWND, ctypes.POINTER(ctypes.wintypes.DWORD),
]
_user32.GetWindowThreadProcessId.restype = ctypes.wintypes.DWORD
_user32.GetWindowTextLengthW.argtypes = [ctypes.wintypes.HWND]
_user32.GetWindowTextLengthW.restype = ctypes.c_int
_user32.GetWindowTextW.argtypes = [
    ctypes.wintypes.HWND, ctypes.wintypes.LPWSTR, ctypes.c_int,
]
_user32.GetWindowTextW.restype = ctypes.c_int
_user32.GetClassNameW.argtypes = [
    ctypes.wintypes.HWND, ctypes.wintypes.LPWSTR, ctypes.c_int,
]
_user32.GetClassNameW.restype = ctypes.c_int
_user32.GetWindowLongW.argtypes = [ctypes.wintypes.HWND, ctypes.c_int]
_user32.GetWindowLongW.restype = ctypes.c_long
_user32.SetWindowLongW.argtypes = [ctypes.wintypes.HWND, ctypes.c_int, ctypes.c_long]
_user32.SetWindowLongW.restype = ctypes.c_long
_user32.AllowSetForegroundWindow.argtypes = [ctypes.wintypes.DWORD]
_user32.AllowSetForegroundWindow.restype = ctypes.wintypes.BOOL
_user32.MessageBoxW.argtypes = [
    ctypes.wintypes.HWND, ctypes.wintypes.LPCWSTR,
    ctypes.wintypes.LPCWSTR, ctypes.wintypes.UINT,
]
_user32.MessageBoxW.restype = ctypes.c_int
_user32.SetForegroundWindow.argtypes = [ctypes.wintypes.HWND]
_user32.SetForegroundWindow.restype = ctypes.wintypes.BOOL
_user32.keybd_event.argtypes = [
    ctypes.wintypes.BYTE, ctypes.wintypes.BYTE, ctypes.wintypes.DWORD, ctypes.c_size_t,
]
_user32.keybd_event.restype = None
_user32.ShowCursor.argtypes = [ctypes.wintypes.BOOL]
_user32.ShowCursor.restype = ctypes.c_int
_user32.LoadCursorW.argtypes = [ctypes.wintypes.HINSTANCE, ctypes.c_void_p]
_user32.LoadCursorW.restype = ctypes.wintypes.HANDLE
_user32.SetCursor.argtypes = [ctypes.wintypes.HANDLE]
_user32.SetCursor.restype = ctypes.wintypes.HANDLE

_shell32.ILCreateFromPathW.argtypes = [ctypes.wintypes.LPCWSTR]
_shell32.ILCreateFromPathW.restype = ctypes.c_void_p
_shell32.SHOpenFolderAndSelectItems.argtypes = [
    ctypes.c_void_p, ctypes.wintypes.UINT, ctypes.c_void_p, ctypes.wintypes.DWORD,
]
_shell32.SHOpenFolderAndSelectItems.restype = ctypes.c_long
_shell32.ILFree.argtypes = [ctypes.c_void_p]
_shell32.ILFree.restype = None

_ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.wintypes.DWORD]
_ole32.CoInitializeEx.restype = ctypes.c_long
_ole32.CoUninitialize.argtypes = []
_ole32.CoUninitialize.restype = None


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_ulonglong),
        ("WriteOperationCount", ctypes.c_ulonglong),
        ("OtherOperationCount", ctypes.c_ulonglong),
        ("ReadTransferCount", ctypes.c_ulonglong),
        ("WriteTransferCount", ctypes.c_ulonglong),
        ("OtherTransferCount", ctypes.c_ulonglong),
    ]


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", ctypes.wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.wintypes.DWORD),
        ("SchedulingClass", ctypes.wintypes.DWORD),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


_shared_job_lock = threading.Lock()
_shared_job: int | None = None
_dll_dir_lock = threading.Lock()


@contextlib.contextmanager
def plain_dll_search():
    """Spawn child processes without PyInstaller's ``_internal`` DLL directory.

    PyInstaller's bootloader calls ``SetDllDirectoryW(_MEIPASS)`` and children
    inherit it. Using ``SetDllDirectoryW("")`` clears ``_MEIPASS`` while still
    excluding the current working directory from the DLL search order (unlike
    ``SetDllDirectoryW(None)`` which restores CWD searching).
    """
    meipass = getattr(sys, "_MEIPASS", None)
    if not meipass:
        yield
        return
    with _dll_dir_lock:
        _kernel32.SetDllDirectoryW("")
        try:
            yield
        finally:
            _kernel32.SetDllDirectoryW(meipass)


def _create_kill_on_close_job() -> int | None:
    job = _kernel32.CreateJobObjectW(None, None)
    if not job:
        return None
    info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    ok = _kernel32.SetInformationJobObject(
        job,
        _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
        ctypes.byref(info),
        ctypes.sizeof(info),
    )
    if not ok:
        _kernel32.CloseHandle(job)
        return None
    return int(job)


def attach_kill_on_close_job(process_handle: int) -> int | None:
    """Tie a child to OBSPlay so it cannot survive an unexpected app exit.

    The caller keeps the returned job handle alive until the child exits and
    then passes it to :func:`close_handle`.
    """
    job = _create_kill_on_close_job()
    if not job:
        return None
    ok = _kernel32.AssignProcessToJobObject(
        ctypes.wintypes.HANDLE(job), ctypes.wintypes.HANDLE(process_handle),
    )
    if not ok:
        _kernel32.CloseHandle(ctypes.wintypes.HANDLE(job))
        return None
    return job


def _get_shared_job() -> int | None:
    global _shared_job
    with _shared_job_lock:
        if _shared_job is None:
            _shared_job = _create_kill_on_close_job()
        return _shared_job


def assign_process_to_shared_job(process_handle: int) -> bool:
    """Attach a child process handle to the process-lifetime Kill-On-Close job.

    Short-lived helper subprocesses (ffmpeg/ffprobe) assigned here are killed
    automatically by Windows if OBSPlay exits or crashes, without requiring
    per-child job handle management.
    """
    job = _get_shared_job()
    if not job or not process_handle:
        return False
    try:
        return bool(_kernel32.AssignProcessToJobObject(
            ctypes.wintypes.HANDLE(job), ctypes.wintypes.HANDLE(process_handle),
        ))
    except OSError:
        return False


def assign_pid_to_shared_job(pid: int) -> bool:
    """Attach a child PID (e.g. from ``QProcess.processId()``) to the shared job."""
    if not pid or pid <= 0:
        return False
    job = _get_shared_job()
    if not job:
        return False
    handle = _kernel32.OpenProcess(
        _PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, int(pid),
    )
    if not handle:
        return False
    try:
        return bool(_kernel32.AssignProcessToJobObject(
            ctypes.wintypes.HANDLE(job), handle,
        ))
    finally:
        _kernel32.CloseHandle(handle)


def close_handle(handle: int | None) -> None:
    if handle:
        _kernel32.CloseHandle(ctypes.wintypes.HANDLE(handle))


def allow_set_foreground(pid: int = ASFW_ANY) -> None:
    try:
        _user32.AllowSetForegroundWindow(int(pid))
    except OSError:
        pass


def apply_window_exstyle(hwnd: int, add_flags: int = 0, remove_flags: int = 0) -> None:
    """Update bit flags in a window's ``GWL_EXSTYLE``."""
    if not hwnd:
        return
    try:
        h = ctypes.wintypes.HWND(int(hwnd))
        style = _user32.GetWindowLongW(h, GWL_EXSTYLE)
        style = (style | add_flags) & ~remove_flags
        _user32.SetWindowLongW(h, GWL_EXSTYLE, style)
    except OSError:
        pass


def apply_click_through(hwnd: int, *, tool_window: bool = True,
                        no_activate: bool = True) -> None:
    """Mark an overlay window click-through (and optionally tool / no-activate)."""
    flags = WS_EX_LAYERED | WS_EX_TRANSPARENT
    if tool_window:
        flags |= WS_EX_TOOLWINDOW
    if no_activate:
        flags |= WS_EX_NOACTIVATE
    apply_window_exstyle(hwnd, flags)


_IDC_ARROW = 32512
_VK_MENU = 0x12
_KEYEVENTF_KEYUP = 0x0002
_MAX_CURSOR_SHOWS = 64


def force_foreground(hwnd: int) -> int:
    """Bring ``hwnd`` to the foreground over a game and make the cursor visible.

    Games call ``ShowCursor(False)`` N times (display count -N), so one
    ``ShowCursor(True)`` is not enough.  Returns how many times it was called,
    every call counted, so :func:`restore_cursor` puts the count back exactly.
    """
    shows = 0
    try:
        h = ctypes.wintypes.HWND(int(hwnd))
        # A synthetic Alt press lets SetForegroundWindow through the
        # foreground lock a fullscreen game holds.
        _user32.keybd_event(_VK_MENU, 0, 0, 0)
        _user32.SetForegroundWindow(h)
        _user32.keybd_event(_VK_MENU, 0, _KEYEVENTF_KEYUP, 0)
        while shows < _MAX_CURSOR_SHOWS:
            shows += 1
            if _user32.ShowCursor(True) >= 0:
                break
        # Games often leave SetCursor(NULL) as the last call.
        _user32.SetCursor(_user32.LoadCursorW(None, ctypes.c_void_p(_IDC_ARROW)))
    except OSError:
        pass
    return shows


def restore_cursor(shows: int) -> None:
    """Undo :func:`force_foreground`'s ``ShowCursor(True)`` calls."""
    try:
        for _ in range(max(0, shows)):
            _user32.ShowCursor(False)
    except OSError:
        pass


def show_message_box(title: str, text: str, flags: int = 0x10) -> None:
    """Display a Win32 message box even when no ``QApplication`` exists."""
    try:
        _user32.MessageBoxW(None, str(text), str(title), int(flags))
    except OSError:
        pass


def _explorer_exe() -> str:
    sys_root = os.environ.get("SystemRoot") or r"C:\Windows"
    return os.path.join(sys_root, "explorer.exe")


def open_directory_in_explorer(folder: str) -> bool:
    """Open an existing local folder in Windows Explorer without ``shell=True``."""
    if not folder:
        return False
    norm = os.path.normpath(os.path.abspath(folder))
    if not os.path.isdir(norm):
        return False
    allow_set_foreground()
    try:
        os.startfile(norm, "explore")
        return True
    except OSError:
        pass
    try:
        subprocess.Popen([_explorer_exe(), norm])
        return True
    except OSError:
        return False


def open_folder_and_select(path: str) -> bool:
    """Reveal ``path`` in Windows Explorer with the item selected.

    Uses ``SHOpenFolderAndSelectItems`` (zero shell or command-line parsing,
    safe with ``&``, ``%``, ``^``, and commas in filenames), falling back to
    opening the parent directory if the item is missing or the shell call fails.
    """
    if not path:
        return False
    norm = os.path.normpath(os.path.abspath(path))
    if not os.path.exists(norm):
        return open_directory_in_explorer(os.path.dirname(norm))

    allow_set_foreground()
    co_init = _ole32.CoInitializeEx(None, _COINIT_APARTMENTTHREADED)
    need_uninit = co_init in (_S_OK, _S_FALSE)
    pidl = None
    try:
        if co_init in (_S_OK, _S_FALSE, _RPC_E_CHANGED_MODE):
            pidl = _shell32.ILCreateFromPathW(norm)
            if pidl:
                hr = _shell32.SHOpenFolderAndSelectItems(pidl, 0, None, 0)
                if hr >= 0:
                    return True
    except OSError:
        pass
    finally:
        if pidl:
            _shell32.ILFree(pidl)
        if need_uninit:
            _ole32.CoUninitialize()

    return open_directory_in_explorer(os.path.dirname(norm))


def get_foreground_app() -> dict | None:
    """{'title', 'class', 'exe'} for the focused window, or None."""
    hwnd = _user32.GetForegroundWindow()
    if not hwnd:
        return None

    pid = ctypes.wintypes.DWORD()
    _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if not pid.value:
        return None

    handle = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
    if not handle:
        return None
    try:
        buf = ctypes.create_unicode_buffer(512)
        size = ctypes.wintypes.DWORD(512)
        ok = _kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size))
        exe_path = buf.value if ok else ""
    finally:
        _kernel32.CloseHandle(handle)

    title_len = _user32.GetWindowTextLengthW(hwnd)
    title_buf = ctypes.create_unicode_buffer(max(0, title_len) + 1)
    if title_len > 0:
        _user32.GetWindowTextW(hwnd, title_buf, title_len + 1)

    class_buf = ctypes.create_unicode_buffer(256)
    _user32.GetClassNameW(hwnd, class_buf, 256)

    return {
        "title": title_buf.value,
        "class": class_buf.value,
        "exe": os.path.basename(exe_path) if exe_path else "",
    }
