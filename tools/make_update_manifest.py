"""Create a signed JSON update manifest for a built OBSPlay installer."""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os

from cryptography.hazmat.primitives import serialization


def _canonical(data: dict) -> bytes:
    return json.dumps(
        data, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode("utf-8")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("installer")
    parser.add_argument("--version", required=True)
    parser.add_argument("--url", required=True)
    parser.add_argument("--source-url", required=True)
    parser.add_argument("--notes", default="")
    parser.add_argument("--private-key", default=os.environ.get("OBSPLAY_UPDATE_PRIVATE_KEY", ""))
    parser.add_argument("--output", required=True)
    args = parser.parse_args()

    if not args.private_key:
        raise SystemExit("OBSPLAY_UPDATE_PRIVATE_KEY is required")
    with open(args.installer, "rb") as handle:
        content = handle.read()
    private_raw = (
        args.private_key.encode("ascii")
        if args.private_key.lstrip().startswith("-----BEGIN")
        else base64.b64decode(args.private_key, validate=True)
    )
    private_key = serialization.load_pem_private_key(private_raw, password=None)

    manifest = {
        "schema": 1,
        "version": args.version,
        "url": args.url,
        "source_url": args.source_url,
        "sha256": hashlib.sha256(content).hexdigest(),
        "size": len(content),
        "notes": args.notes,
    }
    manifest["signature"] = base64.b64encode(
        private_key.sign(_canonical(manifest))
    ).decode("ascii")
    with open(args.output, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(manifest, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
