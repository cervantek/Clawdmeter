#!/usr/bin/env python3
"""Claude Code hook + status line helper for the macOS activity bridge.

Claude Code starts this script; it never talks to the network and never reads
credentials. Two modes:

  clawd_hook.py hook        Called for hook events (UserPromptSubmit,
                            PreToolUse, PostToolUse, Stop, Notification, ...).
                            Stores what the session is doing in
                            ~/.claude/clawdmeter/sessions/<session_id>.json.

  clawd_hook.py statusline  Called as Claude Code's status line. Stores the
                            `rate_limits` Claude Code hands it (5-hour and
                            7-day usage) in ~/.claude/clawdmeter/usage.json
                            and prints a short status line.

clawd_activity_daemon.py reads both files and drives the Clawdmeter over BLE.

Standard library only and nothing slow: Claude Code waits for hooks and the
status line on every event.
"""

import json
import os
import re
import sys
import time

BASE_DIR = os.path.join(os.path.expanduser("~"), ".claude", "clawdmeter")
SESSIONS_DIR = os.path.join(BASE_DIR, "sessions")
USAGE_FILE = os.path.join(BASE_DIR, "usage.json")
SESSION_KEEP_S = 24 * 3600

WINDOWS = {"five_hour": 5 * 3600, "seven_day": 7 * 86400}


def _write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = "%s.%d.tmp" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    os.replace(tmp, path)


def _read_json(path):
    try:
        with open(path, encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _stdin_json():
    try:
        d = json.loads(sys.stdin.buffer.read().decode("utf-8", "replace") or "{}")
        return d if isinstance(d, dict) else {}
    except ValueError:
        return {}


# --------------------------------------------------------------------------
# Hooks
# --------------------------------------------------------------------------

def hook_record(data, now):
    """Turn one hook event into the session record, or None to delete it."""
    event = str(data.get("hook_event_name") or "")
    rec = {"event": event, "at": now, "cwd": str(data.get("cwd") or "")[:200]}
    if event == "SessionEnd":
        return None
    if event in ("PreToolUse", "PostToolUse", "PostToolUseFailure",
                 "PermissionRequest"):
        rec["tool"] = str(data.get("tool_name") or "")[:80]
    if event == "Notification":
        rec["ntype"] = str(data.get("notification_type") or "")[:40]
        rec["message"] = str(data.get("message") or "")[:200]
    if event == "StopFailure":
        rec["error"] = str(data.get("error") or data.get("reason") or "")[:200]
    return rec


IDLE_EVENTS = {"Stop", "StopFailure", "SessionStart", "PostCompact"}
BACKGROUND_EVENTS = {"SubagentStart", "SubagentStop", "PostToolUse",
                     "PostToolUseFailure", "Notification"}
EVENT_LOG = os.path.join(BASE_DIR, "events.log")
EVENT_LOG_MAX = 256 * 1024


def _log_event(sid, data, now):
    """Append one line per hook event (for debugging what the device shows)."""
    try:
        if os.path.getsize(EVENT_LOG) > EVENT_LOG_MAX:
            os.replace(EVENT_LOG, EVENT_LOG + ".1")
    except OSError:
        pass
    try:
        os.makedirs(BASE_DIR, exist_ok=True)
        line = "%s %s %s %s %s\n" % (
            time.strftime("%H:%M:%S", time.localtime(now)), sid[:8],
            data.get("hook_event_name", ""), data.get("tool_name", "") or "",
            data.get("agent_type", "") or data.get("notification_type", "") or "")
        with open(EVENT_LOG, "a", encoding="utf-8") as fh:
            fh.write(line)
    except OSError:
        pass


def run_hook():
    data = _stdin_json()
    now = time.time()
    sid = re.sub(r"[^A-Za-z0-9_-]", "", str(data.get("session_id") or ""))[:64]
    if not sid:
        return
    path = os.path.join(SESSIONS_DIR, sid + ".json")
    rec = hook_record(data, now)
    _log_event(sid, data, now)
    try:
        prev = _read_json(path)
        # Claude Code runs small helpers after a reply ends (they show up as
        # subagent events). Once a session has stopped, they must not make it
        # look busy again; only a new prompt or tool call does.
        if (rec is not None and prev.get("event") in IDLE_EVENTS
                and rec["event"] in BACKGROUND_EVENTS):
            return
        if rec is None:
            os.remove(path)
        else:
            # Keep the last tool call: tools often finish in under a second,
            # the daemon holds their animation for a few seconds afterwards.
            if "tool" not in rec and prev.get("tool"):
                rec["last_tool"] = prev.get("tool")
                rec["last_tool_at"] = prev.get("tool_at", prev.get("at", 0))
            elif "tool" in rec:
                rec["tool_at"] = now if rec["event"] == "PreToolUse" else prev.get("tool_at", now)
            _write_json(path, rec)
    except OSError:
        pass
    # Housekeeping: drop day-old session files.
    try:
        for name in os.listdir(SESSIONS_DIR):
            p = os.path.join(SESSIONS_DIR, name)
            try:
                if now - os.path.getmtime(p) > SESSION_KEEP_S:
                    os.remove(p)
            except OSError:
                pass
    except OSError:
        pass


# --------------------------------------------------------------------------
# Status line
# --------------------------------------------------------------------------

def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def merge_windows(old, rate_limits, now):
    """Merge new rate_limits with stored windows.

    Claude Code drops a window once its reset has passed; keep it as 0 % for
    one more window length so "just reset" differs from "plan has no such
    window" (weekly-only plans never report a 5-hour window).
    """
    old = old if isinstance(old, dict) else {}
    rate_limits = rate_limits if isinstance(rate_limits, dict) else {}
    out = {}
    for key, length in WINDOWS.items():
        new = rate_limits.get(key)
        if isinstance(new, dict):
            pct = _num(new.get("used_percentage"))
            if pct is not None:
                out[key] = {"used_percentage": max(0.0, min(100.0, pct)),
                            "resets_at": _num(new.get("resets_at")) or 0.0}
                continue
        prev = old.get(key)
        if not isinstance(prev, dict):
            continue
        reset = _num(prev.get("resets_at")) or 0.0
        if not reset or now >= reset + length:
            continue
        pct = _num(prev.get("used_percentage")) or 0.0
        out[key] = {"used_percentage": 0.0 if now >= reset else pct,
                    "resets_at": reset}
    return out


def run_statusline():
    data = _stdin_json()
    now = time.time()
    rl = data.get("rate_limits")
    stored = _read_json(USAGE_FILE)
    windows = stored.get("windows") if isinstance(stored.get("windows"), dict) else {}
    if isinstance(rl, dict):
        windows = merge_windows(windows, rl, now)
        try:
            _write_json(USAGE_FILE, {"windows": windows, "at": now})
        except OSError:
            pass

    model = data.get("model") if isinstance(data.get("model"), dict) else {}
    parts = []
    if model.get("display_name"):
        parts.append(str(model["display_name"]))
    labels = {"five_hour": "5h", "seven_day": "wk"}
    for key in ("five_hour", "seven_day"):
        w = windows.get(key)
        if isinstance(w, dict):
            parts.append("%s %d%%" % (labels[key], round(w.get("used_percentage") or 0)))
    sys.stdout.write(" · ".join(parts))


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    try:
        if mode == "hook":
            run_hook()
        elif mode == "statusline":
            run_statusline()
    except Exception:
        pass   # never break Claude Code over a display gadget
    return 0


if __name__ == "__main__":
    sys.exit(main())
