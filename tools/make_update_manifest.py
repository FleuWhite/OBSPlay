"""Create a signed JSON update manifest for a built OBSPlay installer."""
from __future__ import annotations

import argparse
import base64
from datetime import datetime, timedelta, timezone
import getpass
import hashlib
import json
import os
import re
import urllib.parse

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from packaging.version import InvalidVersion, Version


def _canonical(data: dict) -> bytes:
    return json.dumps(
        data, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode("utf-8")


def _require_https(url: str, label: str) -> str:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise SystemExit(f"{label} must be a valid HTTPS URL")
    return url


def _load_key_bytes(key_file: str) -> bytes:
    if key_file:
        with open(key_file, "rb") as handle:
            return handle.read()
    env_val = os.environ.get("OBSPLAY_UPDATE_PRIVATE_KEY", "").strip()
    if not env_val:
        raise SystemExit("Provide --private-key-file or OBSPLAY_UPDATE_PRIVATE_KEY")
    if env_val.lstrip().startswith("-----BEGIN"):
        return env_val.encode("ascii")
    return base64.b64decode(env_val, validate=True)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("installer")
    parser.add_argument("--version", required=True)
    parser.add_argument("--url", required=True)
    parser.add_argument("--source-url", required=True)
    parser.add_argument("--channel", default="stable")
    parser.add_argument("--expires-days", type=int, default=90,
                        help="the client refuses the manifest after this; re-sign before then")
    parser.add_argument("--notes", default="")
    parser.add_argument("--private-key-file", default="")
    parser.add_argument("--output", required=True)
    args = parser.parse_args()

    try:
        Version(args.version)
    except InvalidVersion as exc:
        raise SystemExit(f"Invalid --version: {args.version}") from exc
    # Same rule the client and the updater helper apply to the file name.
    if not re.fullmatch(r"[0-9][0-9A-Za-z._-]*", args.version):
        raise SystemExit(f"--version may only use 0-9 A-Z a-z . _ -: {args.version}")
    _require_https(args.url, "--url")
    _require_https(args.source_url, "--source-url")

    private_raw = _load_key_bytes(args.private_key_file)
    passphrase_env = os.environ.get("OBSPLAY_UPDATE_PRIVATE_KEY_PASSPHRASE")
    password = passphrase_env.encode("utf-8") if passphrase_env is not None else None
    try:
        private_key = serialization.load_pem_private_key(private_raw, password=password)
    except TypeError:
        prompt = getpass.getpass("Signing key passphrase: ").encode("utf-8")
        private_key = serialization.load_pem_private_key(private_raw, password=prompt)

    if not isinstance(private_key, Ed25519PrivateKey):
        raise SystemExit("Private key must be an Ed25519 key")

    with open(args.installer, "rb") as handle:
        content = handle.read()

    manifest: dict = {
        "schema": 1,
        "app": "OBSPlay",
        "channel": args.channel,
        "version": args.version,
        "url": args.url,
        "source_url": args.source_url,
        "sha256": hashlib.sha256(content).hexdigest(),
        "size": len(content),
        "notes": args.notes,
    }
    if args.expires_days <= 0:
        raise SystemExit("--expires-days must be positive: clients require an expiry")
    exp = datetime.now(timezone.utc) + timedelta(days=args.expires_days)
    manifest["expires_at"] = exp.strftime("%Y-%m-%dT%H:%M:%SZ")
    manifest["signature"] = base64.b64encode(
        private_key.sign(_canonical(manifest))
    ).decode("ascii")
    with open(args.output, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(manifest, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
