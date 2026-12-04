"""A Claude tab waits for the person: what starts the wait, and what ends it."""
import io
import json

import pytest

from agent_hover import agents, hook, states

UUID = "243CB74F-A646-4BFE-A2AB-E462597C654F"
SID = "8e0d7bda-311b-49cd-897d-0d0371ae5b70"


@pytest.fixture
def send(monkeypatch, tmp_path):
    """Run the Claude hook for one event in tab UUID; return (state, detail) after it."""
    monkeypatch.setattr(states, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(states, "LOG_DIR", tmp_path / "log")
    monkeypatch.setattr(states, "HOME", tmp_path)
    monkeypatch.setenv("ITERM_SESSION_ID", f"w0t0p0:{UUID}")
    monkeypatch.delenv("CLAUDE_CODE_ENTRYPOINT", raising=False)
    monkeypatch.setattr(hook.sys, "argv", ["hook.py", "claude"])

    def run(event, tool=None, command=None, **extra):
        payload = {"hook_event_name": event, "session_id": SID, **extra}
        if tool:
            payload["tool_name"] = tool
            payload["tool_input"] = {"command": command} if command else {}
        monkeypatch.setattr(hook.sys, "stdin", io.StringIO(json.dumps(payload)))
        hook.main()
        rec = states.read_state(UUID) or {}
        return rec.get("state"), rec.get("detail")
    return run


def events(tmp_path):
    return [json.loads(line) for line in (tmp_path / "log" / "events.jsonl").read_text().splitlines()]


def test_parallel_call_does_not_end_the_wait(send, tmp_path):
    send("UserPromptSubmit")
    send("PreToolUse", "Bash", "rm -rf build")
    assert send("PermissionRequest", "Bash", "rm -rf build") == ("waiting", "approve Bash")
    # A parallel call (or a subagent) runs while the prompt shows (12-03 15:43, tab 0E7466).
    assert send("PreToolUse", "Bash", "ls") == ("waiting", "approve Bash")
    assert send("PostToolUse", "Bash", "ls") == ("waiting", "approve Bash")
    assert events(tmp_path)[-1]["kept_waiting"] is True
    # The late Notification keeps the call, so the wait still ends on the right PostToolUse.
    assert send("Notification", notification_type="permission_prompt",
                message="Claude needs your permission to use Bash") == ("waiting", "approve Bash")
    assert states.read_state(UUID)["question"] == "Allow Bash?\nrm -rf build"
    assert send("PostToolUse", "Bash", "ls") == ("waiting", "approve Bash")
    assert send("PostToolUse", "Bash", "rm -rf build") == ("working", "Bash")  # approved
    assert "pending" not in states.read_state(UUID)


def test_tool_use_id_matches_when_the_input_differs(send):
    send("PermissionRequest", "Bash", "rm -rf build", tool_use_id="toolu_1")
    assert send("PostToolUse", "Bash", "rm -rf build ", tool_use_id="toolu_2") == ("waiting", "approve Bash")
    assert send("PostToolUse", "Bash", "rm -rf build ", tool_use_id="toolu_1") == ("working", "Bash")
    # Two parallel calls with the same tool and input: the IDs tell them apart.
    send("PermissionRequest", "Bash", "ls", tool_use_id="toolu_3")
    assert send("PostToolUse", "Bash", "ls", tool_use_id="toolu_4") == ("waiting", "approve Bash")
    assert send("PostToolUse", "Bash", "ls", tool_use_id="toolu_3") == ("working", "Bash")


@pytest.mark.parametrize("event,state", [("UserPromptSubmit", "working"),  # "no, and tell Claude ..."
                                         ("Stop", "done"),                 # dismissed question
                                         ("Interrupt", "idle"),
                                         ("SessionEnd", "ended")])
def test_other_events_end_the_wait(send, event, state):
    send("PermissionRequest", "Bash", "rm -rf build")
    assert send(event)[0] == state


def test_question_keeps_its_label(send):
    send("UserPromptSubmit")
    assert send("PreToolUse", "AskUserQuestion") == ("waiting", "question")
    assert send("PermissionRequest", "AskUserQuestion") == ("waiting", "question")  # not "approve AskUserQuestion"
    assert send("PreToolUse", "Bash", "ls") == ("waiting", "question")
    assert send("PostToolUse", "AskUserQuestion") == ("working", "AskUserQuestion")
    assert states.map_event("claude", {"hook_event_name": "PermissionRequest", "tool_name": "ExitPlanMode"}) == (
        "waiting", "plan")
    assert states.map_event("codex", {"hook_event_name": "PermissionRequest", "tool_name": "AskUserQuestion"}) == (
        "waiting", "approve AskUserQuestion")


def test_wait_without_a_call_ends_on_any_tool_event(send):
    send("UserPromptSubmit")
    send("StopFailure", error="rate_limit")  # a usage limit: no tool call waits
    assert send("PreToolUse", "Bash", "ls") == ("working", "Bash")
    send("PermissionRequest", "Bash", "ls")
    assert send("Notification", notification_type="quota_auto_resume_stale") == ("waiting", "usage limit")


def test_idle_prompt_is_not_a_wait(send):
    send("Stop")
    assert send("Notification", notification_type="idle_prompt", message="Claude is waiting for your input") == (
        "done", "")


def test_claude_with_no_tab_is_logged(send, monkeypatch, tmp_path):
    monkeypatch.delenv("ITERM_SESSION_ID")
    monkeypatch.setattr(states, "tab_for_session", lambda sid, transcript: None)
    send("PermissionRequest", "Bash", "ls", cwd="/w/app")
    line = events(tmp_path)[-1]
    assert line["unrouted"] is True and line["event"] == "PermissionRequest" and line["tool"] == "Bash"
    assert line["session"] == SID and line["cwd"] == "/w/app"
    assert states.read_state(UUID) is None
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "sdk-cli")  # `claude -p`: not logged
    send("Stop")
    assert len(events(tmp_path)) == 1


# ---- the daemon's safety net: Claude's own status file ------------------------------------------

def info(status, at, waiting_for=None, sid=SID):
    return {"pid": 1, "sessionId": sid, "status": status, "statusUpdatedAt": at * 1000,
            **({"waitingFor": waiting_for} if waiting_for else {})}


def rec(state, ts=100.0, **extra):
    return {"iterm": UUID, "agent": "claude", "state": state, "detail": "x", "event": "PreToolUse",
            "ts": ts, "agent_session": SID, **extra}


def test_status_file_ends_a_stuck_wait():
    waiting = rec("waiting", question="Allow Bash?", pending={"key": "k"})
    new = agents.claude_status_update(waiting, info("idle", 110.0), 120.0)  # Esc on the prompt
    assert new["state"] == "idle" and new["detail"] == "interrupted" and new["event"] == "claude_status"
    assert "question" not in new and "pending" not in new and new["ts"] == 120.0
    new = agents.claude_status_update(waiting, info("busy", 110.0), 120.0)
    assert new["state"] == "working" and new["detail"] == ""
    new = agents.claude_status_update(waiting, info("shell", 110.0), 120.0)  # a long approved command runs
    assert new["state"] == "working" and new["detail"] == ""
    assert agents.claude_status_update(waiting, info("other", 110.0), 120.0) is None  # unknown: no guess


def test_status_file_keeps_limit_waits():
    # Claude is idle after a StopFailure: the usage reset or sign-in still needs the person.
    for detail in ("usage limit", "sign-in or account"):
        limit = {**rec("waiting"), "detail": detail, "event": "StopFailure", "question": "API Error: Rate limit"}
        assert agents.claude_status_update(limit, info("idle", 110.0), 120.0) is None


def test_status_file_waits_for_hooks_and_ignores_old_status():
    waiting = rec("waiting")
    assert agents.claude_status_update(waiting, info("busy", 119.0), 120.0) is None  # too new: hook may come
    assert agents.claude_status_update(waiting, info("busy", 90.0), 120.0) is None   # older than the wait
    assert agents.claude_status_update(waiting, info("waiting", 110.0), 120.0) is None
    assert agents.claude_status_update(waiting, info("busy", 110.0, sid="other"), 120.0) is None
    assert agents.claude_status_update(rec("waiting", agent_session=None), info("busy", 110.0), 120.0) is None
    assert agents.claude_status_update(waiting, None, 120.0) is None


def test_status_file_finds_a_missed_prompt():
    # A parallel call's events came after the prompt showed: the record is newer than the status.
    new = agents.claude_status_update(rec("working", ts=115.0), info("waiting", 110.0, "input needed"), 120.0)
    assert new["state"] == "waiting" and new["detail"] == "input needed"
    # The person opened a local dialog (/config): they are at the tab already.
    assert agents.claude_status_update(rec("working"), info("waiting", 110.0, "dialog open"), 120.0) is None
    for state in ("done", "idle"):
        assert agents.claude_status_update(rec(state), info("waiting", 110.0, "input needed"), 120.0) is None
