"""
Audio-track discovery + waveform peak extraction for the video editor.

OBS records each audio source as a separate audio stream in the container
(typically 5–6 stereo AAC streams in an MKV/MP4). This module:

  * probe_tracks(path)            -> per-track metadata (for the lane UI / -map)
  * extract_peaks(path, idx, ...) -> normalised peak/RMS envelope (for waveforms)

ffmpeg/ffprobe are reused from the thumbnailer; extraction is gated by the same
semaphore so we never spawn more than a couple of ffmpeg processes at once.
Peak envelopes are cached as JSON in %TEMP%/obsplay_waveforms/.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
from array import array

from core import paths as _paths
from modules.gallery.thumbnailer import _find_ffmpeg, _NO_WIN, _SEM

_WAVE_CACHE_DIR = os.path.join(tempfile.gettempdir(), "obsplay_waveforms_v1")

# Low sample rate is plenty for a "where is sound / where is silence" envelope
# and keeps extraction fast (~1.7s per 5-min track) and memory bounded.
_PEAK_SR = 8000
_SILENCE_THRESHOLD = 0.02   # peak below this = treated as silence (for shading)


def find_ffprobe() -> str | None:
    """Locate ffprobe next to the resolved ffmpeg binary."""
    bundled = _paths.bundled_ffprobe()
    if bundled:
        return bundled
    ff = _find_ffmpeg()
    if not ff or ff == "NOT_FOUND":
        return None
    if ff in ("ffmpeg", "ffmpeg.exe"):
        return ff.replace("ffmpeg", "ffprobe")
    probe = ff.replace("ffmpeg", "ffprobe")
    return probe if os.path.isfile(probe) else None


def _track_title(tags: dict, audio_index: int) -> str:
    """OBS writes the source name into the 'name'/'title' tag; fall back to Track N."""
    for key in ("name", "title", "handler_name"):
        val = (tags or {}).get(key, "")
        if val and val.lower() not in ("soundhandler", "videohandler"):
            return val
    lang = (tags or {}).get("language", "")
    if lang and lang != "und":
        return lang
    return f"Track {audio_index + 1}"


def probe_tracks(path: str) -> list[dict]:
    """
    Return one dict per audio stream:
        audio_index : 0-based index *among audio streams* (for -map 0:a:K / [0:a:K])
        abs_index   : absolute stream index in the container
        channels, sample_rate, codec, title
    Empty list on failure / no audio.
    """
    probe = find_ffprobe()
    if not probe or not path or not os.path.exists(path):
        return []
    try:
        r = subprocess.run(
            [probe, "-v", "quiet", "-select_streams", "a",
             "-show_streams", "-print_format", "json", path],
            capture_output=True, timeout=15, text=True,
            creationflags=_NO_WIN,
        )
        streams = json.loads(r.stdout).get("streams", [])
    except Exception:
        return []

    # What OBS routed to each stream ("Desktop Audio + Mic/Aux", "Discord"…):
    # the file itself only says SoundHandler.
    try:
        from core import track_names
        sources = track_names.labels_for(path)
    except Exception:
        sources = []

    tracks: list[dict] = []
    for i, s in enumerate(streams):
        tracks.append({
            "audio_index": i,
            "abs_index":   s.get("index", i),
            "channels":    int(s.get("channels", 0) or 0),
            "sample_rate": int(s.get("sample_rate", 0) or 0),
            "codec":       s.get("codec_name", ""),
            "title":       _track_title(s.get("tags", {}), i),
            "source":      sources[i] if i < len(sources) else "",
        })
    return tracks


def _cache_path(video_path: str, audio_index: int) -> str:
    h = hashlib.md5(f"{video_path}:{audio_index}".encode("utf-8", "replace")).hexdigest()
    return os.path.join(_WAVE_CACHE_DIR, f"{h}.json")


def extract_peaks(
    video_path: str,
    audio_index: int,
    duration_s: float,
    n_buckets: int = 1200,
) -> dict | None:
    """
    Extract a normalised waveform envelope for one audio track.

    Returns {"peaks": [0..1]*N} (per-bucket max |sample|) or None on failure.
    Cached on disk keyed by (path, audio_index).
    """
    cache = _cache_path(video_path, audio_index)
    if os.path.exists(cache):
        try:
            with open(cache, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass

    ff = _find_ffmpeg()
    if not ff or ff == "NOT_FOUND" or not os.path.exists(video_path):
        return None

    with _SEM:
        try:
            r = subprocess.run(
                [ff, "-v", "quiet", "-i", video_path,
                 "-map", f"0:a:{audio_index}", "-ac", "1", "-ar", str(_PEAK_SR),
                 "-f", "s16le", "-"],
                capture_output=True, timeout=180, creationflags=_NO_WIN,
            )
        except Exception:
            return None

    data = r.stdout
    if not data:
        return None

    samples = array("h")                    # signed 16-bit, native order (s16le on x86)
    samples.frombytes(data[: len(data) - (len(data) % 2)])
    total = len(samples)
    if total <= 0:
        return None
    n = max(1, min(n_buckets, total))
    spb = max(1, total // n)                 # samples per bucket

    peaks: list[float] = []
    for off in range(0, total, spb):
        frag = samples[off:off + spb]
        if not frag:
            break
        # max(|sample|) via the two C-level passes max()/min() over the array
        peak = max(max(frag), -min(frag))
        peaks.append(peak / 32768.0)

    result = {"peaks": peaks}
    try:
        os.makedirs(_WAVE_CACHE_DIR, exist_ok=True)
        with open(cache, "w", encoding="utf-8") as f:
            json.dump(result, f)
    except Exception:
        pass
    return result


def is_silent(peak: float) -> bool:
    return peak < _SILENCE_THRESHOLD


if __name__ == "__main__":
    # Quick standalone test:  python -m modules.gallery.audio_tracks <video>
    import sys
    import time
    p = sys.argv[1] if len(sys.argv) > 1 else ""
    if not p:
        print("usage: python -m modules.gallery.audio_tracks <video>")
        raise SystemExit(1)
    tracks = probe_tracks(p)
    print(f"{len(tracks)} audio track(s):")
    for t in tracks:
        print(f"  a:{t['audio_index']} (stream {t['abs_index']}) "
              f"{t['title']} - {t['channels']}ch {t['sample_rate']}Hz {t['codec']}")
    for t in tracks:
        t0 = time.time()
        env = extract_peaks(p, t["audio_index"], 0.0)
        dt = time.time() - t0
        if env and env["peaks"]:
            pk = env["peaks"]
            loud = sum(1 for v in pk if not is_silent(v))
            print(f"  a:{t['audio_index']}: {len(pk)} buckets, "
                  f"{loud} loud / {len(pk)-loud} silent, max={max(pk):.2f}  ({dt:.1f}s)")
        else:
            print(f"  a:{t['audio_index']}: extraction failed")
