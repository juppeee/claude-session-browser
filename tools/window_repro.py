"""Reproduce 'maximised window comes back small from the tray' on Windows.

Runs the app from source with a throw-away home folder, maximises the main
window, closes it to the tray, opens it again (tray icon click, then a
second start) and reports Windows' view of the window at every step.
Diagnostic only - used by .github/workflows/window-repro.yml.
"""
import ctypes
import json
import os
import subprocess
import sys
import tempfile
import time
from ctypes import wintypes

user32 = ctypes.windll.user32
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = sys.argv[1] if len(sys.argv) > 1 else "repro-out"
os.makedirs(OUT, exist_ok=True)
TITLE = "claude session browser"
# Optional: path of an installed ClaudeSessionBrowser.exe to test instead of
# running from source.
EXE = sys.argv[2] if len(sys.argv) > 2 else None
CMD = [EXE] if EXE else [sys.executable, os.path.join(REPO, "claude_sessions.py")]


class WP(ctypes.Structure):
    _fields_ = [("length", ctypes.c_uint), ("flags", ctypes.c_uint),
                ("showCmd", ctypes.c_uint), ("ptMin", ctypes.c_long * 2),
                ("ptMax", ctypes.c_long * 2), ("rc", ctypes.c_long * 4)]


def windows_of(pid):
    found = []
    proc = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

    def cb(h, _):
        p = wintypes.DWORD()
        user32.GetWindowThreadProcessId(h, ctypes.byref(p))
        if p.value == pid:
            n = user32.GetWindowTextLengthW(h)
            t = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(h, t, n + 1)
            c = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(h, c, 256)
            found.append((h, t.value, c.value))
        return True
    user32.EnumWindows(proc(cb), 0)
    return found


def state(h):
    wp = WP(); wp.length = ctypes.sizeof(WP)
    user32.GetWindowPlacement(h, ctypes.byref(wp))
    rc = (ctypes.c_long * 4)()
    user32.GetWindowRect(h, ctypes.byref(rc))
    return {"visible": bool(user32.IsWindowVisible(h)), "zoomed": bool(user32.IsZoomed(h)),
            "showCmd": wp.showCmd, "normal": list(wp.rc), "rect": list(rc)}


def shot(name):
    try:
        from PIL import ImageGrab
        ImageGrab.grab().save(os.path.join(OUT, name + ".png"))
    except Exception as e:
        print("screenshot failed:", e)


def main():
    home = tempfile.mkdtemp(prefix="csbhome")
    env = dict(os.environ, USERPROFILE=home, HOME=home,
               LOCALAPPDATA=os.path.join(home, "AppData", "Local"))
    os.makedirs(os.path.join(home, ".claude"), exist_ok=True)
    os.makedirs(env["LOCALAPPDATA"], exist_ok=True)
    subprocess.run([sys.executable, os.path.join(REPO, "tools", "make_demo_sessions.py"),
                    os.path.join(home, ".claude", "projects")], check=True, env=env)
    sys.path.insert(0, REPO)
    settings = {"onboarded": True, "onboarded_version": "1.0.12", "close_to_tray": True,
                "usage_notice_seen": True, "keep_sessions_decided": True,
                "autostart": False, "autostart_registered": True,
                "win_w": 900, "win_h": 600, "win_x": 150, "win_y": 100}
    with open(os.path.join(home, ".claude", "session_browser_settings.json"), "w") as f:
        json.dump(settings, f)
    app = subprocess.Popen(CMD, env=env)
    log = []

    def note(step, h):
        s = state(h); s["step"] = step; log.append(s); print(json.dumps(s)); shot(step)

    main_h = None
    for _ in range(120):
        time.sleep(0.5)
        ws = [w for w in windows_of(app.pid) if w[1].strip().lower() == TITLE]
        if ws:
            main_h = ws[0][0]
            break
    if not main_h:
        print("main window not found"); app.kill(); return 1
    time.sleep(4)
    print("windows:", [(w[1], w[2]) for w in windows_of(app.pid)])
    note("1-started", main_h)
    user32.ShowWindow(main_h, 3); time.sleep(2)            # SW_MAXIMIZE
    note("2-maximised", main_h)
    # Click the real X button with the mouse, the way the user closes it.
    rc = (ctypes.c_long * 4)(); user32.GetWindowRect(main_h, ctypes.byref(rc))
    user32.SetForegroundWindow(main_h); time.sleep(0.5)
    user32.SetCursorPos(rc[2] - 30, rc[1] + 20); time.sleep(0.3)
    user32.mouse_event(0x0002, 0, 0, 0, 0); time.sleep(0.05)   # left down
    user32.mouse_event(0x0004, 0, 0, 0, 0)                     # left up
    for i in range(6):
        time.sleep(0.5)
        note(f"3-after-x-click-{i}", main_h)
    # The maintainer's way back: a second start (taskbar / desktop icon)
    # while the window sits maximised in the tray.
    info_path = os.path.join(env["LOCALAPPDATA"], "ClaudeSessionBrowser.instance.json")
    try:
        print("instance info:", open(info_path).read())
    except OSError as e:
        print("instance info missing:", e)
    print("first pid:", app.pid)
    print(subprocess.run(["tasklist", "/FI", "IMAGENAME eq ClaudeSessionBrowser.exe"],
                         capture_output=True, text=True).stdout)
    second = subprocess.Popen(CMD, env=env)
    for i in range(6):
        time.sleep(1)
        note(f"4-second-start-{i}", main_h)
        print("  first alive:", app.poll() is None, " second alive:", second.poll() is None,
              " second's windows:", [(w[1], w[2][:20]) for w in windows_of(second.pid)][:3])
    if app.poll() is not None:
        print("FIRST INSTANCE WAS ENDED BY THE SECOND START")
        ws = [w for w in windows_of(second.pid) if w[1].strip().lower() == TITLE]
        if ws:
            main_h = ws[0][0]
            note("4b-second-instance-window", main_h)
            app = second
    elif second.poll() is None:
        second.kill()
    # Close again and come back through the tray icon.
    user32.PostMessageW(main_h, 0x0010, 0, 0); time.sleep(2)
    note("5-closed-again", main_h)
    for t in [w for w in windows_of(app.pid) if "SystemTrayIcon" in w[2]]:
        user32.PostMessageW(t[0], 0x400 + 11, 0, 0x0202)
    time.sleep(3)
    note("6-opened-from-tray", main_h)
    with open(os.path.join(OUT, "states.json"), "w") as f:
        json.dump(log, f, indent=1)
    logf = os.path.join(home, ".claude", "csb_clawdmeter.log")
    if os.path.exists(logf):
        with open(logf, encoding="utf-8", errors="replace") as f, \
                open(os.path.join(OUT, "app.log"), "w", encoding="utf-8") as g:
            g.write(f.read())
    app.kill()
    return 0


if __name__ == "__main__":
    sys.exit(main())
