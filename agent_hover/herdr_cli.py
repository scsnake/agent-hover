"""Herdr CLI and Unix-socket JSON-RPC helpers (`herdr 0.9.5+`, protocol >= 22).

Provides:
- Zero-subprocess local Unix socket discovery (`~/.config/herdr/herdr.sock` and `sessions/*/herdr.sock`),
  with fallback to `herdr status server --json`.
- Strict-deadline JSON-lines Unix socket RPC client (`socket_rpc` async and `socket_rpc_sync` sync).
- Async `EventStream` (`events.subscribe`) so layout, focus, and agent lifecycle updates wake
  `HerdrBackend` without screen scraping.
- Optional `pane.report_metadata` sync (`source="agent-bus"`, `ttl_ms=60000`) mirroring `@node`,
  team label, and open task count onto Herdr panes.
- Remote `herdr --machine <label>` helpers for `HerdrRemoteHost`.
"""
from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

from agent_hover import states

MIN_PROTOCOL = 22
MAX_RPC_BYTES = 4 * 1024 * 1024
HERDR_CONFIG_DIR = states.real_home() / ".config" / "herdr"

_UUID_IN_PATH_RE = re.compile(
    r"([0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12})"
)

DEFAULT_SUBSCRIPTIONS: tuple[dict[str, str], ...] = (
    {"type": "workspace.created"},
    {"type": "workspace.updated"},
    {"type": "workspace.renamed"},
    {"type": "workspace.closed"},
    {"type": "workspace.focused"},
    {"type": "tab.created"},
    {"type": "tab.closed"},
    {"type": "tab.focused"},
    {"type": "tab.renamed"},
    {"type": "pane.created"},
    {"type": "pane.closed"},
    {"type": "pane.updated"},
    {"type": "pane.focused"},
    {"type": "pane.moved"},
    {"type": "pane.exited"},
    {"type": "pane.agent_detected"},
    {"type": "layout.updated"},
)

_AGENT_ALIASES: dict[str, str] = {
    "claude": "claude",
    "claude-code": "claude",
    "claudecode": "claude",
    "codex": "codex",
    "codex-cli": "codex",
    "agy": "agy",
    "agi": "agy",
    "antigravity": "agy",
    "antigravity-cli": "agy",
}


@dataclasses.dataclass(frozen=True)
class HerdrPaneSnap:
    sid: str
    server_id: str
    sock_path: Path
    pane_id: str
    workspace_id: str
    workspace_num: int
    workspace_label: str
    tab_id: str
    tab_num: int
    tab_label: str
    tab_active: bool
    focused: bool
    agent: str | None
    agent_status: str | None
    agent_session_id: str | None
    agent_session_path: str | None
    completion_seq: int | None
    cwd: str
    title: str


def herdr_bin() -> str | None:
    """Locate the `herdr` CLI binary across PATH and standard install folders."""
    found = shutil.which("herdr")
    if found:
        return found
    home = states.real_home()
    for cand in (
        home / ".local" / "bin" / "herdr",
        Path("/opt/homebrew/bin/herdr"),
        Path("/usr/local/bin/herdr"),
    ):
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return None


def is_owned_socket(path: str | Path | None) -> bool:
    """True when `path` is a local Unix domain socket owned by the current user."""
    if path is None or not hasattr(os, "getuid"):
        return False
    try:
        st = os.stat(str(path))
    except OSError:
        return False
    return stat.S_ISSOCK(st.st_mode) and st.st_uid == os.getuid()


def discover_sockets(home: Path | None = None, *, use_cli_fallback: bool = False) -> list[Path]:
    """Return owned local Herdr Unix sockets (`~/.config/herdr/herdr.sock` + `sessions/*/herdr.sock`)."""
    base = (Path(home) / ".config" / "herdr") if home is not None else HERDR_CONFIG_DIR
    candidates: list[Path] = []
    env_sock = os.environ.get("HERDR_SOCKET_PATH", "").strip()
    if env_sock and home is None:
        candidates.append(Path(env_sock))
    candidates.append(base / "herdr.sock")
    sess_dir = base / "sessions"
    try:
        if sess_dir.is_dir():
            for child in sorted(sess_dir.iterdir()):
                if child.is_dir():
                    candidates.append(child / "herdr.sock")
    except OSError:
        pass
    seen_real: set[str] = set()
    out: list[Path] = []
    for cand in candidates:
        if not is_owned_socket(cand):
            continue
        real = os.path.realpath(str(cand))
        if real not in seen_real:
            seen_real.add(real)
            out.append(cand)
    if not out and use_cli_fallback and home is None:
        cli_sock = status_server_socket()
        if cli_sock is not None and is_owned_socket(cli_sock):
            out.append(cli_sock)
    return out


def probe_live_socket(home: Path | None = None, *, timeout: float = 0.4) -> bool:
    """True when at least one local Herdr Unix socket answers `session.snapshot` (protocol >= 22)."""
    for sock in discover_sockets(home=home, use_cli_fallback=False):
        res = socket_rpc_sync(sock, "session.snapshot", {}, timeout=timeout)
        snap = res.get("snapshot") if isinstance(res, dict) else None
        if not isinstance(snap, dict):
            continue
        proto = snap.get("protocol")
        if isinstance(proto, int) and not isinstance(proto, bool) and proto < MIN_PROTOCOL:
            continue
        return True
    return False


def status_server_socket(timeout: float = 1.5) -> Path | None:
    """Fallback local socket discovery via `herdr status server --json`."""
    exe = herdr_bin()
    if not exe:
        return None
    env = {**os.environ, "HOME": str(states.real_home())}
    try:
        r = subprocess.run(
            [exe, "status", "server", "--json"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout, env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0 or not r.stdout.strip():
        return None
    try:
        data = json.loads(r.stdout)
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("running") is not True:
        return None
    sock = data.get("socket")
    return Path(sock) if isinstance(sock, str) and sock.strip() else None


def socket_rpc_sync(
    sock_path: str | Path,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    timeout: float = 1.0,
    max_bytes: int = MAX_RPC_BYTES,
) -> dict[str, Any] | None:
    """Send one JSON-lines RPC request over a local Herdr Unix socket with a strict total deadline."""
    if not hasattr(socket, "AF_UNIX") or timeout <= 0 or max_bytes <= 0 or not is_owned_socket(sock_path):
        return None
    deadline = time.monotonic() + float(timeout)
    payload = (
        json.dumps({"id": "hover", "method": method, "params": params or {}}, allow_nan=False) + "\n"
    ).encode("utf-8")
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            rem = deadline - time.monotonic()
            if rem <= 0:
                return None
            s.settimeout(rem)
            s.connect(str(sock_path))
            view = memoryview(payload)
            sent = 0
            while sent < len(payload):
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return None
                s.settimeout(rem)
                n = s.send(view[sent:])
                if n <= 0:
                    return None
                sent += n
            buf = bytearray()
            while True:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return None
                s.settimeout(rem)
                chunk = s.recv(min(65536, max_bytes - len(buf) + 1))
                if not chunk:
                    break
                nl = chunk.find(b"\n")
                if nl != -1:
                    if len(buf) + nl > max_bytes:
                        return None
                    buf.extend(chunk[:nl])
                    break
                if len(buf) + len(chunk) > max_bytes:
                    return None
                buf.extend(chunk)
        if not buf:
            return None
        resp = json.loads(buf.decode("utf-8", "replace"))
    except (OSError, ValueError):
        return None
    if not isinstance(resp, dict):
        return None
    res = resp.get("result")
    return res if isinstance(res, dict) else None


async def socket_rpc(
    sock_path: str | Path,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    timeout: float = 1.0,
    max_bytes: int = MAX_RPC_BYTES,
) -> dict[str, Any] | None:
    """Async JSON-lines Unix socket RPC request to a local Herdr server."""
    if not hasattr(socket, "AF_UNIX") or timeout <= 0 or max_bytes <= 0 or not is_owned_socket(sock_path):
        return None
    deadline = time.monotonic() + float(timeout)
    payload = (
        json.dumps({"id": "hover", "method": method, "params": params or {}}, allow_nan=False) + "\n"
    ).encode("utf-8")
    writer: asyncio.StreamWriter | None = None
    try:
        rem = deadline - time.monotonic()
        if rem <= 0:
            return None
        reader, writer = await asyncio.wait_for(
            asyncio.open_unix_connection(str(sock_path), limit=max_bytes),
            timeout=rem,
        )
        writer.write(payload)
        rem = deadline - time.monotonic()
        if rem <= 0:
            return None
        await asyncio.wait_for(writer.drain(), timeout=rem)
        rem = deadline - time.monotonic()
        if rem <= 0:
            return None
        line = await asyncio.wait_for(reader.readline(), timeout=rem)
        if not line or len(line) > max_bytes:
            return None
        resp = json.loads(line.decode("utf-8", "replace"))
    except (OSError, ValueError, TimeoutError, asyncio.TimeoutError, asyncio.LimitOverrunError):
        return None
    finally:
        if writer is not None:
            writer.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(writer.wait_closed(), timeout=0.2)
    if not isinstance(resp, dict):
        return None
    res = resp.get("result")
    return res if isinstance(res, dict) else None


class EventStream:
    """Background `events.subscribe` reader for one local Herdr Unix socket."""

    def __init__(
        self,
        sock_path: Path,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        subscriptions: tuple[dict[str, Any], ...] = DEFAULT_SUBSCRIPTIONS,
    ):
        self.sock_path = Path(sock_path)
        self.on_event = on_event
        self.subscriptions = list(subscriptions)
        self.dirty = asyncio.Event()
        self.dirty.set()
        self._stop = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._writer: asyncio.StreamWriter | None = None

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop.clear()
            self._task = asyncio.create_task(self._run())

    async def close(self) -> None:
        self._stop.set()
        if self._writer is not None:
            with contextlib.suppress(Exception):
                self._writer.close()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(BaseException):
                await self._task
            self._task = None

    async def _run(self) -> None:
        backoff = 0.5
        while not self._stop.is_set():
            writer: asyncio.StreamWriter | None = None
            try:
                if not is_owned_socket(self.sock_path):
                    await asyncio.wait_for(self._stop.wait(), timeout=2.0)
                    continue
                reader, writer = await asyncio.wait_for(
                    asyncio.open_unix_connection(str(self.sock_path), limit=MAX_RPC_BYTES),
                    timeout=1.5,
                )
                self._writer = writer
                req = json.dumps({
                    "id": "sub",
                    "method": "events.subscribe",
                    "params": {"subscriptions": self.subscriptions},
                }) + "\n"
                writer.write(req.encode("utf-8"))
                await asyncio.wait_for(writer.drain(), timeout=1.0)
                ack_line = await asyncio.wait_for(reader.readline(), timeout=1.5)
                if not ack_line:
                    raise ConnectionError("empty subscribe reply")
                ack = json.loads(ack_line.decode("utf-8", "replace"))
                if not isinstance(ack, dict) or "result" not in ack:
                    raise ConnectionError("subscribe rejected")
                backoff = 0.5
                self.dirty.set()
                while not self._stop.is_set():
                    line = await reader.readline()
                    if not line:
                        break
                    try:
                        evt = json.loads(line.decode("utf-8", "replace"))
                    except ValueError:
                        continue
                    if isinstance(evt, dict):
                        self.dirty.set()
                        if self.on_event is not None:
                            with contextlib.suppress(Exception):
                                self.on_event(evt)
            except asyncio.CancelledError:
                raise
            except (OSError, ValueError, TimeoutError, asyncio.TimeoutError, asyncio.LimitOverrunError):
                pass
            finally:
                self._writer = None
                if writer is not None:
                    writer.close()
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(writer.wait_closed(), timeout=0.2)
            if not self._stop.is_set():
                with contextlib.suppress(TimeoutError, asyncio.TimeoutError):
                    await asyncio.wait_for(self._stop.wait(), timeout=backoff)
                backoff = min(backoff * 2.0, 5.0)


def normalize_agent(raw: str | None, extra_agents: tuple[str, ...] | list[str] = ()) -> str | None:
    """Normalize Herdr's `agent` string (`'claude'`, `'codex'`, `'antigravity-cli'`, ...) to agent-hover names."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    key = raw.strip().lower()
    if key in _AGENT_ALIASES:
        return _AGENT_ALIASES[key]
    for extra in extra_agents:
        if isinstance(extra, str) and extra.strip().lower() == key:
            return extra.strip().lower()
    return None


def map_agent_status(raw_status: str | None) -> str | None:
    """Map Herdr's `AgentStatus` (`'idle' | 'working' | 'blocked' | 'done' | 'unknown'`) to `states.*`."""
    if not isinstance(raw_status, str):
        return None
    st = raw_status.strip().lower()
    if st == "working":
        return states.WORKING
    if st == "blocked":
        return states.WAITING
    if st == "done":
        return states.DONE
    if st == "idle":
        return states.IDLE
    return None


def extract_agent_session(
    agent_session_obj: Any,
) -> tuple[str | None, str | None]:
    """Extract `(session_uuid_or_None, transcript_path_or_None)` from Herdr `AgentSessionInfo`."""
    if not isinstance(agent_session_obj, dict):
        return None, None
    kind = agent_session_obj.get("kind")
    val = agent_session_obj.get("value")
    if not isinstance(val, str) or not val.strip():
        return None, None
    val = val.strip()
    if kind == "id":
        return (val if states.UUID_RE.fullmatch(val) else None), None
    if kind == "path":
        matches = _UUID_IN_PATH_RE.findall(val)
        return (matches[-1] if matches else None), val
    if states.UUID_RE.fullmatch(val):
        return val, None
    return None, None


def parse_snapshot(
    snapshot: dict[str, Any],
    sock_path: Path,
    *,
    extra_agents: tuple[str, ...] | list[str] = (),
) -> tuple[list[HerdrPaneSnap], str | None]:
    """Parse a Herdr `SessionSnapshot` dict into `(ordered_panes, focused_sid)`."""
    if not isinstance(snapshot, dict):
        return [], None
    proto = snapshot.get("protocol")
    if isinstance(proto, int) and not isinstance(proto, bool) and proto < MIN_PROTOCOL:
        return [], None
    srv_id = states.herdr_server_id(sock_path)
    if not srv_id:
        return [], None

    ws_meta: dict[str, tuple[int, str, str]] = {}
    for idx, ws in enumerate(snapshot.get("workspaces") or ()):
        if not isinstance(ws, dict) or not isinstance(ws.get("workspace_id"), str):
            continue
        wid = ws["workspace_id"]
        num = ws.get("number") if isinstance(ws.get("number"), int) and not isinstance(ws.get("number"), bool) else idx + 1
        lbl = ws.get("label").strip() if isinstance(ws.get("label"), str) and ws.get("label").strip() else wid
        act_tab = ws.get("active_tab_id") if isinstance(ws.get("active_tab_id"), str) else ""
        ws_meta[wid] = (num, lbl, act_tab)

    tab_meta: dict[str, tuple[int, str, bool]] = {}
    for idx, tb in enumerate(snapshot.get("tabs") or ()):
        if not isinstance(tb, dict) or not isinstance(tb.get("tab_id"), str):
            continue
        tid = tb["tab_id"]
        wid = tb.get("workspace_id") if isinstance(tb.get("workspace_id"), str) else ""
        num = tb.get("number") if isinstance(tb.get("number"), int) and not isinstance(tb.get("number"), bool) else idx + 1
        lbl = tb.get("label").strip() if isinstance(tb.get("label"), str) and tb.get("label").strip() else tid
        act_tab = ws_meta.get(wid, (0, "", ""))[2]
        is_act = bool(tb.get("focused")) or (bool(act_tab) and act_tab == tid)
        tab_meta[tid] = (num, lbl, is_act)

    agents_by_pane: dict[str, dict[str, Any]] = {}
    for ag in snapshot.get("agents") or ():
        if isinstance(ag, dict) and isinstance(ag.get("pane_id"), str):
            agents_by_pane[ag["pane_id"]] = ag

    panes_out: list[tuple[tuple[int, int, int], HerdrPaneSnap]] = []
    for p_order, p in enumerate(snapshot.get("panes") or ()):
        if not isinstance(p, dict) or not isinstance(p.get("pane_id"), str):
            continue
        pane_id = p["pane_id"]
        sid = states.make_herdr_sid(srv_id, pane_id)
        if not sid:
            continue
        wid = p.get("workspace_id") if isinstance(p.get("workspace_id"), str) else pane_id.split(":", 1)[0]
        tid = p.get("tab_id") if isinstance(p.get("tab_id"), str) else f"{wid}:t1"
        w_num, w_lbl, _ = ws_meta.get(wid, (9999, wid, ""))
        t_num, t_lbl, t_act = tab_meta.get(tid, (1, tid, True))
        ag_info = agents_by_pane.get(pane_id) or {}

        raw_agent = ag_info.get("agent") or p.get("agent")
        norm_ag = normalize_agent(raw_agent, extra_agents=extra_agents)
        raw_status = ag_info.get("agent_status") or p.get("agent_status")
        sess_id, sess_path = extract_agent_session(ag_info.get("agent_session") or p.get("agent_session"))
        cseq = ag_info.get("completion_seq")
        if not (isinstance(cseq, int) and not isinstance(cseq, bool) and cseq >= 0):
            cseq = None
        cwd = (
            p.get("foreground_cwd")
            or ag_info.get("foreground_cwd")
            or p.get("cwd")
            or ag_info.get("cwd")
            or ""
        )
        cwd_s = cwd if isinstance(cwd, str) else ""
        title = (
            p.get("terminal_title_stripped")
            or p.get("label")
            or p.get("title")
            or ag_info.get("title")
            or ""
        )
        title_s = title.strip() if isinstance(title, str) else ""
        snap_obj = HerdrPaneSnap(
            sid=sid,
            server_id=srv_id,
            sock_path=Path(sock_path),
            pane_id=pane_id,
            workspace_id=wid,
            workspace_num=w_num,
            workspace_label=w_lbl,
            tab_id=tid,
            tab_num=t_num,
            tab_label=t_lbl,
            tab_active=t_act,
            focused=bool(p.get("focused")),
            agent=norm_ag,
            agent_status=raw_status if isinstance(raw_status, str) else None,
            agent_session_id=sess_id,
            agent_session_path=sess_path,
            completion_seq=cseq,
            cwd=cwd_s,
            title=title_s,
        )
        panes_out.append(((w_num, t_num, p_order), snap_obj))

    panes_out.sort(key=lambda item: item[0])
    ordered = [item[1] for item in panes_out]
    raw_focused = snapshot.get("focused_pane_id")
    focused_sid = states.make_herdr_sid(srv_id, raw_focused) if isinstance(raw_focused, str) else None
    if focused_sid and not any(p.sid == focused_sid for p in ordered):
        focused_sid = next((p.sid for p in ordered if p.focused), None)
    elif not focused_sid:
        focused_sid = next((p.sid for p in ordered if p.focused), None)
    return ordered, focused_sid


def build_bus_metadata_tokens(bus_entry: dict[str, Any] | None) -> dict[str, str | None]:
    """Build `pane.report_metadata` tokens for an `agent-bus` entry (or None values to clear)."""
    if not isinstance(bus_entry, dict) or not isinstance(bus_entry.get("name"), str) or not bus_entry["name"]:
        return {"bus_node": None, "bus_role": None, "bus_team": None, "bus_tasks": None}
    team_lbl = bus_entry.get("team_name") or bus_entry.get("team") or ""
    tasks_n = bus_entry.get("tasks")
    tasks_str = str(int(tasks_n)) if isinstance(tasks_n, int) and not isinstance(tasks_n, bool) and tasks_n > 0 else "0"
    return {
        "bus_node": f"@{bus_entry['name']}"[:64],
        "bus_role": str(bus_entry.get("role") or "worker")[:32],
        "bus_team": str(team_lbl)[:64] if team_lbl else None,
        "bus_tasks": tasks_str,
    }


async def report_pane_bus_metadata(
    sock_path: Path,
    pane_id: str,
    bus_entry: dict[str, Any] | None,
    *,
    ttl_ms: int = 60000,
    timeout: float = 0.6,
) -> bool:
    """Push `@node`, role, team name, and open task count onto a local Herdr pane (`source='agent-bus'`)."""
    tokens = build_bus_metadata_tokens(bus_entry)
    params: dict[str, Any] = {
        "pane_id": pane_id,
        "source": "agent-bus",
        "tokens": tokens,
        "ttl_ms": int(ttl_ms),
    }
    res = await socket_rpc(sock_path, "pane.report_metadata", params, timeout=timeout)
    return res is not None


# ---- Remote `herdr --machine <label>` CLI helpers -------------------------------------------

def run_machine_cli(
    machine: str,
    *args: str,
    timeout: float = 15.0,
) -> tuple[int | None, str, str]:
    """Run `herdr --machine <machine> <args>` synchronously (used on `HerdrRemoteHost` scan threads)."""
    exe = herdr_bin()
    if not exe or not isinstance(machine, str) or not machine.strip():
        return None, "", "herdr CLI not found"
    env = {**os.environ, "HOME": str(states.real_home())}
    for k in list(env):
        if k.startswith("HERDR_"):
            env.pop(k, None)
    try:
        proc = subprocess.Popen(
            [exe, "--machine", machine.strip(), *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            start_new_session=True,
        )
    except OSError as e:
        return None, "", str(e)
    try:
        out_b, err_b = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, 9)
        except OSError:
            with contextlib.suppress(OSError):
                proc.kill()
        with contextlib.suppress(OSError):
            proc.wait(timeout=1.0)
        return None, "", "timeout"
    return (
        proc.returncode,
        out_b.decode("utf-8", "replace"),
        err_b.decode("utf-8", "replace"),
    )


def saved_machines(timeout: float = 5.0) -> list[dict[str, Any]]:
    """Return `herdr machine list --json` entries (`[{id, label, target, session, enabled, ...}]`)."""
    exe = herdr_bin()
    if not exe:
        return []
    env = {**os.environ, "HOME": str(states.real_home())}
    try:
        r = subprocess.run(
            [exe, "machine", "list", "--json"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout, env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if r.returncode != 0 or not r.stdout.strip():
        return []
    try:
        data = json.loads(r.stdout)
    except ValueError:
        return []
    return [m for m in data if isinstance(m, dict)] if isinstance(data, list) else []


def machine_info(machine: str) -> dict[str, Any] | None:
    """Lookup a saved Herdr machine dict (`{id, label, target, session, ...}`) by `label` or `id`."""
    sel = (machine or "").strip()
    if not sel:
        return None
    for item in saved_machines():
        if item.get("label") == sel or item.get("id") == sel:
            return item
    return None


def machine_ssh_target(machine: str) -> str | None:
    """Resolve a saved Herdr machine selector (`label` or `id`) to its SSH target host."""
    info = machine_info(machine)
    target = info.get("target") if isinstance(info, dict) else None
    return target.strip() if isinstance(target, str) and target.strip() else None


def machine_attach_command(machine: str, fallback_target: str | None = None) -> str | None:
    """Build `herdr --remote <target> [--session <session>]` for a saved or explicit remote machine."""
    import shlex
    info = machine_info(machine)
    raw_target = (info.get("target") if isinstance(info, dict) else None) or fallback_target or machine
    target = str(raw_target or "").strip()
    if not target or target.startswith("-"):
        return None
    cmd = ["herdr", "--remote", target]
    sess = info.get("session") if isinstance(info, dict) else None
    if isinstance(sess, str) and sess.strip() and sess.strip() != "default" and not sess.strip().startswith("-"):
        cmd.extend(["--session", sess.strip()])
    return shlex.join(cmd)


def machine_snapshot(machine: str, timeout: float = 15.0) -> tuple[dict[str, Any] | None, int | None, str]:
    """Run `herdr --machine <machine> api snapshot` and return `(snapshot_dict_or_None, code, err_or_out)`."""
    code, out, err = run_machine_cli(machine, "api", "snapshot", timeout=timeout)
    if code != 0 or not out.strip():
        return None, code, (err.strip() or out.strip())
    try:
        parsed = json.loads(out)
    except ValueError:
        return None, code, out[:300]
    res = parsed.get("result") if isinstance(parsed, dict) else None
    snap = res.get("snapshot") if isinstance(res, dict) else None
    if not isinstance(snap, dict):
        return None, code, out[:300]
    proto = snap.get("protocol")
    if isinstance(proto, int) and not isinstance(proto, bool) and proto < MIN_PROTOCOL:
        return None, code, f"unsupported herdr protocol {proto} (< {MIN_PROTOCOL})"
    return snap, 0, ""


def machine_pane_read(machine: str, pane_id: str, *, lines: int = 60, timeout: float = 10.0) -> list[str]:
    """Read visible/recent terminal lines of `pane_id` on `machine` via `herdr --machine`."""
    if not states.HERDR_PANE_ID_RE.fullmatch(str(pane_id or "").strip()):
        return []
    code, out, _ = run_machine_cli(
        machine, "pane", "read", "--lines", str(max(1, int(lines))), pane_id.strip(), timeout=timeout,
    )
    if code != 0:
        return []
    return [ln.rstrip() for ln in out.splitlines()]


def machine_focus_pane(
    machine: str,
    pane_id: str,
    *,
    workspace_id: str = "",
    tab_id: str = "",
    has_agent: bool = True,
    timeout: float = 10.0,
) -> bool:
    """Focus `pane_id` (and its workspace/tab) on a remote Herdr machine, verifying exact pane focus."""
    p_str = str(pane_id or "").strip()
    if not states.HERDR_PANE_ID_RE.fullmatch(p_str):
        return False
    if has_agent:
        code, _, _ = run_machine_cli(machine, "agent", "focus", p_str, timeout=timeout)
        if code == 0:
            return True
    if workspace_id:
        run_machine_cli(machine, "workspace", "focus", workspace_id, timeout=timeout)
    if tab_id:
        run_machine_cli(machine, "tab", "focus", tab_id, timeout=timeout)
    snap, _, _ = machine_snapshot(machine, timeout=timeout)
    return bool(isinstance(snap, dict) and snap.get("focused_pane_id") == p_str)


def machine_close_pane(machine: str, pane_id: str, *, timeout: float = 10.0) -> tuple[bool, str]:
    """Close `pane_id` on a remote Herdr machine (`herdr --machine <machine> pane close <pane_id>`)."""
    if not states.HERDR_PANE_ID_RE.fullmatch(str(pane_id or "").strip()):
        return False, "invalid herdr pane ID"
    code, out, err = run_machine_cli(machine, "pane", "close", pane_id.strip(), timeout=timeout)
    if code == 0:
        return True, ""
    msg = (err.strip() or out.strip() or f"herdr exited {code}").splitlines()[0][:200]
    return False, msg
