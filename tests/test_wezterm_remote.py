import asyncio
import json
import os
import plistlib
import time
import types

import pytest

from agent_hover import daemon, remote, wezterm_cli
from agent_hover.backends import iterm2_backend
from agent_hover.backends.iterm2_backend import ITerm2Backend


@pytest.fixture(autouse=True)
def hermetic_wezterm_home(tmp_path_factory, monkeypatch):
    """Isolate `wezterm_cli.real_home()` from the host Mac's live `~/.local/share/wezterm/`."""
    fake_home = tmp_path_factory.mktemp("wz-home")
    sock_dir = fake_home / ".local" / "share" / "wezterm"
    sock_dir.mkdir(parents=True)
    sock = sock_dir / "gui-sock-65289"
    sock.write_text("")
    os.symlink(str(sock), sock_dir / "default-org.wezfurlong.wezterm")
    monkeypatch.setattr(wezterm_cli, "real_home", lambda env=None: fake_home)
    return fake_home


def test_gui_socket_and_pid_resolves_symlink_and_dead_fallback(tmp_path, monkeypatch):
    sock_dir = tmp_path / ".local" / "share" / "wezterm"
    sock_dir.mkdir(parents=True)
    dead_sock = sock_dir / "gui-sock-11111"
    live_sock = sock_dir / "gui-sock-22222"
    dead_sock.write_text("")
    live_sock.write_text("")
    default_link = sock_dir / "default-org.wezfurlong.wezterm"
    os.symlink(str(live_sock), default_link)

    monkeypatch.setattr(wezterm_cli, "pid_alive", lambda pid: pid == 22222)
    assert wezterm_cli.gui_socket_and_pid(tmp_path) == (live_sock, 22222)

    # If the default symlink points to a dead PID after a crash, fall back to live gui-sock-*.
    default_link.unlink()
    os.symlink(str(dead_sock), default_link)
    assert wezterm_cli.gui_socket_and_pid(tmp_path) == (live_sock, 22222)

    # No live PID -> (None, None), zero subprocesses.
    monkeypatch.setattr(wezterm_cli, "pid_alive", lambda pid: False)
    assert wezterm_cli.gui_socket_and_pid(tmp_path) == (None, None)


def test_decode_cwd_and_parse_snapshot_and_unknown_focus(tmp_path, monkeypatch):
    assert wezterm_cli.decode_cwd("file:///Users/scsnake/") == "/Users/scsnake"
    assert wezterm_cli.decode_cwd("file://Mac/Users/scsnake/my%20proj/") == "/Users/scsnake/my proj"
    assert wezterm_cli.decode_cwd("file:///") == "/"
    assert wezterm_cli.decode_cwd("file:///C:/Users/me/work/") == "C:/Users/me/work"
    assert wezterm_cli.decode_cwd("/plain/path") == "/plain/path"

    panes_json = json.dumps([
        {
            "window_id": 0, "tab_id": 0, "pane_id": 0, "workspace": "default",
            "title": "gpubox ❐ a ● 1 data", "tab_title": "", "cwd": "file:///Users/scsnake/",
            "is_active": True, "tty_name": "/dev/ttys018",
        },
        {
            "window_id": 0, "tab_id": 1, "pane_id": 3, "workspace": "default",
            "title": "raw", "tab_title": "Custom Tab", "cwd": "file:///tmp/demo/",
            "is_active": True, "tty_name": "/dev/ttys019",
        },
    ])
    panes = wezterm_cli.parse_list_panes(panes_json, 65289)
    assert len(panes) == 2
    assert panes[0].sid == "wz-65289-0" and panes[0].tty == "/dev/ttys018"
    assert panes[0].title == "gpubox ❐ a ● 1 data" and panes[0].cwd == "/Users/scsnake"
    assert panes[1].sid == "wz-65289-3" and panes[1].title == "Custom Tab" and panes[1].cwd == "/tmp/demo"

    clients_json = json.dumps([
        {"pid": 99999, "workspace": "other", "focused_pane_id": 0, "idle_time": {"secs": 0, "nanos": 1}},
        {"pid": 65289, "workspace": "default", "focused_pane_id": 3, "idle_time": {"secs": 5, "nanos": 0}},
    ])
    assert wezterm_cli.parse_focused_client(clients_json, 65289) == ("wz-65289-3", "default")

    # P2 #7 regression: when list-clients fails or omits focused_pane_id, snapshot() must NOT guess panes[0].
    async def fake_run_cli(*args, **kw):
        if args[0] == "list":
            return 0, panes_json
        return 1, ""

    monkeypatch.setattr(wezterm_cli, "run_cli", fake_run_cli)
    got_panes, focused_sid, ws, gpid = asyncio.run(wezterm_cli.snapshot(sock_info=(tmp_path / "sock", 65289)))
    assert len(got_panes) == 2 and focused_sid is None and ws == "default" and gpid == 65289


def test_tty_foreground_process_and_job(monkeypatch):
    outputs = {
        "ttys018": "65290 Ss   -zsh\n65388 Z    <defunct>\n73745 S+   /usr/bin/ssh\n",
        "ttys019": "65300 Ss+  -zsh\n",
    }

    def fake_run(cmd, **kw):
        tty = cmd[cmd.index("-t") + 1]
        return types.SimpleNamespace(stdout=outputs.get(tty, ""))

    monkeypatch.setattr(wezterm_cli.subprocess, "run", fake_run)
    assert wezterm_cli.tty_foreground_process("/dev/ttys018") == (73745, "ssh")
    assert wezterm_cli.tty_foreground_job("/dev/ttys018") == "ssh"
    assert wezterm_cli.tty_foreground_process("/dev/ttys019") == (65300, "-zsh")
    assert wezterm_cli.tty_foreground_job("../bad") == ""


def test_remote_tabs_persistence_and_prune_dead_pid(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon.states, "HOME", tmp_path)
    monkeypatch.setattr(wezterm_cli, "pid_alive", lambda pid: pid == 65289)
    tabs = {"wz-65289-0": "gpubox:a", "wz-11111-2": "gpubox:old", "ITERM-UUID": "gpubox:b"}
    wezterm_cli.save_remote_tabs(tabs)
    loaded = wezterm_cli.load_remote_tabs()
    # Only wz-* entries are written to remote-tabs.json; iTerm2 uses user.remoteTmux.
    assert loaded == {"wz-65289-0": "gpubox:a", "wz-11111-2": "gpubox:old"}
    # Even with an empty live snapshot (WezTerm quit), dead gui_pid entries are pruned.
    assert wezterm_cli.prune_remote_tabs(tabs, set()) is True
    assert tabs == {"wz-65289-0": "gpubox:a", "ITERM-UUID": "gpubox:b"}
    assert wezterm_cli.load_remote_tabs() == {"wz-65289-0": "gpubox:a"}


def test_remote_host_terminal_config():
    hosts = remote.load_hosts({
        "remote": {
            "terminal": "wezterm",
            "hosts": [
                {"name": "gpubox", "connect": ["ssh", "gpubox"]},
                {"name": "macmini", "connect": ["ssh", "macmini"], "terminal": "iterm2"},
                {"name": "box3", "connect": ["ssh", "box3"], "terminal": "bogus"},
            ],
        }
    })
    assert [(h.name, h.terminal) for h in hosts] == [
        ("gpubox", "wezterm"),
        ("macmini", "iterm2"),
        ("box3", "wezterm"),
    ]


class FakeITermSession:
    def __init__(self, sid="IT-1", tty="/dev/ttys003", job="ssh"):
        self.session_id = sid
        self.tty = tty
        self.job = job
        self.vars = {}
        self.sent = []
        self.activated = False

    async def async_get_variable(self, name):
        if name == "tty":
            return self.tty
        if name == "jobName":
            return self.job
        return self.vars.get(name)

    async def async_set_variable(self, name, val):
        self.vars[name] = val

    async def async_send_text(self, text):
        self.sent.append(text)

    async def async_activate(self, **kw):
        self.activated = True


class FakeITermWindow:
    window_id = "W"

    def __init__(self, sessions=()):
        self.tabs = [types.SimpleNamespace(sessions=list(sessions))] if sessions else []
        self.created = []

    async def async_create_tab(self):
        s = FakeITermSession(sid=f"IT-NEW-{len(self.created) + 1}", job="-zsh")
        self.created.append(s)
        return types.SimpleNamespace(current_session=s)


class FakeITermApp:
    def __init__(self, sessions=()):
        self.win = FakeITermWindow(sessions)
        self.terminal_windows = [self.win]
        self.current_terminal_window = self.win
        self.buried_sessions = []
        self.activated = False

    async def async_activate(self, **kw):
        self.activated = True


def _make_wz_pane(pane_id=0, tty="/dev/ttys018", win_id=0):
    return wezterm_cli.WezPane(
        sid=f"wz-65289-{pane_id}", gui_pid=65289, pane_id=pane_id, window_id=win_id, tab_id=pane_id,
        workspace="default", tty=tty, cwd="/Users/scsnake", title="gpubox", is_active=True,
    )


def test_raise_remote_selects_existing_wezterm_ssh_tab_and_respects_preference(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon.states, "HOME", tmp_path)
    monkeypatch.setattr(daemon, "log", lambda *a, **k: None)
    (host,) = remote.load_hosts({"remote": {"hosts": [{"name": "gpubox", "connect": ["ssh", "gpubox"]}]}})

    selected, activated = [], []
    # P2 #4 regression: BOTH iTerm2 (/dev/ttys003) and WezTerm (/dev/ttys018) attach to tmux session "a".
    monkeypatch.setattr(host, "clients", lambda: [
        ("a", "10.0.0.1", 51000, 120.0),
        ("a", "10.0.0.2", 55000, 120.0),
    ])
    monkeypatch.setattr(host, "select", lambda pane: selected.append(pane))
    monkeypatch.setattr(remote, "local_ssh_ends", lambda ttys=None: {
        "/dev/ttys003": {("10.0.0.1", 51000): 120.0},
        "/dev/ttys018": {("10.0.0.2", 55000): 120.0},
    })

    wp = _make_wz_pane(0, "/dev/ttys018")
    it_sess = FakeITermSession("IT-1", "/dev/ttys003", "ssh")

    async def fake_snapshot(sock_info=None):
        return [wp], wp.sid, "default", 65289

    async def fake_activate(pane_id, sock_info=None, **kw):
        activated.append(pane_id)
        return True

    monkeypatch.setattr(wezterm_cli, "snapshot", fake_snapshot)
    monkeypatch.setattr(wezterm_cli, "tty_foreground_job", lambda tty: "ssh")
    monkeypatch.setattr(wezterm_cli, "activate_pane", fake_activate)
    monkeypatch.setattr(wezterm_cli, "pid_alive", lambda pid: pid == 65289)

    app = FakeITermApp([it_sess])
    remote_tabs = {}
    # Default "auto" prefers WezTerm when attached.
    ok = asyncio.run(daemon.raise_remote(ITerm2Backend(app), host, {"pane": "%4", "window": "3", "tmux_session": "a"}, remote_tabs))
    assert ok is True and selected == ["%4"] and activated == [0] and not it_sess.activated

    # Explicit "iterm2" preference selects the attached iTerm2 tab even when WezTerm is also attached.
    host.terminal = "iterm2"
    activated.clear()
    ok2 = asyncio.run(daemon.raise_remote(ITerm2Backend(app), host, {"pane": "%4", "window": "3", "tmux_session": "a"}, remote_tabs))
    assert ok2 is True and it_sess.activated is True and activated == []


def test_raise_remote_reattaches_spawns_and_ignores_stale_quit_wezterm_tags(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon.states, "HOME", tmp_path)
    monkeypatch.setattr(daemon, "log", lambda *a, **k: None)
    (host,) = remote.load_hosts({"remote": {"hosts": [{"name": "gpubox", "connect": ["ssh", "gpubox"]}]}})

    sent, activated, spawned_calls = [], [], []
    wp = _make_wz_pane(0, "/dev/ttys018", win_id=7)
    snap_panes = [wp]

    async def fake_snapshot(sock_info=None):
        return list(snap_panes), (wp.sid if snap_panes else None), "default", (65289 if snap_panes else None)

    async def fake_send_text(pane_id, text, paste=False, sock_info=None, **kw):
        sent.append((pane_id, text, paste))
        return True

    async def fake_activate(pane_id, sock_info=None, **kw):
        activated.append(pane_id)
        return True

    async def fake_spawn(window_id=None, workspace=None, cwd=None, launch_if_closed=True, sock_info=None):
        spawned_calls.append((window_id, workspace))
        return ("wz-65289-5", 5)

    async def fast_sleep(_s):
        return None

    monkeypatch.setattr(wezterm_cli, "snapshot", fake_snapshot)
    monkeypatch.setattr(wezterm_cli, "send_text", fake_send_text)
    monkeypatch.setattr(wezterm_cli, "activate_pane", fake_activate)
    monkeypatch.setattr(wezterm_cli, "spawn_tab", fake_spawn)
    monkeypatch.setattr(wezterm_cli, "pid_alive", lambda pid: bool(snap_panes) and pid == 65289)
    monkeypatch.setattr(daemon.asyncio, "sleep", fast_sleep)

    # 1) SSH dropped back to -zsh on tagged wz-65289-0: re-attach in place.
    monkeypatch.setattr(host, "clients", list)
    monkeypatch.setattr(wezterm_cli, "tty_foreground_job", lambda tty: "-zsh")
    remote_tabs = {"wz-65289-0": "gpubox:a"}
    assert asyncio.run(daemon.raise_remote(ITerm2Backend(FakeITermApp()), host, {"pane": "%4", "window": "3", "tmux_session": "a"}, remote_tabs)) is True
    assert len(sent) == 1 and sent[0][0] == 0 and "tmux attach -t %4" in sent[0][1] and sent[0][2] is False
    assert activated == [0]

    # 2) Session "a" is attached in WezTerm; clicking unattached session "b" in "auto" mode spawns in WezTerm window 7.
    sent.clear()
    activated.clear()
    monkeypatch.setattr(host, "clients", lambda: [("a", "10.0.0.2", 55000, 120.0)])
    monkeypatch.setattr(remote, "local_ssh_ends", lambda ttys=None: {"/dev/ttys018": {("10.0.0.2", 55000): 121.0}})
    monkeypatch.setattr(wezterm_cli, "tty_foreground_job", lambda tty: "ssh")
    assert asyncio.run(daemon.raise_remote(ITerm2Backend(FakeITermApp()), host, {"pane": "%9", "window": "1", "tmux_session": "b"}, remote_tabs)) is True
    assert spawned_calls == [(7, "default")]
    assert remote_tabs["wz-65289-5"] == "gpubox:b"

    # 3) P2 #5 regression: user quits WezTerm (empty snapshot). Stale wz-* tags must NOT relaunch WezTerm in "auto" mode.
    snap_panes.clear()
    spawned_calls.clear()
    monkeypatch.setattr(host, "clients", list)
    app = FakeITermApp()
    assert asyncio.run(daemon.raise_remote(ITerm2Backend(app), host, {"pane": "%9", "window": "1", "tmux_session": "b"}, remote_tabs)) is True
    assert spawned_calls == []
    assert len(app.win.created) == 1  # opened in iTerm2 instead of relaunching quit WezTerm
    assert not any(k.startswith("wz-") for k in remote_tabs)


def test_raise_remote_propagates_wezterm_cli_failure_without_marking_seen(tmp_path, monkeypatch):
    # P2 #6 regression: send_text failure rolls back new tag and handle_requests does not set last_focus.
    monkeypatch.setattr(daemon.states, "HOME", tmp_path)
    monkeypatch.setattr(daemon, "REQUEST_DIR", tmp_path / "requests")
    monkeypatch.setattr(daemon, "PINS_FILE", tmp_path / "pins.json")
    monkeypatch.setattr(daemon, "log", lambda *a, **k: None)

    (host,) = remote.load_hosts({"remote": {"terminal": "wezterm", "hosts": [{"name": "gpubox", "connect": ["ssh", "gpubox"]}]}})
    host.rows = {"tmux-1-4": {"key": "tmux-1-4", "pane": "%4", "tmux_session": "a", "window": "1"}}
    host.ts, host.online = time.time(), True
    monkeypatch.setattr(host, "clients", list)

    async def fake_snapshot(sock_info=None):
        return [], None, "default", 65289

    async def fake_spawn(**kw):
        return ("wz-65289-8", 8)

    async def fail_send_text(*a, **kw):
        return False

    async def fast_sleep(_s):
        return None

    monkeypatch.setattr(wezterm_cli, "snapshot", fake_snapshot)
    monkeypatch.setattr(wezterm_cli, "spawn_tab", fake_spawn)
    monkeypatch.setattr(wezterm_cli, "send_text", fail_send_text)
    monkeypatch.setattr(wezterm_cli, "pid_alive", lambda pid: pid == 65289)
    monkeypatch.setattr(daemon.asyncio, "sleep", fast_sleep)

    (tmp_path / "requests").mkdir()
    (tmp_path / "requests" / "r.json").write_text(json.dumps({"action": "raise", "session": "gpubox:tmux-1-4"}))
    remote_tabs, last_focus = {}, {}
    asyncio.run(daemon.handle_requests(None, {}, last_focus, hosts=[host], remote_tabs=remote_tabs))

    assert remote_tabs == {}
    assert wezterm_cli.load_remote_tabs() == {}
    assert "gpubox:tmux-1-4" not in last_focus


def test_wezterm_focus_tag_background_probe_and_pid_revalidation(tmp_path, monkeypatch):
    # P1 #2 and P2 #3 regressions: background probe does not block tick; changed ssh PID or vim revalidates/drops tag.
    monkeypatch.setattr(daemon.states, "HOME", tmp_path)
    monkeypatch.setattr(daemon, "log", lambda *a, **k: None)
    (host,) = remote.load_hosts({"remote": {"hosts": [{"name": "gpubox", "connect": ["ssh", "gpubox"]}]}})
    host.online, host.ts = True, 1000.0

    wp = _make_wz_pane(0, "/dev/ttys018")
    monkeypatch.setattr(wezterm_cli, "gui_socket_and_pid", lambda home=None: (tmp_path / "sock", 65289))
    monkeypatch.setattr(wezterm_cli, "is_frontmost", lambda: True)
    monkeypatch.setattr(wezterm_cli, "pid_alive", lambda pid: pid == 65289)

    async def fake_snapshot(sock_info=None):
        return [wp], wp.sid, "default", 65289

    monkeypatch.setattr(wezterm_cli, "snapshot", fake_snapshot)
    fg = [(700, "ssh")]
    monkeypatch.setattr(wezterm_cli, "tty_foreground_process", lambda tty: fg[0])
    clients_data = [[("a", "10.0.0.2", 55000, 120.0)]]
    monkeypatch.setattr(host, "clients", lambda: clients_data[0])
    monkeypatch.setattr(remote, "local_ssh_ends", lambda ttys=None: {"/dev/ttys018": {("10.0.0.2", 55000): 121.0}})

    async def scenario():
        remote_tabs = {}
        wz_state = daemon.new_wz_focus_state()
        # Tick 1: returns "" immediately while scheduling the background SSH probe.
        first = await daemon.wezterm_focus_tag([host], remote_tabs, wz_state, 1000.0, background=True)
        assert first == ""
        assert len(wz_state["tasks"]) == 1
        await asyncio.gather(*list(wz_state["tasks"]))

        # Tick 2: same ssh PID (700) is now verified -> returns "gpubox:a" with zero tasks spawned.
        second = await daemon.wezterm_focus_tag([host], remote_tabs, wz_state, 1001.0, background=True)
        assert second == "gpubox:a" and len(wz_state["tasks"]) == 0

        # User exits ssh and opens local vim (pid 750) in the same pane -> must return "", not stale "gpubox:a".
        fg[0] = (750, "vim")
        assert await daemon.wezterm_focus_tag([host], remote_tabs, wz_state, 1002.0, background=True) == ""

        # User runs a new ssh (pid 800) to a DIFFERENT untracked machine -> re-probes and clears stale "gpubox:a" tag!
        fg[0] = (800, "ssh")
        clients_data[0] = []
        assert await daemon.wezterm_focus_tag([host], remote_tabs, wz_state, 1003.0, background=True) == ""
        await asyncio.gather(*list(wz_state["tasks"]))
        assert "wz-65289-0" not in remote_tabs
        assert wezterm_cli.load_remote_tabs() == {}

    asyncio.run(scenario())


def test_run_remote_only_and_reconnecting_fallback_when_iterm_api_off(tmp_path, monkeypatch):
    # P1 #1 regression: iTerm2 with API disabled or failed connect stays in run_remote_only without hanging.
    pref_dir = tmp_path / "Library" / "Preferences"
    pref_dir.mkdir(parents=True)
    plist_file = pref_dir / "com.googlecode.iterm2.plist"
    plist_file.write_bytes(plistlib.dumps({"EnableAPIServer": False}))
    assert daemon.iterm2_api_enabled(tmp_path) is False

    plist_file.write_bytes(plistlib.dumps({"EnableAPIServer": True}))
    assert daemon.iterm2_api_enabled(tmp_path) is False  # socket still absent
    sock_dir = tmp_path / "Library" / "Application Support" / "iTerm2" / "private"
    sock_dir.mkdir(parents=True)
    (sock_dir / "socket").write_text("")
    assert daemon.iterm2_api_enabled(tmp_path) is True

    monkeypatch.setattr(daemon, "log", lambda *a, **k: None)
    ok, res = daemon.try_run_iterm2_once(
        types.SimpleNamespace(apply=True),
        runner=lambda _coro: (_ for _ in ()).throw(ConnectionRefusedError("API off")),
    )
    assert (ok, res) == (False, None)

    monkeypatch.setattr(daemon.states, "HOME", tmp_path)
    monkeypatch.setattr(daemon, "PANEL_FILE", tmp_path / "panel.json")
    monkeypatch.setattr(daemon, "REQUEST_DIR", tmp_path / "requests")
    monkeypatch.setattr(daemon, "PINS_FILE", tmp_path / "pins.json")
    monkeypatch.setattr(daemon, "TICK_S", 0.05)

    class FakeHost:
        name = "gpubox"
        terminal = "wezterm"
        trusted = has_bus = False

        def start(self):
            self.started = True

        def stop(self):
            self.stopped = True

        def fresh_nodes(self, now=None):
            return []

        def fresh_rows(self, now=None):
            return {"tmux-1-4": {"key": "tmux-1-4", "pane": "%4", "tmux_session": "a", "window": "1",
                                 "name": "ddpm", "agent": "codex", "state": "working", "cwd": "/data/ddpm",
                                 "since": 100.0, "active": True}}

    fake_host = FakeHost()
    monkeypatch.setattr(remote, "load_hosts", lambda cfg, log=None: [fake_host])
    monkeypatch.setattr(wezterm_cli, "gui_socket_and_pid", lambda home=None: (None, None))

    checks = iter([False, True])
    res2 = asyncio.run(daemon.run_remote_only(types.SimpleNamespace(apply=True), check_iterm=lambda: next(checks)))
    assert res2 == "iterm2-ready"
    assert fake_host.started and fake_host.stopped
    snap = json.loads((tmp_path / "panel.json").read_text())
    assert [r["session"] for r in snap["rows"]] == ["gpubox:tmux-1-4"]


def test_pass2_shared_controlmaster_and_stale_vim_tag_and_socket_binding(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon.states, "HOME", tmp_path)
    monkeypatch.setattr(daemon, "log", lambda *a, **k: None)
    sock_dir = tmp_path / ".local" / "share" / "wezterm"
    sock_dir.mkdir(parents=True)
    sock_65289 = sock_dir / "gui-sock-65289"
    sock_77777 = sock_dir / "gui-sock-77777"
    sock_65289.write_text("")
    sock_77777.write_text("")

    alive_pids = {65289, 77777}
    monkeypatch.setattr(wezterm_cli, "pid_alive", lambda pid: pid in alive_pids)
    assert wezterm_cli.socket_for_sid("wz-65289-0", tmp_path) == (sock_65289, 65289)
    alive_pids.discard(65289)
    # Even though 77777 is alive, socket_for_sid("wz-65289-0") returns None so commands never hit 77777!
    assert wezterm_cli.socket_for_sid("wz-65289-0", tmp_path) is None
    alive_pids.add(65289)

    # Pass-2 P1 #1: iTerm2 (/dev/ttys003, age=60s) and WezTerm (/dev/ttys018, age=5000s, plain ssh shell)
    # share one ControlMaster ("10.0.0.2", 55000), while only iTerm2 runs tmux client "a" (age=61s).
    (host,) = remote.load_hosts({"remote": {"hosts": [{"name": "gpubox", "connect": ["ssh", "gpubox"]}]}})
    shared_end = ("10.0.0.2", 55000)
    monkeypatch.setattr(host, "clients", lambda: [("a", *shared_end, 61.0)])
    monkeypatch.setattr(remote, "local_ssh_ends", lambda ttys=None: {
        "/dev/ttys003": {shared_end: 60.0},
        "/dev/ttys018": {shared_end: 5000.0},
    })
    wp = _make_wz_pane(0, "/dev/ttys018", win_id=2)
    it_sess = FakeITermSession("IT-1", "/dev/ttys003", "ssh")
    hit, host_in_wz, _, _ = asyncio.run(daemon._attached_remote_target(ITerm2Backend(FakeITermApp([it_sess])), host, "a", [wp]))
    assert hit == ("iterm2", "IT-1") and host_in_wz is False

    # Pass-2 P1 #2: unattached tagged WezTerm pane now runs `vim` (not a shell): raise_remote drops stale tag
    # and spawns a new tab instead of calling host.select on the vim pane!
    monkeypatch.setattr(host, "clients", list)
    selected, bound_socks = [], []
    monkeypatch.setattr(host, "select", lambda pane: selected.append(pane))
    monkeypatch.setattr(wezterm_cli, "gui_socket_and_pid", lambda home=None: (sock_65289, 65289))

    async def fake_snapshot(sock_info=None):
        return [wp], wp.sid, "default", 65289

    async def fake_spawn(window_id=None, workspace=None, cwd=None, launch_if_closed=True, sock_info=None):
        bound_socks.append(("spawn", sock_info))
        return ("wz-65289-9", 9)

    async def fake_send(pane_id, text, paste=False, sock_info=None, **kw):
        bound_socks.append(("send", pane_id, sock_info))
        return True

    async def fake_act(pane_id, sock_info=None, **kw):
        bound_socks.append(("act", pane_id, sock_info))
        return True

    async def fast_sleep(_s):
        return None

    monkeypatch.setattr(wezterm_cli, "snapshot", fake_snapshot)
    monkeypatch.setattr(wezterm_cli, "tty_foreground_job", lambda tty: "vim")
    monkeypatch.setattr(wezterm_cli, "spawn_tab", fake_spawn)
    monkeypatch.setattr(wezterm_cli, "send_text", fake_send)
    monkeypatch.setattr(wezterm_cli, "activate_pane", fake_act)
    monkeypatch.setattr(daemon.asyncio, "sleep", fast_sleep)

    host.terminal = "wezterm"
    remote_tabs = {"wz-65289-0": "gpubox:a"}
    ok = asyncio.run(daemon.raise_remote(None, host, {"pane": "%4", "window": "1", "tmux_session": "a"}, remote_tabs))
    assert ok is True and selected == []
    assert "wz-65289-0" not in remote_tabs and remote_tabs == {"wz-65289-9": "gpubox:a"}
    assert bound_socks == [
        ("spawn", (sock_65289, 65289)),
        ("send", 9, (sock_65289, 65289)),
        ("act", 9, (sock_65289, 65289)),
    ]


def test_pass2_same_ssh_pid_expiry_and_remote_runtime_handoff(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon.states, "HOME", tmp_path)
    monkeypatch.setattr(daemon, "PANEL_FILE", tmp_path / "panel.json")
    monkeypatch.setattr(daemon, "REQUEST_DIR", tmp_path / "requests")
    monkeypatch.setattr(daemon, "PINS_FILE", tmp_path / "pins.json")
    monkeypatch.setattr(daemon, "TICK_S", 0.05)
    monkeypatch.setattr(daemon, "log", lambda *a, **k: None)

    (host,) = remote.load_hosts({"remote": {"hosts": [{"name": "gpubox", "connect": ["ssh", "gpubox"]}]}})
    host.online, host.ts = True, 1000.0
    wp = _make_wz_pane(0, "/dev/ttys018")
    monkeypatch.setattr(wezterm_cli, "gui_socket_and_pid", lambda home=None: (tmp_path / "sock", 65289))
    monkeypatch.setattr(wezterm_cli, "is_frontmost", lambda: True)
    monkeypatch.setattr(wezterm_cli, "pid_alive", lambda pid: pid == 65289)

    async def fake_snapshot(sock_info=None):
        return [wp], wp.sid, "default", 65289

    monkeypatch.setattr(wezterm_cli, "snapshot", fake_snapshot)
    monkeypatch.setattr(wezterm_cli, "tty_foreground_process", lambda tty: (700, "ssh"))
    current_session = ["a"]
    monkeypatch.setattr(host, "clients", lambda: [(current_session[0], "10.0.0.2", 55000, 120.0)] if current_session[0] else [])
    monkeypatch.setattr(remote, "local_ssh_ends", lambda ttys=None: {"/dev/ttys018": {("10.0.0.2", 55000): 121.0}})

    # Pass-2 P2 #3: same ssh PID (700) switches tmux client from "a" to "b", then detaches ("") after WZ_PROBE_S.
    remote_tabs = {}
    wz_state = daemon.new_wz_focus_state()
    monkeypatch.setattr(daemon.time, "time", lambda: 1000.0)
    assert asyncio.run(daemon.wezterm_focus_tag([host], remote_tabs, wz_state, 1000.0, background=False)) == "gpubox:a"
    current_session[0] = "b"
    # Before WZ_PROBE_S (15s), cached tag returns without probing; after 15s, re-probe updates to "gpubox:b"!
    assert asyncio.run(daemon.wezterm_focus_tag([host], remote_tabs, wz_state, 1005.0, background=False)) == "gpubox:a"
    monkeypatch.setattr(daemon.time, "time", lambda: 1020.0)
    assert asyncio.run(daemon.wezterm_focus_tag([host], remote_tabs, wz_state, 1020.0, background=False)) == "gpubox:b"
    # User detaches tmux (`Ctrl-b d`): same ssh PID, no tmux client -> cleared after WZ_PROBE_S!
    current_session[0] = ""
    monkeypatch.setattr(daemon.time, "time", lambda: 1040.0)
    assert asyncio.run(daemon.wezterm_focus_tag([host], remote_tabs, wz_state, 1040.0, background=False)) == ""
    assert "wz-65289-0" not in remote_tabs

    # Pass-2 P2 #5: remote_rt preserves limit_reset_notify deduplication across run_remote_only restarts.
    sent_notes = []
    monkeypatch.setattr(daemon, "notify", lambda title, text: sent_notes.append(text))
    monkeypatch.setattr(daemon.time, "time", lambda: 2000.0)

    class ResetHost:
        name = "gpubox"
        terminal = "wezterm"
        trusted = has_bus = False

        def start(self):
            pass

        def stop(self):
            pass

        def fresh_nodes(self, now=None):
            return []

        def fresh_rows(self, now=None):
            return {"tmux-1-4": {"key": "tmux-1-4", "pane": "%4", "tmux_session": "a", "window": "1",
                                 "name": "ddpm", "agent": "codex", "state": "waiting", "cwd": "/data/ddpm",
                                 "since": 1900.0, "resets_at": 1990.0, "active": False}}

    monkeypatch.setattr(remote, "load_hosts", lambda cfg, log=None: [ResetHost()])
    monkeypatch.setattr(wezterm_cli, "gui_socket_and_pid", lambda home=None: (None, None))
    rt = daemon.new_remote_runtime()
    c1 = iter([False, True])
    c2 = iter([False, True])
    asyncio.run(daemon.run_remote_only(types.SimpleNamespace(apply=True), check_iterm=lambda: next(c1), remote_rt=rt))
    asyncio.run(daemon.run_remote_only(types.SimpleNamespace(apply=True), check_iterm=lambda: next(c2), remote_rt=rt))
    assert len(sent_notes) == 1  # notified only once across two run_remote_only runs!


def test_pass3_missing_socket_custom_transports_bg_expiry_and_select_status(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon.states, "HOME", tmp_path)
    monkeypatch.setattr(daemon, "REQUEST_DIR", tmp_path / "requests")
    monkeypatch.setattr(daemon, "PINS_FILE", tmp_path / "pins.json")
    monkeypatch.setattr(daemon, "log", lambda *a, **k: None)

    async def fast_sleep(_s):
        return None

    monkeypatch.setattr(daemon.asyncio, "sleep", fast_sleep)

    # 1) Pass-3 P1 #1: WezTerm starts on demand (sock_info initially None), then exits during 0.5s startup sleep.
    # socket_for_sid returns None -> raise_remote aborts with False and NEVER calls send_text with sock_info=None!
    (host,) = remote.load_hosts({"remote": {"terminal": "wezterm", "hosts": [{"name": "gpubox", "connect": ["ssh", "gpubox"]}]}})
    monkeypatch.setattr(host, "clients", list)
    monkeypatch.setattr(wezterm_cli, "gui_socket_and_pid", lambda home=None: (None, None))

    async def empty_snap(sock_info=None):
        return [], None, "default", None

    async def spawn_ephemeral(**kw):
        return ("wz-88888-0", 0)  # GUI 88888 dies before send_text

    send_called = []

    async def spy_send(*a, **kw):
        send_called.append((a, kw))
        return True

    monkeypatch.setattr(wezterm_cli, "snapshot", empty_snap)
    monkeypatch.setattr(wezterm_cli, "spawn_tab", spawn_ephemeral)
    monkeypatch.setattr(wezterm_cli, "socket_for_sid", lambda sid, home=None: None)
    monkeypatch.setattr(wezterm_cli, "send_text", spy_send)
    remote_tabs = {}
    assert asyncio.run(daemon.raise_remote(None, host, {"pane": "%4", "window": "1", "tmux_session": "a"}, remote_tabs)) is False
    assert send_called == [] and remote_tabs == {}

    # 2) Pass-3 P2 #2 & #4: Custom transport (`mosh` -> `mosh-client`, or ProxyCommand `ssh` with tty not in local)
    # preserves tagged tab and calls `host.select()`, and fails if `host.select()` returns False!
    (mosh_host,) = remote.load_hosts({
        "remote": {"hosts": [{"name": "moshbox", "connect": ["ssh", "moshbox"],
                              "attach": "mosh moshbox -- tmux attach -t {pane}"}]},
    })
    # Real mosh client on moshbox: listed by `tmux list-clients` without SSH_CONNECTION (`unidentified == {"a"}`).
    monkeypatch.setattr(mosh_host, "run", lambda script, timeout=10: (0, f"77|~|a\n{remote.MARK} ssh\n"))
    monkeypatch.setattr(remote, "local_ssh_ends", lambda ttys=None: {})
    it_mosh = FakeITermSession("IT-MOSH", "/dev/ttys004", "mosh-client")
    it_mosh.vars[iterm2_backend.TAG_VAR] = "moshbox:a"
    app_mosh = FakeITermApp([it_mosh])

    select_ok = [False]
    selected_panes = []

    def fake_select(pane):
        selected_panes.append(pane)
        return select_ok[0]

    monkeypatch.setattr(mosh_host, "select", fake_select)
    mosh_Host_row = {"pane": "%7", "window": "2", "tmux_session": "a"}
    mosh_host.rows = {"tmux-1-7": {"key": "tmux-1-7", **mosh_Host_row}}
    mosh_host.ts, mosh_host.online = time.time(), True

    # First click: host.select fails (returns False) -> raise_remote returns False and handle_requests skips last_focus!
    (tmp_path / "requests").mkdir()
    (tmp_path / "requests" / "1.json").write_text(json.dumps({"action": "raise", "session": "moshbox:tmux-1-7"}))
    last_focus, rt_map = {}, {}
    asyncio.run(daemon.handle_requests(ITerm2Backend(app_mosh), {}, last_focus, hosts=[mosh_host], remote_tabs=rt_map))
    assert selected_panes == ["%7"]
    assert "moshbox:tmux-1-7" not in last_focus
    assert it_mosh.vars[iterm2_backend.TAG_VAR] == "moshbox:a"  # tag preserved!
    assert app_mosh.win.created == []  # did NOT spawn duplicate tab!

    # Second click: host.select succeeds (returns True) -> reuses existing mosh tab and updates last_focus!
    select_ok[0] = True
    (tmp_path / "requests" / "2.json").write_text(json.dumps({"action": "raise", "session": "moshbox:tmux-1-7"}))
    asyncio.run(daemon.handle_requests(ITerm2Backend(app_mosh), {}, last_focus, hosts=[mosh_host], remote_tabs=rt_map))
    assert selected_panes == ["%7", "%7"] and it_mosh.activated is True
    assert "moshbox:tmux-1-7" in last_focus and app_mosh.win.created == []

    # 3) Pass-3 P2 #3: With background=True, an expired verified SSH PID must return "" (not the old tag)
    # while background revalidation runs, so switching tmux sessions never clears the old session's unseen dot!
    wp = _make_wz_pane(0, "/dev/ttys018")
    monkeypatch.setattr(wezterm_cli, "gui_socket_and_pid", lambda home=None: (tmp_path / "sock", 65289))
    monkeypatch.setattr(wezterm_cli, "is_frontmost", lambda: True)
    monkeypatch.setattr(wezterm_cli, "pid_alive", lambda pid: pid == 65289)
    monkeypatch.setattr(wezterm_cli, "tty_foreground_process", lambda tty: (700, "ssh"))

    async def snap_one(sock_info=None):
        return [wp], wp.sid, "default", 65289

    monkeypatch.setattr(wezterm_cli, "snapshot", snap_one)
    cur_sess = ["a"]
    monkeypatch.setattr(host, "clients", lambda: [(cur_sess[0], "10.0.0.2", 55000, 120.0)])
    monkeypatch.setattr(remote, "local_ssh_ends", lambda ttys=None: {"/dev/ttys018": {("10.0.0.2", 55000): 121.0}})
    host.online, host.ts = True, 1000.0

    async def bg_expiry_scenario():
        rtabs = {}
        wzs = daemon.new_wz_focus_state()
        assert await daemon.wezterm_focus_tag([host], rtabs, wzs, 1000.0, background=True) == ""
        await asyncio.gather(*list(wzs["tasks"]))
        assert await daemon.wezterm_focus_tag([host], rtabs, wzs, 1005.0, background=True) == "gpubox:a"

        # User ran `tmux switch-client -t b`; after WZ_PROBE_S (15s), background=True tick MUST return "" (not "gpubox:a")!
        cur_sess[0] = "b"
        during_refresh = await daemon.wezterm_focus_tag([host], rtabs, wzs, 1020.0, background=True)
        assert during_refresh == ""
        await asyncio.gather(*list(wzs["tasks"]))
        assert await daemon.wezterm_focus_tag([host], rtabs, wzs, 1021.0, background=True) == "gpubox:b"

    asyncio.run(bg_expiry_scenario())


def test_pass4_nat_preservation_mosh_focus_shared_scanners_and_startup_pane(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon.states, "HOME", tmp_path)
    monkeypatch.setattr(daemon, "PANEL_FILE", tmp_path / "panel.json")
    monkeypatch.setattr(daemon, "REQUEST_DIR", tmp_path / "requests")
    monkeypatch.setattr(daemon, "PINS_FILE", tmp_path / "pins.json")
    monkeypatch.setattr(daemon, "TICK_S", 0.05)
    monkeypatch.setattr(daemon, "log", lambda *a, **k: None)

    # 1) Pass-4 P1 #1: Behind NAT, local_ssh_ends sees private 192.168.1.45:51234 while remote sees public 203.0.113.8:61992.
    # Because session "a" IS attached on cloudgpu, both raise_remote and wezterm_focus_tag preserve "cloudgpu:a"!
    (nat_host,) = remote.load_hosts({"remote": {"terminal": "wezterm",
                                                "hosts": [{"name": "cloudgpu", "connect": ["ssh", "cloudgpu"]}]}})
    nat_host.online, nat_host.ts = True, 1000.0
    nat_clients = [[("a", "203.0.113.8", 61992, 120.0)]]
    monkeypatch.setattr(nat_host, "clients", lambda: nat_clients[0])
    monkeypatch.setattr(remote, "local_ssh_ends", lambda ttys=None: {"/dev/ttys018": {("192.168.1.45", 51234): 120.0}})

    wp = _make_wz_pane(0, "/dev/ttys018")
    selected, activated, spawned = [], [], []
    monkeypatch.setattr(nat_host, "select", lambda pane: (selected.append(pane) or True))
    monkeypatch.setattr(wezterm_cli, "is_frontmost", lambda: True)
    monkeypatch.setattr(wezterm_cli, "pid_alive", lambda pid: pid == 65289)
    monkeypatch.setattr(wezterm_cli, "tty_foreground_process", lambda tty: (700, "ssh"))
    monkeypatch.setattr(wezterm_cli, "tty_foreground_job", lambda tty: "ssh")

    async def snap_nat(sock_info=None):
        return [wp], wp.sid, "default", 65289

    async def act_nat(pane_id, sock_info=None, **kw):
        activated.append(pane_id)
        return True

    async def spawn_nat(**kw):
        spawned.append(kw)
        return ("wz-65289-7", 7)

    orig_spawn_tab = wezterm_cli.spawn_tab
    monkeypatch.setattr(wezterm_cli, "snapshot", snap_nat)
    monkeypatch.setattr(wezterm_cli, "activate_pane", act_nat)
    monkeypatch.setattr(wezterm_cli, "spawn_tab", spawn_nat)

    remote_tabs = {"wz-65289-0": "cloudgpu:a"}
    ok = asyncio.run(daemon.raise_remote(None, nat_host, {"pane": "%4", "window": "2", "tmux_session": "a"}, remote_tabs))
    assert ok is True and selected == ["%4"] and activated == [0] and spawned == []
    assert remote_tabs == {"wz-65289-0": "cloudgpu:a"}

    wzs = daemon.new_wz_focus_state()
    assert asyncio.run(daemon.wezterm_focus_tag([nat_host], remote_tabs, wzs, 1000.0, background=False)) == "cloudgpu:a"
    # Once session "a" has ZERO attached clients on cloudgpu (detached), stale tag IS dropped!
    nat_clients[0] = []
    assert asyncio.run(daemon.wezterm_focus_tag([nat_host], remote_tabs, wzs, 1020.0, background=False)) == ""
    assert "wz-65289-0" not in remote_tabs

    # 2) Pass-4 P2 #3: Host with ssh connect + mosh attach (`mosh-client` fg job) reports focus in wezterm_focus_tag.
    (mosh_host,) = remote.load_hosts({
        "remote": {"hosts": [{"name": "moshbox", "connect": ["ssh", "moshbox"],
                              "attach": "mosh moshbox -- tmux attach -t {pane}"}]},
    })
    monkeypatch.setattr(wezterm_cli, "tty_foreground_process", lambda tty: (901, "mosh-client"))
    mosh_tabs = {"wz-65289-0": "moshbox:a"}
    assert asyncio.run(daemon.wezterm_focus_tag([mosh_host], mosh_tabs, daemon.new_wz_focus_state(), 2000.0)) == "moshbox:a"

    # 3) Pass-4 P2 #2: shared_hosts=True keeps Host scanner threads alive across run_remote_only restarts.
    class SharedHost:
        name = "gpubox"
        terminal = "wezterm"
        starts = 0
        stops = 0

        def start(self):
            SharedHost.starts += 1

        def stop(self):
            SharedHost.stops += 1

        def fresh_nodes(self, now=None):
            return []

        def fresh_rows(self, now=None):
            return {}

    monkeypatch.setattr(remote, "load_hosts", lambda cfg, log=None: [SharedHost()])
    monkeypatch.setattr(wezterm_cli, "gui_socket_and_pid", lambda home=None: (None, None))
    rt = daemon.new_remote_runtime(shared_hosts=True)
    c1, c2 = iter([False, True]), iter([False, True])
    asyncio.run(daemon.run_remote_only(types.SimpleNamespace(apply=True), check_iterm=lambda: next(c1), remote_rt=rt))
    asyncio.run(daemon.run_remote_only(types.SimpleNamespace(apply=True), check_iterm=lambda: next(c2), remote_rt=rt))
    assert SharedHost.starts == 1 and SharedHost.stops == 0
    daemon.stop_remote_runtime(rt)
    assert SharedHost.stops == 1

    # 4) Pass-4 P2 #4: Freshly launched WezTerm startup pane with empty/unknown foreground job ("") is NOT reused;
    # spawn_tab spawns a dedicated new tab instead.
    sock_calls = [0]

    def appear_on_second_poll(home=None):
        sock_calls[0] += 1
        return (None, None) if sock_calls[0] == 1 else (tmp_path / "sock", 65289)

    spawn_cli_calls = []

    async def fake_run_cli(*args, **kw):
        spawn_cli_calls.append(args)
        return 0, "2\n"

    async def fast_sleep(_s):
        return None

    monkeypatch.setattr(wezterm_cli, "gui_socket_and_pid", appear_on_second_poll)
    monkeypatch.setattr(wezterm_cli, "activate_app", lambda: True)
    monkeypatch.setattr(wezterm_cli, "tty_foreground_job", lambda tty: "")
    monkeypatch.setattr(wezterm_cli, "run_cli", fake_run_cli)
    monkeypatch.setattr(wezterm_cli.asyncio, "sleep", fast_sleep)
    res = asyncio.run(orig_spawn_tab(launch_if_closed=True))
    assert res == ("wz-65289-2", 2)
    assert spawn_cli_calls == [("spawn", "--window-id", "0")]
