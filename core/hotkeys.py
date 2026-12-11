"""
Global hotkeys via Win32 RegisterHotKey.

Generalised out of the quick-menu module so OBSPlay can own the ShadowPlay-style
bindings (save replay, toggle recording) as well as its own overlay toggle.
Registering them here rather than in OBS keeps hotkeys working regardless of
which OBS profile is loaded, and means the OBS hotkey config never needs editing.

RegisterHotKey binds to the calling *thread*, and WM_HOTKEY is delivered to that
thread's message queue — so one thread owns every binding and pumps the loop.

Callbacks fire on that thread, never on the Qt main thread; consumers must
marshal through a signal (see the ``_Bridge`` pattern in the modules).
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes
import threading
from typing import Callable

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000

WM_HOTKEY = 0x0312
WM_QUIT = 0x0012
_PM_NOREMOVE = 0x0000

_ASFW_ANY = 0xFFFFFFFF

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

_user32.RegisterHotKey.argtypes = [
    ctypes.wintypes.HWND, ctypes.c_int, ctypes.wintypes.UINT, ctypes.wintypes.UINT,
]
_user32.RegisterHotKey.restype = ctypes.wintypes.BOOL
_user32.UnregisterHotKey.argtypes = [ctypes.wintypes.HWND, ctypes.c_int]
_user32.UnregisterHotKey.restype = ctypes.wintypes.BOOL
_user32.PeekMessageW.argtypes = [
    ctypes.POINTER(ctypes.wintypes.MSG), ctypes.wintypes.HWND,
    ctypes.wintypes.UINT, ctypes.wintypes.UINT, ctypes.wintypes.UINT,
]
_user32.PeekMessageW.restype = ctypes.wintypes.BOOL
_user32.GetMessageW.argtypes = [
    ctypes.POINTER(ctypes.wintypes.MSG), ctypes.wintypes.HWND,
    ctypes.wintypes.UINT, ctypes.wintypes.UINT,
]
_user32.GetMessageW.restype = ctypes.wintypes.BOOL
_user32.PostThreadMessageW.argtypes = [
    ctypes.wintypes.DWORD, ctypes.wintypes.UINT,
    ctypes.wintypes.WPARAM, ctypes.wintypes.LPARAM,
]
_user32.PostThreadMessageW.restype = ctypes.wintypes.BOOL
_user32.AllowSetForegroundWindow.argtypes = [ctypes.wintypes.DWORD]
_user32.AllowSetForegroundWindow.restype = ctypes.wintypes.BOOL
_kernel32.GetCurrentThreadId.argtypes = []
_kernel32.GetCurrentThreadId.restype = ctypes.wintypes.DWORD

_VK_LETTERS = {c: ord(c.upper()) for c in "abcdefghijklmnopqrstuvwxyz"}
_VK_DIGITS = {str(n): 0x30 + n for n in range(10)}
_VK_SPECIAL = {
    "f1": 0x70, "f2": 0x71, "f3": 0x72, "f4": 0x73,
    "f5": 0x74, "f6": 0x75, "f7": 0x76, "f8": 0x77,
    "f9": 0x78, "f10": 0x79, "f11": 0x7A, "f12": 0x7B,
    "space": 0x20, "tab": 0x09, "esc": 0x1B, "escape": 0x1B,
    "ins": 0x2D, "insert": 0x2D, "del": 0x2E, "delete": 0x2E,
    "home": 0x24, "end": 0x23, "pgup": 0x21, "pageup": 0x21,
    "pgdn": 0x22, "pagedown": 0x22, "`": 0xC0, "backquote": 0xC0,
    "prtsc": 0x2C, "printscreen": 0x2C,
}


def parse_hotkey(text: str) -> tuple[int, int] | None:
    """Parse "ctrl+shift+z" into (modifiers, virtual-key). None if unusable."""
    modifiers = 0
    vk = 0
    for part in (p.strip().lower() for p in text.split("+")):
        if part in ("ctrl", "control"):
            modifiers |= MOD_CONTROL
        elif part == "shift":
            modifiers |= MOD_SHIFT
        elif part == "alt":
            modifiers |= MOD_ALT
        elif part in ("win", "windows", "super"):
            modifiers |= MOD_WIN
        elif part in _VK_LETTERS:
            vk = _VK_LETTERS[part]
        elif part in _VK_DIGITS:
            vk = _VK_DIGITS[part]
        elif part in _VK_SPECIAL:
            vk = _VK_SPECIAL[part]
    return (modifiers, vk) if vk else None


class HotkeyManager:
    """Owns every global hotkey and the thread their messages arrive on."""

    _NEXT_ID = 9900

    def __init__(self) -> None:
        self._bindings: dict[int, tuple[str, Callable[[], None]]] = {}
        self._pending: list[tuple[int, int, int]] = []   # (id, modifiers, vk)
        self._thread: threading.Thread | None = None
        self._thread_id = 0
        self._ready = threading.Event()

    # ------------------------------------------------------------------ registration

    def bind(self, hotkey: str, callback: Callable[[], None], name: str = "") -> bool:
        """Queue a binding. Call before start(); returns False if unparseable."""
        parsed = parse_hotkey(hotkey)
        if parsed is None:
            print(f"[Hotkeys] could not parse '{hotkey}'")
            return False
        modifiers, vk = parsed
        HotkeyManager._NEXT_ID += 1
        hotkey_id = HotkeyManager._NEXT_ID
        self._bindings[hotkey_id] = (name or hotkey, callback)
        # MOD_NOREPEAT stops a held key from firing continuously.
        self._pending.append((hotkey_id, modifiers | MOD_NOREPEAT, vk))
        return True

    # ------------------------------------------------------------------ lifecycle

    def start(self) -> None:
        if self._thread is not None or not self._pending:
            return
        self._thread = threading.Thread(target=self._pump, daemon=True, name="Hotkeys")
        self._thread.start()
        self._ready.wait(timeout=2.0)

    def stop(self) -> None:
        thread = self._thread
        tid = self._thread_id
        self._thread = None
        self._thread_id = 0
        if tid:
            _user32.PostThreadMessageW(tid, WM_QUIT, 0, 0)
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)

    # ------------------------------------------------------------------ pump thread

    def _pump(self) -> None:
        self._thread_id = int(_kernel32.GetCurrentThreadId())

        # Force Win32 to create this thread's message queue before signalling
        # _ready so an immediate stop() PostThreadMessageW(WM_QUIT) cannot miss.
        msg = ctypes.wintypes.MSG()
        _user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, _PM_NOREMOVE)

        registered: list[int] = []
        for hotkey_id, modifiers, vk in self._pending:
            if _user32.RegisterHotKey(None, hotkey_id, modifiers, vk):
                registered.append(hotkey_id)
            else:
                name = self._bindings.get(hotkey_id, ("?", None))[0]
                print(f"[Hotkeys] '{name}' is already taken by another application")

        self._ready.set()

        while True:
            result = _user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if result in (0, -1):   # WM_QUIT or error
                break
            if msg.message != WM_HOTKEY:
                continue
            binding = self._bindings.get(msg.wParam)
            if binding is None:
                continue
            # WM_HOTKEY counts as user input, so right now this process is
            # allowed to take the foreground. Hand that right to the whole
            # process so the Qt thread can still raise a window afterwards.
            _user32.AllowSetForegroundWindow(_ASFW_ANY)
            try:
                binding[1]()
            except Exception as exc:
                print(f"[Hotkeys] handler for '{binding[0]}' failed: {exc}")

        for hotkey_id in registered:
            _user32.UnregisterHotKey(None, hotkey_id)
