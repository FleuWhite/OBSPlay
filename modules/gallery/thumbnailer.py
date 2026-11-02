"""
Thumbnails, posters and scrub strips for the gallery.

Three separate on-disk caches in %TEMP%, because they have very different
lifetimes and costs:

  * tile thumbnails (~360 px) — one per clip, held in memory by the gallery for
    every file it knows about, so they are deliberately small;
  * posters (~1280 px) — only for a clip the player actually opens;
  * scrub strips (~360 px) — only for a tile the user hovers.

Durations live in a sidecar JSON next to those caches, keyed by path + mtime,
so a rescan of a large library costs zero ffprobe calls.
"""
from __future__ import annotations

import atexit
import hashlib
import json
import os
import queue
import shutil
import subprocess
import tempfile
import threading
from typing import Callable

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QImage, QPixmap

from core import paths as _paths

# Suppress console windows on Windows for every spawned subprocess
_NO_WIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_TEMP = tempfile.gettempdir()

THUMB_W  = 360      # tile thumbnails; tiles render at 106x60 / 140x78
POSTER_W = 1280     # player poster before first frame is decoded

IMAGE_EXTS = frozenset((".png", ".jpg", ".jpeg"))

_CACHE_DIR  = os.path.join(_TEMP, "obsplay_thumbs_360_v3")
_POSTER_DIR = os.path.join(_TEMP, "obsplay_posters_1280_v1")
_SCRUB_DIR  = os.path.join(_TEMP, "obsplay_scrub_360_v1")
_DUR_CACHE  = os.path.join(_TEMP, "obsplay_durations_v1.json")

# Caches from earlier versions; the 1280 px one cost ~3.7 MB of RAM per clip.
_LEGACY_CACHE_DIRS = ("obsplay_thumbs", "obsplay_thumbs_1280", "obsplay_thumbs_1280_v2")

_LOCK = threading.Lock()
_FFMPEG: str = ""
_FFMPEG_SEARCHED = False

_COMMON_FF = [
    r"C:\Program Files\obs-studio\bin\64bit\ffmpeg.exe",
    r"C:\ffmpeg\bin\ffmpeg.exe",
    r"C:\ffmpeg\ffmpeg.exe",
]

# Semaphore: max concurrent ffmpeg/ffprobe processes (shared with audio_tracks)
_SEM = threading.Semaphore(2)


def _run(args: list, timeout: int = 20) -> subprocess.CompletedProcess:
    return subprocess.run(
        args,
        capture_output=True,
        timeout=timeout,
        creationflags=_NO_WIN,
    )


def _find_ffmpeg() -> str | None:
    global _FFMPEG, _FFMPEG_SEARCHED
    with _LOCK:
        if _FFMPEG_SEARCHED:
            return _FFMPEG or None
        _FFMPEG_SEARCHED = True
        # A bundled binary always wins: it is the only one guaranteed to exist
        # on a machine where OBS is the sole prerequisite.
        bundled = _paths.bundled_ffmpeg()
        if bundled:
            _FFMPEG = bundled
            return bundled
        for name in ("ffmpeg", "ffmpeg.exe"):
            try:
                if _run([name, "-version"], timeout=5).returncode == 0:
                    _FFMPEG = name
                    return name
            except Exception:
                pass
        for p in _COMMON_FF:
            if os.path.isfile(p):
                try:
                    if _run([p, "-version"], timeout=5).returncode == 0:
                        _FFMPEG = p
                        return p
                except Exception:
                    pass
        _FFMPEG = "NOT_FOUND"
        return None


def _ffmpeg() -> str | None:
    ff = _find_ffmpeg()
    return None if not ff or ff == "NOT_FOUND" else ff


# ---------------------------------------------------------------------------
# Background workers
# ---------------------------------------------------------------------------
# A fixed pool instead of a thread per file: a 262-clip library used to spawn
# 262 threads (and 262 ffprobes) on every scan.

_JOBS: "queue.Queue[Callable[[], None]]" = queue.Queue()
_POOL_LOCK = threading.Lock()
_POOL_STARTED = False
_POOL_SIZE = 2


def _worker() -> None:
    while True:
        fn = _JOBS.get()
        try:
            fn()
        except Exception:
            pass
        finally:
            _JOBS.task_done()


def _submit(fn: Callable[[], None]) -> None:
    global _POOL_STARTED
    with _POOL_LOCK:
        if not _POOL_STARTED:
            _POOL_STARTED = True
            for i in range(_POOL_SIZE):
                threading.Thread(target=_worker, daemon=True,
                                 name=f"Thumbnailer{i}").start()
    _JOBS.put(fn)


# ---------------------------------------------------------------------------
# Duration cache
# ---------------------------------------------------------------------------

_DUR_LOCK = threading.Lock()
_DUR: dict | None = None
_DUR_DIRTY = False
_DUR_TIMER: threading.Timer | None = None


def _dur_key(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


def _dur_map() -> dict:
    """Lazily loaded cache map. Call with _DUR_LOCK held."""
    global _DUR
    if _DUR is None:
        try:
            with open(_DUR_CACHE, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            _DUR = data if isinstance(data, dict) else {}
        except Exception:
            _DUR = {}
    return _DUR


def cached_duration(path: str, mtime: float | None = None) -> float | None:
    """Duration from the on-disk cache, or None when unknown or stale."""
    if mtime is None:
        try:
            mtime = os.stat(path).st_mtime
        except OSError:
            return None
    with _DUR_LOCK:
        rec = _dur_map().get(_dur_key(path))
    try:
        cached_mtime, dur = float(rec[0]), float(rec[1])
    except (TypeError, ValueError, IndexError, KeyError):
        return None
    # An overwritten file gets a new mtime, which invalidates the entry.
    return dur if abs(cached_mtime - mtime) < 1.0 and dur > 0 else None


def store_duration(path: str, dur: float, mtime: float | None = None) -> None:
    if dur <= 0:
        return
    if mtime is None:
        try:
            mtime = os.stat(path).st_mtime
        except OSError:
            return
    with _DUR_LOCK:
        _dur_map()[_dur_key(path)] = [mtime, dur]
        _dur_mark_dirty()


def _dur_mark_dirty() -> None:
    """Schedule a debounced flush. Call with _DUR_LOCK held."""
    global _DUR_DIRTY, _DUR_TIMER
    _DUR_DIRTY = True
    if _DUR_TIMER is None:
        _DUR_TIMER = threading.Timer(2.0, _dur_flush)
        _DUR_TIMER.daemon = True
        _DUR_TIMER.start()


def _dur_flush() -> None:
    global _DUR_DIRTY, _DUR_TIMER
    with _DUR_LOCK:
        _DUR_TIMER = None
        if not _DUR_DIRTY or _DUR is None:
            return
        _DUR_DIRTY = False
        blob = json.dumps(_DUR, separators=(",", ":"))
    tmp = f"{_DUR_CACHE}.{os.getpid()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(blob)
        os.replace(tmp, _DUR_CACHE)
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass


atexit.register(_dur_flush)


def probe_duration(path: str, mtime: float | None = None) -> float:
    """Duration in seconds, from cache when possible, else ffprobe (and cache it)."""
    dur = cached_duration(path, mtime)
    if dur is not None:
        return dur
    dur = _probe_duration(path)
    if dur > 0:
        store_duration(path, dur, mtime)
    return dur


def _probe_duration(video_path: str) -> float:
    ffprobe = _paths.bundled_ffprobe()
    if not ffprobe:
        ff = _ffmpeg()
        if not ff:
            return 0.0
        ffprobe = ff.replace("ffmpeg", "ffprobe")
        if not os.path.isfile(ffprobe):
            return 0.0
    try:
        r = subprocess.run(
            [ffprobe, "-v", "quiet", "-print_format", "json",
             "-show_format", video_path],
            capture_output=True, timeout=10, text=True,
            creationflags=_NO_WIN,
        )
        return float(json.loads(r.stdout)["format"]["duration"])
    except Exception:
        return 0.0


# ---------------------------------------------------------------------------
# Cache paths / frame extraction
# ---------------------------------------------------------------------------

def _hash(path: str) -> str:
    return hashlib.md5(os.path.normcase(path).encode("utf-8", errors="replace")).hexdigest()


def _thumb_path(video_path: str) -> str:
    return os.path.join(_CACHE_DIR, f"{_hash(video_path)}.jpg")


def _poster_path(video_path: str) -> str:
    return os.path.join(_POSTER_DIR, f"{_hash(video_path)}.jpg")


def is_image(path: str) -> bool:
    return os.path.splitext(path)[1].lower() in IMAGE_EXTS


def _load(path: str) -> QPixmap | None:
    if os.path.exists(path):
        px = QPixmap(path)
        if not px.isNull():
            return px
    return None


def _written(path: str) -> bool:
    try:
        return os.path.getsize(path) > 0
    except OSError:
        return False


def _shrink_image(src: str, dst: str, width: int) -> bool:
    """Cache a downscaled copy of an image file — no ffmpeg needed."""
    img = QImage(src)
    if img.isNull():
        return False
    if img.width() > width:
        img = img.scaledToWidth(width, Qt.TransformationMode.SmoothTransformation)
    tmp = f"{dst}.{os.getpid()}.tmp"
    try:
        if not img.save(tmp, "JPG", 88):
            return False
        os.replace(tmp, dst)
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False
    return True


def _grab_frame(src: str, seek_s: float, dst: str, width: int) -> bool:
    """Single frame at seek_s. Caller owns _SEM."""
    ff = _ffmpeg()
    if not ff:
        return False
    try:
        _run([ff, "-y", "-hide_banner", "-loglevel", "error",
              "-ss", f"{seek_s:.3f}", "-i", src,
              "-frames:v", "1", "-vf", f"scale={width}:-2", "-q:v", "3", dst])
    except Exception:
        return False
    return _written(dst)


def _extract_frames(src: str, jobs: list[tuple[float, str]]) -> None:
    """
    Extract several timestamps in one ffmpeg call: one input per timestamp so
    each is a cheap input-seek, instead of decoding the whole file once.
    Caller owns _SEM.
    """
    ff = _ffmpeg()
    if not ff:
        return
    args = [ff, "-y", "-hide_banner", "-loglevel", "error"]
    for t, _ in jobs:
        args += ["-ss", f"{t:.3f}", "-i", src]
    for i, (_, dst) in enumerate(jobs):
        args += ["-map", f"{i}:v:0", "-frames:v", "1",
                 "-vf", f"scale={THUMB_W}:-2", "-q:v", "4", dst]
    try:
        _run(args, timeout=20 + 4 * len(jobs))
    except Exception:
        pass
    # One bad seek aborts the whole batch — redo the stragglers individually.
    for t, dst in jobs:
        if not _written(dst):
            _grab_frame(src, t, dst, THUMB_W)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def get_sync(video_path: str) -> QPixmap | None:
    """Cached tile thumbnail (~THUMB_W wide, no generation), or None."""
    return _load(_thumb_path(video_path))


def get_poster(video_path: str) -> QPixmap | None:
    """
    Large frame (~POSTER_W wide) for the player, generated on demand and cached
    apart from the tile thumbnails. Blocking — call off the GUI thread, or use
    request_poster().
    """
    pp = _poster_path(video_path)
    px = _load(pp)
    if px is not None:
        return px
    try:
        os.makedirs(_POSTER_DIR, exist_ok=True)
    except OSError:
        return None
    if is_image(video_path):
        ok = _shrink_image(video_path, pp, POSTER_W)
    else:
        with _SEM:
            ok = _grab_frame(video_path, 0.0, pp, POSTER_W)
    return _load(pp) if ok else None


_prefetched: set[str] = set()


def cached_poster(video_path: str) -> QPixmap | None:
    """The 1280 px poster if it is already on disk — a quick file read, safe
    on the GUI thread.  None when it has not been generated yet."""
    pp = _poster_path(video_path)
    return _load(pp) if _written(pp) else None


def prefetch_poster(video_path: str) -> None:
    """Start generating the poster in the background (once per file per
    session).  Tiles call this on hover, so by the time the click opens the
    player the sharp frame is usually waiting on disk and the player never
    swaps a blurry thumbnail for it in front of the user."""
    if not video_path or video_path in _prefetched or is_image(video_path):
        return
    if _written(_poster_path(video_path)):
        return
    _prefetched.add(video_path)
    request_poster(video_path, lambda _p, _px: None)


def request_poster(video_path: str,
                   callback: Callable[[str, QPixmap | None], None]) -> None:
    """Async get_poster(). Calls callback(path, pixmap|None)."""
    def _work():
        px = None
        try:
            px = get_poster(video_path)
        except Exception:
            pass
        callback(video_path, px)

    threading.Thread(target=_work, daemon=True, name="ThumbPoster").start()


def request(
    video_path: str,
    callback: Callable[[str, QPixmap | None, float], None],
    seek_s: float = 0.0,
) -> None:
    """
    Generate the tile thumbnail + resolve the duration in background.
    Calls callback(path, pixmap|None, duration_s) exactly once; the callback
    runs inline when everything is already cached.
    """
    tp = _thumb_path(video_path)
    cached_px = get_sync(video_path)

    if is_image(video_path):
        if cached_px is not None:
            callback(video_path, cached_px, 0.0)
            return

        def _image_work():
            os.makedirs(_CACHE_DIR, exist_ok=True)
            _shrink_image(video_path, tp, THUMB_W)
            callback(video_path, _load(tp), 0.0)

        _submit(_image_work)
        return

    dur = cached_duration(video_path)
    if cached_px is not None and dur is not None:
        callback(video_path, cached_px, dur)
        return

    if cached_px is not None:
        def _dur_only():
            with _SEM:
                d = probe_duration(video_path)
            callback(video_path, cached_px, d)

        _submit(_dur_only)
        return

    def _work():
        os.makedirs(_CACHE_DIR, exist_ok=True)
        with _SEM:
            _grab_frame(video_path, seek_s, tp, THUMB_W)
            d = probe_duration(video_path)
        callback(video_path, _load(tp), d)

    _submit(_work)


def request_scrub_frames(
    video_path: str,
    count: int,
    callback: Callable[[str, list], None],
) -> None:
    """
    Extract `count` frames spread evenly over the clip (~THUMB_W wide) for the
    hover preview, cached on disk. Calls callback(path, frames) once; the list
    may be shorter than `count` if extraction partly failed.
    """
    count = max(1, int(count))

    def _work():
        frames: list = []
        try:
            frames = _scrub_frames(video_path, count)
        except Exception:
            pass
        callback(video_path, frames)

    threading.Thread(target=_work, daemon=True, name="ThumbScrub").start()


def _scrub_frames(src: str, count: int) -> list:
    if is_image(src):
        px = get_sync(src)
        if px is None:
            os.makedirs(_CACHE_DIR, exist_ok=True)
            if _shrink_image(src, _thumb_path(src), THUMB_W):
                px = get_sync(src)
        return [px] if px is not None else []

    strip_dir = os.path.join(_SCRUB_DIR, f"{_hash(src)}_{count}")
    files = [os.path.join(strip_dir, f"{i:03d}.jpg") for i in range(count)]
    missing = [i for i, f in enumerate(files) if not _written(f)]

    if missing:
        dur = probe_duration(src)
        if dur <= 0:
            px = get_sync(src)
            return [px] if px is not None else []
        # Half-step offsets keep us off the first and last frame, which are the
        # ones most likely to be black.
        times = [dur * (i + 0.5) / count for i in range(count)]
        os.makedirs(strip_dir, exist_ok=True)
        with _SEM:
            _extract_frames(src, [(times[i], files[i]) for i in missing])

    out = []
    for f in files:
        px = _load(f)
        if px is not None:
            out.append(px)
    return out


def fmt_duration(secs: float) -> str:
    s = int(secs)
    h, m, s = s // 3600, (s % 3600) // 60, s % 60
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def _purge_legacy_caches() -> None:
    for name in _LEGACY_CACHE_DIRS:
        shutil.rmtree(os.path.join(_TEMP, name), ignore_errors=True)


threading.Thread(target=_purge_legacy_caches, daemon=True, name="ThumbPurge").start()
