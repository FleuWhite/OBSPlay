"""End-to-end offscreen run of every OBSPlay module against a fake OBS.

Run by tests/test_app_smoke.py in a fresh interpreter, because module-level
cache paths are fixed at import time.  Isolated: LOCALAPPDATA and the
recordings folder are temp folders; nothing touches the real OBS, the
registry, or autostart.  Prints one line per step and "ERRORS: N".
"""
from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
import traceback

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix="obsplay_smoke_")
os.environ["LOCALAPPDATA"] = os.path.join(TMP, "lad")
os.environ["QT_QPA_PLATFORM"] = "offscreen"
os.environ["QT_QPA_FONTDIR"] = "C:/Windows/Fonts"
os.makedirs(os.environ["LOCALAPPDATA"], exist_ok=True)
sys.path.insert(0, ROOT)

ERRORS: list[str] = []
QT_WARN: list[str] = []


def _hook(exc_type, exc, tb):
    ERRORS.append("".join(traceback.format_exception(exc_type, exc, tb)))


sys.excepthook = _hook
threading.excepthook = lambda a: ERRORS.append(
    f"[thread {a.thread.name if a.thread else '?'}] "
    + "".join(traceback.format_exception(a.exc_type, a.exc_value, a.exc_traceback)))

from PyQt6.QtCore import QtMsgType, qInstallMessageHandler  # noqa: E402


def _qt_msg(mode, ctx, msg):
    if mode in (QtMsgType.QtWarningMsg, QtMsgType.QtCriticalMsg, QtMsgType.QtFatalMsg):
        QT_WARN.append(msg)


qInstallMessageHandler(_qt_msg)

from PyQt6.QtWidgets import QApplication  # noqa: E402

from core import paths  # noqa: E402
from core.config import Config  # noqa: E402
from core.event_bus import EventBus  # noqa: E402

app = QApplication([])


def pump(seconds: float, until=None) -> bool:
    end = time.time() + seconds
    while time.time() < end:
        app.processEvents()
        if until is not None and until():
            return True
        time.sleep(0.01)
    return until() if until is not None else True


# ── media fixtures ───────────────────────────────────────────────────────────
ff = paths.bundled_ffmpeg()
assert ff, "bundled ffmpeg missing"
rec = os.path.join(TMP, "rec")
game = os.path.join(rec, "Some Game")
os.makedirs(game)
import subprocess  # noqa: E402

clips = []
for i, secs in enumerate((6, 4)):
    out = os.path.join(game if i == 0 else rec, f"Replay {i}.mp4")
    subprocess.run([
        ff, "-y", "-v", "error",
        "-f", "lavfi", "-i", f"testsrc=size=640x360:rate=30:duration={secs}",
        "-f", "lavfi", "-i", f"sine=f=440:duration={secs}",
        "-f", "lavfi", "-i", f"sine=f=880:duration={secs}",
        "-map", "0", "-map", "1", "-map", "2",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", out,
    ], check=True, creationflags=0x08000000)
    clips.append(out)

cfg = Config(paths.config_path())
cfg.update("gallery", {"recordings_path": rec})
cfg.save()


class FakeOBS:
    connected = True

    def __init__(self):
        self.calls = []

    def send_command(self, cmd):
        self.calls.append(cmd)

    def request(self, *a, **k):
        self.calls.append(a)
        return {}

    def audio_inputs(self):
        return [{
            "name": "Mic/Aux", "label": "Mic", "kind": "wasapi_input_capture",
            "is_mic": True, "is_desktop": False, "muted": False,
            "volume_mul": 1.0, "volume_db": 0.0, "device_id": "default",
            "device_name": "Default",
            "devices": [{"id": "default", "name": "Default", "enabled": True}],
        }]

    def __getattr__(self, name):
        def _noop(*a, **k):
            self.calls.append((name, a))
            return None
        return _noop


class FakeHotkeys:
    def bind(self, *a, **k):
        pass

    def unbind(self, *a, **k):
        pass

    def start(self):
        pass

    def stop(self):
        pass

    def __getattr__(self, name):
        return lambda *a, **k: None


from modules.notifications.module import NotificationsModule  # noqa: E402
from modules.status_indicator.module import StatusIndicatorModule  # noqa: E402
from modules.quick_menu.module import QuickMenuModule  # noqa: E402
from modules.gallery.module import GalleryModule  # noqa: E402
from modules.smart_folders.module import SmartFoldersModule  # noqa: E402
from modules.app_audio.module import AppAudioModule  # noqa: E402

bus = EventBus()
ws = FakeOBS()
steps: list[str] = []


def step(name, fn):
    try:
        fn()
        steps.append(f"ok   {name}")
    except Exception:
        steps.append(f"FAIL {name}")
        ERRORS.append(f"[{name}] " + traceback.format_exc())


mods = {}
step("notifications.start", lambda: mods.setdefault("n", NotificationsModule(cfg, bus)).start())
step("status.start", lambda: mods.setdefault("s", StatusIndicatorModule(cfg, bus)).start())
step("quick_menu.start", lambda: mods.setdefault(
    "q", QuickMenuModule(cfg, bus, ws, FakeHotkeys(), on_open_settings=lambda: None)).start())
step("gallery.start", lambda: mods.setdefault("g", GalleryModule(cfg, bus)).start(mods["q"]))
step("smart_folders.start", lambda: mods.setdefault("sf", SmartFoldersModule(cfg, bus)).start())
step("app_audio.start", lambda: mods.setdefault("a", AppAudioModule(cfg, bus, ws)).start())

g = mods.get("g")
q = mods.get("q")

step("obs events", lambda: (
    bus.emit("obs.connected"),
    bus.emit("obs.replay_buffer_started"),
    bus.emit("obs.recording_started"),
    pump(0.3),
    bus.emit("obs.recording_stopped", path=""),
    bus.emit("obs.disconnected"),
    pump(0.3),
    bus.emit("obs.connected"),
))

step("scan", lambda: pump(15, lambda: len(getattr(g, "_videos", []) or []) >= 2) or
     (_ for _ in ()).throw(AssertionError(f"scan found {len(g._videos or [])} clips")))
step("thumbs", lambda: pump(20, lambda: all(v.get("pixmap") is not None for v in g._videos)) or
     (_ for _ in ()).throw(AssertionError("thumbnails not delivered")))

step("show menu", lambda: (q._widget.show_menu(), pump(0.8)))
step("show panel", lambda: (g._show_panel(), pump(1.0)))
# Offscreen windows never get focus, so focus-loss autoclose would close the
# panel (and with it the player) under the test; hold it open like a modal does.
g._panel.set_modal_active(True)
q._widget.set_modal_active(True)


def _hover_tiles():
    from modules.gallery.panel import _ThumbCard
    cards = g._panel.findChildren(_ThumbCard)
    assert cards, "no cards in panel"
    c = cards[0]
    c._hovered = True
    c._begin_preview() if hasattr(c, "_begin_preview") else None
    pump(3)


step("hover tile", _hover_tiles)


def _disclosure():
    from ui.controls import Disclosure
    d = Disclosure("Advanced")
    d.show()
    d.set_open(True)
    pump(0.6)
    d.set_open(False)
    pump(0.2)
    d.deleteLater()


step("disclosure toggle", _disclosure)

video = next(v for v in g._videos if v["path"] == clips[0])
step("open player", lambda: (g._show_player(video), pump(6, lambda: bool(
    g._player._edit_panel._lanes) and g._player._edit_panel.peaks_in_flight() == 0))
     or (_ for _ in ()).throw(AssertionError(
         f"lanes={len(g._player._edit_panel._lanes)} "
         f"peaks_in_flight={g._player._edit_panel.peaks_in_flight()}")))

step("poster", lambda: pump(5, lambda: g._player._poster._px is not None) or
     (_ for _ in ()).throw(AssertionError("poster never set")))

step("filmstrip", lambda: pump(8, lambda: bool(g._player._edit_panel._range_scrubber._frames)) or
     (_ for _ in ()).throw(AssertionError("filmstrip empty")))


def _trim():
    ep = g._player._edit_panel
    rs = ep._range_scrubber
    rs.set_in(1000) if hasattr(rs, "set_in") else None
    rs.set_out(3000) if hasattr(rs, "set_out") else None
    ep._do_export()
    ok = pump(30, lambda: ep._active is None and not ep._queue)
    assert ok, "export never finished"
    trimmed = os.path.join(rec, "trimmed")
    assert os.path.isdir(trimmed) and os.listdir(trimmed), f"no trimmed output; rec={sorted(os.listdir(rec))}"


step("export trim", _trim)


def _frame():
    g._player._save_frame()
    shots = os.path.join(rec, "screenshots")
    ok = pump(20, lambda: os.path.isdir(shots) and any(f.endswith(".png") for f in os.listdir(shots)))
    assert ok, "frame not saved"
    g._player._save_frame()
    ok = pump(20, lambda: len([f for f in os.listdir(shots) if f.endswith(".png")]) >= 2)
    assert ok, f"second frame overwrote first: {os.listdir(shots)}"


step("save frame x2", _frame)

step("switch clip", lambda: (g._show_player(next(v for v in g._videos if v["path"] == clips[1])),
                             pump(6, lambda: g._player._edit_panel.peaks_in_flight() == 0)))
step("close player", lambda: (g._player.close_player(force=True), pump(0.8)))
step("hide panel", lambda: (g._panel.set_modal_active(False), q._widget.set_modal_active(False), g._panel.hide_panel(), pump(0.8)))
step("hide menu", lambda: (q._widget.hide_menu(), pump(0.8)))
step("test toast", lambda: (mods["n"].show_test(), pump(1.0)) if hasattr(mods["n"], "show_test") else None)

for key in ("a", "sf", "g", "q", "s", "n"):
    m = mods.get(key)
    if m is not None:
        step(f"stop {key}", m.stop)
pump(0.5)

print("\n".join(steps))
print(f"\nERRORS: {len(ERRORS)}")
for e in ERRORS:
    print(e)
interesting = [w for w in QT_WARN if "QFont" not in w and "propagateSizeHints" not in w]
print(f"QT WARNINGS: {len(interesting)}")
for w in sorted(set(interesting))[:40]:
    print("  ", w)
import shutil
shutil.rmtree(TMP, ignore_errors=True)
sys.stdout.flush(); sys.stderr.flush(); os._exit(0)
