"""
File moves that never lose or duplicate a clip.

``shutil.move`` is banned in this project: on Windows a WinError 32 makes it
fall back to copy2 and then quietly fail to delete the locked source, which is
how the library once grew 26 GB of duplicates.  A move here is ``os.replace``
(atomic on one volume) and, only across volumes, an explicit copy to a
``.part`` file that is renamed into place before the source is removed.
"""
from __future__ import annotations

import errno
import os
import shutil
import time


def free_path(dest: str) -> str:
    """Never overwrite an existing clip: os.replace would silently destroy it."""
    if not os.path.exists(dest):
        return dest
    stem, ext = os.path.splitext(dest)
    i = 1
    while os.path.exists(f"{stem}_{i}{ext}"):
        i += 1
    return f"{stem}_{i}{ext}"


def _err(exc: OSError) -> str:
    return getattr(exc, "strerror", None) or str(exc)


def move_across_volumes(path: str, dest: str) -> tuple[bool, str]:
    """Copy to another drive via ``dest.part``, then drop the source.

    The copy is complete and in place before the source is touched; a source
    that cannot be removed afterwards is reported, never silently kept."""
    staging = dest + ".part"
    try:
        shutil.copy2(path, staging)        # a copy, not a move: see module doc
        os.replace(staging, dest)
    except OSError as exc:
        try:
            if os.path.exists(staging):
                os.remove(staging)
        except OSError:
            pass
        return False, _err(exc)
    try:
        os.remove(path)
    except OSError as exc:
        return True, f"copied, but the original could not be removed: {_err(exc)}"
    return True, ""


def move_file(path: str, folder: str,
              retry_delays: tuple[float, ...] = ()) -> tuple[bool, str, str]:
    """Move ``path`` into ``folder`` under a free name.

    Returns ``(ok, new_path, message)``; ``message`` may be non-empty on
    success (cross-volume copy whose source stayed behind).  ``retry_delays``
    are back-off sleeps for WinError 32 (file still open elsewhere)."""
    if not path or not os.path.isfile(path):
        return False, "", "File not found"
    if not folder or not os.path.isdir(folder):
        return False, "", "Folder not found"
    if os.path.normcase(os.path.abspath(os.path.dirname(path))) == \
            os.path.normcase(os.path.abspath(folder)):
        return True, path, ""                      # already there
    dest = free_path(os.path.join(folder, os.path.basename(path)))
    for attempt, delay in enumerate((0.0,) + tuple(retry_delays)):
        if delay:
            time.sleep(delay)
        try:
            os.replace(path, dest)
            return True, dest, ""
        except OSError as exc:
            if getattr(exc, "winerror", None) == 32 and attempt < len(retry_delays):
                continue
            # ERROR_NOT_SAME_DEVICE (17) is how Windows spells EXDEV
            if (getattr(exc, "errno", None) == errno.EXDEV
                    or getattr(exc, "winerror", None) == 17):
                ok, msg = move_across_volumes(path, dest)
                return ok, (dest if ok else ""), msg
            return False, "", _err(exc)
    return False, "", "File is in use"
