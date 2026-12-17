"""
Global hotkeys via Win32 RegisterHotKey with a keyboard-hook conflict fallback.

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
WM_KEYDOWN, WM_KEYUP = 0x0100, 0x0101
WM_SYSKEYDOWN, WM_SYSKEYUP = 0x0104, 0x0105
_WH_KEYBOARD_LL = 13
_ERROR_HOTKEY_ALREADY_REGISTERED = 1409
_PM_NOREMOVE = 0x0000

_ASFW_ANY = 0xFFFFFFFF

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)


class _KeyboardEvent(ctypes.Structure):
    _fields_ = [
        ("vkCode", ctypes.wintypes.DWORD),
        ("scanCode", ctypes.wintypes.DWORD),
        ("flags", ctypes.wintypes.DWORD),
        ("time", ctypes.wintypes.DWORD),
        ("dwExtraInfo", ctypes.wintypes.WPARAM),
    ]


_KeyboardProc = ctypes.WINFUNCTYPE(
    ctypes.c_ssize_t, ctypes.c_int, ctypes.wintypes.WPARAM, ctypes.wintypes.LPARAM)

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
_user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
_user32.GetAsyncKeyState.restype = ctypes.c_short
_user32.SetWindowsHookExW.argtypes = [
    ctypes.c_int, _KeyboardProc, ctypes.wintypes.HINSTANCE, ctypes.wintypes.DWORD,
]
_user32.SetWindowsHookExW.restype = ctypes.wintypes.HANDLE
_user32.CallNextHookEx.argtypes = [
    ctypes.wintypes.HANDLE, ctypes.c_int, ctypes.wintypes.WPARAM, ctypes.wintypes.LPARAM,
]
_user32.CallNextHookEx.restype = ctypes.c_ssize_t
_user32.UnhookWindowsHookEx.argtypes = [ctypes.wintypes.HANDLE]
_user32.UnhookWindowsHookEx.restype = ctypes.wintypes.BOOL
_kernel32.GetCurrentThreadId.argtypes = []
_kernel32.GetCurrentThreadId.restype = ctypes.wintypes.DWORD
_kernel32.GetModuleHandleW.argtypes = [ctypes.wintypes.LPCWSTR]
_kernel32.GetModuleHandleW.restype = ctypes.wintypes.HMODULE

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
        self._fallback: dict[tuple[int, int], int] = {}
        self._held: set[int] = set()
        self._hook = None
        self._hook_proc = None  # Keep the ctypes callback alive until unhooked.

    # ------------------------------------------------------------------ registration

    def bind(self, hotkey: str, callback: Callable[[], None], name: str = "") -> bool:
        """Queue a binding. Call before start(); returns False if unparseable."""
        parsed = parse_hotkey(hotkey)
        if parsed is None:
            print(f"[Hotkeys] could not parse '{hotkey}'")
            return False
        modifiers, vk = parsed
        if any((m & ~MOD_NOREPEAT, key) == parsed for _, m, key in self._pending):
            print(f"[Hotkeys] '{name or hotkey}' duplicates an existing binding")
            return False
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
        self._ready.clear()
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

    def _modifiers(self) -> int:
        modifiers = 0
        for flag, keys in ((MOD_ALT, (0x12,)), (MOD_CONTROL, (0x11,)),
                           (MOD_SHIFT, (0x10,)), (MOD_WIN, (0x5B, 0x5C))):
            if any(_user32.GetAsyncKeyState(key) & 0x8000 for key in keys):
                modifiers |= flag
        return modifiers

    def _keyboard_event(self, code: int, message: int, address: int) -> int:
        """Only claim failed bindings. Dispatch work through the pump queue.

        A matching key-down and its repeats/key-up are consumed so a recorder
        that already registered the shortcut cannot execute it as well. Other
        keystrokes pass straight through; no key history or text is retained.
        """
        if code >= 0:
            try:
                vk = ctypes.cast(address, ctypes.POINTER(_KeyboardEvent)).contents.vkCode
                if message in (WM_KEYUP, WM_SYSKEYUP):
                    if vk in self._held:
                        self._held.discard(vk)
                        return 1
                elif message in (WM_KEYDOWN, WM_SYSKEYDOWN):
                    if vk in self._held:
                        return 1
                    hotkey_id = self._fallback.get((self._modifiers(), vk))
                    if hotkey_id is not None and _user32.PostThreadMessageW(
                            self._thread_id, WM_HOTKEY, hotkey_id, 0):
                        self._held.add(vk)
                        return 1
            except Exception:
                # A hook must never raise through ctypes into Windows.
                pass
        return int(_user32.CallNextHookEx(self._hook, code, message, address))

    def _install_fallback(self) -> None:
        if not self._fallback:
            return
        self._hook_proc = _KeyboardProc(self._keyboard_event)
        self._hook = _user32.SetWindowsHookExW(
            _WH_KEYBOARD_LL, self._hook_proc, _kernel32.GetModuleHandleW(None), 0)
        if not self._hook:
            print(f"[Hotkeys] conflict fallback failed: Win32 {ctypes.get_last_error()}")
            self._hook_proc = None
            self._fallback.clear()
        else:
            for hotkey_id in self._fallback.values():
                print(f"[Hotkeys] '{self._bindings[hotkey_id][0]}' uses conflict fallback")

    def _pump(self) -> None:
        self._thread_id = int(_kernel32.GetCurrentThreadId())

        # Force Win32 to create this thread's message queue before signalling
        # _ready so an immediate stop() PostThreadMessageW(WM_QUIT) cannot miss.
        msg = ctypes.wintypes.MSG()
        _user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, _PM_NOREMOVE)

        registered: list[int] = []
        try:
            for hotkey_id, modifiers, vk in self._pending:
                if _user32.RegisterHotKey(None, hotkey_id, modifiers, vk):
                    registered.append(hotkey_id)
                elif ctypes.get_last_error() == _ERROR_HOTKEY_ALREADY_REGISTERED:
                    self._fallback[(modifiers & ~MOD_NOREPEAT, vk)] = hotkey_id
                else:
                    name = self._bindings[hotkey_id][0]
                    print(f"[Hotkeys] '{name}' failed: Win32 {ctypes.get_last_error()}")
            self._install_fallback()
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
                # Both RegisterHotKey and the hook represent user input. Hand
                # foreground permission to the Qt thread before it raises UI.
                _user32.AllowSetForegroundWindow(_ASFW_ANY)
                try:
                    binding[1]()
                except Exception as exc:
                    print(f"[Hotkeys] handler for '{binding[0]}' failed: {exc}")
        finally:
            if self._hook:
                _user32.UnhookWindowsHookEx(self._hook)
                self._hook = None
            self._hook_proc = None
            self._fallback.clear()
            self._held.clear()
            for hotkey_id in registered:
                _user32.UnregisterHotKey(None, hotkey_id)
            self._ready.set()
