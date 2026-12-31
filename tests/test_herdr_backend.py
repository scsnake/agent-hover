"""Tests for Stage 3 Herdr integration (`herdr_cli`, `HerdrBackend`, `HybridBackend`,
`HerdrRemoteHost`, `trusted` Herdr actions, and optional `agent-bus` config toggles)."""
from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import os
import tempfile
from pathlib import Path
from typing import Any

import pytest

from agent_hover import bus, daemon, herdr_cli, remote, reopen, states, trusted, wezterm_cli, windows_host
from agent_hover.backends import base
from agent_hover.backends.base import FocusState, PaneInfo
from agent_hover.backends.herdr_backend import (
    HerdrBackend,
    HybridBackend,
    _is_herdr_client_job,
    is_hd_ssh_client_cmdline,
    is_remote_herdr_client_cmdline,
)

UUID_A = "11111111-2222-3333-4444-555555555555"
UUID_B = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
UUID_C = "99999999-8888-7777-6666-555555555555"


class MockHerdrUnixServer:
    """In-process async Unix-domain-socket Herdr JSON-RPC server (short `/tmp` path for macOS 104B limit)."""

    def __init__(self, snapshot: dict[str, Any] | None = None, *, protocol: int = 22):
        self._dir = tempfile.TemporaryDirectory(dir="/tmp", prefix="ah-hd-")
        self.sock_path = Path(self._dir.name) / "herdr.sock"
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.subscribers: list[asyncio.StreamWriter] = []
        self.snapshot: dict[str, Any] = snapshot or {
            "protocol": protocol,
            "focused_pane_id": "w1:p1",
            "workspaces": [
                {"workspace_id": "w1", "number": 1, "label": "main", "active_tab_id": "w1:t1"},
            ],
            "tabs": [
                {"tab_id": "w1:t1", "workspace_id": "w1", "number": 1, "label": "code", "focused": True},
            ],
            "panes": [
                {
                    "pane_id": "w1:p1",
                    "workspace_id": "w1",
                    "tab_id": "w1:t1",
                    "focused": True,
                    "cwd": "/repo/alpha",
                    "terminal_title_stripped": "alpha task",
                },
                {
                    "pane_id": "w1:p2",
                    "workspace_id": "w1",
                    "tab_id": "w1:t1",
                    "focused": False,
                    "cwd": "/repo/beta",
                    "terminal_title_stripped": "agi",
                },
            ],
            "agents": [
                {
                    "pane_id": "w1:p1",
                    "agent": "claude",
                    "agent_status": "working",
                    "agent_session": {"kind": "id", "value": UUID_A},
                    "completion_seq": 1,
                },
                {
                    "pane_id": "w1:p2",
                    "agent": "antigravity-cli",
                    "agent_status": "idle",
                    "agent_session": {
                        "kind": "path",
                        "value": f"/Users/u/.gemini/antigravity-cli/conversations/{UUID_B}.db",
                    },
                    "completion_seq": 0,
                },
            ],
        }
        self.process_info: dict[str, dict[str, Any]] = {
            "w1:p1": {
                "shell_pid": 4100,
                "tty": "/dev/ttys041",
                "foreground_processes": [{"pid": 4101, "name": "claude", "argv": ["claude", "--resume", UUID_A]}],
            },
            "w1:p2": {
                "shell_pid": 4200,
                "tty": "/dev/ttys042",
                "foreground_processes": [{"pid": 4201, "name": "agy", "argv": ["agy"]}],
            },
        }
        self.pane_texts: dict[str, str] = {
            "w1:p1": "line one  \nline two\n",
            "w1:p2": "agy ready\n",
        }
        self._server: asyncio.AbstractServer | None = None
        self._tasks: set[asyncio.Task] = set()

    async def start(self) -> None:
        self._server = await asyncio.start_unix_server(self._handle, path=str(self.sock_path))

    async def close(self) -> None:
        for w in list(self.subscribers):
            with contextlib.suppress(Exception):
                w.close()
        self.subscribers.clear()
        if self._server is not None:
            self._server.close()
            with contextlib.suppress(Exception):
                await self._server.wait_closed()
            self._server = None
        if self._tasks:
            for t in list(self._tasks):
                t.cancel()
            await asyncio.gather(*self._tasks, return_exceptions=True)
            self._tasks.clear()
        self._dir.cleanup()

    async def push_event(self, event: dict[str, Any]) -> None:
        line = (json.dumps({"event": event}) + "\n").encode("utf-8")
        for w in list(self.subscribers):
            with contextlib.suppress(Exception):
                w.write(line)
                await w.drain()

    def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        t = asyncio.create_task(self._client_loop(reader, writer))
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    async def _client_loop(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                raw = await reader.readline()
                if not raw:
                    break
                req = json.loads(raw.decode("utf-8"))
                req_id = req.get("id", "1")
                method = req.get("method", "")
                params = req.get("params") or {}
                self.calls.append((method, params))
                if method == "events.subscribe":
                    self.subscribers.append(writer)
                    writer.write((json.dumps({"id": req_id, "result": {"subscribed": len(params.get("subscriptions") or ())}}) + "\n").encode("utf-8"))
                    await writer.drain()
                    # Hold connection open for push events until closed.
                    await reader.read()
                    break
                res = self._dispatch(method, params)
                writer.write((json.dumps({"id": req_id, "result": res}) + "\n").encode("utf-8"))
                await writer.drain()
        except (asyncio.CancelledError, OSError, ValueError):
            pass
        finally:
            if writer in self.subscribers:
                self.subscribers.remove(writer)
            with contextlib.suppress(Exception):
                writer.close()
                await writer.wait_closed()

    def _dispatch(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "session.snapshot":
            return {"snapshot": self.snapshot}
        if method == "pane.process_info":
            return {"process_info": self.process_info.get(params.get("pane_id", ""), {"shell_pid": 1})}
        if method == "pane.read":
            return {"read": {"text": self.pane_texts.get(params.get("pane_id", ""), "")}}
        if method in ("pane.send_text", "agent.focus", "pane.focus", "tab.focus", "workspace.focus", "pane.report_metadata"):
            if method in ("agent.focus", "pane.focus"):
                target = params.get("target") or params.get("pane_id")
                if target:
                    self.snapshot["focused_pane_id"] = target
            return {"ok": True}
        if method == "pane.close":
            pid = params.get("pane_id")
            self.snapshot["panes"] = [p for p in self.snapshot["panes"] if p.get("pane_id") != pid]
            self.snapshot["agents"] = [a for a in self.snapshot["agents"] if a.get("pane_id") != pid]
            return {"closed": True}
        if method == "tab.create":
            new_pane = {"pane_id": "w1:p9", "workspace_id": params.get("workspace_id") or "w1", "tab_id": "w1:t9", "focused": True, "cwd": "/tmp"}
            self.snapshot["panes"].append(new_pane)
            return {"tab": {"tab_id": "w1:t9"}, "root_pane": {"pane_id": "w1:p9"}}
        if method == "workspace.create":
            new_pane = {"pane_id": "w2:p1", "workspace_id": "w2", "tab_id": "w2:t1", "focused": True, "cwd": "/tmp"}
            self.snapshot["workspaces"].append({"workspace_id": "w2", "number": 2, "label": "ws2", "active_tab_id": "w2:t1"})
            self.snapshot["panes"].append(new_pane)
            return {"workspace": {"workspace_id": "w2"}, "root_pane": {"pane_id": "w2:p1"}}
        return {}


class FakePrimaryBackend:
    """Minimal primary terminal backend (`iterm2`) for testing `HybridBackend`."""

    name = "iterm2"

    def __init__(self, panes_data: list[tuple[str, str, str]], focused_sid: str | None = None, app_active: bool = True):
        # panes_data: [(sid, job_name, command_line), ...]
        self._data = {s: {"job_name": j, "command_line": c, "title": j, "cwd": "/Users/u", "tty": f"/dev/tty{i}", "job_pid": 500 + i, "process_title": j}
                      for i, (s, j, c) in enumerate(panes_data)}
        self._focused = focused_sid
        self._active = app_active
        self.activated: list[str] = []
        self.sent: list[tuple[str, str]] = []
        self.tags: dict[str, str] = {}

    async def refresh(self) -> None:
        return None

    async def refresh_focus(self) -> FocusState:
        return FocusState(self._focused, self._active)

    def window_ids(self) -> list[str]:
        return ["win-1"] if self._data else []

    def tab_counts(self) -> dict[str, int]:
        return {"win-1": len(self._data)} if self._data else {}

    def panes(self) -> list[PaneInfo]:
        return [
            PaneInfo(sid=s, window_id="win-1", tab_id=f"tab-{i}", tab_index=i, pane_index=0, pane_count=1, selected=(s == self._focused))
            for i, s in enumerate(self._data)
        ]

    def session_ids(self, managed: bool = True, minimized: bool = True) -> list[str]:
        _ = (managed, minimized)
        return list(self._data)

    def buried(self) -> list[str]:
        return []

    async def alone(self, sid: str) -> bool:
        return sid in self._data

    def exists(self, sid: str) -> bool:
        return sid in self._data

    async def get(self, sid: str, field: str) -> Any:
        return self._data[sid].get(field)

    async def screen(self, sid: str) -> list[str]:
        return [f"primary:{sid}"]

    async def send_text(self, sid: str, text: str, broadcast: bool = True) -> None:
        _ = broadcast
        self.sent.append((sid, text))

    async def activate(self, sid: str) -> None:
        self.activated.append(sid)
        self._focused = sid

    async def close(self, sid: str) -> None:
        self._data.pop(sid, None)

    async def get_tag(self, sid: str) -> str:
        return self.tags.get(sid, "")

    async def set_tag(self, sid: str, tag: str) -> None:
        self.tags[sid] = tag

    def front_window(self) -> str | None:
        return "win-1" if self._data else None

    async def create_tab(self, window_id: str) -> str:
        _ = window_id
        new_sid = "243CB74F-1111-2222-3333-444444444444"
        self._data[new_sid] = {"job_name": "zsh", "command_line": "-zsh", "title": "zsh", "cwd": "/tmp", "tty": "/dev/ttys099", "job_pid": 999, "process_title": "zsh"}
        return new_sid

    async def create_window(self) -> tuple[str, str]:
        s = await self.create_tab("win-1")
        return "win-1", s

    async def bury(self, sid: str) -> None:
        _ = sid

    async def unbury(self, sid: str, info: dict, keep_selection: bool = True) -> bool:
        _ = (sid, info, keep_selection)
        return False


def test_herdr_and_hybrid_backends_implement_full_protocol():
    names = [n for n, f in vars(base.TerminalBackend).items() if inspect.isfunction(f) and not n.startswith("_")]
    assert len(names) > 15
    for cls in (HerdrBackend, HybridBackend):
        for n in names:
            want, have = getattr(base.TerminalBackend, n), getattr(cls, n)
            assert list(inspect.signature(have).parameters) == list(inspect.signature(want).parameters), (cls, n)
            assert inspect.iscoroutinefunction(have) == inspect.iscoroutinefunction(want), (cls, n)


def test_herdr_id_parity_and_precedence(tmp_path):
    default_sock = tmp_path / ".config" / "herdr" / "herdr.sock"
    named_sock = tmp_path / ".config" / "herdr" / "sessions" / "work_1" / "herdr.sock"
    default_sock.parent.mkdir(parents=True)
    named_sock.parent.mkdir(parents=True)
    default_sock.write_text("")
    named_sock.write_text("")

    srv_default = states.herdr_server_id(default_sock)
    srv_named = states.herdr_server_id(named_sock)
    srv_pipe = states.herdr_server_id(r"\\.\pipe\Herdr-Main")
    assert srv_default.startswith("default-") and len(srv_default) == len("default-") + 12
    assert srv_named.startswith("work_1-") and len(srv_named) == len("work_1-") + 12
    assert srv_pipe.startswith("custom-")

    sid = states.make_herdr_sid(srv_named, "w2:p5")
    assert sid == f"hd-{srv_named}-w2-p5"
    assert states.TAB_ID_RE.fullmatch(sid)
    assert states.HERDR_ID_RE.fullmatch(sid)
    assert states.parse_herdr_sid(sid) == (srv_named, "w2:p5")
    assert bus.term_slot_for(sid) == f"herdr:{srv_named}:w2:p5"
    assert remote.split_sid(sid) is None
    assert remote.split_sid("cthgpu:herdr-w2-p5") == ("cthgpu", "herdr-w2-p5")

    # Inner Herdr pane inside iTerm2 or WezTerm MUST take precedence over outer host terminal env.
    env = {
        "HERDR_PANE_ID": "w2:p5",
        "HERDR_SOCKET_PATH": str(named_sock),
        "ITERM_SESSION_ID": f"w0t0p0:{UUID_A}",
        "WEZTERM_PANE": "7",
        "WEZTERM_UNIX_SOCKET": "/tmp/gui-sock-1234",
    }
    assert states.terminal_session_id(env) == sid


def test_herdr_client_cmdline_classification():
    assert _is_herdr_client_job("herdr", "herdr")
    assert _is_herdr_client_job("herdr", "/Users/u/.local/bin/herdr --session dev")
    assert _is_herdr_client_job("herdr", "herdr session attach dev")
    assert not _is_herdr_client_job("herdr", "herdr server")
    assert not _is_herdr_client_job("herdr", "herdr api snapshot")
    assert not _is_herdr_client_job("herdr", "herdr --machine cthgpu api snapshot")
    assert not _is_herdr_client_job("herdr", "herdr --remote cthgpu")
    assert is_remote_herdr_client_cmdline("herdr --remote cthgpu", target="cthgpu")
    assert is_remote_herdr_client_cmdline("herdr --remote scsnake@cthgpu --session main", target="scsnake@cthgpu", session="main")
    assert not is_remote_herdr_client_cmdline("herdr --remote otheruser@cthgpu", target="scsnake@cthgpu")
    assert not is_remote_herdr_client_cmdline("herdr --remote cthgpu --session work", target="cthgpu", session="default")
    assert not is_remote_herdr_client_cmdline("herdr --session main", target="cthgpu")
    assert not is_remote_herdr_client_cmdline("herdr --machine cthgpu api snapshot", target="cthgpu")


def test_herdr_backend_unix_socket_events_states_and_metadata(monkeypatch):
    monkeypatch.setattr(wezterm_cli, "frontmost_bundle_id", lambda: "com.googlecode.iterm2")

    async def go():
        srv = MockHerdrUnixServer()
        await srv.start()
        term = HerdrBackend(sockets=[srv.sock_path])
        try:
            await term.refresh()
            srv_id = states.herdr_server_id(srv.sock_path)
            s1 = states.make_herdr_sid(srv_id, "w1:p1")
            s2 = states.make_herdr_sid(srv_id, "w1:p2")
            assert term.session_ids() == [s1, s2]
            assert (await term.refresh_focus()) == FocusState(s1, True)
            assert await term.get(s1, "job_pid") == 4101
            assert await term.get(s1, "job_name") == "claude"
            assert await term.get(s1, "tty") == "/dev/ttys041"
            assert await term.screen(s1) == ["line one", "line two"]

            # Seeded state records from Herdr snapshot:
            r1 = states.read_state(s1)
            r2 = states.read_state(s2)
            assert r1["agent"] == "claude" and r1["state"] == states.WORKING and r1["agent_session"] == UUID_A
            assert r2["agent"] == "agy" and r2["state"] == states.IDLE and r2["agent_session"] == UUID_B
            assert r2["transcript"].endswith(f"{UUID_B}.db")

            # Push event wakes dirty flag on EventStream:
            for _ in range(25):
                if srv.subscribers:
                    break
                await asyncio.sleep(0.05)
            assert srv.subscribers
            term.consume_dirty_events()
            await srv.push_event({"type": "pane.updated", "pane_id": "w1:p1"})
            for _ in range(25):
                if term.consume_dirty_events():
                    break
                await asyncio.sleep(0.05)
            else:
                pytest.fail("EventStream did not receive pushed event")

            # Bumping completion_seq transitions working/idle -> unseen DONE, and stays DONE across idle refreshes:
            srv.snapshot["agents"][0]["agent_status"] = "idle"
            srv.snapshot["agents"][0]["completion_seq"] = 2
            await term.refresh()
            assert states.read_state(s1)["state"] == states.DONE
            await term.refresh()
            assert states.read_state(s1)["state"] == states.DONE

            # Authoritative hook PermissionRequest (with rich question) is NOT clobbered past 3s:
            states.write_state(s1, {
                "iterm": s1,
                "agent": "claude",
                "state": states.WAITING,
                "detail": "approve Bash",
                "question": "Allow Bash?\npytest",
                "event": "PermissionRequest",
                "ts": 100.0,
                "agent_session": UUID_A,
                "cwd": "/repo/alpha",
            })
            term._sync_states(now=120.0)
            kept = states.read_state(s1)
            assert kept["state"] == states.WAITING and kept["question"] == "Allow Bash?\npytest"

            # Optional pane.report_metadata sync + 30s TTL renewal + disable cleanup:
            bus_map = {s1: {"name": "alpha-lead", "role": "orchestrator", "team_name": "Core", "tasks": 3}}
            await term.sync_bus_metadata(bus_map, enabled=True, now_mono=100.0)
            meta_calls = [p for m, p in srv.calls if m == "pane.report_metadata"]
            assert len(meta_calls) == 1
            assert meta_calls[0] == {
                "pane_id": "w1:p1",
                "source": "agent-bus",
                "tokens": {"bus_node": "@alpha-lead", "bus_role": "orchestrator", "bus_team": "Core", "bus_tasks": "3"},
                "ttl_ms": 60000,
            }
            # Within 30s window, unchanged metadata does not re-send:
            await term.sync_bus_metadata(bus_map, enabled=True, now_mono=115.0)
            assert len([p for m, p in srv.calls if m == "pane.report_metadata"]) == 1
            # Past 30s renewal threshold, active metadata renews before 60s TTL expiry:
            await term.sync_bus_metadata(bus_map, enabled=True, now_mono=131.0)
            assert len([p for m, p in srv.calls if m == "pane.report_metadata"]) == 2
            # Disabling clears tokens once:
            await term.sync_bus_metadata(bus_map, enabled=False, now_mono=132.0)
            meta_calls = [p for m, p in srv.calls if m == "pane.report_metadata"]
            assert len(meta_calls) == 3
            assert all(v is None for v in meta_calls[2]["tokens"].values())

            # Parking is a safe no-op; close removes pane:
            await term.bury(s2)
            assert term.buried() == []
            assert await term.unbury(s2, {}) is False
            await term.close(s2)
            assert not term.exists(s2)
        finally:
            await term.close_streams()
            await srv.close()

    asyncio.run(go())


def test_protocol_under_22_is_rejected():
    async def go():
        srv = MockHerdrUnixServer(protocol=21)
        await srv.start()
        term = HerdrBackend(sockets=[srv.sock_path], subscribe=False)
        try:
            await term.refresh()
            assert term.session_ids() == []
        finally:
            await srv.close()

    asyncio.run(go())


def test_hybrid_backend_deduplicates_local_herdr_client_and_forwards_focus(monkeypatch):
    monkeypatch.setattr(wezterm_cli, "frontmost_bundle_id", lambda: "com.googlecode.iterm2")
    monkeypatch.setattr(wezterm_cli, "gui_socket_and_pid", lambda: (None, None))

    it_claude = "243CB74F-0000-0000-0000-000000000001"
    it_herdr_local = "243CB74F-0000-0000-0000-000000000002"
    it_herdr_remote = "243CB74F-0000-0000-0000-000000000003"

    async def go():
        srv = MockHerdrUnixServer()
        await srv.start()
        prim = FakePrimaryBackend(
            [
                (it_claude, "claude", "claude"),
                (it_herdr_local, "herdr", "herdr --session default"),
                (it_herdr_remote, "herdr", "herdr --remote cthgpu"),
            ],
            focused_sid=it_herdr_local,
        )
        hd = HerdrBackend(sockets=[srv.sock_path], subscribe=False)
        hybrid = HybridBackend(prim, hd)
        try:
            await hybrid.refresh()
            srv_id = states.herdr_server_id(srv.sock_path)
            s1 = states.make_herdr_sid(srv_id, "w1:p1")
            s2 = states.make_herdr_sid(srv_id, "w1:p2")

            # Local `herdr` client tab is hidden; normal iTerm2 tab, `herdr --remote`, and inner Herdr panes remain:
            sids = hybrid.session_ids()
            assert it_herdr_local not in sids
            assert it_claude in sids and it_herdr_remote in sids and s1 in sids and s2 in sids

            # Focus on the host `herdr` client tab maps to Herdr's focused pane `s1`:
            assert (await hybrid.refresh_focus()) == FocusState(s1, True)

            # Activating inner pane `s2` focuses `w1:p2` inside Herdr AND activates `it_herdr_local` in iTerm2:
            prim._focused = it_claude
            await hybrid.activate(s2)
            assert prim.activated == [it_herdr_local]
            assert any(m == "agent.focus" and p.get("target") == "w1:p2" for m, p in srv.calls)
        finally:
            await hybrid.close_streams()
            await srv.close()

    asyncio.run(go())


def test_herdr_remote_host_trusted_actions_and_raise(monkeypatch):
    snap = {
        "protocol": 22,
        "focused_pane_id": "w1:p1",
        "workspaces": [{"workspace_id": "w1", "number": 1, "label": "gpu-main", "active_tab_id": "w1:t2"}],
        "tabs": [{"tab_id": "w1:t2", "workspace_id": "w1", "number": 2, "label": "train", "focused": True}],
        "panes": [
            {"pane_id": "w1:p1", "workspace_id": "w1", "tab_id": "w1:t2", "focused": True, "cwd": "/data/proj", "title": "codex-train"},
            {"pane_id": "w1:p2", "workspace_id": "w1", "tab_id": "w1:t2", "focused": False, "cwd": "/data/idle", "title": "claude-idle"},
        ],
        "agents": [
            {"pane_id": "w1:p1", "agent": "codex", "agent_status": "blocked", "agent_session": {"kind": "id", "value": UUID_A}, "completion_seq": 1},
            {"pane_id": "w1:p2", "agent": "claude", "agent_status": "idle", "agent_session": {"kind": "id", "value": UUID_C}, "completion_seq": 2},
        ],
    }
    closed_panes: list[tuple[str, str]] = []
    focused_panes: list[tuple[str, str]] = []
    monkeypatch.setattr(
        herdr_cli, "saved_machines",
        lambda timeout=5.0: [{"id": "m1", "label": "cthgpu", "target": "cthgpu", "session": "default", "enabled": True}],
    )
    monkeypatch.setattr(herdr_cli, "machine_snapshot", lambda m, timeout=15.0: (snap, 0, ""))
    monkeypatch.setattr(herdr_cli, "machine_pane_read", lambda m, pid, lines=60, timeout=10.0: ["Allow command?", "Press enter to confirm"])
    monkeypatch.setattr(
        herdr_cli, "machine_focus_pane",
        lambda m, pid, **kw: focused_panes.append((m, pid)) is None or True,
    )
    monkeypatch.setattr(
        herdr_cli, "machine_close_pane",
        lambda m, pid, timeout=10.0: (closed_panes.append((m, pid)) is None or True, ""),
    )

    cfg = {
        "terminal": "herdr",
        "herdr": {"enabled": True},
        "bus": {"enabled": True, "herdr_metadata": True},
        "remote": {
            "trusted": True,
            "hosts": [{"name": "cthgpu", "type": "herdr"}],
        },
    }
    daemon.validate_config(cfg)
    hosts = remote.load_hosts(cfg, log=lambda *a, **k: None)
    assert len(hosts) == 1
    h = hosts[0]
    assert isinstance(h, remote.HerdrRemoteHost)
    assert h.machine == "cthgpu"
    assert h.default_attach() == "herdr --remote cthgpu"
    monkeypatch.setattr(
        h, "_probe_remote_bus",
        lambda: (True, [{"name": "gpu-worker", "kind": "claude", "native_id": UUID_C, "role": "worker", "lead": None, "term_slot": "herdr:default-abcdef123456:w1:p2", "gone_at": None}], "cthgpu"),
    )
    assert h.scan(now=1000.0) is True
    r_wait = h.rows["herdr-w1-p1"]
    r_idle = h.rows["herdr-w1-p2"]
    assert r_wait["state"] == states.WAITING and r_wait["blocked"] is True
    assert "Allow command?" in (r_wait["question"] or "")
    assert r_idle["state"] == states.IDLE and r_idle["bus"]["name"] == "gpu-worker"
    assert r_idle["term_slot"] == "herdr:default-abcdef123456:w1:p2"
    assert h.peek("w1:p1") == ["Allow command?", "Press enter to confirm"]

    # Trusted register passes `herdr:...` term_slot (never `tmux:...`):
    captured_payloads: list[dict[str, Any]] = []
    monkeypatch.setattr(
        trusted, "_change",
        lambda host_obj, script: (
            (captured_payloads.append(script), 0)[1],
            json.dumps({"ok": True, "address": "@new-worker", "delivered": True}),
        ),
    )
    ok, _, addr = trusted.register(h, {"action": "bus_lead", "session": "cthgpu:herdr-w1-p2"}, r_idle)
    assert ok and addr == "@new-worker"
    assert "herdr:default-abcdef123456:w1:p2" in captured_payloads[0]
    assert "tmux:" not in captured_payloads[0]

    # Trusted close refuses blocked/working panes and closes idle panes after live snapshot check:
    assert trusted.close_pane(h, r_wait) is not None
    assert closed_panes == []
    assert trusted.close_pane(h, r_idle) is None
    assert closed_panes == [("cthgpu", "w1:p2")]

    # raise_remote selects the remote pane and activates an existing `herdr --remote cthgpu` tab:
    monkeypatch.setattr(wezterm_cli, "gui_socket_and_pid", lambda: (None, None))
    monkeypatch.setattr(wezterm_cli, "snapshot", lambda sock_info=None: asyncio.sleep(0, result=([], None, "default", None)))
    it_rem = "243CB74F-0000-0000-0000-000000000009"
    prim = FakePrimaryBackend([(it_rem, "herdr", "herdr --remote cthgpu")])
    remote_tabs: dict[str, str] = {}
    assert asyncio.run(daemon.raise_remote(prim, h, r_idle, remote_tabs, hosts=[h])) is True
    assert focused_panes == [("cthgpu", "w1:p2")]
    assert prim.activated == [it_rem]
    assert remote_tabs[it_rem] == "cthgpu:herdr"


def test_optional_agent_bus_disabled_gate(monkeypatch, tmp_path):
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(json.dumps({"bus": False}))
    monkeypatch.setattr(states, "CONFIG_FILE", cfg_file)

    assert bus.is_enabled() is False
    assert bus.herdr_metadata_enabled() is False
    assert bus.herdr_metadata_enabled({"bus": {"enabled": True, "herdr_metadata": False}}) is False
    assert bus.is_enabled({"bus": {"enabled": True, "herdr_metadata": False}}) is True

    # Remote scan scripts omit BUS_PART when bus is disabled:
    assert "bus.db" not in remote.collect_script()
    assert "bus.db" not in windows_host.collect_script(wsl="Ubuntu-24.04")

    # Local/remote bus mutations and reopen bus recovery refuse or no-op cleanly:
    ok_act, err_act = bus.run_action({"action": "bus_end", "node": "lead"})
    assert not ok_act and "disabled" in err_act
    ok_reg, _, err_reg = bus.register_session({"action": "bus_lead", "session": UUID_A}, {"agent": "claude", "agent_session": UUID_A})
    assert not ok_reg and "disabled" in err_reg
    ok_send, _, err_send = bus.send_files({"action": bus.BUS_SEND_FILE_ACTION, "to": "@lead", "paths": ["/tmp/a"]})
    assert not ok_send and "disabled" in err_send
    assert reopen.trigger_bus_recover() is False

    # Panel grouping and IPC bus actions are gated when disabled:
    rows = [
        {"session": "s1", "name": "a", "since": 1.0, "order": [0, 0, 0], "bus": {"name": "w1", "role": "worker", "team": "lead"}},
        {"session": "s2", "name": "b", "since": 1.0, "order": [0, 1, 0], "bus": {"name": "w2", "role": "worker", "team": "other"}},
        {"session": "s3", "name": "c", "since": 1.0, "order": [0, 2, 0], "bus": {"name": "lead", "role": "orchestrator", "team": "lead"}},
    ]
    daemon.write_panel(rows, apply=False, bus_available=False)
    panel = json.loads(daemon.PANEL_FILE.read_text())
    assert [r["session"] for r in panel["rows"]] == ["s1", "s2", "s3"]
    assert panel["bus_available"] is False

    notice = [None]
    monkeypatch.setattr(daemon, "notify", lambda *a, **k: None)
    asyncio.run(
        daemon.handle_requests(
            None, {}, {}, ipc_requests=[{"action": "bus_end", "node": "lead"}], bus_notice=notice,
        )
    )
    assert notice[0] is not None and "disabled" in notice[0]["text"]

    # Malformed config.json edit preserves last validated `"bus": false` via ConfigWatcher:
    cw = daemon.ConfigWatcher(log_fn=lambda *a, **k: None)
    assert cw.config == {"bus": False} and bus.is_enabled() is False
    cfg_file.write_text("{broken json")
    cw.poll()
    assert bus.is_enabled() is False
    bus.set_validated_config(None, None)


def test_round1_regressions_session_reuse_server_labels_and_remote_safety(monkeypatch, tmp_path):
    # 1. Named session labels with `+` match agent_bus.delivery.herdr_server_id (`dev+gpu-<sha256[:12]>`):
    plus_sock = tmp_path / ".config" / "herdr" / "sessions" / "dev+gpu" / "herdr.sock"
    plus_sock.parent.mkdir(parents=True)
    plus_sock.write_text("")
    srv_plus = states.herdr_server_id(plus_sock)
    assert srv_plus.startswith("dev+gpu-")
    sid_plus = states.make_herdr_sid(srv_plus, "w1:p3")
    assert sid_plus == f"hd-{srv_plus}-w1-p3"
    assert states.parse_herdr_sid(sid_plus) == (srv_plus, "w1:p3")
    assert bus.term_slot_for(sid_plus) == f"herdr:{srv_plus}:w1:p3"

    # 2. Local Herdr session replacement + active working turn not clobbered by completion_seq + consecutive DONE ts bump:
    cur_now = [190.0]
    monkeypatch.setattr("agent_hover.backends.herdr_backend.time.time", lambda: cur_now[0])

    async def check_local():
        srv = MockHerdrUnixServer()
        await srv.start()
        term = HerdrBackend(sockets=[srv.sock_path], subscribe=False)
        try:
            await term.refresh()
            s1 = states.make_herdr_sid(states.herdr_server_id(srv.sock_path), "w1:p1")
            # Active working turn with incremented completion_seq stays WORKING:
            cur_now[0] = 200.0
            srv.snapshot["agents"][0]["agent_status"] = "working"
            srv.snapshot["agents"][0]["completion_seq"] = 2
            await term.refresh()
            assert states.read_state(s1)["state"] == states.WORKING
            # Turn completes -> DONE at ts=210:
            cur_now[0] = 210.0
            srv.snapshot["agents"][0]["agent_status"] = "idle"
            srv.snapshot["agents"][0]["completion_seq"] = 3
            await term.refresh()
            assert states.read_state(s1)["state"] == states.DONE and states.read_state(s1)["ts"] == 210.0
            # Consecutive turn completes between snapshots -> ts refreshes to 250:
            cur_now[0] = 250.0
            srv.snapshot["agents"][0]["completion_seq"] = 4
            await term.refresh()
            assert states.read_state(s1)["state"] == states.DONE and states.read_state(s1)["ts"] == 250.0
            # Same agent starts a brand-new session UUID in the same pane -> resets agent_session & transcript:
            states.write_state(s1, {**states.read_state(s1), "transcript": "/old/transcript.jsonl"})
            cur_now[0] = 260.0
            srv.snapshot["agents"][0]["agent_session"] = {"kind": "id", "value": UUID_C}
            srv.snapshot["agents"][0]["agent_status"] = "idle"
            await term.refresh()
            replaced = states.read_state(s1)
            assert replaced["agent_session"] == UUID_C and "transcript" not in replaced
        finally:
            await srv.close()

    asyncio.run(check_local())

    # 3. Remote Herdr `"unknown"` status refuses close, mismatched `connect` vs `machine` refuses trust,
    #    and `<host>:herdr` focus tag marks active row focused and clears unseen DONE:
    snap = {
        "protocol": 22,
        "focused_pane_id": "w1:p1",
        "workspaces": [{"workspace_id": "w1", "number": 1, "label": "gpu-main", "active_tab_id": "w1:t1"}],
        "tabs": [{"tab_id": "w1:t1", "workspace_id": "w1", "number": 1, "label": "t1", "focused": True}],
        "panes": [{"pane_id": "w1:p1", "workspace_id": "w1", "tab_id": "w1:t1", "focused": True, "cwd": "/x", "title": "c"}],
        "agents": [{"pane_id": "w1:p1", "agent": "claude", "agent_status": "unknown", "agent_session": {"kind": "id", "value": UUID_A}, "completion_seq": 1}],
    }
    monkeypatch.setattr(
        herdr_cli, "saved_machines",
        lambda timeout=5.0: [{"id": "m1", "label": "cthgpu", "target": "cthgpu", "session": "default", "enabled": True}],
    )
    monkeypatch.setattr(herdr_cli, "machine_snapshot", lambda m, timeout=15.0: (snap, 0, ""))
    monkeypatch.setattr(trusted, "in_tailnet", lambda conn, **kw: conn[-1] in ("trusted-box", "cthgpu"))

    # Mismatched explicit connect (`trusted-box`) vs Herdr machine (`cthgpu`) MUST fail trust check:
    (h_mismatch,) = remote.load_hosts({
        "remote": {"trusted": "tailscale", "hosts": [{"name": "cthgpu", "type": "herdr", "connect": ["ssh", "trusted-box"]}]}
    }, log=lambda *a, **k: None)
    assert h_mismatch.check_trust() is False

    (h_ok,) = remote.load_hosts({
        "remote": {"trusted": True, "hosts": [{"name": "cthgpu", "type": "herdr"}]}
    }, log=lambda *a, **k: None)
    monkeypatch.setattr(h_ok, "_probe_remote_bus", lambda: (False, [], ""))
    assert h_ok.scan(now=300.0) is True
    assert h_ok.rows["herdr-w1-p1"]["status_known"] is False
    assert trusted.close_pane(h_ok, h_ok.rows["herdr-w1-p1"]) is not None

    # Completion retention + `<host>:herdr` focus tag clearing unseen DONE:
    snap["agents"][0]["agent_status"] = "idle"
    snap["agents"][0]["completion_seq"] = 2
    assert h_ok.scan(now=310.0) is True
    assert h_ok.rows["herdr-w1-p1"]["state"] == states.DONE and h_ok.rows["herdr-w1-p1"]["since"] == 310.0
    # Next idle scan preserves DONE and 310.0 timestamp:
    assert h_ok.scan(now=320.0) is True
    assert h_ok.rows["herdr-w1-p1"]["state"] == states.DONE and h_ok.rows["herdr-w1-p1"]["since"] == 310.0

    last_focus: dict[str, float] = {}
    done_at: dict[str, float | None] = {}
    unfocused_rows = daemon.remote_panel_rows([h_ok], 325.0, 100.0, "", last_focus, set(), done_at, set(), False)
    assert unfocused_rows[0]["unseen"] is True and unfocused_rows[0]["focused"] is False
    focused_rows = daemon.remote_panel_rows([h_ok], 326.0, 100.0, "cthgpu:herdr", last_focus, set(), done_at, set(), False)
    assert focused_rows[0]["focused"] is True and focused_rows[0]["unseen"] is False

    # Consecutive DONE -> DONE completion_seq bump after viewing refreshes `since` through `h.scan()` and lights unseen again:
    snap["agents"][0]["completion_seq"] = 3
    assert h_ok.scan(now=340.0) is True
    assert h_ok.rows["herdr-w1-p1"]["state"] == states.DONE and h_ok.rows["herdr-w1-p1"]["since"] == 340.0
    rows_after_2nd = daemon.remote_panel_rows([h_ok], 341.0, 100.0, "", last_focus, set(), done_at, set(), False)
    assert rows_after_2nd[0]["unseen"] is True

    # Changed waiting question refreshes `since` through `h.scan()`:
    prompt_lines = [["Allow first command?"]]
    monkeypatch.setattr(herdr_cli, "machine_pane_read", lambda m, pid, lines=60, timeout=10.0: prompt_lines[0])
    snap["agents"][0]["agent_status"] = "blocked"
    assert h_ok.scan(now=350.0) is True
    assert h_ok.rows["herdr-w1-p1"]["since"] == 350.0
    assert h_ok.scan(now=355.0) is True
    assert h_ok.rows["herdr-w1-p1"]["since"] == 350.0
    prompt_lines[0] = ["Allow second command?"]
    assert h_ok.scan(now=360.0) is True
    assert h_ok.rows["herdr-w1-p1"]["since"] == 360.0 and "second command" in h_ok.rows["herdr-w1-p1"]["question"]

    # Empty `saved_machines()` fails closed in `HerdrRemoteHost.check_trust()`:
    monkeypatch.setattr(herdr_cli, "saved_machines", lambda timeout=5.0: [])
    assert h_ok.check_trust() is False

    # Unresolved `ssh -G` with extra flags (`-p 2222`) fails closed against bare saved target:
    monkeypatch.setattr(
        herdr_cli, "saved_machines",
        lambda timeout=5.0: [{"id": "m1", "label": "cthgpu", "target": "cthgpu", "session": "default", "enabled": True}],
    )
    monkeypatch.setattr(remote, "ssh_destination", lambda argv: None)
    (h_port,) = remote.load_hosts({
        "remote": {"trusted": True, "hosts": [{"name": "cthgpu", "type": "herdr", "connect": ["ssh", "-p", "2222", "cthgpu"]}]}
    }, log=lambda *a, **k: None)
    assert h_port.check_trust() is False


def test_iterm2_hd_ssh_herdr_client_reuse_reconnect_sleep_and_focus_tag(monkeypatch):
    # 1. Command-line helpers (`env -u ... herdr --remote` and `hd-ssh` wrapper variants):
    assert is_remote_herdr_client_cmdline(
        "env -u HERDR_ENV -u HERDR_PANE herdr --remote cthgpu", target="cthgpu", session="default",
    )
    assert is_hd_ssh_client_cmdline("/bin/zsh /Users/u/.local/bin/hd-ssh cthgpu", target="cthgpu", session="default")
    assert is_hd_ssh_client_cmdline(
        "hd-ssh --allow-nested -x --remote-keybindings local cthgpu dev", target="cthgpu", session="dev",
    )
    assert is_hd_ssh_client_cmdline("hd-ssh cthgpu --session dev", target="cthgpu", session="dev")
    assert not is_hd_ssh_client_cmdline("hd-ssh cthgpu dev", target="cthgpu", session="default")
    assert not is_hd_ssh_client_cmdline("hd-ssh rad-d6", target="cthgpu", session="default")
    assert not is_hd_ssh_client_cmdline("hd-ssh cthgpu --shell", target="cthgpu")
    assert not is_hd_ssh_client_cmdline("hd-ssh cthgpu --cmd 'htop'", target="cthgpu")
    assert not is_hd_ssh_client_cmdline("hd-ssh cthgpu ls -la", target="cthgpu")
    assert not is_hd_ssh_client_cmdline("hd-ssh --help", target="cthgpu")

    snap = {
        "protocol": 22,
        "focused_pane_id": "w1:p1",
        "workspaces": [{"workspace_id": "w1", "number": 1, "label": "main", "active_tab_id": "w1:t1"}],
        "tabs": [{"tab_id": "w1:t1", "workspace_id": "w1", "number": 1, "label": "t1", "focused": True}],
        "panes": [{"pane_id": "w1:p1", "workspace_id": "w1", "tab_id": "w1:t1", "focused": True, "cwd": "/x", "title": "c"}],
        "agents": [{"pane_id": "w1:p1", "agent": "claude", "agent_status": "idle", "agent_session": {"kind": "id", "value": UUID_A}, "completion_seq": 1}],
    }
    focused_panes: list[tuple[str, str]] = []
    monkeypatch.setattr(
        herdr_cli, "saved_machines",
        lambda timeout=5.0: [
            {"id": "m1", "label": "cthgpu", "target": "cthgpu", "session": "default", "enabled": True},
            {"id": "m2", "label": "rad-d6", "target": "rad-d6", "session": "default", "enabled": True},
        ],
    )
    monkeypatch.setattr(herdr_cli, "machine_snapshot", lambda m, timeout=15.0: (snap, 0, ""))
    monkeypatch.setattr(
        herdr_cli, "machine_focus_pane",
        lambda m, pid, **kw: focused_panes.append((m, pid)) is None or True,
    )
    monkeypatch.setattr(wezterm_cli, "gui_socket_and_pid", lambda: (None, None))
    monkeypatch.setattr(wezterm_cli, "snapshot", lambda sock_info=None: asyncio.sleep(0, result=([], None, "default", None)))
    monkeypatch.setattr(daemon, "log", lambda *a, **k: None)

    hosts = remote.load_hosts({
        "remote": {
            "trusted": True,
            "hosts": [
                {"name": "cthgpu", "type": "herdr"},
                {"name": "rad-d6", "type": "herdr", "os": "windows"},
            ],
        },
    }, log=lambda *a, **k: None)
    h_gpu, h_win = hosts
    monkeypatch.setattr(h_gpu, "_probe_remote_bus", lambda: (False, [], ""))
    assert h_gpu.scan(now=100.0) is True
    row = h_gpu.rows["herdr-w1-p1"]

    # 2. Connected `hd-ssh cthgpu` tab where iTerm2 commandLine is `/opt/homebrew/bin/herdr client`
    #    (both untagged and already tagged) + earlier disconnected tagged shell tab:
    s_old_shell = "IT-OLD-SHELL"
    s_local_hd = "IT-LOCAL-HERDR"
    s_gpu_hd = "IT-GPU-CLIENT"
    prim = FakePrimaryBackend([
        (s_old_shell, "zsh", "-zsh"),
        (s_local_hd, "herdr", "herdr"),
        (s_gpu_hd, "herdr", "/opt/homebrew/bin/herdr client"),
    ])
    prim._data[s_old_shell]["tty"] = "/dev/ttys010"
    prim._data[s_local_hd]["tty"] = "/dev/ttys013"
    prim._data[s_gpu_hd]["tty"] = "/dev/ttys021"
    prim.tags[s_old_shell] = "cthgpu:herdr"

    tty_ps_map = {
        "/dev/ttys010": ["-zsh"],
        "/dev/ttys013": ["herdr", "ssh -C -F /tmp/herdr cthgpu"],
        "/dev/ttys021": [
            "/bin/zsh /Users/u/.local/bin/hd-ssh cthgpu",
            "herdr --remote cthgpu",
            "/opt/homebrew/bin/herdr client",
            "ssh -C -F /tmp/herdr cthgpu",
        ],
    }
    ps_calls: list[set[str]] = []

    def fake_tty_cmds(ttys: set[str]) -> dict[str, list[str]]:
        ps_calls.append(set(ttys))
        return {t: tty_ps_map.get(t, []) for t in ttys}

    monkeypatch.setattr(remote, "local_tty_commands", fake_tty_cmds)

    remote_tabs: dict[str, str] = {s_old_shell: "cthgpu:herdr"}
    # Live `herdr client` tab (`s_gpu_hd`) wins over disconnected shell (`s_old_shell`),
    # sets tag `cthgpu:herdr`, clears duplicate tag on `s_old_shell`, and sends zero stdin text:
    assert asyncio.run(daemon.raise_remote(prim, h_gpu, row, remote_tabs, hosts=hosts)) is True
    assert prim.activated == [s_gpu_hd]
    assert prim.sent == []
    assert prim.tags[s_gpu_hd] == "cthgpu:herdr"
    assert prim.tags[s_old_shell] == ""
    assert remote_tabs[s_gpu_hd] == "cthgpu:herdr"
    assert remote_tabs[s_old_shell] == ""
    assert len(ps_calls) == 1  # single batched `ps` call

    # Second click while `s_gpu_hd` is already tagged `cthgpu:herdr` reuses `s_gpu_hd` cleanly:
    assert asyncio.run(daemon.raise_remote(prim, h_gpu, row, remote_tabs, hosts=hosts)) is True
    assert prim.activated == [s_gpu_hd, s_gpu_hd]
    assert prim.sent == []
    assert prim.tags[s_gpu_hd] == "cthgpu:herdr"

    # 3. `hd-ssh cthgpu` during its 2..5 s reconnect sleep (`jobName="zsh"`, `commandLine="/bin/zsh .../hd-ssh cthgpu"`):
    #    activates tab without typing `herdr --remote cthgpu\n` into `hd-ssh`'s retry prompt!
    prim._data[s_gpu_hd]["job_name"] = "zsh"
    prim._data[s_gpu_hd]["command_line"] = "/bin/zsh /Users/u/.local/bin/hd-ssh cthgpu"
    tty_ps_map["/dev/ttys021"] = ["/bin/zsh /Users/u/.local/bin/hd-ssh cthgpu"]
    assert asyncio.run(daemon.raise_remote(prim, h_gpu, row, remote_tabs, hosts=hosts)) is True
    assert prim.activated[-1] == s_gpu_hd
    assert prim.sent == []
    assert prim.tags[s_gpu_hd] == "cthgpu:herdr"

    # 4. Stale tag when user ran `hd-ssh rad-d6` (or `hd-ssh cthgpu --shell`) in a tab tagged `cthgpu:herdr`:
    #    must drop `cthgpu:herdr` tag instead of typing `herdr --remote cthgpu` into `hd-ssh`!
    s_plain = "IT-PLAIN-ZSH"
    prim2 = FakePrimaryBackend([
        ("IT-OTHER-HD", "zsh", "/bin/zsh /Users/u/.local/bin/hd-ssh rad-d6"),
        (s_plain, "zsh", "-zsh"),
    ])
    prim2._data["IT-OTHER-HD"]["tty"] = "/dev/ttys030"
    prim2._data[s_plain]["tty"] = "/dev/ttys031"
    prim2.tags["IT-OTHER-HD"] = "cthgpu:herdr"
    prim2.tags[s_plain] = "cthgpu:herdr"
    tty_ps_map["/dev/ttys030"] = ["/bin/zsh /Users/u/.local/bin/hd-ssh rad-d6"]
    tty_ps_map["/dev/ttys031"] = ["-zsh"]
    rt2 = {"IT-OTHER-HD": "cthgpu:herdr", s_plain: "cthgpu:herdr"}
    assert asyncio.run(daemon.raise_remote(prim2, h_gpu, row, rt2, hosts=hosts)) is True
    assert prim2.tags["IT-OTHER-HD"] == ""
    assert prim2.activated == [s_plain]
    assert prim2.sent == [(s_plain, "herdr --remote cthgpu\n")]

    # 5. Focus tracking (`_resolve_iterm_herdr_focus_tag`) for `herdr client` (tagged + untagged + PID cache):
    prim._data[s_gpu_hd]["job_name"] = "herdr"
    prim._data[s_gpu_hd]["command_line"] = "/opt/homebrew/bin/herdr client"
    prim._data[s_gpu_hd]["job_pid"] = 7001
    tty_ps_map["/dev/ttys021"] = [
        "/bin/zsh /Users/u/.local/bin/hd-ssh cthgpu",
        "herdr --remote cthgpu",
        "/opt/homebrew/bin/herdr client",
    ]
    ps_calls.clear()
    f_cache: dict[str, tuple] = {}
    # Tagged `cthgpu:herdr` with `herdr client`: resolves to `cthgpu:herdr` and caches for WZ_REVALIDATE_S:
    assert asyncio.run(
        daemon._resolve_iterm_herdr_focus_tag(prim, s_gpu_hd, "cthgpu:herdr", hosts, f_cache, 500.0)
    ) == "cthgpu:herdr"
    assert len(ps_calls) == 1
    assert asyncio.run(
        daemon._resolve_iterm_herdr_focus_tag(prim, s_gpu_hd, "cthgpu:herdr", hosts, f_cache, 505.0)
    ) == "cthgpu:herdr"
    assert len(ps_calls) == 1  # cached by job_pid!

    # Untagged manually-opened `hd-ssh cthgpu` tab ALSO resolves `cthgpu:herdr` on focus:
    f_cache_untagged: dict[str, tuple] = {}
    assert asyncio.run(
        daemon._resolve_iterm_herdr_focus_tag(prim, s_gpu_hd, "", hosts, f_cache_untagged, 506.0)
    ) == "cthgpu:herdr"

    # Local `herdr` tab never reports remote focus, and non-Herdr SSH/tmux tags pass through untouched:
    assert asyncio.run(
        daemon._resolve_iterm_herdr_focus_tag(prim, s_local_hd, "", hosts, f_cache, 507.0)
    ) == ""
    assert asyncio.run(
        daemon._resolve_iterm_herdr_focus_tag(prim, s_old_shell, "cthgpu:a", hosts, f_cache, 507.0)
    ) == "cthgpu:a"

    # During `hd-ssh` disconnected reconnect sleep or after host removal, focus tag clears to `""`:
    prim._data[s_gpu_hd]["job_name"] = "zsh"
    prim._data[s_gpu_hd]["command_line"] = "/bin/zsh /Users/u/.local/bin/hd-ssh cthgpu"
    assert asyncio.run(
        daemon._resolve_iterm_herdr_focus_tag(prim, s_gpu_hd, "cthgpu:herdr", hosts, f_cache, 508.0)
    ) == ""
    prim._data[s_gpu_hd]["job_name"] = "herdr"
    prim._data[s_gpu_hd]["command_line"] = "/opt/homebrew/bin/herdr client"
    assert asyncio.run(
        daemon._resolve_iterm_herdr_focus_tag(prim, s_gpu_hd, "cthgpu:herdr", [h_win], f_cache, 509.0)
    ) == ""

    # 6. Round 1 regressions:
    #    - `RECONNECT_WRAPPERS` stays untouched so tmux `_tagged_pane_disposition` marks `hd-ssh` stale;
    #    - connected `herdr` client beats an earlier sleeping `hd-ssh` wrapper;
    #    - `-fish` login shell still qualifies for `"reconnect"`;
    #    - WezTerm `p_job == "ssh"` (when `tty_foreground_job` picks `ssh` child) still matches connected Herdr client;
    #    - stale `cthgpu:herdr` tag discovers `rad-d6:herdr` focus when tab switched to `hd-ssh rad-d6`;
    #    - non-Herdr tmux host with a tmux session literally named `herdr` (`tmuxbox:herdr`) keeps its focus tag!
    (h_tmux,) = remote.load_hosts({
        "remote": {"trusted": True, "hosts": [{"name": "tmuxbox", "connect": ["ssh", "tmuxbox"]}]}
    }, log=lambda *a, **k: None)
    assert daemon._tagged_pane_disposition("hd-ssh", "/dev/ttys099", h_tmux, "main", set(), set()) == "stale"
    assert asyncio.run(
        daemon._resolve_iterm_herdr_focus_tag(prim, s_old_shell, "tmuxbox:herdr", [h_gpu, h_tmux], f_cache, 510.0)
    ) == "tmuxbox:herdr"

    # Stale `cthgpu:herdr` tag on tab now connected to `rad-d6` resolves `rad-d6:herdr`:
    tty_ps_map["/dev/ttys021"] = ["herdr --remote rad-d6", "/opt/homebrew/bin/herdr client"]
    prim._data[s_gpu_hd]["job_pid"] = 7002
    assert asyncio.run(
        daemon._resolve_iterm_herdr_focus_tag(prim, s_gpu_hd, "cthgpu:herdr", hosts, f_cache, 511.0)
    ) == "rad-d6:herdr"

    # Connected client (`IT-CONNECTED`) beats earlier sleeping `hd-ssh` wrapper (`IT-SLEEP-WRAPPER`),
    # and `-fish` login shell reconnects when no active client/wrapper exists:
    prim3 = FakePrimaryBackend([
        ("IT-SLEEP-WRAPPER", "zsh", "/bin/zsh /Users/u/.local/bin/hd-ssh cthgpu"),
        ("IT-CONNECTED", "ssh", "ssh -C -F /tmp/herdr cthgpu"),
    ])
    prim3._data["IT-SLEEP-WRAPPER"]["tty"] = "/dev/ttys040"
    prim3._data["IT-CONNECTED"]["tty"] = "/dev/ttys041"
    prim3.tags["IT-SLEEP-WRAPPER"] = "cthgpu:herdr"
    tty_ps_map["/dev/ttys040"] = ["/bin/zsh /Users/u/.local/bin/hd-ssh cthgpu"]
    tty_ps_map["/dev/ttys041"] = ["herdr --remote cthgpu", "/opt/homebrew/bin/herdr client", "ssh -C -F /tmp/herdr cthgpu"]
    rt3 = {"IT-SLEEP-WRAPPER": "cthgpu:herdr"}
    assert asyncio.run(daemon.raise_remote(prim3, h_gpu, row, rt3, hosts=hosts)) is True
    assert prim3.activated == ["IT-CONNECTED"]
    assert prim3.tags["IT-SLEEP-WRAPPER"] == "" and prim3.tags["IT-CONNECTED"] == "cthgpu:herdr"

    prim_fish = FakePrimaryBackend([("IT-FISH", "fish", "-fish")])
    prim_fish._data["IT-FISH"]["tty"] = "/dev/ttys042"
    prim_fish.tags["IT-FISH"] = "cthgpu:herdr"
    tty_ps_map["/dev/ttys042"] = ["-fish"]
    assert asyncio.run(daemon.raise_remote(prim_fish, h_gpu, row, {"IT-FISH": "cthgpu:herdr"}, hosts=hosts)) is True
    assert prim_fish.sent == [("IT-FISH", "herdr --remote cthgpu\n")]

    # WezTerm pane where `tty_foreground_job` reports `"ssh"` (due to `ssh -C` child) keeps tag and activates:
    wp_ssh = wezterm_cli.WezPane(
        sid="wz-700-1", gui_pid=700, pane_id=1, window_id=0, tab_id=0,
        workspace="default", tty="/dev/ttys041", cwd="/Users/u", title="cthgpu", is_active=True,
    )
    wz_act: list[int] = []
    monkeypatch.setattr(wezterm_cli, "gui_socket_and_pid", lambda: (Path("/tmp/fake-wz-sock"), 700))
    monkeypatch.setattr(wezterm_cli, "pid_alive", lambda pid: pid == 700)
    monkeypatch.setattr(wezterm_cli, "snapshot", lambda sock_info=None: asyncio.sleep(0, result=([wp_ssh], wp_ssh.sid, "default", 700)))
    monkeypatch.setattr(wezterm_cli, "tty_foreground_job", lambda tty: "ssh")
    monkeypatch.setattr(wezterm_cli, "activate_pane", lambda pid, **kw: asyncio.sleep(0, result=(wz_act.append(pid) is None or True)))
    monkeypatch.setattr(wezterm_cli, "save_remote_tabs", lambda rt: None)
    rt_wz = {"wz-700-1": "cthgpu:herdr"}
    assert asyncio.run(daemon.raise_remote(None, h_gpu, row, rt_wz, hosts=hosts)) is True
    assert wz_act == [1] and rt_wz["wz-700-1"] == "cthgpu:herdr"

    # 7. Round 2 regressions:
    #    - duplicate lower-tier tags occurring AFTER a connected tab are cleared too;
    #    - connected client beats a sleeping wrapper across terminals even when `host.terminal == "wezterm"`;
    #    - `-fish` login shell reconnects in both WezTerm (`tty_foreground_job == "-fish"`) and iTerm2 (`job_name == "-fish"`);
    #    - cached multi-host TTY matches resolve immediately when `focus_tag` is assigned!
    prim_order = FakePrimaryBackend([
        ("IT-FIRST-CONN", "herdr", "/opt/homebrew/bin/herdr client"),
        ("IT-TRAILING-SHELL", "-fish", "-fish"),
    ])
    prim_order._data["IT-FIRST-CONN"]["tty"] = "/dev/ttys041"
    prim_order._data["IT-TRAILING-SHELL"]["tty"] = "/dev/ttys042"
    prim_order.tags["IT-FIRST-CONN"] = "cthgpu:herdr"
    prim_order.tags["IT-TRAILING-SHELL"] = "cthgpu:herdr"
    rt_order = {"IT-FIRST-CONN": "cthgpu:herdr", "IT-TRAILING-SHELL": "cthgpu:herdr"}
    monkeypatch.setattr(wezterm_cli, "gui_socket_and_pid", lambda: (None, None))
    monkeypatch.setattr(wezterm_cli, "snapshot", lambda sock_info=None: asyncio.sleep(0, result=([], None, "default", None)))
    assert asyncio.run(daemon.raise_remote(prim_order, h_gpu, row, rt_order, hosts=hosts)) is True
    assert prim_order.activated == ["IT-FIRST-CONN"]
    assert prim_order.tags["IT-TRAILING-SHELL"] == "" and rt_order["IT-TRAILING-SHELL"] == ""

    # Connected iTerm2 client beats sleeping WezTerm `hd-ssh` wrapper even when `h_gpu.terminal == "wezterm"`:
    wp_sleep = wezterm_cli.WezPane(
        sid="wz-700-2", gui_pid=700, pane_id=2, window_id=0, tab_id=0,
        workspace="default", tty="/dev/ttys040", cwd="/Users/u", title="cthgpu", is_active=True,
    )
    monkeypatch.setattr(wezterm_cli, "gui_socket_and_pid", lambda: (Path("/tmp/fake-wz-sock"), 700))
    monkeypatch.setattr(wezterm_cli, "snapshot", lambda sock_info=None: asyncio.sleep(0, result=([wp_sleep], wp_sleep.sid, "default", 700)))
    monkeypatch.setattr(wezterm_cli, "tty_foreground_job", lambda tty: "hd-ssh")
    h_gpu.terminal = "wezterm"
    try:
        assert asyncio.run(daemon.raise_remote(prim_order, h_gpu, row, {"wz-700-2": "cthgpu:herdr"}, hosts=hosts)) is True
        assert prim_order.activated[-1] == "IT-FIRST-CONN"
    finally:
        h_gpu.terminal = "auto"

    # WezTerm `-fish` login shell reconnects instead of losing its tag:
    wp_fish = wezterm_cli.WezPane(
        sid="wz-700-3", gui_pid=700, pane_id=3, window_id=0, tab_id=0,
        workspace="default", tty="/dev/ttys042", cwd="/Users/u", title="fish", is_active=True,
    )
    wz_sent: list[tuple[int, str]] = []
    monkeypatch.setattr(wezterm_cli, "snapshot", lambda sock_info=None: asyncio.sleep(0, result=([wp_fish], wp_fish.sid, "default", 700)))
    monkeypatch.setattr(wezterm_cli, "tty_foreground_job", lambda tty: "-fish")
    monkeypatch.setattr(wezterm_cli, "send_text", lambda pid, txt, **kw: asyncio.sleep(0, result=(wz_sent.append((pid, txt)) is None or True)))
    monkeypatch.setattr(wezterm_cli, "socket_for_sid", lambda sid: (Path("/tmp/fake-wz-sock"), 700))
    rt_wz_fish = {"wz-700-3": "cthgpu:herdr"}
    assert asyncio.run(daemon.raise_remote(None, h_gpu, row, rt_wz_fish, hosts=hosts)) is True
    assert wz_sent == [(3, "herdr --remote cthgpu\n")] and rt_wz_fish["wz-700-3"] == "cthgpu:herdr"

    # Cached multi-host TTY matches resolve immediately when `focus_tag` changes from `""` to `"cthgpu-dup:herdr"`:
    (h_gpu_dup,) = remote.load_hosts({
        "remote": {"trusted": True, "hosts": [{"name": "cthgpu-dup", "type": "herdr", "machine": "cthgpu"}]}
    }, log=lambda *a, **k: None)
    tty_ps_map["/dev/ttys041"] = ["herdr --remote cthgpu", "/opt/homebrew/bin/herdr client"]
    dup_cache: dict[str, tuple] = {}
    ps_calls.clear()
    assert asyncio.run(
        daemon._resolve_iterm_herdr_focus_tag(prim_order, "IT-FIRST-CONN", "", [h_gpu, h_gpu_dup], dup_cache, 600.0)
    ) == ""
    assert len(ps_calls) == 1
    assert asyncio.run(
        daemon._resolve_iterm_herdr_focus_tag(prim_order, "IT-FIRST-CONN", "cthgpu-dup:herdr", [h_gpu, h_gpu_dup], dup_cache, 601.0)
    ) == "cthgpu-dup:herdr"
    assert len(ps_calls) == 1


def test_herdr_codex_authoritative_status_and_blocker_question(tmp_path, monkeypatch):
    """Local Herdr Codex panes stay authoritative over stale Codex hooks, preserve usage-limit waits,
    and populate hover `question` text from `pane.read` when blocked."""
    import time

    monkeypatch.setattr(states, "STATE_DIR", tmp_path / "state")
    states.STATE_DIR.mkdir(parents=True)
    sock = tmp_path / "herdr.sock"
    sock.write_text("", encoding="utf-8")
    srv_id = states.herdr_server_id(sock)
    sid = states.make_herdr_sid(srv_id, "w1:p1")
    sess_id = "01a26801-e92e-79f0-904a-a76e013c6f35"

    cur_status = {"agent_status": "working", "completion_seq": 1}
    screen_reads: list[str] = []

    async def fake_rpc(_sock, method, params=None, **_kw):
        if method == "session.snapshot":
            return {
                "snapshot": {
                    "protocol": 22,
                    "focused_pane_id": "w1:p1",
                    "workspaces": [{"workspace_id": "w1", "number": 1, "label": "proj", "active_tab_id": "w1:t1"}],
                    "tabs": [{"tab_id": "w1:t1", "workspace_id": "w1", "number": 1, "label": "codex", "focused": True}],
                    "panes": [{
                        "pane_id": "w1:p1", "workspace_id": "w1", "tab_id": "w1:t1", "focused": True,
                        "agent": "codex", "agent_status": cur_status["agent_status"],
                        "cwd": "/tmp/proj", "terminal_title_stripped": "codex",
                    }],
                    "agents": [{
                        "pane_id": "w1:p1", "workspace_id": "w1", "tab_id": "w1:t1", "agent": "codex",
                        "agent_status": cur_status["agent_status"],
                        "completion_seq": cur_status["completion_seq"],
                        "agent_session": {"agent": "codex", "kind": "id", "source": "herdr:codex", "value": sess_id},
                    }],
                }
            }
        if method == "pane.read":
            screen_reads.append(str((params or {}).get("pane_id")))
            return {"read": {"text": "Run rm -rf build?\nallow command?   [y/n]\n"}}
        return {}

    monkeypatch.setattr(herdr_cli, "discover_sockets", lambda **_kw: [sock])
    monkeypatch.setattr(herdr_cli, "socket_rpc", fake_rpc)

    hb = HerdrBackend(home=tmp_path)
    # 1. Seed a stale Codex hook record (`event="UserPromptSubmit"`, `state="working"`, 10s old) —
    #    previously this locked out `herdr_sync` forever!
    states.write_state(sid, {
        "iterm": sid, "agent": "codex", "state": states.WORKING, "detail": "",
        "event": "UserPromptSubmit", "ts": time.time() - 10.0, "agent_session": sess_id, "cwd": "/tmp/proj",
    })
    cur_status["agent_status"] = "idle"
    asyncio.run(hb.refresh())
    st1 = states.read_state(sid)
    assert st1["state"] == states.IDLE and st1["event"] == "herdr_sync"

    # 2. Herdr detects `blocked` -> state flips to WAITING and `pane.read` populates hover `question`,
    #    and refreshes `question` after cooldown if a second prompt replaces it.
    prompt_text = {"val": "Run rm -rf build?\nallow command?   [y/n]\n"}

    async def fake_rpc_dyn(_sock, method, params=None, **_kw):
        if method == "pane.read":
            screen_reads.append(str((params or {}).get("pane_id")))
            return {"read": {"text": prompt_text["val"]}}
        return await fake_rpc(_sock, method, params=params, **_kw)

    monkeypatch.setattr(herdr_cli, "socket_rpc", fake_rpc_dyn)
    cur_status["agent_status"] = "blocked"
    asyncio.run(hb.refresh())
    st2 = states.read_state(sid)
    assert st2["state"] == states.WAITING and st2["detail"] == "blocked"
    assert "allow command?" in (st2.get("question") or "")
    assert len(screen_reads) == 1

    prompt_text["val"] = "Delete temp?\nallow command?   [y/n]\n"
    hb._blocker_q_ts[sid] = 0.0  # expire cooldown
    asyncio.run(hb.refresh())
    st2b = states.read_state(sid)
    assert "Delete temp?" in (st2b.get("question") or "")
    assert len(screen_reads) == 2

    # 3. Fresh Codex PermissionRequest hook WAITING prompt is NOT overwritten by a conflicting Herdr `working` snapshot!
    states.write_state(sid, {
        "iterm": sid, "agent": "codex", "state": states.WAITING, "detail": "approve Bash",
        "event": "PermissionRequest", "ts": time.time() + 0.5, "agent_session": sess_id,
        "cwd": "/tmp/proj", "question": "Allow Bash: pytest",
    })
    cur_status["agent_status"] = "working"
    asyncio.run(hb.refresh())
    st_hook = states.read_state(sid)
    assert st_hook["state"] == states.WAITING and st_hook.get("question") == "Allow Bash: pytest"

    # Once hook ages past 3s, Herdr `working` clears WAITING and `question`.
    states.write_state(sid, {**st_hook, "ts": time.time() - 5.0})
    asyncio.run(hb.refresh())
    st3 = states.read_state(sid)
    assert st3["state"] == states.WORKING and "question" not in st3

    # 4. Rollout usage-limit wait (`codex_turn_end`) is preserved while Herdr reports `idle`, on a
    #    `completion_seq` bump for that aborted turn, AND against a lagging `working` snapshot (<3s);
    #    cleared once aged past 3s and Herdr sees a real new `working` turn!
    states.write_state(sid, {
        "iterm": sid, "agent": "codex", "state": states.WAITING, "detail": "usage limit",
        "event": "codex_turn_end", "ts": time.time(), "agent_session": sess_id,
        "cwd": "/tmp/proj", "question": "5h limit reached", "resets_at": time.time() + 300,
    })
    cur_status["agent_status"] = "idle"
    cur_status["completion_seq"] = 2
    asyncio.run(hb.refresh())
    st4 = states.read_state(sid)
    assert st4["state"] == states.WAITING and st4["detail"] == "usage limit" and st4.get("resets_at")

    cur_status["agent_status"] = "working"
    asyncio.run(hb.refresh())
    st4b = states.read_state(sid)
    assert st4b["state"] == states.WAITING and st4b["detail"] == "usage limit"

    states.write_state(sid, {**st4b, "ts": time.time() - 5.0})
    asyncio.run(hb.refresh())
    st5 = states.read_state(sid)
    assert st5["state"] == states.WORKING and "resets_at" not in st5 and "question" not in st5

    # 5. Daemon `_scan_codex_turn` works for both iTerm2 UUIDs and Herdr `hd-*` IDs, requires real
    #    `completed_at` for Herdr IDLE/DONE/blocked promotion, and deduplicates via `codex_limit_seen`.
    now_t = 1_800_000_000.0
    rollout = tmp_path / "rollout.jsonl"
    rollout.write_text("", encoding="utf-8")
    seen_limits: set[tuple[str, float]] = set()
    monkeypatch.setattr(states, "codex_last_turn", lambda _p: {"completed_at": now_t - 10.0})
    monkeypatch.setattr(states, "codex_turn_state", lambda _t: (states.WAITING, "usage limit", "limit hit"))
    monkeypatch.setattr(states, "codex_resets_at", lambda _p: now_t + 3600.0)

    # Plain iTerm2 UUID in IDLE is ignored (no AttributeError!), WORKING is updated:
    iterm_idle = {"agent": "codex", "state": states.IDLE, "event": "Stop", "ts": now_t - 20.0, "agent_session": sess_id}
    assert daemon._scan_codex_turn("11111111-1111-1111-1111-111111111111", iterm_idle, rollout, now_t, seen_limits) == (None, None)

    # Herdr `hd-*` pane in `herdr_sync` IDLE promotes fresh usage-limit wait and returns dedup key:
    hd_idle = {"agent": "codex", "state": states.IDLE, "event": "herdr_sync", "ts": now_t - 5.0, "agent_session": sess_id}
    new_rec, sk = daemon._scan_codex_turn(sid, hd_idle, rollout, now_t, seen_limits)
    assert new_rec is not None and new_rec["state"] == states.WAITING and new_rec["resets_at"] == now_t + 3600.0
    assert sk == (sess_id, round(now_t - 10.0, 3))
    # Caller only adds `sk` after write succeeds; once added, both IDLE and WORKING scans skip the same limit:
    seen_limits.add(sk)
    assert daemon._scan_codex_turn(sid, hd_idle, rollout, now_t, seen_limits) == (None, None)
    hd_work = {**hd_idle, "state": states.WORKING}
    assert daemon._scan_codex_turn(sid, hd_work, rollout, now_t, seen_limits) == (None, None)

    # Missing `completed_at` is rejected on Herdr IDLE promotion (never re-triggers stale limit):
    monkeypatch.setattr(states, "codex_last_turn", lambda _p: {"completed_at": None})
    assert daemon._scan_codex_turn(sid, hd_idle, rollout, now_t, set()) == (None, None)





