import json
import sqlite3

from agent_hover import bus, daemon


def _make_bus_db(path, nodes=(), tasks=()):
    con = sqlite3.connect(path)
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(
        """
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
            gone_at REAL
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
    assert matched["S1"] == {"name": "lead", "role": "orchestrator", "team": "lead", "lead": None, "native_id": "c-1", "label": "boss", "tasks": 1}
    assert matched["S2"] == {"name": "w1", "role": "worker", "team": "lead", "lead": "lead", "native_id": "x-1"}
    assert "S3" not in matched
    assert matched["S4"] == {"name": "solo", "role": "worker", "team": None, "lead": None, "native_id": "a-1"}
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

    # Rejects flag injection / invalid names / bad modes.
    for bad in (
        {"action": "bus_rename", "node": "--force", "new_name": "ok"},
        {"action": "bus_rename", "node": "ok", "new_name": "BAD NAME"},
        {"action": "bus_move", "node": "w1", "lead": "--help"},
        {"action": "bus_role", "node": "w1", "role": "admin"},
        {"action": "bus_rm", "node": "w1", "mode": "nuke"},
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
    # Remote bus actions are ignored (remote hosts are read-only).
    (tmp_path / "requests" / "3.json").write_text(json.dumps({"action": "bus_rm", "session": "gpu:tmux-1-1", "node": "ok"}))
    asyncio.run(daemon.handle_requests(EmptyApp(), {}, {}))
    assert len(ran) == 1 and ran[0]["new_name"] == "n2"
    assert notices == [("agent-bus action failed", "name taken")]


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
        await daemon.handle_requests(EmptyApp(), {}, {}, bus_tasks=tasks)
        assert len(tasks) == 1 or started == ["w1"]
        if tasks:
            await asyncio.gather(*tasks)
        assert started == ["w1"] and len(tasks) == 0

    asyncio.run(go())

