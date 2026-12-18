"""Read agent-bus teams (nodes and open task counts) and run user bus actions for the hover panel.

Reads ~/.agent-bus/bus.db (or $AGENT_BUS_DIR/bus.db) in read-only SQLite mode so it never blocks
or modifies agent-bus. When agent-bus is not installed or bus.db is missing, everything is a no-op.
Tier 1 actions (rename, move, role, end, rm) shell out to `bus --as user:hover ...` so agent-bus
owns all validation, transactions, and agent notices.
"""
import os
import re
import shutil
import sqlite3
import subprocess
from pathlib import Path

FINAL_TASK_STATES = ("done", "failed", "cancelled", "orphaned")
NODE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
BUS_ACTIONS = ("bus_rename", "bus_move", "bus_role", "bus_end", "bus_rm", "bus_team")
MAX_TEAM_NAME_CHARS = 64
ACTION_TIMEOUT_S = 15.0


def bus_db_path() -> Path:
    return Path(os.environ.get("AGENT_BUS_DIR") or Path.home() / ".agent-bus") / "bus.db"


def bus_cli() -> str | None:
    """Locate the `bus` CLI binary, checking common tool paths for LaunchAgent sessions."""
    found = shutil.which("bus")
    if found:
        return found
    for candidate in (Path.home() / ".local/bin/bus", Path("/opt/homebrew/bin/bus"), Path("/usr/local/bin/bus")):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def _stat_sig(path: Path):
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


_cache = {"path": None, "sig": None, "nodes": []}


def clear_cache():
    _cache["path"] = None
    _cache["sig"] = None
    _cache["nodes"] = []


def load_nodes(db_path: Path | None = None) -> list[dict]:
    """All nodes in bus.db with their open task counts, cached by (bus.db, bus.db-wal) stat."""
    raw = Path(db_path) if db_path is not None else bus_db_path()
    try:
        path = raw.resolve()
    except OSError:
        return []
    sig = (_stat_sig(path), _stat_sig(Path(f"{path}-wal")))
    if sig[0] is None:
        return []
    if _cache["path"] == path and _cache["sig"] == sig:
        return _cache["nodes"]
    try:
        con = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=0.5)
        con.row_factory = sqlite3.Row
    except (sqlite3.Error, ValueError):
        return []
    try:
        cols = {r["name"] for r in con.execute("PRAGMA table_info(nodes)")}
        if not {"name", "kind", "native_id", "role", "lead"} <= cols:
            return []
        has_label = "label" in cols
        has_slot = "term_slot" in cols
        has_gone = "gone_at" in cols
        has_team_name = "team_name" in cols
        sel = ["name", "kind", "native_id", "role", "lead",
               "label" if has_label else "'' AS label",
               "term_slot" if has_slot else "NULL AS term_slot",
               "gone_at" if has_gone else "NULL AS gone_at",
               "team_name" if has_team_name else "NULL AS team_name"]
        rows = [dict(r) for r in con.execute(f"SELECT {', '.join(sel)} FROM nodes")]
        total, worker, created = _open_task_counts(con)
    except sqlite3.Error:
        return []
    finally:
        con.close()
    for n in rows:
        addr = f"@{n['name']}"
        n["tasks"] = total.get(addr, 0)
        n["worker_tasks"] = worker.get(addr, 0)
        n["created_tasks"] = created.get(addr, 0)
    _cache["path"] = path
    _cache["sig"] = sig
    _cache["nodes"] = rows
    return rows


def _open_task_counts(con) -> tuple[dict[str, int], dict[str, int], dict[str, int]]:
    """(total, worker_only, created_only) open task counts per @name address."""
    try:
        marks = ",".join("?" * len(FINAL_TASK_STATES))
        rows = con.execute(
            f"SELECT creator, assignee, owner FROM tasks WHERE state NOT IN ({marks})",
            FINAL_TASK_STATES,
        ).fetchall()
    except sqlite3.Error:
        return {}, {}, {}
    total: dict[str, int] = {}
    worker: dict[str, int] = {}
    created: dict[str, int] = {}
    for r in rows:
        cr = r["creator"]
        # Matches ops.open_tasks_naming(..., as_worker_only=True): assignee = a OR owner = a.
        worker_addrs = {a for a in (r["assignee"], r["owner"]) if a and a.startswith("@")}
        all_addrs = set(worker_addrs)
        if cr and cr.startswith("@"):
            created[cr] = created.get(cr, 0) + 1
            all_addrs.add(cr)
        for a in worker_addrs:
            worker[a] = worker.get(a, 0) + 1
        for a in all_addrs:
            total[a] = total.get(a, 0) + 1
    return total, worker, created


def live_leads(nodes: list[dict]) -> list[str]:
    """Sorted bus names of live orchestrator nodes (for the panel's Move / Convert submenus)."""
    return sorted({n["name"] for n in nodes if n.get("role") == "orchestrator"
                   and n.get("gone_at") is None and isinstance(n.get("name"), str) and n["name"]})


def match_rows(listed, recs, nodes, slot_for=None) -> dict[str, dict]:
    """Match panel sessions to agent-bus node info.

    Primary key: (agent, agent_session) == (node.kind, node.native_id).
    Fallback: (agent, slot_for(sid)) == (node.kind, node.term_slot) ONLY when the row has no
    agent_session yet, for live nodes whose slot is unique and not already matched by native_id.
    Defaults to local `iterm:<sid>`.
    """
    if not nodes:
        return {}
    slot_for = slot_for or (lambda sid: f"iterm:{sid}")
    by_native = {}
    slot_candidates: dict[tuple[str, str], list[dict]] = {}
    team_names: dict[str, str] = {}
    lead_bindings: dict[str, tuple[str, str]] = {}
    for n in nodes:
        kind, nid = n.get("kind"), n.get("native_id")
        if kind and nid:
            by_native[(kind, nid)] = n
        slot = n.get("term_slot")
        if kind and slot and n.get("gone_at") is None:
            slot_candidates.setdefault((kind, slot), []).append(n)
        if n.get("role") == "orchestrator" and isinstance(n.get("name"), str):
            raw_tn = n.get("team_name")
            tn = raw_tn.strip() if isinstance(raw_tn, str) else ""
            if tn:
                team_names[n["name"]] = tn
            if kind and nid:
                lead_bindings[n["name"]] = (kind, nid)
    by_slot = {k: v[0] for k, v in slot_candidates.items() if len(v) == 1}

    matched: dict[str, dict] = {}
    used_names: set[str] = set()
    for sid in listed:
        rec = recs[sid]
        agent, aid = rec.get("agent"), rec.get("agent_session")
        if agent and aid and (agent, aid) in by_native:
            node = by_native[(agent, aid)]
            matched[sid] = _bus_entry(node, team_names, lead_bindings)
            used_names.add(node["name"])
    for sid in listed:
        if sid in matched or recs[sid].get("agent_session"):
            continue
        agent = recs[sid].get("agent")
        slot = slot_for(sid) if agent else None
        node = by_slot.get((agent, slot)) if (agent and slot) else None
        if node and node["name"] not in used_names:
            matched[sid] = _bus_entry(node, team_names, lead_bindings)
            used_names.add(node["name"])
    return matched


def _bus_entry(node: dict, team_names: dict[str, str] | None = None,
               lead_bindings: dict[str, tuple[str, str]] | None = None) -> dict:
    role = node.get("role") or "worker"
    name = node["name"]
    lead = node.get("lead") or None
    team = name if role == "orchestrator" else lead
    entry = {"name": name, "role": role, "team": team, "lead": lead}
    if team:
        if team_names is not None:
            tn = team_names.get(team)
        elif role == "orchestrator" and isinstance(node.get("team_name"), str):
            tn = node["team_name"].strip() or None
        else:
            tn = None
        if tn:
            entry["team_name"] = tn
    if role == "worker" and lead and lead_bindings and lead in lead_bindings:
        entry["lead_kind"], entry["lead_native_id"] = lead_bindings[lead]
    if node.get("native_id"):
        entry["native_id"] = node["native_id"]
    if node.get("label"):
        entry["label"] = node["label"]
    if node.get("tasks"):
        entry["tasks"] = int(node["tasks"])
    if node.get("worker_tasks"):
        entry["worker_tasks"] = int(node["worker_tasks"])
    if node.get("created_tasks"):
        entry["created_tasks"] = int(node["created_tasks"])
    return entry


def group_rows(rows: list[dict]) -> list[dict]:
    """Place each multi-row agent-bus team together at its lead's tab-bar position.

    A team is rows sharing the same non-empty bus.team (scoped by host, if any). Only teams with
    2 or more visible rows are reordered. Inside each team, the orchestrator comes first, followed
    by its workers in their original tab-bar order. Modifies each teamed row's "order" in place
    and returns rows.
    """
    teams: dict[tuple[str | None, str], list[dict]] = {}
    for r in rows:
        bus = r.get("bus")
        if isinstance(bus, dict) and bus.get("team"):
            teams.setdefault((r.get("host"), bus["team"]), []).append(r)

    multi = [members for members in teams.values() if len(members) >= 2]
    if not multi:
        return rows

    def base_key(r):
        return (list(r.get("order") or []), r.get("name") or "", r.get("session") or "")

    # Find each team's anchor (orchestrator if present, else earliest member in tab-bar order).
    anchored = []
    for members in multi:
        lead = next((m for m in members if m["bus"].get("role") == "orchestrator"), None)
        anchor = lead if lead is not None else min(members, key=base_key)
        anchored.append((base_key(anchor), anchor, members))
    anchored.sort(key=lambda item: item[0])

    # Tie-break teams that happen to share an identical anchor_order (e.g. two user-buried leads
    # at [LOCAL_END, 0, 0]) so they never interleave.
    seen_anchor: dict[tuple, int] = {}
    for _, anchor, members in anchored:
        anchor_order = list(anchor.get("order") or [])
        ak = tuple(anchor_order)
        tie = seen_anchor.get(ak, 0)
        seen_anchor[ak] = tie + 1
        for m in members:
            if m["bus"].get("role") == "orchestrator":
                m["order"] = anchor_order + [tie, 0]
            else:
                m["order"] = anchor_order + [tie, 1] + list(m.get("order") or [])
    return rows


def _clean_name(value) -> str | None:
    if not isinstance(value, str):
        return None
    s = value.strip().lstrip("@")
    return s if NODE_RE.fullmatch(s) else None


def build_command(req: dict, cli: str | None = None) -> tuple[list[str] | None, str | None]:
    """Validate a panel bus_* request and build its `bus --as user:hover ...` argv.

    Returns (argv, None) on success, or (None, error_message) on invalid input or missing CLI.
    """
    action = req.get("action")
    if action not in BUS_ACTIONS:
        return None, f"unknown bus action: {action!r}"
    node = _clean_name(req.get("node"))
    if not node:
        return None, "invalid node name"
    exe = cli if cli is not None else bus_cli()
    if not exe:
        return None, "bus CLI not found in PATH or ~/.local/bin"
    base = [exe, "--as", "user:hover"]
    if action == "bus_rename":
        new_name = _clean_name(req.get("new_name"))
        if not new_name:
            return None, "invalid new name (use 1-32 of a-z, 0-9, -, _)"
        return base + ["rename", node, new_name], None
    if action == "bus_move":
        raw_lead = req.get("lead")
        lead = "none" if raw_lead in (None, "", "none") else _clean_name(raw_lead)
        if not lead:
            return None, "invalid lead name"
        return base + ["move", node, lead], None
    if action == "bus_role":
        role = req.get("role")
        if role not in ("orchestrator", "worker"):
            return None, f"invalid role: {role!r}"
        cmd = base + ["role", node, role]
        if role == "worker":
            raw_lead = req.get("lead")
            lead = "none" if raw_lead in (None, "", "none") else _clean_name(raw_lead)
            if not lead:
                return None, "invalid lead name"
            cmd += ["--lead", lead]
        return cmd, None
    if action == "bus_end":
        cmd = base + ["end", node]
        if req.get("cancel_open") is True:
            cmd.append("--cancel-open")
        return cmd, None
    if action == "bus_rm":
        mode = req.get("mode") or "normal"
        if mode not in ("normal", "cancel", "force"):
            return None, f"invalid remove mode: {mode!r}"
        cmd = base + ["rm", node]
        if mode == "cancel":
            cmd.append("--cancel")
        elif mode == "force":
            cmd.append("--force")
        return cmd, None
    if action == "bus_team":
        raw = req.get("team_name")
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            return base + ["team", node, "--clear"], None
        if not isinstance(raw, str):
            return None, "invalid team name"
        cleaned = raw.strip()
        if len(cleaned) > MAX_TEAM_NAME_CHARS or any(ord(c) < 32 or ord(c) == 127 for c in cleaned):
            return None, f"invalid team name (max {MAX_TEAM_NAME_CHARS} chars, no control chars)"
        if cleaned.startswith("-"):
            return base + ["team", "--", node, cleaned], None
        return base + ["team", node, cleaned], None
    return None, f"unhandled action: {action!r}"


def verify_binding(req: dict, db_path: Path | None = None) -> str | None:
    """When a request names expected (agent, native_id), verify the bus node still binds it."""
    expected_native = req.get("native_id")
    if not expected_native:
        return None
    node_name = _clean_name(req.get("node"))
    if not node_name:
        return "invalid node name"
    expected_agent = req.get("agent")
    clear_cache()
    node = next((n for n in load_nodes(db_path) if n.get("name") == node_name), None)
    if node is None:
        return f"@{node_name} is no longer on agent-bus"
    if node.get("native_id") != expected_native or (expected_agent and node.get("kind") != expected_agent):
        return f"@{node_name} now belongs to another session"
    return None


def run_action(req: dict, cli: str | None = None, db_path: Path | None = None) -> tuple[bool, str]:
    """Run one validated Tier 1 bus action. Returns (ok, error_or_empty)."""
    cmd, err = build_command(req, cli=cli)
    if err or not cmd:
        return False, err or "invalid request"
    bind_err = verify_binding(req, db_path=db_path)
    if bind_err:
        return False, bind_err
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=ACTION_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError) as e:
        return False, str(e)[:200]
    if r.returncode != 0:
        msg = (r.stderr or r.stdout or f"bus exited {r.returncode}").strip()
        return False, msg.splitlines()[0][:200]
    clear_cache()
    return True, ""
