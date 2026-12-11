"""Signed update feed, background download and installer hand-off."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import base64
import hashlib
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid

from packaging.version import InvalidVersion, Version
from PyQt6.QtCore import QObject, pyqtSignal

from core import paths, winapi
from core.version import (
    APP_NAME, APP_VERSION, UPDATE_CHANNEL, UPDATE_FEED_URL, UPDATE_PUBLIC_KEY,
)

_USER_AGENT = f"{APP_NAME}/{APP_VERSION} update-client"
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
# The version becomes the installer's file name; tools/update_helper.py
# accepts only these characters there, so the feed must not promise more.
VERSION_CHARS_RE = re.compile(r"^[0-9][0-9A-Za-z._-]*$")
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_MAX_INSTALLER_BYTES = 512 * 1024 * 1024  # 512 MiB hard upper bound


class UpdateError(RuntimeError):
    pass


class _HttpsOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Reject any HTTP redirect that downgrades away from HTTPS or drops host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        parsed = urllib.parse.urlparse(resolved)
        if parsed.scheme != "https" or not parsed.hostname:
            raise urllib.error.HTTPError(
                resolved, code, "Refusing redirect to non-HTTPS URL", headers, fp,
            )
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _https_opener() -> urllib.request.OpenerDirector:
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    opener = urllib.request.OpenerDirector()
    # System/env proxy, as plain urlopen would use: behind a proxy updates
    # would otherwise just fail.  Certificates are still checked end to end.
    opener.add_handler(urllib.request.ProxyHandler())
    opener.add_handler(urllib.request.HTTPSHandler(context=ctx))
    opener.add_handler(_HttpsOnlyRedirectHandler())
    opener.add_handler(urllib.request.HTTPDefaultErrorHandler())
    opener.add_handler(urllib.request.HTTPErrorProcessor())
    return opener


def _require_https_url(url: str, label: str) -> str:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise UpdateError(f"{label} must be a valid HTTPS URL")
    return url


def _is_strict_int(value) -> bool:
    return type(value) is int


def _verify_file_digest(path: str, expected_sha256: str = "",
                        expected_size: int = 0) -> tuple[str, int]:
    digest = hashlib.sha256()
    total = 0
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > _MAX_INSTALLER_BYTES:
                raise UpdateError("The installer exceeds the maximum allowed size")
            digest.update(chunk)
    actual_sha = digest.hexdigest().lower()
    if expected_size > 0 and total != expected_size:
        raise UpdateError("The installer size no longer matches the signed manifest")
    if expected_sha256 and actual_sha != expected_sha256.lower():
        raise UpdateError("The installer failed its SHA-256 verification")
    return actual_sha, total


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
        if not isinstance(data, dict):
            raise ValueError("manifest must be a JSON object")
        signature = base64.b64decode(data["signature"], validate=True)
        public_key_raw = base64.b64decode(public_key_b64, validate=True)
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        Ed25519PublicKey.from_public_bytes(public_key_raw).verify(
            signature, _canonical_payload(data)
        )
    except Exception as exc:
        raise UpdateError("The update manifest signature is invalid") from exc

    raw_schema = data.get("schema")
    if not _is_strict_int(raw_schema) or raw_schema != 1:
        raise UpdateError("Unsupported update manifest schema")

    # All three are signed and required: without them a validly signed
    # manifest from another channel, or an old one replayed forever, would
    # be accepted and pin users to an old version.
    if data.get("app") != APP_NAME:
        raise UpdateError("The update manifest belongs to a different application")
    if data.get("channel") != UPDATE_CHANNEL:
        raise UpdateError("The update manifest is for a different release channel")

    expires_at = data.get("expires_at")
    if not isinstance(expires_at, str) or not expires_at:
        raise UpdateError("The update manifest has no expiration date")
    try:
        exp_dt = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
    except ValueError as exc:
        raise UpdateError("The update manifest has an invalid expiration date") from exc
    if exp_dt.tzinfo is None:
        exp_dt = exp_dt.replace(tzinfo=timezone.utc)
    if exp_dt < datetime.now(timezone.utc):
        raise UpdateError("The update manifest has expired")

    version = str(data.get("version", "")).strip()
    url = str(data.get("url", "")).strip()
    sha256 = str(data.get("sha256", "")).strip().lower()
    source_url = str(data.get("source_url", "")).strip()
    try:
        Version(version)
    except InvalidVersion as exc:
        raise UpdateError("The update manifest contains an invalid version") from exc
    if not VERSION_CHARS_RE.fullmatch(version):
        raise UpdateError("The update manifest contains an invalid version")
    _require_https_url(url, "The update installer URL")
    if source_url:
        _require_https_url(source_url, "The source URL")
    if not _SHA256_RE.fullmatch(sha256):
        raise UpdateError("The update manifest contains an invalid SHA-256 digest")

    raw_size = data.get("size")
    if not _is_strict_int(raw_size) or raw_size <= 0 or raw_size > _MAX_INSTALLER_BYTES:
        raise UpdateError("The update manifest contains an invalid file size")

    return ReleaseInfo(
        version=version,
        url=url,
        sha256=sha256,
        size=raw_size,
        notes=str(data.get("notes", "")).strip()[:4000],
        source_url=source_url,
    )


def is_newer(
    version: str,
    current: str = APP_VERSION,
    channel: str = UPDATE_CHANNEL,
) -> bool:
    try:
        candidate = Version(version)
        cur = Version(current)
    except InvalidVersion:
        return False
    if channel == "stable" and candidate.is_prerelease:
        return False
    return candidate > cur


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
            feed_url = _require_https_url(UPDATE_FEED_URL, "The update feed URL")
            request = urllib.request.Request(
                feed_url, headers={"User-Agent": _USER_AGENT}
            )
            with _https_opener().open(request, timeout=15) as response:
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
        update_root = os.path.realpath(paths.update_dir())
        final_path = os.path.realpath(os.path.join(update_root, release.filename))
        if os.path.normcase(os.path.commonpath([update_root, final_path])) != os.path.normcase(update_root):
            self.failed.emit("Invalid update destination path")
            return
        partial_path = f"{final_path}.{uuid.uuid4().hex[:8]}.part"
        digest = hashlib.sha256()
        received = 0
        try:
            dl_url = _require_https_url(release.url, "The update installer URL")
            request = urllib.request.Request(
                dl_url, headers={"User-Agent": _USER_AGENT}
            )
            with _https_opener().open(request, timeout=30) as response, open(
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
    def prune_old_updates(keep_path: str = "") -> None:
        """Delete stale updater helpers, downloaded setups, and .part files."""
        try:
            root = paths.update_dir()
            keep_norm = os.path.normcase(os.path.abspath(keep_path)) if keep_path else ""
            for entry in os.scandir(root):
                if not entry.is_file(follow_symlinks=False):
                    continue
                if keep_norm and os.path.normcase(os.path.abspath(entry.path)) == keep_norm:
                    continue
                low = entry.name.lower()
                if (
                    low.startswith("obsplayupdater-") and low.endswith(".exe")
                    or low.startswith("obsplay-setup-") and low.endswith(".exe")
                    or low.endswith(".part")
                ):
                    try:
                        os.remove(entry.path)
                    except OSError:
                        pass
        except OSError:
            pass

    @staticmethod
    def launch_installer(
        path: str,
        expected_sha256: str = "",
        expected_size: int = 0,
    ) -> None:
        """Start the detached helper that owns the close/install/restart flow.

        Inno checks AppMutex before it can update files. Starting it directly
        from the running app therefore races with application shutdown. The
        helper waits on this exact PID, re-verifies the installer's SHA-256,
        and only starts setup after the mutex is guaranteed to have been
        released.
        """
        if not path or not os.path.isfile(path) or os.path.islink(path):
            raise UpdateError("The downloaded installer no longer exists")
        actual_sha, actual_size = _verify_file_digest(
            path, expected_sha256=expected_sha256, expected_size=expected_size,
        )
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
            with winapi.plain_dll_search():
                subprocess.Popen(
                    [
                        helper_path,
                        "--parent-pid", str(os.getpid()),
                        "--installer", os.path.abspath(path),
                        "--expected-sha256", actual_sha,
                        "--expected-size", str(actual_size),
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
