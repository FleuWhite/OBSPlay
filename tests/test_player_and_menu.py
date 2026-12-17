from __future__ import annotations

import os
import tempfile
import time
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QPA_FONTDIR", "C:/Windows/Fonts")

from PyQt6.QtCore import QEvent, QPoint, QPointF, Qt
from PyQt6.QtGui import QColor, QKeyEvent, QMouseEvent, QPixmap
from PyQt6.QtWidgets import QApplication, QVBoxLayout, QWidget

from core.config import Config
from core.event_bus import EventBus
from modules.gallery import player as player_mod
from modules.gallery.player import VideoPlayer
from modules.quick_menu.menu import QuickMenuWidget, _AudioLevelMeter, _PrimaryButton, _ReplayCard
from modules.quick_menu.module import QuickMenuModule
from ui import anim


class _FakeMediaPlayer:
    def __init__(self, duration_ms: int = 30_000) -> None:
        self._playing = False
        self._pos = 0
        self._dur = duration_ms
        self._rate = 1.0

    def isPlaying(self) -> bool:
        return self._playing

    def play(self) -> None:
        self._playing = True

    def pause(self) -> None:
        self._playing = False

    def stop(self) -> None:
        self._playing = False

    def setSource(self, _url) -> None:
        pass

    def position(self) -> int:
        return self._pos

    def setPosition(self, ms: int) -> None:
        self._pos = ms

    def duration(self) -> int:
        return self._dur

    def setPlaybackRate(self, rate: float) -> None:
        self._rate = float(rate)

    def playbackRate(self) -> float:
        return self._rate


class PlayerAndMenuTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QApplication.instance() or QApplication([])

    def _make_player(self) -> tuple[VideoPlayer, _FakeMediaPlayer]:
        vp = VideoPlayer()
        fake = _FakeMediaPlayer()
        vp._player = fake
        vp._scrubber.set_duration(fake.duration())
        vp._edit_panel.set_duration(fake.duration())
        vp._fit_to_screen()
        vp.show()
        vp.activateWindow()
        self._app.processEvents()
        return vp, fake

    def tearDown(self) -> None:
        self._app.processEvents()

    def test_audio_meter_moves_between_samples_without_jumping_or_sawtooth(self) -> None:
        meter = _AudioLevelMeter()
        try:
            with patch('modules.quick_menu.menu.time.monotonic') as clock:
                clock.return_value = 10.0
                meter.push_level(0.25)
                self.assertEqual((meter._level, meter._peak), (0.0, 0.0))
                meter.tick(0.01)
                self.assertGreater(meter._level, 0.0)
                self.assertLess(meter._level, 0.3)
                self.assertLess(meter._peak, 0.3)
                settled = []
                for frame in range(1, 201):
                    clock.return_value = 10.0 + frame * 0.01
                    if frame % 5 == 0:
                        before = meter._level, meter._peak
                        meter.push_level(0.25)
                        self.assertEqual((meter._level, meter._peak), before)
                    meter.tick(0.01)
                    if frame > 150:
                        settled.append(meter._level)
                self.assertGreater(min(settled), 0.75)
                self.assertLess(max(settled) - min(settled), 0.001)
        finally:
            meter.deleteLater()

    def test_audio_meter_fades_when_samples_stop_and_reset_clears_targets(self) -> None:
        meter = _AudioLevelMeter()
        try:
            with patch('modules.quick_menu.menu.time.monotonic') as clock:
                clock.return_value = 10.0
                meter.push_level(1.0)
                meter.tick(0.1)
                high = meter._level
                self.assertGreater(high, 0.8)
                clock.return_value = 10.3
                meter.tick(0.01)
                self.assertGreater(meter._level, 0.0)
                self.assertLess(meter._level, high)
                for frame in range(1, 201):
                    clock.return_value = 10.3 + frame * 0.01
                    meter.tick(0.01)
                self.assertEqual((meter._level, meter._peak), (0.0, 0.0))
                meter.push_level(1.0)
                meter.tick(0.01)
                meter.reset()
                meter.tick(0.1)
                self.assertEqual((meter._level, meter._peak), (0.0, 0.0))
        finally:
            meter.deleteLater()

    def test_audio_meter_response_does_not_depend_on_refresh_rate(self) -> None:
        responses = []
        for hz in (60, 120, 240):
            meter = _AudioLevelMeter()
            try:
                with patch('modules.quick_menu.menu.time.monotonic') as clock:
                    clock.return_value = 10.0
                    meter.push_level(1.0)
                    for frame in range(hz // 10):
                        clock.return_value = 10.0 + (frame + 1) / hz
                        meter.tick(1.0 / hz)
                    rising = meter._level
                    meter.push_level(0.0)
                    for frame in range(hz // 10):
                        clock.return_value = 10.1 + (frame + 1) / hz
                        meter.tick(1.0 / hz)
                    responses.append((rising, meter._level))
            finally:
                meter.deleteLater()
        for rising, falling in responses[1:]:
            self.assertAlmostEqual(rising, responses[0][0], places=6)
            self.assertAlmostEqual(falling, responses[0][1], places=6)

    def test_entrance_keeps_new_layout_after_content_grows(self) -> None:
        for finish in (False, True):
            with self.subTest(finish=finish):
                host = QWidget()
                layout = QVBoxLayout(host)
                audio, recent = QWidget(), QWidget()
                audio.setFixedHeight(50)
                recent.setFixedHeight(80)
                layout.addWidget(audio)
                layout.addWidget(recent)
                layout.addStretch()
                host.resize(440, 700)
                host.show()
                self._app.processEvents()
                handle = anim.rise([audio, recent], dy=16, ms=700)
                try:
                    # OBS audio arrives while the entrance is still running.
                    audio.setFixedHeight(210)
                    self._app.processEvents()
                    expected = recent.pos()
                    if finish:
                        handle._step(handle.start_t + 2)
                    else:
                        handle.stop()
                    self.assertEqual(recent.pos(), expected)
                    self.assertGreater(recent.y(), audio.geometry().bottom())
                    self.assertIsNone(recent.graphicsEffect())
                finally:
                    handle.stop()
                    host.close()
                    host.deleteLater()
                    self._app.processEvents()

    def test_save_replay_label_stays_in_place_across_states(self) -> None:
        button = _PrimaryButton("Save replay", "alt+f10")
        button.set_texts("Saving\u2026", "Saved")
        button.resize(196, button.height())
        button.show()
        self._app.processEvents()
        try:
            left_edges = []
            for state in ("idle", "busy", "done"):
                button.set_state(state)
                image = button.grab().toImage()
                # All three labels start with S. Look at the painted glyphs
                # in the left half, away from the shortcut/status icon.
                dark = [x for x in range(8, image.width() // 2)
                        for y in range(8, image.height() - 8)
                        if max(image.pixelColor(x, y).getRgb()[:3]) < 80]
                self.assertTrue(dark, state)
                left_edges.append(min(dark))
            self.assertEqual(left_edges, [left_edges[0]] * 3)
        finally:
            button.hide()
            button.deleteLater()
            self._app.processEvents()

    def test_late_player_callbacks_cannot_show_orphan_controls(self) -> None:
        vp, _ = self._make_player()
        try:
            vp._set_satellites(True)
            self.assertTrue(vp._osd.isVisible())
            vp.close_player(force=True)
            # A zoom landing or queued fullscreen callback can run after
            # ShareX takes focus and the linked overlay closes the player.
            vp._after_zoom_in()
            vp._set_satellites(True)
            self._app.processEvents()
            self.assertFalse(vp.isVisible())
            self.assertFalse(vp._osd.isVisible())
            self.assertTrue(all(not c.isVisible() for c in vp._corners))
        finally:
            vp.close_player(force=True)
            vp.deleteLater()
            self._app.processEvents()

    def test_player_controls_follow_focus_and_do_not_wake_in_background(self) -> None:
        vp, _ = self._make_player()
        try:
            vp._set_satellites(True)
            with patch.object(vp, "isActiveWindow", return_value=False):
                self._app.sendEvent(vp, QEvent(QEvent.Type.WindowDeactivate))
                self.assertFalse(vp._osd.isVisible())
                self.assertTrue(all(not c.isVisible() for c in vp._corners))
                vp._set_satellites(True)
                self.assertFalse(vp._osd.isVisible())
                vp._fullscreen = True
                vp._osd_wake()
                self.assertFalse(vp._osd.isVisible())
                self.assertNotEqual(vp._stack.cursor().shape(), Qt.CursorShape.BlankCursor)
                vp._fullscreen = False
            with patch.object(vp, "isActiveWindow", return_value=True):
                self._app.sendEvent(vp, QEvent(QEvent.Type.WindowActivate))
                self._app.processEvents()
                self.assertTrue(vp._osd.isVisible())
        finally:
            vp.close_player(force=True)
            vp.deleteLater()
            self._app.processEvents()

    def test_escape_closes_windowed_player_and_returns_focus_to_side_menu(self) -> None:
        menu = QuickMenuWidget()
        vp, _ = self._make_player()
        try:
            menu.show_menu()
            self._app.processEvents()
            self.assertTrue(menu._visible_target)

            reclaimed = []

            def _restore() -> None:
                if menu.isVisible() and menu._visible_target:
                    menu.raise_()
                    menu.activateWindow()
                    menu.setFocus()
                    reclaimed.append(True)

            vp.set_before_hide_callback(_restore)
            vp.show()
            vp.activateWindow()
            self._app.processEvents()

            # 1) Fullscreen -> Esc exits fullscreen only
            vp._enter_fullscreen()
            self._app.processEvents()
            self.assertTrue(vp._fullscreen)
            vp._on_escape()
            self._app.processEvents()
            self.assertFalse(vp._fullscreen)
            self.assertTrue(vp.isVisible())

            # 2) Trim selection -> Esc clears trim first
            vp._edit_panel._range_scrubber.set_in(5000)
            self.assertFalse(vp._edit_panel._range_scrubber.is_full())
            vp._on_escape()
            self._app.processEvents()
            self.assertTrue(vp._edit_panel._range_scrubber.is_full())
            self.assertTrue(vp.isVisible())

            # 3) Windowed without trim selection -> Esc closes player, menu stays open
            vp._on_escape()
            self._app.processEvents()
            self.assertFalse(vp.isVisible())
            self.assertEqual(reclaimed, [True])
            self.assertTrue(menu._visible_target)

            # 4) Second Esc in side menu -> closes side menu
            ev = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier)
            menu.keyPressEvent(ev)
            self._app.processEvents()
            self.assertFalse(menu._visible_target)
        finally:
            vp.close_player(force=True)
            menu.hide_menu(force=True)
            vp.deleteLater()
            menu.deleteLater()
            self._app.processEvents()

    def test_fullscreen_mouse_move_wakes_hidden_controls(self) -> None:
        vp, _ = self._make_player()
        # Offscreen Qt activates tool windows and drops focus when the OSD
        # hides. Model the native no-activate windows in this focused test.
        focus = patch.object(vp, "isActiveWindow", return_value=True)
        focus.start()
        self.addCleanup(focus.stop)
        try:
            vp._enter_fullscreen()
            vp._set_satellites(True)
            self._app.processEvents()
            self.assertTrue(vp._osd.isVisible())
            self.assertTrue(vp._fs_mouse_poll.isActive())

            # Controls hide after idle timeout
            vp._osd_idle()
            self.assertFalse(vp._osd.isVisible())
            self.assertEqual(vp._stack.cursor().shape(), Qt.CursorShape.BlankCursor)
            self.assertEqual(vp._poster.cursor().shape(), Qt.CursorShape.BlankCursor)

            # MouseMove on QVideoWidget's internal child widget wakes controls
            vw = getattr(vp, "_video_widget", None)
            target = (vw.findChildren(QWidget)[0]
                      if vw is not None and vw.findChildren(QWidget)
                      else vp._poster)
            if vw is not None:
                self.assertTrue(target.hasMouseTracking())
            move_ev = QMouseEvent(
                QEvent.Type.MouseMove,
                QPointF(100, 100),
                QPointF(100, 100),
                Qt.MouseButton.NoButton,
                Qt.MouseButton.NoButton,
                Qt.KeyboardModifier.NoModifier,
            )
            self._app.sendEvent(target, move_ev)
            self.assertTrue(vp._osd.isVisible())
            self.assertEqual(vp._poster.cursor().shape(), Qt.CursorShape.PointingHandCursor)

            # Polling fallback wakes controls even if native surface swallows MouseMove
            vp._osd_idle()
            self.assertFalse(vp._osd.isVisible())
            inside = vp.geometry().center()
            vp._last_fs_cursor_pos = QPoint(inside.x() - 10, inside.y() - 10)
            with patch.object(player_mod.QCursor, "pos", return_value=inside):
                vp._poll_fs_mouse()
            self.assertTrue(vp._osd.isVisible())

            vp._exit_fullscreen()
            self.assertFalse(vp._fs_mouse_poll.isActive())
        finally:
            vp.close_player(force=True)
            vp.deleteLater()
            self._app.processEvents()

    def test_space_tap_toggles_play_and_space_hold_sets_2x_speed(self) -> None:
        vp, fake = self._make_player()
        try:
            # Focus a child button to verify Space is captured window-wide
            vp._frame_btn.setFocus()
            self._app.processEvents()

            # 1) Short tap -> toggles play (starts playing at 1x)
            press = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Space, Qt.KeyboardModifier.NoModifier)
            release = QKeyEvent(QEvent.Type.KeyRelease, Qt.Key.Key_Space, Qt.KeyboardModifier.NoModifier)
            self._app.sendEvent(vp._frame_btn, press)
            self.assertTrue(vp._space_down)
            self.assertTrue(vp._space_hold_timer.isActive())
            self._app.sendEvent(vp._frame_btn, release)
            self.assertFalse(vp._space_down)
            self.assertTrue(fake.isPlaying())
            self.assertEqual(fake.playbackRate(), 1.0)

            # 2) Hold Space while playing at 1.5x -> switches to 2x, restores 1.5x on release
            vp._playback_rate = 1.5
            fake.setPlaybackRate(1.5)
            self._app.sendEvent(vp._frame_btn, QKeyEvent(
                QEvent.Type.KeyPress, Qt.Key.Key_Space, Qt.KeyboardModifier.NoModifier))
            # Auto-repeat events while held are ignored
            self._app.sendEvent(vp._frame_btn, QKeyEvent(
                QEvent.Type.KeyPress, Qt.Key.Key_Space, Qt.KeyboardModifier.NoModifier, "", True))
            vp._begin_space_boost()
            self.assertTrue(vp._space_boosted)
            self.assertEqual(fake.playbackRate(), 2.0)
            self.assertEqual(vp._speed_lbl.text(), "2×")
            self.assertTrue(fake.isPlaying())

            self._app.sendEvent(vp._frame_btn, QKeyEvent(
                QEvent.Type.KeyRelease, Qt.Key.Key_Space, Qt.KeyboardModifier.NoModifier))
            self.assertFalse(vp._space_boosted)
            self.assertEqual(fake.playbackRate(), 1.5)
            self.assertEqual(vp._speed_lbl.text(), "1.5×")
            self.assertTrue(fake.isPlaying())

            # 3) Hold Space while paused -> plays at 2x, pauses & restores 1.5x on release
            fake.pause()
            self.assertFalse(fake.isPlaying())
            self._app.sendEvent(vp, QKeyEvent(
                QEvent.Type.KeyPress, Qt.Key.Key_Space, Qt.KeyboardModifier.NoModifier))
            vp._begin_space_boost()
            self.assertTrue(fake.isPlaying())
            self.assertEqual(fake.playbackRate(), 2.0)
            self._app.sendEvent(vp, QKeyEvent(
                QEvent.Type.KeyRelease, Qt.Key.Key_Space, Qt.KeyboardModifier.NoModifier))
            self.assertFalse(fake.isPlaying())
            self.assertEqual(fake.playbackRate(), 1.5)

            # 4) Window deactivation while holding Space cancels boost cleanly
            fake.play()
            self._app.sendEvent(vp, QKeyEvent(
                QEvent.Type.KeyPress, Qt.Key.Key_Space, Qt.KeyboardModifier.NoModifier))
            vp._begin_space_boost()
            self.assertEqual(fake.playbackRate(), 2.0)
            self._app.sendEvent(vp, QEvent(QEvent.Type.WindowDeactivate))
            self.assertFalse(vp._space_down)
            self.assertFalse(vp._space_boosted)
            self.assertEqual(fake.playbackRate(), 1.5)
            self.assertTrue(fake.isPlaying())
        finally:
            vp.close_player(force=True)
            vp.deleteLater()
            self._app.processEvents()

    def test_replay_card_hides_disabling_hint_when_active(self) -> None:
        card = _ReplayCard(lambda: 0.0)
        try:
            card.show()
            card.set_values(active=True, kept_s=300.0, max_s=300.0)
            self.assertFalse(card._hint.isVisible())
            self.assertNotIn("Disabling", card._hint.text())

            card.set_values(active=False, kept_s=0.0, max_s=300.0)
            self.assertTrue(card._hint.isVisible())
            self.assertIn("5:00", card._hint.text())
        finally:
            card.deleteLater()
            self._app.processEvents()

    def test_audio_card_and_mic_guard_auto_restore(self) -> None:
        class _FakeOBS:
            def __init__(self) -> None:
                self.connected = True
                self.muted_calls: list[tuple[str, bool]] = []
                self.volume_calls: list[tuple[str, float]] = []
                self.device_calls: list[tuple[str, str]] = []
                self.meters_calls: list[bool] = []
                self.inputs = [
                    {
                        "name": "Mic/Aux",
                        "label": "Mic",
                        "kind": "wasapi_input_capture",
                        "is_mic": True,
                        "is_desktop": False,
                        "muted": False,
                        "volume_mul": 1.0,
                        "volume_db": 0.0,
                        "device_id": "default",
                        "device_name": "Default",
                        "devices": [
                            {"id": "default", "name": "Default", "enabled": True},
                            {"id": "dev-usb-mic", "name": "Microphone (USB Audio Device)", "enabled": True},
                        ],
                    },
                    {
                        "name": "Desktop Audio",
                        "label": "Desktop",
                        "kind": "wasapi_output_capture",
                        "is_mic": False,
                        "is_desktop": True,
                        "muted": False,
                        "volume_mul": 0.5,
                        "volume_db": -6.0,
                        "device_id": "",
                        "device_name": "",
                        "devices": [],
                    },
                ]

            def send_command(self, _cmd: str) -> None:
                pass

            def audio_inputs(self) -> list[dict]:
                return [dict(i) for i in self.inputs]

            def set_input_mute(self, name: str, muted: bool) -> None:
                self.muted_calls.append((name, muted))

            def set_input_volume(self, name: str, mul: float) -> None:
                self.volume_calls.append((name, mul))

            def set_input_device(self, name: str, dev_id: str) -> None:
                self.device_calls.append((name, dev_id))

            def set_volume_meters_enabled(self, enabled: bool) -> None:
                self.meters_calls.append(bool(enabled))

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(os.path.join(tmp, "config.json"))
            cfg.update("audio", {
                "pinned_mic_input": "Mic/Aux",
                "pinned_mic_id": "dev-usb-mic",
                "pinned_mic_name": "Microphone (USB Audio Device)",
                "auto_restore_mic": True,
            })
            cfg.save()

            bus = EventBus()
            restored_events: list[dict] = []
            drifted_events: list[dict] = []
            bus.subscribe("obs.mic_restored", lambda **kw: restored_events.append(kw))
            bus.subscribe("obs.mic_drifted", lambda **kw: drifted_events.append(kw))

            obs = _FakeOBS()
            mod = QuickMenuModule(cfg, bus, obs)
            mod.start()
            try:
                # 1) Mic drifted to "default" while pinned USB mic is available -> auto-restores
                inputs = obs.audio_inputs()
                did_restore = mod._check_mic_guard(inputs)
                self.assertTrue(did_restore)
                self.assertEqual(obs.device_calls, [("Mic/Aux", "dev-usb-mic")])
                self.assertEqual(len(restored_events), 1)
                self.assertEqual(inputs[0]["device_id"], "dev-usb-mic")

                # 2) Push to card, verify mic controls belong strictly to Mic row
                mod._widget.set_connected(True)
                mod._widget.set_audio_inputs(inputs, mod._audio_cfg())
                self._app.processEvents()
                card = mod._widget._audio
                self.assertIn("Mic/Aux", card._rows)
                self.assertIn("Desktop Audio", card._rows)
                mic_row = card._rows["Mic/Aux"]
                desk_row = card._rows["Desktop Audio"]
                self.assertIsNotNone(mic_row._mic_pill)
                self.assertIsNotNone(mic_row._lock_btn)
                self.assertIsNone(desk_row._mic_pill)
                self.assertIsNone(desk_row._lock_btn)
                self.assertTrue(mic_row._alert.isHidden())

                # Live VU level meters update per source and toggle with menu visibility
                mod._on_menu_shown()
                self.assertEqual(obs.meters_calls[-1], True)
                bus.emit("obs.volume_meters", levels={"Mic/Aux": 0.25, "Desktop Audio": 0.6})
                self._app.processEvents()
                card._last_tick = time.monotonic() - 0.1
                card.tick_meters()
                self.assertGreater(mic_row._meter._level, 0.5)
                self.assertGreater(desk_row._meter._level, 0.8)
                mod._on_menu_hidden()
                self.assertEqual(obs.meters_calls[-1], False)

                mic_row._toggle_mute()
                self.assertEqual(obs.muted_calls, [("Mic/Aux", True)])
                self.assertEqual(mic_row._db_lbl.text(), "MUTED")

                # 3) Locked mic offline -> emits obs.mic_drifted and shows amber banner in Mic row
                offline_inputs = obs.audio_inputs()
                offline_inputs[0]["devices"] = [
                    {"id": "default", "name": "Default", "enabled": True},
                ]
                did_restore = mod._check_mic_guard(offline_inputs)
                self.assertFalse(did_restore)
                self.assertEqual(len(drifted_events), 1)
                mod._widget.set_audio_inputs(offline_inputs, mod._audio_cfg())
                mod._widget.setFixedHeight(1040)
                mod._widget.show()
                self._app.processEvents()
                # Exercise paintEvent across every AudioCard + QuickMenuWidget child
                self.assertFalse(mod._widget.grab().isNull())
                self.assertFalse(mic_row._alert.isHidden())
                self.assertIn("offline", mic_row._alert._lbl.text().lower())

                # 4) Selecting "default" explicitly unpins the mic
                mod._on_select_mic_device("Mic/Aux", "default", "Default")
                self.assertEqual(cfg.get("audio", "pinned_mic_id"), "")
            finally:
                mod.stop()
                self._app.processEvents()

    def test_recent_grid_dynamic_rows_and_starred_tab(self) -> None:
        menu = QuickMenuWidget()
        try:
            now = time.time()
            px = QPixmap(64, 36)
            px.fill(QColor(40, 50, 60))
            vids = [
                {
                    "path": f"D:/clips/clip_{i}.mp4",
                    "filename": f"clip_{i}.mp4",
                    "game": f"Game {i}",
                    "size_bytes": 10_000_000,
                    "mtime": now - i * 60,
                    "pixmap": px,
                    "duration_s": 30.0,
                    "duration_str": "00:30",
                    "kind": "video",
                }
                for i in range(9)
            ]
            starred = {vids[1]["path"], vids[4]["path"]}
            menu.set_star_checker(lambda p: p in starred)
            menu._gallery_strip.set_max_rows(3)
            menu.update_gallery_videos(vids)
            self._app.processEvents()

            # All 9 cells visible in 3x3 mode
            visible_recent = sum(1 for c in menu._gallery_strip._cells if not c.isHidden())
            self.assertEqual(visible_recent, 9)
            self.assertEqual(menu._tab_starred._text, "STARRED · 2")

            # Switch to Starred tab -> only 1 row (3 slots, 2 filled) shown
            menu._set_clip_filter("starred")
            self._app.processEvents()
            visible_starred = sum(1 for c in menu._gallery_strip._cells if not c.isHidden())
            self.assertEqual(visible_starred, 3)
            self.assertEqual(menu._gallery_strip._thumbs[0]._video["path"], vids[1]["path"])
            self.assertEqual(menu._gallery_strip._thumbs[1]._video["path"], vids[4]["path"])
            self.assertIsNone(menu._gallery_strip._thumbs[2]._video)

            # Modal suspension blocks autoclose
            menu._visible_target = True
            menu._autoclose_armed = True
            menu.set_modal_active(True)
            self.assertTrue(menu._autoclose_suspended())
            menu.set_modal_active(False)
            self.assertFalse(menu._autoclose_suspended())
        finally:
            menu.hide_menu(force=True)
            menu.deleteLater()
            self._app.processEvents()


if __name__ == "__main__":
    unittest.main()
