"""Keeping Claude Code sessions (cleanupPeriodDays).

Run with the others: python -m unittest discover -s tests
"""

import json
import os
import tempfile
import unittest
from unittest import mock

import claude_sessions as app


class KeepSessionsTests(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(), "settings.json")
        p = mock.patch.object(app, "CLAUDE_SETTINGS_FILE", self.path)
        p.start()
        self.addCleanup(p.stop)

    def write(self, d):
        with open(self.path, "w", encoding="utf-8") as fh:
            json.dump(d, fh)

    def read(self):
        with open(self.path, encoding="utf-8") as fh:
            return json.load(fh)

    def test_default_is_thirty_days(self):
        self.assertEqual(app.keep_sessions_status(),
                         {"days": 30, "own": False, "set": False})

    def test_turning_on_and_off_keeps_everything_else(self):
        self.write({"model": "opus", "hooks": {"Stop": []}})
        self.assertTrue(app.set_keep_sessions(True))
        self.assertEqual(self.read()["cleanupPeriodDays"], 36500)
        self.assertTrue(app.keep_sessions_status()["own"])
        self.assertTrue(app.set_keep_sessions(False))
        self.assertEqual(self.read(), {"model": "opus", "hooks": {"Stop": []}})

    def test_a_value_the_user_set_is_shown_and_left_alone(self):
        self.write({"cleanupPeriodDays": 90})
        self.assertEqual(app.keep_sessions_status(),
                         {"days": 90, "own": False, "set": True})
        app.set_keep_sessions(False)
        self.assertEqual(self.read()["cleanupPeriodDays"], 90)

    def test_odd_values_count_as_default(self):
        for v in (0, -5, "30", True, None):
            self.write({"cleanupPeriodDays": v})
            self.assertFalse(app.keep_sessions_status()["set"], v)


class DefaultOnTests(KeepSessionsTests):
    def test_switched_on_once_by_default(self):
        self.write({"model": "opus"})
        settings = {}
        self.assertTrue(app.keep_sessions_by_default(settings))
        self.assertEqual(self.read()["cleanupPeriodDays"], 36500)
        self.assertTrue(settings["keep_sessions_decided"])
        # Turned off by the user afterwards: the default doesn't come back.
        app.set_keep_sessions(False)
        self.assertFalse(app.keep_sessions_by_default(settings))
        self.assertNotIn("cleanupPeriodDays", self.read())

    def test_a_retention_the_user_chose_is_respected(self):
        self.write({"cleanupPeriodDays": 14})
        self.assertFalse(app.keep_sessions_by_default({}))
        self.assertEqual(self.read()["cleanupPeriodDays"], 14)


if __name__ == "__main__":
    unittest.main()
