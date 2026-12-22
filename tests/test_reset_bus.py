"""Tests for tests/reset_bus.py manual bus reset helper."""
import importlib.util
import sqlite3
from pathlib import Path

SPEC = importlib.util.spec_from_file_location("reset_bus", Path(__file__).resolve().parent / "reset_bus.py")
reset_bus = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(reset_bus)

CONV_LEAD = "8117c13a-a5f7-4413-a863-b534e7c71f10"
CONV_OTHER = "0f688d5d-039d-4b6a-812d-68ec7cf7a509"


def _make_db(path: Path, nodes):
    con = sqlite3.connect(path)
    con.execute(
        "CREATE TABLE nodes (name TEXT PRIMARY KEY, kind TEXT, native_id TEXT, role TEXT, lead TEXT, "
        "label TEXT, term_slot TEXT, gone_at REAL, team_name TEXT)"
    )
    con.execute("CREATE TABLE tasks (id INTEGER PRIMARY KEY, creator TEXT, assignee TEXT, owner TEXT, state TEXT)")
    for n in nodes:
        con.execute(
            "INSERT INTO nodes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (n["name"], n["kind"], n.get("native_id"), n["role"], n.get("lead"), None, None, None, None),
        )
    con.commit()
    con.close()


def test_select_nodes_orders_workers_before_lead():
    nodes = [
        {"name": "lead-a", "kind": "agy", "native_id": CONV_LEAD, "role": "orchestrator", "lead": None},
        {"name": "w-codex", "kind": "codex", "native_id": "t-1", "role": "worker", "lead": "lead-a"},
        {"name": "w-claude", "kind": "claude", "native_id": "c-1", "role": "worker", "lead": "lead-a"},
        {"name": "other", "kind": "agy", "native_id": CONV_OTHER, "role": "orchestrator", "lead": None},
    ]
    selected, missing = reset_bus.select_nodes(nodes, teams=["@lead-a"], names=["@ghost"])
    assert [n["name"] for n in selected] == ["w-claude", "w-codex", "lead-a"]
    assert missing == ["node @ghost"]


def test_select_nodes_by_cwd_matches_panel_rows():
    nodes = [
        {"name": "a1", "kind": "agy", "native_id": CONV_LEAD, "role": "orchestrator", "lead": None},
        {"name": "b1", "kind": "codex", "native_id": "t-1", "role": "worker", "lead": None},
    ]
    panel_rows = [
        {"host": None, "cwd": "/Users/x/ai-skills", "name": "tab1", "bus": {"name": "a1"}},
        {"host": "gpubox", "cwd": "/data/ai-skills", "name": "far", "bus": {"name": "b1"}},  # remote ignored
    ]
    selected, missing = reset_bus.select_nodes(nodes, cwds=["ai-skills"], panel_rows=panel_rows)
    assert [n["name"] for n in selected] == ["a1"] and missing == []


def test_build_plan_handles_modes_and_agy_tokens(tmp_path):
    agy_dir = tmp_path / "agy"
    agy_dir.mkdir()
    tok = agy_dir / f"{CONV_LEAD}.env"
    tok.write_text("TOKEN=1\n")
    nodes = [
        {"name": "w1", "kind": "codex", "native_id": "t-1", "role": "worker", "lead": "lead-a"},
        {"name": "lead-a", "kind": "agy", "native_id": CONV_LEAD, "role": "orchestrator", "lead": None},
    ]
    cmds, tokens = reset_bus.build_plan(nodes, root=tmp_path, cli="/usr/local/bin/bus")
    assert cmds == [
        ("w1", ["/usr/local/bin/bus", "--as", "user:hover", "rm", "w1", "--cancel"]),
        ("lead-a", ["/usr/local/bin/bus", "--as", "user:hover", "rm", "lead-a", "--cancel"]),
    ]
    assert tokens == [tok]

    cmds_keep, tokens_keep = reset_bus.build_plan(nodes, mode="force", keep_agy_token=True, root=tmp_path, cli="bus")
    assert cmds_keep[0][1][-1] == "--force" and tokens_keep == []

    cmds_tok, tokens_tok = reset_bus.build_plan(nodes, agy_token_only=True, root=tmp_path, cli="bus")
    assert cmds_tok == [] and tokens_tok == [tok]

    # Rejects path traversal in conversation ID.
    assert reset_bus.agy_token_path("../../etc/passwd", root=tmp_path) is None


def test_cli_dry_run_vs_apply(tmp_path, monkeypatch, capsys):
    db = tmp_path / "bus.db"
    _make_db(db, [
        {"name": "lead-a", "kind": "agy", "native_id": CONV_LEAD, "role": "orchestrator", "lead": None},
        {"name": "w1", "kind": "codex", "native_id": "t-1", "role": "worker", "lead": "lead-a"},
    ])
    agy_dir = tmp_path / "agy"
    agy_dir.mkdir()
    tok = agy_dir / f"{CONV_LEAD}.env"
    tok.write_text("TOKEN=1\n")

    monkeypatch.setenv("AGENT_BUS_DIR", str(tmp_path))
    monkeypatch.setattr(reset_bus.states, "HOME", tmp_path / "hover")
    monkeypatch.setattr(reset_bus.bus, "bus_cli", lambda: "/fake/bus")

    ran = []

    class FakeRes:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(cmd, **kw):
        ran.append(cmd)
        return FakeRes()

    monkeypatch.setattr(reset_bus.subprocess, "run", fake_run)

    # Dry run changes nothing.
    assert reset_bus.main(["--team", "lead-a"]) == 0
    out = capsys.readouterr().out
    assert "Dry run" in out and ran == [] and tok.exists()

    # Apply executes bus rm (worker first, then lead) and deletes agy token.
    assert reset_bus.main(["--team", "lead-a", "--apply"]) == 0
    assert [c[4] for c in ran] == ["w1", "lead-a"]
    assert not tok.exists()
