"""A second start asks the running app to open its window through an event
(instead of ShowWindow from the other process, which un-maximised the window
and left it empty)."""
import os
import sys
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import claude_sessions as cs  # noqa: E402


@unittest.skipUnless(sys.platform == "win32", "Windows events")
class OpenEvent(unittest.TestCase):
    def test_second_start_opens_the_window(self):
        opened = threading.Event()
        name = "Local\\ClaudeSessionBrowser.Open.test-%d" % os.getpid()
        with mock.patch.object(cs, "_OPEN_EVENT", name), \
                mock.patch.object(cs, "_app_log", lambda m: None):
            ev = cs._listen_for_open(opened.set)
            self.assertTrue(ev)
            self.assertTrue(cs._signal_open(0))
            self.assertTrue(opened.wait(5))

    def test_no_listener_falls_back(self):
        name = "Local\\ClaudeSessionBrowser.Open.none-%d" % os.getpid()
        with mock.patch.object(cs, "_OPEN_EVENT", name), \
                mock.patch.object(cs, "_app_log", lambda m: None):
            self.assertFalse(cs._signal_open(0))


if __name__ == "__main__":
    unittest.main()
