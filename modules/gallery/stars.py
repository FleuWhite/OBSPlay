"""
Starred clips — a small persistent set of file paths.

Stored as JSON (``%LOCALAPPDATA%\\OBSPlay\\stars.json``) and keyed by the
normalised absolute path, so ``D:\\Clips\\a.mp4`` and ``d:/clips/A.mp4`` are
one clip.  Pure Python, no Qt: the Smart Folders worker thread may call
``rename`` while the UI thread paints, so every access goes through a lock.

A star is a promise that the clip is kept: the storage card's clean-up review
never offers a starred clip.  The set therefore follows the file — rename,
move and delete in the gallery, Smart Folders moves — and is pruned only of
paths that are really gone (see ``prune_missing``).
"""
from __future__ import annotations

import json
import os
import threading
from typing import Iterable

_VERSION = 1


def norm(path: str) -> str:
    """Key for a path: absolute, normalised separators, case-folded."""
    if not path:
        return ""
    return os.path.normcase(os.path.normpath(os.path.abspath(path)))


class StarStore:
    """Set of starred paths.  ``path=None`` keeps it in memory only (tests,
    or a panel built without a module)."""

    def __init__(self, path: str | None = None) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._keys: set[str] = set()
        self._load()

    # ── persistence ──────────────────────────────────────────────────────────

    def _load(self) -> None:
        if not self._path or not os.path.isfile(self._path):
            return
        try:
            with open(self._path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError) as exc:
            print(f"[Stars] could not read {self._path}: {exc}")
            return
        items = data.get("starred", []) if isinstance(data, dict) else data
        if isinstance(items, list):
            self._keys = {norm(p) for p in items if isinstance(p, str) and p}

    def _save_locked(self) -> None:
        if not self._path:
            return
        tmp = self._path + ".tmp"
        try:
            os.makedirs(os.path.dirname(self._path) or ".", exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"version": _VERSION, "starred": sorted(self._keys)},
                          f, ensure_ascii=False, indent=1)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self._path)
        except OSError as exc:
            print(f"[Stars] could not save {self._path}: {exc}")
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass

    # ── queries ──────────────────────────────────────────────────────────────

    def is_starred(self, path: str) -> bool:
        key = norm(path)
        with self._lock:
            return bool(key) and key in self._keys

    def count_in(self, paths: Iterable[str]) -> int:
        with self._lock:
            return sum(1 for p in paths if norm(p) in self._keys)

    def __len__(self) -> int:
        with self._lock:
            return len(self._keys)

    # ── changes ──────────────────────────────────────────────────────────────

    def toggle(self, path: str) -> bool:
        """Flip one clip; returns the new state."""
        key = norm(path)
        if not key:
            return False
        with self._lock:
            if key in self._keys:
                self._keys.discard(key)
                state = False
            else:
                self._keys.add(key)
                state = True
            self._save_locked()
        return state

    def set_many(self, paths: Iterable[str], starred: bool) -> int:
        """Star (or unstar) every path; one write.  Returns how many changed."""
        keys = {norm(p) for p in paths if p}
        keys.discard("")
        with self._lock:
            before = len(self._keys)
            if starred:
                self._keys |= keys
            else:
                self._keys -= keys
            changed = abs(len(self._keys) - before)
            if changed:
                self._save_locked()
        return changed

    def rename(self, old: str, new: str) -> bool:
        """The file moved or was renamed: carry its star along.  A no-op
        (and no write) when ``old`` was not starred — so calling it twice for
        one move, from the panel and from the module, is harmless."""
        ko, kn = norm(old), norm(new)
        if not ko or not kn or ko == kn:
            return False
        with self._lock:
            if ko not in self._keys:
                return False
            self._keys.discard(ko)
            self._keys.add(kn)
            self._save_locked()
        return True

    def forget(self, path: str) -> bool:
        key = norm(path)
        with self._lock:
            if key not in self._keys:
                return False
            self._keys.discard(key)
            self._save_locked()
        return True

    def prune_missing(self, root: str, present: Iterable[str]) -> int:
        """Drop stars under ``root`` whose file is gone — moved by something
        outside OBSPlay, or deleted in Explorer.  Only runs when ``root`` is
        reachable: an unplugged drive must not wipe every star on it.  Paths
        outside ``root`` are left alone (clips moved to another folder keep
        their star even though the gallery no longer shows them)."""
        rk = norm(root)
        if not rk or not os.path.isdir(root):
            return 0
        seen = {norm(p) for p in present}
        prefix = rk.rstrip("\\/") + os.sep
        with self._lock:
            gone = {k for k in self._keys
                    if k.startswith(prefix) and k not in seen and not os.path.exists(k)}
            if gone:
                self._keys -= gone
                self._save_locked()
        return len(gone)


def default_path() -> str:
    from core import paths
    return os.path.join(paths.user_data_dir(), "stars.json")
