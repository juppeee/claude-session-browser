"""Only one instance runs, also right after an update.

Run with the others: python -m unittest discover -s tests
"""

import unittest
from unittest import mock

import claude_sessions as app


class SecondStartTests(unittest.TestCase):
    def run_second(self, info, pids, acquire, restore=False):
        killed = []
        with mock.patch.object(app, "_read_instance_info", return_value=info), \
                mock.patch.object(app, "_other_app_pids", return_value=pids), \
                mock.patch.object(app, "_terminate", side_effect=killed.append), \
                mock.patch.object(app, "_acquire_single_instance",
                                  side_effect=acquire), \
                mock.patch.object(app, "_restore_existing_window",
                                  return_value=restore), \
                mock.patch.object(app.time, "sleep"):
            return app._resolve_second_start(), killed

    def test_outdated_version_is_ended_and_replaced(self):
        # Reported: after an update the old and the new version both ran.
        res, killed = self.run_second(
            {"pid": 11, "version": "0.0.1"}, [11],
            acquire=[(False, None), (True, "h")])
        self.assertEqual(res, (True, "h"))
        self.assertEqual(killed, [11])

    def test_version_from_before_this_check_counts_as_outdated(self):
        res, killed = self.run_second(None, [7],
                                      acquire=[(False, None), (True, "h")])
        self.assertEqual(res, (True, "h"))
        self.assertEqual(killed, [7])

    def test_same_version_is_brought_up_instead(self):
        res, killed = self.run_second(
            {"pid": 5, "version": app.VERSION}, [5],
            acquire=lambda: (False, None), restore=True)
        self.assertIsNone(res)
        self.assertEqual(killed, [])

    def test_same_version_still_starting_is_waited_for(self):
        calls = {"n": 0}

        def restore():
            calls["n"] += 1
            return calls["n"] >= 3          # its window shows up a bit later

        with mock.patch.object(app, "_read_instance_info",
                               return_value={"pid": 5, "version": app.VERSION}), \
                mock.patch.object(app, "_other_app_pids", return_value=[5]), \
                mock.patch.object(app, "_terminate") as term, \
                mock.patch.object(app, "_acquire_single_instance",
                                  return_value=(False, None)), \
                mock.patch.object(app, "_restore_existing_window",
                                  side_effect=restore), \
                mock.patch.object(app.time, "sleep"):
            self.assertIsNone(app._resolve_second_start())
        term.assert_not_called()

    def test_never_a_second_instance_if_nothing_works(self):
        res, _ = self.run_second({"pid": 5, "version": app.VERSION}, [5],
                                 acquire=lambda: (False, None))
        self.assertIsNone(res)


class QuitForUpdateTests(unittest.TestCase):
    def test_update_quits_for_real_instead_of_hiding_in_the_tray(self):
        api = app.Api.__new__(app.Api)
        calls = []
        api._real_quit = lambda: calls.append("quit")

        class Win:
            def destroy(self):
                calls.append("destroy")

        api._quit_for_update(Win())
        self.assertEqual(calls, ["quit"])

    def test_without_the_quit_hook_the_window_is_closed(self):
        api = app.Api.__new__(app.Api)
        calls = []

        class Win:
            def destroy(self):
                calls.append("destroy")

        api._quit_for_update(Win())
        self.assertEqual(calls, ["destroy"])


if __name__ == "__main__":
    unittest.main()
