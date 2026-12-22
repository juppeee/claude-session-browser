"""The browser control comes back with the window, also when a second start
shows the window without WinForms (no VisibleChanged, only Activated)."""
import os
import sys
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import claude_sessions as cs  # noqa: E402


class Event:
    def __init__(self):
        self.handlers = []

    def __iadd__(self, fn):
        self.handlers.append(fn)
        return self

    def fire(self):
        for fn in self.handlers:
            fn(None, None)


class WebViewSaver(unittest.TestCase):
    def setUp(self):
        level = types.SimpleNamespace(Normal="normal", Low="low")
        core = types.ModuleType("Microsoft.Web.WebView2.Core")
        core.CoreWebView2MemoryUsageTargetLevel = level
        mods = {n: types.ModuleType(n) for n in
                ("Microsoft", "Microsoft.Web", "Microsoft.Web.WebView2")}
        mods["Microsoft.Web.WebView2.Core"] = core
        saved = {k: sys.modules.get(k) for k in mods}
        sys.modules.update(mods)
        self.logged = []
        patcher = mock.patch("clawdmeter.file_log", self.logged.append)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(lambda: [sys.modules.pop(k, None) if v is None
                                 else sys.modules.__setitem__(k, v)
                                 for k, v in saved.items()])
        self.wv = types.SimpleNamespace(Visible=True,
                                        CoreWebView2=types.SimpleNamespace(MemoryUsageTargetLevel="normal"))
        self.form = types.SimpleNamespace(Visible=True, VisibleChanged=Event(),
                                          Activated=Event(),
                                          browser=types.SimpleNamespace(webview=self.wv))
        self.assertTrue(cs._webview_memory_saver(types.SimpleNamespace(native=self.form)))

    def hide(self):
        self.form.Visible = False
        self.form.VisibleChanged.fire()
        # The control stays visible; only the memory level drops.
        self.assertTrue(self.wv.Visible)
        self.assertEqual(self.wv.CoreWebView2.MemoryUsageTargetLevel, "low")

    def test_shown_through_winforms(self):
        self.hide()
        self.form.Visible = True
        self.form.VisibleChanged.fire()
        self.assertTrue(self.wv.Visible)
        self.assertEqual(self.wv.CoreWebView2.MemoryUsageTargetLevel, "normal")

    def test_second_start_shows_window_without_winforms(self):
        self.hide()
        # ShowWindow from the other process: WinForms still says hidden,
        # no VisibleChanged, but the window gets activated.
        self.form.Activated.fire()
        self.assertEqual(self.wv.CoreWebView2.MemoryUsageTargetLevel, "normal")

    def test_control_hidden_by_an_older_start_is_shown(self):
        self.wv.Visible = False
        self.form.Activated.fire()
        self.assertTrue(self.wv.Visible)
        self.assertIn("app: activated: browser control was hidden, shown", self.logged)


if __name__ == "__main__":
    unittest.main()
