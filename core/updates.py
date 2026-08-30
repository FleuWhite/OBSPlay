"""Signed update feed, background download and installer hand-off."""
from __future__ import annotations

from dataclasses import dataclass
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import urllib.request
import uuid

from packaging.version import InvalidVersion, Version
from PyQt6.QtCore import QObject, pyqtSignal

from core import paths
from core.version import APP_VERSION, UPDATE_FEED_URL, UPDATE_PUBLIC_KEY

_USER_AGENT = f"OBSPlay/{APP_VERSION} update-client"
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class UpdateError(RuntimeError):
    pass


@dataclass(frozen=True)
class ReleaseInfo:
    version: str
    url: str
    sha256: str
    size: int
    notes: str = ""
    source_url: str = ""

    @property
    def filename(self) -> str:
        return f"OBSPlay-Setup-{self.version}.exe"


def _canonical_payload(data: dict) -> bytes:
    unsigned = {key: value for key, value in data.items() if key != "signature"}
    return json.dumps(
        unsigned, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode("utf-8")


def parse_signed_feed(raw: bytes, public_key_b64: str) -> ReleaseInfo:
    """Verify and validate one release manifest before trusting its URL."""
    if not public_key_b64:
        raise UpdateError("This build has no update signing key")
    try:
        data = json.loads(raw.decode("utf-8"))
        signature = base64.b64decode(data["signature"], validate=True)
        public_key_raw = base64.b64decode(public_key_b64, validate=True)
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        Ed25519PublicKey.from_public_bytes(public_key_raw).verify(
            signature, _canonical_payload(data)
        )
    except Exception as exc:
        raise UpdateError("The update manifest signature is invalid") from exc

    if data.get("schema") != 1:
        raise UpdateError("Unsupported update manifest schema")
    version = str(data.get("version", "")).strip()
    url = str(data.get("url", "")).strip()
    sha256 = str(data.get("sha256", "")).strip().lower()
    source_url = str(data.get("source_url", "")).strip()
    try:
        Version(version)
    except InvalidVersion as exc:
        raise UpdateError("The update manifest contains an invalid version") from exc
    if not url.startswith("https://"):
        raise UpdateError("The update installer URL must use HTTPS")
    if source_url and not source_url.startswith("https://"):
        raise UpdateError("The source URL must use HTTPS")
    if not _SHA256_RE.fullmatch(sha256):
        raise UpdateError("The update manifest contains an invalid SHA-256 digest")
    try:
        size = int(data.get("size", 0))
    except (TypeError, ValueError) as exc:
        raise UpdateError("The update manifest contains an invalid file size") from exc
    if size <= 0:
        raise UpdateError("The update manifest contains an invalid file size")

    return ReleaseInfo(
        version=version,
        url=url,
        sha256=sha256,
        size=size,
        notes=str(data.get("notes", "")).strip()[:4000],
        source_url=source_url,
    )


def is_newer(version: str, current: str = APP_VERSION) -> bool:
    try:
        return Version(version) > Version(current)
    except InvalidVersion:
        return False


class UpdateService(QObject):
    """Network work stays off the Qt thread; results return through signals."""

    available = pyqtSignal(object)
    up_to_date = pyqtSignal()
    failed = pyqtSignal(str)
    download_progress = pyqtSignal(int)
    downloaded = pyqtSignal(object, str)

    @property
    def enabled(self) -> bool:
        return bool(UPDATE_FEED_URL and UPDATE_PUBLIC_KEY)

    def check_async(self) -> None:
        if not self.enabled:
            self.failed.emit("Updates are not configured for this build")
            return
        threading.Thread(target=self._check, daemon=True, name="UpdateCheck").start()

    def _check(self) -> None:
        try:
            request = urllib.request.Request(
                UPDATE_FEED_URL, headers={"User-Agent": _USER_AGENT}
            )
            with urllib.request.urlopen(request, timeout=15) as response:
                raw = response.read(256 * 1024 + 1)
            if len(raw) > 256 * 1024:
                raise UpdateError("The update manifest is unexpectedly large")
            release = parse_signed_feed(raw, UPDATE_PUBLIC_KEY)
            if is_newer(release.version):
                self.available.emit(release)
            else:
                self.up_to_date.emit()
        except Exception as exc:
            self.failed.emit(str(exc))

    def download_async(self, release: ReleaseInfo) -> None:
        threading.Thread(
            target=self._download,
            args=(release,),
            daemon=True,
            name="UpdateDownload",
        ).start()

    def _download(self, release: ReleaseInfo) -> None:
        final_path = os.path.join(paths.update_dir(), release.filename)
        partial_path = final_path + ".part"
        digest = hashlib.sha256()
        received = 0
        try:
            request = urllib.request.Request(
                release.url, headers={"User-Agent": _USER_AGENT}
            )
            with urllib.request.urlopen(request, timeout=30) as response, open(
                partial_path, "wb"
            ) as output:
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    received += len(chunk)
                    if received > release.size:
                        raise UpdateError("The downloaded installer is larger than expected")
                    output.write(chunk)
                    digest.update(chunk)
                    self.download_progress.emit(int(received * 100 / release.size))

            if received != release.size:
                raise UpdateError("The downloaded installer is incomplete")
            if digest.hexdigest().lower() != release.sha256:
                raise UpdateError("The downloaded installer failed its SHA-256 check")
            os.replace(partial_path, final_path)
            self.downloaded.emit(release, final_path)
        except Exception as exc:
            try:
                if os.path.exists(partial_path):
                    os.remove(partial_path)
            except OSError:
                pass
            self.failed.emit(str(exc))

    @staticmethod
    def launch_installer(path: str) -> None:
        """Start the detached helper that owns the close/install/restart flow.

        Inno checks AppMutex before it can update files. Starting it directly
        from the running app therefore races with application shutdown. The
        helper waits on this exact PID and only starts setup after the mutex is
        guaranteed to have been released.
        """
        if not os.path.isfile(path):
            raise UpdateError("The downloaded installer no longer exists")
        bundled_helper = paths.resource_path("OBSPlayUpdater.exe")
        if not os.path.isfile(bundled_helper):
            raise UpdateError("This build is missing its update helper")

        helper_path = os.path.join(
            paths.update_dir(), f"OBSPlayUpdater-{uuid.uuid4().hex[:8]}.exe"
        )
        try:
            shutil.copy2(bundled_helper, helper_path)
        except OSError as exc:
            raise UpdateError("Could not prepare the update helper") from exc

        restart_path = os.path.abspath(sys.executable)
        try:
            subprocess.Popen(
                [
                    helper_path,
                    "--parent-pid", str(os.getpid()),
                    "--installer", os.path.abspath(path),
                    "--restart", restart_path,
                ],
                close_fds=True,
                creationflags=(
                    getattr(subprocess, "DETACHED_PROCESS", 0)
                    | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                    | _CREATE_NO_WINDOW
                ),
            )
        except OSError as exc:
            try:
                os.remove(helper_path)
            except OSError:
                pass
            raise UpdateError("Could not start the update helper") from exc
