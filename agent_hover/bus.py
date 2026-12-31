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
import sys
import time
import unicodedata
from pathlib import Path

from agent_hover import states

FINAL_TASK_STATES = ("done", "failed", "cancelled", "orphaned")
NODE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
REMOTE_LEAD_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}/@[a-z0-9][a-z0-9_-]{0,31}$")
WEZTERM_SID_RE = re.compile(r"^wz-(\d+)-(\d+)$")
BUS_ACTIONS = ("bus_rename", "bus_move", "bus_role", "bus_end", "bus_rm", "bus_team")


_validated_config_cache: tuple[Path, dict] | None = None


def set_validated_config(path: Path | None, config: dict | None) -> None:
    """Record the daemon's last validated `config.json` snapshot so malformed live edits keep prior bus settings."""
    global _validated_config_cache
    if path is None or not isinstance(config, dict):
        _validated_config_cache = None
    else:
        _validated_config_cache = (Path(path), dict(config))


def _effective_config(config: dict | None = None) -> dict:
    if config is not None:
        return config if isinstance(config, dict) else {}
    active_path = states.CONFIG_FILE if states.CONFIG_FILE != states._ORIG_CONFIG_FILE else (states.HOME / "config.json")
    cached = _validated_config_cache
    if cached is not None and cached[0] == active_path:
        return cached[1]
    return states.load_config()


def is_enabled(config: dict | None = None) -> bool:
    """True unless `config.json` explicitly disables `agent-bus` (`"bus": false` or `{"enabled": false}`).

    Enabled by default: when `agent-bus` is absent or `bus.db` does not exist, all reads stay no-ops.
    """
    cfg = _effective_config(config)
    if not isinstance(cfg, dict) or "bus" not in cfg:
        return True
    val = cfg["bus"]
    if isinstance(val, bool):
        return val
    if isinstance(val, dict):
        return val.get("enabled", True) is not False
    return True


def herdr_metadata_enabled(config: dict | None = None) -> bool:
    """True when `agent-bus` integration is enabled and `pane.report_metadata` sync is not disabled."""
    cfg = _effective_config(config)
    if not is_enabled(cfg):
        return False
    val = cfg.get("bus") if isinstance(cfg, dict) else None
    if isinstance(val, dict):
        return val.get("herdr_metadata", True) is not False
    return True


def term_slot_for(sid: str | None) -> str | None:
    """agent-bus terminal slot for a local panel session ID (`herdr:<server_id>:<pane_id>`,
    `wezterm:<gui_pid>:<pane_id>`, or `iterm:<uuid>`)."""
    if not isinstance(sid, str) or not sid:
        return None
    hd = states.parse_herdr_sid(sid)
    if hd is not None:
        return f"herdr:{hd[0]}:{hd[1]}"
    m = WEZTERM_SID_RE.fullmatch(sid)
    if m:
        return f"wezterm:{m.group(1)}:{m.group(2)}"
    return f"iterm:{sid}"
BUS_REGISTER_ACTIONS = ("bus_lead", "bus_join")
BUS_DROP_ACTION = "bus_drop"
BUS_SEND_FILE_ACTION = "bus_send_file"
BUS_AGENTS = ("claude", "codex", "agy")
MAX_TEAM_NAME_CHARS = 64
MAX_SEND_FILES = 20
MAX_SEND_NOTE_CHARS = 3000
ACTION_TIMEOUT_S = 15.0
SEND_FILE_TIMEOUT_S = 60.0


def _real_home() -> Path:
    real = os.environ.get("AGY_PROFILE_REAL_HOME")
    return Path(real) if real and Path(real).is_dir() else Path.home()


def bus_db_path() -> Path:
    return Path(os.environ.get("AGENT_BUS_DIR") or _real_home() / ".agent-bus") / "bus.db"


def bus_root(db_path: Path | None = None) -> str:
    """The real path of the agent-bus folder that this process uses. The daemon puts it in panel.json, so a
    file send can refuse a panel whose environment names another bus."""
    return os.path.realpath((Path(db_path) if db_path is not None else bus_db_path()).parent)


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


# The optional BusInfo fields of the panel. Its decoder refuses the whole panel.json for one wrong type.
_BUS_INFO_TYPES = {"team": str, "team_name": str, "lead": str, "lead_kind": str, "lead_native_id": str,
                   "native_id": str, "session_verified": bool, "device": str, "label": str,
                   "tasks": int, "worker_tasks": int, "created_tasks": int}


def _clean_bus_info(raw) -> tuple[dict | None, bool]:
    """(a copy of a remote row's `bus` that the panel can decode, True when a field had a wrong type)."""
    if not isinstance(raw, dict) or not isinstance(raw.get("name"), str) or not raw["name"]:
        return None, True
    b, bad = dict(raw), False
    if not isinstance(b.get("role"), str):
        bad = b.get("role") is not None
        b["role"] = ""
    for k, want in _BUS_INFO_TYPES.items():
        v = b.get(k)
        if v is None:
            continue
        if not isinstance(v, want) or (want is int and (isinstance(v, bool) or abs(v) >= 2 ** 63)):
            del b[k]
            bad = True
    return b, bad


def attach_remote_presence(far_rows: list[dict], remote_sessions: list[dict],
                           host_devices: dict[str, set[str] | str] | None = None) -> None:
    """Attach exact local bus.db remote_sessions metadata onto matching SSH remote rows.

    Always copies each row's `bus` dict and clears stale `remote_presence` so cached SSH scan dicts
    are never mutated and expired presence disappears immediately. Removes fields that the panel cannot
    decode (the SSH data is from another host). A host can speak only for its authorized device ID(s)
    (`host.bus_device`, `host.configured_device`, or `host.name`). Rejects matches when kind, role,
    or normalized lead conflicts between the SSH row and local bus.db presence. Rejects every row of an
    address that more than one row claims: a Windows PC and its WSL can each have a bus with the PC's
    device name and the same node names, and the published session is then only one of them.
    """
    if not far_rows:
        return
    by_key = {(s["device"], s["address"]): s for s in (remote_sessions or ())
              if s.get("device") and s.get("address")}
    claims: dict[tuple[str, str], int] = {}
    for r in far_rows:
        ob = r.get("bus")
        if r.get("host") and isinstance(ob, dict) and isinstance(ob.get("name"), str) \
                and isinstance(ob.get("device"), str):
            claim = (ob["device"], f"@{ob['name']}")
            claims[claim] = claims.get(claim, 0) + 1
    for r in far_rows:
        host = r.get("host")
        orig_b = r.get("bus")
        if not host or orig_b is None:
            continue
        b, bad = _clean_bus_info(orig_b)
        r["bus"] = b
        if b is None:
            continue
        b.pop("remote_presence", None)
        b.pop("presence_conflict", None)
        if bad:
            b["presence_conflict"] = True
            continue
        if b.get("session_verified") is not True:
            b["presence_conflict"] = True
            continue
        dev = b.get("device")
        raw_allowed = host_devices.get(host) if isinstance(host_devices, dict) and host in host_devices else host
        allowed_devs = {raw_allowed} if isinstance(raw_allowed, str) else set(raw_allowed or ())
        if not dev or dev == "local" or dev not in allowed_devs or claims.get((dev, f"@{b['name']}"), 0) > 1:
            b["presence_conflict"] = True
            continue
        s = by_key.get((dev, f"@{b['name']}"))
        if s is None:
            b["presence_conflict"] = True
            continue
        row_kind = r.get("agent")
        if row_kind is None:
            row_kind = ""
        elif not isinstance(row_kind, str):
            b["presence_conflict"] = True
            continue
        pub_kind = s.get("kind") or ""
        if not isinstance(pub_kind, str) or (row_kind and pub_kind and row_kind != pub_kind):
            b["presence_conflict"] = True
            continue
        row_role = b.get("role")
        if row_role is None:
            row_role = ""
        elif not isinstance(row_role, str):
            b["presence_conflict"] = True
            continue
        pub_role = s.get("role") or ""
        if not isinstance(pub_role, str) or row_role != pub_role:
            b["presence_conflict"] = True
            continue
        raw_lead = b.get("lead")
        if raw_lead is None:
            raw_lead = ""
        elif not isinstance(raw_lead, str):
            b["presence_conflict"] = True
            continue
        norm_row_lead = (raw_lead if "/" in raw_lead else f"{dev}/@{raw_lead}") if raw_lead else ""
        pub_lead = s.get("lead") or ""
        if not isinstance(pub_lead, str):
            b["presence_conflict"] = True
            continue
        norm_pub_lead = (pub_lead if "/" in pub_lead else f"{dev}/@{pub_lead}") if pub_lead else ""
        if norm_row_lead != norm_pub_lead:
            b["presence_conflict"] = True
            continue
        b["remote_presence"] = {
            "kind": pub_kind,
            "role": pub_role,
            "lead": pub_lead,
            "cwd": s.get("cwd") or "",
        }


def panel_remote_sessions(remote_sessions: list[dict], far_rows: list[dict] = (),
                          device_file_drop: dict[str, bool] | None = None) -> list[dict]:
    """Project live remote_sessions for panel.json, skipping any already shown via SSH remote hosts."""
    if not remote_sessions:
        return []
    covered = set()
    for r in far_rows:
        host = r.get("host")
        b = r.get("bus")
        if host and isinstance(b, dict) and b.get("name") and not b.get("presence_conflict"):
            dev = b.get("device")
            key_dev = dev if isinstance(dev, str) and dev and dev != "local" else host
            covered.add((key_dev, f"@{b['name']}"))
    out = []
    for s in remote_sessions:
        if (s["device"], s["address"]) in covered:
            continue
        entry = {
            "device": s["device"],
            "address": s["address"],
            "kind": s["kind"],
            "role": s.get("role") or "",
            "lead": s.get("lead") or None,
            "cwd": s.get("cwd") or "",
            "state": s.get("state") or "?",
            "updated_at": float(s.get("updated_at") or 0.0),
        }
        if isinstance(device_file_drop, dict) and s["device"] in device_file_drop:
            entry["can_file_drop"] = bool(device_file_drop[s["device"]])
        out.append(entry)
    return out


def attach_join_leads(far_rows: list[dict], remote_rows: list[dict], leads: list[str],
                      db_path: Path | None = None) -> None:
    """Set `join_lead` on each remote row whose team a local session can join by a drop on that row.

    The value is a lead as `bus move` takes it: `<device>/@<name>`, or a bare name when a remote worker
    has a lead on this computer. No live lead: no `join_lead`, and the panel refuses the drop.
    """
    raw = Path(db_path) if db_path is not None else bus_db_path()
    local_device, _ = _read_settings(raw.parent)
    live = set(leads or ())

    def resolve(device, address, role, lead):
        if role == "orchestrator":
            full = f"{device}/{address}"
        elif role == "worker" and lead:
            full = lead if "/" in lead else f"{device}/@{lead.lstrip('@')}"
        else:
            return None
        own = f"{local_device}/@"
        found = full[len(own):] if full.startswith(own) else full
        return found if found in live else None

    for r in far_rows or ():
        b = r.get("bus")
        if not isinstance(b, dict):
            continue
        b.pop("join_lead", None)
        rp = b.get("remote_presence")
        if isinstance(rp, dict):
            lead = resolve(b.get("device"), f"@{b['name']}", rp.get("role"), rp.get("lead"))
            if lead:
                b["join_lead"] = lead
    for s in remote_rows or ():
        lead = resolve(s["device"], s["address"], s.get("role"), s.get("lead"))
        if lead:
            s["join_lead"] = lead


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


def live_lead_bindings(nodes: list[dict]) -> dict[str, list[str]]:
    """Live local orchestrator name -> [kind, native_id]: a row drop names the lead that the panel showed."""
    return {n["name"]: [n["kind"], n["native_id"]] for n in nodes
            if n.get("role") == "orchestrator" and n.get("gone_at") is None
            and all(isinstance(n.get(k), str) and n[k] for k in ("name", "kind", "native_id"))}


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
    slot_for = slot_for or term_slot_for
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
            matched[sid] = _bus_entry(node, team_names, lead_bindings, session_verified=True)
            used_names.add(node["name"])
    for sid in listed:
        if sid in matched or recs[sid].get("agent_session"):
            continue
        agent = recs[sid].get("agent")
        slot = slot_for(sid) if agent else None
        node = by_slot.get((agent, slot)) if (agent and slot) else None
        if node and node["name"] not in used_names:
            matched[sid] = _bus_entry(node, team_names, lead_bindings, session_verified=False)
            used_names.add(node["name"])
    return matched


def _bus_entry(node: dict, team_names: dict[str, str] | None = None,
               lead_bindings: dict[str, tuple[str, str]] | None = None,
               session_verified: bool = True) -> dict:
    role = node.get("role") or "worker"
    name = node["name"]
    lead = node.get("lead") or None
    team = name if role == "orchestrator" else lead
    entry = {"name": name, "role": role, "team": team, "lead": lead, "session_verified": bool(session_verified)}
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

    A team is rows sharing the same non-empty bus.team (scoped by host, if any, and by bus.scope: a
    Windows PC and its WSL can each have a bus). Only teams with 2 or more visible rows are reordered. Inside each team, the orchestrator comes first, followed
    by its workers in their original tab-bar order. Modifies each teamed row's "order" in place
    and returns rows.
    """
    teams: dict[tuple[str | None, str | None, str], list[dict]] = {}
    for r in rows:
        bus = r.get("bus")
        if isinstance(bus, dict) and bus.get("team"):
            teams.setdefault((r.get("host"), bus.get("scope"), bus["team"]), []).append(r)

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
    clear_cache()
    return node_error(req, load_nodes(db_path))


def node_error(req: dict, nodes: list[dict]) -> str | None:
    """Why the node of a request is not the session (agent, native_id) that it names, or None."""
    node_name, expected_native, expected_agent = _clean_name(req.get("node")), req.get("native_id"), req.get("agent")
    node = next((n for n in nodes if n.get("name") == node_name), None)
    if node is None:
        return f"@{node_name} is no longer on agent-bus"
    if node.get("native_id") != expected_native or (expected_agent and node.get("kind") != expected_agent):
        return f"@{node_name} now belongs to another session"
    return None


def run_action(req: dict, cli: str | None = None, db_path: Path | None = None) -> tuple[bool, str]:
    """Run one validated Tier 1 bus action. Returns (ok, error_or_empty)."""
    if not is_enabled():
        return False, "agent-bus integration is disabled in config.json"
    cmd, err = build_command(req, cli=cli)
    if err or not cmd:
        return False, err or "invalid request"
    bind_err = verify_binding(req, db_path=db_path)
    if not bind_err and req.get("lead_native_id") and "/" not in (req.get("lead") or ""):
        bind_err = verify_binding({"node": req.get("lead"), "agent": req.get("lead_agent"),
                                   "native_id": req["lead_native_id"]}, db_path=db_path)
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


REGISTER_SCRIPT = """
import asyncio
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
    if req.get("lead_session"):
        n = b.node(lead)
        why = ("another session" if n is None or [n["kind"], n["native_id"]] != req["lead_session"]
               else "not a live lead" if n["role"] != "orchestrator" or n["gone_at"] is not None else "")
        if why:
            print(json.dumps({"ok": False, "error": f"@{lead} is {why} now; try again"}))
            raise SystemExit(0)
    if kind == "agy":
        from pathlib import Path as _Path
        agy_mod = adapters.agy
        vals = None
        raw_dir = req.get("agy_dir")
        cli_dirs = [_Path(raw_dir)] if isinstance(raw_dir, str) and raw_dir and _Path(raw_dir).is_dir() else None
        if hasattr(agy_mod, "resolve_token"):
            vals = agy_mod.resolve_token(b.root, native_id, cli_dirs=cli_dirs) if cli_dirs else agy_mod.resolve_token(b.root, native_id)
            if not vals and cli_dirs:
                vals = agy_mod.resolve_token(b.root, native_id)
        if not vals and hasattr(agy_mod, "discover_daemon"):
            cand = agy_mod.discover_daemon(native_id, cli_dirs=cli_dirs) if cli_dirs else agy_mod.discover_daemon(native_id)
            if not cand and cli_dirs:
                cand = agy_mod.discover_daemon(native_id)
            if cand and agy_mod.token_alive(cand):
                vals = cand
        if not vals:
            tf = agy_mod.agy_token_file(b.root, native_id)
            if tf.is_file():
                cand = agy_mod.read_env_file(tf)
                if agy_mod.token_alive(cand):
                    vals = cand
        if not vals:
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
        "term_slot": term_slot_for(sid) if sid else None,
        "name": name,
        "lead": lead,
    }
    if agent == "agy" and isinstance(rec.get("agy_dir"), str) and rec["agy_dir"]:
        payload["agy_dir"] = rec["agy_dir"]
    boss = [req.get("lead_agent"), req.get("lead_native_id")]
    if lead and lead != "none" and "/" not in lead and all(isinstance(x, str) and x for x in boss):
        payload["lead_session"] = boss  # the lead must still be this session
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
    if not is_enabled():
        return False, "", "agent-bus integration is disabled in config.json"
    payload, err = validate_register(req, rec)
    if err or not payload:
        return False, "", err or "invalid request"
    exe = py if py is not None else bus_python()
    if not exe:
        return False, "", "agent-bus CLI not found in PATH or ~/.local/bin"
    try:
        r = subprocess.run(
            [exe, "-c", REGISTER_SCRIPT],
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
    clear_cache()
    return parse_register(out_text)


def parse_register(out_text: str) -> tuple[bool, str, str]:
    """The (ok, code, message) of register_session from the output of REGISTER_SCRIPT."""
    try:
        data = json.loads(out_text.splitlines()[-1]) if out_text else {}
    except ValueError:
        return False, "", "unexpected response from agent-bus"
    if not data.get("ok"):
        return False, str(data.get("code") or ""), str(data.get("error") or "agent-bus join failed")[:200]
    addr = str(data.get("address") or "")
    if not data.get("delivered"):
        err_detail = str(data.get("deliver_error") or "guide message queued").strip()[:160]
        return True, "guide_undelivered", f"{addr}: {err_detail}" if addr else err_detail
    return True, "", addr


def plan_drop(req: dict, rec: dict | None, target_rec: dict | None = None) -> tuple[dict | None, str | None]:
    """The steps of a row drop in the panel: the dragged session becomes a worker of the target's lead.

    Returns ({"lead", "promote", "join"}, None) or (None, error). `lead` is the lead that exists already;
    when it is None, `promote` is the request that first makes the target session a lead. `join` is the
    request for the dragged session, without its lead. rec and target_rec are the states of the two tabs
    now: each must still have the conversation (agent, agent_session) that the panel showed.
    """
    def session_request(prefix, sid, state, joined, fresh):
        """The request for a session that is on the bus (joined) or not yet (fresh)."""
        agent, native = req.get(f"{prefix}agent"), req.get(f"{prefix}agent_session")
        if not isinstance(native, str) or not native:
            return None, "session ID not detected yet; try again in a few seconds"
        if not isinstance(state, dict):
            return None, "that session is gone, or its device did not answer"
        if (state.get("agent"), state.get("agent_session")) != (agent, native):
            return None, "another session runs in that tab now; try again"
        if req.get(f"{prefix}node"):
            node = _clean_name(req.get(f"{prefix}node"))
            if not node:
                return None, "invalid node name"
            return {**joined, "node": node, "agent": agent, "native_id": native}, None
        out = {**fresh, "session": sid}
        _, err = validate_register(out, state)
        return (None, err) if err else (out, None)

    sid, target = req.get("session"), req.get("target_session")
    if not isinstance(sid, str) or not sid:
        return None, "invalid session in the drop"
    was_lead = req.get("role") == "orchestrator"
    join, err = session_request(
        "", sid, rec, {"action": "bus_role", "role": "worker"} if was_lead else {"action": "bus_move"},
        {"action": "bus_join"})
    if err:
        return None, err
    if req.get("lead") is not None:
        lead = _clean_lead(req.get("lead"))
        if not lead or lead == "none":
            return None, "invalid lead name"
        # A bare lead is on this Mac, or on lead_host. A node of another device can have the same name.
        if "/" not in lead and lead == join.get("node") and (":" not in sid or req.get("lead_host")):
            return None, f"@{lead} cannot join its own team"
        if "/" not in lead and not all(isinstance(req.get(k), str) and req[k] for k in ("lead_agent", "lead_native_id")):
            return None, f"cannot verify the lead @{lead}"
        return {"lead": lead, "promote": None, "join": join}, None
    if not isinstance(target, str) or not target or target == sid:
        return None, "invalid target session in the drop"
    promote, err = session_request("target_", target, target_rec, {"action": "bus_role", "role": "orchestrator"},
                                   {"action": "bus_lead"})
    if err:
        return None, f"cannot make the target a lead: {err}"
    return {"lead": None, "promote": promote, "join": join}, None


def verify_drop(req: dict, db_path: Path | None = None, nodes: list[dict] | None = None) -> str | None:
    """Why a row drop does not match agent-bus any more, or None. The dragged session must have the node,
    role and lead that the panel showed (or no node), and a local lead must still be the same session.
    Checked before the first change and again just before the join: the target can take a minute.
    nodes: the nodes of the dragged session's own device, when it is not this Mac."""
    clear_cache()
    nodes = load_nodes(db_path) if nodes is None else nodes
    me = next((n for n in nodes if (n.get("kind"), n.get("native_id")) == (req.get("agent"), req.get("agent_session"))),
              None)
    shown = (_clean_name(req.get("node")), req.get("role"), req.get("current_lead") or None) if req.get("node") else None
    if (me and (me["name"], me.get("role"), me.get("lead") or None)) != shown:
        return "the dragged session changed on agent-bus; try again"
    lead = _clean_lead(req.get("lead"))
    if lead and "/" not in lead:  # a lead on another device: daemon._lead_error
        return lead_error(lead, req, nodes if req.get("lead_host") else load_nodes(db_path))
    return None


def verify_target(req: dict, nodes: list[dict]) -> str | None:
    """Why the target of a row drop must not become a lead, or None: on its device's agent-bus, it must still
    have the node that the panel showed (or none), and no team."""
    me = next((n for n in nodes if (n.get("kind"), n.get("native_id"))
               == (req.get("target_agent"), req.get("target_agent_session"))), None)
    if (me and me["name"]) != (_clean_name(req.get("target_node")) if req.get("target_node") else None):
        return "the target session changed on agent-bus; try again"
    if me and (me.get("role") == "orchestrator" or me.get("lead")):
        return "the target session has a team now; try again"
    return None


def device_settings() -> tuple[str, bool]:
    """(agent-bus device name, cross-device mode on) of this Mac."""
    return _read_settings(bus_db_path().parent)


def knows_lead(lead: str) -> bool:
    """Does agent-bus on this Mac know this live lead of another device (`<device>/@<name>`)?"""
    clear_cache()
    return lead in live_remote_leads(load_snapshot()[1])


def lead_ids(name: str, nodes: list[dict]) -> dict:
    """The session of a live lead, as the fields of a request, or {}."""
    n = next((n for n in nodes if n.get("name") == name and n.get("role") == "orchestrator"
              and n.get("gone_at") is None), None)
    return {"lead_agent": n.get("kind"), "lead_native_id": n.get("native_id")} if n else {}


def lead_error(name: str, req: dict, nodes: list[dict]) -> str | None:
    """Why this name is not the live lead that the request means (lead_agent, lead_native_id), or None."""
    ids = (req.get("lead_agent"), req.get("lead_native_id"))
    if not all(isinstance(x, str) and x for x in ids):
        return f"cannot verify the lead @{name}"
    n = next((n for n in nodes if n.get("name") == name), None)
    if n is None or (n.get("kind"), n.get("native_id")) != ids:
        return f"@{name} now belongs to another session; try again"
    if n.get("role") != "orchestrator" or n.get("gone_at") is not None:
        return f"@{name} is not a live lead now; try again"
    return None


def lead_of_session(agent: str, native_id: str, nodes: list[dict]) -> str | None:
    """The node name of this session when it is a live lead, else None."""
    return next((n["name"] for n in nodes if n.get("kind") == agent and n.get("native_id") == native_id
                 and n.get("role") == "orchestrator" and n.get("gone_at") is None), None)


_SEND_FILE_SCRIPT = """
import inspect, json, os, sys, unicodedata
from pathlib import Path
try:
    from agent_bus import delivery, files, ops
    from agent_bus.store import Bus, BusError
except ImportError as e:  # nothing was sent
    print(json.dumps({"ok": False, "error": f"installed agent-bus is too old for file sends; upgrade agent-bus ({e})"}))
    sys.exit(0)

req = json.loads(sys.stdin.read())
to = req["to"]
raw_paths = req["paths"]
approved_raw = req.get("approved_real")
approved_ids_raw = req.get("approved_ids")
exp_agent = req.get("expected_agent")
exp_native = req.get("expected_native_id")
exp_remote = req.get("expected_remote")
note = (req.get("note") or "").strip()
cwd = os.getcwd()
anchored = [os.path.expanduser(p) if os.path.isabs(os.path.expanduser(p)) else os.path.join(cwd, os.path.expanduser(p))
            for p in raw_paths]
default_note = "I send you a file." if len(anchored) == 1 else f"I send you {len(anchored)} files."
text = note or default_note

bus_root_raw = req.get("bus_root")
exp_root = req.get("expected_bus_root")
if not bus_root_raw or not exp_root or os.path.realpath(bus_root_raw) != exp_root:  # before Bus() makes a bus there
    print(json.dumps({"ok": False, "error": "this agent-bus folder is not the one that the agent-hover daemon shows"}))
    sys.exit(0)
b = Bus(root=Path(exp_root))
sending = False
try:
    if not hasattr(delivery, "in_agent_shell"):
        raise BusError("installed agent-bus is too old for GUI file sends (missing in_agent_shell); upgrade agent-bus")
    if delivery.in_agent_shell():
        raise BusError("GUI file send cannot be run from an agent shell")
    if "/" in to:
        target_dev = to.split("/", 1)[0]
        if target_dev == b.settings.device_id:
            raise BusError(f"refusing remote target {to!r}: device matches local device {b.settings.device_id!r}")
    out_params = inspect.signature(files.Outgoing).parameters
    send_params = inspect.signature(ops.send_message).parameters
    if not isinstance(approved_raw, list) or len(approved_raw) != len(anchored):
        raise BusError("missing or mismatched approved_real file list")
    if "approved_real" not in out_params:
        raise BusError("installed agent-bus is too old for GUI-confirmed file sends; upgrade agent-bus")
    if not isinstance(approved_ids_raw, list) or len(approved_ids_raw) != len(anchored):
        raise BusError("missing or mismatched approved_ids file identity list")
    if not all(isinstance(item, list) and len(item) == 5 for item in approved_ids_raw):
        raise BusError("approved_ids entries must include all 5 file identity fields")
    if "approved_ids" not in out_params:
        raise BusError("installed agent-bus is too old for file identity verification; upgrade agent-bus")
    expected_list = [Path(p) for p in approved_raw]
    def _same_approved(real_p, exp_p):
        if real_p == exp_p:
            return True
        if unicodedata.normalize("NFC", str(real_p)).casefold() != unicodedata.normalize("NFC", str(exp_p)).casefold():
            return False
        try:
            return os.path.samefile(real_p, exp_p)
        except OSError:
            return False
    confirm = lambda real, _to: any(_same_approved(real, exp) for exp in expected_list)
    expected_ids = [tuple(int(v) for v in item) for item in approved_ids_raw]
    outgoing = files.Outgoing(
        anchored, None,
        confirm_outside=confirm,
        use_caller_cwd=False,
        approved_real=expected_list,
        approved_ids=expected_ids,
    )
    send_kwargs = {"paths": outgoing}
    if "/" in to:
        if (not isinstance(exp_remote, dict)
                or not all(k in exp_remote and isinstance(exp_remote[k], str) for k in ("kind", "role", "lead", "cwd"))
                or not exp_remote["kind"] or not exp_remote["role"]):
            raise BusError("missing or incomplete expected_remote recipient verification")
        if "expected_remote" not in send_params:
            raise BusError("installed agent-bus is too old for verified remote file sends; upgrade agent-bus")
        send_kwargs["expected_remote"] = exp_remote
    else:
        if not exp_agent or not exp_native:
            raise BusError("missing expected local session binding")
        if "expected_binding" not in send_params:
            raise BusError("installed agent-bus is too old for verified local file sends; upgrade agent-bus")
        send_kwargs["expected_binding"] = (exp_agent, exp_native)
    sending = True
    r = ops.send_message(b, "user:hover", to, text, **send_kwargs)
    sent = r.get("files") or []
    names = [str(f.get("name") or "") for f in sent]
    print(json.dumps({
        "ok": True,
        "to": to,
        "names": names,
        "count": len(sent),
        "state": r.get("state"),
        "error": r.get("error"),
    }))
except BusError as e:
    print(json.dumps({"ok": False, "error": str(e)}))
except OSError as e:
    if sending:
        print(json.dumps({"ok": False, "uncertain": True, "error": str(e)}))
    else:
        print(json.dumps({"ok": False, "error": str(e)}))
finally:
    b.close()
"""


def _clean_target(value) -> str | None:
    """Validate a file-send target: local `@name` or remote `<device>/@<name>`."""
    if not isinstance(value, str):
        return None
    s = value.strip()
    if "/" in s:
        return s if REMOTE_LEAD_RE.fullmatch(s) else None
    if s.startswith("@"):
        name = _clean_name(s)
        return f"@{name}" if name else None
    return None


def validate_send_files(req: dict) -> tuple[dict | None, str | None]:
    """Validate a panel bus_send_file request."""
    if req.get("action") != BUS_SEND_FILE_ACTION:
        return None, f"unknown action: {req.get('action')!r}"
    to = _clean_target(req.get("to"))
    if not to:
        return None, "invalid agent-bus target address"
    raw_paths = req.get("paths")
    if not isinstance(raw_paths, list) or not raw_paths:
        return None, "no files to send"
    if len(raw_paths) > MAX_SEND_FILES:
        return None, f"too many files ({len(raw_paths)} > {MAX_SEND_FILES}): send an archive"
    paths: list[str] = []
    for p in raw_paths:
        if not isinstance(p, str) or not p.strip():
            return None, "invalid file path"
        paths.append(p)
    raw_approved = req.get("approved_real")
    if not isinstance(raw_approved, list) or len(raw_approved) != len(paths):
        return None, "missing or invalid approved_real path list"
    approved_real: list[str] = []
    for p in raw_approved:
        if not isinstance(p, str) or not os.path.isabs(p):
            return None, "approved_real entries must be absolute paths"
        approved_real.append(p)
    raw_approved_ids = req.get("approved_ids")
    if not isinstance(raw_approved_ids, list) or len(raw_approved_ids) != len(paths):
        return None, "missing or invalid approved_ids list"
    approved_ids: list[list[int]] = []
    for item in raw_approved_ids:
        if (not isinstance(item, (list, tuple)) or len(item) != 5
                or not all(isinstance(v, int) and not isinstance(v, bool) for v in item)):
            return None, "approved_ids entries must be 5-integer (dev, ino, size, mtime_ns, ctime_ns) identities"
        approved_ids.append(list(item))
    expected_remote: dict[str, str] | None = None
    expected_agent: str | None = None
    expected_native_id: str | None = None
    if "/" in to:
        raw_expected_remote = req.get("expected_remote")
        if not isinstance(raw_expected_remote, dict):
            return None, "missing or invalid expected_remote"
        expected_remote = {}
        for k in ("kind", "role", "lead", "cwd"):
            if k not in raw_expected_remote or not isinstance(raw_expected_remote[k], str):
                return None, f"missing or invalid expected_remote.{k}"
            expected_remote[k] = raw_expected_remote[k]
        if not expected_remote["kind"] or not expected_remote["role"]:
            return None, "expected_remote.kind and expected_remote.role are required"
    else:
        raw_agent = req.get("agent")
        raw_nid = req.get("native_id")
        if not isinstance(raw_agent, str) or raw_agent not in BUS_AGENTS:
            return None, "missing or invalid local recipient agent"
        if not isinstance(raw_nid, str) or not raw_nid.strip():
            return None, "missing or invalid local recipient native_id"
        expected_agent = raw_agent
        expected_native_id = raw_nid
    raw_note = req.get("note")
    note = ""
    if raw_note is not None:
        if not isinstance(raw_note, str):
            return None, "invalid note"
        note = raw_note.strip()
        if len(note) > MAX_SEND_NOTE_CHARS:
            return None, f"note is too long (max {MAX_SEND_NOTE_CHARS} chars)"
    exp_root = req.get("expected_bus_root")
    if not isinstance(exp_root, str) or not os.path.isabs(exp_root):
        return None, "the agent-hover daemon did not report its agent-bus folder; restart agent-hover"
    out = {
        "to": to,
        "expected_bus_root": exp_root,
        "paths": paths,
        "approved_real": approved_real,
        "approved_ids": approved_ids,
        "note": note,
    }
    if expected_remote is not None:
        out["expected_remote"] = expected_remote
    else:
        out["expected_agent"] = expected_agent
        out["expected_native_id"] = expected_native_id
    return out, None


def _prepare_send_files(req: dict, py: str | None = None,
                        db_path: Path | None = None) -> tuple[str | None, dict | None, str | None]:
    """Validate and bind a file-send request, returning (python_exe, payload, error)."""
    if not is_enabled():
        return None, None, "agent-bus integration is disabled in config.json"
    payload, err = validate_send_files(req)
    if err or not payload:
        return None, None, err or "invalid request"
    to = payload["to"]
    root = bus_root(db_path)
    if root != payload["expected_bus_root"]:
        return None, None, (f"the panel uses another agent-bus folder ({root}) than the daemon "
                            f"({payload['expected_bus_root']}); restart agent-hover")
    payload["bus_root"] = root
    if "/" in to:
        local_dev, _ = _read_settings(Path(root))
        target_dev = to.split("/", 1)[0]
        if target_dev == local_dev:
            return None, None, f"refusing remote target {to!r}: device matches local device {local_dev!r}"
    else:
        bind_err = verify_binding(
            {"node": to[1:], "agent": payload["expected_agent"], "native_id": payload["expected_native_id"]},
            db_path=db_path,
        )
        if bind_err:
            return None, None, bind_err
    exe = py if py is not None else bus_python()
    if not exe:
        return None, None, "agent-bus CLI not found in PATH or ~/.local/bin"
    return exe, payload, None


def _escape_display_text(text: str, escape_backslash: bool = True) -> str:
    """Escape controls, format/bidi overrides, and line/paragraph separators for single-line notices."""
    out: list[str] = []
    for ch in text:
        if escape_backslash and ch == "\\":
            out.append("\\\\")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        else:
            cat = unicodedata.category(ch)
            if cat[0] == "C" or cat in ("Zl", "Zp"):
                code = ord(ch)
                out.append(f"\\x{code:02x}" if code < 0x100 else (f"\\u{code:04x}" if code < 0x10000 else f"\\U{code:08x}"))
            else:
                out.append(ch)
    return "".join(out)


def _send_label(names: list, count: int) -> str:
    """Two sends of the same number of files must not look the same: name the first file, with its folder."""
    parts = [p for p in Path(names[0]).parts if p not in ("/", "\\")] if names and isinstance(names[0], str) else []
    first = "/".join(_escape_display_text(p) for p in parts[-2:])
    if not first:
        return f"{count} files"
    return first if count == 1 else f"{first} + {count - 1} more"


def _parse_send_files_output(to: str, path_count: int, returncode: int, stdout: str, stderr: str,
                             label: str | None = None) -> tuple[bool, str, str]:
    out_text = (stdout or "").strip()
    if returncode != 0:
        msg = (stderr or "").strip() or out_text or f"agent-bus exited {returncode}"
        detail = _escape_display_text(msg.splitlines()[-1], escape_backslash=False)[:140]
        return False, "uncertain", f"Uncertain send outcome ({detail}); check `bus file ls` before retrying"
    if not out_text:
        return False, "uncertain", "Uncertain send outcome (empty response); check `bus file ls` before retrying"
    try:
        data = json.loads(out_text.splitlines()[-1])
    except ValueError:
        return False, "uncertain", "Uncertain send outcome (unexpected response); check `bus file ls` before retrying"
    if not isinstance(data, dict) or not isinstance(data.get("ok"), bool):
        return False, "uncertain", "Uncertain send outcome (malformed response); check `bus file ls` before retrying"
    if not data["ok"]:
        err_detail = _escape_display_text(
            str(data.get("error") or "agent-bus file send failed"), escape_backslash=False
        )[:200]
        if data.get("uncertain") is True:
            return False, "uncertain", f"Uncertain send outcome ({err_detail[:140]}); check `bus file ls` before retrying"
        return False, "error", err_detail
    raw_names = data.get("names")
    if raw_names is not None and not isinstance(raw_names, list):
        return False, "uncertain", "Uncertain send outcome (malformed response); check `bus file ls` before retrying"
    raw_count = data.get("count")
    if isinstance(raw_count, bool) or not isinstance(raw_count, int) or raw_count != path_count:
        return False, "uncertain", "Uncertain send outcome (attachment count mismatch); check `bus file ls` before retrying"
    state = data.get("state")
    if state is not None and not isinstance(state, str):
        return False, "uncertain", "Uncertain send outcome (malformed response); check `bus file ls` before retrying"
    names = [n for n in (raw_names or []) if isinstance(n, str) and n]
    count = raw_count
    label = label or _send_label(names, count)
    deliver_err = _escape_display_text(str(data.get("error") or "").strip(), escape_backslash=False)[:160]
    if state in ("bounced", "expired"):
        return False, "error", f"Could not deliver {label} → {to}: {deliver_err or state}"
    if state not in ("queued", "passive", "delivered", "acked", "sent"):
        return False, "uncertain", (f"Uncertain send outcome (delivery state {str(state)[:40]!r}); "
                                    "check `bus file ls` before retrying")
    if deliver_err:
        return True, "queued_warning", f"Queued {label} → {to} (delivery pending: {deliver_err})"
    if "/" in to:
        return True, "queued", f"Queued {label} → {to} (syncing)"
    if state in ("delivered", "acked"):
        return True, "sent", f"Sent {label} → {to}"
    return True, "queued", f"Queued {label} → {to} (waiting for session)"


def send_files(req: dict, py: str | None = None, db_path: Path | None = None) -> tuple[bool, str, str]:
    """Send 1..MAX_SEND_FILES GUI-confirmed files to a local or remote agent-bus session.

    Returns (ok, status, message), where status is one of:
    'sent', 'queued', 'queued_warning' (enqueued for retry, delivery error), 'timeout', 'uncertain', or 'error'.
    """
    exe, payload, err = _prepare_send_files(req, py=py, db_path=db_path)
    if err or not exe or not payload:
        return False, "error", _escape_display_text(err or "invalid request", escape_backslash=False)
    to = payload["to"]
    try:
        r = subprocess.run(
            [exe, "-c", _SEND_FILE_SCRIPT],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=SEND_FILE_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        return False, "timeout", f"Timed out sending to {to}; check `bus file ls` before retrying"
    except (OSError, subprocess.SubprocessError) as e:
        return False, "error", _escape_display_text(str(e), escape_backslash=False)[:200]
    return _parse_send_files_output(to, len(payload["paths"]), r.returncode, r.stdout, r.stderr,
                                    label=_send_label(payload["paths"], len(payload["paths"])))


def _notify_send_result(status: str, msg: str) -> bool:
    """True when macOS took the notification. False: the panel keeps the result until the user opens the list."""
    if sys.platform != "darwin" or not msg:
        return False
    titles = {
        "sent": "agent-bus file sent",
        "queued": "agent-bus file queued",
        "queued_warning": "agent-bus file queued (delivery pending)",
        "timeout": "agent-bus file send timed out",
        "uncertain": "agent-bus file send uncertain",
    }
    title = titles.get(status, "agent-bus file send failed")

    def _as_str(s: str) -> str:
        clean = _escape_display_text(s, escape_backslash=False)
        return '"' + clean.replace("\\", "\\\\").replace('"', '\\"') + '"'

    script = f"display notification {_as_str(msg)} with title {_as_str(title)}\n"
    try:
        return subprocess.run(
            ["/usr/bin/osascript", "-"],
            input=script,
            text=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        ).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _name_the_send(req: dict, msg: str) -> str:
    """Several sends can run at the same time: a failure must say which one it is about."""
    to, paths = req.get("to"), req.get("paths")
    if not isinstance(to, str) or not to:
        return msg
    safe_to = _escape_display_text(to, escape_backslash=False)
    if f"→ {safe_to}" in msg or not isinstance(paths, list) or not paths:
        return msg
    return f"{_send_label(paths, len(paths))} → {safe_to}: {msg}"


def _run_send_file_stdin(stdin=None, notify: bool = True) -> dict:
    """Direct panel-to-bus entrypoint (`python -m agent_hover.bus --send-file-stdin`).

    Invoked directly by AgentHoverPanel over a private stdin pipe after user confirmation so
    untrusted processes writing to ~/.agent-hover/requests/ cannot trigger file sends.
    """
    src = sys.stdin if stdin is None else stdin
    try:
        req = json.loads(src.read() or "{}")
    except ValueError:
        req = {}
    if not isinstance(req, dict):
        req = {}
    started = time.strftime("%H:%M:%S")  # tells apart two sends of the same names to the same session
    ok, status, msg = send_files(req)
    msg = _escape_display_text(msg, escape_backslash=False)
    if not ok:
        msg = _name_the_send(req, msg)
    msg = f"{msg} [{started}]"
    notified = _notify_send_result(status, msg) if notify else False
    return {"ok": ok, "status": status, "message": msg, "notified": notified}


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "--send-file-stdin":
        if hasattr(os, "setpgrp"):
            try:
                os.setpgrp()
            except OSError:
                pass
        res = _run_send_file_stdin(notify="--no-notify" not in sys.argv[2:])
        print(json.dumps(res, ensure_ascii=False))
        sys.exit(0 if res["ok"] else 1)
    sys.exit(2)

