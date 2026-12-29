"""Focused unit tests for Phase 1 critical bug fixes and process-leak fixes."""
import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import types
from pathlib import Path

import pytest

from agent_hover import agents, bus, daemon, hook, quota, quota_tee, remote, reopen, search, states, trusted, wezterm_cli
from agent_hover.backends import iterm2_backend
from agent_hover.backends.iterm2_backend import ITerm2Backend

REPO_ROOT = Path(__file__).resolve().parent.parent
UUID_1 = "11111111-1111-4111-8111-111111111111"
UUID_2 = "22222222-2222-4222-8222-222222222222"


# ---- 1. Swift safety invariants & strict NaN/Infinity JSON sanitization -------------------------

def test_write_panel_and_helpers_sanitize_nan_and_infinity(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon.states, "HOME", tmp_path)
    monkeypatch.setattr(daemon, "PANEL_FILE", tmp_path / "panel.json")
    monkeypatch.setattr(daemon, "PEEK_FILE", tmp_path / "peek.json")
    monkeypatch.setattr(daemon.states, "BURIED_FILE", tmp_path / "buried.json")

    rows = [
        {
            "session": "S1", "name": "Alpha", "agent": "claude", "state": "idle",
            "since": float("nan"), "last": float("inf"), "buried": False, "focused": False,
            "cpu": float("nan"), "mem_mb": float("inf"), "resets_at": float("-inf"),
            "order": [0, float("nan"), 1],
            "quota": {"windows": [{"label": "5h", "used": 10.0, "resets_at": float("nan")}], "ts": float("inf")},
        },
    ]
    daemon.write_panel(
        rows, apply=True,
        asleep=lambda _a, _b: float("nan"),
        bus_notice={"text": "bad ts", "ok": True, "ts": float("nan")},
    )
    raw = (tmp_path / "panel.json").read_text()
    # Strict RFC 8259 parser: parse_constant fails if NaN, Infinity, or -Infinity appears anywhere.
    parsed = json.loads(raw, parse_constant=lambda tok: (_ for _ in ()).throw(ValueError(f"non-standard JSON: {tok}")))
    row = parsed["rows"][0]
    assert isinstance(row["since"], float) and row["last"] is None
    assert row["cpu"] is None and row["mem_mb"] is None and row["resets_at"] is None
    assert row["order"] == [0, 0, 1] and row["asleep_s"] == 0
    assert row["quota"]["ts"] is None and row["quota"]["windows"][0]["resets_at"] is None
    assert "bus_notice" not in parsed

    daemon.write_peek_lines("S1", ["ok"])
    json.loads((tmp_path / "peek.json").read_text(),
               parse_constant=lambda tok: (_ for _ in ()).throw(ValueError(tok)))
    daemon.save_buried({"S1": {"ts": float("nan")}})
    buried = json.loads((tmp_path / "buried.json").read_text(),
                        parse_constant=lambda tok: (_ for _ in ()).throw(ValueError(tok)))
    assert buried["S1"]["ts"] is None


def test_swift_panel_source_guards():
    src = (REPO_ROOT / "panel" / "AgentHoverPanel.swift").read_text(encoding="utf-8")
    assert "NSScreen.screens[0]" not in src
    assert "NSScreen.screens.first" in src
    assert "min(layout.characterIndexForGlyph(at: glyphIdx), s.length - 1)" in src
    assert "if let b = target.leadBinding, b.count >= 2" in src
    assert "panelDecodeFailed" in src
    assert "AGY_PROFILE_REAL_HOME" in src
    assert "chatTimeoutS" in src
    assert "makeSignalSource(signal: sig" in src


# ---- 2. wez-ssh wrapper keystroke injection prevention ------------------------------------------

def test_command_job_name_and_tty_foreground_job_distinguish_scripts_from_interactive_shells(monkeypatch):
    # Interactive shells stay in SHELL_NAMES so dropped SSH sessions still auto-reconnect.
    for cmd in ("-zsh", "zsh", "/bin/zsh -l", "/bin/bash --login -i", "zsh -o login", "/usr/bin/env zsh -i"):
        assert wezterm_cli.command_job_name(cmd) in wezterm_cli.SHELL_NAMES, cmd

    # Shells running a script or `-c` command must NEVER return a plain shell name in SHELL_NAMES.
    assert wezterm_cli.command_job_name("/bin/zsh /Users/me/.local/bin/wez-ssh gpubox") == "wez-ssh"
    assert wezterm_cli.command_job_name("/usr/bin/env zsh /Users/me/.local/bin/wez-ssh gpubox") == "wez-ssh"
    assert wezterm_cli.command_job_name("/bin/bash /tmp/zsh") not in wezterm_cli.SHELL_NAMES
    assert wezterm_cli.command_job_name("sh -c 'while true; do ssh gpubox; sleep 2; done'") not in wezterm_cli.SHELL_NAMES

    # TTY foreground process during wez-ssh reconnect sleep (even if child `sleep` has wrapped lower PID!).
    ps_sleeping = "\n".join([
        "65290     1 Ss   -zsh",
        " 1200 70000 S+   sleep 3",
        "70000 65290 S+   /bin/zsh /Users/me/.local/bin/wez-ssh gpubox",
    ])
    # And while ssh is connected under wez-ssh:
    ps_connected = "\n".join([
        "65290     1 Ss   -zsh",
        "70000 65290 S+   /bin/zsh /Users/me/.local/bin/wez-ssh gpubox",
        "70088 70000 S+   /usr/bin/ssh -t gpubox tmux attach -t a",
    ])
    current_ps = [ps_sleeping]
    monkeypatch.setattr(wezterm_cli.subprocess, "run", lambda cmd, **kw: types.SimpleNamespace(stdout=current_ps[0]))
    assert wezterm_cli.tty_foreground_process("/dev/ttys018") == (70000, "wez-ssh")
    assert wezterm_cli.tty_foreground_job("/dev/ttys018") == "wez-ssh"
    current_ps[0] = ps_connected
    assert wezterm_cli.tty_foreground_process("/dev/ttys018") == (70088, "ssh")


def test_raise_remote_activates_wez_ssh_during_reconnect_sleep_without_typing(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon.states, "HOME", tmp_path)
    monkeypatch.setattr(daemon, "log", lambda *a, **k: None)
    (host,) = remote.load_hosts({"remote": {"hosts": [{"name": "gpubox", "connect": ["ssh", "gpubox"]}]}})
    # During wez-ssh's 2-5 s reconnect sleep, ssh is disconnected so 0 tmux clients are attached.
    monkeypatch.setattr(host, "clients", list)
    selected, sent, activated, spawned = [], [], [], []
    monkeypatch.setattr(host, "select", lambda pane: (selected.append(pane), False)[1])  # even if host not ready yet

    wp = wezterm_cli.WezPane(
        sid="wz-65289-0", gui_pid=65289, pane_id=0, window_id=0, tab_id=0,
        workspace="default", tty="/dev/ttys018", cwd="/Users/me", title="gpubox", is_active=True,
    )
    sock = tmp_path / "gui-sock-65289"
    sock.write_text("")
    monkeypatch.setattr(wezterm_cli, "gui_socket_and_pid", lambda home=None: (sock, 65289))
    monkeypatch.setattr(wezterm_cli, "pid_alive", lambda pid: pid == 65289)
    monkeypatch.setattr(wezterm_cli, "tty_foreground_job", lambda tty: "wez-ssh")

    async def fake_snapshot(sock_info=None):
        return [wp], wp.sid, "default", 65289

    async def fake_send(pane_id, text, **kw):
        sent.append((pane_id, text))
        return True

    async def fake_activate(pane_id, **kw):
        activated.append(pane_id)
        return True

    async def fake_spawn(**kw):
        spawned.append(kw)
        return ("wz-65289-2", 2)

    monkeypatch.setattr(wezterm_cli, "snapshot", fake_snapshot)
    monkeypatch.setattr(wezterm_cli, "send_text", fake_send)
    monkeypatch.setattr(wezterm_cli, "activate_pane", fake_activate)
    monkeypatch.setattr(wezterm_cli, "spawn_tab", fake_spawn)

    remote_tabs = {"wz-65289-0": "gpubox:a"}
    ok = asyncio.run(daemon.raise_remote(None, host, {"pane": "%4", "window": "1", "tmux_session": "a"}, remote_tabs))
    assert ok is True
    assert sent == [] and spawned == []
    assert activated == [0] and selected == ["%4"]
    assert remote_tabs == {"wz-65289-0": "gpubox:a"}

    # Same protection for iTerm2 when jobName is "zsh" and commandLine is "/bin/zsh .../wez-ssh gpubox".
    host.terminal = "iterm2"
    it_sent, it_activated = [], []

    class ITermSess:
        session_id = "IT-1"

        async def async_get_variable(self, name):
            return {
                "tty": "/dev/ttys003",
                "jobName": "zsh",
                "commandLine": "/bin/zsh /Users/me/.local/bin/wez-ssh gpubox",
                iterm2_backend.TAG_VAR: "gpubox:a",
            }.get(name)

        async def async_set_variable(self, name, val):
            pass

        async def async_send_text(self, text):
            it_sent.append(text)

        async def async_activate(self, **kw):
            it_activated.append(True)

    win = types.SimpleNamespace(window_id="W", tabs=[types.SimpleNamespace(sessions=[ITermSess()])])
    app = types.SimpleNamespace(terminal_windows=[win], current_terminal_window=win, buried_sessions=[],
                                async_activate=lambda **kw: asyncio.sleep(0))
    ok_it = asyncio.run(daemon.raise_remote(ITerm2Backend(app), host,
                                            {"pane": "%4", "window": "1", "tmux_session": "a"}, {}))
    assert ok_it is True and it_sent == [] and it_activated == [True]


# ---- 4. AGY_PROFILE_REAL_HOME & agy-profiles discovery ------------------------------------------

def test_agy_profile_real_home_paths_and_profile_scanning(tmp_path, monkeypatch):
    real_home = tmp_path / "real-home"
    prof_home = real_home / ".local" / "share" / "agy-profiles" / "work"
    prof_agy = prof_home / ".gemini" / "antigravity-cli"
    (prof_agy / "conversations").mkdir(parents=True)
    (prof_agy / "conversations" / f"{UUID_1}.db").write_bytes(b"")
    tfile = prof_agy / "brain" / UUID_1 / ".system_generated" / "logs" / "transcript.jsonl"
    tfile.parent.mkdir(parents=True)
    tfile.write_text(json.dumps({"type": "USER_INPUT", "content": "profile prompt"}) + "\n")
    (real_home / ".codex" / "sessions" / "2026" / "12" / "29").mkdir(parents=True)
    rollout = real_home / ".codex" / "sessions" / "2026" / "12" / "29" / f"rollout-1-{UUID_2}.jsonl"
    rollout.write_text("{}\n")

    monkeypatch.setenv("HOME", str(prof_home))
    monkeypatch.setenv("AGY_PROFILE_REAL_HOME", str(real_home))
    assert states.real_home() == real_home
    assert states.codex_rollout(UUID_2) == rollout

    # Subprocess import check: module-level constants resolve to real_home even when HOME is prof_home.
    code = (
        "import json; from agent_hover import quota, reopen, search, states; "
        "print(json.dumps({'coralline': str(quota.CORALLINE), 'bus_db': str(reopen.BUS_DB), "
        "'claude': str(search.CLAUDE_PROJECTS), 'codex': str(search.CODEX_SESSIONS)}))"
    )
    env = {k: v for k, v in os.environ.items() if k != "AGENT_HOVER_HOME"}
    env["HOME"] = str(prof_home)
    env["AGY_PROFILE_REAL_HOME"] = str(real_home)
    r = subprocess.run([sys.executable, "-c", code], cwd=str(REPO_ROOT), capture_output=True, text=True, env=env, check=True)
    got = json.loads(r.stdout)
    assert got == {
        "coralline": str(real_home / ".claude" / "coralline"),
        "bus_db": str(real_home / ".agent-bus" / "bus.db"),
        "claude": str(real_home / ".claude" / "projects"),
        "codex": str(real_home / ".codex" / "sessions"),
    }

    # Profile scanning finds agy conversations & transcripts under ~/.local/share/agy-profiles/*.
    monkeypatch.setattr(agents, "AGY_PROFILES", real_home / ".local" / "share" / "agy-profiles")
    monkeypatch.setattr(agents, "AGY_BRAIN", real_home / ".gemini" / "antigravity-cli" / "brain")
    monkeypatch.setattr(reopen, "AGY_CONVERSATIONS", real_home / ".gemini" / "antigravity-cli" / "conversations")
    assert reopen.resumable("agy", UUID_1) is True
    assert search.transcript("agy", UUID_1) == tfile
    assert agents.agy_first_prompt(UUID_1) == "profile prompt"

    # Default agy_dir emits empty prefix; profile agy_dir emits both HOME and AGY_PROFILE_REAL_HOME.
    assert reopen.agy_home_prefix(str(real_home / ".gemini" / "antigravity-cli")) == ""
    prefix = reopen.agy_home_prefix(str(prof_agy))
    assert f"HOME={prof_home}" in prefix and f"AGY_PROFILE_REAL_HOME={real_home}" in prefix


# ---- 5. Thread safety, bus_tasks cleanup, _send_agy_prompt lock, PID caches, ssh_options --------

def test_remote_host_lock_protects_cached_fields_without_blocking_in_tailnet(monkeypatch):
    h = remote.Host({"name": "gpu", "connect": ["ssh", "gpu"], "trusted": "tailscale"}, log=lambda *a, **k: None)
    lock_held_during_tailnet = []

    def fake_in_tailnet(_connect):
        lock_held_during_tailnet.append(h.lock.locked())
        return True

    monkeypatch.setattr(trusted, "in_tailnet", fake_in_tailnet)
    m = remote.MARK
    scan_text = f"{m} host gpu\n{m} panes\n{m} ps\n{m} hasbus\n{m} bus\n" + json.dumps([
        {"name": "lead", "kind": "claude", "native_id": UUID_1, "role": "orchestrator", "device": "gpu"},
    ]) + f"\n{m} end\n"
    monkeypatch.setattr(h, "run", lambda script, timeout=20.0: (0, scan_text))

    errors = []

    def writer():
        try:
            for _ in range(30):
                h.check_trust()
                h.scan(1000.0)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    def reader():
        try:
            for _ in range(30):
                h.fresh_rows(1000.0)
                h.fresh_nodes(1000.0)
                trusted.host_leads([h])
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    t1, t2 = threading.Thread(target=writer), threading.Thread(target=reader)
    t1.start()
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)
    assert not errors
    assert lock_held_during_tailnet and not any(lock_held_during_tailnet)
    assert h.trusted is True and h.has_bus is True and len(h.fresh_nodes(1000.0)) == 1


def test_bus_drop_safe_gets_bus_tasks_cleanup_and_serialized_agy_prompt(monkeypatch):
    monkeypatch.setattr(daemon, "log", lambda *a, **k: None)
    monkeypatch.setattr(daemon, "notify", lambda *a, **k: None)

    async def go():
        # 1) Missing "session" in bus_drop does not raise KeyError.
        notice = [None]
        await daemon._exec_bus_drop(None, {"action": "bus_drop"}, notice_ref=notice)
        assert notice[0]["ok"] is False and "missing session" in notice[0]["text"]

        # 2) cancel_bus_tasks cancels in-flight drop and clears _drop_busy via finally.
        started = asyncio.Event()

        async def slow_look(self):
            started.set()
            await asyncio.sleep(30)

        monkeypatch.setattr(daemon._Side, "error", lambda self: asyncio.sleep(0))
        monkeypatch.setattr(daemon._Side, "look", slow_look)
        bus_tasks = set()
        t = asyncio.create_task(daemon._exec_bus_drop(None, {"action": "bus_drop", "session": "S1", "target_session": "S2"}))
        bus_tasks.add(t)
        await started.wait()
        assert {"S1", "S2"} <= daemon._drop_busy
        await daemon.cancel_bus_tasks(bus_tasks)
        assert bus_tasks == set() and not ({"S1", "S2"} & daemon._drop_busy)

        # 3) Concurrent _send_agy_prompt calls on the same tab sid never interleave keystrokes.
        events = []

        class Term:
            async def send_text(self, sid, txt, broadcast=False):
                events.append((sid, txt))

        orig_sleep = asyncio.sleep
        monkeypatch.setattr(daemon.asyncio, "sleep", lambda _s: orig_sleep(0.005))
        await asyncio.gather(
            daemon._send_agy_prompt(Term(), "TAB1", "first", vim_mode=True),
            daemon._send_agy_prompt(Term(), "TAB1", "second", vim_mode=True),
        )
        seq = [txt for _, txt in events]
        assert seq == ["\x1b", "i", "first", "\r", "\x1b", "i", "second", "\r"]

    asyncio.run(go())


def test_codex_and_agy_pid_caches_evict_dead_pids_and_expire_ttl(tmp_path, monkeypatch):
    monkeypatch.setattr(agents, "CODEX_PIDS", {})
    monkeypatch.setattr(agents, "_CODEX_PID_TS", {})
    monkeypatch.setattr(agents, "AGY_PIDS", {})
    monkeypatch.setattr(agents, "_AGY_PID_TS", {})

    r1 = tmp_path / ".codex" / "sessions" / "2026" / f"rollout-1-{UUID_1}.jsonl"
    r2 = tmp_path / ".codex" / "sessions" / "2026" / f"rollout-2-{UUID_2}.jsonl"
    r1.parent.mkdir(parents=True)
    for r in (r1, r2):
        r.write_text('{"payload":{"thread_source":"user"}}\n')

    agy_root = tmp_path / ".gemini" / "antigravity-cli"
    alive = {500}
    now = [1000.0]
    cur_files = [[str(r1), f"{agy_root}/presence/{UUID_1}.lock"]]
    monkeypatch.setattr(agents, "_pid_alive", lambda p: p in alive)
    monkeypatch.setattr(agents.time, "time", lambda: now[0])
    calls = []
    monkeypatch.setattr(agents, "open_files", lambda p: (calls.append(p), cur_files[0])[1])

    assert agents.codex_main_rollout(500) == str(r1)
    assert agents.agy_process_info(500) == (UUID_1, agy_root)
    assert len(calls) == 2

    # Cached while alive and within TTL:
    cur_files[0] = [str(r2), f"{agy_root}/presence/{UUID_2}.lock"]
    now[0] = 1003.0
    assert agents.codex_main_rollout(500) == str(r1)
    assert agents.agy_process_info(500) == (UUID_1, agy_root)
    assert len(calls) == 2

    # In-place conversation switch picked up once TTL expires:
    now[0] = 1000.0 + agents.PID_CACHE_TTL_S + 1.0
    assert agents.codex_main_rollout(500) == str(r2)
    assert agents.agy_process_info(500) == (UUID_2, agy_root)

    # Dead PID is immediately pruned even before TTL expires (prevents PID-reuse stale hit):
    alive.clear()
    agents.prune_pid_caches(now=now[0] + 1.0)
    assert agents.CODEX_PIDS == {} and agents.AGY_PIDS == {}


def test_ssh_options_token_parsing_and_share_false():
    # Hostname and -i key path containing option names must NOT suppress options.
    cmd = remote.with_ssh_options(["ssh", "-i", "/keys/controlmaster_key", "compression.batchmode.lan"], share=True)
    joined = " ".join(cmd)
    for expected in ("BatchMode=yes", "ConnectTimeout=5", "ServerAliveInterval=5",
                     "ServerAliveCountMax=2", "Compression=yes", "ControlMaster=auto"):
        assert expected in joined, expected

    # Short flags (-C, -M, -S) and attached -oKey=Val are recognized.
    cmd2 = remote.with_ssh_options(["ssh", "-C", "-M", "-S", "/tmp/cm.sock", "-oServerAliveInterval=15", "box"], share=True)
    j2 = " ".join(cmd2)
    assert "Compression=yes" not in j2 and "ControlMaster=auto" not in j2 and "ControlPath=" not in j2
    assert "ServerAliveInterval=5" not in j2 and "ServerAliveCountMax=2" in j2

    # share=False explicitly disables ~/.ssh/config ControlMaster auto unless user set them.
    cmd3 = remote.with_ssh_options(["ssh", "box"], share=False)
    j3 = " ".join(cmd3)
    assert "-o ControlMaster=no" in j3 and "-o ControlPath=none" in j3


# ---- 7. Process-group timeout kill & SSH ControlMaster cleanup ----------------------------------

def test_host_run_kills_entire_process_group_on_timeout_and_preserves_user_mux_sockets(tmp_path, monkeypatch):
    # Short /tmp paths so macOS AF_UNIX bind (104-byte limit) always succeeds.
    owned_home = Path(tempfile.mkdtemp(prefix="ah-cm-", dir="/tmp"))
    monkeypatch.setattr(remote.states, "HOME", owned_home)

    # 1) Process-group timeout kill + detached setsid grandchild holding stdout/stderr pipes open!
    pg_child_file = tmp_path / "pg_child.pid"
    detached_file = tmp_path / "detached.pid"
    code = (
        "import subprocess, time; "
        f"p1 = subprocess.Popen(['sleep', '60']); "
        f"open({str(pg_child_file)!r}, 'w').write(str(p1.pid)); "
        # Detached setsid grandchild inherits stdout/stderr pipe FDs: bounded cleanup must NOT block!
        f"p2 = subprocess.Popen(['sleep', '60'], start_new_session=True); "
        f"open({str(detached_file)!r}, 'w').write(str(p2.pid)); "
        "time.sleep(60)"
    )
    h = remote.Host({"name": "gpu", "connect": [sys.executable, "-c", code]}, log=lambda *a, **k: None)
    assert h.owns_mux is False
    try:
        t0 = time.monotonic()
        rc, out = h.run("echo hi", timeout=0.4)
        dt = time.monotonic() - t0
        assert rc is None and out == "" and dt < 2.0
        gpid = int(pg_child_file.read_text())
        time.sleep(0.05)
        assert not agents._pid_alive(gpid)
    finally:
        if detached_file.exists():
            dpid = int(detached_file.read_text())
            try:
                os.kill(dpid, signal.SIGKILL)
            except OSError:
                pass

    # 2) Agent-hover-owned mux socket (`<HOME>/ssh-*`): Host.stop() runs `ssh -O exit` and unlinks stale socket.
    owned_host = remote.Host({"name": "gpu", "connect": ["ssh", "nonexistent.invalid"]}, log=lambda *a, **k: None)
    assert owned_host.owns_mux is True
    owned_sock_path = owned_host.control_path
    assert owned_sock_path is not None and owned_sock_path.parent.resolve() == owned_home.resolve()
    s_owned = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s_owned.bind(str(owned_sock_path))
    s_owned.close()
    assert owned_sock_path.exists()
    owned_host.stop()
    assert not owned_sock_path.exists()

    # 3) User-managed ControlMaster sockets (`-S`, `-o ControlPath=...`, or outside `states.HOME`) are NEVER touched!
    user_sock_path = Path(f"/tmp/ah-user-mux-{os.getpid()}.sock")
    s_user = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s_user.bind(str(user_sock_path))
    s_user.close()
    try:
        for user_connect in (
            ["ssh", "-S", str(user_sock_path), "nonexistent.invalid"],
            ["ssh", "-o", f"ControlPath={user_sock_path}", "nonexistent.invalid"],
            ["ssh", "-M", "nonexistent.invalid"],
        ):
            uh = remote.Host({"name": "usergpu", "connect": user_connect}, log=lambda *a, **k: None)
            assert uh.owns_mux is False and uh.control_path is None
            uh.close_mux(unlink_on_fail=True)
            uh.stop()
            assert user_sock_path.exists()

        # Even if `owns_mux` started True, a resolved controlpath outside `states.HOME` is rejected.
        hijacked = remote.Host({"name": "gpu2", "connect": ["ssh", "nonexistent.invalid"]}, log=lambda *a, **k: None)
        hijacked._control_sock_cache = user_sock_path
        assert hijacked.control_path is None
        hijacked.close_mux(unlink_on_fail=True)
        assert user_sock_path.exists()
    finally:
        user_sock_path.unlink(missing_ok=True)


# ---- 8. macOS libproc open_files & lsof -b ------------------------------------------------------

@pytest.mark.skipif(sys.platform != "darwin", reason="macOS libproc test")
def test_macos_open_files_uses_libproc_without_spawning_lsof(tmp_path, monkeypatch):
    monkeypatch.setattr(agents.subprocess, "run",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("lsof subprocess must not run on macOS")))
    lock_dir = tmp_path / ".gemini" / "antigravity-cli" / "presence"
    lock_dir.mkdir(parents=True)
    lock_file = lock_dir / f"{UUID_1}.lock"
    with open(lock_file, "w") as f:
        files = agents.open_files(os.getpid())
        assert str(lock_file.resolve()) in files
        monkeypatch.setattr(agents, "AGY_PIDS", {})
        cid, root = agents.agy_process_info(os.getpid())
        assert cid == UUID_1 and root == lock_file.resolve().parent.parent


def test_remote_lsof_uses_non_blocking_b_flag(monkeypatch):
    seen_cmds = []

    def fake_run(cmd, **kw):
        seen_cmds.append(cmd)
        if cmd[0] == "ps":
            return types.SimpleNamespace(stdout="100 01:00 ttys001 ssh\n")
        return types.SimpleNamespace(stdout="")

    monkeypatch.setattr(remote.subprocess, "run", fake_run)
    remote.ssh_owns_end(("127.0.0.1", 55000))
    remote.local_ssh_ends({"/dev/ttys001"})
    lsof_cmds = [c for c in seen_cmds if c[0] == "lsof"]
    assert len(lsof_cmds) == 2 and all("-b" in c for c in lsof_cmds)


# ---- 9. quota_tee, wezterm_cli cancel, notify, set_iterm_status, restore_all, run.sh -----------

def test_quota_tee_kills_hung_downstream_process_group_and_bounds_detached_pipes(tmp_path):
    child_pid_file = tmp_path / "git.pid"
    detached_pid_file = tmp_path / "detached.pid"
    cmd = [
        sys.executable, "-c",
        f"import subprocess, time; "
        f"p1 = subprocess.Popen(['sleep', '60']); "
        f"open({str(child_pid_file)!r}, 'w').write(str(p1.pid)); "
        f"p2 = subprocess.Popen(['sleep', '60'], start_new_session=True); "
        f"open({str(detached_pid_file)!r}, 'w').write(str(p2.pid)); "
        "time.sleep(60)",
    ]
    try:
        t0 = time.monotonic()
        rc = quota_tee.run_downstream(cmd, b"{}", timeout=0.4)
        assert rc == 0 and (time.monotonic() - t0) < 2.0
        gpid = int(child_pid_file.read_text())
        time.sleep(0.05)
        assert not agents._pid_alive(gpid)
    finally:
        if detached_pid_file.exists():
            try:
                os.kill(int(detached_pid_file.read_text()), signal.SIGKILL)
            except OSError:
                pass


def test_wezterm_run_cli_kills_process_on_task_cancellation(tmp_path, monkeypatch):
    fake_wez = tmp_path / "wezterm"
    pid_file = tmp_path / "wez.pid"
    fake_wez.write_text(f"#!/bin/sh\necho $$ > {pid_file}\nexec sleep 60\n")
    fake_wez.chmod(0o755)
    sock = tmp_path / "sock"
    sock.write_text("")
    monkeypatch.setattr(wezterm_cli, "wezterm_bin", lambda: str(fake_wez))

    async def go():
        task = asyncio.create_task(wezterm_cli.run_cli("list", timeout=30.0, sock_info=(sock, os.getpid())))
        for _ in range(40):
            if pid_file.exists():
                break
            await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(go())
    wpid = int(pid_file.read_text().strip())
    time.sleep(0.05)
    assert not agents._pid_alive(wpid)


def test_notify_and_set_iterm_status_are_non_blocking_and_kill_hung_commands(tmp_path, monkeypatch):
    # 1) hook.set_iterm_status: returns immediately and kills hung command after timeout.
    hung_it2 = tmp_path / "it2"
    it2_pid_file = tmp_path / "it2.pid"
    hung_it2.write_text(f"#!/bin/sh\necho $$ > {it2_pid_file}\nexec sleep 60\n")
    hung_it2.chmod(0o755)
    monkeypatch.setattr(hook, "IT2", str(hung_it2))

    t0 = time.monotonic()
    hook.set_iterm_status(UUID_1, states.WORKING, timeout=1)
    assert (time.monotonic() - t0) < 0.5
    for _ in range(30):
        if it2_pid_file.exists():
            break
        time.sleep(0.03)
    it2_pid = int(it2_pid_file.read_text().strip())
    time.sleep(1.3)
    assert not agents._pid_alive(it2_pid)

    # 2) daemon.notify: non-blocking and kills hung osascript process group after timeout.
    osa_pid_file = tmp_path / "osa.pid"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_osa = fake_bin / "osascript"
    fake_osa.write_text(f"#!/bin/sh\necho $$ > {osa_pid_file}\nexec sleep 60\n")
    fake_osa.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ['PATH']}")

    t0 = time.monotonic()
    daemon.notify("Title", "Body", timeout=0.4)
    assert (time.monotonic() - t0) < 0.2
    for _ in range(30):
        if osa_pid_file.exists():
            break
        time.sleep(0.03)
    osa_pid = int(osa_pid_file.read_text().strip())
    time.sleep(0.7)
    assert not agents._pid_alive(osa_pid)


def test_restore_all_waits_for_keyboard_quiet_at_most_once(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon.states, "HOME", tmp_path)
    monkeypatch.setattr(daemon.states, "BURIED_FILE", tmp_path / "buried.json")
    monkeypatch.setattr(daemon, "log", lambda *a, **k: None)
    waits = []

    async def spy_wait(max_s):
        waits.append(max_s)

    async def fake_unbury(self, sid, info, keep_selection=True):
        return True

    monkeypatch.setattr(daemon, "wait_keyboard_quiet", spy_wait)
    monkeypatch.setattr(ITerm2Backend, "unbury", fake_unbury)

    # Empty buried.json -> 0 waits.
    asyncio.run(daemon.restore_all(ITerm2Backend(None)))
    assert waits == []

    # 10 buried tabs -> exactly 1 wait before restoring the batch.
    daemon.save_buried({f"S{i}": {"window": "w", "index": i, "ts": float(i)} for i in range(10)})
    asyncio.run(daemon.restore_all(ITerm2Backend(None)))
    assert waits == [5]
    assert daemon.load_buried() == {}


def test_run_sh_panel_stop_and_daemon_stop_force_kill_wedged_processes(tmp_path):
    fake_bin = tmp_path / "fastbin"
    fake_bin.mkdir()
    fast_sleep = fake_bin / "sleep"
    fast_sleep.write_text("#!/bin/sh\n/bin/sleep 0.002\n")
    fast_sleep.chmod(0o755)
    base_env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_HOVER_")}
    base_env["AGENT_HOVER_HOME"] = str(tmp_path)
    base_env["PATH"] = f"{fake_bin}:{os.environ['PATH']}"

    # 1) panel-stop waits for exit and falls back to SIGKILL before unlinking panel.pid.
    fake_panel = tmp_path / "agent-hover-panel"
    fake_panel.write_text("#!/bin/sh\ntrap '' TERM\n/bin/sleep 60\n")
    fake_panel.chmod(0o755)
    proc = subprocess.Popen([str(fake_panel)], start_new_session=True)
    try:
        (tmp_path / "panel.pid").write_text(f"{proc.pid}\n")
        r = subprocess.run([str(REPO_ROOT / "run.sh"), "panel-stop"],
                           cwd=str(REPO_ROOT), env=base_env, capture_output=True, text=True, timeout=15)
        assert r.returncode == 0 and "panel stopped" in r.stdout
        proc.wait(timeout=2)
        assert not (tmp_path / "panel.pid").exists()
        assert not agents._pid_alive(proc.pid)
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()

    # 2) stop logs a warning, sends SIGKILL, and removes daemon.pid when a wedged daemon ignores SIGTERM.
    dproc = subprocess.Popen(
        [sys.executable, "-c", "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)",
         "agent_hover.daemon"],
        start_new_session=True,
    )
    try:
        (tmp_path / "daemon.pid").write_text(f"{dproc.pid}\n")
        r2 = subprocess.run([str(REPO_ROOT / "run.sh"), "stop"],
                            cwd=str(REPO_ROOT), env=base_env, capture_output=True, text=True, timeout=15)
        assert r2.returncode == 0
        assert "warning:" in r2.stderr and "SIGKILL" in r2.stderr
        dproc.wait(timeout=2)
        assert not (tmp_path / "daemon.pid").exists()
        assert not agents._pid_alive(dproc.pid)
    finally:
        if dproc.poll() is None:
            os.killpg(dproc.pid, signal.SIGKILL)
            dproc.wait()

    # 3) If a process remains alive even after SIGKILL (e.g. uninterruptible kernel state),
    # run.sh must keep the PID file, report an error on stderr, and exit 1.
    # Never signal arbitrary system PIDs: spawn owned child processes AND override Bash's `kill`
    # builtin via BASH_ENV so no real signals are sent during the unkillable simulation.
    unkillable_bin = tmp_path / "unkillable_bin"
    unkillable_bin.mkdir()
    (unkillable_bin / "sleep").write_text("#!/bin/sh\nexit 0\n")
    (unkillable_bin / "sleep").chmod(0o755)
    bash_env = tmp_path / "noop_kill.sh"
    bash_env.write_text("kill() { return 0; }\n")

    u_daemon = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
    u_panel = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
    try:
        dpid, ppid = u_daemon.pid, u_panel.pid
        (unkillable_bin / "ps").write_text(
            '#!/bin/sh\n'
            'case " $* " in\n'
            f'  *" {dpid} "*) echo ".venv/bin/python -m agent_hover.daemon --apply"; exit 0 ;;\n'
            f'  *" {ppid} "*) echo ".build/agent-hover-panel"; exit 0 ;;\n'
            'esac\n'
            'exec /bin/ps "$@"\n'
        )
        (unkillable_bin / "ps").chmod(0o755)
        uk_env = {**base_env, "PATH": f"{unkillable_bin}:{os.environ['PATH']}", "BASH_ENV": str(bash_env)}

        (tmp_path / "daemon.pid").write_text(f"{dpid}\n")
        r_uk_d = subprocess.run([str(REPO_ROOT / "run.sh"), "stop"],
                                cwd=str(REPO_ROOT), env=uk_env, capture_output=True, text=True, timeout=15)
        assert r_uk_d.returncode == 1
        assert "did not exit after SIGKILL" in r_uk_d.stderr
        assert (tmp_path / "daemon.pid").read_text().strip() == str(dpid)

        (tmp_path / "panel.pid").write_text(f"{ppid}\n")
        r_uk_p = subprocess.run([str(REPO_ROOT / "run.sh"), "panel-stop"],
                                cwd=str(REPO_ROOT), env=uk_env, capture_output=True, text=True, timeout=15)
        assert r_uk_p.returncode == 1
        assert "did not exit after SIGKILL" in r_uk_p.stderr
        assert (tmp_path / "panel.pid").read_text().strip() == str(ppid)
    finally:
        for proc_u in (u_daemon, u_panel):
            if proc_u.poll() is None:
                os.killpg(proc_u.pid, signal.SIGKILL)
                proc_u.wait()


def test_reopen_retains_discovered_agy_profile_for_legacy_entries_without_agy_dir(tmp_path, monkeypatch):
    real_home = tmp_path / "real"
    prof_home = real_home / ".local" / "share" / "agy-profiles" / "work"
    prof_agy = prof_home / ".gemini" / "antigravity-cli"
    (prof_agy / "conversations").mkdir(parents=True)
    (prof_agy / "conversations" / f"{UUID_1}.db").write_bytes(b"")
    proj = tmp_path / "proj"
    proj.mkdir()

    monkeypatch.setenv("AGY_PROFILE_REAL_HOME", str(real_home))
    monkeypatch.setattr(agents, "AGY_PROFILES", real_home / ".local" / "share" / "agy-profiles")
    monkeypatch.setattr(agents, "AGY_SUMMARIES", real_home / ".gemini" / "antigravity-cli" / "conversation_summaries.db")
    monkeypatch.setattr(agents, "AGY_BRAIN", real_home / ".gemini" / "antigravity-cli" / "brain")
    monkeypatch.setattr(reopen, "AGY_CONVERSATIONS", real_home / ".gemini" / "antigravity-cli" / "conversations")
    monkeypatch.setattr(reopen.commands, "load", lambda: {})
    monkeypatch.setattr(reopen, "bus_executable", lambda: None)

    legacy_entry = {"agent": "agy", "agent_session": UUID_1, "cwd": str(proj), "name": "work-task",
                    "window": "W1", "index": 0}
    found = reopen.missing([legacy_entry], live=set())
    assert len(found) == 1 and found[0]["agy_dir"] == str(prof_agy)

    # Both the enriched entry and an unenriched legacy reopen.json entry get HOME + AGY_PROFILE_REAL_HOME.
    for candidate in (found[0], legacy_entry):
        cmd_line = reopen.line(candidate)
        assert f"HOME={prof_home}" in cmd_line
        assert f"AGY_PROFILE_REAL_HOME={real_home}" in cmd_line
        assert f"agy --resume {UUID_1}" in cmd_line


def test_agy_uses_vim_does_not_leak_across_unrelated_profiles(tmp_path, monkeypatch):
    real_home = tmp_path / "real"
    default_agy = real_home / ".gemini" / "antigravity-cli"
    default_agy.mkdir(parents=True)
    # Default HOME uses non-Vim mode; active profile `work` has no settings.json; unrelated profile `vimuser` uses Vim!
    (default_agy / "settings.json").write_text(json.dumps({"editorMode": "default"}))
    work_agy = real_home / ".local" / "share" / "agy-profiles" / "work" / ".gemini" / "antigravity-cli"
    work_agy.mkdir(parents=True)
    vim_agy = real_home / ".local" / "share" / "agy-profiles" / "vimuser" / ".gemini" / "antigravity-cli"
    vim_agy.mkdir(parents=True)
    (vim_agy / "settings.json").write_text(json.dumps({"editorMode": "vim"}))

    monkeypatch.setattr(agents, "AGY_SUMMARIES", default_agy / "conversation_summaries.db")
    monkeypatch.setattr(agents, "AGY_PROFILES", real_home / ".local" / "share" / "agy-profiles")

    # Unrelated `vimuser` profile must NOT turn on Vim mode for default HOME or `work` profile!
    assert agents.agy_uses_vim() is False
    assert agents.agy_uses_vim([work_agy]) is False
    # Even if default HOME uses Vim, explicit `work` profile without Vim setting stays non-Vim!
    (default_agy / "settings.json").write_text(json.dumps({"editorMode": "vim"}))
    assert agents.agy_uses_vim() is True
    assert agents.agy_uses_vim([work_agy]) is False
    assert agents.agy_uses_vim([vim_agy]) is True


def test_concurrent_agy_bus_register_rejects_duplicate_and_uses_live_lock_profile(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon, "log", lambda *a, **k: None)
    monkeypatch.setattr(daemon, "notify", lambda *a, **k: None)

    vim_profile = tmp_path / "vim-prof" / ".gemini" / "antigravity-cli"
    vim_profile.mkdir(parents=True)
    (vim_profile / "settings.json").write_text(json.dumps({"editorMode": "vim"}))
    default_agy = tmp_path / "default" / ".gemini" / "antigravity-cli"
    default_agy.mkdir(parents=True)
    (default_agy / "settings.json").write_text(json.dumps({"editorMode": "default"}))
    monkeypatch.setattr(agents, "AGY_SUMMARIES", default_agy / "conversation_summaries.db")

    rec = {"agent": "agy", "agent_session": UUID_1, "cwd": "/tmp", "state": "idle"}
    monkeypatch.setattr(daemon.states, "read_state", lambda sid: rec if sid == "S2" else None)
    monkeypatch.setattr(bus, "register_session", lambda req, r: (False, "no_agy_token", "no token"))
    # Live agy process lock points to `vim_profile` even though `rec` lacked `agy_dir`.
    monkeypatch.setattr(daemon, "agy_process_info", lambda pid: (UUID_1, vim_profile))

    sent = []

    class FakeTerm:
        def exists(self, sid):
            return sid == "S2"

        async def get(self, sid, field):
            return {"process_title": "agy", "command_line": "agy", "job_pid": 4242}.get(field)

        async def send_text(self, sid, text, broadcast=False):
            sent.append(text)

    async def go():
        orig_sleep = asyncio.sleep
        monkeypatch.setattr(daemon.asyncio, "sleep", lambda _s: orig_sleep(0.02))
        req = {"action": "bus_lead", "session": "S2"}
        n1, n2 = [None], [None]
        r1, r2 = await asyncio.gather(
            daemon._exec_bus_register(FakeTerm(), "S2", req, rec, notice_ref=n1),
            daemon._exec_bus_register(FakeTerm(), "S2", req, rec, notice_ref=n2),
        )
        assert sorted([r1, r2]) == ["", "sent"]
        # Only ONE prompt (with Vim Escape + 'i' from live `vim_profile`) was typed!
        assert sent[0] == "\x1b" and sent[1] == "i" and sent[-1] == "\r" and len(sent) == 4
        failed_notice = n2[0] if r2 == "" else n1[0]
        assert failed_notice["ok"] is False and "already receiving" in failed_notice["text"]

    asyncio.run(go())


def test_restore_all_and_tab_order_handle_none_sanitized_timestamps(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon.states, "HOME", tmp_path)
    monkeypatch.setattr(daemon.states, "BURIED_FILE", tmp_path / "buried.json")
    monkeypatch.setattr(daemon, "log", lambda *a, **k: None)

    async def noop_wait(_s):
        return None

    restored = []

    async def spy_unbury(self, sid, info, keep_selection=True):
        restored.append(sid)
        return True

    monkeypatch.setattr(daemon, "wait_keyboard_quiet", noop_wait)
    monkeypatch.setattr(ITerm2Backend, "unbury", spy_unbury)

    # NaN ts gets sanitized to None in buried.json; restore_all and tab_order must not raise TypeError.
    daemon.save_buried({
        "S_nan": {"window": "w1", "index": 0, "ts": float("nan")},
        "S_new": {"window": "w1", "index": 1, "ts": 20.0},
        "S_old": {"window": "w1", "index": 0, "ts": 5.0},
    })
    on_disk = daemon.load_buried()
    assert on_disk["S_nan"]["ts"] is None
    orders = daemon.tab_order(["w1"], {}, on_disk)
    assert set(orders) == {"S_nan", "S_new", "S_old"}

    asyncio.run(daemon.restore_all(ITerm2Backend(None)))
    assert restored == ["S_new", "S_old", "S_nan"]
    assert daemon.load_buried() == {}
