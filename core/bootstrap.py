"""
Idempotent "make OBS ready" routine.

Called on every launch.  The expensive path — closing OBS, rewriting config,
restarting — only runs when something is actually missing, which in practice
means the very first run.  Afterwards this reduces to "is the websocket on and
is OBS up?".

The setup-version marker is what keeps that promise: without it, re-asserting
the profile choice on every launch would fight a user who switched profiles by
hand and turn into a restart loop.
"""
from __future__ import annotations

import os
import time
from typing import Callable

from core import obs_backup, obs_launcher, obs_locator, obs_setup
from core.version import OBS_PROFILE_SCHEMA_VERSION

# Bump when setup starts producing materially different output, to re-run it
# for users who already completed an older version.
SETUP_VERSION = OBS_PROFILE_SCHEMA_VERSION

MIN_OBS_VERSION = (28, 0, 0)   # first release with obs-websocket built in

ProgressFn = Callable[[str], None]


class SetupError(RuntimeError):
    """Something the user has to fix (no OBS, too old, unwritable config)."""


class ObsNotFound(SetupError):
    pass


class ObsTooOld(SetupError):
    pass


def default_recordings_dir() -> str:
    """Where recordings go unless the user picks somewhere else."""
    videos = os.path.join(os.path.expanduser("~"), "Videos")
    return os.path.join(videos, "OBSPlay")


def check_obs() -> tuple[int, int, int]:
    """Verify OBS is installed and new enough. Raises SetupError otherwise."""
    install = obs_locator.find_install_dir()
    if not install:
        # Goes to the log file, so a user on another machine can send back
        # exactly where we looked instead of just "it says OBS is missing".
        print("[OBSPlay] OBS not found. Searched:")
        for location in obs_locator.searched_locations():
            print(f"    {location}")
        raise ObsNotFound(
            "Could not find OBS Studio. If it is installed somewhere unusual — "
            "another drive, a Steam copy, or a portable unzip — point OBSPlay at "
            "it with “Locate OBS…”."
        )

    version = obs_locator.obs_version()
    if version and version < MIN_OBS_VERSION:
        raise ObsTooOld(
            f"Found OBS {version[0]}.{version[1]} in {install}, but OBSPlay needs "
            "OBS 28 or newer (that is when the WebSocket server became built in)."
        )

    if not obs_locator.find_obs_exe():
        # The directory exists but has no 64-bit binary — a pre-28 install.
        raise ObsTooOld(
            f"The OBS install in {install} is 32-bit only. OBSPlay needs 64-bit "
            "OBS 28 or newer."
        )

    return version or MIN_OBS_VERSION


def needs_full_setup(config) -> bool:
    """True when the one-time configuration has not been applied yet."""
    applied_schema = config.get(
        "core", "obs_profile_schema_version",
        config.get("core", "setup_version", 0),
    )
    if applied_schema < SETUP_VERSION:
        return True
    if not obs_setup.profile_exists():
        return True
    if not obs_setup.read_websocket_config()["enabled"]:
        return True
    return False


def run_full_setup(
    recordings_dir: str,
    quality: str = obs_setup.DEFAULT_QUALITY,
    fps: int = 60,
    replay_seconds: int = 300,
    progress: ProgressFn | None = None,
) -> dict:
    """Close OBS, write every configuration file, then bring OBS back up.

    Returns the websocket connection info plus a summary of what was applied.
    """
    def report(message: str) -> None:
        if progress:
            progress(message)

    check_obs()
    was_running = obs_launcher.is_running()
    if was_running:
        report("Closing OBS to apply settings…")
        if not obs_launcher.stop():
            raise SetupError(
                "OBS did not close. Please close it manually and try again."
            )
        # Give OBS's final ini flush a brief moment to land before reading it.
        time.sleep(0.5)

    try:
        snapshot = obs_backup.create_snapshot()
    except Exception as exc:
        if was_running:
            obs_launcher.launch(profile=None, collection=None)
        raise SetupError(
            "Could not create a safety backup of the current OBS settings. "
            f"Nothing was changed.\n\n{exc}"
        ) from exc

    try:
        report("Enabling the OBS WebSocket server…")
        websocket_cfg = obs_setup.enable_websocket()

        report("Creating the OBSPlay recording profile…")
        profile = obs_setup.write_profile(
            recordings_dir=recordings_dir,
            quality=quality,
            fps=fps,
            replay_seconds=replay_seconds,
        )

        report("Configuring OBS startup behaviour…")
        obs_setup.configure_obs_shell(select_profile=True)

        report("Starting OBS…")
        process = obs_launcher.launch(collection=obs_setup.COLLECTION_NAME)
        if process is None and not obs_launcher.is_running():
            raise SetupError("OBS could not be started after applying its profile.")
    except Exception as exc:
        report("Restoring the previous OBS settings…")
        if obs_launcher.is_running():
            obs_launcher.stop()
        try:
            snapshot.restore()
            if was_running:
                obs_launcher.launch(profile=None, collection=None)
        except Exception as restore_exc:
            raise SetupError(
                "OBS setup failed and its safety backup could not be restored "
                f"automatically. Backup: {snapshot.directory}\n\n"
                f"Setup error: {exc}\nRestore error: {restore_exc}"
            ) from restore_exc
        if isinstance(exc, SetupError):
            raise
        raise SetupError(
            "OBS setup failed. The previous OBS settings were restored.\n\n"
            f"{exc}"
        ) from exc

    return {
        "port": websocket_cfg["port"],
        "password": websocket_cfg["password"],
        "profile": profile,
        "backup": snapshot.directory,
    }


def ensure_running(progress: ProgressFn | None = None, config=None) -> dict:
    """Light path for subsequent launches: websocket on, OBS up.

    Enabling the websocket needs OBS closed, so that branch still restarts it —
    but it only happens if the user turned the server off behind our back.
    If Settings recorded deferred OBS profile edits ("Later"), apply them
    cleanly while OBS is closed before launching it.
    """
    def report(message: str) -> None:
        if progress:
            progress(message)

    check_obs()
    websocket_cfg = obs_setup.read_websocket_config()

    if not websocket_cfg["enabled"]:
        if obs_launcher.is_running():
            report("Closing OBS to re-enable the WebSocket server…")
            if not obs_launcher.stop():
                raise SetupError(
                    "OBS did not close. Please close it manually and try again."
                )
            time.sleep(0.5)
        websocket_cfg = obs_setup.enable_websocket()

    if not obs_launcher.is_running():
        if config is not None and (config.get("recording") or {}).get("profile_dirty"):
            recording = config.get("recording") or {}
            folder = (config.get("gallery", "recordings_path", "") or "").strip()
            try:
                obs_setup.write_profile(
                    recordings_dir=folder or default_recordings_dir(),
                    quality=recording.get("quality", obs_setup.DEFAULT_QUALITY),
                    fps=int(recording.get("fps", 60)),
                    replay_seconds=int(recording.get("replay_seconds", 300)),
                )
                config.set("recording", "profile_dirty", False)
                config.save()
            except Exception as exc:
                print(f"[OBSPlay] Deferred OBS profile update failed: {exc}")
        report("Starting OBS…")
        # Open OBS on whatever the user last had selected.  Forcing --profile
        # and --collection here would undo a hand-picked profile on every
        # launch — exactly the fight this module's docstring promises to avoid,
        # and it silently replaced a tuned AV1 setup once already.
        obs_launcher.launch(profile=None, collection=None)

    return {"port": websocket_cfg["port"], "password": websocket_cfg["password"]}


# ---------------------------------------------------------------------------
# Scene collection provisioning (over the websocket, once OBS is up)
# ---------------------------------------------------------------------------

# Created bottom-to-top: Game Capture must sit above Display Capture so that a
# running game wins, with the desktop showing through when nothing is hooked.
_CAPTURE_SOURCES = (
    ("Display Capture", "monitor_capture", {}),
    ("Game Capture", "game_capture", {
        "capture_mode": "any_fullscreen",
        "capture_cursor": True,
        "anti_cheat_hook": True,
        "hook_rate": 1,
    }),
)

# name -> (input kind, audio track numbers)
_AUDIO_SOURCES = (
    ("Desktop Audio", "wasapi_output_capture", (1, 2)),
    ("Mic/Aux", "wasapi_input_capture", (1, 3)),
)


def ensure_scene_collection(ws, switch: bool = False, progress: ProgressFn | None = None) -> bool:
    """Create the OBSPlay scene collection and its sources if they are missing.

    Done over the websocket rather than by writing scene JSON: OBS owns that
    schema and it changes between versions, so letting OBS build the file is
    the version-proof option.  Returns True if anything was created.
    """
    def report(message: str) -> None:
        if progress:
            progress(message)

    collections = ws.request("GetSceneCollectionList") or {}
    existing = collections.get("sceneCollections") or []
    current = collections.get("currentSceneCollectionName", "")

    changed = False
    if obs_setup.COLLECTION_NAME not in existing:
        report("Creating the OBSPlay scene collection…")
        # Creating also switches to it, and OBS seeds it with a default scene.
        if ws.request("CreateSceneCollection",
                      {"sceneCollectionName": obs_setup.COLLECTION_NAME}) is None:
            return False
        changed = True
    elif switch and current != obs_setup.COLLECTION_NAME:
        ws.request("SetCurrentSceneCollection",
                   {"sceneCollectionName": obs_setup.COLLECTION_NAME})
        changed = True

    if current != obs_setup.COLLECTION_NAME and not changed:
        # User is on their own collection and we were not asked to switch —
        # leave it completely alone.
        return False

    scene = (ws.request("GetCurrentProgramScene") or {}).get("sceneName")
    if not scene:
        return changed

    inputs = ws.request("GetInputList") or {}
    have = {i.get("inputName") for i in inputs.get("inputs", [])}

    for name, kind, settings in _CAPTURE_SOURCES:
        if name in have:
            continue
        report(f"Adding {name}…")
        ws.request("CreateInput", {
            "sceneName": scene,
            "inputName": name,
            "inputKind": kind,
            "inputSettings": settings,
            "sceneItemEnabled": True,
        })
        changed = True

    for name, kind, tracks in _AUDIO_SOURCES:
        if name in have:
            continue
        report(f"Adding {name}…")
        if ws.request("CreateInput", {
            "sceneName": scene,
            "inputName": name,
            "inputKind": kind,
            "inputSettings": {},
            "sceneItemEnabled": True,
        }) is None:
            continue
        changed = True
        # Send all 6 tracks explicitly: OBS enables every track on new inputs,
        # so omitting False entries would leave Desktop and Mic mixed on all 6.
        ws.request("SetInputAudioTracks", {
            "inputName": name,
            "inputAudioTracks": {str(t): (t in tracks) for t in range(1, 7)},
        })

    return changed
