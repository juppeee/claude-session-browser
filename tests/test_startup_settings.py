"""Autostart and desktop shortcut settings on first start.

Run with the others: python -m unittest discover -s tests
"""

import json
import os
import sys
import tempfile
import unittest
from unittest import mock

import claude_sessions as app


class FirstStartTests(unittest.TestCase):
    def load(self, file_content, registry_on, frozen=True):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "settings.json")
        if file_content is not None:
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(file_content, fh)
        with mock.patch.object(app, "SETTINGS_FILE", path), \
                mock.patch.object(app, "is_autostart_enabled",
                                  return_value=registry_on), \
                mock.patch.object(sys, "frozen", frozen, create=True):
            return app.load_settings()

    def test_fresh_install_takes_the_installer_choice(self):
        self.assertFalse(self.load(None, registry_on=False)["autostart"])
        self.assertTrue(self.load(None, registry_on=True)["autostart"])

    def test_existing_settings_are_left_alone(self):
        self.assertTrue(self.load({"onboarded": True}, registry_on=False)["autostart"])
        self.assertFalse(self.load({"autostart": False}, registry_on=True)["autostart"])

    def test_not_installed_keeps_the_default(self):
        self.assertTrue(self.load(None, registry_on=False, frozen=False)["autostart"])

    def test_desktop_shortcut_is_untouched_until_chosen(self):
        self.assertIsNone(self.load(None, registry_on=False)["desktop_shortcut"])


class DesktopShortcutTests(unittest.TestCase):
    def test_name_matches_the_installer(self):
        self.assertEqual(app.DESKTOP_LNK, "Claude Session Browser.lnk")
        with open(os.path.join(os.path.dirname(app.__file__), "setup.iss"),
                  encoding="utf-8") as fh:
            iss = fh.read()
        self.assertIn('#define MyAppName "Claude Session Browser"', iss)
        self.assertIn('Name: "{autodesktop}\\{#MyAppName}.lnk"', iss)


if __name__ == "__main__":
    unittest.main()
