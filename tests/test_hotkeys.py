from __future__ import annotations

import ctypes
import unittest
from unittest.mock import patch

from core import hotkeys as H


class HotkeyConflictTests(unittest.TestCase):
    def _manager(self):
        manager = H.HotkeyManager()
        manager.bind('alt+f10', lambda: None, 'Save Replay')
        manager._thread_id = 1234
        hotkey_id = manager._pending[0][0]
        manager._fallback[(H.MOD_ALT, 0x79)] = hotkey_id
        return manager, hotkey_id

    def _event(self, manager, message, vk=0x79):
        event = H._KeyboardEvent(vkCode=vk)
        return manager._keyboard_event(0, message, ctypes.addressof(event))

    def test_conflicted_chord_posts_once_and_consumes_its_release(self):
        manager, hotkey_id = self._manager()
        with patch.object(manager, '_modifiers', return_value=H.MOD_ALT), \
                patch.object(H._user32, 'PostThreadMessageW', return_value=True) as post, \
                patch.object(H._user32, 'CallNextHookEx') as forward:
            self.assertEqual(self._event(manager, H.WM_SYSKEYDOWN), 1)
            self.assertEqual(self._event(manager, H.WM_SYSKEYDOWN), 1)
            # Alt may be released before F10. Still consume the claimed key-up.
            manager._modifiers.return_value = 0
            self.assertEqual(self._event(manager, H.WM_KEYUP), 1)
            post.assert_called_once_with(1234, H.WM_HOTKEY, hotkey_id, 0)
            forward.assert_not_called()
            self.assertEqual(manager._held, set())

    def test_other_keys_and_additional_modifiers_are_not_intercepted(self):
        manager, _ = self._manager()
        with patch.object(manager, '_modifiers', return_value=H.MOD_ALT), \
                patch.object(H._user32, 'PostThreadMessageW') as post, \
                patch.object(H._user32, 'CallNextHookEx', return_value=17) as forward:
            self.assertEqual(self._event(manager, H.WM_KEYDOWN, vk=0x41), 17)
            manager._modifiers.return_value = H.MOD_ALT | H.MOD_SHIFT
            self.assertEqual(self._event(manager, H.WM_SYSKEYDOWN), 17)
            post.assert_not_called()
            self.assertEqual(forward.call_count, 2)

    def test_failed_dispatch_leaves_the_original_shortcut_available(self):
        manager, _ = self._manager()
        with patch.object(manager, '_modifiers', return_value=H.MOD_ALT), \
                patch.object(H._user32, 'PostThreadMessageW', return_value=False), \
                patch.object(H._user32, 'CallNextHookEx', return_value=9):
            self.assertEqual(self._event(manager, H.WM_SYSKEYDOWN), 9)
            self.assertEqual(manager._held, set())

    def test_duplicate_combinations_are_rejected(self):
        manager, _ = self._manager()
        self.assertFalse(manager.bind('ALT+F10', lambda: None, 'Duplicate'))
        self.assertEqual(len(manager._pending), 1)

    def test_pump_installs_fallback_only_for_conflicts_and_cleans_it_up(self):
        manager = H.HotkeyManager()
        manager.bind('ctrl+shift+f8', lambda: None, 'Native')
        manager.bind('alt+f10', lambda: None, 'Conflict')
        native_id, fallback_id = (item[0] for item in manager._pending)
        installed = []

        def hook(*_):
            installed.append(dict(manager._fallback))
            return 99

        with patch.object(H._user32, 'RegisterHotKey', side_effect=[True, False]), \
                patch.object(H.ctypes, 'get_last_error', return_value=1409), \
                patch.object(H._user32, 'SetWindowsHookExW', side_effect=hook), \
                patch.object(H._user32, 'GetMessageW', return_value=0), \
                patch.object(H._user32, 'UnhookWindowsHookEx') as unhook, \
                patch.object(H._user32, 'UnregisterHotKey') as unregister:
            manager._pump()
        self.assertEqual(installed, [{(H.MOD_ALT, 0x79): fallback_id}])
        unhook.assert_called_once_with(99)
        unregister.assert_called_once_with(None, native_id)
        self.assertEqual(manager._fallback, {})
        self.assertIsNone(manager._hook_proc)

    def test_non_conflict_errors_do_not_install_a_keyboard_hook(self):
        manager = H.HotkeyManager()
        manager.bind('alt+f10', lambda: None)
        with patch.object(H._user32, 'RegisterHotKey', return_value=False), \
                patch.object(H.ctypes, 'get_last_error', return_value=5), \
                patch.object(H._user32, 'SetWindowsHookExW') as hook, \
                patch.object(H._user32, 'GetMessageW', return_value=0):
            manager._pump()
        hook.assert_not_called()


if __name__ == '__main__':
    unittest.main()
