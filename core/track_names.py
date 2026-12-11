"""
Names for a clip's audio tracks, taken from OBS.

OBS doesn't write track names into the file (every stream says
``SoundHandler``), but the routing lives in OBS: each audio input has a set of
mixer tracks (Advanced Audio Properties), and the profile's ``RecTracks`` mask
says which tracks a recording carries.  The k-th audio stream in the file is
the k-th enabled track, so its label is the names of the inputs routed there:
"Desktop Audio + Mic/Aux", "Discord", …

Routing can change, so the label is snapshotted when a clip is saved
(``obs.replay_buffer_saved`` / ``obs.recording_stopped``) and kept per clip in
``%LOCALAPPDATA%\\OBSPlay\\track_names.json``, keyed by file *name* — Smart
Folders moves clips, it doesn't rename them.  Exports inherit their source's
labels (``derive``); clips from before the snapshot existed fall back to the
current routing.

No Qt here: requests block, so ``refresh``/``snapshot`` run on worker threads
(the bus calls handlers on the websocket thread, which must not wait on itself).
"""
from __future__ import annotations

import json
import os
import re
import threading
import time

from core import paths

_MAX_TRACKS = 6
_MAX_CLIPS = 4000                      # oldest snapshots are dropped past this

# Inputs that carry audio only when a setting says so (absent = off).
CAPTURE_AUDIO_SETTING = {
    "game_capture": "capture_audio",
    "window_capture": "capture_audio",
    "browser_source": "reroute_audio",
}
_CAPTURE_AUDIO_SETTING = CAPTURE_AUDIO_SETTING

_lock = threading.Lock()
_data: dict | None = None              # {"current": {...}, "clips": {name: {...}}}


def _store_path() -> str:
    return os.path.join(paths.user_data_dir(), "track_names.json")


def _load() -> dict:
    global _data
    if _data is None:
        try:
            with open(_store_path(), encoding="utf-8") as f:
                _data = json.load(f)
        except (OSError, ValueError):
            _data = {}
        _data.setdefault("current", {})
        _data.setdefault("clips", {})
    return _data


def _save() -> None:
    data = _load()
    clips = data["clips"]
    if len(clips) > _MAX_CLIPS:
        for key in sorted(clips, key=lambda k: clips[k].get("at", 0))[:len(clips) - _MAX_CLIPS]:
            del clips[key]
    path = _store_path()
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except OSError:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


def _key(path: str) -> str:
    return os.path.normcase(os.path.basename(path or ""))


# ---------------------------------------------------------------- OBS side

def read_routing(ws) -> dict | None:
    """``{"tracks": [1, 2, …], "labels": ["Desktop Audio + Mic/Aux", …]}`` —
    one label per enabled recording track, in stream order; None if OBS
    can't be asked."""
    if ws is None or not getattr(ws, "connected", False):
        return None
    resp = ws.request("GetInputList")
    if resp is None:
        return None
    names = []
    for i in resp.get("inputs", []):
        name, kind = i.get("inputName", ""), i.get("unversionedInputKind") or i.get("inputKind", "")
        if not name:
            continue
        # Capture sources "support audio" even with audio capture off, and
        # then sit on every track; OBS's own mixer hides them.  Do the same.
        if kind in _CAPTURE_AUDIO_SETTING:
            s = (ws.request("GetInputSettings", {"inputName": name}) or {}).get("inputSettings") or {}
            if not s.get(_CAPTURE_AUDIO_SETTING[kind]):
                continue
        names.append(name)
    special = ws.request("GetSpecialInputs") or {}
    for key in ("desktop1", "desktop2", "mic1", "mic2", "mic3", "mic4"):
        name = special.get(key)
        if name and name not in names:
            names.append(name)

    per_track: dict[int, list[str]] = {t: [] for t in range(1, _MAX_TRACKS + 1)}
    for name in names:
        r = ws.request("GetInputAudioTracks", {"inputName": name})
        if not r:
            continue                   # not an audio input
        for t, on in (r.get("inputAudioTracks") or {}).items():
            try:
                t = int(t)
            except ValueError:
                continue
            if on and t in per_track:
                per_track[t].append(name)

    mask = None
    r = ws.request("GetProfileParameter",
                   {"parameterCategory": "AdvOut", "parameterName": "RecTracks"})
    try:
        mask = int((r or {}).get("parameterValue") or 0)
    except ValueError:
        mask = None
    if not mask:
        mask = 1                       # OBS default: track 1 only
    tracks = [t for t in range(1, _MAX_TRACKS + 1) if mask & (1 << (t - 1))]
    labels = [" + ".join(per_track[t]) for t in tracks]
    return {"tracks": tracks, "labels": labels}


def refresh(ws) -> None:
    """Remember the current routing — the fallback for clips without a
    snapshot.  Blocking: call from a worker thread."""
    routing = read_routing(ws)
    if routing is None:
        return
    with _lock:
        _load()["current"] = {**routing, "at": time.time()}
        _save()


def snapshot(ws, clip_path: str) -> None:
    """Pin the routing to ``clip_path`` (just saved).  Blocking."""
    if not clip_path:
        return
    routing = read_routing(ws)
    with _lock:
        data = _load()
        if routing is None:
            routing = {k: v for k, v in data["current"].items() if k != "at"}
            if not routing:
                return
        else:
            data["current"] = {**routing, "at": time.time()}
        data["clips"][_key(clip_path)] = {**routing, "at": time.time()}
        _save()


def snapshot_async(ws, clip_path: str) -> None:
    threading.Thread(target=snapshot, args=(ws, clip_path), daemon=True,
                     name="TrackNames").start()


def derive(out_path: str, src_path: str, layout: list[list[int]] | None) -> None:
    """Labels for an export of ``src_path``.  ``layout`` lists, per output
    stream, the source stream indexes it carries (one = copied, several =
    mixed); None = every stream copied in order."""
    src = labels_for(src_path)
    if not src or not out_path:
        return
    if layout is None:
        out = list(src)
    else:
        out = []
        for streams in layout:
            names = [src[i] for i in streams if 0 <= i < len(src) and src[i]]
            out.append(names[0] if len(names) == 1 else
                       ("Mix: " + " + ".join(names) if names else ""))
    with _lock:
        _load()["clips"][_key(out_path)] = {"labels": out, "at": time.time()}
        _save()


# ---------------------------------------------------------------- lookups

# OBS's default names for its global audio devices, said shorter.  Display
# only: the store keeps the names OBS uses.
SHORT_INPUT_LABELS = {
    "Desktop Audio": "Desktop", "Desktop Audio 2": "Desktop 2",
    "Mic/Aux": "Mic", "Mic/Aux 2": "Mic 2", "Mic/Aux 3": "Mic 3", "Mic/Aux 4": "Mic 4",
}
_SHORT = SHORT_INPUT_LABELS


def short_label(label: str) -> str:
    prefix = "Mix: " if label.startswith("Mix: ") else ""
    parts = label[len(prefix):].split(" + ")
    return prefix + " + ".join(_SHORT.get(p, p) for p in parts)

def _stems(name: str):
    """The name itself, then with export suffixes peeled off one at a time:
    'Replay x_trimmed_1.mp4' -> 'Replay x_trimmed.mp4' -> 'Replay x.mp4'."""
    stem, ext = os.path.splitext(name)
    yield name
    for _ in range(3):
        cut = re.sub(r"_[^_]+$", "", stem)
        if cut == stem:
            return
        stem = cut
        yield stem + ext


def labels_for(clip_path: str) -> list[str]:
    """One label per audio stream (may contain empty strings), or []."""
    with _lock:
        data = _load()
        clips = data["clips"]
        for k in _stems(_key(clip_path)):
            if k in clips:
                return list(clips[k].get("labels") or [])
        return list(data["current"].get("labels") or [])


def set_store_path_for_tests(path: str) -> None:
    """Point the store at a temp file (tests only)."""
    global _store_path, _data
    _store_path = lambda: path          # noqa: E731
    _data = None
