"""Usage across plan shapes. Run: python -m unittest discover -s tests -v.

Anthropic dropped the 5-hour window for some plans: those accounts only
report the 7-day window. The usage has to say which windows exist instead of
reporting a 5-hour window stuck at 0%. The numbers come from Claude Code's
status line (csb_statusline.py) and are read by usage_from_statusline().
"""

import json
import os
import tempfile
import time
import unittest
from unittest.mock import patch

import claude_sessions as app
import clawdmeter


def usage(windows, now=None, at=None):
    """Write a usage file as the status line helper would, read it back."""
    now = time.time() if now is None else now
    path = os.path.join(tempfile.mkdtemp(), "usage.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"at": now if at is None else at, "windows": windows}, fh)
    return clawdmeter.usage_from_statusline(now=now, path=path)


class StatuslineUsageTests(unittest.TestCase):
    def setUp(self):
        self.now = time.time()

    def test_weekly_only_account(self):
        reset = self.now + 4 * 86400
        payload, meta = usage({"seven_day": {"used_percentage": 10.2,
                                             "resets_at": reset}}, self.now)
        self.assertEqual(payload["lim"], "w")
        self.assertEqual(payload["acct"], "week")   # upstream firmware's spelling
        self.assertEqual(payload["w"], 10)
        self.assertEqual(payload["wr"], 4 * 1440)
        self.assertEqual(payload["s"], 0)
        self.assertEqual(payload["sr"], -1)      # no such window
        self.assertEqual(payload["st"], "allowed")
        self.assertEqual(meta["windows"], "w")
        self.assertEqual(meta["session_reset_at"], 0.0)
        self.assertEqual(meta["weekly_reset_at"], reset)
        self.assertEqual(meta["weekly_pct"], 10)

    def test_both_windows_payload_is_unchanged(self):
        payload, meta = usage({
            "five_hour": {"used_percentage": 42, "resets_at": self.now + 3600},
            "seven_day": {"used_percentage": 18, "resets_at": self.now + 86400},
        }, self.now)
        self.assertNotIn("lim", payload)         # old firmware sees no change
        self.assertEqual((payload["s"], payload["sr"]), (42, 60))
        self.assertEqual((payload["w"], payload["wr"]), (18, 1440))
        self.assertEqual(payload["acct"], "pro")
        self.assertEqual(meta["windows"], "sw")

    def test_session_only_account(self):
        payload, meta = usage({"five_hour": {"used_percentage": 64,
                                             "resets_at": self.now + 5700}}, self.now)
        self.assertEqual(payload["lim"], "s")
        self.assertEqual(payload["s"], 64)
        self.assertEqual(payload["wr"], -1)
        self.assertEqual(meta["windows"], "s")

    def test_full_limit_is_rejected(self):
        payload, _ = usage({"five_hour": {"used_percentage": 100,
                                          "resets_at": self.now + 600}}, self.now)
        self.assertEqual(payload["st"], "rejected")

    def test_a_window_that_has_reset_reads_empty(self):
        payload, meta = usage({
            "five_hour": {"used_percentage": 88, "resets_at": self.now - 60},
            "seven_day": {"used_percentage": 50, "resets_at": self.now + 86400},
        }, self.now)
        self.assertEqual((payload["s"], payload["sr"]), (0, 0))
        self.assertEqual(meta["session_reset_at"], 0.0)

    def test_report_time_is_passed_on(self):
        _, meta = usage({"seven_day": {"used_percentage": 1,
                                       "resets_at": self.now + 60}},
                        self.now, at=self.now - 900)
        self.assertEqual(meta["at"], self.now - 900)

    def test_nothing_reported_yet(self):
        self.assertEqual(usage({}, self.now), (None, {}))
        missing = os.path.join(tempfile.mkdtemp(), "nope.json")
        self.assertEqual(clawdmeter.usage_from_statusline(path=missing), (None, {}))


class _Tray:
    def __init__(self):
        self.messages = []
        self.icon = self

    def notify(self, text, title):
        self.messages.append(text)


class _Buddy:
    def __init__(self):
        self.resets = 0

    def _notify_limit_reset(self):
        self.resets += 1


def make_api(**settings):
    """An Api with just the state on_usage_meta / limit_state touch."""
    api = app.Api.__new__(app.Api)
    api.settings = {"limit_warn_pct": 90, "notify_limit_near": True}
    api.settings.update(settings)
    api._tray = _Tray()
    api.buddy = _Buddy()
    return api


class LimitWatchTests(unittest.TestCase):
    def setUp(self):
        self.save = patch.object(app, "save_json")
        self.save.start()
        self.addCleanup(self.save.stop)
        self.now = time.time()

    def meta(self, **kw):
        base = {"session_pct": 0, "session_reset_at": 0.0, "weekly_pct": 0,
                "weekly_reset_at": 0.0, "windows": "sw", "at": self.now}
        base.update(kw)
        return base

    def test_weekly_only_account_gets_a_warning(self):
        api = make_api()
        reset = self.now + 2 * 86400 + 3 * 3600
        api.on_usage_meta(self.meta(windows="w", weekly_pct=93,
                                    weekly_reset_at=reset))
        self.assertEqual(len(api._tray.messages), 1)
        self.assertIn("93%", api._tray.messages[0])
        self.assertIn("2 d", api._tray.messages[0])
        self.assertEqual(api.settings["limit_window_kind"], "w")
        # Once per window, not once per poll.
        api.on_usage_meta(self.meta(windows="w", weekly_pct=94,
                                    weekly_reset_at=reset))
        self.assertEqual(len(api._tray.messages), 1)

    def test_weekly_only_below_threshold_stays_quiet(self):
        api = make_api()
        api.on_usage_meta(self.meta(windows="w", weekly_pct=10,
                                    weekly_reset_at=self.now + 86400))
        self.assertEqual(api._tray.messages, [])

    def test_five_hour_window_still_drives_the_warning_when_present(self):
        api = make_api()
        api.on_usage_meta(self.meta(session_pct=95,
                                    session_reset_at=self.now + 1800,
                                    weekly_pct=20,
                                    weekly_reset_at=self.now + 86400))
        self.assertEqual(len(api._tray.messages), 1)
        self.assertIn("95%", api._tray.messages[0])
        # "s" is the default, so it is only written once it has to change.
        self.assertEqual(api.settings.get("limit_window_kind", "s"), "s")

    def test_weekly_reset_after_a_full_week_announces_the_reset(self):
        api = make_api()
        old = self.now + 3600
        api.on_usage_meta(self.meta(windows="w", weekly_pct=100,
                                    weekly_reset_at=old))
        api.on_usage_meta(self.meta(windows="w", weekly_pct=0,
                                    weekly_reset_at=old + 7 * 86400))
        self.assertEqual(api.buddy.resets, 1)

    def test_a_window_that_was_only_near_the_limit_is_no_reset(self):
        # Reported: "limit is back" although the limit was never full.
        api = make_api()
        old = self.now + 1800
        api.on_usage_meta(self.meta(session_pct=97, session_reset_at=old,
                                    weekly_pct=20, weekly_reset_at=self.now + 86400))
        api.on_usage_meta(self.meta(session_pct=3, session_reset_at=old + 5 * 3600,
                                    weekly_pct=21, weekly_reset_at=self.now + 86400))
        self.assertEqual(api.buddy.resets, 0)
        self.assertEqual(len(api._tray.messages), 1)   # the warning, nothing else

    def test_losing_the_five_hour_window_is_not_a_reset(self):
        # Hot 5-hour window, then the plan stops reporting one. The weekly
        # reset time differs from the stored 5h one, but nothing ran out.
        api = make_api()
        api.on_usage_meta(self.meta(session_pct=96,
                                    session_reset_at=self.now + 1800,
                                    weekly_pct=30,
                                    weekly_reset_at=self.now + 86400))
        api.on_usage_meta(self.meta(windows="w", weekly_pct=30,
                                    weekly_reset_at=self.now + 86400))
        self.assertEqual(api.buddy.resets, 0)

    def test_limit_state_reports_windows_and_weekly_hit(self):
        api = make_api()
        api.on_usage_meta(self.meta(windows="w", weekly_pct=100,
                                    weekly_reset_at=self.now + 86400))
        st = api.limit_state()
        self.assertEqual(st["windows"], "w")
        self.assertTrue(st["hit"])
        self.assertEqual(st["wpct"], 100)
        self.assertEqual(st["reset_at"], 0)

    def test_limit_state_hit_follows_five_hour_window_when_present(self):
        api = make_api()
        api.on_usage_meta(self.meta(session_pct=40,
                                    session_reset_at=self.now + 1800,
                                    weekly_pct=100,
                                    weekly_reset_at=self.now + 86400))
        st = api.limit_state()
        self.assertEqual(st["windows"], "sw")
        self.assertFalse(st["hit"])


if __name__ == "__main__":
    unittest.main()
