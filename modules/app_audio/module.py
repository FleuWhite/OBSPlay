"""
App Audio Capture — keep a process-audio source pointed at whatever the user is
actually playing, on its own recording track.

Ported out of the OBS script; the source is now created and retargeted through
obs-websocket instead of the obspython API.

Two fixes over the original while porting:
  * the match-priority key is ``priority`` (what OBS itself writes) — the old
    ``window_match_priority`` was silently ignored, so matching fell back to
    window title and broke whenever a game changed its title;
  * the source is only recreated when it is genuinely absent, instead of on
    every settings change.

Requires OBS 29+ on Windows for the wasapi_process_output_capture source.
"""
from __future__ import annotations

import threading
import time

from core.config import Config
from core.event_bus import EventBus
from core.winapi import get_foreground_app

_INPUT_KIND = "wasapi_process_output_capture"
_POLL_SECONDS = 0.5

# Match the capture by executable name — titles change mid-game.
_MATCH_BY_EXECUTABLE = 2

# Never treat these as "the app the user is playing".
_IGNORE_EXES = frozenset({
    "obs64.exe", "obs32.exe", "obs.exe",
    "obsplay.exe",
    "python.exe", "pythonw.exe",
    "explorer.exe",
    "searchhost.exe", "searchapp.exe",
    "shellexperiencehost.exe", "startmenuexperiencehost.exe",
    "applicationframehost.exe", "systemsettings.exe",
    "textinputhost.exe", "lockapp.exe",
    "taskmgr.exe", "perfmon.exe",
})


class AppAudioModule:
    def __init__(self, config: Config, bus: EventBus, ws) -> None:
        self._config = config
        self._bus = bus
        self._ws = ws

        self._thread: threading.Thread | None = None
        self._running = False

        self._current_exe: str | None = None     # what the source is pointed at
        self._candidate_exe: str | None = None   # waiting out the debounce
        self._candidate_since = 0.0

    # ------------------------------------------------------------------ lifecycle

    def start(self) -> None:
        if not self._settings().get("enabled", False):
            return
        self._running = True
        self._thread = threading.Thread(target=self._loop, daemon=True, name="AppAudioTracker")
        self._thread.start()

    def stop(self) -> None:
        self._running = False

    def reset(self) -> None:
        """Force re-detection, e.g. after the user changes the target track."""
        self._current_exe = None
        self._candidate_exe = None

    # ------------------------------------------------------------------ settings

    def _settings(self) -> dict:
        return self._config.get("app_audio_capture") or {}

    # ------------------------------------------------------------------ polling

    def _loop(self) -> None:
        while self._running:
            try:
                self._tick()
            except Exception as exc:
                print(f"[AppAudio] tracker error: {exc}")
            time.sleep(_POLL_SECONDS)

    def _tick(self) -> None:
        settings = self._settings()
        if not settings.get("enabled", False):
            return

        app = get_foreground_app()
        if not app or not app["exe"]:
            return

        exe = app["exe"].lower()
        if exe in _IGNORE_EXES:
            return

        if exe == self._current_exe:
            self._candidate_exe = None   # came back before the switch fired
            return

        now = time.monotonic()
        if exe != self._candidate_exe:
            self._candidate_exe = exe
            self._candidate_since = now
            return

        if now - self._candidate_since >= settings.get("debounce", 8):
            self._candidate_exe = None
            if self._retarget(app, settings):
                self._current_exe = exe

    # ------------------------------------------------------------------ OBS plumbing

    def _retarget(self, app: dict, settings: dict) -> bool:
        """Point the capture source at *app*. Returns True on success."""
        if not self._ws.connected:
            return False

        name = settings.get("source_name", "App Audio (Auto)")
        track = int(settings.get("track", 5))
        window = f"{app['title']}:{app['class']}:{app['exe']}"
        input_settings = {"window": window, "priority": _MATCH_BY_EXECUTABLE}

        inputs = self._ws.request("GetInputList") or {}
        exists = any(i.get("inputName") == name for i in inputs.get("inputs", []))

        if exists:
            if self._ws.request("SetInputSettings", {
                "inputName": name,
                "inputSettings": input_settings,
                "overlay": True,
            }) is None:
                return False
        else:
            scene = (self._ws.request("GetCurrentProgramScene") or {}).get("sceneName")
            if not scene:
                return False
            if self._ws.request("CreateInput", {
                "sceneName": scene,
                "inputName": name,
                "inputKind": _INPUT_KIND,
                "inputSettings": input_settings,
                "sceneItemEnabled": True,
            }) is None:
                print("[AppAudio] could not create the process-audio source (needs OBS 29+)")
                return False

        # Route to the dedicated track only, so the editor can mute game audio
        # independently of voice chat.
        self._ws.request("SetInputAudioTracks", {
            "inputName": name,
            "inputAudioTracks": {str(t): (t == track) for t in range(1, 7)},
        })

        print(f"[AppAudio] capturing {app['exe']} on track {track}")
        if settings.get("notify", True):
            self._bus.emit("obs.aac_switched", exe=app["exe"])
        return True
