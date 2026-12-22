"""When the buddy plays "limit": by the reported usage first, by Claude Code's
own messages otherwise - never because of the output of a failed command."""

import datetime as dt
import json
import os
import tempfile
import unittest
from unittest import mock

import claude_sessions as app
import clawdmeter

NOW = 1_800_000_000.0


def iso(at):
    return dt.datetime.fromtimestamp(at, dt.timezone.utc).isoformat().replace("+00:00", "Z")


def answer(at, stop="tool_use"):
    return {"type": "assistant", "timestamp": iso(at),
            "message": {"stop_reason": stop, "content": [{"type": "text", "text": "ok"}]}}


def failed_tool(at, text):
    return {"type": "user", "timestamp": iso(at), "message": {"content": [
        {"type": "tool_result", "tool_use_id": "x", "is_error": True, "content": text}]}}


def api_message(at, text, status=None, error=None):
    line = {"type": "assistant", "timestamp": iso(at), "isApiErrorMessage": True,
            "message": {"stop_reason": "stop_sequence",
                        "content": [{"type": "text", "text": text}]}}
    if status:
        line["apiErrorStatus"] = status
    if error:
        line["error"] = error
    return line


def limit_message(at, resets_in_h=2):
    clock = dt.datetime.fromtimestamp(at + resets_in_h * 3600).strftime("%I:%M%p").lower()
    return api_message(at, f"You've hit your session limit · resets {clock}", 429, "rate_limit")


class BuddyLimitTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        os.makedirs(os.path.join(self.dir, "p"))
        self.file = os.path.join(self.dir, "p", "11111111-1111-4111-8111-111111111111.jsonl")

    def status(self, *lines):
        with open(self.file, "w", encoding="utf-8") as fh:
            fh.write("\n".join(json.dumps(x) for x in lines) + "\n")
        return app._latest_jsonl_status(self.dir)

    def kind(self, status, usage=None, held=None, now=NOW):
        return app.buddy_blocked(status, usage, held, now)[0]

    def test_output_of_a_failed_command_is_no_limit(self):
        for text in ("could not generate file, check limitbox",
                     "AssertionError: author field missing",
                     "method is overloaded",
                     "API Error: 429 rate_limit_error, please run /login"):
            with self.subTest(text=text):
                st = self.status(answer(NOW - 20), failed_tool(NOW - 10, text))
                self.assertFalse(st["is_limit"])
                self.assertEqual(self.kind(st), "")

    def test_real_limit_message_without_status_line(self):
        st = self.status(answer(NOW - 60), limit_message(NOW - 30))
        kind, until, _at = app.buddy_blocked(st, None, None, NOW)
        self.assertEqual(kind, "limit")
        self.assertAlmostEqual(until, NOW - 30 + 2 * 3600, delta=61)

    def test_old_limit_message_does_not_move_to_tomorrow(self):
        st = self.status(limit_message(NOW - 3 * 3600))
        self.assertLess(st["reset_at"], NOW)
        self.assertEqual(self.kind(st), "")

    def test_answer_after_the_message_ends_it(self):
        st = self.status(limit_message(NOW - 300), answer(NOW - 10))
        self.assertEqual(self.kind(st, held=(NOW + 3600, NOW - 300)), "")

    def test_message_scrolled_out_of_the_tail_still_counts(self):
        st = {"is_limit": False, "success_at": 0.0}
        self.assertEqual(self.kind(st, held=(NOW + 3600, NOW - 300)), "limit")
        self.assertEqual(self.kind(st, held=(NOW - 1, NOW - 300)), "")

    def test_reported_usage_decides(self):
        idle = self.status(answer(NOW - 30, "end_turn"))
        self.assertEqual(self.kind(idle, {"pct": 14, "until": NOW + 3600, "at": NOW - 29}), "")
        self.assertEqual(self.kind(idle, {"pct": 99, "until": NOW + 3600, "at": NOW - 29}), "")
        self.assertEqual(self.kind(idle, {"pct": 100, "until": NOW + 3600, "at": NOW - 29}), "limit")

    def test_low_usage_reported_later_overrules_a_message(self):
        st = self.status(limit_message(NOW - 300))
        self.assertEqual(self.kind(st, {"pct": 14, "until": NOW + 9000, "at": NOW - 10}), "")

    def test_message_beats_a_report_that_lags_behind(self):
        st = self.status(limit_message(NOW - 30))
        self.assertEqual(self.kind(st, {"pct": 97, "until": NOW + 7000, "at": NOW - 10}), "limit")
        self.assertEqual(self.kind(st, {"pct": 14, "until": NOW + 7000, "at": NOW - 600}), "limit")

    def test_working_at_full_usage_shows_the_work(self):
        st = self.status({"type": "assistant", "timestamp": iso(NOW - 5), "message": {
            "stop_reason": "tool_use",
            "content": [{"type": "tool_use", "id": "x", "name": "Bash", "input": {}}]}})
        with mock.patch.object(app, "_claude_is_busy", return_value=True):
            st = app._latest_jsonl_status(self.dir)
        self.assertEqual(self.kind(st, {"pct": 100, "until": NOW + 60, "at": NOW - 4}), "")

    def test_report_nobody_updates_any_more_is_ignored(self):
        st = self.status(answer(NOW - 10, "end_turn"))
        self.assertEqual(self.kind(st, {"pct": 100, "until": NOW + 9000, "at": NOW - 7200}), "")

    def test_sign_in_and_overload_are_errors_and_end(self):
        for msg in (api_message(NOW - 10, "Please run /login · API Error: 401", 401),
                    api_message(NOW - 10, "API Error: 529 Overloaded", 529)):
            st = self.status(msg)
            self.assertEqual(self.kind(st), "error")
            self.assertEqual(self.kind(st, now=NOW + app.API_ERROR_SHOW_S), "")

    def test_reported_usage_takes_the_fuller_window(self):
        meta = {"session_pct": 14, "session_reset_at": 5.0, "weekly_pct": 100,
                "weekly_reset_at": 9.0, "at": 3.0}
        with mock.patch.object(clawdmeter, "usage_from_statusline", return_value=({}, meta)):
            self.assertEqual(app.reported_usage(), {"pct": 100, "until": 9.0, "at": 3.0})
        with mock.patch.object(clawdmeter, "usage_from_statusline", return_value=(None, {})):
            self.assertIsNone(app.reported_usage())


if __name__ == "__main__":
    unittest.main()
