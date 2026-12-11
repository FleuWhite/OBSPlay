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
import uuid

from core import winapi


def free_path(dest: str) -> str:
    """Return a path that does not currently exist (adds ``_1``, ``_2``, ...)."""
    if not os.path.exists(dest):
        return dest
    stem, ext = os.path.splitext(dest)
    i = 1
    while os.path.exists(f"{stem}_{i}{ext}"):
        i += 1
    return f"{stem}_{i}{ext}"


def _err(exc: OSError) -> str:
    return getattr(exc, "strerror", None) or str(exc)


def _rename_unique(src: str, base_dest: str) -> str:
    """Atomically rename ``src`` into a non-existing path derived from ``base_dest``.

    Uses ``os.rename`` (which fails with ``FileExistsError`` on Windows instead
    of silently overwriting an existing clip the way ``os.replace`` does).
    """
    stem, ext = os.path.splitext(base_dest)
    for i in range(1000):
        candidate = base_dest if i == 0 else f"{stem}_{i}{ext}"
        try:
            os.rename(src, candidate)
            return candidate
        except FileExistsError:
            continue
    raise FileExistsError(errno.EEXIST, "Could not find a free filename", base_dest)


def _remove_with_retries(path: str, retry_delays: tuple[float, ...]) -> tuple[bool, str]:
    for attempt, delay in enumerate((0.0,) + tuple(retry_delays)):
        if delay:
            time.sleep(delay)
        try:
            os.remove(path)
            return True, ""
        except FileNotFoundError:
            return True, ""
        except OSError as exc:
            if getattr(exc, "winerror", None) == 32 and attempt < len(retry_delays):
                continue
            return False, _err(exc)
    return False, "File is in use"


def move_across_volumes(
    path: str,
    dest: str,
    retry_delays: tuple[float, ...] = (),
) -> tuple[bool, str, str]:
    """Copy to another drive via a unique ``.part`` file, then drop the source.

    Returns ``(ok, final_dest, message)``.  The copy is complete and renamed
    into place before the source is touched; a source that cannot be removed
    afterwards is reported, never silently kept.
    """
    staging = f"{dest}.{os.getpid()}.{uuid.uuid4().hex[:8]}.part"
    try:
        shutil.copy2(path, staging)        # a copy, not a move: see module doc
        final_dest = _rename_unique(staging, dest)
    except OSError as exc:
        try:
            if os.path.exists(staging):
                os.remove(staging)
        except OSError:
            pass
        return False, "", _err(exc)
    removed, rm_err = _remove_with_retries(path, retry_delays)
    if not removed:
        return True, final_dest, f"copied, but the original could not be removed: {rm_err}"
    return True, final_dest, ""


def move_file(path: str, folder: str,
              retry_delays: tuple[float, ...] = ()) -> tuple[bool, str, str]:
    """Move ``path`` into ``folder`` under a free name without overwriting.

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
    base_dest = os.path.join(folder, os.path.basename(path))
    for attempt, delay in enumerate((0.0,) + tuple(retry_delays)):
        if delay:
            time.sleep(delay)
        try:
            final_dest = _rename_unique(path, base_dest)
            return True, final_dest, ""
        except OSError as exc:
            if getattr(exc, "winerror", None) == 32 and attempt < len(retry_delays):
                continue
            # ERROR_NOT_SAME_DEVICE (17) is how Windows spells EXDEV
            if (getattr(exc, "errno", None) == errno.EXDEV
                    or getattr(exc, "winerror", None) == 17):
                return move_across_volumes(path, base_dest, retry_delays=retry_delays)
            return False, "", _err(exc)
    return False, "", "File is in use"


def show_in_folder(path: str) -> bool:
    """Reveal ``path`` in Explorer with the item selected (safe with special chars)."""
    return winapi.open_folder_and_select(path)
