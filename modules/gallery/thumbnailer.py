"""
Thumbnails, posters and scrub strips for the gallery.

Three separate on-disk caches under ``%LOCALAPPDATA%\\OBSPlay\\cache``, because
they have very different lifetimes and costs:

  * tile thumbnails (~360 px) — one per clip, held in memory by the gallery for
    every file it knows about, so they are deliberately small;
  * posters (~1280 px) — only for a clip the player actually opens;
  * scrub strips (~360 px) — only for a tile the user hovers.

Durations live in a sidecar JSON next to those caches, keyed by path + mtime,
so a rescan of a large library costs zero ffprobe calls.

Thread safety: background workers decode ``QImage`` (pure CPU memory, safe off
the GUI thread) and never construct ``QPixmap``.  GUI-thread callers convert to
``QPixmap`` via :func:`to_pixmap` (or call :func:`get_sync` / :func:`cached_poster`
strictly from the Qt main thread).
"""
from __future__ import annotations

import atexit
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
import queue
import shutil
import subprocess
import tempfile
import threading
import time
from typing import Callable

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QImage, QPixmap

from core import paths as _paths, winapi as _winapi

# Suppress console windows on Windows for every spawned subprocess
_NO_WIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_TEMP = tempfile.gettempdir()

THUMB_W  = 360      # tile thumbnails; tiles render at 106x60 / 140x78
POSTER_W = 1280     # player poster before first frame is decoded

IMAGE_EXTS = frozenset((".png", ".jpg", ".jpeg"))

_CACHE_DIR  = _paths.cache_dir("thumbs_360_v3")
_POSTER_DIR = _paths.cache_dir("posters_1280_v1")
_SCRUB_DIR  = _paths.cache_dir("scrub_360_v1")
_DUR_CACHE  = os.path.join(_paths.cache_dir(), "durations_v1.json")

_MAX_THUMBS_BYTES  = 150 * 1024 * 1024
_MAX_POSTERS_BYTES = 200 * 1024 * 1024
_MAX_SCRUB_BYTES   = 250 * 1024 * 1024
_MAX_DUR_ENTRIES   = 4000
_MAX_PREFETCHED    = 512

# Legacy %TEMP% cache folders from earlier versions (migrated into %LOCALAPPDATA%).
_LEGACY_TEMP_DIRS = (
    "obsplay_thumbs",
    "obsplay_thumbs_1280",
    "obsplay_thumbs_1280_v2",
    "obsplay_thumbs_360_v3",
    "obsplay_posters_1280_v1",
    "obsplay_scrub_360_v1",
    "obsplay_waveforms_v1",
    "obsplay_preview_mix",
)
_LEGACY_TEMP_FILES = ("obsplay_durations_v1.json",)

_LOCK = threading.Lock()
_FFMPEG: str = ""
_FFMPEG_SEARCHED = False
_FFPROBE: str = ""
_FFPROBE_SEARCHED = False

_COMMON_FF = [
    r"C:\Program Files\obs-studio\bin\64bit\ffmpeg.exe",
    r"C:\ffmpeg\bin\ffmpeg.exe",
    r"C:\ffmpeg\ffmpeg.exe",
]

# Semaphore: max concurrent ffmpeg/ffprobe processes (shared with audio_tracks)
_SEM = threading.Semaphore(2)


def run_tool(args: list[str], timeout: int = 20, text: bool = False) -> subprocess.CompletedProcess:
    """Run a helper binary (ffmpeg/ffprobe) attached to the shared Kill-On-Close job."""
    proc = subprocess.Popen(
        args,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=text,
        creationflags=_NO_WIN,
    )
    _winapi.assign_process_to_shared_job(int(proc._handle))
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        raise
    return subprocess.CompletedProcess(args, proc.returncode, stdout, stderr)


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
        if _paths.is_packaged():
            _FFMPEG = ""
            return None
        which = shutil.which("ffmpeg")
        if which:
            try:
                if run_tool([which, "-version"], timeout=5).returncode == 0:
                    _FFMPEG = which
                    return which
            except Exception:
                pass
        for p in _COMMON_FF:
            if os.path.isfile(p):
                try:
                    if run_tool([p, "-version"], timeout=5).returncode == 0:
                        _FFMPEG = p
                        return p
                except Exception:
                    pass
        _FFMPEG = ""
        return None


def find_ffprobe() -> str | None:
    """Locate ffprobe alongside ffmpeg (bundled-only in packaged builds)."""
    global _FFPROBE, _FFPROBE_SEARCHED
    with _LOCK:
        if _FFPROBE_SEARCHED:
            return _FFPROBE or None
        _FFPROBE_SEARCHED = True
        bundled = _paths.bundled_ffprobe()
        if bundled:
            _FFPROBE = bundled
            return bundled
        if _paths.is_packaged():
            _FFPROBE = ""
            return None
    ff = _find_ffmpeg()
    found = ""
    if ff:
        folder = os.path.dirname(ff)
        if folder:
            for name in ("ffprobe.exe", "ffprobe"):
                cand = os.path.join(folder, name)
                if os.path.isfile(cand):
                    found = cand
                    break
    if not found:
        found = shutil.which("ffprobe") or ""
    with _LOCK:
        _FFPROBE = found
        return _FFPROBE or None


# ---------------------------------------------------------------------------
# Background workers
# ---------------------------------------------------------------------------
# Fixed pools instead of spawning an unbounded thread per clip or hover.

_JOBS: "queue.Queue[Callable[[], None]]" = queue.Queue()
_POOL_LOCK = threading.Lock()
_POOL_STARTED = False
_POOL_SIZE = 2

_POSTER_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="ThumbPoster")
_SCRUB_POOL  = ThreadPoolExecutor(max_workers=2, thread_name_prefix="ThumbScrub")
_INFLIGHT_LOCK = threading.Lock()
_POSTER_INFLIGHT: dict[str, list[Callable[[str, QImage | None], None]]] = {}
_SCRUB_INFLIGHT: dict[tuple[str, int], list[Callable[[str, list[QImage]], None]]] = {}


def _worker() -> None:
    while True:
        fn = _JOBS.get()
        try:
            fn()
        except Exception as exc:
            print(f"[Thumbnailer] worker error: {exc}")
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
        dmap = _dur_map()
        dmap[_dur_key(path)] = [mtime, dur]
        if len(dmap) > _MAX_DUR_ENTRIES:
            oldest = sorted(
                dmap.items(),
                key=lambda kv: kv[1][0] if isinstance(kv[1], list) and kv[1] else 0,
            )[: len(dmap) - _MAX_DUR_ENTRIES]
            for k, _ in oldest:
                dmap.pop(k, None)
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
        os.makedirs(os.path.dirname(_DUR_CACHE), exist_ok=True)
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
    ffprobe = find_ffprobe()
    if not ffprobe or not video_path:
        return 0.0
    try:
        r = run_tool(
            [
                ffprobe, "-protocol_whitelist", "file",
                "-v", "quiet", "-print_format", "json",
                "-show_format", "-i", os.path.abspath(video_path),
            ],
            timeout=10,
            text=True,
        )
        return float(json.loads(r.stdout)["format"]["duration"])
    except Exception:
        return 0.0


# ---------------------------------------------------------------------------
# Cache paths / frame extraction
# ---------------------------------------------------------------------------

def _stat_sig(path: str) -> str:
    try:
        st = os.stat(path)
        return f"{st.st_mtime_ns}:{st.st_size}"
    except OSError:
        return ""


def _hash(path: str) -> str:
    key = f"{os.path.normcase(os.path.abspath(path))}|{_stat_sig(path)}"
    return hashlib.md5(key.encode("utf-8", errors="replace")).hexdigest()


def _thumb_path(video_path: str) -> str:
    return os.path.join(_CACHE_DIR, f"{_hash(video_path)}.jpg")


def _poster_path(video_path: str) -> str:
    return os.path.join(_POSTER_DIR, f"{_hash(video_path)}.jpg")


def is_image(path: str) -> bool:
    return os.path.splitext(path)[1].lower() in IMAGE_EXTS


def _load_image(path: str) -> QImage | None:
    if os.path.exists(path):
        img = QImage(path)
        if not img.isNull():
            return img
    return None


def to_pixmap(obj: QImage | QPixmap | None) -> QPixmap | None:
    """Convert a ``QImage`` to ``QPixmap`` on the Qt GUI thread."""
    if obj is None:
        return None
    if isinstance(obj, QPixmap):
        return obj if not obj.isNull() else None
    if isinstance(obj, QImage) and not obj.isNull():
        px = QPixmap.fromImage(obj)
        return px if not px.isNull() else None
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
    tmp = f"{dst}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        if not img.save(tmp, "JPG", 88):
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass
            return False
        os.replace(tmp, dst)
    except OSError:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        return False
    return True


def _grab_frame(src: str, seek_s: float, dst: str, width: int) -> bool:
    """Single frame at seek_s. Caller owns _SEM."""
    ff = _find_ffmpeg()
    if not ff:
        return False
    try:
        run_tool([
            ff, "-protocol_whitelist", "file",
            "-y", "-hide_banner", "-loglevel", "error",
            "-ss", f"{seek_s:.3f}", "-i", os.path.abspath(src),
            "-frames:v", "1", "-vf", f"scale={width}:-2", "-q:v", "3",
            "-update", "1", dst,
        ])
    except Exception:
        return False
    return _written(dst)


def _extract_frames(src: str, jobs: list[tuple[float, str]]) -> None:
    """
    Extract several timestamps in one ffmpeg call: one input per timestamp so
    each is a cheap input-seek, instead of decoding the whole file once.
    Caller owns _SEM.
    """
    ff = _find_ffmpeg()
    if not ff:
        return
    abs_src = os.path.abspath(src)
    args = [ff, "-y", "-hide_banner", "-loglevel", "error"]
    for t, _ in jobs:
        # -protocol_whitelist is a per-input option: repeat it for each -i.
        args += ["-protocol_whitelist", "file", "-ss", f"{t:.3f}", "-i", abs_src]
    for i, (_, dst) in enumerate(jobs):
        args += ["-map", f"{i}:v:0", "-frames:v", "1",
                 "-vf", f"scale={THUMB_W}:-2", "-q:v", "4", "-update", "1", dst]
    try:
        run_tool(args, timeout=20 + 4 * len(jobs))
    except Exception:
        pass
    # One bad seek aborts the whole batch — redo the stragglers individually.
    for t, dst in jobs:
        if not _written(dst):
            _grab_frame(src, t, dst, THUMB_W)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def get_sync_image(video_path: str) -> QImage | None:
    """Thread-safe cached tile thumbnail (~THUMB_W wide, no generation), or None."""
    return _load_image(_thumb_path(video_path))


def get_sync(video_path: str) -> QPixmap | None:
    """GUI-thread cached tile thumbnail (~THUMB_W wide, no generation), or None."""
    return to_pixmap(get_sync_image(video_path))


def get_poster(video_path: str) -> QImage | None:
    """
    Large frame (~POSTER_W wide) for the player, generated on demand and cached
    apart from the tile thumbnails. Blocking and thread-safe (returns QImage).
    """
    pp = _poster_path(video_path)
    img = _load_image(pp)
    if img is not None:
        return img
    try:
        os.makedirs(_POSTER_DIR, exist_ok=True)
    except OSError:
        return None
    if is_image(video_path):
        ok = _shrink_image(video_path, pp, POSTER_W)
    else:
        with _SEM:
            ok = _grab_frame(video_path, 0.0, pp, POSTER_W)
    return _load_image(pp) if ok else None


_prefetched: set[str] = set()
_prefetched_lock = threading.Lock()


def cached_poster(video_path: str) -> QPixmap | None:
    """The 1280 px poster if it is already on disk — GUI-thread only."""
    pp = _poster_path(video_path)
    return to_pixmap(_load_image(pp)) if _written(pp) else None


def prefetch_poster(video_path: str) -> None:
    """Start generating the poster in the background (once per file per
    session).  Tiles call this on hover, so by the time the click opens the
    player the sharp frame is usually waiting on disk and the player never
    swaps a blurry thumbnail for it in front of the user."""
    if not video_path or is_image(video_path):
        return
    key = _dur_key(video_path)
    with _prefetched_lock:
        if key in _prefetched:
            return
        if len(_prefetched) >= _MAX_PREFETCHED:
            _prefetched.clear()
        _prefetched.add(key)
    if _written(_poster_path(video_path)):
        return
    request_poster(video_path, lambda _p, _img: None)


def request_poster(video_path: str,
                   callback: Callable[[str, QImage | None], None]) -> None:
    """Async get_poster(). Calls callback(path, image|None) from a worker thread."""
    key = _dur_key(video_path)
    with _INFLIGHT_LOCK:
        waiters = _POSTER_INFLIGHT.get(key)
        if waiters is not None:
            waiters.append(callback)
            return
        _POSTER_INFLIGHT[key] = [callback]

    def _work() -> None:
        img = None
        try:
            img = get_poster(video_path)
        except Exception as exc:
            print(f"[Thumbnailer] poster failed for {video_path}: {exc}")
        with _INFLIGHT_LOCK:
            cbs = _POSTER_INFLIGHT.pop(key, [])
        for cb in cbs:
            try:
                cb(video_path, img)
            except Exception as exc:
                print(f"[Thumbnailer] poster callback error: {exc}")

    _POSTER_POOL.submit(_work)


def request(
    video_path: str,
    callback: Callable[[str, QImage | None, float], None],
    seek_s: float = 0.0,
) -> None:
    """
    Generate the tile thumbnail + resolve the duration in background.
    Calls callback(path, image|None, duration_s) exactly once; the callback
    runs inline when everything is already cached.
    """
    tp = _thumb_path(video_path)
    cached_img = get_sync_image(video_path)

    if is_image(video_path):
        if cached_img is not None:
            callback(video_path, cached_img, 0.0)
            return

        def _image_work() -> None:
            os.makedirs(_CACHE_DIR, exist_ok=True)
            _shrink_image(video_path, tp, THUMB_W)
            callback(video_path, _load_image(tp), 0.0)

        _submit(_image_work)
        return

    dur = cached_duration(video_path)
    if cached_img is not None and dur is not None:
        callback(video_path, cached_img, dur)
        return

    if cached_img is not None:
        def _dur_only() -> None:
            with _SEM:
                d = probe_duration(video_path)
            callback(video_path, cached_img, d)

        _submit(_dur_only)
        return

    def _work() -> None:
        os.makedirs(_CACHE_DIR, exist_ok=True)
        with _SEM:
            _grab_frame(video_path, seek_s, tp, THUMB_W)
            d = probe_duration(video_path)
        callback(video_path, _load_image(tp), d)

    _submit(_work)


def request_scrub_frames(
    video_path: str,
    count: int,
    callback: Callable[[str, list[QImage]], None],
) -> None:
    """
    Extract `count` frames spread evenly over the clip (~THUMB_W wide) for the
    hover preview, cached on disk. Calls callback(path, list[QImage]) once from
    a worker thread; the list may be shorter than `count` if extraction partly failed.
    """
    count = max(1, int(count))
    key = (_dur_key(video_path), count)
    with _INFLIGHT_LOCK:
        waiters = _SCRUB_INFLIGHT.get(key)
        if waiters is not None:
            waiters.append(callback)
            return
        _SCRUB_INFLIGHT[key] = [callback]

    def _work() -> None:
        frames: list[QImage] = []
        try:
            frames = _scrub_frames(video_path, count)
        except Exception as exc:
            print(f"[Thumbnailer] scrub frames failed for {video_path}: {exc}")
        with _INFLIGHT_LOCK:
            cbs = _SCRUB_INFLIGHT.pop(key, [])
        for cb in cbs:
            try:
                cb(video_path, frames)
            except Exception as exc:
                print(f"[Thumbnailer] scrub callback error: {exc}")

    _SCRUB_POOL.submit(_work)


def _scrub_frames(src: str, count: int) -> list[QImage]:
    if is_image(src):
        img = get_sync_image(src)
        if img is None:
            os.makedirs(_CACHE_DIR, exist_ok=True)
            if _shrink_image(src, _thumb_path(src), THUMB_W):
                img = get_sync_image(src)
        return [img] if img is not None else []

    strip_dir = os.path.join(_SCRUB_DIR, f"{_hash(src)}_{count}")
    files = [os.path.join(strip_dir, f"{i:03d}.jpg") for i in range(count)]
    missing = [i for i, f in enumerate(files) if not _written(f)]

    if missing:
        dur = probe_duration(src)
        if dur <= 0:
            img = get_sync_image(src)
            return [img] if img is not None else []
        # Half-step offsets keep us off the first and last frame, which are the
        # ones most likely to be black.
        times = [dur * (i + 0.5) / count for i in range(count)]
        os.makedirs(strip_dir, exist_ok=True)
        with _SEM:
            _extract_frames(src, [(times[i], files[i]) for i in missing])

    out: list[QImage] = []
    for f in files:
        img = _load_image(f)
        if img is not None:
            out.append(img)
    return out


def invalidate(video_path: str) -> None:
    """Drop cached metadata for a clip that was deleted, renamed, or moved."""
    if not video_path:
        return
    key = _dur_key(video_path)
    with _DUR_LOCK:
        if _dur_map().pop(key, None) is not None:
            _dur_mark_dirty()
    with _prefetched_lock:
        _prefetched.discard(key)


def fmt_duration(secs: float) -> str:
    s = int(secs)
    h, m, s = s // 3600, (s % 3600) // 60, s % 60
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def _prune_flat_dir(directory: str, max_bytes: int, max_age_days: int) -> None:
    try:
        entries = []
        now = time.time()
        cutoff = now - max_age_days * 86400
        total = 0
        for e in os.scandir(directory):
            if not e.is_file(follow_symlinks=False):
                continue
            try:
                st = e.stat(follow_symlinks=False)
            except OSError:
                continue
            if st.st_mtime < cutoff:
                try:
                    os.remove(e.path)
                except OSError:
                    pass
                continue
            entries.append((st.st_mtime, st.st_size, e.path))
            total += st.st_size
        if total > max_bytes:
            entries.sort(key=lambda item: item[0])  # oldest first
            for _mtime, size, path in entries:
                if total <= max_bytes:
                    break
                try:
                    os.remove(path)
                    total -= size
                except OSError:
                    pass
    except OSError:
        pass


def _prune_strip_dir(directory: str, max_bytes: int, max_age_days: int) -> None:
    try:
        now = time.time()
        cutoff = now - max_age_days * 86400
        dirs = []
        total = 0
        for e in os.scandir(directory):
            if not e.is_dir(follow_symlinks=False):
                continue
            dir_size = 0
            newest = 0.0
            try:
                for sub in os.scandir(e.path):
                    if sub.is_file(follow_symlinks=False):
                        st = sub.stat(follow_symlinks=False)
                        dir_size += st.st_size
                        if st.st_mtime > newest:
                            newest = st.st_mtime
            except OSError:
                continue
            if newest and newest < cutoff:
                shutil.rmtree(e.path, ignore_errors=True)
                continue
            dirs.append((newest, dir_size, e.path))
            total += dir_size
        if total > max_bytes:
            dirs.sort(key=lambda item: item[0])
            for _mtime, size, path in dirs:
                if total <= max_bytes:
                    break
                shutil.rmtree(path, ignore_errors=True)
                total -= size
    except OSError:
        pass


def _maintenance_startup() -> None:
    for name in _LEGACY_TEMP_DIRS:
        shutil.rmtree(os.path.join(_TEMP, name), ignore_errors=True)
    for name in _LEGACY_TEMP_FILES:
        try:
            os.remove(os.path.join(_TEMP, name))
        except OSError:
            pass
    _prune_flat_dir(_CACHE_DIR, _MAX_THUMBS_BYTES, max_age_days=60)
    _prune_flat_dir(_POSTER_DIR, _MAX_POSTERS_BYTES, max_age_days=30)
    _prune_strip_dir(_SCRUB_DIR, _MAX_SCRUB_BYTES, max_age_days=14)


threading.Thread(target=_maintenance_startup, daemon=True, name="ThumbCacheMaintain").start()
