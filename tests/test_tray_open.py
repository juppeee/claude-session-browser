"""Opening the window from the tray keeps it maximised (only a minimised
window is restored)."""
import os
import sys
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import claude_sessions as cs  # noqa: E402


class Win:
    width, height, x, y = 1180, 760, 100, 100

    def __init__(self):
        self.calls = []

    def show(self):
        self.calls.append("show")

    def restore(self):
        self.calls.append("restore")

    def move(self, *a):
        self.calls.append("move")


def user32(iconic=False, zoomed=False):
    return types.SimpleNamespace(IsIconic=lambda h: iconic,
                                 IsZoomed=lambda h: zoomed)


class TrayOpen(unittest.TestCase):
    def open_with(self, hwnd, u32):
        win = Win()
        tray = cs.TrayManager(lambda: win, lambda: None)
        windll = types.SimpleNamespace(user32=u32)
        with mock.patch.object(cs, "_own_window_hwnd", return_value=hwnd), \
                mock.patch.object(cs.ctypes, "windll", windll, create=True), \
                mock.patch.object(cs, "_IS_WIN", True), \
                mock.patch.object(cs, "_fit_main_window_now") as fit:
            tray.show_main()
        return win.calls, fit

    def test_maximised_stays_maximised(self):
        calls, fit = self.open_with(42, user32(zoomed=True))
        self.assertEqual(calls, ["show"])

    def test_minimised_after_maximised_tray_trip_is_maximised(self):
        shown = []
        u32 = types.SimpleNamespace(IsIconic=lambda h: True, IsZoomed=lambda h: False,
                                    ShowWindow=lambda h, c: shown.append(c))
        with mock.patch.dict(cs._TRAY_STATE, {"placement": (3, (0, 0, 800, 600))}), \
                mock.patch.object(cs, "restore_window_state"):
            calls, fit = self.open_with(42, u32)
        self.assertEqual(calls, ["show"])      # no restore(): that gives the small size
        self.assertEqual(shown, [3])

    def test_minimised_is_restored(self):
        calls, fit = self.open_with(42, user32(iconic=True))
        self.assertEqual(calls, ["show", "restore"])
        fit.assert_called_once()

    def test_without_handle_old_way(self):
        calls, fit = self.open_with(0, user32())
        self.assertEqual(calls[:2], ["show", "restore"])
        fit.assert_not_called()

    def test_fit_leaves_maximised_window_alone(self):
        windll = types.SimpleNamespace(user32=user32(zoomed=True))
        with mock.patch.object(cs, "_own_window_hwnd", return_value=42), \
                mock.patch.object(cs.ctypes, "windll", windll, create=True), \
                mock.patch.object(cs, "_IS_WIN", True):
            self.assertFalse(cs._fit_main_window_now())


class FitSlack(unittest.TestCase):
    def fit(self, *rect):
        with mock.patch.object(cs, "_IS_WIN", True), \
                mock.patch.object(cs, "_win_monitor_work_from_point",
                                  return_value=(0, 0, 1920, 1040)):
            return cs._fit_window_to_screen(*rect)

    def test_snapped_window_with_invisible_borders_stays(self):
        # Windows 11: a window filling the work area reaches 7 px past it.
        self.assertEqual(self.fit(-7, 0, 1934, 1047), (-7, 0, 1934, 1047))

    def test_window_above_the_screen_is_moved_down(self):
        self.assertEqual(self.fit(100, -300, 800, 600), (100, 0, 800, 600))


if __name__ == "__main__":
    unittest.main()
