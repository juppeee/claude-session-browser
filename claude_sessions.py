#!/usr/bin/env python3
"""Claude Session Browser
======================
A native window (HTML/CSS/JS interface, Python backend) to browse all local
Claude Code sessions and continue one with a click.

Run:     python claude_sessions.py
Build:   build.bat (Windows; also what CI runs)
"""

import os
import re
import sys
import ssl
import json
import time
import zlib
import queue
import shutil
import base64
import ctypes
import logging
import tempfile
import threading
import webbrowser
import datetime as dt
import subprocess
import urllib.request

import webview

import i18n
from i18n import t

# Only so PyInstaller bundles the Tcl/Tk data (the real import happens lazily
# in the BuddyController thread).
try:
    import tkinter as _tk_probe  # noqa: F401
    import _tkinter as _tkc_probe  # noqa: F401
except Exception:
    pass

# Quiet pywebview's introspection chatter (harmless COM/recursion warnings)
logging.getLogger("pywebview").setLevel(logging.CRITICAL)

# ----- Version & Update ---------------------------------------------------- #
VERSION = "1.8.4"
# The in-app updater reads this manifest (version, download URLs, checksums):
UPDATE_URL = "https://raw.githubusercontent.com/juppeee/claude-session-browser/main/version.json"
# Test channel: the same manifest format for pre-releases, on the unprotected
# "beta" branch. Only read when the user opted in to test versions.
BETA_URL = "https://raw.githubusercontent.com/juppeee/claude-session-browser/beta/beta.json"
# Test versions may only be downloaded from this repo's own releases.
BETA_DOWNLOAD_PREFIX = ("https://github.com/juppeee/claude-session-browser/"
                        "releases/download/")


def _vtuple(v):
    """Sort key for versions like "1.8.0" or "1.9.0-beta.2".

    A pre-release sorts before its release (1.9.0-beta.2 < 1.9.0), and
    pre-releases compare part by part (beta.2 < beta.10). Without that, a
    test build would count as newer than the release that follows it and
    never update to it. Missing parts count as 0, so "1.8" equals "1.8.0";
    anything unparsable counts as 0, as before.
    """
    text = str(v).strip().lstrip("vV")
    core, _, pre = text.partition("-")
    nums = []
    for p in core.split("."):
        try:
            nums.append(int(p))
        except ValueError:
            nums.append(0)
    while len(nums) < 3:
        nums.append(0)
    if not pre:
        return tuple(nums) + (1,)
    parts = []
    for p in pre.split("."):
        parts.append((0, int(p)) if p.isdigit() else (1, p))
    return tuple(nums) + (0,) + tuple(parts)


def _is_test_build(version):
    """A pre-release such as 1.8.2-beta.1 (as opposed to a release)."""
    return "-" in str(version).strip().lstrip("vV")


def _beta_manifest_ok(data):
    """Whether a test-channel manifest is safe to offer."""
    if not isinstance(data, dict):
        return False
    url = str(data.get("installer_url") or "")
    sha = str(data.get("installer_sha256") or "").strip().lower()
    version = str(data.get("version") or "")
    return (url.startswith(BETA_DOWNLOAD_PREFIX)
            and re.fullmatch(r"[0-9a-f]{64}", sha) is not None
            and re.fullmatch(r"\d+\.\d+\.\d+(-[0-9A-Za-z.]+)?", version) is not None)


# --------------------------------------------------------------------------- #
#  Paths / helpers
# --------------------------------------------------------------------------- #
HOME = os.path.expanduser("~")
TITLES_FILE = os.path.join(HOME, ".claude", "session_titles.json")
SETTINGS_FILE = os.path.join(HOME, ".claude", "session_browser_settings.json")
CLAUDE_SETTINGS_FILE = os.path.join(HOME, ".claude", "settings.json")

# Where the hook stores what Claude Code reports - one file per session. See
# csb_statusline.run_hook().
HOOK_DIR = os.path.join(HOME, ".claude", "csb_hooks")
HOOK_FRESH_S = 300.0        # older reports count as stale


def _resource(name):
    """Path of a bundled file - as .py (next to the script) and as the built
    .exe (PyInstaller unpacks to sys._MEIPASS).
    """
    base = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, name)


def norm(p):
    return os.path.normcase(os.path.normpath(p)) if p else ""


# --------------------------------------------------------------------------- #
#  Hook: Claude Code reports itself when it waits for an answer
# --------------------------------------------------------------------------- #
# Without a hook the app has to guess whether a tool is still running or a
# permission prompt is waiting in the terminal - Claude Code writes it only
# there, not into the transcript. The guess goes by the spinner in the window
# title, and that fails as soon as several terminals are open: one works, the
# other asks, and the title belongs to the window, not the tab.
#
# The hook removes the guessing. Claude Code reports a few rare events (see
# HOOK_EREIGNISSE); frequent ones like PreToolUse would start a process on
# every tool call and slow Claude down.
def _hook_entry():
    """Runs as its own short-lived process when Claude Code starts the app
    with --csb-hook (hooks set up before the helper took this over). Same
    work as the helper, from the same code."""
    import csb_statusline
    try:
        csb_statusline.run_hook(sys.stdin.buffer.read(), HOOK_DIR)
    except Exception:
        pass


def _hook_wartet(session_id, seit):
    """Is Claude Code waiting for an answer in this session?

    None = no information (no hook set up or nothing reported); then it stays
    with guessing. True/False = the hook knows.

    A report counts only as long as nothing was written to the transcript after
    it: a new line means the question was answered.
    """
    d = hook_meldung(session_id)
    if not d:
        return None
    # Only the permission prompt means "waiting". The other events come in the
    # same way but say nothing about that.
    if d.get("ereignis") not in ("", "Notification"):
        return None
    zeit = float(d.get("zeit") or 0)
    if not zeit or time.time() - zeit > HOOK_FRESH_S:
        return None
    return zeit > (seit or 0)


# ---------------------------------------------------------------------------
# Which hook events the app subscribes to.
#
# Claude Code starts a program for each event: the small helper
# (csb_statusline.exe --csb-hook, about 100 ms; the whole app used to take
# ~440 ms). Fine for this list: the permission prompt comes about six seconds
# after the prompt at the earliest, a long session had fourteen compactions,
# subagents and failures are rarer still.
#
# For PreToolUse and PostToolUse the same way would still be too much - one
# session here had 3707 tool calls. Those are in the transcript the app reads
# anyway, so they aren't needed here.
HOOK_EREIGNISSE = ("Notification", "SubagentStart", "SubagentStop",
                   "PreCompact", "PostCompact", "StopFailure")

# Which buddy state belongs to which event, and what is kept of an event:
# defined once, in the helper that Claude Code starts for each event.
from csb_statusline import HOOK_STATE as HOOK_ZUSTAND  # noqa: E402


def hook_eintrag(daten):
    """What is kept of a Claude Code hook event."""
    import csb_statusline
    return csb_statusline.hook_entry(daten)


def hook_meldung(session_id):
    """The last report for a session, or None."""
    if not session_id:
        return None
    try:
        with open(os.path.join(HOOK_DIR, session_id + ".json"),
                  encoding="utf-8") as fh:
            d = json.load(fh)
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(d, dict):
        return None
    # Older files don't have the field yet.
    d.setdefault("zustand", HOOK_ZUSTAND.get(d.get("ereignis") or ""))
    return d


# How we recognise our own entries in someone else's settings.
_HOOK_MARKE = "--csb-hook"


def _hook_command():
    """The command Claude Code runs for each hook event: the small helper
    (~70 ms) rather than the whole app (~440 ms). Falls back to the app if
    the helper can't be put in place."""
    if getattr(sys, "frozen", False):
        if _statusline_helfer_kopieren():
            return "~/.claude/csb/statusline-%s/csb_statusline.exe %s" % (
                VERSION, _HOOK_MARKE)
        return '"%s" %s' % (sys.executable, _HOOK_MARKE)
    return '"%s" "%s" %s' % (sys.executable,
                             os.path.abspath(__file__), _HOOK_MARKE)


def _claude_settings_lesen():
    try:
        with open(CLAUDE_SETTINGS_FILE, encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _ist_unser_hook(h):
    """Is this entry ours? The app never touches other hooks."""
    if not isinstance(h, dict):
        return False
    if _HOOK_MARKE in str(h.get("command", "")):
        return True            # the old way, through a program start
    return "/csb/" in str(h.get("url", ""))


def hooks_eingerichtet():
    """Is at least one entry of ours in Claude Code's settings?"""
    hooks = _claude_settings_lesen().get("hooks")
    if not isinstance(hooks, dict):
        return False
    for gruppen in hooks.values():
        for g in gruppen if isinstance(gruppen, list) else []:
            for h in (g.get("hooks") or []) if isinstance(g, dict) else []:
                if _ist_unser_hook(h):
                    return True
    return False


def _ohne_unsere(gruppen):
    """A hook group without our entries; other entries stay as they are."""
    sauber = []
    for g in gruppen if isinstance(gruppen, list) else []:
        if not isinstance(g, dict):
            sauber.append(g)
            continue
        rest = [h for h in (g.get("hooks") or []) if not _ist_unser_hook(h)]
        if rest:
            g = dict(g)
            g["hooks"] = rest
            sauber.append(g)
        elif not g.get("hooks"):
            sauber.append(g)   # the group was empty before
    return sauber


def hooks_einrichten(an):
    """Adds our hooks to ~/.claude/settings.json or removes them.

    Other hooks stay untouched - only our own entry is recognised. Every event
    gets the same command; which event it was is in the message on standard
    input.

    Also removes entries of earlier versions, including the HTTP entry of the
    interim version.
    """
    d = _claude_settings_lesen()
    hooks = d.get("hooks")
    if not isinstance(hooks, dict):
        hooks = {}

    for name in set(list(hooks) + list(HOOK_EREIGNISSE)):
        sauber = _ohne_unsere(hooks.get(name))
        if an and name in HOOK_EREIGNISSE:
            sauber.append({"matcher": "",
                           "hooks": [{"type": "command",
                                      "command": _hook_command()}]})
        if sauber:
            hooks[name] = sauber
        else:
            hooks.pop(name, None)

    if hooks:
        d["hooks"] = hooks
    else:
        d.pop("hooks", None)

    try:
        os.makedirs(os.path.dirname(CLAUDE_SETTINGS_FILE), exist_ok=True)
        save_json(CLAUDE_SETTINGS_FILE, d)
    except OSError:
        return False
    return True


# --------------------------------------------------------------------------- #
#  Keep sessions: Claude Code deletes transcripts after cleanupPeriodDays
# --------------------------------------------------------------------------- #
# By default Claude Code silently deletes session transcripts older than 30
# days when a session starts - they then vanish from this app as well. The
# switch sets cleanupPeriodDays to 100 years. A value the user set themselves
# is shown and only replaced when they turn the switch on.
KEEP_SESSIONS_DAYS = 36500
CLAUDE_CLEANUP_DEFAULT_DAYS = 30


def keep_sessions_status():
    """{"days": effective retention in days, "own": True if it is ours,
    "set": whether the key is set at all}."""
    d = _claude_settings_lesen()
    v = d.get("cleanupPeriodDays")
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v < 1:
        return {"days": CLAUDE_CLEANUP_DEFAULT_DAYS, "own": False, "set": False}
    return {"days": int(v), "own": int(v) == KEEP_SESSIONS_DAYS, "set": True}


def keep_sessions_by_default(settings):
    """Once per install: keep sessions unless the user already chose a
    retention in Claude Code. Returns True if the app just switched it on,
    which the UI then announces once (with a way to turn it off)."""
    if settings.get("keep_sessions_decided"):
        return False
    settings["keep_sessions_decided"] = True
    if keep_sessions_status()["set"]:
        return False                  # the user's own value stays
    return set_keep_sessions(True)


def set_keep_sessions(an):
    """Keep sessions (an=True) or go back to Claude Code's default.
    Turning it off removes only our value; a value set by the user stays."""
    d = _claude_settings_lesen()
    if an:
        d["cleanupPeriodDays"] = KEEP_SESSIONS_DAYS
    elif d.get("cleanupPeriodDays") == KEEP_SESSIONS_DAYS:
        d.pop("cleanupPeriodDays", None)
    else:
        return True
    try:
        os.makedirs(os.path.dirname(CLAUDE_SETTINGS_FILE), exist_ok=True)
        save_json(CLAUDE_SETTINGS_FILE, d)
    except OSError:
        return False
    return True


# --------------------------------------------------------------------------- #
#  Status line: Claude Code hands its own usage numbers to csb_statusline
# --------------------------------------------------------------------------- #
# The only source for the 5-hour and weekly usage. The helper is copied next
# to Claude Code's settings so the command works in Git Bash and PowerShell
# alike (Claude Code runs status lines through either on Windows) and keeps
# working if the app is uninstalled. A status line someone else set up is
# never replaced: Claude Code has room for only one.
STATUSLINE_DIR = os.path.join(HOME, ".claude", "csb")
# One folder per app version: an update never has to replace files Claude
# Code may be running at that moment, and old folders are removed once
# nothing points at them any more.
STATUSLINE_VERSION_DIR = os.path.join(STATUSLINE_DIR, "statusline-" + VERSION)
STATUSLINE_EXE = os.path.join(STATUSLINE_VERSION_DIR, "csb_statusline.exe")
_STATUSLINE_MARKE = "csb_statusline"


def _statusline_command():
    if getattr(sys, "frozen", False):
        return "~/.claude/csb/statusline-%s/csb_statusline.exe" % VERSION
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "csb_statusline.py")
    return '"%s" "%s"' % (sys.executable.replace("\\", "/"),
                          script.replace("\\", "/"))


def _ist_unsere_statuszeile(sl):
    return isinstance(sl, dict) and _STATUSLINE_MARKE in str(sl.get("command", ""))


def statuszeile_zustand():
    """"ours", "foreign" (someone else's status line) or "none"."""
    sl = _claude_settings_lesen().get("statusLine")
    if not sl:
        return "none"
    return "ours" if _ist_unsere_statuszeile(sl) else "foreign"


def _statusline_helfer_kopieren():
    """Put this version's helper folder where the status line command points.
    True if it is complete there afterwards."""
    if not getattr(sys, "frozen", False):
        return True                     # dev: the command runs the .py
    quelle = os.path.join(os.path.dirname(sys.executable), "statusline")
    if os.path.isfile(STATUSLINE_EXE):
        return True
    if not os.path.isfile(os.path.join(quelle, "csb_statusline.exe")):
        return False
    tmp = STATUSLINE_VERSION_DIR + ".new"
    try:
        shutil.rmtree(tmp, ignore_errors=True)
        os.makedirs(STATUSLINE_DIR, exist_ok=True)
        shutil.copytree(quelle, tmp)
        os.replace(tmp, STATUSLINE_VERSION_DIR)
    except OSError:
        shutil.rmtree(tmp, ignore_errors=True)
    return os.path.isfile(STATUSLINE_EXE)


def _statusline_aufraeumen():
    """Remove helper copies of other versions (and the single-file helper of
    1.8.1). One that Claude Code is running right now is locked; it goes on
    a later start."""
    try:
        names = os.listdir(STATUSLINE_DIR)
    except OSError:
        return
    for name in names:
        p = os.path.join(STATUSLINE_DIR, name)
        if name.startswith("statusline-") and p != STATUSLINE_VERSION_DIR:
            shutil.rmtree(p, ignore_errors=True)
        elif name in ("csb_statusline.exe", "csb_statusline.exe.new"):
            try:
                os.remove(p)
            except OSError:
                pass


def _our_hook_commands():
    cmds = set()
    hooks = _claude_settings_lesen().get("hooks")
    for gruppen in (hooks.values() if isinstance(hooks, dict) else []):
        for g in gruppen if isinstance(gruppen, list) else []:
            for h in (g.get("hooks") or []) if isinstance(g, dict) else []:
                if _ist_unser_hook(h):
                    cmds.add(str(h.get("command", "")))
    return cmds


def statusline_aktualisieren():
    """At start: point our status line and hooks at this version's helper
    and clean up older copies. Touches Claude Code's settings only when a
    command actually changes."""
    d = _claude_settings_lesen()
    sl = d.get("statusLine")
    ours_sl = _ist_unsere_statuszeile(sl)
    hook_cmds = _our_hook_commands()
    if not ours_sl and not hook_cmds:
        return
    if not _statusline_helfer_kopieren():
        return
    if ours_sl and sl.get("command") != _statusline_command():
        d["statusLine"] = {"type": "command", "command": _statusline_command()}
        try:
            save_json(CLAUDE_SETTINGS_FILE, d)
        except OSError:
            return
    if hook_cmds and hook_cmds != {_hook_command()}:
        hooks_einrichten(True)
    _statusline_aufraeumen()


def statuszeile_einrichten(an):
    """Set up (an=True) or remove our status line in ~/.claude/settings.json.
    Returns (ok, state). Never touches a status line that isn't ours."""
    d = _claude_settings_lesen()
    sl = d.get("statusLine")
    if an:
        if sl and not _ist_unsere_statuszeile(sl):
            return False, "foreign"
        if not _statusline_helfer_kopieren():
            return False, statuszeile_zustand()
        d["statusLine"] = {"type": "command", "command": _statusline_command()}
    else:
        if not _ist_unsere_statuszeile(sl):
            return True, statuszeile_zustand()
        d.pop("statusLine", None)
    try:
        os.makedirs(os.path.dirname(CLAUDE_SETTINGS_FILE), exist_ok=True)
        save_json(CLAUDE_SETTINGS_FILE, d)
    except OSError:
        return False, statuszeile_zustand()
    return True, statuszeile_zustand()


DEFAULT_SETTINGS = {
    "hide_home": False,
    "hidden_folders": [],
    "session_colors": {},
    "sort_col": "when",
    "sort_rev": True,
    "projects_dir": "",          # empty = find it automatically
    "accent": "#ec7456",         # accent colour of the interface (coral, matching the logo)
    "bg_base": "#4a3a30",        # base tone -> the background palette is derived from it (warm)
    "language": "auto",          # auto (= Windows language) | de | en
    "text_scale": 100,           # text size of the whole interface in percent (100 | 115 | 130)
    "terminal": "auto",          # auto | wt | cmd
    "claude_cmd": "claude",      # command/path of the Claude CLI
    "columns": [                 # visible columns + order
        {"key": "title", "on": True}, {"key": "project", "on": True},
        {"key": "msgs", "on": True}, {"key": "when", "on": True},
        {"key": "id", "on": False}, {"key": "first", "on": False},
    ],
    "win_w": 0, "win_h": 0,      # remembered window size (0 = not set yet)
    "win_x": None, "win_y": None,  # remembered position
    "plugins": {},               # per plugin id: {"enabled": bool, "data": {...}}
    "win_max": False,            # was the window maximised?
    "close_to_tray": True,       # X = hide the app (tray icon) instead of quitting
    "autostart": True,           # start with Windows
    "autostart_registered": False,  # marker: set the registry entry the first time
    "desktop_shortcut": None,    # None = left as the installer made it; True/False = user's choice
    "notify_limit_reset": True,  # Windows notification when the Claude limit has reset
    "limit_reset_at": 0,         # epoch when the limit resets (from the transcript, 0 = unknown)
    "limit_reset_notified_for": 0,  # which limit_reset_at was already announced (prevents firing twice)
    "update_channel": "stable",  # stable | beta (offer test versions)
    "notify_limit_near": True,   # warn before the limit (5 h or week) is full
    "limit_warn_pct": 90,        # from what percentage to warn
    "keep_sessions_decided": False,  # keep-sessions default applied once
    "keep_sessions_notice": False,   # tell the user once that sessions are kept
    "fresh_install": False,      # first start was a fresh install (never used the old usage request)
    "usage_notice_seen": False,  # notice "usage now comes from the status line" shown
    "notify_clawd_battery": True,  # warn when the Clawdmeter runs low
    "clawd_battery_pct": 15,       # from what percentage of charge left
    "clawd_battery_warned": False,  # lock, so it doesn't keep reporting
    # --- internal, kept from the usage Claude Code reports ---
    "limit_window_at": 0,        # reset time of the watched window (epoch)
    "limit_window_kind": "s",    # which window is watched: "s" = 5 h, "w" = week
    "limit_window_peak": 0,      # highest usage in this window (percent)
    "limit_warned_for": 0,       # which window was already warned about
    "onboarded": False,          # first-run setup done?
    "onboarded_version": "",     # onboarding version last seen (for re-onboarding after updates)
    "buddy": {                   # Clawd buddy: a small animated desktop mascot
        "enabled": False,
        "size": 4,               # scale: 20 px * size -> actual edge length
        "visibility": "when_claude",  # "when_claude" | "always" | "when_window"
        "target_window": "",     # title substring (lower case) for visibility=when_window
        "x": 200, "y": 200,      # remembered position on the desktop
        "opacity": 100,          # 20..100 (percent) - 100 = fully opaque
        "party": False,          # party mode: dance animation only
        "party_style": "bounce", # party style: "bounce" or "sway"
        "frame": False,          # (legacy) thin frame around the buddy
        "frame_style": "off",    # "off" | "line" | "webcam"
        "frame_color": "#ec7456",
        "frame_label": "CLAWD",
    },
    "clawdmeter": False,         # send the usage to the Clawdmeter over BLE
    "clawdmeter_addr": "",       # chosen device (empty = find it automatically)
    # Does the device show the same animation as the buddy? Off = it picks by
    # usage itself (the firmware's original behaviour).
    "clawdmeter_buddy": True,
}

# When this constant changes, existing users see the onboarding again (without
# their settings being overwritten - the steps show the current values, and
# "Next" without a change leaves everything as it is).
ONBOARDING_VERSION = "1.0.12"

# --------------------------------------------------------------------------- #
#  Buddy (Clawd mascot) - sprite data + control
# --------------------------------------------------------------------------- #
# Compressed 20x20-pixel sprites, shared with the Clawdmeter firmware
# (zlib + base64). 22 animations. Kept in a module of their own because of
# the size of the blob.
try:
    from clawd_sprites import BLOB as BUDDY_BLOB
except Exception:
    BUDDY_BLOB = ""

def _decode_buddy_anims():
    """Unpacks the embedded sprites into a dict:

    {name: {"palette": [10 hex colours], "frames": [[400 ints], ...]}}
    """
    try:
        raw = zlib.decompress(base64.b64decode(BUDDY_BLOB))
        arr = json.loads(raw.decode("utf-8"))
        return {a["n"]: {"palette": a["p"], "frames": a["f"]} for a in arr}
    except Exception:
        return {}


BUDDY_ANIMS = _decode_buddy_anims()

# Mapping "detected state" -> animation name.
BUDDY_STATE_MAP = {
    "limit":    "limit",             # rate/usage limit reached (angry!)
    "active":   "work coding",       # Claude is writing (mtime < 3 s)
    "thinking": "work think",        # shortly after, while it still wiggles
    "awaiting_approval": "allow",    # Claude wants to use a tool and needs your yes/no
    "waiting":  "done",              # Claude is done, waiting for your input
    "recent":   "idle blink",        # blink now and then
    "idle":     "idle breathe",      # relaxed breathing
    "sleep":    "expression sleep",  # nothing going on for long -> sleeps
    "none":     "idle look around",  # no Claude installed / no project
    "party":    "dance bounce",      # party mode (bounce)
    "party_sway": "dance sway",      # party mode (sway - gentler)
    "surprise": "expression surprise",
    "wink":     "expression wink",   # easter egg on a long mouse hover
    # Alternative animations for variety (rotated about every 30 s)
    "active_alt":   "write",         # rotation alternative to work coding
    "thinking_alt": "think",         # rotation alternative to work think
    # What Claude Code is doing. The tool phases come from the transcript, the
    # three below through hooks.
    "tool_read":    "tool read",
    "tool_search":  "tool search",
    "tool_bash":    "tool bash",
    "tool_web":     "tool web",
    "subagent":     "subagent",
    "compact":      "compact",
    "error":        "error",
}

# Which tool shows which phase. Only tools that run long enough to be seen - an
# Edit is over before a frame is drawn. Anything missing here falls back to
# "working".
WERKZEUG_ZUSTAND = {
    "read": "tool_read", "notebookread": "tool_read",
    "glob": "tool_search", "grep": "tool_search", "toolsearch": "tool_search",
    "bash": "tool_bash", "powershell": "tool_bash", "bashoutput": "tool_bash",
    # Background commands: watching their output, stopping them.
    "monitor": "tool_bash", "taskstop": "tool_bash", "killshell": "tool_bash",
    "webfetch": "tool_web", "websearch": "tool_web",
    "agent": "subagent", "task": "subagent",
}


# How long a tool's animation stays up after the call. Most shell commands,
# reads and searches finish well under a second - shown only while they have
# no result, they would never get past the buddy's minimum standing time
# (_STATE_DEBOUNCE_S) and Clawd would skip straight to the next state.
TOOL_HOLD_S = 5.0


def _zeitstempel(text):
    """ISO timestamp from the transcript ("...Z") -> epoch seconds, or 0."""
    try:
        return dt.datetime.fromisoformat(
            str(text).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return 0.0


def gehaltene_werkzeug_phase(name, at, now):
    """The tool phase to keep showing for a call made at `at`, or None."""
    if not at or now - at > TOOL_HOLD_S or now < at - 5:
        return None
    return werkzeug_zustand(name)


def werkzeug_zustand(name):
    """State for a tool name, or None.

    MCP tools are called `mcp__server__tool`; they come from the network and
    therefore count as network access.
    """
    n = str(name or "").strip().lower()
    if not n:
        return None
    if n.startswith("mcp__"):
        return "tool_web"
    return WERKZEUG_ZUSTAND.get(n)

# How long a tool may run without a result before the buddy reads it as a
# permission prompt. Generous on purpose: most calls are done in seconds, a
# real prompt stays until someone answers.
APPROVAL_AFTER_S = 30.0


_BUSY_CACHE = {"t": 0.0, "v": False}


def _is_spinner(ch):
    """Spinner at the start of the title? Knows both forms Claude Code has used
    so far - if it knew neither, Claude would never count as busy and every
    longer tool would look like a prompt after 30 s.
    """
    o = ord(ch)
    return 0x2800 <= o <= 0x28FF or 0x25D0 <= o <= 0x25D3


def _claude_is_busy():
    """True if any Claude terminal is visibly working right now.

    While working, Claude Code puts a spinner in front of the window title.
    Older versions used Braille characters (U+2800..U+28FF, e.g. '⠂ My
    project'), newer ones spin a half circle (U+25D0..U+25D3, '◐ My project').
    As soon as Claude waits for input or a permission, it disappears.

    That is the only sign of life from outside: while a tool runs, Claude Code
    writes nothing to the transcript, and the permission prompt is only in the
    terminal. Cached for 1.5 s - the call goes through all windows.

    Careful: the title belongs to the window, not the tab. If Claude works in a
    background tab, the spinner is missing. So this is only an extra hint, not
    the decision on its own.
    """
    now = time.time()
    if now - _BUSY_CACHE["t"] < 1.5:
        return _BUSY_CACHE["v"]
    _BUSY_CACHE["t"] = now
    busy = False
    try:
        for hwnd, title in _win_list_windows_hwnd():
            t = title.strip()
            if not t or "claude" not in t.lower():
                continue
            if _is_spinner(t[0]):
                busy = True
                break
    except Exception:
        pass
    _BUSY_CACHE["v"] = busy
    return busy


def _line_age(obj):
    """Age of a transcript line in seconds. Without a usable timestamp 0.0 -
    then it counts as fresh, and when in doubt that means "working".
    """
    ts = obj.get("timestamp") if isinstance(obj, dict) else None
    if not isinstance(ts, str) or not ts:
        return 0.0
    try:
        t = dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    if t.tzinfo is None:
        t = t.replace(tzinfo=dt.timezone.utc)
    return max(0.0, (dt.datetime.now(dt.timezone.utc) - t).total_seconds())


_LIMIT_PATTERNS = re.compile(
    # Clear "reached" phrases (5h / weekly / session / max)
    r"(?:you'?ve (?:reached|hit) your (?:5.?hour|weekly|daily|24.?hour|max|session) limit)"
    # Explicit "reached"
    r"|(?:(?:5.?hour|weekly|daily|24.?hour|session|usage) limit reached)"
    # "session limit · resets ..." as in the Claude CLI status line
    r"|(?:session limit[^\n]{0,40}resets?)"
    # Very close (>= 90 % used) - also triggers the warning phase
    r"|(?:used 9\d%[^\n]{0,20}session limit)"
    r"|(?:used 100%[^\n]{0,20}session limit)"
    # Claude Max Plan Limit
    r"|(?:claude max plan[^\n]{0,80}limit reached)"
    # API errors Claude often throws on overload / rate limit
    r"|(?:api error[^\n]{0,40}server error mid.?response)"
    r"|(?:api error[^\n]{0,40}overloaded)"
    r"|(?:\"type\":\s*\"overloaded_error\")"
    r"|(?:rate_limit_error)"
    r"|(?:429[^\n]{0,20}too many requests)"
    # Auth errors (token expired/revoked) - the user can't work
    r"|(?:please run /login)"
    r"|(?:401[^\n]{0,60}(?:oauth|access token|unauthori[sz]ed))"
    r"|(?:access token has been revoked)"
    r"|(?:\"type\":\s*\"authentication_error\")"
    r"|(?:invalid[_ ]api[_ ]key)"
    r"|(?:authentication[^\n]{0,20}failed)",
    re.IGNORECASE,
)


_RESET_HHMM_RE = re.compile(
    r"resets?\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\s*"
    r"(?:\(([^)]+)\))?", re.IGNORECASE)
_RESET_REL_RE = re.compile(
    r"resets?\s+in\s+(?:(\d+)\s*h)?\s*(?:(\d+)\s*m)?", re.IGNORECASE)


def limit_near_text(pct, reset_at, weekly=False, now=None):
    """Warning text for the 5-hour or the weekly window.

    The week gets a remaining duration instead of a time of day: "at 14:00"
    says nothing about a reset in four days.
    """
    now = time.time() if now is None else now
    rest = max(0, int(reset_at - now))
    if weekly:
        return t("{pct} % deines Wochenlimits verbraucht. "
                 "Zurückgesetzt in {dauer}.", pct=pct, dauer=_dauer_text(rest))
    return t("{pct} % deines 5-Stunden-Limits verbraucht. "
             "Zurückgesetzt um {when} – in {dauer}.",
             pct=pct, when=time.strftime("%H:%M", time.localtime(reset_at)),
             dauer=_dauer_text(rest))


def _dauer_text(rest):
    """A remaining time as the limit tiles write it: "3 days 5 h",
    "2 h 15 min", "40 min"."""
    tage, std, mins = rest // 86400, (rest % 86400) // 3600, (rest % 3600) // 60
    if tage:
        text = t("{n} Tag", n=tage) if tage == 1 else t("{n} Tagen", n=tage)
        return text + (f" {std} h" if std else "")
    if std:
        return f"{std} h {mins:02d} min"
    return f"{mins} min"


def _parse_reset_epoch(text):
    """From a text like 'resets 2pm (Europe/Berlin)' or 'resets in 3h 12m', try
    to build an absolute Unix timestamp for the reset. Returns the epoch
    (float), or 0.0 if nothing was recognised.
    """
    if not text:
        return 0.0
    m = _RESET_REL_RE.search(text)
    if m:
        h = int(m.group(1) or 0)
        mm = int(m.group(2) or 0)
        if h or mm:
            return time.time() + h * 3600 + mm * 60
    m = _RESET_HHMM_RE.search(text)
    if m:
        try:
            import datetime
            hour = int(m.group(1))
            minute = int(m.group(2) or 0)
            ampm = (m.group(3) or "").lower()
            if ampm == "pm" and hour < 12:
                hour += 12
            elif ampm == "am" and hour == 12:
                hour = 0
            now = datetime.datetime.now()
            target = now.replace(hour=hour, minute=minute,
                                 second=0, microsecond=0)
            if target <= now:
                target = target + datetime.timedelta(days=1)
            return target.timestamp()
        except (ValueError, OverflowError):
            return 0.0
    return 0.0


def _latest_jsonl_status(projects_dir, max_files=200, tail_kb=8):
    """Reads the newest lines of the most recently written .jsonl file and
    returns a detailed status dict.

    - limit detection: scans backwards, not just the last line
    - permission detection: only a tool_use WITHOUT a following tool_result
    - internal states for a steadier choice of animation
    """
    empty = {
        "internal_state": "no_session",  # new internal state
        "is_limit": False,
        "limit_type": None,  # "rate_limited" | "auth_required" | "api_overloaded"
        "reset_at": 0.0,
        "waiting": False,
        "awaiting_approval": False,
        "last_block_type": None,
        "last_tool_name": None,
        "has_pending_tool": False,
        "hook_zustand": None,
        "recent_tool_name": None,
        "recent_tool_at": 0.0,
    }
    newest_path, newest_mtime = _newest_jsonl(projects_dir)
    if not newest_path:
        return empty

    try:
        with open(newest_path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            start = max(0, size - tail_kb * 1024)
            fh.seek(start)
            if start > 0:
                fh.readline()
            chunk = fh.read()
        text = chunk.decode("utf-8", errors="replace")
    except OSError:
        return empty

    def _classify_error(obj, line_text):
        """Classifies an error as rate_limited, auth_required, api_overloaded,
        or None.
        """
        if not isinstance(obj, dict):
            return None
        # Check the structural error markers
        typ = obj.get("type")
        is_struct_error = typ in ("error", "tool_use_error", "system_error")
        is_struct_error = is_struct_error or obj.get("isError") is True
        is_struct_error = is_struct_error or obj.get("is_error") is True
        is_struct_error = is_struct_error or obj.get("isApiError") is True
        # Claude Code's real limit message looks like this:
        #   type="assistant", isApiErrorMessage=True, apiErrorStatus=429,
        #   error="rate_limit", text "You've hit your session limit · resets ..."
        # The check used to look for isApiError - without "Message". Because of that
        # one word the line never counted as an error, and the buddy had no idea
        # about the limit.
        is_struct_error = is_struct_error or obj.get("isApiErrorMessage") is True
        status_code = obj.get("apiErrorStatus")
        if isinstance(status_code, int):
            is_struct_error = True
        msg = obj.get("message")
        if isinstance(msg, dict):
            sr = msg.get("stop_reason")
            if sr in ("error", "rate_limited", "overloaded", "authentication_error"):
                is_struct_error = True
            content = msg.get("content")
            if isinstance(content, list):
                for it in content:
                    if isinstance(it, dict):
                        if it.get("is_error") or it.get("isError"):
                            is_struct_error = True
                        if it.get("type") in ("tool_use_error", "error"):
                            is_struct_error = True
        # `error` comes as an object or as plain text ("rate_limit").
        err = obj.get("error")
        err_name = ""
        if isinstance(err, dict) and err.get("type"):
            is_struct_error = True
            err_name = str(err.get("type")).lower()
        elif isinstance(err, str) and err:
            is_struct_error = True
            err_name = err.lower()
        if not is_struct_error:
            return None

        # Unambiguous signals first - they don't depend on the wording and
        # survive a change of phrasing.
        if status_code == 429 or "rate_limit" in err_name:
            return "rate_limited"
        if status_code == 401 or "auth" in err_name:
            return "auth_required"
        if status_code in (500, 502, 503, 529) or "overload" in err_name:
            return "api_overloaded"

        # Now classify by text patterns
        lt = line_text.lower()
        if "authentication" in lt or "auth" in lt and "error" in lt:
            return "auth_required"
        if obj.get("apiErrorType") == "overloaded" or "overloaded" in lt:
            return "api_overloaded"
        if _LIMIT_PATTERNS.search(line_text):
            return "rate_limited"
        if "rate" in lt and "limit" in lt:
            return "rate_limited"
        # Generic API error
        if obj.get("isApiError"):
            return "api_overloaded"
        return None

    # Parse all lines
    parsed_lines = []
    raw_lines = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            parsed_lines.append(obj)
            raw_lines.append(line)
        except (ValueError, TypeError):
            continue

    if not parsed_lines:
        return empty

    # LIMIT DETECTION: scan the last 20 lines backwards for errors, not only
    # the last line - a limit can be covered by a later tool_result.
    is_limit = False
    limit_type = None
    reset_at = 0.0
    for i in range(len(parsed_lines) - 1, max(-1, len(parsed_lines) - 20), -1):
        obj = parsed_lines[i]
        line_text = raw_lines[i]
        err_type = _classify_error(obj, line_text)
        if err_type:
            is_limit = True
            limit_type = err_type
            reset_at = _parse_reset_epoch(line_text)
            break
        # A successful assistant message lifts the limit
        if isinstance(obj, dict) and obj.get("type") == "assistant":
            msg = obj.get("message")
            if isinstance(msg, dict):
                sr = msg.get("stop_reason")
                if sr in ("end_turn", "stop_sequence", "tool_use"):
                    # Successful answer - no limit
                    break

    result = {
        "internal_state": "unknown_active",
        "is_limit": is_limit,
        "limit_type": limit_type,
        "reset_at": reset_at,
        "waiting": False,
        "awaiting_approval": False,
        "last_block_type": None,
        "last_tool_name": None,
        "has_pending_tool": False,
        "hook_zustand": None,
        "recent_tool_name": None,   # newest tool call in the tail ...
        "recent_tool_at": 0.0,      # ... and when it was made (epoch)
    }

    # The newest tool call, finished or not, for TOOL_HOLD_S.
    for cand in reversed(parsed_lines):
        if not isinstance(cand, dict) or cand.get("type") != "assistant":
            continue
        cmsg = cand.get("message")
        ccontent = cmsg.get("content") if isinstance(cmsg, dict) else None
        if not isinstance(ccontent, list):
            continue
        names = [str(it.get("name") or "") for it in ccontent
                 if isinstance(it, dict) and it.get("type") == "tool_use"]
        if names:
            result["recent_tool_name"] = names[-1]
            result["recent_tool_at"] = _zeitstempel(cand.get("timestamp"))
            break

    # Compacting, subagent and failure are reported only by the hook. The
    # transcript either doesn't have them at all or only once they're over -
    # during a compaction the file looks as if nothing is happening.
    #
    # This belongs here and not in the branch for running tools: none of the
    # three events has anything to do with a tool.
    meldung = hook_meldung(os.path.splitext(os.path.basename(newest_path))[0])
    if (meldung and meldung.get("zustand")
            and meldung["zustand"] != "awaiting_approval"
            and time.time() - float(meldung.get("zeit") or 0) <= HOOK_FRESH_S):
        result["hook_zustand"] = meldung["zustand"]

    if is_limit:
        result["internal_state"] = limit_type or "rate_limited"
        return result

    # Find the last real user/assistant line (not internal queue ops)
    real_last = None
    real_last_idx = -1
    for i in range(len(parsed_lines) - 1, -1, -1):
        cand = parsed_lines[i]
        if isinstance(cand, dict) and cand.get("type") in ("user", "assistant"):
            real_last = cand
            real_last_idx = i
            break

    if real_last is None:
        return result

    top_type = real_last.get("type")

    # PERMISSION DETECTION: only a tool_use WITHOUT a following tool_result.
    # Check whether a tool_result came after the last assistant line.
    def _has_tool_result_after(assistant_idx):
        """Did a tool_result come after assistant_idx?"""
        for j in range(assistant_idx + 1, len(parsed_lines)):
            obj = parsed_lines[j]
            if not isinstance(obj, dict):
                continue
            if obj.get("type") == "user":
                msg = obj.get("message")
                if obj.get("toolUseResult") is not None:
                    return True
                if isinstance(msg, dict):
                    content = msg.get("content")
                    if isinstance(content, list):
                        for it in content:
                            if isinstance(it, dict) and it.get("type") == "tool_result":
                                return True
        return False

    if top_type == "user":
        msg = real_last.get("message") if isinstance(real_last, dict) else None
        has_tool_result = False
        if isinstance(msg, dict):
            content = msg.get("content")
            if isinstance(content, list):
                for it in content:
                    if isinstance(it, dict) and it.get("type") == "tool_result":
                        has_tool_result = True
                        break
        if real_last.get("toolUseResult") is not None or has_tool_result:
            # Claude is processing a tool result
            result["last_block_type"] = "tool_use"
            result["internal_state"] = "processing_tool_result"
            # Tool name from the preceding assistant line
            for prev in reversed(parsed_lines[:real_last_idx]):
                if not isinstance(prev, dict) or prev.get("type") != "assistant":
                    continue
                pmsg = prev.get("message") or {}
                pc = pmsg.get("content") if isinstance(pmsg, dict) else None
                if isinstance(pc, list):
                    for it in reversed(pc):
                        if isinstance(it, dict) and it.get("type") == "tool_use":
                            result["last_tool_name"] = str(it.get("name") or "")
                            break
                break
        else:
            # The user sent a prompt - Claude is thinking
            result["last_block_type"] = "thinking"
            result["internal_state"] = "user_sent_prompt"

    elif top_type == "assistant":
        msg = real_last.get("message") if isinstance(real_last, dict) else None
        if isinstance(msg, dict):
            sr = msg.get("stop_reason")
            content = msg.get("content")
            has_tool_use = False
            last_tool_use_name = None

            if isinstance(content, list):
                for it in content:
                    if isinstance(it, dict) and it.get("type") == "tool_use":
                        has_tool_use = True
                        last_tool_use_name = str(it.get("name") or "")
                if content:
                    last = content[-1] if isinstance(content[-1], dict) else None
                    if last:
                        result["last_block_type"] = last.get("type")
                        if result["last_block_type"] == "tool_use":
                            result["last_tool_name"] = str(last.get("name") or "")

            if sr == "tool_use" or has_tool_use:
                has_result_after = _has_tool_result_after(real_last_idx)
                if not has_result_after:
                    result["has_pending_tool"] = True
                    if last_tool_use_name:
                        result["last_tool_name"] = last_tool_use_name
                    # "No result yet" used to mean "waiting for permission"
                    # across the board. That's only half true - the tool may
                    # just as well still be running. During a two-minute build
                    # the permission animation was on screen the whole time.
                    #
                    # There is no certain sign: Claude Code writes the prompt
                    # ("Do you want to proceed?") only to the terminal, not to
                    # the transcript. So by duration: a running tool produces a
                    # result at some point, a prompt stays until someone
                    # answers. When in doubt "working" - the more common case.
                    # If the spinner in the window title turns, Claude is
                    # working - then it's no prompt, however long it takes. A
                    # build of over two minutes used to count as a prompt after
                    # 30 seconds.
                    #
                    # If the hook has something to say, its word counts - it
                    # knows instead of guessing. Otherwise it stays with the
                    # guess.
                    sid = os.path.splitext(os.path.basename(newest_path))[0]
                    laut_hook = _hook_wartet(sid, newest_mtime)
                    if laut_hook is None:
                        wartet = (not _claude_is_busy()
                                  and _line_age(real_last) >= APPROVAL_AFTER_S)
                    else:
                        wartet = laut_hook
                    result["awaiting_approval"] = wartet
                    result["internal_state"] = ("tool_pending_approval" if wartet
                                                else "tool_running")
                else:
                    # The result is there - Claude is processing it
                    result["internal_state"] = "tool_running"
            elif sr in ("end_turn", "stop_sequence"):
                result["waiting"] = True
                result["internal_state"] = "done"
            elif result["last_block_type"] == "thinking":
                result["internal_state"] = "thinking"
            elif result["last_block_type"] == "text":
                result["internal_state"] = "responding_text"
            else:
                result["internal_state"] = "unknown_active"

    return result


def _latest_jsonl_hits_limit(projects_dir, max_files=200, tail_kb=6):
    """Backwards-compatible wrapper: just is_limit as a bool."""
    st = _latest_jsonl_status(projects_dir, max_files, tail_kb)
    return bool(st.get("is_limit"))


def load_json(path, fallback):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        return fallback


_SAVE_LOCK = threading.Lock()


def save_json(path, data):
    """Atomic write: write to .tmp first, then os.replace() (atomic on
    Windows). Keeps two threads from leaving a broken file.
    """
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
    except OSError:
        return
    tmp = path + ".tmp"
    with _SAVE_LOCK:
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=2)
            os.replace(tmp, path)
        except OSError:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass


def load_settings():
    data = dict(DEFAULT_SETTINGS)
    # Nested defaults have to go into `data` as a copy - otherwise all
    # instances share the same reference.
    data["buddy"] = dict(DEFAULT_SETTINGS["buddy"])
    raw = load_json(SETTINGS_FILE, None)
    if raw:
        raw_buddy = raw.get("buddy") if isinstance(raw.get("buddy"), dict) else None
        data.update(raw)
        if raw_buddy:
            merged = dict(DEFAULT_SETTINGS["buddy"])
            merged.update(raw_buddy)
            data["buddy"] = merged
        # Existing users (the file exists) don't see the onboarding unless the
        # key is already set.
        if "onboarded" not in raw:
            data["onboarded"] = True
    else:
        data["onboarded"] = False   # real first install
        # First start after a fresh install: take over the installer's
        # "Start automatically when Windows starts" choice. The default (on)
        # used to override it - unticking the box in the installer had no
        # effect. Outside an installed build there is nothing to take over.
        if getattr(sys, "frozen", False):
            data["autostart"] = is_autostart_enabled()
    # Set the language right here: from now on t() translates correctly, also
    # for everything that runs before the window (tray, notifications).
    i18n.set_lang(data.get("language", "auto"))
    return data


# --------------------------------------------------------------------------- #
#  Find the sessions folder
# --------------------------------------------------------------------------- #
def detect_projects_dir():
    """Looks for Claude's projects folder in the usual places."""
    candidates = []
    env = os.environ.get("CLAUDE_CONFIG_DIR")
    if env:
        candidates.append(os.path.join(env, "projects"))
    candidates += [
        os.path.join(HOME, ".claude", "projects"),
        os.path.join(HOME, ".config", "claude", "projects"),
        os.path.join(os.environ.get("APPDATA", ""), "claude", "projects"),
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "claude", "projects"),
    ]
    for c in candidates:
        if c and os.path.isdir(c):
            return c
    return ""


# --------------------------------------------------------------------------- #
#  Parsing the .jsonl session files
# --------------------------------------------------------------------------- #
def _first_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text":
                return part.get("text", "")
    return ""


def clean_user_text(t):
    """Removes system/command wrappers (e.g. <local-command-caveat>,
    <command-name>, <system-reminder>) so the real first question remains.
    """
    if not t:
        return ""
    # remove known blocks entirely (also multi-line)
    for tag in ("local-command-caveat", "local-command-stdout", "system-reminder",
                "command-name", "command-message", "command-args", "command-contents"):
        t = re.sub(r"<%s>.*?</%s>" % (tag, tag), " ", t, flags=re.S | re.I)
        t = re.sub(r"</?%s>" % tag, " ", t, flags=re.I)  # incomplete ones too
    # remove the typical caveat warning as plain text, if it has no tags
    t = re.sub(r"Caveat:.*?unless the user explicitly asks.*?\.", " ", t, flags=re.S | re.I)
    # remove remaining angle-bracket tags
    t = re.sub(r"</?[a-zA-Z][\w-]*>", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def parse_session(path):
    session_id = os.path.splitext(os.path.basename(path))[0]
    ai_title = first_user = cwd = last_ts = None
    user_msgs = assistant_msgs = 0
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(d, dict):
                    continue   # valid JSON but not an object -> skip
                t = d.get("type")
                if d.get("cwd") and cwd is None:
                    cwd = d["cwd"]   # the FIRST cwd is the start directory:
                    # it matches the project folder; 'claude --resume' finds
                    # the session only there, not in later subfolders
                if d.get("timestamp"):
                    last_ts = d["timestamp"]
                if t == "ai-title":
                    ai_title = d.get("aiTitle") or ai_title
                elif t == "user":
                    user_msgs += 1
                    if first_user is None:
                        txt = clean_user_text(_first_text(d.get("message", {}).get("content")))
                        if txt:
                            first_user = txt
                elif t == "assistant":
                    assistant_msgs += 1
        mtime = os.path.getmtime(path)
    except OSError:
        return None
    if user_msgs == 0 and assistant_msgs == 0 and not ai_title:
        return None
    auto_title = ai_title or (first_user[:90] if first_user else "(ohne Titel)")
    return {
        "id": session_id,
        "auto_title": auto_title,
        "first_user": first_user or "",
        "cwd": cwd or "",
        "mtime": mtime,
        "user_msgs": user_msgs,
        "assistant_msgs": assistant_msgs,
        "total_msgs": user_msgs + assistant_msgs,
    }


# Parsed sessions per file, valid as long as size and modification time stay
# the same. Without it every refresh reads all JSONL files completely - with a
# few hundred MB of history that's several seconds, and the window reloads the
# list each time it is brought back.
_SESSION_PARSE_CACHE = {}


def _dblclick_ms():
    """Double-click time from the Windows settings, otherwise the default."""
    if _IS_WIN:
        try:
            return int(ctypes.windll.user32.GetDoubleClickTime()) or 500
        except Exception:
            pass
    return 500


def collect_sessions(projects_dir):
    out = []
    if not projects_dir or not os.path.isdir(projects_dir):
        return out
    seen = {}
    for project in os.listdir(projects_dir):
        pdir = os.path.join(projects_dir, project)
        if not os.path.isdir(pdir):
            continue
        for name in os.listdir(pdir):
            if not name.endswith(".jsonl"):
                continue
            path = os.path.join(pdir, name)
            # Measure before reading: if the file grows meanwhile, the key no
            # longer matches next time and it is read again.
            try:
                st = os.stat(path)
            except OSError:
                continue
            key = (st.st_mtime_ns, st.st_size)
            hit = _SESSION_PARSE_CACHE.get(path)
            info = hit[1] if hit and hit[0] == key else parse_session(path)
            seen[path] = (key, info)
            if info:
                info["project"] = project
                out.append(info)
    # Deleted files drop out with it.
    _SESSION_PARSE_CACHE.clear()
    _SESSION_PARSE_CACHE.update(seen)
    return out


def fmt_time(mtime):
    d = dt.datetime.fromtimestamp(mtime)
    today = dt.date.today()
    diff = (today - d.date()).days
    if diff == 0:
        return t("heute {zeit}", zeit=d.strftime("%H:%M"))
    if diff == 1:
        return t("gestern {zeit}", zeit=d.strftime("%H:%M"))
    if diff < 7:
        # diff is always 2..6 here - the singular already falls under
        # "yesterday".
        return t("vor {tage} Tagen", tage=diff)
    # The date format is translatable too: in English the month comes first,
    # 07.31.2026 would simply be the wrong way round there.
    return d.strftime(t("%d.%m.%Y"))


# --------------------------------------------------------------------------- #
#  Resume
# --------------------------------------------------------------------------- #
def decode_project(folder):
    """Rebuilds the directory from the project folder name. Careful: lossy (a
    '-' in the real folder name can't be told from a path separator) -> only as
    a last resort.
    """
    if not folder:
        return ""
    return folder.replace("--", ":\\", 1).replace("-", "\\")


_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


def _safe_workdir(cwd, project=""):
    if cwd and os.path.isdir(cwd):
        return cwd
    dec = decode_project(project)
    return dec if dec and os.path.isdir(dec) else HOME


def _lokal(data, key):
    """A text from a catalogue entry or plugin manifest in the interface
    language: "<key>_de" in German if present, else "<key>"."""
    if i18n.current() == "de" and data.get(key + "_de"):
        return data[key + "_de"]
    return data.get(key)


def _update_notes(data):
    """Short update note in the interface language. version.json may carry
    "notes_de" next to "notes"; older apps ignore it, and without it the
    English note is shown as before."""
    return str(_lokal(data, "notes") or "")


def resume_session(session_id, cwd, settings, project=""):
    # Validate the session id strictly - it goes into a terminal command line.
    # One odd character (& | " `) would otherwise be command injection.
    sid = str(session_id or "")
    if not _SESSION_ID_RE.match(sid):
        return {"ok": False, "error": t("Ungültige Session-ID.")}
    workdir = _safe_workdir(cwd, project)
    claude = settings.get("claude_cmd") or "claude"
    # `claude_cmd` comes from the user's settings - only a plain program name
    # or path, nothing cmd.exe or Windows Terminal would interpret (% expands
    # variables even in quotes, ^ escapes, ; starts a new tab in wt).
    if any(c in claude for c in '&|;<>"`$%^\r\n'):
        return {"ok": False, "error": t("Unsicherer claude_cmd-Wert.")}
    term = settings.get("terminal", "auto")
    # Important: set CLAUDE_CODE_FORCE_SESSION_PERSIST=1 so the resumed session
    # keeps writing to the JSONL (otherwise it is seen as a child and saving
    # the transcript is off).
    env = os.environ.copy()
    env["CLAUDE_CODE_FORCE_SESSION_PERSIST"] = "1"
    # The folder goes in as the new process's working directory, never into
    # the command line: cmd.exe reads & ^ % in it as syntax and Windows
    # Terminal splits on ; - a project folder like "Tom&Jerry" broke the
    # resume and could run something else.
    try:
        if term in ("auto", "wt"):
            try:
                subprocess.Popen(["wt", "-d", ".", "cmd", "/k",
                                  claude, "--resume", sid],
                                 env=env, cwd=workdir)
                return {"ok": True}
            except FileNotFoundError:
                if term == "wt":
                    return {"ok": False, "error": t("Windows Terminal ist nicht installiert. Stell unter Einstellungen → Verbindungen „Eingabeaufforderung“ ein.")}
        # Fallback: cmd.exe directly. `start` is a cmd built-in; without /D it
        # opens in the current directory, which is the workdir.
        subprocess.Popen(
            ["cmd", "/c", "start", "Claude Code",
             "cmd", "/k", claude, "--resume", sid], env=env, cwd=workdir)
        return {"ok": True}
    except OSError as e:
        return {"ok": False, "error": str(e)}


# --------------------------------------------------------------------------- #
#  Buddy controller (Tkinter window in its own daemon thread)
# --------------------------------------------------------------------------- #
_IS_WIN = sys.platform == "win32"


def _win_enum_monitors():
    """List of all monitors with work area, primary flag and short label.

    Returns [{'idx': 0, 'left': ..., 'top': ..., 'right': ..., 'bottom': ...,
    'primary': True/False, 'label': 'Primär 1920×1080'}].
    """
    if not _IS_WIN:
        return []

    class RECT(ctypes.Structure):
        _fields_ = [("l", ctypes.c_long), ("t", ctypes.c_long),
                    ("r", ctypes.c_long), ("b", ctypes.c_long)]

    class MONITORINFO(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_ulong),
                    ("rcMonitor", RECT),
                    ("rcWork", RECT),
                    ("dwFlags", ctypes.c_ulong)]

    u = ctypes.windll.user32
    result = []
    MONITORENUMPROC = ctypes.WINFUNCTYPE(
        ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p,
        ctypes.POINTER(RECT), ctypes.c_void_p)

    def cb(hmon, _hdc, _lprect, _lparam):
        mi = MONITORINFO()
        mi.cbSize = ctypes.sizeof(MONITORINFO)
        if u.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            result.append({
                "left": mi.rcWork.l, "top": mi.rcWork.t,
                "right": mi.rcWork.r, "bottom": mi.rcWork.b,
                "primary": bool(mi.dwFlags & 1),
            })
        return True

    try:
        u.EnumDisplayMonitors(0, 0, MONITORENUMPROC(cb), 0)
    except Exception:
        return []

    # Primary first, the rest left->right, top->bottom
    result.sort(key=lambda m: (0 if m["primary"] else 1, m["top"], m["left"]))
    for i, m in enumerate(result):
        w = m["right"] - m["left"]
        h = m["bottom"] - m["top"]
        tag = t("Primär") if m["primary"] else t("Monitor {nr}", nr=i + 1)
        m["idx"] = i
        m["label"] = f"{tag} · {w}×{h}"
    return result


def _win_monitor_work_from_point(x, y):
    """Work area (without the taskbar) of the monitor the point (x, y) is on.
    Returns (left, top, right, bottom) or None.
    """
    if not _IS_WIN:
        return None
    try:
        u = ctypes.windll.user32

        class POINT(ctypes.Structure):
            _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

        class RECT(ctypes.Structure):
            _fields_ = [("l", ctypes.c_long), ("t", ctypes.c_long),
                        ("r", ctypes.c_long), ("b", ctypes.c_long)]

        class MONITORINFO(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_ulong),
                        ("rcMonitor", RECT),
                        ("rcWork", RECT),
                        ("dwFlags", ctypes.c_ulong)]

        MonitorFromPoint = u.MonitorFromPoint
        MonitorFromPoint.restype = ctypes.c_void_p
        MonitorFromPoint.argtypes = [POINT, ctypes.c_ulong]
        hmon = MonitorFromPoint(POINT(int(x), int(y)), 2)  # NEAREST
        if not hmon:
            return None
        mi = MONITORINFO()
        mi.cbSize = ctypes.sizeof(MONITORINFO)
        GetMonitorInfoW = u.GetMonitorInfoW
        GetMonitorInfoW.restype = ctypes.c_bool
        GetMonitorInfoW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        if GetMonitorInfoW(hmon, ctypes.byref(mi)):
            return (mi.rcWork.l, mi.rcWork.t, mi.rcWork.r, mi.rcWork.b)
    except Exception:
        pass
    return None


def _snap_position(x, y, size_px, grid=8, edge=32):
    """Snaps (x, y) to a fine grid and to the screen edges. `size_px` is the
    edge length of the buddy window. Returns (nx, ny).
    """
    # Fine grid (8 px) - rounds to the nearest grid point instead of cutting
    # off
    def _snap(v, g):
        return int(round(v / g)) * g
    nx = _snap(x, grid)
    ny = _snap(y, grid)
    # Screen edge snap (wins over the fine grid when close)
    rect = _win_monitor_work_from_point(x + size_px // 2, y + size_px // 2)
    if rect:
        l, t, r, b = rect
        if abs(nx - l) < edge:
            nx = l
        elif abs((nx + size_px) - r) < edge:
            nx = r - size_px
        if abs(ny - t) < edge:
            ny = t
        elif abs((ny + size_px) - b) < edge:
            ny = b - size_px
    return int(nx), int(ny)


def _anchor_position(anchor, size_px, current_x, current_y, monitor_idx=None):
    """Jumps to a named anchor point of a monitor. anchor: tl, tc, tr, ml, c,
    mr, bl, bc, br. With `monitor_idx` the monitor comes from
    `_win_enum_monitors()`; otherwise the current monitor under the buddy.
    """
    rect = None
    if monitor_idx is not None:
        mons = _win_enum_monitors()
        if 0 <= monitor_idx < len(mons):
            m = mons[monitor_idx]
            rect = (m["left"], m["top"], m["right"], m["bottom"])
    if rect is None:
        rect = _win_monitor_work_from_point(current_x + size_px // 2,
                                            current_y + size_px // 2)
    if not rect:
        return current_x, current_y
    l, t, r, b = rect
    m = 16
    xmid = (l + r - size_px) // 2
    ymid = (t + b - size_px) // 2
    pos = {
        "tl": (l + m, t + m),
        "tc": (xmid, t + m),
        "tr": (r - size_px - m, t + m),
        "ml": (l + m, ymid),
        "c":  (xmid, ymid),
        "mr": (r - size_px - m, ymid),
        "bl": (l + m, b - size_px - m),
        "bc": (xmid, b - size_px - m),
        "br": (r - size_px - m, b - size_px - m),
    }
    return pos.get(anchor, (current_x, current_y))


def _win_foreground_title():
    """Title of the window that has the focus (Windows only). Empty string if
    it can't be determined.
    """
    if not _IS_WIN:
        return ""
    try:
        u = ctypes.windll.user32
        hwnd = u.GetForegroundWindow()
        if not hwnd:
            return ""
        n = u.GetWindowTextLengthW(hwnd)
        if n <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(n + 1)
        u.GetWindowTextW(hwnd, buf, n + 1)
        return buf.value or ""
    except Exception:
        return ""


def _win_process_names():
    """Names of all running processes (lower case), via Windows' Toolhelp
    snapshot API.
    """
    if not _IS_WIN:
        return []
    try:
        from ctypes import wintypes
        TH32CS_SNAPPROCESS = 0x2

        class PROCESSENTRY32(ctypes.Structure):
            _fields_ = [
                ("dwSize", wintypes.DWORD),
                ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.c_void_p),
                ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", wintypes.LONG),
                ("dwFlags", wintypes.DWORD),
                ("szExeFile", ctypes.c_char * 260),
            ]

        k = ctypes.windll.kernel32
        h = k.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if h in (0, -1):
            return []
        pe = PROCESSENTRY32()
        pe.dwSize = ctypes.sizeof(PROCESSENTRY32)
        names = []
        if k.Process32First(h, ctypes.byref(pe)):
            while True:
                names.append(pe.szExeFile.decode("utf-8", errors="replace").lower())
                if not k.Process32Next(h, ctypes.byref(pe)):
                    break
        k.CloseHandle(h)
        return names
    except Exception:
        return []


def _win_process_names_with_path():
    """Like _win_process_names, but (name, path, pid) tuples. The path can be
    empty if OpenProcess/QueryFullProcessImageName fails (permissions on system
    processes).
    """
    if not _IS_WIN:
        return []
    try:
        from ctypes import wintypes
        TH32CS_SNAPPROCESS = 0x2
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

        class PROCESSENTRY32(ctypes.Structure):
            _fields_ = [
                ("dwSize", wintypes.DWORD),
                ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.c_void_p),
                ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", wintypes.LONG),
                ("dwFlags", wintypes.DWORD),
                ("szExeFile", ctypes.c_char * 260),
            ]

        k = ctypes.windll.kernel32
        h = k.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if h in (0, -1):
            return []
        pe = PROCESSENTRY32()
        pe.dwSize = ctypes.sizeof(PROCESSENTRY32)
        results = []
        if k.Process32First(h, ctypes.byref(pe)):
            while True:
                name = pe.szExeFile.decode("utf-8", errors="replace").lower()
                pid = pe.th32ProcessID
                path = ""
                # Resolve the path only for relevant processes (saves time)
                if name in ("claude.exe",):
                    try:
                        ph = k.OpenProcess(
                            PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
                        if ph:
                            buf = ctypes.create_unicode_buffer(1024)
                            size = wintypes.DWORD(1024)
                            if k.QueryFullProcessImageNameW(
                                    ph, 0, buf, ctypes.byref(size)):
                                path = buf.value
                            k.CloseHandle(ph)
                    except Exception:
                        path = ""
                results.append((name, path, pid))
                if not k.Process32Next(h, ctypes.byref(pe)):
                    break
        k.CloseHandle(h)
        return results
    except Exception:
        return []


# Cache for the process/window scan - recomputed every 2 s. "keys" is the
# fingerprint of the Claude contexts open right now (PIDs + window titles), to
# tell whether only the same terminals are open or a NEW one has appeared.
_CLAUDE_CACHE = {"t": 0.0, "active": False, "keys": frozenset()}
# Exact title of our main window (pywebview.create_window). Important: match
# EXACTLY, not as a substring - so a Claude Code CLI window titled "⠂ Claude
# Session Browser Tool Development" isn't wrongly ruled out as our own.
_OWN_APP_TITLE_EXACT = "claude session browser"


def _is_claude_desktop_path(path):
    """Desktop app: classic installer or versioned MSIX package.

    The desktop app and the native CLI are both called claude.exe. Only the
    desktop exe in the package is excluded, not a Code CLI that may come with
    it.
    """
    path = path.replace("\\", "/").lower()
    return ("/anthropicclaude/" in "/" + path
            or re.search(r"/windowsapps/claude_[^/]+/app/claude\.exe$", path)
            is not None)


def _claude_context_active():
    """True if a native Claude CLI is running or a Claude terminal is detected
    (e.g. an npm install). The desktop app, browsers and our own window don't
    count as a CLI. No detection from old transcripts. Cached for 2 s.
    """
    now = time.time()
    if now - _CLAUDE_CACHE["t"] < 2.0:
        return _CLAUDE_CACHE["active"]
    _CLAUDE_CACHE["t"] = now
    keys = set()
    try:
        # 1) claude.exe directly (CLI install). Deliberately NOT for the Claude
        # desktop app, also not as a Windows Store/MSIX app. Without a readable
        # path the shared name is no proof of a CLI; the terminal detection
        # below still applies then.
        for name, path, pid in _win_process_names_with_path():
            if name != "claude.exe":
                continue
            if not path or _is_claude_desktop_path(path):
                # desktop app - ignore
                continue
            keys.add(("pid", pid))
        # 2) Windows with 'claude' in the title (loosely), browsers and our own
        # app excluded. Also run when a process already matched: the titles are
        # part of the fingerprint, otherwise a second terminal of the same
        # process tree goes unnoticed. The title is a weak exclusion criterion:
        # the old list looked for " - firefox", but Firefox writes "— Mozilla
        # Firefox". A browser tab like "3D design claudeV6 - Tinkercad" slipped
        # through and the buddy appeared without any terminal. So now the
        # PROGRAM that owns the window is asked - a page title can't fake that.
        browsers = {
            "firefox.exe", "chrome.exe", "msedge.exe", "brave.exe",
            "opera.exe", "opera_gx.exe", "vivaldi.exe", "librewolf.exe",
            "zen.exe", "arc.exe", "iexplore.exe", "safari.exe",
            "thorium.exe", "chromium.exe", "waterfox.exe", "floorp.exe",
        }
        # The title stays as a second net - for browsers not listed here, and
        # for web Claude in any program.
        title_hints = (
            " and 1 more page", " and 2 more page",
            "chat.openai.com", "claude.ai",   # don't count web Claude
            "anthropic.com",
        )
        for hwnd, title in _win_list_windows_hwnd():
            t = title.lower()
            if not t or t.strip() == _OWN_APP_TITLE_EXACT:
                continue
            if "claude" not in t:
                continue
            owner = _win_hwnd_process(hwnd)
            # claude.exe was already checked by its path above. Its desktop
            # window mustn't get around that exclusion. Unknown owners could be
            # the desktop app as well.
            if not owner or owner == "claude.exe" or owner in browsers:
                continue
            if any(b in t for b in title_hints):
                continue
            # Window handle instead of title: a Claude terminal's title changes
            # all the time (spinner, current task) - useless as a fingerprint,
            # the handle stays the same.
            keys.add(("win", hwnd))
        # NO mtime fallback any more: the buddy should go as soon as the Claude
        # CLI is closed - not stay visible for 5 more minutes after activity.
        # Detection only through a running process + an open window.
    except Exception:
        pass
    _CLAUDE_CACHE["keys"] = frozenset(keys)
    _CLAUDE_CACHE["active"] = bool(keys)
    return _CLAUDE_CACHE["active"]


def _snooze_over(snooze, keys, empty_since, now, grace=5.0):
    """Is the buddy snooze over? -> (over, new_empty_since)

    `snooze` is the context fingerprint from the moment it was sent away. The
    snooze is over when a context has appeared (a new terminal), or when all
    contexts open back then have been gone for `grace` seconds. The grace
    period covers a window title briefly not containing "claude" - that
    shouldn't bring the buddy back.
    """
    if keys - snooze:
        return True, 0.0
    if keys or not snooze:
        # Unchanged situation, or no context known from the start: then only a
        # new context ends the snooze.
        return False, 0.0
    if not empty_since:
        return False, now
    return (now - empty_since >= grace), empty_since


def _claude_context_keys():
    """Fingerprint of the Claude contexts open right now (see _CLAUDE_CACHE).

    Uses the same 2 s cache as _claude_context_active - so the call costs
    nothing extra when both are asked in the same tick.
    """
    _claude_context_active()
    return _CLAUDE_CACHE["keys"]


_HWND_PROC_CACHE = {}


def _win_hwnd_process(hwnd):
    """File name of the program that owns a window (lower case, e.g.
    'firefox.exe'). Empty if it can't be determined.

    Cached: the handle stays the same for the window's lifetime, and so does
    the process behind it - and the query costs two system calls per window,
    wasteful every 2 seconds.
    """
    if not _IS_WIN:
        return ""
    hit = _HWND_PROC_CACHE.get(hwnd)
    if hit is not None:
        return hit
    name = ""
    try:
        u, k = ctypes.windll.user32, ctypes.windll.kernel32
        pid = ctypes.c_ulong()
        u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        # PROCESS_QUERY_LIMITED_INFORMATION - enough for the path, and works
        # for processes at another privilege level too.
        h = k.OpenProcess(0x1000, False, pid.value)
        if h:
            try:
                buf = ctypes.create_unicode_buffer(520)
                size = ctypes.c_ulong(520)
                if k.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                    name = os.path.basename(buf.value).lower()
            finally:
                k.CloseHandle(h)
    except Exception:
        name = ""
    if len(_HWND_PROC_CACHE) > 400:
        _HWND_PROC_CACHE.clear()      # don't keep closed windows forever
    _HWND_PROC_CACHE[hwnd] = name
    return name


def _win_list_windows_hwnd():
    """Visible windows as a (hwnd, title) list, unfiltered."""
    if not _IS_WIN:
        return []
    try:
        u = ctypes.windll.user32
        out = []

        EnumProc = ctypes.WINFUNCTYPE(ctypes.c_bool,
                                      ctypes.c_void_p, ctypes.c_void_p)

        def cb(hwnd, _lparam):
            if not u.IsWindowVisible(hwnd):
                return True
            n = u.GetWindowTextLengthW(hwnd)
            if n <= 0:
                return True
            buf = ctypes.create_unicode_buffer(n + 1)
            u.GetWindowTextW(hwnd, buf, n + 1)
            t = (buf.value or "").strip()
            if t and len(t) < 200:
                out.append((int(hwnd or 0), t))
            return True

        u.EnumWindows(EnumProc(cb), 0)
        return out
    except Exception:
        return []


def _win_list_windows():
    """Titles of visible windows (no duplicates). For the picker in the buddy
    tab.
    """
    seen = []
    seen_set = set()
    for _hwnd, t in _win_list_windows_hwnd():
        if t not in seen_set:
            seen_set.add(t)
            seen.append(t)
    return sorted(seen, key=str.lower)


# How often the whole projects folder is listed to find the newest session.
# In between only the newest file found is checked. A new session is noticed
# within this time; an ongoing one at once.
NEWEST_FULL_SCAN_S = 3.0
_NEWEST = {"dir": None, "path": None, "mtime": 0.0, "scanned": 0.0}
_NEWEST_LOCK = threading.Lock()


def _newest_jsonl(projects_dir, now=None):
    """(path, mtime) of the most recently written session file, or
    (None, 0.0).

    Every file is considered: the buddy used to look at the first 200 only,
    and with more sessions than that (sessions are kept) the one in use could
    be among the rest, so Clawd stopped reacting. Listing is cheap - on
    Windows the directory listing carries the file times - but it is still
    done only every NEWEST_FULL_SCAN_S; in between, one stat of the newest
    file is enough to follow an ongoing session.
    """
    if not projects_dir or not os.path.isdir(projects_dir):
        return None, 0.0
    now = time.time() if now is None else now
    with _NEWEST_LOCK:
        c = _NEWEST
        if (c["dir"] == projects_dir and c["path"]
                and now - c["scanned"] < NEWEST_FULL_SCAN_S):
            try:
                c["mtime"] = os.stat(c["path"]).st_mtime
                return c["path"], c["mtime"]
            except OSError:
                pass                         # gone: fall through to a scan
        path, latest = None, 0.0
        try:
            for entry in os.scandir(projects_dir):
                if not entry.is_dir():
                    continue
                try:
                    for sub in os.scandir(entry.path):
                        if sub.name.endswith(".jsonl") and sub.is_file():
                            try:
                                m = sub.stat().st_mtime
                            except OSError:
                                continue
                            if m > latest:
                                path, latest = sub.path, m
                except OSError:
                    pass
        except OSError:
            pass
        c.update(dir=projects_dir, path=path, mtime=latest, scanned=now)
        return path, latest


def _latest_session_mtime(projects_dir, max_files=None):
    """Newest mtime of all .jsonl files under projects_dir, 0 if none."""
    return _newest_jsonl(projects_dir)[1]


def _draw_frame_on_canvas(canvas, style, w, h, pad, color, label, chroma):
    """Draws the frame layers on a tk.Canvas and returns their ids. One
    function per design.
    """
    if style == "off":
        return []
    if style in ("classic", "webcam"):
        return _draw_frame_classic(canvas, w, h, pad, color, label)
    if style == "neon":
        return _draw_frame_neon(canvas, w, h, pad, color, label)
    if style == "panel":
        return _draw_frame_panel(canvas, w, h, pad, color, label)
    return []


def _draw_frame_classic(canvas, w, h, pad, color, label):
    """Tech frame with octagonal corners, nameplate at the bottom, live dot."""
    ids = []
    cut = max(4, pad["l"] // 2)
    dark = "#14100e"
    darker = _shade_hex(color, 0.55)
    accent_dim = _shade_hex(color, 0.75)
    cream = "#F1EBDD"

    outer = [cut, 0, w - cut, 0, w, cut, w, h - cut,
             w - cut, h, cut, h, 0, h - cut, 0, cut]
    ids.append(canvas.create_polygon(outer, fill=color, outline=""))

    cam_l = pad["l"]; cam_t = pad["t"]
    cam_r = w - pad["r"]; cam_b = h - pad["b"] + 2
    ids.append(canvas.create_rectangle(cam_l, cam_t, cam_r, cam_b,
                                       fill=dark, outline=""))

    corner_len = max(4, pad["l"] // 2)
    for cx, cy, dx, dy in (
        (cam_l, cam_t,  1,  1), (cam_r, cam_t, -1,  1),
        (cam_l, cam_b,  1, -1), (cam_r, cam_b, -1, -1),
    ):
        ids.append(canvas.create_line(cx, cy, cx + dx * corner_len, cy,
                                      fill=color, width=2))
        ids.append(canvas.create_line(cx, cy, cx, cy + dy * corner_len,
                                      fill=color, width=2))

    stripe_w = max(6, w // 8)
    top_y = pad["t"] // 2
    for dx in (-stripe_w - 4, 0, stripe_w + 4):
        cx = w // 2 + dx
        ids.append(canvas.create_line(cx - 3, top_y, cx + 3, top_y,
                                      fill=darker, width=2))

    plate_top = h - pad["b"] + 3
    plate_bot = h - 3
    plate_half = min(w // 2 - 6, max(24, int(w * 0.36)))
    plate_cx = w // 2
    trap = [plate_cx - plate_half + 6, plate_top,
            plate_cx + plate_half - 6, plate_top,
            plate_cx + plate_half, plate_bot,
            plate_cx - plate_half, plate_bot]
    ids.append(canvas.create_polygon(trap, fill=darker, outline=""))
    ids.append(canvas.create_line(
        plate_cx - plate_half + 8, plate_top + 1,
        plate_cx + plate_half - 8, plate_top + 1,
        fill=accent_dim, width=1))
    font_size = max(6, min(11, (plate_bot - plate_top) - 4))
    ids.append(canvas.create_text(
        plate_cx, (plate_top + plate_bot) // 2,
        text=(label or "CLAWD").upper()[:7],
        fill=cream, font=("Segoe UI", font_size, "bold")))

    dot_r = max(2, pad["t"] // 3)
    dot_cx = w - pad["r"] - dot_r - 2
    dot_cy = pad["t"] // 2
    ids.append(canvas.create_oval(
        dot_cx - dot_r, dot_cy - dot_r,
        dot_cx + dot_r, dot_cy + dot_r,
        fill="#ff3a5a", outline=""))
    return ids


def _draw_frame_neon(canvas, w, h, pad, color, label):
    """Double glowing outline, transparent inside, no nameplate.

    Outer ring in a darker tone, inner one in full tone - looks like a glow.
    """
    ids = []
    dim = _shade_hex(color, 0.45)
    # Outer wide thin line
    ids.append(canvas.create_rectangle(0, 0, w - 1, h - 1,
                                       outline=dim, width=2))
    # Inner, thicker glowing line
    inset = max(2, pad["l"] // 2)
    ids.append(canvas.create_rectangle(inset, inset, w - 1 - inset, h - 1 - inset,
                                       outline=color, width=2))
    # Small corner accents (diagonal strokes)
    corner = max(3, pad["l"] // 2)
    for cx, cy, dx, dy in (
        (0, 0, 1, 1), (w - 1, 0, -1, 1),
        (0, h - 1, 1, -1), (w - 1, h - 1, -1, -1),
    ):
        ids.append(canvas.create_line(
            cx, cy, cx + dx * corner, cy + dy * corner,
            fill=color, width=2))
    return ids


def _draw_frame_panel(canvas, w, h, pad, color, label):
    """Flat title bar on top with live dot + text, a dark camera area, a thin
    accent edge at the bottom.
    """
    ids = []
    dark = "#14100e"
    darker = _shade_hex(color, 0.35)
    cream = "#F1EBDD"

    # Main frame as a fully filled rectangle
    ids.append(canvas.create_rectangle(0, 0, w - 1, h - 1,
                                       fill=darker, outline=""))
    # Title bar at the top in the accent colour
    title_h = pad["t"]
    ids.append(canvas.create_rectangle(0, 0, w, title_h,
                                       fill=color, outline=""))
    # Camera area
    ids.append(canvas.create_rectangle(pad["l"], pad["t"],
                                       w - pad["r"], h - pad["b"],
                                       fill=dark, outline=""))
    # LIVE dot at the far left of the title bar
    dot_r = max(2, title_h // 4)
    dot_cx = pad["l"] + dot_r + 2
    dot_cy = title_h // 2
    ids.append(canvas.create_oval(
        dot_cx - dot_r, dot_cy - dot_r,
        dot_cx + dot_r, dot_cy + dot_r,
        fill="#ff3a5a", outline=""))
    # Title text next to it
    font_size = max(6, min(10, title_h - 4))
    ids.append(canvas.create_text(
        dot_cx + dot_r + 5, dot_cy,
        anchor="w",
        text=(label or "CLAWD").upper()[:10],
        fill=cream, font=("Segoe UI", font_size, "bold")))
    return ids


# Drawing happens on a surface larger than the sprite.
#
# The body is 11 px wide and inevitably sits off-centre in an even 20-pixel
# grid: in almost every animation its centre of mass is on column 10, half a
# pixel right of the middle (9.5). It shows as a wider dark strip left of the
# figure. Shifting by whole pixels doesn't help - the error just flips to the
# other side.
#
# With 23 columns and the sprite indented by one column, column 10 lands on
# column 11, the exact middle of 23. The 22 rows aren't needed for centring but
# leave the same space at top and bottom as at the sides. At least 1 px of
# background stays all round, also for the animations that draw up to the edge
# (limit, expression surprise, dance sway).
SPRITE_PX = 20
FLAECHE_W, FLAECHE_H = 23, 22
SPRITE_OFF_X, SPRITE_OFF_Y = 1, 1


def _hintergrund_index(frame):
    """Which palette index is the sprite's background?

    Not by colour: in "idle breathe" the background is #000000 and the eyes are
    #080C08 - both practically black. Going by colour erases the eyes too. A
    fixed index doesn't work either, it differs per animation (1 for most, 9
    for "work coding").

    So the majority along the edge: the subject sits in the middle, the edge
    belongs to the background. The corner pixel alone isn't enough - in two
    frames of "limit" the red flash reaches a corner.
    """
    zaehler = {}
    rand = ([frame[c] for c in range(20)]
            + [frame[19 * 20 + c] for c in range(20)]
            + [frame[r * 20] for r in range(1, 19)]
            + [frame[r * 20 + 19] for r in range(1, 19)])
    for v in rand:
        zaehler[v] = zaehler.get(v, 0) + 1
    return max(zaehler.items(), key=lambda kv: kv[1])[0]


def flaeche_zellen(frame, hg_idx):
    """Place the 20x20 sprite on the larger canvas.

    Returns FLAECHE_W * FLAECHE_H palette indices, None for everything that is
    background: the added margin, unset pixels and the sprite's own background.
    Whoever draws it fills all three the same - otherwise you'd see where the
    sprite ends.
    """
    zellen = []
    for row in range(FLAECHE_H):
        s_row = row - SPRITE_OFF_Y
        for col in range(FLAECHE_W):
            s_col = col - SPRITE_OFF_X
            if not (0 <= s_row < SPRITE_PX and 0 <= s_col < SPRITE_PX):
                zellen.append(None)
                continue
            idx = frame[s_row * SPRITE_PX + s_col]
            zellen.append(None if (idx <= 0 or idx == hg_idx) else idx)
    return zellen


def _resolved_frame_style(bud):
    """Read the frame style from the config. Migration: webcam/neon/panel ->
    classic.
    """
    st = bud.get("frame_style")
    if st in ("webcam", "neon", "panel"):
        return "classic"
    if st in ("off", "classic"):
        return st
    return "off"


def _frame_pad(style, scale):
    """Padding per edge for the different frame styles."""
    if style == "classic":
        b = max(9, scale * 3)
        return {"l": b, "r": b, "t": b, "b": b + max(12, scale * 3), "style": "classic"}
    if style == "neon":
        b = max(6, scale * 2)
        return {"l": b, "r": b, "t": b, "b": b, "style": "neon"}
    if style == "panel":
        b = max(6, scale * 2)
        return {"l": b, "r": b, "t": b + max(12, scale * 3), "b": b, "style": "panel"}
    return {"l": 0, "r": 0, "t": 0, "b": 0, "style": "off"}


def _shade_hex(hex_color, factor):
    """Multiplies all RGB channels by `factor`. For darker tones."""
    try:
        c = hex_color.lstrip("#")
        r = min(255, max(0, int(int(c[0:2], 16) * factor)))
        g = min(255, max(0, int(int(c[2:4], 16) * factor)))
        b = min(255, max(0, int(int(c[4:6], 16) * factor)))
        return f"#{r:02x}{g:02x}{b:02x}"
    except Exception:
        return hex_color


class BuddyController:
    """Shows a small Clawd buddy as a frameless, transparent, always-on-top
    Tkinter window. Runs in a daemon thread. Changes its animation with the
    activity in ~/.claude/projects/*.
    """

    _TRANSPARENT = "magenta"        # chroma key (unlikely in sprites)
    _TICK_MS = 100                  # state polling/visibility/fade/hover every 100 ms
    _FRAME_MS = 180                 # advance the frame only every 180 ms (~5.5 fps)
    _STATE_DEBOUNCE_S = 1.5         # min. time before the buddy switches to another anim
    _POLL_MS = 300                  # state/focus check rate
    _MTIME_CACHE_S = 2.0            # query the file system only every 2 s
    _FG_CHECK_EVERY = 3             # foreground title only every N ticks (~360 ms)

    def __init__(self, api):
        self.api = api              # -> has .settings and ._projects_dir()
        self._thread = None
        self._alive = False
        self._q = queue.Queue()     # commands from the UI thread
        self._pulse = 0             # for the short "surprise" moments
        # Name of the animation running now, so other threads (e.g. the
        # Clawdmeter link) can read it without reaching into the Tk thread. A
        # single string assignment needs no lock.
        self._pub_anim = ""
        # Limit situation to read along (settings page). A tuple is replaced in
        # one go, never half written - so no lock.
        self._pub_limit = (False, 0.0)   # (limited?, until when)
        self._pub_rect = None            # (x, y, w, h) while visible

    def _app_window_visible(self):
        """True if the Session Browser main window really exists as a visible
        window right now (not minimised/hidden in the tray).
        """
        if not _IS_WIN:
            return True
        try:
            from ctypes import wintypes
            user32 = ctypes.windll.user32
            found = {"ok": False}
            EnumWindowsProc = ctypes.WINFUNCTYPE(
                ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

            def cb(hwnd, _lp):
                if not user32.IsWindowVisible(hwnd):
                    return True
                length = user32.GetWindowTextLengthW(hwnd)
                if length <= 0:
                    return True
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buf, length + 1)
                if buf.value.strip().lower() == _OWN_APP_TITLE_EXACT:
                    found["ok"] = True
                    return False
                return True

            user32.EnumWindows(EnumWindowsProc(cb), 0)
            return found["ok"]
        except Exception:
            return True

    # ---- public API (called from Api) ----
    def is_alive(self):
        return bool(self._thread and self._thread.is_alive())

    def current_anim(self):
        """Name of the animation the buddy shows, otherwise "".

        If the buddy isn't running (off in the settings), there is nothing to
        mirror -- then this returns "" and the Clawdmeter picks by usage itself
        again.
        """
        if not self.is_alive():
            return ""
        return self._pub_anim or ""

    def start(self):
        if self.is_alive():
            return
        if not BUDDY_ANIMS:
            return                  # sprites couldn't be decoded
        self._alive = True
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="BuddyThread")
        self._thread.start()

    def stop(self):
        if not self.is_alive():
            return
        self._q.put(("quit", None))

    def push(self, key=None):
        """The buddy is told from outside that something changed (size,
        visibility, ...). Disabled -> stop, enabled and not running -> start.
        """
        s = self.api.settings.get("buddy", {})
        if not s.get("enabled"):
            self.stop()
            return
        if not self.is_alive():
            self.start()
            return
        self._q.put(("refresh", key))

    # Three places can report the reset (timer, limit check, session activity),
    # each on its own thread. So checking and marking have to be one step,
    # otherwise two get through at the same time.
    _limit_reset_lock = threading.Lock()

    def _notify_limit_reset(self):
        """Shows the limit-reset card (it stays until clicked away).

        A Windows notification only comes if the card couldn't appear - before,
        both came for the same event.
        """
        if not self.api.settings.get("notify_limit_reset", True):
            return
        with self._limit_reset_lock:
            # Guard against doubles: which reset time was already reported?
            reset_at = float(self.api.settings.get("limit_reset_at", 0) or 0)
            notified_for = float(
                self.api.settings.get("limit_reset_notified_for", 0) or 0)
            if reset_at > 0 and abs(notified_for - reset_at) < 30:
                return
            # After a report limit_reset_at is 0, and a trigger without a known
            # reset time (session activity) used to always get through because
            # of that. Two real resets are hours apart - within half an hour
            # it's the same one.
            last = float(
                self.api.settings.get("limit_reset_notified_at", 0) or 0)
            if time.time() - last < 30 * 60:
                return
            # Mark before anything appears.
            try:
                if reset_at > 0:
                    self.api.settings["limit_reset_notified_for"] = reset_at
                self.api.settings["limit_reset_notified_at"] = time.time()
                self.api.settings["limit_reset_at"] = 0
                save_json(SETTINGS_FILE, self.api.settings)
            except Exception:
                pass
        shown = False
        try:
            toast = getattr(self.api, "_reset_toast", None)
            if toast is None:
                toast = LimitResetToast()
                self.api._reset_toast = toast
            toast.show(avoid=self._pub_rect)
            shown = True
        except Exception:
            pass
        if not shown:
            tray = getattr(self.api, "_tray", None)
            if tray and tray.icon:
                try:
                    tray.icon.notify(
                        t("Dein Claude-Limit ist zurück – weitermachen!"),
                        "Clawd")
                except Exception:
                    pass
        # Play a short "surprise" if the buddy is visible
        try:
            if self.is_alive():
                self._q.put(("pulse", "surprise"))
        except Exception:
            pass

    def _schedule_reset_timer(self, reset_at):
        """Starts a timer thread that fires the card exactly at the reset time
        - whether or not the transcript is being polled.
        """
        try:
            delay = max(0.0, float(reset_at) - time.time())
        except (TypeError, ValueError):
            return
        # Cap at 26 h so a broken parse doesn't hold a timer forever
        if delay > 26 * 3600:
            return
        prev = getattr(self, "_reset_timer", None)
        if prev is not None:
            try:
                prev.cancel()
            except Exception:
                pass
        try:
            t = threading.Timer(delay + 1.0, self._notify_limit_reset)
            t.daemon = True
            t.start()
            self._reset_timer = t
        except Exception:
            pass

    def preview_anim(self, name, seconds=3.0):
        """Shows a given animation for `seconds` seconds - overriding the
        automatic detection meanwhile.
        """
        if self.is_alive():
            self._q.put(("preview", (name, float(seconds))))

    def jump_to(self, x, y):
        """Put the buddy exactly at (x, y)."""
        if self.is_alive():
            self._q.put(("jump", (int(x), int(y))))

    def place_mode(self, on_done=None):
        """Placing mode: the buddy pulses so it is easy to find, and the
        `on_done` callback is called after the first drop (typically: restore
        the main window).
        """
        self._on_place_done = on_done
        if self.is_alive():
            self._q.put(("place", True))

    # ---- internal thread ----
    def _run(self):
        try:
            import tkinter as tk
        except Exception:
            self._alive = False
            return

        s = dict(self.api.settings.get("buddy", {}))
        scale = max(2, min(10, int(s.get("size", 4))))
        opacity = max(20, min(100, int(s.get("opacity", 100)))) / 100.0
        x, y = int(s.get("x", 200)), int(s.get("y", 200))

        root = tk.Tk()
        root.withdraw()  # deiconify later, so nothing flickers at first
        try:
            root.title("Clawd")
        except Exception:
            pass
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        try:
            root.attributes("-transparentcolor", self._TRANSPARENT)
        except Exception:
            pass
        try:
            root.attributes("-alpha", 0.0)
        except Exception:
            pass
        root.configure(bg=self._TRANSPARENT)

        # Read the frame and derive the window size from it. The canvas always
        # stays FLAECHE_W x FLAECHE_H times scale, the window grows by the
        # padding.
        frame_style = _resolved_frame_style(s)
        frame_pad = _frame_pad(frame_style, scale)
        px_fl_w = FLAECHE_W * scale
        px_fl_h = FLAECHE_H * scale
        px_w = px_fl_w + frame_pad["l"] + frame_pad["r"]
        px_h = px_fl_h + frame_pad["t"] + frame_pad["b"]
        root.geometry(f"{px_w}x{px_h}+{x}+{y}")

        canvas = tk.Canvas(root, width=px_w, height=px_h,
                           bg=self._TRANSPARENT,
                           highlightthickness=0, bd=0)
        canvas.pack(fill="both", expand=True)

        # Frame (layer 0) and sprite image (layer 1) on the canvas.
        frame_items = _draw_frame_on_canvas(
            canvas, frame_style, px_w, px_h, frame_pad,
            s.get("frame_color") or "#ec7456",
            s.get("frame_label") or "CLAWD",
            self._TRANSPARENT)

        # PhotoImage as the drawing surface - sprite centred inside
        img = tk.PhotoImage(width=px_fl_w, height=px_fl_h)
        sprite_id = canvas.create_image(frame_pad["l"], frame_pad["t"],
                                        anchor="nw", image=img)
        canvas.image = img
        # Placing highlight (invisible until place_mode)
        place_ring = canvas.create_rectangle(
            1, 1, px_w - 1, px_h - 1,
            outline="#ffd66b", width=3, state="hidden")

        def rebuild_frame(new_style, new_color, new_label, new_scale):
            """Deletes all frame layers and draws them again; adjusts window,
            canvas and image size.
            """
            nonlocal frame_style, frame_pad, px_fl_w, px_fl_h, px_w, px_h
            nonlocal frame_items
            # Resize the sprite canvas and the window
            frame_style = new_style
            frame_pad = _frame_pad(new_style, new_scale)
            px_fl_w = FLAECHE_W * new_scale
            px_fl_h = FLAECHE_H * new_scale
            px_w = px_fl_w + frame_pad["l"] + frame_pad["r"]
            px_h = px_fl_h + frame_pad["t"] + frame_pad["b"]
            try:
                img.configure(width=px_fl_w, height=px_fl_h)
                canvas.configure(width=px_w, height=px_h)
                root.geometry(f"{px_w}x{px_h}")
                canvas.coords(sprite_id, frame_pad["l"], frame_pad["t"])
                canvas.coords(place_ring, 1, 1, px_w - 1, px_h - 1)
            except Exception:
                pass
            # Old frame layers out, new ones in
            for fid in frame_items:
                try: canvas.delete(fid)
                except Exception: pass
            frame_items = _draw_frame_on_canvas(
                canvas, frame_style, px_w, px_h, frame_pad,
                new_color, new_label, self._TRANSPARENT)
            # Bring sprite and place_ring to the front again
            try:
                canvas.tag_raise(sprite_id)
                canvas.tag_raise(place_ring)
            except Exception:
                pass
            state["px_w"] = px_w
            state["px_h"] = px_h
            state["frame_style"] = frame_style
            state["frame_color"] = new_color
            state["frame_label"] = new_label
            # Throw away the render cache - new background or size.
            render_cache.clear()
            last_drawn["key"] = None

        state = {
            "scale": scale,
            "opacity": opacity,
            "anim": "idle breathe",
            "frame": 0,
            "frame_style": frame_style,
            "frame_color": s.get("frame_color") or "#ec7456",
            "frame_label": s.get("frame_label") or "CLAWD",
            "px_w": px_w,
            "px_h": px_h,
            "live_pulse": 0.0,
            "last_mtime_check": 0.0,
            "last_mtime": 0.0,
            "activity_state": "idle",
            "surprise_until": 0.0,
            "placing": False,          # position mode: thick highlight rectangle
            "place_pulse": 0.0,
            "preview_until": 0.0,
            "preview_anim": "",
            "overlay": None,           # full-screen toplevel in placing mode
            "current_alpha": 0.0,      # actual window opacity (for the fade)
            "target_alpha": 0.0,
            "was_visible": False,      # last apply_visibility state
            "tick": 0,
            "hover": False,            # mouse over the buddy -> make it transparent
            # None = no snooze. Otherwise: fingerprint of the Claude contexts
            # open when it was sent away (see desired_visible).
            "snooze_keys": None,
            "snooze_empty_since": 0.0,
        }

        # ---- Drag & Drop ----
        drag = {"x": 0, "y": 0, "moved": False}

        def on_press(e):
            drag["x"] = e.x
            drag["y"] = e.y
            drag["moved"] = False

        def on_drag(e):
            nx = root.winfo_x() + e.x - drag["x"]
            ny = root.winfo_y() + e.y - drag["y"]
            # Grid + screen edge snap
            size_px = state.get("px_w", 20 * state["scale"])
            nx, ny = _snap_position(nx, ny, size_px)
            root.geometry(f"+{nx}+{ny}")
            drag["moved"] = True

        def on_release(e):
            if drag["moved"]:
                nx, ny = root.winfo_x(), root.winfo_y()
                bud = self.api.settings.setdefault("buddy", {})
                bud["x"], bud["y"] = nx, ny
                try:
                    save_json(SETTINGS_FILE, self.api.settings)
                except Exception:
                    pass
            if state["placing"] and drag["moved"]:
                end_place_mode()

        canvas.bind("<Button-1>", on_press)
        canvas.bind("<B1-Motion>", on_drag)
        canvas.bind("<ButtonRelease-1>", on_release)
        # Double-click or right-click -> send away for a while (snooze)
        canvas.bind("<Double-Button-1>",
                    lambda e: self._q.put(("hide_toggle", None)))
        canvas.bind("<Button-3>",
                    lambda e: self._q.put(("hide_toggle", None)))
        # Mouse in/out -> transparent at once so you can see underneath
        def _on_enter(e):
            state["hover"] = True
            state["hover_started_at"] = time.time()
            # Straight to 15 % opacity (no fade)
            try:
                target = min(state["opacity"], 0.15)
                state["current_alpha"] = target
                state["target_alpha"] = target
                root.attributes("-alpha", target)
            except Exception:
                pass
        def _on_leave(e):
            state["hover"] = False
            state["hover_started_at"] = 0.0
            state["wink_fired_this_hover"] = False
            # Straight back to normal opacity (no fade)
            try:
                if state.get("was_visible"):
                    op = state["opacity"]
                    state["current_alpha"] = op
                    state["target_alpha"] = op
                    root.attributes("-alpha", op)
            except Exception:
                pass
        canvas.bind("<Enter>", _on_enter)
        canvas.bind("<Leave>", _on_leave)

        # ---- Overlay for placing mode ----
        def virtual_desktop_bounds():
            if _IS_WIN:
                try:
                    u = ctypes.windll.user32
                    return (u.GetSystemMetrics(76), u.GetSystemMetrics(77),
                            u.GetSystemMetrics(78), u.GetSystemMetrics(79))
                except Exception:
                    pass
            return (0, 0, root.winfo_screenwidth(), root.winfo_screenheight())

        def end_place_mode(save_pos=True):
            if not state["placing"]:
                return
            state["placing"] = False
            try:
                canvas.itemconfigure(place_ring, state="hidden")
            except Exception:
                pass
            ov = state.get("overlay")
            if ov is not None:
                try:
                    ov.destroy()
                except Exception:
                    pass
                state["overlay"] = None
            cb = getattr(self, "_on_place_done", None)
            if cb:
                try:
                    cb()
                except Exception:
                    pass

        def build_overlay():
            try:
                vx, vy, vw, vh = virtual_desktop_bounds()
                ov = tk.Toplevel(root)
                ov.overrideredirect(True)
                ov.attributes("-topmost", True)
                ov.attributes("-alpha", 0.42)
                ov.configure(bg="#0a0b0d")
                ov.geometry(f"{vw}x{vh}+{vx}+{vy}")
                cv = tk.Canvas(ov, bg="#0a0b0d",
                               highlightthickness=0, bd=0)
                cv.pack(fill="both", expand=True)
                # Feinraster
                for xi in range(0, vw, 20):
                    cv.create_line(xi, 0, xi, vh, fill="#3a3d42")
                for yi in range(0, vh, 20):
                    cv.create_line(0, yi, vw, yi, fill="#3a3d42")
                # stronger every 100 px
                for xi in range(0, vw, 100):
                    cv.create_line(xi, 0, xi, vh, fill="#5c6068", width=1)
                for yi in range(0, vh, 100):
                    cv.create_line(0, yi, vw, yi, fill="#5c6068", width=1)
                # Only ESC cancels - a click should be able to grab the buddy,
                # not hit the overlay.
                ov.bind("<Escape>",
                        lambda e: end_place_mode(save_pos=False))
                cv.bind("<Escape>",
                        lambda e: end_place_mode(save_pos=False))
                # The grid must never see the mouse. Otherwise it catches the
                # grab for the buddy and placing simply does nothing. The
                # keyboard (ESC) still gets through - WS_EX_TRANSPARENT only
                # affects the mouse hit test.
                if _IS_WIN:
                    try:
                        ov.update_idletasks()
                        u = ctypes.windll.user32
                        hwnd = ov.winfo_id()
                        parent = u.GetParent(hwnd)
                        if parent:
                            hwnd = parent
                        GWL_EXSTYLE, WS_EX_TRANSPARENT = -20, 0x00000020
                        ex = u.GetWindowLongW(hwnd, GWL_EXSTYLE)
                        u.SetWindowLongW(hwnd, GWL_EXSTYLE,
                                         ex | WS_EX_TRANSPARENT)
                    except Exception:
                        pass

                # Both windows are topmost; the one raised last is in front.
                # focus_force() brings the overlay forward, so the buddy has to
                # be raised AFTER that - not before.
                try:
                    ov.update_idletasks()
                    cv.focus_set()
                    ov.focus_force()      # ESC focus; raises the overlay
                    root.attributes("-topmost", False)
                    root.attributes("-topmost", True)
                    root.lift()           # ... and the buddy above it again
                except Exception:
                    pass
                return ov
            except Exception:
                return None

        # ---- Visibility (with a throttled foreground check) ----
        fg_cache = {"title": "", "tick": -999}

        def _fg_title(tick_count):
            if tick_count - fg_cache["tick"] >= self._FG_CHECK_EVERY:
                fg_cache["title"] = _win_foreground_title().lower()
                fg_cache["tick"] = tick_count
            return fg_cache["title"]

        def _desired_visible_raw():
            bud = self.api.settings.get("buddy", {})
            if not bud.get("enabled"):
                return False
            # Buddy tab: always visible (also during foreground races) - BUT
            # only if the main window really is visible. When the app was
            # minimised to the tray, _current_view stays on "buddy", but then
            # the normal visibility rules (when_claude etc.) should apply
            # instead of leaving the buddy on the desktop forever.
            if getattr(self.api, "_current_view", "") == "buddy":
                if self._app_window_visible():
                    return True
            fg = _fg_title(state.get("tick", 0))
            # Session Browser in front (on another tab) -> buddy gone.
            if fg.strip() == _OWN_APP_TITLE_EXACT:
                return False
            mode = bud.get("visibility", "when_claude")
            if mode == "always":
                return True
            if mode == "when_window":
                needle = (bud.get("target_window") or "").lower().strip()
                if not needle:
                    return True
                return needle in fg
            if mode == "when_claude":
                return _claude_context_active()
            return True

        def desired_visible():
            """Like _desired_visible_raw, but with snooze.

            Double/right-click only hides the buddy for a while - it stays
            enabled in the settings. It comes back as soon as a NEW Claude
            context appears (a new terminal) or all terminals it was sent away
            from are closed.

            Deliberately NOT ended by mere Alt+Tab: the buddy being invisible
            by the normal rules right now doesn't mean the user wants it back.
            """
            want = _desired_visible_raw()
            snooze = state.get("snooze_keys")
            if snooze is not None:
                keys = _claude_context_keys()
                on_buddy_tab = (
                    getattr(self.api, "_current_view", "") == "buddy"
                    and self._app_window_visible())
                if state.get("placing") or on_buddy_tab:
                    # Buddy tab open or placing mode -> always show it,
                    # otherwise the user searches in vain.
                    state["snooze_keys"] = None
                    state["snooze_empty_since"] = 0.0
                else:
                    over, since = _snooze_over(
                        snooze, keys,
                        state.get("snooze_empty_since") or 0.0, time.time())
                    state["snooze_empty_since"] = since
                    if not over:
                        return False
                    state["snooze_keys"] = None
            return want

        _visible = {"v": None}
        state["invisible_since"] = 0.0  # time since want=False (0 when visible)

        def apply_visibility():
            want = desired_visible()
            # Update the fade target - no immediate withdraw/deiconify. On
            # mouse hover clearly more transparent (at most 20 % of the set
            # opacity).
            if want:
                if state.get("hover"):
                    state["target_alpha"] = min(state["opacity"], 0.15)
                else:
                    state["target_alpha"] = state["opacity"]
                state["invisible_since"] = 0.0
            else:
                state["target_alpha"] = 0.0
                # Remember since when "invisible" is wanted - for the
                # self-healer
                if state["invisible_since"] == 0.0:
                    state["invisible_since"] = time.time()
            if want and not state["was_visible"]:
                # Came in -> show the window (transparent) and start the fade
                try:
                    root.attributes("-alpha", 0.0)
                    state["current_alpha"] = 0.0
                    root.deiconify()
                except Exception:
                    pass
            state["was_visible"] = want
            _visible["v"] = want
            # Self-healer: if we should have been invisible for >4 s but the
            # window is still around (fade loop crashed, Tk bug, whatever),
            # send it away hard.
            if (not want) and state["invisible_since"] > 0 \
                    and (time.time() - state["invisible_since"]) > 4.0:
                try:
                    root.attributes("-alpha", 0.0)
                    state["current_alpha"] = 0.0
                    root.withdraw()
                except Exception:
                    pass

        def step_fade():
            # Moves current_alpha towards target_alpha. ~180 ms in total.
            cur = state["current_alpha"]
            tgt = state["target_alpha"]
            if abs(cur - tgt) < 0.02:
                if cur != tgt:
                    state["current_alpha"] = tgt
                    try:
                        root.attributes("-alpha", tgt)
                    except Exception:
                        pass
                    if tgt <= 0.001 and not state["was_visible"]:
                        try:
                            root.withdraw()
                        except Exception:
                            pass
                return
            step = 0.12 if tgt > cur else -0.12
            new = cur + step
            if (step > 0 and new > tgt) or (step < 0 and new < tgt):
                new = tgt
            state["current_alpha"] = new
            try:
                root.attributes("-alpha", max(0.0, min(1.0, new)))
            except Exception:
                pass

        # ---- Activity detection ----
        # Status check driven by mtime: check at once on a new mtime, otherwise
        # throttled. State stabilisation: "coding" stays steady while activity is
        # fresh, short in-between states don't interrupt it.
        state["last_status_check"] = 0.0
        state["last_known_mtime"] = 0.0
        state["is_limited"] = False
        state["limit_type"] = None
        state["limited_until"] = 0.0  # hysteresis: the limit stays until then
        state["is_waiting"] = False
        state["is_awaiting_approval"] = False
        state["last_block_type"] = None
        state["last_tool_name"] = None
        state["has_pending_tool"] = False
        state["hook_zustand"] = None
        state["internal_state"] = "no_session"
        # State stabilisation: coding/tool_running stays steady
        state["stable_state"] = None
        state["stable_since"] = 0.0
        state["last_frame_at"] = 0.0  # frame rate separate from state polling
        state["hover_started_at"] = 0.0
        state["wink_until"] = 0.0
        state["last_alt_swap"] = 0.0
        state["use_alt"] = False

        # States that may interrupt "coding" (high priority)
        _HIGH_PRIO_STATES = {"done", "tool_pending_approval", "rate_limited",
                            "auth_required", "api_overloaded", "no_session"}
        # States that count as "actively working"
        _WORKING_STATES = {"tool_running", "processing_tool_result",
                          "responding_text", "thinking", "user_sent_prompt"}

        def detect_state():
            now = time.time()
            # mtime check: always quick (every 500 ms)
            if now - state["last_mtime_check"] > 0.5:
                state["last_mtime_check"] = now
                pdir = ""
                try:
                    pdir = self.api._projects_dir()
                except Exception:
                    pdir = ""
                new_mtime = _latest_session_mtime(pdir)
                mtime_changed = new_mtime != state["last_known_mtime"]
                state["last_known_mtime"] = new_mtime
                state["last_mtime"] = new_mtime

                # Status check: at once when the mtime changes, otherwise at
                # most every 2 s
                should_check = mtime_changed or (now - state["last_status_check"] > 2.0)

                if new_mtime > 0 and should_check:
                    state["last_status_check"] = now
                    try:
                        status = _latest_jsonl_status(pdir)
                    except Exception:
                        status = {"internal_state": "no_session", "is_limit": False}

                    # Limit with hysteresis: stays until reset_at or 60 s
                    new_limited = bool(status.get("is_limit"))
                    new_limit_type = status.get("limit_type")
                    reset_at = float(status.get("reset_at") or 0.0)

                    if new_limited:
                        state["is_limited"] = True
                        state["limit_type"] = new_limit_type
                        if reset_at > 0:
                            state["limited_until"] = reset_at
                        else:
                            # No reset_at: 60 s hysteresis
                            state["limited_until"] = now + 60
                        # Remember the reset time - only for a real usage limit.
                        try:
                            prev = float(self.api.settings.get("limit_reset_at", 0) or 0)
                            if (new_limit_type == "rate_limited" and reset_at > 0
                                    and abs(prev - reset_at) > 30):
                                self.api.settings["limit_reset_at"] = reset_at
                                save_json(SETTINGS_FILE, self.api.settings)
                                self._schedule_reset_timer(reset_at)
                        except Exception:
                            pass
                    elif state["is_limited"]:
                        # Lift the limit only once the hysteresis has run out
                        if now > state["limited_until"]:
                            # New successful activity -> lift the limit
                            int_state = status.get("internal_state", "")
                            # "Limit is back" only after a real usage limit.
                            # An overloaded API or a sign-in error also block
                            # Claude for a moment, but no quota ran out.
                            if (state.get("limit_type") == "rate_limited"
                                    and (int_state in _WORKING_STATES
                                         or int_state == "done")):
                                try:
                                    self._notify_limit_reset()
                                except Exception:
                                    pass
                                state["is_limited"] = False
                                state["limit_type"] = None

                    state["is_waiting"] = bool(status.get("waiting"))
                    state["is_awaiting_approval"] = bool(status.get("awaiting_approval"))
                    state["last_block_type"] = status.get("last_block_type")
                    state["last_tool_name"] = status.get("last_tool_name")
                    state["has_pending_tool"] = bool(status.get("has_pending_tool"))
                    state["recent_tool_name"] = status.get("recent_tool_name")
                    state["recent_tool_at"] = float(status.get("recent_tool_at") or 0)
                    state["hook_zustand"] = status.get("hook_zustand")
                    state["internal_state"] = status.get("internal_state", "unknown_active")

            if state["last_mtime"] <= 0:
                return "none"

            age = now - state["last_mtime"]
            int_state = state.get("internal_state", "unknown_active")

            # HIGH-PRIO states: show at once
            if state["is_limited"] and age < 3600:
                return "limit"
            if state["is_awaiting_approval"] and age < 300:
                return "awaiting_approval"

            # What only the hook knows: a failure, a compaction, a subagent.
            # This comes before the working states - during a compaction the
            # transcript looks like a standstill, and a failure is the more
            # important news than "working". It drops out by itself afterwards:
            # the report goes stale and the next pass no longer sees it.
            hook_zustand = state.get("hook_zustand")
            if hook_zustand in ("error", "compact", "subagent") and age < 300:
                return hook_zustand

            # A tool that just ran keeps its animation for a moment, even if it
            # has finished already - otherwise short commands never show.
            gehalten = gehaltene_werkzeug_phase(
                state.get("recent_tool_name"), state.get("recent_tool_at"), now)
            if gehalten:
                return gehalten

            if int_state == "done" and age < 180:
                return "waiting"

            # Working states. It used to be: once "active", it stayed so for
            # the next FIVE MINUTES, whatever Claude actually did. That was
            # meant to prevent flicker but was far too blunt - Clawd stood on
            # "working" for minutes while Claude was long thinking or writing
            # text. That is exactly why the animations so often didn't fit.
            #
            # Now the state follows what happens; against flicker the short
            # standing time (_STATE_DEBOUNCE_S) further down, at the animation
            # change, is enough.
            if int_state in _WORKING_STATES and age < 300:
                if state["stable_state"] != int_state:
                    state["stable_state"] = int_state
                    state["stable_since"] = now
                if int_state in ("thinking", "user_sent_prompt"):
                    return "thinking"
                if int_state == "tool_pending_approval":
                    return "awaiting_approval"
                # While a tool is running, the buddy shows which one. Only as
                # long as there's no result yet - otherwise the magnifier would
                # still be there long after the search is over.
                if state.get("has_pending_tool"):
                    phase = werkzeug_zustand(state.get("last_tool_name"))
                    if phase:
                        return phase
                return "active"

            # No longer actively working - reset the stable state
            if int_state not in _WORKING_STATES:
                state["stable_state"] = None
                state["stable_since"] = 0.0

            # DONE vs IDLE: done only on end_turn, idle by time
            if state["is_waiting"] and age < 180:
                return "waiting"
            if age < 300:
                return "recent"
            if age < 900:
                return "idle"
            return "sleep"

        # ---- Switch anim ----
        def choose_anim():
            bud = self.api.settings.get("buddy", {})
            now = time.time()
            # A preview from the buddy tab has the highest priority
            if now < state["preview_until"] and state["preview_anim"] in BUDDY_ANIMS:
                return state["preview_anim"]
            # Surprise pulse (e.g. reset card or test button)
            if now < state["surprise_until"]:
                return BUDDY_STATE_MAP["surprise"]
            # Wink easter egg: wink once per hover after 10 s of dwelling. Wink
            # again only after a new mouse leave/enter.
            if state.get("hover") and state["hover_started_at"] > 0 \
                    and not state.get("wink_fired_this_hover"):
                dwell = now - state["hover_started_at"]
                if dwell > 10:
                    state["wink_fired_this_hover"] = True
                    state["wink_until"] = now + 2.5
            if now < state["wink_until"]:
                return BUDDY_STATE_MAP["wink"]
            # Party mode with a choice of style (bounce or sway)
            if bud.get("party"):
                style = str(bud.get("party_style", "bounce")).lower()
                if style == "sway":
                    return BUDDY_STATE_MAP["party_sway"]
                return BUDDY_STATE_MAP["party"]
            act = detect_state()
            state["activity_state"] = act
            # One state = one animation, as long as the state lasts. No more
            # rotating between "work coding" and "write" every 30 s - the user
            # rightly said: if Claude codes for 10 minutes, "work coding"
            # should run for 10 minutes. Less movement in the corner of the
            # eye. ("write" and "think" can still be tried from the preview
            # tile in the buddy tab, just not in the automatic rotation.)
            return BUDDY_STATE_MAP.get(act, "idle breathe")

        # ---- Rendering (with a frame cache) ----
        render_cache = {}
        last_drawn = {"key": None}

        def render_frame():
            name = state["anim"]
            anim = BUDDY_ANIMS.get(name) or next(iter(BUDDY_ANIMS.values()))
            frames = anim["frames"]
            if not frames:
                return
            frame_idx = state["frame"] % len(frames)
            sc = state["scale"]
            # Without a frame the background becomes transparent - Windows
            # hides the chroma key and leaves the figure. With a frame the dark
            # area stays; a frame around nothing would look odd.
            #
            # Opaque again while placing: Windows lets clicks through the
            # transparent parts. Without this exception the buddy could only be
            # grabbed by its body, and that's exactly where you least want to
            # have to hit it when moving it.
            bg_fill = (self._TRANSPARENT
                       if (state["frame_style"] == "off" and not state["placing"])
                       else "#14100e")
            key = (name, frame_idx, sc, bg_fill)

            if key == last_drawn["key"]:
                state["frame"] += 1
                return

            rows_data = render_cache.get(key)
            if rows_data is None:
                palette = anim["palette"]
                f = frames[frame_idx]
                # 0 is "not set", the second value is the sprite's own
                # background - both count as empty.
                hg_idx = _hintergrund_index(f)
                zellen = flaeche_zellen(f, hg_idx)
                rows_data = []
                for row in range(FLAECHE_H):
                    cells = [
                        palette[i] if (i is not None and i < len(palette))
                        else bg_fill
                        for i in zellen[row * FLAECHE_W:(row + 1) * FLAECHE_W]
                    ]
                    row_str = "{" + " ".join(
                        (" ".join([c] * sc)) for c in cells) + "}"
                    rows_data.append(row_str)
                if len(render_cache) > 400:
                    render_cache.clear()
                render_cache[key] = rows_data

            try:
                for row in range(FLAECHE_H):
                    y1 = row * sc
                    img.put(rows_data[row], to=(0, y1, FLAECHE_W * sc, y1 + sc))
                last_drawn["key"] = key
            except Exception:
                pass
            state["frame"] += 1

        # ---- Command-Queue ----
        def process_cmds():
            try:
                while True:
                    cmd, val = self._q.get_nowait()
                    if cmd == "quit":
                        self._alive = False
                        try:
                            root.destroy()
                        except Exception:
                            pass
                        return False
                    elif cmd == "refresh":
                        # Read the buddy settings again. Whoever touches the
                        # settings wants to see it -> snooze off.
                        state["snooze_keys"] = None
                        state["snooze_empty_since"] = 0.0
                        new = self.api.settings.get("buddy", {})
                        new_scale = max(2, min(10, int(new.get("size", 4))))
                        new_op = max(20, min(100, int(new.get("opacity", 100)))) / 100.0
                        new_style = _resolved_frame_style(new)
                        new_color = new.get("frame_color") or "#ec7456"
                        new_label = new.get("frame_label") or "CLAWD"
                        # Rebuild sprite/window/frame if anything changing size
                        # or style is pending.
                        if (new_scale != state["scale"] or
                                new_style != state["frame_style"] or
                                new_color != state["frame_color"] or
                                new_label != state["frame_label"]):
                            state["scale"] = new_scale
                            rebuild_frame(new_style, new_color, new_label, new_scale)
                        if abs(new_op - state["opacity"]) > 0.001:
                            state["opacity"] = new_op
                            if state["was_visible"]:
                                state["target_alpha"] = new_op
                        _visible["v"] = None
                    elif cmd == "hide_toggle":
                        # Double/right-click -> just snooze. The buddy stays
                        # enabled in the settings and the thread keeps running;
                        # it comes back by itself with the next new Claude
                        # terminal.
                        state["snooze_keys"] = _claude_context_keys()
                        state["snooze_empty_since"] = 0.0
                        _visible["v"] = None
                    elif cmd == "pulse":
                        state["surprise_until"] = time.time() + 1.6
                    elif cmd == "place":
                        state["placing"] = True
                        state["place_pulse"] = 0.0
                        try:
                            canvas.itemconfigure(place_ring, state="normal")
                            root.attributes("-topmost", True)
                        except Exception:
                            pass
                        # Show the full-screen overlay with the grid
                        if state.get("overlay") is None:
                            state["overlay"] = build_overlay()
                    elif cmd == "preview":
                        name, seconds = val
                        if name in BUDDY_ANIMS:
                            state["preview_anim"] = name
                            state["preview_until"] = time.time() + seconds
                    elif cmd == "jump":
                        nx, ny = val
                        # Window size including the frame (state["px_w"]) for a
                        # correct edge snap, not just the sprite size.
                        size_px = state.get("px_w", 20 * state["scale"])
                        nx, ny = _snap_position(nx, ny, size_px)
                        try:
                            root.geometry(f"+{nx}+{ny}")
                        except Exception:
                            pass
                        bud = self.api.settings.setdefault("buddy", {})
                        bud["x"], bud["y"] = nx, ny
                        try:
                            save_json(SETTINGS_FILE, self.api.settings)
                        except Exception:
                            pass
            except queue.Empty:
                pass
            return True

        # ---- Main loop (via after()) ----
        def tick():
            if not self._alive:
                try:
                    root.destroy()
                except Exception:
                    pass
                return
            state["tick"] += 1
            if not process_cmds():
                return
            apply_visibility()
            step_fade()
            chosen = choose_anim()
            # Debounce: don't flicker between animations on every 300 ms tick.
            # A new target animation has to be wanted steadily for
            # _STATE_DEBOUNCE_S before switching. Exceptions (switch at once):
            # high-priority signals like allow/limit/surprise/wink/preview -
            # the user should see them without delay.
            _priority = {"limit", "allow", "expression surprise",
                         "expression wink"}
            now = time.time()
            if chosen != state["anim"]:
                if chosen in _priority or state.get("preview_until", 0) > now:
                    state["anim"] = chosen
                    state["frame"] = 0
                    state["last_frame_at"] = 0.0
                    state["pending_anim"] = None
                    state["pending_since"] = 0.0
                else:
                    if state.get("pending_anim") != chosen:
                        state["pending_anim"] = chosen
                        state["pending_since"] = now
                    elif now - state["pending_since"] >= self._STATE_DEBOUNCE_S:
                        state["anim"] = chosen
                        state["frame"] = 0
                        state["pending_anim"] = None
                        state["pending_since"] = 0.0
            else:
                # Target animation = current one -> reset pending
                if state.get("pending_anim") is not None:
                    state["pending_anim"] = None
                    state["pending_since"] = 0.0
            self._pub_anim = state["anim"]
            self._pub_limit = (bool(state.get("is_limited")),
                               float(state.get("limited_until") or 0.0))
            # Where the buddy is, to read along: the reset card comes in at the
            # top right and would otherwise land under it. Deliberately whether
            # or not it's shown right now - the same message wakes it
            # ("surprise"), so it would be there seconds later anyway. The spot
            # is its own even when it isn't looking.
            rect = None
            try:
                rect = (root.winfo_x(), root.winfo_y(),
                        state.get("px_w", px_w), state.get("px_h", px_h))
            except Exception:
                pass
            self._pub_rect = rect

            # Resolve a stuck hover. The buddy turns transparent on <Enter> and
            # back on <Leave> - and <Leave> doesn't arrive reliably when
            # another window covers it or the mouse leaves in one go. It would
            # then stay at 15 % for good. The mouse position knows better than
            # the event.
            if state.get("hover") and rect:
                try:
                    mx, my = root.winfo_pointerxy()
                    rx, ry, rw, rh = rect
                    if not (rx <= mx < rx + rw and ry <= my < ry + rh):
                        _on_leave(None)
                except Exception:
                    pass
            # Frame rate separate from the tick rate: advance the frame only
            # every _FRAME_MS, but keep the tick fast for
            # visibility/fade/hover.
            if state["current_alpha"] > 0.01:
                if now - state["last_frame_at"] >= self._FRAME_MS / 1000.0:
                    render_frame()
                    state["last_frame_at"] = now
            # Place mode: pulse the frame so it is easier to see
            if state["placing"]:
                state["place_pulse"] = (state["place_pulse"] + 0.14) % 6.283
                import math
                intensity = int(2 + 3 * (0.5 + 0.5 * math.sin(state["place_pulse"])))
                try:
                    canvas.itemconfigure(place_ring, width=intensity)
                except Exception:
                    pass
            root.after(self._TICK_MS, tick)

        try:
            root.after(50, tick)
            root.mainloop()
        except Exception:
            pass
        finally:
            self._alive = False
            self._pub_rect = None


# --------------------------------------------------------------------------- #
#  Limit-reset card: floats at the top right, stays until clicked away
# --------------------------------------------------------------------------- #
def _dodge_y(x, y, w, h, avoid, screen_h, gap=14, margin=8):
    """Moves a window vertically out of `avoid`.

    Meant for the reset card that comes in at the top right - exactly where
    many keep their buddy. The buddy stays where the user put it, so the card
    gives way: below it first, otherwise above. If neither fits, it keeps the
    old spot - the screen is too small for both then anyway.
    """
    if not avoid:
        return y
    try:
        ax, ay, aw, ah = (int(v) for v in avoid)
    except (TypeError, ValueError):
        return y
    if aw <= 0 or ah <= 0:
        return y
    if not (ax < x + w and ax + aw > x and ay < y + h and ay + ah > y):
        return y
    below = ay + ah + gap
    if below + h <= screen_h - margin:
        return below
    above = ay - h - gap
    if above >= margin:
        return above
    return y


class LimitResetToast:
    """Shows a card at the top right of the screen telling the user that their
    Claude limit has reset. It stays until clicked anywhere (can't be missed).
    Runs in its own daemon thread with its own Tk root.
    """

    # Anthropic palette (warm off-cream + deep warm brown)
    _BG_KEY = "#ff00fe"          # chroma key for real rounded corners
    _CARD = "#f5f2eb"            # warm off-cream (Anthropic paper)
    _CARD_HOVER = "#efeadf"
    _ACCENT = "#d97757"          # Claude-Orange
    _ACCENT_SOFT = "#e8a889"     # heller Ring
    _TITLE = "#1a1815"           # deep warm brown
    _SUBTLE = "#6b6660"
    _CLOSE = "#8a857f"
    _CLOSE_HOVER = "#1a1815"

    def __init__(self):
        self._alive = False
        self._t = None

    def show(self, title=None, subtitle=None, avoid=None):
        # Translate only here, not as a default in the signature: defaults are
        # evaluated at import, when the language isn't known yet. `avoid` is a
        # rectangle (x, y, w, h) the card should keep clear of - for many the
        # buddy sits at the top right, right in its path.
        title = title or t("Dein Claude-Limit ist zurückgesetzt")
        subtitle = subtitle or t("Du kannst weitermachen")
        if self._alive:
            return
        self._alive = True
        self._t = threading.Thread(
            target=self._run, args=(title, subtitle, avoid), daemon=True)
        self._t.start()
        try:
            import winsound
            winsound.MessageBeep(winsound.MB_ICONASTERISK)
        except Exception:
            pass

    def _rounded_rect(self, cv, x1, y1, x2, y2, r, fill, outline=""):
        """Draws a rectangle with rounded corners on a canvas."""
        pts = [
            x1 + r, y1,  x2 - r, y1,
            x2, y1,  x2, y1 + r,
            x2, y2 - r,  x2, y2,
            x2 - r, y2,  x1 + r, y2,
            x1, y2,  x1, y2 - r,
            x1, y1 + r,  x1, y1,
        ]
        return cv.create_polygon(pts, smooth=True, fill=fill,
                                 outline=outline)

    def _run(self, title, subtitle, avoid=None):
        try:
            import tkinter as tk
        except Exception:
            self._alive = False
            return
        try:
            root = tk.Tk()
        except Exception:
            self._alive = False
            return

        root.withdraw()
        try:
            root.title("Claude")
        except Exception:
            pass
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        try:
            root.attributes("-transparentcolor", self._BG_KEY)
        except Exception:
            pass
        try:
            root.attributes("-alpha", 0.0)
        except Exception:
            pass
        root.configure(bg=self._BG_KEY)

        # Size follows the display scaling and the text. The fonts are given
        # in points and grow with Windows' scaling (125 %, 150 %), the card
        # used to be a fixed 300 x 78 pixels - so at higher scaling the text
        # was cut off or ran over the edge.
        try:
            f = max(1.0, float(root.winfo_fpixels("1i")) / 96.0)
        except Exception:
            f = 1.0
        title_font = ("Segoe UI Semibold", 10)
        sub_font = ("Segoe UI", 9)
        try:
            import tkinter.font as tkfont
            text_w = max(tkfont.Font(root=root, font=title_font).measure(title),
                         tkfont.Font(root=root, font=sub_font).measure(subtitle))
        except Exception:
            text_w = int(256 * f)
        px = lambda v: int(round(v * f))
        tx = px(44)
        W = max(px(300), tx + text_w + px(30))
        H = px(78)
        try:
            sw = root.winfo_screenwidth()
        except Exception:
            sw = 1920
        W = min(W, sw - px(56))
        target_x = sw - W - px(28)
        target_y = px(40)
        try:
            sh = root.winfo_screenheight()
        except Exception:
            sh = 1080
        target_y = _dodge_y(target_x, target_y, W, H, avoid, sh)
        start_x = sw + px(20)
        root.geometry(f"{W}x{H}+{start_x}+{target_y}")

        cv = tk.Canvas(root, width=W, height=H,
                       bg=self._BG_KEY, highlightthickness=0, bd=0)
        cv.pack(fill="both", expand=True)

        state = {"closing": False, "hover": False,
                 "card_id": None, "close_id": None,
                 "close_bg_id": None, "title_id": None, "sub_id": None,
                 "logo_ring": None, "logo_dot": None, "logo_star": None}

        def _redraw(hover):
            cv.delete("all")
            card_fill = self._CARD_HOVER if hover else self._CARD
            # Card with rounded corners
            state["card_id"] = self._rounded_rect(
                cv, 0, 0, W, H, px(12), fill=card_fill)
            # Small orange dot on the left (no text or icon in it)
            cx, cy = px(24), H // 2
            r_outer, r_inner = px(9), px(5)
            cv.create_oval(cx - r_outer, cy - r_outer,
                           cx + r_outer, cy + r_outer,
                           fill=self._ACCENT_SOFT, outline="")
            cv.create_oval(cx - r_inner, cy - r_inner,
                           cx + r_inner, cy + r_inner,
                           fill=self._ACCENT, outline="")
            # Text block
            cv.create_text(
                tx, px(26), text=title, anchor="w",
                font=title_font, fill=self._TITLE)
            cv.create_text(
                tx, px(48), text=subtitle, anchor="w",
                font=sub_font, fill=self._SUBTLE)
            # Close button top right
            close_col = self._CLOSE_HOVER if hover else self._CLOSE
            cv.create_text(
                W - px(14), px(12), text="✕", font=sub_font,
                fill=close_col)

        _redraw(False)

        def _do_close(_e=None):
            if state["closing"]:
                return
            state["closing"] = True

            def fade(step=10):
                if step <= 0:
                    try:
                        root.destroy()
                    except Exception:
                        pass
                    return
                try:
                    root.attributes("-alpha", step / 10.0)
                except Exception:
                    pass
                root.after(20, lambda: fade(step - 1))
            fade(10)

        def _hover_on(_e=None):
            if state["closing"] or state["hover"]:
                return
            state["hover"] = True
            _redraw(True)

        def _hover_off(_e=None):
            if state["closing"] or not state["hover"]:
                return
            state["hover"] = False
            _redraw(False)

        cv.bind("<Button-1>", _do_close)
        cv.bind("<Enter>", _hover_on)
        cv.bind("<Leave>", _hover_off)
        try:
            cv.configure(cursor="hand2")
        except Exception:
            pass

        try:
            root.deiconify()
        except Exception:
            pass

        anim = {"step": 0, "steps": 14}

        def slide():
            if state["closing"]:
                return
            anim["step"] += 1
            t = anim["step"] / anim["steps"]
            e = 1 - (1 - t) ** 3
            nx = int(start_x + (target_x - start_x) * e)
            try:
                root.geometry(f"{W}x{H}+{nx}+{target_y}")
                root.attributes("-alpha", min(1.0, t * 1.15))
            except Exception:
                return
            if anim["step"] < anim["steps"]:
                root.after(16, slide)

        root.after(16, slide)

        try:
            root.mainloop()
        except Exception:
            pass
        finally:
            self._alive = False


# --------------------------------------------------------------------------- #
#  System tray (X = app in the background)
# --------------------------------------------------------------------------- #
class TrayManager:
    """System tray icon so the app keeps running in the background when the
    user clicks X. Right-click -> menu with Open/Quit. Left-click -> show the
    app again.
    """

    def __init__(self, get_window, on_quit):
        self.get_window = get_window
        self.on_quit = on_quit
        self.icon = None
        self._thread = None

    def start(self):
        if self.icon:
            return
        try:
            import pystray
            from PIL import Image
        except Exception:
            return

        icon_img = None
        # Order: .ico preferred (app icon, always in the build), then logo.png,
        # then a coloured fallback square.
        for candidate in ("claude_sessions.ico", "logo.png"):
            try:
                icon_img = Image.open(_resource(candidate))
                break
            except Exception:
                continue
        if icon_img is None:
            try:
                icon_img = Image.new("RGB", (64, 64), "#ec7456")
            except Exception:
                return

        def _open(icon, item):
            self.show_main()

        def _quit(icon, item):
            try:
                self.icon.stop()
            except Exception:
                pass
            try:
                self.on_quit()
            except Exception:
                pass

        # Labels as functions, not fixed text: pystray asks for them when the
        # menu opens, so the menu is right straight after a language change -
        # without rebuilding the icon.
        menu = pystray.Menu(
            pystray.MenuItem(lambda item: t("Öffnen"), _open, default=True),
            pystray.MenuItem(lambda item: t("Beenden"), _quit),
        )
        self.icon = pystray.Icon(
            "ClaudeSessionBrowser",
            icon=icon_img,
            title="Claude Session Browser",
            menu=menu,
        )
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="TrayThread")
        self._thread.start()

    def _run(self):
        try:
            self.icon.run()
        except Exception:
            pass

    def show_main(self):
        win = self.get_window()
        if not win:
            return
        hwnd = _own_window_hwnd()
        try:
            win.show()
        except Exception:
            pass
        # Only a minimised window is restored: pywebview's restore() sets the
        # window to normal size, so a maximised one came back small.
        minimised = True
        if hwnd:
            try:
                minimised = bool(ctypes.windll.user32.IsIconic(hwnd))
            except Exception:
                pass
        if minimised:
            try:
                win.restore()
            except Exception:
                pass
        # Escape hatch: if the window is outside all screens or sticks out at
        # the top (monitor unplugged, layout changed), "Open" puts it back.
        # Otherwise it would be out of reach from the tray menu. Only if no
        # window handle could be found does the old way through the window's
        # centre remain.
        if not _fit_main_window_now():
            try:
                w, h = int(win.width or 1180), int(win.height or 760)
                if not _position_is_usable(int(win.x), int(win.y), w, h):
                    win.move(max(0, (_screen_w() - w) // 2),
                             max(0, (_screen_h() - h) // 2))
            except Exception:
                pass

    def stop(self):
        if self.icon:
            try:
                self.icon.stop()
            except Exception:
                pass


# --------------------------------------------------------------------------- #
#  API (callable from JavaScript)
# --------------------------------------------------------------------------- #
def _png_rgba(width, height, rows):
    """Minimal RGBA PNG as a data URI. `rows` is a list of bytearrays (4*width
    bytes each). Pillow would be one import too many here - writing a PNG with
    zlib is twenty lines.
    """
    raw = bytearray()
    for r in rows:
        raw.append(0)          # filter "None" per row
        raw += r

    def chunk(tag, data):
        out = len(data).to_bytes(4, "big") + tag + data
        return out + (zlib.crc32(tag + data) & 0xFFFFFFFF).to_bytes(4, "big")

    ihdr = (width.to_bytes(4, "big") + height.to_bytes(4, "big")
            + bytes((8, 6, 0, 0, 0)))       # 8 bit, Farbtyp 6 = RGBA
    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
           + chunk(b"IDAT", zlib.compress(bytes(raw), 9))
           + chunk(b"IEND", b""))
    return "data:image/png;base64," + base64.b64encode(png).decode("ascii")


def _sprite_icon_png(anim, box_px=40):
    """First frame of an animation, cropped to the figure, padded to a square
    and with a transparent margin.

    Cropped against two "empty" values: index 0 (never set) and the value of
    the top-left corner - with these sprites that's the black background. The
    extent is taken over ALL frames, otherwise the picture wobbles depending on
    the frame.

    Padded to a square instead of stretched to the tile: the figure is wider
    than tall and would look squashed.

    The image comes in exactly the size it's shown at (`box_px`), the figure
    enlarged by a WHOLE-NUMBER factor. Scaling a higher-resolution image down
    with CSS looked mushy - pixel art falls apart with any uneven scaling, 108
    px down to 34 turns to mush.
    """
    if not anim or not anim.get("frames"):
        return ""
    frames, palette = anim["frames"], anim["palette"]
    empty = {0, frames[0][0]}
    xs, ys = [], []
    for f in frames:
        for i, v in enumerate(f):
            if v not in empty:
                xs.append(i % 20)
                ys.append(i // 20)
    if not xs:
        return ""
    x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
    bw, bh = x1 - x0 + 1, y1 - y0 + 1

    scale = max(1, box_px // max(bw, bh))     # whole number, otherwise it turns to mush
    mw, mh = bw * scale, bh * scale
    ox, oy = (box_px - mw) // 2, (box_px - mh) // 2   # centre in the box

    frame = frames[0]
    leer = bytes((0, 0, 0, 0))
    rows = []
    for py in range(box_px):
        row = bytearray()
        gy = (py - oy) // scale + y0
        drin_y = oy <= py < oy + mh
        for px_ in range(box_px):
            gx = (px_ - ox) // scale + x0
            if not (drin_y and ox <= px_ < ox + mw):
                row += leer
                continue
            v = frame[gy * 20 + gx]
            if v in empty:
                row += leer
            else:
                hx = (palette[v] if v < len(palette) else "#000000").lstrip("#")
                row += bytes((int(hx[0:2], 16), int(hx[2:4], 16),
                              int(hx[4:6], 16), 255))
        rows.append(row)
    return _png_rgba(box_px, box_px, rows)


# --------------------------------------------------------------------------- #
#  Plugins
# --------------------------------------------------------------------------- #
# A plugin is a folder with a manifest and a ui.js that fills a tab of its
# own. The ui.js runs in the window and gets data only through the host - it
# has neither the file system nor a token. Only plugins that ask for
# "native" in their manifest may bring Python as well; those need a thorough
# review before they go into the catalogue.
#
#   <PLUGINS_DIR>/<id>/<version>/manifest.json
#                               /ui.js
#                               /backend.py   (only with "native")
#
# The code deliberately doesn't live in ~/.claude: that holds settings people
# back up and sync - other people's program code doesn't belong there.
PLUGIN_API = 1
PLUGIN_PERMISSIONS = ("usage", "sessions", "network", "native")
PLUGINS_DIR = os.environ.get("CSB_PLUGINS_DIR") or os.path.join(
    os.environ.get("LOCALAPPDATA") or os.path.join(HOME, "AppData", "Local"),
    "ClaudeSessionBrowser", "plugins")
_PLUGIN_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{1,31}$")


def plugins_abgeschaltet():
    """Escape hatch: starting with Shift held down loads no plugin.

    A plugin that misbehaves at start must not make the app unusable -
    otherwise nobody could reach the switch to get rid of it.
    """
    if os.environ.get("CSB_NO_PLUGINS"):
        return True
    if _IS_WIN:
        try:
            # VK_SHIFT; the high bit means "held down right now".
            return bool(ctypes.windll.user32.GetAsyncKeyState(0x10) & 0x8000)
        except Exception:
            return False
    return False


def _manifest_lesen(ordner, kennung, version):
    """Check the manifest. Returns (info, error) - exactly one of them is
    empty.
    """
    pfad = os.path.join(ordner, "manifest.json")
    try:
        with open(pfad, encoding="utf-8") as fh:
            m = json.load(fh)
        if not isinstance(m, dict):
            raise ValueError("kein Objekt")
    except (OSError, ValueError, TypeError) as e:
        return None, t("Manifest nicht lesbar: {grund}", grund=str(e)[:120])

    if m.get("id") != kennung:
        return None, t("Kennung im Manifest passt nicht zum Ordner")
    if not _PLUGIN_ID.match(kennung):
        return None, t("Unzulässige Kennung")
    if str(m.get("version") or "") != version:
        return None, t("Version im Manifest passt nicht zum Ordner")
    try:
        if int(m.get("api_version") or 0) != PLUGIN_API:
            return None, t("Gebaut für eine andere Plugin-Schnittstelle")
    except (TypeError, ValueError):
        return None, t("Gebaut für eine andere Plugin-Schnittstelle")
    mindest = str(m.get("min_app_version") or "0")
    if _vtuple(mindest) > _vtuple(VERSION):
        return None, t("Braucht mindestens Version {v} der App", v=mindest)

    rechte = m.get("permissions") or []
    if not isinstance(rechte, list) or any(r not in PLUGIN_PERMISSIONS for r in rechte):
        return None, t("Unbekannte Berechtigung im Manifest")

    ui = str(m.get("ui") or "ui.js")
    backend = str(m.get("backend") or "")
    uebersetzung = str(m.get("i18n") or "")
    for datei in (ui, backend, uebersetzung):
        # No breaking out of the plugin folder.
        if datei and (os.path.isabs(datei) or ".." in datei.replace("\\", "/").split("/")):
            return None, t("Unzulässiger Dateiname im Manifest")
    if not os.path.isfile(os.path.join(ordner, ui)):
        return None, t("Die Datei {datei} fehlt", datei=ui)
    if backend and "native" not in rechte:
        return None, t("Python-Teil ohne die Berechtigung „native“")
    if backend and not os.path.isfile(os.path.join(ordner, backend)):
        return None, t("Die Datei {datei} fehlt", datei=backend)

    return {
        "id": kennung,
        "version": version,
        "name": str(_lokal(m, "name") or kennung)[:60],
        "description": str(_lokal(m, "description") or "")[:300],
        "author": str(m.get("author") or "")[:60],
        "permissions": list(rechte),
        "path": ordner,
        "ui": ui,
        "backend": backend,
        "i18n": uebersetzung,
    }, ""


def plugins_finden():
    """All plugins in the folder, the highest version per id.

    Broken plugins aren't dropped, they come back with their error text -
    otherwise the user is left wondering why their tab is missing.
    """
    gefunden = []
    if not os.path.isdir(PLUGINS_DIR):
        return gefunden
    for kennung in sorted(os.listdir(PLUGINS_DIR)):
        p_dir = os.path.join(PLUGINS_DIR, kennung)
        if not os.path.isdir(p_dir):
            continue
        versionen = [v for v in os.listdir(p_dir)
                     if os.path.isdir(os.path.join(p_dir, v))]
        if not versionen:
            continue
        version = sorted(versionen, key=_vtuple)[-1]
        info, fehler = _manifest_lesen(os.path.join(p_dir, version), kennung, version)
        if fehler:
            gefunden.append({"id": kennung, "version": version, "name": kennung,
                             "description": "", "author": "", "permissions": [],
                             "path": os.path.join(p_dir, version), "ui": "",
                             "backend": "", "i18n": "", "error": fehler})
        else:
            info["error"] = ""
            gefunden.append(info)
    return gefunden


CATALOG_URL = ("https://raw.githubusercontent.com/juppeee/"
               "claude-session-browser/main/plugins.json")


def _entpacken(zip_pfad, ziel):
    """Unpack an archive - files only, only below `ziel`.

    An archive can contain paths like ..\\..\\Autostart. So every entry is
    checked on its own before anything is written, not afterwards.
    """
    import zipfile
    ziel_abs = os.path.abspath(ziel)
    with zipfile.ZipFile(zip_pfad) as z:
        for eintrag in z.infolist():
            name = eintrag.filename
            if name.endswith("/"):
                continue
            wohin = os.path.abspath(os.path.join(ziel_abs, name))
            if not wohin.startswith(ziel_abs + os.sep):
                raise ValueError("Archiv zeigt aus seinem Ordner heraus: %s" % name)
        z.extractall(ziel_abs)


class PluginHost:
    """What a native plugin gets from the program - and only that.

    Every access depends on a permission in the manifest. What isn't there
    doesn't exist here; this is also the checklist when reviewing a submitted
    plugin.
    """

    def __init__(self, api, info):
        self._api = api
        self._info = info
        self.id = info["id"]
        self.version = info["version"]

    def _darf(self, recht):
        if recht not in self._info.get("permissions", []):
            raise PermissionError("Plugin %s ohne Berechtigung %r" % (self.id, recht))

    def log(self, msg):
        print("[plugin %s] %s" % (self.id, msg))

    def get_setting(self, key, default=None):
        eintrag = (self._api.settings.get("plugins") or {}).get(self.id) or {}
        return (eintrag.get("data") or {}).get(key, default)

    def set_setting(self, key, value):
        alle = self._api.settings.setdefault("plugins", {})
        eintrag = alle.setdefault(self.id, {})
        eintrag.setdefault("data", {})[key] = value
        save_json(SETTINGS_FILE, self._api.settings)

    def usage(self):
        """Last known limit values. Needs "usage"."""
        self._darf("usage")
        return dict(getattr(self._api, "_usage_meta", None) or {})

    def sessions(self):
        """The session list as the table shows it. Needs "sessions"."""
        self._darf("sessions")
        return [dict(s) for s in self._api._sessions()]


class PluginManager:
    """Loads the plugins, keeps them apart and catches their errors."""

    def __init__(self, api):
        self.api = api
        self.plugins = []        # order as in the folder
        self.module = {}         # kennung (id) -> Python module
        self.safe_mode = False
        self._katalog = {}
        self._katalog_at = 0.0

    def laden(self):
        self.plugins = []
        self.module = {}
        self.safe_mode = plugins_abgeschaltet()
        if self.safe_mode:
            return self.plugins
        for info in plugins_finden():
            info["enabled"] = self._ist_an(info["id"])
            if info["enabled"] and not info["error"] and info["backend"]:
                fehler = self._backend_laden(info)
                if fehler:
                    info["error"] = fehler
            self.plugins.append(info)
        return self.plugins

    def _ist_an(self, kennung):
        eintrag = (self.api.settings.get("plugins") or {}).get(kennung) or {}
        return eintrag.get("enabled", True) is not False

    def _backend_laden(self, info):
        try:
            import importlib.util
            pfad = os.path.join(info["path"], info["backend"])
            name = "csb_plugin_%s_%s" % (info["id"], info["version"].replace(".", "_"))
            spec = importlib.util.spec_from_file_location(name, pfad)
            modul = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(modul)
            if hasattr(modul, "setup"):
                modul.setup(PluginHost(self.api, info))
            self.module[info["id"]] = modul
            return ""
        except Exception as e:
            return "%s: %s" % (type(e).__name__, str(e)[:160])

    def ui_quelltext(self, kennung):
        info = next((p for p in self.plugins if p["id"] == kennung), None)
        if not info or info.get("error") or not info.get("ui"):
            return ""
        try:
            with open(os.path.join(info["path"], info["ui"]), encoding="utf-8") as fh:
                return fh.read()
        except OSError:
            return ""

    def ui_uebersetzung(self, kennung):
        """The plugin's table for the language set.

        A plugin brings its own texts - the main table doesn't know them and
        shouldn't have to. German needs no entry, there the key already is the
        finished sentence.
        """
        info = next((p for p in self.plugins if p["id"] == kennung), None)
        if not info or info.get("error") or not info.get("i18n"):
            return {}
        try:
            with open(os.path.join(info["path"], info["i18n"]), encoding="utf-8") as fh:
                tabelle = json.load(fh)
            werte = tabelle.get(i18n.current()) or {}
            return {str(k): str(v) for k, v in werte.items()} if isinstance(werte, dict) else {}
        except (OSError, ValueError, TypeError, AttributeError):
            return {}

    def zustand(self):
        return {
            "safe_mode": self.safe_mode,
            "dir": PLUGINS_DIR,
            "api_version": PLUGIN_API,
            "plugins": [{k: p.get(k, "") for k in
                         ("id", "name", "version", "description", "author",
                          "permissions", "enabled", "error", "last_error")}
                        for p in self.plugins],
        }

    def set_enabled(self, kennung, an):
        alle = self.api.settings.setdefault("plugins", {})
        alle.setdefault(kennung, {})["enabled"] = bool(an)
        save_json(SETTINGS_FILE, self.api.settings)
        return self.laden()

    # -- Catalogue and installation --
    def katalog(self, erzwingen=False):
        """The reviewed catalogue from the repo, fetched again at most every 10
        minutes.

        There is deliberately no free address: a plugin comes from the
        catalogue or not at all. Anything else would invite loading other
        people's code with full rights.
        """
        jetzt = time.time()
        if not erzwingen and self._katalog and jetzt - self._katalog_at < 600:
            return self._katalog
        req = urllib.request.Request(CATALOG_URL,
                                     headers={"User-Agent": "ClaudeSessionBrowser"})
        with urllib.request.urlopen(req, timeout=8,
                                    context=self.api._ssl_ctx()) as r:
            daten = json.loads(r.read().decode("utf-8"))
        self._katalog = daten if isinstance(daten, dict) else {}
        self._katalog_at = jetzt
        return self._katalog

    def _passende_version(self, eintrag):
        """The newest version that fits this app - or None."""
        tauglich = []
        for v in eintrag.get("versions") or []:
            try:
                if int(v.get("api_version") or 0) != PLUGIN_API:
                    continue
            except (TypeError, ValueError):
                continue
            if _vtuple(str(v.get("min_app_version") or "0")) > _vtuple(VERSION):
                continue
            if not v.get("url") or not v.get("sha256"):
                continue
            tauglich.append(v)
        if not tauglich:
            return None
        return sorted(tauglich, key=lambda v: _vtuple(str(v.get("version") or "0")))[-1]

    def angebot(self):
        """Catalogue and installed state side by side - for the store."""
        try:
            kat = self.katalog()
            fehler = ""
        except Exception as e:
            kat, fehler = {}, "%s: %s" % (type(e).__name__, str(e)[:120])
        installiert = {p["id"]: p for p in self.plugins}
        liste = []
        for eintrag in kat.get("plugins") or []:
            kennung = str(eintrag.get("id") or "")
            if not _PLUGIN_ID.match(kennung):
                continue
            v = self._passende_version(eintrag)
            da = installiert.get(kennung)
            liste.append({
                "id": kennung,
                "name": str(_lokal(eintrag, "name") or kennung)[:60],
                "description": str(_lokal(eintrag, "description") or "")[:300],
                "author": str(eintrag.get("author") or "")[:60],
                "permissions": [r for r in (eintrag.get("permissions") or [])
                                if r in PLUGIN_PERMISSIONS],
                "latest": (v or {}).get("version", ""),
                "notes": str((v or {}).get("notes") or "")[:300],
                "installed": da["version"] if da else "",
                "enabled": bool(da and da.get("enabled")),
                "error": (da or {}).get("error", ""),
                "update": bool(v and da and _vtuple(str(v["version"])) > _vtuple(da["version"])),
                "installable": bool(v),
            })
        # What is installed locally but not in the catalogue is shown anyway -
        # otherwise a plugin placed by hand would have no switch.
        bekannt = {e["id"] for e in liste}
        for p in self.plugins:
            if p["id"] in bekannt:
                continue
            liste.append({
                "id": p["id"], "name": p["name"], "description": p.get("description", ""),
                "author": p.get("author", ""), "permissions": p.get("permissions", []),
                "latest": "", "notes": "", "installed": p["version"],
                "enabled": bool(p.get("enabled")), "error": p.get("error", ""),
                "update": False, "installable": False,
            })
        return {"plugins": liste, "error": fehler, "dir": PLUGINS_DIR,
                "safe_mode": self.safe_mode}

    def installieren(self, kennung, version=""):
        """Download, compare the checksum, unpack, load.

        The checksum decides before unpacking - just like the app's own update.
        If unpacking goes wrong, the half-done folder is removed again so
        nothing is left lying around.
        """
        kennung = str(kennung)
        if not _PLUGIN_ID.match(kennung):
            return {"ok": False, "error": t("Unzulässige Kennung")}
        eintrag = next((e for e in (self.katalog().get("plugins") or [])
                        if str(e.get("id")) == kennung), None)
        if not eintrag:
            return {"ok": False, "error": t("Steht nicht im Katalog")}
        v = self._passende_version(eintrag)
        if version:
            v = next((x for x in (eintrag.get("versions") or [])
                      if str(x.get("version")) == str(version)), None)
        if not v:
            return {"ok": False, "error": t("Keine passende Version für diese App")}

        ziel = os.path.join(PLUGINS_DIR, kennung, str(v["version"]))
        teil = ziel + ".teil"
        try:
            req = urllib.request.Request(str(v["url"]),
                                         headers={"User-Agent": "ClaudeSessionBrowser"})
            with urllib.request.urlopen(req, timeout=60,
                                        context=self.api._ssl_ctx()) as r:
                roh = r.read()
        except Exception as e:
            return {"ok": False, "error": "%s: %s" % (type(e).__name__, str(e)[:120])}

        import hashlib
        digest = hashlib.sha256(roh).hexdigest()
        if digest.lower() != str(v["sha256"]).lower():
            return {"ok": False, "error": t("Prüfsumme passt nicht – nichts installiert")}

        shutil.rmtree(teil, ignore_errors=True)
        try:
            os.makedirs(teil, exist_ok=True)
            archiv = os.path.join(teil, "_plugin.zip")
            with open(archiv, "wb") as fh:
                fh.write(roh)
            _entpacken(archiv, teil)
            os.remove(archiv)
            info, fehler = _manifest_lesen(teil, kennung, str(v["version"]))
            if fehler:
                raise ValueError(fehler)
            shutil.rmtree(ziel, ignore_errors=True)
            os.makedirs(os.path.dirname(ziel), exist_ok=True)
            os.rename(teil, ziel)
        except Exception as e:
            shutil.rmtree(teil, ignore_errors=True)
            return {"ok": False, "error": str(e)[:200]}

        # Older versions of the same plugin are cleared away: they would never
        # be loaded again and are just in the way.
        p_dir = os.path.join(PLUGINS_DIR, kennung)
        for alt in os.listdir(p_dir):
            if alt != str(v["version"]) and os.path.isdir(os.path.join(p_dir, alt)):
                shutil.rmtree(os.path.join(p_dir, alt), ignore_errors=True)
        self.laden()
        return {"ok": True, "id": kennung, "version": str(v["version"])}

    def entfernen(self, kennung):
        kennung = str(kennung)
        if not _PLUGIN_ID.match(kennung):
            return {"ok": False, "error": t("Unzulässige Kennung")}
        shutil.rmtree(os.path.join(PLUGINS_DIR, kennung), ignore_errors=True)
        alle = self.api.settings.setdefault("plugins", {})
        alle.pop(kennung, None)
        save_json(SETTINGS_FILE, self.api.settings)
        self.laden()
        return {"ok": True, "id": kennung}

    def aufrufen(self, kennung, methode, args):
        """Bridge for the ui.js: one entry point instead of one Api method per
        tool.
        """
        info = next((p for p in self.plugins if p["id"] == kennung), None)
        if not info or not info.get("enabled") or info.get("error"):
            return {"ok": False, "error": t("Plugin nicht geladen")}
        modul = self.module.get(kennung)
        if modul is None or not hasattr(modul, "call"):
            return {"ok": False, "error": t("Plugin hat keinen Python-Teil")}
        try:
            return {"ok": True, "result": modul.call(str(methode), dict(args or {}))}
        except Exception as e:
            # A plugin may stumble without taking the program down - and
            # without knocking itself out: a refused access or an error in one
            # call says nothing about whether the next one works. A plugin is
            # only unusable if it can't be loaded at all.
            info["last_error"] = "%s: %s" % (type(e).__name__, str(e)[:160])
            return {"ok": False, "error": info["last_error"]}


class Api:
    # How long reported usage counts as current. The watcher passes the numbers
    # on at least every 5 minutes; three intervals of slack, so a single gap
    # doesn't throw the display onto the weaker source right away.
    _LIMIT_HEADER_TRUST_S = 15 * 60

    def __init__(self):
        self.overrides = load_json(TITLES_FILE, {})
        self.settings = load_settings()
        self._cache = None
        self._current_view = "sessions"
        self.buddy = BuddyController(self)
        self._reset_toast = None
        # Catch up at start: a reset time in the past that wasn't announced ->
        # show the card now. Also register a future reset time as a timer.
        try:
            self._check_pending_limit_reset()
        except Exception:
            pass

    def _check_pending_limit_reset(self):
        reset_at = float(self.settings.get("limit_reset_at", 0) or 0)
        if reset_at <= 0:
            return
        notified_for = float(
            self.settings.get("limit_reset_notified_for", 0) or 0)
        if abs(notified_for - reset_at) < 30:
            return
        now = time.time()
        if reset_at <= now:
            # The reset is in the past, the user was away. Fire with a short
            # delay so the UI is up first.
            def _late_fire():
                try:
                    self.buddy._notify_limit_reset()
                except Exception:
                    pass
            t = threading.Timer(3.0, _late_fire)
            t.daemon = True
            t.start()
        else:
            # Reset still in the future -> register a timer
            try:
                self.buddy._schedule_reset_timer(reset_at)
            except Exception:
                pass

    @staticmethod
    def _win():
        return webview.windows[0] if webview.windows else None

    def bind_window(self, win):
        """Remembers window size/position/maximised - frugally: only in memory
        while in use, saved only when closing.
        """
        s = self.settings
        self._max = bool(s.get("win_max"))
        self._geo = {
            "w": s.get("win_w") or 1180, "h": s.get("win_h") or 760,
            "x": s.get("win_x"), "y": s.get("win_y"),
        }

        self._hwnd = 0

        def is_normal():
            # pywebview calls every handler in a thread of its own. When
            # maximising, "moved" with -8/-8 and "resized" with the full size
            # often arrive before "maximized" - self._max is still False then,
            # and the maximised geometry ended up in the settings as the normal
            # one. After the next restore the title bar stuck out at the top.
            # So ask for the real window state.
            if self._max:
                return False
            if not self._hwnd:
                self._hwnd = _own_window_hwnd()
            return _window_is_normal(self._hwnd)

        def on_resized(*a):
            if len(a) >= 2 and is_normal():
                self._geo["w"], self._geo["h"] = a[0], a[1]

        def on_moved(*a):
            # Windows reports -32000/-32000 for a minimised window. Quitting
            # the app while minimised would have saved that position - and the
            # next start would put the window outside every screen: an entry in
            # the taskbar but nothing to see, for good.
            if len(a) >= 2 and is_normal():
                if a[0] <= -30000 or a[1] <= -30000:
                    return
                self._geo["x"], self._geo["y"] = a[0], a[1]

        def on_shown(*a):
            if not getattr(self, "_mem_saver", False):
                self._mem_saver = _webview_memory_saver(win)
            # Only once the window exists can its position be checked against
            # the screens. A size remembered from a larger monitor or another
            # scaling otherwise pushes the title bar over the top edge - and
            # the X is gone. win.moved/win.resized report the correction, so
            # self._geo follows by itself.
            if not self._max:
                _fit_main_window_now()

        def on_max(*a):
            self._max = True

        def on_restore(*a):
            self._max = False
            # Coming out of maximised, Windows goes back to the remembered
            # normal geometry. If that's from another monitor or an older
            # version, the title bar sticks out at the top.
            _fit_main_window_now()

        def on_closing(*a):
            if getattr(self, "_geo_saved", False):
                return   # save only once (closing AND closed fire)
            self._geo_saved = True
            self.settings["win_w"] = int(self._geo["w"])
            self.settings["win_h"] = int(self._geo["h"])
            if self._geo["x"] is not None:
                self.settings["win_x"] = int(self._geo["x"])
            if self._geo["y"] is not None:
                self.settings["win_y"] = int(self._geo["y"])
            self.settings["win_max"] = bool(self._max)
            save_json(SETTINGS_FILE, self.settings)

        win.events.shown += on_shown
        win.events.resized += on_resized
        win.events.moved += on_moved
        win.events.maximized += on_max
        win.events.restored += on_restore
        win.events.closing += on_closing
        win.events.closed += on_closing   # fallback in case 'closing' doesn't fire

    # -- intern --
    def _projects_dir(self):
        p = self.settings.get("projects_dir")
        if p and os.path.isdir(p):
            return p
        return detect_projects_dir()

    def _sessions(self, force=False):
        if self._cache is None or force:
            self._cache = collect_sessions(self._projects_dir())
        colors = self.settings.get("session_colors", {})
        for s in self._cache:
            s["display_title"] = self.overrides.get(s["id"], s["auto_title"])
            s["color"] = colors.get(s["id"], "")
            s["when"] = fmt_time(s["mtime"])
        return self._cache

    def _state(self, force=False):
        pdir = self._projects_dir()
        return {
            "sessions": self._sessions(force),
            "settings": self.settings,
            "projects_dir": pdir,
            "found": bool(pdir and os.path.isdir(pdir)),
            "home": HOME,
            "version": VERSION,
            "onboarding_version": ONBOARDING_VERSION,
            "dblclick_ms": _dblclick_ms(),
            "statusline": statuszeile_zustand(),
            "desktop_shortcut": desktop_shortcut_exists(),
        }

    # -- called from JS --
    def get_state(self):
        return self._state()

    def refresh(self):
        return self._state(force=True)

    def resume(self, sid, cwd, project=""):
        return resume_session(sid, cwd, self.settings, project)

    def rename(self, sid, title):
        title = (title or "").strip()
        auto = next((s["auto_title"] for s in (self._cache or []) if s["id"] == sid), "")
        if title and title != auto:
            self.overrides[sid] = title
        else:
            self.overrides.pop(sid, None)
        save_json(TITLES_FILE, self.overrides)
        return self._state()

    def set_color(self, sid, color):
        colors = self.settings.setdefault("session_colors", {})
        if color:
            colors[sid] = color
        else:
            colors.pop(sid, None)
        save_json(SETTINGS_FILE, self.settings)
        return self._state()

    def update_setting(self, key, value):
        force = False
        if key == "projects_dir":
            force = True
        self.settings[key] = value
        save_json(SETTINGS_FILE, self.settings)
        return self._state(force=force)

    def hooks_state(self):
        return {"on": hooks_eingerichtet(), "cmd": _hook_command(),
                "events": list(HOOK_EREIGNISSE)}

    def hooks_toggle(self, on):
        ok = hooks_einrichten(bool(on))
        return {"ok": ok, "on": hooks_eingerichtet()}

    def set_language(self, code):
        """Switch the language. Returns language + table so the interface can
        rebuild at once - without a restart.
        """
        if code not in ("auto", "de", "en"):
            code = "auto"
        self.settings["language"] = code
        lang = i18n.set_lang(code)
        save_json(SETTINGS_FILE, self.settings)
        return {"lang": lang, "table": i18n.table()}

    def add_hidden_folder(self, path):
        if path:
            folders = self.settings.setdefault("hidden_folders", [])
            if not any(norm(f) == norm(path) for f in folders):
                folders.append(path)
                save_json(SETTINGS_FILE, self.settings)
        return self._state()

    def remove_hidden_folder(self, path):
        folders = self.settings.get("hidden_folders", [])
        self.settings["hidden_folders"] = [f for f in folders if norm(f) != norm(path)]
        save_json(SETTINGS_FILE, self.settings)
        return self._state()

    def browse_folder(self):
        win = self._win()
        res = win.create_file_dialog(webview.FOLDER_DIALOG) if win else None
        if res:
            path = res[0] if isinstance(res, (list, tuple)) else res
            return self.update_setting("projects_dir", path)
        return self._state()

    def copy(self, text):
        try:
            subprocess.run(["clip"], input=str(text), text=True,
                           creationflags=0x08000000 if _IS_WIN else 0)
            return True
        except OSError:
            return False

    # -- Buddy (Clawd mascot) --
    def buddy_state(self):
        """What the buddy tab needs: current config + available animations
        (names only; sprites aren't sent to the UI) + preview palette.
        """
        bud = self.settings.get("buddy", {})
        anims = []
        for name, data in BUDDY_ANIMS.items():
            frames = data.get("frames", [])
            anims.append({"name": name, "frames": len(frames)})
        # Preview frame as a data URL for the tab (current animation, first
        # frame - enough as an icon).
        default_name = bud.get("preview_anim") or "idle breathe"
        preview = self._buddy_preview_gif(default_name)
        # Why might it not be visible right now?
        reason = ""
        if bud.get("enabled") and self.buddy.is_alive():
            mode = bud.get("visibility", "when_claude")
            # The reason goes as {grund} into an already translated sentence,
            # so translate it here -- otherwise half the sentence would stay
            # German.
            if mode == "when_claude" and not _claude_context_active():
                reason = t("wartet auf Claude")
            elif mode == "when_window":
                needle = (bud.get("target_window") or "").lower().strip()
                fg = _win_foreground_title().lower()
                if needle and needle not in fg:
                    reason = t("wartet auf Fenster")
        return {
            "config": bud,
            "anims": anims,
            "running": self.buddy.is_alive(),
            "reason": reason,
            "have_sprites": bool(BUDDY_ANIMS),
            "state_map": BUDDY_STATE_MAP,
            "preview": preview,
            "preview_name": default_name,
        }

    def buddy_set(self, key, value):
        bud = self.settings.setdefault("buddy", dict(DEFAULT_SETTINGS["buddy"]))
        bud[key] = value
        save_json(SETTINGS_FILE, self.settings)
        if key == "enabled":
            if value:
                self.buddy.start()
            else:
                self.buddy.stop()
        else:
            self.buddy.push(key)
        return self.buddy_state()

    def buddy_windows(self):
        """Current window list for the picker."""
        return _win_list_windows()

    # ---- Clawdmeter (BLE usage display) --------------------------------

    def _clawd_anim(self):
        """Which animation should the Clawdmeter show?

        "" means: nothing chosen, the device decides by usage. That's also the
        case when the buddy itself is off -- without a running buddy there is
        no state to mirror.
        """
        why = ""
        if not self.settings.get("clawdmeter_buddy", True):
            anim, why = "", "Spiegeln aus (clawdmeter_buddy=false)"
        else:
            try:
                anim = self.buddy.current_anim()
                if not anim:
                    why = ("Buddy-Thread laeuft nicht"
                           if not self.buddy.is_alive()
                           else "Buddy hat noch keine Animation")
            except Exception as e:
                anim, why = "", f"current_anim-Fehler: {e!r}"
        # Log only changes of the reason; the link asks every second.
        if why != getattr(self, "_clawd_anim_why", None):
            self._clawd_anim_why = why
            try:
                from clawdmeter import file_log
                file_log("Buddy-Spiegel: " + (why or "aktiv"))
            except Exception:
                pass
        return anim

    def _clawd_link(self):
        """Lazy init of the BLE link. None if the module isn't available."""
        link = getattr(self, "_clawdmeter", None)
        if link is not None:
            return link
        try:
            from clawdmeter import ClawdmeterLink
        except Exception:
            return None
        self._clawdmeter = ClawdmeterLink(
            address_provider=lambda: self.settings.get("clawdmeter_addr") or "",
            on_usage=self.on_usage_meta,
            anim_provider=self._clawd_anim,
            on_battery=self.on_clawd_battery)
        return self._clawdmeter

    def on_clawd_battery(self, pct):
        """Reports once when the Clawdmeter drops below the threshold.

        The latch only clears once the level is clearly above the threshold
        again -- without that gap a value hovering around the threshold would
        report over and over. So while charging it stays quiet once, until the
        level goes down again.
        """
        s = self.settings
        if not s.get("notify_clawd_battery", True):
            return
        warn_at = max(5, min(90, int(s.get("clawd_battery_pct", 15) or 15)))
        warned = bool(s.get("clawd_battery_warned"))

        # On the cable it is about to fill up, no need to warn. Only newer
        # firmware reports this; without it the warning works as before.
        link = getattr(self, "_clawdmeter", None)
        try:
            charging = bool(link and (link.status() or {}).get("usb"))
        except Exception:
            charging = False
        if pct <= warn_at and not warned and not charging:
            s["clawd_battery_warned"] = True
            tray = getattr(self, "_tray", None)
            if tray and tray.icon:
                try:
                    tray.icon.notify(
                        t("Clawdmeter hat nur noch {pct} % Akku", pct=pct),
                        "Clawd")
                except Exception:
                    pass
        elif warned and pct >= warn_at + 10:
            s["clawd_battery_warned"] = False
        else:
            return
        try:
            save_json(SETTINGS_FILE, s)
        except Exception:
            pass

    # ---- Limit monitoring from the reported usage --------------------------

    def on_usage_meta(self, meta):
        """Called with each usage report (Clawdmeter link or watcher).

        Two things happen here:
          1) The real reset time from the report replaces the old estimate.
             The app used to know it only when Claude had left a limit
             message in the JSONL -- i.e. only AFTER the limit was hit. Now
             it is always there.
          2) A window change is detected and reported -- but only if the window
             that ended was full. Without that bar a message would come every
             five hours, even if the limit was never close.
        """
        reset_at = float(meta.get("session_reset_at") or 0)
        pct = int(meta.get("session_pct") or 0)
        wpct = int(meta.get("weekly_pct") or 0)
        wreset_at = float(meta.get("weekly_reset_at") or 0)
        # Which windows the account has at all ("sw", "w", "s"). Some plans no
        # longer have a 5-hour window, only the weekly one.
        windows = str(meta.get("windows") or "sw")
        # Kept for the display in the settings. Deliberately only in memory:
        # the value is stale seconds later, and in the settings file it would
        # be a lie at the next start.
        self._usage_meta = {"pct": pct, "reset_at": reset_at,
                            "wpct": wpct, "wreset_at": wreset_at,
                            "windows": windows, "at": time.time()}
        # The window watched is the one that bites next: the 5-hour window, and
        # where there is none, the weekly one. Without this switch a
        # weekly-only account would never get a warning.
        weekly = "s" not in windows
        if weekly:
            pct, reset_at = wpct, wreset_at
        if reset_at <= 0:
            return
        s = self.settings
        warn_at = max(1, min(100, int(s.get("limit_warn_pct", 90) or 90)))
        window = float(s.get("limit_window_at", 0) or 0)
        peak = int(s.get("limit_window_peak", 0) or 0)
        dirty = False

        kind = "w" if weekly else "s"
        same_kind = s.get("limit_window_kind", "s") == kind
        if not same_kind:
            s["limit_window_kind"] = kind
            dirty = True
        if abs(window - reset_at) > 60:
            # New window. If the old one was full, the limit is back now -
            # unless it didn't run out at all and the account just measures
            # another window (plan change). Only "full" counts: a window that
            # merely reached the warning threshold never blocked anything, and
            # "your limit is back" would be wrong.
            if window > 0 and peak >= 100 and same_kind:
                s["limit_reset_at"] = window
                try:
                    self.buddy._notify_limit_reset()
                except Exception:
                    pass
            s["limit_window_at"] = reset_at
            s["limit_window_peak"] = pct
            peak = pct
            dirty = True
        elif pct > peak:
            s["limit_window_peak"] = pct
            peak = pct
            dirty = True

        # Early warning, once per window.
        if (s.get("notify_limit_near", True) and peak >= warn_at
                and abs(float(s.get("limit_warned_for", 0) or 0) - reset_at) > 60):
            s["limit_warned_for"] = reset_at
            dirty = True
            self._notify_limit_near(pct, reset_at, weekly)

        if dirty:
            try:
                save_json(SETTINGS_FILE, self.settings)
            except Exception:
                pass

    def _notify_limit_near(self, pct, reset_at, weekly=False):
        """Tray message that the limit is almost full (5h or week)."""
        tray = getattr(self, "_tray", None)
        if tray and tray.icon:
            try:
                tray.icon.notify(limit_near_text(pct, reset_at, weekly), "Clawd")
            except Exception:
                pass

    def _kick_usage_poll(self):
        """Read what Claude Code last reported. A small local file, so this
        is done right here; the name is kept from when it was an API call."""
        try:
            from clawdmeter import usage_from_statusline
            _payload, meta = usage_from_statusline()
            if meta:
                self.on_usage_meta(meta)
        except Exception:
            pass

    # -- status line (the usage source) --
    def statusline_state(self):
        zustand = statuszeile_zustand()
        try:
            from clawdmeter import usage_from_statusline
            _payload, meta = usage_from_statusline()
        except Exception:
            meta = {}
        return {"state": zustand, "at": float(meta.get("at") or 0),
                "now": time.time()}

    def statusline_toggle(self, on):
        ok, zustand = statuszeile_einrichten(bool(on))
        self.settings["usage_notice_seen"] = True
        save_json(SETTINGS_FILE, self.settings)
        return {"ok": ok, "state": zustand}

    def keep_sessions_state(self):
        return keep_sessions_status()

    def keep_sessions_set(self, on):
        ok = set_keep_sessions(bool(on))
        self.settings["keep_sessions_decided"] = True
        self.settings["keep_sessions_notice"] = False
        save_json(SETTINGS_FILE, self.settings)
        r = keep_sessions_status()
        r["ok"] = ok
        return r

    def keep_sessions_notice_done(self):
        self.settings["keep_sessions_notice"] = False
        save_json(SETTINGS_FILE, self.settings)
        return True

    def usage_notice_done(self):
        self.settings["usage_notice_seen"] = True
        save_json(SETTINGS_FILE, self.settings)
        return True

    def limit_state(self):
        """Current state of the 5-hour limit for the settings page.

        Two sources, and the reported usage wins: it knows everything the
        transcript knows and everything below it as well - the difference
        between 40% and 100%. The transcript only knows "full" and not when
        that ends; a limit message from the day before yesterday looks just
        like one from a moment ago. It is only good as the sole source when
        there is no fresh report - status line not set up or Claude Code not
        used for a while.
        """
        now = time.time()
        meta = getattr(self, "_usage_meta", None) or {}
        pct = int(meta.get("pct") or 0)
        reset_at = float(meta.get("reset_at") or 0)
        stand_von = float(meta.get("at") or 0)

        if stand_von and (now - stand_von) < self._LIMIT_HEADER_TRUST_S:
            # A fresh report. It alone decides - also whether the limit is
            # full. Anything else would be a second opinion from something that
            # knows less. If the reset time has passed, only the window
            # changed: the percentage still holds, the next report brings the
            # new time.
            wreset = float(meta.get("wreset_at") or 0)
            wpct = int(meta.get("wpct") or 0)
            # "hit" belongs to the window that counts: without a 5-hour window
            # that's the weekly one.
            windows = str(meta.get("windows") or "sw")
            return {"pct": pct, "reset_at": reset_at if reset_at > now else 0,
                    "hit": (pct if "s" in windows else wpct) >= 100,
                    "wpct": wpct,
                    "wreset_at": wreset if wreset > now else 0,
                    "windows": windows,
                    "known": True, "now": now}

        # Nothing fresh. Read the file now - otherwise the display would depend
        # on whether the user turned on the limit messages, and with them off
        # nothing would ever show here.
        self._kick_usage_poll()

        # Until then: fall back to the transcript. If the buddy is running it
        # watches the situation anyway; if it's off, look ourselves - the
        # display must not depend on whether the buddy is on.
        hit, until = False, 0.0
        if self.buddy.is_alive():
            hit, until = getattr(self.buddy, "_pub_limit", (False, 0.0))
        else:
            try:
                st = _latest_jsonl_status(self._projects_dir())
                hit = bool(st.get("is_limit"))
                until = float(st.get("reset_at") or 0)
            except Exception:
                pass
        # A message whose reset time has passed describes a window that no
        # longer exists. Without a readable reset time it stays - then it's all
        # we have.
        if until and until <= now:
            hit = False
        reset_at = until if hit else 0.0
        # The weekly value only comes from the reported usage. Without a fresh
        # report it would be the same old value just discarded - so leave it
        # out; the interface then hides the tile.
        return {"pct": 100 if hit else 0, "reset_at": reset_at, "hit": hit,
                "wpct": 0, "wreset_at": 0,
                "known": bool(hit), "now": now}

    def clawdmeter_state(self):
        """State for the settings page."""
        on = bool(self.settings.get("clawdmeter"))
        addr = self.settings.get("clawdmeter_addr") or ""
        link = self._clawd_link()
        if link is None:
            return {"enabled": on, "available": False, "running": False,
                    "address": addr, "status": {}}
        return {"enabled": on, "available": True, "address": addr,
                "running": link.is_running(), "status": link.status()}

    def clawdmeter_devices(self, force=False):
        """Paired BLE devices for the picker."""
        try:
            import clawdmeter as cm
        except Exception:
            return {"ok": False, "devices": []}
        devices = cm.list_paired_devices(force=bool(force))
        auto = cm.discover_address(None)
        # With several matching boards the link may be on another one than
        # the first match - name the one it is actually using.
        link = getattr(self, "_clawdmeter", None)
        if not self.settings.get("clawdmeter_addr") and link is not None:
            try:
                in_use = (link.status() or {}).get("address")
                if in_use in cm.discover_candidates(None):
                    auto = in_use
            except Exception:
                pass
        return {"ok": True, "devices": devices, "auto": auto or ""}

    def clawdmeter_reconnect(self):
        """Reconnect now, without waiting out the next delay."""
        if not self.settings.get("clawdmeter"):
            return self.clawdmeter_state()
        link = self._clawd_link()
        if link is not None:
            try:
                link.reconnect()
            except Exception:
                pass
        return self.clawdmeter_state()

    def clawdmeter_pick(self, address):
        """Set the device (empty = search automatically again)."""
        self.settings["clawdmeter_addr"] = (address or "").strip().upper()
        save_json(SETTINGS_FILE, self.settings)
        link = self._clawd_link()
        # Rebuild the running connection so the choice takes effect at once.
        if link is not None and self.settings.get("clawdmeter"):
            link.stop()
            for _ in range(30):
                if not link.is_running():
                    break
                time.sleep(0.1)
            link.start()
        return self.clawdmeter_state()

    def clawdmeter_set(self, on):
        """Turn the link on/off."""
        on = bool(on)
        self.settings["clawdmeter"] = on
        save_json(SETTINGS_FILE, self.settings)
        link = self._clawd_link()
        if link is not None:
            link.start() if on else link.stop()
        return self.clawdmeter_state()

    def set_desktop_shortcut(self, on):
        """Create or remove the desktop shortcut and remember the choice."""
        ok = set_desktop_shortcut(bool(on))
        self.settings["desktop_shortcut"] = bool(on)
        save_json(SETTINGS_FILE, self.settings)
        return {"ok": ok, "enabled": desktop_shortcut_exists()}

    def set_autostart(self, on):
        """Set autostart in the Windows registry and save the setting."""
        ok = set_autostart(bool(on))
        self.settings["autostart"] = bool(on)
        save_json(SETTINGS_FILE, self.settings)
        return {"ok": ok, "enabled": bool(on)}

    def buddy_apply_tray(self, on):
        """Start/stop the tray icon when the toggle changes."""
        tray = getattr(self, "_tray", None)
        if not tray:
            return {"ok": False}
        try:
            if on:
                tray.start()
            else:
                tray.stop()
        except Exception:
            pass
        return {"ok": True}

    def buddy_real_quit(self):
        """Really quit the app (instead of hiding it in the tray)."""
        fn = getattr(self, "_real_quit", None)
        if fn:
            try:
                fn()
            except Exception:
                pass
        return {"ok": True}

    # -- Plugins --
    def plugins_state(self):
        return self._plugins().zustand()

    def plugin_set_enabled(self, plugin_id, an):
        self._plugins().set_enabled(str(plugin_id), bool(an))
        return self._plugins().zustand()

    def plugin_ui(self, plugin_id):
        mgr = self._plugins()
        return {"id": str(plugin_id), "js": mgr.ui_quelltext(str(plugin_id)),
                "i18n": mgr.ui_uebersetzung(str(plugin_id))}

    def plugin_store(self, force=False):
        mgr = self._plugins()
        if force:
            try:
                mgr.katalog(erzwingen=True)
            except Exception:
                pass
        return mgr.angebot()

    def plugin_install(self, plugin_id, version=""):
        return self._plugins().installieren(plugin_id, version)

    def plugin_remove(self, plugin_id):
        return self._plugins().entfernen(plugin_id)

    def plugin_call(self, plugin_id, method, args=None):
        return self._plugins().aufrufen(str(plugin_id), method, args)

    def _plugins(self):
        mgr = getattr(self, "_plugin_mgr", None)
        if mgr is None:
            mgr = PluginManager(self)
            self._plugin_mgr = mgr
            mgr.laden()
        return mgr

    def buddy_notify_view(self, view):
        """Called on a tab change in the UI. Stores the current view in the Api
        object (not persisted) - the buddy loop uses it to keep the buddy
        visible in the buddy tab and hide it otherwise while the Session
        Browser is in front.
        """
        self._current_view = str(view or "sessions")
        return {"ok": True}

    def buddy_preview_anim(self, name):
        """Show a given animation on the buddy for a moment.

        Only with the buddy running. It used to switch a buddy that was off
        on for good (saved in the settings) while the Buddy tab still showed
        it as off."""
        if not self.buddy.is_alive():
            return {"ok": False, "off": True}
        self.buddy.preview_anim(name, 3.5)
        return {"ok": True}

    def buddy_monitors(self):
        """All monitors with label/size for the picker."""
        return _win_enum_monitors()

    def buddy_anchor(self, anchor, monitor_idx=None):
        """Jump to a named anchor (tl,tc,tr,ml,c,mr,bl,bc,br) on a given
        monitor (or the current one if None).
        """
        bud = self.settings.setdefault("buddy", dict(DEFAULT_SETTINGS["buddy"]))
        if not bud.get("enabled"):
            bud["enabled"] = True
            save_json(SETTINGS_FILE, self.settings)
            self.buddy.start()
            time.sleep(0.4)
        scale = max(2, min(10, int(bud.get("size", 4))))
        # Account for the frame - the window is wider than the area.
        pad = _frame_pad(_resolved_frame_style(bud), scale)
        size_px = FLAECHE_W * scale + pad["l"] + pad["r"]
        mi = int(monitor_idx) if monitor_idx is not None else None
        nx, ny = _anchor_position(anchor, size_px, int(bud.get("x", 200)),
                                  int(bud.get("y", 200)), mi)
        self.buddy.jump_to(nx, ny)
        # Remember it optimistically right away (the buddy thread persists
        # again after the snap - may differ slightly, then the thread wins).
        bud["x"], bud["y"] = nx, ny
        save_json(SETTINGS_FILE, self.settings)
        return self.buddy_state()

    def buddy_place(self):
        """Positioning mode: minimise the main window, let the buddy pulse,
        wait for the first drop. Then bring the main window back.
        """
        bud = self.settings.setdefault("buddy", dict(DEFAULT_SETTINGS["buddy"]))
        was_off = not bud.get("enabled")
        if was_off:
            bud["enabled"] = True
            save_json(SETTINGS_FILE, self.settings)
            self.buddy.start()
            # short wait until the Tkinter thread is up
            for _ in range(30):
                if self.buddy.is_alive():
                    break
                time.sleep(0.1)

        # The window stays open - the grid overlay goes in front of it.
        self.buddy.place_mode(on_done=None)
        return {"ok": True}

    def buddy_preview(self, name):
        """Return a preview frame as a PNG data URL."""
        return self._buddy_preview_gif(name)

    def buddy_icon(self, name):
        """Like buddy_preview, but cropped to the figure and with a transparent
        margin - for small places like the heading.

        The sprites are 20x20, the figure takes only about 15x13 of that; the
        rest is black area. Put uncropped into a 32 px box that gives a small
        blob in a black square, which looks squashed because of the aspect
        ratio.
        """
        return _sprite_icon_png(BUDDY_ANIMS.get(name))

    def _buddy_preview_gif(self, name):
        """Build an 80x80 PNG data URL from the first frame of an animation.
        (For the picker in the buddy tab.)
        """
        anim = BUDDY_ANIMS.get(name)
        if not anim:
            return ""
        frame = anim["frames"][0]
        palette = anim["palette"]
        scale = 4
        # Building a PNG ourselves is overkill - instead we generate a BMP at
        # 4x scale and return it as a data URI.
        #
        # The same area as in the buddy window, otherwise the figure sits
        # differently in the preview than where it ends up later.
        w = FLAECHE_W * scale
        h = FLAECHE_H * scale
        # The sprite's own background area counts as "empty" - without that its
        # black stands out against the added margin and the tile gets a box.
        zellen = flaeche_zellen(frame, _hintergrund_index(frame))
        # 24-bit BMP, bottom-up.
        row_bytes = w * 3
        pad = (4 - row_bytes % 4) % 4
        pixels = bytearray()
        for row in range(FLAECHE_H - 1, -1, -1):
            for _ in range(scale):
                for col in range(FLAECHE_W):
                    idx = zellen[row * FLAECHE_W + col]
                    if idx is None:
                        r, g, b = 20, 16, 14   # dark app background
                    else:
                        hx = palette[idx] if idx < len(palette) else "#000000"
                        hx = hx.lstrip("#")
                        r = int(hx[0:2], 16); g = int(hx[2:4], 16); b = int(hx[4:6], 16)
                    for _ in range(scale):
                        pixels += bytes((b, g, r))
                pixels += bytes(pad)
        file_size = 54 + len(pixels)
        header = bytearray()
        header += b"BM"
        header += file_size.to_bytes(4, "little")
        header += b"\x00\x00\x00\x00"
        header += (54).to_bytes(4, "little")
        header += (40).to_bytes(4, "little")
        header += w.to_bytes(4, "little", signed=True)
        header += h.to_bytes(4, "little", signed=True)
        header += (1).to_bytes(2, "little")
        header += (24).to_bytes(2, "little")
        header += (0).to_bytes(4, "little")
        header += len(pixels).to_bytes(4, "little")
        header += (2835).to_bytes(4, "little")
        header += (2835).to_bytes(4, "little")
        header += (0).to_bytes(4, "little")
        header += (0).to_bytes(4, "little")
        raw = bytes(header) + bytes(pixels)
        return "data:image/bmp;base64," + base64.b64encode(raw).decode("ascii")

    @staticmethod
    def _ssl_ctx():
        # Real TLS verification (the updater downloads an executable, so TLS
        # must not be turned off). Prefers the Windows certificate store (also
        # works behind TLS inspection/firewalls), otherwise certifi. If
        # something already replaced ssl.SSLContext - pip-system-certs and
        # similar packages do that globally to hook in the Windows certificate
        # store - this is already done. Putting truststore on top a second time
        # goes round in circles when connecting and ends in a RecursionError,
        # and only on the request, not when creating it - so a try around it
        # doesn't help.
        if ssl.SSLContext.__module__ == "ssl":
            try:
                import truststore
                return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            except Exception:
                pass
        try:
            import certifi
            return ssl.create_default_context(cafile=certifi.where())
        except Exception:
            return ssl.create_default_context()

    def _remote_info(self, timeout=4, url=UPDATE_URL):
        req = urllib.request.Request(
            url, headers={"User-Agent": "ClaudeSessionBrowser"})
        with urllib.request.urlopen(req, timeout=timeout, context=self._ssl_ctx()) as r:
            return json.loads(r.read().decode("utf-8"))

    def consume_update_failed_marker(self):
        """Check whether the last update batch failed (file move didn't work).
        Delete the marker and return True so the UI can show a toast.
        """
        marker = os.path.join(tempfile.gettempdir(),
                              "csb_update_failed.marker")
        if os.path.isfile(marker):
            try:
                os.remove(marker)
            except OSError:
                pass
            return True
        return False

    def check_update(self):
        """Ask GitHub for a newer version. Tells a network error apart from
        "really up to date" so the UI can do the same.
        """
        frozen = bool(getattr(sys, "frozen", False))
        try:
            data = self._remote_info()
            test = back = False
            if self.settings.get("update_channel") == "beta":
                beta = self._beta_info()
                if beta and (_vtuple(beta.get("version", "0"))
                             > _vtuple(data.get("version", "0"))):
                    data, test = beta, True
            self._update_info = data
            latest = data.get("version", "0")
            avail = _vtuple(latest) > _vtuple(VERSION)
            # Test versions turned off while running one: offer the current
            # release as the way back, even though it sorts lower.
            if (not test and not avail and _is_test_build(VERSION)
                    and self.settings.get("update_channel") != "beta"
                    and _vtuple(latest) != _vtuple(VERSION)):
                avail = back = True
            return {"available": avail, "latest": latest, "current": VERSION,
                    "url": data.get("url", ""), "notes": _update_notes(data),
                    "frozen": frozen, "error": "", "test": test, "back": back}
        except Exception as e:
            # Return explicit error info so the UI can tell "network error"
            # from "up to date".
            return {"available": False, "current": VERSION, "frozen": frozen,
                    "error": type(e).__name__ + ": " + str(e)[:120]}

    def _beta_info(self):
        """The test-channel manifest, or None if it is missing or not usable.

        Stricter than version.json: the installer must come from this repo's
        releases and carry a SHA-256, otherwise the entry is ignored and the
        regular channel stays in charge.
        """
        try:
            data = self._remote_info(url=BETA_URL)
        except Exception:
            return None
        if not _beta_manifest_ok(data):
            return None
        return data

    def _install_via_installer(self, data, installer_url):
        """Installer-based update (v1.1.0+). Download Setup.exe, check SHA-256,
        start a silent install, then the new app from the default install path.
        The old runner path is not touched -- it stays as an orphan (harmless),
        the user can delete it by hand.
        """
        if getattr(self, "_installing", False):
            return {"ok": False, "error": t("Update läuft bereits.")}
        self._installing = True
        part = os.path.join(tempfile.gettempdir(),
                            "ClaudeSessionBrowser_setup.exe.part")
        win = self._win()

        def js(code):
            if win:
                try:
                    win.evaluate_js(code)
                except Exception:
                    pass

        try:
            import time
            setup = os.path.join(tempfile.gettempdir(),
                                 "ClaudeSessionBrowser_setup.exe")
            req = urllib.request.Request(
                installer_url, headers={"User-Agent": "ClaudeSessionBrowser"})
            with urllib.request.urlopen(
                    req, timeout=120, context=self._ssl_ctx()) as r, \
                    open(part, "wb") as f:
                total = int(r.headers.get("Content-Length") or 0)
                done = 0
                last = -1
                while True:
                    chunk = r.read(65536)
                    if not chunk:
                        break
                    f.write(chunk)
                    done += len(chunk)
                    if total:
                        p = int(done * 100 / total)
                        if p != last:
                            last = p
                            js("window.updateProgress&&updateProgress(%d)" % p)
            size = os.path.getsize(part)
            if (total and size != total) or size < 500_000:
                try: os.remove(part)
                except OSError: pass
                return {"ok": False,
                        "error": t("Installer-Download unvollständig.")}
            with open(part, "rb") as f:
                if f.read(2) != b"MZ":
                    os.remove(part)
                    return {"ok": False,
                            "error": t("Heruntergeladener Installer ist keine gültige .exe.")}
            # SHA-256 check (installer_sha256 preferred, fallback sha256)
            import hashlib
            expected = str(data.get("installer_sha256")
                           or data.get("sha256") or "").strip().lower()
            if expected:
                if not re.fullmatch(r"[0-9a-f]{64}", expected):
                    try: os.remove(part)
                    except OSError: pass
                    return {"ok": False,
                            "error": t("Ungültiger SHA-256 im Server-Manifest.")}
                h = hashlib.sha256()
                with open(part, "rb") as f:
                    for chunk in iter(lambda: f.read(65536), b""):
                        h.update(chunk)
                if h.hexdigest() != expected:
                    try: os.remove(part)
                    except OSError: pass
                    return {"ok": False,
                            "error": t("Integritäts-Prüfung fehlgeschlagen "
                                       "(SHA-256). Update abgebrochen.")}
            if os.path.exists(setup):
                try: os.remove(setup)
                except OSError: pass
            os.replace(part, setup)

            # Updater path: next to the current exe or in the install folder
            lad = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
            install_dir = os.path.join(lad, "Programs", "ClaudeSessionBrowser")

            # Look for the updater: first next to the current exe, then in the
            # install folder
            updater = None
            if getattr(sys, "frozen", False):
                updater = os.path.join(os.path.dirname(sys.executable),
                                       "csb_updater.exe")
            if not updater or not os.path.exists(updater):
                updater = os.path.join(install_dir, "csb_updater.exe")

            js("window.downloadDone&&downloadDone()")

            if os.path.exists(updater):
                # New way: start the updater, it does everything
                time.sleep(0.5)
                DETACHED = 0x00000008 | 0x00000200
                subprocess.Popen([updater, "--install", setup],
                                 creationflags=DETACHED, close_fds=True)
                time.sleep(0.5)
                self._quit_for_update(win)
            else:
                # Fallback: batch (for old installations without the updater)
                bat = os.path.join(tempfile.gettempdir(), "csb_installer.bat")
                with open(bat, "w", encoding="utf-8") as f:
                    f.write(
                        "@echo off\r\n"
                        'set "SETUP=' + setup + '"\r\n'
                        "ping -n 6 127.0.0.1 >nul\r\n"
                        '"%SETUP%" /VERYSILENT /SUPPRESSMSGBOXES /NORESTART /NOCANCEL\r\n'
                        'del "%SETUP%" >nul 2>&1\r\n'
                        'del "%~f0"\r\n'
                    )
                time.sleep(2.6)
                NOWIN = 0x08000000 | 0x00000200
                subprocess.Popen(["cmd", "/c", bat], creationflags=NOWIN)
                self._quit_for_update(win)
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}
        finally:
            self._installing = False
            try:
                if os.path.exists(part):
                    os.remove(part)
            except OSError:
                pass

    def _quit_for_update(self, win):
        """End the app for an update - for real.

        Closing the window normally only hides it in the tray (when "keep
        running in the background" is on), so the old version kept running
        next to the new one. Take the same way out as "Quit completely"."""
        fn = getattr(self, "_real_quit", None)
        if fn:
            try:
                fn()
                return
            except Exception:
                pass
        if win:
            try:
                win.destroy()
            except Exception:
                pass

    def install_update(self):
        """Download the new version and update. Two ways:

        1) If version.json has an installer_url field: download the installer
           and run it in silent mode (v1.1.0+, the clean approach).
        2) Otherwise: the old onefile replace logic (backward compatibility
           for 1.0.x server manifests in case they are published without
           installer_url).

        Settings/data in ~/.claude stay untouched either way.
        """
        try:
            data = getattr(self, "_update_info", None) or self._remote_info()
        except Exception:
            return {"ok": False, "error": t("Keine Verbindung zum Update-Server. Prüfe die Internetverbindung.")}
        page = data.get("url") or \
            "https://github.com/juppeee/claude-session-browser/releases/latest"
        installer_url = data.get("installer_url") or ""
        exe_url = data.get("exe_url") or ""

        # In development mode (.py, no .exe): just open the release page
        if not getattr(sys, "frozen", False):
            webbrowser.open(page)
            return {"ok": False, "reason": "dev", "opened": True}

        # Way 1: installer update
        if installer_url:
            return self._install_via_installer(data, installer_url)

        # Way 2: onefile replace (legacy)
        if not exe_url:
            webbrowser.open(page)
            return {"ok": False, "reason": "no_exe_url", "opened": True}

        if getattr(self, "_installing", False):
            return {"ok": False, "error": t("Update läuft bereits.")}
        self._installing = True

        win = self._win()

        def js(code):
            if win:
                try:
                    win.evaluate_js(code)
                except Exception:
                    pass

        part = os.path.join(tempfile.gettempdir(), "ClaudeSessionBrowser_update.exe.part")
        try:
            import time
            cur = sys.executable
            target_dir = os.path.dirname(cur) or "."
            # Download first into a .part file in an ALWAYS writable temp
            # folder; only rename to the final .new after the full check.
            new = os.path.join(tempfile.gettempdir(), "ClaudeSessionBrowser_update.exe")
            part = new + ".part"
            req = urllib.request.Request(
                exe_url, headers={"User-Agent": "ClaudeSessionBrowser"})
            with urllib.request.urlopen(req, timeout=120, context=self._ssl_ctx()) as r, \
                    open(part, "wb") as f:
                total = int(r.headers.get("Content-Length") or 0)
                done = 0
                last = -1
                while True:
                    chunk = r.read(65536)
                    if not chunk:
                        break
                    f.write(chunk)
                    done += len(chunk)
                    if total:
                        p = int(done * 100 / total)
                        if p != last:
                            last = p
                            js("window.updateProgress&&updateProgress(%d)" % p)

            # Check completeness: the downloaded size must match exactly,
            # otherwise a broken .exe would be swapped in -> "Failed to load
            # Python DLL".
            size = os.path.getsize(part)
            if (total and size != total) or size < 2_000_000:
                try:
                    os.remove(part)
                except OSError:
                    pass
                return {"ok": False,
                        "error": t("Download unvollständig – bitte erneut versuchen.")}
            # Check the MZ header (valid .exe?)
            with open(part, "rb") as f:
                if f.read(2) != b"MZ":
                    os.remove(part)
                    return {"ok": False, "error": t("Heruntergeladene Datei ist keine gültige .exe.")}

            # Integrity check via SHA-256 if given in version.json. The field
            # is optional (older version.json without sha256 pass without a
            # check - backward compatibility) but if given it MUST match.
            import hashlib
            expected = str(data.get("sha256") or "").strip().lower()
            if expected:
                if not re.fullmatch(r"[0-9a-f]{64}", expected):
                    try: os.remove(part)
                    except OSError: pass
                    return {"ok": False,
                            "error": t("Ungültiger SHA-256 im Server-Manifest.")}
                h = hashlib.sha256()
                with open(part, "rb") as f:
                    for chunk in iter(lambda: f.read(65536), b""):
                        h.update(chunk)
                actual = h.hexdigest()
                if actual != expected:
                    try: os.remove(part)
                    except OSError: pass
                    return {"ok": False,
                            "error": t("Integritäts-Prüfung fehlgeschlagen "
                                       "(SHA-256 stimmt nicht). Update abgebrochen.")}

            if os.path.exists(new):
                os.remove(new)
            os.replace(part, new)   # atomic

            # Is the target folder writable? (C:\ etc. need admin)
            writable = True
            try:
                _t = os.path.join(target_dir, ".csb_write_test")
                with open(_t, "w") as _f:
                    _f.write("x")
                os.remove(_t)
            except OSError:
                writable = False

            # Batch: waits until the running .exe is free, swaps it, restarts.
            # Runs fully invisible (CREATE_NO_WINDOW) -> no ping window. Gives
            # up after ~60 attempts and starts the app again anyway (no endless
            # ghost process). Relaunch via explorer.exe -> runs as the normal
            # user (even if the swap ran elevated).
            bat = os.path.join(tempfile.gettempdir(), "csb_update.bat")
            marker = os.path.join(tempfile.gettempdir(),
                                  "csb_update_failed.marker")
            with open(bat, "w", encoding="utf-8") as f:
                f.write(
                    "@echo off\r\n"
                    'set "CUR=' + cur + '"\r\n'
                    'set "NEW=' + new + '"\r\n'
                    'set "FAIL=' + marker + '"\r\n'
                    'if exist "%FAIL%" del "%FAIL%"\r\n'
                    "set /a n=0\r\n"
                    ":wait\r\n"
                    "ping -n 2 127.0.0.1 >nul\r\n"
                    'move /y "%NEW%" "%CUR%" >nul 2>&1\r\n'
                    'if not exist "%NEW%" goto done\r\n'
                    "set /a n+=1\r\n"
                    "if %n% lss 60 goto wait\r\n"
                    "rem Move gescheitert – Fehler-Marker schreiben\r\n"
                    'echo swap failed > "%FAIL%"\r\n'
                    ":done\r\n"
                    "ping -n 2 127.0.0.1 >nul\r\n"
                    'explorer.exe "%CUR%"\r\n'
                    'del "%~f0"\r\n'
                )

            js("window.downloadDone&&downloadDone()")
            time.sleep(2.6)        # let the "Ready!" animation play

            NOWIN = 0x08000000 | 0x00000200  # CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
            if writable:
                subprocess.Popen(["cmd", "/c", bat], creationflags=NOWIN)
            else:
                # Protected location -> swap with admin rights (one UAC
                # prompt), invisible
                ps = ("Start-Process -FilePath cmd.exe "
                      "-ArgumentList '/c','\"%s\"' -Verb RunAs -WindowStyle Hidden" % bat)
                subprocess.Popen(["powershell", "-NoProfile", "-WindowStyle", "Hidden",
                                  "-Command", ps], creationflags=NOWIN)
            # Quitting unlocks the .exe -> the batch swaps it and restarts
            self._quit_for_update(win)
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}
        finally:
            self._installing = False
            try:
                if os.path.exists(part):
                    os.remove(part)   # clean up the partial download
            except OSError:
                pass

    def open_url(self, url):
        try:
            webbrowser.open(url)
        except Exception:
            pass

    def set_titlebar_dark(self, dark):
        """Title bar in the app's palette, not only Windows' mode: with the
        light background on a dark Windows (or the other way round) the bar
        above the window did not match the window."""
        hwnd = _own_window_hwnd()
        if not hwnd:
            return False
        try:
            val = ctypes.c_int(1 if dark else 0)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                ctypes.c_void_p(hwnd), 20, ctypes.byref(val), 4)   # DWMWA_USE_IMMERSIVE_DARK_MODE
            # Make Windows draw the frame again now, not at the next activation.
            ctypes.windll.user32.SetWindowPos(
                hwnd, 0, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0004 | 0x0010 | 0x0020)
            return True
        except Exception:
            return False

    def toggle_fullscreen(self):
        win = self._win()
        if win:
            win.toggle_fullscreen()

    def minimize(self):
        win = self._win()
        if win:
            win.minimize()

    def close(self):
        win = self._win()
        if win:
            win.destroy()


# --------------------------------------------------------------------------- #
#  HTML / CSS / JS
# --------------------------------------------------------------------------- #
def logo_data_uri():
    try:
        with open(_resource("logo.png"), "rb") as fh:
            return "data:image/png;base64," + base64.b64encode(fh.read()).decode("ascii")
    except OSError:
        return ""


def build_html():
    return (HTML_TEMPLATE
            .replace("__LOGO__", logo_data_uri())
            .replace("__I18N__", i18n.js_payload()))


HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="de">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
  :root{
    /* Design tokens: one type scale, one set of radii, two durations.
       Colours below are set again from the chosen base tone in JS. */
    --text-s:11.5px; --text-m:13.5px; --text-l:15.5px; --text-xl:24px;
    --r-s:6px; --r-m:10px; --r-l:14px; --r-pill:999px;
    --dur-fast:.12s; --dur:.2s;
    --bg:#14100e; --surface:#1f1814; --surface2:#2b211b; --row:#191412;
    --row-alt:#1e1814; --border:#2d231d; --fg:#f3ece7; --muted:#9a8c83;
    --ring:rgba(255,255,255,.6); --ring-strong:#fff; --scheme:dark; --on-accent:#fff;
    /* Status text colours; the light palette swaps in darker ones. */
    --ok-text:#5fe0a6; --err-text:#ff8f8f; --warn-text:#ffb454;
    --accent:#ec7456; --accent2:#f5926f; --accent-text:#f5926f; --accent-icon:#ec7456; --select:#4a3327;
  }
  *{box-sizing:border-box; margin:0; padding:0}
  html,body{height:100%}
  body{
    font-family:"Segoe UI",system-ui,sans-serif; color:var(--fg);
    background:var(--bg); overflow:hidden; user-select:none;
    font-size:var(--text-m); color-scheme:var(--scheme);   /* native controls (dropdown etc.) follow the palette */
  }
  .app{display:flex; flex-direction:column; height:100%; container:app / size}

  /* ---- Titelleiste ---- */
  .titlebar{
    height:44px; display:flex; align-items:center; gap:10px; padding:0 6px 0 12px;
    background:linear-gradient(90deg,#1a130f,#1f1714);
    border-bottom:1px solid var(--border); flex:none;
  }
  .titlebar .logo{width:26px; height:26px; flex:none}
  .l-spin{transform-origin:512px 512px; animation:l-spin 28s linear infinite}
  .l-pulse{transform-origin:512px 512px; animation:l-pulse 4s ease-in-out infinite}
  @keyframes l-spin{from{transform:rotate(0)}to{transform:rotate(360deg)}}
  @keyframes l-pulse{0%,100%{transform:scale(1)}50%{transform:scale(1.04)}}
  /* Windows "Animation effects" off: no spinning, pulsing or confetti. The
     animations still end in their final state (a drawn check mark stays). */
  @media (prefers-reduced-motion: reduce){
    *, *::before, *::after{animation-duration:.01ms !important; animation-iteration-count:1 !important;
      transition-duration:.01ms !important; scroll-behavior:auto !important}
  }
  .titlewrap{display:flex; align-items:center; gap:13px}
  .hlogo{width:34px; height:34px; flex:none}
  /* Header icon: the same for all tabs, filled by kopfSymbole() */
  .kopfsymbol{display:inline-flex; align-items:center; justify-content:center; color:var(--accent-icon)}
  /* Recurring small things as a class - inline, the same number otherwise
     spreads over half the page and drifts apart. */
  .num-input{width:74px; text-align:right}
  .cmd-input{max-width:260px}
  .inline-row{display:flex; gap:6px; align-items:center}
  .btn.abstand{margin-top:12px}
  .btn.abstand-klein{margin-top:6px}
  .card > .lbl{color:var(--fg); font-weight:600}
  .lbl.abstand{margin-top:16px}
  .field.abstand-oben{margin-top:14px}
  /* Disabled move buttons (first/last column) fade out instead of looking
     almost like the active ones. */
  .btn.colmove:disabled{opacity:.25}
  .sub.abstand-klein{margin-top:10px; margin-bottom:6px}
  details.mehr{margin-top:4px}
  details.mehr>summary{cursor:pointer; font-size:var(--text-m); color:var(--muted); list-style:none}
  details.mehr>summary::-webkit-details-marker{display:none}
  details.mehr>summary::before{content:"▸"; display:inline-block; width:1em; transition:transform var(--dur-fast)}
  details.mehr[open]>summary::before{content:"▾"}
  details.mehr>summary:hover{color:var(--fg)}
  .titlebar .tt{font-weight:600; font-size:var(--text-m); color:var(--muted); letter-spacing:.3px}
  .drag{flex:1; height:100%}
  .winbtns{display:flex; gap:2px}
  .winbtn{
    width:42px; height:30px; border:none; background:transparent; color:var(--muted);
    border-radius:var(--r-m); cursor:pointer; font-size:var(--text-m); display:grid; place-items:center;
  }
  .winbtn:hover{background:var(--surface2); color:var(--fg)}
  .winbtn.close:hover{background:#e54b58; color:#fff}

  /* ---- Tabs ---- */
  .tabs{display:flex; gap:4px; padding:10px 18px 0; background:var(--bg); flex:none}
  .tab{
    padding:9px 18px; font-weight:600; color:var(--muted); cursor:pointer;
    border-radius:var(--r-m) 9px 0 0; position:relative; font-size:var(--text-m);
  }
  .tab:hover{color:var(--fg)}
  .tab.active{color:var(--fg)}
  /* A second topic inside one card, quieter than a card of its own. */
  .cardsub{margin:16px 0 2px; padding-top:12px; border-top:1px solid var(--border);
    color:var(--muted); font-size:var(--text-s)}
  .tbody:focus-visible{outline:2px solid var(--accent-icon); outline-offset:-2px}
  .toggle:focus-visible, .iconbtn:focus-visible, .btn:focus-visible, .tab:focus-visible{outline:2px solid var(--accent-icon); outline-offset:2px}
  .tabdot{display:inline-block; width:7px; height:7px; border-radius:50%;
    background:var(--accent-icon); margin-left:7px; vertical-align:middle}
  .tab.active::after{
    content:""; position:absolute; left:14px; right:14px; bottom:-1px; height:2.5px;
    background:var(--accent-icon); border-radius:3px;
  }

  .updatebar{display:none; align-items:center; gap:11px; margin:4px 18px 0; padding:10px 14px;
    background:color-mix(in srgb, var(--accent) 13%, transparent);
    border:1px solid var(--accent); border-radius:var(--r-m); color:var(--accent-text)}
  .updatebar.show{display:flex}
  .updatebar .utext{font-weight:700; color:var(--fg)}
  .updatebar .unotes{color:var(--muted); font-size:var(--text-m); flex:1; overflow:hidden; text-overflow:ellipsis; white-space:nowrap}
  #upd-notes{color:var(--fg); font-size:var(--text-m); line-height:1.65; margin-bottom:12px;
    max-height:260px; overflow:auto; white-space:pre-wrap; background:var(--bg);
    border:1px solid var(--border); border-radius:var(--r-m); padding:12px 14px}
  .upd-keep{color:var(--muted); font-size:var(--text-s); margin-bottom:16px; display:flex; gap:7px; align-items:center}

  /* ---- Update-Animation ---- */
  #upd-progress{display:none; text-align:center; padding:4px 4px 6px}
  #upd-pop.installing #upd-info{display:none}
  #upd-pop.installing #upd-progress{display:block}
  .inst-stage{height:128px; display:grid; place-items:center; position:relative}
  .inst-logo{width:104px; height:104px; animation:l-spin 2.6s linear infinite;
    transition:opacity .35s, transform .45s}
  .inst-check{width:104px; height:104px; position:absolute; opacity:0; transform:scale(.4)}
  .inst-check circle{fill:none; stroke:var(--accent2); stroke-width:3;
    stroke-dasharray:145; stroke-dashoffset:145}
  .inst-check path{fill:none; stroke:#fff; stroke-width:4.5; stroke-linecap:round;
    stroke-linejoin:round; stroke-dasharray:40; stroke-dashoffset:40}
  #upd-pop.ready .inst-logo{opacity:0; transform:scale(.3)}
  #upd-pop.ready .inst-check{opacity:1; transform:scale(1);
    transition:opacity var(--dur), transform .55s cubic-bezier(.2,1.5,.4,1)}
  #upd-pop.ready .inst-check circle{animation:draw-c .5s ease forwards}
  #upd-pop.ready .inst-check path{animation:draw-p .4s .35s ease forwards}
  @keyframes draw-c{to{stroke-dashoffset:0}}
  @keyframes draw-p{to{stroke-dashoffset:0}}

  .bar{height:12px; background:var(--bg); border:1px solid var(--border); border-radius:var(--r-pill);
    overflow:hidden; margin:16px 0 9px; position:relative}
  .bar-fill{height:100%; width:0%; border-radius:var(--r-pill);
    background:linear-gradient(90deg,var(--accent),var(--accent2));
    box-shadow:0 0 14px var(--accent); transition:width var(--dur) ease}
  .bar-shine{position:absolute; inset:0; border-radius:var(--r-pill);
    background:linear-gradient(90deg,transparent,rgba(255,255,255,.4),transparent);
    background-size:40% 100%; background-repeat:no-repeat; animation:shine 1.1s linear infinite}
  #upd-pop.ready .bar-shine{display:none}
  @keyframes shine{from{background-position:-45% 0}to{background-position:145% 0}}
  .inst-state{font-weight:700; font-size:var(--text-l); margin-top:6px}
  #upd-pop.ready .inst-state{color:var(--accent-text)}
  .inst-pct{color:var(--muted); font-size:var(--text-m); font-variant-numeric:tabular-nums; margin-top:3px}
  #upd-pop.ready .inst-pct{opacity:0}

  .confetti{position:absolute; inset:0; pointer-events:none; overflow:visible}
  .confetti i{position:absolute; left:50%; top:46%; width:9px; height:9px; border-radius:2px; opacity:0}
  #upd-pop.ready .confetti i{animation:cfetti .95s ease-out forwards}
  @keyframes cfetti{0%{opacity:1; transform:translate(-50%,-50%) scale(1) rotate(0)}
    100%{opacity:0; transform:translate(calc(-50% + var(--dx)),calc(-50% + var(--dy))) scale(.3) rotate(220deg)}}

  .view{flex:1; overflow:hidden; display:none; flex-direction:column; padding:14px 18px 16px}
  .view.active{display:flex}

  /* ---- Header ---- */
  .head{display:flex; align-items:center; justify-content:space-between; margin:6px 2px 12px}
  .head h1{font-size:var(--text-xl); font-weight:700; letter-spacing:-.5px}
  /* Every page title is the plain name of its tab ("Claude Sessions" and
     "Your Claude Buddy" were two-toned, the others were not). */
  .count{color:var(--muted); font-size:var(--text-m)}

  /* ---- Suchzeile ---- */
  .searchbar{display:flex; gap:10px; margin-bottom:12px}
  .search{
    flex:1; display:flex; align-items:center; gap:9px; background:var(--surface);
    border:1px solid var(--border); border-radius:var(--r-m); padding:0 14px; height:42px;
    transition:border-color var(--dur-fast), box-shadow var(--dur-fast);
  }
  .search:focus-within{border-color:var(--accent);
    box-shadow:0 0 0 3px color-mix(in srgb, var(--accent) 20%, transparent)}
  .search svg{flex:none; color:var(--muted)}
  .search input{
    flex:1; background:transparent; border:none; outline:none; color:var(--fg);
    font-size:var(--text-m); font-family:inherit;
  }
  .btn{
    display:inline-flex; align-items:center; gap:8px; height:42px; padding:0 16px;
    border:none; border-radius:var(--r-m); background:var(--surface); color:var(--fg);
    font-family:inherit; font-size:var(--text-m); font-weight:600; cursor:pointer;
    border:1px solid var(--border); transition:background var(--dur-fast), transform var(--dur-fast);
  }
  .btn:hover{background:var(--surface2)}
  .btn:active{transform:translateY(1px)}
  .btn[disabled]{opacity:.4; cursor:default; pointer-events:none}
  .btn.accent{background:var(--accent); border-color:transparent; color:var(--on-accent)}
  .btn.accent:hover{background:var(--accent2)}
  .btn svg{flex:none}
  .btn.mini{height:30px; padding:0 10px; font-size:var(--text-s); border-radius:var(--r-m)}
  .cell.mono{font-family:Consolas,monospace; font-size:var(--text-s)}

  /* ---- Table ---- */
  .table{
    flex:1; min-height:140px; display:flex; flex-direction:column; background:var(--row);
    border:1px solid var(--border); border-radius:var(--r-l); overflow:hidden;
  }
  .thead{
    /* Same inner width as the rows: list padding 5 + row padding 6 on both
       sides, plus the 11 px scrollbar on the right. */
    display:grid; grid-template-columns:var(--cols); gap:0; padding:0 22px 0 11px;
    background:var(--bg); border-bottom:1px solid var(--border); flex:none;
  }
  .th{
    padding:13px 12px; font-size:var(--text-s); font-weight:700; color:var(--muted);
    text-transform:uppercase; letter-spacing:.6px; cursor:pointer; white-space:nowrap;
    display:flex; align-items:center; gap:5px; min-width:0; overflow:hidden;
  }
  .th:hover{color:var(--fg)}
  .th{position:relative}
  .th:focus-visible{outline:2px solid var(--accent-icon); outline-offset:-2px; border-radius:var(--r-s)}
  /* Handle for dragging the column width, at the right edge of each header cell */
  .colgrip{position:absolute; top:0; right:0; width:9px; height:100%; cursor:col-resize; z-index:2}
  .colgrip::after{content:""; position:absolute; top:28%; bottom:28%; right:3px; width:2px;
    border-radius:1px; background:var(--muted); opacity:0; transition:opacity var(--dur-fast)}
  .th:hover .colgrip::after, .colgrip.active::after{opacity:.7}
  .colw-tip{position:fixed; z-index:9999; padding:3px 8px; border-radius:var(--r-s); background:var(--bg);
    border:1px solid var(--border); font-size:var(--text-s); color:var(--fg); pointer-events:none;
    font-variant-numeric:tabular-nums}
  body.col-resizing, body.col-resizing *{cursor:col-resize !important; user-select:none}
  .th.num{justify-content:flex-start}
  .th .arr{font-size:var(--text-s); opacity:.9}
  .tbody{flex:1; overflow-y:auto; scrollbar-gutter:stable; padding:5px}
  .row{
    display:grid; grid-template-columns:var(--cols); align-items:center;
    padding:0 6px; border-radius:var(--r-m); cursor:default; position:relative;
    transition:background var(--dur-fast);
  }
  .row .cell{padding:11px 12px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap}
  .row .title{font-weight:600}
  .row .dim{color:var(--muted); font-size:var(--text-m)}
  .row .ic{display:inline-flex; align-items:center; gap:7px}
  .row .ic svg{flex:none; opacity:.65}
  .row:nth-child(even){background:var(--row-alt)}
  .row:hover{background:var(--surface)}
  /* Selection: light ring + a little lift -> stands out on any row colour.
     The ring used to be near-white at 2 px with a deep shadow, the loudest
     thing on the screen; now it marks the row without shouting. */
  .row.sel{background:var(--select); z-index:2;
    box-shadow:inset 0 0 0 1.5px var(--ring), 0 3px 12px rgba(0,0,0,.35)}
  .row.sel .title{font-weight:700}
  .row mark{background:color-mix(in srgb, var(--accent) 38%, transparent); color:inherit;
    border-radius:3px; padding:0 1px}
  .row.colored{margin:1px 0}
  .row.colored .dim{color:inherit; opacity:.85}
  .row.colored .ic svg{opacity:.8}

  .empty{flex:1; display:grid; place-items:center; color:var(--muted); text-align:center; padding:30px}
  .empty .big{font-size:var(--text-l); color:var(--fg); margin-bottom:8px; font-weight:600}

  /* ---- Main area: table on the left, panel on the right (only with a selection) ---- */
  .main{flex:1; display:flex; gap:14px; min-height:0}
  .side{width:320px; flex:none; display:flex; flex-direction:column; gap:12px; min-height:0}
  /* In a small window the panel gives the titles some room back. */
  @media (max-width:1000px){ .side{width:270px} }
  .main:not(.show-side) .side{display:none}
  .main.show-side .side{animation:slidein .22s ease}
  @keyframes slidein{from{opacity:0; transform:translateX(22px)} to{opacity:1; transform:none}}
  /* Very narrow (small window with large text; a container query, because
     the text size zooms the page and media queries don't see that): the
     table gets the full width and the panel becomes a bar below it - the main action and the
     three small ones in one row; the details are in the row's tooltip and
     the right-click menu. */
  #view-sessions{container-type:inline-size}
  @container (max-width:760px){
    .main.show-side{flex-direction:column; gap:10px}
    .main.show-side .side{width:auto; animation:none}
    .main.show-side .table{flex:1 1 0; min-height:80px}
    .main .side .detail{display:none}
    .main .side .actions{flex-direction:row; align-items:stretch}
    .main .side .actions .btn{width:auto; flex:1; height:auto}
    .main .side .iconrow{flex:none}
    .main .side .iconbtn{padding:6px 12px}
  }

  /* ---- Detail + actions (right panel) ---- */
  /* This used to be a single monospace field with pre-wrap: the ID wrapped
     over two lines, the first question sat below it as a block of text, and
     everything had the same weight. Now real rows with labels, body text in
     the normal face and the ID small at the bottom - it is rarely interesting
     but took the most space. */
  /* As tall as its content, with the actions right below it: stretched to
     the full height, two thirds of the panel were empty and the buttons sat
     far away at the bottom. */
  .detail{
    flex:0 1 auto; min-height:90px; background:var(--surface); border:1px solid var(--border);
    border-radius:var(--r-m); padding:14px 15px 12px; font-size:var(--text-m);
    color:var(--muted); overflow:auto; line-height:1.5; user-select:text;
    display:flex; flex-direction:column; gap:11px;
  }
  .detail .dt-empty{margin:auto; text-align:center; padding:0 10px}
  .dt-head{color:var(--fg); font-size:var(--text-m); font-weight:700; line-height:1.35;
    word-break:break-word}
  .dt-rows{display:grid; grid-template-columns:auto minmax(0,1fr); gap:5px 12px}
  .dt-rows .k{color:var(--muted); font-size:var(--text-s); letter-spacing:.02em;
    padding-top:1px}
  /* Values wrap in the narrow panel; only the shortened ID stays on one line. */
  .dt-rows .v{color:var(--fg); overflow-wrap:anywhere}
  .dt-rows .v.id{overflow:hidden; text-overflow:ellipsis; white-space:nowrap}
  /* The folder may take a second line: cut off, the part that tells
     projects apart (the end) was the part missing. */
  .dt-rows .v.path{font-family:Consolas,monospace; font-size:var(--text-s);
    white-space:normal; overflow-wrap:anywhere}
  /* The line clamp sits on the inner element, not on the flex child:
     -webkit-box as a direct flex child stretches, and then the border line
     runs through half the panel. */
  .dt-quote{border-left:2px solid var(--border); padding-left:10px; flex:none}
  .dt-quote .k{display:block; color:var(--muted); font-size:var(--text-s); margin-bottom:3px}
  .dt-quote .t{
    color:var(--fg); line-height:1.55; display:-webkit-box; -webkit-line-clamp:6;
    -webkit-box-orient:vertical; overflow:hidden;
  }
  /* ID as a normal row, shortened. A copy button of its own would be
     duplicate: the "ID" button is right below in the action row. */
  .dt-rows .v.id{font-family:Consolas,monospace; font-size:var(--text-s); color:var(--muted)}
  .actions{display:flex; flex-direction:column; gap:9px; flex:none}
  .actions .btn{width:100%; justify-content:center}
  .actions .hint{color:var(--muted); font-size:var(--text-s); text-align:center; margin-top:2px}
  /* Secondary actions side by side instead of stacked. */
  .iconrow{display:flex; gap:6px}
  .iconbtn{flex:1; display:flex; flex-direction:column; align-items:center; gap:4px;
    background:var(--surface2); border:1px solid var(--border); color:var(--fg);
    border-radius:var(--r-m); padding:9px 4px 7px; cursor:pointer; font-family:inherit;
    font-size:var(--text-s); letter-spacing:.02em; transition:border-color var(--dur-fast), background var(--dur-fast)}
  .iconbtn svg{width:17px; height:17px}
  .iconbtn:hover:not(:disabled){border-color:var(--accent); background:var(--bg)}
  .iconbtn:disabled{opacity:.4; cursor:default}

  /* Footer with the keyboard shortcuts - on every tab, with the matching
     content. It sits outside the views so it doesn't jump when switching. */
  .shortcutbar{display:flex; gap:16px; flex-wrap:wrap; align-items:center;
    padding:8px 18px 10px; border-top:1px solid var(--border);
    color:var(--muted); font-size:var(--text-s)}
  /* Smallest window with large text: the shortcuts make room, otherwise they
     covered the button that opens the session. */
  @container app (max-height:400px){ .shortcutbar{display:none} }
  .shortcutbar b{color:var(--fg); font-weight:600}
  .shortcutbar kbd{background:var(--surface2); border:1px solid var(--border);
    border-bottom-width:2px; border-radius:var(--r-s); padding:1px 5px; margin-right:5px;
    font-family:Consolas,monospace; font-size:var(--text-s); color:var(--fg)}

  /* ---- Settings ---- */
  .settings{overflow-y:auto; flex:1; padding-right:6px}
  /* On wide screens the cards stretched to 1900 px and a switch sat a metre
     away from its label: the pages other than the session list keep a
     readable width and sit in the middle. */
  .view:not(#view-sessions){width:100%; max-width:1100px; margin-inline:auto}
  .card{
    background:var(--surface); border:1px solid var(--border); border-radius:var(--r-l);
    padding:18px 20px; margin-bottom:14px;
  }
  .card h2{font-size:var(--text-l); margin-bottom:4px; display:flex; align-items:center; gap:10px}
  /* Icon chip in the card heading. Gives each card a silhouette of its own -
     before, there were twelve identical boxes one below the other and you had
     to read every heading to find your way. */
  .card h2 .ci{
    flex:0 0 auto; width:28px; height:28px; border-radius:var(--r-m);
    display:grid; place-items:center;
    background:var(--bg); border:1px solid var(--border); color:var(--accent-icon);
  }
  .card h2 .ci svg{width:16px; height:16px; display:block}
  /* Section band: breaks the chain of cards into named groups. */
  .secthead{
    font-size:var(--text-s); font-weight:700; letter-spacing:.09em; text-transform:uppercase;
    color:var(--muted); margin:22px 2px 10px; display:flex; align-items:center; gap:10px;
  }
  .secthead:first-child{margin-top:2px}
  /* Jump bar: the settings have grown to five groups and well over one screen
     height. scroll-margin-top keeps the heading jumped to from sticking to
     the top edge. */
  .secthead{scroll-margin-top:8px}
  .jumpbar{display:flex; gap:6px; flex-wrap:wrap; margin:0 0 12px; padding-bottom:11px;
    border-bottom:1px solid var(--border)}
  .jumpbar button{background:transparent; border:1px solid transparent; color:var(--muted);
    font-family:inherit; font-size:var(--text-s); font-weight:600; letter-spacing:.03em;
    padding:5px 11px; border-radius:var(--r-m); cursor:pointer; transition:color var(--dur-fast), background var(--dur-fast)}
  .jumpbar button:hover{color:var(--fg); background:var(--surface2)}
  .jumpbar button.active{color:var(--fg); background:var(--surface2);
    border-color:color-mix(in srgb, var(--accent) 45%, transparent)}
  .secthead::after{content:""; flex:1; height:1px; background:var(--border)}
  .card .sub{color:var(--muted); font-size:var(--text-m); margin-bottom:14px}
  /* all input fields in cards dark (no white default field) */
  .card input[type=text], .card input[type=number]{
    background:var(--bg); border:1px solid var(--border); color:var(--fg);
    border-radius:var(--r-m); padding:9px 12px; font-family:inherit; font-size:var(--text-m); outline:none}
  .card input[type=text]:focus, .card input[type=number]:focus{border-color:var(--accent)}
  .field{display:flex; gap:10px; align-items:center; flex-wrap:wrap}
  .field input[type=text]{
    flex:1; min-width:240px; background:var(--bg); border:1px solid var(--border);
    color:var(--fg); border-radius:var(--r-m); padding:11px 13px; font-family:inherit; font-size:var(--text-m);
    outline:none;
  }
  .field input[type=text]:focus{border-color:var(--accent)}
  .badge{padding:4px 11px; border-radius:var(--r-pill); font-size:var(--text-s); font-weight:600}
  .badge.ok{background:rgba(62,207,142,.16); color:var(--ok-text)}
  .badge.no{background:rgba(229,75,88,.16); color:var(--err-text)}
  .badge:not(.ok):not(.no):not(:empty){background:var(--surface2); color:var(--fg)}
  .row2{display:flex; align-items:center; justify-content:space-between; gap:14px; padding:9px 0}
  .row2 + .row2{border-top:1px solid var(--border)}
  /* A setting row under a button row (Updates card) gets the same divider. */
  .field + .row2{margin-top:12px; border-top:1px solid var(--border); padding-top:12px}
  .card h2 + .lbl{margin-top:12px}
  .row2 .lbl{font-weight:600}
  .row2 .desc{color:var(--muted); font-size:var(--text-m); margin-top:2px}
  /* Consequence notes. Descriptions may be in muted grey, but a sentence
     about a consequence that can't be undone gets lost in it - that one gets
     colour and a sign in front. */
  /* Current state of the 5-hour limit, above the switches it belongs to.
     Changes colour with the situation - at a full limit you shouldn't have to
     read first. */
  /* Two tiles modelled on the Clawdmeter: big number, bar, time left. One row
     across the full width was almost only empty space. */
  .limitbox{display:grid; grid-template-columns:repeat(auto-fit, minmax(210px, 1fr));
    gap:10px; margin:0}
  .lcard{background:var(--bg); border:1px solid var(--border); border-radius:var(--r-m);
    padding:11px 13px 10px}
  .lcard .top{display:flex; align-items:baseline; gap:8px}
  .lcard .num{font-size:var(--text-xl); font-weight:700; color:var(--fg); line-height:1;
    font-variant-numeric:tabular-nums}
  .lcard .tag{margin-left:auto; font-size:var(--text-s); color:var(--muted);
    background:var(--surface2); border-radius:var(--r-pill); padding:2px 8px}
  .lcard .bar{height:5px; border-radius:3px; background:var(--surface2);
    margin:7px 0 5px; overflow:hidden}
  .lcard .bar i{display:block; height:100%; border-radius:3px; background:#3ecf8e;
    transition:width .4s ease}
  .lcard.mid .bar i{background:#ffb454}
  .lcard.hot .bar i{background:#ff6b6b}
  .lcard .sub{font-size:var(--text-s); color:var(--muted); font-variant-numeric:tabular-nums; margin:0}
  .lcard.hot{border-color:rgba(255,107,107,.38)}
  .lcard.full .sub{color:var(--err-text)}
  .limitbox .lempty{grid-column:1/-1; padding:10px 13px; border-radius:var(--r-m);
    background:var(--bg); border:1px solid var(--border); font-size:var(--text-m)}
  .warnnote{display:flex; align-items:flex-start; gap:7px; margin-top:6px;
    color:#ffc98a; font-size:var(--text-m); line-height:1.45}
  .warnnote .ci{flex:none; margin-top:1px; color:var(--warn-text)}
  .warnnote .ci svg{width:14px; height:14px}
  .btn.danger{border-color:rgba(255,107,107,.42); color:var(--err-text)}
  .btn.danger:hover{background:rgba(255,107,107,.14); border-color:#ff6b6b; color:var(--err-text)}

  /* Toggle */
  .toggle{width:46px; height:26px; border-radius:var(--r-pill); background:var(--surface2);
    position:relative; cursor:pointer; flex:none; transition:background var(--dur-fast); border:1px solid var(--border)}
  .toggle.on{background:var(--accent); border-color:transparent}
  .toggle::after{content:""; position:absolute; top:2px; left:2px; width:20px; height:20px;
    border-radius:50%; background:#fff; transition:left var(--dur-fast)}
  .toggle.on::after{left:22px}
  /* Windows contrast themes replace all colours: switches, the selected row,
     status dots and colour tiles would vanish without these. */
  @media (forced-colors: active){
    .toggle{border:1px solid CanvasText}
    .toggle::after{background:CanvasText; forced-color-adjust:none}
    .toggle.on{background:Highlight; forced-color-adjust:none}
    .toggle.on::after{background:HighlightText}
    .row.sel{outline:2px solid Highlight; outline-offset:-2px}
    .dot, .sw, .ob-sw, .ba-fc, .lcard .bar i, .batt .fill{forced-color-adjust:none}
    .tab.active::after, .ob-dots i.on{background:Highlight; forced-color-adjust:none}
  }

  /* Status dot in front of a state line. Size and spacing are matched to the
     .desc line so it sits on the middle of the text. */
  .dot{display:inline-block; width:8px; height:8px; border-radius:50%;
    margin-right:8px; vertical-align:middle; position:relative; top:-1px;
    background:var(--muted); flex:none}
  .dot.ok{background:#3ecf8e; box-shadow:0 0 0 3px rgba(62,207,142,.18)}
  .dot.err{background:#ff6b6b; box-shadow:0 0 0 3px rgba(255,107,107,.18)}
  .dot.wait{background:#ffb454; box-shadow:0 0 0 3px rgba(255,180,84,.18);
    animation:dotpulse 1.4s ease-in-out infinite}
  .dot.off{background:#5c6068}

  /* Charge level as a small battery instead of appended text. The colour
     carries the message, the number only confirms it. */
  .batt{display:inline-flex; align-items:center; gap:6px; margin-left:9px;
    padding:2px 8px 2px 6px; border-radius:var(--r-pill); background:var(--bg);
    border:1px solid var(--border); font-size:var(--text-s); line-height:1;
    font-variant-numeric:tabular-nums; vertical-align:middle}
  .batt .cell{position:relative; width:20px; height:10px; border:1.5px solid currentColor;
    border-radius:3px; flex:none}
  .batt .cell::after{content:""; position:absolute; right:-4px; top:2px;
    width:2.5px; height:4px; background:currentColor; border-radius:0 2px 2px 0}
  .batt .fill{position:absolute; left:1px; top:1px; bottom:1px; min-width:1px;
    border-radius:1px; background:currentColor}
  .batt .pct{color:var(--fg)}
  .batt.ok{color:var(--ok-text)}
  .batt.mid{color:var(--warn-text)}
  .batt.low{color:var(--err-text)}
  .batt.chg{color:var(--ok-text)}
  .batt .bolt{width:12px; height:12px; fill:currentColor; margin-left:-2px}
  .batt.low .cell{animation:battpulse 1.6s ease-in-out infinite}
  @keyframes battpulse{0%,100%{opacity:1} 50%{opacity:.45}}
  @keyframes dotpulse{0%,100%{opacity:1} 50%{opacity:.35}}

  .swatches{display:flex; gap:9px; flex-wrap:wrap}
  /* The tiles looked like decoration. Scaling by 10% alone isn't noticeable
     at 30 px - only ring + shadow show that you can click. The ring is
     outside (box-shadow) so the colour area itself stays unchanged and can
     still be judged. A faint outline keeps dark tiles visible on dark cards. */
  .sw{width:30px; height:30px; border-radius:var(--r-m); cursor:pointer; border:2px solid transparent;
    outline:1px solid color-mix(in srgb, var(--fg) 16%, transparent); outline-offset:-1px;
    transition:transform var(--dur-fast) ease, box-shadow var(--dur-fast) ease}
  .sw:hover{transform:scale(1.18);
    box-shadow:0 0 0 2px var(--ring), 0 5px 16px rgba(0,0,0,.35)}
  .sw:active{transform:scale(1.04); transition-duration:.05s}
  .sw.active{border-color:var(--ring-strong)}
  .sw.active:hover{box-shadow:0 0 0 3px var(--ring), 0 5px 16px rgba(0,0,0,.35)}

  select.sel-input{
    background:var(--bg); border:1px solid var(--border); color:var(--fg);
    border-radius:var(--r-m); padding:10px 12px; font-family:inherit; font-size:var(--text-m); outline:none; cursor:pointer;
  }
  .hiddenlist{list-style:none; margin-top:8px}
  .hiddenlist li{display:flex; align-items:center; gap:10px; padding:9px 12px;
    background:var(--bg); border:1px solid var(--border); border-radius:var(--r-m); margin-bottom:7px;
    font-family:Consolas,monospace; font-size:var(--text-m)}
  /* "Show again" instead of a red cross: nothing is deleted. */
  .hiddenlist li .pfad{min-width:0; overflow-wrap:anywhere}
  .hiddenlist li .btn{margin-left:auto; flex:none}
  .hiddenlist .none{color:var(--muted); font-family:inherit; justify-content:center}

  /* Scrollbar */
  ::-webkit-scrollbar{width:11px; height:11px}
  ::-webkit-scrollbar-track, ::-webkit-scrollbar-corner{background:transparent}
  ::-webkit-scrollbar-thumb{background:var(--surface2); border-radius:var(--r-m); border:3px solid var(--bg)}
  ::-webkit-scrollbar-thumb:hover{background:#2c3450}

  /* Onboarding */
  .onboard{position:fixed; inset:0; z-index:100; display:none; place-items:center;
    background:radial-gradient(120% 120% at 50% 0%, #1d1612, #0d0a09)}
  .onboard.show{display:grid; animation:obfade .3s ease}
  @keyframes obfade{from{opacity:0}to{opacity:1}}
  .ob-card{width:460px; max-width:88vw; background:var(--surface); border:1px solid var(--border);
    border-radius:var(--r-l); padding:30px 32px 24px; text-align:center;
    box-shadow:0 30px 80px rgba(0,0,0,.6)}
  .ob-logo{width:72px; height:72px; margin-bottom:14px}
  .ob-step h2{font-size:var(--text-xl); font-weight:700; margin-bottom:10px}
  .ob-step p{color:var(--muted); font-size:var(--text-m); line-height:1.6; margin-bottom:6px}
  /* Ten colours as two even rows of five. */
  .ob-swatches{display:grid; grid-template-columns:repeat(5, 42px); gap:12px; justify-content:center; margin-top:12px}
  .ob-hint{margin-top:18px; color:var(--muted); font-size:var(--text-s)}
  .ob-sw{width:42px; height:42px; border-radius:var(--r-m); cursor:pointer; border:3px solid transparent;
    transition:transform var(--dur-fast)}
  .ob-sw:hover{transform:scale(1.12)}
  .ob-sw.active{border-color:var(--ring-strong); transform:scale(1.12)}
  .ob-line{display:flex; align-items:center; justify-content:space-between; gap:14px;
    text-align:left; background:var(--bg); border:1px solid var(--border);
    border-radius:var(--r-m); padding:14px 16px; margin-top:18px}
  .ob-lbl{font-weight:600}
  .ob-desc{color:var(--muted); font-size:var(--text-m); margin-top:2px}
  .ob-folder{margin-top:14px; color:var(--muted); font-size:var(--text-m); text-align:left;
    background:var(--bg); border:1px solid var(--border); border-radius:var(--r-m); padding:12px 16px;
    word-break:break-all}
  .ob-list{text-align:left; background:var(--bg); border:1px solid var(--border);
    border-radius:var(--r-m); padding:12px 14px; margin-top:14px; font-size:var(--text-m); max-height:260px;
    overflow-y:auto}
  .ob-list .row{display:grid; grid-template-columns:110px 1fr; gap:10px; padding:7px 4px;
    border-bottom:1px dashed var(--border)}
  .ob-list .row:last-child{border-bottom:none}
  .ob-list .k{color:var(--fg); font-weight:600}
  .ob-list .v{color:var(--muted); line-height:1.45}
  .ob-list kbd{display:inline-block; background:var(--surface2); border:1px solid var(--border);
    border-radius:var(--r-s); padding:1px 6px; font-size:var(--text-s); font-family:inherit; color:var(--fg)}
  .ob-dots{display:flex; gap:8px; justify-content:center; margin:24px 0 18px}
  .ob-dots i{width:8px; height:8px; border-radius:50%; background:var(--surface2); transition:all var(--dur)}
  .ob-dots i.on{background:var(--accent); width:22px; border-radius:var(--r-s)}
  .ob-nav{display:flex; gap:10px; justify-content:space-between}
  .ob-nav .btn{flex:1; justify-content:center}

  /* Toast (instead of a native alert box) */
  /* Above the shortcut bar, which is on every tab. */
  .toast{position:fixed; left:50%; bottom:52px; transform:translate(-50%,20px);
    background:var(--surface2); color:var(--fg); border:1px solid var(--border);
    border-radius:var(--r-m); padding:11px 18px; font-size:var(--text-m); font-weight:600;
    box-shadow:0 8px 30px rgba(0,0,0,.5); opacity:0; pointer-events:none;
    transition:opacity var(--dur), transform var(--dur); z-index:80; max-width:80%}
  .toast.show{opacity:1; transform:translate(-50%,0)}
  .toast.has-action{display:flex; align-items:center; gap:14px}
  .toast.has-action.show{pointer-events:auto}
  /* Right-click menu on a session row. */
  .ctxmenu{position:fixed; z-index:90; min-width:200px; padding:5px;
    background:var(--surface); border:1px solid var(--border); border-radius:var(--r-m);
    box-shadow:0 10px 30px rgba(0,0,0,.45); display:none}
  .ctxmenu.show{display:block}
  .ctxmenu button{display:flex; justify-content:space-between; gap:18px; width:100%;
    background:none; border:none; color:var(--fg); font:inherit; font-size:var(--text-m);
    padding:8px 11px; border-radius:var(--r-s); cursor:pointer; text-align:left}
  .ctxmenu button:hover, .ctxmenu button:focus-visible{background:var(--surface2); outline:none}
  .ctxmenu button kbd{color:var(--muted); font-family:inherit; font-size:var(--text-s)}
  .ctxmenu hr{border:none; border-top:1px solid var(--border); margin:4px 2px}

  /* Popover (colour) */
  .overlay{position:fixed; inset:0; background:rgba(0,0,0,.5); display:none;
    align-items:center; justify-content:center; z-index:50}
  .overlay.show{display:flex}
  .pop:focus{outline:none}
  .pop{background:var(--surface); border:1px solid var(--border); border-radius:var(--r-l);
    padding:20px 22px; width:440px; max-width:calc(100vw - 32px); box-shadow:0 20px 60px rgba(0,0,0,.5)}
  .pop h3{font-size:var(--text-l); margin-bottom:14px}
  .pop .swatches{margin-bottom:16px}
  /* German labels are longer: the row wraps instead of running out of the
     dialog, and a reset button ("Keine", "Standard-Titel") sits on the left. */
  .pop .actions2{display:flex; gap:9px; justify-content:flex-end; flex-wrap:wrap}
  .pop .actions2 .btn.reset{margin-right:auto}
  .pop .actions2 .btn{white-space:nowrap}
  /* Body text of a dialog: muted, with room between paragraphs and before
     the buttons. Unstyled it ran in full white straight into the buttons. */
  .pop .sub{color:var(--muted); font-size:var(--text-m); line-height:1.55; margin-bottom:10px}
  .pop .sub + .actions2, .pop .sub[hidden] + .actions2{margin-top:18px}
  .modal-input{width:100%; background:var(--bg); border:1px solid var(--border); color:var(--fg);
    border-radius:var(--r-m); padding:11px 13px; font-family:inherit; font-size:var(--text-m); outline:none; margin-bottom:16px}
  .modal-input:focus{border-color:var(--accent)}

  /* custom colour picker */
  .cpick{margin:14px 0 16px}
  .cp-sv{position:relative; width:100%; height:132px; border-radius:var(--r-m); overflow:hidden;
    cursor:crosshair; touch-action:none}
  .cp-sv-white,.cp-sv-black{position:absolute; inset:0; pointer-events:none}
  .cp-sv-white{background:linear-gradient(90deg,#fff,rgba(255,255,255,0))}
  .cp-sv-black{background:linear-gradient(0deg,#000,rgba(0,0,0,0))}
  .cp-sv-dot{position:absolute; width:15px; height:15px; border-radius:50%; border:2px solid #fff;
    box-shadow:0 0 0 1.5px rgba(0,0,0,.45); transform:translate(-50%,-50%); pointer-events:none}
  .cp-hue{-webkit-appearance:none; appearance:none; width:100%; height:14px; border-radius:var(--r-m);
    margin:14px 0 0; outline:none; cursor:pointer;
    background:linear-gradient(90deg,#f00,#ff0,#0f0,#0ff,#00f,#f0f,#f00)}
  .cp-hue::-webkit-slider-thumb{-webkit-appearance:none; width:18px; height:18px; border-radius:50%;
    background:#fff; border:2px solid rgba(0,0,0,.35); cursor:pointer; box-shadow:0 1px 4px rgba(0,0,0,.5)}
  .cp-foot{display:flex; align-items:center; gap:10px; margin-top:13px}
  .cp-prev{width:36px; height:36px; border-radius:var(--r-m); border:1px solid var(--border); flex:none}
  .cp-hex{flex:1; background:var(--bg); border:1px solid var(--border); color:var(--fg);
    border-radius:var(--r-m); padding:9px 12px; font-family:Consolas,monospace; font-size:var(--text-m); outline:none}
  .cp-hex:focus{border-color:var(--accent)}

  /* ---- Buddy-Tab ---- */
  /* Cut out and borderless: the image is cropped and transparent, a box
     around it would make the figure look small again. object-fit:contain
     keeps the aspect ratio in case the PNG doesn't arrive square after all. */
  /* Exactly 40 px - the PNG is delivered at that size too. Any other size
     here would make the pixels uneven again. */
  .buddy-hp{width:40px; height:40px; image-rendering:pixelated}
  .ba-headline{display:flex; align-items:flex-start; gap:22px; justify-content:space-between}
  .ba-headline > div:first-child{flex:1}
  .ba-headline .sub{margin-bottom:0}
  /* Store: plugin cards with their actions on the right. */
  .store-intro{display:flex; gap:12px; align-items:baseline; flex-wrap:wrap;
    color:var(--muted); margin:0 2px 14px}
  .linkbtn{background:none; border:none; padding:0; color:var(--accent-text);
    font:inherit; cursor:pointer}
  .linkbtn:hover{text-decoration:underline}
  .store-row{display:flex; gap:18px; align-items:flex-start}
  .store-text{flex:1; min-width:0}
  .store-text .sub{margin-bottom:8px}
  .store-text .desc{color:var(--muted); font-size:12.5px; margin-top:2px}
  .store-act{display:flex; gap:10px; align-items:center; flex:none}

  /* When and where the buddy shows. With the buddy off these settings do
     nothing, so they are left out: dimmed they were unreadable (below WCAG
     AA) and still took the whole page. The animations stay as a gallery;
     playing one on the desktop needs the buddy on. */
  .ba-sub.off{display:none}
  .ba-off-hint{display:none; align-items:center; gap:10px; margin:0 0 14px;
    padding:11px 14px; border-radius:var(--r-m);
    background:color-mix(in srgb, var(--accent) 10%, transparent);
    border:1px solid color-mix(in srgb, var(--accent) 28%, transparent);
    color:var(--fg); font-size:var(--text-m)}
  .ba-off-hint.show{display:flex}
  .ba-off-hint .ci{flex:none; display:grid; color:var(--accent-icon)}
  .ba-off-hint .ci svg{width:17px; height:17px; display:block}
  .ba-toggle{display:flex; flex-direction:column; align-items:center; gap:6px}
  .ba-toggle-lbl{font-size:var(--text-s); color:var(--muted); letter-spacing:.02em}
  .ba-vis{display:flex; flex-direction:column; gap:10px; margin-bottom:12px}
  .ba-radio{display:flex; align-items:center; gap:10px; cursor:pointer; user-select:none; font-size:var(--text-m)}
  .ba-radio input{accent-color:var(--accent); width:16px; height:16px}
  .ba-radio .ba-dim{color:var(--muted); font-style:normal; font-size:var(--text-s)}
  .ba-radio .ba-dim code{background:var(--bg); padding:1px 6px; border-radius:var(--r-s); border:1px solid var(--border); font-family:Consolas,monospace}
  .ba-window-box{margin-left:26px}
  .ba-window{display:flex; gap:9px; margin-top:6px; transition:opacity var(--dur-fast)}
  .ba-window input{flex:1; background:var(--bg); border:1px solid var(--border); color:var(--fg);
    border-radius:var(--r-m); padding:9px 12px; font-family:inherit; font-size:var(--text-m); outline:none}
  .ba-window input:focus{border-color:var(--accent)}
  .ba-hint{color:var(--muted); font-size:var(--text-s); margin-top:8px}
  .ba-slider{display:flex; flex-direction:column; gap:6px; margin:12px 0}
  .ba-slider label{font-size:var(--text-m); color:var(--muted); display:flex; justify-content:space-between}
  .ba-slider .ba-val{color:var(--fg); font-family:Consolas,monospace}
  /* Drawn by hand: the native slider got a near-black track on light
     backgrounds. --p is the filled part, kept up to date by rangeFill(). */
  .ba-slider input[type=range]{-webkit-appearance:none; appearance:none; width:100%; height:6px;
    border-radius:var(--r-pill); margin:6px 0; cursor:pointer;
    background:linear-gradient(to right, var(--accent) var(--p,50%), var(--surface2) var(--p,50%))}
  .ba-slider input[type=range]::-webkit-slider-thumb{-webkit-appearance:none; width:18px; height:18px;
    border-radius:50%; background:var(--accent); border:3px solid var(--surface);
    box-shadow:0 0 0 1px var(--border)}
  .ba-slider input[type=range]:focus-visible{outline:2px solid var(--accent-icon); outline-offset:4px}
  .ba-grid{display:grid; grid-template-columns:repeat(auto-fill, minmax(94px, 1fr)); gap:10px;
    margin-top:8px}
  .ba-cell{background:var(--bg); border:1px solid var(--border); border-radius:var(--r-m);
    padding:8px; text-align:center; cursor:pointer; transition:transform var(--dur-fast), border-color var(--dur-fast)}
  .ba-cell:hover{transform:translateY(-1px); border-color:var(--accent)}
  .ba-cell.active{border-color:var(--accent); box-shadow:0 0 0 2px color-mix(in srgb, var(--accent) 32%, transparent)}
  .ba-cell img{width:80px; height:80px; image-rendering:pixelated; image-rendering:crisp-edges;
    display:block; margin:0 auto; border-radius:var(--r-s); background:#14100e}
  .ba-name{font-size:var(--text-s); color:color-mix(in srgb, var(--fg) 78%, transparent); margin-top:6px; letter-spacing:.02em}
  .ba-actions{display:flex; justify-content:space-between; align-items:center; gap:16px; margin-top:14px}
  .ba-party-row{margin-top:14px; border-top:1px solid var(--border); padding-top:12px}
  .ba-wlist{overflow:auto; max-height:50vh; border:1px solid var(--border); border-radius:var(--r-m);
    background:var(--bg); margin-bottom:12px}
  .ba-wlist-row{padding:9px 12px; cursor:pointer; border-bottom:1px solid var(--border);
    font-size:var(--text-m); color:var(--fg); white-space:nowrap; overflow:hidden; text-overflow:ellipsis}
  .ba-wlist-row:last-child{border-bottom:none}
  .ba-wlist-row:hover{background:var(--surface2)}
  .ba-anchor-row{margin:14px 0 8px; display:flex; align-items:center; gap:16px; flex-wrap:wrap}
  .ba-anchor-lbl{font-size:var(--text-m); color:var(--muted); min-width:140px}
  .ba-monitor-tabs:empty{display:none}
  .ba-monitor-tabs{display:flex; gap:6px; flex-wrap:wrap}
  .ba-monitor-tab{background:var(--bg); border:1px solid var(--border); border-radius:var(--r-s);
    padding:6px 10px; font-size:var(--text-s); color:var(--muted); cursor:pointer; font-family:inherit;
    transition:all var(--dur-fast)}
  .ba-monitor-tab:hover{border-color:var(--accent); color:var(--fg)}
  .ba-monitor-tab.active{background:var(--accent); color:var(--on-accent); border-color:transparent}
  .ba-anchor-grid{display:grid; grid-template-columns:repeat(3, 36px);
    grid-template-rows:repeat(3, 28px); gap:4px}
  .ba-anchor{background:var(--bg); border:1px solid var(--border); border-radius:var(--r-s);
    cursor:pointer; padding:0; position:relative; transition:all var(--dur-fast)}
  .ba-anchor::after{content:""; position:absolute; width:8px; height:8px; border-radius:2px;
    background:var(--muted); top:50%; left:50%; transform:translate(-50%,-50%); transition:background var(--dur-fast)}
  .ba-anchor:hover{border-color:var(--accent)}
  .ba-anchor:hover::after{background:var(--accent)}
  .ba-anchor:nth-child(1)::after{left:16%; top:16%; transform:none}
  .ba-anchor:nth-child(2)::after{left:50%; top:16%; transform:translate(-50%,0)}
  .ba-anchor:nth-child(3)::after{left:auto; right:16%; top:16%; transform:none}
  .ba-anchor:nth-child(4)::after{left:16%; top:50%; transform:translate(0,-50%)}
  .ba-anchor:nth-child(5)::after{left:50%; top:50%; transform:translate(-50%,-50%)}
  .ba-anchor:nth-child(6)::after{left:auto; right:16%; top:50%; transform:translate(0,-50%)}
  .ba-anchor:nth-child(7)::after{left:16%; top:auto; bottom:16%; transform:none}
  .ba-anchor:nth-child(8)::after{left:50%; top:auto; bottom:16%; transform:translate(-50%,0)}
  .ba-anchor:nth-child(9)::after{left:auto; right:16%; top:auto; bottom:16%; transform:none}
  .ba-frame-row{display:flex; align-items:center; gap:20px; margin:14px 0 6px; flex-wrap:wrap}
  .ba-frame-styles{display:flex; align-items:center; gap:8px}
  .ba-frame-lbl{font-size:var(--text-m); color:var(--muted); min-width:140px; margin-right:8px}
  .ba-style{background:var(--bg); border:1px solid var(--border); color:var(--fg); border-radius:var(--r-s);
    padding:6px 12px; font-family:inherit; font-size:var(--text-m); cursor:pointer; transition:all var(--dur-fast)}
  .ba-style:hover{border-color:var(--accent)}
  .ba-style.active{background:var(--accent); color:var(--on-accent); border-color:transparent}
  .ba-frame-colors{display:flex; gap:6px; transition:opacity var(--dur-fast)}
  .ba-frame-colors[hidden]{display:none}
  .ba-fc{width:22px; height:22px; border-radius:var(--r-s); cursor:pointer; border:2px solid transparent;
    transition:transform var(--dur-fast) ease, box-shadow var(--dur-fast) ease}
  .ba-fc:hover{transform:scale(1.2);
    box-shadow:0 0 0 2px rgba(255,255,255,.45), 0 4px 12px rgba(0,0,0,.5)}
  .ba-fc:active{transform:scale(1.05); transition-duration:.05s}
  .ba-fc:hover{transform:scale(1.15)}
  .ba-fc.active{border-color:var(--ring-strong); box-shadow:0 0 0 1px rgba(0,0,0,.4)}
  .ba-frame-label{margin:6px 0 6px; transition:opacity var(--dur-fast)}
  .ba-frame-label.hidden{display:none}
  .ba-frame-label label{font-size:var(--text-m); color:var(--muted); display:flex; align-items:center; gap:10px}
  .ba-frame-label input{background:var(--bg); border:1px solid var(--border); color:var(--fg);
    border-radius:var(--r-m); padding:6px 10px; font-family:Consolas,monospace; font-size:var(--text-m);
    letter-spacing:.05em; outline:none; width:160px; text-transform:uppercase}
  .ba-frame-label input:focus{border-color:var(--accent)}
</style>
</head>
<body>
<div class="app">
  <!-- Titelleiste -->
  <!-- SVG sprite (logo definition, once) -->
  <svg width="0" height="0" style="position:absolute" aria-hidden="true">
    <defs>
      <radialGradient id="coral" cx="50%" cy="46%" r="65%">
        <stop offset="0%" stop-color="#F08660"/><stop offset="60%" stop-color="#EC7456"/><stop offset="100%" stop-color="#E2654A"/>
      </radialGradient>
      <polygon id="rayLong" points="0,-470 17,-426 23,-180 9,-50 -9,-50 -23,-180 -17,-426" fill="url(#coral)"/>
      <polygon id="rayShort" points="0,-432 16,-392 22,-170 9,-50 -9,-50 -22,-170 -16,-392" fill="url(#coral)"/>
      <g id="rays" transform="translate(512 512)">
        <use href="#rayLong" transform="rotate(0)"/><use href="#rayShort" transform="rotate(18)"/>
        <use href="#rayLong" transform="rotate(36)"/><use href="#rayShort" transform="rotate(54)"/>
        <use href="#rayLong" transform="rotate(72)"/><use href="#rayShort" transform="rotate(90)"/>
        <use href="#rayLong" transform="rotate(108)"/><use href="#rayShort" transform="rotate(126)"/>
        <use href="#rayLong" transform="rotate(144)"/><use href="#rayShort" transform="rotate(162)"/>
        <use href="#rayLong" transform="rotate(180)"/><use href="#rayShort" transform="rotate(198)"/>
        <use href="#rayLong" transform="rotate(216)"/><use href="#rayShort" transform="rotate(234)"/>
        <use href="#rayLong" transform="rotate(252)"/><use href="#rayShort" transform="rotate(270)"/>
        <use href="#rayLong" transform="rotate(288)"/><use href="#rayShort" transform="rotate(306)"/>
        <use href="#rayLong" transform="rotate(324)"/><use href="#rayShort" transform="rotate(342)"/>
        <circle r="170" fill="url(#coral)"/>
      </g>
    </defs>
  </svg>

  <!-- Tabs - content comes from VIEWS, see registerView() -->
  <div class="tabs" id="tabs" role="tablist"></div>

  <!-- Update notice (only visible when an update is available) -->
  <div class="updatebar" id="updatebar">
    <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2"><path d="M12 3v12"/><path d="M7 10l5 5 5-5"/><path d="M5 21h14"/></svg>
    <span class="utext"></span>
    <span class="unotes"></span>
    <button class="btn accent mini" onclick="openUpdateDialog()">Details ansehen</button>
    <button class="btn mini" onclick="dismissUpdate()">Später</button>
  </div>

  <!-- Sessions -->
  <div class="view active" id="view-sessions">
    <div class="head">
      <h1 class="titlewrap"><svg class="hlogo" viewBox="0 0 1024 1024" xmlns="http://www.w3.org/2000/svg">
        <g class="l-spin"><use href="#rays"/></g></svg><span>Sessions</span></h1>
      <div class="count" id="count" aria-live="polite"></div>
    </div>
    <div class="searchbar">
      <label class="search">
        <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2"><circle cx="11" cy="11" r="7"/><path d="M21 21l-4.3-4.3"/></svg>
        <input id="search" placeholder="Suche nach Titel, Ordner oder erster Frage …" autocomplete="off">
      </label>
      <button class="btn" onclick="doRefresh(this)">
        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2"><path d="M21 12a9 9 0 1 1-2.6-6.4"/><path d="M21 3v6h-6"/></svg>
        Neu laden
      </button>
    </div>

    <div class="main">
      <div class="table">
        <div class="thead" id="thead"></div>
        <div class="tbody" id="tbody" role="listbox" aria-label="Sessions" tabindex="0"><div class="empty"><div>Sessions werden geladen…</div></div></div>
      </div>

      <aside class="side">
        <div class="detail" id="detail">Wähle eine Session aus, um Details zu sehen.</div>
        <div class="actions">
          <button class="btn accent" id="btn-resume" disabled onclick="doResume()">
            <svg width="15" height="15" viewBox="0 0 24 24" fill="currentColor"><path d="M7 5v14l12-7z"/></svg>
            In Session einsteigen
          </button>
          <!-- Secondary actions as a row instead of three full buttons one
               below the other. The label stays below - an icon-only field
               would be smaller, but "Colour" and "Copy ID" can't be guessed
               reliably from an icon. -->
          <div class="iconrow">
            <button class="iconbtn" id="btn-rename" disabled onclick="openRename()"
                    title="Titel ändern (F2)">
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 20h9"/><path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4z"/></svg>
              <span>Titel</span>
            </button>
            <button class="iconbtn" id="btn-color" disabled onclick="openColor()"
                    title="Farbe der Session festlegen">
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="9"/><circle cx="8.5" cy="10.5" r="1.2" fill="currentColor"/><circle cx="12" cy="8" r="1.2" fill="currentColor"/><circle cx="15.5" cy="10.5" r="1.2" fill="currentColor"/></svg>
              <span>Farbe</span>
            </button>
            <button class="iconbtn" id="btn-copy" disabled onclick="doCopy()"
                    title="Session-ID in die Zwischenablage kopieren">
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15V5a2 2 0 0 1 2-2h10"/></svg>
              <span>ID</span>
            </button>
          </div>
        </div>
      </aside>
    </div>
  </div>

  <!-- Buddy -->
  <div class="view" id="view-buddy">
    <div class="head">
      <h1 class="titlewrap">
        <span class="hlogo" style="width:40px;height:40px;display:inline-flex;align-items:center;justify-content:center">
          <img id="buddy-heading-preview" class="buddy-hp" alt="">
        </span>
        <span>Buddy</span>
      </h1>
      <div class="count" id="buddy-status"></div>
    </div>
    <div class="settings" id="buddy-panel"></div>
  </div>

  <!-- Clawdmeter -->
  <div class="view" id="view-clawd">
    <div class="head">
      <h1 class="titlewrap">
        <span class="hlogo kopfsymbol" id="clawd-hlogo"></span>
        <span>Clawdmeter</span>
      </h1>
      <div class="count" id="clawd-head-status"></div>
    </div>
    <div class="settings" id="clawd-panel"></div>
  </div>

  <!-- Store -->
  <div class="view" id="view-store">
    <div class="head">
      <h1 class="titlewrap"><span class="hlogo kopfsymbol" id="store-hlogo"></span><span>Store</span></h1>
      <div class="count" id="store-count"></div>
    </div>
    <div class="settings" id="store-panel"></div>
  </div>

  <!-- Settings -->
  <div class="view" id="view-settings">
    <div class="head">
      <h1 class="titlewrap"><span class="hlogo kopfsymbol" id="settings-hlogo"></span><span>Einstellungen</span></h1>
      <div class="count" id="settings-count"></div>
    </div>
    <div class="jumpbar" id="settings-jump"></div>
    <div class="settings" id="settings"></div>
  </div>

  <div class="shortcutbar" id="shortcutbar"></div>
</div>

<div class="toast" id="toast" role="status" aria-live="polite"></div>
<div class="ctxmenu" id="ctxmenu" role="menu"></div>

<!-- Onboarding (only at first start) -->
<div class="onboard" id="onboard">
  <div class="ob-card">
    <svg class="ob-logo" viewBox="0 0 1024 1024"><g class="l-spin"><use href="#rays"/></g></svg>

    <div class="ob-step" data-step="0">
      <h2 id="ob-title">Willkommen</h2>
      <p id="ob-intro">Hier findest du alle deine Claude-Code-Sessions. Doppelklick auf eine, und du bist wieder drin.</p>
      <div class="ob-hint">Such dir eine Farbe aus – ändern kannst du sie später in den Einstellungen.</div>
      <div class="ob-swatches" id="ob-swatches"></div>
    </div>

    <div class="ob-step" data-step="1" hidden>
      <h2>Clawd auf deinem Desktop</h2>
      <p>Ein kleiner Clawd zeigt auf dem Desktop, was Claude gerade macht – schreiben, nachdenken, auf dich warten. Einschalten kannst du ihn jederzeit im Tab „Buddy“.</p>
      <!-- Offered right here, where it is explained, instead of sending
           people to another tab later. -->
      <div class="ob-line">
        <div><div class="ob-lbl">Buddy jetzt einschalten</div>
          <div class="ob-desc">Er taucht nur auf, solange Claude Code läuft.</div></div>
        <div class="toggle" id="ob-buddy" onclick="obToggleBuddy(this)"></div>
      </div>
    </div>

    <div class="ob-step" data-step="2" hidden>
      <h2>Fast geschafft</h2>
      <div class="ob-line">
        <div><div class="ob-lbl">Heimatordner ausblenden</div>
          <div class="ob-desc">Versteckt Sessions, die direkt in deinem Benutzerordner laufen statt in einem Projektordner. Standardmäßig aus – schalte es nur ein, wenn dich diese Sessions stören.</div></div>
        <div class="toggle" id="ob-home" onclick="obToggleHome(this)"></div>
      </div>
      <div class="ob-folder" id="ob-folder"></div>
    </div>

    <div class="ob-dots" id="ob-dots"></div>
    <div class="ob-nav">
      <button class="btn" id="ob-back" onclick="obPrev()" style="visibility:hidden">Zurück</button>
      <button class="btn accent" id="ob-next" onclick="obNext()">Weiter</button>
    </div>
  </div>
</div>

<!-- Overlays -->
<div class="overlay" id="overlay-color">
  <div class="pop">
    <h3>Farbe für diese Session</h3>
    <div class="swatches" id="color-swatches"></div>
    <div class="cpick">
      <div class="cp-sv" id="cp-sv" onpointerdown="cpDown(event)">
        <div class="cp-sv-white"></div><div class="cp-sv-black"></div>
        <div class="cp-sv-dot" id="cp-sv-dot"></div>
      </div>
      <input type="range" min="0" max="360" value="250" class="cp-hue" id="cp-hue"
             oninput="CP.h=+this.value; cpRender()">
      <div class="cp-foot">
        <span class="cp-prev" id="cp-prev"></span>
        <input class="cp-hex" id="cp-hex" maxlength="7" onchange="cpHexIn(this.value)">
      </div>
    </div>
    <div class="actions2">
      <button class="btn reset" onclick="setColor('')">Keine</button>
      <button class="btn" onclick="closeOverlay('overlay-color')">Abbrechen</button>
      <button class="btn accent" onclick="setColor(cpHex())">Übernehmen</button>
    </div>
  </div>
</div>

<div class="overlay" id="overlay-rename">
  <div class="pop">
    <h3>Titel ändern</h3>
    <input class="modal-input" id="rename-input" placeholder="Neuer Titel">
    <div class="actions2">
      <button class="btn reset" onclick="resetTitle()" title="Umbenennung rückgängig – zeigt wieder den automatisch erzeugten Titel">Standard-Titel</button>
      <button class="btn" onclick="closeOverlay('overlay-rename')">Abbrechen</button>
      <button class="btn accent" onclick="saveRename()">Speichern</button>
    </div>
  </div>
</div>

<div class="overlay" id="overlay-buddy-win">
  <div class="pop" style="width:520px; max-height:70vh; display:flex; flex-direction:column">
    <h3>Fenster auswählen</h3>
    <div class="sub" style="margin-bottom:10px">Der Buddy erscheint nur, wenn das gewählte Fenster gerade im Vordergrund ist.</div>
    <div class="ba-wlist"></div>
    <div class="actions2">
      <button class="btn" onclick="closeOverlay('overlay-buddy-win')">Abbrechen</button>
    </div>
  </div>
</div>

<div class="overlay" id="overlay-keep">
  <div class="pop" style="width:480px">
    <h3>Deine Sessions bleiben jetzt erhalten</h3>
    <div class="sub">Claude Code löscht Sessions normalerweise nach 30 Tagen, ohne Meldung – dann wären sie auch hier verschwunden. Der Session Browser hat das deshalb abgestellt.</div>
    <div class="sub">Du kannst es jederzeit unter Einstellungen → Verbindungen ändern.</div>
    <div class="actions2">
      <button class="btn" onclick="keepNoticeAnswer(false)">Nach 30 Tagen löschen</button>
      <button class="btn accent" onclick="keepNoticeAnswer(true)">Passt so</button>
    </div>
  </div>
</div>

<div class="overlay" id="overlay-usage">
  <div class="pop" style="width:500px">
    <h3 id="usage-notice-title-old">Auslastung: neue Quelle</h3>
    <h3 id="usage-notice-title-new" hidden>Auslastung anzeigen</h3>
    <div class="sub" id="usage-notice-new" hidden>Für Limit-Warnungen und den Clawdmeter braucht die App deine Auslastung. Claude Code reicht sie über eine kleine Statuszeile unten im Terminal weiter – sie bewegt sich, solange du Claude Code benutzt.</div>
    <div class="sub usage-notice-old">Bisher hat die App die Auslastung für Clawdmeter und Limit-Warnungen selbst bei Anthropic abgefragt, mit dem Anmelde-Token von Claude Code. Das erlauben die Nutzungsbedingungen von Claude Code Drittanbieter-Apps nicht – deshalb macht die App das nicht mehr.</div>
    <div class="sub usage-notice-old">Stattdessen reicht Claude Code die Werte selbst weiter, über eine Statuszeile unten im Terminal. Sie sind genauso genau, bewegen sich aber nur, solange du Claude Code benutzt.</div>
    <div class="sub" id="usage-notice-foreign" hidden>Du hast bereits eine eigene Statuszeile. Claude Code erlaubt nur eine, und die App lässt deine stehen – Clawdmeter und Limit-Warnungen bekommen dann keine Auslastung mehr.</div>
    <div class="actions2">
      <button class="btn" onclick="usageNoticeAnswer(false)">Nicht jetzt</button>
      <button class="btn accent" id="usage-notice-on" onclick="usageNoticeAnswer(true)">Einrichten</button>
    </div>
  </div>
</div>

<div class="overlay" id="overlay-update">
  <div class="pop" id="upd-pop" style="width:460px">
    <div id="upd-info">
      <h3 id="upd-title">Update verfügbar</h3>
      <div id="upd-notes"></div>
      <div class="upd-keep">Deine Einstellungen, Farben und Titel bleiben dabei vollständig erhalten.</div>
      <div class="actions2">
        <button class="btn" onclick="closeOverlay('overlay-update')">Später</button>
        <button class="btn accent" id="upd-install" onclick="doInstall()">Jetzt installieren</button>
      </div>
    </div>
    <div id="upd-progress">
      <div class="inst-stage">
        <div class="confetti" id="confetti"></div>
        <svg class="inst-logo" viewBox="0 0 1024 1024"><use href="#rays"/></svg>
        <svg class="inst-check" viewBox="0 0 52 52"><circle cx="26" cy="26" r="23"/><path d="M15 27l7 7 15-16"/></svg>
      </div>
      <div class="inst-state" id="inst-state">Lädt herunter…</div>
      <div class="bar"><div class="bar-fill" id="bar-fill"></div><div class="bar-shine"></div></div>
      <div class="inst-pct" id="inst-pct">0%</div>
    </div>
  </div>
</div>

<script>
/* ---- Language -------------------------------------------------------------
   The German sentence is the key. If a translation is missing, German shows
   there - the interface stays usable, even while the table is still growing.
   The Python part uses the same table. */
let I18N = __I18N__;
function t(text, vars){
  let out = (I18N.table && I18N.table[text]) || text;
  if(vars) out = out.replace(/\{(\w+)\}/g, (m,k)=> (k in vars ? vars[k] : m));
  return out;
}
/* Fixed markup

   Instead of marking each of the roughly sixty places by hand, the skeleton
   is walked once at start and the German wording remembered. That only works
   while the tables and panels are still empty - so collectStaticT() runs
   before the first drawing. Everything created after that translates itself
   through t() when it is built.

   The German source text is remembered, not the one shown: otherwise nothing
   could be looked up after switching to English. */
/* Translate freshly built areas.

   The settings and the buddy page are built as large templates. Instead of
   wrapping every heading and every description sentence there, a pass runs
   over them after building: whatever matches exactly one entry of the table
   is replaced. That way the German wording stays in the code and is visible
   right away when reading.

   Everything under data-raw is skipped - session titles, paths and window
   titles are there. If a session happened to be called „Suche", it would
   otherwise show up as „Search" in English. */
function translateDom(root){
  if(!root || !I18N.table) return;
  const lauf = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
    acceptNode(n){
      for(let p = n.parentElement; p && p !== root; p = p.parentElement){
        if(p.hasAttribute('data-raw')) return NodeFilter.FILTER_REJECT;
      }
      return NodeFilter.FILTER_ACCEPT;
    }
  });
  const treffer = [];
  for(let n = lauf.nextNode(); n; n = lauf.nextNode()){
    const kern = n.nodeValue && n.nodeValue.trim();
    if(kern && I18N.table[kern]) treffer.push([n, kern]);
  }
  treffer.forEach(([n, kern])=>{
    n.nodeValue = n.nodeValue.replace(kern, I18N.table[kern]);
  });
  root.querySelectorAll('[title],[placeholder],[aria-label]').forEach(el=>{
    if(el.closest('[data-raw]')) return;    // session titles and paths stay as they are
    ['title','placeholder','aria-label'].forEach(a=>{
      const v = el.getAttribute(a);
      if(v && I18N.table[v]) el.setAttribute(a, I18N.table[v]);
    });
  });
}

let STATIC_T = [];
function collectStaticT(){
  STATIC_T = [];
  const lauf = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  for(let n = lauf.nextNode(); n; n = lauf.nextNode()){
    const roh = n.nodeValue;
    if(!roh || !roh.trim()) continue;
    const eltern = n.parentNode;
    if(eltern && (eltern.tagName === 'SCRIPT' || eltern.tagName === 'STYLE')) continue;
    STATIC_T.push({node:n, de:roh});
  }
  document.querySelectorAll('[placeholder]').forEach(el=>{
    STATIC_T.push({el:el, attr:'placeholder', de:el.getAttribute('placeholder')});
  });
  document.querySelectorAll('[title]').forEach(el=>{
    STATIC_T.push({el:el, attr:'title', de:el.getAttribute('title')});
  });
}
function applyStaticT(){
  STATIC_T.forEach(e=>{
    // Keep leading and trailing spaces - otherwise texts that sit next to an
    // icon in the markup suddenly stick to it.
    if(e.node){
      const kern = e.de.trim();
      // Always write: switching back to German has no table entry, and the
      // English text would otherwise stay.
      e.node.nodeValue = e.de.replace(kern, t(kern));
    }else if(e.el && e.de){
      e.el.setAttribute(e.attr, t(e.de));
    }
  });
  document.documentElement.setAttribute('lang', I18N.lang || 'de');
}
async function setLanguage(code){
  try{ I18N = await api.set_language(code); }catch(e){ return; }
  // Update the local copy too: the settings page builds the picker from it.
  // Without this it jumped back to „Automatic" after every change, even though
  // what you chose was saved.
  if(STATE && STATE.settings) STATE.settings.language = code;
  // The "Last active" column is made in the Python part and is already
  // finished in the copy - „gestern 13:14" would otherwise stay while
  // everything around it is English. Fetching once more recomputes it.
  try{ ingest(await api.get_state()); }catch(e){}
  applyStaticT();
  renderAll();
}

const COLORS = ["#4aa3ff","#3ecf8e","#ffb454","#ff6b6b","#c08cff","#ffe066","#34d6c8","#ff8fcf"];
const ALL_COLS = {
  title:   {label:"Titel",         grow:"2.6fr"},
  project: {label:"Ordner",        grow:"2fr"},
  // Fixed minimum for the short columns: with fractions alone they shrank
  // along in a small window and cut off the date and count.
  msgs:    {label:"Nachrichten",   grow:"minmax(120px,1.1fr)", num:true},
  when:    {label:"Zuletzt aktiv", grow:"minmax(150px,1fr)"},
  id:      {label:"Session-ID",    grow:"1.7fr"},
  first:   {label:"Erste Frage",   grow:"2.4fr"},
};
const DEFAULT_ON = {title:true, project:true, msgs:true, when:true, id:false, first:false};
function normCols(){
  const saved=(STATE && STATE.settings.columns)||[];
  const order=saved.map(c=>c.key).filter(k=>ALL_COLS[k]);
  Object.keys(ALL_COLS).forEach(k=>{ if(!order.includes(k)) order.push(k); });
  return order.map(k=>{const f=saved.find(c=>c.key===k);
    const col={key:k, on: f?!!f.on:DEFAULT_ON[k]};
    // Dragged width in pixels; without w the column stays proportional.
    if(f && f.w) col.w=Math.max(COL_MIN[k]||60, Math.round(f.w));
    return col;});
}
// Minimum widths. "Last active" needs room for "yesterday 18:59" with its
// icon (about 175 px); at 150 it was cut off at every window size.
const COL_MIN = {title:160, project:120, msgs:120, when:175, id:110, first:160};
// This much room should remain for the title. If it gets less, the folder
// gives way - it is in the detail panel anyway. With the default widths the
// limit is at about 640 px table width, as it was fixed before.
const TITLE_ROOM = 250;
let tableNarrow = false, tableW = 0;
let COLW_TEMP = {};   // width while dragging, not saved yet

function visCols(){
  return normCols().filter(c=>c.on && !(tableNarrow && c.key==='project'))
                   .map(c=>({...c, ...ALL_COLS[c.key]}));
}
// The column that takes the rest: the title, without a title the last one.
function fillerKey(cols){
  if(!cols.length) return '';
  return cols.some(c=>c.key==='title') ? 'title' : cols[cols.length-1].key;
}
function colFr(grow){ const m=/([\d.]+fr)\)?$/.exec(grow||''); return m?m[1]:'1fr'; }
function colTrack(c, filler){
  const min=COL_MIN[c.key]||60;
  const w=COLW_TEMP[c.key]||c.w;
  // The chosen width is a wish, not a must: in a narrower window the column
  // gives way down to its minimum instead of pushing the last one out.
  if(c.key!==filler && w) return `minmax(${min}px,${Math.max(min,w)}px)`;
  return `minmax(${min}px,${colFr(c.grow)})`;
}
function checkNarrow(){
  if(!tableW) return;
  const cols=normCols().filter(c=>c.on), f=fillerKey(cols);
  let narrow=false;
  if(cols.some(c=>c.key==='project') && f!=='project'){
    const belegt=cols.filter(c=>c.key!==f)
      .reduce((a,c)=>a+(COLW_TEMP[c.key]||c.w||COL_MIN[c.key]||60), 0);
    const room = f==='title' ? TITLE_ROOM : (COL_MIN[f]||60);
    narrow = (tableW - 33 - belegt) < room;
  }
  if(narrow===tableNarrow) return;
  tableNarrow=narrow;
  if(STATE){ renderHead(); render(); }
}
function watchTableWidth(){
  const el=document.querySelector('.table');
  if(!el || !window.ResizeObserver) return;
  new ResizeObserver(([e])=>{
    const w=e.contentRect.width;
    if(!w) return;   // tab not visible
    tableW=w;
    checkNarrow();
  }).observe(el);
}
function applyCols(){
  const cols=visCols(), f=fillerKey(cols);
  document.documentElement.style.setProperty('--cols', cols.map(c=>colTrack(c,f)).join(' '));
}

// ---- Drag the column width (like in Excel) ----
// The handle sits at the right edge of a column and changes its width. At the
// edge of the title column it drags the neighbouring column instead - the
// title itself always takes the rest.
function colTarget(key){
  const cols=visCols(), f=fillerKey(cols), i=cols.findIndex(c=>c.key===key);
  if(i<0) return null;
  if(key!==f) return {key, sign:1, idx:i};
  const nb=cols[i+1];
  return nb ? {key:nb.key, sign:-1, idx:i+1} : null;
}
let COLDRAG=null;
function colDragStart(ev, key){
  ev.preventDefault(); ev.stopPropagation();
  const tg=colTarget(key); if(!tg) return;
  const th=document.querySelectorAll('#thead .th')[tg.idx]; if(!th) return;
  const tip=document.createElement('div'); tip.className='colw-tip'; document.body.appendChild(tip);
  COLDRAG={...tg, x0:ev.clientX/zoomF(), w0:Math.round(th.getBoundingClientRect().width/zoomF()),
           w:0, moved:false, tip, grip:ev.currentTarget};
  COLDRAG.grip.classList.add('active');
  document.body.classList.add('col-resizing');
  document.addEventListener('mousemove', colDragMove);
  document.addEventListener('mouseup', colDragEnd);
}
function colDragMove(ev){
  const d=COLDRAG; if(!d) return;
  const dx=ev.clientX/zoomF()-d.x0;
  if(!d.moved && Math.abs(dx)<2) return;
  d.moved=true;
  d.w=Math.max(COL_MIN[d.key]||60, Math.round(d.w0 + d.sign*dx));
  COLW_TEMP={[d.key]: d.w};
  applyCols();
  d.tip.textContent=d.w+' px';
  d.tip.style.left=(ev.clientX/zoomF()+14)+'px'; d.tip.style.top=(ev.clientY/zoomF()+16)+'px';
}
function colDragEnd(){
  const d=COLDRAG; COLDRAG=null;
  document.removeEventListener('mousemove', colDragMove);
  document.removeEventListener('mouseup', colDragEnd);
  document.body.classList.remove('col-resizing');
  if(!d) return;
  d.tip.remove(); d.grip.classList.remove('active');
  // A click without movement (also each part of a double-click) saves nothing
  // - otherwise the column would afterwards be fixed in pixels without wanting
  // it.
  if(d.moved) saveColWidth(d.key, d.w);
}
// Double-click on the handle: set the column to its widest content. The text
// itself is measured through a Range - scrollWidth is never smaller than the
// cell and so only returns the current width.
function contentWidth(el, stopBefore){
  const r=document.createRange();
  r.selectNodeContents(el);
  if(stopBefore) r.setEndBefore(stopBefore);
  const cs=getComputedStyle(el);
  return r.getBoundingClientRect().width/zoomF()
       + parseFloat(cs.paddingLeft||0) + parseFloat(cs.paddingRight||0);
}
function colFit(ev, key){
  ev.preventDefault(); ev.stopPropagation();
  const tg=colTarget(key); if(!tg) return;
  let w=0;
  const th=document.querySelectorAll('#thead .th')[tg.idx];
  if(th) w=contentWidth(th, th.querySelector('.colgrip'));
  document.querySelectorAll('#tbody .row').forEach(r=>{
    const c=r.children[tg.idx]; if(c) w=Math.max(w, contentWidth(c));
  });
  if(w) saveColWidth(tg.key, Math.max(COL_MIN[tg.key]||60, Math.ceil(w)+4));
}
async function saveColWidth(key, w){
  const cols=normCols();
  const c=cols.find(x=>x.key===key); if(!c) return;
  c.w=w;
  COLW_TEMP={};
  ingest(await api.update_setting('columns', cols));
  checkNarrow();
  renderHead(); render();
}
// Search words, each one has to match (in any order). Shown marked in the
// title, folder and first question, so it is clear why a row is there.
function searchTerms(){
  return document.getElementById('search').value.toLowerCase().trim().split(/\s+/).filter(Boolean);
}
function marked(text){
  text=String(text==null?'':text);
  const terms=searchTerms();
  if(!terms.length) return esc(text);
  // Find the matches in the plain text and escape the pieces between them,
  // so a search word can never land inside an HTML entity.
  const low=text.toLowerCase(), hits=[];
  terms.forEach(w=>{ let i=0; while((i=low.indexOf(w,i))>=0){ hits.push([i,i+w.length]); i+=w.length; } });
  if(!hits.length) return esc(text);
  hits.sort((a,b)=>a[0]-b[0]);
  let out='', pos=0;
  for(const [a,b] of hits){
    if(b<=pos) continue;
    const start=Math.max(a,pos);
    out+=esc(text.slice(pos,start))+'<mark>'+esc(text.slice(start,b))+'</mark>';
    pos=b;
  }
  return out+esc(text.slice(pos));
}
function cellHtml(s,key){
  switch(key){
    // Full text on hover: titles and folders are cut off in a narrow column.
    case 'title':   return `<div class="cell title" title="${esc(s.display_title)}">${marked(s.display_title)}</div>`;
    case 'project': return `<div class="cell dim" title="${esc(s.cwd||s.project)}">${marked(s.cwd||s.project)}</div>`;
    // "45 (14/31)" alone didn't say what the two numbers in brackets are.
    case 'msgs':    return `<div class="cell" title="${esc(t('{du} von dir · {claude} von Claude', {du: s.user_msgs, claude: s.assistant_msgs}))}"><span class="ic">${SVG_MSG}${s.total_msgs} <span class="dim">(${s.user_msgs}/${s.assistant_msgs})</span></span></div>`;
    case 'when':    return `<div class="cell" title="${esc(fmtWann(s.mtime))}"><span class="ic">${SVG_CAL}${esc(s.when)}</span></div>`;
    case 'id':      return `<div class="cell dim mono">${esc(s.id)}</div>`;
    case 'first':   return `<div class="cell dim" title="${esc(s.first_user||'')}">${s.first_user ? marked(s.first_user) : '—'}</div>`;
  }
  return '<div class="cell"></div>';
}
const SVG_MSG = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 11.5a8.4 8.4 0 0 1-12 7.6L3 21l1.9-5.6A8.4 8.4 0 1 1 21 11.5z"/></svg>';
const SVG_CAL = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="4.5" width="18" height="17" rx="2.5"/><path d="M3 9h18M8 2.5v4M16 2.5v4"/></svg>';

let STATE = null, sessions = [], selected = null;
let sortCol = "when", sortRev = true;
let api = window.pywebview ? window.pywebview.api : null;

// Text colour on a coloured background: whichever of white and near-black
// has the higher WCAG contrast (a plain brightness cut put white on light blue).
// "73 %" in German, "73%" in English (no-break space: never split).
function pctText(n){ return n + (I18N.lang === 'en' ? '%' : '\u00a0%'); }
// Text size: the whole page is zoomed, so spacing grows with the text. The
// narrow session layout reacts to it through a container query.
function zoomF(){ return parseFloat(document.documentElement.style.zoom) || 1; }
function applyTextScale(v){
  v = [100,115,130].includes(+v) ? +v : 100;
  document.documentElement.style.zoom = v === 100 ? '' : String(v/100);
}
async function setTextScale(v){
  applyTextScale(v);
  ingest(await api.update_setting('text_scale', v));
  renderSettings();
}
function rangeFill(el){
  const p = (el.value - el.min) / (el.max - el.min) * 100;
  el.style.setProperty('--p', p + '%');
}
function textOn(hex){
  const h=(hex||'').replace('#','');
  if(!/^[0-9a-f]{6}$/i.test(h)) return '#ffffff';
  const l=x=>{x/=255; return x<=0.03928 ? x/12.92 : Math.pow((x+0.055)/1.055, 2.4);};
  const L=0.2126*l(parseInt(h.substr(0,2),16))+0.7152*l(parseInt(h.substr(2,2),16))+0.0722*l(parseInt(h.substr(4,2),16));
  return 1.05/(L+0.05) >= (L+0.05)/0.0565 ? '#ffffff' : '#10101a';
}
function esc(s){return (s||'').replace(/[&<>"'`]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;','`':'&#96;'}[c]));}

// Icons for the card headings. Deliberately inline and stroke-based: the app
// runs offline and must not load anything, and this way the icons take on the
// accent colour automatically through currentColor.
const ICONS={
  folder:'<path d="M3 6a1 1 0 0 1 1-1h4l2 2h9a1 1 0 0 1 1 1v9a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1z"/>',
  eye:'<path d="M2 12s3.5-6 10-6 10 6 10 6-3.5 6-10 6-10-6-10-6z"/><circle cx="12" cy="12" r="2.5"/>',
  hidden:'<path d="M4 4l16 16"/><path d="M9.9 5.2A9.7 9.7 0 0 1 12 5c6.5 0 10 6 10 6a17 17 0 0 1-3.2 3.8"/><path d="M6.2 8.2A17 17 0 0 0 2 11s3.5 6 10 6a9.6 9.6 0 0 0 3.6-.7"/>',
  columns:'<rect x="3" y="4" width="5" height="16" rx="1"/><rect x="10" y="4" width="5" height="16" rx="1"/><rect x="17" y="4" width="4" height="16" rx="1"/>',
  window:'<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M3 9h18"/>',
  power:'<path d="M12 3v9"/><path d="M6.5 6.5a8 8 0 1 0 11 0"/>',
  bell:'<path d="M6 9a6 6 0 1 1 12 0c0 5 2 6 2 6H4s2-1 2-6z"/><path d="M10 20a2 2 0 0 0 4 0"/>',
  gauge:'<path d="M4 17a8 8 0 1 1 16 0"/><path d="M12 17l4-4.5"/>',
  globe:'<circle cx="12" cy="12" r="9"/><path d="M3 12h18"/><path d="M12 3a14 14 0 0 1 0 18a14 14 0 0 1 0-18"/>',
  // Drop instead of palette, half-filled circle instead of contrast grid: the
  // more detailed variants could no longer be recognised at 16 px.
  palette:'<path d="M12 3.5s6 6.6 6 10.1a6 6 0 0 1-12 0c0-3.5 6-10.1 6-10.1z"/>',
  contrast:'<circle cx="12" cy="12" r="8.5"/><path d="M12 3.5a8.5 8.5 0 0 1 0 17z" fill="currentColor" stroke="none"/>',
  terminal:'<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M7 10l2.5 2.5L7 15"/><path d="M12.5 15H17"/>',
  bluetooth:'<path d="M7 8l10 8-5 4V4l5 4-10 8"/>',
  update:'<path d="M12 4v10"/><path d="M8 11l4 4 4-4"/><path d="M4 19h16"/>',
  buddy:'<circle cx="12" cy="12" r="8"/><circle cx="9.5" cy="10.5" r="1"/><circle cx="14.5" cy="10.5" r="1"/><path d="M9.5 15h5"/>',
  clock:'<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3.5 2"/>',
  wand:'<path d="M15 4l5 5"/><path d="M4 20L16 8"/><path d="M18 3v3"/><path d="M21 6h-3"/>',
  play:'<circle cx="12" cy="12" r="9"/><path d="M10 8.5l6 3.5-6 3.5z"/>',
  info:'<circle cx="12" cy="12" r="9"/><path d="M12 11v5"/><path d="M12 7.8v.4"/>',
  link:'<path d="M10 13a4 4 0 0 0 5.7.3l3-3a4 4 0 1 0-5.7-5.7l-1.7 1.7"/><path d="M14 11a4 4 0 0 0-5.7-.3l-3 3a4 4 0 1 0 5.7 5.7l1.7-1.7"/>',
  store: '<path d="M4 7h16l-1.2 12.1A2 2 0 0 1 16.8 21H7.2a2 2 0 0 1-2-1.9L4 7Z"/>'
       + '<path d="M9 7V5.5a3 3 0 0 1 6 0V7"/>',
  plugin: '<path d="M10 4a2 2 0 1 1 4 0v2h3a1 1 0 0 1 1 1v3h-2a2 2 0 1 0 0 4h2v3a1 1 0 0 1-1 1h-3v-2a2 2 0 1 0-4 0v2H7a1 1 0 0 1-1-1v-3H4a2 2 0 1 1 0-4h2V7a1 1 0 0 1 1-1h3V4Z"/>',
  warn:'<path d="M12 4.5L21 19H3z"/><path d="M12 10v4"/><path d="M12 16.7v.3"/>',
};
function ic(k){
  const p=ICONS[k]; if(!p) return '';
  return '<span class="ci"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" '
       + 'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">'+p+'</svg></span>';
}

// Derive the background palette from a base tone (all dark levels)
const BG_TONES=[
  {key:'warm',  name:'Warm',    base:'#4a3a30'},
  {key:'neutral',name:'Neutral', base:'#3a3a3a'},
  {key:'cool',  name:'Kühl',    base:'#333c4f'},
  {key:'ocean', name:'Ozean',   base:'#2c4452'},
  {key:'violet',name:'Violett', base:'#3f3556'},
  {key:'forest',name:'Wald',    base:'#324a3a'},
  {key:'black', name:'Schwarz', base:'#2a2a2a'},
  {key:'light', name:'Hell',    base:'#efe9e3'},
  {key:'system', name:'Wie Windows', base:'system'},
];
// "Like Windows": light or dark with the Windows app mode, and along with it
// when it changes.
const DUNKEL_STANDARD='#4a3a30', HELL_STANDARD='#efe9e3';
const SYSTEM_HELL = window.matchMedia ? matchMedia('(prefers-color-scheme: light)') : null;
function resolveBg(base){
  if(base!=='system') return base;
  return SYSTEM_HELL && SYSTEM_HELL.matches ? HELL_STANDARD : DUNKEL_STANDARD;
}
if(SYSTEM_HELL) SYSTEM_HELL.addEventListener('change', ()=>{
  if(STATE && STATE.settings.bg_base==='system') applyBg('system');
});
// A light base tone gets a light palette: the dark tones are derived by
// darkening the base, which would turn a light one into mud.
function isLightBase(base){const h=base.replace('#','');
  const v=[0,2,4].map(i=>parseInt(h.substr(i,2),16)/255);
  return 0.2126*v[0]+0.7152*v[1]+0.0722*v[2] > 0.6;}
function shade(base,f){const h=base.replace('#','');
  let r=parseInt(h.substr(0,2),16),g=parseInt(h.substr(2,2),16),b=parseInt(h.substr(4,2),16);
  const z=x=>('0'+Math.max(0,Math.min(255,Math.round(x*f))).toString(16)).slice(-2);
  return '#'+z(r)+z(g)+z(b);}
function applyBg(base){const S=document.documentElement.style;
  base=resolveBg(base);
  try{ api && api.set_titlebar_dark && api.set_titlebar_dark(!isLightBase(base)); }catch(e){}
  if(isLightBase(base)){
    S.setProperty('--bg',      shade(base,0.97));
    S.setProperty('--row',     shade(base,1.03));
    S.setProperty('--row-alt', shade(base,0.995));
    S.setProperty('--surface', '#fbf9f7');
    S.setProperty('--surface2',shade(base,0.92));
    S.setProperty('--border',  shade(base,0.86));
    S.setProperty('--select',  shade(base,0.88));
    S.setProperty('--fg', '#231d19'); S.setProperty('--muted', '#6b625b');
    S.setProperty('--ring', 'rgba(35,29,25,.55)'); S.setProperty('--ring-strong', '#231d19');
    S.setProperty('--scheme', 'light');
    S.setProperty('--ok-text', '#17804f'); S.setProperty('--err-text', '#c4303d');
    S.setProperty('--warn-text', '#a8610a');
    LIGHT_UI=true; updateAccentText();
    return;
  }
  LIGHT_UI=false; updateAccentText();
  ['--fg','--muted','--ring','--ring-strong','--scheme','--ok-text','--err-text','--warn-text']
    .forEach(v=>S.removeProperty(v));
  S.setProperty('--bg',      shade(base,0.30));
  S.setProperty('--row',     shade(base,0.38));
  S.setProperty('--row-alt', shade(base,0.46));
  S.setProperty('--surface', shade(base,0.50));
  S.setProperty('--surface2',shade(base,0.74));
  S.setProperty('--border',  shade(base,0.62));
  S.setProperty('--select',  shade(base,0.92));}

function applyAccent(c){document.documentElement.style.setProperty('--accent',c);
  // Text on accent buttons: white on these accents was below readable
  // contrast (coral 2.9:1, yellow 1.8:1; WCAG AA asks 4.5:1).
  const lin=x=>{x/=255; return x<=0.03928 ? x/12.92 : Math.pow((x+0.055)/1.055, 2.4);};
  const hx=c.replace('#','');
  const L=0.2126*lin(parseInt(hx.substr(0,2),16))+0.7152*lin(parseInt(hx.substr(2,2),16))+0.0722*lin(parseInt(hx.substr(4,2),16));
  // Whichever of white and dark brown reads better on the accent.
  const weiss=1.05/(L+0.05), dunkel=(L+0.05)/(0.0118+0.05);
  document.documentElement.style.setProperty('--on-accent', weiss >= dunkel ? '#fff' : '#1d1713');
  // light variant
  const h=c.replace('#','');let r=parseInt(h.substr(0,2),16),g=parseInt(h.substr(2,2),16),b=parseInt(h.substr(4,2),16);
  r=Math.min(255,r+25);g=Math.min(255,g+25);b=Math.min(255,b+25);
  document.documentElement.style.setProperty('--accent2',`rgb(${r},${g},${b})`);
  updateAccentText();}

// Text in the accent colour (links, update bar). On a light background most
// accents are too pale to read, so darken them until they reach 4.5:1
// (icons: 3:1).
let LIGHT_UI=false;
function updateAccentText(){const S=document.documentElement.style;
  if(!LIGHT_UI){ S.setProperty('--accent-text','var(--accent2)');
    S.setProperty('--accent-icon','var(--accent)'); return; }
  const rgb=v=>{const h=(v||'').trim().replace('#','');
    return /^[0-9a-f]{6}$/i.test(h) ? [0,2,4].map(i=>parseInt(h.substr(i,2),16)) : null;};
  const lum=c=>{const l=x=>{x/=255; return x<=0.03928 ? x/12.92 : Math.pow((x+0.055)/1.055, 2.4);};
    return 0.2126*l(c[0])+0.7152*l(c[1])+0.0722*l(c[2]);};
  let c=rgb(S.getPropertyValue('--accent')) || [236,116,86];
  const bg=rgb(S.getPropertyValue('--bg')) || [240,235,229], bgL=lum(bg);
  const darken=(c,ratio)=>{for(let i=0; i<20 && (bgL+0.05)/(lum(c)+0.05) < ratio; i++)
    c=c.map(x=>Math.round(x*0.9)); return `rgb(${c[0]},${c[1]},${c[2]})`;};
  S.setProperty('--accent-text', darken(c,4.5));
  S.setProperty('--accent-icon', darken(c,3));}

let BOOTED=false;
async function boot(){
  if(BOOTED) return; BOOTED=true;
  try{
    STATE = await api.get_state();
    sortCol = STATE.settings.sort_col || "when";
    sortRev = STATE.settings.sort_rev !== false;
    applyAccent(STATE.settings.accent || "#ec7456");
    applyBg(STATE.settings.bg_base || "#4a3a30");
    applyTextScale(STATE.settings.text_scale);
    ingest(STATE);
    // First collect, then translate - both before the first drawing, while the
    // table and panels are still empty.
    collectStaticT();
    applyStaticT();
    buildSwatches();
    renderHead();
    render();
    watchTableWidth();
    renderSettings();
    kopfSymbole();
    renderTabs(VIEWS[0] && VIEWS[0].id);
    renderShortcutBar(VIEWS[0] && VIEWS[0].id);   // Startansicht
    ladePlugins();   // in the background, doesn't block the start
    // Remembered for good: the usage notice may come at a later start.
    if(!STATE.settings.onboarded) api.update_setting('fresh_install', true);
    // Show the onboarding at first install OR when a new onboarding version
    // was added since it was last shown (after an update). Settings aren't
    // touched - the steps only mirror the current values.
    if(!STATE.settings.onboarded ||
       (STATE.onboarding_version && STATE.settings.onboarded_version !== STATE.onboarding_version)){
      obShow();
    }
    checkUpdate();   // in the background, blocks nothing
    setTimeout(checkPluginUpdates, 20000);
    setInterval(checkPluginUpdates, 15*60*1000);   // acts once every 6 hours
    if(STATE.settings.onboarded) maybeKeepNotice();
  }catch(e){
    BOOTED=false; bootTries=(bootTries||0)+1;
    const c=document.getElementById('count');
    if(bootTries<5){ if(c)c.textContent=t('Lädt erneut…'); setTimeout(()=>{ if(!BOOTED) boot(); }, 700); }
    else {
      // Gave up: say so where the sessions would be, with a way to try again
      // (the list would otherwise keep saying "loading").
      if(c) c.textContent='';
      const tb=document.getElementById('tbody');
      if(tb) tb.innerHTML=`<div class="empty"><div><div class="big">${esc(t('Die Sessions konnten nicht geladen werden'))}</div>`
        + `<span title="${esc(String(e))}">${esc(t('Meist hilft es, die App neu zu starten.'))}</span>`
        + `<div class="field" style="justify-content:center; margin-top:14px"><button class="btn" onclick="bootTries=0; boot()">${esc(t('Erneut versuchen'))}</button></div></div></div>`;
    }
  }
}
let bootTries=0;

// When the window is brought back (tray, taskbar, second start), quietly
// reload the list - otherwise sessions added in the meantime are missing.
// 'focus' is the one event all three ways report: visibilitychange stays
// "visible" when hiding to the tray.
const FOCUS_REFRESH={busy:false, at:0};
window.addEventListener('focus', async ()=>{
  if(!BOOTED || FOCUS_REFRESH.busy || Date.now()-FOCUS_REFRESH.at < 2000) return;
  FOCUS_REFRESH.busy=true;
  try{ ingest(await api.refresh()); render(); updateDetail(); }
  catch(e){}
  finally{ FOCUS_REFRESH.busy=false; FOCUS_REFRESH.at=Date.now(); }
});

function ingest(st){STATE=st; sessions=st.sessions||[];}

// The list used to change only on "Reload" or when the window came back. A
// quiet look every 15 s while the list is on screen; drawn again only when
// something changed, and never under an open menu, dialog or rename.
function sessionsSig(list){
  return (list||[]).map(x=>x.id+':'+x.mtime+':'+x.when+':'+x.display_title+':'+x.color).join('|');
}
setInterval(async ()=>{
  if(!BOOTED || document.hidden || FOCUS_REFRESH.busy || activeViewId()!=='sessions') return;
  if(document.querySelector('.overlay.show') || document.getElementById('ctxmenu').classList.contains('show')) return;
  let st=null;
  try{ st=await api.refresh(); }catch(e){ return; }
  if(!st || sessionsSig(st.sessions)===sessionsSig(sessions)) return;
  if(document.querySelector('.overlay.show') || document.getElementById('ctxmenu').classList.contains('show')) return;
  const fokusInListe = document.activeElement && document.activeElement.id==='tbody';
  const scroll = document.getElementById('tbody').scrollTop;
  ingest(st); render(); updateDetail();
  document.getElementById('tbody').scrollTop = scroll;
  if(fokusInListe) document.getElementById('tbody').focus({preventScroll:true});
}, 15000);

let _toastT=null;
// A toast may carry one action ("Undo"): then it stays a little longer and
// takes clicks; without one it lets clicks through as before.
function toast(msg, action){
  const el=document.getElementById('toast');
  el.textContent=msg;
  el.classList.toggle('has-action', !!action);
  if(action){
    const b=document.createElement('button');
    b.className='btn mini'; b.textContent=action.label;
    b.onclick=()=>{ el.classList.remove('show'); action.run(); };
    el.appendChild(b);
  }
  el.classList.add('show');
  clearTimeout(_toastT); _toastT=setTimeout(()=>el.classList.remove('show'), action ? 6000 : 2600);
}

function visible(){
  const terms=searchTerms();
  const hideHome=STATE.settings.hide_home, home=(STATE.home||'').toLowerCase();
  const hidden=(STATE.settings.hidden_folders||[]).map(f=>(f||'').toLowerCase());
  let rows=sessions.filter(s=>{
    const cwd=(s.cwd||'').toLowerCase();
    if(hideHome && cwd===home) return false;
    if(hidden.some(h=>cwd===h)) return false;
    if(terms.length){const hay=((s.display_title||'')+' '+(s.project||'')+' '+(s.cwd||'')+' '+(s.first_user||'')+' '+(s.id||'')).toLowerCase();
      if(!terms.every(w=>hay.includes(w))) return false;}
    return true;
  });
  const key={title:s=>s.display_title.toLowerCase(),project:s=>(s.cwd||s.project).toLowerCase(),
    msgs:s=>s.total_msgs,when:s=>s.mtime,id:s=>s.id.toLowerCase(),
    first:s=>(s.first_user||'').toLowerCase()}[sortCol] || (s=>s.mtime);
  rows.sort((a,b)=>{const x=key(a),y=key(b);return (x<y?-1:x>y?1:0)*(sortRev?-1:1);});
  return rows;
}

function renderHead(){
  applyCols();
  const cols = visCols(), f = fillerKey(cols);
  document.getElementById('thead').innerHTML = cols.map((c,i)=>{
    const arr = c.key===sortCol ? `<span class="arr">${sortRev?'▼':'▲'}</span>`:'';
    // No handle only where there's nothing to drag: at the right edge of the
    // last column when it takes the rest itself.
    const grip = (c.key===f && i===cols.length-1) ? '' :
      '<span class="colgrip" onmousedown="colDragStart(event,\'' + c.key + '\')"'
      + ' ondblclick="colFit(event,\'' + c.key + '\')" onclick="event.stopPropagation()"></span>';
    // Sortable by keyboard too: a button with its sort state for screen readers.
    const sortAttr = c.key===sortCol ? ` aria-sort="${sortRev?'descending':'ascending'}"` : '';
    return `<div class="th ${c.num?'num':''}" role="button" tabindex="0"${sortAttr}`
         + ` title="${esc(t('Nach „{spalte}“ sortieren', {spalte: t(c.label)}))}"`
         + ` onclick="sortBy('${c.key}')">${t(c.label)}${arr}${grip}</div>`;
  }).join('');
}

function clearSearch(){
  const el = document.getElementById('search');
  el.value = ''; el.dispatchEvent(new Event('input')); el.focus();
}
function render(){
  const rows=visible();
  const tb=document.getElementById('tbody');
  if(!STATE.found){
    tb.innerHTML=`<div class="empty"><div><div class="big">${t('Kein Sessions-Ordner gefunden')}</div>
      ${t('Lege ihn unter „Einstellungen“ fest.')}
      <div class="field" style="justify-content:center"><button class="btn" onclick="switchView('settings')">${esc(t('Einstellungen öffnen'))}</button></div></div></div>`;
    document.getElementById('count').textContent='';
    return;
  }
  // Clear the selection when the row is no longer visible (because of
  // search/filter)
  if(selected && !rows.some(s=>s.id===selected)) selected=null;
  if(rows.length===0){
    // Two different situations, each with its next step: nothing matches
    // the search, or there are no sessions at all yet.
    const q = document.getElementById('search').value.trim();
    tb.innerHTML = (q && sessions.length)
      ? `<div class="empty"><div><div class="big">${esc(t('Keine Treffer für „{q}“', {q}))}</div>
          ${esc(t('Gesucht wird in Titel, Ordner und erster Frage. Bei mehreren Wörtern muss jedes vorkommen.'))}
          <div class="field" style="justify-content:center; margin-top:14px"><button class="btn" onclick="clearSearch()">${esc(t('Suche leeren'))}</button></div></div></div>`
      : `<div class="empty"><div><div class="big">${t('Noch keine Sessions')}</div>
          ${t('Sobald du Claude Code in einem Ordner startest, erscheint die Session hier.')}</div></div>`;
  } else {
    tb.innerHTML=rows.map(s=>{
      const col=s.color;
      let style='', cls='row';
      if(col){const tc=textOn(col);
        style=`style="background:${col};color:${tc}"`; cls+=' colored';}
      if(selected===s.id) cls+=' sel';
      const cells=visCols().map(c=>cellHtml(s,c.key)).join('');
      // data-raw: the rows hold session titles and paths. A title that happens
      // to read like an interface text must not be translated along.
      return `<div class="${cls}" ${style} data-id="${s.id}" data-raw role="option"
        aria-selected="${selected===s.id}" onclick="selectRow('${s.id}', event)" ondblclick="doResumeRow('${s.id}')">${cells}</div>`;
    }).join('');
  }
  const total=sessions.length, q=document.getElementById('search').value.trim();
  // One of each in the singular: "1 match", "1 session" (German: "1 Treffer",
  // "1 Session").
  const n = rows.length;
  let txt = q ? (n===1 ? t('1 Treffer') : t('{n} Treffer', {n}))
              : (n===1 ? t('1 Session') : t('{n} Sessions', {n}));
  document.getElementById('count').textContent=txt;
  updateDetail();   // always keep the panel/buttons in sync with the selection
}

// A double-click arrives as click, click, double-click. If every click toggled
// the selection, the panel would open, close and open again. So one click
// selects at once, the second click of a double-click doesn't count, and
// deselecting (another click) waits out the double-click time.
let DESELECT_T=null;
function selectRow(id, ev){
  if(ev && ev.detail>1) return;
  clearTimeout(DESELECT_T);
  if(selected!==id){ selected=id; render(); return; }
  const wait=((STATE && STATE.dblclick_ms) || 500) + 50;
  DESELECT_T=setTimeout(()=>{ if(selected===id){ selected=null; render(); } }, wait);
}
function getSel(){return sessions.find(s=>s.id===selected);}

function updateDetail(){
  const s=getSel();
  const en=!!s;
  // show the right panel only when something is selected
  document.querySelector('.main').classList.toggle('show-side', en);
  ['btn-resume','btn-rename','btn-color','btn-copy'].forEach(b=>document.getElementById(b).disabled=!en);
  const d=document.getElementById('detail');
  if(!s){
    d.innerHTML=`<div class="dt-empty">${t('Wähle eine Session aus, um Details zu sehen.')}</div>`;
    return;
  }
  const start = (s.first_user||'').replace(/\s+/g,' ').trim().slice(0,600);
  const pfad  = s.cwd || t('(unbekannt)');
  // Only the start and end of the ID: the full 36 characters wrapped over two
  // lines and sat at the very top, although you hardly ever need them.
  const kurz = s.id.length > 16
    ? s.id.slice(0,8) + '…' + s.id.slice(-4)
    : s.id;
  d.innerHTML =
     `<div class="dt-head" data-raw>${esc(s.display_title || t('(ohne Titel)'))}</div>`
   + `<div class="dt-rows">`
   +   `<div class="k">${t('Ordner')}</div>`
   +   `<div class="v path" data-raw title="${esc(pfad)}">${esc(pfad).replace(/([\\/])/g, '$1<wbr>')}</div>`
   +   `<div class="k">${t('Zuletzt aktiv')}</div>`
   +   `<div class="v">${esc(fmtWann(s.mtime))}</div>`
   +   `<div class="k">${t('Verlauf')}</div>`
   +   `<div class="v">${t('{du} von dir · {claude} von Claude',
                          {du: s.user_msgs, claude: s.assistant_msgs})}</div>`
   +   `<div class="k">ID</div>`
   +   `<div class="v id" data-raw title="${esc(s.id)}">${esc(kurz)}</div>`
   + `</div>`
   + (start ? `<div class="dt-quote"><span class="k">${t('Erste Frage')}</span>`
            + `<div class="t" data-raw>${esc(start)}</div></div>` : '');
}

function sortBy(c){
  if(sortCol===c) sortRev=!sortRev;
  else {sortCol=c; sortRev=(c==='msgs'||c==='when');}
  api.update_setting('sort_col',sortCol);
  api.update_setting('sort_rev',sortRev);
  renderHead(); render();
}

// Readable names for the animations; the ids stay in tooltips and calls.
const ANIM_LABELS = {
  'idle breathe': ()=>t('Atmen'),
  'idle blink': ()=>t('Blinzeln'),
  'idle look around': ()=>t('Umschauen'),
  'work coding': ()=>t('Programmiert'),
  'work think': ()=>t('Grübelt'),
  'expression surprise': ()=>t('Überrascht'),
  'expression sleep': ()=>t('Schläft'),
  'expression wink': ()=>t('Zwinkert'),
  'dance bounce': ()=>t('Tanzt (hüpfend)'),
  'dance sway': ()=>t('Tanzt (wiegend)'),
  'done': ()=>t('Fertig'),
  'think': ()=>t('Denkt nach'),
  'write': ()=>t('Schreibt'),
  'allow': ()=>t('Wartet auf dich'),
  'limit': ()=>t('Limit erreicht'),
  'compact': ()=>t('Fasst zusammen'),
  'error': ()=>t('Fehler'),
  'subagent': ()=>t('Subagent'),
  'tool bash': ()=>t('Befehl'),
  'tool read': ()=>t('Liest'),
  'tool search': ()=>t('Sucht'),
  'tool web': ()=>t('Im Web'),
};
function animLabel(id){ return ANIM_LABELS[id] ? ANIM_LABELS[id]() : id; }
let BUDDY_STATUS_TIMER = null;
// ---- The views ------------------------------------------------------------
// Tab bar, switching, footer and the pass on a language change all read from
// VIEWS. Below this no view is named in the code any more - another tab is one
// more entry, not a change in four places.
//
//   id        name in the tab bar and in the settings
//   label     caption, gets translated
//   el        matching container in the markup
//   onEnter   on opening (draw, start timers)
//   onLeave   on leaving (stop timers)
//   shortcuts footer: [key, what it does]
const VIEWS = [];
function registerView(v){ VIEWS.push(v); return v; }
function viewById(id){ return VIEWS.find(v=>v.id===id) || null; }
function activeViewId(){
  const tab = document.querySelector('.tab.active');
  return (tab && tab.dataset.view) || (VIEWS[0] && VIEWS[0].id) || '';
}
function renderTabs(aktiv){
  const bar = document.getElementById('tabs');
  if(!bar) return;
  const an = aktiv || activeViewId() || (VIEWS[0] && VIEWS[0].id);
  bar.innerHTML = VIEWS.map(v=>
    `<div class="tab ${v.id===an?'active':''}" data-view="${v.id}" role="tab" tabindex="${v.id===an?0:-1}"`
    + ` aria-selected="${v.id===an}" onclick="switchView('${v.id}')">${esc(t(v.label))}`
    + (v.id==='store' && STORE_UPDATES ? `<span class="tabdot" title="${esc(t('Update verfügbar'))}"></span>` : '')
    + `</div>`).join('');
}
// Plugin updates used to show only once the Store tab was opened. The
// catalog is looked at shortly after start and every 6 hours (a small
// file, cached for 10 minutes by the app); an installed plugin with a newer
// version puts a dot on the tab. Installing still takes a click.
let STORE_UPDATES = 0, STORE_CHECKED = 0;
async function checkPluginUpdates(){
  if(document.hidden) return;
  if(Date.now() - STORE_CHECKED < 6*3600*1000) return;
  STORE_CHECKED = Date.now();
  try{ noteStoreUpdates(await api.plugin_store(false)); }catch(e){}
}
function noteStoreUpdates(store){
  const n = ((store && store.plugins) || []).filter(p=>p.update).length;
  if(n !== STORE_UPDATES){ STORE_UPDATES = n; renderTabs(); }
}
function switchView(v){
  const vorher = activeViewId();
  renderTabs(v);
  VIEWS.forEach(view=>{
    const el = document.getElementById(view.el);
    if(el) el.classList.toggle('active', view.id===v);
  });
  if(vorher && vorher!==v){
    const alt = viewById(vorher);
    if(alt && alt.onLeave){ try{ alt.onLeave(); }catch(e){} }
  }
  const neu = viewById(v);
  if(neu && neu.onEnter){ try{ neu.onEnter(); }catch(e){} }
  // The entry may have switched the view itself - a plugin that stumbles on
  // opening removes its own tab. Then the view that is open now counts, not
  // the one requested.
  const jetzt = activeViewId();
  renderShortcutBar(jetzt);
  try{ api.buddy_notify_view(jetzt); }catch(_){}
}

// Redraw everything - needed on a language change. The views rebuild on every
// switch anyway, a restart is unnecessary.
function renderAll(){
  const v = activeViewId();
  renderTabs(v);
  renderHead();
  render();
  renderSettings();
  const neu = viewById(v);
  if(neu && neu.onEnter){ try{ neu.onEnter(); }catch(e){} }
  renderShortcutBar(v);
}

registerView({
  id:'sessions', label:'Sessions', el:'view-sessions',
  shortcuts:[[['Doppelklick','Enter'],'einsteigen'], [['↑','↓'],'auswählen'],
             ['F2','umbenennen'], ['Rechtsklick','Menü'], ['F11','Vollbild']],
});
registerView({
  id:'buddy', label:'Buddy', el:'view-buddy',
  onEnter:()=>{ renderBuddy();
    if(!BUDDY_STATUS_TIMER) BUDDY_STATUS_TIMER = setInterval(refreshBuddyStatus, 2500); },
  onLeave:()=>{ if(BUDDY_STATUS_TIMER){ clearInterval(BUDDY_STATUS_TIMER); BUDDY_STATUS_TIMER = null; } },
  shortcuts:[[['Rechtsklick','Doppelklick'],'Buddy kurz wegschicken'], ['Ziehen','verschieben'],
             ['F11','Vollbild']],
});
registerView({
  id:'clawd', label:'Clawdmeter', el:'view-clawd',
  onEnter:()=>renderClawd(),
  shortcuts:[[['Strg','1…9'],'Tab wechseln'], ['F11','Vollbild']],
});
registerView({
  id:'store', label:'Store', el:'view-store',
  // Draw on opening and fetch the catalogue: draw first so the tab isn't empty
  // while the request runs.
  onEnter:()=>{ renderStore(); storeLaden(false); },
  shortcuts:[[['Strg','1…9'],'Tab wechseln'], ['F11','Vollbild']],
});
registerView({
  id:'settings', label:'Einstellungen', el:'view-settings',
  onEnter(){
    const box = document.getElementById('settings');
    if(box && box._jumpMark) requestAnimationFrame(box._jumpMark);
  },
  shortcuts:[[['Strg','1…9'],'Tab wechseln'], ['F11','Vollbild']],
});

// ---- Store ----------------------------------------------------------------
// Shows the catalogue and what of it is installed. Installing only from the
// catalogue: the checksum is there, and nothing goes without it.
let STORE = {plugins: [], error: '', safe_mode: false, loading: true};
// What a permission means for the user, in their words instead of the
// manifest's ("native" told nobody anything).
const PLUGIN_RECHTE = {
  usage: ()=>t('deine Auslastung lesen'),
  sessions: ()=>t('deine Sessionliste lesen'),
  network: ()=>t('ins Internet gehen'),
  native: ()=>t('eigenen Code auf deinem PC ausführen'),
};
function storeKarte(p){
  const rechte = (p.permissions||[]).map(r => PLUGIN_RECHTE[r] ? PLUGIN_RECHTE[r]() : r);
  const meta = [];
  if(p.author) meta.push(t('von {autor}', {autor: '@' + p.author}));
  if(p.installed) meta.push(t('Version {v} installiert', {v: p.installed}));
  else if(p.latest) meta.push(t('Version {v}', {v: p.latest}));
  const hinweis = p.error
    ? `<div class="warnnote">${ic('warn')}<span>${esc(t('Nicht geladen: {grund}', {grund: p.error}))}</span></div>`
    : (!p.latest && p.installed ? `<div class="desc">${esc(t('Von Hand abgelegt'))}</div>` : '');
  const knopf = [];
  if(p.update) knopf.push(`<button class="btn accent" onclick="storeInstall('${esc(p.id)}')">${esc(t('Auf {v} aktualisieren', {v: p.latest}))}</button>`);
  else if(!p.installed && p.installable) knopf.push(`<button class="btn accent" onclick="storeInstall('${esc(p.id)}')">${esc(t('Installieren'))}</button>`);
  if(p.installed) knopf.push(`<button class="btn" onclick="storeRemove('${esc(p.id)}', this)">${esc(t('Entfernen'))}</button>`);
  const schalter = p.installed
    ? `<div class="toggle ${p.enabled?'on':''}" title="${esc(t('Plugin ein- oder ausschalten'))}" aria-label="${esc(p.name)}" onclick="storeToggle('${esc(p.id)}', this)"></div>` : '';
  // Name, what it does and who made it on the left; what you can do with it
  // on the right, next to each other - the action used to sit under the
  // author and the version at the far other end.
  return `<div class="card store-card">
      <div class="store-row">
        <div class="store-text">
          <h2>${esc(p.name)}</h2>
          <div class="sub">${esc(p.description||'')}</div>
          <div class="desc">${esc(meta.join(' · '))}</div>
          ${rechte.length ? `<div class="desc">${esc(t('Darf: {rechte}', {rechte: rechte.join(', ')}))}</div>` : ''}
          ${hinweis}
        </div>
        <div class="store-act">${knopf.join('')}${schalter}</div>
      </div>
    </div>`;
}
function renderStore(){
  const box = document.getElementById('store-panel');
  if(!box) return;
  // The catalog is fetched on opening; reloading it by hand is rarely
  // needed, so it is a quiet link next to the intro instead of a button.
  const kopf = `<div class="store-intro">
      <span>${esc(t('Mini-Werkzeuge für den Session Browser. Nur geprüfte Plugins aus unserem Katalog.'))}</span>
      <button class="linkbtn" onclick="storeLaden(true)">${esc(t('Katalog neu laden'))}</button>
    </div>`;
  const meldung = STORE.safe_mode
    ? `<div class="card"><div class="warnnote">${ic('warn')}<span>${esc(t('Plugins sind aus: die App wurde mit gedrückter Shift-Taste gestartet.'))}</span></div></div>`
    // Say what to do; the technical reason stays in the tooltip.
    : (STORE.error ? `<div class="card"><div class="warnnote" title="${esc(STORE.error)}">${ic('warn')}<span>${esc(t('Der Katalog ist gerade nicht erreichbar. Prüfe die Internetverbindung und lade ihn neu.'))}</span></div></div>` : '');
  // Before the first answer the list is empty because it is still loading,
  // not because the catalogue is empty.
  const liste = (STORE.plugins||[]).map(storeKarte).join('')
    || `<div class="card"><div class="sub">${esc(STORE.loading ? t('Katalog wird geladen…') : t('Noch keine Plugins im Katalog.'))}</div></div>`;
  box.innerHTML = kopf + meldung + liste;
  const zahl = (STORE.plugins||[]).filter(p=>p.installed).length;
  document.getElementById('store-count').textContent = zahl ? t('{n} installiert', {n: zahl}) : '';
}
async function storeLaden(erzwingen){
  try{ STORE = await api.plugin_store(!!erzwingen) || STORE; }catch(e){}
  STORE.loading = false;
  noteStoreUpdates(STORE);
  renderStore();
}
// Toasts name the plugin as the store shows it, not by its id.
function storeName(id){
  const p=(STORE.plugins||[]).find(x=>x.id===id);
  return (p && p.name) || id;
}
async function storeInstall(id){
  const r = await api.plugin_install(id, '');
  if(r && r.ok){ toast(t('{name} installiert ✓', {name: storeName(id)})); await pluginsNeuLaden(); }
  else toast(t('Hat nicht geklappt: {grund}', {grund: (r&&r.error)||'?'}));
  await storeLaden(false);
}
// Removing deletes the plugin and what it stored. The first click only asks,
// in the button itself; a second click within a few seconds removes.
async function storeRemove(id, btn){
  if(btn && !btn.dataset.sure){
    btn.dataset.sure='1'; btn.classList.add('danger');
    btn.textContent=t('Wirklich entfernen?');
    setTimeout(()=>{ if(btn.isConnected){ delete btn.dataset.sure; btn.classList.remove('danger'); btn.textContent=t('Entfernen'); } }, 4000);
    return;
  }
  return storeRemoveNow(id);
}
async function storeRemoveNow(id){
  const r = await api.plugin_remove(id);
  if(r && r.ok){ toast(t('{name} entfernt', {name: storeName(id)})); await pluginsNeuLaden(); }
  await storeLaden(false);
}
async function storeToggle(id, el){
  const an = !el.classList.contains('on');
  el.classList.toggle('on', an);
  try{ await api.plugin_set_enabled(id, an); }catch(e){}
  await pluginsNeuLaden();
  await storeLaden(false);
}

// ---- Plugins in the window ------------------------------------------------
// A plugin gets a container and a csb object, nothing else: no api, no access
// to STATE. Whatever data it needs it fetches through csb.call(), and what is
// allowed there is in its manifest.
//
// Every entry point is wrapped - a plugin that stumbles shows a message and
// disappears from the bar instead of taking the window with it.
let PLUGINS = [];
function pluginSchnittstelle(p, el){
  return {
    id: p.id, version: p.version, el: el, t: t,
    call: (methode, args) => api.plugin_call(p.id, methode, args || {}),
    toast: (text) => toast(text),
    onEnter: (fn) => { p._enter = fn; },
    onLeave: (fn) => { p._leave = fn; },
    // On the right in the header, as the buddy and Clawdmeter use it.
    setStatus: (text) => {
      const el2 = document.getElementById('plugin-status-' + p.id);
      if(el2) el2.textContent = text || '';
    },
  };
}
function pluginAbschalten(p, fehler){
  // Where was the user? After removing, that can't be read any more - and
  // without this question the window is left empty, because the view taken
  // away was the open one.
  const war = activeViewId();
  p._enter = null; p._leave = null;
  p.laufzeitfehler = String(fehler).slice(0, 200);
  const i = VIEWS.findIndex(v => v.id === 'plugin:' + p.id);
  if(i >= 0) VIEWS.splice(i, 1);
  const el = document.getElementById('view-plugin-' + p.id);
  if(el) el.remove();
  if(war === 'plugin:' + p.id) switchView(VIEWS[0] && VIEWS[0].id);
  else renderTabs(war);
  toast(t('Plugin „{name}“ abgeschaltet: {grund}', {name: p.name, grund: p.laufzeitfehler}));
}
async function startePlugin(p){
  let paket;
  try{ paket = await api.plugin_ui(p.id); }catch(e){ return; }
  const quelle = (paket && paket.js) || '';
  if(!quelle) return;
  // The plugin brings its own texts; they go into the same table so csb.t()
  // doesn't differ from t().
  if(paket.i18n && I18N.table) Object.assign(I18N.table, paket.i18n);
  const leiste = document.getElementById('shortcutbar');
  const el = document.createElement('div');
  el.className = 'view'; el.id = 'view-plugin-' + p.id;
  // The same header as every built-in tab - a plugin shouldn't be recognisable
  // as one by it. The name goes through t(), the plugin's table is already
  // mixed in above.
  el.innerHTML = `<div class="head">
      <h1 class="titlewrap"><span class="hlogo kopfsymbol">${kopfSymbolHtml('plugin')}</span>`
    + `<span>${esc(t(p.name))}</span></h1>
      <div class="count" id="plugin-status-${esc(p.id)}"></div>
    </div>
    <div class="settings" id="plugin-panel-${esc(p.id)}"></div>`;
  leiste.parentNode.insertBefore(el, leiste);
  const panel = el.querySelector('#plugin-panel-' + p.id);
  try{
    // Runs in the window, not in a sandbox - that's why plugins come only from
    // the reviewed catalogue.
    (new Function('csb', quelle))(pluginSchnittstelle(p, panel));
  }catch(e){
    el.remove();
    p.laufzeitfehler = String(e).slice(0, 200);
    return;
  }
  registerView({
    id: 'plugin:' + p.id, label: p.name, el: el.id, plugin: p.id,
    onEnter: () => { if(p._enter){ try{ p._enter(); }catch(e){ pluginAbschalten(p, e); } } },
    onLeave: () => { if(p._leave){ try{ p._leave(); }catch(e){ pluginAbschalten(p, e); } } },
  });
}
// After installing, removing or toggling: clear all plugin tabs and rebuild
// them. No app restart is needed for that.
async function pluginsNeuLaden(){
  const war = activeViewId();
  for(let i=VIEWS.length-1; i>=0; i--){
    if(VIEWS[i].plugin){
      const el = document.getElementById(VIEWS[i].el);
      if(el) el.remove();
      VIEWS.splice(i, 1);
    }
  }
  await ladePlugins();
  if(viewById(war)) switchView(war); else switchView(VIEWS[0] && VIEWS[0].id);
}
async function ladePlugins(){
  let st;
  try{ st = await api.plugins_state(); }catch(e){ return; }
  PLUGINS = (st && st.plugins) || [];
  if(st && st.safe_mode) return;
  for(const p of PLUGINS){
    if(p.enabled && !p.error) await startePlugin(p);
  }
  // Settings belong at the end, no matter how many plugins are added.
  const i = VIEWS.findIndex(v => v.id === 'settings');
  if(i >= 0) VIEWS.push(VIEWS.splice(i, 1)[0]);
  renderTabs(activeViewId());
}

// Keyboard shortcuts per view. Deliberately only what the keydown handler and
// the mouse bindings can really do - a footer that invents shortcuts is worse
// than none. F11 works everywhere and so is shown everywhere.
function renderShortcutBar(v){
  const bar = document.getElementById('shortcutbar');
  if(!bar) return;
  const list = (viewById(v) || {}).shortcuts || [];
  // Translate both halves: „Doppelklick" is just as much a word as what
  // follows - translating only „resume" looked half finished.
  // A key may be a list: several ways to do the same thing share one entry.
  bar.innerHTML = list.map(([k, was])=>
    `<span>${(Array.isArray(k) ? k : [k]).map(x=>`<kbd>${esc(t(x))}</kbd>`).join('')}${esc(t(was))}</span>`).join('');
}
async function refreshBuddyStatus(){
  if(document.hidden) return;
  try{
    const d = await api.buddy_state();
    if(!d) return;
    const b = d.config || {};
    let s;
    if (!d.have_sprites) s = t('Sprite-Daten fehlen – bitte neu installieren.');
    else if (!b.enabled) s = t('Buddy aus');
    else if (!d.running) s = t('Startet…');
    else if (d.reason) s = t('Buddy läuft · {grund}', {grund: d.reason});
    else s = t('Buddy läuft');
    const el = document.getElementById('buddy-status');
    if(el) el.textContent = s;
  }catch(_){}
}

async function doRefresh(btn){if(btn)btn.disabled=true; ingest(await api.refresh()); render(); updateDetail(); if(btn)btn.disabled=false;}
// The result of resuming used to be dropped: when the terminal could not be
// started, nothing happened and nothing said why.
async function resumeWithFeedback(s){
  let r=null;
  try{ r=await api.resume(s.id,s.cwd,s.project||''); }catch(e){ r={ok:false, error:String(e)}; }
  if(r && r.ok===false) toast(t('Konnte die Session nicht öffnen: {grund}', {grund: r.error||'?'}));
  else toast(t('Session wird geöffnet…'));
}
async function doResume(){const s=getSel(); if(!s)return; await resumeWithFeedback(s);}
async function doResumeRow(id){clearTimeout(DESELECT_T); const s=sessions.find(x=>x.id===id); if(!s)return; selected=id; render(); await resumeWithFeedback(s);}

// ---- Right-click menu on a row -----------------------------------------------
// The footer and the onboarding promised it, but right-click did nothing.
// Everything in it is also reachable from the panel or a shortcut.
let MENU_VORHER = null;
function openRowMenu(e){
  const row=e.target.closest('[data-id]');
  if(!row) return;
  e.preventDefault();
  openRowMenuAt(row.dataset.id, e.clientX, e.clientY);
}
function openRowMenuAt(id, x, y){
  clearTimeout(DESELECT_T);
  MENU_VORHER = document.activeElement;
  selected=id; render();
  const m=document.getElementById('ctxmenu');
  m.innerHTML=[
    ['resume', t('Fortsetzen'), 'Enter'],
    ['rename', t('Umbenennen'), 'F2'],
    ['color', t('Farbe'), ''],
    ['copy', t('Session-ID kopieren'), ''],
    null,
    ['hide', t('Ordner ausblenden'), ''],
  ].map(i=> i ? `<button role="menuitem" tabindex="-1" data-act="${i[0]}">${esc(i[1])}${i[2]?`<kbd>${esc(i[2])}</kbd>`:''}</button>` : '<hr role="separator">').join('');
  m.classList.add('show');
  const w=m.offsetWidth, h=m.offsetHeight;
  // Pointer and box coordinates are in screen pixels; with a larger text
  // size the page is zoomed, so convert to the page's own pixels.
  const z=zoomF(); x/=z; y/=z;
  m.style.left=Math.max(8, Math.min(x, innerWidth/z-w-8))+'px';
  m.style.top=Math.max(8, Math.min(y, innerHeight/z-h-8))+'px';
  m.querySelector('button').focus();
}
function closeRowMenu(){
  const m=document.getElementById('ctxmenu');
  if(!m.classList.contains('show')) return;
  m.classList.remove('show');
  const z=MENU_VORHER; MENU_VORHER=null;
  if(m.contains(document.activeElement)){
    const tb=document.getElementById('tbody');
    (z && z.isConnected && z!==document.body ? z : tb).focus({preventScroll:true});
  }
}
// Keyboard: the context-menu key or Shift+F10 opens the menu for the selected
// row; inside it the arrows, Home and End move, Tab closes it.
document.addEventListener('keydown', e=>{
  const m=document.getElementById('ctxmenu');
  if(m.classList.contains('show')){
    const items=[...m.querySelectorAll('button')], i=items.indexOf(document.activeElement);
    let n=-1;
    if(e.key==='ArrowDown') n=(i+1)%items.length;
    else if(e.key==='ArrowUp') n=(i-1+items.length)%items.length;
    else if(e.key==='Home') n=0;
    else if(e.key==='End') n=items.length-1;
    else if(e.key==='Tab'){ e.preventDefault(); closeRowMenu(); return; }
    if(n>=0){ e.preventDefault(); e.stopImmediatePropagation(); items[n].focus(); }
    return;
  }
  if((e.key==='ContextMenu' || (e.shiftKey && e.key==='F10')) && activeViewId()==='sessions'
     && selected && !document.querySelector('.overlay.show')){
    const row=document.querySelector(`.tbody [data-id="${selected}"]`);
    if(!row) return;
    e.preventDefault();
    const r=row.getBoundingClientRect();
    openRowMenuAt(selected, r.left+40, r.bottom-4);
  }
}, true);
document.addEventListener('click', e=>{
  const b=e.target.closest('#ctxmenu button');
  closeRowMenu();
  if(!b) return;
  ({resume:doResume, rename:openRename, color:openColor, copy:doCopy, hide:hideCurrent})[b.dataset.act]();
});
document.addEventListener('keydown', e=>{ if(e.key==='Escape') closeRowMenu(); });
window.addEventListener('blur', closeRowMenu);
async function doCopy(){const s=getSel(); if(!s)return; await api.copy(s.id); toast(t('Session-ID kopiert ✓'));}

/* ---- Colour ---- */
function buildSwatches(){
  const html=COLORS.map(c=>`<div class="sw" style="background:${c}" onclick="setColor('${c}')"></div>`).join('');
  document.getElementById('color-swatches').innerHTML=html;
}
function openColor(){const s=getSel(); if(!s)return;
  const start=s.color||STATE.settings.accent||'#6c6cff';
  const v=hex2hsv(start); CP.h=v.h; CP.s=v.s||1; CP.v=(v.v===undefined?1:v.v); cpRender();
  document.getElementById('overlay-color').classList.add('show');}
async function setColor(c){const s=getSel(); if(!s){closeOverlay('overlay-color');return;}
  ingest(await api.set_color(s.id,c)); render(); updateDetail(); closeOverlay('overlay-color');}

/* custom colour picker (HSV) */
let CP={h:250,s:1,v:1}, CPdrag=false;
function hsv2hex(h,s,v){h/=360;let i=Math.floor(h*6),f=h*6-i,p=v*(1-s),q=v*(1-f*s),t=v*(1-(1-f)*s),r,g,b;
  switch(i%6){case 0:r=v,g=t,b=p;break;case 1:r=q,g=v,b=p;break;case 2:r=p,g=v,b=t;break;
    case 3:r=p,g=q,b=v;break;case 4:r=t,g=p,b=v;break;default:r=v,g=p,b=q;}
  const z=x=>('0'+Math.round(x*255).toString(16)).slice(-2); return '#'+z(r)+z(g)+z(b);}
function hex2hsv(hex){hex=(hex||'').replace('#',''); if(hex.length===3)hex=hex.split('').map(c=>c+c).join('');
  let r=parseInt(hex.substr(0,2),16)/255,g=parseInt(hex.substr(2,2),16)/255,b=parseInt(hex.substr(4,2),16)/255;
  if(isNaN(r))return{h:250,s:1,v:1};
  let mx=Math.max(r,g,b),mn=Math.min(r,g,b),d=mx-mn,h=0;
  if(d){if(mx===r)h=((g-b)/d+6)%6;else if(mx===g)h=(b-r)/d+2;else h=(r-g)/d+4;h*=60;}
  return {h:h, s:mx?d/mx:0, v:mx};}
function cpHex(){return hsv2hex(CP.h,CP.s,CP.v);}
function cpRender(){
  const sv=document.getElementById('cp-sv'); if(!sv)return;
  sv.style.background='hsl('+CP.h+',100%,50%)';
  const dot=document.getElementById('cp-sv-dot');
  dot.style.left=(CP.s*100)+'%'; dot.style.top=((1-CP.v)*100)+'%';
  const hex=cpHex();
  document.getElementById('cp-prev').style.background=hex;
  document.getElementById('cp-hex').value=hex;
  document.getElementById('cp-hue').value=CP.h;
}
function cpPick(e){const sv=document.getElementById('cp-sv'),r=sv.getBoundingClientRect();
  CP.s=Math.max(0,Math.min(1,(e.clientX-r.left)/r.width));
  CP.v=Math.max(0,Math.min(1,1-(e.clientY-r.top)/r.height)); cpRender();}
function cpDown(e){CPdrag=true; try{e.target.setPointerCapture(e.pointerId);}catch(_){} cpPick(e);}
function cpHexIn(v){const x=hex2hsv(v); CP.h=x.h; CP.s=x.s; CP.v=x.v; cpRender();}

/* ---- Rename ---- */
function openRename(){const s=getSel(); if(!s)return;
  const i=document.getElementById('rename-input'); i.value=s.display_title;
  document.getElementById('overlay-rename').classList.add('show'); setTimeout(()=>{i.focus();i.select();},50);}
async function saveRename(){const s=getSel(); if(!s)return;
  ingest(await api.rename(s.id,document.getElementById('rename-input').value)); render(); updateDetail(); closeOverlay('overlay-rename');}
async function resetTitle(){
  const s=getSel(); if(!s) return;
  ingest(await api.rename(s.id,''));   // empty title = delete the override -> auto title
  render(); updateDetail(); closeOverlay('overlay-rename');
  toast(t('Standard-Titel wiederhergestellt'));
}
function closeOverlay(id){document.getElementById(id).classList.remove('show');}
// Dialogs for keyboard and screen readers: on opening the focus moves into
// the dialog (its input, else the dialog itself - not a button, so a stray
// Enter can't answer a dialog that opened on its own), Tab stays inside, and
// on closing it returns to where it was.
let OVERLAY_VORHER = null;
function overlayFocusables(o){
  return [...o.querySelectorAll('input,select,textarea,button,[tabindex]:not([tabindex="-1"])')]
    .filter(el=>!el.disabled && el.offsetParent !== null);
}
new MutationObserver(list=>{
  list.forEach(m=>{
    const o = m.target;
    if(!o.classList || !o.classList.contains('overlay')) return;
    const pop = o.querySelector('.pop');
    if(pop && !pop.hasAttribute('role')){
      pop.setAttribute('role','dialog'); pop.setAttribute('aria-modal','true');
      pop.tabIndex = -1;
      const h = pop.querySelector('h3');
      if(h){ if(!h.id) h.id = o.id + '-title'; pop.setAttribute('aria-labelledby', h.id); }
    }
    const offen = o.classList.contains('show');
    if(offen && !o.contains(document.activeElement)){
      OVERLAY_VORHER = document.activeElement;
      setTimeout(()=>{
        if(o.contains(document.activeElement)) return;
        const ziel = overlayFocusables(o).find(el=>el.matches('input[type=text],input:not([type]),textarea'))
                  || pop;
        if(ziel) ziel.focus({preventScroll:true});
      }, 0);
    } else if(!offen && OVERLAY_VORHER && !document.querySelector('.overlay.show')){
      const z = OVERLAY_VORHER; OVERLAY_VORHER = null;
      if(z && z.isConnected && z.focus) z.focus();
    }
  });
}).observe(document.body, {subtree:true, attributes:true, attributeFilter:['class']});
document.addEventListener('keydown', e=>{
  if(e.key !== 'Tab') return;
  const o = document.querySelector('.overlay.show');
  if(!o) return;
  const f = overlayFocusables(o);
  if(!f.length){ e.preventDefault(); return; }
  const i = f.indexOf(document.activeElement);
  if(e.shiftKey && i <= 0){ e.preventDefault(); f[f.length-1].focus(); }
  else if(!e.shiftKey && (i === -1 || i === f.length-1)){ e.preventDefault(); f[0].focus(); }
});
// A click on the dark area around a dialog closes it, like Esc - for the
// same dialogs that only ask for input.
const OVERLAYS_LEICHT = ['overlay-color','overlay-rename','overlay-buddy-win','overlay-update'];
document.addEventListener('mousedown', e=>{
  const o = e.target;
  if(o.classList && o.classList.contains('overlay') && OVERLAYS_LEICHT.includes(o.id)) closeOverlay(o.id);
});

/* ---- Buddy ---- */
let BUDDY=null;   // loaded on first opening
let BUDDY_PREVIEWS={};  // {animName: dataURL} - cache so previews don't flicker on re-render
let BUDDY_MON_CACHE=[]; // keep the monitor list between re-renders - prevents a layout jump
async function renderBuddy(){
  const data = await api.buddy_state();
  BUDDY = data;
  const b = data.config || {};
  const anims = data.anims || [];
  const previewName = data.preview_name || 'idle breathe';
  const previewSrc = data.preview || '';
  // Header preview (miniature in the title)
  // The heading gets the cut-out version, not the full 20x20 frame - otherwise a
  // small blob sits in a black square.
  const hp = document.getElementById('buddy-heading-preview');
  if (hp) { try { hp.src = await api.buddy_icon(previewName); } catch(e){} }

  let statusTxt;
  if (!data.have_sprites) statusTxt = t('Sprite-Daten fehlen – bitte neu installieren.');
  else if (!b.enabled) statusTxt = t('Buddy aus');
  else if (!data.running) statusTxt = t('Startet…');
  else if (data.reason) statusTxt = t('Buddy läuft · {grund}', {grund: data.reason});
  else statusTxt = t('Buddy läuft');
  document.getElementById('buddy-status').textContent = statusTxt;

  const size = Math.max(2, Math.min(10, +b.size||4));
  const opacity = Math.max(20, Math.min(100, +b.opacity||100));
  const vis = b.visibility || 'always';
  const target = b.target_window || '';

  // Animation preview grid (click = play briefly on the real buddy)
  const previewList = anims.map(a=>{
    const cached = BUDDY_PREVIEWS[a.name] || '';
    const srcAttr = cached ? `src="${cached}"` : '';
    return `<div class="ba-cell" title="${esc(t('{name} · {n} Frames · Klick zum Vorspielen', {name: animLabel(a.name), n: a.frames}))}" onclick="buddyPickAnim('${esc(a.name)}', this)">
      <img data-anim="${esc(a.name)}" ${srcAttr} alt="${esc(animLabel(a.name))}">
      <div class="ba-name">${esc(animLabel(a.name))}</div>
    </div>`;
  }).join('');

  document.getElementById('buddy-panel').innerHTML=`
    <div class="card">
      <div class="ba-headline">
        <div>
          <h2>${ic('buddy')}Dein kleiner Buddy auf dem Desktop</h2>
          <div class="sub">Ein kleiner animierter Clawd sitzt auf deinem Desktop, immer im Vordergrund. Zieh ihn mit der Maus, wohin du magst. Rechts- oder Doppelklick schickt ihn kurz weg; beim nächsten neuen Claude-Terminal kommt er von selbst zurück.</div>
        </div>
        <div class="ba-toggle">
          <div class="toggle ${b.enabled?'on':''}" onclick="buddyToggle()"></div>
        </div>
      </div>
    </div>

    <div class="ba-off-hint ${b.enabled?'':'show'}">
      ${ic('info')}<span>Der Buddy ist aus. Schalte ihn oben ein, dann kannst du festlegen, wann und wo er erscheint.</span>
    </div>

    <div class="ba-sub ${b.enabled?'':'off'}">
    <div class="card">
      <h2>${ic('clock')}Wann sichtbar</h2>
      <div class="sub">Wann der Buddy auf dem Desktop erscheint.</div>
      <div class="ba-vis">
        <label class="ba-radio"><input type="radio" name="ba-vis" ${vis==='when_claude'?'checked':''} onchange="buddySet('visibility','when_claude')"> <span>Nur wenn Claude Code läuft <em class="ba-dim">(erkennt Terminal + <code>claude.exe</code>)</em></span></label>
        <label class="ba-radio"><input type="radio" name="ba-vis" ${vis==='always'?'checked':''} onchange="buddySet('visibility','always')"> <span>Immer sichtbar</span></label>
        <label class="ba-radio"><input type="radio" name="ba-vis" ${vis==='when_window'?'checked':''} onchange="buddySet('visibility','when_window')"> <span>Nur wenn ein bestimmtes Fenster vorne ist</span></label>
      </div>
      <!-- Only shown for the option it belongs to; greyed out it read like a
           broken field. -->
      <div class="ba-window-box" ${vis==='when_window'?'':'hidden'}>
      <div class="ba-window">
        <input type="text" id="ba-target" placeholder="z. B. „claude“ oder ein Teil des Fenstertitels" value="${esc(target)}"
               onchange="buddySet('target_window', this.value)">
        <button class="btn" onclick="buddyPickWindow()">Aus offenen Fenstern wählen…</button>
      </div>
      <div class="ba-hint">Passt zu jedem Fenster, dessen Titel den eingegebenen Text enthält (Groß-/Kleinschreibung egal).</div>
      </div>
    </div>

    <div class="card">
      <h2>${ic('wand')}Aussehen &amp; Position</h2>
      <div class="sub">Größe und Deckkraft ändern sich sofort. Für die Position wähle eine Ecke oder Kante – oder ziehe den Buddy per „Platzieren“ frei hin (Bewegung rastet aufs Raster und schnappt am Bildschirmrand).</div>

      <div class="ba-slider">
        <label>Größe <span class="ba-val" id="ba-size-val">${size*20} px</span></label>
        <input type="range" min="2" max="10" step="1" value="${size}" style="--p:${(size-2)/8*100}%" oninput="rangeFill(this); buddyLive('size', +this.value)" onchange="buddySet('size', +this.value)">
      </div>
      <div class="ba-slider">
        <label>Deckkraft <span class="ba-val" id="ba-op-val">${pctText(opacity)}</span></label>
        <input type="range" min="20" max="100" step="5" value="${opacity}" style="--p:${(opacity-20)/80*100}%" oninput="rangeFill(this); buddyLive('opacity', +this.value)" onchange="buddySet('opacity', +this.value)">
      </div>

      <div class="ba-frame-row">
        <div class="ba-frame-styles">
          <span class="ba-frame-lbl">Rahmen</span>
          ${[
            ['off','Aus'],
            ['classic','Webcam'],
          ].map(([v,l])=>{
            const cur = (b.frame_style==='webcam'?'classic':(b.frame_style||'off'));
            const active = (cur===v)?'active':'';
            return `<button class="ba-style ${active}" onclick="buddySet('frame_style','${v}')">${l}</button>`;
          }).join('')}
        </div>
        <div class="ba-frame-colors" ${(!b.frame_style || b.frame_style==='off')?'hidden':''}>
          ${['#ec7456','#6c6cff','#3ecf8e','#4aa3ff','#ffb454','#ff6b6b','#c08cff','#34d6c8','#ffffff']
             .map(c=>`<div class="ba-fc ${b.frame_color===c?'active':''}" role="button" title="Rahmenfarbe" aria-label="Rahmenfarbe" style="background:${c}" onclick="buddySet('frame_color','${c}')"></div>`).join('')}
        </div>
      </div>
      <div class="ba-frame-label ${(b.frame_style==='classic'||b.frame_style==='webcam')?'':'hidden'}">
        <label>Name im Webcam-Rahmen <input type="text" maxlength="7" value="${esc(b.frame_label||'CLAWD')}" onchange="buddySet('frame_label', this.value)"></label>
      </div>

      <div class="ba-anchor-row">
        <div class="ba-anchor-lbl">Schnell platzieren</div>
        <div class="ba-monitor-tabs" id="ba-mon-tabs"></div>
        <div class="ba-anchor-grid">
          <button class="ba-anchor" title="Oben links" aria-label="Oben links"   onclick="buddyAnchor('tl')"></button>
          <button class="ba-anchor" title="Oben Mitte" aria-label="Oben Mitte"   onclick="buddyAnchor('tc')"></button>
          <button class="ba-anchor" title="Oben rechts" aria-label="Oben rechts"  onclick="buddyAnchor('tr')"></button>
          <button class="ba-anchor" title="Mitte links" aria-label="Mitte links"  onclick="buddyAnchor('ml')"></button>
          <button class="ba-anchor" title="Mitte" aria-label="Mitte"        onclick="buddyAnchor('c')"></button>
          <button class="ba-anchor" title="Mitte rechts" aria-label="Mitte rechts" onclick="buddyAnchor('mr')"></button>
          <button class="ba-anchor" title="Unten links" aria-label="Unten links"  onclick="buddyAnchor('bl')"></button>
          <button class="ba-anchor" title="Unten Mitte" aria-label="Unten Mitte"  onclick="buddyAnchor('bc')"></button>
          <button class="ba-anchor" title="Unten rechts" aria-label="Unten rechts" onclick="buddyAnchor('br')"></button>
        </div>
      </div>

      <div class="ba-actions">
        <button class="btn accent" onclick="buddyPlace()">Buddy platzieren…</button>
      </div>
    </div>
    </div>

    <div class="card">
      <h2>${ic('play')}Animationen ausprobieren</h2>
      <div class="sub">Normalerweise wählt der Buddy die Animation automatisch nach dem, was in deinen Sessions passiert. Klick eine Animation an, um sie kurz auf dem echten Buddy vorzuspielen.</div>
      <div class="ba-grid">${previewList}</div>
      <div class="row2 ba-party-row">
        <div><div class="lbl">Party-Modus</div>
          <div class="desc">Der Buddy tanzt nur noch, statt zu zeigen, was Claude gerade macht.</div></div>
        <div class="toggle ${b.party?'on':''}" onclick="buddySetToggle('party')"></div>
      </div>
    </div>
  `;
  translateDom(document.getElementById('buddy-panel'));

  // Load BMP previews for all anims (only if not in the cache)
  document.querySelectorAll('#buddy-panel img[data-anim]').forEach(async img=>{
    const n = img.dataset.anim;
    if(img.src) return;   // already filled from the cache
    const src = await api.buddy_preview(n);
    BUDDY_PREVIEWS[n] = src;
    img.src = src;
  });
  // Render the monitor tabs right away from the cache so there's no layout
  // jump
  if(BUDDY_MON_CACHE.length){ renderMonitorTabs(BUDDY_MON_CACHE); }
  buddyLoadMonitors();
}
function renderMonitorTabs(mons){
  const box = document.getElementById('ba-mon-tabs');
  if(!box) return;
  if(!mons || !mons.length){ box.innerHTML=''; return; }
  if(BUDDY_MON_IDX!==null && BUDDY_MON_IDX >= mons.length) BUDDY_MON_IDX=null;
  const tabs = mons.map(m=>{
    const active = (BUDDY_MON_IDX===m.idx)?'active':'';
    return `<button class="ba-monitor-tab ${active}" onclick="buddyPickMonitor(${m.idx})">${esc(m.label)}</button>`;
  }).join('');
  const auto = (BUDDY_MON_IDX===null)?'active':'';
  box.innerHTML = `<button class="ba-monitor-tab ${auto}" onclick="buddyPickMonitor(null)" title="${t('Ecke/Kante auf dem Monitor unter dem Buddy')}">aktuell</button>` + tabs;
  translateDom(box);
}

async function buddyToggle(){
  const b = (BUDDY&&BUDDY.config)||{};
  const next = !b.enabled;
  await api.buddy_set('enabled', next);
  await renderBuddy();
  toast(next ? t('Buddy an ✓') : t('Buddy aus'));
}
async function buddySet(key, value){
  await api.buddy_set(key, value);
  renderBuddy();
}
async function buddySetToggle(key){
  const b=(BUDDY&&BUDDY.config)||{};
  await api.buddy_set(key, !b[key]);
  renderBuddy();
}
function buddyLive(key, value){
  const v = document.getElementById(key==='size'?'ba-size-val':'ba-op-val');
  if(v) v.textContent = (key==='size') ? (value*20)+' px' : pctText(value);
}
async function buddyPlace(){
  await api.buddy_place();
}
async function buddyPickAnim(name, cell){
  // With the buddy off there is nothing on the desktop to play it on. (The
  // app used to switch the buddy on for good here, while the switch above
  // still said off.)
  if(BUDDY && BUDDY.config && !BUDDY.config.enabled){
    toast(t('Schalte den Buddy oben ein, dann spielt er die Animation auf dem Desktop.'));
    return;
  }
  // Short feedback in the grid + the buddy plays the anim for 3.5 s on the
  // desktop
  document.querySelectorAll('#buddy-panel .ba-cell').forEach(el=>el.classList.remove('active'));
  if(cell) cell.classList.add('active');
  setTimeout(()=>{ if(cell) cell.classList.remove('active'); }, 3600);
  const hp = document.getElementById('buddy-heading-preview');
  if(hp){ hp.src = await api.buddy_icon(name); }
  await api.buddy_preview_anim(name);
  toast(t('Buddy zeigt: {name}', {name: animLabel(name)}));
}
let BUDDY_MON_IDX = null;   // Selection in the monitor picker (null = current one under the buddy)
async function buddyAnchor(pos){
  const st = await api.buddy_anchor(pos, BUDDY_MON_IDX);
  BUDDY = st;
  renderBuddy();
}
async function buddyLoadMonitors(){
  const mons = await api.buddy_monitors();
  BUDDY_MON_CACHE = mons || [];
  renderMonitorTabs(BUDDY_MON_CACHE);
}
function buddyPickMonitor(idx){
  BUDDY_MON_IDX = idx;
  renderMonitorTabs(BUDDY_MON_CACHE);
}
async function buddyPickWindow(){
  const list = await api.buddy_windows();
  if(!list || !list.length){ toast(t('Keine Fenster gefunden.')); return; }
  // Simple overlay menu
  // data-win, not data-t: data-t is reserved for translations, otherwise the
  // translation pass would overwrite the window titles.
  const html = list.map(w=>`<div class="ba-wlist-row" onclick="buddyChoseWindow(this.dataset.win)" data-win="${esc(w)}">${esc(w)}</div>`).join('');
  const box = document.getElementById('overlay-buddy-win');
  box.querySelector('.ba-wlist').innerHTML = html;
  box.classList.add('show');
}
async function buddyChoseWindow(title){
  document.getElementById('ba-target').value = title;
  closeOverlay('overlay-buddy-win');
  await api.buddy_set('target_window', title);
  await api.buddy_set('visibility', 'when_window');
  renderBuddy();
}

/* ---- Settings ---- */
function renderSettings(){
  const st=STATE.settings, found=STATE.found, pdir=STATE.projects_dir||t('(nicht gesetzt)');
  const hidden=st.hidden_folders||[];
  const hl = hidden.length ? hidden.map((f,i)=>`<li><span class="pfad" data-raw title="${esc(f)}">${esc(f)}</span><button class="btn mini" onclick="unhideIdx(${i})">${esc(t('Einblenden'))}</button></li>`).join('')
    : '<li class="none">Keine</li>';
  // The same choice as in the onboarding (settings had 8 colours, the
  // onboarding 10).
  const swl = OB_ACCENTS.map(c=>`<div class="sw ${st.accent===c?'active':''}" style="background:${c}" onclick="setAccent('${c}')"></div>`).join('');
  const bgl = BG_TONES.map(tone=>`<div class="sw ${st.bg_base===tone.base?'active':''}" style="background:${tone.base==='system' ? `linear-gradient(135deg, ${HELL_STANDARD} 50%, ${shade(DUNKEL_STANDARD,0.42)} 50%)` : isLightBase(tone.base)?tone.base:shade(tone.base,0.42)}" title="${t(tone.name)}" onclick="setBg('${tone.base}')"></div>`).join('');
  document.getElementById('settings').innerHTML=`
    <div class="secthead" id="sect-datenquelle">Datenquelle</div>

    <div class="card">
      <h2>${ic('folder')}Sessions-Ordner</h2>
      <div class="sub">Wo Claude die Session-Dateien speichert. Wird automatisch gesucht, lässt sich aber überschreiben.</div>
      <div class="field">
        <input type="text" id="pdir" value="${esc(pdir)}" readonly>
        <span class="badge ${found?'ok':'no'}">${found?'Gefunden':'Nicht gefunden'}</span>
        <button class="btn" onclick="browseFolder()">Durchsuchen…</button>
        <button class="btn" onclick="autoDetect()">Auto</button>
      </div>
    </div>

    <div class="card">
      <h2>${ic('hidden')}Ausgeblendete Ordner</h2>
      <div class="row2">
        <div><div class="lbl">Heimatordner ausblenden</div>
          <div class="desc">${t('Sessions direkt in {ordner} verstecken (Unterordner bleiben sichtbar).', {ordner: esc(STATE.home)})}</div></div>
        <div class="toggle ${st.hide_home?'on':''}" onclick="toggleHome(this)"></div>
      </div>
      <div class="sub abstand-klein">Sessions in diesen Ordnern werden komplett ausgeblendet.</div>
      ${hidden.length ? `<ul class="hiddenlist">${hl}</ul>` : ''}
      <button class="btn abstand-klein" onclick="hideCurrent()">+ Ordner der gewählten Session ausblenden</button>
    </div>

    <div class="secthead" id="sect-darstellung">${t('Darstellung')}</div>

    <div class="card">
      <h2>${ic('globe')}${t('Sprache und Text')}</h2>
      <div class="row2">
        <div><div class="lbl">${t('Sprache der Oberfläche')}</div>
          <div class="desc">${t('„Automatisch“ richtet sich nach Windows: deutsche Oberfläche auf deutschen Systemen, sonst Englisch.')}</div></div>
        <select class="sel-input" onchange="setLanguage(this.value)">
          <option value="auto" ${(st.language||'auto')==='auto'?'selected':''}>${t('Automatisch')}</option>
          <option value="de" ${st.language==='de'?'selected':''}>Deutsch</option>
          <option value="en" ${st.language==='en'?'selected':''}>English</option>
        </select>
      </div>
      <div class="row2">
        <div><div class="lbl">${t('Textgröße')}</div>
          <div class="desc">${t('Vergrößert die ganze Oberfläche.')}</div></div>
        <select class="sel-input" onchange="setTextScale(+this.value)">
          ${[[100,t('Normal')],[115,t('Groß')],[130,t('Sehr groß')]].map(([v,l])=>
            `<option value="${v}" ${(+st.text_scale||100)===v?'selected':''}>${l}</option>`).join('')}
        </select>
      </div>
    </div>

    <div class="card">
      <h2>${ic('palette')}Farben</h2>
      <div class="lbl">Akzentfarbe</div>
      <div class="sub">Farbe für Buttons, Auswahl und Hervorhebungen.</div>
      <div class="swatches">${swl}</div>
      <div class="lbl abstand">Hintergrund</div>
      <div class="sub">Grundton der Oberfläche – Flächen, Zeilen und Ränder werden daraus abgeleitet.</div>
      <div class="swatches">${bgl}</div>
    </div>

    <div class="card">
      <h2>${ic('columns')}Spalten</h2>
      <div class="sub">Welche Spalten in der Tabelle erscheinen und in welcher Reihenfolge.</div>
      ${normCols().map((c,i,arr)=>`
        <div class="row2">
          <div class="lbl">${ALL_COLS[c.key].label}</div>
          <div class="inline-row">
            <button class="btn mini colmove" title="${t('Nach oben')}" aria-label="${esc(t('„{spalte}“ nach oben', {spalte: t(ALL_COLS[c.key].label)}))}" onclick="moveCol(${i},-1)" ${i===0?'disabled':''}><svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2.4"><path d="M6 15l6-6 6 6"/></svg></button>
            <button class="btn mini colmove" title="${t('Nach unten')}" aria-label="${esc(t('„{spalte}“ nach unten', {spalte: t(ALL_COLS[c.key].label)}))}" onclick="moveCol(${i},1)" ${i===arr.length-1?'disabled':''}><svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2.4"><path d="M6 9l6 6 6-6"/></svg></button>
            <div class="toggle ${c.on?'on':''}" onclick="toggleCol('${c.key}')"></div>
          </div>
        </div>`).join('')}
    </div>

    <div class="secthead" id="sect-verhalten">Verhalten</div>

    <div class="card">
      <h2>${ic('window')}Starten und Schließen</h2>
      <div class="row2">
        <div><div class="lbl">Im Hintergrund weiterlaufen</div>
          <div class="desc">Wenn aktiv, versteckt der X-Button die App nur (Icon im System-Tray unten rechts, Klick öffnet sie wieder).</div>
          ${st.close_to_tray===false ? `<div class="warnnote">${ic('warn')}<span>Das X beendet die App jetzt wirklich – Buddy, Clawdmeter und Benachrichtigungen laufen dann nicht mehr.</span></div>` : ''}</div>
        <div class="toggle ${st.close_to_tray!==false?'on':''}" onclick="toggleTray(this)"></div>
      </div>
      <div class="row2">
        <div><div class="lbl">Mit Windows starten</div>
          <div class="desc">Die App startet automatisch nach dem Anmelden – praktisch, damit der Buddy und der Tray-Modus sofort verfügbar sind.</div></div>
        <div class="toggle ${st.autostart!==false?'on':''}" onclick="toggleAutostart(this)"></div>
      </div>
      <div class="row2">
        <div><div class="lbl">Verknüpfung auf dem Desktop</div>
          <div class="desc">Legt die App als Symbol auf den Desktop oder nimmt es wieder weg. Im Startmenü bleibt sie so oder so.</div></div>
        <div class="toggle ${STATE.desktop_shortcut?'on':''}" onclick="toggleDesktopShortcut(this)"></div>
      </div>
      <!-- Quitting loses nothing, so no red warning colour: the text says
           what it does. -->
      <button class="btn abstand" onclick="reallyQuit()">App jetzt komplett beenden</button>
    </div>

    <div class="secthead" id="sect-benachrichtigungen">Benachrichtigungen</div>

    <div class="card">
      <h2>${ic('bell')}Benachrichtigungen</h2>
      <div class="row2">
        <div><div class="lbl">Bei Limit-Reset benachrichtigen</div>
          <div class="desc">Windows-Systembenachrichtigung, wenn dein Claude-Limit sich zurückgesetzt hat und du wieder loslegen kannst. Braucht den System-Tray aktiv.</div></div>
        <div class="toggle ${st.notify_limit_reset!==false?'on':''}" onclick="toggleLimitNotif(this)"></div>
      </div>
      <div class="row2">
        <div><div class="lbl">Vorwarnen, bevor das Limit voll ist</div>
          <div class="desc">Meldet sich einmal pro Limit-Fenster, sobald die Auslastung die Schwelle erreicht – zusammen mit der Angabe, wann es wieder freigeht: Uhrzeit beim 5-Stunden-Limit, verbleibende Zeit beim Wochenlimit.</div>
          ${st.notify_limit_near===false ? `<div class="warnnote">${ic('warn')}<span>Ohne Vorwarnung merkst du es erst bei 100 % – dann ist es zum Reagieren zu spät.</span></div>` : ''}</div>
        <div class="toggle ${st.notify_limit_near!==false?'on':''}" onclick="toggleLimitNear(this)"></div>
      </div>
      <div class="row2">
        <div><div class="lbl">Schwelle für die Vorwarnung</div>
          <div class="desc">Ab wie viel Prozent des Limits gewarnt wird.</div></div>
        <div><input type="number" min="10" max="100" step="5"
             value="${st.limit_warn_pct||90}" onchange="setWarnPct(this)"
             class="num-input"> %</div>
      </div>
      <div class="cardsub">${t('Clawdmeter-Akku')} · ${t('Gilt nur, wenn ein Clawdmeter verbunden ist.')}</div>
      <div class="row2">
        <div><div class="lbl">Warnen, wenn der Akku zur Neige geht</div>
          <div class="desc">Meldet sich einmal, sobald der Akku des Geräts unter die Schwelle fällt. Erst nach dem Laden wieder.</div></div>
        <div class="toggle ${st.notify_clawd_battery!==false?'on':''}" onclick="toggleClawdBattery(this)"></div>
      </div>
      <div class="row2">
        <div><div class="lbl">Schwelle für die Akku-Warnung</div>
          <div class="desc">Ab wie viel Restladung gewarnt wird.</div></div>
        <div><input type="number" min="5" max="90" step="5"
             value="${st.clawd_battery_pct||15}" onchange="setClawdBatteryPct(this)"
             class="num-input"> %</div>
      </div>
    </div>

    <div class="secthead" id="sect-verbindungen">Verbindungen</div>

    <div class="card">
      <h2>${ic('terminal')}Terminal &amp; Claude</h2>
      <div class="row2">
        <div><div class="lbl">Sessions öffnen in</div><div class="desc">Wo eine Session startet, wenn du sie fortsetzt.</div></div>
        <select class="sel-input" onchange="api.update_setting('terminal',this.value)">
          <option value="auto" ${st.terminal==='auto'?'selected':''}>Automatisch</option>
          <option value="wt" ${st.terminal==='wt'?'selected':''}>Windows Terminal</option>
          <option value="cmd" ${st.terminal==='cmd'?'selected':''}>Eingabeaufforderung</option>
        </select>
      </div>
      <div class="row2">
        <div><div class="lbl">Claude-Befehl</div><div class="desc">Womit Claude Code gestartet wird. Normalerweise einfach „claude“.</div></div>
        <input type="text" class="cmd-input" value="${esc(st.claude_cmd||'claude')}"
          onchange="api.update_setting('claude_cmd',this.value)">
      </div>
      <div class="row2">
        <div><div class="lbl">Rückfragen zuverlässig erkennen</div>
          <div class="desc">Claude Code meldet dem Buddy selbst, wenn es auf deine Antwort wartet.</div>
          <details class="mehr"><summary>Was das genau tut</summary>
            <div class="desc">Ohne das muss die App raten – und rät falsch, sobald mehrere Terminals offen sind: eines arbeitet, das andere fragt. Trägt dafür Hooks in ~/.claude/settings.json ein, über die Claude Code dieser App Bescheid gibt; deine übrigen Hooks bleiben unangetastet. Gemeldet wird nur auf deinem eigenen Rechner, nichts verlässt ihn.</div>
          </details>
          <div class="desc" id="hook-hint"></div></div>
        <div class="toggle" id="hook-toggle" onclick="toggleHooks(this)"></div>
      </div>
      <div class="row2">
        <div><div class="lbl">Sessions dauerhaft aufbewahren</div>
          <div class="desc">Claude Code löscht Sessions sonst nach 30 Tagen, ohne Meldung – dann fehlen sie auch hier. Standardmäßig an.</div>
          <div class="desc" id="keep-hint"></div></div>
        <div class="toggle" id="keep-toggle" onclick="toggleKeepSessions(this)"></div>
      </div>
      <div class="row2">
        <div><div class="lbl">Auslastung von Claude Code übernehmen</div>
          <div class="desc">Für Clawdmeter und Limit-Warnungen. Claude Code reicht die Werte selbst an die App weiter.</div>
          <details class="mehr"><summary>Was das genau tut</summary>
            <div class="desc">Trägt in ~/.claude/settings.json eine Statuszeile ein. Claude Code übergibt ihr nach jeder Antwort die Auslastung von 5-Stunden- und Wochenlimit; sie legt die Zahlen für die App ab und zeigt sie unten im Terminal an. Die App liest dafür keine Zugangsdaten und schickt keine eigenen Anfragen. Die Werte bewegen sich nur, solange du Claude Code benutzt; was du in der Zwischenzeit woanders verbrauchst, kommt mit der nächsten Antwort an.</div>
          </details>
          <div class="desc" id="usage-hint"></div></div>
        <div class="toggle" id="usage-toggle" onclick="toggleUsage(this)"></div>
      </div>
    </div>

    <div class="secthead" id="sect-ueber">Über</div>

    <div class="card">
      <h2>${ic('update')}Updates</h2>
      <div class="sub">${t('Aktuelle Version: v{v} – beim Start wird automatisch nach Updates gesucht (ohne Internet wird das übersprungen).', {v: esc(STATE.version||'?')})}</div>
      <div class="field">
        <button class="btn" onclick="manualCheck(this)">Nach Updates suchen</button>
        <span id="upd-status" class="badge"></span>
      </div>
      <div class="row2">
        <div><div class="lbl">Testversionen erhalten</div>
          <div class="desc">Bietet zusätzlich Vorabversionen zum Ausprobieren an. Sie können Fehler enthalten. Ausschalten bietet dir die aktuelle reguläre Version an.</div></div>
        <div class="toggle ${st.update_channel==='beta'?'on':''}" onclick="toggleTestChannel(this)"></div>
      </div>
    </div>

    <div class="card">
      <h2>${ic('link')}Projekt</h2>
      <div class="sub">Quelltext, Fehler melden, Änderungen nachlesen.</div>
      <div class="row2">
        <div><div class="lbl">Claude Session Browser</div>
          <div class="desc">Diese App – Quelltext und Releases auf GitHub.</div></div>
        <button class="btn" onclick="api.open_url('https://github.com/juppeee/claude-session-browser')">Öffnen</button>
      </div>
      <div class="row2">
        <div><div class="lbl">Clawdmeter</div>
          <div class="desc">Das Gerät und seine Firmware stammen von Hermann Björgvin. Für Verbrauch und Akku reicht seine Firmware – der Session Browser bringt nur die Anbindung für Windows mit.</div></div>
        <button class="btn" onclick="api.open_url('https://github.com/HermannBjorgvin/Clawdmeter')">Öffnen</button>
      </div>
      <div class="row2">
        <div><div class="lbl">Clawdmeter-Firmware für diese App</div>
          <div class="desc">Hermanns Firmware wählt die Animation nach dem Verbrauch. Damit das Gerät zeigt, was Claude gerade macht, braucht es diese angepasste Fassung (Zweig „csb-buddy-eigen“).</div></div>
        <button class="btn" onclick="api.open_url('https://github.com/juppeee/Clawdmeter/tree/csb-buddy-eigen')">Öffnen</button>
      </div>
    </div>
  `;
  // Translate before the jump bar is built - it reads the headings from the
  // finished tree.
  translateDom(document.getElementById('settings'));
  buildSettingsJump();
  refreshHooks();
  refreshKeepSessions();
  refreshUsage();
  refreshLimit();
}

// ---- Usage display ----
// LIMIT holds the last state fetched; the countdown runs on from it every
// second without asking again. refreshLimit() fetches fresh numbers every
// 20 seconds - more often would be pointless, the usage only changes when
// Claude Code reports a response.
let LIMIT = null;
function fmtDauer(sek){
  sek = Math.max(0, Math.round(sek));
  const tage = Math.floor(sek/86400), h = Math.floor(sek/3600), m = Math.floor((sek%3600)/60);
  // From one day on, count in days - "101 h 58 min" has to be converted before
  // you know whether that's a lot.
  if(tage > 0){
    const rest = h - tage*24;
    return t(tage === 1 ? '{n} Tag' : '{n} Tagen', {n: tage}) + (rest ? ' ' + rest + ' h' : '');
  }
  if(h > 0) return h + ' h ' + String(m).padStart(2,'0') + ' min';
  if(m > 0) return m + ' min ' + String(sek%60).padStart(2,'0') + ' s';
  return sek + ' s';
}
// One tile: big number, bar, time left - like on the Clawdmeter.
// Date and time in the interface language: the table says "3 days ago",
// the panel adds when exactly.
function fmtWann(sec){
  if(!sec) return '';
  const d = new Date(sec*1000);
  // The year only when it isn't this one - otherwise last year's sessions
  // read as if they were from this year.
  const opt = {weekday:'short', day:'numeric', month:'short', hour:'2-digit', minute:'2-digit'};
  if(d.getFullYear() !== new Date().getFullYear()) opt.year = 'numeric';
  return d.toLocaleString(I18N.lang === 'en' ? 'en-GB' : 'de-DE', opt);
}
function fmtUhr(sec){
  return new Date(sec*1000).toLocaleTimeString(I18N.lang === 'en' ? 'en-GB' : 'de-DE',
    {hour:'2-digit', minute:'2-digit'});
}
function limitCard(pct, resetAt, tag, voll){
  const rest = resetAt ? (resetAt*1000 - Date.now())/1000 : 0;
  const stufe = voll || pct >= 90 ? 'hot' : (pct >= 60 ? 'mid' : '');
  // The moment is added: the clock time under a day ("in 1 h 29 min (15:30)"),
  // weekday and time beyond ("in 3 days (Sat 10:20)").
  const wann = !resetAt ? '' : (rest < 86400 ? fmtUhr(resetAt)
    : new Date(resetAt*1000).toLocaleString(I18N.lang === 'en' ? 'en-GB' : 'de-DE',
        {weekday:'short', hour:'2-digit', minute:'2-digit'}));
  const dauer = resetAt ? fmtDauer(rest) + ' (' + wann + ')' : '';
  const sub = voll
    ? (resetAt ? t('voll – zurückgesetzt in {dauer}', {dauer}) : t('voll'))
    : (resetAt ? t('zurückgesetzt in {dauer}', {dauer})
               : t('Reset-Zeit noch unbekannt'));
  return `<div class="lcard ${stufe}${voll?' full':''}">`
    + `<div class="top"><span class="num">${pctText(pct)}</span>`
    +   `<span class="tag">${esc(tag)}</span></div>`
    + `<div class="bar"><i style="width:${Math.max(0,Math.min(100,pct))}%"></i></div>`
    + `<div class="sub">${esc(sub)}</div></div>`;
}
function paintLimit(){
  const box = document.getElementById('limitbox');
  if(!box) return;
  const d = LIMIT;
  if(!d || !d.known){
    // Empty: say what brings the numbers. Without the status line they never
    // come, so offer to set it up right here.
    if(STATE && STATE.statusline !== 'ours'){
      box.innerHTML = '<div class="lempty">'
        + esc(t('Die Auslastung kommt über die Statuszeile von Claude Code. Die ist noch nicht eingerichtet.'))
        + ' <button class="btn" style="margin-left:10px" onclick="setupStatuslineHere(this)">' + esc(t('Einrichten')) + '</button></div>';
    } else {
      box.innerHTML = '<div class="lempty">'
        + esc(t('Noch keine Auslastung – kommt mit der nächsten Antwort von Claude Code.'))
        + '</div>';
    }
    return;
  }
  if(d.reset_at && d.reset_at*1000 <= Date.now()){ refreshLimit(); return; }
  // Only show the windows the account has: some plans no longer have a 5-hour
  // window, a "5 hours 0%" tile would be made up there.
  const fenster = d.windows || 'sw';
  const nurWoche = !fenster.includes('s');
  let html = '';
  if(!nurWoche) html += limitCard(d.hit ? 100 : d.pct, d.reset_at, t('5 Stunden'), d.hit);
  // Weekly value only if it's really there - without a fresh usage report it
  // is 0 and an empty tile would be misleading.
  if(fenster.includes('w') && (nurWoche || d.wpct > 0 || d.wreset_at))
    html += limitCard(nurWoche && d.hit ? 100 : d.wpct, d.wreset_at, t('Woche'), nurWoche && d.hit);
  box.innerHTML = html;
}
async function setupStatuslineHere(btn){
  if(btn) btn.disabled = true;
  let r = null;
  try{ r = await api.statusline_toggle(true); }catch(e){}
  if(r && r.state === 'foreign') toast(t('Es gibt schon eine eigene Statuszeile – sie bleibt, wie sie ist'));
  else toast(r && r.ok ? t('Auslastung kommt jetzt von Claude Code ✓')
                       : t('Statuszeile konnte nicht gesetzt werden'));
  ingest(await api.get_state());
  refreshLimit();
}
async function refreshLimit(){
  if(!document.getElementById('limitbox')) return;
  try{ LIMIT = await api.limit_state(); }catch(e){ return; }
  paintLimit();
}
// Timers do nothing while the window is hidden (tray): no point in redrawing
// or asking the app for numbers nobody sees. Shown again, everything is
// refreshed at once.
setInterval(()=>{ if(!document.hidden && document.getElementById('limitbox')) paintLimit(); }, 1000);
setInterval(()=>{ if(!document.hidden && document.getElementById('limitbox')) refreshLimit(); }, 20000);
document.addEventListener('visibilitychange', ()=>{
  if(document.hidden) return;
  if(document.getElementById('limitbox')) refreshLimit();
  if(document.getElementById('clawd-status')) refreshClawd();
});

// ---- Jump bar above the settings ----
// Builds itself from the existing section bands instead of keeping the names a
// second time: if a group is added, it's in automatically.
function buildSettingsJump(){
  const bar = document.getElementById('settings-jump');
  const box = document.getElementById('settings');
  if(!bar || !box) return;
  const heads = [...box.querySelectorAll('.secthead[id]')];
  if(heads.length < 2){ bar.innerHTML = ''; return; }
  bar.innerHTML = heads.map(h=>
    `<button data-target="${h.id}" onclick="jumpSettings('${h.id}')">${esc(h.textContent)}</button>`
  ).join('');

  // Follow-along highlight: active is the last heading that is still above the
  // top edge of the visible area.
  //
  // The last groups never reach that edge: below „App" there is too little
  // content to push them up - scrolling stops at the end before that. So at
  // the bottom end the last heading always wins, otherwise the highlight got
  // stuck at „Behaviour" although you were long at „Connections".
  const mark = ()=>{
    // Don't interfere for a moment after a click: the smooth scrolling is
    // still running, and the user just named their target.
    if(Date.now() < JUMP_LOCK) return;
    // Built while the tab is hidden, everything measures 0 and the "at the
    // bottom" rule below would mark the last group. Marked again on entering.
    if(!box.clientHeight) return;
    let cur;
    if(box.scrollTop + box.clientHeight >= box.scrollHeight - 6){
      cur = heads[heads.length - 1];
    } else {
      const top = box.getBoundingClientRect().top + 12;
      cur = heads[0];
      for(const h of heads){ if(h.getBoundingClientRect().top <= top) cur = h; }
    }
    bar.querySelectorAll('button').forEach(b=>
      b.classList.toggle('active', b.dataset.target === cur.id));
  };
  box.removeEventListener('scroll', box._jumpMark || (()=>{}));
  box._jumpMark = mark;
  box.addEventListener('scroll', mark, {passive:true});
  mark();
}
let JUMP_LOCK = 0;
function jumpSettings(id){
  // Mark it at once and hold it briefly: the smooth scrolling continues
  // afterwards, and the last groups don't even reach the top edge - otherwise
  // the highlight would never have arrived there.
  document.querySelectorAll('#settings-jump button').forEach(b=>
    b.classList.toggle('active', b.dataset.target === id));
  JUMP_LOCK = Date.now() + 900;
  const el = document.getElementById(id);
  const ruhig = window.matchMedia && matchMedia('(prefers-reduced-motion: reduce)').matches;
  if(el) el.scrollIntoView({behavior: ruhig ? 'auto' : 'smooth', block:'start'});
}

async function loadClawdDevices(rescan){
  const sel = document.getElementById('clawd-dev');
  if(!sel) return;
  if(rescan) sel.innerHTML = '<option value="">' + t('Suche…') + '</option>';
  let r;
  try{ r = await api.clawdmeter_devices(!!rescan); }catch(e){ return; }
  const cur = (STATE.settings.clawdmeter_addr||'');
  const devs = (r&&r.devices)||[];
  const autoName = (devs.find(d=>d.address===(r&&r.auto))||{}).name;
  // This list only comes about after the translation pass over the page and is
  // put together -- so a finished sentence would never be in the table here.
  // Hence through t() with a placeholder.
  const autoLbl = r&&r.auto ? t('Automatisch ({geraet})', {geraet: esc(autoName||r.auto)})
                            : t('Automatisch (nichts gefunden)');
  let html = `<option value="" ${cur?'':'selected'}>${autoLbl}</option>`;
  if(!devs.length){
    html += '<option value="" disabled>' + t('Keine gekoppelten Bluetooth-Geräte') + '</option>';
  } else {
    html += devs.map(d=>`<option value="${esc(d.address)}" ${cur===d.address?'selected':''}>${esc(d.name)} — ${esc(d.address)}</option>`).join('');
  }
  sel.innerHTML = html;
}
async function pickClawd(addr){
  const r = await api.clawdmeter_pick(addr);
  ingest(await api.get_state());
  setClawdStatus(document.getElementById('clawd-status'), r);
  toast(addr ? t('Gerät gewählt ✓') : t('Gerät wird automatisch gesucht'));
}
// Connection state as {dot, text}. The dot saves reading - you see at a glance
// whether the connection is up, like the "Up to date ✓" of the updates.
function clawdInfo(r){
  if(!r) return {dot:'off', text:''};
  if(!r.available) return {dot:'err', text:t('Bluetooth ist in dieser Installation nicht verfügbar.')};
  if(!r.enabled)   return {dot:'off', text:t('Aus')};
  const s = r.status || {};
  if(s.connected){
    const ago = s.last_send ? Math.round(Date.now()/1000 - s.last_send) : null;
    // Show the battery only if the device reports it - older firmware doesn't,
    // then there is simply nothing instead of "unknown".
    const akku = (typeof s.battery === 'number') ? s.battery : null;
    return {dot:'ok', akku, laedt: s.charging, kabel: s.usb,
            text: ago===null ? t('Verbunden')
                             : t('Verbunden – zuletzt gesendet vor {sek} s', {sek: ago})};
  }
  // Count the attempts while connecting. A silent "Connecting…" for over a
  // minute looks like a hang, although it keeps knocking in the background.
  const nr = s.attempt > 1 ? t(' ({nr}. Versuch)', {nr: s.attempt}) : '';
  return s.last_error ? {dot:'err',  text:t('Nicht verbunden: {grund}', {grund: s.last_error})}
                      : {dot:'wait', text:t('Verbinde…') + nr};
}
function battHtml(pct, laedt, kabel){
  if(typeof pct !== 'number') return '';
  // Charging and cable come from newer firmware only (null = not reported).
  const stufe = laedt ? 'chg' : (pct <= 15 ? 'low' : (pct <= 40 ? 'mid' : 'ok'));
  const zusatz = laedt ? t('lädt') : (kabel ? t('am Kabel') : '');
  const titel = zusatz ? t('Akku des Clawdmeter: {pct} – {zustand}', {pct: pctText(pct), zustand: zusatz})
                       : t('Akku des Clawdmeter: {pct}', {pct: pctText(pct)});
  // Never fill all the way down to 0, otherwise the battery looks broken
  // rather than empty.
  const breite = Math.max(2, Math.round(pct * 0.18));   // 18px interior
  const blitz = (laedt || kabel)
    ? `<svg class="bolt" viewBox="0 0 24 24" aria-hidden="true"><path d="M13 2L4 14h7l-1 8 9-12h-7z"/></svg>` : '';
  return `<span class="batt ${stufe}" title="${esc(titel)}">`
       +   `<span class="cell"><span class="fill" style="width:${breite}px"></span></span>`
       +   blitz
       +   `<span class="pct">${pctText(pct)}${zusatz ? ' · ' + esc(zusatz) : ''}</span></span>`;
}
// kurz: the page header only says the state; the details (seconds since the
// last send, the error) are in the card below.
function setClawdStatus(el, r, kurz){
  if(!el) return;
  const i = clawdInfo(r);
  const text = kurz ? ({ok:t('Verbunden'), err: r && r.available ? t('Nicht verbunden') : t('Kein Bluetooth'),
                        wait:t('Verbinde…')}[i.dot] || i.text) : i.text;
  el.innerHTML = `<span class="dot ${i.dot}"></span>${esc(text)}` + battHtml(i.akku, i.laedt, i.kabel);
  if(kurz) el.title = i.text;
}
// Own tab since 1.5.0 - the block was the largest on the settings page and
// more a device view than a setting. While the link is off, only the switch
// with the pairing hint is there.
//
// The icon in the header of a view. One place for all tabs, so no tab gets a
// pattern of its own.
function kopfSymbolHtml(name, groesse){
  const g = groesse || 30;
  return `<svg width="${g}" height="${g}" viewBox="0 0 24 24" fill="none" stroke="currentColor"`
       + ` stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">${ICONS[name]||''}</svg>`;
}
function kopfSymbole(){
  [['clawd-hlogo','bluetooth'], ['store-hlogo','store'], ['settings-hlogo','window']]
    .forEach(([id, name])=>{
      const el = document.getElementById(id);
      if(el) el.innerHTML = kopfSymbolHtml(name);
    });
}

function renderClawd(){
  const box = document.getElementById('clawd-panel');
  if(!box) return;
  const st = STATE.settings, on = !!st.clawdmeter;
  // Separate instead of nested: tools/check_i18n.py doesn't read template
  // strings inside template strings.
  const rest = on ? `
      <div class="row2">
        <div><div class="lbl">Gerät</div><div class="desc">Welches gekoppelte Gerät benutzt wird.</div></div>
        <select class="sel-input" id="clawd-dev" onchange="pickClawd(this.value)">
          <option value="">Wird geladen…</option>
        </select>
      </div>
      <div class="row2">
        <div><div class="lbl">Clawd-Buddy spiegeln</div><div class="desc">Das Gerät zeigt dieselbe Animation wie dein Clawd-Buddy auf dem Desktop – statt selbst eine nach Auslastung zu wählen. Braucht einen eingeschalteten Buddy.</div></div>
        <div class="toggle ${st.clawdmeter_buddy!==false?'on':''}" onclick="toggleClawdBuddy(this)"></div>
      </div>
      <div class="field abstand-oben">
        <button class="btn" onclick="clawdReconnect(this)">Jetzt verbinden</button>
        <button class="btn" onclick="loadClawdDevices(true)">Geräte neu suchen</button>
      </div>
` : '';
  // The usage is here instead of in the settings: it is a display, not a
  // setting - and it belongs to what the device shows. It stays useful without
  // a device, so it doesn't depend on the switch.
  box.innerHTML = `
    <div class="secthead">Auslastung</div>
    <div class="card">
      <h2>${ic('gauge')}Dein Limit</h2>
      <div class="sub">Wie viel von deinen Limits verbraucht ist. Aktualisiert sich von selbst.</div>
      <div class="limitbox" id="limitbox"></div>
    </div>

    <div class="secthead">Gerät</div>
    <div class="card">
      <h2>${ic('bluetooth')}Clawdmeter</h2>
      <div class="sub">Schickt deine Claude-Auslastung per Bluetooth an ein Clawdmeter-Gerät. Das Gerät muss einmalig in den Windows-Bluetooth-Einstellungen gekoppelt werden.</div>
      <div class="row2">
        <div><div class="lbl">Anbindung aktiv</div><div class="desc" id="clawd-status">…</div></div>
        <div class="toggle ${st.clawdmeter?'on':''}" onclick="toggleClawd(this)"></div>
      </div>
      ${rest}
    </div>`;
  translateDom(box);
  refreshClawd();
  // Without this the usage card said "…" until the 20 s timer came round.
  refreshLimit();
  if(on) loadClawdDevices(false);
}
async function refreshClawd(){
  const el = document.getElementById('clawd-status');
  if(!el) return;
  try{
    const r = await api.clawdmeter_state();
    setClawdStatus(el, r);
    setClawdStatus(document.getElementById('clawd-head-status'), r, true);
  }catch(e){}
}
async function toggleClawd(el){
  const on=!el.classList.contains('on'); el.classList.toggle('on',on);
  const r = await api.clawdmeter_set(on);
  STATE.settings.clawdmeter = on;
  renderClawd();
  setClawdStatus(document.getElementById('clawd-status'), r);
  setClawdStatus(document.getElementById('clawd-head-status'), r, true);
  toast(on?t('Clawdmeter an ✓'):t('Clawdmeter aus'));
}
async function clawdReconnect(btn){
  const alt = btn.textContent;
  btn.disabled = true; btn.textContent = t('Verbinde…');
  try{
    setClawdStatus(document.getElementById('clawd-status'),
                   await api.clawdmeter_reconnect());
  }catch(e){}
  // Check again shortly: the attempt continues in the background, the first
  // status still comes from the old situation.
  setTimeout(refreshClawd, 1500);
  setTimeout(refreshClawd, 5000);
  btn.disabled = false; btn.textContent = alt;
}
async function toggleClawdBuddy(el){
  const on=!el.classList.contains('on'); el.classList.toggle('on',on);
  ingest(await api.update_setting('clawdmeter_buddy', on));
  toast(on?t('Gerät spiegelt den Clawd-Buddy ✓'):t('Gerät wählt wieder selbst'));
}
setInterval(()=>{ if(!document.hidden && document.getElementById('clawd-status')) refreshClawd(); }, 5000);

async function toggleTray(el){
  const on=!el.classList.contains('on'); el.classList.toggle('on',on);
  ingest(await api.update_setting('close_to_tray', on));
  await api.buddy_apply_tray(on);
  renderSettings();   // the note below depends on the switch
}
async function toggleLimitNotif(el){
  const on=!el.classList.contains('on'); el.classList.toggle('on',on);
  ingest(await api.update_setting('notify_limit_reset', on));
  toast(on?t('Limit-Benachrichtigung an ✓'):t('Limit-Benachrichtigung aus'));
}
async function toggleLimitNear(el){
  const on=!el.classList.contains('on'); el.classList.toggle('on',on);
  ingest(await api.update_setting('notify_limit_near', on));
  renderSettings();   // the note below depends on the switch
  toast(on?t('Vorwarnung an ✓'):t('Vorwarnung aus'));
}
async function toggleTestChannel(el){
  const on=!el.classList.contains('on'); el.classList.toggle('on',on);
  ingest(await api.update_setting('update_channel', on?'beta':'stable'));
  toast(on?t('Testversionen an ✓'):t('Testversionen aus'));
  // On a test version, turning it off offers the regular release right away.
  let u=null; try{ u=await api.check_update(); }catch(_){}
  if(u && u.available){ showUpdateBar(u); if(u.back) openUpdateDialog(); }
}
async function setWarnPct(el){
  let v=parseInt(el.value,10); if(isNaN(v)) v=90;
  v=Math.max(10,Math.min(100,v)); el.value=v;
  ingest(await api.update_setting('limit_warn_pct', v));
  toast(t('Warnschwelle: {v}%', {v: v}));
}
async function toggleClawdBattery(el){
  const on=!el.classList.contains('on'); el.classList.toggle('on',on);
  ingest(await api.update_setting('notify_clawd_battery', on));
}
async function setClawdBatteryPct(el){
  let v=parseInt(el.value,10); if(isNaN(v)) v=15;
  v=Math.max(5,Math.min(90,v)); el.value=v;
  ingest(await api.update_setting('clawd_battery_pct', v));
  // Release the latch: after a new threshold a warning should be allowed
  // again, otherwise a message triggered earlier would stay silent forever.
  await api.update_setting('clawd_battery_warned', false);
  toast(t('Akku-Warnung ab {v}%', {v: v}));
}
async function toggleAutostart(el){
  const on=!el.classList.contains('on'); el.classList.toggle('on',on);
  const r = await api.set_autostart(on);
  ingest(await api.get_state());
  if(!r || !r.ok) toast(t('Autostart konnte nicht gesetzt werden'));
  else toast(on?t('Autostart an ✓'):t('Autostart aus'));
}
async function toggleDesktopShortcut(el){
  const on=!el.classList.contains('on'); el.classList.toggle('on',on);
  const r = await api.set_desktop_shortcut(on);
  ingest(await api.get_state());
  renderSettings();
  if(!r || !r.ok) toast(t('Verknüpfung konnte nicht geändert werden'));
  else toast(on?t('Verknüpfung auf dem Desktop ✓'):t('Verknüpfung entfernt'));
}
async function reallyQuit(){
  await api.buddy_real_quit();
}
async function browseFolder(){ingest(await api.browse_folder()); render(); renderSettings();}
async function autoDetect(){ingest(await api.update_setting('projects_dir','')); render(); renderSettings();}
async function toggleHome(el){const on=!el.classList.contains('on');
  ingest(await api.update_setting('hide_home',on)); render(); renderSettings();}
async function unhideIdx(i){const f=(STATE.settings.hidden_folders||[])[i]; if(f===undefined)return;
  ingest(await api.remove_hidden_folder(f)); render(); renderSettings();}
async function hideCurrent(){const s=getSel();
  if(!s||!s.cwd){toast(t('Erst im Tab „Sessions“ eine Session auswählen.'));return;}
  const ordner=s.cwd;
  ingest(await api.add_hidden_folder(ordner)); render(); renderSettings();
  // Hiding a folder takes all its sessions out of the list at once; one
  // click brings them back.
  toast(t('Ordner ausgeblendet'), {label: t('Rückgängig'), run: async ()=>{
    ingest(await api.remove_hidden_folder(ordner)); render(); renderSettings();
  }});
}
// ---- Hook for detecting prompts ----
// Once: sessions are kept by default now - say so and offer the way back.
// The usage notice, if due, follows after it.
function maybeKeepNotice(){
  if(STATE.settings.keep_sessions_notice){
    document.getElementById('overlay-keep').classList.add('show');
  } else {
    maybeUsageNotice();
  }
}
async function keepNoticeAnswer(keep){
  closeOverlay('overlay-keep');
  try{
    if(keep) await api.keep_sessions_notice_done();
    else { await api.keep_sessions_set(false); toast(t('Wieder Standard von Claude Code: 30 Tage')); }
  }catch(e){}
  ingest(await api.get_state());
  refreshKeepSessions();
  maybeUsageNotice();
}
async function refreshKeepSessions(){
  const el = document.getElementById('keep-toggle');
  if(!el) return;
  let r = null;
  try{ r = await api.keep_sessions_state(); }catch(e){ return; }
  el.classList.toggle('on', !!(r && r.own));
  const hint = document.getElementById('keep-hint');
  if(!hint || !r) return;
  hint.textContent = r.own ? t('Eingerichtet. Claude Code löscht keine alten Sessions mehr.')
    : r.set ? t('In Claude Code ist gerade eingestellt: {tage} Tage.', {tage: r.days})
    : '';
}
async function toggleKeepSessions(el){
  const an = !el.classList.contains('on');
  let r = null;
  try{ r = await api.keep_sessions_set(an); }catch(e){}
  if(!r || !r.ok) toast(t('Einstellung von Claude Code konnte nicht geändert werden'));
  else toast(an ? t('Sessions bleiben erhalten ✓') : t('Wieder Standard von Claude Code: 30 Tage'));
  refreshKeepSessions();
}
function usageHintText(r){
  if(!r) return '';
  if(r.state === 'foreign')
    return t('Du hast schon eine eigene Statuszeile in Claude Code. Claude Code erlaubt nur eine – die App lässt deine stehen. Ohne eigene Statuszeile lässt sich das hier einschalten.');
  if(r.state !== 'ours') return '';
  if(!r.at) return t('Eingerichtet. Die ersten Werte kommen mit der nächsten Antwort von Claude Code.');
  const min = Math.max(0, Math.round((r.now - r.at) / 60));
  return min < 1 ? t('Eingerichtet. Zuletzt gemeldet: gerade eben.')
                 : t('Eingerichtet. Zuletzt gemeldet vor {min} min.', {min: min});
}
async function refreshUsage(){
  const el = document.getElementById('usage-toggle');
  if(!el) return;
  let r = null;
  try{ r = await api.statusline_state(); }catch(e){ return; }
  el.classList.toggle('on', !!(r && r.state === 'ours'));
  el.classList.toggle('disabled', !!(r && r.state === 'foreign'));
  const hint = document.getElementById('usage-hint');
  if(hint) hint.textContent = usageHintText(r);
}
async function toggleUsage(el){
  const an = !el.classList.contains('on');
  let r = null;
  try{ r = await api.statusline_toggle(an); }catch(e){}
  if(r && r.state === 'foreign') toast(t('Es gibt schon eine eigene Statuszeile – sie bleibt, wie sie ist'));
  else if(!r || !r.ok) toast(t('Statuszeile konnte nicht gesetzt werden'));
  else toast(an ? t('Auslastung kommt jetzt von Claude Code ✓') : t('Statuszeile entfernt'));
  refreshUsage();
}
// Once, after the update that removed the app's own usage request: tell
// people who relied on it (Clawdmeter or limit warnings) and let them choose.
async function maybeUsageNotice(){
  const st = STATE.settings;
  if(st.usage_notice_seen || STATE.statusline === 'ours') return;
  if(!(st.clawdmeter || st.notify_limit_near !== false || st.notify_limit_reset !== false)) return;
  const foreign = STATE.statusline === 'foreign';
  // A fresh install never used the old way, so "until now the app asked
  // Anthropic" would explain something that never happened.
  const fresh = !!STATE.settings.fresh_install;
  document.getElementById('usage-notice-title-old').hidden = fresh;
  document.getElementById('usage-notice-title-new').hidden = !fresh;
  document.getElementById('usage-notice-new').hidden = !fresh;
  document.querySelectorAll('#overlay-usage .usage-notice-old').forEach(el => el.hidden = fresh);
  document.getElementById('usage-notice-foreign').hidden = !foreign;
  document.getElementById('usage-notice-on').hidden = foreign;
  document.getElementById('overlay-usage').classList.add('show');
}
async function usageNoticeAnswer(on){
  closeOverlay('overlay-usage');
  if(on){
    let r = null;
    try{ r = await api.statusline_toggle(true); }catch(e){}
    toast(r && r.ok ? t('Auslastung kommt jetzt von Claude Code ✓')
                    : t('Statuszeile konnte nicht gesetzt werden'));
  } else {
    try{ await api.usage_notice_done(); }catch(e){}
  }
  ingest(await api.get_state());
  refreshUsage();
}
async function refreshHooks(){
  const el = document.getElementById('hook-toggle');
  if(!el) return;
  let r = null;
  try{ r = await api.hooks_state(); }catch(e){ return; }
  el.classList.toggle('on', !!(r && r.on));
  const hint = document.getElementById('hook-hint');
  if(hint) hint.textContent = (r && r.on)
    ? t('Eingerichtet. Claude Code meldet sich ab sofort, auch aus Sitzungen, die schon laufen.')
    : '';
}
async function toggleHooks(el){
  const an = !el.classList.contains('on');
  el.classList.toggle('on', an);
  let r = null;
  try{ r = await api.hooks_toggle(an); }catch(e){}
  if(!r || !r.ok){ el.classList.toggle('on', !an); toast(t('Hook konnte nicht gesetzt werden')); return; }
  el.classList.toggle('on', !!r.on);
  toast(an ? t('Hook eingerichtet ✓ – gilt sofort')
           : t('Hook entfernt'));
  refreshHooks();
}

async function setAccent(c){applyAccent(c); ingest(await api.update_setting('accent',c)); renderSettings();}
async function setBg(base){applyBg(base); ingest(await api.update_setting('bg_base',base)); renderSettings();}

async function persistCols(arr){ ingest(await api.update_setting('columns',arr)); renderHead(); render(); renderSettings(); }
function toggleCol(key){ const cols=normCols(); const col=cols.find(c=>c.key===key);
  if(col.on && cols.filter(c=>c.on).length<=1) return;  // keep at least one column visible
  col.on=!col.on; persistCols(cols); }
async function moveCol(i,dir){ const cols=normCols(); const j=i+dir; if(j<0||j>=cols.length) return;
  const tmp=cols[i]; cols[i]=cols[j]; cols[j]=tmp; await persistCols(cols);
  // The settings are redrawn: keep the focus on the moved column's button so
  // it can be moved again by keyboard.
  const btns=document.querySelectorAll('.colmove'), b=btns[j*2 + (dir<0?0:1)];
  if(b && !b.disabled) b.focus({preventScroll:true});
  else if(btns[j*2 + (dir<0?1:0)]) btns[j*2 + (dir<0?1:0)].focus({preventScroll:true}); }

/* ---- Update ---- */
let UPD=null;
function showUpdateBar(u){
  UPD=u;
  const bar=document.getElementById('updatebar');
  bar.querySelector('.utext').textContent=u.back
    ? t('Zurück zur regulären Version: v{v}', {v: u.latest})
    : u.test
    ? t('Testversion verfügbar: v{v}', {v: u.latest})
    : t('Update verfügbar: v{v}', {v: u.latest});
  bar.querySelector('.unotes').textContent=u.notes? ('— '+u.notes) : '';
  bar.classList.add('show');
}
async function checkUpdate(){
  try{
    // If the last update batch didn't get through, say so.
    if(await api.consume_update_failed_marker()){
      toast(t('Update konnte nicht übernommen werden – bitte manuell installieren'));
    }
    const u=await api.check_update();
    if(u&&u.available) showUpdateBar(u);
  }catch(_){}
}
function openUpdateDialog(){
  if(!UPD) return;
  document.getElementById('upd-title').textContent=UPD.back
    ? t('Zurück zu v{neu} (aktuell Testversion v{alt})', {neu: UPD.latest, alt: UPD.current})
    : UPD.test
    ? t('Testversion v{neu} (aktuell v{alt})', {neu: UPD.latest, alt: UPD.current})
    : t('Update auf v{neu} (aktuell v{alt})', {neu: UPD.latest, alt: UPD.current});
  document.getElementById('upd-notes').textContent=UPD.notes||t('Verbesserungen und Fehlerbehebungen.');
  const b=document.getElementById('upd-install');
  b.disabled=false; b.textContent= UPD.frozen ? t('Jetzt installieren') : t('Zur Download-Seite');
  document.getElementById('overlay-update').classList.add('show');
}
function buildConfetti(){
  const cols=['#ec7456','#f5926f','#4aa3ff','#3ecf8e','#ffe066','#c08cff','#34d6c8'];
  let h='';
  for(let i=0;i<18;i++){
    const a=(i/18)*6.2832, r=80+(i%3)*26;
    const dx=Math.cos(a)*r, dy=Math.sin(a)*r-18;
    h+=`<i style="--dx:${dx.toFixed(0)}px;--dy:${dy.toFixed(0)}px;background:${cols[i%cols.length]}"></i>`;
  }
  document.getElementById('confetti').innerHTML=h;
}
function setProgress(p){
  p=Math.max(0,Math.min(100, p|0));
  document.getElementById('bar-fill').style.width=p+'%';
  document.getElementById('inst-pct').textContent=pctText(p);
}
function startInstallUI(){
  const pop=document.getElementById('upd-pop');
  pop.classList.add('installing'); pop.classList.remove('ready');
  setProgress(0); document.getElementById('inst-state').textContent=t('Lädt herunter…');
  buildConfetti();
  document.getElementById('overlay-update').classList.add('show');
}
// called from Python
window.updateProgress=function(p){
  setProgress(p);
  if(p>=100) document.getElementById('inst-state').textContent=t('Fast fertig…');
};
window.downloadDone=function(){
  setProgress(100);
  document.getElementById('upd-pop').classList.add('ready');
  document.getElementById('inst-state').textContent=t('Bereit! Programm startet neu…');
};
async function doInstall(){
  if(!(UPD && UPD.frozen)){   // dev/no .exe -> just open the release page
    try{ await api.install_update(); }catch(_){}
    closeOverlay('overlay-update'); return;
  }
  startInstallUI();
  let r=null; try{ r=await api.install_update(); }catch(_){}
  if(r && r.opened){   // no installer for this version: the download page opened instead
    closeOverlay('overlay-update'); toast(t('Download-Seite im Browser geöffnet')); return;
  }
  if(r && !r.ok){   // error -> back to the info view
    const pop=document.getElementById('upd-pop');
    pop.classList.remove('installing','ready');
    toast(t('Update fehlgeschlagen: {grund}', {grund: (r&&r.error)||t('unbekannt')}));
  }
  // on success Python closes the window after the animation
}
function dismissUpdate(){ document.getElementById('updatebar').classList.remove('show'); }
async function manualCheck(btn){
  btn.disabled=true; const s=document.getElementById('upd-status');
  s.className='badge'; s.textContent=t('Prüfe…');
  let u=null; try{ u=await api.check_update(); }catch(_){}
  // A failed check said "up to date" before - without internet that was
  // simply not true.
  if(u && u.available){ showUpdateBar(u); s.className='badge';
    s.textContent=t('v{v} verfügbar', {v: u.latest});
    openUpdateDialog(); }
  else if(!u || u.error){ s.className='badge no'; s.textContent=t('Prüfen fehlgeschlagen – keine Verbindung?');
    if(u && u.error) s.title=u.error; }
  else { s.className='badge ok'; s.textContent=t('Aktuell ✓'); s.removeAttribute('title'); }
  btn.disabled=false;
}

/* ---- Onboarding (first start) ---- */
const OB_ACCENTS=['#ec7456','#6c6cff','#3ecf8e','#4aa3ff','#ffb454','#ff6b6b','#c08cff','#34d6c8','#ffe066','#ff8fcf'];
// Three steps: welcome with the accent colour, the buddy, the sessions
// folder. The columns and shortcuts had a step each; the table and the
// footer on every tab show them where they are used.
const OB_STEPS=3;
let obStep=0;
function obShow(){
  const returning = !!STATE.settings.onboarded;
  if(returning){
    document.getElementById('ob-title').textContent = t('Willkommen zurück');
    document.getElementById('ob-intro').textContent =
      t('Ein kurzer Rundgang – deine Einstellungen bleiben, wie sie sind.');
  }
  const cur=STATE.settings.accent;
  document.getElementById('ob-swatches').innerHTML=OB_ACCENTS.map(c=>
    `<div class="ob-sw ${c===cur?'active':''}" style="background:${c}" onclick="obPickAccent('${c}',this)"></div>`).join('');
  document.getElementById('ob-home').classList.toggle('on', STATE.settings.hide_home!==false);
  document.getElementById('ob-buddy').classList.toggle('on', !!(STATE.settings.buddy||{}).enabled);
  const f=document.getElementById('ob-folder');
  f.innerHTML = STATE.found
    ? (esc(t('Sessions-Ordner gefunden:')) + '<br>' + esc(STATE.projects_dir))
    : esc(t('Kein Sessions-Ordner gefunden – du kannst ihn später in den Einstellungen festlegen.'));
  obStep=0; obRender();
  document.getElementById('onboard').classList.add('show');
}
function obPickAccent(c,el){
  applyAccent(c); api.update_setting('accent',c);
  document.querySelectorAll('.ob-sw').forEach(s=>s.classList.remove('active'));
  el.classList.add('active');
}
async function obToggleBuddy(el){
  const on=!el.classList.contains('on'); el.classList.toggle('on',on);
  try{ await api.buddy_set('enabled', on); }catch(e){}
}
function obToggleHome(el){
  const on=!el.classList.contains('on'); el.classList.toggle('on',on);
  api.update_setting('hide_home',on);
}
function obRender(){
  document.querySelectorAll('.ob-step').forEach(s=>{ s.hidden = (+s.dataset.step!==obStep); });
  let dots=''; for(let i=0;i<OB_STEPS;i++) dots+=`<i class="${i===obStep?'on':''}"></i>`;
  document.getElementById('ob-dots').innerHTML=dots;
  document.getElementById('ob-back').style.visibility = obStep===0?'hidden':'visible';
  document.getElementById('ob-next').textContent = obStep===OB_STEPS-1 ? t("Los geht's") : t('Weiter');
}
function obNext(){ if(obStep<OB_STEPS-1){ obStep++; obRender(); } else obFinish(); }
function obPrev(){ if(obStep>0){ obStep--; obRender(); } }
async function obFinish(){
  await api.update_setting('onboarded',true);
  ingest(await api.update_setting('onboarded_version', STATE.onboarding_version || ''));
  document.getElementById('onboard').classList.remove('show');
  render(); renderSettings();
  // Boot skips the notices while the onboarding is open; they follow now.
  maybeKeepNotice();
}

/* ---- Keyboard ---- */
document.addEventListener('keydown',e=>{
  // Esc closes the dialogs that only ask for input; the one-time notices
  // keep waiting for an answer.
  if(e.key==='Escape'){OVERLAYS_LEICHT.forEach(closeOverlay);}
  if(e.key==='F11'){ e.preventDefault(); try{api.toggle_fullscreen();}catch(_){}}
  // Session shortcuts only on the Sessions tab and only when the focus is not
  // on a control of its own: Enter on a focused switch or menu entry also
  // resumed the selected session.
  const ae=document.activeElement;
  const imFeld = ae && ae!==document.body && ae.id!=='search' && ae.id!=='tbody' && ae.matches('input,select,textarea,button,[role=switch],[tabindex]');
  const sessionsTab = activeViewId()==='sessions';
  if(e.key==='F2' && sessionsTab && getSel()) openRename();
  if(e.key==='Enter'){
    if(document.getElementById('overlay-rename').classList.contains('show')) saveRename();
    else if(sessionsTab && !imFeld && getSel() && ae.id!=='search') doResume();
  }
  // Up/Down move the selection through the list (also from the search).
  if((e.key==='ArrowDown' || e.key==='ArrowUp') && sessionsTab && !imFeld
     && !document.querySelector('.overlay.show') && !document.getElementById('ctxmenu').classList.contains('show')){
    const rows=[...document.querySelectorAll('#tbody [data-id]')];
    if(!rows.length) return;
    e.preventDefault();
    let i=rows.findIndex(r=>r.dataset.id===selected);
    i = i<0 ? 0 : Math.max(0, Math.min(rows.length-1, i + (e.key==='ArrowDown'?1:-1)));
    clearTimeout(DESELECT_T);
    selected=rows[i].dataset.id; render();
    const sel=document.querySelector('#tbody [data-id="'+selected+'"]');
    if(sel) sel.scrollIntoView({block:'nearest'});
  }
});
document.getElementById('search').addEventListener('input',render);
document.getElementById('tbody').addEventListener('contextmenu', openRowMenu);
// Ctrl+F goes to the search, Esc in the search empties it; Ctrl+1 ... Ctrl+9
// open the tabs in their order.
document.addEventListener('keydown', e=>{
  if((e.ctrlKey||e.metaKey) && /^[1-9]$/.test(e.key) && VIEWS[+e.key-1]){
    e.preventDefault(); switchView(VIEWS[+e.key-1].id); return;
  }
  const s=document.getElementById('search');
  if((e.ctrlKey||e.metaKey) && e.key.toLowerCase()==='f' && activeViewId()==='sessions'){
    e.preventDefault(); s.focus(); s.select();
  } else if(e.key==='Escape' && document.activeElement===s && s.value){
    clearSearch();
  }
});
// ---- Switches for keyboard and screen readers -----------------------------
// The switches are drawn as divs: a screen reader announced nothing and Tab
// skipped them. Every .toggle - also the ones built later - becomes a
// focusable switch named after the label in its row, its state follows the
// "on" class, and Enter or Space flips it like a click.
function a11ySwitch(el){
  if(!el.hasAttribute('role')){
    el.setAttribute('role', 'switch');
    el.tabIndex = 0;
    const row = el.closest('.row2, .ob-line');
    const lbl = row && row.querySelector('.lbl, .ob-lbl, span');
    if(lbl && !el.hasAttribute('aria-label')) el.setAttribute('aria-label', lbl.textContent.trim());
  }
  el.setAttribute('aria-checked', el.classList.contains('on') ? 'true' : 'false');
}
new MutationObserver(muts=>{
  for(const m of muts){
    if(m.type === 'attributes'){ if(m.target.classList.contains('toggle')) a11ySwitch(m.target); continue; }
    m.addedNodes.forEach(n=>{
      if(n.nodeType !== 1) return;
      if(n.classList.contains('toggle')) a11ySwitch(n);
      n.querySelectorAll && n.querySelectorAll('.toggle').forEach(a11ySwitch);
    });
  }
}).observe(document.body, {subtree:true, childList:true, attributes:true, attributeFilter:['class']});
document.querySelectorAll('.toggle').forEach(a11ySwitch);
document.addEventListener('keydown', e=>{
  const el = e.target;
  if(el && el.classList && (el.classList.contains('toggle') || el.classList.contains('tab')
                             || el.classList.contains('th'))
     && (e.key === 'Enter' || e.key === ' ')){
    e.preventDefault();
    // Sorting redraws the header; keep the focus on the same column.
    const th = el.classList.contains('th') ? [...el.parentNode.children].indexOf(el) : -1;
    el.click();
    if(th >= 0){ const neu = document.querySelectorAll('#thead .th')[th]; if(neu) neu.focus(); }
  }
  // Tab bar as one stop (WAI-ARIA tabs): arrows, Home and End switch and keep
  // the focus on the new tab.
  if(el && el.classList && el.classList.contains('tab')
     && ['ArrowLeft','ArrowRight','Home','End'].includes(e.key)){
    e.preventDefault();
    const ids = VIEWS.map(v=>v.id), i = ids.indexOf(el.dataset.view);
    const n = e.key === 'Home' ? 0 : e.key === 'End' ? ids.length-1
            : (i + (e.key === 'ArrowRight' ? 1 : -1) + ids.length) % ids.length;
    switchView(ids[n]);
    const neu = document.querySelector(`.tab[data-view="${ids[n]}"]`);
    if(neu) neu.focus();
  }
});
// Settings, Buddy and Clawdmeter redraw their page after a change. Used by
// keyboard, the focus then fell back to the start of the page. Remember what
// was pressed and put the focus back on the same control once redrawn.
document.addEventListener('keydown', e=>{
  if(e.key !== 'Enter' && e.key !== ' ') return;
  const el = e.target, box = el && el.closest && el.closest('#settings, #buddy-panel, #clawd-panel, #store-panel');
  if(!box || !el.matches('button, .toggle, [role=button], input[type=radio]')) return;
  const sig = n => (n.getAttribute('aria-label') || n.textContent || '').trim();
  const merk = sig(el), alle = [...box.querySelectorAll('button, .toggle, [role=button], input[type=radio]')];
  const nr = alle.filter(n=>sig(n)===merk).indexOf(el);
  [60, 300, 800].forEach(ms=>setTimeout(()=>{
    const ae = document.activeElement;
    if(ae && ae !== document.body && ae.isConnected) return;
    const neu = [...box.querySelectorAll('button, .toggle, [role=button], input[type=radio]')]
      .filter(n=>sig(n)===merk)[nr];
    if(neu) neu.focus({preventScroll:true});
  }, ms));
});
document.addEventListener('pointermove',e=>{ if(CPdrag) cpPick(e); });
document.addEventListener('pointerup',()=>{ CPdrag=false; });
document.addEventListener('pointercancel',()=>{ CPdrag=false; });
window.addEventListener('blur',()=>{ CPdrag=false; });

function whenReady(){
  if(window.pywebview && window.pywebview.api && typeof window.pywebview.api.get_state === 'function'){
    api = window.pywebview.api; boot();
  } else {
    setTimeout(whenReady, 80);
  }
}
whenReady();
</script>
</body>
</html>"""


# --------------------------------------------------------------------------- #
#  Self-installation (on the first double-click of the downloaded .exe)
# --------------------------------------------------------------------------- #
def _autostart_target_exe():
    """Path of the EXE to start for autostart (installed copy)."""
    if getattr(sys, "frozen", False):
        # Prefer the installed version, otherwise the running one
        installed = os.path.join(install_dir(), "ClaudeSessionBrowser.exe")
        if os.path.isfile(installed):
            return installed
        return os.path.abspath(sys.executable)
    return None  # dev mode: no autostart entry


def set_autostart(enable):
    """Windows autostart via HKCU\\...\\Run. `enable=False` removes the entry.
    """
    if not _IS_WIN:
        return False
    try:
        import winreg
    except Exception:
        return False
    key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
    name = "ClaudeSessionBrowser"
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0,
                            winreg.KEY_ALL_ACCESS) as k:
            if enable:
                exe = _autostart_target_exe()
                if not exe:
                    return False
                # Put it in quotes (path with spaces)
                winreg.SetValueEx(k, name, 0, winreg.REG_SZ, f'"{exe}"')
            else:
                try:
                    winreg.DeleteValue(k, name)
                except FileNotFoundError:
                    pass
        return True
    except Exception:
        return False


def is_autostart_enabled():
    """Read the current autostart state from the registry and check that the
    referenced .exe really exists (orphaned entries are treated as 'not
    active').
    """
    if not _IS_WIN:
        return False
    try:
        import winreg
    except Exception:
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Run",
                            0, winreg.KEY_READ) as k:
            try:
                v, _ = winreg.QueryValueEx(k, "ClaudeSessionBrowser")
                if not v:
                    return False
                # Extract the path - v is typically '"C:\...\exe"'
                path = str(v).strip().strip('"')
                if not os.path.isfile(path):
                    # Orphaned entry - remove it right away
                    try:
                        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                            r"Software\Microsoft\Windows\CurrentVersion\Run",
                                            0, winreg.KEY_ALL_ACCESS) as k2:
                            winreg.DeleteValue(k2, "ClaudeSessionBrowser")
                    except Exception:
                        pass
                    return False
                return True
            except FileNotFoundError:
                return False
    except Exception:
        return False


DESKTOP_LNK = "Claude Session Browser.lnk"   # same name the installer uses


def _desktop_dir():
    """The user's desktop folder, also when it was moved (e.g. to OneDrive)."""
    if _IS_WIN:
        try:
            class _GUID(ctypes.Structure):
                _fields_ = [("d1", ctypes.c_ulong), ("d2", ctypes.c_ushort),
                            ("d3", ctypes.c_ushort), ("d4", ctypes.c_ubyte * 8)]
            # FOLDERID_Desktop {B4BFCC3A-DB2C-424C-B029-7FE99A87C641}
            fid = _GUID(0xB4BFCC3A, 0xDB2C, 0x424C,
                        (ctypes.c_ubyte * 8)(0xB0, 0x29, 0x7F, 0xE9,
                                             0x9A, 0x87, 0xC6, 0x41))
            buf = ctypes.c_wchar_p()
            if ctypes.windll.shell32.SHGetKnownFolderPath(
                    ctypes.byref(fid), 0, None, ctypes.byref(buf)) == 0:
                try:
                    return buf.value
                finally:
                    ctypes.windll.ole32.CoTaskMemFree(buf)
        except Exception:
            pass
    return os.path.join(HOME, "Desktop")


def desktop_shortcut_path():
    return os.path.join(_desktop_dir(), DESKTOP_LNK)


def desktop_shortcut_exists():
    return _IS_WIN and os.path.isfile(desktop_shortcut_path())


def _tell_explorer(path, created):
    """Let Explorer redraw the desktop now. Without it a new shortcut can sit
    there as a blank page until the user presses F5."""
    try:
        SHCNE_CREATE, SHCNE_DELETE, SHCNF_PATHW = 0x2, 0x4, 0x5
        ctypes.windll.shell32.SHChangeNotify(
            SHCNE_CREATE if created else SHCNE_DELETE, SHCNF_PATHW,
            ctypes.c_wchar_p(path), None)
    except Exception:
        pass


def set_desktop_shortcut(enable):
    """Create (enable=True) or remove the desktop shortcut. True on success."""
    if not _IS_WIN:
        return False
    lnk = desktop_shortcut_path()
    if not enable:
        try:
            os.remove(lnk)
        except FileNotFoundError:
            return True
        except OSError:
            return False
        _tell_explorer(lnk, created=False)
        return True
    target = _autostart_target_exe()
    if not target:
        return False
    t_e = _ps_escape(target)
    ps = ("$w=New-Object -ComObject WScript.Shell; "
          f"$s=$w.CreateShortcut('{_ps_escape(lnk)}'); $s.TargetPath='{t_e}'; "
          f"$s.WorkingDirectory='{_ps_escape(os.path.dirname(target))}'; "
          f"$s.IconLocation='{t_e},0'; $s.Save()")
    try:
        subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                       creationflags=0x08000000, timeout=15)  # CREATE_NO_WINDOW
    except (OSError, subprocess.TimeoutExpired):
        return False
    if not os.path.isfile(lnk):
        return False
    _tell_explorer(lnk, created=True)
    return True


def install_dir():
    """Default install location since v1.1.0: installed by Inno Setup to
    %LOCALAPPDATA%\\Programs\\ClaudeSessionBrowser. Only used by
    _autostart_target_exe() as a fallback now.
    """
    base = os.environ.get("LOCALAPPDATA") or os.path.join(HOME, "AppData", "Local")
    return os.path.join(base, "Programs", "ClaudeSessionBrowser")


def _ps_escape(s):
    """Escape a string for PowerShell single-quote literals. In PS a `'` inside
    '...' is escaped as ''.
    """
    return str(s).replace("'", "''")


def _make_shortcuts(target):
    wd = os.path.dirname(target)
    targets = []
    appdata = os.environ.get("APPDATA")
    if appdata:
        targets.append(os.path.join(appdata, "Microsoft", "Windows", "Start Menu",
                                    "Programs", "Claude Session Browser.lnk"))
    targets.append(os.path.join(HOME, "Desktop", "Claude Session Browser.lnk"))
    # Escape the paths - a `'` in a user name (e.g. "O'Brien") would otherwise
    # break out of the string and inject PowerShell code.
    t_e = _ps_escape(target)
    wd_e = _ps_escape(wd)
    for lnk in targets:
        lnk_e = _ps_escape(lnk)
        ps = ("$w=New-Object -ComObject WScript.Shell; "
              f"$s=$w.CreateShortcut('{lnk_e}'); $s.TargetPath='{t_e}'; "
              f"$s.WorkingDirectory='{wd_e}'; $s.IconLocation='{t_e},0'; "
              "$s.Save()")
        try:
            subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                           creationflags=0x08000000)  # CREATE_NO_WINDOW
        except OSError:
            pass


def self_install():
    """Disabled since v1.1.0: installation now goes through the Inno Setup
    installer (%LOCALAPPDATA%\\Programs\\ClaudeSessionBrowser). This old
    onefile self-copy logic copied the exe without the _internal folder in
    onedir builds and made the app unstartable. Kept as a no-op so old calling
    code (main() in older downloads) doesn't break.
    """
    return False


def _migrate_from_selfinstall():
    """v1.1.0 one-time cleanup for users updating from v1.0.x. The old
    self-install logic pointed shortcuts and autostart at
    %LOCALAPPDATA%\\ClaudeSessionBrowser\\ClaudeSessionBrowser.exe (missing
    _internal folder) - with onedir that no longer starts. This function cleans
    that up automatically when the new installed app starts from the Inno Setup
    path. Idempotent - can run at every start and does nothing if already
    clean.
    """
    if not getattr(sys, "frozen", False):
        return
    if not _IS_WIN:
        return
    lad = os.environ.get("LOCALAPPDATA") or ""
    if not lad:
        return
    cur = os.path.abspath(sys.executable)
    new_dir = os.path.join(lad, "Programs", "ClaudeSessionBrowser")
    # Only act if we really are the installed v1.1.0
    if os.path.normcase(cur).lower() != os.path.normcase(
            os.path.join(new_dir, "ClaudeSessionBrowser.exe")).lower():
        return
    old_dir = os.path.join(lad, "ClaudeSessionBrowser")
    old_exe = os.path.join(old_dir, "ClaudeSessionBrowser.exe")
    # 1) Delete the orphaned old exe/dir (never user data - only the exe is in
    # it)
    if os.path.isfile(old_exe):
        try:
            os.remove(old_exe)
        except OSError:
            pass
    if os.path.isdir(old_dir):
        try:
            # Delete only if really empty (safety net)
            if not os.listdir(old_dir):
                os.rmdir(old_dir)
        except OSError:
            pass

    # 2) Redirect shortcuts that point at the old broken path
    def _mentions_old_path(path):
        """Is the old path in the .lnk at all?

        Without this check the migration started PowerShell at EVERY app start
        - and each of those calls flashes up as a console window. A .lnk stores
        paths as ASCII and/or UTF-16, so search in both encodings.
        """
        try:
            with open(path, "rb") as f:
                data = f.read().lower()
        except OSError:
            return False
        needle = old_dir.lower()
        return (needle.encode("utf-8", "ignore") in data
                or needle.encode("utf-16-le", "ignore") in data)

    def _fix_lnk(path):
        if not os.path.isfile(path):
            return
        if not _mentions_old_path(path):
            return          # already points elsewhere - nothing to do
        try:
            # Only via PowerShell, because pywin32 isn't everywhere
            ps_target = _ps_escape(cur)
            ps_wd = _ps_escape(new_dir)
            ps_path = _ps_escape(path)
            ps_old = _ps_escape(old_dir)
            script = (
                "$ws=New-Object -ComObject WScript.Shell;"
                f"$s=$ws.CreateShortcut('{ps_path}');"
                f"if($s.TargetPath.ToLower().StartsWith('{ps_old.lower()}')){{"
                f"  $s.TargetPath='{ps_target}';"
                f"  $s.WorkingDirectory='{ps_wd}';"
                f"  $s.IconLocation='{ps_target},0';"
                f"  $s.Save()"
                "}"
            )
            subprocess.run(["powershell", "-NoProfile", "-Command", script],
                           creationflags=0x08000000, timeout=8)
        except (OSError, subprocess.TimeoutExpired):
            pass

    home = os.path.expanduser("~")
    appdata = os.environ.get("APPDATA")
    _fix_lnk(os.path.join(home, "Desktop", "Claude Session Browser.lnk"))
    if appdata:
        _fix_lnk(os.path.join(appdata, "Microsoft", "Windows", "Start Menu",
                              "Programs", "Claude Session Browser.lnk"))
        # And remove the old startup folder entry entirely (the registry takes
        # over)
        old_startup = os.path.join(appdata, "Microsoft", "Windows", "Start Menu",
                                   "Programs", "Startup",
                                   "Claude Session Browser.lnk")
        if os.path.isfile(old_startup):
            try:
                os.remove(old_startup)
            except OSError:
                pass

    # 3) Redirect the autostart registry entry if it still points at the old
    # path
    try:
        import winreg
        key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0,
                            winreg.KEY_ALL_ACCESS) as k:
            try:
                v, _ = winreg.QueryValueEx(k, "ClaudeSessionBrowser")
                stripped = str(v).strip().strip('"').lower()
                if stripped.startswith(old_dir.lower()):
                    winreg.SetValueEx(k, "ClaudeSessionBrowser", 0,
                                      winreg.REG_SZ, f'"{cur}"')
            except FileNotFoundError:
                pass
    except Exception:
        pass


# --------------------------------------------------------------------------- #
_SINGLE_INSTANCE_MUTEX = "Local\\ClaudeSessionBrowser_SingleInstance_juppeee"
_SINGLE_INSTANCE_LOCKFILE = None  # set on acquire


def _acquire_single_instance():
    """Doubly secured single-instance guard.

    Approach 1: named mutex (`Local\\...`). Windows guarantees that only the
    FIRST process gets owned=True. The handle must be held until the process
    exits.

    Approach 2: additionally an exclusive lock file in `%LOCALAPPDATA%`.
    Catches cases where the mutex handling doesn't work cleanly (e.g. onefile
    extract race, antivirus injection, old Windows version).

    Returns: (owned, mutex_handle). owned=False -> second instance.
    """
    global _SINGLE_INSTANCE_LOCKFILE
    if not _IS_WIN:
        return True, None

    # Approach 1: named mutex
    mutex_says_first = True
    handle = None
    try:
        k = ctypes.windll.kernel32
        ERROR_ALREADY_EXISTS = 183
        # kernel32 with use_last_error so GetLastError can be read correctly
        k.SetLastError(0)
        # CreateMutexW: (SECURITY_ATTRS, bInitialOwner, lpName)
        k.CreateMutexW.restype = ctypes.c_void_p
        handle = k.CreateMutexW(None, False, _SINGLE_INSTANCE_MUTEX)
        err = k.GetLastError()
        if handle and err == ERROR_ALREADY_EXISTS:
            mutex_says_first = False
    except Exception:
        # Mutex failed - rely on the lock file alone
        pass

    # Approach 2: lock file with an exclusive lock
    file_says_first = True
    try:
        lad = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        lock_path = os.path.join(lad, "ClaudeSessionBrowser.instance.lock")
        # On Windows we need msvcrt.locking() for an exclusive lock. If another
        # process already has the file open and locked, we get an OSError here.
        import msvcrt
        lf = open(lock_path, "wb")
        try:
            msvcrt.locking(lf.fileno(), msvcrt.LK_NBLCK, 1)
            _SINGLE_INSTANCE_LOCKFILE = lf  # keep in globals -> lock stays
        except OSError:
            # File locked - another instance is running
            file_says_first = False
            try:
                lf.close()
            except Exception:
                pass
    except Exception:
        pass

    # If EITHER says "second instance", it is one. Only when BOTH say
    # "first instance" may this start carry on.
    owned = mutex_says_first and file_says_first
    if not owned:
        # Don't keep the mutex alive from a failed attempt: as long as any
        # handle is open the mutex exists, and a later attempt could never
        # come out first - not even after the other instance has ended.
        if handle:
            try:
                ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(handle))
            except Exception:
                pass
        handle = None
        # Same for the lock file, if this attempt got it but the mutex said no.
        if file_says_first and _SINGLE_INSTANCE_LOCKFILE is not None:
            try:
                _SINGLE_INSTANCE_LOCKFILE.close()
            except Exception:
                pass
            _SINGLE_INSTANCE_LOCKFILE = None
    return owned, handle


def _screen_w():
    try:
        return int(ctypes.windll.user32.GetSystemMetrics(0)) if _IS_WIN else 1920
    except Exception:
        return 1920


def _screen_h():
    try:
        return int(ctypes.windll.user32.GetSystemMetrics(1)) if _IS_WIN else 1080
    except Exception:
        return 1080


def _position_is_usable(x, y, w, h):
    """True if a window at (x,y) with size (w,h) could still be reached.

    Remembered positions can point into nowhere: a monitor was unplugged, the
    layout changed, or the minimised position -32000 is stored. The window
    would then be outside every screen - visible in the taskbar, not on the
    desktop.

    Not the full area is required, but a piece of title bar the mouse can still
    hit.
    """
    if not _IS_WIN:
        return True
    try:
        u = ctypes.windll.user32
        vx, vy = u.GetSystemMetrics(76), u.GetSystemMetrics(77)
        vw, vh = u.GetSystemMetrics(78), u.GetSystemMetrics(79)
        if vw <= 0 or vh <= 0:
            return True                      # nothing reliable -> allow
        # Overlap of the window and the whole desktop
        ox = min(x + w, vx + vw) - max(x, vx)
        oy = min(y + h, vy + vh) - max(y, vy)
        return ox >= 160 and oy >= 40
    except Exception:
        return True


def _fit_window_to_screen(x, y, w, h):
    """Move a window so it fits entirely into the work area. Returns: (x, y, w,
    h).

    A remembered geometry can come from a larger screen, another scaling or
    another monitor layout. Then the window starts above the desktop and the
    title bar with the X is outside - the window can be neither closed nor
    moved. So first limit the size to the work area, then push the corner
    inside.
    """
    if not _IS_WIN:
        return x, y, w, h
    try:
        x, y, w, h = int(x), int(y), int(w), int(h)
    except (TypeError, ValueError):
        return x, y, w, h
    # The monitor under the window's centre - not under the corner: in the
    # failure case the corner is just outside and would hit the neighbouring
    # monitor.
    work = _win_monitor_work_from_point(x + w // 2, y + h // 2)
    if not work:
        return x, y, w, h
    left, top, right, bottom = work
    aw, ah = right - left, bottom - top
    if aw <= 0 or ah <= 0:
        return x, y, w, h
    w = min(w, aw)
    h = min(h, ah)
    x = max(left, min(x, right - w))
    y = max(top, min(y, bottom - h))
    return x, y, w, h


def _own_window_hwnd():
    """Window handle of our own main window, or 0.

    Searches only among this process's windows - the title alone would also
    match a second instance.
    """
    if not _IS_WIN:
        return 0
    try:
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        own_pid = os.getpid()
        found = {"hwnd": 0}

        EnumWindowsProc = ctypes.WINFUNCTYPE(
            ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

        def enum_cb(hwnd, _lparam):
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value != own_pid:
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            if buf.value.strip().lower() == _OWN_APP_TITLE_EXACT:
                found["hwnd"] = hwnd
                return False
            return True

        user32.EnumWindows(EnumWindowsProc(enum_cb), 0)
        return found["hwnd"]
    except Exception:
        return 0


def _window_is_normal(hwnd):
    """True if the window is neither maximised nor minimised. Without a handle
    (or outside Windows) True - then the caller decides alone.
    """
    if not _IS_WIN or not hwnd:
        return True
    try:
        user32 = ctypes.windll.user32
        return not user32.IsZoomed(hwnd) and not user32.IsIconic(hwnd)
    except Exception:
        return True


def _fit_main_window_now():
    """Bring the main window fully onto the screen. True if something was
    changed.

    Deliberately through the window handle instead of win.move()/win.x:
    pywebview's API works in logical pixels, GetMonitorInfo returns physical
    ones. On a scaled screen (125 %, 150 %) those would be two different scales
    - through the handle everything stays in one.
    """
    hwnd = _own_window_hwnd()
    if not hwnd:
        return False
    # A maximised window reaches a few pixels past the screen on purpose;
    # "fitting" it would change its size while it stays flagged maximised.
    if not _window_is_normal(hwnd):
        return False
    try:
        user32 = ctypes.windll.user32

        class RECT(ctypes.Structure):
            _fields_ = [("l", ctypes.c_long), ("t", ctypes.c_long),
                        ("r", ctypes.c_long), ("b", ctypes.c_long)]

        rc = RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(rc)):
            return False
        x, y, w, h = rc.l, rc.t, rc.r - rc.l, rc.b - rc.t
        if w <= 0 or h <= 0:
            return False
        nx, ny, nw, nh = _fit_window_to_screen(x, y, w, h)
        if (nx, ny, nw, nh) == (x, y, w, h):
            return False
        SWP_NOZORDER, SWP_NOACTIVATE = 0x0004, 0x0010
        user32.SetWindowPos(hwnd, 0, nx, ny, nw, nh,
                            SWP_NOZORDER | SWP_NOACTIVATE)
        return True
    except Exception:
        return False


_INSTANCE_INFO = os.path.join(
    os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"),
    "ClaudeSessionBrowser.instance.json")


def _write_instance_info():
    """Tell later starts which version owns the single-instance lock."""
    try:
        with open(_INSTANCE_INFO, "w", encoding="utf-8") as fh:
            json.dump({"pid": os.getpid(), "version": VERSION}, fh)
    except OSError:
        pass


def _read_instance_info():
    try:
        with open(_INSTANCE_INFO, encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def _other_app_pids():
    """PIDs of other processes running this app's executable."""
    if not _IS_WIN or not getattr(sys, "frozen", False):
        return []
    try:
        from ctypes import wintypes

        class PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                        ("th32ProcessID", wintypes.DWORD),
                        ("th32DefaultHeapID", ctypes.c_void_p),
                        ("th32ModuleID", wintypes.DWORD),
                        ("cntThreads", wintypes.DWORD),
                        ("th32ParentProcessID", wintypes.DWORD),
                        ("pcPriClassBase", ctypes.c_long),
                        ("dwFlags", wintypes.DWORD),
                        ("szExeFile", ctypes.c_wchar * 260)]
        k32 = ctypes.windll.kernel32
        k32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
        snap = k32.CreateToolhelp32Snapshot(0x2, 0)
        if not snap or snap == ctypes.c_void_p(-1).value:
            return []
        me, name = os.getpid(), os.path.basename(sys.executable).lower()
        pids = []
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = k32.Process32FirstW(ctypes.c_void_p(snap), ctypes.byref(entry))
        while ok:
            if (entry.szExeFile.lower() == name
                    and entry.th32ProcessID != me):
                pids.append(int(entry.th32ProcessID))
            ok = k32.Process32NextW(ctypes.c_void_p(snap), ctypes.byref(entry))
        k32.CloseHandle(ctypes.c_void_p(snap))
        return pids
    except Exception:
        return []


def _terminate(pid):
    try:
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x0001, False, int(pid))   # PROCESS_TERMINATE
        if h:
            k32.TerminateProcess(h, 0)
            k32.CloseHandle(h)
    except Exception:
        pass


def _resolve_second_start():
    """Another instance holds the lock. Returns (owned, mutex_handle) if this
    start should carry on, or None if it should quit.

    After an update the old version can still be running hidden in the tray
    (closing it for the installer is not reliable for a window-less app).
    The lock can't be stale - Windows releases it when a process ends - so
    there is always a live owner. If it is a different version (or one from
    before this check, which writes no instance info), it is outdated: end it
    and take over. If it is this version, bring its window up and quit.
    """
    info = None
    # A start of this version that won the lock a moment ago may not have
    # written its info yet; give it a moment before judging.
    for _ in range(6):
        info = _read_instance_info()
        if info and int(info.get("pid") or 0) in _other_app_pids():
            break
        info = None
        time.sleep(0.25)
    outdated = (info is None) or (str(info.get("version")) != VERSION)
    if outdated:
        for pid in _other_app_pids():
            _terminate(pid)
        for _ in range(40):
            owned, handle = _acquire_single_instance()
            if owned:
                return owned, handle
            time.sleep(0.25)
        return None
    # Same version: its window may still be starting up.
    for _ in range(30):
        if _restore_existing_window():
            return None
        owned, handle = _acquire_single_instance()
        if owned:                      # it went away meanwhile
            return owned, handle
        time.sleep(0.5)
    return None


# What an update leaves in %TEMP%: the updater's scratch copy (~10 MB, it
# can't delete itself while running), the downloaded installer if the
# updater didn't get to it, and interrupted downloads.
_UPDATE_LEFTOVERS = ("csb_updater_run.exe", "ClaudeSessionBrowser_setup.exe",
                     "ClaudeSessionBrowser_setup.exe.part",
                     "ClaudeSessionBrowser_update.exe",
                     "ClaudeSessionBrowser_update.exe.part")


def _clean_update_leftovers(min_age_s=120):
    """Delete update leftovers in %TEMP%. Runs at start, when no update is
    in progress; anything younger than `min_age_s` is left alone in case an
    update is just running."""
    tmp = tempfile.gettempdir()
    now = time.time()
    removed = []
    for name in _UPDATE_LEFTOVERS:
        p = os.path.join(tmp, name)
        try:
            if now - os.path.getmtime(p) >= min_age_s:
                os.remove(p)
                removed.append(name)
        except OSError:
            pass
    return removed


def _app_log(msg):
    """One line in the app's log (csb_clawdmeter.log, next to the Clawdmeter
    lines). Never raises."""
    try:
        from clawdmeter import file_log
        file_log("app: " + msg)
    except Exception:
        pass


# Tells the page it is hidden (in the tray) or shown again: document.hidden
# answers accordingly and a visibilitychange event fires, as if Chromium had
# hidden the page itself.
_PAGE_HIDDEN_JS = """(function(h){
  if(h) Object.defineProperty(document, 'hidden', {get: () => true, configurable: true});
  else delete document.hidden;
  document.dispatchEvent(new Event('visibilitychange'));
})(%s);"""


def _webview_memory_saver(win):
    """Put WebView2 in its low-memory mode while the window is hidden.

    Most of the time the app sits in the tray, but the browser engine behind
    the window kept its full ~300 MB. WebView2 has a documented target level
    for inactive apps (it trims caches and working set); it goes to Low when
    the window is hidden and back to Normal when it is shown. The page is
    told by script that it is hidden, so its timers rest in the tray.
    Returns True if it could be wired up (older WebView2 SDKs lack it)."""
    try:
        form = win.native
        from Microsoft.Web.WebView2.Core import (
            CoreWebView2MemoryUsageTargetLevel as Level)
    except Exception:
        return False
    if form is None:
        return False

    def apply(_sender=None, _args=None, shown=None, why="visibility"):
        if shown is None:
            shown = bool(form.Visible)
        wv = form.browser.webview
        # The browser control is no longer hidden with the window (1.8.2
        # did, for Chromium to throttle the page). Shown again it did not
        # always draw: the maintainer's log had "browser control shown" right
        # before an empty dark window. It stays visible now; a control still
        # hidden (from an older start) is shown.
        try:
            if shown and not bool(wv.Visible):
                wv.Visible = True
                _app_log(f"{why}: browser control was hidden, shown")
        except Exception:
            pass
        try:
            core = wv.CoreWebView2
            if core is not None:
                core.MemoryUsageTargetLevel = (
                    Level.Normal if shown else Level.Low)
                # The page is told directly that it is hidden, so its timers
                # rest in the tray as before.
                core.ExecuteScriptAsync(_PAGE_HIDDEN_JS % ("false" if shown else "true"))
        except Exception:
            pass

    # A crashed page process also leaves the window empty. Say so in the log
    # and load the page again instead of showing nothing.
    try:
        core0 = form.browser.webview.CoreWebView2

        def failed(_s, args):
            try:
                kind = str(args.ProcessFailedKind)
            except Exception:
                kind = "?"
            _app_log(f"browser process failed ({kind}), reloading")
            try:
                core0.Reload()
            except Exception as e:
                _app_log(f"reload failed: {e}")
        if core0 is not None:
            core0.ProcessFailed += failed
    except Exception:
        pass
    try:
        form.VisibleChanged += apply
        # Opened from the taskbar or the desktop icon, a second start shows
        # the window with ShowWindow from its own process. On the
        # maintainer's PC that does not raise VisibleChanged, so the memory
        # level and the page would stay in their tray state. An activated
        # window is on screen, so it counts as shown (when it already is,
        # this changes nothing).
        form.Activated += lambda _s=None, _a=None: apply(shown=True, why="activated")
    except Exception:
        return False
    return True


# The running app waits on this event; a second start sets it, and the app
# opens its own window the way "Open" in the tray does.
#
# Why not ShowWindow from the second start, as before: Windows replaces the
# first ShowWindow call of a process with the show state its launcher passed
# in STARTUPINFO - SW_SHOWNORMAL from the taskbar and shortcuts. SW_SHOWNORMAL
# un-maximises the window and sends no WM_SHOWWINDOW, so WinForms still
# believes the window is hidden and leaves the browser control invisible: an
# empty window, at its normal size. Reproduced on a Windows runner by starting
# the second instance with that STARTUPINFO.
_OPEN_EVENT = "Local\\ClaudeSessionBrowser.Open"


def _signal_open(hwnd):
    """Second start: ask the running app to open its window. True if a
    running app that listens (1.8.4 and later) was told."""
    try:
        from ctypes import wintypes
        k32 = ctypes.windll.kernel32
        k32.OpenEventW.restype = wintypes.HANDLE
        ev = k32.OpenEventW(0x0002, False, _OPEN_EVENT)     # EVENT_MODIFY_STATE
        if not ev:
            return False
        try:
            pid = wintypes.DWORD()
            ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            # Windows only lets a process bring its window to the front when
            # the foreground process (this one) allows it.
            ctypes.windll.user32.AllowSetForegroundWindow(pid.value)
            ok = bool(k32.SetEvent(ev))
        finally:
            k32.CloseHandle(ev)
        if ok:
            _app_log("second start: asked the running app to open its window")
        return ok
    except Exception:
        return False


def _listen_for_open(open_window):
    """Running app: open the window whenever a second start sets the event.
    Returns the event handle (kept for the life of the process) or None."""
    if not _IS_WIN:
        return None
    try:
        from ctypes import wintypes
        k32 = ctypes.windll.kernel32
        k32.CreateEventW.restype = wintypes.HANDLE
        ev = k32.CreateEventW(None, False, False, _OPEN_EVENT)   # auto-reset
        if not ev:
            return None
    except Exception:
        return None

    def wait():
        while True:
            if k32.WaitForSingleObject(ev, 0xFFFFFFFF) != 0:     # INFINITE
                return
            _app_log("open requested by a second start")
            try:
                open_window()
            except Exception as e:
                _app_log(f"opening failed: {e}")

    threading.Thread(target=wait, name="OpenListener", daemon=True).start()
    return ev


def _restore_existing_window():
    """Find the main window of the running instance and bring it to the front
    (also out of the tray if hidden). Returns True if something was found and
    activated.
    """
    if not _IS_WIN:
        return False
    try:
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        found = {"hwnd": 0}

        EnumWindowsProc = ctypes.WINFUNCTYPE(
            ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

        def enum_cb(hwnd, _lparam):
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value.strip().lower()
            if title == _OWN_APP_TITLE_EXACT:
                found["hwnd"] = hwnd
                return False  # stop enum
            return True

        user32.EnumWindows(EnumWindowsProc(enum_cb), 0)
        hwnd = found["hwnd"]
        if not hwnd:
            _app_log("second start: no window of the running app found")
            return False
        _app_log(f"second start: showing the running app's window "
                 f"(visible={bool(user32.IsWindowVisible(hwnd))}, "
                 f"minimised={bool(user32.IsIconic(hwnd))})")
        if _signal_open(hwnd):
            return True
        # SW_RESTORE=9, SW_SHOW=5. Check IsIconic for minimised.
        SW_RESTORE = 9
        SW_SHOW = 5
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, SW_RESTORE)
        else:
            user32.ShowWindow(hwnd, SW_SHOW)
        # SetForegroundWindow is often restricted by Windows. Trick: briefly
        # pull the window to the very top and let go again.
        HWND_TOPMOST = -1
        HWND_NOTOPMOST = -2
        SWP_NOMOVE = 0x0002
        SWP_NOSIZE = 0x0001
        SWP_SHOWWINDOW = 0x0040
        user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0,
                            SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)
        user32.SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0,
                            SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)
        user32.SetForegroundWindow(hwnd)
        return True
    except Exception:
        return False


def main():
    # Hook call: just write the message and leave at once. No window, no
    # single-instance lock - otherwise every hook call would collide with the
    # running app.
    if "--csb-hook" in sys.argv:
        try:
            _hook_entry()
        except Exception:
            pass
        return
    if self_install():
        return  # downloaded instance exits; the installed copy runs
    try:
        _migrate_from_selfinstall()
    except Exception:
        pass
    # Single-instance guard: only one app instance at a time. Another
    # double-click brings the existing (possibly tray-hidden) instance to the
    # front instead of starting a new one.
    owned, mutex_handle = _acquire_single_instance()
    if not owned:
        # Never start a second instance alongside a running one. Either this
        # start takes over from an outdated version, or it hands over to the
        # running one and quits.
        taken = _resolve_second_start()
        if taken is None:
            return
        owned, mutex_handle = taken
    _write_instance_info()
    _app_log(f"start, version {VERSION}")
    # Keep the handle in module scope until the process ends (otherwise the
    # mutex goes away).
    globals()["_SINGLE_INSTANCE_HANDLE"] = mutex_handle
    api = Api()
    s = api.settings
    kw = dict(
        html=build_html(), js_api=api, min_size=(820, 520),
        resizable=True, background_color="#14100e",
        width=int(s.get("win_w") or 1180),
        height=int(s.get("win_h") or 760),
        maximized=bool(s.get("win_max")),
    )
    if s.get("win_x") is not None and s.get("win_y") is not None:
        wx, wy = int(s["win_x"]), int(s["win_y"])
        if _position_is_usable(wx, wy, kw["width"], kw["height"]):
            kw["x"], kw["y"] = wx, wy
        else:
            # Discard a position that became unreachable instead of putting the
            # window into nowhere. Without x/y pywebview centres it by itself.
            s["win_x"] = s["win_y"] = None
            s["win_max"] = False
            kw["maximized"] = False
            try:
                save_json(SETTINGS_FILE, s)
            except Exception:
                pass
    win = webview.create_window("Claude Session Browser", **kw)
    api.bind_window(win)

    # Autostart: register at first start if the default is on. The user can
    # turn it off in the settings.
    if getattr(sys, "frozen", False):
        want_autostart = bool(s.get("autostart", True))
        already = is_autostart_enabled()
        if want_autostart and not already:
            if set_autostart(True):
                s["autostart_registered"] = True
                save_json(SETTINGS_FILE, s)
        elif not want_autostart and already:
            set_autostart(False)
        # Desktop shortcut: only once the user has chosen in the settings.
        # An update re-runs the installer, which may put the shortcut back
        # (or not) according to the choice made at the first install.
        want_lnk = s.get("desktop_shortcut")
        if want_lnk is not None and bool(want_lnk) != desktop_shortcut_exists():
            set_desktop_shortcut(bool(want_lnk))

    # Keep sessions by default (Claude Code deletes them after 30 days);
    # the UI tells the user once and offers to turn it off.
    try:
        if keep_sessions_by_default(s):
            s["keep_sessions_notice"] = True
        save_json(SETTINGS_FILE, s)
    except Exception:
        pass

    try:
        _clean_update_leftovers()
    except Exception:
        pass

    # Our status line points at a copy of the helper; keep that copy current
    # with the installed version (an update brings a new one).
    statusline_aktualisieren()

    # Start the buddy automatically if it was on last time.
    if s.get("buddy", {}).get("enabled"):
        try:
            api.buddy.start()
        except Exception:
            pass

    # Start the Clawdmeter link if it was on last time.
    if s.get("clawdmeter"):
        try:
            link = api._clawd_link()
            if link:
                link.start()
        except Exception:
            pass

    # Limit watch. Reads what Claude Code reported through the status
    # line - runs without Clawdmeter hardware too.
    if s.get("notify_limit_reset", True) or s.get("notify_limit_near", True):
        try:
            from clawdmeter import UsageWatcher

            def _link_covers():
                link = getattr(api, "_clawdmeter", None)
                return bool(link and link.status().get("connected"))

            api._usage_watcher = UsageWatcher(api.on_usage_meta,
                                              is_covered=_link_covers)
            api._usage_watcher.start()
        except Exception:
            pass

    # System tray - active if "close_to_tray" is set (default).
    _quit_wanted = {"v": False}

    def real_quit():
        _quit_wanted["v"] = True
        try:
            for w in list(webview.windows):
                w.destroy()
        except Exception:
            pass

    tray = TrayManager(lambda: (webview.windows[0] if webview.windows else None),
                       real_quit)
    if s.get("close_to_tray", True):
        tray.start()
    globals()["_OPEN_EVENT_HANDLE"] = _listen_for_open(tray.show_main)

    def on_before_close():
        # Returning True allows closing, False prevents it. IMPORTANT: only
        # hide to the tray if the tray icon is actually running - otherwise the
        # user would have no way to get the hidden window back (zombie
        # process).
        if (api.settings.get("close_to_tray", True)
                and not _quit_wanted["v"]
                and tray.icon is not None):
            try:
                win.hide()
            except Exception:
                pass
            return False
        return True

    try:
        win.events.closing += on_before_close
    except Exception:
        pass

    # Make it reachable for the UI: really quit via the app
    api._real_quit = real_quit
    api._tray = tray

    try:
        webview.start()
    finally:
        try:
            api.buddy.stop()
        except Exception:
            pass
        try:
            tray.stop()
        except Exception:
            pass


if __name__ == "__main__":
    main()
