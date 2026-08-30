import json
import os
import tempfile
import unittest

from core.config import Config
from core.version import CONFIG_SCHEMA_VERSION


class ConfigTests(unittest.TestCase):
    def test_legacy_config_is_migrated_without_losing_values(self):
        with tempfile.TemporaryDirectory() as temp:
            path = os.path.join(temp, "config.json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({"quick_menu": {"hotkey": "alt+x"}}, handle)

            config = Config(path)

            self.assertEqual(config.get("quick_menu", "hotkey"), "alt+x")
            self.assertEqual(
                config.get("core", "config_schema_version"), CONFIG_SCHEMA_VERSION
            )
            with open(path, "r", encoding="utf-8") as handle:
                persisted = json.load(handle)
            self.assertEqual(
                persisted["core"]["config_schema_version"], CONFIG_SCHEMA_VERSION
            )

    def test_instances_do_not_share_nested_defaults(self):
        with tempfile.TemporaryDirectory() as temp:
            first = Config(os.path.join(temp, "first.json"))
            second = Config(os.path.join(temp, "second.json"))
            first.set("quick_menu", "hotkey", "alt+x")
            self.assertEqual(second.get("quick_menu", "hotkey"), "ctrl+shift+z")


if __name__ == "__main__":
    unittest.main()
