"""
Locate the OBS installation and its configuration tree.

Detection is layered because no single source is reliable:

  * the ``OBS Studio`` uninstall entry usually has an **empty**
    ``InstallLocation`` — the path only survives in ``DisplayIcon`` /
    ``UninstallString``;
  * that entry lives in the 32-bit registry view on some machines and the
    64-bit view on others;
  * Steam copies, portable unzips and custom install directories are not in the
    registry in any useful form at all.

So we try, in order: an explicit user-supplied path, the canonical
``HKLM\\SOFTWARE\\OBS Studio`` key, the uninstall entries (three different value
names), the image path of a *running* obs64.exe, the Program Files variants, and
finally a bounded sweep of fixed drives.  Anything still not found is answered by
the wizard's manual picker rather than a dead end.

OBS is OBSPlay's only prerequisite, so everything here degrades to ``None``
rather than raising.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes
import os
import string
import winreg

# Set from config by the app; lets the user point us at OBS by hand.
_manual_path: str | None = None
_cached_install: str | None = None
_cache_valid = False

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_INVALID_HANDLE_VALUE = ctypes.wintypes.HANDLE(-1).value
_LOAD_LIBRARY_SEARCH_SYSTEM32 = 0x00000800

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel32.OpenProcess.argtypes = [
    ctypes.wintypes.DWORD, ctypes.wintypes.BOOL, ctypes.wintypes.DWORD,
]
_kernel32.OpenProcess.restype = ctypes.wintypes.HANDLE
_kernel32.QueryFullProcessImageNameW.argtypes = [
    ctypes.wintypes.HANDLE, ctypes.wintypes.DWORD, ctypes.wintypes.LPWSTR,
    ctypes.POINTER(ctypes.wintypes.DWORD),
]
_kernel32.QueryFullProcessImageNameW.restype = ctypes.wintypes.BOOL
_kernel32.CloseHandle.argtypes = [ctypes.wintypes.HANDLE]
_kernel32.CloseHandle.restype = ctypes.wintypes.BOOL
_kernel32.GetLogicalDrives.argtypes = []
_kernel32.GetLogicalDrives.restype = ctypes.wintypes.DWORD
_kernel32.GetDriveTypeW.argtypes = [ctypes.wintypes.LPCWSTR]
_kernel32.GetDriveTypeW.restype = ctypes.wintypes.UINT
_kernel32.CreateToolhelp32Snapshot.argtypes = [
    ctypes.wintypes.DWORD, ctypes.wintypes.DWORD,
]
_kernel32.CreateToolhelp32Snapshot.restype = ctypes.wintypes.HANDLE
_kernel32.GetCurrentProcessId.argtypes = []
_kernel32.GetCurrentProcessId.restype = ctypes.wintypes.DWORD
_kernel32.ProcessIdToSessionId.argtypes = [
    ctypes.wintypes.DWORD, ctypes.POINTER(ctypes.wintypes.DWORD),
]
_kernel32.ProcessIdToSessionId.restype = ctypes.wintypes.BOOL

_version_dll = ctypes.WinDLL("version.dll", winmode=_LOAD_LIBRARY_SEARCH_SYSTEM32)
_version_dll.GetFileVersionInfoSizeW.argtypes = [
    ctypes.wintypes.LPCWSTR, ctypes.POINTER(ctypes.wintypes.DWORD),
]
_version_dll.GetFileVersionInfoSizeW.restype = ctypes.wintypes.DWORD
_version_dll.GetFileVersionInfoW.argtypes = [
    ctypes.wintypes.LPCWSTR, ctypes.wintypes.DWORD,
    ctypes.wintypes.DWORD, ctypes.c_void_p,
]
_version_dll.GetFileVersionInfoW.restype = ctypes.wintypes.BOOL
_version_dll.VerQueryValueW.argtypes = [
    ctypes.c_void_p, ctypes.wintypes.LPCWSTR,
    ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_uint),
]
_version_dll.VerQueryValueW.restype = ctypes.wintypes.BOOL


def _install_root_from_exe(exe_path: str) -> str:
    """``<root>\\bin\\64bit\\obs64.exe`` -> ``<root>``."""
    return os.path.dirname(os.path.dirname(os.path.dirname(exe_path)))

# (root, subkey) for the key whose *default* value is the install directory.
_INSTALL_KEYS = (
    (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\OBS Studio"),
    (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\OBS Studio"),
)

_UNINSTALL_KEYS = (
    (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\OBS Studio"),
    (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\OBS Studio"),
    (winreg.HKEY_CURRENT_USER,  r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\OBS Studio"),
    (winreg.HKEY_CURRENT_USER,  r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\OBS Studio"),
)

_APP_PATHS_KEYS = (
    (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\obs64.exe"),
    (winreg.HKEY_CURRENT_USER,  r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\obs64.exe"),
)

# Directory names OBS installs itself under, relative to a drive or Program Files.
_RELATIVE_CANDIDATES = (
    "obs-studio",
    "OBS Studio",
    "OBS",
    r"Games\obs-studio",
    r"Programs\obs-studio",
    r"Steam\steamapps\common\OBS Studio",
    r"SteamLibrary\steamapps\common\OBS Studio",
    r"Program Files\obs-studio",
    r"Program Files (x86)\obs-studio",
    r"Program Files\Steam\steamapps\common\OBS Studio",
    r"Program Files (x86)\Steam\steamapps\common\OBS Studio",
)

_PORTABLE_MARKERS = ("portable_mode.txt", "obs_portable_mode.txt", "portable_mode")


# ---------------------------------------------------------------------------
# Manual override
# ---------------------------------------------------------------------------

def set_manual_path(path: str | None) -> None:
    """Record a user-chosen install directory (or obs64.exe inside one)."""
    global _manual_path
    _manual_path = path or None
    invalidate_cache()


def get_manual_path() -> str | None:
    return _manual_path


def invalidate_cache() -> None:
    global _cache_valid, _cached_install
    _cache_valid = False
    _cached_install = None


# ---------------------------------------------------------------------------
# Registry helpers
# ---------------------------------------------------------------------------

def _read_value(root, subkey: str, name: str = "") -> str | None:
    """Read a registry value from both registry views."""
    for access in (winreg.KEY_READ | winreg.KEY_WOW64_64KEY,
                   winreg.KEY_READ | winreg.KEY_WOW64_32KEY):
        try:
            with winreg.OpenKey(root, subkey, 0, access) as key:
                value, _ = winreg.QueryValueEx(key, name)
        except OSError:
            continue
        if value:
            return str(value)
    return None


def _dir_from_icon(value: str) -> str | None:
    """``C:\\...\\bin\\64bit\\obs64.exe,0`` -> the install root."""
    path = value.split(",")[0].strip().strip('"')
    if not path:
        return None
    if path.lower().endswith(".exe"):
        return _install_root_from_exe(path)
    return path


def _dir_from_uninstaller(value: str) -> str | None:
    """``"C:\\...\\uninstall.exe"`` -> the directory containing it."""
    path = value.strip().strip('"')
    if not path:
        return None
    return os.path.dirname(path) if path.lower().endswith(".exe") else path


# ---------------------------------------------------------------------------
# Process helpers
# ---------------------------------------------------------------------------

def image_path_for_pid(pid: int) -> str | None:
    """Full path to a running process's executable."""
    handle = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return None
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = ctypes.wintypes.DWORD(1024)
        if not _kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return None
        return buf.value or None
    finally:
        _kernel32.CloseHandle(handle)


def _dir_from_running_obs() -> str | None:
    """Ask a running OBS where it lives — immune to every registry quirk."""
    for pid in obs_pids():
        exe = image_path_for_pid(pid)
        if not exe:
            continue
        directory = _install_root_from_exe(exe)
        if directory:
            return directory
    return None


# ---------------------------------------------------------------------------
# Detection
# ---------------------------------------------------------------------------

def _is_install_dir(path: str | None) -> bool:
    """True if this directory looks like an OBS installation.

    32-bit builds count too: recognising an ancient OBS lets the caller say
    "too old" instead of the misleading "not installed".
    """
    if not path:
        return False
    exe64 = os.path.join(path, "bin", "64bit", "obs64.exe")
    exe32 = os.path.join(path, "bin", "32bit", "obs32.exe")
    return (
        (os.path.isfile(exe64) and not os.path.islink(exe64))
        or (os.path.isfile(exe32) and not os.path.islink(exe32))
    )


def _normalize(path: str) -> str:
    """Accept either the install directory or obs64.exe within it."""
    path = os.path.normpath(path.strip().strip('"'))
    if os.path.isfile(path) and path.lower().endswith(".exe"):
        return _install_root_from_exe(path)
    return path


def looks_like_install(path: str) -> bool:
    """Validate a user-picked path before trusting it.

    Detection deliberately falls through a bad manual path to the other layers,
    so without this check a wrong pick would appear to succeed and then be
    persisted as if it were real.
    """
    return _is_install_dir(_normalize(path)) if path else False


def _candidates():
    """Yield possible install directories, cheapest and most reliable first."""
    if _manual_path:
        yield _normalize(_manual_path)

    for root, subkey in _INSTALL_KEYS:
        value = _read_value(root, subkey)
        if value:
            yield _normalize(value)

    for root, subkey in _UNINSTALL_KEYS:
        location = _read_value(root, subkey, "InstallLocation")
        if location:
            yield _normalize(location)
        icon = _read_value(root, subkey, "DisplayIcon")
        if icon:
            converted = _dir_from_icon(icon)
            if converted:
                yield converted
        uninstaller = _read_value(root, subkey, "UninstallString")
        if uninstaller:
            converted = _dir_from_uninstaller(uninstaller)
            if converted:
                yield converted

    for root, subkey in _APP_PATHS_KEYS:
        exe = _read_value(root, subkey)
        if exe:
            yield _normalize(exe)

    running = _dir_from_running_obs()
    if running:
        yield running

    program_dirs = {
        os.environ.get("ProgramFiles", r"C:\Program Files"),
        os.environ.get("ProgramW6432", r"C:\Program Files"),
        os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs"),
    }
    for base in program_dirs:
        if not base:
            continue
        for name in ("obs-studio", "OBS Studio"):
            yield os.path.join(base, name)

    # Last resort: OBS moved to a games drive. Only fixed drives, only known
    # sub-paths — no recursive walk, so this stays fast even with many drives.
    for drive in _fixed_drives():
        for relative in _RELATIVE_CANDIDATES:
            yield os.path.join(drive, relative)


def _fixed_drives() -> list[str]:
    DRIVE_FIXED = 3
    mask = _kernel32.GetLogicalDrives()
    drives = []
    for index, letter in enumerate(string.ascii_uppercase):
        if not mask & (1 << index):
            continue
        root = f"{letter}:\\"
        if _kernel32.GetDriveTypeW(root) == DRIVE_FIXED:
            drives.append(root)
    return drives


def find_install_dir() -> str | None:
    """Root of the OBS installation (the folder containing ``bin``)."""
    global _cache_valid, _cached_install
    if _cache_valid:
        return _cached_install

    found = None
    seen = set()
    for candidate in _candidates():
        if not candidate or candidate in seen:
            continue
        seen.add(candidate)
        if _is_install_dir(candidate):
            found = candidate
            break

    _cached_install = found
    _cache_valid = True
    return found


def searched_locations() -> list[str]:
    """Every path detection considered — shown to the user when it fails."""
    seen = []
    for candidate in _candidates():
        if candidate and candidate not in seen:
            seen.append(candidate)
    return seen


def find_obs_exe() -> str | None:
    install = find_install_dir()
    if not install:
        return None
    exe = os.path.join(install, "bin", "64bit", "obs64.exe")
    return exe if os.path.isfile(exe) else None


def obs_bin_dir() -> str | None:
    """OBS refuses to start unless the working directory is its bin folder."""
    install = find_install_dir()
    if not install:
        return None
    return os.path.join(install, "bin", "64bit")


def is_portable(install_dir: str | None = None) -> bool:
    install_dir = install_dir or find_install_dir()
    if not install_dir:
        return False
    return any(os.path.exists(os.path.join(install_dir, m)) for m in _PORTABLE_MARKERS)


def config_dir() -> str | None:
    """Directory holding global.ini / user.ini / basic / plugin_config."""
    install = find_install_dir()
    if install and is_portable(install):
        return os.path.join(install, "config", "obs-studio")
    appdata = os.environ.get("APPDATA")
    if not appdata:
        return None
    return os.path.join(appdata, "obs-studio")


def profiles_dir() -> str | None:
    cfg = config_dir()
    return os.path.join(cfg, "basic", "profiles") if cfg else None


def scenes_dir() -> str | None:
    cfg = config_dir()
    return os.path.join(cfg, "basic", "scenes") if cfg else None


def websocket_config_path() -> str | None:
    cfg = config_dir()
    if not cfg:
        return None
    return os.path.join(cfg, "plugin_config", "obs-websocket", "config.json")


def user_ini_path() -> str | None:
    """OBS 30.2+ splits user settings out of global.ini into user.ini."""
    cfg = config_dir()
    if not cfg:
        return None
    user_ini = os.path.join(cfg, "user.ini")
    if os.path.isfile(user_ini):
        return user_ini
    return os.path.join(cfg, "global.ini")


# ---------------------------------------------------------------------------
# Version
# ---------------------------------------------------------------------------

class _VS_FIXEDFILEINFO(ctypes.Structure):
    _fields_ = [
        ("dwSignature", ctypes.wintypes.DWORD),
        ("dwStrucVersion", ctypes.wintypes.DWORD),
        ("dwFileVersionMS", ctypes.wintypes.DWORD),
        ("dwFileVersionLS", ctypes.wintypes.DWORD),
        ("dwProductVersionMS", ctypes.wintypes.DWORD),
        ("dwProductVersionLS", ctypes.wintypes.DWORD),
        ("dwFileFlagsMask", ctypes.wintypes.DWORD),
        ("dwFileFlags", ctypes.wintypes.DWORD),
        ("dwFileOS", ctypes.wintypes.DWORD),
        ("dwFileType", ctypes.wintypes.DWORD),
        ("dwFileSubtype", ctypes.wintypes.DWORD),
        ("dwFileDateMS", ctypes.wintypes.DWORD),
        ("dwFileDateLS", ctypes.wintypes.DWORD),
    ]


def obs_version() -> tuple[int, int, int] | None:
    """(major, minor, patch) read from obs64.exe's version resource."""
    exe = find_obs_exe()
    if not exe:
        # A 32-bit-only install still has a version worth reporting, so the
        # caller can say "too old" rather than "missing".
        install = find_install_dir()
        if install:
            legacy = os.path.join(install, "bin", "32bit", "obs32.exe")
            exe = legacy if os.path.isfile(legacy) else None
    if not exe or not os.path.isfile(exe):
        return None

    size = _version_dll.GetFileVersionInfoSizeW(exe, None)
    if not size:
        return None

    buf = ctypes.create_string_buffer(size)
    if not _version_dll.GetFileVersionInfoW(exe, 0, size, buf):
        return None

    info_ptr = ctypes.c_void_p()
    length = ctypes.c_uint()
    if not _version_dll.VerQueryValueW(buf, "\\", ctypes.byref(info_ptr), ctypes.byref(length)):
        return None
    if not info_ptr.value or length.value < ctypes.sizeof(_VS_FIXEDFILEINFO):
        return None

    fixed = ctypes.cast(info_ptr, ctypes.POINTER(_VS_FIXEDFILEINFO)).contents
    return (
        fixed.dwFileVersionMS >> 16,
        fixed.dwFileVersionMS & 0xFFFF,
        fixed.dwFileVersionLS >> 16,
    )


# ---------------------------------------------------------------------------
# Process detection
# ---------------------------------------------------------------------------

_TH32CS_SNAPPROCESS = 0x00000002
_MAX_PATH = 260


class _PROCESSENTRY32(ctypes.Structure):
    _fields_ = [
        ("dwSize", ctypes.wintypes.DWORD),
        ("cntUsage", ctypes.wintypes.DWORD),
        ("th32ProcessID", ctypes.wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
        ("th32ModuleID", ctypes.wintypes.DWORD),
        ("cntThreads", ctypes.wintypes.DWORD),
        ("th32ParentProcessID", ctypes.wintypes.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", ctypes.wintypes.DWORD),
        ("szExeFile", ctypes.c_char * _MAX_PATH),
    ]


_kernel32.Process32First.argtypes = [
    ctypes.wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32),
]
_kernel32.Process32First.restype = ctypes.wintypes.BOOL
_kernel32.Process32Next.argtypes = [
    ctypes.wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32),
]
_kernel32.Process32Next.restype = ctypes.wintypes.BOOL


def _session_id(pid: int) -> int | None:
    sid = ctypes.wintypes.DWORD()
    if _kernel32.ProcessIdToSessionId(int(pid), ctypes.byref(sid)):
        return int(sid.value)
    return None


def find_pids(exe_name: str) -> list[int]:
    """PIDs of running processes in this Windows session matching ``exe_name``."""
    snapshot = _kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if not snapshot or snapshot == _INVALID_HANDLE_VALUE:
        return []

    my_session = _session_id(_kernel32.GetCurrentProcessId())
    pids: list[int] = []
    entry = _PROCESSENTRY32()
    entry.dwSize = ctypes.sizeof(_PROCESSENTRY32)
    target = exe_name.lower()
    try:
        if not _kernel32.Process32First(snapshot, ctypes.byref(entry)):
            return []
        while True:
            name = entry.szExeFile.decode("latin-1", errors="replace").lower()
            if name == target:
                pid = int(entry.th32ProcessID)
                if my_session is None or _session_id(pid) == my_session:
                    pids.append(pid)
            if not _kernel32.Process32Next(snapshot, ctypes.byref(entry)):
                break
    finally:
        _kernel32.CloseHandle(snapshot)
    return pids


def obs_pids() -> list[int]:
    return find_pids("obs64.exe")


def is_obs_running() -> bool:
    return bool(obs_pids())
