"""Phase 2 tests: resource diet, event-driven polling, live config reload, and zero-flash hot-reload."""
from __future__ import annotations

import argparse
import asyncio
import fcntl
import json
import os
import signal
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

from agent_hover import activity, agents, config_edit, daemon, remote, reopen, states, trusted, wezterm_cli, windows_host

REPO = Path(__file__).resolve().parent.parent
UUID_A = "11111111-1111-4111-8111-111111111111"
UUID_B = "22222222-2222-4222-8222-222222222222"


# ---- 1. Redundant Disk Writes & Read Cache ---------------------------------------------------


def test_buried_sessions_and_activity_skip_unchanged_writes(tmp_path, monkeypatch):
    # buried.json
    buried_path = tmp_path / "buried.json"
    monkeypatch.setattr(states, "HOME", tmp_path)
    monkeypatch.setattr(states, "BURIED_FILE", buried_path)
    assert daemon.save_buried({"b": {"window": "w1", "index": 2}, "a": {"window": "w1", "index": 1}}) is True
    ino1 = buried_path.stat().st_ino
    # Different insertion order, identical canonical JSON -> skipped (same inode).
    assert daemon.save_buried({"a": {"window": "w1", "index": 1}, "b": {"window": "w1", "index": 2}}) is False
    assert buried_path.stat().st_ino == ino1
    # Changed payload -> rewritten.
    assert daemon.save_buried({"a": {"window": "w1", "index": 3}}) is True
    assert buried_path.stat().st_ino != ino1
    # File deleted on disk -> rewritten even with cached payload.
    buried_path.unlink()
    assert daemon.save_buried({"a": {"window": "w1", "index": 3}}) is True
    assert buried_path.exists()

    # sessions.json / reopen.save
    sess_path = tmp_path / "sessions.json"
    payload = {"heartbeat": 100.0, "history": [{"ts": 100.0, "sessions": [{"agent": "claude", "agent_session": UUID_A}]}]}
    assert reopen.save(sess_path, payload) is True
    s_ino = sess_path.stat().st_ino
    assert reopen.save(sess_path, dict(reversed(list(payload.items())))) is False
    assert sess_path.stat().st_ino == s_ino
    sess_path.unlink()
    assert reopen.save(sess_path, payload) is True
    assert sess_path.exists()

    # activity.json
    act_path = tmp_path / "activity.json"
    focus = {"s1": 995.0}
    since = {"s1": ("idle", 900.0)}
    assert activity.save(focus, since, 1000.0, path=act_path) is True
    a_ino = act_path.stat().st_ino
    assert activity.save(focus, since, 1000.0, path=act_path) is False
    assert act_path.stat().st_ino == a_ino
    assert activity.save({"s1": 998.0}, since, 1000.0, path=act_path) is True
    assert act_path.stat().st_ino != a_ino
    act_path.unlink()
    assert activity.save({"s1": 998.0}, since, 1000.0, path=act_path) is True
    assert act_path.exists()


def test_write_panel_deduplicates_and_uses_utime_heartbeat(tmp_path, monkeypatch):
    panel_path = tmp_path / "panel.json"
    monkeypatch.setattr(states, "HOME", tmp_path)
    monkeypatch.setattr(daemon, "PANEL_FILE", panel_path)

    clock = [10_000.0]
    monkeypatch.setattr(daemon.time, "time", lambda: clock[0])
    utime_calls = []
    real_utime = os.utime

    def spy_utime(p, times=None):
        utime_calls.append(Path(p))
        real_utime(p, times)

    monkeypatch.setattr(daemon.os, "utime", spy_utime)

    row = {"session": UUID_A, "name": "proj", "agent": "claude", "state": "idle", "cwd": "/tmp",
           "since": 9900.0, "last": 9900.0, "buried": False, "focused": False, "order": [0, 0, 0]}
    assert daemon.write_panel([dict(row)], apply=True) is True
    ino1 = panel_path.stat().st_ino
    assert json.loads(panel_path.read_text())["ts"] == 10_000.0

    # Intermediate ticks with unchanged non-ts snapshot only call os.utime (no atomic rewrite).
    clock[0] = 10_005.0
    assert daemon.write_panel([dict(row)], apply=True) is False
    assert panel_path.stat().st_ino == ino1
    assert utime_calls == [panel_path]
    assert json.loads(panel_path.read_text())["ts"] == 10_000.0

    # Non-ts content change rewrites immediately.
    clock[0] = 10_006.0
    changed_row = {**row, "state": "working"}
    assert daemon.write_panel([changed_row], apply=True) is True
    ino2 = panel_path.stat().st_ino
    assert ino2 != ino1
    assert json.loads(panel_path.read_text())["rows"][0]["state"] == "working"

    # Slow compatibility interval (PANEL_REWRITE_S = 30 s) triggers a full rewrite even if unchanged.
    clock[0] = 10_006.0 + daemon.PANEL_REWRITE_S + 0.5
    assert daemon.write_panel([dict(changed_row)], apply=True) is True
    assert panel_path.stat().st_ino != ino2
    assert json.loads(panel_path.read_text())["ts"] == clock[0]

    # Legacy pre-upgrade Swift panel compatibility guard when panel.pid is present and binary is older.
    fake_repo = tmp_path / "repo"
    (fake_repo / ".build").mkdir(parents=True)
    (fake_repo / "panel").mkdir(parents=True)
    old_bin = fake_repo / ".build" / "agent-hover-panel"
    new_src = fake_repo / "panel" / "AgentHoverPanel.swift"
    old_bin.write_text("bin")
    new_src.write_text("swift")
    os.utime(old_bin, (1000, 1000))
    os.utime(new_src, (2000, 2000))
    (tmp_path / "panel.pid").write_text("12345")
    monkeypatch.setattr(daemon, "REPO", fake_repo)
    monkeypatch.setattr(daemon, "_legacy_panel_cache", (-1.0, False))
    assert daemon._panel_rewrite_interval(20_000.0) == pytest.approx(daemon.PANEL_STALE_S * 0.6)


def test_read_states_mtime_cache_and_invalidation(tmp_path, monkeypatch):
    sdir = tmp_path / "state"
    monkeypatch.setattr(states, "HOME", tmp_path)
    monkeypatch.setattr(states, "STATE_DIR", sdir)
    states._states_cache.clear()

    states.write_state(UUID_A, {"state": "working", "agent": "claude", "ts": 10.0})
    states.write_state(UUID_B, {"state": "idle", "agent": "codex", "ts": 11.0})

    loads_calls = []
    real_loads = states.json.loads

    def spy_loads(s, *a, **kw):
        loads_calls.append(s)
        return real_loads(s, *a, **kw)

    monkeypatch.setattr(states.json, "loads", spy_loads)
    first = states.read_states()
    assert first[UUID_A]["state"] == "working" and first[UUID_B]["state"] == "idle"
    assert len(loads_calls) == 2  # write_state invalidates cache so first read loads winning files from disk
    loads_calls.clear()

    # Caller mutation of returned dict must NOT corrupt cache; second read hits cache (0 json.loads).
    first[UUID_A]["state"] = "mutated_by_caller"
    second = states.read_states()
    assert second[UUID_A]["state"] == "working"
    assert loads_calls == []

    # Same-timestamp rapid overwrite via write_state invalidates immediately and re-caches on subsequent ticks.
    states.write_state(UUID_A, {"state": "done", "agent": "claude", "ts": 10.0})
    assert states.read_states()[UUID_A]["state"] == "done"
    assert len(loads_calls) == 1
    loads_calls.clear()

    # External write directly to state file (new mtime/size) invalidates cache entry once, then caches again.
    ext_path = states.state_path(UUID_B)
    ext_path.write_text(json.dumps({"state": "waiting", "agent": "codex", "ts": 12.0, "detail": "approve"}))
    assert states.read_states()[UUID_B]["state"] == "waiting"
    assert len(loads_calls) == 1
    assert states.read_states()[UUID_B]["state"] == "waiting"
    assert len(loads_calls) == 1  # cached on second read!

    # delete_state and prune_states evict from cache.
    states.delete_state(UUID_A)
    assert UUID_A not in states.read_states()
    assert str(states.state_path(UUID_A)) not in states._states_cache

    os.utime(ext_path, (100, 100))
    pruned = states.prune_states(live=set(), max_age_s=10, now=500.0)
    assert pruned == [UUID_B]
    assert states.read_states() == {} and states._states_cache == {}


def test_swift_panel_stat_heartbeat_and_event_driven_drag_monitors():
    src = (REPO / "panel" / "AgentHoverPanel.swift").read_text(encoding="utf-8")
    assert "struct PanelStatKey: Equatable" in src
    assert "max(snap.ts, lastPanelMtime) < Self.staleSeconds" in src
    assert "NSEvent.addGlobalMonitorForEvents(matching: dragMask)" in src
    assert "NSEvent.addLocalMonitorForEvents(matching: dragMask)" in src
    assert "func startDragPolling()" in src and "func stopDragPolling()" in src
    assert "Fast collapsed path: skip RowView" in src


# ---- 2. Request Watching, WezTerm Zero-Subprocess Focus & Adaptive SSH Backoff ---------------


def test_pending_requests_scandir_ordering_and_rapid_writes(tmp_path, monkeypatch):
    req_dir = tmp_path / "requests"
    monkeypatch.setattr(daemon, "REQUEST_DIR", req_dir)
    assert daemon.pending_requests() == []  # missing directory

    req_dir.mkdir()
    assert daemon.pending_requests() == []  # empty directory

    # Hidden temp files and non-json files are ignored; json files sort deterministically.
    (req_dir / ".pending.json").write_text("{}")
    (req_dir / "ignore.tmp").write_text("{}")
    (req_dir / "002.json").write_text('{"action":"raise"}')
    (req_dir / "001.json").write_text('{"action":"peek"}')
    got = daemon.pending_requests()
    assert [p.name for p in got] == ["001.json", "002.json"]

    # Back-to-back unlink + new write within the same microsecond still detected immediately.
    got[0].unlink()
    got[1].unlink()
    (req_dir / "003.json").write_text('{"action":"pin"}')
    assert [p.name for p in daemon.pending_requests()] == ["003.json"]


def test_wezterm_frontmost_and_focus_zero_subprocesses_when_inactive(tmp_path, monkeypatch):
    wezterm_cli.clear_frontmost_cache()

    def forbid_subprocess(*a, **kw):
        raise AssertionError(f"Unexpected subprocess call: {a}")

    if sys.platform == "darwin" and wezterm_cli._LS is not None:
        # Real CoreServices lookup spawns 0 subprocesses.
        monkeypatch.setattr(subprocess, "Popen", forbid_subprocess)
        bid1 = wezterm_cli.frontmost_bundle_id(cache_ttl=5.0)
        bid2 = wezterm_cli.frontmost_bundle_id(cache_ttl=5.0)
        assert isinstance(bid1, str) and bid1 == bid2
        wezterm_cli.clear_frontmost_cache()

    # When WezTerm is closed (no live socket), wezterm_focus_tag spawns 0 subprocesses and 0 CLI calls.
    cli_calls = []

    async def spy_run_cli(*args, **kw):
        cli_calls.append(args)
        return 0, "[]"

    monkeypatch.setattr(wezterm_cli, "run_cli", spy_run_cli)
    (host,) = remote.load_hosts({"remote": {"hosts": [{"name": "gpubox", "connect": ["ssh", "gpubox"]}]}})

    monkeypatch.setattr(wezterm_cli, "gui_socket_and_pid", lambda home=None: (None, None))
    assert asyncio.run(daemon.wezterm_focus_tag([host], {}, daemon.new_wz_focus_state(), 100.0)) == ""
    assert cli_calls == []

    # When WezTerm IS running in the background, but another app is frontmost -> 0 `wezterm cli` calls!
    sock_file = tmp_path / "gui-sock-4242"
    sock_file.write_text("")
    monkeypatch.setattr(wezterm_cli, "gui_socket_and_pid", lambda home=None: (sock_file, 4242))
    monkeypatch.setattr(wezterm_cli, "_core_services_front_bundle_id", lambda: "com.apple.finder")
    wezterm_cli.clear_frontmost_cache()
    assert asyncio.run(daemon.wezterm_focus_tag([host], {}, daemon.new_wz_focus_state(), 101.0)) == ""
    assert cli_calls == []

    # When WezTerm IS frontmost -> calls `wezterm cli list` + `list-clients`.
    monkeypatch.setattr(wezterm_cli, "_core_services_front_bundle_id", lambda: wezterm_cli.BUNDLE_ID)
    wezterm_cli.clear_frontmost_cache()
    assert asyncio.run(daemon.wezterm_focus_tag([host], {}, daemon.new_wz_focus_state(), 102.0)) == ""
    assert {c[0] for c in cli_calls} == {"list", "list-clients"}


def test_remote_adaptive_idle_backoff_and_touch_snapback(monkeypatch):
    (h, win_h, fixed_h) = remote.load_hosts({
        "remote": {
            "hosts": [
                {"name": "gpubox", "connect": ["ssh", "gpubox"], "interval_s": 5},
                {"name": "winbox", "os": "windows", "connect": ["ssh", "winbox"], "interval_s": 10},
                {"name": "fixed", "connect": ["ssh", "fixed"], "interval_s": 5, "idle_interval_s": 0},
            ]
        }
    })
    assert (h.interval, h.idle_interval) == (5.0, 15.0)
    assert isinstance(win_h, windows_host.WindowsHost) and (win_h.interval, win_h.idle_interval) == (10.0, 30.0)
    assert (fixed_h.interval, fixed_h.idle_interval) == (5.0, 5.0)

    t0 = 10_000.0
    idle_row = {"key": "tmux-1-1", "pane": "%1", "tmux_session": "a", "window": "1", "pane_index": "0",
                "name": "proj", "agent": "claude", "state": states.IDLE, "since": t0,
                "agent_session": UUID_A, "screen_state": False, "active": False}
    current_rows = {"tmux-1-1": dict(idle_row)}
    monkeypatch.setattr(h, "collect", lambda models, screens, now: ({k: dict(v) for k, v in current_rows.items()}, {}, 0, ""))
    monkeypatch.setattr(h, "run", lambda script, timeout=10: (0, "ok\n"))

    # Under 10 minutes idle: stays at configured 5.0 s.
    assert h.scan(t0) is True
    assert h.next_interval(t0 + 120.0) == 5.0
    assert h.next_interval(t0 + 599.0) == 5.0

    # At >= 10 minutes idle: gradually eases from 5.0 s up to 15.0 s!
    i_10m = h.next_interval(t0 + 600.0)
    i_12m = h.next_interval(t0 + 720.0)
    i_16m = h.next_interval(t0 + 960.0)
    assert 5.0 < i_10m < i_12m < i_16m == 15.0

    # Freshness window scales with current_interval so idle rows/nodes never blink out.
    h.ts = t0 + 960.0
    assert "tmux-1-1" in h.fresh_rows(t0 + 960.0 + 40.0)

    # Peek / select / trusted action immediately snaps interval back to 5.0 s and sets _wake.
    h._wake.clear()
    monkeypatch.setattr(remote.time, "time", lambda: t0 + 1000.0)
    assert h.peek("%1") == ["ok"]
    assert h._wake.is_set()
    assert h.next_interval(t0 + 1005.0) == 5.0

    # Ease back into idle after another 15+ minutes, then verify state change snaps back to 5.0 s.
    assert h.next_interval(t0 + 2000.0) == 15.0
    current_rows["tmux-1-1"] = {**idle_row, "state": states.WORKING, "since": t0 + 2005.0}
    assert h.scan(t0 + 2005.0) is True
    assert h.next_interval(t0 + 2005.0) == 5.0
    assert h.next_interval(t0 + 3000.0) == 5.0  # stays 5.0 s however long row is WORKING!

    # Fixed idle_interval_s=0 never backs off even after 1 hour with 0 rows.
    monkeypatch.setattr(fixed_h, "collect", lambda models, screens, now: ({}, {}, 0, ""))
    fixed_h.scan(t0)
    assert fixed_h.next_interval(t0 + 3600.0) == 5.0

    # Trusted action touches host too.
    h._scanned_once = True
    h.rows = {}
    h._active_ts = t0
    h._touch_ts = t0
    assert h.next_interval(t0 + 2000.0) == 15.0
    h.trust_rule = True
    monkeypatch.setattr(remote.time, "time", lambda: t0 + 2010.0)
    trusted._change(h, "true")
    assert h.next_interval(t0 + 2015.0) == 5.0


# ---- 3. Live Config Reload, Zero-Flash Hot-Reload, Multi-Profile Install & run.sh ------------


def test_config_watcher_live_reload_invalid_json_and_cli_override(tmp_path, monkeypatch):
    cfg_file = tmp_path / "config.json"
    monkeypatch.setattr(states, "HOME", tmp_path)
    monkeypatch.setattr(states, "CONFIG_FILE", cfg_file)
    monkeypatch.setattr(agents, "AGENTS", ["claude", "codex", "agy"])
    daemon._added_extra_agents.clear()

    logged = []
    cfg_file.write_text(json.dumps({
        "daemon": {"n_active": 6, "idle_min": 15, "cpu_hot_pct": 70},
        "agents": {"extra": ["qwen"]},
    }))
    watcher = daemon.ConfigWatcher(log_fn=lambda kind, **kw: logged.append((kind, kw)))
    a = argparse.Namespace(n=3, cap_grace_min=None, idle_min=None, working_park_s=None,
                           cpu_hot_pct=None, cpu_hot_min=None)
    daemon.apply_config(a, watcher.config)
    # Explicit CLI --n 3 overrides config n_active=6; non-CLI fields come from config.
    assert (a.n, a.idle_min, a.cpu_hot_pct) == (3, 15, 70)
    assert agents.AGENTS == ["claude", "codex", "agy", "qwen"]
    assert watcher.poll() == (False, watcher.config)

    # Corrupt JSON edit logs config_error ONCE and keeps previous valid config.
    cfg_file.write_text("{broken json!!")
    changed, kept = watcher.poll()
    assert changed is False and kept["daemon"]["idle_min"] == 15
    assert [k for k, _ in logged] == ["config_error"]
    assert watcher.poll()[0] is False
    assert len(logged) == 1  # no spam on same broken signature

    # Valid edit updates live options, drops removed extra agent "qwen", adds "aider", keeps CLI --n 3.
    cfg_file.write_text(json.dumps({
        "daemon": {"n_active": 9, "idle_min": 8, "working_park_s": 90, "cpu_hot_pct": 40},
        "agents": {"extra": ["aider"]},
    }))
    changed, new_cfg = watcher.poll()
    assert changed is True
    daemon.apply_config(a, new_cfg)
    assert (a.n, a.idle_min, a.working_park_s, a.cpu_hot_pct) == (3, 8, 90, 40)
    assert agents.AGENTS == ["claude", "codex", "agy", "aider"]


def test_reconcile_remote_hosts_keeps_unchanged_and_stops_removed(monkeypatch):
    started, stopped = [], []
    monkeypatch.setattr(remote.Host, "start", lambda self: started.append(self.name))
    orig_stop = remote.Host.stop

    def spy_stop(self):
        stopped.append(self.name)
        orig_stop(self)

    monkeypatch.setattr(remote.Host, "stop", spy_stop)

    cfg1 = {"remote": {"hosts": [
        {"name": "keepbox", "connect": ["ssh", "keepbox"], "interval_s": 5},
        {"name": "changebox", "connect": ["ssh", "changebox"], "interval_s": 5},
        {"name": "dropbox", "connect": ["ssh", "dropbox"], "interval_s": 5},
    ]}}
    hosts1 = daemon.reconcile_remote_hosts([], cfg1, log_fn=lambda *a, **k: None, start=True)
    assert [h.name for h in hosts1] == ["keepbox", "changebox", "dropbox"]
    assert started == ["keepbox", "changebox", "dropbox"]
    keep_obj = hosts1[0]
    keep_obj.rows = {"tmux-1-1": {"name": "warm-cached-row"}}

    cfg2 = {"remote": {"hosts": [
        {"name": "keepbox", "connect": ["ssh", "keepbox"], "interval_s": 5},
        {"name": "changebox", "connect": ["ssh", "changebox"], "interval_s": 12},
        {"name": "dropbox", "connect": ["ssh", "dropbox"], "enabled": False},
        {"name": "newbox", "connect": ["ssh", "newbox"], "interval_s": 5},
    ]}}
    hosts2 = daemon.reconcile_remote_hosts(hosts1, cfg2, log_fn=lambda *a, **k: None, start=True)
    assert [h.name for h in hosts2] == ["keepbox", "changebox", "newbox"]
    assert hosts2[0] is keep_obj  # exact same Host instance & warm cache preserved!
    assert hosts2[0].rows == {"tmux-1-1": {"name": "warm-cached-row"}}
    assert not keep_obj.stopped.is_set()
    assert set(stopped) == {"changebox", "dropbox"}
    assert started == ["keepbox", "changebox", "dropbox", "changebox", "newbox"]


def test_daemon_check_flag_neither_locks_nor_touches_iterm(tmp_path):
    env = {**os.environ, "AGENT_HOVER_HOME": str(tmp_path / "isolated-home")}
    r = subprocess.run(
        [sys.executable, "-m", "agent_hover.daemon", "--check"],
        cwd=str(REPO), env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10,
    )
    assert r.returncode == 0
    assert "agent-hover: ready" in r.stdout
    assert not (tmp_path / "isolated-home" / "daemon.lock").exists()


def test_code_reload_watcher_settle_check_and_disable(tmp_path, monkeypatch):
    pkg = tmp_path / "agent_hover"
    (pkg / "backends").mkdir(parents=True)
    mod = pkg / "mod.py"
    mod.write_text("X = 1\n")

    checks = []
    check_ok = [True]
    logged = []

    def fake_checker():
        checks.append(1)
        return (True, "ready") if check_ok[0] else (False, "SyntaxError: bad")

    w = daemon.CodeReloadWatcher(pkg_dir=pkg, settle_s=2.0, checker=fake_checker,
                                 log_fn=lambda kind, **kw: logged.append((kind, kw)))
    assert w.poll(100.0) is False and checks == []

    # Edit file: must wait full 2.0 s settle window before invoking --check.
    mod.write_text("X = 22\n")
    monkeypatch.setenv("AGENT_HOVER_AUTORELOAD", "0")
    assert w.poll(105.0) is False and checks == []  # disabled by env var

    monkeypatch.setenv("AGENT_HOVER_AUTORELOAD", "1")
    assert w.poll(110.0) is False  # first sighting starts settle timer
    assert w.poll(111.5) is False and checks == []  # < 2.0 s

    # Second edit mid-settle resets the 2.0 s timer.
    mod.write_text("X = 333\n")
    assert w.poll(111.8) is False
    assert w.poll(113.0) is False and checks == []

    # Failing --check logs once and does NOT trigger reload or re-run --check on same snapshot.
    check_ok[0] = False
    assert w.poll(114.0) is False
    assert len(checks) == 1 and [k for k, _ in logged] == ["autoreload_check_failed"]
    assert w.poll(116.0) is False and len(checks) == 1

    # Fix edit settles for 2.0 s -> --check passes -> triggers reload!
    mod.write_text("X = 4444\n")
    check_ok[0] = True
    assert w.poll(120.0) is False
    assert w.poll(122.1) is True
    assert len(checks) == 2


class _FakeTerm:
    def __init__(self, buried_ids=("B1",)):
        self._buried = list(buried_ids)
        self.unburied = []

    async def refresh(self):
        pass

    async def refresh_focus(self):
        return types.SimpleNamespace(sid=None, app_active=False)

    def panes(self):
        return []

    def tab_counts(self):
        return {}

    def window_ids(self):
        return []

    def session_ids(self, managed=True, minimized=True):
        return []

    def buried(self):
        return list(self._buried)

    def exists(self, sid):
        return sid in self._buried

    async def get(self, sid, field):
        if field == "process_title":
            return "claude"
        if field == "command_line":
            return "claude"
        return None

    async def unbury(self, sid, info, keep_selection=True):
        self.unburied.append(sid)
        if sid in self._buried:
            self._buried.remove(sid)
        return True


def test_sigusr1_reload_skips_restore_all_and_sigterm_still_restores(tmp_path, monkeypatch):
    monkeypatch.setattr(states, "HOME", tmp_path)
    monkeypatch.setattr(states, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(states, "BURIED_FILE", tmp_path / "buried.json")
    monkeypatch.setattr(states, "CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr(activity, "FILE", tmp_path / "activity.json")
    monkeypatch.setattr(reopen, "SESSIONS_FILE", tmp_path / "sessions.json")
    monkeypatch.setattr(reopen, "OFFER_FILE", tmp_path / "reopen.json")
    monkeypatch.setattr(daemon, "PANEL_FILE", tmp_path / "panel.json")
    monkeypatch.setattr(daemon, "REQUEST_DIR", tmp_path / "requests")
    monkeypatch.setattr(daemon, "PINS_FILE", tmp_path / "pins.json")
    monkeypatch.setattr(daemon, "HIDDEN_FILE", tmp_path / "hidden.json")
    monkeypatch.setattr(daemon, "log", lambda *a, **k: None)
    monkeypatch.setattr(daemon.bus, "load_snapshot", lambda *a, **k: ([], []))

    # Seed one live parked idle agent state + activity + buried tab owned by agent-hover.
    now0 = time.time()
    states.write_state("B1", {"state": "idle", "agent": "claude", "ts": now0 - 1800,
                              "agent_session": UUID_A, "cwd": "/tmp"})
    activity.save({"B1": now0 - 1500}, {"B1": ("idle", now0 - 1800)}, now0)
    daemon.save_buried({"B1": {"window": "w1", "index": 0, "ts": now0 - 300, "reason": "park"}})

    fake_term = _FakeTerm(buried_ids=("B1",))

    async def fake_connect(conn, only_windows):
        return fake_term

    monkeypatch.setattr(daemon.ITerm2Backend, "connect", fake_connect)

    def make_args(keep_buried=False):
        a = daemon.build_parser().parse_args(["--apply", *(["--keep-buried"] if keep_buried else [])])
        daemon.apply_config(a, {})
        return a

    # 1. SIGUSR1 -> flushes activity/sessions/buried, skips restore_all(), returns RELOAD!
    async def run_usr1():
        asyncio.get_running_loop().call_later(0.05, os.kill, os.getpid(), signal.SIGUSR1)
        return await daemon.run(object(), make_args())

    res = asyncio.run(run_usr1())
    assert res == daemon.RELOAD
    assert fake_term.unburied == []  # zero tab-bar flash!
    assert "B1" in daemon.load_buried()
    assert (tmp_path / "activity.json").exists()
    assert (tmp_path / "sessions.json").exists()

    # 2. --keep-buried with SIGTERM also keeps buried tabs hidden.
    async def run_keep_buried():
        asyncio.get_running_loop().call_later(0.05, os.kill, os.getpid(), signal.SIGTERM)
        return await daemon.run(object(), make_args(keep_buried=True))

    res_kb = asyncio.run(run_keep_buried())
    assert res_kb == "stopped"
    assert fake_term.unburied == []

    # 3. Normal SIGTERM -> runs restore_all() and unburies B1!
    async def run_term():
        asyncio.get_running_loop().call_later(0.05, os.kill, os.getpid(), signal.SIGTERM)
        return await daemon.run(object(), make_args())

    res2 = asyncio.run(run_term())
    assert res2 == "stopped"
    assert fake_term.unburied == ["B1"]
    assert daemon.load_buried() == {}


def test_exec_reload_unlocks_daemon_lock_and_strips_keep_buried(tmp_path, monkeypatch):
    lock_path = tmp_path / "daemon.lock"
    lock_f = open(lock_path, "w")
    fcntl.flock(lock_f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    exec_calls = []

    def fake_execv(exe, argv):
        # Verify lock was unlocked & closed before os.execv runs.
        with open(lock_path, "w") as probe:
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(probe, fcntl.LOCK_UN)
        exec_calls.append((exe, argv))

    monkeypatch.setattr(daemon.os, "execv", fake_execv)
    daemon.exec_reload(lock_f, ["--apply", "--n", "4", "--keep-buried"])
    assert exec_calls == [(sys.executable, [sys.executable, "-m", "agent_hover.daemon", "--apply", "--n", "4"])]


def test_config_edit_wraps_and_restores_agy_profiles_skipping_default_symlinks(tmp_path, monkeypatch):
    claude = tmp_path / "claude" / "settings.json"
    default_agy = tmp_path / "gemini" / "antigravity-cli" / "settings.json"
    profiles = tmp_path / "agy-profiles"
    work_agy = profiles / "work" / ".gemini" / "antigravity-cli" / "settings.json"
    alt_top = profiles / "alt" / "settings.json"
    sym_def = profiles / "default-link" / ".gemini" / "antigravity-cli" / "settings.json"

    for p, cmd in (
        (claude, "claude-sl"),
        (default_agy, "agy-default-sl"),
        (work_agy, "agy-work-sl"),
        (alt_top, "agy-alt-sl"),
    ):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"statusLine": {"type": "command", "command": cmd}}))

    sym_def.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(str(default_agy), str(sym_def))

    monkeypatch.setattr(config_edit, "CLAUDE_FILE", claude)
    monkeypatch.setattr(config_edit, "CODEX_FILE", tmp_path / "missing.toml")
    monkeypatch.setattr(config_edit, "AGY_FILE", tmp_path / "gemini" / "config" / "hooks.json")
    monkeypatch.setattr(config_edit, "AGY_SETTINGS", default_agy)
    monkeypatch.setattr(config_edit, "AGY_PROFILES_DIR", profiles)
    monkeypatch.setattr(config_edit.states, "BACKUP_DIR", tmp_path / "backup")

    targets = config_edit.agy_settings_files()
    assert targets == [default_agy, alt_top, work_agy]  # sorted by profile name; sym_def skipped!

    config_edit.cmd_install(apply=True)
    for p in (claude, default_agy, work_agy, alt_top):
        assert config_edit.QUOTA_TAG in json.loads(p.read_text())["statusLine"]["command"]
    assert sym_def.is_symlink()

    # Verify manifest has 4 distinct non-colliding backup files.
    (bdir,) = (tmp_path / "backup").iterdir()
    manifest = json.loads((bdir / "manifest.json").read_text())
    backup_paths = [v["backup"] for v in manifest.values()]
    assert len(backup_paths) == 4 and len(set(backup_paths)) == 4

    # Uninstall unwraps every profile cleanly.
    config_edit.cmd_uninstall(apply=True)
    assert json.loads(claude.read_text())["statusLine"]["command"] == "claude-sl"
    assert json.loads(default_agy.read_text())["statusLine"]["command"] == "agy-default-sl"
    assert json.loads(work_agy.read_text())["statusLine"]["command"] == "agy-work-sl"
    assert json.loads(alt_top.read_text())["statusLine"]["command"] == "agy-alt-sl"


def test_run_sh_doctor_checks_agy_hooks_and_quota_tee_wrapper(tmp_path):
    fake_home = tmp_path / "home"
    hover_home = fake_home / ".agent-hover"
    hover_home.mkdir(parents=True, mode=0o700)
    hover_home.chmod(0o700)

    # Set up valid agy hooks.json and wrapped statusLine in fake HOME.
    agy_cfg_dir = fake_home / ".gemini" / "config"
    agy_cli_dir = fake_home / ".gemini" / "antigravity-cli"
    agy_cfg_dir.mkdir(parents=True)
    agy_cli_dir.mkdir(parents=True)
    (agy_cfg_dir / "hooks.json").write_text(json.dumps({
        "agent-hover": {"Stop": [{"type": "command", "command": f"python3 '{REPO}/agent_hover/hook.py' agy Stop"}]}
    }))
    (agy_cli_dir / "settings.json").write_text(json.dumps({
        "statusLine": {"type": "command", "command": f"python3 '{REPO}/agent_hover/quota_tee.py' agy -- sh -c echo"}
    }))

    env = {
        **os.environ,
        "HOME": str(fake_home),
        "AGY_PROFILE_REAL_HOME": "",
        "AGENT_HOVER_HOME": str(hover_home),
    }
    r = subprocess.run(["bash", str(REPO / "run.sh"), "doctor"], cwd=str(REPO), env=env,
                       stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
    assert "Antigravity (agy) hooks (agent-hover) point to this folder" in r.stdout
    assert "Antigravity statusLine wrapped with quota_tee.py" in r.stdout

    run_src = (REPO / "run.sh").read_text(encoding="utf-8")
    assert "build_panel_atomic()" in run_src
    assert "reload)" in run_src
    assert "kill -USR1" in run_src
