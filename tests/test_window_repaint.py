"""The browser control follows the window, also when the window comes back
without VisibleChanged (a second start shows it from another process)."""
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


class Size:
    def __init__(self, w, h):
        self.Width, self.Height = w, h


class Core:
    MemoryUsageTargetLevel = "normal"


class WebView:
    def __init__(self):
        self.Visible = True
        self.Size = Size(800, 600)
        self.CoreWebView2 = Core()
        self.sizes = []

    def Invalidate(self):
        pass

    def __setattr__(self, name, value):
        if name == "Size" and hasattr(self, "sizes"):
            self.sizes.append((value.Width, value.Height))
        object.__setattr__(self, name, value)


class Form:
    def __init__(self):
        self.Visible = True
        self.VisibleChanged = Event()
        self.Activated = Event()
        self.browser = types.SimpleNamespace(webview=WebView())

    def PerformLayout(self):
        pass


class WindowRepaint(unittest.TestCase):
    def setUp(self):
        level = types.SimpleNamespace(Normal="normal", Low="low")
        core_mod = types.ModuleType("Microsoft.Web.WebView2.Core")
        core_mod.CoreWebView2MemoryUsageTargetLevel = level
        self.mods = {name: types.ModuleType(name) for name in
                     ("Microsoft", "Microsoft.Web", "Microsoft.Web.WebView2")}
        self.mods["Microsoft.Web.WebView2.Core"] = core_mod
        forms = types.ModuleType("System.Windows.Forms")
        forms.FormWindowState = types.SimpleNamespace(Maximized="Maximized")
        for name in ("System", "System.Windows"):
            self.mods[name] = types.ModuleType(name)
        self.mods["System.Windows.Forms"] = forms
        self.saved = {k: sys.modules.get(k) for k in self.mods}
        sys.modules.update(self.mods)
        self.logged = []
        patcher = mock.patch("clawdmeter.file_log", self.logged.append)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.form = Form()
        self.assertTrue(cs._webview_memory_saver(
            types.SimpleNamespace(native=self.form)))
        self.wv = self.form.browser.webview

    def tearDown(self):
        for k, v in self.saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v

    def test_hide_and_show(self):
        self.form.Visible = False
        self.form.VisibleChanged.fire()
        self.assertFalse(self.wv.Visible)
        self.assertEqual(self.wv.CoreWebView2.MemoryUsageTargetLevel, "low")
        self.form.Visible = True
        self.form.VisibleChanged.fire()
        self.assertTrue(self.wv.Visible)
        self.assertEqual(self.wv.CoreWebView2.MemoryUsageTargetLevel, "normal")
        # repainted: bounds changed and put back
        self.assertEqual(self.wv.sizes[-2:], [(800, 599), (800, 600)])

    def test_shown_without_visible_changed(self):
        self.form.Visible = False
        self.form.VisibleChanged.fire()
        self.form.Visible = True          # ShowWindow from the other process
        self.form.Activated.fire()
        self.assertTrue(self.wv.Visible)
        self.assertEqual(self.wv.CoreWebView2.MemoryUsageTargetLevel, "normal")
        self.assertEqual(self.wv.sizes[-1], (800, 600))
        self.assertIn("window: control was still hidden (activated)", self.logged)

    def test_maximised_window_comes_back_maximised(self):
        self.form.WindowState = "Maximized"
        cs.remember_window_state(types.SimpleNamespace(native=self.form))
        self.form.Visible = False
        self.form.WindowState = "Normal"     # what the user saw
        self.form.VisibleChanged.fire()
        self.form.Visible = True
        self.form.VisibleChanged.fire()
        self.assertEqual(self.form.WindowState, "Maximized")
        # only once: a later restore by the user stays restored
        self.form.WindowState = "Normal"
        self.form.Activated.fire()
        self.assertEqual(self.form.WindowState, "Normal")

    def test_normal_window_stays_normal(self):
        self.form.WindowState = "Normal"
        cs.remember_window_state(types.SimpleNamespace(native=self.form))
        self.form.Visible = False
        self.form.VisibleChanged.fire()
        self.form.Visible = True
        self.form.VisibleChanged.fire()
        self.assertEqual(self.form.WindowState, "Normal")

    def test_activate_while_shown_changes_nothing(self):
        self.form.Activated.fire()
        self.assertTrue(self.wv.Visible)
        self.assertEqual(self.wv.sizes, [])


if __name__ == "__main__":
    unittest.main()
