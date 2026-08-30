"""Scans the recordings directory for video files and saved frames."""
from __future__ import annotations

import os
from datetime import datetime

from modules.gallery import thumbnailer as _thumbnailer

_VIDEO_EXTS = frozenset((".mp4", ".mkv", ".ts", ".mov", ".flv"))
_IMAGE_EXTS = _thumbnailer.IMAGE_EXTS


def scan(directory: str) -> list[dict]:
    """
    Walk directory, return list of dicts (newest-first):
      path, filename, game, size_bytes, mtime, mtime_dt, pixmap,
      duration_s, duration_str, kind
    kind is "video" or "image" (saved frames under screenshots/).
    Durations come from the thumbnailer's on-disk cache, so a rescan of a large
    library costs no ffprobe calls; unknown ones stay 0.0 until a thumbnail
    request resolves them.
    pixmap starts as None — populated later by GalleryModule.
    """
    if not directory or not os.path.isdir(directory):
        return []
    results = []
    for root, dirs, files in os.walk(directory):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        game = os.path.relpath(root, directory)
        if game == ".":
            game = ""
        for fname in files:
            ext = os.path.splitext(fname)[1].lower()
            if ext in _VIDEO_EXTS:
                kind = "video"
            elif ext in _IMAGE_EXTS:
                kind = "image"
            else:
                continue
            fpath = os.path.join(root, fname)
            try:
                st = os.stat(fpath)
            except OSError:
                continue
            dur = 0.0
            if kind == "video":
                dur = _thumbnailer.cached_duration(fpath, st.st_mtime) or 0.0
            results.append({
                "path":         fpath,
                "filename":     fname,
                "game":         game,
                "size_bytes":   st.st_size,
                "mtime":        st.st_mtime,
                "mtime_dt":     datetime.fromtimestamp(st.st_mtime),
                "pixmap":       None,
                "duration_s":   dur,
                "duration_str": _thumbnailer.fmt_duration(dur) if dur else "",
                "kind":         kind,
            })
    results.sort(key=lambda x: x["mtime"], reverse=True)
    return results


def fmt_size(size_bytes: int) -> str:
    mb = size_bytes / (1024 * 1024)
    return f"{mb:.2f} MB" if mb < 1024 else f"{mb/1024:.2f} GB"
