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
    real_root = os.path.realpath(root)
    real_path = os.path.realpath(path)
    try:
        common = os.path.commonpath([real_root, real_path])
    except ValueError as exc:
        raise RuntimeError(f"OBS backup target escaped its configuration root: {path}") from exc
    if os.path.normcase(common) != os.path.normcase(real_root):
        raise RuntimeError(f"OBS backup target escaped its configuration root: {path}")
    if os.path.normcase(real_path) == os.path.normcase(real_root):
        raise RuntimeError(f"OBS backup target cannot be the configuration root itself: {path}")
    relative = os.path.relpath(real_path, real_root)
    if relative in ("", os.curdir, os.pardir) or relative.startswith(os.pardir + os.sep):
        raise RuntimeError(f"OBS backup target escaped its configuration root: {path}")
    return relative


def _validate_manifest_relative(relative: str) -> str:
    if not relative or relative in (os.curdir, os.pardir):
        raise RuntimeError("Invalid path in OBS backup manifest")
    if os.path.isabs(relative) or os.path.splitdrive(relative)[0]:
        raise RuntimeError("Invalid path in OBS backup manifest")
    norm = os.path.normpath(relative)
    if norm in ("", os.curdir, os.pardir) or norm.startswith(os.pardir + os.sep):
        raise RuntimeError("Invalid path in OBS backup manifest")
    return norm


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

        payload_root = os.path.join(self.directory, "payload")
        for item in manifest.get("items", []):
            relative = _validate_manifest_relative(str(item.get("relative", "")))
            target = os.path.abspath(os.path.join(config_root, relative))
            _safe_relative(target, config_root)
            if os.path.islink(target):
                raise RuntimeError(f"Refusing to restore over symbolic link: {target}")
            _remove_target(target)

            if not item.get("existed"):
                continue
            source = os.path.abspath(os.path.join(payload_root, relative))
            _safe_relative(source, payload_root)
            if os.path.islink(source):
                raise RuntimeError(f"Refusing to restore symbolic link from backup: {source}")
            os.makedirs(os.path.dirname(target), exist_ok=True)
            if item.get("kind") == "directory":
                shutil.copytree(source, target, symlinks=True)
            else:
                shutil.copy2(source, target, follow_symlinks=False)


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
                shutil.copytree(target, copied, symlinks=True)
            else:
                shutil.copy2(target, copied, follow_symlinks=False)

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
