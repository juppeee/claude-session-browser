"""The status line helper and setting it up in Claude Code's settings.

Run with the others: python -m unittest discover -s tests
"""

import json
import os
import tempfile
import time
import unittest
from unittest import mock

import claude_sessions as app
import csb_statusline as sl


def claude_json(five=None, week=None):
    rl = {}
    if five:
        rl["five_hour"] = {"used_percentage": five[0], "resets_at": five[1]}
    if week:
        rl["seven_day"] = {"used_percentage": week[0], "resets_at": week[1]}
    d = {"session_id": "x", "model": {"display_name": "Opus"}}
    if rl:
        d["rate_limits"] = rl
    return json.dumps(d).encode()


class HelperTests(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(), "csb", "usage.json")
        self.now = 1_800_000_000.0

    def test_stores_the_numbers_and_prints_them(self):
        out = sl.run(claude_json(five=(23.5, self.now + 3600),
                                 week=(41.2, self.now + 86400)),
                     now=self.now, path=self.path)
        self.assertEqual(out, "5h 24% | week 41%")
        stored = sl.read_usage(self.path)
        self.assertEqual(stored["at"], self.now)
        self.assertEqual(stored["windows"]["five_hour"]["used_percentage"], 23.5)

    def test_before_the_first_response_nothing_is_overwritten(self):
        sl.run(claude_json(week=(30, self.now + 86400)), now=self.now, path=self.path)
        out = sl.run(claude_json(), now=self.now + 5, path=self.path)
        self.assertEqual(out, "week 30%")
        self.assertEqual(sl.read_usage(self.path)["at"], self.now)

    def test_a_dropped_window_after_its_reset_counts_as_empty(self):
        sl.run(claude_json(five=(90, self.now + 60), week=(40, self.now + 86400)),
               now=self.now, path=self.path)
        # Claude Code drops five_hour once it has reset.
        out = sl.run(claude_json(week=(41, self.now + 86400)),
                     now=self.now + 120, path=self.path)
        self.assertEqual(out, "5h 0% | week 41%")
        five = sl.read_usage(self.path)["windows"]["five_hour"]
        self.assertEqual(five["used_percentage"], 0.0)

    def test_a_window_is_forgotten_one_window_length_after_reset(self):
        sl.run(claude_json(five=(90, self.now + 60), week=(40, self.now + 86400)),
               now=self.now, path=self.path)
        later = self.now + 60 + 5 * 3600 + 1
        out = sl.run(claude_json(week=(41, self.now + 86400)),
                     now=later, path=self.path)
        self.assertEqual(out, "week 41%")

    def test_garbage_in_is_harmless(self):
        self.assertEqual(sl.run(b"not json", now=self.now, path=self.path), "")
        self.assertEqual(sl.run(b"", now=self.now, path=self.path), "")
        out = sl.run(json.dumps({"rate_limits": {"five_hour": {
            "used_percentage": "x"}}}).encode(), now=self.now, path=self.path)
        self.assertEqual(out, "")


class SetupTests(unittest.TestCase):
    def setUp(self):
        self.settings = os.path.join(tempfile.mkdtemp(), "settings.json")
        p = mock.patch.object(app, "CLAUDE_SETTINGS_FILE", self.settings)
        p.start()
        self.addCleanup(p.stop)

    def write(self, d):
        with open(self.settings, "w", encoding="utf-8") as fh:
            json.dump(d, fh)

    def read(self):
        with open(self.settings, encoding="utf-8") as fh:
            return json.load(fh)

    def test_set_up_and_remove_keeps_everything_else(self):
        self.write({"model": "opus", "hooks": {"Stop": []}})
        ok, state = app.statuszeile_einrichten(True)
        self.assertTrue(ok)
        self.assertEqual(state, "ours")
        d = self.read()
        self.assertEqual(d["model"], "opus")
        self.assertIn("csb_statusline", d["statusLine"]["command"])
        ok, state = app.statuszeile_einrichten(False)
        self.assertEqual((ok, state), (True, "none"))
        self.assertEqual(self.read(), {"model": "opus", "hooks": {"Stop": []}})

    def test_a_foreign_status_line_is_never_replaced(self):
        mine = {"type": "command", "command": "~/.claude/statusline.sh"}
        self.write({"statusLine": mine})
        self.assertEqual(app.statuszeile_zustand(), "foreign")
        self.assertEqual(app.statuszeile_einrichten(True), (False, "foreign"))
        self.assertEqual(app.statuszeile_einrichten(False), (True, "foreign"))
        self.assertEqual(self.read()["statusLine"], mine)

    def test_frozen_command_works_in_bash_and_powershell(self):
        with mock.patch.object(app.sys, "frozen", True, create=True):
            cmd = app._statusline_command()
        self.assertEqual(cmd, "~/.claude/csb/statusline-%s/csb_statusline.exe"
                         % app.VERSION)
        self.assertNotIn(" ", cmd)
        self.assertNotIn("\\\\", cmd)


class NoCredentialsTests(unittest.TestCase):
    def test_the_app_never_touches_claude_credentials(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        for name in ("claude_sessions.py", "clawdmeter.py", "csb_statusline.py"):
            with open(os.path.join(root, name), encoding="utf-8") as fh:
                src = fh.read()
            for needle in (".credentials.json", "accessToken", "api.anthropic.com",
                           "oauth-2025"):
                self.assertNotIn(needle, src, f"{needle} in {name}")


if __name__ == "__main__":
    unittest.main()
