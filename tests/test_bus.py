import json
import os
import re
import sqlite3

from agent_hover import bus, daemon
from agent_hover.backends.iterm2_backend import ITerm2Backend


def _make_bus_db(path, nodes=(), tasks=(), with_team_name=False):
    con = sqlite3.connect(path)
    con.execute("PRAGMA journal_mode=WAL")
    team_col = ",\n            team_name TEXT" if with_team_name else ""
    con.executescript(
        f"""
        CREATE TABLE nodes (
            name TEXT PRIMARY KEY,
            device TEXT NOT NULL DEFAULT 'local',
            kind TEXT NOT NULL,
            native_id TEXT NOT NULL,
            role TEXT NOT NULL,
            lead TEXT,
            label TEXT NOT NULL DEFAULT '',
            cwd TEXT,
            term_slot TEXT,
            joined_at REAL NOT NULL DEFAULT 1,
            updated_at REAL NOT NULL DEFAULT 1,
            seen_at REAL,
            gone_at REAL{team_col}
        );
        CREATE TABLE tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            creator TEXT NOT NULL,
            assignee TEXT,
            owner TEXT,
            state TEXT NOT NULL
        );
        """
    )
    for n in nodes:
        if with_team_name:
            con.execute(
                "INSERT INTO nodes (name, kind, native_id, role, lead, label, term_slot, gone_at, team_name)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    n["name"],
                    n["kind"],
                    n["native_id"],
                    n.get("role", "worker"),
                    n.get("lead"),
                    n.get("label", ""),
                    n.get("term_slot"),
                    n.get("gone_at"),
                    n.get("team_name"),
                ),
            )
        else:
            con.execute(
                "INSERT INTO nodes (name, kind, native_id, role, lead, label, term_slot, gone_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    n["name"],
                    n["kind"],
                    n["native_id"],
                    n.get("role", "worker"),
                    n.get("lead"),
                    n.get("label", ""),
                    n.get("term_slot"),
                    n.get("gone_at"),
                ),
            )
    for t in tasks:
        con.execute(
            "INSERT INTO tasks (creator, assignee, owner, state) VALUES (?, ?, ?, ?)",
            (t["creator"], t.get("assignee"), t.get("owner"), t["state"]),
        )
    con.commit()
    con.close()


def test_load_nodes_reads_wal_and_task_counts(tmp_path):
    db = tmp_path / "bus.db"
    assert bus.load_nodes(db) == []  # missing file is a no-op

    _make_bus_db(
        db,
        nodes=[
            {"name": "lead", "kind": "claude", "native_id": "c1", "role": "orchestrator", "label": "main"},
            {"name": "api", "kind": "codex", "native_id": "x1", "role": "worker", "lead": "lead"},
            {"name": "qa", "kind": "agy", "native_id": "a1", "role": "worker", "lead": "lead"},
        ],
        tasks=[
            {"creator": "@lead", "assignee": "@api", "owner": "@api", "state": "running"},
            {"creator": "@lead", "assignee": "@qa", "owner": None, "state": "queued"},
            {"creator": "@lead", "assignee": "@api", "owner": "@api", "state": "done"},  # final: excluded
        ],
    )
    nodes = {n["name"]: n for n in bus.load_nodes(db)}
    assert set(nodes) == {"lead", "api", "qa"}
    assert (nodes["lead"]["tasks"], nodes["lead"]["worker_tasks"], nodes["lead"]["created_tasks"]) == (2, 0, 2)
    assert (nodes["api"]["tasks"], nodes["api"]["worker_tasks"], nodes["api"]["created_tasks"]) == (1, 1, 0)
    assert (nodes["qa"]["tasks"], nodes["qa"]["worker_tasks"], nodes["qa"]["created_tasks"]) == (1, 1, 0)

    # Relative path must resolve cleanly before building a SQLite file URI.
    import os
    cwd = os.getcwd()
    try:
        os.chdir(tmp_path)
        assert len(bus.load_nodes("bus.db")) == 3
    finally:
        os.chdir(cwd)

    # A WAL write updates bus.db-wal without checkpointing: load_nodes must pick it up.
    con = sqlite3.connect(db)
    con.execute("PRAGMA wal_autocheckpoint=0")
    con.execute(
        "INSERT INTO nodes (name, kind, native_id, role, lead) VALUES ('extra', 'claude', 'c2', 'worker', 'lead')"
    )
    con.commit()
    con.close()
    assert "extra" in {n["name"] for n in bus.load_nodes(db)}


def test_match_rows_by_native_id_and_term_slot():
    nodes = [
        {"name": "lead", "kind": "claude", "native_id": "c-1", "role": "orchestrator", "lead": None, "label": "boss", "tasks": 1},
        {"name": "w1", "kind": "codex", "native_id": "x-1", "role": "worker", "lead": "lead", "term_slot": "iterm:S2"},
        {"name": "gone", "kind": "codex", "native_id": "x-old", "role": "worker", "lead": "lead", "term_slot": "iterm:S3", "gone_at": 100.0},
        {"name": "solo", "kind": "agy", "native_id": "a-1", "role": "worker", "lead": None},
    ]
    recs = {
        "S1": {"agent": "claude", "agent_session": "c-1"},
        "S2": {"agent": "codex", "agent_session": None},  # matches via iterm:S2 fallback
        "S3": {"agent": "codex", "agent_session": None},  # gone node must not match by slot
        "S4": {"agent": "agy", "agent_session": "a-1"},
        "S5": {"agent": "claude", "agent_session": "other"},
        "S6": {"agent": "codex", "agent_session": "x-new"},  # different session on same slot must NOT match old node
    }
    nodes.append({"name": "old", "kind": "codex", "native_id": "x-old-2", "role": "worker", "lead": "lead", "term_slot": "iterm:S6"})
    matched = bus.match_rows(list(recs), recs, nodes)
    assert matched["S1"] == {"name": "lead", "role": "orchestrator", "team": "lead", "lead": None, "session_verified": True, "native_id": "c-1", "label": "boss", "tasks": 1}
    assert matched["S2"] == {"name": "w1", "role": "worker", "team": "lead", "lead": "lead", "session_verified": False, "lead_kind": "claude", "lead_native_id": "c-1", "native_id": "x-1"}
    assert "S3" not in matched
    assert matched["S4"] == {"name": "solo", "role": "worker", "team": None, "lead": None, "session_verified": True, "native_id": "a-1"}
    assert "S5" not in matched
    assert "S6" not in matched


def test_group_rows_places_team_at_lead_with_lead_first(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon, "PANEL_FILE", tmp_path / "panel.json")
    monkeypatch.setattr(daemon.states, "HOME", tmp_path)

    rows = [
        {"session": "w1", "name": "worker-1", "state": "working", "since": 1, "buried": False, "order": [0, 0, 0],
         "bus": {"name": "w1", "role": "worker", "team": "lead", "lead": "lead"}},
        {"session": "solo", "name": "solo", "state": "idle", "since": 1, "buried": False, "order": [0, 1, 0]},
        {"session": "lead", "name": "coord", "state": "working", "since": 1, "buried": False, "order": [0, 2, 0],
         "bus": {"name": "lead", "role": "orchestrator", "team": "lead", "lead": None}},
        {"session": "other", "name": "other", "state": "idle", "since": 1, "buried": False, "order": [0, 3, 0],
         "bus": {"name": "lonely-lead", "role": "orchestrator", "team": "lonely-lead", "lead": None}},
        {"session": "w2", "name": "worker-2", "state": "done", "since": 1, "buried": False, "order": [0, 4, 0],
         "bus": {"name": "w2", "role": "worker", "team": "lead", "lead": "lead"}},
    ]
    daemon.write_panel(rows, apply=True)
    out = json.loads((tmp_path / "panel.json").read_text())["rows"]
    # Team "lead" sits at lead's place (index 2), after "solo" (index 1) and before "other" (index 3).
    # Workers follow lead in their own tab-bar order (w1 at 0, then w2 at 4).
    # Solo orchestrator ("other") keeps its original order.
    assert [r["session"] for r in out] == ["solo", "lead", "w1", "w2", "other"]
    assert next(r for r in out if r["session"] == "other")["order"] == [0, 3, 0]
    assert all(isinstance(v, (int, float)) for r in out for v in r["order"])


def test_group_rows_handles_missing_lead_and_tied_buried_anchors():
    rows = [
        {"session": "u", "name": "unrelated", "order": [daemon.LOCAL_END, 0, 0]},
        {"session": "a-lead", "name": "a-lead", "order": [daemon.LOCAL_END, 0, 0],
         "bus": {"name": "a", "role": "orchestrator", "team": "a", "lead": None}},
        {"session": "b-lead", "name": "b-lead", "order": [daemon.LOCAL_END, 0, 0],
         "bus": {"name": "b", "role": "orchestrator", "team": "b", "lead": None}},
        {"session": "a-w1", "name": "a-w1", "order": [0, 5, 0],
         "bus": {"name": "aw1", "role": "worker", "team": "a", "lead": "a"}},
        {"session": "b-w1", "name": "b-w1", "order": [0, 1, 0],
         "bus": {"name": "bw1", "role": "worker", "team": "b", "lead": "b"}},
        # Two workers whose lead is not in the panel: group at earliest worker (0, 2, 0).
        {"session": "c-w2", "name": "c-w2", "order": [0, 6, 0],
         "bus": {"name": "cw2", "role": "worker", "team": "c", "lead": "c"}},
        {"session": "c-w1", "name": "c-w1", "order": [0, 2, 0],
         "bus": {"name": "cw1", "role": "worker", "team": "c", "lead": "c"}},
    ]
    bus.group_rows(rows)
    rows.sort(key=lambda r: (r["order"], r["name"]))
    assert [r["session"] for r in rows] == ["c-w1", "c-w2", "u", "a-lead", "a-w1", "b-lead", "b-w1"]


def test_build_command_validates_and_formats():
    assert bus.build_command({"action": "bus_rename", "node": "@old", "new_name": "new-1"}, cli="/bin/bus") == (
        ["/bin/bus", "--as", "user:hover", "rename", "old", "new-1"], None)
    assert bus.build_command({"action": "bus_move", "node": "w1", "lead": "lead"}, cli="/bin/bus") == (
        ["/bin/bus", "--as", "user:hover", "move", "w1", "lead"], None)
    assert bus.build_command({"action": "bus_move", "node": "w1", "lead": "none"}, cli="/bin/bus") == (
        ["/bin/bus", "--as", "user:hover", "move", "w1", "none"], None)
    assert bus.build_command({"action": "bus_role", "node": "w1", "role": "orchestrator"}, cli="/bin/bus") == (
        ["/bin/bus", "--as", "user:hover", "role", "w1", "orchestrator"], None)
    assert bus.build_command({"action": "bus_role", "node": "lead", "role": "worker", "lead": "other"}, cli="/bin/bus") == (
        ["/bin/bus", "--as", "user:hover", "role", "lead", "worker", "--lead", "other"], None)
    assert bus.build_command({"action": "bus_end", "node": "lead", "cancel_open": True}, cli="/bin/bus") == (
        ["/bin/bus", "--as", "user:hover", "end", "lead", "--cancel-open"], None)
    assert bus.build_command({"action": "bus_rm", "node": "w1", "mode": "cancel"}, cli="/bin/bus") == (
        ["/bin/bus", "--as", "user:hover", "rm", "w1", "--cancel"], None)
    assert bus.build_command({"action": "bus_rm", "node": "w1", "mode": "force"}, cli="/bin/bus") == (
        ["/bin/bus", "--as", "user:hover", "rm", "w1", "--force"], None)
    assert bus.build_command({"action": "bus_team", "node": "@lead", "team_name": "  Release Squad  "}, cli="/bin/bus") == (
        ["/bin/bus", "--as", "user:hover", "team", "lead", "Release Squad"], None)
    assert bus.build_command({"action": "bus_team", "node": "lead", "team_name": "--clear"}, cli="/bin/bus") == (
        ["/bin/bus", "--as", "user:hover", "team", "--", "lead", "--clear"], None)
    assert bus.build_command({"action": "bus_team", "node": "lead", "team_name": "--help"}, cli="/bin/bus") == (
        ["/bin/bus", "--as", "user:hover", "team", "--", "lead", "--help"], None)
    assert bus.build_command({"action": "bus_team", "node": "lead", "team_name": ""}, cli="/bin/bus") == (
        ["/bin/bus", "--as", "user:hover", "team", "lead", "--clear"], None)
    assert bus.build_command({"action": "bus_team", "node": "lead", "team_name": "   "}, cli="/bin/bus") == (
        ["/bin/bus", "--as", "user:hover", "team", "lead", "--clear"], None)
    assert bus.build_command({"action": "bus_team", "node": "lead"}, cli="/bin/bus") == (
        ["/bin/bus", "--as", "user:hover", "team", "lead", "--clear"], None)

    # Rejects flag injection / invalid names / bad modes / control chars / >64-char team names.
    for bad in (
        {"action": "bus_rename", "node": "--force", "new_name": "ok"},
        {"action": "bus_rename", "node": "ok", "new_name": "BAD NAME"},
        {"action": "bus_move", "node": "w1", "lead": "--help"},
        {"action": "bus_role", "node": "w1", "role": "admin"},
        {"action": "bus_rm", "node": "w1", "mode": "nuke"},
        {"action": "bus_team", "node": "--lead", "team_name": "ok"},
        {"action": "bus_team", "node": "lead", "team_name": "a" * 65},
        {"action": "bus_team", "node": "lead", "team_name": "bad\nname"},
        {"action": "bus_team", "node": "lead", "team_name": "bad\x1bname"},
        {"action": "bus_team", "node": "lead", "team_name": "bad\x7fname"},
        {"action": "bus_team", "node": "lead", "team_name": 123},
    ):
        cmd, err = bus.build_command(bad, cli="/bin/bus")
        assert cmd is None and err


def test_daemon_handles_bus_action_requests(tmp_path, monkeypatch):
    import asyncio

    monkeypatch.setattr(daemon, "REQUEST_DIR", tmp_path / "requests")
    monkeypatch.setattr(daemon.states, "HOME", tmp_path)
    (tmp_path / "requests").mkdir()
    ran, notices = [], []
    monkeypatch.setattr(bus, "run_action", lambda req: (ran.append(req) or (True, "")) if req.get("node") == "ok" else (False, "name taken"))
    monkeypatch.setattr(daemon, "notify", lambda title, text: notices.append((title, text)))

    class EmptyApp:
        buried_sessions = []

    (tmp_path / "requests" / "1.json").write_text(json.dumps({"action": "bus_rename", "session": "S1", "node": "ok", "new_name": "n2"}))
    (tmp_path / "requests" / "2.json").write_text(json.dumps({"action": "bus_rename", "session": "S1", "node": "bad", "new_name": "n2"}))
    # A bus action on a host that is not a trusted device does not run.
    (tmp_path / "requests" / "3.json").write_text(json.dumps({"action": "bus_rm", "session": "gpu:tmux-1-1", "node": "ok"}))
    asyncio.run(daemon.handle_requests(ITerm2Backend(EmptyApp()), {}, {}))
    assert len(ran) == 1 and ran[0]["new_name"] == "n2"
    assert sorted(notices) == [("Remote action failed", "this host is not a trusted device"),
                               ("agent-bus action failed", "name taken")]


def test_verify_binding_rejects_taken_over_node(tmp_path):
    db = tmp_path / "bus.db"
    _make_bus_db(db, nodes=[{"name": "w1", "kind": "claude", "native_id": "new-sid", "role": "worker", "lead": None}])
    assert bus.verify_binding({"node": "w1", "agent": "claude", "native_id": "new-sid"}, db_path=db) is None
    err = bus.verify_binding({"node": "w1", "agent": "claude", "native_id": "old-sid"}, db_path=db)
    assert err and "another session" in err
    missing = bus.verify_binding({"node": "gone", "agent": "claude", "native_id": "x"}, db_path=db)
    assert missing and "no longer" in missing


def test_daemon_runs_bus_actions_in_background_when_bus_tasks_given(tmp_path, monkeypatch):
    import asyncio

    monkeypatch.setattr(daemon, "REQUEST_DIR", tmp_path / "requests")
    monkeypatch.setattr(daemon.states, "HOME", tmp_path)
    (tmp_path / "requests").mkdir()
    started = []

    def fake_run(req):
        started.append(req["node"])
        return True, ""

    monkeypatch.setattr(bus, "run_action", fake_run)

    class EmptyApp:
        buried_sessions = []

    async def go():
        tasks = set()
        (tmp_path / "requests" / "1.json").write_text(json.dumps({"action": "bus_move", "session": "S1", "node": "w1", "lead": "lead"}))
        await daemon.handle_requests(ITerm2Backend(EmptyApp()), {}, {}, bus_tasks=tasks)
        assert len(tasks) == 1 or started == ["w1"]
        if tasks:
            await asyncio.gather(*tasks)
        assert started == ["w1"] and len(tasks) == 0

    asyncio.run(go())


def test_team_name_optional_schema_and_propagation(tmp_path):
    # Older bus.db without team_name column: loads cleanly and omits team_name.
    old_db = tmp_path / "old.db"
    _make_bus_db(
        old_db,
        nodes=[
            {"name": "lead", "kind": "claude", "native_id": "c1", "role": "orchestrator"},
            {"name": "w1", "kind": "codex", "native_id": "x1", "role": "worker", "lead": "lead"},
        ],
        with_team_name=False,
    )
    recs = {
        "S1": {"agent": "claude", "agent_session": "c1"},
        "S2": {"agent": "codex", "agent_session": "x1"},
    }
    old_matched = bus.match_rows(list(recs), recs, bus.load_nodes(old_db))
    assert old_matched["S1"]["team"] == "lead" and "team_name" not in old_matched["S1"]
    assert old_matched["S2"]["team"] == "lead" and "team_name" not in old_matched["S2"]

    # Newer bus.db with team_name column: orchestrator team_name propagates to workers; empty/NULL omitted.
    new_db = tmp_path / "new.db"
    _make_bus_db(
        new_db,
        nodes=[
            {"name": "lead", "kind": "claude", "native_id": "c1", "role": "orchestrator", "team_name": "Release Squad"},
            {"name": "w1", "kind": "codex", "native_id": "x1", "role": "worker", "lead": "lead"},
            {"name": "lead2", "kind": "claude", "native_id": "c2", "role": "orchestrator", "team_name": "   "},
            {"name": "w2", "kind": "codex", "native_id": "x2", "role": "worker", "lead": "lead2", "team_name": "ignored"},
            {"name": "lead3", "kind": "claude", "native_id": "c3", "role": "orchestrator", "team_name": None},
            {"name": "w3", "kind": "agy", "native_id": "a3", "role": "worker", "lead": "lead3"},
            {"name": "hidden-lead", "kind": "claude", "native_id": "c4", "role": "orchestrator", "team_name": "Ops"},
            {"name": "w4", "kind": "codex", "native_id": "x4", "role": "worker", "lead": "hidden-lead"},
        ],
        with_team_name=True,
    )
    recs2 = {
        "S1": {"agent": "claude", "agent_session": "c1"},
        "S2": {"agent": "codex", "agent_session": "x1"},
        "S3": {"agent": "claude", "agent_session": "c2"},
        "S4": {"agent": "codex", "agent_session": "x2"},
        "S5": {"agent": "agy", "agent_session": "a3"},
        "S6": {"agent": "codex", "agent_session": "x4"},  # orchestrator tab not open, still resolves team_name
    }
    matched = bus.match_rows(list(recs2), recs2, bus.load_nodes(new_db))
    assert matched["S1"]["team"] == "lead" and matched["S1"]["team_name"] == "Release Squad"
    assert matched["S2"]["team"] == "lead" and matched["S2"]["team_name"] == "Release Squad"
    assert matched["S3"]["team"] == "lead2" and "team_name" not in matched["S3"]
    assert matched["S4"]["team"] == "lead2" and "team_name" not in matched["S4"]
    assert matched["S5"]["team"] == "lead3" and "team_name" not in matched["S5"]
    assert matched["S6"]["team"] == "hidden-lead" and matched["S6"]["team_name"] == "Ops"
    assert matched["S6"]["lead_kind"] == "claude" and matched["S6"]["lead_native_id"] == "c4"


def test_validate_register_and_agy_prompt():
    rec = {"agent": "codex", "agent_session": "thread-1", "cwd": "/tmp/app", "state": "idle"}
    payload, err = bus.validate_register({"action": "bus_lead", "session": "S1"}, rec)
    assert err is None and payload == {
        "action": "bus_lead", "agent": "codex", "agent_session": "thread-1",
        "cwd": "/tmp/app", "term_slot": "iterm:S1", "name": None, "lead": None,
    }
    p2, err2 = bus.validate_register({"action": "bus_join", "session": "S2", "lead": "@lead-a", "name": "api"}, rec)
    assert err2 is None and p2["lead"] == "lead-a" and p2["name"] == "api"
    assert bus.agy_join_prompt(payload) == "Run the shell command: bus agy-capture && bus lead — then wait."
    assert bus.agy_join_prompt(p2) == "Run the shell command: bus agy-capture && bus join api --lead lead-a — then wait."
    assert "`" not in bus.agy_join_prompt(p2)

    for bad_req, bad_rec in (
        ({"action": "bus_lead", "session": "S1"}, None),
        ({"action": "bus_lead", "session": "S1"}, {"agent": "aider", "agent_session": "x"}),
        ({"action": "bus_lead", "session": "S1"}, {"agent": "claude", "agent_session": None}),
        ({"action": "bus_join", "session": "S1", "lead": "--bad"}, rec),
        ({"action": "bus_lead", "session": "S1", "name": "BAD NAME"}, rec),
    ):
        p, e = bus.validate_register(bad_req, bad_rec)
        assert p is None and e


def test_bus_python_reads_shebang(tmp_path):
    import sys

    fake = tmp_path / "bus"
    fake.write_text(f"#!{sys.executable}\nprint('hi')\n")
    fake.chmod(0o755)
    assert bus.bus_python(str(fake)) == sys.executable


def test_daemon_handles_bus_register_and_agy_fallback(tmp_path, monkeypatch):
    import asyncio

    monkeypatch.setattr(daemon, "REQUEST_DIR", tmp_path / "requests")
    monkeypatch.setattr(daemon.states, "HOME", tmp_path)
    (tmp_path / "requests").mkdir()

    class FakeTabSession:
        def __init__(self, sid, proc="agy", cmd="agy", pid=42):
            self.session_id = sid
            self.vars = {"processTitle": proc, "commandLine": cmd, "jobPid": pid}
            self.sent = []

        async def async_get_variable(self, name):
            return self.vars.get(name)

        async def async_send_text(self, text, suppress_broadcast=False):
            self.sent.append(text)

    class FakeApp:
        def __init__(self, sessions):
            self.sessions = {s.session_id: s for s in sessions}
            self.buried_sessions = []

        def get_session_by_id(self, sid):
            return self.sessions.get(sid)

    s_codex = FakeTabSession("S1", proc="codex", cmd="codex", pid=10)
    s_agy_idle = FakeTabSession("S2", proc="agy", cmd="agy", pid=20)
    s_agy_wait = FakeTabSession("S3", proc="agy", cmd="agy", pid=30)
    s_agy_exited = FakeTabSession("S4", proc="-zsh", cmd="-zsh", pid=40)
    app = FakeApp([s_codex, s_agy_idle, s_agy_wait, s_agy_exited])
    recs = {
        "S1": {"agent": "codex", "agent_session": "t-1", "cwd": "/tmp", "state": "working"},
        "S2": {"agent": "agy", "agent_session": "c-2", "cwd": "/tmp", "state": "idle"},
        "S3": {"agent": "agy", "agent_session": "c-3", "cwd": "/tmp", "state": "waiting"},
        "S4": {"agent": "agy", "agent_session": "c-4", "cwd": "/tmp", "state": "idle"},
    }
    monkeypatch.setattr(daemon.states, "read_state", lambda sid: recs.get(sid))
    monkeypatch.setattr(daemon, "agy_process_info", lambda pid: ({20: "c-2", 30: "c-3"}.get(pid), None))
    monkeypatch.setattr(daemon.agents, "agy_uses_vim", lambda roots=(): False)

    called, notices = [], []

    def fake_register(req, rec):
        called.append((req["action"], rec["agent"], req["session"]))
        if rec["agent"] == "agy":
            return False, "no_agy_token", "agy token not captured yet"
        return True, "guide_undelivered", "@codex-1: codex queue failed"

    monkeypatch.setattr(bus, "register_session", fake_register)
    monkeypatch.setattr(daemon, "notify", lambda title, text: notices.append((title, text)))

    (tmp_path / "requests" / "1.json").write_text(json.dumps({"action": "bus_lead", "session": "S1"}))
    (tmp_path / "requests" / "2.json").write_text(json.dumps({"action": "bus_join", "session": "S2", "lead": "lead"}))
    (tmp_path / "requests" / "3.json").write_text(json.dumps({"action": "bus_join", "session": "S3", "lead": "lead"}))
    (tmp_path / "requests" / "4.json").write_text(json.dumps({"action": "bus_join", "session": "S4", "lead": "lead"}))
    (tmp_path / "requests" / "5.json").write_text(json.dumps({"action": "bus_lead", "session": "gpu:tmux-1-1"}))
    asyncio.run(daemon.handle_requests(ITerm2Backend(app), {}, {}, recs=recs))

    assert called == [("bus_lead", "codex", "S1"), ("bus_join", "agy", "S2"), ("bus_join", "agy", "S3"), ("bus_join", "agy", "S4")]
    assert s_codex.sent == []
    assert s_agy_idle.sent == [
        "Run the shell command: bus agy-capture && bus join --lead lead — then wait.",
        "\r",
    ]
    assert s_agy_wait.sent == []    # waiting agy tab must NOT receive keystrokes
    assert s_agy_exited.sent == []  # exited agy tab (now -zsh) must NOT receive keystrokes
    assert any(t == "agent-bus joined (guide queued)" and "@codex-1" in m for t, m in notices)
    assert any("busy or waiting" in m for _, m in notices)
    assert any("no longer active" in m for _, m in notices)


def test_cross_device_task_counts_and_remote_sessions(tmp_path):
    db = tmp_path / "bus.db"
    (tmp_path / "config.json").write_text(
        json.dumps({"settings": {"device_id": "macbook", "cross_device": True}})
    )
    _make_bus_db(
        db,
        nodes=[
            {"name": "lead", "kind": "claude", "native_id": "c1", "role": "orchestrator"},
            {"name": "api", "kind": "codex", "native_id": "x1", "role": "worker", "lead": "lead"},
        ],
        tasks=[
            # Device-qualified local addresses must count as local.
            {"creator": "macbook/@lead", "assignee": "macbook/@api", "owner": "@api", "state": "running"},
            # Cross-device task created by local lead for remote worker: counts for local lead, NOT local api.
            {"creator": "macbook/@lead", "assignee": "gpubox/@api", "owner": "gpubox/@api", "state": "claimed"},
            # Task created by remote lead for local worker: counts for local api, NOT local lead.
            {"creator": "gpubox/@lead", "assignee": "macbook/@api", "owner": None, "state": "queued"},
            # Purely remote task: counts for neither local node.
            {"creator": "gpubox/@lead", "assignee": "gpubox/@api", "owner": "gpubox/@api", "state": "running"},
            # Final task: ignored.
            {"creator": "macbook/@lead", "assignee": "macbook/@api", "owner": "macbook/@api", "state": "done"},
        ],
    )
    con = sqlite3.connect(db)
    con.executescript(
        """
        CREATE TABLE remote_sessions (
            device TEXT NOT NULL,
            address TEXT NOT NULL,
            kind TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT '',
            cwd TEXT,
            state TEXT,
            updated_at REAL NOT NULL,
            expires_at REAL NOT NULL,
            PRIMARY KEY (device, address)
        );
        INSERT INTO remote_sessions VALUES ('gpubox', '@w1', 'claude', 'worker', '/data/p', 'busy', 100.0, 500.0);
        INSERT INTO remote_sessions VALUES ('gpubox', '@lead', 'agy', 'orchestrator', '/data/p', 'idle', 100.0, 500.0);
        INSERT INTO remote_sessions VALUES ('gpubox', '@expired', 'codex', 'worker', NULL, '?', 50.0, 150.0);
        INSERT INTO remote_sessions VALUES ('office', '@win-1', 'codex', 'worker', 'C:/src', '?', 110.0, 600.0);
        INSERT INTO remote_sessions VALUES ('macbook', '@lead', 'claude', 'orchestrator', '/tmp', 'idle', 100.0, 600.0);
        """
    )
    con.commit()
    con.close()

    nodes, remote_at_200 = bus.load_snapshot(db, now=200.0)
    by = {n["name"]: n for n in nodes}
    assert (by["lead"]["tasks"], by["lead"]["worker_tasks"], by["lead"]["created_tasks"]) == (2, 0, 2)
    assert (by["api"]["tasks"], by["api"]["worker_tasks"], by["api"]["created_tasks"]) == (2, 2, 0)
    # Ordered by device, orchestrator before worker, excluding expired and local device.
    assert [(r["device"], r["address"]) for r in remote_at_200] == [
        ("gpubox", "@lead"),
        ("gpubox", "@w1"),
        ("office", "@win-1"),
    ]
    # Cache filters expires_at in memory even without bus.db-wal changing.
    _, remote_at_550 = bus.load_snapshot(db, now=550.0)
    assert [(r["device"], r["address"]) for r in remote_at_550] == [("office", "@win-1")]

    # Deduplication against SSH far_rows uses bus.device when present (even if host label differs).
    far_rows = [{"host": "gpu-box", "bus": {"name": "lead", "device": "gpubox"}}]
    shown = bus.panel_remote_sessions(remote_at_200, far_rows)
    assert [(r["device"], r["address"]) for r in shown] == [("gpubox", "@w1"), ("office", "@win-1")]

    # Turning cross_device off stops returning remote_sessions immediately (config.json stat invalidates cache).
    (tmp_path / "config.json").write_text(
        json.dumps({"settings": {"device_id": "macbook", "cross_device": False}})
    )
    assert bus.load_remote_sessions(db, now=200.0) == []


def test_older_bus_db_without_remote_sessions_or_config(tmp_path):
    db = tmp_path / "bus.db"
    _make_bus_db(
        db,
        nodes=[{"name": "lead", "kind": "claude", "native_id": "c1", "role": "orchestrator"}],
        tasks=[{"creator": "local/@lead", "assignee": "@lead", "owner": None, "state": "queued"}],
    )
    # No config.json -> defaults to device_id="local", cross_device=False.
    nodes, rem = bus.load_snapshot(db, now=200.0)
    assert rem == []
    assert nodes[0]["tasks"] == 1 and nodes[0]["created_tasks"] == 1 and nodes[0]["worker_tasks"] == 1

    # Even if cross_device=True, missing remote_sessions table returns [] cleanly.
    (tmp_path / "config.json").write_text(json.dumps({"settings": {"device_id": "local", "cross_device": True}}))
    assert bus.load_remote_sessions(db, now=200.0) == []


def test_bus_db_path_uses_agy_profile_real_home(tmp_path, monkeypatch):
    real_home = tmp_path / "real"
    prof_home = tmp_path / "profile"
    real_home.mkdir()
    prof_home.mkdir()
    monkeypatch.delenv("AGENT_BUS_DIR", raising=False)
    monkeypatch.setenv("HOME", str(prof_home))
    monkeypatch.setenv("AGY_PROFILE_REAL_HOME", str(real_home))
    assert bus.bus_db_path() == real_home / ".agent-bus" / "bus.db"

    monkeypatch.setenv("AGENT_BUS_DIR", str(tmp_path / "override"))
    assert bus.bus_db_path() == tmp_path / "override" / "bus.db"


def test_send_agy_prompt_enters_insert_mode_for_vim(monkeypatch):
    import asyncio
    from agent_hover import daemon

    sent = []

    class FakeSession:
        async def async_send_text(self, text, suppress_broadcast=False):
            sent.append((text, suppress_broadcast))

    class FakeApp:
        def get_session_by_id(self, sid):
            return FakeSession()

    async def no_sleep(_):
        pass

    monkeypatch.setattr(daemon.asyncio, "sleep", no_sleep)
    asyncio.run(daemon._send_agy_prompt(ITerm2Backend(FakeApp()), "S", "Run cmd", vim_mode=True))
    assert sent == [("\x1b", True), ("i", True), ("Run cmd", True), ("\r", True)]

    sent.clear()
    asyncio.run(daemon._send_agy_prompt(ITerm2Backend(FakeApp()), "S", "Run cmd", vim_mode=False))
    assert sent == [("Run cmd", True), ("\r", True)]


def test_clean_lead_and_remote_lead_commands():
    # Local bare names and @-prefixed names normalize to bare name.
    assert bus._clean_lead("lead") == "lead"
    assert bus._clean_lead("@my_lead-1") == "my_lead-1"
    # Remote leads keep <device>/@<name> form.
    assert bus._clean_lead("gpubox/@hibike-lead") == "gpubox/@hibike-lead"
    assert bus._clean_lead("  gpu-2/@lead_a  ") == "gpu-2/@lead_a"
    # Invalid remote leads are rejected.
    for bad in ("@gpubox/@lead", "gpubox/lead", "bad_dev/@lead", "gpubox/@Bad", "gpubox/@lead;rm", "../x/@a", "", None):
        assert bus._clean_lead(bad) is None

    # bus_move, bus_role, and bus_join accept gpubox/@hibike-lead; bus_team rejects remote leads.
    assert bus.build_command({"action": "bus_move", "node": "hibike-mac", "lead": "gpubox/@hibike-lead"}, cli="bus") == (
        ["bus", "--as", "user:hover", "move", "hibike-mac", "gpubox/@hibike-lead"], None
    )
    assert bus.build_command(
        {"action": "bus_role", "node": "hibike-mac", "role": "worker", "lead": "gpubox/@hibike-lead"}, cli="bus"
    ) == (["bus", "--as", "user:hover", "role", "hibike-mac", "worker", "--lead", "gpubox/@hibike-lead"], None)
    assert bus.build_command({"action": "bus_team", "node": "gpubox/@hibike-lead", "team_name": "X"}, cli="bus")[0] is None

    rec = {"agent": "agy", "agent_session": "8b15eea2-ec7d-4c16-8f8a-1003863468a2", "cwd": "/tmp"}
    payload, err = bus.validate_register(
        {"action": "bus_join", "session": "S1", "lead": "gpubox/@hibike-lead"}, rec
    )
    assert err is None and payload["lead"] == "gpubox/@hibike-lead"
    assert bus.agy_join_prompt(payload) == (
        "Run the shell command: bus agy-capture && bus join --lead gpubox/@hibike-lead — then wait."
    )


def test_remote_table_lead_column_and_live_remote_leads(tmp_path):
    db = tmp_path / "bus.db"
    (tmp_path / "config.json").write_text(json.dumps({"settings": {"device_id": "macbook", "cross_device": True}}))
    _make_bus_db(
        db,
        nodes=[
            {"name": "local-lead", "kind": "agy", "native_id": "a1", "role": "orchestrator"},
            {"name": "hibike-mac", "kind": "agy", "native_id": "a2", "role": "worker", "lead": "gpubox/@hibike-lead"},
            {"name": "hibike-codex", "kind": "codex", "native_id": "c2", "role": "worker", "lead": "gpubox/@hibike-lead"},
        ],
    )
    con = sqlite3.connect(db)
    con.executescript(
        """
        CREATE TABLE remote_sessions (
            device TEXT NOT NULL,
            address TEXT NOT NULL,
            kind TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT '',
            lead TEXT,
            cwd TEXT,
            state TEXT,
            updated_at REAL NOT NULL,
            expires_at REAL NOT NULL,
            PRIMARY KEY (device, address)
        );
        INSERT INTO remote_sessions VALUES ('gpubox', '@hibike-lead', 'agy', 'orchestrator', NULL, '/data/h', 'idle', 100.0, 500.0);
        INSERT INTO remote_sessions VALUES ('gpubox', '@hibike-w1', 'claude', 'worker', 'hibike-lead', '/data/h', 'busy', 100.0, 500.0);
        INSERT INTO remote_sessions VALUES ('office', '@off-lead', 'codex', 'orchestrator', NULL, 'C:/o', 'live', 110.0, 600.0);
        INSERT INTO remote_sessions VALUES ('gpubox', '@expired-lead', 'agy', 'orchestrator', NULL, '/data', 'idle', 50.0, 150.0);
        """
    )
    con.commit()
    con.close()

    nodes, rem = bus.load_snapshot(db, now=200.0)
    by_addr = {(r["device"], r["address"]): r for r in rem}
    assert by_addr[("gpubox", "@hibike-lead")]["lead"] is None
    assert by_addr[("gpubox", "@hibike-w1")]["lead"] == "hibike-lead"

    # panel_remote_sessions carries lead through cleanly; attach_remote_presence enriches SSH rows safely.
    proj = bus.panel_remote_sessions(rem)
    assert next(p for p in proj if p["address"] == "@hibike-w1")["lead"] == "hibike-lead"
    cached_bus = {"name": "hibike-w1", "device": "gpubox", "role": "worker", "lead": "hibike-lead", "session_verified": True}
    ssh_rows = [{
        "host": "gpubox",
        "agent": "claude",
        "cwd": "/different/tmux/cwd",
        "bus": cached_bus,
    }]
    bus.attach_remote_presence(ssh_rows, rem)
    assert "remote_presence" not in cached_bus  # cached dict must not be mutated
    assert ssh_rows[0]["bus"]["remote_presence"] == {
        "kind": "claude",
        "role": "worker",
        "lead": "hibike-lead",
        "cwd": "/data/h",
    }
    # Expired/empty remote_sessions must clear previous remote_presence.
    bus.attach_remote_presence(ssh_rows, [])
    assert "remote_presence" not in ssh_rows[0]["bus"]
    # Conflicting kind, role, lead, missing SSH device, or slot-only (unverified) match must NOT attach
    # remote_presence and must keep the separate RemoteBusRowView visible.
    conflict_rows = [
        {"host": "gpubox", "agent": "codex", "bus": {"name": "hibike-w1", "device": "gpubox", "role": "worker", "lead": "hibike-lead", "session_verified": True}},
        {"host": "gpubox", "agent": "claude", "bus": {"name": "hibike-w1", "device": "gpubox", "role": "orchestrator", "lead": None, "session_verified": True}},
        {"host": "gpubox", "agent": "claude", "bus": {"name": "hibike-w1", "device": "gpubox", "role": "worker", "lead": "other-lead", "session_verified": True}},
        {"host": "gpubox", "agent": "claude", "bus": {"name": "hibike-w1", "role": "worker", "lead": "hibike-lead", "session_verified": True}},
        {"host": "gpubox", "agent": "claude", "bus": {"name": "hibike-w1", "device": "gpubox", "role": "worker", "lead": "hibike-lead", "session_verified": False}},
        {"host": "gpubox", "agent": "claude", "bus": {"name": "hibike-w1", "device": "gpubox", "role": "worker", "lead": "hibike-lead"}},
        {"host": "gpubox", "agent": "claude", "bus": {"name": "hibike-w1", "device": "gpubox", "role": "worker", "lead": 123, "session_verified": True}},
    ]
    for r in conflict_rows:  # one at a time: rows that share an address are all refused for that alone
        bus.attach_remote_presence([r], rem)
        assert "remote_presence" not in r["bus"] and r["bus"].get("presence_conflict") is True, r
    # A host cannot speak for a device with another name: its row must not take that device's address.
    other = [{"host": "evil", "agent": "claude", "bus": {"name": "hibike-w1", "device": "gpubox", "role": "worker",
                                                         "lead": "hibike-lead", "session_verified": True}}]
    bus.attach_remote_presence(other, rem)
    assert "remote_presence" not in other[0]["bus"] and other[0]["bus"]["presence_conflict"] is True
    assert any(p["address"] == "@hibike-w1" for p in bus.panel_remote_sessions(rem, other))
    # Fields that the panel cannot decode are removed: one wrong type would hide every row.
    good = {"name": "hibike-w1", "device": "gpubox", "role": "worker", "lead": "hibike-lead", "session_verified": True}
    for k, v in (("device", 5), ("session_verified", "yes"), ("lead", 123), ("label", []), ("tasks", True),
                 ("tasks", 1.5), ("tasks", 2 ** 70), ("native_id", {})):
        bad_row = {"host": "gpubox", "agent": "claude", "bus": {**good, k: v}}
        bus.attach_remote_presence([bad_row], rem)
        assert k not in bad_row["bus"] and bad_row["bus"]["presence_conflict"] is True, (k, v)
        assert "remote_presence" not in bad_row["bus"]
    for role in (None, 7):
        bad_row = {"host": "gpubox", "agent": "claude", "bus": {**good, "role": role}}
        bus.attach_remote_presence([bad_row], rem)
        assert bad_row["bus"]["role"] == "" and "remote_presence" not in bad_row["bus"]
    for info in ({**good, "name": 5}, {"role": "worker"}, "text", []):
        bad_row = {"host": "gpubox", "agent": "claude", "bus": info}
        bus.attach_remote_presence([bad_row], rem)
        assert bad_row["bus"] is None
    shown_after_conflict = bus.panel_remote_sessions(rem, conflict_rows)
    assert any(p["address"] == "@hibike-w1" for p in shown_after_conflict)

    # live_leads includes local leads first, then live remote orchestrators (excluding expired & workers).
    assert bus.live_leads(nodes, rem) == ["local-lead", "gpubox/@hibike-lead", "office/@off-lead"]
    assert bus.live_remote_leads(rem) == ["gpubox/@hibike-lead", "office/@off-lead"]

    # Local workers sharing a remote lead carry team=lead (not unassigned) and group together.
    # Primary (agent, agent_session) matches set session_verified=True; term_slot-only fallbacks set False.
    recs = {
        "S1": {"agent": "agy", "agent_session": "a2"},
        "S2": {"agent": "codex", "agent_session": "c2"},
        "S_SLOT": {"agent": "agy"},  # no agent_session -> term_slot fallback only
    }
    nodes_with_slot = [*nodes, {"name": "slot-only", "kind": "agy", "native_id": "a9", "role": "worker", "term_slot": "iterm:S_SLOT"}]
    matched = bus.match_rows(["S1", "S2", "S_SLOT"], recs, nodes_with_slot)
    assert matched["S1"]["team"] == "gpubox/@hibike-lead" and matched["S1"]["lead"] == "gpubox/@hibike-lead"
    assert matched["S1"]["session_verified"] is True
    assert matched["S2"]["team"] == "gpubox/@hibike-lead" and matched["S2"]["lead"] == "gpubox/@hibike-lead"
    assert matched["S2"]["session_verified"] is True
    assert matched["S_SLOT"]["name"] == "slot-only" and matched["S_SLOT"]["session_verified"] is False
    rows = [
        {"session": "S1", "name": "a", "order": [0, 1], "bus": matched["S1"]},
        {"session": "S3", "name": "mid", "order": [0, 2], "bus": None},
        {"session": "S2", "name": "b", "order": [0, 3], "bus": matched["S2"]},
    ]
    bus.group_rows(rows)
    rows.sort(key=lambda r: r["order"])
    assert [r["session"] for r in rows] == ["S1", "S2", "S3"]


def test_validate_and_send_files(tmp_path, monkeypatch):
    root = os.path.realpath(tmp_path)
    # Validation: valid local & remote targets require approved_real, 5-int approved_ids, and complete recipient binding.
    big_ino = (1 << 63) + 12345
    fid5 = [1, big_ino, 128, 1700000000000000000, 1700000000000000001]
    rem_meta = {"kind": "agy", "role": "orchestrator", "lead": "", "cwd": "/data/gabor_ddpm"}
    p, err = bus.validate_send_files({
        "action": "bus_send_file",
        "expected_bus_root": root,
        "to": "cthgpu/@phd-lead",
        "paths": ["/tmp/a.json"],
        "approved_real": ["/tmp/a.json"],
        "approved_ids": [fid5],
        "expected_remote": rem_meta,
        "note": "  check this ",
    })
    assert err is None and p == {
        "expected_bus_root": root,
        "to": "cthgpu/@phd-lead",
        "paths": ["/tmp/a.json"],
        "approved_real": ["/tmp/a.json"],
        "approved_ids": [fid5],
        "expected_remote": rem_meta,
        "note": "check this",
    }

    p, err = bus.validate_send_files({
        "action": "bus_send_file",
        "expected_bus_root": root,
        "to": "@lead",
        "paths": ["/tmp/a.json"],
        "approved_real": ["/tmp/a.json"],
        "approved_ids": [fid5],
        "agent": "claude",
        "native_id": "c-new",
    })
    assert err is None and p["to"] == "@lead" and p["expected_agent"] == "claude" and p["expected_native_id"] == "c-new"

    for bad in (
        {"action": "bus_send_file", "to": "lead", "paths": ["/tmp/a.json"], "approved_real": ["/tmp/a.json"], "approved_ids": [fid5], "agent": "claude", "native_id": "c1"},
        {"action": "bus_send_file", "to": "bad device/@lead", "paths": ["/tmp/a.json"], "approved_real": ["/tmp/a.json"], "approved_ids": [fid5], "expected_remote": rem_meta},
        {"action": "bus_send_file", "to": "@lead", "paths": [], "approved_real": [], "approved_ids": [], "agent": "claude", "native_id": "c1"},
        {"action": "bus_send_file", "to": "@lead", "paths": ["/tmp/a"] * 21, "approved_real": ["/tmp/a"] * 21, "approved_ids": [fid5] * 21, "agent": "claude", "native_id": "c1"},
        # Missing or incomplete verification fields must all be rejected (including 2-int / 4-int identities and partial expected_remote).
        {"action": "bus_send_file", "to": "@lead", "paths": ["/tmp/a"], "approved_ids": [fid5], "agent": "claude", "native_id": "c1"},
        {"action": "bus_send_file", "to": "@lead", "paths": ["/tmp/a"], "approved_real": ["/tmp/a"], "agent": "claude", "native_id": "c1"},
        {"action": "bus_send_file", "to": "@lead", "paths": ["/tmp/a"], "approved_real": ["/tmp/a"], "approved_ids": [fid5]},
        {"action": "bus_send_file", "to": "@lead", "paths": ["/tmp/a"], "approved_real": ["/tmp/a"], "approved_ids": [fid5], "agent": "claude"},
        {"action": "bus_send_file", "to": "@lead", "paths": ["/tmp/a"], "approved_real": ["/tmp/a"], "approved_ids": [[1, 2]], "agent": "claude", "native_id": "c1"},
        {"action": "bus_send_file", "to": "@lead", "paths": ["/tmp/a"], "approved_real": ["/tmp/a"], "approved_ids": [[1, 2, 3, 4]], "agent": "claude", "native_id": "c1"},
        {"action": "bus_send_file", "to": "cthgpu/@phd-lead", "paths": ["/tmp/a"], "approved_real": ["/tmp/a"], "approved_ids": [fid5]},
        {"action": "bus_send_file", "to": "cthgpu/@phd-lead", "paths": ["/tmp/a"], "approved_real": ["/tmp/a"], "approved_ids": [fid5], "expected_remote": {"kind": "agy"}},
        {"action": "bus_send_file", "to": "cthgpu/@phd-lead", "paths": ["/tmp/a"], "approved_real": ["/tmp/a"], "approved_ids": [fid5], "expected_remote": {"kind": "agy", "role": "", "lead": "", "cwd": "/data"}},
        {"action": "bus_send_file", "to": "@lead", "paths": ["/tmp/a"], "approved_real": ["relative.txt"], "approved_ids": [fid5], "agent": "claude", "native_id": "c1"},
        {"action": "bus_send_file", "to": "@lead", "paths": ["/tmp/a"], "approved_real": [], "approved_ids": [fid5], "agent": "claude", "native_id": "c1"},
        {"action": "bus_send_file", "to": "@lead", "paths": ["/tmp/a"], "approved_real": ["/tmp/a"], "approved_ids": [[1]], "agent": "claude", "native_id": "c1"},
    ):
        _, err = bus.validate_send_files({"expected_bus_root": root, **bad})
        assert err is not None and "agent-bus folder" not in err

    # Local binding mismatch is rejected before spawning python.
    db = tmp_path / "bus.db"
    (tmp_path / "config.json").write_text(json.dumps({"settings": {"device_id": "macbook", "cross_device": True}}))
    _make_bus_db(db, nodes=[{"name": "lead", "kind": "claude", "native_id": "c-new", "role": "orchestrator"}])
    ok, status, msg = bus.send_files(
        {"action": "bus_send_file", "expected_bus_root": root, "to": "@lead", "paths": ["/tmp/a.json"],
         "approved_real": ["/tmp/a.json"], "approved_ids": [fid5],
         "agent": "claude", "native_id": "c-old"},
        py="/nonexistent/python",
        db_path=db,
    )
    assert not ok and status == "error" and "belongs to another session" in msg

    # Remote target matching local device_id is rejected before spawning python.
    ok, status, msg = bus.send_files(
        {"action": "bus_send_file", "expected_bus_root": root, "to": "macbook/@lead", "paths": ["/tmp/a.json"],
         "approved_real": ["/tmp/a.json"], "approved_ids": [fid5], "expected_remote": rem_meta},
        py="/nonexistent/python",
        db_path=db,
    )
    assert not ok and status == "error" and "matches local device" in msg

    # Remote queued, local delivered (carrying expected binding into subprocess), and queued delivery warning.
    seen = {}

    def run_stub(resp, raw_stdout=None):
        class _FakeDone:
            returncode = 0
            stdout = raw_stdout if raw_stdout is not None else (json.dumps(resp) + "\n")
            stderr = ""

        def fake_run(cmd, input=None, capture_output=True, text=True, timeout=None):
            seen["cmd"] = cmd
            seen["payload"] = json.loads(input)
            return _FakeDone()

        monkeypatch.setattr(bus.subprocess, "run", fake_run)

    run_stub({"ok": True, "to": "cthgpu/@phd-lead", "names": ["ballot.json"], "count": 1, "state": "queued", "error": None})
    ok, status, msg = bus.send_files(
        {"action": "bus_send_file", "expected_bus_root": root, "to": "cthgpu/@phd-lead", "paths": ["/Users/me/Downloads/ballot.json"],
         "approved_real": ["/Users/me/Downloads/ballot.json"], "approved_ids": [fid5],
         "expected_remote": rem_meta},
        py="/usr/bin/python3",
        db_path=db,
    )
    assert ok and status == "queued" and msg == "Queued Downloads/ballot.json → cthgpu/@phd-lead (syncing)"
    assert seen["payload"]["approved_real"] == ["/Users/me/Downloads/ballot.json"]
    assert seen["payload"]["approved_ids"] == [fid5]
    assert seen["payload"]["expected_remote"] == rem_meta

    local_req = {
        "action": "bus_send_file",
        "expected_bus_root": root,
        "to": "@lead",
        "paths": ["/tmp/ballot.json"],
        "approved_real": ["/tmp/ballot.json"],
        "approved_ids": [fid5],
        "agent": "claude",
        "native_id": "c-new",
    }
    run_stub({"ok": True, "to": "@lead", "names": ["ballot.json"], "count": 1, "state": "delivered", "error": None})
    ok, status, msg = bus.send_files(local_req, py="/usr/bin/python3", db_path=db)
    assert ok and status == "sent" and msg == "Sent tmp/ballot.json → @lead"
    assert seen["payload"]["expected_agent"] == "claude"
    assert seen["payload"]["expected_native_id"] == "c-new"

    # Delivery retry warning must NOT be reported as a failed enqueue (ok=True, status='queued_warning').
    run_stub({"ok": True, "to": "@lead", "names": ["ballot.json"], "count": 1, "state": "queued", "error": "socket closed"})
    ok, status, msg = bus.send_files(local_req, py="/usr/bin/python3", db_path=db)
    assert ok and status == "queued_warning" and "delivery pending: socket closed" in msg

    # Terminal bounced state must be reported as an error, and acked as sent.
    run_stub({"ok": True, "to": "@lead", "names": ["ballot.json"], "count": 1, "state": "bounced", "error": "node taken over"})
    ok, status, msg = bus.send_files(local_req, py="/usr/bin/python3", db_path=db)
    assert not ok and status == "error" and "Could not deliver" in msg

    run_stub({"ok": True, "to": "@lead", "names": ["ballot.json"], "count": 1, "state": "acked", "error": None})
    ok, status, msg = bus.send_files(local_req, py="/usr/bin/python3", db_path=db)
    assert ok and status == "sent" and seen["payload"]["approved_ids"] == [fid5]

    # Empty stdout, malformed JSON, and missing/zero/partial attachment counts report 'uncertain'.
    for bad_out in (
        "",
        "null\n",
        "[]\n",
        '{"ok": "yes"}\n',
        '{"ok": true, "count": "bad"}\n',
        '{"ok": true, "names": "nope"}\n',
        '{"ok": true, "count": 0, "names": [], "state": "delivered"}\n',
        '{"ok": true, "state": "delivered"}\n',
    ):
        run_stub(None, raw_stdout=bad_out)
        ok, status, msg = bus.send_files(local_req, py="/usr/bin/python3", db_path=db)
        assert not ok and status == "uncertain" and "bus file ls" in msg

    two_file_req = {
        **local_req,
        "paths": ["/tmp/a.json", "/tmp/b.json"],
        "approved_real": ["/tmp/a.json", "/tmp/b.json"],
        "approved_ids": [fid5, fid5],
    }
    run_stub({"ok": True, "to": "@lead", "names": ["a.json"], "count": 1, "state": "delivered", "error": None})
    ok, status, msg = bus.send_files(two_file_req, py="/usr/bin/python3", db_path=db)
    assert not ok and status == "uncertain" and "attachment count mismatch" in msg

    # Subprocess timeout reports 'timeout' and abnormal crash reports 'uncertain'.
    def fake_timeout(*_a, **_k):
        raise bus.subprocess.TimeoutExpired(cmd=["python"], timeout=60)

    monkeypatch.setattr(bus.subprocess, "run", fake_timeout)
    ok, status, msg = bus.send_files(local_req, py="/usr/bin/python3", db_path=db)
    assert not ok and status == "timeout" and "bus file ls" in msg

    class _Crashed:
        returncode = -9
        stdout = ""
        stderr = "killed"

    monkeypatch.setattr(bus.subprocess, "run", lambda *_a, **_k: _Crashed())
    ok, status, msg = bus.send_files(local_req, py="/usr/bin/python3", db_path=db)
    assert not ok and status == "uncertain" and "bus file ls" in msg


def test_daemon_rejects_untrusted_requests_dir_file_sends(tmp_path, monkeypatch):
    """Any process can write to requests/, so daemon.handle_requests must reject bus_send_file even with a live terminal."""
    import asyncio
    import time
    from agent_hover import states

    class _FakeTerm:
        def buried(self):
            return []

    req_dir = tmp_path / "requests"
    req_dir.mkdir()
    monkeypatch.setattr(daemon, "REQUEST_DIR", req_dir)
    monkeypatch.setattr(states, "HOME", tmp_path)
    sent_calls = []
    logged = []
    monkeypatch.setattr(bus, "send_files", lambda *a, **k: (sent_calls.append((a, k)), (True, "sent", "ok"))[1])
    monkeypatch.setattr(daemon, "log", lambda event, **kw: logged.append((event, kw)))

    (req_dir / "forged.json").write_text(json.dumps({
        "action": "bus_send_file",
        "session": "S1",
        "ts": time.time(),
        "to": "@lead",
        "paths": ["/tmp/secret.txt"],
        "approved_real": ["/tmp/secret.txt"],
        "approved_ids": [[1, 2, 3, 4, 5]],
        "agent": "claude",
        "native_id": "c-1",
    }))

    asyncio.run(daemon.handle_requests(_FakeTerm(), {}, {}))
    assert sent_calls == []
    assert not (req_dir / "forged.json").exists()
    assert any(ev == "request_rejected" and kw.get("action") == bus.BUS_SEND_FILE_ACTION for ev, kw in logged)


def test_send_file_script_end_to_end_verification(tmp_path, monkeypatch):
    """Execute the real _SEND_FILE_SCRIPT subprocess against isolated stub agent_bus modules."""
    import os
    import sys

    bus_dir = tmp_path / "custom_bus"
    bus_dir.mkdir()
    db = bus_dir / "bus.db"
    root = os.path.realpath(bus_dir)
    (bus_dir / "config.json").write_text(json.dumps({"settings": {"device_id": "macbook", "cross_device": True}}))
    _make_bus_db(db, nodes=[{"name": "lead", "kind": "claude", "native_id": "c-1", "role": "orchestrator"}])

    doc = tmp_path / "sample.json"
    doc.write_text('{"ok": true}', encoding="utf-8")
    st = os.lstat(doc)
    good_id = [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns]

    # Build an isolated stub `agent_bus` package in tmp_path so tests never touch ~/.agent-bus.
    stub_root = tmp_path / "stub_pkg"
    pkg = stub_root / "agent_bus"
    pkg.mkdir(parents=True)
    record_file = tmp_path / "recorded.json"
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "delivery.py").write_text(
        "import os\n"
        "def in_agent_shell():\n"
        "    return bool(os.environ.get('STUB_AGENT_SHELL'))\n",
        encoding="utf-8",
    )
    (pkg / "store.py").write_text(
        "import json, os\n"
        "class BusError(Exception): pass\n"
        "class _Settings:\n"
        "    device_id = 'macbook'\n"
        "class Bus:\n"
        "    def __init__(self, root=None):\n"
        "        self.root = root\n"
        "        self.settings = _Settings()\n"
        "    def close(self): pass\n",
        encoding="utf-8",
    )
    (pkg / "files.py").write_text(
        "import os\n"
        "from pathlib import Path\n"
        "from .store import BusError\n"
        "class Outgoing:\n"
        "    def __init__(self, paths, cwd, confirm_outside=None, use_caller_cwd=False, approved_real=None, approved_ids=None):\n"
        "        self.paths, self.cwd = paths, cwd\n"
        "        self.confirm_outside, self.use_caller_cwd = confirm_outside, use_caller_cwd\n"
        "        self.approved_real, self.approved_ids = approved_real, approved_ids\n",
        encoding="utf-8",
    )
    (pkg / "ops.py").write_text(
        "import json, os\n"
        "from pathlib import Path\n"
        "from .store import BusError\n"
        f"REC = Path({str(record_file)!r})\n"
        "def send_message(bus, who, to, text, paths=None, expected_binding=None, expected_remote=None):\n"
        "    if bus.root is None:\n"
        "        raise BusError('default Bus() opened instead of explicit bus_root')\n"
        "    for raw, exp_real, exp_id in zip(paths.paths, paths.approved_real, paths.approved_ids):\n"
        "        real = Path(os.path.realpath(raw))\n"
        "        if not paths.confirm_outside(real, to):\n"
        "            raise BusError('file destination changed after confirmation')\n"
        "        st = os.lstat(real)\n"
        "        actual = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)\n"
        "        if tuple(exp_id) != actual:\n"
        "            raise BusError('file was modified after confirmation')\n"
        "    if expected_binding and expected_binding != ('claude', 'c-1'):\n"
        "        raise BusError('recipient changed after confirmation')\n"
        "    if expected_remote and expected_remote.get('kind') != 'agy':\n"
        "        raise BusError('remote session changed after confirmation')\n"
        "    REC.write_text(json.dumps({\n"
        "        'bus_root': str(bus.root), 'who': who, 'to': to, 'text': text,\n"
        "        'approved_real': [str(p) for p in paths.approved_real],\n"
        "        'approved_ids': [list(x) for x in paths.approved_ids],\n"
        "        'expected_binding': list(expected_binding) if expected_binding else None,\n"
        "        'expected_remote': expected_remote,\n"
        "    }), encoding='utf-8')\n"
        "    return {'state': 'delivered', 'error': None, 'files': [{'name': Path(paths.paths[0]).name}]}\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("PYTHONPATH", str(stub_root))

    # 1) Happy path with 5-integer identity and explicit bus_root (default bus untouched).
    monkeypatch.delenv("STUB_AGENT_SHELL", raising=False)
    ok, status, msg = bus.send_files({
        "action": "bus_send_file",
        "expected_bus_root": root,
        "to": "@lead",
        "paths": [str(doc)],
        "approved_real": [os.path.realpath(doc)],
        "approved_ids": [good_id],
        "agent": "claude",
        "native_id": "c-1",
        "note": "hello",
    }, py=sys.executable, db_path=db)
    assert ok and status == "sent" and msg == f"Sent {doc.parent.name}/sample.json → @lead"
    rec = json.loads(record_file.read_text(encoding="utf-8"))
    assert rec["bus_root"] == root
    assert rec["approved_ids"] == [good_id]
    assert rec["expected_binding"] == ["claude", "c-1"]

    # 1b) Direct --send-file-stdin entrypoint runs cleanly and refuses agent shells inside _SEND_FILE_SCRIPT.
    import io
    monkeypatch.setenv("STUB_AGENT_SHELL", "1")
    ok_ag, status_ag, msg_ag = bus.send_files({
        "action": "bus_send_file",
        "expected_bus_root": root,
        "to": "@lead",
        "paths": [str(doc)],
        "approved_real": [os.path.realpath(doc)],
        "approved_ids": [good_id],
        "agent": "claude",
        "native_id": "c-1",
    }, py=sys.executable, db_path=db)
    assert not ok_ag and status_ag == "error" and "agent shell" in msg_ag
    monkeypatch.delenv("STUB_AGENT_SHELL", raising=False)
    monkeypatch.setattr(bus, "send_files", lambda req: (True, "sent", f"Sent {req['to']}"))
    res_cli = bus._run_send_file_stdin(io.StringIO(json.dumps({"to": "@lead"})), notify=False)
    assert re.fullmatch(r"Sent @lead \[\d\d:\d\d:\d\d\]", res_cli.pop("message"))
    assert res_cli == {"ok": True, "status": "sent", "notified": False}
    monkeypatch.undo()
    monkeypatch.setenv("PYTHONPATH", str(stub_root))

    # 1c) Equivalent macOS case / Unicode NFC-NFD spelling passes confirm_outside with matching file identity.
    if sys.platform == "darwin":
        cafe_nfc = tmp_path / "caf\u00e9.txt"
        cafe_nfd = tmp_path / "cafe\u0301.txt"
        cafe_nfc.write_text("espresso", encoding="utf-8")
        st_c = os.lstat(cafe_nfc)
        cafe_id = [st_c.st_dev, st_c.st_ino, st_c.st_size, st_c.st_mtime_ns, st_c.st_ctime_ns]
        ok_c, status_c, _ = bus.send_files({
            "action": "bus_send_file",
            "expected_bus_root": root,
            "to": "@lead",
            "paths": [str(cafe_nfd)],
            "approved_real": [os.path.realpath(cafe_nfc)],
            "approved_ids": [cafe_id],
            "agent": "claude",
            "native_id": "c-1",
        }, py=sys.executable, db_path=db)
        assert ok_c and status_c == "sent"

    # 2) Changed file rejected via 5-integer identity check inside _SEND_FILE_SCRIPT.
    ok, status, msg = bus.send_files({
        "action": "bus_send_file",
        "expected_bus_root": root,
        "to": "@lead",
        "paths": [str(doc)],
        "approved_real": [os.path.realpath(doc)],
        "approved_ids": [[good_id[0], good_id[1], good_id[2], good_id[3], good_id[4] + 1]],
        "agent": "claude",
        "native_id": "c-1",
    }, py=sys.executable, db_path=db)
    assert not ok and status == "error" and "modified after confirmation" in msg

    # 3) Remote recipient metadata mismatch rejected inside _SEND_FILE_SCRIPT.
    ok, status, msg = bus.send_files({
        "action": "bus_send_file",
        "expected_bus_root": root,
        "to": "cthgpu/@phd-lead",
        "paths": [str(doc)],
        "approved_real": [os.path.realpath(doc)],
        "approved_ids": [good_id],
        "expected_remote": {"kind": "codex", "role": "orchestrator", "lead": "", "cwd": "/data"},
    }, py=sys.executable, db_path=db)
    assert not ok and status == "error" and "remote session changed" in msg

    # 4) Post-commit OSError during ops.send_message reports 'uncertain' (never definite 'error').
    orig_ops_src = (pkg / "ops.py").read_text(encoding="utf-8")
    (pkg / "ops.py").write_text(
        "def send_message(bus, who, to, text, paths=None, expected_binding=None, expected_remote=None):\n"
        "    raise OSError('No space left on device')\n",
        encoding="utf-8",
    )
    ok, status, msg = bus.send_files({
        "action": "bus_send_file",
        "expected_bus_root": root,
        "to": "@lead",
        "paths": [str(doc)],
        "approved_real": [os.path.realpath(doc)],
        "approved_ids": [good_id],
        "agent": "claude",
        "native_id": "c-1",
    }, py=sys.executable, db_path=db)
    assert not ok and status == "uncertain" and "bus file ls" in msg
    (pkg / "ops.py").write_text(orig_ops_src, encoding="utf-8")

    # 5) Outdated agent-bus missing delivery.in_agent_shell is rejected with upgrade error.
    orig_del_src = (pkg / "delivery.py").read_text(encoding="utf-8")
    (pkg / "delivery.py").write_text("# legacy delivery module without in_agent_shell\n", encoding="utf-8")
    ok, status, msg = bus.send_files({
        "action": "bus_send_file",
        "expected_bus_root": root,
        "to": "@lead",
        "paths": [str(doc)],
        "approved_real": [os.path.realpath(doc)],
        "approved_ids": [good_id],
        "agent": "claude",
        "native_id": "c-1",
    }, py=sys.executable, db_path=db)
    assert not ok and status == "error" and "too old" in msg
    (pkg / "delivery.py").write_text(orig_del_src, encoding="utf-8")

    # 6) Outdated agent-bus API (Outgoing lacking approved_ids) rejected with upgrade error.
    (pkg / "files.py").write_text(
        "class Outgoing:\n"
        "    def __init__(self, paths, cwd, confirm_outside=None, use_caller_cwd=False, approved_real=None):\n"
        "        pass\n",
        encoding="utf-8",
    )
    ok, status, msg = bus.send_files({
        "action": "bus_send_file",
        "expected_bus_root": root,
        "to": "@lead",
        "paths": [str(doc)],
        "approved_real": [os.path.realpath(doc)],
        "approved_ids": [good_id],
        "agent": "claude",
        "native_id": "c-1",
    }, py=sys.executable, db_path=db)
    assert not ok and status == "error" and "too old" in msg


def test_send_files_refuses_another_bus_than_the_daemon(tmp_path, monkeypatch):
    """A panel with another AGENT_BUS_DIR shows the daemon's sessions: it must not send through its own bus."""
    import subprocess
    import sys

    roots = {}
    for name in ("daemon_bus", "panel_bus"):
        d = tmp_path / name
        d.mkdir()
        _make_bus_db(d / "bus.db", nodes=[{"name": "lead", "kind": "claude", "native_id": "c-1", "role": "orchestrator"}])
        roots[name] = os.path.realpath(d)
    req = {"action": "bus_send_file", "to": "@lead", "paths": ["/tmp/a"], "approved_real": ["/tmp/a"],
           "approved_ids": [[1, 2, 3, 4, 5]], "agent": "claude", "native_id": "c-1"}

    # The daemon writes its real folder in panel.json, also when AGENT_BUS_DIR is a symlink.
    link = tmp_path / "link"
    link.symlink_to(tmp_path / "daemon_bus")
    monkeypatch.setenv("AGENT_BUS_DIR", str(link))
    monkeypatch.setattr(daemon, "PANEL_FILE", tmp_path / "panel.json")
    monkeypatch.setattr(daemon.states, "HOME", tmp_path)
    daemon.write_panel([], apply=True)
    assert "bus_root" not in json.loads((tmp_path / "panel.json").read_text())  # unknown: the panel cannot send
    daemon.write_panel([], apply=True, bus_root=bus.bus_root())
    shown = json.loads((tmp_path / "panel.json").read_text())["bus_root"]
    assert shown == roots["daemon_bus"]

    calls = []

    def fake_run(cmd, input=None, **kw):
        calls.append(json.loads(input))
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"ok": True, "count": 1, "names": ["a"], "state": "delivered"}), "")

    real_run = subprocess.run
    monkeypatch.setattr(bus.subprocess, "run", fake_run)
    monkeypatch.setenv("AGENT_BUS_DIR", str(tmp_path / "panel_bus"))
    ok, status, msg = bus.send_files({**req, "expected_bus_root": shown}, py="/nonexistent/python")
    assert not ok and status == "error" and "another agent-bus folder" in msg and calls == []
    for missing in (req, {**req, "expected_bus_root": ""}, {**req, "expected_bus_root": "bus"}, {**req, "expected_bus_root": 5}):
        ok, status, msg = bus.send_files(missing, py="/nonexistent/python")
        assert not ok and "did not report its agent-bus folder" in msg and calls == []

    # The same bus through another path is the same bus, and the sender gets its root explicitly.
    monkeypatch.setenv("AGENT_BUS_DIR", str(link))
    ok, status, _ = bus.send_files({**req, "expected_bus_root": shown}, py="/nonexistent/python")
    assert ok and status == "sent" and calls[0]["bus_root"] == calls[0]["expected_bus_root"] == shown

    # The script checks again, before it opens (and could create) a bus.
    stub = tmp_path / "stub/agent_bus"
    stub.mkdir(parents=True)
    for mod, src in {"__init__": "", "delivery": "", "files": "", "ops": "",
                     "store": "class BusError(Exception): pass\ndef Bus(root=None): raise SystemExit('opened')\n"}.items():
        (stub / f"{mod}.py").write_text(src, encoding="utf-8")
    payload = {**calls[0], "bus_root": roots["panel_bus"]}
    r = real_run([sys.executable, "-c", bus._SEND_FILE_SCRIPT], input=json.dumps(payload), capture_output=True,
                 text=True, env={**os.environ, "PYTHONPATH": str(stub.parent)})
    assert r.returncode == 0 and json.loads(r.stdout)["ok"] is False and "opened" not in r.stderr


def test_send_files_blank_stderr_is_an_uncertain_outcome():
    for stderr, stdout, want in (("\n", "", "exited 1"), (" \n", "partial\n", "partial"), ("", "", "exited 1"),
                                 ("Traceback\nboom\n", "", "boom")):
        ok, status, msg = bus._parse_send_files_output("@lead", 1, 1, stdout, stderr)
        assert not ok and status == "uncertain" and want in msg


def test_send_files_unknown_state_is_an_uncertain_outcome():
    def parse(to, **data):
        return bus._parse_send_files_output(to, 1, 0, json.dumps({"ok": True, "count": 1, "names": ["a"], **data}), "")
    for to in ("@lead", "gpubox/@lead"):
        for data in ({}, {"state": None}, {"state": ""}, {"state": "failed"}, {"state": "failed", "error": "x"}):
            ok, status, msg = parse(to, **data)
            assert not ok and status == "uncertain" and "bus file ls" in msg, (to, data)
        assert parse(to, state="queued")[:2] == (True, "queued")
    assert parse("gpubox/@lead", state="sent")[:2] == (True, "queued")
    assert parse("@lead", state="delivered")[:2] == (True, "sent")


def test_send_script_without_the_files_module_asks_for_an_upgrade(tmp_path):
    import subprocess
    import sys
    stub = tmp_path / "agent_bus"
    stub.mkdir()
    for mod in ("__init__", "delivery", "ops"):
        (stub / f"{mod}.py").write_text("", encoding="utf-8")
    r = subprocess.run([sys.executable, "-c", bus._SEND_FILE_SCRIPT], input="{}", capture_output=True, text=True,
                       env={**os.environ, "PYTHONPATH": str(tmp_path)})
    ok, status, msg = bus._parse_send_files_output("@lead", 1, r.returncode, r.stdout, r.stderr)
    assert not ok and status == "error" and "upgrade agent-bus" in msg


def test_send_result_reports_a_failed_notification(monkeypatch):
    import io
    import subprocess
    monkeypatch.setattr(bus.sys, "platform", "darwin")
    monkeypatch.setattr(bus, "send_files", lambda req: (False, "uncertain", "check"))
    for result, want in ((subprocess.CompletedProcess([], 0), True), (subprocess.CompletedProcess([], 1), False),
                         (subprocess.TimeoutExpired("osascript", 5), False), (OSError("gone"), False)):
        def run(*a, _r=result, **k):
            if isinstance(_r, Exception):
                raise _r
            return _r
        monkeypatch.setattr(bus.subprocess, "run", run)
        assert bus._run_send_file_stdin(io.StringIO("{}"))["notified"] is want


def test_failed_send_names_its_files_and_recipient(monkeypatch):
    import io
    for ok, text, paths, want in (
        (False, "Uncertain send outcome", ["/p1/a.txt"], "p1/a.txt → @lead: Uncertain send outcome"),
        (False, "Uncertain send outcome", ["/p2/a.txt", "/p2/b.txt"], "p2/a.txt + 1 more → @lead: Uncertain send outcome"),
        (False, "Could not deliver a.txt → @lead: gone", ["/tmp/a.txt"], "Could not deliver a.txt → @lead: gone"),
        (False, "invalid request", None, "invalid request"),
        (True, "Sent a.txt → @lead", ["/tmp/a.txt"], "Sent a.txt → @lead"),
    ):
        monkeypatch.setattr(bus, "send_files", lambda req, _r=(ok, "s", text): _r)
        req = io.StringIO(json.dumps({"to": "@lead", "paths": paths}))
        got = bus._run_send_file_stdin(req, notify=False)["message"]
        assert re.fullmatch(re.escape(want) + r" \[\d\d:\d\d:\d\d\]", got), got


def test_send_label_and_notifications_escape_control_and_bidi_chars(monkeypatch):
    import io
    import subprocess
    tricky_path = "/tmp/dir\u202e1/bad\nname\u2028\u2029\\ntxt.json"
    lbl = bus._send_label([tricky_path], 2)
    assert "\n" not in lbl and "\u202e" not in lbl and "\u2028" not in lbl and "\u2029" not in lbl
    assert "\\u202e" in lbl and "\\n" in lbl and "\\u2028" in lbl and "\\u2029" in lbl and "\\\\ntxt.json" in lbl
    assert lbl.endswith(" + 1 more")

    out_json = json.dumps({"ok": True, "count": 1, "names": ["bad\nname\u202e.json"], "state": "delivered"})
    ok, status, msg = bus._parse_send_files_output("@lead", 1, 0, out_json, "")
    assert ok and status == "sent"
    assert "\n" not in msg and "\u202e" not in msg
    assert "bad\\nname\\u202e.json → @lead" in msg

    captured_scripts = []
    monkeypatch.setattr(bus.sys, "platform", "darwin")
    monkeypatch.setattr(bus, "send_files", lambda req: (False, "error", "cannot read bad\u202e\nfile"))
    monkeypatch.setattr(
        bus.subprocess, "run",
        lambda *a, **kw: (captured_scripts.append(kw.get("input", "")), subprocess.CompletedProcess([], 0))[1],
    )
    res = bus._run_send_file_stdin(io.StringIO(json.dumps({"to": "@lead", "paths": [tricky_path]})), notify=True)
    assert "\n" not in res["message"] and "\u202e" not in res["message"]
    assert len(captured_scripts) == 1 and "\u202e" not in captured_scripts[0]


def test_attach_join_leads(tmp_path):
    (tmp_path / "config.json").write_text(json.dumps({"settings": {"device_id": "macbook", "cross_device": True}}))
    leads = ["home", "gpubox/@boss"]

    def far(name, role, lead=None, presence=True):
        b = {"name": name, "role": role, "device": "gpubox", "lead": lead, "join_lead": "from-the-host"}
        if presence:
            b["remote_presence"] = {"kind": "claude", "role": role, "lead": lead or "", "cwd": ""}
        return {"host": "gpubox", "bus": b}

    rows = [far("boss", "orchestrator"), far("w1", "worker", "boss"), far("w2", "worker", "gpubox/@boss"),
            far("w3", "worker", "macbook/@home"), far("w4", "worker"), far("w5", "worker", "gone"),
            far("w6", "worker", "boss", presence=False), {"host": "gpubox", "bus": None}]
    remote = [{"device": "gpubox", "address": "@boss", "role": "orchestrator", "lead": None},
              {"device": "gpubox", "address": "@w1", "role": "worker", "lead": "gpubox/@boss"},
              {"device": "gpubox", "address": "@w3", "role": "worker", "lead": "macbook/@home"},
              {"device": "gpubox", "address": "@w4", "role": "worker", "lead": None}]
    bus.attach_join_leads(rows, remote, leads, tmp_path / "bus.db")
    # Only a verified row with a live lead takes a drop; a value from the SSH host itself never counts.
    assert [r["bus"].get("join_lead") for r in rows[:-1]] == [
        "gpubox/@boss", "gpubox/@boss", "gpubox/@boss", "home", None, None, None]
    assert [s.get("join_lead") for s in remote] == ["gpubox/@boss", "gpubox/@boss", "home", None]


_DROP = {"action": "bus_drop", "session": "S1", "agent": "codex", "agent_session": "t-1"}
_DROP_NODE = {**_DROP, "node": "w1", "role": "worker", "current_lead": ""}
_TO_BOSS = {"lead": "boss", "lead_agent": "claude", "lead_native_id": "c-9"}
_TO_S2 = {"target_session": "S2", "target_agent": "claude", "target_agent_session": "c-2"}


def test_plan_drop():
    rec = {"agent": "codex", "agent_session": "t-1", "cwd": "/tmp"}
    other = {"agent": "claude", "agent_session": "c-2", "cwd": "/tmp"}

    plan, err = bus.plan_drop({**_DROP, **_TO_BOSS}, rec)
    assert err is None and plan == {"lead": "boss", "promote": None, "join": {"action": "bus_join", "session": "S1"}}
    plan, _ = bus.plan_drop({**_DROP_NODE, "lead": "gpubox/@boss"}, rec)
    assert plan["lead"] == "gpubox/@boss"
    assert plan["join"] == {"action": "bus_move", "node": "w1", "agent": "codex", "native_id": "t-1"}
    plan, _ = bus.plan_drop({**_DROP_NODE, "role": "orchestrator", **_TO_BOSS}, rec)
    assert plan["join"]["action"] == "bus_role" and plan["join"]["role"] == "worker"

    # A target with no team: an unjoined session registers as a lead, an unassigned worker changes its role.
    plan, _ = bus.plan_drop({**_DROP, **_TO_S2}, rec, other)
    assert plan["lead"] is None and plan["promote"] == {"action": "bus_lead", "session": "S2"}
    plan, _ = bus.plan_drop({**_DROP, **_TO_S2, "target_node": "w2"}, rec, other)
    assert plan["promote"] == {"action": "bus_role", "role": "orchestrator", "node": "w2", "agent": "claude",
                               "native_id": "c-2"}

    for req, r, t in (
        ({**_DROP, "lead": "--bad"}, rec, None),
        ({**_DROP, "lead": "none"}, rec, None),
        ({**_DROP, "lead": "boss"}, rec, None),                      # a local lead that nothing identifies
        ({**_DROP_NODE, **_TO_BOSS, "lead": "w1"}, rec, None),       # its own team
        ({**_DROP, **_TO_BOSS}, other, None),                        # another agent runs in the tab now
        ({**_DROP, **_TO_BOSS}, None, None),                         # the tab is closed
        (_DROP, rec, None),
        ({**_DROP, **_TO_S2, "target_session": "S1"}, rec, rec),
        ({**_DROP, **_TO_S2}, rec, None),
    ):
        plan, err = bus.plan_drop(req, r, t)
        assert plan is None and err, req


def test_plan_drop_needs_the_conversation_that_the_row_showed():
    rec = {"agent": "codex", "agent_session": "t-1"}
    new = {"agent": "codex", "agent_session": "t-NEW"}  # same tab, same agent, another conversation
    other = {"agent": "claude", "agent_session": "c-2"}
    for req, r, t in (
        ({**_DROP, **_TO_BOSS}, new, None),
        ({**_DROP_NODE, **_TO_BOSS}, new, None),  # the node of the tab's previous conversation
        ({**_DROP, "agent_session": "", **_TO_BOSS}, rec, None),
        ({**_DROP, **_TO_S2}, rec, {**other, "agent_session": "c-NEW"}),
        ({**_DROP, **_TO_S2, "target_node": "w2"}, rec, {**other, "agent_session": "c-NEW"}),
    ):
        plan, err = bus.plan_drop(req, r, t)
        assert plan is None and err, req


class _DropBench:
    """The daemon's row drop with a real bus.db and state files; only the bus commands are fakes."""

    def __init__(self, tmp_path, monkeypatch, nodes=()):
        self.db = tmp_path / "bus" / "bus.db"
        self.db.parent.mkdir()
        _make_bus_db(self.db, nodes=nodes)
        monkeypatch.setenv("AGENT_BUS_DIR", str(self.db.parent))
        monkeypatch.setattr(daemon, "REQUEST_DIR", tmp_path / "requests")
        monkeypatch.setattr(daemon.states, "HOME", tmp_path)
        monkeypatch.setattr(daemon, "notify", lambda title, text: self.notes.append(text))
        monkeypatch.setattr(daemon.states, "read_state", lambda sid: self.recs.get(sid))
        monkeypatch.setattr(bus, "register_session", self._register)
        monkeypatch.setattr(bus, "run_action", self._action)
        (tmp_path / "requests").mkdir()
        self.dir = tmp_path / "requests"
        self.calls, self.notes, self.notice = [], [], [None]
        self.after = {}  # call index -> what happens right after that bus command
        self.fail = {}   # call index -> its error
        self.recs = {"S1": {"agent": "codex", "agent_session": "t-1", "cwd": "/tmp", "state": "idle"},
                     "S2": {"agent": "claude", "agent_session": "c-2", "cwd": "/tmp", "state": "idle"}}
        bench = self

        class App:
            buried_sessions = []

            def get_session_by_id(self, sid):
                return object() if sid in bench.recs else None

        self.term = ITerm2Backend(App())

    def sql(self, *args):
        con = sqlite3.connect(self.db)
        with con:
            con.execute(*args)
        con.close()
        bus.clear_cache()

    def _called(self, *call):
        i = len(self.calls)
        self.calls.append(call)
        return self.fail.get(i), self.after.get(i)

    def _register(self, req, rec):
        err, then = self._called(req["action"], req["session"], req.get("lead"))
        if err:
            return False, "", err
        if req["action"] == "bus_lead":
            self.sql("INSERT INTO nodes (name, kind, native_id, role) VALUES ('app', ?, ?, 'orchestrator')",
                     (rec["agent"], rec["agent_session"]))
        if then:
            then()
        return True, "", "@app"

    def _action(self, req):
        err, then = self._called(req["action"], req["node"], req.get("role"), req.get("lead"))
        if err:
            return False, err
        if req.get("role") == "orchestrator":
            self.sql("UPDATE nodes SET role='orchestrator' WHERE name=?", (req["node"],))
        if then:
            then()
        return True, ""

    def run(self, *reqs, tasks=None):
        import asyncio

        for i, req in enumerate(reqs):
            (self.dir / f"{i}.json").write_text(json.dumps(req))

        async def go():
            await daemon.handle_requests(self.term, {}, {}, recs=self.recs, bus_notice=self.notice, bus_tasks=tasks)
            if tasks:
                await asyncio.gather(*tasks)

        asyncio.run(go())
        assert not daemon._drop_busy
        return self.calls


_BOSS = {"name": "boss", "kind": "claude", "native_id": "c-9", "role": "orchestrator"}
_W1 = {"name": "w1", "kind": "codex", "native_id": "t-1", "role": "worker"}
_W2 = {"name": "w2", "kind": "claude", "native_id": "c-2", "role": "worker"}


def test_daemon_drop_on_a_team_row(tmp_path, monkeypatch):
    b = _DropBench(tmp_path, monkeypatch, [_BOSS, _W1])
    assert b.run({**_DROP_NODE, **_TO_BOSS}) == [("bus_move", "w1", None, "boss")]
    assert b.notice[0]["ok"] and b.notice[0]["text"] == "@w1 joined @boss"


def test_daemon_drop_makes_the_target_a_lead_first(tmp_path, monkeypatch):
    b = _DropBench(tmp_path, monkeypatch)
    assert b.run({**_DROP, **_TO_S2}) == [("bus_lead", "S2", None), ("bus_join", "S1", "app")]
    assert b.notice[0]["ok"]


def test_daemon_drop_promotes_an_unassigned_worker(tmp_path, monkeypatch):
    b = _DropBench(tmp_path, monkeypatch, [_W2])
    assert b.run({**_DROP, **_TO_S2, "target_node": "w2"}) == [
        ("bus_role", "w2", "orchestrator", None), ("bus_join", "S1", "w2")]


def test_daemon_drop_stops_when_the_target_is_no_lead(tmp_path, monkeypatch):
    b = _DropBench(tmp_path, monkeypatch)
    b.fail[0] = "Claude session socket not found"
    assert b.run({**_DROP, **_TO_S2}) == [("bus_lead", "S2", None)]
    assert not b.notice[0]["ok"] and b.notice[0]["text"] == "Claude session socket not found"


def test_daemon_drop_refuses_a_lead_name_of_another_session(tmp_path, monkeypatch):
    b = _DropBench(tmp_path, monkeypatch, [{**_BOSS, "native_id": "c-OTHER"}, _W1])
    assert b.run({**_DROP_NODE, **_TO_BOSS}) == []
    assert "@boss now belongs to another session" in b.notice[0]["text"]


def test_daemon_drop_checks_the_source_before_the_target_becomes_a_lead(tmp_path, monkeypatch):
    # The panel showed @w1 with no lead; since then it was renamed, or it got a lead, or it left the bus.
    for i, nodes in enumerate(([{**_W1, "name": "renamed"}], [_BOSS, {**_W1, "lead": "boss"}], [])):
        d = tmp_path / str(i)
        d.mkdir()
        b = _DropBench(d, monkeypatch, nodes)
        assert b.run({**_DROP_NODE, **_TO_S2}) == []
        assert not b.notice[0]["ok"] and "is now a lead" not in b.notice[0]["text"]


def test_daemon_drop_checks_the_source_again_before_the_join(tmp_path, monkeypatch):
    # While the target became a lead: another conversation in the tab, a closed tab, a join by hand.
    changes = (lambda b: b.recs["S1"].update(agent_session="t-NEW"), lambda b: b.recs.pop("S1"),
               lambda b: b.sql("INSERT INTO nodes (name, kind, native_id, role) VALUES ('w1', 'codex', 't-1', 'worker')"))
    for i, change in enumerate(changes):
        d = tmp_path / str(i)
        d.mkdir()
        b = _DropBench(d, monkeypatch)
        b.after[0] = lambda b=b, change=change: change(b)
        assert b.run({**_DROP, **_TO_S2}) == [("bus_lead", "S2", None)]
        assert not b.notice[0]["ok"] and b.notice[0]["text"].startswith("@app is now a lead, but")


def test_daemon_drop_reports_a_target_that_became_a_lead_for_nothing(tmp_path, monkeypatch):
    for i, (nodes, req) in enumerate((([], _DROP), ([_W1], _DROP_NODE))):  # both ways to join
        d = tmp_path / str(i)
        d.mkdir()
        b = _DropBench(d, monkeypatch, nodes)
        b.fail[1] = "bus is locked"
        assert len(b.run({**req, **_TO_S2})) == 2
        assert not b.notice[0]["ok"] and b.notes[-1] == b.notice[0]["text"]
        assert b.notice[0]["text"] == "@app is now a lead, but the dragged session did not join: bus is locked"


def test_daemon_drop_refuses_a_second_drop_of_a_busy_session(tmp_path, monkeypatch):
    b = _DropBench(tmp_path, monkeypatch, [_BOSS])
    calls = b.run({**_DROP, **_TO_S2}, {**_DROP, **_TO_BOSS}, tasks=set())
    assert sorted(calls) == [("bus_join", "S1", "app"), ("bus_lead", "S2", None)]
    assert any("still joining a team" in n for n in b.notes)


def test_live_lead_bindings():
    assert bus.live_lead_bindings([_BOSS, _W1, {**_BOSS, "name": "old", "gone_at": 5.0},
                                   {**_BOSS, "name": "odd", "native_id": None}]) == {"boss": ["claude", "c-9"]}


def test_lead_of_session(tmp_path):
    db = tmp_path / "bus.db"
    _make_bus_db(db, nodes=[
        {"name": "boss", "kind": "claude", "native_id": "c1", "role": "orchestrator"},
        {"name": "old", "kind": "claude", "native_id": "c2", "role": "orchestrator", "gone_at": 5.0},
        {"name": "w1", "kind": "codex", "native_id": "x1", "role": "worker", "lead": "boss"},
    ])
    assert bus.lead_of_session("claude", "c1", bus.load_nodes(db)) == "boss"
    assert bus.lead_of_session("claude", "c2", bus.load_nodes(db)) is None
    assert bus.lead_of_session("codex", "x1", bus.load_nodes(db)) is None
