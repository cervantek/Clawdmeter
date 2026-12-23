#!/bin/bash
# macOS installer for the Clawdmeter activity bridge.
#
# Replaces the token-polling daemon (install-mac.sh) with one that:
#   - reads usage from Claude Code's own status line (no OAuth token, no API calls)
#   - shows what Claude Code is doing (thinking, reading, searching, bash, web,
#     subagent, permission prompt, compacting, done) via Claude Code hooks
#
# Usage:
#   ./install-mac-activity.sh             install / update
#   ./install-mac-activity.sh --uninstall remove hooks, status line and service
set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
LABEL="com.user.clawdmeter-activity"
OLD_LABEL="com.user.claude-usage-daemon"
PLIST_SRC="$SCRIPT_DIR/daemon/com.user.claude-usage-daemon.plist"
PLIST_DST="$HOME/Library/LaunchAgents/$LABEL.plist"
OLD_PLIST="$HOME/Library/LaunchAgents/$OLD_LABEL.plist"
VENV_DIR="$SCRIPT_DIR/daemon/.venv"
DAEMON_PY="$SCRIPT_DIR/daemon/clawd_activity_daemon.py"
HOOK_PY="$SCRIPT_DIR/daemon/clawd_hook.py"
SETTINGS="$HOME/.claude/settings.json"
LOG_OUT="$HOME/Library/Logs/clawdmeter-activity.out.log"
LOG_ERR="$HOME/Library/Logs/clawdmeter-activity.err.log"

py_ge_310() { "$1" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' >/dev/null 2>&1; }

# Edit ~/.claude/settings.json: add (or with "remove", strip) our hooks and
# status line, leaving everything else alone. Entries are recognised by the
# path of clawd_hook.py, so re-running never duplicates them.
edit_settings() {
    local action="$1" python="$2"
    "$python" - "$SETTINGS" "$python" "$HOOK_PY" "$action" <<'PY'
import json, os, shutil, sys, time
path, python, hook, action = sys.argv[1:5]
try:
    with open(path, encoding="utf-8") as fh:
        s = json.load(fh)
except FileNotFoundError:
    s = {}
if os.path.exists(path):
    shutil.copy2(path, f"{path}.bak-clawdmeter-{int(time.time())}")

EVENTS = ["SessionStart", "SessionEnd", "UserPromptSubmit", "PreToolUse",
          "PostToolUse", "PostToolUseFailure", "PermissionRequest",
          "Notification", "Stop", "StopFailure", "SubagentStart",
          "SubagentStop", "PreCompact", "PostCompact"]
TOOL_EVENTS = {"PreToolUse", "PostToolUse", "PostToolUseFailure", "PermissionRequest"}
hook_cmd = f'"{python}" -I "{hook}" hook'
status_cmd = f'"{python}" -I "{hook}" statusline'

def ours(h):
    return isinstance(h, dict) and hook in str(h.get("command", ""))

hooks = s.get("hooks") if isinstance(s.get("hooks"), dict) else {}
for ev in list(hooks):
    groups = hooks[ev] if isinstance(hooks[ev], list) else []
    kept = []
    for g in groups:
        if isinstance(g, dict) and isinstance(g.get("hooks"), list):
            g = dict(g, hooks=[h for h in g["hooks"] if not ours(h)])
            if not g["hooks"]:
                continue
        kept.append(g)
    if kept:
        hooks[ev] = kept
    else:
        del hooks[ev]

sl = s.get("statusLine")
if isinstance(sl, dict) and hook in str(sl.get("command", "")):
    del s["statusLine"]

if action == "add":
    for ev in EVENTS:
        group = {"hooks": [{"type": "command", "command": hook_cmd, "timeout": 5}]}
        if ev in TOOL_EVENTS:
            group = {"matcher": "*", **group}
        hooks.setdefault(ev, []).append(group)
    if "statusLine" in s:
        print("  NOTE: you already have a statusLine; leaving it. Usage numbers")
        print(f"        For usage numbers it must pipe its stdin to: {status_cmd}")
    else:
        s["statusLine"] = {"type": "command", "command": status_cmd, "padding": 0}

if hooks:
    s["hooks"] = hooks
else:
    s.pop("hooks", None)
os.makedirs(os.path.dirname(path), exist_ok=True)
with open(path + ".tmp", "w", encoding="utf-8") as fh:
    json.dump(s, fh, indent=2)
    fh.write("\n")
os.replace(path + ".tmp", path)
print(f"  Updated {path}")
PY
}

if [ "$1" = "--uninstall" ]; then
    echo "=== Removing Clawdmeter activity bridge ==="
    launchctl unload "$PLIST_DST" 2>/dev/null || true
    rm -f "$PLIST_DST"
    edit_settings remove "$VENV_DIR/bin/python"
    echo "Done. To go back to the token-polling daemon, run ./install-mac.sh"
    exit 0
fi

echo "=== Clawdmeter activity bridge — macOS install ==="

echo "[1/4] Python environment..."
PYTHON3=""
for cand in "$(command -v python3.13)" "$(command -v python3.12)" \
            "$(command -v python3.11)" "$(command -v python3.10)" \
            /opt/homebrew/bin/python3 "$HOME/.local/bin/python3.12" "$(command -v python3)"; do
    [ -n "$cand" ] && [ -x "$cand" ] && py_ge_310 "$cand" && { PYTHON3="$cand"; break; }
done
[ -n "$PYTHON3" ] || { echo "Error: need Python >= 3.10"; exit 1; }
if [ -d "$VENV_DIR" ] && ! py_ge_310 "$VENV_DIR/bin/python"; then rm -rf "$VENV_DIR"; fi
[ -d "$VENV_DIR" ] || "$PYTHON3" -m venv "$VENV_DIR"
"$VENV_DIR/bin/pip" install --quiet "bleak>=0.22" "httpx>=0.27"
echo "  OK ($VENV_DIR/bin/python)"

echo "[2/4] Stopping the token-polling daemon (only one host may drive the device)..."
if [ -f "$OLD_PLIST" ]; then
    launchctl unload -w "$OLD_PLIST" 2>/dev/null || true
    rm -f "$OLD_PLIST"
    echo "  Removed $OLD_LABEL"
else
    echo "  Not installed"
fi

echo "[3/4] Adding Claude Code hooks + status line..."
edit_settings add "$VENV_DIR/bin/python"

echo "[4/4] Installing launchd service..."
mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"
sed -e "s|com.user.claude-usage-daemon|$LABEL|g" \
    -e "s|__PYTHON_BIN__|$VENV_DIR/bin/python|g" \
    -e "s|__DAEMON_PATH__|$DAEMON_PY|g" \
    -e "s|__REPO_DIR__|$SCRIPT_DIR|g" \
    -e "s|__LOG_OUT__|$LOG_OUT|g" \
    -e "s|__LOG_ERR__|$LOG_ERR|g" \
    -e "s|__HOME__|$HOME|g" \
    "$PLIST_SRC" > "$PLIST_DST"
launchctl unload "$PLIST_DST" 2>/dev/null || true
launchctl load -w "$PLIST_DST"
echo "  Loaded $LABEL"
echo ""
echo "=== Done ==="
echo "Usage numbers appear after Claude Code's next response (status line)."
echo "Logs: tail -F $LOG_OUT"
