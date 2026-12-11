"""Boots every module against a fake OBS and drives the gallery, player and
export end to end (see tests/app_smoke.py).  Catches cross-module breakage
that the focused unit tests miss, such as a call to a method that no longer
exists or a Qt overload PyQt6 does not have."""
from __future__ import annotations

import os
import subprocess
import sys
import unittest

from core import paths

_HERE = os.path.dirname(os.path.abspath(__file__))


@unittest.skipUnless(paths.bundled_ffmpeg(), "bundled ffmpeg (vendor/bin) is required")
class AppSmokeTest(unittest.TestCase):
    def test_all_modules_end_to_end(self) -> None:
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        result = subprocess.run(
            [sys.executable, os.path.join(_HERE, "app_smoke.py")],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=240, env=env,
        )
        out = result.stdout
        failed = [line for line in out.splitlines() if line.startswith("FAIL ")]
        self.assertIn("ERRORS: 0", out, out[-4000:] + result.stderr[-2000:])
        self.assertEqual(failed, [], out[-4000:])


if __name__ == "__main__":
    unittest.main()
