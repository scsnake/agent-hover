"""Agent hook: one event on stdin -> one state file. Usage: hook.py claude|codex|agy [EVENT]

It prints nothing (Codex Stop hooks must print nothing or JSON) and always exits 0, so a bug
here never blocks the agent. For agy it always prints the JSON answer agy needs ("allow" for
PreToolUse: agy's own permission rules still decide).
"""
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent_hover import states  # noqa: E402

IT2 = "/Applications/iTerm.app/Contents/Resources/utilities/it2"
# iTerm2's own status words, as cc-status uses them for Claude.
IT2_STATUS = {states.WORKING: "working", states.WAITING: "waiting",
              states.DONE: "idle", states.IDLE: "idle", states.ENDED: ""}
# Codex 0.166.0 and later give a tool event the command's own folder as "cwd", not the session's.
CODEX_SESSION_CWD_EVENTS = ("SessionStart", "UserPromptSubmit", "Stop")
# Codex 0.163.0 and later set the iTerm2 status themselves (OSC 21337), only outside tmux.
CODEX_OWN_STATUS = (0, 163, 0)
# Codex runs these in a spawned subagent; they go to the subagent store, not the tab state.
CODEX_SUBAGENT_EVENTS = ("SubagentStart", "SubagentStop")
CLI_VERSION_RE = re.compile(rb'"cli_version"\s*:\s*"(\d+)\.(\d+)\.(\d+)')


_BG_WATCHDOG_SH = (
    "(\n"
    '  "$@" </dev/null >/dev/null 2>&1 & p=$!\n'
    '  sh -c \'trap "kill \\$s 2>/dev/null; exit 0" TERM; sleep "$1" & s=$!; wait "$s" && kill -KILL "$2" 2>/dev/null\' _ "$AH_TIMEOUT" "$p" >/dev/null 2>&1 & w=$!\n'
    '  wait "$p" 2>/dev/null\n'
    '  kill -TERM "$w" 2>/dev/null\n'
    '  wait "$w" 2>/dev/null\n'
    ") </dev/null >/dev/null 2>&1 &"
)


def set_iterm_status(uuid, state, timeout=5.0):
    """Give Codex sessions the same iTerm2 status dot that cc-status gives Claude (skipped for WezTerm `wz-*`)."""
    if not states.UUID_RE.fullmatch(str(uuid or "")) or not Path(IT2).exists():
        return
    try:
        subprocess.run(
            ["/bin/sh", "-c", _BG_WATCHDOG_SH, "_", IT2, "session", "set-status", "--session", uuid, "--status", IT2_STATUS[state]],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env={**os.environ, "AH_TIMEOUT": str(timeout)}, timeout=2,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def codex_version(transcript):
    """(major, minor, patch) from the session_meta line of a Codex session file, or None."""
    try:
        with open(transcript, "rb") as f:
            head = f.read(8192)
    except (OSError, TypeError, ValueError):
        return None
    m = CLI_VERSION_RE.search(head)
    return tuple(int(x) for x in m.groups()) if m else None


def codex_sets_own_status(payload):
    """True when this Codex sets its iTerm2 status itself: two writers would overwrite each other."""
    if os.environ.get("TMUX"):
        return False
    version = codex_version(payload.get("transcript_path"))
    return version is not None and version >= CODEX_OWN_STATUS


def session_cwd(agent, payload):
    """The session folder from this event, or None when the event does not give it."""
    if agent == "codex" and payload.get("hook_event_name") not in CODEX_SESSION_CWD_EVENTS:
        return None
    return payload.get("cwd")


def waiting_question(uuid, payload):
    """The question for the panel preview. Claude sends PermissionRequest (with the command)
    and then a Notification (only "Claude needs your permission..."): keep the better text."""
    question = states.question_text(payload)
    prev = states.read_state(uuid) or {}
    if prev.get("state") == states.WAITING and prev.get("question") and (
            question is None or payload.get("hook_event_name") == "Notification"):
        return prev["question"]
    return question


def from_app_server():
    """True when this hook runs under `codex app-server` (not under the codex in a tab)."""
    from agent_hover import commands
    for pid in commands.parent_pids(os.getppid(), depth=4):
        argv = commands.process_argv(pid) or []
        if argv and Path(argv[0]).name == "codex" and "app-server" in argv[1:3]:
            return True
    return False


def from_agy_server():
    """True when this hook runs under a shared `agy server` daemon (agy 1.6.0+), whose
    environment belongs to the server rather than the attached iTerm2 tab."""
    from agent_hover import commands
    for pid in commands.parent_pids(os.getppid(), depth=4):
        argv = commands.process_argv(pid) or []
        if argv and Path(argv[0]).name == "agy" and "server" in argv[1:3]:
            return True
    return False


def from_agy_hub():
    """True when this hook runs under `agy --hub`: its chats are in the browser, but its
    ITERM_SESSION_ID is the one of the tab that started it. The nearest agy process decides: an
    agy tab or a shared `agy server` that a hub started is not a hub."""
    from agent_hover import commands
    for pid in commands.parent_pids(os.getppid(), depth=4):
        argv = commands.process_argv(pid) or []
        if argv and Path(argv[0]).name == "agy":
            return any(name == "--hub" for name, _ in commands.option_groups("agy", argv[1:]))
    return False


def main():
    agent = sys.argv[1] if len(sys.argv) > 1 else "unknown"
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        return
    if (agent in ("claude", "codex") and payload.get("hook_event_name") in ("SessionStart", "UserPromptSubmit")
            and payload.get("session_id")):
        try:  # its command line, so that a resume from the panel repeats the options
            from agent_hover import commands
            if payload["hook_event_name"] == "SessionStart" or payload["session_id"] not in commands.load():
                commands.remember_from_hook(agent, payload["session_id"], os.getppid())
        except Exception:  # noqa: BLE001 - never break the agent
            pass
    event = payload.get("hook_event_name")
    if agent == "codex" and (event in CODEX_SUBAGENT_EVENTS or (event == "UserPromptSubmit" and payload.get("agent_id"))):
        try:
            saved = states.note_codex_subagent(payload, time.time())
        except (OSError, ValueError):
            saved = False  # a later turn still updates the tab state below
        if event in CODEX_SUBAGENT_EVENTS:
            states.append_log("events.jsonl", {"ts": time.time(), "agent": agent, "event": event,
                                               "session": payload.get("session_id"),
                                               "subagent": payload.get("agent_id"), "saved": saved,
                                               "file": payload.get("agent_transcript_path" if event == "SubagentStop"
                                                                   else "transcript_path")})
            return
    if agent == "agy":
        if from_agy_hub():
            return  # a web chat: no tab shows it
        payload = states.agy_payload(sys.argv[2] if len(sys.argv) > 2 else "", payload)
        if payload.get("hook_event_name") in ("SessionStart", "PreInvocation") and payload.get("session_id"):
            try:
                from agent_hover import commands
                if payload["hook_event_name"] == "SessionStart" or payload["session_id"] not in commands.load():
                    commands.remember_from_hook("agy", payload["session_id"], os.getppid())
            except Exception:  # noqa: BLE001 - never break the agent
                pass
    app_server = agent == "codex" and from_app_server()
    agy_server = agent == "agy" and from_agy_server()
    if app_server:
        # Codex can run its hooks in its app-server daemon: its environment is the one of the tab
        # that started the daemon, so find the tab through the session ID or the folder instead.
        uuid = states.codex_tab(payload.get("session_id"), session_cwd(agent, payload))
    elif agy_server:
        # Shared `agy server` (1.6.0+): do not trust the server's ITERM_SESSION_ID; route by
        # conversation ID (or root conversation for sub-agents) to the matching open agy tab.
        from agent_hover import agents
        tree = agents.agy_tree([payload.get("transcript_path")])
        conv = agents.agy_root(payload.get("session_id"), tree)[0] if payload.get("session_id") else None
        uuid = states.agy_tab(conv, session_cwd(agent, payload))
    else:
        # A background job has no tab environment: find its tab through the session ID.
        uuid = states.terminal_session_id() or (None if agent == "agy" else states.tab_for_session(
            payload.get("session_id"), payload.get("transcript_path")))
    if not uuid:
        # No iTerm2 tab (another terminal, ssh, a background job): log it, so that a missed
        # prompt there can be found later. A `claude -p` run is not logged: there are many.
        if agent == "codex" or (agent == "claude" and not states.nested_run(agent, payload)):
            states.append_log("events.jsonl", {"ts": time.time(), "agent": agent, "event": payload.get("hook_event_name"),
                                               "tool": payload.get("tool_name"),
                                               "type": payload.get("notification_type"),
                                               "session": payload.get("session_id"), "cwd": payload.get("cwd"),
                                               "unrouted": True})
        return
    mapped = states.map_event(agent, payload)
    nested = states.nested_run(agent, payload)
    now = time.time()
    prev = states.read_state(uuid) or {}
    # Claude waits for the person on one tool call: the tool events of other calls (a parallel
    # call, a subagent) must not end the wait while the prompt still shows.
    keep_waiting = bool(mapped and not nested and agent == "claude" and prev.get("agent") == agent
                        and prev.get("state") == states.WAITING and states.other_call(prev.get("pending"), payload))
    states.append_log("events.jsonl", {"ts": now, "agent": agent, "iterm": uuid,
                                       "event": payload.get("hook_event_name"),
                                       "tool": payload.get("tool_name"),
                                       "type": payload.get("notification_type"),
                                       **({"session": payload.get("session_id")} if agent == "agy" else {}),
                                       "state": mapped[0] if mapped else None,
                                       **({"nested": True} if nested else {}),
                                       **({"kept_waiting": True} if keep_waiting else {})})
    if not mapped or nested or keep_waiting:
        return
    state, detail = mapped
    if app_server and state == states.ENDED:
        # The app-server ends its threads when it restarts (for example after a Codex update),
        # but the TUI in the tab goes on with the same thread. The daemon ends the record when
        # no agent runs in the tab any more.
        state, detail = (prev["state"] if prev.get("state") in (states.DONE, states.IDLE) else states.IDLE,
                         "app-server")
    if (payload.get("hook_event_name") == "PostToolUse" and prev.get("state") in (states.DONE, states.IDLE)
            and prev.get("agent") == agent):
        return  # a background command can end after Stop (or after a restart seeded "idle"): no turn
    if agent == "agy" and payload.get("session_id"):
        # A sub-agent has its own conversation and fires the same hooks: report the main one.
        from agent_hover import agents
        tree = agents.agy_tree([payload.get("transcript_path")])
        root, sub = agents.agy_root(payload["session_id"], tree)
        if sub and payload.get("hook_event_name") in ("Stop", "SessionStart"):
            return  # a sub-agent started or ended: the main turn goes on
        payload["session_id"] = root
        # A sub-agent that agy has not listed yet: while the tab works, keep its main conversation.
        main = agents.agy_root(prev["agent_session"], tree)[0] if prev.get("agent_session") else None
        if (prev.get("agent") == "agy" and prev.get("state") == states.WORKING and main
                and root != main and root not in tree):
            if payload.get("hook_event_name") in ("Stop", "SessionStart"):
                return
            payload["session_id"] = main
    record = {"iterm": uuid, "agent": agent, "state": state, "detail": detail,
              "event": payload.get("hook_event_name"), "ts": now,
              "agent_session": payload.get("session_id"), "cwd": session_cwd(agent, payload) or prev.get("cwd") or payload.get("cwd")}
    if agent == "agy":  # agy names its model and transcript in every event
        record.update(model=payload.get("model") or prev.get("model"), transcript=payload.get("transcript_path"))
    if state == states.WAITING:
        record["question"] = waiting_question(uuid, payload)
        if agent == "claude":
            pending = states.pending_call(payload)
            if (payload.get("hook_event_name") == "Notification" and detail in states.CLAUDE_WAITING_NOTIFICATIONS
                    and prev.get("state") == states.WAITING):
                # The Notification of the same prompt: keep the call and its label ("approve Bash").
                pending = prev.get("pending")
                record["detail"] = prev.get("detail") or detail
            if pending:
                record["pending"] = pending
    states.write_state(uuid, record)
    if agent == "codex" and states.UUID_RE.fullmatch(str(uuid or "")) and not codex_sets_own_status(payload):
        set_iterm_status(uuid, state)


if __name__ == "__main__":
    try:
        main()
    except Exception:  # never break the agent
        pass
    if sys.argv[1:2] == ["agy"]:  # agy needs a decision for PreToolUse and Stop, also after an error
        print(json.dumps(states.AGY_REPLY.get(sys.argv[2] if len(sys.argv) > 2 else "", {})))
    sys.exit(0)
