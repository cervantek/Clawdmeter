#!/usr/bin/env python3
"""Clawdmeter activity bridge for macOS.

The macOS counterpart of the Claude Session Browser's Clawdmeter link: the
device shows *what Claude Code is doing*, not only how much quota is used.

  - Usage numbers come from Claude Code's own status line (clawd_hook.py
    statusline -> ~/.claude/clawdmeter/usage.json). No OAuth token is read
    and no API request is made.
  - Activity comes from Claude Code hooks (clawd_hook.py hook ->
    ~/.claude/clawdmeter/sessions/*.json) and is sent as the payload's `a`
    field: the name of the animation the device should play.

BLE discovery/connect is shared with claude_usage_daemon.py.
"""

import asyncio
import json
import signal
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from bleak import BleakClient
from bleak.exc import BleakError

import claude_usage_daemon as base
from claude_usage_daemon import log

BASE_DIR = Path.home() / ".claude" / "clawdmeter"
SESSIONS_DIR = BASE_DIR / "sessions"
USAGE_FILE = BASE_DIR / "usage.json"

POLL_INTERVAL = 60      # resend usage at least this often
TICK = 0.5              # how often activity is re-evaluated
MIN_HOLD_S = 2.5        # an animation stays at least this long...
TOOL_HOLD_S = 5.0       # ...and a finished tool's animation this long
DONE_HOLD_S = 180.0     # "done" shows for 3 min, then the device decides
WORK_STALE_S = 600.0    # a working state without any new event is stale
ALLOW_STALE_S = 1800.0  # unanswered permission prompt

# Morning greeting: spoken once a day on the first Claude Code activity in
# this window. It starts at 5 so late-night work doesn't use it up.
GREET_TZ = ZoneInfo("America/Los_Angeles")
GREET_FROM_H, GREET_UNTIL_H = 5, 10
# "Done for the day?" reminder: weekdays at 5 PM if Claude Code is working. A
# few minutes of slack cover the pause between two prompts. States that can sit
# there with nobody around don't count as working.
EVENING_H, EVENING_MINUTES = 17, 5
NOT_WORKING = {"allow", "error", "limit"}

# Tool name -> animation. Anything not listed counts as coding/writing.
TOOL_ANIM = {
    "read": "tool read", "notebookread": "tool read",
    "glob": "tool search", "grep": "tool search", "toolsearch": "tool search",
    "ls": "tool search",
    "bash": "tool bash", "bashoutput": "tool bash", "monitor": "tool bash",
    "taskstop": "tool bash", "killshell": "tool bash",
    "webfetch": "tool web", "websearch": "tool web",
    "agent": "subagent", "task": "subagent",
}
THINK_TOOLS = {"todowrite", "toolsearch_select", "skill", "askuserquestion"}

PRIORITY = {
    "allow": 6, "error": 5, "limit": 5, "compact": 4, "subagent": 3,
    "tool read": 2, "tool search": 2, "tool bash": 2, "tool web": 2,
    "work coding": 2, "work think": 2, "done": 1, "": 0,
}


def tool_anim(name: str) -> str:
    n = (name or "").strip().lower()
    if not n:
        return "work think"
    if n.startswith("mcp__"):
        return "tool web"
    if n in THINK_TOOLS:
        return "work think"
    return TOOL_ANIM.get(n, "work coding")


def session_anim(rec: dict, now: float) -> str:
    """Animation for one session's last hook event ("" = nothing to show)."""
    ev = rec.get("event", "")
    try:
        age = now - float(rec.get("at") or 0)
    except (TypeError, ValueError):
        return ""
    if age < -5:
        return ""

    if ev == "PermissionRequest":
        return "allow" if age < ALLOW_STALE_S else ""
    if ev == "Notification":
        nt = (rec.get("ntype") or "").lower()
        msg = (rec.get("message") or "").lower()
        if nt in ("permission_prompt", "elicitation_dialog") or "permission" in msg:
            return "allow" if age < ALLOW_STALE_S else ""
        return "done" if age < DONE_HOLD_S else ""
    if ev in ("Stop", "PostCompact"):
        return "done" if age < DONE_HOLD_S else ""
    if ev == "StopFailure":
        if age >= DONE_HOLD_S:
            return ""
        err = (rec.get("error") or "").lower()
        return "limit" if ("rate" in err or "limit" in err) else "error"

    if age >= WORK_STALE_S:
        return ""
    if ev == "UserPromptSubmit":
        return "work think"
    if ev == "PreToolUse":
        return tool_anim(rec.get("tool", ""))
    if ev in ("PostToolUse", "PostToolUseFailure"):
        try:
            since = now - float(rec.get("tool_at") or rec.get("at") or 0)
        except (TypeError, ValueError):
            since = TOOL_HOLD_S
        return tool_anim(rec.get("tool", "")) if since < TOOL_HOLD_S else "work think"
    if ev == "SubagentStart":
        return "subagent"
    if ev == "SubagentStop":
        return "work think"
    if ev == "PreCompact":
        return "compact"
    return ""


def read_sessions() -> list[dict]:
    out = []
    try:
        files = list(SESSIONS_DIR.glob("*.json"))
    except OSError:
        return out
    for p in files:
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(d, dict):
            out.append(d)
    return out


def pick_anim(now: float, usage: dict | None) -> str:
    """Most important animation across all sessions."""
    best, best_key = "", (0, 0.0)
    for rec in read_sessions():
        a = session_anim(rec, now)
        if not a:
            continue
        key = (PRIORITY.get(a, 1), float(rec.get("at") or 0))
        if key > best_key:
            best, best_key = a, key
    if not best and usage and usage.get("st") == "rejected":
        return "limit"
    return best


# --------------------------------------------------------------------------
# Usage from the status line
# --------------------------------------------------------------------------

def _minutes_until(ts: float, now: float) -> int:
    mins = (ts - now) / 60.0
    return int(round(mins)) if mins > 0 else 0


def usage_payload(now: float) -> dict | None:
    """The usage Claude Code last reported, in the firmware's payload shape."""
    try:
        stored = json.loads(USAGE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    windows = stored.get("windows") if isinstance(stored, dict) else None
    if not isinstance(windows, dict):
        return None

    def window(key):
        w = windows.get(key)
        if not isinstance(w, dict):
            return None
        try:
            pct = float(w.get("used_percentage") or 0)
            reset = float(w.get("resets_at") or 0)
        except (TypeError, ValueError):
            return None
        if reset and now >= reset:
            return 0, 0.0
        return int(round(pct)), reset

    five, week = window("five_hour"), window("seven_day")
    if five is None and week is None:
        return None
    lim = ("s" if five else "") + ("w" if week else "")
    limiting = five if five is not None else week
    payload = {
        "s": five[0] if five else 0,
        "sr": _minutes_until(five[1], now) if five else -1,
        "w": week[0] if week else 0,
        "wr": _minutes_until(week[1], now) if week else -1,
        "st": "rejected" if limiting[0] >= 100 else "allowed",
        "acct": "week" if lim == "w" else "pro",
        "ok": True,
    }
    if lim != "sw":
        payload["lim"] = lim
    base.add_clock_fields(payload)
    base.add_chime_field(payload)
    return payload


def speech_fields(now: float, anim: str) -> dict:
    """Spoken messages due now, as payload fields holding today's YYYYMMDD.

    "g" = morning greeting, "e" = weekday 5 PM reminder. Repeated on every
    payload while due; the device speaks each once per day."""
    if not anim:
        return {}
    t = datetime.fromtimestamp(now, GREET_TZ)
    day = t.year * 10000 + t.month * 100 + t.day
    if GREET_FROM_H <= t.hour < GREET_UNTIL_H:
        return {"g": day}
    if (t.weekday() < 5 and t.hour == EVENING_H and t.minute < EVENING_MINUTES
            and anim not in NOT_WORKING):
        return {"e": day}
    return {}


# --------------------------------------------------------------------------
# BLE loop
# --------------------------------------------------------------------------

async def connect_and_run(target, stop_event: asyncio.Event) -> bool:
    display = target if isinstance(target, str) else target.address
    log(f"Connecting to {display}...")
    client = BleakClient(target)
    try:
        await asyncio.wait_for(client.connect(), timeout=base.CONNECT_TIMEOUT)
    except (BleakError, asyncio.TimeoutError) as e:
        log(f"Connection failed: {e}")
        if base._is_encryption_error(e):
            log("Encryption failed — likely a stale macOS bond; self-healing")
            base.unpair_macos()
        return False
    if not client.is_connected:
        return False

    log("Connected")
    session = base.Session(client)
    await session.setup_refresh_subscription()

    used = False
    last_usage_send = 0.0
    sent_anim: str | None = None
    sent_speech: dict = {}
    sent_anim_at = 0.0
    waiting_logged = False
    try:
        while client.is_connected and not stop_event.is_set():
            now = time.time()
            usage = usage_payload(now)
            want = pick_anim(now, usage)
            speech = speech_fields(now, want)

            due_usage = (session.refresh_requested.is_set()
                         or now - last_usage_send >= POLL_INTERVAL)
            anim_change = want != sent_anim
            if anim_change and sent_anim is not None and now - sent_anim_at < MIN_HOLD_S:
                # Let the current animation play a moment, unless the new
                # one matters more (a permission prompt shouldn't wait).
                if PRIORITY.get(want, 1) <= PRIORITY.get(sent_anim, 1):
                    anim_change = False

            if usage is None:
                if not waiting_logged:
                    log("No usage from Claude Code's status line yet — "
                        "send a message in Claude Code to populate it")
                    waiting_logged = True
            elif due_usage or anim_change or (speech and speech != sent_speech):
                session.refresh_requested.clear()
                payload = dict(usage)
                send_anim = want if (anim_change or sent_anim is None) else sent_anim
                payload["a"] = send_anim
                payload.update(speech)
                if await session.write_payload(payload):
                    used = True
                    if send_anim != sent_anim:
                        sent_anim, sent_anim_at = send_anim, now
                    sent_speech = speech
                    if due_usage:
                        last_usage_send = now
                waiting_logged = False

            try:
                await asyncio.wait_for(session.refresh_requested.wait(), timeout=TICK)
            except asyncio.TimeoutError:
                pass
    finally:
        try:
            await client.disconnect()
        except BleakError:
            pass
    log("Device disconnected" if not stop_event.is_set() else "Stopping")
    return used


async def main() -> None:
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _stop(*_a) -> None:
        log("Bridge stopping")
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, _stop)

    log("=== Clawdmeter activity bridge (macOS, hooks + status line) ===")
    # Asking macOS whether the device is connected is local and cheap, so
    # that check runs every few seconds: a device that was unplugged shows
    # data again moments after it reconnects. Only failed connection
    # attempts back off.
    NOT_HELD_WAIT = 3
    backoff = 1
    skip_addr = None
    not_held_logged = False
    while not stop_event.is_set():
        target = await base.retrieve_connected_macos(skip_addr=skip_addr)
        skip_addr = None
        if target is None:
            if not not_held_logged:
                log("Device not connected to this Mac; checking every "
                    f"{NOT_HELD_WAIT}s")
                not_held_logged = True
            wait = NOT_HELD_WAIT
        else:
            not_held_logged = False
            ok = await connect_and_run(target, stop_event)
            if ok:
                backoff = 1
                continue
            skip_addr = target.address
            wait = backoff
            backoff = min(backoff * 2, 15)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=wait)
        except asyncio.TimeoutError:
            pass


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        sys.exit(0)
