"""Read agent-bus teams (nodes and open task counts) and run user bus actions for the hover panel.

Reads ~/.agent-bus/bus.db (or $AGENT_BUS_DIR/bus.db) in read-only SQLite mode so it never blocks
or modifies agent-bus. When agent-bus is not installed or bus.db is missing, everything is a no-op.
Tier 1 actions (rename, move, role, end, rm) shell out to `bus --as user:hover ...` so agent-bus
owns all validation, transactions, and agent notices.
"""
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import time
from pathlib import Path

FINAL_TASK_STATES = ("done", "failed", "cancelled", "orphaned")
NODE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
REMOTE_LEAD_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}/@[a-z0-9][a-z0-9_-]{0,31}$")
BUS_ACTIONS = ("bus_rename", "bus_move", "bus_role", "bus_end", "bus_rm", "bus_team")
BUS_REGISTER_ACTIONS = ("bus_lead", "bus_join")
BUS_AGENTS = ("claude", "codex", "agy")
MAX_TEAM_NAME_CHARS = 64
ACTION_TIMEOUT_S = 15.0


def _real_home() -> Path:
    real = os.environ.get("AGY_PROFILE_REAL_HOME")
    return Path(real) if real and Path(real).is_dir() else Path.home()


def bus_db_path() -> Path:
    return Path(os.environ.get("AGENT_BUS_DIR") or _real_home() / ".agent-bus") / "bus.db"


def bus_cli() -> str | None:
    """Locate the `bus` CLI binary, checking common tool paths for LaunchAgent sessions."""
    found = shutil.which("bus")
    if found:
        return found
    for candidate in (_real_home() / ".local/bin/bus", Path("/opt/homebrew/bin/bus"), Path("/usr/local/bin/bus")):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def bus_python(cli: str | None = None) -> str | None:
    """Locate the Python interpreter that runs the installed `bus` CLI (from its shebang)."""
    exe = cli if cli is not None else bus_cli()
    if not exe:
        return None
    try:
        with open(Path(exe).resolve(), "r", encoding="utf-8", errors="replace") as f:
            first = f.readline(512).strip()
    except OSError:
        return None
    if not first.startswith("#!"):
        return None
    parts = shlex.split(first[2:].strip())
    if not parts:
        return None
    if Path(parts[0]).name == "env" and len(parts) >= 2:
        cand = shutil.which(parts[1])
        return cand if cand and os.access(cand, os.X_OK) else None
    p = Path(parts[0])
    return str(p) if p.is_file() and os.access(p, os.X_OK) else None


def _stat_sig(path: Path):
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


_cache = {"path": None, "sig": None, "nodes": [], "remote": []}


def clear_cache():
    _cache["path"] = None
    _cache["sig"] = None
    _cache["nodes"] = []
    _cache["remote"] = []


def _read_settings(bus_root: Path) -> tuple[str, bool]:
    """Read only settings.device_id and settings.cross_device from config.json.

    Never reads relay.token, relay.age.key, or hub/*. Defaults to ("local", False).
    """
    cfg = bus_root / "config.json"
    try:
        data = json.loads(cfg.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "local", False
    settings = data.get("settings") if isinstance(data, dict) else None
    if not isinstance(settings, dict):
        return "local", False
    raw_dev = settings.get("device_id")
    device_id = raw_dev.strip() if isinstance(raw_dev, str) and raw_dev.strip() else "local"
    cross_device = settings.get("cross_device") is True
    return device_id, cross_device


def _local_addr(addr, device_id: str) -> str | None:
    """Normalize local @name or <local_device>/@name to @name; ignore other devices and non-nodes."""
    if not isinstance(addr, str) or not addr:
        return None
    if addr.startswith("@"):
        return addr if len(addr) > 1 else None
    prefix = f"{device_id}/@"
    if device_id and addr.startswith(prefix) and len(addr) > len(prefix):
        return "@" + addr[len(prefix):]
    return None


def _load_remote_table(con, local_device: str) -> list[dict]:
    """Read raw remote_sessions rows when the table exists (read-only)."""
    try:
        exists = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='remote_sessions'"
        ).fetchone()
        if exists is None:
            return []
        cols = {r["name"] for r in con.execute("PRAGMA table_info(remote_sessions)")}
        if not {"device", "address", "kind", "expires_at"} <= cols:
            return []
        sel = [
            "device", "address", "kind",
            "role" if "role" in cols else "'' AS role",
            "lead" if "lead" in cols else "NULL AS lead",
            "cwd" if "cwd" in cols else "NULL AS cwd",
            "state" if "state" in cols else "NULL AS state",
            "updated_at" if "updated_at" in cols else "0.0 AS updated_at",
            "expires_at",
        ]
        rows = con.execute(
            f"SELECT {', '.join(sel)} FROM remote_sessions"
            " ORDER BY device, CASE role WHEN 'orchestrator' THEN 0 ELSE 1 END, address"
        ).fetchall()
    except sqlite3.Error:
        return []
    out = []
    for r in rows:
        d = dict(r)
        if not d.get("device") or d["device"] == local_device or not d.get("address"):
            continue
        if not isinstance(d.get("expires_at"), (int, float)):
            continue
        out.append(d)
    return out


def load_snapshot(db_path: Path | None = None, now: float | None = None) -> tuple[list[dict], list[dict]]:
    """Read (nodes, live_remote_sessions) from bus.db in read-only mode.

    Cached by (bus.db, bus.db-wal, config.json) stat; expires_at is filtered on every call so
    expired remote_sessions disappear on time even if bus.db-wal has not changed.
    """
    raw = Path(db_path) if db_path is not None else bus_db_path()
    try:
        path = raw.resolve()
    except OSError:
        return [], []
    cfg_path = path.parent / "config.json"
    sig = (_stat_sig(path), _stat_sig(Path(f"{path}-wal")), _stat_sig(cfg_path))
    if sig[0] is None:
        return [], []
    ts = time.time() if now is None else float(now)
    if _cache["path"] == path and _cache["sig"] == sig:
        live_remote = [r for r in _cache["remote"] if r["expires_at"] >= ts]
        return _cache["nodes"], live_remote
    device_id, cross_device = _read_settings(path.parent)
    try:
        con = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=0.5)
        con.row_factory = sqlite3.Row
    except (sqlite3.Error, ValueError):
        return [], []
    try:
        cols = {r["name"] for r in con.execute("PRAGMA table_info(nodes)")}
        if not {"name", "kind", "native_id", "role", "lead"} <= cols:
            return [], []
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
        total, worker, created = _open_task_counts(con, device_id=device_id)
        remote_raw = _load_remote_table(con, device_id) if cross_device else []
    except sqlite3.Error:
        return [], []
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
    _cache["remote"] = remote_raw
    live_remote = [r for r in remote_raw if r["expires_at"] >= ts]
    return rows, live_remote


def load_nodes(db_path: Path | None = None) -> list[dict]:
    """All nodes in bus.db with their open task counts, cached by (bus.db, bus.db-wal, config.json) stat."""
    return load_snapshot(db_path)[0]


def load_remote_sessions(db_path: Path | None = None, now: float | None = None) -> list[dict]:
    """Live cross-device remote_sessions rows (empty when cross_device is off or table is absent)."""
    return load_snapshot(db_path, now=now)[1]


def panel_remote_sessions(remote_sessions: list[dict], far_rows: list[dict] = ()) -> list[dict]:
    """Project live remote_sessions for panel.json, skipping any already shown via SSH remote hosts."""
    if not remote_sessions:
        return []
    covered = set()
    for r in far_rows:
        host = r.get("host")
        b = r.get("bus")
        if host and isinstance(b, dict) and b.get("name"):
            dev = b.get("device")
            key_dev = dev if isinstance(dev, str) and dev and dev != "local" else host
            covered.add((key_dev, f"@{b['name']}"))
    out = []
    for s in remote_sessions:
        if (s["device"], s["address"]) in covered:
            continue
        out.append({
            "device": s["device"],
            "address": s["address"],
            "kind": s["kind"],
            "role": s.get("role") or "",
            "lead": s.get("lead") or None,
            "cwd": s.get("cwd") or "",
            "state": s.get("state") or "?",
            "updated_at": float(s.get("updated_at") or 0.0),
        })
    return out


def _open_task_counts(con, device_id: str = "local") -> tuple[dict[str, int], dict[str, int], dict[str, int]]:
    """(total, worker_only, created_only) open task counts per local @name address.

    Normalizes both `@name` and `<local_device>/@name` to `@name`; ignores `<other_device>/@name`.
    """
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
        cr = _local_addr(r["creator"], device_id)
        # Matches ops.open_tasks_naming(..., as_worker_only=True): assignee = a OR owner = a.
        worker_addrs = {a for raw in (r["assignee"], r["owner"]) if (a := _local_addr(raw, device_id))}
        all_addrs = set(worker_addrs)
        if cr:
            created[cr] = created.get(cr, 0) + 1
            all_addrs.add(cr)
        for a in worker_addrs:
            worker[a] = worker.get(a, 0) + 1
        for a in all_addrs:
            total[a] = total.get(a, 0) + 1
    return total, worker, created


def live_remote_leads(remote_sessions: list[dict]) -> list[str]:
    """Sorted cross-device orchestrator addresses (`<device>/@<name>`) from live remote_sessions."""
    found = set()
    for r in remote_sessions or ():
        if r.get("role") != "orchestrator":
            continue
        dev, addr = r.get("device"), r.get("address")
        if isinstance(dev, str) and isinstance(addr, str):
            cand = f"{dev}/{addr}"
            if REMOTE_LEAD_RE.fullmatch(cand):
                found.add(cand)
    return sorted(found)


def live_leads(nodes: list[dict], remote_sessions: list[dict] = ()) -> list[str]:
    """Sorted live orchestrator leads: local bare names first, followed by remote `<device>/@<name>`."""
    local = sorted({n["name"] for n in nodes if n.get("role") == "orchestrator"
                    and n.get("gone_at") is None and isinstance(n.get("name"), str) and n["name"]})
    return local + live_remote_leads(remote_sessions)


def live_team_names(nodes: list[dict]) -> dict[str, str]:
    """Mapping of live orchestrator bus name -> custom team_name (omitting default/empty)."""
    out: dict[str, str] = {}
    for n in nodes:
        if n.get("role") == "orchestrator" and n.get("gone_at") is None and isinstance(n.get("name"), str):
            raw = n.get("team_name")
            tn = raw.strip() if isinstance(raw, str) else ""
            if tn:
                out[n["name"]] = tn
    return out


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
    if isinstance(node.get("device"), str) and node["device"] and node["device"] != "local":
        entry["device"] = node["device"]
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


def _clean_lead(value) -> str | None:
    """Validate a lead target: bare local name (`@lead` -> `lead`) or remote `<device>/@<name>`."""
    if not isinstance(value, str):
        return None
    s = value.strip()
    if "/" in s:
        return s if REMOTE_LEAD_RE.fullmatch(s) else None
    return _clean_name(s)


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
        lead = "none" if raw_lead in (None, "", "none") else _clean_lead(raw_lead)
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
            lead = "none" if raw_lead in (None, "", "none") else _clean_lead(raw_lead)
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


_REGISTER_SCRIPT = """
import json, sys
from agent_bus import adapters, delivery, ops
from agent_bus.store import Bus, BusError

req = json.loads(sys.stdin.read())
kind, native_id = req["agent"], req["agent_session"]
cwd, term_slot = req.get("cwd") or None, req.get("term_slot") or None
action, name, lead = req["action"], req.get("name") or None, req.get("lead")

b = Bus()
try:
    existing = b.node_by_native(kind, native_id)
    if existing is not None:
        print(json.dumps({"ok": False, "error": f"session is already @{existing['name']} ({existing['role']})"}))
        raise SystemExit(0)
    if kind == "agy":
        tf = adapters.agy.agy_token_file(b.root, native_id)
        if not tf.is_file() or not adapters.agy.token_alive(adapters.agy.read_env_file(tf)):
            print(json.dumps({"ok": False, "code": "no_agy_token", "error": "agy token not captured yet"}))
            raise SystemExit(0)
    raw = [f"{kind}:{native_id}"]
    if kind == "claude":
        e = adapters.claude.entry_by_session(native_id)
        if e is None:
            print(json.dumps({"ok": False, "error": "Claude session socket not found"}))
            raise SystemExit(0)
        if e.get("name"):
            raw.insert(0, f"claude:{e['name']}")
        if not cwd and e.get("cwd"):
            cwd = e["cwd"]
    ident = {"kind": kind, "native_id": native_id, "cwd": cwd, "term_slot": term_slot,
             "raw": raw, "display": native_id}
    if action == "bus_lead":
        r = ops.lead(b, ident, name=name)
    else:
        r = ops.join(b, ident, name=name, lead=lead or "none")
    msg = f"agent-bus: you joined as {r['address']} (from agent-hover).\\n\\n{r['guide']}"
    m = delivery.send(b, "bus", r["address"], msg, cut=True)
    print(json.dumps({"ok": True, "address": r["address"], "delivered": m["state"] == "delivered",
                      "deliver_error": m.get("error")}))
except BusError as e:
    print(json.dumps({"ok": False, "error": str(e)}))
finally:
    b.close()
"""


def validate_register(req: dict, rec: dict | None) -> tuple[dict | None, str | None]:
    """Validate a bus_lead / bus_join request against the local tab's state record."""
    action = req.get("action")
    if action not in BUS_REGISTER_ACTIONS:
        return None, f"unknown bus register action: {action!r}"
    if not isinstance(rec, dict):
        return None, "tab state not found"
    agent = rec.get("agent")
    if agent not in BUS_AGENTS:
        return None, f"{agent or 'unknown'} tabs cannot join agent-bus"
    aid = rec.get("agent_session")
    if not isinstance(aid, str) or not aid.strip():
        return None, f"{agent} session ID not detected yet; try again in a few seconds"
    name = None
    if req.get("name"):
        name = _clean_name(req.get("name"))
        if not name:
            return None, "invalid bus name (use 1-32 of a-z, 0-9, -, _)"
    lead = None
    if action == "bus_join":
        raw_lead = req.get("lead")
        lead = "none" if raw_lead in (None, "", "none") else _clean_lead(raw_lead)
        if not lead:
            return None, "invalid lead name"
    sid = req.get("session") or ""
    payload = {
        "action": action,
        "agent": agent,
        "agent_session": aid.strip(),
        "cwd": rec.get("cwd") or "",
        "term_slot": f"iterm:{sid}" if sid else None,
        "name": name,
        "lead": lead,
    }
    return payload, None


def agy_join_prompt(payload: dict) -> str:
    """Prompt sent to an idle/done uncaptured agy tab so it captures its token and joins agent-bus."""
    parts = ["bus", "agy-capture", "&&", "bus"]
    if payload["action"] == "bus_lead":
        parts.append("lead")
        if payload.get("name"):
            parts.append(payload["name"])
    else:
        parts.append("join")
        if payload.get("name"):
            parts.append(payload["name"])
        parts += ["--lead", payload.get("lead") or "none"]
    cmd = " ".join(parts)
    return f"Run the shell command: {cmd} — then wait."


def register_session(req: dict, rec: dict | None, py: str | None = None) -> tuple[bool, str, str]:
    """Register an unjoined local session directly via the installed agent_bus package.

    Returns (ok, code, message). code is "" on success/error, or "no_agy_token" when an agy
    conversation needs `bus agy-capture` inside its own shell first.
    """
    payload, err = validate_register(req, rec)
    if err or not payload:
        return False, "", err or "invalid request"
    exe = py if py is not None else bus_python()
    if not exe:
        return False, "", "agent-bus CLI not found in PATH or ~/.local/bin"
    try:
        r = subprocess.run(
            [exe, "-c", _REGISTER_SCRIPT],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=ACTION_TIMEOUT_S,
        )
    except (OSError, subprocess.SubprocessError) as e:
        return False, "", str(e)[:200]
    out_text = (r.stdout or "").strip()
    if r.returncode != 0:
        msg = (r.stderr or out_text or f"agent-bus exited {r.returncode}").strip()
        return False, "", msg.splitlines()[-1][:200]
    try:
        data = json.loads(out_text.splitlines()[-1]) if out_text else {}
    except ValueError:
        return False, "", "unexpected response from agent-bus"
    if not data.get("ok"):
        return False, str(data.get("code") or ""), str(data.get("error") or "agent-bus join failed")[:200]
    clear_cache()
    addr = str(data.get("address") or "")
    if not data.get("delivered"):
        err_detail = str(data.get("deliver_error") or "guide message queued").strip()[:160]
        return True, "guide_undelivered", f"{addr}: {err_detail}" if addr else err_detail
    return True, "", addr

