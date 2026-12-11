import base64
import hashlib
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from core.updates import (
    UpdateError, UpdateService, _canonical_payload, is_newer, parse_signed_feed,
)


class UpdateManifestTests(unittest.TestCase):
    def _signed_feed(self):
        key = Ed25519PrivateKey.generate()
        public_raw = key.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        installer = b"installer-content"
        manifest = {
            "schema": 1,
            "version": "0.2.0",
            "url": "https://example.test/OBSPlay-Setup-0.2.0.exe",
            "source_url": "https://example.test/OBSPlay-0.2.0-source.zip",
            "sha256": hashlib.sha256(installer).hexdigest(),
            "size": len(installer),
            "notes": "Update test",
            "app": "OBSPlay",
            "channel": "stable",
            "expires_at": "2999-01-01T00:00:00Z",
        }
        manifest["signature"] = base64.b64encode(
            key.sign(_canonical_payload(manifest))
        ).decode("ascii")
        raw = json.dumps(manifest).encode("utf-8")
        return raw, base64.b64encode(public_raw).decode("ascii")

    def test_valid_signed_feed(self):
        raw, public_key = self._signed_feed()
        release = parse_signed_feed(raw, public_key)
        self.assertEqual(release.version, "0.2.0")
        self.assertTrue(is_newer(release.version, "0.1.0"))

    def test_tampered_feed_is_rejected(self):
        raw, public_key = self._signed_feed()
        tampered = raw.replace(b"0.2.0", b"9.9.9")
        with self.assertRaises(UpdateError):
            parse_signed_feed(tampered, public_key)

    def test_downgrade_is_not_newer(self):
        self.assertFalse(is_newer("0.0.9", "0.1.0"))

    def test_installer_is_started_through_copied_helper(self):
        with tempfile.TemporaryDirectory() as temp:
            installer = os.path.join(temp, "setup.exe")
            helper = os.path.join(temp, "bundled-updater.exe")
            update_dir = os.path.join(temp, "updates")
            os.makedirs(update_dir)
            for item in (installer, helper):
                with open(item, "wb") as handle:
                    handle.write(b"test")

            with (
                patch("core.updates.paths.resource_path", return_value=helper),
                patch("core.updates.paths.update_dir", return_value=update_dir),
                patch("core.updates.subprocess.Popen") as popen,
            ):
                UpdateService.launch_installer(installer)

            command = popen.call_args.args[0]
            self.assertTrue(command[0].startswith(update_dir))
            self.assertTrue(os.path.isfile(command[0]))
            self.assertIn("--parent-pid", command)
            self.assertIn(os.path.abspath(installer), command)


if __name__ == "__main__":
    unittest.main()
