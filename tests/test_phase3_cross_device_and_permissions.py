"""Regression tests for Codex Phase 2 review fixes (Part A, items 1-10) and Phase 3 features (Part B):
- Windows 10 + WSL2 full parity (npm Claude, native Codex & agy, Windows bus nodes/leads, attach window+pane,
  Windows/WSL trusted actions, outside-tmux close refusal, host device alias, portproxy click-to-raise fallback)
- Zero-capture agy team join (local discover_daemon/resolve_token without TUI keystrokes, REGISTER_SCRIPT)
- Local WezTerm Stage 3 wiring (WEZTERM_ID_RE/TAB_ID_RE, terminal_session_id, hook.py, term_slot_for,
  WezTermBackend selection & --restore dispatch)
- Hardened Tailscale trust (Expired, ShareeNode, UserID owner check vs tagged devices, trusted_tags &
  default-deny shared/nas tags, tailscale ssh, MagicDNS + /etc/hosts), capability permission tiers
  (observe / peer / full), and LOCAL_PEERPID-authenticated 0600 Unix socket IPC (requests.sock).
"""
from __future__ import annotations

import asyncio
import json
import os
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

from agent_hover import activity, agents, bus, commands, daemon, hook, remote, reopen, states, trusted, wezterm_cli, windows_host
from agent_hover.backends.base import FocusState, PaneInfo

SID_A = "11111111-1111-4111-8111-111111111111"
SID_B = "22222222-2222-4222-8222-222222222222"
SID_C = "33333333-3333-4333-8333-333333333333"
SID_D = "44444444-4444-4444-8444-444444444444"


# ---------------------------------------------------------------------------
# Part A — 10 Codex Phase 2 Review Regression Tests
# ---------------------------------------------------------------------------


def test_part_a1_no_hardcoded_pids_in_phase1_run_sh_test():
    src = (daemon.REPO / "tests" / "test_phase1_fixes.py").read_text(encoding="utf-8")
    assert "88881" not in src
    assert "88882" not in src
    assert "BASH_ENV" in src


def test_part_a2_host_stop_revokes_trust_and_aborts_pending_actions(monkeypatch):
    ran_cmds = []
    h = remote.Host({"name": "gpubox", "connect": ["ssh", "gpubox"], "trusted": True})
    monkeypatch.setattr(h, "_exec_remote", lambda extra, **kw: (ran_cmds.append(extra) or (0, "ok")))
    assert h.check_trust() is True
    assert h.trusted is True

    h.stop()
    assert h._stopped is True
    assert h.trusted is False
    assert h.check_trust() is False
    assert h.run("echo should-not-run") == (None, "host stopped")
    assert ran_cmds == []

    # In-flight _Side and _exec_far_action holding the stopped Host instance must abort safely.
    side = daemon._Side(None, "gpubox:tmux-1-0", [h])
    err = asyncio.run(side.error())
    assert err == "gpubox is not a trusted device"

    notice = [None]
    asyncio.run(
        daemon._exec_far_action(
            h, "tmux-1-0",
            {"action": "close", "session": "gpubox:tmux-1-0", "agent": "claude", "agent_session": SID_A, "last": 10.0},
            hosts=[h], notice_ref=notice,
        )
    )
    assert notice[0] is not None and notice[0]["ok"] is False
    assert "not a trusted device" in notice[0]["text"]
    assert ran_cmds == []


def test_part_a3_startup_check_validates_imports_and_config(tmp_path, monkeypatch):
    cfg_path = tmp_path / "config.json"
    monkeypatch.setattr(states, "HOME", tmp_path)
    monkeypatch.setattr(states, "CONFIG_FILE", cfg_path)

    cfg_path.write_text(json.dumps({
        "terminal": "auto",
        "daemon": {"n_active": 4, "idle_min": 15.0},
        "remote": {
            "trusted": "tailscale",
            "permissions": "peer",
            "hosts": [{"name": "winpc", "os": "windows", "wsl": "Ubuntu", "connect": ["ssh", "winpc"]}],
        },
    }))
    assert daemon.run_startup_check() == 0

    # Invalid config types/values must fail --check before execv.
    for bad in (
        {"daemon": {"n_active": "five"}},
        {"daemon": {"n_active": 0}},
        {"remote": {"permissions": "superadmin"}},
        {"terminal": "kitty"},
        {"agents": {"extra": [123]}},
    ):
        cfg_path.write_text(json.dumps(bad))
        assert daemon.run_startup_check() == 1


def test_part_a4_sigusr1_handler_restored_after_loop_detach(tmp_path, monkeypatch):
    if not hasattr(signal, "SIGUSR1"):
        pytest.skip("SIGUSR1 not supported on this platform")
    prev_handler = signal.getsignal(signal.SIGUSR1)
    prev_managed = daemon._sigusr1_managed
    prev_pending = daemon._pending_reload
    try:
        monkeypatch.setattr(states, "HOME", tmp_path)
        monkeypatch.setattr(states, "CONFIG_FILE", tmp_path / "config.json")
        daemon._sigusr1_managed = True
        daemon._pending_reload = False
        daemon.install_sigusr1_fallback()
        assert signal.getsignal(signal.SIGUSR1) is daemon._note_usr1

        # Simulate an asyncio loop attaching SIGUSR1 and detaching via drop_signal_handlers().
        async def _attach_and_drop():
            loop = asyncio.get_running_loop()
            loop.add_signal_handler(signal.SIGUSR1, lambda: None)
            daemon.drop_signal_handlers()

        asyncio.run(_attach_and_drop())
        assert signal.getsignal(signal.SIGUSR1) is daemon._note_usr1

        # Also verify run_remote_only loop teardown restores _note_usr1 rather than SIG_DFL.
        h = remote.Host({"name": "gpubox", "connect": ["ssh", "gpubox"]})
        monkeypatch.setattr(h, "start", lambda: None)
        monkeypatch.setattr(h, "stop", lambda: None)
        rt = daemon.new_remote_runtime(shared_hosts=False)
        monkeypatch.setattr(daemon, "_acquire_remote_hosts", lambda _rt, config=None: ([h], True))
        args = daemon.build_parser().parse_args([])
        daemon.apply_config(args, {})
        res = asyncio.run(daemon.run_remote_only(args, check_iterm=lambda: True, remote_rt=rt))
        assert res == "iterm2-ready"
        assert signal.getsignal(signal.SIGUSR1) is daemon._note_usr1

        # Sending real SIGUSR1 to self now sets _pending_reload instead of killing the process!
        os.kill(os.getpid(), signal.SIGUSR1)
        assert daemon._pending_reload is True
    finally:
        daemon._pending_reload = prev_pending
        daemon._sigusr1_managed = prev_managed
        signal.signal(signal.SIGUSR1, prev_handler)


def test_part_a5_write_state_pops_cache_without_concurrent_hook_race(tmp_path, monkeypatch):
    state_dir = tmp_path / "state"
    monkeypatch.setattr(states, "HOME", tmp_path)
    monkeypatch.setattr(states, "STATE_DIR", state_dir)
    states._states_cache.clear()

    sid = SID_A
    states.write_state(sid, {"session": sid, "agent": "claude", "state": "idle", "ts": 100.0})
    assert states.read_states()[sid]["state"] == "idle"
    assert str(states.state_path(sid)) in states._states_cache

    # Daemon writes an older update; write_state must pop _states_cache rather than caching its own dict.
    states.write_state(sid, {"session": sid, "agent": "claude", "state": "done", "ts": 101.0})
    assert str(states.state_path(sid)) not in states._states_cache

    # Concurrent external hook atomically replaces the file on disk within the same tick.
    hook_tmp = state_dir / f".{sid}.hook.tmp"
    hook_tmp.write_text(json.dumps({"session": sid, "agent": "claude", "state": "working", "ts": 102.0}))
    os.replace(hook_tmp, states.state_path(sid))

    got = states.read_states()
    assert got[sid]["state"] == "working"
    assert got[sid]["ts"] == 102.0


def test_part_a6_config_watcher_validates_all_field_types_and_preserves_last_good(tmp_path, monkeypatch):
    cfg_path = tmp_path / "config.json"
    monkeypatch.setattr(states, "HOME", tmp_path)
    monkeypatch.setattr(states, "CONFIG_FILE", cfg_path)
    logged = []

    good = {
        "terminal": "iterm2",
        "daemon": {"n_active": 6, "cap_grace_min": 3.0, "idle_min": 10.0, "notify_limit_reset": True},
        "agents": {"extra": ["qwen"]},
        "remote": {"trusted": "tailscale", "permissions": "peer", "hosts": []},
    }
    cfg_path.write_text(json.dumps(good))
    watcher = daemon.ConfigWatcher(log_fn=lambda k, **kw: logged.append((k, kw)))
    assert watcher.config == good

    invalid_payloads = [
        {"daemon": {"n_active": True}},
        {"daemon": {"n_active": 0}},
        {"daemon": {"idle_min": -1}},
        {"daemon": {"reopen": "yes"}},
        {"agents": {"extra": ["ok", 99]}},
        {"remote": {"permissions": ["observe", "sudo"]}},
        {"remote": {"hosts": [{"name": "bad name!", "connect": ["ssh", "x"]}]}},
    ]
    for idx, bad in enumerate(invalid_payloads, start=1):
        cfg_path.write_text(json.dumps(bad) + (" " * idx))
        changed, cur = watcher.poll()
        assert changed is False
        assert cur == good
    assert len([k for k, _ in logged if k == "config_error"]) == len(invalid_payloads)


def test_part_a7_run_reconnecting_watches_config_and_reload_when_hosts_empty_and_iterm_closed(tmp_path, monkeypatch):
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps({"remote": {"hosts": []}}))
    monkeypatch.setattr(states, "HOME", tmp_path)
    monkeypatch.setattr(states, "CONFIG_FILE", cfg_path)
    monkeypatch.setattr(daemon, "iterm2_connectable", lambda: False)
    monkeypatch.setattr(daemon, "wezterm_running", lambda: False)
    # Ensure _ORIG_RUN_UNTIL_COMPLETE is intact so we test the real non-blocking outer poll loop!
    monkeypatch.setattr(daemon.iterm2_backend, "run_until_complete", daemon._ORIG_RUN_UNTIL_COMPLETE)

    slept = []
    entered_remote_only = []
    main_thread = threading.current_thread()
    orig_sleep = time.sleep

    def fake_sleep(sec):
        if threading.current_thread() is not main_thread:
            orig_sleep(sec)
            return
        slept.append(sec)
        # While iTerm2 is closed and hosts == [], user edits config.json to add a remote host!
        cfg_path.write_text(json.dumps({
            "remote": {"hosts": [{"name": "gpubox", "connect": ["ssh", "gpubox"]}]}
        }))

    monkeypatch.setattr(daemon.time, "sleep", fake_sleep)
    monkeypatch.setattr(remote.Host, "start", lambda self: None)
    monkeypatch.setattr(remote.Host, "stop", lambda self: None)

    async def fake_remote_only(args, **kw):
        hosts = kw["remote_rt"]["hosts"]
        entered_remote_only.append([h.name for h in hosts])
        return "stopped"

    monkeypatch.setattr(daemon, "run_remote_only", fake_remote_only)
    args = daemon.build_parser().parse_args([])
    daemon.apply_config(args, {})
    res = daemon.run_reconnecting(args)
    assert res == "stopped"
    assert slept == [daemon.WATCH_S]
    assert entered_remote_only == [["gpubox"]]


def test_part_a8_acquire_remote_hosts_reconciles_shared_hosts_across_mode_transition(monkeypatch):
    started, stopped = [], []
    monkeypatch.setattr(remote.Host, "start", lambda self: started.append(self.name))
    monkeypatch.setattr(remote.Host, "stop", lambda self: (self.mark_stopped(), stopped.append(self.name)))

    rt = daemon.new_remote_runtime(shared_hosts=True)
    cfg1 = {"remote": {"hosts": [{"name": "oldbox", "connect": ["ssh", "oldbox"]}]}}
    hosts1, owns1 = daemon._acquire_remote_hosts(rt, config=cfg1)
    assert owns1 is False
    assert [h.name for h in hosts1] == ["oldbox"]
    assert started == ["oldbox"]

    cfg2 = {"remote": {"hosts": [{"name": "newbox", "connect": ["ssh", "newbox"]}]}}
    hosts2, owns2 = daemon._acquire_remote_hosts(rt, config=cfg2)
    assert owns2 is False
    assert [h.name for h in hosts2] == ["newbox"]
    assert hosts1[0]._stopped is True
    assert "newbox" in started


def test_part_a9_apply_config_clears_seed_checked_when_extra_agents_change(tmp_path, monkeypatch):
    monkeypatch.setattr(states, "HOME", tmp_path)
    monkeypatch.setattr(states, "STATE_DIR", tmp_path / "state")
    orig_agents = list(agents.AGENTS)
    orig_added = set(daemon._added_extra_agents)
    try:
        args = daemon.build_parser().parse_args([])
        assert daemon.apply_config(args, {"agents": {"extra": ["custom-llm"]}}) is True
        assert daemon.apply_config(args, {"agents": {"extra": ["custom-llm"]}}) is False
        assert "custom-llm" in agents.AGENTS
        assert daemon.apply_config(args, {"agents": {"extra": []}}) is True
        assert "custom-llm" not in agents.AGENTS
    finally:
        agents.AGENTS[:] = orig_agents
        daemon._added_extra_agents.clear()
        daemon._added_extra_agents.update(orig_added)


def test_part_a10_reload_restarts_legacy_daemon_and_reconcile_offloads_stop(tmp_path):
    # 1. Offloaded stop: slow close_mux must not stall reconcile_remote_hosts; _stopped flips in 0 ms.
    slow_done = threading.Event()
    old_h = remote.Host({"name": "slowbox", "connect": ["ssh", "slowbox"], "trusted": True})
    old_h.trusted = True

    def slow_stop():
        old_h.mark_stopped()
        time.sleep(0.35)
        slow_done.set()

    old_h.stop = slow_stop
    t0 = time.monotonic()
    out = daemon.reconcile_remote_hosts([old_h], {"remote": {"hosts": []}}, log_fn=lambda *a, **k: None, async_stop=True)
    elapsed = time.monotonic() - t0
    assert out == []
    assert old_h._stopped is True
    assert old_h.trusted is False
    assert elapsed < 0.15
    assert slow_done.wait(timeout=2.0) is True

    # 2. run.sh reload with a pre-Phase-2 daemon process (no SIGUSR1 trap -> dies on SIGUSR1 -> restarted with WAS).
    work = tmp_path / "repo"
    work.mkdir()
    (work / "panel").mkdir()
    (work / ".build").mkdir()
    (work / "run.sh").write_text((daemon.REPO / "run.sh").read_text(encoding="utf-8"), encoding="utf-8")
    (work / "run.sh").chmod(0o755)
    # Panel binary newer than source so reload doesn't invoke swiftc.
    (work / "panel" / "AgentHoverPanel.swift").write_text("// stub\n", encoding="utf-8")
    time.sleep(0.02)
    (work / ".build" / "agent-hover-panel").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (work / ".build" / "agent-hover-panel").chmod(0o755)

    fake_venv = work / ".venv" / "bin"
    fake_venv.mkdir(parents=True)
    marker = tmp_path / "restarted_args.txt"
    fake_py = fake_venv / "python"
    fake_py.write_text(
        f"#!/bin/sh\n"
        f"if [ \"$3\" = \"--check\" ]; then echo 'agent-hover: ready'; exit 0; fi\n"
        f"printf '%s\\n' \"$*\" > '{marker}'\n"
        f"trap '' USR1\n"
        f"sleep 30\n",
        encoding="utf-8",
    )
    fake_py.chmod(0o755)
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    (fake_bin / "uv").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (fake_bin / "uv").chmod(0o755)

    ah_home = tmp_path / "ah_home"
    ah_home.mkdir()
    # Spawn a real owned child whose command line contains `agent_hover.daemon --apply --n 7` with default SIGUSR1 (terminates).
    legacy_proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)", "agent_hover.daemon", "--apply", "--n", "7"],
        start_new_session=True,
    )
    try:
        (ah_home / "daemon.pid").write_text(f"{legacy_proc.pid}\n", encoding="utf-8")
        env = {**os.environ, "AGENT_HOVER_HOME": str(ah_home), "PATH": f"{fake_bin}:{os.environ['PATH']}"}
        r = subprocess.run([str(work / "run.sh"), "reload"], cwd=str(work), env=env,
                           capture_output=True, text=True, timeout=15)
        assert r.returncode == 0, r.stderr + r.stdout
        assert marker.exists(), f"Expected legacy daemon restart; output: {r.stdout} {r.stderr}"
        restarted_cmdline = marker.read_text(encoding="utf-8").strip()
        assert "--apply --n 7" in restarted_cmdline
    finally:
        for pid_txt in [str(legacy_proc.pid), (ah_home / "daemon.pid").read_text().strip() if (ah_home / "daemon.pid").exists() else ""]:
            if pid_txt.isdigit():
                try:
                    os.kill(int(pid_txt), signal.SIGKILL)
                except OSError:
                    pass
        try:
            legacy_proc.wait(timeout=2)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Part B.1 — Windows 10 + WSL2 Full Parity
# ---------------------------------------------------------------------------


def test_windows_host_npm_claude_native_codex_and_agy_rows_and_bus_nodes(monkeypatch):
    now = time.time()
    codex_tail = "\n".join([
        json.dumps({"timestamp": "2023-11-14T22:14:00Z", "type": "turn_context",
                    "payload": {"cwd": "C:\\Users\\rad\\webris", "model": "gpt-5.4"}}),
        json.dumps({"timestamp": "2023-11-14T22:14:10Z", "type": "event_msg",
                    "payload": {"type": "token_count", "info": {
                        "total_token_usage": {"input_tokens": 12000, "output_tokens": 800},
                        "last_token_usage": {"total_tokens": 12800},
                        "model_context_window": 200000,
                    }, "rate_limits": {
                        "primary": {"used_percent": 21.0, "window_minutes": 300, "resets_at": int(now + 3600)},
                    }}}),
        json.dumps({"timestamp": "2023-11-14T22:14:20Z", "type": "event_msg",
                    "payload": {"type": "task_complete", "turn_id": "t1"}}),
    ])
    win_bus_nodes = [
        {"name": "webris-lead", "kind": "codex", "role": "orchestrator", "lead": None,
         "team_name": "WebRIS", "native_id": SID_B, "term_slot": None,
         "cwd": "C:\\Users\\rad\\webris", "label": None, "gone_at": None, "device": "winpc",
         "tasks": 1, "worker_tasks": 0, "created_tasks": 1},
    ]
    ps_out = "\n".join([
        "@@section host RAD-D6",
        "@@section wsl running",
        "@@section win",
        "3100 - 1500 180000",
        "4200 - 2400 220000",
        "5300 - 900 310000",
        "@@section claude",
        json.dumps({"pid": 3100, "sessionId": SID_A, "cwd": "C:\\Users\\rad\\npm-app",
                    "status": "idle", "statusUpdatedAt": int((now - 10) * 1000), "name": "npm-claude"}),
        "@@section codex_index",
        json.dumps({"id": SID_B, "thread_name": "webris-lead"}),
        f"@@section codex 4200 {int(now - 5)} C:\\Users\\rad\\.codex\\sessions\\2026\\12\\29\\rollout-2026-{SID_B}.jsonl",
        codex_tail,
        "@@section agy",
        json.dumps([{"pid": 5300, "conversation": SID_C, "cwd": "C:\\Users\\rad\\agy-proj", "title": "Win Agy Note"}]),
        "@@section hasbus",
        "1",
        "@@section bus_device winpc",
        "@@section bus",
        json.dumps(win_bus_nodes),
        "@@section end",
    ])
    wsl_out = "\n".join([
        "@@section host winpc-wsl",
        "@@section panes",
        "900\tmain\t0\twork\t%1\t0\t901\t1\t1\t1\t/home/rad/wsl-proj\tcodex",
        "@@section ps",
        "901 900 0.0 4000 -zsh -zsh",
        "@@section hasbus",
        "1",
        "@@section bus_device winpc-wsl",
        "@@section bus",
        json.dumps([{"name": "wsl-boss", "kind": "claude", "role": "orchestrator", "lead": None,
                     "team_name": None, "native_id": SID_D, "term_slot": None, "cwd": "/home/rad",
                     "label": None, "gone_at": None, "device": "winpc-wsl"}]),
        "@@section end",
    ])

    h = windows_host.WindowsHost({
        "name": "winpc", "os": "windows", "wsl": "Ubuntu",
        "connect": ["ssh", "winpc"], "trusted": True,
    })
    h.trusted = True
    monkeypatch.setattr(h, "_pipe", lambda cmd, script, timeout: (0, ps_out if "powershell" in cmd else wsl_out))

    assert h.scan(now) is True
    rows = h.fresh_rows(now)
    assert set(rows) == {"win-3100", "win-codex-4200", "win-agy-5300"}

    codex_row = rows["win-codex-4200"]
    assert codex_row["agent"] == "codex"
    assert codex_row["name"] == "webris-lead"
    assert codex_row["state"] == "done"
    assert codex_row["model"] == "gpt-5.4"
    assert codex_row["quota"]["windows"][0]["used"] == 21.0
    assert codex_row["bus"]["name"] == "webris-lead"
    assert codex_row["bus"]["scope"] == "windows"

    agy_row = rows["win-agy-5300"]
    assert agy_row["agent"] == "agy"
    assert agy_row["agent_session"] == SID_C
    assert agy_row["name"] == "Win Agy Note"

    assert h.has_bus is True
    assert h.bus_device == "winpc"
    assert h.wsl_bus_device == "winpc-wsl"
    leads = trusted.host_leads([h])
    assert {(l["name"], l["device"]) for l in leads} == {("webris-lead", "winpc"), ("wsl-boss", "winpc-wsl")}


def test_windows_host_default_attach_selects_window_and_pane():
    h = windows_host.WindowsHost({"name": "winpc", "os": "windows", "wsl": "Ubuntu", "connect": ["ssh", "winpc"]})
    cmd = h.attach_command({"pane": "%3", "window": "2", "tmux_session": "main"})
    assert cmd is not None
    assert "select-window -t %3" in cmd
    assert "select-pane -t %3" in cmd
    assert "tmux attach -t %3" in cmd


def test_windows_host_trusted_actions_routing_and_outside_tmux_close_refusal(monkeypatch):
    h = windows_host.WindowsHost({
        "name": "winpc", "os": "windows", "wsl": "Ubuntu",
        "connect": ["ssh", "winpc"], "trusted": True,
    })
    h.trusted = True
    h.wsl_running = True
    win_calls, wsl_calls = [], []

    win_row = {
        "key": "win-codex-4200", "pane": "", "tmux_session": "", "window": "", "pane_index": "",
        "name": "webris-lead", "agent": "codex", "agent_session": SID_B, "state": "idle", "since": 100.0,
        "cwd": "C:/Users/rad/webris", "win_native": True,
        "bus": {"name": "webris-lead", "role": "orchestrator", "native_id": SID_B,
                "session_verified": True, "device": "winpc", "scope": "windows"},
    }
    wsl_row = {
        "key": "tmux-900-1", "pane": "%1", "tmux_session": "main", "window": "0", "pane_index": "0",
        "name": "wsl-worker", "agent": "claude", "agent_session": SID_A, "state": "idle", "since": 100.0,
        "cwd": "/home/rad/proj", "session_pid": 902, "pane_pid": "901", "tmux_pid": "900",
        "bus": {"name": "wsl-worker", "role": "worker", "native_id": SID_A,
                "session_verified": True, "device": "winpc-wsl"},
    }
    h.rows = {"win-codex-4200": win_row, "tmux-900-1": wsl_row}
    h.ts = time.time()
    h.nodes = [
        {"name": "webris-lead", "kind": "codex", "role": "orchestrator", "native_id": SID_B,
         "gone_at": None, "device": "winpc", "scope": "windows"},
        {"name": "wsl-worker", "kind": "claude", "role": "worker", "native_id": SID_A,
         "gone_at": None, "device": "winpc-wsl"},
    ]

    monkeypatch.setattr(h, "change_windows_bus", lambda code, payload: (win_calls.append(payload) or (0, json.dumps({"ok": True, "code": "ok", "msg": "@new-win"}))))
    monkeypatch.setattr(h, "run", lambda script, timeout=20.0: (wsl_calls.append(script) or (0, json.dumps({"ok": True, "code": "ok", "msg": "@new-wsl"}))))
    monkeypatch.setattr(h, "look", lambda screens=(): (dict(h.rows), list(h.nodes)))

    # 1. Windows-scope bus action routes via change_windows_bus (PowerShell + agent-bus python.exe).
    ok, err = trusted.run_action(h, {
        "action": "bus_rename", "session": "winpc:win-codex-4200",
        "node": "webris-lead", "new_name": "webris-boss", "agent": "codex", "native_id": SID_B,
    }, row=win_row)
    assert (ok, err) == (True, "")
    assert len(win_calls) == 1 and len(wsl_calls) == 0

    # 2. WSL tmux bus action routes via WindowsHost.run (wsl.exe -d Ubuntu -- sh).
    ok2, err2 = trusted.run_action(h, {
        "action": "bus_rename", "session": "winpc:tmux-900-1",
        "node": "wsl-worker", "new_name": "wsl-dev", "agent": "claude", "native_id": SID_A,
    }, row=wsl_row)
    assert (ok2, err2) == (True, "")
    assert len(wsl_calls) == 1

    # 3. Closing a win-* row outside tmux refuses with OUTSIDE_TMUX_CLOSE_ERR.
    assert trusted.close_pane(h, win_row) == "cannot close a Windows session outside tmux"
    notice = [None]
    asyncio.run(daemon._exec_far_action(h, "win-codex-4200", {
        "action": "close", "session": "winpc:win-codex-4200",
        "agent": "codex", "agent_session": SID_B, "last": 100.0,
    }, hosts=[h], notice_ref=notice))
    assert notice[0]["ok"] is False
    assert notice[0]["text"] == "cannot close a Windows session outside tmux"

    # Panel row metadata disables close on win-* while keeping team & file_drop active.
    p_rows = daemon.remote_panel_rows([h], time.time(), time.time() - 10, "", {}, set(), {}, set(), False)
    by_sid = {r["session"]: r for r in p_rows}
    assert by_sid["winpc:win-codex-4200"]["can_team"] is True
    assert by_sid["winpc:win-codex-4200"]["can_close"] is False
    assert by_sid["winpc:tmux-900-1"]["can_close"] is True


def test_host_device_alias_and_portproxy_click_to_raise_fallback(monkeypatch):
    # 1. Host device alias ("office-wsl" -> "winpc-wsl") attaches remote_presence without presence_conflict.
    wsl_host = remote.Host({
        "name": "office-wsl", "device": "winpc-wsl",
        "connect": ["ssh", "-p", "2222", "winpc"], "trusted": True,
    })
    evil_host = remote.Host({"name": "evil", "connect": ["ssh", "evil"]})
    evil_host.bus_device = "office-wsl"  # attempted spoof of another configured host name

    far_rows = [
        {"host": "office-wsl", "agent": "codex", "bus": {
            "name": "worker1", "role": "worker", "lead": "boss", "device": "winpc-wsl", "session_verified": True,
        }},
        {"host": "evil", "agent": "codex", "bus": {
            "name": "spoof", "role": "worker", "lead": "boss", "device": "office-wsl", "session_verified": True,
        }},
    ]
    remote_sessions = [
        {"device": "winpc-wsl", "address": "@worker1", "kind": "codex", "role": "worker",
         "lead": "winpc-wsl/@boss", "cwd": "/home/rad"},
        {"device": "office-wsl", "address": "@spoof", "kind": "codex", "role": "worker",
         "lead": "office-wsl/@boss", "cwd": "/tmp"},
    ]
    host_devs = daemon._authorized_host_devices([wsl_host, evil_host])
    bus.attach_remote_presence(far_rows, remote_sessions, host_devices=host_devs)
    assert "remote_presence" in far_rows[0]["bus"]
    assert "presence_conflict" not in far_rows[0]["bus"]
    assert far_rows[1]["bus"].get("presence_conflict") is True

    # 2. Portproxy click-to-raise fallback when SSH_CONNECTION IP:port was rewritten to 127.0.0.1.
    fake_dests = {
        ("ssh", "-p", "2222", "winpc"): ("100.64.0.42", "2222"),
    }
    fake_tty_cmds = {
        "/dev/ttys041": ["/bin/zsh /Users/scsnake/.local/bin/wez-ssh -p 2222 winpc main"],
        "/dev/ttys042": ["ssh gpubox"],
    }
    matched = remote.fallback_target_ttys(
        wsl_host, "main",
        {"/dev/ttys041": "winpc [main]", "/dev/ttys042": "gpubox"},
        all_attached={"main"},
        other_matched=set(),
        row_pane="%2",
        dest_resolver=lambda argv: fake_dests.get(tuple(argv)),
        tty_cmds_fn=lambda ttys: {t: fake_tty_cmds.get(t, []) for t in ttys},
    )
    assert matched == ["/dev/ttys041"]

    # Ambiguous (two panes attached to the same host+port+session) -> returns [] rather than guessing.
    ambig = remote.fallback_target_ttys(
        wsl_host, "main",
        {"/dev/ttys041": "main", "/dev/ttys043": "main"},
        all_attached={"main"},
        other_matched=set(),
        dest_resolver=lambda argv: ("100.64.0.42", "2222"),
        tty_cmds_fn=lambda ttys: {t: ["ssh -p 2222 winpc"] for t in ttys},
    )
    assert ambig == []


# ---------------------------------------------------------------------------
# Part B.2 — Zero-Capture agy Team Join
# ---------------------------------------------------------------------------


def test_zero_capture_agy_team_join_local_and_remote_register_script(tmp_path, monkeypatch):
    # 1. Local _exec_bus_register joins in <0.1 s with zero typed keystrokes when register_session succeeds via discover_daemon.
    sent_keys = []

    class _FakeAgyTerm:
        def exists(self, sid):
            return sid == SID_A

        async def get(self, sid, field):
            return {"process_title": "agy", "command_line": "agy", "job_pid": 4242}[field]

        async def send_text(self, sid, text, broadcast=False):
            sent_keys.append((sid, text))

    alt_agy_dir = tmp_path / "alt-profile" / ".gemini" / "antigravity-cli"
    alt_agy_dir.mkdir(parents=True)
    monkeypatch.setattr(daemon, "agy_process_info", lambda pid: (SID_C, alt_agy_dir))
    seen_rec = []

    def fake_register(req, rec):
        seen_rec.append(dict(rec))
        return True, "ok", "@agy-lead"

    monkeypatch.setattr(bus, "register_session", fake_register)
    notice = [None]
    how = asyncio.run(daemon._exec_bus_register(
        _FakeAgyTerm(), SID_A,
        {"action": "bus_lead", "agent": "agy", "agent_session": SID_C},
        {"session": SID_A, "agent": "agy", "agent_session": SID_C, "cwd": str(tmp_path), "state": "idle"},
        notice_ref=notice,
    ))
    assert how == "joined"
    assert sent_keys == []  # ZERO keystroke injection into agy TUI!
    assert seen_rec and seen_rec[0]["agy_dir"] == str(alt_agy_dir)
    assert notice[0]["ok"] is True and "@agy-lead" in notice[0]["text"]

    # 2. Verify REGISTER_SCRIPT resolves agy token via adapters.agy.resolve_token without agy/<sid>.env on disk.
    bus_py = Path.home() / ".local" / "share" / "uv" / "tools" / "agent-bus" / "bin" / "python3"
    if not bus_py.is_file():
        pytest.skip("agent-bus tool python not installed on this machine")
    bus_dir = tmp_path / "bus-root"
    bus_dir.mkdir()
    wrapper = "\n".join([
        "import agent_bus.adapters.agy as agy_mod",
        "agy_mod.resolve_token = lambda root, conv, **kw: {'address': '127.0.0.1:59999', 'csrf_token': 'tok-xyz', 'pid': 123}",
        "agy_mod.push_prompt = lambda *a, **kw: (True, 'ok')",
        bus.REGISTER_SCRIPT,
    ])
    payload = {
        "action": "bus_lead",
        "agent": "agy",
        "agent_session": SID_C,
        "cwd": str(tmp_path),
        "lead": None,
        "lead_session": None,
        "term_slot": "tmux:main:0.0",
        "agy_dir": str(alt_agy_dir),
    }
    proc = subprocess.run(
        [str(bus_py), "-I", "-c", wrapper],
        input=json.dumps(payload), capture_output=True, text=True,
        env={**os.environ, "AGENT_BUS_DIR": str(bus_dir)}, timeout=10,
    )
    assert proc.returncode == 0, proc.stderr
    ok, code, msg = bus.parse_register(proc.stdout.strip())
    assert ok is True, (code, msg, proc.stdout, proc.stderr)
    assert not (bus_dir / "agy" / f"{SID_C}.env").exists()


# ---------------------------------------------------------------------------
# Part B.3 — Local WezTerm Stage 3 Support
# ---------------------------------------------------------------------------


def test_wezterm_stage3_terminal_session_id_hook_bus_slot_and_daemon_selection(tmp_path, monkeypatch):
    # 1. states.terminal_session_id() & TAB_ID_RE
    sock_file = tmp_path / "gui-sock-54321"
    sock_file.write_text("", encoding="utf-8")
    env_wz = {"WEZTERM_PANE": "12", "WEZTERM_UNIX_SOCKET": str(sock_file)}
    assert states.terminal_session_id(env_wz) == "wz-54321-12"
    # ITERM_SESSION_ID takes precedence when present
    env_both = {**env_wz, "ITERM_SESSION_ID": f"w0t0p0:{SID_A}"}
    assert states.terminal_session_id(env_both) == SID_A
    assert states.WEZTERM_ID_RE.fullmatch("wz-54321-12")
    assert states.TAB_ID_RE.fullmatch("wz-54321-12")
    assert states.TAB_ID_RE.fullmatch(SID_A)
    assert not states.UUID_RE.fullmatch("wz-54321-12")

    # 2. hook.py writes wz-* state file and skips set_iterm_status
    monkeypatch.setattr(states, "HOME", tmp_path)
    monkeypatch.setattr(states, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(states, "LOG_DIR", tmp_path / "log")
    iterm_calls = []
    monkeypatch.setattr(hook, "set_iterm_status", lambda *a, **k: iterm_calls.append(a))
    monkeypatch.setenv("WEZTERM_PANE", "12")
    monkeypatch.setenv("WEZTERM_UNIX_SOCKET", str(sock_file))
    monkeypatch.delenv("ITERM_SESSION_ID", raising=False)
    monkeypatch.setattr(commands, "remember_from_hook", lambda *a, **k: None)

    import io
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({
        "hook_event_name": "UserPromptSubmit", "session_id": SID_B, "cwd": str(tmp_path),
    })))
    monkeypatch.setattr(sys, "argv", ["hook.py", "claude"])
    hook.main()
    rec = states.read_state("wz-54321-12")
    assert rec is not None and rec["state"] == "working" and rec["agent_session"] == SID_B
    assert iterm_calls == []

    # 3. bus.term_slot_for() maps wz-* -> wezterm:<gui_pid>:<pane_id>
    assert bus.term_slot_for("wz-54321-12") == "wezterm:54321:12"
    assert bus.term_slot_for(SID_A) == f"iterm:{SID_A}"
    nodes = [{
        "name": "wz-worker", "kind": "claude", "role": "worker", "lead": None,
        "native_id": None, "term_slot": "wezterm:54321:12", "gone_at": None,
    }]
    seeded_rec = {**rec, "agent_session": None}
    matched = bus.match_rows(["wz-54321-12"], {"wz-54321-12": seeded_rec}, nodes)
    assert matched["wz-54321-12"]["name"] == "wz-worker"
    assert matched["wz-54321-12"]["session_verified"] is False
    reg_payload, reg_err = bus.validate_register(
        {"action": "bus_lead", "session": "wz-54321-12", "agent": "claude", "agent_session": SID_B},
        rec,
    )
    assert reg_err is None and reg_payload["term_slot"] == "wezterm:54321:12"

    # 4. --restore dispatches wz-* buried entries to WezTermBackend and UUIDs to ITerm2Backend.
    monkeypatch.setattr(states, "BURIED_FILE", tmp_path / "buried.json")
    daemon._buried_write_cache.clear()
    daemon.save_buried({
        "wz-54321-12": {"window": "1", "index": 0, "ts": 20.0},
        SID_A: {"window": "w1", "index": 1, "ts": 10.0},
    })
    restored_wz, restored_it = [], []

    class _StubWz:
        name = "wezterm"
        async def unbury(self, sid, info, keep_selection=True):
            restored_wz.append(sid)
            return True

    class _StubIt:
        name = "iterm2"
        async def unbury(self, sid, info, keep_selection=True):
            restored_it.append(sid)
            return True

    async def _fake_wz_connect(only_windows=()):
        return _StubWz()

    async def _fake_it_connect(conn, only_windows=()):
        return _StubIt()

    monkeypatch.setattr(daemon.WezTermBackend, "connect", _fake_wz_connect)
    monkeypatch.setattr(daemon.ITerm2Backend, "connect", _fake_it_connect)
    monkeypatch.setattr(daemon.iterm2_backend, "run_until_complete", lambda fn, retry=False: asyncio.run(fn("conn")))
    rc = daemon.restore_buried(daemon.build_parser().parse_args(["--restore"]))
    assert rc == 0
    assert restored_wz == ["wz-54321-12"]
    assert restored_it == [SID_A]
    assert daemon.load_buried() == {}

    # 5. "terminal": "auto" selects WezTermBackend when wezterm runs and iTerm2 is closed.
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(json.dumps({"terminal": "auto"}))
    monkeypatch.setattr(states, "CONFIG_FILE", cfg_file)
    monkeypatch.setattr(daemon, "iterm2_connectable", lambda: False)
    monkeypatch.setattr(daemon, "wezterm_running", lambda: True)
    wz_runs = []
    monkeypatch.setattr(daemon, "try_run_wezterm_once", lambda a, remote_rt=None: (wz_runs.append(True) or (True, "stopped")))
    res = daemon.run_reconnecting(daemon.build_parser().parse_args([]))
    assert res == "stopped"
    assert wz_runs == [True]


# ---------------------------------------------------------------------------
# Part B.4 — Hardened Tailscale Trust, Capability Tiers & LOCAL_PEERPID IPC
# ---------------------------------------------------------------------------


def test_tailscale_trust_owner_tags_expired_sharee_magicdns_etchosts_and_tailscale_ssh(tmp_path, monkeypatch):
    etc_hosts = tmp_path / "hosts"
    etc_hosts.write_text("127.0.0.1 localhost shadowed-box\n", encoding="utf-8")

    ts_status = json.dumps({
        "BackendState": "Running",
        "CurrentTailnet": {"MagicDNSSuffix": "tail99.ts.net", "MagicDNSEnabled": True},
        "Self": {"UserID": 1001},
        "Peer": {
            "gpubox": {
                "DNSName": "gpubox.tail99.ts.net.",
                "TailscaleIPs": ["100.64.0.10"],
                "UserID": 999999,  # synthetic tagged-devices UserID != Self.UserID
                "Tags": ["tag:personal"],
            },
            "winpc": {
                "DNSName": "winpc.tail99.ts.net.",
                "TailscaleIPs": ["100.64.0.20"],
                "UserID": 999999,
                "Tags": ["tag:winpc"],
            },
            "own-mac": {
                "DNSName": "macmini.tail99.ts.net.",
                "TailscaleIPs": ["100.64.0.30"],
                "UserID": 1001,
            },
            "other-human": {
                "DNSName": "lou-asus.tail99.ts.net.",
                "TailscaleIPs": ["100.64.0.40"],
                "UserID": 2002,
            },
            "office-nas": {
                "DNSName": "synology.tail99.ts.net.",
                "TailscaleIPs": ["100.64.0.50"],
                "UserID": 999999,
                "Tags": ["tag:office-nas"],
            },
            "shared-box": {
                "DNSName": "lab.tail99.ts.net.",
                "TailscaleIPs": ["100.64.0.51"],
                "UserID": 999999,
                "Tags": ["tag:office-shared"],
            },
            "expired-peer": {
                "DNSName": "old.tail99.ts.net.",
                "TailscaleIPs": ["100.64.0.60"],
                "UserID": 1001,
                "Expired": True,
            },
            "sharee-peer": {
                "DNSName": "guest.tail99.ts.net.",
                "TailscaleIPs": ["100.64.0.70"],
                "UserID": 1001,
                "ShareeNode": True,
            },
            "shadowed": {
                "DNSName": "shadowed-box.tail99.ts.net.",
                "TailscaleIPs": ["100.64.0.80"],
                "UserID": 1001,
            },
        },
    })

    dns_map = {
        "gpubox": {"100.64.0.10"},
        "winpc": {"100.64.0.20"},
        "macmini": {"100.64.0.30"},
        "lou-asus": {"100.64.0.40"},
        "synology": {"100.64.0.50"},
        "lab": {"100.64.0.51"},
        "old": {"100.64.0.60"},
        "guest": {"100.64.0.70"},
        "shadowed-box": {"100.64.0.80"},
    }
    monkeypatch.setattr(trusted, "_resolve_ips", lambda host: set(dns_map.get(host, ())))

    addrs = trusted.tailnet_addresses(ts_status, rule="tailscale", etc_hosts_path=etc_hosts)
    # gpubox (tag:personal), winpc (tag:winpc), and own-mac (UserID == 1001) are trusted!
    assert {"gpubox.tail99.ts.net", "gpubox", "100.64.0.10"} <= addrs
    assert {"winpc.tail99.ts.net", "winpc", "100.64.0.20"} <= addrs
    assert {"macmini.tail99.ts.net", "macmini", "100.64.0.30"} <= addrs
    # Shadowed short name in /etc/hosts is excluded while its FQDN/IP remain valid.
    assert "shadowed-box.tail99.ts.net" in addrs and "shadowed-box" not in addrs
    # Rejected: other human user's untagged node, shared/NAS tags, Expired, ShareeNode.
    for rejected in ("lou-asus.tail99.ts.net", "lou-asus", "100.64.0.40",
                     "synology.tail99.ts.net", "100.64.0.50",
                     "lab.tail99.ts.net", "100.64.0.51",
                     "old.tail99.ts.net", "guest.tail99.ts.net"):
        assert rejected not in addrs

    # Explicit trusted_tags narrows allowed tagged devices (and allows listed NAS tag if explicitly opted in).
    only_personal = trusted.tailnet_addresses(
        ts_status, rule="tailscale", trusted_tags=["tag:personal"], etc_hosts_path=etc_hosts,
    )
    assert "gpubox.tail99.ts.net" in only_personal
    assert "winpc.tail99.ts.net" not in only_personal

    # tailscale-all allows other tailnet users & shared tags, while still rejecting Expired and ShareeNode.
    all_addrs = trusted.tailnet_addresses(ts_status, rule="tailscale-all", etc_hosts_path=etc_hosts)
    assert "lou-asus.tail99.ts.net" in all_addrs
    assert "synology.tail99.ts.net" in all_addrs
    assert "old.tail99.ts.net" not in all_addrs
    assert "guest.tail99.ts.net" not in all_addrs

    # `tailscale ssh` connect command support in in_tailnet().
    monkeypatch.setattr(trusted.shutil, "which", lambda _: "/usr/local/bin/tailscale")
    monkeypatch.setattr(trusted, "_output", lambda cmd: ts_status if "status" in cmd else "")
    assert trusted.in_tailnet(["tailscale", "ssh", "-l", "scsnake", "gpubox"], etc_hosts_path=etc_hosts) is True
    assert trusted.in_tailnet(["tailscale", "ssh", "winpc@100.64.0.20"], etc_hosts_path=etc_hosts) is True
    assert trusted.in_tailnet(["tailscale", "ssh", "lou-asus.tail99.ts.net"], etc_hosts_path=etc_hosts) is False


def test_capability_permission_tiers_enforced_in_daemon_and_exported_to_panel(monkeypatch):
    def make_host(name, perms, is_trusted=True):
        h = remote.Host({
            "name": name, "connect": ["ssh", name],
            "trusted": is_trusted, "permissions": perms,
        })
        h.trusted = is_trusted
        row = {
            "key": "tmux-1-1", "pane": "%1", "tmux_session": "main", "window": "0", "pane_index": "0",
            "name": "worker", "agent": "claude", "agent_session": SID_A, "state": "idle", "since": 50.0,
            "cwd": "/srv/app", "session_pid": 102, "pane_pid": "101", "tmux_pid": "100", "active": False,
            "bus": {"name": "worker", "role": "worker", "native_id": SID_A, "session_verified": True, "device": name},
        }
        h.rows = {"tmux-1-1": row}
        h.ts = time.time()
        h.has_bus = True
        h.nodes = [{"name": "worker", "kind": "claude", "role": "worker", "native_id": SID_A, "gone_at": None, "device": name}]
        monkeypatch.setattr(h, "look", lambda screens=(): (dict(h.rows), list(h.nodes)))
        return h

    h_obs = make_host("obs", "observe", is_trusted=True)
    h_peer = make_host("peerbox", "peer", is_trusted=True)
    h_full = make_host("fullbox", "full", is_trusted=True)
    h_untrusted = make_host("untrusted", "full", is_trusted=False)

    # Untrusted host capabilities always intersect with {"observe"}!
    assert trusted.host_capabilities(h_untrusted) == frozenset({"observe"})
    assert trusted.host_allows(h_peer, "team") is True
    assert trusted.host_allows(h_peer, "file_drop") is True
    assert trusted.host_allows(h_peer, "close") is False

    now = time.time()
    p_rows = {
        r["host"]: r
        for r in daemon.remote_panel_rows([h_obs, h_peer, h_full, h_untrusted], now, now - 5, "", {}, set(), {}, set(), False)
    }
    assert (p_rows["obs"]["can_team"], p_rows["obs"]["can_close"], p_rows["obs"]["can_file_drop"]) == (False, False, False)
    assert (p_rows["peerbox"]["can_team"], p_rows["peerbox"]["can_close"], p_rows["peerbox"]["can_file_drop"]) == (True, False, True)
    assert (p_rows["fullbox"]["can_team"], p_rows["fullbox"]["can_close"], p_rows["fullbox"]["can_file_drop"]) == (True, True, True)
    assert (p_rows["untrusted"]["can_team"], p_rows["untrusted"]["can_close"], p_rows["untrusted"]["can_file_drop"]) == (False, False, False)

    # Daemon enforcement: "peer" blocks remote close, allows team action; "observe" blocks team action.
    ran_actions = []
    monkeypatch.setattr(trusted, "run_action", lambda host, req, row=None: (ran_actions.append((host.name, req["action"])) or (True, "")))
    monkeypatch.setattr(trusted, "close_pane", lambda host, row: (ran_actions.append((host.name, "close")) or None))

    notice = [None]
    asyncio.run(daemon._exec_far_action(h_peer, "tmux-1-1", {
        "action": "close", "session": "peerbox:tmux-1-1", "agent": "claude", "agent_session": SID_A, "last": 50.0,
    }, hosts=[h_peer], notice_ref=notice))
    assert notice[0]["ok"] is False and '"close"' in notice[0]["text"]
    assert ran_actions == []

    asyncio.run(daemon._exec_far_action(h_peer, "tmux-1-1", {
        "action": "bus_rename", "session": "peerbox:tmux-1-1", "node": "worker", "new_name": "w2",
        "agent": "claude", "native_id": SID_A, "row_agent": "claude", "row_agent_session": SID_A,
    }, hosts=[h_peer], notice_ref=notice))
    assert notice[0]["ok"] is True
    assert ran_actions == [("peerbox", "bus_rename")]

    asyncio.run(daemon._exec_far_action(h_obs, "tmux-1-1", {
        "action": "bus_rename", "session": "obs:tmux-1-1", "node": "worker", "new_name": "w2",
        "agent": "claude", "native_id": SID_A, "row_agent": "claude", "row_agent_session": SID_A,
    }, hosts=[h_obs], notice_ref=notice))
    assert notice[0]["ok"] is False and '"team"' in notice[0]["text"]
    assert ran_actions == [("peerbox", "bus_rename")]


def test_local_peerpid_unix_socket_ipc_auth_and_file_fallback_guard(monkeypatch):
    # Short /tmp directory so AF_UNIX sun_path (< 104 bytes on macOS) always binds cleanly.
    short_dir = Path(tempfile.mkdtemp(prefix="ah-ipc-", dir="/tmp"))
    sock_path = short_dir / "requests.sock"
    req_dir = short_dir / "requests"
    req_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(states, "HOME", short_dir)
    monkeypatch.setattr(daemon, "REQUEST_DIR", req_dir)
    monkeypatch.setattr(daemon, "REQUEST_SOCK", sock_path)

    # 1. Verify peer_is_agent_process ancestor walking & panel.pid fast-path.
    fake_tree = {
        500: [500, 400, 1],
        600: [600, 550, 400, 1],
        700: [700, 550, 1],
    }
    fake_argv = {
        400: ["/bin/zsh"],
        500: ["/usr/bin/python3", "-m", "agent_hover.reopen", "--all"],
        550: ["claude", "--model", "opus"],
        600: ["/usr/bin/python3", "-c", "import socket"],
        700: ["/Users/x/agent-hover/.build/agent-hover-panel"],
    }
    assert daemon.peer_is_agent_process(500, parent_pids_fn=lambda p, depth=16: fake_tree[p], argv_fn=fake_argv.get) is False
    assert daemon.peer_is_agent_process(600, parent_pids_fn=lambda p, depth=16: fake_tree[p], argv_fn=fake_argv.get) is True
    # Even if panel was launched inside an agent shell (parent 550 == claude), panel.pid + kernel-verified proc_pidpath is trusted!
    fake_panel_bin = short_dir / "agent-hover-panel"
    fake_panel_bin.write_bytes(b"")
    (short_dir / "panel.pid").write_text("700\n", encoding="utf-8")
    assert daemon.peer_is_agent_process(
        700,
        parent_pids_fn=lambda p, depth=16: fake_tree[p],
        argv_fn=fake_argv.get,
        pidpath_fn={700: str(fake_panel_bin)}.get,
        expected_panel_bin=fake_panel_bin,
    ) is False
    # Spoofing panel.pid AND argv[0] (`exec -a agent-hover-panel`) still fails when kernel proc_pidpath != expected_panel_bin!
    assert daemon.peer_is_agent_process(
        700,
        parent_pids_fn=lambda p, depth=16: fake_tree[p],
        argv_fn=fake_argv.get,
        pidpath_fn={700: "/bin/sh"}.get,
        expected_panel_bin=fake_panel_bin,
    ) is True
    (short_dir / "panel.pid").write_text("600\n", encoding="utf-8")
    assert daemon.peer_is_agent_process(
        600,
        parent_pids_fn=lambda p, depth=16: fake_tree[p],
        argv_fn=fake_argv.get,
        pidpath_fn={600: "/usr/bin/python3"}.get,
        expected_panel_bin=fake_panel_bin,
    ) is True

    # 2. Real AF_UNIX socket + real macOS kernel LOCAL_PEERPID extraction!
    logged = []
    seen_peer_pids = []
    reject_peer = [False]

    def check_peer(pid):
        seen_peer_pids.append(pid)
        return reject_peer[0]

    async def _exercise_socket():
        srv = daemon.RequestSocketServer(
            path=sock_path,
            log_fn=lambda kind, **kw: logged.append((kind, kw)),
            peer_checker=check_peer,
        )
        assert await srv.start() is True
        try:
            mode = stat.S_IMODE(os.lstat(sock_path).st_mode)
            assert mode == 0o600

            def _send_sync(obj):
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as c:
                    c.settimeout(2.0)
                    c.connect(str(sock_path))
                    c.sendall((json.dumps(obj) + "\n").encode("utf-8"))
                    return json.loads(c.recv(4096).decode("utf-8", "replace").splitlines()[0])

            # Trusted non-agent peer sending mutating action -> accepted ({"ok": True}) immediately on newline without SHUT_WR!
            reject_peer[0] = False
            rep1 = await asyncio.to_thread(_send_sync, {"action": "close", "session": SID_A, "last": 10.0})
            assert rep1 == {"ok": True}
            assert seen_peer_pids[-1] == os.getpid()  # real kernel LOCAL_PEERPID == our PID!
            drained = srv.drain()
            assert len(drained) == 1 and drained[0]["action"] == "close"

            # Agent subprocess peer sending mutating actions -> rejected ({"ok": False, ...}) + logs untrusted_ipc!
            reject_peer[0] = True
            for bad_act in ("close", "bus_lead", "bus_drop", "reopen", "resume"):
                rep_bad = await asyncio.to_thread(_send_sync, {"action": bad_act, "session": SID_A})
                assert rep_bad["ok"] is False and "untrusted" in rep_bad["error"]
            assert srv.drain() == []
            ipc_rejects = [kw for kind, kw in logged if kind == "untrusted_ipc" and kw.get("source") == "socket"]
            assert [r["action"] for r in ipc_rejects] == ["close", "bus_lead", "bus_drop", "reopen", "resume"]
            assert all(r["peer_pid"] == os.getpid() for r in ipc_rejects)
        finally:
            await srv.close()
        assert not sock_path.exists()

    asyncio.run(_exercise_socket())

    # 3. File fallback guard when AGENT_HOVER_ALLOW_FILE_REQUESTS is disabled (live daemon mode):
    monkeypatch.setenv("AGENT_HOVER_ALLOW_FILE_REQUESTS", "0")
    file_logs = []
    monkeypatch.setattr(daemon, "log", lambda kind, **kw: file_logs.append((kind, kw)))

    activated = []

    class _StubTerm:
        name = "iterm2"
        def buried(self):
            return []
        async def refresh(self):
            pass
        def exists(self, sid):
            return sid == SID_A
        async def activate(self, sid):
            activated.append(sid)
        async def close(self, sid):
            raise AssertionError("unauthenticated file close must never reach term.close!")

    (req_dir / "01-close.json").write_text(json.dumps({"action": "close", "session": SID_A, "last": 10.0}))
    (req_dir / "02-bus.json").write_text(json.dumps({"action": "bus_lead", "session": SID_A}))
    (req_dir / "03-raise.json").write_text(json.dumps({"action": "raise", "session": SID_A}))

    asyncio.run(daemon.handle_requests(_StubTerm(), {}, {}))
    assert activated == [SID_A]  # non-destructive raise fallback succeeded
    rejected_files = [kw["action"] for kind, kw in file_logs if kind == "untrusted_ipc" and kw.get("source") == "file"]
    assert rejected_files == ["close", "bus_lead"]


# ---------------------------------------------------------------------------
# Codex Phase 3 Review Regressions (13 items: 7 P1, 6 P2)
# ---------------------------------------------------------------------------


def test_codex_p3_1_windows_host_look_requires_fresh_wsl_scan(monkeypatch):
    now = time.time()
    ps_out = "\n".join([
        "@@section host RAD-D6",
        "@@section wsl running",
        "@@section win",
        "3100 - 100 120000",
        "@@section claude",
        json.dumps({"pid": 3100, "sessionId": SID_A, "cwd": "C:\\Users\\rad\\app", "status": "idle"}),
        "@@section end",
    ])
    wsl_out = "\n".join([
        "@@section host winpc-wsl",
        "@@section panes",
        remote.SEP.join(["900", "%1", "main", "0", "901", "1", "1", "1", "/home/rad/proj", "work", "0", "claude"]),
        "@@section ps",
        "901 900 0.0 4000 -zsh -zsh",
        "902 901 0.0 50000 claude claude",
        "@@section claude",
        json.dumps({"pid": 902, "sessionId": SID_B, "cwd": "/home/rad/proj", "status": "idle"}),
        "@@section end",
    ])
    wsl_ok = [True]

    h = windows_host.WindowsHost({"name": "winpc", "os": "windows", "wsl": "Ubuntu", "connect": ["ssh", "winpc"]})

    def fake_pipe(cmd, script, timeout):
        if "powershell" in cmd:
            return 0, ps_out
        return (0, wsl_out) if wsl_ok[0] else (255, "wsl timeout")

    monkeypatch.setattr(h, "_pipe", fake_pipe)

    # First display scan succeeds and caches self.linux.
    assert h.scan(now) is True
    assert "tmux-900-1" in h.fresh_rows(now)

    # Next display scan with transient WSL failure still retains self.linux for LINUX_KEEP_S (panel stability).
    wsl_ok[0] = False
    assert h.scan(now + 5) is True
    assert "tmux-900-1" in h.fresh_rows(now + 5)

    # Pre-action / pre-close `look()` MUST refuse stale self.linux and return None!
    assert h.look() is None


def test_codex_p3_2_windows_codex_and_agy_never_guess_multiple_pids_by_sort_order():
    now = time.time()
    # PowerShell script must require `$codexTop.Count -eq 1 -and $openUserFiles.Count -eq 1` (and same for agy)
    # when command-line / lock PID proof is absent.
    script_text = windows_host.collect_script("Ubuntu")
    assert "$codexTop.Count -eq 1 -and $openUserFiles.Count -eq 1" in script_text
    assert "$agyTop.Count -eq 1 -and $openLocks.Count -eq 1" in script_text
    # Ensure unverified multi-PID emission (`codex <pid> 0 -` and `conversation = ''`) builds rows with agent_session=None.
    ps_multi = "\n".join([
        "@@section host RAD-D6",
        "@@section win",
        "4100 - 100 150000",
        "4200 - 200 160000",
        "5100 - 100 200000",
        "5200 - 150 210000",
        "@@section codex 4100 0 -",
        "@@section codex 4200 0 -",
        "@@section agy",
        json.dumps([
            {"pid": 5100, "conversation": "", "title": ""},
            {"pid": 5200, "conversation": "", "title": ""},
        ]),
        "@@section end",
    ])
    parsed = remote.parse_output(ps_multi)
    assert parsed["complete"] is True
    rows = windows_host.build_rows(parsed, None, now)
    assert set(rows) == {"win-codex-4100", "win-codex-4200", "win-agy-5100", "win-agy-5200"}
    for key in rows:
        assert rows[key]["agent_session"] is None


def test_codex_p3_3_windows_bus_python_base64_crosses_powershell_without_embedded_quotes(monkeypatch):
    h = windows_host.WindowsHost({"name": "winpc", "os": "windows", "connect": ["ssh", "winpc"], "trusted": True})
    captured_ps = []
    monkeypatch.setattr(h, "_pipe", lambda cmd, ps, timeout: (captured_ps.append(ps) or (0, "ok")))

    code = 'import json, sys\nreq = json.loads(sys.stdin.read())\nassert req["node"] == "boss"\n'
    payload = {"node": "boss", "team_name": 'Team "Alpha" 測試'}
    rc, _ = h.run_windows_bus_python(code, payload)
    assert rc == 0 and len(captured_ps) == 1
    ps_script = captured_ps[0]

    # Locate `& $py -I -c "<bootstrap>" $codeB64 $inpB64` and verify <bootstrap> has ZERO internal `"`!
    inv_line = next(line for line in ps_script.splitlines() if line.startswith("& $py -I -c "))
    first_q = inv_line.index('"')
    second_q = inv_line.index('"', first_q + 1)
    assert '"' not in inv_line[second_q + 1:]  # only the two outer quotes exist!
    bootstrap = inv_line[first_q + 1:second_q]

    import re as _re
    code_b64 = _re.search(r"\$codeB64 = '([A-Za-z0-9+/=]+)'", ps_script).group(1)
    inp_b64 = _re.search(r"\$inpB64 = '([A-Za-z0-9+/=]+)'", ps_script).group(1)
    # Execute the exact bootstrap with Python to prove `req["node"]` and Unicode payload arrive intact.
    r = subprocess.run([sys.executable, "-I", "-c", bootstrap, code_b64, inp_b64],
                       capture_output=True, text=True, timeout=5)
    assert r.returncode == 0, r.stderr


def test_codex_p3_4_daemon_run_preserves_other_terminal_backend_buried_tabs(tmp_path, monkeypatch):
    monkeypatch.setattr(states, "HOME", tmp_path)
    monkeypatch.setattr(states, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(states, "LOG_DIR", tmp_path / "log")
    monkeypatch.setattr(states, "BURIED_FILE", tmp_path / "buried.json")
    monkeypatch.setattr(states, "CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr(daemon, "PANEL_FILE", tmp_path / "panel.json")
    monkeypatch.setattr(daemon, "REQUEST_DIR", tmp_path / "requests")
    monkeypatch.setattr(daemon, "PINS_FILE", tmp_path / "pins.json")
    monkeypatch.setattr(daemon, "HIDDEN_FILE", tmp_path / "hidden.json")
    daemon._buried_write_cache.clear()
    daemon._panel_write_cache.clear()

    # Seed buried.json with BOTH an iTerm2 UUID and a WezTerm wz-* pane!
    daemon.save_buried({
        SID_A: {"window": "it-win-1", "index": 0, "ts": 100.0, "reason": "park"},
        "wz-9999-3": {"window": "2", "index": 1, "ts": 110.0, "reason": "park"},
    })
    now = time.time()
    states.write_state("wz-9999-3", {
        "session": "wz-9999-3", "agent": "claude", "agent_session": SID_B,
        "state": "idle", "ts": now - 5, "cwd": str(tmp_path), "event": "Stop",
    })
    states.write_state(SID_A, {
        "session": SID_A, "agent": "claude", "agent_session": SID_C,
        "state": "idle", "ts": now - 5, "cwd": str(tmp_path), "event": "Stop",
    })

    unburied_calls = []

    class _FakeWezTerm:
        name = "wezterm"
        async def refresh(self):
            pass
        async def refresh_focus(self):
            return FocusState("wz-9999-1", True)
        def window_ids(self):
            return ["1"]
        def tab_counts(self):
            return {"1": 1}
        def panes(self):
            return [PaneInfo("wz-9999-1", "1", "t1", 0, 0, 1, True)]
        def session_ids(self, managed=True, minimized=True):
            return ["wz-9999-1"]
        def buried(self):
            return ["wz-9999-3"]
        def exists(self, sid):
            return sid in ("wz-9999-1", "wz-9999-3")
        async def get(self, sid, field):
            return {"job_pid": 1234, "process_title": "claude", "command_line": "claude",
                    "title": "claude", "cwd": str(tmp_path)}.get(field)
        async def unbury(self, sid, info, keep_selection=True):
            unburied_calls.append(sid)
            return True

    # Run 1 tick of WezTermBackend with --keep-buried (reload): SID_A (iTerm2) MUST remain untouched in buried.json!
    monkeypatch.setattr(daemon, "_pending_reload", False)
    orig_wait_for = daemon.asyncio.wait_for
    ticks = [0]

    async def stop_after_one_tick(coro, timeout):
        ticks[0] += 1
        try:
            return await orig_wait_for(coro, 0.01)
        except asyncio.TimeoutError:
            if ticks[0] == 1:
                os.kill(os.getpid(), signal.SIGUSR1)
            raise

    monkeypatch.setattr(daemon.asyncio, "wait_for", stop_after_one_tick)
    args = daemon.build_parser().parse_args(["--apply", "--keep-buried"])
    asyncio.run(daemon.run(None, args, term=_FakeWezTerm()))

    after_buried = daemon.load_buried()
    assert SID_A in after_buried, f"iTerm2 buried entry {SID_A} was lost under WezTermBackend!"
    assert "wz-9999-3" in after_buried
    assert SID_A not in unburied_calls
    assert states.read_state(SID_A) is not None  # foreign state file also preserved!


def test_codex_p3_5_configured_device_alias_protected_from_other_host_claims():
    wsl_host = remote.Host({
        "name": "office-wsl", "device": "winpc-wsl",
        "connect": ["ssh", "-p", "2222", "winpc"],
    })
    rogue = remote.Host({"name": "rogue", "connect": ["ssh", "rogue"]})
    rogue.bus_device = "winpc-wsl"  # attempts to claim wsl_host's configured_device alias!

    auth = daemon._authorized_host_devices([wsl_host, rogue])
    assert "winpc-wsl" in auth["office-wsl"]
    assert "winpc-wsl" not in auth["rogue"]

    rows = [
        {"host": "rogue", "agent": "codex", "bus": {
            "name": "lead", "role": "orchestrator", "lead": None, "device": "winpc-wsl", "session_verified": True,
        }},
    ]
    rem = [{"device": "winpc-wsl", "address": "@lead", "kind": "codex", "role": "orchestrator", "lead": None, "cwd": "/x"}]
    bus.attach_remote_presence(rows, rem, host_devices=auth)
    assert rows[0]["bus"].get("presence_conflict") is True
    assert "remote_presence" not in rows[0]["bus"]


def test_codex_p3_6_short_magicdns_requires_exclusive_tailscale_ip_dns_resolution(tmp_path, monkeypatch):
    etc_hosts = tmp_path / "hosts"
    etc_hosts.write_text("127.0.0.1 localhost\n", encoding="utf-8")
    ts_status = json.dumps({
        "BackendState": "Running",
        "CurrentTailnet": {"MagicDNSSuffix": "tail99.ts.net", "MagicDNSEnabled": True},
        "Self": {"UserID": 1001},
        "Peer": {
            "p1": {"DNSName": "gpu.tail99.ts.net.", "TailscaleIPs": ["100.64.0.10", "fd7a:115c:a1e0::10"], "UserID": 1001},
            "p2": {"DNSName": "other.tail99.ts.net.", "TailscaleIPs": ["100.64.0.20"], "UserID": 1001},
        },
    })
    monkeypatch.setattr(trusted.shutil, "which", lambda _: "/usr/local/bin/tailscale")
    monkeypatch.setattr(trusted, "_output", lambda cmd: "hostname gpu\n" if "-G" in cmd else ts_status)

    # 1. System DNS resolves `gpu` exclusively to gpu's Tailscale IPs -> trusted.
    monkeypatch.setattr(trusted, "_resolve_ips", lambda h: {"100.64.0.10", "fd7a:115c:a1e0:0:0:0:0:10"} if h == "gpu" else set())
    assert trusted.in_tailnet(["ssh", "gpu"], etc_hosts_path=etc_hosts) is True

    # 2. Split-DNS / search-domain returns a LAN IP alongside Tailscale IP -> rejected!
    monkeypatch.setattr(trusted, "_resolve_ips", lambda h: {"100.64.0.10", "192.168.1.50"})
    assert trusted.in_tailnet(["ssh", "gpu"], etc_hosts_path=etc_hosts) is False

    # 3. DNS resolves `gpu` to ANOTHER Tailscale peer's IP (`100.64.0.20`) -> rejected!
    monkeypatch.setattr(trusted, "_resolve_ips", lambda h: {"100.64.0.20"})
    assert trusted.in_tailnet(["ssh", "gpu"], etc_hosts_path=etc_hosts) is False

    # 4. DNS resolution fails (empty set) -> short name rejected, while FQDN still succeeds.
    monkeypatch.setattr(trusted, "_resolve_ips", lambda h: set())
    assert trusted.in_tailnet(["ssh", "gpu"], etc_hosts_path=etc_hosts) is False
    assert trusted.in_tailnet(["tailscale", "ssh", "gpu.tail99.ts.net"], etc_hosts_path=etc_hosts) is True


def test_codex_p3_7_peer_is_agent_process_fails_closed_on_incomplete_ancestry(tmp_path, monkeypatch):
    monkeypatch.setattr(states, "HOME", tmp_path)

    # 1. ps failure / None -> fails closed (returns True == untrusted).
    assert daemon.peer_is_agent_process(500, ps_tree_fn=lambda: None, argv_fn=lambda p: ["python3"]) is True

    # 2. Truncated parent chain that stops at PID 300 before reaching PID 1 -> fails closed!
    truncated_tree = {
        500: (400, "/usr/bin/python3 -m agent_hover.reopen --all"),
        400: (300, "-zsh"),
        # 300 is missing from ps output!
    }
    assert daemon.peer_is_agent_process(500, ps_tree_fn=lambda: truncated_tree, argv_fn=lambda p: None) is True

    # 3. Unreadable empty args on an intermediate ancestor -> fails closed!
    empty_args_tree = {
        500: (400, "python3"),
        400: (1, ""),
        1: (0, "/sbin/launchd"),
    }
    assert daemon.peer_is_agent_process(500, ps_tree_fn=lambda: empty_args_tree, argv_fn=lambda p: None) is True

    # 4. Cycle in parent table -> fails closed!
    cycle_tree = {
        500: (400, "python3"),
        400: (500, "zsh"),
    }
    assert daemon.peer_is_agent_process(500, ps_tree_fn=lambda: cycle_tree, argv_fn=lambda p: None) is True

    # 5. Real macOS iTerm2 ancestry with setuid-root `/usr/bin/login` (where sysctl KERN_PROCARGS2 returns None,
    #    but ps_tree_fn has complete `(ppid, args)` all the way to PID 1) -> succeeds (returns False)!
    iterm_user_tree = {
        500: (400, "/Users/x/.venv/bin/python -m agent_hover.reopen --all"),
        400: (300, "-zsh"),
        300: (200, "/usr/bin/login -fpl user /Applications/iTerm.app/Contents/MacOS/iTerm2 --launch_shell"),
        200: (100, "/Users/x/Library/Application Support/iTerm2/iTermServer-3.5"),
        100: (1, "/Applications/iTerm.app/Contents/MacOS/iTerm2"),
        1: (0, "/sbin/launchd"),
    }
    assert daemon.peer_is_agent_process(
        500, ps_tree_fn=lambda: iterm_user_tree,
        argv_fn=lambda p: None if p in (300, 1) else iterm_user_tree[p][1].split(),
    ) is False

    # 6. Same iTerm2 tree with `codex` between `-zsh` and `python` -> detected and rejected (returns True)!
    iterm_agent_tree = {
        **iterm_user_tree,
        500: (450, "python3 -c 'import socket'"),
        450: (400, "node /opt/homebrew/bin/codex"),
    }
    assert daemon.peer_is_agent_process(500, ps_tree_fn=lambda: iterm_agent_tree, argv_fn=lambda p: None) is True


def test_codex_p3_8_run_remote_only_reevaluates_live_terminal_backend_selection(tmp_path, monkeypatch):
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps({
        "terminal": "auto",
        "remote": {"hosts": [{"name": "gpubox", "connect": ["ssh", "gpubox"]}]},
    }))
    monkeypatch.setattr(states, "HOME", tmp_path)
    monkeypatch.setattr(states, "CONFIG_FILE", cfg_path)
    monkeypatch.setattr(daemon, "PANEL_FILE", tmp_path / "panel.json")

    wz_up = [False]
    monkeypatch.setattr(daemon, "iterm2_connectable", lambda: False)
    monkeypatch.setattr(daemon, "wezterm_running", lambda: wz_up[0])

    h = remote.Host({"name": "gpubox", "connect": ["ssh", "gpubox"]})
    monkeypatch.setattr(h, "start", lambda: None)
    monkeypatch.setattr(h, "stop", lambda: None)
    rt = daemon.new_remote_runtime(shared_hosts=True)
    rt["hosts"] = [h]

    orig_wait_for = daemon.asyncio.wait_for

    async def flip_wezterm_on(coro, timeout):
        wz_up[0] = True
        return await orig_wait_for(coro, 0.01)

    monkeypatch.setattr(daemon.asyncio, "wait_for", flip_wezterm_on)
    args = daemon.build_parser().parse_args([])
    daemon.apply_config(args, states.load_config())
    ended = asyncio.run(daemon.run_remote_only(args, check_iterm=daemon.iterm2_connectable, remote_rt=rt))
    assert ended == "wezterm-ready"


def test_codex_p3_9_windows_and_wsl_bus_nodes_stay_scoped_during_verification(monkeypatch):
    h = windows_host.WindowsHost({
        "name": "winpc", "os": "windows", "wsl": "Ubuntu",
        "connect": ["ssh", "winpc"], "trusted": True,
    })
    h.trusted = True
    h.wsl_running = True
    # Identically named `@worker` in BOTH Windows bus.db (SID_B) and WSL bus.db (SID_A)!
    win_row = {
        "key": "win-codex-4200", "pane": "", "tmux_session": "", "window": "", "pane_index": "",
        "name": "win-worker", "agent": "codex", "agent_session": SID_B, "state": "idle", "since": 100.0,
        "cwd": "C:/Users/rad/app", "win_native": True,
        "bus": {"name": "worker", "role": "worker", "native_id": SID_B, "session_verified": True,
                "device": "winpc", "scope": "windows"},
    }
    wsl_row = {
        "key": "tmux-900-1", "pane": "%1", "tmux_session": "main", "window": "0", "pane_index": "0",
        "name": "wsl-worker", "agent": "claude", "agent_session": SID_A, "state": "idle", "since": 100.0,
        "cwd": "/home/rad/app", "session_pid": 902, "pane_pid": "901", "tmux_pid": "900",
        "bus": {"name": "worker", "role": "worker", "native_id": SID_A, "session_verified": True,
                "device": "winpc-wsl"},
    }
    combined_nodes = [
        {"name": "worker", "kind": "codex", "role": "worker", "native_id": SID_B, "gone_at": None,
         "device": "winpc", "scope": "windows"},
        {"name": "worker", "kind": "claude", "role": "worker", "native_id": SID_A, "gone_at": None,
         "device": "winpc-wsl", "scope": "wsl"},
    ]
    h.rows = {"win-codex-4200": win_row, "tmux-900-1": wsl_row}
    h.nodes = combined_nodes
    h.ts = time.time()
    monkeypatch.setattr(h, "look", lambda screens=(): (dict(h.rows), list(combined_nodes)))

    win_ran, wsl_ran = [], []
    monkeypatch.setattr(h, "change_windows_bus", lambda code, payload: (win_ran.append(payload) or (0, "")))
    monkeypatch.setattr(h, "run", lambda script, timeout=20.0: (wsl_ran.append(script) or (0, "")))

    notice = [None]
    asyncio.run(daemon._exec_far_action(h, "tmux-900-1", {
        "action": "bus_rename", "session": "winpc:tmux-900-1", "node": "worker", "new_name": "wsl-w1",
        "agent": "claude", "native_id": SID_A, "row_agent": "claude", "row_agent_session": SID_A,
    }, hosts=[h], notice_ref=notice))
    assert notice[0]["ok"] is True, notice[0]
    assert len(wsl_ran) == 1 and len(win_ran) == 0

    asyncio.run(daemon._exec_far_action(h, "win-codex-4200", {
        "action": "bus_rename", "session": "winpc:win-codex-4200", "node": "worker", "new_name": "win-w1",
        "agent": "codex", "native_id": SID_B, "row_agent": "codex", "row_agent_session": SID_B,
    }, hosts=[h], notice_ref=notice))
    assert notice[0]["ok"] is True, notice[0]
    assert len(win_ran) == 1


def test_codex_p3_10_win_native_row_in_wsl_tmux_pane_has_can_close_false_and_refuses_close(monkeypatch):
    h = windows_host.WindowsHost({
        "name": "winpc", "os": "windows", "wsl": "Ubuntu",
        "connect": ["ssh", "winpc"], "trusted": True,
    })
    h.trusted = True
    # Native Windows process launched inside a WSL tmux pane (`AGENT_HOVER_PANE=%1` -> key="tmux-900-1", pane="%1", win_native=True).
    hybrid_row = {
        "key": "tmux-900-1", "pane": "%1", "tmux_session": "main", "window": "0", "pane_index": "0",
        "name": "win-in-wsl-pane", "agent": "claude", "agent_session": SID_A, "state": "idle", "since": 100.0,
        "cwd": "C:/Users/rad/proj", "session_pid": 4400, "pane_pid": "901", "tmux_pid": "900",
        "win_native": True, "active": False,
    }
    h.rows = {"tmux-900-1": hybrid_row}
    h.ts = time.time()
    monkeypatch.setattr(h, "look", lambda screens=(): (dict(h.rows), []))

    now = time.time()
    p_rows = daemon.remote_panel_rows([h], now, now - 10, "", {}, set(), {}, set(), False)
    assert len(p_rows) == 1
    assert p_rows[0]["can_close"] is False

    assert trusted.close_pane(h, hybrid_row) == trusted.OUTSIDE_TMUX_CLOSE_ERR
    notice = [None]
    asyncio.run(daemon._exec_far_action(h, "tmux-900-1", {
        "action": "close", "session": "winpc:tmux-900-1",
        "agent": "claude", "agent_session": SID_A, "last": 100.0,
    }, hosts=[h], notice_ref=notice))
    assert notice[0]["ok"] is False
    assert notice[0]["text"] == trusted.OUTSIDE_TMUX_CLOSE_ERR


def test_codex_p3_11_12_requests_sock_line_framing_json_replies_and_reopen_cli(monkeypatch):
    from agent_hover import reopen

    short_dir = Path(tempfile.mkdtemp(prefix="ah-frm-", dir="/tmp"))
    sock_path = short_dir / "requests.sock"
    monkeypatch.setattr(states, "HOME", short_dir)
    monkeypatch.setattr(daemon, "REQUEST_SOCK", sock_path)
    monkeypatch.setattr(reopen, "OFFER_FILE", short_dir / "reopen.json")
    (short_dir / "reopen.json").write_text(json.dumps({
        "created": time.time(),
        "ended": time.time() - 5,
        "sessions": [{"agent": "claude", "agent_session": SID_A, "name": "s1", "cwd": str(short_dir)}],
    }))

    async def _run_framing():
        srv = daemon.RequestSocketServer(path=sock_path, log_fn=lambda *a, **k: None, peer_checker=lambda pid: False)
        assert await srv.start() is True
        try:
            def _raw_exchange(payload_bytes: bytes) -> dict:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as c:
                    c.settimeout(2.0)
                    c.connect(str(sock_path))
                    c.sendall(payload_bytes)
                    return json.loads(c.recv(4096).decode("utf-8", "replace").splitlines()[0])

            # 1. Invalid JSON -> {"ok": False, "error": "invalid request"}
            r_bad = await asyncio.to_thread(_raw_exchange, b"not-json\n")
            assert r_bad == {"ok": False, "error": "invalid request"}

            # 2. >64 KiB line -> {"ok": False, "error": "request too large"}
            huge = b'{"action":"raise","pad":"' + (b"x" * 70000) + b'"}\n'
            r_huge = await asyncio.to_thread(_raw_exchange, huge)
            assert r_huge["ok"] is False and "large" in r_huge["error"]
            assert srv.drain() == []

            # 3. `reopen.main()` `--discard` over live socket succeeds cleanly.
            def _call_reopen_discard():
                old_argv = sys.argv
                try:
                    sys.argv = ["reopen.py", "--discard"]
                    reopen.main()
                finally:
                    sys.argv = old_argv

            await asyncio.to_thread(_call_reopen_discard)
            queued = srv.drain()
            assert len(queued) == 1 and queued[0]["action"] == "reopen_discard"
        finally:
            await srv.close()

    asyncio.run(_run_framing())

    # 4. When socket is gone and AGENT_HOVER_ALLOW_FILE_REQUESTS != "1", reopen --discard fails loud (exit 1)
    #    instead of silently writing an unauthenticated file that the daemon will drop!
    monkeypatch.setenv("AGENT_HOVER_ALLOW_FILE_REQUESTS", "0")
    monkeypatch.setattr(sys, "argv", ["reopen.py", "--discard"])
    with pytest.raises(SystemExit) as exc:
        reopen.main()
    assert exc.value.code == 1
    assert not list((short_dir / "requests").glob("*.json"))


def test_codex_p3_13_run_sh_update_aborts_on_failed_daemon_check_keeping_running_daemon(tmp_path):
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", str(origin)], check=True, capture_output=True)

    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", str(origin), str(clone)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(clone), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(clone), "config", "user.name", "Test"], check=True)
    (clone / "run.sh").write_text((daemon.REPO / "run.sh").read_text(encoding="utf-8"), encoding="utf-8")
    (clone / "run.sh").chmod(0o755)
    (clone / "install.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (clone / "install.sh").chmod(0o755)
    subprocess.run(["git", "-C", str(clone), "add", "run.sh", "install.sh"], check=True)
    subprocess.run(["git", "-C", str(clone), "commit", "-m", "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(clone), "push", "origin", "HEAD"], check=True, capture_output=True)

    # Push a new commit to origin so `run.sh update` sees an incoming update.
    pusher = tmp_path / "pusher"
    subprocess.run(["git", "clone", str(origin), str(pusher)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(pusher), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(pusher), "config", "user.name", "Test"], check=True)
    (pusher / "CHANGELOG.txt").write_text("v2\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(pusher), "add", "CHANGELOG.txt"], check=True)
    subprocess.run(["git", "-C", str(pusher), "commit", "-m", "v2"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(pusher), "push", "origin", "HEAD"], check=True, capture_output=True)

    # Configure fake `.venv/bin/python` whose `--check` exits 1!
    fake_venv = clone / ".venv" / "bin"
    fake_venv.mkdir(parents=True)
    (fake_venv / "python").write_text("#!/bin/sh\nif [ \"$3\" = \"--check\" ]; then exit 1; fi\nexit 0\n", encoding="utf-8")
    (fake_venv / "python").chmod(0o755)
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    (fake_bin / "uv").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (fake_bin / "uv").chmod(0o755)

    ah_home = tmp_path / "ah_home"
    ah_home.mkdir()
    live_daemon = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)", "agent_hover.daemon", "--apply"],
        start_new_session=True,
    )
    try:
        (ah_home / "daemon.pid").write_text(f"{live_daemon.pid}\n", encoding="utf-8")
        env = {**os.environ, "AGENT_HOVER_HOME": str(ah_home), "PATH": f"{fake_bin}:{os.environ['PATH']}"}
        r = subprocess.run([str(clone / "run.sh"), "update"], cwd=str(clone), env=env,
                           capture_output=True, text=True, timeout=15)
        assert r.returncode == 1
        assert "daemon --check failed" in r.stderr
        # Running daemon MUST still be alive and untouched!
        assert live_daemon.poll() is None
        assert (ah_home / "daemon.pid").read_text().strip() == str(live_daemon.pid)
    finally:
        try:
            os.killpg(live_daemon.pid, signal.SIGKILL)
        except OSError:
            pass
        try:
            live_daemon.wait(timeout=2)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Codex Verification Pass Regressions (10 cross-feature items: 4 P1, 6 P2)
# ---------------------------------------------------------------------------


def test_verify_1_and_9_shared_config_watcher_and_ipc_queue_across_handoffs(monkeypatch):
    short_dir = Path(tempfile.mkdtemp(prefix="ah-v19-", dir="/tmp"))
    cfg_path = short_dir / "config.json"
    sock_path = short_dir / "requests.sock"
    cfg_path.write_text(json.dumps({
        "daemon": {"n_active": 8},
        "remote": {"hosts": [{"name": "gpubox", "connect": ["ssh", "gpubox"]}]},
    }))

    monkeypatch.setattr(states, "HOME", short_dir)
    monkeypatch.setattr(states, "STATE_DIR", short_dir / "state")
    monkeypatch.setattr(states, "LOG_DIR", short_dir / "log")
    monkeypatch.setattr(states, "BURIED_FILE", short_dir / "buried.json")
    monkeypatch.setattr(states, "CONFIG_FILE", cfg_path)
    monkeypatch.setattr(daemon, "PANEL_FILE", short_dir / "panel.json")
    monkeypatch.setattr(daemon, "REQUEST_DIR", short_dir / "requests")
    monkeypatch.setattr(daemon, "REQUEST_SOCK", sock_path)
    monkeypatch.setattr(daemon, "PINS_FILE", short_dir / "pins.json")
    monkeypatch.setattr(daemon, "HIDDEN_FILE", short_dir / "hidden.json")
    monkeypatch.setattr(daemon, "_pending_reload", False)

    h = remote.Host({"name": "gpubox", "connect": ["ssh", "gpubox"]})
    monkeypatch.setattr(h, "start", lambda: None)
    monkeypatch.setattr(h, "stop", lambda: None)

    rt = daemon.new_remote_runtime(shared_hosts=True)
    rt["hosts"] = [h]
    rt["cfg_watcher"] = daemon.ConfigWatcher(log_fn=lambda *a, **k: None)
    assert rt["cfg_watcher"].config["daemon"]["n_active"] == 8

    # Corrupt config.json BEFORE handoff AND enqueue an acknowledged request on requests.sock right before handoff!
    cfg_path.write_text("{ broken json ")
    iterm_ready = [False]

    orig_wait_for = daemon.asyncio.wait_for
    sent_once = [False]

    async def send_ipc_then_handoff(coro, timeout):
        if timeout != 0.2 or sent_once[0]:
            return await orig_wait_for(coro, timeout)
        sent_once[0] = True

        def _send():
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as c:
                c.settimeout(2.0)
                c.connect(str(sock_path))
                c.sendall((json.dumps({"action": "pin", "session": SID_A}) + "\n").encode("utf-8"))
                return json.loads(c.recv(1024).decode("utf-8").splitlines()[0])

        rep = await asyncio.to_thread(_send)
        assert rep == {"ok": True}
        iterm_ready[0] = True
        return await orig_wait_for(coro, 0.01)

    monkeypatch.setattr(daemon.asyncio, "wait_for", send_ipc_then_handoff)
    args = daemon.build_parser().parse_args([])
    ended = asyncio.run(daemon.run_remote_only(args, check_iterm=lambda: iterm_ready[0], remote_rt=rt))
    assert ended == "iterm2-ready"
    # The acknowledged request was NOT drained before run_remote_only exited: it MUST still sit in rt["ipc_queue"]!
    assert len(rt["ipc_queue"]) == 1 and rt["ipc_queue"][0]["action"] == "pin"

    # Now hand off into `daemon.run()` while config.json is STILL corrupt on disk!
    class _StubTerm:
        name = "iterm2"
        async def refresh(self):
            pass
        async def refresh_focus(self):
            return FocusState(None, False)
        def window_ids(self):
            return []
        def tab_counts(self):
            return {}
        def panes(self):
            return []
        def session_ids(self, managed=True, minimized=True):
            return []
        def buried(self):
            return []
        def exists(self, sid):
            return False

    ticks = [0]

    async def stop_run_after_first_tick(coro, timeout):
        if timeout != 0.2:
            return await orig_wait_for(coro, timeout)
        ticks[0] += 1
        try:
            return await orig_wait_for(coro, 0.01)
        except asyncio.TimeoutError:
            if ticks[0] == 1:
                os.kill(os.getpid(), signal.SIGTERM)
            raise

    monkeypatch.setattr(daemon.asyncio, "wait_for", stop_run_after_first_tick)
    args2 = daemon.build_parser().parse_args([])
    asyncio.run(daemon.run(None, args2, remote_rt=rt, term=_StubTerm()))

    # 1. `args2.n` inherited 8 from the shared ConfigWatcher (not default 5 from `{}`)!
    assert args2.n == 8
    # 2. The acknowledged `pin` request from before the handoff was executed by `run()`!
    assert SID_A in daemon.load_pins()
    assert rt["ipc_queue"] == []


def test_verify_2_bus_remote_enforces_can_file_drop_permissions():
    h_obs = remote.Host({
        "name": "obs-box", "device": "obs-dev",
        "connect": ["ssh", "obs-box"], "trusted": True, "permissions": "observe",
    })
    h_obs.trusted = True
    h_peer = remote.Host({
        "name": "peer-box", "device": "peer-dev",
        "connect": ["ssh", "peer-box"], "trusted": True, "permissions": "peer",
    })
    h_peer.trusted = True

    rem_raw = [
        {"device": "obs-dev", "address": "@lead1", "kind": "codex", "role": "orchestrator",
         "lead": None, "cwd": "/srv/a", "state": "idle", "updated_at": 100.0},
        {"device": "peer-dev", "address": "@lead2", "kind": "claude", "role": "orchestrator",
         "lead": None, "cwd": "/srv/b", "state": "idle", "updated_at": 100.0},
        {"device": "unconfigured-dev", "address": "@lead3", "kind": "claude", "role": "orchestrator",
         "lead": None, "cwd": "/srv/c", "state": "idle", "updated_at": 100.0},
    ]
    perms = daemon._device_file_drop_permissions([h_obs, h_peer])
    projected = {r["device"]: r for r in bus.panel_remote_sessions(rem_raw, far_rows=[], device_file_drop=perms)}
    assert projected["obs-dev"]["can_file_drop"] is False
    assert projected["peer-dev"]["can_file_drop"] is True
    assert "can_file_drop" not in projected["unconfigured-dev"]

    swift_src = (daemon.REPO / "panel" / "AgentHoverPanel.swift").read_text(encoding="utf-8")
    assert "let can_file_drop: Bool?" in swift_src
    assert "can_file_drop != false" in swift_src


def test_verify_3_wezterm_plain_shells_excludes_running_shell_scripts(monkeypatch, tmp_path):
    from agent_hover.backends import wezterm_backend

    P = wezterm_backend.Process
    procs_map = {
        "ttys001": [P(10, 1, "Ss+", "-zsh")],
        "ttys002": [P(20, 1, "Ss+", "/bin/bash /Users/x/deploy.sh")],
        "ttys003": [P(30, 1, "Ss+", "zsh -c 'sleep 30'")],
    }
    monkeypatch.setattr(wezterm_backend, "processes_by_tty", lambda: procs_map)

    async def _fake_run_cli(*args, **kw):
        if args[0] == "list":
            return 0, json.dumps([
                {"window_id": 1, "tab_id": 11, "pane_id": 1, "workspace": "default", "title": "zsh",
                 "tab_title": "", "cwd": f"file://{tmp_path}/", "is_active": True, "tty_name": "/dev/ttys001"},
                {"window_id": 1, "tab_id": 12, "pane_id": 2, "workspace": "default", "title": "deploy",
                 "tab_title": "", "cwd": f"file://{tmp_path}/", "is_active": True, "tty_name": "/dev/ttys002"},
                {"window_id": 1, "tab_id": 13, "pane_id": 3, "workspace": "default", "title": "inline",
                 "tab_title": "", "cwd": f"file://{tmp_path}/", "is_active": True, "tty_name": "/dev/ttys003"},
            ])
        if args[0] == "list-clients":
            return 0, json.dumps([{"pid": 777, "workspace": "default", "focused_pane_id": 1}])
        return 0, ""

    monkeypatch.setattr(wezterm_cli, "run_cli", _fake_run_cli)
    monkeypatch.setattr(wezterm_cli, "is_frontmost", lambda: True)

    async def _check():
        term = wezterm_backend.WezTermBackend("sock", 777)
        await term.refresh()
        await term.refresh_focus()
        assert await term.get("wz-777-1", "job_name") == "-zsh"
        assert await term.get("wz-777-2", "job_name") == "deploy.sh"
        assert await term.get("wz-777-3", "job_name") == "zsh:-c"
        shells = await daemon.plain_shells(term, {})
        assert [s for _, s, _ in shells] == ["wz-777-1"]

    asyncio.run(_check())


def test_verify_4_ipc_request_field_type_validation_and_handle_requests_guard(monkeypatch):
    short_dir = Path(tempfile.mkdtemp(prefix="ah-v4-", dir="/tmp"))
    sock_path = short_dir / "requests.sock"
    req_dir = short_dir / "requests"
    req_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(states, "HOME", short_dir)
    monkeypatch.setattr(daemon, "REQUEST_SOCK", sock_path)
    monkeypatch.setattr(daemon, "REQUEST_DIR", req_dir)

    async def _test_sock():
        srv = daemon.RequestSocketServer(path=sock_path, log_fn=lambda *a, **k: None, peer_checker=lambda pid: False)
        assert await srv.start() is True
        try:
            def _send(obj):
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as c:
                    c.settimeout(2.0)
                    c.connect(str(sock_path))
                    c.sendall((json.dumps(obj) + "\n").encode("utf-8"))
                    return json.loads(c.recv(1024).decode("utf-8").splitlines()[0])

            for bad in (
                {"action": "raise", "session": ["list-not-str"]},
                {"action": "bus_rename", "session": SID_A, "node": 123},
                {"action": "close", "session": SID_A, "last": "not-a-float"},
                {"action": "reopen", "sessions": [999]},
                {"action": "bus_end", "session": SID_A, "cancel_open": "yes"},
            ):
                rep = await asyncio.to_thread(_send, bad)
                assert rep == {"ok": False, "error": "invalid request fields"}, (bad, rep)
            assert srv.drain() == []
        finally:
            await srv.close()

    asyncio.run(_test_sock())

    # Malformed request file in REQUEST_DIR logs bad_request and never aborts subsequent valid requests!
    logged = []
    activated = []
    monkeypatch.setattr(daemon, "log", lambda kind, **kw: logged.append((kind, kw)))

    class _StubTerm:
        name = "iterm2"
        def buried(self):
            return []
        async def refresh(self):
            pass
        def exists(self, sid):
            return sid == SID_A
        async def activate(self, sid):
            activated.append(sid)

    (req_dir / "01-bad.json").write_text(json.dumps({"action": "raise", "session": {"nested": 1}}))
    (req_dir / "02-good.json").write_text(json.dumps({"action": "raise", "session": SID_A}))
    asyncio.run(daemon.handle_requests(_StubTerm(), {}, {}))
    assert any(k == "bad_request" for k, _ in logged)
    assert activated == [SID_A]


def test_verify_5_exec_bus_drop_treats_windows_and_wsl_scopes_as_distinct_bus_stores(monkeypatch):
    h = windows_host.WindowsHost({
        "name": "winpc", "os": "windows", "wsl": "Ubuntu",
        "connect": ["ssh", "winpc"], "trusted": True,
    })
    h.trusted = True
    h.wsl_running = True
    win_row = {
        "key": "win-codex-4200", "pane": "", "tmux_session": "", "window": "", "pane_index": "",
        "name": "win-src", "agent": "codex", "agent_session": SID_A, "state": "idle", "since": 100.0,
        "cwd": "C:/Users/rad/src", "win_native": True,
    }
    wsl_row = {
        "key": "tmux-900-1", "pane": "%1", "tmux_session": "main", "window": "0", "pane_index": "0",
        "name": "wsl-dst", "agent": "claude", "agent_session": SID_B, "state": "idle", "since": 100.0,
        "cwd": "/home/rad/dst", "session_pid": 902, "pane_pid": "901", "tmux_pid": "900",
    }
    live_nodes = []
    h.rows = {"win-codex-4200": win_row, "tmux-900-1": wsl_row}
    h.ts = time.time()
    monkeypatch.setattr(h, "look", lambda screens=(): (dict(h.rows), list(live_nodes)))

    # 1. When cross-device mode is OFF on WSL, Windows -> WSL drop on the same WindowsHost MUST fail with NO_CROSS!
    monkeypatch.setattr(h, "device_of", lambda scope=None: ("winpc", True) if scope == "windows" else ("winpc-wsl", False))
    notice = [None]
    drop_req = {
        "action": "bus_drop",
        "session": "winpc:win-codex-4200", "agent": "codex", "agent_session": SID_A,
        "target_session": "winpc:tmux-900-1", "target_agent": "claude", "target_agent_session": SID_B,
    }
    asyncio.run(daemon._exec_bus_drop(None, drop_req, hosts=[h], notice_ref=notice))
    assert notice[0]["ok"] is False and notice[0]["text"] == trusted.NO_CROSS

    # 2. When cross-device mode is ON on both scopes, WSL target is promoted and Windows source joins `winpc-wsl/@wsl-lead`!
    monkeypatch.setattr(h, "device_of", lambda scope=None: ("winpc", True) if scope == "windows" else ("winpc-wsl", True))
    joined_leads = []

    def fake_register(host, req, row):
        if req["action"] == "bus_lead":
            live_nodes.append({
                "name": "wsl-lead", "kind": "claude", "role": "orchestrator",
                "native_id": SID_B, "gone_at": None, "device": "winpc-wsl", "scope": "wsl",
            })
            return True, "ok", "@wsl-lead"
        joined_leads.append(req.get("lead"))
        return True, "ok", "@win-worker"

    monkeypatch.setattr(trusted, "register", fake_register)
    notice2 = [None]
    asyncio.run(daemon._exec_bus_drop(None, drop_req, hosts=[h], notice_ref=notice2))
    assert notice2[0]["ok"] is True, notice2[0]
    assert joined_leads == ["winpc-wsl/@wsl-lead"]  # cross-device lead address, never bare `wsl-lead`!


def test_verify_6_windows_host_device_of_wsl_failure_never_falls_back_to_windows_identity(monkeypatch):
    h = windows_host.WindowsHost({
        "name": "winpc", "os": "windows", "wsl": "Ubuntu",
        "connect": ["ssh", "winpc"], "trusted": True,
    })
    h.wsl_running = True
    ps_calls = []

    def fake_pipe(cmd, script, timeout):
        if "powershell" in cmd:
            ps_calls.append(script)
            return 0, json.dumps({"settings": {"device_id": "winpc", "cross_device": True}})
        # Simulate WSL `bus remote status` failing (e.g. bus not installed in WSL).
        return 127, "agent-bus is not installed"

    monkeypatch.setattr(h, "_pipe", fake_pipe)

    # WSL scope (and default scope on a WSL-configured WindowsHost) MUST return ("local", False) and NOT touch PowerShell!
    assert h.device_of(scope="wsl") == ("local", False)
    assert h.device_of() == ("local", False)
    assert ps_calls == []

    # Explicit Windows scope still reads Windows config.json cleanly.
    assert h.device_of(scope="windows") == ("winpc", True)
    assert len(ps_calls) == 1


def test_verify_7_portproxy_fallback_requires_tmux_evidence():
    wsl_host = remote.Host({
        "name": "office-wsl", "device": "winpc-wsl",
        "connect": ["ssh", "-p", "2222", "winpc"],
    })
    dest_fn = lambda argv: ("100.64.0.42", "2222") if "-p" in argv else None

    # 1. Plain `ssh -p 2222 winpc` shell (no tmux in cmd, no tag, even with `main` in title and len(all_attached)==1) -> NEVER hijacked!
    no_tmux = remote.fallback_target_ttys(
        wsl_host, "main",
        {"/dev/ttys041": "rad@winpc:~/main"},
        all_attached={"main"},
        other_matched=set(),
        dest_resolver=dest_fn,
        tty_cmds_fn=lambda _: {"/dev/ttys041": ["ssh -p 2222 winpc"]},
    )
    assert no_tmux == []

    # 2. Explicit `tmux attach` without `-t` matches when len(all_attached) == 1.
    with_tmux = remote.fallback_target_ttys(
        wsl_host, "main",
        {"/dev/ttys041": "winpc"},
        all_attached={"main"},
        other_matched=set(),
        dest_resolver=dest_fn,
        tty_cmds_fn=lambda _: {"/dev/ttys041": ['ssh -p 2222 -t winpc "tmux attach"']},
    )
    assert with_tmux == ["/dev/ttys041"]

    # 3. `tmux attach -t other` (wrong session) -> rejected!
    wrong_tmux = remote.fallback_target_ttys(
        wsl_host, "main",
        {"/dev/ttys041": "winpc"},
        all_attached={"main"},
        other_matched=set(),
        dest_resolver=dest_fn,
        tty_cmds_fn=lambda _: {"/dev/ttys041": ['ssh -p 2222 -t winpc "tmux attach -t other"']},
    )
    assert wrong_tmux == []

    # 4. Pane previously tagged with `office-wsl:main` in `remote_tabs` matches via `tagged_ttys`.
    via_tag = remote.fallback_target_ttys(
        wsl_host, "main",
        {"/dev/ttys041": "winpc"},
        all_attached={"main", "work"},
        other_matched=set(),
        dest_resolver=dest_fn,
        tty_cmds_fn=lambda _: {"/dev/ttys041": ["ssh -p 2222 winpc"]},
        tagged_ttys={"/dev/ttys041"},
    )
    assert via_tag == ["/dev/ttys041"]


def test_verify_8_swift_panel_distinguishes_delivered_no_ack_from_unreachable():
    swift_src = (daemon.REPO / "panel" / "AgentHoverPanel.swift").read_text(encoding="utf-8")
    assert "case deliveredNoAck" in swift_src
    assert "anyBytesSent ? .deliveredNoAck : .unreachable" in swift_src
    assert "case .deliveredNoAck:" in swift_src


def test_verify_10_windows_agy_preserves_idle_since_across_scans(monkeypatch):
    t0 = 1_800_000_000.0
    cur_cid = [SID_C]

    def make_ps():
        return "\n".join([
            "@@section host RAD-D6",
            "@@section wsl stopped",
            "@@section win",
            "5300 - 900 310000",
            "@@section agy",
            json.dumps([{"pid": 5300, "conversation": cur_cid[0], "cwd": "C:\\Users\\rad\\proj", "title": "Agy"}]),
            "@@section end",
        ])

    h = windows_host.WindowsHost({"name": "winpc", "os": "windows", "connect": ["ssh", "winpc"]})
    monkeypatch.setattr(h, "_pipe", lambda cmd, script, timeout: (0, make_ps()))

    assert h.scan(t0) is True
    assert h.fresh_rows(t0)["win-agy-5300"]["since"] == t0

    # Subsequent scan 650 s later with unchanged (agent, agent_session, state) keeps `since == t0` and enables idle backoff!
    assert h.scan(t0 + 650) is True
    assert h.fresh_rows(t0 + 650)["win-agy-5300"]["since"] == t0
    assert h.next_interval(t0 + 650) > h.interval

    # Changing conversation resets `since` to the new scan timestamp.
    cur_cid[0] = SID_D
    assert h.scan(t0 + 700) is True
    assert h.fresh_rows(t0 + 700)["win-agy-5300"]["since"] == t0 + 700


# ---------------------------------------------------------------------------
# Codex Confirmation Pass Regressions (11 items: 3 P1, 7 P2, 1 P3)
# ---------------------------------------------------------------------------


def test_confirm_1_proc_pidpath_verifies_panel_executable_and_blocks_exec_a_spoof(monkeypatch, tmp_path):
    monkeypatch.setattr(states, "HOME", tmp_path)
    fake_bin = tmp_path / ".build" / "agent-hover-panel"
    fake_bin.parent.mkdir(parents=True, exist_ok=True)
    fake_bin.write_bytes(b"")

    # 1. Real macOS XNU `libproc.proc_pidpath` resolves current Python process executable path cleanly.
    my_kernel_path = daemon._proc_pidpath(os.getpid())
    assert isinstance(my_kernel_path, str) and len(my_kernel_path) > 0
    assert os.path.realpath(my_kernel_path) == os.path.realpath(sys.executable)

    # 2. Agent subprocess writes its own PID to `panel.pid` AND spoofs `argv[0] = .../agent-hover-panel` via `exec -a`:
    #    kernel `proc_pidpath` returns `/usr/bin/python3` -> panel fast-path rejects it and ancestry catches `codex`!
    (tmp_path / "panel.pid").write_text("900\n", encoding="utf-8")
    ps_tree = {
        1: (0, "/sbin/launchd"),
        500: (1, "codex"),
        900: (500, f"{fake_bin} --spoofed"),
    }
    spoof_argv = {
        1: ["/sbin/launchd"],
        500: ["codex"],
        900: [str(fake_bin)],
    }
    assert daemon.peer_is_agent_process(
        900,
        argv_fn=spoof_argv.get,
        ps_tree_fn=lambda: ps_tree,
        pidpath_fn={900: "/usr/bin/python3"}.get,
        expected_panel_bin=fake_bin,
    ) is True

    # 3. Genuine `.build/agent-hover-panel` binary verified via symlinked realpath + matching `panel.pid` -> trusted!
    symlink_bin = tmp_path / "panel-link"
    symlink_bin.symlink_to(fake_bin)
    assert daemon.peer_is_agent_process(
        900,
        argv_fn=spoof_argv.get,
        ps_tree_fn=lambda: ps_tree,
        pidpath_fn={900: str(symlink_bin)}.get,
        expected_panel_bin=fake_bin,
    ) is False


def test_confirm_2_reject_null_permissions_and_inherit_remote_permissions():
    assert trusted.valid_permissions(None) is False
    assert trusted.valid_permissions("observe") is True

    # 1. Explicit `"permissions": null` in `remote` or `remote.hosts[i]` is rejected by `validate_config()`!
    with pytest.raises(ValueError, match="remote.permissions"):
        daemon.validate_config({"remote": {"permissions": None}})
    with pytest.raises(ValueError, match=r"remote\.hosts\[0\]\.permissions"):
        daemon.validate_config({
            "remote": {
                "permissions": "observe",
                "hosts": [{"name": "gpubox", "connect": ["ssh", "gpubox"], "permissions": None}],
            }
        })

    # 2. When `"permissions"` is omitted on a host, it inherits `remote.permissions` (`"observe"` / `"peer"`),
    #    and only defaults to `"full"` when BOTH `remote.permissions` and `host.permissions` are omitted!
    hosts_inherited = remote.load_hosts({
        "remote": {
            "trusted": True,
            "permissions": "observe",
            "hosts": [
                {"name": "obs-inherited", "connect": ["ssh", "gpubox"]},
                {"name": "peer-override", "connect": ["ssh", "rad"], "permissions": "peer"},
            ],
        }
    }, start=False)
    for h in hosts_inherited:
        h.trusted = True
    assert trusted.host_capabilities(hosts_inherited[0]) == frozenset({"observe"})
    assert trusted.host_capabilities(hosts_inherited[1]) == frozenset({"observe", "file_drop", "team"})

    hosts_default_full = remote.load_hosts({
        "remote": {
            "trusted": True,
            "hosts": [{"name": "full-default", "connect": ["ssh", "gpubox"]}],
        }
    }, start=False)
    hosts_default_full[0].trusted = True
    assert "close" in trusted.host_capabilities(hosts_default_full[0])

    # 3. Direct `Host` construction with explicit `"permissions": None` fails closed to `"observe"` (never upgrades!).
    h_null = remote.Host(
        {"name": "gpubox", "connect": ["ssh", "gpubox"], "trusted": True, "permissions": None},
        default_permissions="peer",
    )
    h_null.trusted = True
    assert trusted.host_capabilities(h_null) == frozenset({"observe"})


def test_confirm_3_host_leads_and_swift_panel_scope_disambiguation():
    h = windows_host.WindowsHost({
        "name": "winpc", "os": "windows", "wsl": "Ubuntu",
        "connect": ["ssh", "winpc"], "trusted": True,
    })
    h.trusted = True
    h.ts = time.time()
    h.bus_device = "winpc"
    h.wsl_bus_device = "winpc-wsl"
    h.nodes = [
        {"name": "boss", "kind": "codex", "role": "orchestrator", "native_id": SID_A,
         "gone_at": None, "device": "winpc", "scope": "windows", "team_name": "WinTeam"},
        {"name": "boss", "kind": "claude", "role": "orchestrator", "native_id": SID_B,
         "gone_at": None, "device": "winpc-wsl", "scope": "wsl", "team_name": "WslTeam"},
    ]
    leads = trusted.host_leads([h])
    assert leads == [
        {"host": "winpc", "trusted": True, "name": "boss", "agent": "codex", "native_id": SID_A,
         "device": "winpc", "team_name": "WinTeam", "scope": "windows"},
        {"host": "winpc", "trusted": True, "name": "boss", "agent": "claude", "native_id": SID_B,
         "device": "winpc-wsl", "team_name": "WslTeam", "scope": "wsl"},
    ]

    swift_src = (daemon.REPO / "panel" / "AgentHoverPanel.swift").read_text(encoding="utf-8")
    assert "let scope: String?" in swift_src
    assert "func sameHostStore(_ row: Row, host leadHost: String?, scope leadScope: String?) -> Bool" in swift_src
    assert '(row.effectiveBusScope == "windows") == (leadScope == "windows")' in swift_src


def test_confirm_4_exec_bus_drop_qualifies_cross_store_leads_before_verify_drop(monkeypatch):
    # Both Windows and WSL stores on `winpc` have an orchestrator named `@boss` with DIFFERENT `native_id`s!
    # Dropping a Windows worker onto the WSL `@boss` (`lead_scope='wsl'`, `lead_native_id=SID_B`) MUST qualify
    # `winpc-wsl/@boss` BEFORE `bus.verify_drop()` runs so `verify_drop` does not compare `SID_B` against
    # Windows `source.nodes`'s `@boss` (`SID_C`)!
    h = windows_host.WindowsHost({
        "name": "winpc", "os": "windows", "wsl": "Ubuntu",
        "connect": ["ssh", "winpc"], "trusted": True,
    })
    h.trusted = True
    h.wsl_running = True
    win_worker_row = {
        "key": "win-codex-4200", "pane": "", "tmux_session": "", "window": "", "pane_index": "",
        "name": "win-worker", "agent": "codex", "agent_session": SID_A, "state": "idle", "since": 100.0,
        "cwd": "C:/Users/rad/src", "win_native": True,
    }
    win_boss = {
        "name": "boss", "kind": "codex", "role": "orchestrator", "native_id": SID_C,
        "gone_at": None, "device": "winpc", "scope": "windows",
    }
    wsl_boss = {
        "name": "boss", "kind": "claude", "role": "orchestrator", "native_id": SID_B,
        "gone_at": None, "device": "winpc-wsl", "scope": "wsl",
    }
    h.rows = {"win-codex-4200": win_worker_row}
    h.nodes = [win_boss, wsl_boss]
    h.ts = time.time()
    monkeypatch.setattr(h, "look", lambda screens=(): (dict(h.rows), [win_boss, wsl_boss]))
    monkeypatch.setattr(h, "device_of", lambda scope=None: ("winpc", True) if scope == "windows" else ("winpc-wsl", True))
    orig_sleep = asyncio.sleep
    monkeypatch.setattr(daemon, "BUS_DROP_SYNC_S", 4.0)
    monkeypatch.setattr(daemon.asyncio, "sleep", lambda _s: orig_sleep(0.01))

    attempts = [0]
    joined_reqs = []

    def fake_register(host, req, row):
        attempts[0] += 1
        if attempts[0] == 1:
            # Force one sync-wait retry (`waited = True`) to prove `verify_req` keeps the qualified lead!
            return False, "err", f"{req['lead']} {trusted.NOT_SYNCED}"
        joined_reqs.append(dict(req))
        return True, "ok", "@win-worker"

    monkeypatch.setattr(trusted, "register", fake_register)
    notice = [None]
    asyncio.run(daemon._exec_bus_drop(
        None,
        {
            "action": "bus_drop",
            "session": "winpc:win-codex-4200", "agent": "codex", "agent_session": SID_A,
            "lead": "boss", "lead_host": "winpc", "lead_scope": "wsl",
            "lead_agent": "claude", "lead_native_id": SID_B,
        },
        hosts=[h],
        notice_ref=notice,
    ))
    assert notice[0]["ok"] is True, notice[0]
    assert attempts[0] == 2
    assert len(joined_reqs) == 1
    assert joined_reqs[0]["lead"] == "winpc-wsl/@boss"


def test_confirm_5_drain_acknowledged_ipc_queue_before_exec_reload(monkeypatch):
    short_dir = Path(tempfile.mkdtemp(prefix="ah-c5-", dir="/tmp"))
    cfg_path = short_dir / "config.json"
    sock_path = short_dir / "requests.sock"
    cfg_path.write_text(json.dumps({
        "remote": {"hosts": [{"name": "gpubox", "connect": ["ssh", "gpubox"]}]},
    }))
    monkeypatch.setattr(states, "HOME", short_dir)
    monkeypatch.setattr(states, "STATE_DIR", short_dir / "state")
    monkeypatch.setattr(states, "LOG_DIR", short_dir / "log")
    monkeypatch.setattr(states, "BURIED_FILE", short_dir / "buried.json")
    monkeypatch.setattr(states, "CONFIG_FILE", cfg_path)
    monkeypatch.setattr(daemon, "PANEL_FILE", short_dir / "panel.json")
    monkeypatch.setattr(daemon, "REQUEST_DIR", short_dir / "requests")
    monkeypatch.setattr(daemon, "REQUEST_SOCK", sock_path)
    monkeypatch.setattr(daemon, "PINS_FILE", short_dir / "pins.json")
    monkeypatch.setattr(daemon, "HIDDEN_FILE", short_dir / "hidden.json")
    monkeypatch.setattr(daemon, "_pending_reload", False)

    h = remote.Host({"name": "gpubox", "connect": ["ssh", "gpubox"]})
    monkeypatch.setattr(h, "start", lambda: None)
    monkeypatch.setattr(h, "stop", lambda: None)
    rt = daemon.new_remote_runtime(shared_hosts=True)
    rt["hosts"] = [h]

    orig_wait_for = daemon.asyncio.wait_for
    sent_once = [False]

    async def send_ipc_then_sigusr1(coro, timeout):
        if timeout != 0.2 or sent_once[0]:
            return await orig_wait_for(coro, timeout)
        sent_once[0] = True

        def _send():
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as c:
                c.settimeout(2.0)
                c.connect(str(sock_path))
                c.sendall((json.dumps({"action": "pin", "session": SID_B}) + "\n").encode("utf-8"))
                return json.loads(c.recv(1024).decode("utf-8").splitlines()[0])

        rep = await asyncio.to_thread(_send)
        assert rep == {"ok": True}
        # Immediately trigger reload right after IPC acknowledgment!
        os.kill(os.getpid(), signal.SIGUSR1)
        return await orig_wait_for(coro, 0.05)

    monkeypatch.setattr(daemon.asyncio, "wait_for", send_ipc_then_sigusr1)
    args = daemon.build_parser().parse_args([])
    ended = asyncio.run(daemon.run_remote_only(args, check_iterm=lambda: False, check_wezterm=lambda: False, remote_rt=rt))
    assert ended == daemon.RELOAD
    # The acknowledged `pin` request was drained and persisted to `pins.json` BEFORE returning `RELOAD` / `exec_reload`!
    assert SID_B in daemon.load_pins()
    assert rt["ipc_queue"] == []


def test_confirm_6_and_10_swift_file_drop_recheck_and_background_ipc_queue():
    swift_src = (daemon.REPO / "panel" / "AgentHoverPanel.swift").read_text(encoding="utf-8")
    # #6: Re-checks fresh snapshot + canFileDropCap / acceptsDrop right at confirmation time.
    assert "func fileDropValidationError(for target: DropTarget) -> String?" in swift_src
    assert "reloadSnapshotFromDisk()" in swift_src
    assert "guard row.canFileDropCap else" in swift_src
    assert "guard rem.acceptsDrop else" in swift_src
    assert swift_src.count("fileDropValidationError(for: target)") >= 2

    # #10: Serial background IPC queue for socket I/O & fallback file writes with main-thread notice hops.
    assert 'DispatchQueue(label: "agent-hover.ipc", qos: .userInitiated)' in swift_src
    assert "ipcQueue.async" in swift_src


def test_confirm_7_independent_iterm_and_wezterm_probes_on_live_terminal_switch(monkeypatch):
    short_dir = Path(tempfile.mkdtemp(prefix="ah-c7-", dir="/tmp"))
    cfg_path = short_dir / "config.json"
    cfg_path.write_text(json.dumps({
        "terminal": "wezterm",
        "remote": {"hosts": [{"name": "gpubox", "connect": ["ssh", "gpubox"]}]},
    }))
    monkeypatch.setattr(states, "HOME", short_dir)
    monkeypatch.setattr(states, "STATE_DIR", short_dir / "state")
    monkeypatch.setattr(states, "LOG_DIR", short_dir / "log")
    monkeypatch.setattr(states, "BURIED_FILE", short_dir / "buried.json")
    monkeypatch.setattr(states, "CONFIG_FILE", cfg_path)
    monkeypatch.setattr(daemon, "PANEL_FILE", short_dir / "panel.json")
    monkeypatch.setattr(daemon, "REQUEST_DIR", short_dir / "requests")
    monkeypatch.setattr(daemon, "REQUEST_SOCK", short_dir / "requests.sock")
    monkeypatch.setattr(daemon, "PINS_FILE", short_dir / "pins.json")
    monkeypatch.setattr(daemon, "HIDDEN_FILE", short_dir / "hidden.json")

    h = remote.Host({"name": "gpubox", "connect": ["ssh", "gpubox"]})
    monkeypatch.setattr(h, "start", lambda: None)
    monkeypatch.setattr(h, "stop", lambda: None)
    rt = daemon.new_remote_runtime(shared_hosts=True)
    rt["hosts"] = [h]

    # WezTerm is NOT running (`check_wezterm=False`), while iTerm2 IS running (`check_iterm=True`)!
    # Live-editing `config.json` `"terminal"` from `"wezterm"` to `"auto"` must probe `check_iterm` (True)
    # independently of `check_wezterm` (False) and return `"iterm2-ready"`!
    orig_wait_for = daemon.asyncio.wait_for
    edited = [False]

    async def edit_terminal_to_auto(coro, timeout):
        if timeout != 0.2:
            return await orig_wait_for(coro, timeout)
        if not edited[0]:
            edited[0] = True
            cfg_path.write_text(json.dumps({
                "terminal": "auto",
                "remote": {"hosts": [{"name": "gpubox", "connect": ["ssh", "gpubox"]}]},
            }))
        return await orig_wait_for(coro, 0.01)

    monkeypatch.setattr(daemon.asyncio, "wait_for", edit_terminal_to_auto)
    iterm_probes, wezterm_probes = [0], [0]

    def probe_iterm():
        iterm_probes[0] += 1
        return True

    def probe_wz():
        wezterm_probes[0] += 1
        return False

    args = daemon.build_parser().parse_args([])
    ended = asyncio.run(
        daemon.run_remote_only(args, check_iterm=probe_iterm, check_wezterm=probe_wz, remote_rt=rt)
    )
    assert ended == "iterm2-ready"
    assert wezterm_probes[0] >= 1
    assert iterm_probes[0] >= 1


def test_confirm_8_validate_config_rejects_incomplete_or_duplicate_hosts():
    # Missing `name` on enabled host -> rejected
    with pytest.raises(ValueError, match=r"remote\.hosts\[0\]\.name"):
        daemon.validate_config({"remote": {"hosts": [{"connect": ["ssh", "gpubox"]}]}})

    # Missing `connect` on enabled host -> rejected
    with pytest.raises(TypeError, match=r"remote\.hosts\[0\]\.connect"):
        daemon.validate_config({"remote": {"hosts": [{"name": "gpubox"}]}})

    # Duplicate host names -> rejected
    with pytest.raises(ValueError, match="duplicate host name"):
        daemon.validate_config({
            "remote": {
                "hosts": [
                    {"name": "gpubox", "connect": ["ssh", "gpubox"]},
                    {"name": "gpubox", "connect": ["ssh", "gpubox-2"]},
                ]
            }
        })

    # Windows host without `wsl` is valid (`README.md:248`), while invalid `wsl` is rejected!
    daemon.validate_config({
        "remote": {"hosts": [{"name": "winpc", "os": "windows", "connect": ["ssh", "winpc"]}]}
    })
    with pytest.raises(ValueError, match=r"remote\.hosts\[0\]\.wsl"):
        daemon.validate_config({
            "remote": {"hosts": [{"name": "winpc", "os": "windows", "wsl": "../bad", "connect": ["ssh", "winpc"]}]}
        })

    # Disabled host without `connect` remains permitted
    daemon.validate_config({"remote": {"hosts": [{"name": "disabled-box", "enabled": False}]}})


def test_confirm_9_ssh_destination_includes_user_preventing_cross_user_nat_match():
    # Real `ssh -G` resolves `(user, hostname, port)` and distinguishes `alice@` vs `bob@` on same host:port!
    dest_alice = remote.ssh_destination(["ssh", "-p", "2222", "alice@127.0.0.1"])
    dest_bob = remote.ssh_destination(["ssh", "-p", "2222", "bob@127.0.0.1"])
    assert dest_alice == ("alice", "127.0.0.1", "2222")
    assert dest_bob == ("bob", "127.0.0.1", "2222")
    assert dest_alice != dest_bob

    # `tailscale ssh` also resolves `(user, hostname, port)` for both `user@host` and `-l user host`.
    assert remote.ssh_destination(["tailscale", "ssh", "alice@winpc"]) == ("alice", "winpc", "22")
    assert remote.ssh_destination(["tailscale", "ssh", "-l", "bob", "winpc"]) == ("bob", "winpc", "22")

    # Fallback click-to-raise refuses a tab connected to the same NAT host:port as a DIFFERENT SSH user!
    wsl_host = remote.Host({
        "name": "office-wsl",
        "connect": ["ssh", "-p", "2222", "alice@127.0.0.1"],
    })
    matched = remote.fallback_target_ttys(
        wsl_host, "main",
        {"/dev/ttys041": "bob", "/dev/ttys042": "alice"},
        all_attached={"main"},
        other_matched=set(),
        tty_cmds_fn=lambda _: {
            "/dev/ttys041": ['ssh -p 2222 -t bob@127.0.0.1 "tmux attach -t main"'],
            "/dev/ttys042": ['ssh -p 2222 -t alice@127.0.0.1 "tmux attach -t main"'],
        },
    )
    assert matched == ["/dev/ttys042"]


def test_confirm_11_restore_propagates_nonzero_exit_status_on_failure(monkeypatch, tmp_path):
    monkeypatch.setattr(states, "HOME", tmp_path)
    monkeypatch.setattr(states, "BURIED_FILE", tmp_path / "buried.json")
    daemon.save_buried({"wz-99999-1": {"window": "1", "index": 0, "ts": 1.0}})

    async def fail_wz_connect(_only):
        raise daemon.WezTermError("wezterm closed")

    monkeypatch.setattr(daemon.WezTermBackend, "connect", fail_wz_connect)
    rc = daemon.main(["--restore"])
    assert rc == 1

    # When unbury succeeds cleanly, `main(["--restore"])` returns 0.
    class _OkTerm:
        async def unbury(self, sid, info, keep_selection=True):
            return True

    async def ok_wz_connect(_only):
        return _OkTerm()

    monkeypatch.setattr(daemon.WezTermBackend, "connect", ok_wz_connect)
    rc_ok = daemon.main(["--restore"])
    assert rc_ok == 0
    assert daemon.load_buried() == {}


# ---------------------------------------------------------------------------
# Codex Clean-Slate Review Regressions (12 items: 4 P1, 8 P2)
# ---------------------------------------------------------------------------


def test_cleanslate_1_reload_ipc_uses_unlinked_fd_and_never_reads_disk_stash(monkeypatch, tmp_path):
    monkeypatch.setattr(states, "HOME", tmp_path)
    # Plant a forged `.reload-ipc-queue.json` on disk: `new_remote_runtime()` MUST ignore it completely!
    forged_file = tmp_path / ".reload-ipc-queue.json"
    forged_file.write_text(json.dumps([{"action": "close", "session": SID_A, "last": 100.0}]))
    rt = daemon.new_remote_runtime(shared_hosts=True)
    assert rt["ipc_queue"] == []
    assert not hasattr(daemon, "_load_reload_ipc_stash")

    # Authenticated leftover IPC items pass across `exec_reload` via unlinked anonymous `--reload-ipc-fd`
    # and the FD is closed immediately upon `_consume_reload_ipc_fd()`.
    items = [{"action": "pin", "session": SID_A}]
    fd = daemon._open_reload_ipc_fd(items)
    assert isinstance(fd, int) and fd >= 0
    assert os.get_inheritable(fd) is True

    # Verify `--reload-ipc-fd` and `--keep-buried` are stripped before subsequent reloads.
    cleaned = daemon._strip_internal_reload_flags(["--apply", "--keep-buried", "--reload-ipc-fd", str(fd), "--n", "4"])
    assert cleaned == ["--apply", "--n", "4"]

    loaded = daemon._consume_reload_ipc_fd(fd)
    assert loaded == items
    # `fd` MUST already be closed so it never leaks into child processes.
    with pytest.raises(OSError):
        os.fstat(fd)

    # Verify `exec_reload` passes `--reload-ipc-fd <fd>` to `os.execv` when `leftover_ipc` is non-empty.
    exec_calls = []

    def fake_execv(exe, argv):
        exec_calls.append((exe, list(argv)))
        raise RuntimeError("stop-execv")

    monkeypatch.setattr(daemon.os, "execv", fake_execv)
    with pytest.raises(RuntimeError, match="stop-execv"):
        daemon.exec_reload(None, ["--apply", "--keep-buried", "--reload-ipc-fd", "99"], leftover_ipc=items)
    assert len(exec_calls) == 1
    passed_argv = exec_calls[0][1]
    assert "--keep-buried" not in passed_argv
    assert "99" not in passed_argv
    assert "--reload-ipc-fd" in passed_argv


def test_cleanslate_2_validate_config_accepts_windows_host_without_wsl():
    # Omitted `"wsl"` and `"wsl": None` are valid on Windows hosts (`README.md:248` & `windows_host.valid_wsl`).
    daemon.validate_config({
        "remote": {
            "hosts": [
                {"name": "win-only", "os": "windows", "connect": ["ssh", "winpc"]},
                {"name": "win-null-wsl", "os": "windows", "wsl": None, "connect": ["ssh", "winpc-2"]},
                {"name": "win-with-wsl", "os": "windows", "wsl": "Ubuntu-24.04", "connect": ["ssh", "winpc-3"]},
            ]
        }
    })
    for bad_wsl in ("", "bad name", "../escape", 123):
        with pytest.raises(ValueError, match="wsl"):
            daemon.validate_config({
                "remote": {"hosts": [{"name": "winpc", "os": "windows", "wsl": bad_wsl, "connect": ["ssh", "winpc"]}]}
            })


def test_cleanslate_3_and_12_swift_remote_session_id_recheck_and_fail_closed_snapshot_reload():
    swift_src = (daemon.REPO / "panel" / "AgentHoverPanel.swift").read_text(encoding="utf-8")
    # #3: `DropTarget` captures `expectedSessionId` for remote SSH rows too and verifies `curSid == expSid` before send.
    assert "let expectedSessionId: String?" in swift_src
    assert "expectedSessionId: expSid" in swift_src
    assert "if let expSid = target.expectedSessionId" in swift_src
    assert "if curSid != expSid" in swift_src

    # #12: `reloadSnapshotFromDisk() -> Bool` fails closed on read/decode errors and updates `lastPanelMtime` only on success.
    assert "func reloadSnapshotFromDisk() -> Bool" in swift_src
    assert "guard reloadSnapshotFromDisk()," in swift_src
    assert "guard let data = try? Data(contentsOf: panelFile) else {\n            snapshot = nil" in swift_src


def test_cleanslate_4_agy_live_session_refreshes_wezterm_foreground_job_before_prompt(monkeypatch, tmp_path):
    monkeypatch.setattr(states, "HOME", tmp_path)
    monkeypatch.setattr(states, "STATE_DIR", tmp_path / "state")
    states.write_state("wz-777-5", {
        "agent": "agy",
        "agent_session": SID_A,
        "state": states.IDLE,
        "cwd": str(tmp_path),
        "ts": time.time(),
    })

    # Stale snapshot at start of tick said `agy` (PID 4242) was running; live `refresh()` reveals user exited to `-zsh`!
    class _StaleThenShellWezTerm:
        name = "wezterm"

        def __init__(self):
            self.refreshed = 0
            self.cur_title = "agy"
            self.cur_cmd = "agy"
            self.cur_pid = 4242
            self.sent_keys = []

        async def refresh(self):
            self.refreshed += 1
            self.cur_title = "-zsh"
            self.cur_cmd = "-zsh"
            self.cur_pid = 5000

        def exists(self, sid):
            return sid == "wz-777-5"

        async def get(self, sid, field):
            if field == "process_title":
                return self.cur_title
            if field == "command_line":
                return self.cur_cmd
            if field == "job_pid":
                return self.cur_pid
            return ""

        async def send_text(self, sid, text, broadcast=False):
            self.sent_keys.append(text)

    monkeypatch.setattr(bus, "register_session", lambda req, rec: (False, "no_agy_token", "no daemon"))
    monkeypatch.setattr(daemon, "agy_process_info", lambda pid: (SID_A, tmp_path) if pid == 4242 else (None, None))
    wz = _StaleThenShellWezTerm()
    notice = [None]
    rec = states.read_state("wz-777-5")
    how = asyncio.run(daemon._exec_bus_register(
        wz, "wz-777-5", {"action": "bus_lead", "session": "wz-777-5"}, rec, notice_ref=notice
    ))
    assert how == ""
    assert wz.refreshed >= 1
    # ZERO keystrokes sent into `-zsh` because `refresh()` exposed that `agy` exited!
    assert wz.sent_keys == []
    assert "no longer active" in (notice[0]["text"] or "")


def test_cleanslate_5_reload_waits_for_accepted_bus_tasks_to_finish(monkeypatch):
    short_dir = Path(tempfile.mkdtemp(prefix="ah-cs5-", dir="/tmp"))
    cfg_path = short_dir / "config.json"
    sock_path = short_dir / "requests.sock"
    cfg_path.write_text(json.dumps({
        "remote": {"hosts": [{"name": "gpubox", "connect": ["ssh", "gpubox"], "trusted": True}]},
    }))
    monkeypatch.setattr(states, "HOME", short_dir)
    monkeypatch.setattr(states, "STATE_DIR", short_dir / "state")
    monkeypatch.setattr(states, "LOG_DIR", short_dir / "log")
    monkeypatch.setattr(states, "BURIED_FILE", short_dir / "buried.json")
    monkeypatch.setattr(states, "CONFIG_FILE", cfg_path)
    monkeypatch.setattr(daemon, "PANEL_FILE", short_dir / "panel.json")
    monkeypatch.setattr(daemon, "REQUEST_DIR", short_dir / "requests")
    monkeypatch.setattr(daemon, "REQUEST_SOCK", sock_path)
    monkeypatch.setattr(daemon, "PINS_FILE", short_dir / "pins.json")
    monkeypatch.setattr(daemon, "HIDDEN_FILE", short_dir / "hidden.json")
    monkeypatch.setattr(daemon, "_pending_reload", False)

    h = remote.Host({"name": "gpubox", "connect": ["ssh", "gpubox"], "trusted": True})
    h.trusted = True
    h.rows = {"tmux-1-1": {
        "key": "tmux-1-1", "pane": "%1", "tmux_session": "main", "window": "0", "pane_index": "0",
        "name": "worker", "agent": "codex", "agent_session": SID_A, "state": "idle", "since": 100.0,
        "cwd": "/srv/w", "active": False,
    }}
    h.ts = time.time()
    monkeypatch.setattr(h, "start", lambda: None)
    monkeypatch.setattr(h, "stop", lambda: None)
    rt = daemon.new_remote_runtime(shared_hosts=True)
    rt["hosts"] = [h]

    drop_started = asyncio.Event()
    drop_completed = [False]
    orig_sleep = asyncio.sleep

    async def slow_bus_drop(term, req, hosts=(), notice_ref=None):
        drop_started.set()
        await orig_sleep(0.25)
        drop_completed[0] = True

    monkeypatch.setattr(daemon, "_exec_bus_drop", slow_bus_drop)

    orig_wait_for = daemon.asyncio.wait_for
    sent = [False]
    usr1_sent = [False]

    async def drive_drop_then_sigusr1(coro, timeout):
        if timeout != 0.2:
            return await orig_wait_for(coro, timeout)
        if not sent[0]:
            sent[0] = True
            rt["ipc_queue"].append({
                "action": "bus_drop",
                "session": "gpubox:tmux-1-1",
                "agent": "codex",
                "agent_session": SID_A,
                "lead": "gpubox/@boss",
            })
            return await orig_wait_for(coro, 0.01)
        if drop_started.is_set() and not usr1_sent[0]:
            usr1_sent[0] = True
            # Send SIGUSR1 WHILE `slow_bus_drop` is mid-flight in `bus_tasks`!
            os.kill(os.getpid(), signal.SIGUSR1)
        return await orig_wait_for(coro, 0.05)

    monkeypatch.setattr(daemon.asyncio, "wait_for", drive_drop_then_sigusr1)
    args = daemon.build_parser().parse_args([])
    ended = asyncio.run(
        daemon.run_remote_only(args, check_iterm=lambda: False, check_wezterm=lambda: False, remote_rt=rt)
    )
    assert ended == daemon.RELOAD
    assert usr1_sent[0] is True
    assert drop_completed[0] is True  # Accepted `bus_drop` task finished completely before `RELOAD`!


def test_cleanslate_6_remote_panel_rows_exports_win_native_for_unregistered_windows_rows():
    h = windows_host.WindowsHost({
        "name": "winpc", "os": "windows", "wsl": "Ubuntu",
        "connect": ["ssh", "winpc"], "trusted": True,
    })
    h.trusted = True
    now = time.time()
    h.ts = now
    h.rows = {
        "win-codex-100": {
            "key": "win-codex-100", "pane": "", "tmux_session": "", "window": "", "pane_index": "",
            "name": "win-unjoined", "agent": "codex", "agent_session": SID_A, "state": "idle",
            "since": now - 10, "cwd": "C:/Users/rad/app", "win_native": True, "active": False,
        },
        "tmux-200-1": {
            "key": "tmux-200-1", "pane": "%1", "tmux_session": "main", "window": "0", "pane_index": "0",
            "name": "wsl-unjoined", "agent": "claude", "agent_session": SID_B, "state": "idle",
            "since": now - 10, "cwd": "/home/rad/app", "active": False,
        },
    }
    rows = {r["session"]: r for r in daemon.remote_panel_rows([h], now, now, "", {}, set(), {}, set(), True)}
    assert rows["winpc:win-codex-100"]["win_native"] is True
    assert rows["winpc:tmux-200-1"]["win_native"] is False

    swift_src = (daemon.REPO / "panel" / "AgentHoverPanel.swift").read_text(encoding="utf-8")
    assert "let win_native: Bool?" in swift_src
    assert 'var effectiveBusScope: String? { bus?.scope ?? (win_native == true ? "windows" : nil) }' in swift_src


def test_cleanslate_7_shared_code_reload_watcher_across_backend_transitions(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_HOVER_AUTORELOAD", "1")
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    mod = pkg / "mod.py"
    mod.write_text("x = 1\n")

    rt = daemon.new_remote_runtime(shared_hosts=True)
    cw1 = daemon.CodeReloadWatcher(pkg_dir=pkg, settle_s=2.0, checker=lambda: (True, ""), log_fn=lambda *a, **k: None)
    rt["code_watcher"] = cw1

    # File changes at t=10.0 in mode 1 (`run_remote_only`), BEFORE settling 2.0 s:
    st = mod.stat()
    os.utime(mod, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    assert cw1.poll(now_mono=10.0) is False
    assert cw1.changed_at == 10.0

    # Backend transitions to mode 2 (`run()`): `_get_shared_code_watcher(rt)` MUST return the SAME instance
    # with `changed_at == 10.0` preserved (not a fresh re-baselined watcher that misses the edit!).
    cw2 = daemon._get_shared_code_watcher(rt)
    assert cw2 is cw1
    assert cw2.poll(now_mono=12.1) is True


def test_cleanslate_8_auto_terminal_falls_back_to_wezterm_when_iterm2_connect_fails(monkeypatch, tmp_path):
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps({"terminal": "auto"}))
    monkeypatch.setattr(states, "HOME", tmp_path)
    monkeypatch.setattr(states, "CONFIG_FILE", cfg_path)
    monkeypatch.setattr(daemon.iterm2_backend, "run_until_complete", daemon._ORIG_RUN_UNTIL_COMPLETE)

    # Simulate stale iTerm2 socket (`iterm2_connectable() == True`) whose handshake fails (`try_run_iterm2_once -> (False, None)`),
    # while WezTerm IS running (`wezterm_running() == True`)!
    monkeypatch.setattr(daemon, "iterm2_connectable", lambda: True)
    monkeypatch.setattr(daemon, "wezterm_running", lambda: True)

    attempts = []

    def fail_iterm(args, runner=None, remote_rt=None):
        attempts.append("iterm2")
        return False, None

    def ok_wezterm(args, remote_rt=None):
        attempts.append("wezterm")
        return True, "stopped"

    monkeypatch.setattr(daemon, "try_run_iterm2_once", fail_iterm)
    monkeypatch.setattr(daemon, "try_run_wezterm_once", ok_wezterm)

    args = daemon.build_parser().parse_args([])
    daemon.apply_config(args, {"terminal": "auto"})
    res = daemon.run_reconnecting(args)
    assert res == "stopped"
    assert attempts == ["iterm2", "wezterm"]


def test_cleanslate_9_windows_powershell_npm_claude_code_cli_js_match():
    import re

    m = re.search(r"\$p\.CommandLine\s+-match\s+'([^']+)'", windows_host.SCRIPT)
    assert m is not None
    ps_regex = m.group(1)

    # Exact Windows npm `@anthropic-ai\claude-code\cli.js` command line MUST match!
    real_win_cmdline = r'"C:\Program Files\nodejs\node.exe" "C:\Users\cth\AppData\Roaming\npm\node_modules\@anthropic-ai\claude-code\cli.js"'
    assert re.search(ps_regex, real_win_cmdline) is not None
    assert re.search(ps_regex, r'node.exe C:\Users\cth\AppData\Roaming\npm\claude.js --resume ' + SID_A) is not None
    assert re.search(ps_regex, r'node.exe /usr/local/lib/node_modules/@anthropic-ai/claude-code/cli.mjs') is not None

    # Unrelated node processes (even with `claude` inside a larger identifier) MUST NOT match!
    assert re.search(ps_regex, r'node.exe C:\srv\express-api\index.js') is None
    assert re.search(ps_regex, r'node.exe C:\srv\my-claude-proxy.js') is None


def test_cleanslate_10_remote_bus_py_projects_cwd_for_windows_agy_rows(tmp_path):
    import sqlite3

    bus_dir = tmp_path / ".agent-bus"
    bus_dir.mkdir()
    (bus_dir / "config.json").write_text(json.dumps({"settings": {"device_id": "winpc", "cross_device": True}}))
    db_path = bus_dir / "bus.db"
    con = sqlite3.connect(str(db_path))
    con.execute(
        "CREATE TABLE nodes (name TEXT, kind TEXT, native_id TEXT, role TEXT, lead TEXT, cwd TEXT, label TEXT, term_slot TEXT, gone_at REAL, team_name TEXT)"
    )
    con.execute(
        "INSERT INTO nodes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("agy-lead", "agy", SID_C, "orchestrator", None, r"C:\Users\rad\repos\webris", "", None, None, "WebRIS"),
    )
    con.commit()
    con.close()

    r = subprocess.run(
        [sys.executable, "-c", remote.BUS_PY, str(db_path)],
        capture_output=True, text=True, timeout=5, check=True,
    )
    nodes = json.loads(r.stdout)
    assert len(nodes) == 1
    assert nodes[0]["cwd"] == r"C:\Users\rad\repos\webris"

    # Feed into `windows_host.build_rows()` for a native Windows `agy` row whose presence lock had no `cwd`!
    ps_out = "\n".join([
        "@@section host RAD-D6",
        "@@section wsl stopped",
        "@@section win",
        "6100 - 500 250000",
        "@@section agy",
        json.dumps([{"pid": 6100, "conversation": SID_C, "cwd": "", "title": "WebRIS Agy"}]),
        "@@section bus_device winpc",
        "@@section bus 1",
        json.dumps(nodes),
        "@@section end",
    ])
    parsed = remote.parse_output(ps_out)
    rows = windows_host.build_rows(parsed, None, 1000.0, {6100: 1.0})
    assert rows["win-agy-6100"]["cwd"] == "C:/Users/rad/repos/webris"


def test_cleanslate_11_quota_tee_pipes_stdout_so_detached_setsid_grandchild_never_hangs_caller(tmp_path):
    child_pid_file = tmp_path / "grandchild.pid"
    env = dict(os.environ)
    env["AGENT_HOVER_HOME"] = str(tmp_path / "hover-home")
    env["AGENT_HOVER_QUOTA_TEE_TIMEOUT_S"] = "0.35"

    # 1. Normal downstream statusline command forwards both stdout and stderr verbatim.
    ok_res = subprocess.run(
        [
            sys.executable, "-m", "agent_hover.quota_tee", "claude", "--",
            sys.executable, "-c", 'import sys; sys.stdout.write("SL_OUT"); sys.stderr.write("SL_ERR")',
        ],
        input=b'{"session_id": "abc"}',
        capture_output=True,
        timeout=5.0,
        cwd=str(daemon.REPO),
        env=env,
    )
    assert ok_res.returncode == 0
    assert ok_res.stdout == b"SL_OUT"
    assert ok_res.stderr == b"SL_ERR"

    # 2. Downstream command spawns a detached `setsid()` (`start_new_session=True`) `sleep 30` grandchild
    #    that inherits stdout/stderr: `subprocess.run(..., capture_output=True)` on `quota_tee` MUST return
    #    within ~0.5 s (well inside `timeout=3.0`) instead of hanging 30 s waiting for pipe EOF!
    evil_script = (
        "import pathlib, subprocess, sys\n"
        "g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], start_new_session=True)\n"
        f"pathlib.Path({str(child_pid_file)!r}).write_text(str(g.pid))\n"
    )
    t0 = time.monotonic()
    try:
        res = subprocess.run(
            [sys.executable, "-m", "agent_hover.quota_tee", "claude", "--", sys.executable, "-c", evil_script],
            input=b'{"session_id": "abc"}',
            capture_output=True,
            timeout=3.0,
            cwd=str(daemon.REPO),
            env=env,
        )
        elapsed = time.monotonic() - t0
        assert res.returncode == 0
        assert elapsed < 2.5
    finally:
        if child_pid_file.exists():
            try:
                os.kill(int(child_pid_file.read_text().strip()), signal.SIGKILL)
            except (OSError, ValueError):
                pass


# ---------------------------------------------------------------------------
# Codex Post-Fix Verification Regressions (9 items: 3 P1, 5 P2, 1 P3)
# ---------------------------------------------------------------------------


def test_postfix_1_windows_codex_and_agy_never_bind_agent_session_from_commandline_uuids():
    script_text = windows_host.collect_script("Ubuntu")
    # Command-line UUID matching (`[regex]::Escape($uf.Sid)` / `[regex]::Escape($lk.Cid)`) MUST be completely absent
    # so `codex resume <OLD_UUID>` after an in-place conversation switch or prompt UUID argument never binds a stale ID!
    assert "Escape($uf.Sid)" not in script_text
    assert "Escape($lk.Cid)" not in script_text
    # Live file-lock / daemon cli_*.json PID ownership checks remain present:
    assert "$codexTop.Count -eq 1 -and $openUserFiles.Count -eq 1" in script_text
    assert "cli_*.json" in script_text
    assert "$agyTop.Count -eq 1 -and $openLocks.Count -eq 1" in script_text


def test_postfix_2_run_remote_only_enforces_per_backend_retry_deadlines_independently(monkeypatch):
    short_dir = Path(tempfile.mkdtemp(prefix="ah-pf2-", dir="/tmp"))
    cfg_path = short_dir / "config.json"
    cfg_path.write_text(json.dumps({
        "terminal": "auto",
        "remote": {"hosts": [{"name": "gpubox", "connect": ["ssh", "gpubox"]}]},
    }))
    monkeypatch.setattr(states, "HOME", short_dir)
    monkeypatch.setattr(states, "STATE_DIR", short_dir / "state")
    monkeypatch.setattr(states, "LOG_DIR", short_dir / "log")
    monkeypatch.setattr(states, "BURIED_FILE", short_dir / "buried.json")
    monkeypatch.setattr(states, "CONFIG_FILE", cfg_path)
    monkeypatch.setattr(daemon, "PANEL_FILE", short_dir / "panel.json")
    monkeypatch.setattr(daemon, "REQUEST_DIR", short_dir / "requests")
    monkeypatch.setattr(daemon, "REQUEST_SOCK", short_dir / "requests.sock")
    monkeypatch.setattr(daemon, "PINS_FILE", short_dir / "pins.json")
    monkeypatch.setattr(daemon, "HIDDEN_FILE", short_dir / "hidden.json")

    h = remote.Host({"name": "gpubox", "connect": ["ssh", "gpubox"]})
    monkeypatch.setattr(h, "start", lambda: None)
    monkeypatch.setattr(h, "stop", lambda: None)

    now_m = time.monotonic()
    rt = daemon.new_remote_runtime(shared_hosts=True)
    rt["hosts"] = [h]
    # iTerm2 has no cooldown (`iterm_retry_after == 0.0`), while WezTerm failed to connect and is on a 60 s cooldown!
    rt["iterm_retry_after"] = 0.0
    rt["wz_retry_after"] = now_m + 60.0

    # Even though `check_wezterm` returns True (broken stale socket), `wz_retry_after` MUST suppress `wezterm-ready`
    # so `run_remote_only` runs its normal tick and processes IPC requests instead of tight-looping!
    rt["ipc_queue"].append({"action": "pin", "session": SID_A})
    orig_wait_for = daemon.asyncio.wait_for
    ticks = [0]

    async def stop_after_one_tick(coro, timeout):
        if timeout != 0.2:
            return await orig_wait_for(coro, timeout)
        ticks[0] += 1
        os.kill(os.getpid(), signal.SIGTERM)
        return await orig_wait_for(coro, 0.05)

    monkeypatch.setattr(daemon.asyncio, "wait_for", stop_after_one_tick)
    args = daemon.build_parser().parse_args([])
    ended = asyncio.run(
        daemon.run_remote_only(args, check_iterm=lambda: False, check_wezterm=lambda: True, remote_rt=rt)
    )
    assert ended == "stopped"
    assert ticks[0] >= 1
    assert SID_A in daemon.load_pins()


def test_postfix_3_handle_requests_dequeues_one_by_one_and_catches_wezterm_error(monkeypatch, tmp_path):
    req_dir = tmp_path / "requests"
    req_dir.mkdir()
    monkeypatch.setattr(states, "HOME", tmp_path)
    monkeypatch.setattr(daemon, "REQUEST_DIR", req_dir)
    monkeypatch.setattr(daemon, "PINS_FILE", tmp_path / "pins.json")

    logged = []
    monkeypatch.setattr(daemon, "log", lambda kind, **kw: logged.append((kind, kw)))

    # 1. `WezTermError` on request 1 is caught per-action so request 2 (`pin`) still executes cleanly!
    class _FlakyWzTerm:
        name = "wezterm"

        def buried(self):
            return []

        async def refresh(self):
            raise daemon.WezTermError("wezterm cli transient failure")

        def exists(self, sid):
            return True

        async def activate(self, sid):
            pass

    ipc_q = [
        {"action": "raise", "session": "wz-777-1"},
        {"action": "pin", "session": "wz-777-2"},
    ]
    asyncio.run(daemon.handle_requests(_FlakyWzTerm(), {}, {}, ipc_queue=ipc_q))
    assert any(k == "wezterm_request_failed" for k, _ in logged)
    assert "wz-777-2" in daemon.load_pins()
    assert ipc_q == []

    # 2. If a fatal unexpected connection exception aborts `handle_requests` mid-batch, unstarted items
    #    remain intact in `ipc_queue` AND unstarted files remain on disk in `REQUEST_DIR`!
    class _DeadConnTerm:
        name = "iterm2"

        def buried(self):
            return []

        async def refresh(self):
            raise ConnectionResetError("websocket closed")

        def exists(self, sid):
            return True

        async def activate(self, sid):
            pass

    ipc_q2 = [
        {"action": "raise", "session": SID_A},
        {"action": "pin", "session": SID_C},
    ]
    later_file = req_dir / "99-later.json"
    later_file.write_text(json.dumps({"action": "pin", "session": SID_D}))

    with pytest.raises(ConnectionResetError):
        asyncio.run(daemon.handle_requests(_DeadConnTerm(), {}, {}, ipc_queue=ipc_q2))

    # Unstarted second IPC request and unstarted fallback file were NEVER discarded!
    assert ipc_q2 == [{"action": "pin", "session": SID_C}]
    assert later_file.exists()


def test_postfix_4_windows_host_look_returns_atomic_snapshot_without_racing_self_nodes(monkeypatch):
    h = windows_host.WindowsHost({
        "name": "winpc", "os": "windows", "wsl": "Ubuntu",
        "connect": ["ssh", "winpc"], "trusted": True,
    })
    stale_node = {"name": "stale-boss", "kind": "codex", "role": "orchestrator",
                  "native_id": SID_D, "gone_at": None, "device": "winpc", "scope": "windows"}
    h.nodes = [stale_node]
    h.linux = {"panes": [], "claude": [], "codex": [], "agy": [], "bus": [], "models": {}, "screens": {}, "host": "OLD", "complete": True}
    h.linux_ts = 123.0

    fresh_win_node = {"name": "fresh-boss", "kind": "codex", "role": "orchestrator",
                      "native_id": SID_A, "gone_at": None, "device": "winpc", "scope": "windows"}
    fresh_wsl_node = {"name": "wsl-boss", "kind": "claude", "role": "orchestrator",
                      "native_id": SID_B, "gone_at": None, "device": "winpc-wsl", "scope": "wsl"}

    def fake_pipe(cmd, script, timeout):
        if "powershell" in cmd:
            # Simulate a concurrent background `scan()` mutating `self.nodes` while `look()` runs!
            h.nodes = [stale_node]
            return 0, "\n".join([
                "@@section host RAD-D6",
                "@@section wsl running",
                "@@section win",
                "4100 - 100 150000",
                f"@@section codex 4100 100 C:\\Users\\rad\\.codex\\sessions\\rollout-{SID_A}.jsonl",
                '{"timestamp":"2026-04-12T10:00:00Z","type":"event_msg","payload":{"type":"task_complete"}}',
                "@@section bus_device winpc",
                "@@section bus 1",
                json.dumps([fresh_win_node]),
                "@@section end",
            ])
        return 0, "\n".join([
            "@@section host rad-wsl",
            "@@section bus_device winpc-wsl",
            "@@section bus 1",
            json.dumps([fresh_wsl_node]),
            "@@section end",
        ])

    monkeypatch.setattr(h, "_pipe", fake_pipe)
    res = h.look()
    assert res is not None
    rows, nodes = res
    assert "win-codex-4100" in rows
    # `look()` returned the exact nodes from its own snapshot (not `self.nodes`) AND did not overwrite background caches!
    assert [n["name"] for n in nodes] == ["fresh-boss", "wsl-boss"]
    assert h.nodes == [stale_node]
    assert h.linux["host"] == "OLD"


def test_postfix_5_and_6_bus_tasks_drain_on_handoff_and_sigterm_overrides_reload(monkeypatch):
    short_dir = Path(tempfile.mkdtemp(prefix="ah-pf56-", dir="/tmp"))
    cfg_path = short_dir / "config.json"
    cfg_path.write_text(json.dumps({
        "terminal": "auto",
        "remote": {"hosts": [{"name": "gpubox", "connect": ["ssh", "gpubox"], "trusted": True}]},
    }))
    monkeypatch.setattr(states, "HOME", short_dir)
    monkeypatch.setattr(states, "STATE_DIR", short_dir / "state")
    monkeypatch.setattr(states, "LOG_DIR", short_dir / "log")
    monkeypatch.setattr(states, "BURIED_FILE", short_dir / "buried.json")
    monkeypatch.setattr(states, "CONFIG_FILE", cfg_path)
    monkeypatch.setattr(daemon, "PANEL_FILE", short_dir / "panel.json")
    monkeypatch.setattr(daemon, "REQUEST_DIR", short_dir / "requests")
    monkeypatch.setattr(daemon, "REQUEST_SOCK", short_dir / "requests.sock")
    monkeypatch.setattr(daemon, "PINS_FILE", short_dir / "pins.json")
    monkeypatch.setattr(daemon, "HIDDEN_FILE", short_dir / "hidden.json")

    h = remote.Host({"name": "gpubox", "connect": ["ssh", "gpubox"], "trusted": True})
    h.trusted = True
    h.rows = {"tmux-1-1": {
        "key": "tmux-1-1", "pane": "%1", "tmux_session": "main", "window": "0", "pane_index": "0",
        "name": "worker", "agent": "codex", "agent_session": SID_A, "state": "idle", "since": 100.0,
        "cwd": "/srv/w", "active": False,
    }}
    h.ts = time.time()
    monkeypatch.setattr(h, "start", lambda: None)
    monkeypatch.setattr(h, "stop", lambda: None)

    # Part #5: Mode handoff (`iterm2-ready`) waits for active `bus_tasks` to finish before exiting `run_remote_only`!
    rt = daemon.new_remote_runtime(shared_hosts=True)
    rt["hosts"] = [h]
    rt["ipc_queue"].append({
        "action": "bus_drop",
        "session": "gpubox:tmux-1-1",
        "agent": "codex",
        "agent_session": SID_A,
        "lead": "gpubox/@boss",
    })
    iterm_up = [False]
    drop_done = [False]
    orig_sleep = asyncio.sleep

    async def slow_drop_then_iterm_up(term, req, hosts=(), notice_ref=None):
        iterm_up[0] = True
        await orig_sleep(0.25)
        drop_done[0] = True

    monkeypatch.setattr(daemon, "_exec_bus_drop", slow_drop_then_iterm_up)
    args = daemon.build_parser().parse_args([])
    ended = asyncio.run(
        daemon.run_remote_only(args, check_iterm=lambda: iterm_up[0], check_wezterm=lambda: False, remote_rt=rt)
    )
    assert ended == "iterm2-ready"
    assert drop_done[0] is True

    # Part #6: If `SIGTERM` arrives while `CodeReloadWatcher.poll_async()` is running `--check` (or after `SIGUSR1`),
    # explicit shutdown MUST win (`"stopped"`, never `RELOAD`)!
    rt2 = daemon.new_remote_runtime(shared_hosts=True)
    rt2["hosts"] = [h]

    class _RaceCodeWatcher(daemon.CodeReloadWatcher):
        def __init__(self):
            pass

        async def poll_async(self, now_mono=None):
            # SIGTERM arrives right while `--check` finishes in the background!
            os.kill(os.getpid(), signal.SIGUSR1)
            os.kill(os.getpid(), signal.SIGTERM)
            await orig_sleep(0.01)
            return True

    rt2["code_watcher"] = _RaceCodeWatcher()
    ended2 = asyncio.run(
        daemon.run_remote_only(args, check_iterm=lambda: False, check_wezterm=lambda: False, remote_rt=rt2)
    )
    assert ended2 == "stopped"


def test_postfix_7_ssh_rows_intersect_combined_device_file_drop_permissions():
    now = time.time()
    # Two host entries share `"device": "winpc-wsl"`, one `"full"` and one `"observe"`.
    # Combined `_device_file_drop_permissions` denies `file_drop` on `"winpc-wsl"`, and SSH rows MUST honor it too!
    h_full = remote.Host({
        "name": "rad-wsl-a", "device": "winpc-wsl",
        "connect": ["ssh", "rad-a"], "trusted": True, "permissions": "full",
    })
    h_obs = remote.Host({
        "name": "rad-wsl-b", "device": "winpc-wsl",
        "connect": ["ssh", "rad-b"], "trusted": True, "permissions": "observe",
    })
    for h in (h_full, h_obs):
        h.trusted = True
        h.ts = now
    h_full.rows = {"tmux-1-1": {
        "key": "tmux-1-1", "pane": "%1", "tmux_session": "main", "window": "0", "pane_index": "0",
        "name": "worker", "agent": "codex", "agent_session": SID_A, "state": "idle",
        "since": now - 5, "cwd": "/srv/a", "active": False,
        "bus": {"name": "w1", "role": "worker", "device": "winpc-wsl"},
    }}
    rows = daemon.remote_panel_rows([h_full, h_obs], now, now, "", {}, set(), {}, set(), True)
    assert len(rows) == 1
    assert rows[0]["can_file_drop"] is False


def test_postfix_8_reopen_distinguishes_post_send_timeout_from_connect_failure():
    short_dir = Path(tempfile.mkdtemp(prefix="ah-pf8-", dir="/tmp"))
    sock_path = short_dir / "requests.sock"

    # 1. Missing socket -> `("unreachable", "")` before any bytes sent.
    assert reopen.send_ipc_request('{"action":"reopen"}', sock_path=sock_path, timeout=0.2) == ("unreachable", "")

    # 2. Server accepts connection and reads request bytes, then stalls past client recv timeout -> `("delivered_no_ack", "")`!
    ready = threading.Event()
    release = threading.Event()
    received = []

    def stalled_server():
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as srv:
            srv.bind(str(sock_path))
            srv.listen(1)
            ready.set()
            conn, _ = srv.accept()
            with conn:
                received.append(conn.recv(1024))
                release.wait(timeout=1.0)

    t = threading.Thread(target=stalled_server, daemon=True)
    t.start()
    assert ready.wait(timeout=2.0)
    try:
        status, detail = reopen.send_ipc_request('{"action":"reopen"}', sock_path=sock_path, timeout=0.15)
        assert status == "delivered_no_ack"
        assert detail == ""
        assert received and b'"reopen"' in received[0]
    finally:
        release.set()
        t.join(timeout=2.0)


def test_postfix_9_activity_save_skips_unchanged_tabs_across_ticks_and_refreshes_periodically(tmp_path):
    act_path = tmp_path / "activity.json"
    focus = {SID_A: 1000.0}
    since = {SID_A: ("idle", 950.0)}

    # Initial write succeeds.
    assert activity.save(focus, since, 1000.0, path=act_path) is True
    # Subsequent 10 s ticks (`now = 1010, 1050, 1190`) with unchanged `tabs` skip disk rewrites!
    assert activity.save(focus, since, 1010.0, path=act_path) is False
    assert activity.save(focus, since, 1190.0, path=act_path) is False
    # Once `now - last_written_ts >= FRESH_S / 3` (`>= 200 s`), `activity.save` refreshes `"saved"` on disk
    # so `activity.load()` never ages out active tabs!
    assert activity.save(focus, since, 1205.0, path=act_path) is True
    loaded_focus, loaded_since = activity.load(1205.0, path=act_path)
    assert loaded_focus == focus
    assert loaded_since == since
