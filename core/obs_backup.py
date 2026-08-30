"""Transactional snapshots for the OBS files touched by first-run setup."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
import shutil
import uuid

from core import obs_locator, obs_setup, paths

_MANIFEST = "manifest.json"
_KEEP_SNAPSHOTS = 5


def _safe_relative(path: str, root: str) -> str:
    relative = os.path.relpath(os.path.abspath(path), os.path.abspath(root))
    if relative == os.pardir or relative.startswith(os.pardir + os.sep):
        raise RuntimeError(f"OBS backup target escaped its configuration root: {path}")
    return relative


def _remove_target(path: str) -> None:
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path)
    elif os.path.lexists(path):
        os.remove(path)


@dataclass(frozen=True)
class ObsSnapshot:
    directory: str

    @property
    def manifest_path(self) -> str:
        return os.path.join(self.directory, _MANIFEST)

    def restore(self) -> None:
        """Restore every target exactly to its pre-setup state."""
        config_root = obs_locator.config_dir()
        if not config_root:
            raise RuntimeError("OBS configuration directory is unavailable during restore")
        config_root = os.path.abspath(config_root)

        with open(self.manifest_path, "r", encoding="utf-8") as handle:
            manifest = json.load(handle)
        original_root = os.path.abspath(str(manifest.get("config_root", "")))
        if os.path.normcase(original_root) != os.path.normcase(config_root):
            raise RuntimeError(
                "OBS configuration location changed since this backup was created"
            )

        for item in manifest.get("items", []):
            relative = str(item.get("relative", ""))
            if not relative or os.path.isabs(relative):
                raise RuntimeError("Invalid path in OBS backup manifest")
            target = os.path.abspath(os.path.join(config_root, relative))
            _safe_relative(target, config_root)
            _remove_target(target)

            if not item.get("existed"):
                continue
            source = os.path.join(self.directory, "payload", relative)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            if item.get("kind") == "directory":
                shutil.copytree(source, target)
            else:
                shutil.copy2(source, target)


def _targets(config_root: str) -> list[str]:
    candidates = [
        obs_locator.user_ini_path(),
        obs_locator.websocket_config_path(),
        obs_setup.profile_dir(),
        obs_locator.scenes_dir(),
    ]
    unique: list[str] = []
    for candidate in candidates:
        if not candidate:
            continue
        absolute = os.path.abspath(candidate)
        _safe_relative(absolute, config_root)
        if absolute not in unique:
            unique.append(absolute)
    return unique


def create_snapshot() -> ObsSnapshot:
    """Capture all OBS configuration that setup may mutate."""
    config_root = obs_locator.config_dir()
    if not config_root:
        raise RuntimeError("OBS configuration directory not found")
    config_root = os.path.abspath(config_root)

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    destination = os.path.join(paths.backup_dir(), f"{stamp}-{uuid.uuid4().hex[:8]}")
    payload = os.path.join(destination, "payload")
    os.makedirs(payload, exist_ok=False)

    items: list[dict] = []
    try:
        for target in _targets(config_root):
            relative = _safe_relative(target, config_root)
            existed = os.path.exists(target)
            kind = "directory" if os.path.isdir(target) else "file"
            items.append({"relative": relative, "existed": existed, "kind": kind})
            if not existed:
                continue
            copied = os.path.join(payload, relative)
            os.makedirs(os.path.dirname(copied), exist_ok=True)
            if kind == "directory":
                shutil.copytree(target, copied)
            else:
                shutil.copy2(target, copied)

        manifest = {
            "created_at": datetime.now(timezone.utc).isoformat(),
            "config_root": config_root,
            "items": items,
        }
        with open(os.path.join(destination, _MANIFEST), "w", encoding="utf-8") as handle:
            json.dump(manifest, handle, indent=2)
    except Exception:
        shutil.rmtree(destination, ignore_errors=True)
        raise

    _prune_snapshots(exclude=destination)
    return ObsSnapshot(destination)


def _prune_snapshots(exclude: str = "") -> None:
    root = paths.backup_dir()
    snapshots = [
        os.path.join(root, name)
        for name in os.listdir(root)
        if os.path.isdir(os.path.join(root, name))
        and os.path.isfile(os.path.join(root, name, _MANIFEST))
    ]
    snapshots.sort(key=lambda item: os.path.getmtime(item), reverse=True)
    kept = 0
    for snapshot in snapshots:
        if os.path.abspath(snapshot) == os.path.abspath(exclude):
            kept += 1
            continue
        if kept < _KEEP_SNAPSHOTS:
            kept += 1
            continue
        shutil.rmtree(snapshot, ignore_errors=True)
