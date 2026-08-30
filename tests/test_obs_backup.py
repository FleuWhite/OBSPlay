import json
import os
import tempfile
import unittest
from unittest.mock import patch

from core import obs_backup


class ObsBackupTests(unittest.TestCase):
    def test_snapshot_restores_existing_and_removes_new_targets(self):
        with tempfile.TemporaryDirectory() as temp:
            config_root = os.path.join(temp, "obs-studio")
            backup_root = os.path.join(temp, "backups")
            user_ini = os.path.join(config_root, "global.ini")
            websocket = os.path.join(config_root, "plugin_config", "obs-websocket", "config.json")
            profile = os.path.join(config_root, "basic", "profiles", "OBSPlay")
            scenes = os.path.join(config_root, "basic", "scenes")

            os.makedirs(profile, exist_ok=True)
            os.makedirs(scenes, exist_ok=True)
            with open(user_ini, "w", encoding="utf-8") as handle:
                handle.write("original-global")
            with open(os.path.join(profile, "basic.ini"), "w", encoding="utf-8") as handle:
                handle.write("original-profile")
            with open(os.path.join(scenes, "Existing.json"), "w", encoding="utf-8") as handle:
                handle.write("original-scene")
            os.makedirs(backup_root, exist_ok=True)

            patches = (
                patch("core.obs_backup.obs_locator.config_dir", return_value=config_root),
                patch("core.obs_backup.obs_locator.user_ini_path", return_value=user_ini),
                patch("core.obs_backup.obs_locator.websocket_config_path", return_value=websocket),
                patch("core.obs_backup.obs_setup.profile_dir", return_value=profile),
                patch("core.obs_backup.obs_locator.scenes_dir", return_value=scenes),
                patch("core.obs_backup.paths.backup_dir", return_value=backup_root),
            )
            for item in patches:
                item.start()
            self.addCleanup(lambda: [item.stop() for item in reversed(patches)])

            snapshot = obs_backup.create_snapshot()
            with open(snapshot.manifest_path, "r", encoding="utf-8") as handle:
                self.assertEqual(json.load(handle)["config_root"], config_root)

            with open(user_ini, "w", encoding="utf-8") as handle:
                handle.write("changed-global")
            os.makedirs(os.path.dirname(websocket), exist_ok=True)
            with open(websocket, "w", encoding="utf-8") as handle:
                handle.write("new-websocket")
            with open(os.path.join(profile, "basic.ini"), "w", encoding="utf-8") as handle:
                handle.write("changed-profile")
            with open(os.path.join(scenes, "New.json"), "w", encoding="utf-8") as handle:
                handle.write("new-scene")

            snapshot.restore()

            with open(user_ini, "r", encoding="utf-8") as handle:
                self.assertEqual(handle.read(), "original-global")
            with open(os.path.join(profile, "basic.ini"), "r", encoding="utf-8") as handle:
                self.assertEqual(handle.read(), "original-profile")
            self.assertFalse(os.path.exists(websocket))
            self.assertFalse(os.path.exists(os.path.join(scenes, "New.json")))
            self.assertTrue(os.path.exists(os.path.join(scenes, "Existing.json")))


if __name__ == "__main__":
    unittest.main()
