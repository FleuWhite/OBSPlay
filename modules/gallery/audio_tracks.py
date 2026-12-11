"""
Audio-track discovery + waveform peak extraction for the video editor.

OBS records each audio source as a separate audio stream in the container
(typically 5–6 stereo AAC streams in an MKV/MP4). This module:

  * probe_tracks(path)            -> per-track metadata (for the lane UI / -map)
  * extract_peaks(path, idx, ...) -> normalised peak/RMS envelope (for waveforms)

ffmpeg/ffprobe are reused from the thumbnailer; extraction is gated by the same
semaphore so we never spawn more than a couple of ffmpeg processes at once.
Peak envelopes are cached as JSON under ``%LOCALAPPDATA%\\OBSPlay\\cache\\waveforms_v1``.
"""
from __future__ import annotations

from array import array
import hashlib
import json
import os
import subprocess
import threading
from typing import Callable

from core import paths as _paths, winapi as _winapi
from modules.gallery.thumbnailer import (
    _NO_WIN, _SEM, _find_ffmpeg, _prune_flat_dir, _stat_sig, find_ffprobe,
    run_tool,
)

_WAVE_CACHE_DIR = _paths.cache_dir("waveforms_v1")
_MAX_WAVE_BYTES = 50 * 1024 * 1024

# Low sample rate is plenty for a "where is sound / where is silence" envelope
# and keeps extraction fast (~1.7s per 5-min track) and memory bounded.
_PEAK_SR = 8000
_SILENCE_THRESHOLD = 0.02   # peak below this = treated as silence (for shading)
_SUB_BLOCK = 32             # samples per streaming sub-peak
_MAX_SUB_PEAKS = 16384      # fold pairs past this so RAM stays O(1)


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
        r = run_tool(
            [
                probe, "-protocol_whitelist", "file",
                "-v", "quiet", "-select_streams", "a",
                "-show_streams", "-print_format", "json",
                "-i", os.path.abspath(path),
            ],
            timeout=15,
            text=True,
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
    key = f"{os.path.normcase(os.path.abspath(video_path))}|{_stat_sig(video_path)}|{audio_index}"
    h = hashlib.md5(key.encode("utf-8", "replace")).hexdigest()
    return os.path.join(_WAVE_CACHE_DIR, f"{h}.json")


_DECODE_TIMEOUT_S = 180     # a hung ffmpeg must not hold a _SEM slot forever


def _stream_sub_peaks(ff: str, video_path: str, audio_index: int,
                      is_stale: Callable[[], bool] | None = None) -> list[int]:
    """Stream mono s16le PCM from ffmpeg and fold into bounded sub-peaks."""
    proc = subprocess.Popen(
        [
            ff, "-protocol_whitelist", "file,pipe",
            "-v", "quiet", "-i", os.path.abspath(video_path),
            "-map", f"0:a:{audio_index}", "-ac", "1", "-ar", str(_PEAK_SR),
            "-f", "s16le", "pipe:1",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        creationflags=_NO_WIN,
    )
    _winapi.assign_process_to_shared_job(int(proc._handle))
    # Killing the process ends the read loop below with EOF.
    watchdog = threading.Timer(_DECODE_TIMEOUT_S, proc.kill)
    watchdog.daemon = True
    watchdog.start()

    sub_peaks: list[int] = []
    carry = b""
    block_size = _SUB_BLOCK
    block_max = 0
    block_count = 0

    try:
        while True:
            chunk = proc.stdout.read(65536)
            if not chunk:
                break
            if is_stale is not None and is_stale():
                proc.kill()
                proc.wait(timeout=3)
                return []
            if carry:
                chunk = carry + chunk
                carry = b""
            rem = len(chunk) % 2
            if rem:
                carry = chunk[-rem:]
                chunk = chunk[:-rem]
            if not chunk:
                continue
            samples = array("h")
            samples.frombytes(chunk)
            pos = 0
            total = len(samples)
            while pos < total:
                need = block_size - block_count
                seg = samples[pos:pos + need]
                pos += len(seg)
                seg_peak = max(max(seg), -min(seg))
                if seg_peak > block_max:
                    block_max = seg_peak
                block_count += len(seg)
                if block_count >= block_size:
                    sub_peaks.append(block_max)
                    block_max = 0
                    block_count = 0
                    if len(sub_peaks) >= _MAX_SUB_PEAKS:
                        sub_peaks = [
                            max(sub_peaks[i], sub_peaks[i + 1])
                            for i in range(0, len(sub_peaks) - 1, 2)
                        ]
                        block_size *= 2
        if block_count > 0:
            sub_peaks.append(block_max)
        proc.wait(timeout=10)
    except Exception:
        try:
            proc.kill()
            proc.wait(timeout=3)
        except Exception:
            pass
        return []
    finally:
        watchdog.cancel()
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except OSError:
                pass
    if proc.returncode != 0:
        return []                      # killed by the watchdog or ffmpeg failed
    return sub_peaks


def extract_peaks(
    video_path: str,
    audio_index: int,
    n_buckets: int = 1200,
    is_stale: Callable[[], bool] | None = None,
) -> dict | None:
    """
    Extract a normalised waveform envelope for one audio track.

    Returns {"peaks": [0..1]*N} (per-bucket max |sample|) or None on failure.
    Cached on disk keyed by (path, mtime, size, audio_index).  ``is_stale`` is
    checked once a decode slot frees up, so a clip the user already left does
    not decode its whole audio track behind the current one.
    """
    cache = _cache_path(video_path, audio_index)
    if os.path.exists(cache):
        try:
            with open(cache, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass

    ff = _find_ffmpeg()
    if not ff or not os.path.exists(video_path):
        return None

    with _SEM:
        if is_stale is not None and is_stale():
            return None
        sub_peaks = _stream_sub_peaks(ff, video_path, audio_index, is_stale)

    total = len(sub_peaks)
    if total <= 0:
        return None
    n = max(1, min(n_buckets, total))
    spb = max(1, total // n)

    peaks: list[float] = []
    for off in range(0, total, spb):
        frag = sub_peaks[off:off + spb]
        if not frag:
            break
        peaks.append(max(frag) / 32768.0)

    result = {"peaks": peaks}
    tmp = f"{cache}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        os.makedirs(_WAVE_CACHE_DIR, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(result, f)
        os.replace(tmp, cache)
    except OSError:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
    return result


def is_silent(peak: float) -> bool:
    return peak < _SILENCE_THRESHOLD


threading.Thread(
    target=_prune_flat_dir,
    args=(_WAVE_CACHE_DIR, _MAX_WAVE_BYTES, 30),
    daemon=True,
    name="WaveCacheMaintain",
).start()
