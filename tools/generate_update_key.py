"""Generate an Ed25519 release key without printing the private key."""
from __future__ import annotations

import argparse
import base64
import getpass
import os
import subprocess

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


def _restrict_windows_acl(path: str) -> None:
    if os.name != "nt":
        return
    user = os.environ.get("USERNAME", "")
    if not user:
        os.remove(path)
        raise SystemExit("USERNAME is not set; cannot restrict the key's ACL. Key deleted.")
    domain = os.environ.get("USERDOMAIN", "")
    principal = f"{domain}\\{user}" if domain else user
    icacls = os.path.join(
        os.environ.get("SystemRoot") or r"C:\Windows", "System32", "icacls.exe",
    )
    result = subprocess.run(
        [icacls, path, "/inheritance:r", "/grant:r", f"{principal}:F"],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        # A key left with inherited ACLs is readable by other accounts:
        # better no key than a leaked one.
        try:
            os.remove(path)
        except OSError:
            pass
        raise SystemExit(f"Could not restrict access to {path}; key deleted.\n"
                         f"{result.stdout}{result.stderr}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("output", help="private PEM destination (store outside the repo)")
    parser.add_argument(
        "--unencrypted",
        action="store_true",
        help="write an unencrypted PEM (not recommended outside sealed CI)",
    )
    args = parser.parse_args()

    if args.unencrypted:
        encryption = serialization.NoEncryption()
    else:
        pw1 = getpass.getpass("Passphrase for new signing key: ")
        pw2 = getpass.getpass("Confirm passphrase: ")
        if not pw1 or pw1 != pw2:
            raise SystemExit("Passphrases must be non-empty and match")
        encryption = serialization.BestAvailableEncryption(pw1.encode("utf-8"))

    key = Ed25519PrivateKey.generate()
    private_pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=encryption,
    )
    with open(args.output, "xb") as handle:
        handle.write(private_pem)
    _restrict_windows_acl(os.path.abspath(args.output))
    public_raw = key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    print(base64.b64encode(public_raw).decode("ascii"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
