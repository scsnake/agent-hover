#!/usr/bin/env bash
# agent-hover control.
#   ./run.sh [up] [--n 5 ...]  start the daemon (--apply) and the panel (no argument = up)
#   ./run.sh down        stop the panel and the daemon (the daemon unburies its tabs first)
#   ./run.sh doctor      check the setup and print a fix for each problem
#   ./run.sh autostart on|off|status   start at login (LaunchAgent); off removes it
#   ./run.sh start [--apply] [--n 5] [--idle-min 20] [--working-park-s 120]   daemon only
#   ./run.sh stop        daemon only; it unburies every tab it buried
#   ./run.sh status
#   ./run.sh restore     unbury every tab this tool buried (also after a crash)
#   ./run.sh log         follow the decision log
#   ./run.sh panel       build (if needed) and start the hover panel
#   ./run.sh panel-stop  stop the hover panel
#   ./run.sh search [--chat] [--closed] WORD   find agent tabs by name, folder (and chat text)
#   ./run.sh reopen [--all|--discard]   agents open before a restart: list, reopen all, or forget them
#   ./run.sh update      git pull --ff-only, uv sync, restart what was running
#   ./run.sh remote script|check NAME   remote tmux hosts: the read-only script, or one test scan
set -euo pipefail
cd "$(dirname "$0")"
SELF="$PWD/${0##*/}"  # this script by its full path: a relative "$0" breaks after the cd
# An agy profile overrides HOME without symlinking ~/Library (needed for iTerm2's API socket and LaunchAgents).
if [[ -n "${AGY_PROFILE_REAL_HOME:-}" && -d "$AGY_PROFILE_REAL_HOME" ]]; then
  export HOME="$AGY_PROFILE_REAL_HOME"
fi
HOME_DIR="${AGENT_HOVER_HOME:-$HOME/.agent-hover}"
PID="$HOME_DIR/daemon.pid"
PANEL_PID="$HOME_DIR/panel.pid"
PAUSED="$HOME_DIR/paused"  # written by "down": autostart's supervise loop then starts nothing
PANEL_LOCK="$HOME_DIR/panel.lock"  # held while a panel is checked, built and started, or stopped
DAEMON_LOCK="$HOME_DIR/daemon-ctl.lock"  # held by "start" and "stop" (the daemon itself holds daemon.lock)
LABEL="local.agent-hover"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
mkdir -p "$HOME_DIR/log"

# A program's output file over 5 MB moves to <file>.1 (one old file is kept).
rotate() {
  if [[ -f "$1" ]] && (( $(stat -f %z "$1") > 5242880 )); then mv -f "$1" "$1.1"; fi
}

# True only if the PID file names a live process that is our daemon (not a reused PID).
alive() {
  [[ -f "$PID" ]] || return 1
  local p; p="$(cat "$PID")"
  [[ "$p" =~ ^[0-9]+$ ]] || return 1
  ps -p "$p" -o command= 2>/dev/null | grep -q 'agent_hover\.daemon'
}

panel_alive() {
  [[ -f "$PANEL_PID" ]] && ps -p "$(cat "$PANEL_PID")" -o command= 2>/dev/null | grep -q agent-hover-panel
}

# Run this script again with a lock held: $1 the lock file, $2 the variable that marks it held, then the
# arguments of this script. "start" and "panel" check, start (the panel: build first, some seconds after
# a change) and only then write the PID file: without the lock, "up" and the autostart supervise loop
# could both start one, and "stop" could miss one. A second caller waits for the first one (in turn),
# then sees its result. lockf closes the lock file in the command, so the daemon and the panel do not
# hold the lock.
with_lock() {
  local file=$1 var=$2; shift 2
  if [[ -n "${!var:-}" ]]; then return 0; fi
  exec lockf -k -t 300 "$file" env "$var=1" "$SELF" "$@"
}

# True for a start from the supervise loop (AGENT_HOVER_AUTOSTART) after "down". Call it with the lock
# held: "down" writes the pause file before it takes a lock, so a start that gets the lock after "down"
# sees it. A start that got the lock first finishes, and then "down" stops it.
autostart_paused() {
  [[ -n "${AGENT_HOVER_AUTOSTART:-}" && -f "$PAUSED" ]]
}

# True when config.json configures at least one enabled remote host (Stage 1 WezTerm autostart gate).
has_remote_hosts() {
  [[ -f "$HOME_DIR/config.json" ]] || return 1
  python3 -c '
import json, sys
try: d = json.load(open(sys.argv[1]))
except Exception: d = {}
r = d.get("remote") if isinstance(d, dict) else None
h = r.get("hosts") if isinstance(r, dict) else None
sys.exit(0 if isinstance(h, list) and any(isinstance(x, dict) and x.get("enabled", True) is not False and x.get("name") and x.get("connect") for x in h) else 1)
' "$HOME_DIR/config.json" 2>/dev/null
}

mode() { [[ " $1 " == *" --apply "* ]] && echo "APPLY mode" || echo "DRY-RUN mode"; }

# Start time of a process in epoch seconds, or nothing.
started_at() {
  local t; t="$(ps -p "$1" -o lstart= 2>/dev/null | xargs || true)"
  [[ -n "$t" ]] && LC_ALL=C date -j -f "%a %b %d %T %Y" "$t" +%s 2>/dev/null || true
}

# True if the process started before this user's loginwindow: it outlived a logout (also one
# that a WindowServer crash forces), so it cannot reach the GUI or the new iTerm2.
from_old_login() {
  local lw p lwt
  lw="$(pgrep -x -u "$(id -u)" loginwindow 2>/dev/null | head -1 || true)"
  [[ -n "$lw" ]] || return 1
  p="$(started_at "$1")"; lwt="$(started_at "$lw")"
  [[ -n "$p" && -n "$lwt" ]] && (( p < lwt ))
}

# SIGTERM, then SIGKILL if the process still runs 10 s later.
end_process() {
  kill -TERM "$1" 2>/dev/null || return 0
  for _ in $(seq 20); do kill -0 "$1" 2>/dev/null || return 0; sleep 0.5; done
  kill -KILL "$1" 2>/dev/null || true
}

case "${1:-up}" in
  up)
    [[ $# -gt 0 ]] && shift
    rm -f "$PAUSED"
    "$SELF" start --apply "$@" || echo "daemon: see the message above" >&2
    "$SELF" panel
    ;;
  down)
    touch "$PAUSED"
    # Stop the daemon also when the panel is not stopped (for example, the panel lock timed out).
    PANEL_RC=0
    "$SELF" panel-stop || PANEL_RC=$?
    "$SELF" stop
    exit "$PANEL_RC"
    ;;
  start)
    with_lock "$DAEMON_LOCK" AGENT_HOVER_DAEMON_LOCKED "$@"
    shift
    if autostart_paused; then echo "autostart is paused (./run.sh down): daemon not started"; exit 0; fi
    if alive; then
      RUNNING="$(ps -p "$(cat "$PID")" -o command= | sed 's/.*agent_hover\.daemon *//')"
      if [[ "$RUNNING" == "$*" ]]; then
        echo "already running (pid $(cat "$PID")), $(mode "$RUNNING"), same options"; exit 0
      fi
      echo "already running (pid $(cat "$PID")) in $(mode "$RUNNING") with options: '${RUNNING}'" >&2
      echo "you asked for $(mode "$*") with options: '$*'" >&2
      echo "nothing changed. Run ./run.sh stop first, then start again." >&2
      exit 1
    fi
    uv sync -q
    rotate "$HOME_DIR/log/daemon.out"
    # Again just before the launch: "down" may have given up waiting for the lock during uv sync.
    if autostart_paused; then echo "autostart is paused (./run.sh down): daemon not started"; exit 0; fi
    # The daemon holds an exclusive lock, so a second start exits at once (see daemon.py).
    nohup env -u AGENT_HOVER_DAEMON_LOCKED -u AGENT_HOVER_AUTOSTART \
        .venv/bin/python -m agent_hover.daemon "$@" >> "$HOME_DIR/log/daemon.out" 2>&1 &
    NEW=$!
    sleep 1
    if kill -0 "$NEW" 2>/dev/null; then
      echo "$NEW" > "$PID"; echo "started (pid $NEW), $(mode "$*"), options: '$*'"
    else
      echo "not started; last lines of $HOME_DIR/log/daemon.out:"; tail -n 3 "$HOME_DIR/log/daemon.out"; exit 1
    fi
    ;;
  stop)
    with_lock "$DAEMON_LOCK" AGENT_HOVER_DAEMON_LOCKED "$@"
    if ! alive; then echo "not running"; rm -f "$PID"; exit 0; fi
    kill -TERM "$(cat "$PID")"
    # The daemon unburies each tab when the keyboard is quiet (up to 5 s wait per tab).
    for _ in $(seq 240); do alive || break; sleep 0.5; done
    if alive; then echo "still running after 120 s (pid $(cat "$PID")); buried tabs may not be restored" >&2; exit 1; fi
    rm -f "$PID"; echo "stopped (buried tabs restored)"
    if [[ -f "$PLIST" && ! -f "$PAUSED" ]]; then
      echo "note: autostart is on, so it starts the daemon again within 10 s. Use ./run.sh down to stop for good."
    fi
    ;;
  status)
    if alive; then
      RUNNING="$(ps -p "$(cat "$PID")" -o command= | sed 's/.*agent_hover\.daemon *//')"
      echo "running (pid $(cat "$PID")), $(mode "$RUNNING"), options: '${RUNNING}'"
    else
      echo "not running"
    fi
    echo "buried by agent-hover: $(python3 -c "import json,sys;print(len(json.load(open(sys.argv[1]))))" "$HOME_DIR/buried.json" 2>/dev/null || echo 0)"
    tail -n 5 "$HOME_DIR/log/daemon.jsonl" 2>/dev/null | cut -c1-200 || true
    ;;
  restore)
    uv sync -q
    .venv/bin/python -m agent_hover.daemon --restore
    ;;
  log)
    tail -f "$HOME_DIR/log/daemon.jsonl"
    ;;
  panel)
    with_lock "$PANEL_LOCK" AGENT_HOVER_PANEL_LOCKED panel
    if autostart_paused; then echo "autostart is paused (./run.sh down): panel not started"; exit 0; fi
    if panel_alive; then echo "panel already running (pid $(cat "$PANEL_PID"))"; exit 0; fi
    if [[ ! -x .build/agent-hover-panel || panel/AgentHoverPanel.swift -nt .build/agent-hover-panel ]]; then
      mkdir -p .build
      swiftc -O -swift-version 5 panel/AgentHoverPanel.swift -o .build/agent-hover-panel
    fi
    rotate "$HOME_DIR/log/panel.out"
    # Again just before the launch: "down" may have given up waiting for the lock during swiftc.
    if autostart_paused; then echo "autostart is paused (./run.sh down): panel not started"; exit 0; fi
    # Strip agent-session env vars so a panel started from an agent shell is not mistaken for an agent.
    env -u CLAUDECODE -u CLAUDE_CODE_ENTRYPOINT -u CODEX_THREAD_ID -u CODEX_SANDBOX \
        -u ANTIGRAVITY_CONVERSATION_ID -u ANTIGRAVITY_LS_ADDRESS -u AGENT_HOVER_PANEL_LOCKED -u AGENT_HOVER_AUTOSTART \
        nohup .build/agent-hover-panel >> "$HOME_DIR/log/panel.out" 2>&1 &
    NEW=$!
    # Keep the lock until the panel itself runs (up to 2 s): before that, ps shows this script, and a
    # "panel-stop" that came next would not find the panel to stop.
    for _ in $(seq 20); do
      ps -p "$NEW" -o command= 2>/dev/null | grep -q agent-hover-panel && break
      kill -0 "$NEW" 2>/dev/null || break
      sleep 0.1
    done
    echo "$NEW" > "$PANEL_PID"; echo "panel started (pid $NEW)"
    alive || echo "note: the daemon is not running; the panel shows 'daemon off'"
    ;;
  panel-stop)
    with_lock "$PANEL_LOCK" AGENT_HOVER_PANEL_LOCKED panel-stop
    if panel_alive; then
      kill -TERM "$(cat "$PANEL_PID")"; rm -f "$PANEL_PID"; echo "panel stopped"
    else
      rm -f "$PANEL_PID"; echo "panel not running"
    fi
    ;;
  update)
    git rev-parse --git-dir >/dev/null 2>&1 || { echo "not a git checkout: update by hand" >&2; exit 1; }
    if [[ -n "$(git status --porcelain --untracked-files=no)" ]]; then
      echo "local changes; commit or stash them first:" >&2; git status --short --untracked-files=no >&2; exit 1
    fi
    BEFORE="$(git rev-parse HEAD)"
    git pull --ff-only
    rm -f "$HOME_DIR/update.json"
    if [[ "$(git rev-parse HEAD)" == "$BEFORE" ]]; then echo "already up to date"; exit 0; fi
    git log --oneline "$BEFORE..HEAD"
    uv sync -q
    # The hooks run from this folder, so they use the new code at once. Restart what was running.
    if alive; then
      WAS="$(ps -p "$(cat "$PID")" -o command= | sed 's/.*agent_hover\.daemon *//')"
      "$SELF" stop
      # shellcheck disable=SC2086
      "$SELF" start $WAS
    fi
    if panel_alive; then "$SELF" panel-stop; "$SELF" panel; fi
    ;;
  search)
    shift
    .venv/bin/python -m agent_hover.search "$@"
    ;;
  reopen)
    shift
    .venv/bin/python -m agent_hover.reopen "$@"
    ;;
  remote)
    shift
    .venv/bin/python -m agent_hover.remote "$@"
    ;;
  doctor)
    BAD=0
    ok() { echo "  ✓ $1"; }
    bad() { echo "  ✗ $1"; echo "      fix: $2"; BAD=1; }
    note() { echo "  · $1"; }
    echo "agent-hover doctor"
    ok "macOS $(sw_vers -productVersion)"
    ITV="$(defaults read /Applications/iTerm.app/Contents/Info CFBundleShortVersionString 2>/dev/null || true)"
    if [[ -z "$ITV" ]]; then bad "iTerm2 not found in /Applications" "install iTerm2 3.7 or later from iterm2.com"
    elif [[ "$(printf '%s\n3.7\n' "$ITV" | sort -V | head -1)" != "3.7" ]]; then bad "iTerm2 $ITV is older than 3.7" "update iTerm2"
    else ok "iTerm2 $ITV"; fi
    if [[ "$(defaults read com.googlecode.iterm2 EnableAPIServer 2>/dev/null || echo 0)" == 1 ]]; then ok "iTerm2 Python API is on"
    else bad "iTerm2 Python API is off" "iTerm2 → Settings → General → Magic → Enable Python API"; fi
    if command -v wezterm >/dev/null 2>&1 || [[ -x /opt/homebrew/bin/wezterm || -x /Applications/WezTerm.app/Contents/MacOS/wezterm ]]; then
      WZV="$((command -v wezterm >/dev/null 2>&1 && wezterm --version) || /opt/homebrew/bin/wezterm --version 2>/dev/null || /Applications/WezTerm.app/Contents/MacOS/wezterm --version 2>/dev/null || echo wezterm)"
      ok "$WZV (remote tmux tabs supported)"
    fi
    if command -v uv >/dev/null; then ok "uv $(uv --version 2>/dev/null | awk '{print $2}')"
    else bad "uv not found" "install uv: https://docs.astral.sh/uv/"; fi
    if xcrun --find swiftc >/dev/null 2>&1 || command -v swiftc >/dev/null; then ok "swiftc (for the panel)"
    else bad "swiftc not found" "xcode-select --install"; fi
    # Hooks: Claude Code and/or Codex. One agent with hooks from this folder is enough.
    HOOK="$PWD/agent_hover/hook.py"
    HOOKED=0
    for pair in "Claude Code:$HOME/.claude/settings.json" "Codex:$HOME/.codex/config.toml"; do
      NAME="${pair%%:*}"; FILE="${pair#*:}"
      if [[ ! -f "$FILE" ]]; then note "$NAME: no $FILE (fine if you do not use $NAME)"
      elif grep -q "$HOOK" "$FILE"; then
        ok "$NAME hooks point to this folder"; HOOKED=1
        [[ "$NAME" == Codex ]] && note "Codex: trust the hooks once inside codex with /hooks"
      elif grep -q "agent_hover/hook.py" "$FILE"; then bad "$NAME hooks point to another folder" "./uninstall.sh --apply in the old folder, then ./install.sh --apply here"
      else note "$NAME hooks are not installed (./install.sh --apply)"; fi
    done
    [[ "$HOOKED" == 1 ]] || bad "no agent has hooks from this folder" "./install.sh, then ./install.sh --apply"
    if [[ "$(stat -f %Lp "$HOME_DIR")" == 700 ]]; then ok "$HOME_DIR is private (700)"
    else bad "$HOME_DIR is readable by others" "chmod 700 $HOME_DIR (the daemon also does this at start)"; fi
    if alive; then ok "daemon running (pid $(cat "$PID")), $(mode "$(ps -p "$(cat "$PID")" -o command=)")"
    else note "daemon not running (./run.sh up)"; fi
    if panel_alive; then ok "panel running (pid $(cat "$PANEL_PID"))"; else note "panel not running (./run.sh up)"; fi
    if [[ -f "$PLIST" ]]; then ok "autostart on ($PLIST)"; else note "autostart off (./run.sh autostart on)"; fi
    [[ -f "$PAUSED" ]] && note "paused by ./run.sh down (./run.sh up clears it)"
    if grep -q '"update_check" *: *true' "$HOME_DIR/config.json" 2>/dev/null; then
      if grep -q '"available": true' "$HOME_DIR/update.json" 2>/dev/null; then note "a newer version is available (./run.sh update)"
      elif [[ -f "$HOME_DIR/update.json" ]]; then ok "up to date (daily update check)"
      else note "update check on; no result yet"; fi
    else note "update check off (optional: \"update_check\": true in $HOME_DIR/config.json)"; fi
    exit "$BAD"
    ;;
  autostart)
    case "${2:-status}" in
      on)
        mkdir -p "$(dirname "$PLIST")"
        uv sync -q
        # plistlib escapes the paths. AbandonProcessGroup: "off" leaves the daemon and panel running.
        LABEL="$LABEL" PLIST="$PLIST" RUN_SH="$PWD/run.sh" LOG_OUT="$HOME_DIR/log/autostart.out" \
        .venv/bin/python - <<'PY'
import os, plistlib
env = {"PATH": os.environ["PATH"]}
if os.environ.get("AGENT_HOVER_HOME"):
    env["AGENT_HOVER_HOME"] = os.environ["AGENT_HOVER_HOME"]
with open(os.environ["PLIST"], "wb") as f:
    plistlib.dump({
        "Label": os.environ["LABEL"],
        "ProgramArguments": ["/bin/bash", os.environ["RUN_SH"], "supervise"],
        "EnvironmentVariables": env,
        "RunAtLoad": True, "KeepAlive": True, "AbandonProcessGroup": True,
        "StandardOutPath": os.environ["LOG_OUT"], "StandardErrorPath": os.environ["LOG_OUT"],
    }, f)
PY
        launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
        launchctl bootstrap "gui/$(id -u)" "$PLIST"
        rm -f "$PAUSED"
        echo "autostart on: $PLIST"
        echo "At login (and whenever iTerm2 runs), it starts the daemon (--apply) and the panel."
        echo "macOS may ask once to let it control iTerm2: allow it. To remove: ./run.sh autostart off"
        ;;
      off)
        launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
        rm -f "$PLIST"
        echo "autostart off: LaunchAgent removed. The daemon and panel keep running; ./run.sh down stops them."
        ;;
      status)
        if [[ -f "$PLIST" ]]; then
          echo "autostart on ($PLIST)"
          launchctl print "gui/$(id -u)/$LABEL" 2>/dev/null | grep -E "^\s+(state|pid) =" || echo "  (not loaded)"
        else
          echo "autostart off"
        fi
        ;;
      *) echo "usage: ./run.sh autostart on|off|status" >&2; exit 2 ;;
    esac
    ;;
  supervise)
    # Run by the LaunchAgent. Every 10 s: end a daemon or panel left from an older login
    # session; then, when iTerm2 runs and "down" did not pause it, start the daemon and the
    # panel if they are not running.
    echo "$(date '+%F %T') supervise started"
    while true; do
      # A daemon or panel from an older login session blocks a new start: end it.
      if alive && from_old_login "$(cat "$PID")"; then
        echo "$(date '+%F %T') daemon $(cat "$PID") is from an older login session: ending it"
        end_process "$(cat "$PID")"; rm -f "$PID"
      fi
      if panel_alive && from_old_login "$(cat "$PANEL_PID")"; then
        echo "$(date '+%F %T') panel $(cat "$PANEL_PID") is from an older login session: ending it"
        end_process "$(cat "$PANEL_PID")"; rm -f "$PANEL_PID"
      fi
      if [[ ! -f "$PAUSED" ]] && { pgrep -a -x iTerm2 >/dev/null || { pgrep -a -x wezterm-gui >/dev/null && has_remote_hosts; }; }; then
        # The pause check above is repeated with each lock held, in case "down" runs in between.
        alive || AGENT_HOVER_AUTOSTART=1 "$SELF" start --apply || true
        panel_alive || AGENT_HOVER_AUTOSTART=1 "$SELF" panel || true
      fi
      sleep 10
    done
    ;;
  *) sed -n '2,16p' "$SELF"; exit 2 ;;
esac
