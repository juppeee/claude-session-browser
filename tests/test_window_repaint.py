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

    def run_trip(self, before, after_show):
        """Hide to the tray with placement `before`, come back as
        `after_show`; returns what was put back (or None)."""
        state = {"pl": before}
        put = []
        with mock.patch.object(cs, "_own_window_hwnd", return_value=42), \
                mock.patch.object(cs, "_get_placement", lambda h: state["pl"]), \
                mock.patch.object(cs, "_set_placement",
                                  lambda h, pl: put.append(pl) or state.update(pl=pl) or True):
            cs.remember_window_state()
            self.form.Visible = False
            self.form.VisibleChanged.fire()
            state["pl"] = after_show
            self.form.Visible = True
            self.form.VisibleChanged.fire()
            self.form.Activated.fire()
        return put

    def test_maximised_window_comes_back_maximised(self):
        put = self.run_trip((3, (100, 100, 900, 700)), (1, (100, 100, 900, 700)))
        self.assertEqual(put, [(3, (100, 100, 900, 700))])

    def test_size_and_position_come_back(self):
        put = self.run_trip((1, (0, 0, 1900, 1000)), (1, (200, 150, 1173, 672)))
        self.assertEqual(put, [(1, (0, 0, 1900, 1000))])

    def test_unchanged_window_is_left_alone(self):
        put = self.run_trip((1, (10, 10, 800, 600)), (1, (10, 10, 800, 600)))
        self.assertEqual(put, [])

    def test_window_that_comes_back_minimised_is_maximised(self):
        # beta.10 log: went to the tray maximised, came back minimised.
        put = self.run_trip((3, (10, 10, 800, 600)), (2, (10, 10, 800, 600)))
        self.assertEqual(put, [(3, (10, 10, 800, 600))])

    def test_flagged_maximised_but_small_is_maximised_again(self):
        # What the log showed: placement still "maximised", window small.
        shown = []
        u32 = types.SimpleNamespace(ShowWindow=lambda h, c: shown.append(c))
        with mock.patch.object(cs, "_window_rect", return_value=(155, 0, 1129, 523)), \
                mock.patch.object(cs, "_win_monitor_work_from_point",
                                  return_value=(0, 0, 1920, 1040)), \
                mock.patch.object(cs.ctypes, "windll",
                                  types.SimpleNamespace(user32=u32), create=True):
            put = self.run_trip((3, (155, 0, 1129, 523)), (3, (155, 0, 1129, 523)))
        self.assertEqual(put, [])
        self.assertEqual(shown, [9, 3])     # once, not on every activation

    def test_second_x_after_a_bounce_keeps_maximised(self):
        # beta.11 log: X on the maximised window, the window comes straight
        # back small without being opened, X again. The next Open must
        # still give the maximised window.
        state = {"pl": (3, (155, 0, 1129, 523))}
        with mock.patch.object(cs, "_own_window_hwnd", return_value=42), \
                mock.patch.object(cs, "_get_placement", lambda h: state["pl"]), \
                mock.patch.object(cs, "_window_rect", return_value=None):
            cs._TRAY_STATE.clear()
            cs.remember_window_state()
            state["pl"] = (1, (155, 0, 1129, 523))
            cs.remember_window_state()
        self.assertEqual(cs._TRAY_STATE["placement"][0], 3)

    def test_x_after_a_real_open_takes_the_new_state(self):
        state = {"pl": (3, (155, 0, 1129, 523))}
        with mock.patch.object(cs, "_own_window_hwnd", return_value=42), \
                mock.patch.object(cs, "_get_placement", lambda h: state["pl"]), \
                mock.patch.object(cs, "_set_placement", lambda h, pl: True), \
                mock.patch.object(cs, "_window_rect", return_value=None):
            cs._TRAY_STATE.clear()
            cs.remember_window_state()
            cs.restore_window_state()          # opened again
            state["pl"] = (1, (155, 0, 1129, 523))   # user made it small
            cs.remember_window_state()
        self.assertEqual(cs._TRAY_STATE["placement"][0], 1)

    def test_activate_while_shown_changes_nothing(self):
        self.form.Activated.fire()
        self.assertTrue(self.wv.Visible)
        self.assertEqual(self.wv.sizes, [])


if __name__ == "__main__":
    unittest.main()
