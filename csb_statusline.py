"""Status line and hook helper for Claude Code.

Claude Code runs the configured status line command after its responses and
hands it a JSON description of the session on stdin. For Pro, Max and Ultra
plans that JSON includes `rate_limits` - the same 5-hour and 7-day usage the
Clawdmeter and the limit warnings show. This helper stores those numbers in
~/.claude/csb/usage.json for the Session Browser and prints a short usage line
as the status line.

It is the app's only source for usage: the app never reads Claude Code's
credentials and never calls the API itself.

With --csb-hook it handles Claude Code's hook events instead (permission
prompt, subagent, compacting, failure) and stores the last one per session
in ~/.claude/csb_hooks/ for the buddy. It used to be the whole app that
Claude Code started for each event (~440 ms); this helper takes a fraction.

Standard library only and nothing heavy imported, because Claude Code starts
it often and waits for its output.
"""

import json
import os
import re
import sys
import time

USAGE_DIR = os.path.join(os.path.expanduser("~"), ".claude", "csb")
USAGE_FILE = os.path.join(USAGE_DIR, "usage.json")

HOOK_DIR = os.path.join(os.path.expanduser("~"), ".claude", "csb_hooks")
HOOK_MARK = "--csb-hook"
HOOK_KEEP_S = 7 * 24 * 3600

# Which buddy state belongs to which hook event. The names are animation
# names; one that doesn't exist yet simply isn't shown.
HOOK_STATE = {
    "Notification": "awaiting_approval",
    "SubagentStart": "subagent",
    "SubagentStop": None,
    "PreCompact": "compact",
    "PostCompact": None,
    "StopFailure": "error",
}


def hook_entry(data, now=None):
    """What is kept of a hook event (field names as the app reads them)."""
    event = str(data.get("hook_event_name") or "")[:40]
    return {
        "ereignis": event,
        "zustand": HOOK_STATE.get(event),
        "meldung": str(data.get("message") or "")[:300],
        "grund": str(data.get("error") or "")[:80],
        "zeit": time.time() if now is None else now,
    }


def run_hook(stdin_bytes, hook_dir=HOOK_DIR, now=None):
    """Store one hook event; returns the file written, or None."""
    now = time.time() if now is None else now
    try:
        data = json.loads(stdin_bytes.decode("utf-8", "replace") or "{}")
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    # The id comes from outside and ends up in a path: keep only what a
    # session id can contain.
    sid = re.sub(r"[^A-Za-z0-9_-]", "", str(data.get("session_id") or ""))[:64]
    sid = sid or "unbekannt"
    path = os.path.join(hook_dir, sid + ".json")
    try:
        os.makedirs(hook_dir, exist_ok=True)
        tmp = "%s.%d.tmp" % (path, os.getpid())
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(hook_entry(data, now), fh)
        os.replace(tmp, path)
    except OSError:
        return None
    # Every session leaves a file; remove week-old ones so the folder doesn't
    # keep growing.
    try:
        for name in os.listdir(hook_dir):
            p = os.path.join(hook_dir, name)
            try:
                if now - os.path.getmtime(p) > HOOK_KEEP_S:
                    os.remove(p)
            except OSError:
                pass
    except OSError:
        pass
    return path


# Window name in Claude Code's JSON -> its length in seconds.
WINDOWS = {"five_hour": 5 * 3600, "seven_day": 7 * 86400}


def _number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def merge(old, rate_limits, now):
    """New window data from Claude Code, merged with what was stored.

    Claude Code drops a window from `rate_limits` once its reset time has
    passed. Such a window is kept as empty (0 %) for one more window length,
    so "just reset" stays distinguishable from "this plan has no such window"
    (weekly-only plans never report a 5-hour window).
    """
    old = old if isinstance(old, dict) else {}
    rate_limits = rate_limits if isinstance(rate_limits, dict) else {}
    out = {}
    for key, length in WINDOWS.items():
        new = rate_limits.get(key)
        if isinstance(new, dict):
            pct = _number(new.get("used_percentage"))
            if pct is not None:
                out[key] = {"used_percentage": max(0.0, min(100.0, pct)),
                            "resets_at": _number(new.get("resets_at")) or 0.0}
                continue
        prev = old.get(key)
        if not isinstance(prev, dict):
            continue
        reset = _number(prev.get("resets_at")) or 0.0
        if not reset:
            continue
        if now >= reset + length:
            continue                      # long gone: forget it
        pct = _number(prev.get("used_percentage")) or 0.0
        out[key] = {"used_percentage": 0.0 if now >= reset else pct,
                    "resets_at": reset}
    return out


def read_usage(path=USAGE_FILE):
    try:
        with open(path, encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def write_usage(windows, now, path=USAGE_FILE):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = "%s.%d.tmp" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"at": now, "windows": windows}, fh)
    os.replace(tmp, path)                 # readers never see half a file


def status_text(windows, now):
    """The line Claude Code shows. ASCII only: it goes through any console."""
    parts = []
    for key, label in (("five_hour", "5h"), ("seven_day", "week")):
        w = windows.get(key)
        if isinstance(w, dict):
            pct = w.get("used_percentage") or 0.0
            if (w.get("resets_at") or 0) and now >= w["resets_at"]:
                pct = 0.0
            parts.append("%s %d%%" % (label, round(pct)))
    return " | ".join(parts)


def run(stdin_bytes, now=None, path=USAGE_FILE):
    """Handle one status line call; returns the text to print."""
    now = time.time() if now is None else now
    try:
        data = json.loads(stdin_bytes.decode("utf-8", "replace") or "{}")
    except ValueError:
        data = {}
    stored = read_usage(path)
    windows = stored.get("windows") if isinstance(stored.get("windows"), dict) else {}
    rate_limits = data.get("rate_limits") if isinstance(data, dict) else None
    # Only after the session's first response does Claude Code send
    # rate_limits. Before that, keep what is stored.
    if isinstance(rate_limits, dict) and rate_limits:
        windows = merge(windows, rate_limits, now)
        try:
            write_usage(windows, now, path)
        except OSError:
            pass
    return status_text(windows, now)


def main():
    if HOOK_MARK in sys.argv[1:]:
        try:
            run_hook(sys.stdin.buffer.read())
        except Exception:
            pass
        return
    try:
        text = run(sys.stdin.buffer.read())
    except Exception:
        text = ""
    try:
        sys.stdout.buffer.write(text.encode("ascii", "replace"))
        sys.stdout.flush()
    except Exception:
        pass


if __name__ == "__main__":
    main()
