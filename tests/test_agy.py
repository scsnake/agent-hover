import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agent_hover import agents, config_edit as ce, states

PROJ = Path(__file__).resolve().parent.parent
CONV = "edc67fb4-33f0-4b64-8d9b-20a70dab4fdb"
UUID = "243CB74F-A646-4BFE-A2AB-E462597C654F"


def raw(**extra):
    return {"conversationId": CONV, "workspacePaths": ["/w/proj"], "modelName": "Gemini 3.8 Flash (High)",
            "transcriptPath": f"/x/brain/{CONV}/.system_generated/logs/transcript.jsonl", **extra}


def test_agy_events_map_to_states():
    def m(event, **extra):
        return states.map_event("agy", states.agy_payload(event, raw(**extra)))
    assert m("SessionStart") == (states.IDLE, "started")
    assert m("PreInvocation") == (states.WORKING, "thinking")
    assert m("PreToolUse", toolCall={"name": "run_command", "args": {}}) == (states.WORKING, "run_command")
    assert m("PostToolUse", toolCall={"name": "view_file"}) == (states.WORKING, "view_file")
    assert m("PostInvocation") is None
    assert m("Stop", terminationReason="model_stop", fullyIdle=True) == (states.DONE, "")
    assert m("Stop", terminationReason="error", error="quota") == (states.DONE, "error")
    assert m("Stop", terminationReason="max_steps_exceeded") == (states.DONE, "max steps")
    p = states.agy_payload("Stop", raw())
    assert (p["session_id"], p["cwd"], p["model"]) == (CONV, "/w/proj", "Gemini 3.8 Flash (High)")
    assert states.agy_payload("Stop", "junk")["session_id"] is None


def run_hook(event, payload, env):
    return subprocess.run([sys.executable, "-I", str(PROJ / "agent_hover" / "hook.py"), "agy", event],
                          input=payload, capture_output=True, text=True, env=env, timeout=20)


def test_hook_always_answers_agy(tmp_path):
    env = {"PATH": os.environ["PATH"], "AGENT_HOVER_HOME": str(tmp_path), "HOME": str(tmp_path)}  # no tab: an IDE session
    for event, want in [("PreToolUse", {"decision": "allow"}), ("Stop", {"decision": "stop"}),
                        ("PostToolUse", {}), ("SessionStart", {})]:
        r = run_hook(event, json.dumps(raw()), env)
        assert r.returncode == 0 and json.loads(r.stdout) == want
    r = run_hook("PreToolUse", "not json", env)  # a broken payload still gets its answer
    assert json.loads(r.stdout) == {"decision": "allow"}
    assert not (tmp_path / "state").exists()


def test_hook_writes_agy_state(tmp_path):
    env = {"PATH": os.environ["PATH"], "AGENT_HOVER_HOME": str(tmp_path), "HOME": str(tmp_path),
           "ITERM_SESSION_ID": f"w0t0p0:{UUID}"}
    run_hook("PreToolUse", json.dumps(raw(toolCall={"name": "run_command"})), env)
    rec = json.loads((tmp_path / "state" / f"{UUID}.json").read_text())
    assert (rec["agent"], rec["state"], rec["detail"], rec["agent_session"], rec["cwd"], rec["model"]) == (
        "agy", "working", "run_command", CONV, "/w/proj", "Gemini 3.8 Flash (High)")
    run_hook("Stop", json.dumps(raw(terminationReason="model_stop")), env)
    assert json.loads((tmp_path / "state" / f"{UUID}.json").read_text())["state"] == "done"
    # While working, a Stop from another conversation (a sub-agent) does not end the turn.
    run_hook("PreToolUse", json.dumps(raw()), env)
    sub = "11111111-2222-3333-4444-555555555555"
    run_hook("SessionStart", json.dumps(raw(conversationId=sub)), env)
    run_hook("Stop", json.dumps(raw(conversationId=sub, terminationReason="model_stop")), env)
    rec = json.loads((tmp_path / "state" / f"{UUID}.json").read_text())
    assert (rec["state"], rec["agent_session"]) == ("working", CONV)
    run_hook("Stop", json.dumps(raw(terminationReason="model_stop")), env)
    # A review run (AGY_REVIEW_ACTIVE, or agy -p) in this tab does not change it.
    run_hook("PreToolUse", json.dumps(raw()), {**env, "AGY_REVIEW_ACTIVE": "1"})
    assert json.loads((tmp_path / "state" / f"{UUID}.json").read_text())["state"] == "done"


def test_agy_hooks_file_install_uninstall_restore(tmp_path, monkeypatch):
    gem = tmp_path / ".gemini" / "config"
    gem.mkdir(parents=True)
    monkeypatch.setattr(ce, "AGY_FILE", gem / "hooks.json")
    monkeypatch.setattr(ce, "CLAUDE_FILE", tmp_path / "none.json")
    monkeypatch.setattr(ce, "CODEX_FILE", tmp_path / "none.toml")
    monkeypatch.setattr(states, "BACKUP_DIR", tmp_path / "backup")
    ce.cmd_install(apply=True)  # no hooks.json yet: the install makes it
    data = json.loads((gem / "hooks.json").read_text())
    assert set(data[ce.AGY_HOOK_NAME]) == set(states.AGY_EVENTS)
    pre = data[ce.AGY_HOOK_NAME]["PreToolUse"][0]
    assert pre["matcher"] == "*" and pre["hooks"][0]["command"].endswith("agent_hover/hook.py' agy PreToolUse")
    assert data[ce.AGY_HOOK_NAME]["Stop"][0]["command"].endswith(" agy Stop")
    ce.cmd_restore(apply=True, force=False, backup=None)  # the file the install made is removed
    assert not (gem / "hooks.json").exists()
    # Another hook stays; uninstall removes only ours.
    (gem / "hooks.json").write_text(json.dumps({"mine": {"Stop": [{"command": "say hi"}]}}))
    ce.cmd_install(apply=True)
    ce.cmd_uninstall(apply=True)
    assert json.loads((gem / "hooks.json").read_text()) == {"mine": {"Stop": [{"command": "say hi"}]}}


def test_agy_conversation_from_presence_lock(monkeypatch):
    monkeypatch.setattr(agents, "AGY_PIDS", {})
    monkeypatch.setattr(agents, "open_files", lambda pid: [
        "/Users/u/.gemini/antigravity-cli/log/cli.log", f"/Users/u/.gemini/antigravity-cli/presence/{CONV}.lock"])
    assert agents.agy_conversation(71069) == CONV
    rec = agents.with_agy_session({"detail": "seen by daemon", "state": "idle"}, CONV)
    assert rec == {"detail": "", "state": "idle", "agent_session": CONV}


def test_agy_titles_from_summary_db(tmp_path, monkeypatch):
    import sqlite3
    db = tmp_path / "conversation_summaries.db"
    con = sqlite3.connect(db)
    con.execute("create table conversation_summaries (conversation_id text, title text, status text)")
    con.execute("insert into conversation_summaries values (?, ?, ?)", (CONV, "kids tech", "CASCADE_RUN_STATUS_RUNNING"))
    con.commit()
    con.close()
    monkeypatch.setattr(agents, "AGY_SUMMARIES", db)
    assert agents.agy_titles([CONV, "bad id", None]) == {CONV: "kids tech"}
    monkeypatch.setattr(agents, "AGY_SUMMARIES", tmp_path / "none.db")
    assert agents.agy_titles([CONV]) == {}


def test_agy_waiting_step(tmp_path, monkeypatch):
    import sqlite3
    monkeypatch.setattr(agents, "AGY_CONVERSATIONS", tmp_path)
    con = sqlite3.connect(tmp_path / f"{CONV}.db")
    con.execute("create table steps (idx integer, step_type integer, status integer, metadata blob)")
    call = json.dumps({"CommandLine": "npm test", "Cwd": "/w/proj"}).encode()
    con.execute("insert into steps values (1, 15, 3, ?)", (b"\x0a\x05done",))
    con.execute("insert into steps values (2, 132, 9, ?)", (b"\x12\x0bcall_691055\x1a\x0brun_command\x22" + call + b"\x01\xff",))
    con.commit()
    con.close()
    tool, args = agents.agy_waiting_step(CONV)
    assert (tool, args) == ("run_command", {"CommandLine": "npm test", "Cwd": "/w/proj"})
    assert agents.agy_question(tool, args) == "Run this command?\nnpm test\n(in /w/proj)"
    assert agents.agy_question("write_file", {"path": "a"}) == 'Allow write_file?\n{"path": "a"}'
    con = sqlite3.connect(tmp_path / f"{CONV}.db")
    con.execute("update steps set status = 3")
    con.commit()
    con.close()
    assert agents.agy_waiting_step(CONV) is None
    assert agents.agy_waiting_step("../etc") is None


SUB = "0d79c012-115f-4c1f-b1a8-6363ae2d52c6"


def summaries(home, rows):
    import sqlite3
    d = home / ".gemini" / "antigravity-cli"
    d.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(d / "conversation_summaries.db")
    con.execute("create table conversation_summaries (conversation_id text, title text, status text, "
                "parent_conversation_id text)")
    con.executemany("insert into conversation_summaries values (?, ?, ?, ?)", rows)
    con.commit()
    con.close()
    return d / "conversation_summaries.db"


def test_agy_tree_root_and_family(tmp_path, monkeypatch):
    db = summaries(tmp_path, [(CONV, "Course Overview", "CASCADE_RUN_STATUS_RUNNING", ""),
                              (SUB, "", "CASCADE_RUN_STATUS_RUNNING", CONV),
                              ("22222222-2222-2222-2222-222222222222", "", "CASCADE_RUN_STATUS_IDLE", CONV),
                              ("33333333-3333-3333-3333-333333333333", "Other", "CASCADE_RUN_STATUS_RUNNING", "")])
    monkeypatch.setattr(agents, "AGY_SUMMARIES", db)
    tree = agents.agy_tree()
    assert agents.agy_root(SUB, tree) == (CONV, True)
    assert agents.agy_root(CONV, tree) == (CONV, False)
    assert agents.agy_root("44444444-4444-4444-4444-444444444444", tree)[1] is False  # unknown
    assert agents.agy_running_family(CONV, tree) == [CONV, SUB]  # the idle sub-agent and others left out


def test_agy_first_prompt(tmp_path, monkeypatch):
    monkeypatch.setattr(agents, "AGY_BRAIN", tmp_path)
    logs = tmp_path / CONV / ".system_generated" / "logs"
    logs.mkdir(parents=True)
    (logs / "transcript.jsonl").write_text(json.dumps({"type": "USER_INPUT", "content":
        "<USER_REQUEST>\n\nis there a structural index-like file at the root of the course\nmore\n</USER_REQUEST>"}) + "\n")
    assert agents.agy_first_prompt(CONV) == "is there a structural index-like file a…"
    assert agents.agy_first_prompt(SUB) is None and agents.agy_first_prompt("../x") is None


def test_hook_reports_the_main_conversation(tmp_path):
    summaries(tmp_path, [(CONV, "Course Overview", "CASCADE_RUN_STATUS_RUNNING", ""),
                         (SUB, "", "CASCADE_RUN_STATUS_RUNNING", CONV)])
    env = {"PATH": os.environ["PATH"], "AGENT_HOVER_HOME": str(tmp_path / "at"), "HOME": str(tmp_path),
           "ITERM_SESSION_ID": f"w0t0p0:{UUID}"}
    state = tmp_path / "at" / "state" / f"{UUID}.json"
    run_hook("PreToolUse", json.dumps(raw(conversationId=SUB, toolCall={"name": "view_file"})), env)
    assert json.loads(state.read_text())["agent_session"] == CONV  # first event from a sub-agent
    run_hook("Stop", json.dumps(raw(conversationId=SUB, terminationReason="model_stop")), env)
    assert json.loads(state.read_text())["state"] == "working"  # a sub-agent's end is not the turn's end
    # A record linked to a sub-agent before this fix moves to the main conversation.
    rec = json.loads(state.read_text())
    state.write_text(json.dumps({**rec, "agent_session": SUB}))
    run_hook("PreInvocation", json.dumps(raw()), env)
    assert json.loads(state.read_text())["agent_session"] == CONV
    run_hook("Stop", json.dumps(raw(terminationReason="model_stop")), env)
    assert json.loads(state.read_text())["state"] == "done"


def test_agy_idle():
    from agent_hover import agents
    idle, run = "CASCADE_RUN_STATUS_IDLE", "CASCADE_RUN_STATUS_RUNNING"
    tree = {"m": ("", idle), "s1": ("m", idle), "s2": ("s1", idle), "x": ("", run)}
    assert agents.agy_idle("m", tree)
    assert not agents.agy_idle("m", {**tree, "s2": ("s1", run)})  # a sub-agent still runs
    assert not agents.agy_idle("x", tree) and not agents.agy_idle("unknown", tree)


def test_agy_alternate_home_from_transcript_and_lock(tmp_path, monkeypatch):
    import sqlite3
    native = tmp_path / "native"
    alt = tmp_path / "alt-home"
    alt_dir = alt / ".gemini" / "antigravity-cli"
    c_alt = "aaaaaaaa-1111-2222-3333-444444444444"
    c_sub = "bbbbbbbb-1111-2222-3333-444444444444"
    # Default HOME has its own DB without the alternate HOME's conversations.
    monkeypatch.setattr(agents, "AGY_SUMMARIES", summaries(native, [(CONV, "Default Title", "CASCADE_RUN_STATUS_IDLE", "")]))
    monkeypatch.setattr(agents, "AGY_BRAIN", native / ".gemini" / "antigravity-cli" / "brain")
    monkeypatch.setattr(agents, "AGY_CONVERSATIONS", native / ".gemini" / "antigravity-cli" / "conversations")
    # Alternate HOME: summary DB, transcript, waiting conversation DB.
    summaries(alt, [(c_alt, "Alt Title", "CASCADE_RUN_STATUS_RUNNING", ""),
                    (c_sub, "", "CASCADE_RUN_STATUS_RUNNING", c_alt)])
    logs = alt_dir / "brain" / c_alt / ".system_generated" / "logs"
    logs.mkdir(parents=True)
    tpath = str(logs / "transcript_full.jsonl")
    (logs / "transcript.jsonl").write_text(json.dumps({"type": "USER_INPUT", "content": "alt prompt"}) + "\n")
    convs = alt_dir / "conversations"
    convs.mkdir(parents=True)
    con = sqlite3.connect(convs / f"{c_alt}.db")
    con.execute("create table steps (idx integer, step_type integer, status integer, metadata blob)")
    con.execute("insert into steps values (1, 132, 9, ?)",
                (b"\x1a\x0brun_command\x22" + json.dumps({"CommandLine": "ls"}).encode(),))
    con.commit()
    con.close()
    # Default HOME only works without roots.
    assert agents.agy_titles([CONV, c_alt]) == {CONV: "Default Title"}
    # Hook transcript path supplies the alternate HOME root.
    assert agents.agy_dir_from_transcript(tpath) == alt_dir
    assert agents.agy_dir_from_transcript("/not/a/brain/path") is None
    roots = agents.agy_roots([{"transcript": tpath}])
    assert roots == [alt_dir]
    assert agents.agy_titles([CONV, c_alt], roots=roots) == {CONV: "Default Title", c_alt: "Alt Title"}
    assert agents.agy_running_family(c_alt, agents.agy_tree(roots=roots)) == [c_alt, c_sub]
    assert agents.agy_first_prompt(c_alt, roots=roots) == "alt prompt"
    assert agents.agy_waiting_step(c_alt, roots=roots) == ("run_command", {"CommandLine": "ls"})
    # Seeded tab (no hook event yet): lock file supplies both conversation ID and agy_dir.
    monkeypatch.setattr(agents, "AGY_PIDS", {})
    monkeypatch.setattr(agents, "open_files", lambda pid: [f"{alt_dir}/presence/{c_alt}.lock"])
    cid, d = agents.agy_process_info(99999)
    assert (cid, d) == (c_alt, alt_dir)
    seeded = agents.with_agy_session({"detail": "seen by daemon", "state": "idle"}, cid, d)
    assert seeded == {"detail": "", "state": "idle", "agent_session": c_alt, "agy_dir": str(alt_dir)}
    assert agents.agy_roots([seeded]) == [alt_dir]
    # Default HOME lock file does not add agy_dir to the record.
    default_seeded = agents.with_agy_session({"detail": "seen by daemon", "state": "idle"},
                                             CONV, native / ".gemini" / "antigravity-cli")
    assert default_seeded == {"detail": "", "state": "idle", "agent_session": CONV}


def test_detect_agent_excludes_agy_1_6_non_session_modes():
    # Interactive sessions (including shared-server client `agy --server` and `-i` resume).
    assert agents.detect_agent("agy", "agy") == "agy"
    assert agents.detect_agent("agy", "/opt/homebrew/bin/agy --server") == "agy"
    assert agents.detect_agent("agy", "agy --resume abc -i 'hi'") == "agy"
    assert agents.detect_agent("node", "node /opt/bin/agy") == "agy"
    # Non-session daemons, dashboards, web hub, and headless modes must NOT be treated as tabs.
    for cmd in (
        "agy server",
        "/opt/homebrew/bin/agy server --port 4401",
        "agy agentview",
        "agy --hub",
        "agy --hub --hub-port 4400",
        "agy -p 'summarize'",
        "agy --prompt=hello",
        "agy --input-format stream-json",
        "agy --input-format=stream-json",
        "agy agentapi send-message",
        "agy changelog",
        "agy remote-control start",
        "agy mic-serve",
        "agy acp",
        "agy plugin list",
        "agy plugins list",
        "agy conversations list",
        "agy models",
        "agy usage",
        "agy install",
        "agy agent",
        "agy agents",
    ):
        assert agents.detect_agent("agy", cmd) is None, cmd

    # agents.py and commands.py share the exact same non-session agy subcommand source.
    from agent_hover import commands
    assert agents.AGY_NON_SESSION_SUBCMDS is states.AGY_NON_SESSION_SUBCMDS
    assert states.AGY_NON_SESSION_SUBCMDS <= commands.AGY_NOT_A_SESSION
    for sub in states.AGY_NON_SESSION_SUBCMDS:
        assert commands.agent_index("agy", ["agy", sub]) is None, sub


def test_agy_process_info_rejects_ambiguous_multi_lock_server(monkeypatch):
    monkeypatch.setattr(agents, "AGY_PIDS", {})
    c2 = "11111111-2222-3333-4444-555555555555"
    monkeypatch.setattr(agents, "open_files", lambda pid: [
        f"/Users/u/.gemini/antigravity-cli/presence/{CONV}.lock",
        f"/Users/u/.gemini/antigravity-cli/presence/{c2}.lock",
    ])
    assert agents.agy_process_info(88888) == (None, None)


def test_config_edit_write_preserves_symlinks(tmp_path):
    target = tmp_path / "real_settings.json"
    target.write_text('{"old": true}\n')
    link = tmp_path / "settings.json"
    link.symlink_to(target)
    ce.write(link, b'{"new": true}\n', expect=b'{"old": true}\n')
    assert link.is_symlink()
    assert link.resolve() == target.resolve()
    assert target.read_text() == '{"new": true}\n'


def test_quota_tee_preserves_vim_mode_and_uses_agy_profile_real_home(tmp_path):
    real_home = tmp_path / "real"
    prof_home = tmp_path / "profile"
    real_home.mkdir()
    prof_home.mkdir()
    payload = {
        "conversation_id": CONV,
        "model": {"display_name": "Gemini 4 Neon (High)", "effort": "high"},
        "context_window": {"used_percentage": 42.5, "remaining_percentage": 57.5,
                           "total_input_tokens": 12000, "total_output_tokens": 3000},
        "vim": {"mode": "NORMAL"},
    }
    env = {"PATH": os.environ["PATH"], "HOME": str(prof_home), "AGY_PROFILE_REAL_HOME": str(real_home)}
    # Forward raw stdin through a tiny python command that echoes vim.mode back out.
    cmd = [sys.executable, "-I", str(PROJ / "agent_hover" / "quota_tee.py"), "agy", "--",
           sys.executable, "-c", "import json, sys; print(json.load(sys.stdin)['vim']['mode'])"]
    r = subprocess.run(cmd, input=json.dumps(payload), capture_output=True, text=True, env=env, timeout=20)
    assert r.returncode == 0 and r.stdout.strip() == "NORMAL"
    saved = json.loads((real_home / ".agent-hover" / "status" / f"agy-{CONV}.json").read_text())
    assert saved["ctx"] == 42.5 and saved["effort"] == "high"
    assert not (prof_home / ".agent-hover").exists()


def test_agy_tab_routing_for_shared_server(tmp_path, monkeypatch):
    import time
    monkeypatch.setattr(states, "HOME", tmp_path)
    monkeypatch.setattr(states, "STATE_DIR", tmp_path / "state")
    (tmp_path / "state").mkdir()
    u1 = "11111111-1111-1111-1111-111111111111"
    u2 = "22222222-2222-2222-2222-222222222222"
    c1 = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    c2 = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    proj = tmp_path / "proj"
    proj.mkdir()
    states.write_state(u1, {"iterm": u1, "agent": "agy", "state": "idle", "agent_session": c1, "cwd": str(proj)})
    states.write_state(u2, {"iterm": u2, "agent": "agy", "state": "idle", "agent_session": None, "cwd": str(proj)})
    (tmp_path / "panel.json").write_text(json.dumps({
        "ts": time.time(),
        "rows": [
            {"session": u1, "agent": "agy", "cwd": str(proj)},
            {"session": u2, "agent": "agy", "cwd": str(proj)},
        ],
    }))
    # Known conversation routes to its exact tab.
    assert states.agy_tab(c1, str(proj)) == u1
    # Unknown conversation routes to the single unlinked agy tab in the same folder.
    assert states.agy_tab(c2, str(proj)) == u2
    # Once u2 is linked to c2, a detached third conversation in the same folder does NOT clobber u1 or u2.
    states.write_state(u2, {"iterm": u2, "agent": "agy", "state": "idle", "agent_session": c2, "cwd": str(proj)})
    assert states.agy_tab("cccccccc-cccc-cccc-cccc-cccccccccccc", str(proj)) is None


def run_hook_under(tmp_path, *agy_argvs):
    """Run the real hook below processes named agy, outermost first, in an iTerm2 tab. Returns
    the state of that tab, or None."""
    import shlex
    tab = "11111111-1111-1111-1111-111111111111"
    cmd = shlex.join([sys.executable, "-I", str(PROJ / "agent_hover" / "hook.py"), "agy", "PreInvocation"])
    for args in reversed(agy_argvs):  # bash with argv[0] "agy"; "; exit" keeps it alive as the parent
        cmd = f"exec -a agy /bin/bash -c {shlex.quote(cmd + '; exit $?')} {shlex.join(args)}"
        cmd = f"/bin/bash -c {shlex.quote(cmd)}"
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "AGENT_HOVER_HOME": str(tmp_path / "hover"),
           "ITERM_SESSION_ID": f"w0t0p0:{tab}"}
    r = subprocess.run(["/bin/bash", "-c", cmd], input=json.dumps({"conversationId": CONV, "workspacePaths": [str(tmp_path)]}),
                       capture_output=True, text=True, env=env, timeout=20)
    assert r.returncode == 0, r.stderr
    path = tmp_path / "hover" / "state" / f"{tab}.json"
    return json.loads(path.read_text()) if path.exists() else None


@pytest.mark.parametrize("args", [["--hub"], ["--model", "x", "--hub", "--hub-port=4400"]])
def test_hub_web_chats_never_show_in_the_tab_that_started_it(tmp_path, args):
    assert run_hook_under(tmp_path, args) is None
    assert not list((tmp_path / "hover").rglob("*.json*"))  # no command line, no event


@pytest.mark.parametrize("chain", [
    [["--model", "x"]],
    [["-i", "--hub"]],  # the text of a prompt, not the option
    [["--hub"], ["--model", "x"]],  # an agy tab started from a hub
])
def test_agy_tab_that_is_no_hub_still_reports(tmp_path, chain):
    rec = run_hook_under(tmp_path, *chain)
    assert rec and rec["agent"] == "agy" and rec["agent_session"] == CONV


def test_agy_waiting_update_status_fallback_upgrade_and_clear():
    from agent_hover import daemon

    root = CONV
    sub_id = "99999999-9999-4999-8999-999999999999"
    base = {"iterm": "S1", "agent": "agy", "state": states.WORKING, "event": "PreToolUse", "ts": 100.0,
            "agent_session": root}

    # 1. Fresh tool_confirmation_pending=True with no SQLite step -> fallback WAITING naming waiting subagent.
    st_sub = {"ts": 102.0, "tool_confirmation_pending": True,
              "subagents": [{"name": "self", "role": "Code Reviewer", "status": "waiting"}]}
    w1 = daemon.agy_waiting_update(base, None, root, root, st_sub, idle=False, now=103.0)
    assert w1 is not None and w1["state"] == states.WAITING and w1["event"] == "agy_waiting_status"
    assert w1["detail"] == "approve tool (sub-agent)" and "Code Reviewer" in w1["question"]

    # 2. Staying WAITING while still pending (even past AGY_FRESH_S while session is not idle).
    assert daemon.agy_waiting_update(w1, None, root, root, st_sub, idle=False, now=160.0) is None

    # 3. SQLite step arrives -> upgrades fallback to rich SQLite prompt.
    step = ("run_command", {"CommandLine": "rm -rf /tmp/x"})
    w2 = daemon.agy_waiting_update(w1, step, sub_id, root, st_sub, idle=False, now=105.0)
    assert w2 is not None and w2["event"] == "agy_waiting"
    assert w2["detail"] == "approve run_command (sub-agent)" and "rm -rf /tmp/x" in w2["question"]

    # 4. Rich SQLite prompt stays unchanged when step still present.
    assert daemon.agy_waiting_update(w2, step, sub_id, root, st_sub, idle=False, now=107.0) is None

    # 5. SQLite clears -> returns to WORKING even if statusLine still lags with old pending=True.
    resumed = daemon.agy_waiting_update(w2, None, root, root, st_sub, idle=False, now=108.0)
    assert resumed is not None and resumed["state"] == states.WORKING and resumed["event"] == "agy_resumed"
    assert "question" not in resumed

    # 6. Pre-hook stale pending timestamp (st_ts < rec["ts"]) must NOT re-enter WAITING.
    assert daemon.agy_waiting_update(resumed, None, root, root, st_sub, idle=False, now=109.0) is None

    # 7. Fallback clears cleanly when tool_confirmation_pending becomes false/absent.
    cleared = daemon.agy_waiting_update(w1, None, root, root, {"ts": 110.0}, idle=False, now=111.0)
    assert cleared is not None and cleared["state"] == states.WORKING and cleared["event"] == "agy_resumed"

    # 8. Idle main session + /swarm pending stays WAITING while fresh, then clears to DONE when resolved or stale.
    idle_rec = {**base, "state": states.DONE, "event": "Stop", "ts": 200.0}
    st_swarm = {"ts": 202.0, "tool_confirmation_pending": True}
    w_swarm = daemon.agy_waiting_update(idle_rec, None, root, root, st_swarm, idle=True, now=203.0)
    assert w_swarm is not None and w_swarm["state"] == states.WAITING and w_swarm["detail"] == "approve tool"
    assert daemon.agy_waiting_update(w_swarm, None, root, root, st_swarm, idle=True, now=210.0) is None
    done_again = daemon.agy_waiting_update(w_swarm, None, root, root, {"ts": 212.0}, idle=True, now=213.0)
    assert done_again is not None and done_again["state"] == states.DONE and done_again["event"] == "agy_idle"
    stale_clear = daemon.agy_waiting_update(w_swarm, None, root, root, st_swarm, idle=True, now=230.0)
    assert stale_clear is not None and stale_clear["state"] == states.DONE


def test_agy_uses_vim_and_profile_title_priority(tmp_path, monkeypatch):
    import sqlite3

    def make_db(path, cid, title):
        path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(path)
        con.execute("CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, title TEXT)")
        con.execute("INSERT INTO conversation_summaries VALUES (?, ?)", (cid, title))
        con.commit()
        con.close()

    default_dir = tmp_path / "default"
    profile_dir = tmp_path / "profile"
    make_db(default_dir / "conversation_summaries.db", CONV, "Stale Default Title")
    make_db(profile_dir / "conversation_summaries.db", CONV, "Renamed Profile Title")
    (default_dir / "settings.json").write_text(json.dumps({"editorMode": "default"}))
    (profile_dir / "settings.json").write_text(json.dumps({"editorMode": "vim"}))
    monkeypatch.setattr(agents, "AGY_SUMMARIES", default_dir / "conversation_summaries.db")

    # Profile root takes priority over default HOME for both titles and vim mode.
    assert agents.agy_titles([CONV], roots=[profile_dir]) == {CONV: "Renamed Profile Title"}
    assert agents.agy_titles([CONV]) == {CONV: "Stale Default Title"}
    assert agents.agy_uses_vim(roots=[profile_dir]) is True
    assert agents.agy_uses_vim() is False


def test_claude_titles_reads_user_rename_from_sessions(tmp_path, monkeypatch):
    sdir = tmp_path / "sessions"
    sdir.mkdir()
    sid = "d9d562fc-1efe-441b-876f-61e0a17260c9"
    (sdir / "123.json").write_text(json.dumps({
        "pid": 123, "sessionId": sid, "name": "My Renamed Claude", "nameSource": "user",
    }))
    monkeypatch.setattr(agents, "CLAUDE_SESSIONS", sdir)
    assert agents.claude_titles([sid]) == {sid: ("My Renamed Claude", "user")}



