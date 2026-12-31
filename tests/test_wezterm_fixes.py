"""Regressions in the WezTerm remote support: a pane that shows another host, the focus gap at each
check, the loop with no pause when no host is configured, and clicks while iTerm2 is closed."""
import asyncio
import json
import types

import pytest

from agent_hover import daemon, remote, wezterm_cli
from agent_hover.backends import iterm2_backend

TTY = "/dev/ttys018"
SID = "wz-65289-0"


@pytest.fixture
def wez(tmp_path, monkeypatch):
    """A frontmost WezTerm with one pane that runs ssh (pid 700), and a host "gpubox"."""
    monkeypatch.setattr(daemon.states, "HOME", tmp_path)
    monkeypatch.setattr(daemon, "log", lambda *a, **k: None)
    pane = wezterm_cli.WezPane(sid=SID, gui_pid=65289, pane_id=0, window_id=0, tab_id=0, workspace="default",
                               tty=TTY, cwd="", title="", is_active=True)

    async def snapshot(sock_info=None):
        return [pane], SID, "default", 65289

    monkeypatch.setattr(wezterm_cli, "real_home", lambda env=None: tmp_path)
    monkeypatch.setattr(wezterm_cli, "gui_socket_and_pid", lambda home=None: (tmp_path / "sock", 65289))
    monkeypatch.setattr(wezterm_cli, "pid_alive", lambda pid: pid == 65289)
    monkeypatch.setattr(wezterm_cli, "is_frontmost", lambda: True)
    monkeypatch.setattr(wezterm_cli, "snapshot", snapshot)
    monkeypatch.setattr(wezterm_cli, "tty_foreground_process", lambda tty: (700, "ssh"))
    monkeypatch.setattr(remote, "local_tty_commands", lambda ttys=None: {})
    (host,) = remote.load_hosts({"remote": {"hosts": [{"name": "gpubox", "connect": ["ssh", "gpubox"]}]}})
    host.online, host.ts = True, 1.0
    return host


def ssh_ends(monkeypatch, *ends):
    """The local ends of this Mac's ssh connections, as lsof prints them."""
    real = remote.subprocess.run

    def run(cmd, **kw):
        if cmd[0] != "lsof":
            return real(cmd, **kw)
        port = next(a for a in cmd if a.startswith("-iTCP:")).split(":")[1]
        return types.SimpleNamespace(stdout="".join(f"p1\nf3\nn{e}->10.0.0.1:22\n" for e in ends if e.endswith(f":{port}")))

    monkeypatch.setattr(remote.subprocess, "run", run)


def answer(clients, seen_ip):
    """Output of CLIENTS_SCRIPT: clients [(tmux session, ip, port, age)], and our address there."""
    lines = [f"{i}{remote.SEP}{c[0]}" for i, c in enumerate(clients, 10)]
    lines += [f"{remote.MARK} ssh"]
    lines += [f"{i} {c[3]} SSH_CONNECTION={c[1]} {c[2]} 10.0.0.1 22" for i, c in enumerate(clients, 10)]
    lines += [f"{remote.MARK} self", f"{seen_ip} 50000 10.0.0.1 22"]
    return 0, "\n".join(lines) + "\n"


def click(host, tabs, monkeypatch):
    """raise_remote on session "a": (panes activated, tabs opened)."""
    activated, opened = [], []

    async def activate(pane_id, **kw):
        activated.append(pane_id)
        return True

    async def spawn(**kw):
        opened.append(kw)
        return None

    monkeypatch.setattr(wezterm_cli, "activate_pane", activate)
    monkeypatch.setattr(wezterm_cli, "spawn_tab", spawn)
    monkeypatch.setattr(host, "select", lambda pane: True)
    asyncio.run(daemon.raise_remote(None, host, {"pane": "%4", "window": "1", "tmux_session": "a"}, tabs))
    return activated, len(opened)


def focus(host, tabs):
    return asyncio.run(daemon.wezterm_focus_tag([host], tabs, daemon.new_wz_focus_state(), 1000.0, background=False))


def test_pane_that_went_to_another_host_is_not_the_session(wez, monkeypatch):
    # The pane had session "a"; now it runs `ssh other`. "a" still has a client: a phone.
    monkeypatch.setattr(wez, "run", lambda script, timeout=10: answer([("a", "10.0.0.99", 40000, 9000)], "10.0.0.2"))
    ssh_ends(monkeypatch, "10.0.0.2:50000")  # the host sees our own query unchanged
    monkeypatch.setattr(remote, "local_ssh_ends", lambda ttys=None: {TTY: {("10.0.0.2", 61000): 5.0}})
    tabs = {SID: "gpubox:a"}
    assert focus(wez, tabs) == "" and tabs == {}
    tabs = {SID: "gpubox:a"}
    assert click(wez, tabs, monkeypatch) == ([], 1)  # opens a new tab, not the wrong pane


def test_unmatched_pane_stays_tagged_when_nothing_is_proven(wez, monkeypatch):
    ssh_ends(monkeypatch, "192.168.1.45:50000")
    monkeypatch.setattr(remote, "local_ssh_ends", lambda ttys=None: {TTY: {("192.168.1.45", 51234): 120.0}})
    # Behind NAT the host sees a public address, for its own query too.
    monkeypatch.setattr(wez, "run", lambda script, timeout=10: answer([("a", "203.0.113.8", 61992, 120)], "203.0.113.8"))
    tabs = {SID: "gpubox:a"}
    assert focus(wez, tabs) == "gpubox:a"
    assert click(wez, tabs, monkeypatch) == ([0], 0)
    # A custom "attach" can take another route than the query: no proof either.
    monkeypatch.setattr(wez, "run", lambda script, timeout=10: answer([("a", "10.0.0.99", 40000, 120)], "10.0.0.2"))
    ssh_ends(monkeypatch, "10.0.0.2:50000")
    monkeypatch.setattr(wez, "attach", "ssh -J jump -t gpubox tmux attach")
    assert click(wez, tabs, monkeypatch) == ([0], 0)


def test_session_whose_clients_all_run_in_other_tabs(wez):
    clients = [("a", "10.0.0.2", 55000, 120.0)]
    local = {TTY: {("10.0.0.2", 61000): 5.0}, "/dev/ttys002": {("10.0.0.2", 55000): 121.0}}
    assert remote.runs_elsewhere(wez, TTY, clients, set(), local, "a") is True
    assert remote.runs_elsewhere(wez, "/dev/ttys002", clients, set(), local, "a") is False
    assert remote.runs_elsewhere(wez, TTY, clients, {"a"}, local, "a") is False  # also a client we cannot identify


def test_tab_behind_a_port_forward_is_raised_not_duplicated(wez, monkeypatch):
    # `ssh -p 2222 localhost` forwards to the host's own sshd: the host sees 127.0.0.1, an address
    # of this Mac too, but with the port of the forwarder.
    monkeypatch.setattr(wez, "run", lambda script, timeout=10: answer([("a", "127.0.0.1", 40001, 100)], "127.0.0.1"))
    ssh_ends(monkeypatch, "127.0.0.1:61000", "127.0.0.1:61001")
    monkeypatch.setattr(remote, "local_ssh_ends", lambda ttys=None: {"/dev/ttys003": {("127.0.0.1", 61000): 100.0}})
    monkeypatch.setattr(wez, "select", lambda pane: True)
    wez.terminal = "iterm2"
    done, tab_vars = [], {"tty": "/dev/ttys003", "jobName": "ssh", iterm2_backend.TAG_VAR: "gpubox:a"}

    class Session:
        session_id = "IT-1"

        async def async_get_variable(self, name):
            return tab_vars.get(name)

        async def async_set_variable(self, name, value):
            done.append(("tag", value))

        async def async_activate(self, **kw):
            done.append("raised")

    class App:
        window = types.SimpleNamespace(window_id="W", tabs=[types.SimpleNamespace(sessions=[Session()])])
        terminal_windows, current_terminal_window = [window], window

        async def async_activate(self, **kw):
            pass

    term = iterm2_backend.ITerm2Backend(App())
    row = {"pane": "%4", "window": "1", "tmux_session": "a"}
    assert asyncio.run(daemon.raise_remote(term, wez, row, {})) is True
    assert done == ["raised"]  # the tag stays, and no new tab


def test_seen_end_must_be_an_end_of_a_local_ssh(monkeypatch):
    assert remote.parse_seen_end(answer([], "10.0.0.7")[1]) == ("10.0.0.7", 50000)
    assert remote.parse_seen_end(f"{remote.MARK} self\n\n") is None and remote.parse_seen_end("") is None
    ssh_ends(monkeypatch, "10.0.0.2:50000", "[fd00::2]:50001")
    assert remote.ssh_owns_end(("10.0.0.2", 50000)) and remote.ssh_owns_end(("fd00::2", 50001))
    assert not any(remote.ssh_owns_end(e) for e in (("10.0.0.3", 50000), ("10.0.0.2", 50002), None))


def ticks(host, n, on_tick=lambda i: None):
    async def main():
        tabs, state, out = {}, daemon.new_wz_focus_state(), []
        for i in range(n):
            on_tick(i)
            out.append(await daemon.wezterm_focus_tag([host], tabs, state, 1000.0 + i))
            await asyncio.gather(*list(state["tasks"]))
        return out
    return asyncio.run(main())


def test_focus_has_no_gap_while_the_tag_is_checked_again(wez, monkeypatch):
    monkeypatch.setattr(remote, "local_ssh_ends", lambda ttys=None: {TTY: {("10.0.0.2", 55000): 121.0}})
    clients = [[("a", "10.0.0.2", 55000, 120.0)]]
    asked = []
    monkeypatch.setattr(wez, "clients", lambda: (asked.append(1), clients[0])[1])
    assert ticks(wez, 60) == [""] + ["gpubox:a"] * 59  # only the first tick waits for a check
    assert len(asked) == 6  # each 10 s, not each tick

    def switch(i):  # `tmux switch-client -t b` at tick 12
        clients[0] = [("b" if i >= 12 else "a", "10.0.0.2", 55000, 120.0)]

    seen = ticks(wez, 30, switch)
    assert "" not in seen[1:] and seen[-1] == "gpubox:b"
    assert "gpubox:a" not in seen[12 + int(daemon.WZ_PROBE_S):]  # the old tag never lives longer than before


def test_failed_check_keeps_a_valid_tag_only_until_it_expires(wez, monkeypatch):
    monkeypatch.setattr(remote, "local_ssh_ends", lambda ttys=None: {TTY: {("127.0.0.1", 55000): 121.0}})
    up = [True]
    monkeypatch.setattr(wez, "run", lambda script, timeout=10: (
        answer([("a", "127.0.0.1", 55000, 120)], "127.0.0.1") if up[0] else (255, "")))
    seen = ticks(wez, 20, lambda i: up.__setitem__(0, i < 5))
    assert seen[1:15] == ["gpubox:a"] * 14 and seen[15:] == [""] * 5


class FakeHost:
    name, terminal = "gpubox", "auto"
    started = 0

    def start(self):
        FakeHost.started += 1

    def stop(self):
        pass

    def fresh_rows(self, now=None):
        return {}


def test_hosts_added_while_the_daemon_runs_are_loaded_after_iterm2_quits(monkeypatch):
    monkeypatch.setattr(FakeHost, "started", 0)
    config_hosts, calls = [], []
    monkeypatch.setattr(remote, "load_hosts", lambda config, log=None: list(config_hosts))
    monkeypatch.setattr(daemon, "log", lambda *a, **k: None)
    monkeypatch.setattr(daemon, "WATCH_S", 0)

    async def run_watched(conn, args, remote_rt=None):
        assert daemon._acquire_remote_hosts(remote_rt)[0] == []  # as run() does at its start
        config_hosts.append(FakeHost())  # the person edits config.json, then iTerm2 quits
        return daemon.LOST

    def with_iterm2(coro, retry=False):
        return asyncio.run(coro(None))

    async def remote_only(args, retry_after=0.0, remote_rt=None):
        calls.append([h.name for h in daemon._acquire_remote_hosts(remote_rt)[0]])
        return "stopped"

    monkeypatch.setattr(daemon, "run_watched", run_watched)
    monkeypatch.setattr(daemon.iterm2_backend, "run_until_complete", with_iterm2)
    monkeypatch.setattr(daemon, "iterm2_connectable", lambda: False)
    monkeypatch.setattr(daemon, "run_remote_only", remote_only)
    daemon.run_reconnecting(types.SimpleNamespace(apply=True))
    assert calls == [["gpubox"]] and FakeHost.started == 1


def test_no_hosts_result_never_loops_without_a_pause(monkeypatch):
    monkeypatch.setattr(remote, "load_hosts", lambda config, log=None: [FakeHost()])
    monkeypatch.setattr(daemon, "iterm2_connectable", lambda: False)
    monkeypatch.setattr(daemon, "try_run_iterm2_once", lambda *a, **k: pytest.fail("connected with no pause"))
    results, slept = iter(["no-hosts", "no-hosts", "stopped"]), []

    async def remote_only(args, **kw):
        return next(results)

    monkeypatch.setattr(daemon, "run_remote_only", remote_only)
    monkeypatch.setattr(daemon.time, "sleep", slept.append)
    daemon.run_reconnecting(types.SimpleNamespace(apply=True))
    assert slept == [daemon.WATCH_S] * 2


def test_click_while_iterm2_is_closed_tells_the_person(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon, "REQUEST_DIR", tmp_path)
    logged, notes, notice = [], [], [None]
    monkeypatch.setattr(daemon, "log", lambda kind, **kw: logged.append((kind, kw.get("action"))))
    monkeypatch.setattr(daemon, "notify", lambda title, text: notes.append(text))

    def send(**req):
        (tmp_path / "1.json").write_text(json.dumps(req))
        asyncio.run(daemon.handle_requests(None, {}, {}, pins=set(), bus_notice=notice))
        assert not list(tmp_path.glob("*.json"))

    send(action="peek", session="S")
    assert notes == [] and notice == [None]  # a hover is not a click
    send(action="resume", agent="claude")
    assert logged == [("request_dropped", "peek"), ("request_dropped", "resume")]
    assert len(notes) == 1 and "Open iTerm2" in notes[0]
    assert notice[0]["ok"] is False and notice[0]["text"] == notes[0]
