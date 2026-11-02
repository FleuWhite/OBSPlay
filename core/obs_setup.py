"""
Automatic OBS configuration.

OBSPlay owns a dedicated profile (and scene collection) named ``OBSPlay`` so a
user who already has OBS set up the way they like never has their own settings
touched — we add alongside, we do not overwrite.

Two distinct mechanisms, used where each is safe:

  * **Config files** — written only while OBS is *closed*, because OBS holds its
    settings in memory and rewrites them on exit.  This covers the things that
    must be true before OBS starts: the obs-websocket server (chicken-and-egg —
    we cannot use the websocket to enable the websocket), which profile to open,
    and tray behaviour.
  * **obs-websocket requests** — used once OBS is running, for anything with a
    schema we would rather not hand-write (scene collections, sources).

OBS ini files are UTF-8 *with BOM* and LF-terminated; both are preserved.
"""
from __future__ import annotations

import configparser
import ctypes
import ctypes.wintypes
import io
import json
import os
import secrets
import string
import subprocess

from core import obs_locator

_NO_WIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)

PROFILE_NAME = "OBSPlay"
COLLECTION_NAME = "OBSPlay"
SCENE_NAME = "OBSPlay"

# Quality preset -> constant-quality value. Lower means better and bigger.
QUALITY_PRESETS = {
    "high":     {"cqp": 18, "crf": 18},
    "balanced": {"cqp": 21, "crf": 21},
    "small":    {"cqp": 26, "crf": 26},
}
DEFAULT_QUALITY = "balanced"


# ---------------------------------------------------------------------------
# INI helpers
# ---------------------------------------------------------------------------

def _new_parser() -> configparser.RawConfigParser:
    # OBS keys are case-sensitive and values contain '%' (FilenameFormatting),
    # so interpolation must stay off.
    parser = configparser.RawConfigParser(delimiters=("=",), interpolation=None)
    parser.optionxform = str  # type: ignore[assignment]
    return parser


def _read_ini(path: str) -> configparser.RawConfigParser:
    parser = _new_parser()
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8-sig") as fh:
                parser.read_file(fh)
        except (OSError, configparser.Error):
            pass
    return parser


def _write_ini(parser: configparser.RawConfigParser, path: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    buf = io.StringIO()
    parser.write(buf, space_around_delimiters=False)
    # configparser separates sections with a blank line and ends with one; OBS
    # does not care, but keeping LF endings and the BOM matches what it writes.
    with open(path, "w", encoding="utf-8-sig", newline="\n") as fh:
        fh.write(buf.getvalue())


def _set(parser: configparser.RawConfigParser, section: str, values: dict) -> None:
    if not parser.has_section(section):
        parser.add_section(section)
    for key, value in values.items():
        if isinstance(value, bool):
            value = "true" if value else "false"
        parser.set(section, key, str(value))


# ---------------------------------------------------------------------------
# Display resolution
# ---------------------------------------------------------------------------

class _DEVMODE(ctypes.Structure):
    _fields_ = [
        ("dmDeviceName", ctypes.c_wchar * 32),
        ("dmSpecVersion", ctypes.wintypes.WORD),
        ("dmDriverVersion", ctypes.wintypes.WORD),
        ("dmSize", ctypes.wintypes.WORD),
        ("dmDriverExtra", ctypes.wintypes.WORD),
        ("dmFields", ctypes.wintypes.DWORD),
        ("dmPositionX", ctypes.c_long),
        ("dmPositionY", ctypes.c_long),
        ("dmDisplayOrientation", ctypes.wintypes.DWORD),
        ("dmDisplayFixedOutput", ctypes.wintypes.DWORD),
        ("dmColor", ctypes.c_short),
        ("dmDuplex", ctypes.c_short),
        ("dmYResolution", ctypes.c_short),
        ("dmTTOption", ctypes.c_short),
        ("dmCollate", ctypes.c_short),
        ("dmFormName", ctypes.c_wchar * 32),
        ("dmLogPixels", ctypes.wintypes.WORD),
        ("dmBitsPerPel", ctypes.wintypes.DWORD),
        ("dmPelsWidth", ctypes.wintypes.DWORD),
        ("dmPelsHeight", ctypes.wintypes.DWORD),
        ("dmDisplayFlags", ctypes.wintypes.DWORD),
        ("dmDisplayFrequency", ctypes.wintypes.DWORD),
        ("dmICMMethod", ctypes.wintypes.DWORD),
        ("dmICMIntent", ctypes.wintypes.DWORD),
        ("dmMediaType", ctypes.wintypes.DWORD),
        ("dmDitherType", ctypes.wintypes.DWORD),
        ("dmReserved1", ctypes.wintypes.DWORD),
        ("dmReserved2", ctypes.wintypes.DWORD),
        ("dmPanningWidth", ctypes.wintypes.DWORD),
        ("dmPanningHeight", ctypes.wintypes.DWORD),
    ]


_ENUM_CURRENT_SETTINGS = -1


def primary_resolution() -> tuple[int, int]:
    """True pixel resolution of the primary display, immune to DPI scaling."""
    devmode = _DEVMODE()
    devmode.dmSize = ctypes.sizeof(_DEVMODE)
    if ctypes.windll.user32.EnumDisplaySettingsW(None, _ENUM_CURRENT_SETTINGS,
                                                ctypes.byref(devmode)):
        if devmode.dmPelsWidth and devmode.dmPelsHeight:
            return int(devmode.dmPelsWidth), int(devmode.dmPelsHeight)
    return 1920, 1080


# ---------------------------------------------------------------------------
# obs-websocket server
# ---------------------------------------------------------------------------

def read_websocket_config() -> dict:
    """Current obs-websocket settings, with defaults for a never-configured OBS."""
    path = obs_locator.websocket_config_path()
    data: dict = {}
    if path and os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, json.JSONDecodeError):
            data = {}
    return {
        "enabled": bool(data.get("server_enabled", False)),
        "port": int(data.get("server_port", 4455)),
        "password": str(data.get("server_password", "")),
        "auth_required": bool(data.get("auth_required", True)),
        "_raw": data,
    }


def _random_password(length: int = 24) -> str:
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


def enable_websocket() -> dict:
    """Turn the obs-websocket server on, inventing a password if there is none.

    Must run with OBS closed — OBS rewrites this file when it exits.
    Returns the resulting {enabled, port, password} settings.
    """
    path = obs_locator.websocket_config_path()
    if not path:
        raise RuntimeError("OBS configuration directory not found")

    current = read_websocket_config()
    raw = dict(current["_raw"])

    raw["server_enabled"] = True
    raw.setdefault("server_port", 4455)
    raw.setdefault("alerts_enabled", False)
    raw["auth_required"] = True
    if not raw.get("server_password"):
        raw["server_password"] = _random_password()
    # Suppresses the "obs-websocket has been updated" first-run dialog.
    raw["first_load"] = False

    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(raw, fh, indent=2)

    return {
        "enabled": True,
        "port": int(raw["server_port"]),
        "password": str(raw["server_password"]),
    }


# ---------------------------------------------------------------------------
# Encoder detection
# ---------------------------------------------------------------------------

def _run_capability_probe(exe: str) -> configparser.RawConfigParser | None:
    """OBS ships small probe executables that print an INI of encoder support."""
    if not os.path.isfile(exe):
        return None
    try:
        result = subprocess.run(
            [exe], capture_output=True, timeout=20, text=True, creationflags=_NO_WIN,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if not result.stdout:
        return None
    parser = _new_parser()
    try:
        parser.read_string(result.stdout)
    except configparser.Error:
        return None
    return parser


def detect_encoders() -> dict[str, bool]:
    """Which hardware encoders this machine can actually use."""
    bin_dir = obs_locator.obs_bin_dir()
    caps = {
        "nvenc_h264": False, "nvenc_hevc": False, "nvenc_av1": False,
        "qsv_h264": False, "amf_h264": False,
    }
    if not bin_dir:
        return caps

    nvenc = _run_capability_probe(os.path.join(bin_dir, "obs-nvenc-test.exe"))
    if nvenc and nvenc.has_section("general"):
        if nvenc.get("general", "nvenc_supported", fallback="false").lower() == "true":
            for codec, key in (("h264", "nvenc_h264"), ("hevc", "nvenc_hevc"), ("av1", "nvenc_av1")):
                if nvenc.has_section(codec):
                    caps[key] = nvenc.get(codec, "codec_supported", fallback="0") == "1"

    qsv = _run_capability_probe(os.path.join(bin_dir, "obs-qsv-test.exe"))
    if qsv:
        caps["qsv_h264"] = qsv.has_section("h264") or qsv.has_section("general")

    amf = _run_capability_probe(os.path.join(bin_dir, "obs-amf-test.exe"))
    if amf:
        caps["amf_h264"] = amf.has_section("h264") or amf.has_section("avc")

    return caps


def choose_record_encoder(quality: str = DEFAULT_QUALITY) -> tuple[str, dict]:
    """Pick the best available H.264 encoder plus its quality settings.

    H.264 rather than AV1/HEVC on purpose: recordings from a ShadowPlay-style
    tool get dragged into Discord and browsers, where H.264 is the only codec
    that plays everywhere.
    """
    preset = QUALITY_PRESETS.get(quality, QUALITY_PRESETS[DEFAULT_QUALITY])
    caps = detect_encoders()
    version = obs_locator.obs_version() or (30, 0, 0)

    if caps["nvenc_h264"]:
        # OBS 30 renamed the NVENC encoders when it replaced the old FFmpeg path.
        encoder = "obs_nvenc_h264_tex" if version >= (30, 0, 0) else "jim_nvenc"
        return encoder, {
            "rate_control": "CQP",
            "cqp": preset["cqp"],
            "keyint_sec": 0,
            "preset2": "p5",
            "tune": "hq",
            "multipass": "qres",
            "profile": "high",
            "psycho_aq": True,
            "gpu": 0,
            "bf": 2,
        }

    if caps["amf_h264"]:
        return "h264_texture_amf", {
            "rate_control": "CQP",
            "qp_i": preset["cqp"],
            "qp_p": preset["cqp"],
            "qp_b": preset["cqp"],
            "preset": "quality",
            "profile": "high",
            "keyint_sec": 0,
        }

    if caps["qsv_h264"]:
        encoder = "obs_qsv11_v2" if version >= (29, 1, 0) else "obs_qsv11"
        return encoder, {
            "rate_control": "ICQ",
            "icq_quality": preset["cqp"],
            "target_usage": "balanced",
            "profile": "high",
            "keyint_sec": 0,
        }

    return "obs_x264", {
        "rate_control": "CRF",
        "crf": preset["crf"],
        "keyint_sec": 0,
        "preset": "veryfast",
        "profile": "high",
    }


# ---------------------------------------------------------------------------
# Profile
# ---------------------------------------------------------------------------

def profile_dir() -> str | None:
    base = obs_locator.profiles_dir()
    return os.path.join(base, PROFILE_NAME) if base else None


def profile_exists() -> bool:
    directory = profile_dir()
    return bool(directory and os.path.isfile(os.path.join(directory, "basic.ini")))


def _replay_buffer_megabytes(width: int, height: int, seconds: int) -> int:
    """Memory cap for the replay buffer, sized from the pixel rate.

    OBS keeps the whole buffer in RAM, so leaving this unbounded is how people
    end up swapping mid-game.  The estimate is deliberately generous.
    """
    megapixels = (width * height) / (1920 * 1080)
    megabits_per_second = 25 * max(1.0, megapixels)
    estimate = int(megabits_per_second * seconds / 8 * 1.3)
    return max(512, min(estimate, 8192))


def write_profile(
    recordings_dir: str,
    quality: str = DEFAULT_QUALITY,
    fps: int = 60,
    replay_seconds: int = 300,
    audio_tracks: int = 3,
) -> dict:
    """Create/refresh the OBSPlay profile on disk. Requires OBS to be closed."""
    directory = profile_dir()
    if not directory:
        raise RuntimeError("OBS configuration directory not found")

    os.makedirs(directory, exist_ok=True)
    os.makedirs(recordings_dir, exist_ok=True)

    width, height = primary_resolution()
    encoder, encoder_settings = choose_record_encoder(quality)
    track_mask = (1 << audio_tracks) - 1

    parser = _read_ini(os.path.join(directory, "basic.ini"))

    _set(parser, "General", {"Name": PROFILE_NAME})
    _set(parser, "Output", {
        "Mode": "Advanced",
        "FilenameFormatting": "%CCYY-%MM-%DD %hh-%mm-%ss",
    })
    _set(parser, "AdvOut", {
        "RecType": "Standard",
        # Forward slashes sidestep the backslash escaping OBS applies to ini values.
        "RecFilePath": recordings_dir.replace("\\", "/"),
        "RecFormat2": "hybrid_mp4",   # mp4 that survives a crash mid-recording
        "RecEncoder": encoder,
        "RecAudioEncoder": "ffmpeg_aac",
        "RecTracks": track_mask,
        "RecSplitFile": False,
        "RecRB": True,
        "RecRBTime": replay_seconds,
        "RecRBSize": _replay_buffer_megabytes(width, height, replay_seconds),
        "RecRBPrefix": "Replay",
        **{f"Track{i}Bitrate": 160 for i in range(1, audio_tracks + 1)},
    })
    _set(parser, "Video", {
        "BaseCX": width, "BaseCY": height,
        "OutputCX": width, "OutputCY": height,
        "FPSType": 0, "FPSCommon": fps,
        "ScaleType": "bicubic", "ColorFormat": "NV12",
        "ColorSpace": "709", "ColorRange": "Partial",
    })
    _set(parser, "Audio", {"SampleRate": 48000, "ChannelSetup": "Stereo"})

    _write_ini(parser, os.path.join(directory, "basic.ini"))

    # Encoder quality lives in its own file; only the keys we care about are
    # written so OBS fills the rest from its own defaults.
    with open(os.path.join(directory, "recordEncoder.json"), "w",
              encoding="utf-8", newline="\n") as fh:
        json.dump(encoder_settings, fh, indent=4)

    return {
        "encoder": encoder,
        "width": width,
        "height": height,
        "fps": fps,
        "quality": quality,
        "recordings_dir": recordings_dir,
        "replay_seconds": replay_seconds,
    }


# ---------------------------------------------------------------------------
# Shell / startup behaviour
# ---------------------------------------------------------------------------

def configure_obs_shell(select_profile: bool = True) -> None:
    """Make OBS open our profile as a normal window. Requires OBS closed."""
    path = obs_locator.user_ini_path()
    if not path:
        raise RuntimeError("OBS configuration directory not found")

    parser = _read_ini(path)

    if select_profile:
        _set(parser, "Basic", {"Profile": PROFILE_NAME, "ProfileDir": PROFILE_NAME})

    _set(parser, "BasicWindow", {
        "SysTrayEnabled": True,
        "SysTrayWhenStarted": False,     # open the window, not hidden in the tray
        "SysTrayMinimizeToTray": False,
    })
    _set(parser, "General", {
        # Skips the auto-configuration wizard on a never-launched OBS, which
        # would otherwise sit blocking on screen waiting for input.
        "FirstRun": True,
        # We stop OBS programmatically; a confirmation dialog would hang that.
        "ConfirmOnExit": False,
    })

    _write_ini(parser, path)


def undo_tray_start() -> None:
    """Clear the start-in-tray flags earlier setups wrote. Requires OBS closed.

    Writes only when one of those flags is actually on, so an already clean
    config is never rewritten.
    """
    path = obs_locator.user_ini_path()
    if not path or not os.path.isfile(path):
        return
    parser = _read_ini(path)
    keys = ("SysTrayWhenStarted", "SysTrayMinimizeToTray")
    if not any(parser.getboolean("BasicWindow", k, fallback=False) for k in keys):
        return
    _set(parser, "BasicWindow", {k: False for k in keys})
    _write_ini(parser, path)


def current_profile_name() -> str:
    path = obs_locator.user_ini_path()
    if not path:
        return ""
    parser = _read_ini(path)
    return parser.get("Basic", "Profile", fallback="")
