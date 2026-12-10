"""Nothing piles up on disk.

Run with the others: python -m unittest discover -s tests
"""

import os
import tempfile
import time
import unittest
from unittest import mock

import claude_sessions as app


class UpdateLeftoverTests(unittest.TestCase):
    def test_old_leftovers_go_fresh_ones_stay(self):
        d = tempfile.mkdtemp()
        old = os.path.join(d, "csb_updater_run.exe")
        fresh = os.path.join(d, "ClaudeSessionBrowser_setup.exe")
        other = os.path.join(d, "somebody_elses.exe")
        for p in (old, fresh, other):
            open(p, "wb").close()
        t = time.time() - 3600
        os.utime(old, (t, t))
        os.utime(other, (t, t))
        with mock.patch.object(app.tempfile, "gettempdir", return_value=d):
            removed = app._clean_update_leftovers()
        self.assertEqual(removed, ["csb_updater_run.exe"])
        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.exists(fresh))    # an update may be running
        self.assertTrue(os.path.exists(other))    # not ours


class StatuslineCleanupTests(unittest.TestCase):
    def test_other_versions_and_the_old_single_file_go(self):
        d = tempfile.mkdtemp()
        cur = os.path.join(d, "statusline-" + app.VERSION)
        for sub in (cur, os.path.join(d, "statusline-0.8.0-beta.1"),
                    os.path.join(d, "statusline-0.9")):
            os.makedirs(sub)
            open(os.path.join(sub, "csb_statusline.exe"), "wb").close()
        open(os.path.join(d, "csb_statusline.exe"), "wb").close()
        open(os.path.join(d, "usage.json"), "w").close()
        with mock.patch.object(app, "STATUSLINE_DIR", d), \
                mock.patch.object(app, "STATUSLINE_VERSION_DIR", cur):
            app._statusline_aufraeumen()
        self.assertEqual(sorted(os.listdir(d)),
                         sorted(["statusline-" + app.VERSION, "usage.json"]))


if __name__ == "__main__":
    unittest.main()
