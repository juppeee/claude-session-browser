"""Resuming a session: nothing from outside ends up as command syntax.

Run with the others: python -m unittest discover -s tests
"""

import os
import tempfile
import unittest
from unittest import mock

import claude_sessions as app

SID = "0b6f1c2e-1111-2222-3333-444455556666"


class ResumeTests(unittest.TestCase):
    def resume(self, folder_name, terminal="auto", claude="claude"):
        workdir = os.path.join(tempfile.mkdtemp(), folder_name)
        os.makedirs(workdir)
        with mock.patch.object(app.subprocess, "Popen") as popen:
            r = app.resume_session(SID, workdir,
                                   {"terminal": terminal, "claude_cmd": claude})
        return r, popen, workdir

    def test_folder_with_command_characters_is_not_on_the_command_line(self):
        # Reported risk: "Tom&Jerry" or a ";" broke the resume in cmd / wt.
        for name in ("Tom&Jerry", "a;b", "100%", "x^y"):
            for term in ("auto", "cmd"):
                with self.subTest(name=name, term=term):
                    r, popen, workdir = self.resume(name, term)
                    self.assertTrue(r["ok"])
                    args, kwargs = popen.call_args
                    self.assertNotIn(workdir, args[0])
                    self.assertTrue(all(name not in a for a in args[0]))
                    self.assertEqual(kwargs["cwd"], workdir)
                    self.assertIn(SID, args[0])

    def test_unsafe_claude_command_is_refused(self):
        for bad in ("claude & calc", "claude;x", "%COMSPEC%", "a^b"):
            with self.subTest(bad=bad):
                r, popen, _ = self.resume("p", claude=bad)
                self.assertFalse(r["ok"])
                popen.assert_not_called()

    def test_unsafe_session_id_is_refused(self):
        with mock.patch.object(app.subprocess, "Popen") as popen:
            r = app.resume_session("x & calc", tempfile.mkdtemp(), {})
        self.assertFalse(r["ok"])
        popen.assert_not_called()


if __name__ == "__main__":
    unittest.main()
