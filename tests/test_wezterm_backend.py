"""The WezTerm backend: on a fake `wezterm cli`, and on a real server with no window (if installed)."""
import asyncio
import inspect
import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

from agent_hover import daemon, states, wezterm_cli
from agent_hover.backends import base, wezterm_backend
from agent_hover.backends.iterm2_backend import ITerm2Backend
from agent_hover.backends.wezterm_backend import PARKED, WezTermBackend, WezTermError, foreground_job

PID = 700


def sid(pane_id):
    return wezterm_cli.make_sid(PID, pane_id)


class FakeWezTerm:
    """What `wezterm cli` does (tested on 20261121): a move makes a new tab at the right end of the
    window, a window with no tab closes, and the windows are listed in no fixed order."""

    def __init__(self, monkeypatch, windows, focused=0, workspace="default"):
        self.windows = {w: (ws, [list(t) for t in tabs]) for w, (ws, tabs) in windows.items()}  # tabs: [[pane, ...]]
        self.tab_ids, self.next = {}, 100
        self.focused, self.workspace, self.calls, self.fail = focused, workspace, [], set()
        self.move_takes_focus = False
        self.front, self.ps = True, {}
        monkeypatch.setattr(wezterm_cli, "run_cli", self.run)
        monkeypatch.setattr(wezterm_cli, "is_frontmost", lambda: self.front)
        monkeypatch.setattr(wezterm_cli, "activate_app", lambda: self.calls.append(("open",)) or True)
        self.ps_calls = 0
        monkeypatch.setattr(wezterm_backend, "processes_by_tty", self.processes)

    def processes(self):
        self.ps_calls += 1
        return self.ps

    def new_id(self):
        self.next += 1
        return self.next

    def listing(self):
        return [{"window_id": w, "tab_id": self.tab_ids.setdefault(id(tab), self.new_id()), "pane_id": p,
                 "workspace": ws, "title": f"title {p}", "tab_title": "", "cwd": f"file:///dir/{p}/",
                 "is_active": k == 0, "tty_name": f"/dev/ttys{p:03}"}
                for w, (ws, tabs) in reversed(self.windows.items()) for tab in tabs for k, p in enumerate(tab)]

    def take(self, pane):
        for w, (_, tabs) in list(self.windows.items()):
            for tab in tabs:
                if pane in tab:
                    tab.remove(pane)
                    self.windows[w] = (self.windows[w][0], [t for t in tabs if t])
                    if not self.windows[w][1]:
                        del self.windows[w]
                    return True
        return False

    def put(self, pane, o):
        if "--new-window" in o:
            w = self.new_id()
            self.windows[w] = (o["--workspace"], [[pane]])
        else:
            self.windows[int(o["--window-id"])][1].append([pane])

    async def run(self, *args, stdin_bytes=None, timeout=3.0, sock_info=None, require_socket=False):
        assert require_socket and sock_info == ("sock", PID)  # never another WezTerm
        cmd = args[0]
        if cmd not in ("list", "list-clients"):
            self.calls.append(args if stdin_bytes is None else (*args, stdin_bytes))
        if cmd in self.fail:
            return 1, ""
        o = {a: (args[i + 1] if i + 1 < len(args) else "") for i, a in enumerate(args) if a.startswith("--")}
        if "--window-id" in o and int(o["--window-id"]) not in self.windows:
            return 1, ""
        pane = int(o["--pane-id"]) if "--pane-id" in o else None
        if pane is not None and not any(pane in t for _, tabs in self.windows.values() for t in tabs):
            return 1, ""
        if cmd == "list":
            return 0, json.dumps(self.listing())
        if cmd == "list-clients":
            return 0, json.dumps([{"pid": PID, "workspace": self.workspace, "focused_pane_id": self.focused}])
        if cmd == "move-pane-to-new-tab":
            self.take(pane)
            self.put(pane, o)
            if self.move_takes_focus:
                self.focused = pane
        elif cmd == "spawn":
            pane = self.new_id()
            self.put(pane, o)
            return 0, f"{pane}\n"
        elif cmd == "activate-pane":
            self.focused = pane
        elif cmd == "kill-pane":
            self.take(pane)
        elif cmd == "get-text":
            return 0, "one  \n\ntwo\n"
        return 0, ""


async def ready(only=()):
    term = WezTermBackend("sock", PID, only)
    await term.refresh()
    await term.refresh_focus()
    return term


def tabs_of(term, window):
    return [p.sid for p in term.panes() if p.window_id == window]


def test_both_backends_have_the_whole_protocol():
    names = [n for n, f in vars(base.TerminalBackend).items() if inspect.isfunction(f) and not n.startswith("_")]
    assert len(names) > 15
    for cls in (ITerm2Backend, WezTermBackend):
        for n in names:
            want, have = getattr(base.TerminalBackend, n), getattr(cls, n)
            assert list(inspect.signature(have).parameters) == list(inspect.signature(want).parameters), (cls, n)
            assert inspect.iscoroutinefunction(have) == inspect.iscoroutinefunction(want), (cls, n)


def test_layout(monkeypatch):
    FakeWezTerm(monkeypatch, {0: ("default", [[1], [2, 3]]), 4: ("work", [[5]]), 6: (PARKED, [[7]])}, focused=2)

    async def go():
        term = await ready()
        assert term.window_ids() == ["0", "4"] and term.tab_counts() == {"0": 2, "4": 1}
        got = [(p.sid, p.window_id, p.tab_index, p.pane_index, p.pane_count, p.selected) for p in term.panes()]
        assert got == [(sid(1), "0", 0, 0, 1, False), (sid(2), "0", 1, 0, 2, True), (sid(3), "0", 1, 1, 2, True),
                       (sid(5), "4", 0, 0, 1, True)]
        assert term.buried() == [sid(7)] and term.exists(sid(7)) and sid(7) not in term.session_ids(managed=False)
        assert not term.exists("wz-699-1")  # the same pane number of an older WezTerm
        only = await ready({"4"})
        assert only.session_ids() == [sid(5)] and only.window_ids() == ["4"]
        assert only.session_ids(managed=False) == [sid(1), sid(2), sid(3), sid(5)]
    asyncio.run(go())


def test_selected_tab_is_remembered_and_unknown_protects_the_window(monkeypatch):
    wz = FakeWezTerm(monkeypatch, {0: ("default", [[1], [2]]), 4: ("default", [[5], [6]])}, focused=2)

    async def go():
        term = await ready()

        def selected():
            return [p.sid for p in term.panes() if p.selected]
        assert selected() == [sid(2), sid(5), sid(6)]  # window 4 had no focus yet: nothing there may park
        wz.focused = 6
        await term.refresh_focus()
        assert selected() == [sid(2), sid(6)]  # window 0 keeps its selected tab
        wz.take(2)
        await term.refresh()
        assert selected() == [sid(1), sid(6)]
        new = await term.create_tab("4")  # WezTerm may have selected it
        assert selected() == [sid(1), sid(5), sid(6), new]
    asyncio.run(go())


def test_bury_and_unbury(monkeypatch):
    wz = FakeWezTerm(monkeypatch, {0: ("default", [[1], [2], [3]]), 4: ("work", [[5], [8]])}, focused=1)

    async def go():
        term = await ready()
        await term.bury(sid(2))
        await term.bury(sid(5))
        assert term.buried() == [sid(2), sid(5)] and tabs_of(term, "0") == [sid(1), sid(3)]
        assert sum(ws == PARKED for ws, _ in wz.windows.values()) == 1  # one window for all
        n = len(wz.calls)
        await term.bury(sid(2))  # already there
        assert len(wz.calls) == n
        assert await term.unbury(sid(2), {"window": "0", "index": 1}) is True
        assert tabs_of(term, "0") == [sid(1), sid(3), sid(2)]
        assert await term.unbury(sid(2), {"window": "0"}) is False  # not buried
        assert await term.unbury(sid(5), {"window": "4"}) is True and tabs_of(term, "4") == [sid(8), sid(5)]
        assert term.buried() == [] and wz.focused == 1
        assert not any(c[0] in ("activate-pane", "open") for c in wz.calls)
    asyncio.run(go())


def test_unbury_when_the_old_window_is_gone(monkeypatch):
    wz = FakeWezTerm(monkeypatch, {0: ("default", [[1]]), 6: (PARKED, [[7], [8]])}, focused=1)

    async def go():
        term = await ready()
        await term.unbury(sid(7), {"window": "44"})
        assert tabs_of(term, "0") == [sid(1), sid(7)]  # the front window
        # A window ID that is now the parking window must not keep it hidden. No visible window: a new one.
        wz.take(1)
        wz.take(7)
        await term.unbury(sid(8), {"window": "6"})
        assert term.buried() == [] and wz.calls[-1][-3:] == ("--new-window", "--workspace", "default")
    asyncio.run(go())


def test_unbury_gives_the_focus_back_only_when_asked(monkeypatch):
    wz = FakeWezTerm(monkeypatch, {0: ("default", [[1]]), 6: (PARKED, [[7], [8]])}, focused=1)
    wz.move_takes_focus = True

    async def go():
        term = await ready()
        await term.unbury(sid(7), {"window": "0"})
        assert wz.focused == 1
        await term.unbury(sid(8), {"window": "0"}, keep_selection=False)
        assert wz.focused == 8 and ("open",) not in wz.calls
    asyncio.run(go())


def test_a_window_that_closes_during_the_move(monkeypatch):
    wz = FakeWezTerm(monkeypatch, {0: ("default", [[1], [2]]), 6: (PARKED, [[7]])}, focused=1)

    async def go():
        term = await ready()
        wz.take(7)  # the parking window closes after the refresh
        await term.bury(sid(2))
        assert term.buried() == [sid(2)]
    asyncio.run(go())


def test_errors_never_look_like_closed_tabs(monkeypatch):
    wz = FakeWezTerm(monkeypatch, {0: ("default", [[1], [2]])}, focused=1)

    async def go():
        term = await ready()
        for cmd, call in (("list", term.refresh), ("list-clients", term.refresh_focus)):
            wz.fail = {cmd}
            with pytest.raises(WezTermError):
                await call()
        assert term.exists(sid(1)) and term.session_ids() == [sid(1), sid(2)]
        wz.fail = {"list"}
        assert await term.alone(sid(1)) is False  # not known: no text goes there
        wz.fail = {"send-text", "kill-pane", "activate-pane", "move-pane-to-new-tab", "spawn", "get-text"}
        for call in (term.send_text(sid(1), "x"), term.close(sid(1)), term.activate(sid(1)), term.bury(sid(1)),
                     term.create_tab("0"), term.create_window(), term.screen(sid(1))):
            with pytest.raises(WezTermError):
                await call
        for call in (term.send_text("wz-699-1", "x"), term.get("wz-699-1", "title"), term.bury("wz-699-1")):
            with pytest.raises(LookupError):
                await call
    asyncio.run(go())


def test_one_session(monkeypatch, tmp_path):
    wz = FakeWezTerm(monkeypatch, {0: ("default", [[1], [2]])}, focused=1)
    monkeypatch.setattr(states, "HOME", tmp_path)
    P = wezterm_backend.Process
    wz.ps = {"ttys001": [P(10, 1, "Ss", "-zsh"), P(11, 10, "S+", "/x/bin/claude --model opus")]}

    async def go():
        term = await ready()
        assert [await term.get(sid(1), f) for f in base.FIELDS] == [
            11, "claude", "claude", "/x/bin/claude --model opus", "title 1", "/dir/1", "/dev/ttys001"]
        assert await term.get(sid(2), "job_pid") is None and wz.ps_calls == 1  # one ps per refresh
        await term.refresh()
        await term.get(sid(1), "job_pid")
        assert wz.ps_calls == 2
        assert await term.screen(sid(1)) == ["one", "", "two"]
        await term.send_text(sid(1), "a\n", broadcast=False)
        assert wz.calls[-1] == ("send-text", "--pane-id", "1", "--no-paste", b"a\n")  # never in argv
        await term.activate(sid(2))
        assert wz.focused == 2 and wz.calls[-1] == ("open",)
        await term.set_tag(sid(1), "box:a")
        assert await term.get_tag(sid(1)) == "box:a" and await term.get_tag(sid(2)) == ""
        await term.set_tag(sid(1), "")
        assert await term.get_tag(sid(1)) == ""
        assert await term.alone(sid(1))
        wz.windows[0][1][0].append(9)  # the person splits the tab: no refresh needed
        assert not await term.alone(sid(1))
        await term.close(sid(2))
        await term.refresh()
        assert not term.exists(sid(2))
    asyncio.run(go())


def test_new_tabs_open_where_the_person_is(monkeypatch):
    wz = FakeWezTerm(monkeypatch, {0: ("default", [[1]]), 4: ("work", [[5]]), 6: (PARKED, [[7]])}, focused=5, workspace="work")

    async def go():
        term = await ready()
        assert term.front_window() == "4"
        window, new = await term.create_window()
        assert wz.calls[-1] == ("spawn", "--new-window", "--workspace", "work") and tabs_of(term, window) == [new]
        wz.focused, wz.workspace = 7, PARKED  # the person looks at the parked tabs
        await term.refresh_focus()
        assert term.front_window() is None
        await term.create_window()
        assert wz.calls[-1][-1] == "default"
    asyncio.run(go())


def test_foreground_job():
    P = wezterm_backend.Process
    shell = P(10, 1, "Ss", "-zsh")
    helper = P(12, 1, "S", "-zsh")  # a prompt theme's worker

    def job(*procs):
        return getattr(foreground_job([shell, *procs, helper]), "pid", None)
    assert foreground_job([]) is None
    assert job() == 10
    assert foreground_job([P(10, 1, "Ss+", "-zsh"), helper]).name == "-zsh"
    # The agent, not its children; the outer agent, not the nested one.
    assert job(P(9, 20, "S+", "python3 mcp"), P(20, 10, "S+", "claude"), P(21, 20, "S+", "codex exec x")) == 20
    assert job(P(20, 10, "S+", "node /opt/bin/codex"), P(21, 20, "S+", "sleep 1")) == 20
    # An editor that the agent opened has the terminal, but the tab is still the agent's.
    assert job(P(20, 10, "S", "claude"), P(21, 20, "S+", "vim x")) == 20
    # In the background, or stopped with Ctrl-Z: the shell has the tab.
    assert job(P(20, 10, "S", "claude -p x"), P(21, 10, "S+", "vim x")) == 21
    assert foreground_job([P(10, 1, "Ss+", "-zsh"), P(20, 10, "T", "claude")]).pid == 10
    # A script: its command, so that the tab does not look like a plain shell.
    assert job(P(20, 10, "S+", "bash build.sh"), P(21, 20, "S+", "make")) == 21


def test_processes_by_tty(monkeypatch):
    out = "  10     1 Ss   ttys001  -zsh\n  11    10 Z+   ttys001  <defunct>\n  12    10 S+   ttys001  /a/claude --x  y\n   1     0 Ss   ??       /sbin/launchd\n"
    monkeypatch.setattr(wezterm_backend.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, out))
    assert [(p.pid, p.name) for p in wezterm_backend.processes_by_tty()["ttys001"]] == [(10, "-zsh"), (12, "claude")]
    monkeypatch.setattr(wezterm_backend.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 1, ""))
    with pytest.raises(WezTermError):  # else every agent would look gone
        wezterm_backend.processes_by_tty()


def test_daemon_bury_rules_on_wezterm(monkeypatch, tmp_path):
    """daemon.bury and restore_all with this backend: the focused, split and last tabs stay."""
    wz = FakeWezTerm(monkeypatch, {0: ("default", [[1], [2, 3], [4], [5]]), 8: ("default", [[9]])}, focused=1)
    monkeypatch.setattr(states, "HOME", tmp_path)
    monkeypatch.setattr(states, "BURIED_FILE", tmp_path / "buried.json")
    skipped = []
    monkeypatch.setattr(daemon, "log", lambda kind, **k: skipped.append(k["why"]) if kind == "skip_bury" else None)

    async def go():
        term, focus, ours = await ready(), daemon.Focus(), {}
        for n in (1, 2, 9):
            assert not await daemon.bury(term, sid(n), focus, ours, "test")
        assert skipped == ["focused", "split tab", "selected tab of its window"]
        assert await daemon.bury(term, sid(4), focus, ours, "test")
        assert ours[sid(4)]["window"] == "0" and term.buried() == [sid(4)]
        await daemon.restore_all(term)
        assert term.buried() == [] and daemon.load_buried() == {} and wz.focused == 1
    asyncio.run(go())


def mux_server():
    found = shutil.which("wezterm-mux-server") or "/Applications/WezTerm.app/Contents/MacOS/wezterm-mux-server"
    return found if os.access(found, os.X_OK) and wezterm_cli.wezterm_bin() else None


@pytest.mark.skipif(mux_server() is None, reason="WezTerm is not installed")
def test_on_a_real_server(monkeypatch):
    """A WezTerm server of its own (own socket and home): no window, and the person's WezTerm is not used."""
    home = Path(tempfile.mkdtemp(prefix="wzt", dir="/tmp"))  # a socket path must be short
    sock = home / "sock"
    (home / "c.lua").write_text(f'return {{ unix_domains = {{{{ name = "t", socket_path = "{sock}" }}}}, default_prog = {{"/bin/sh"}} }}')
    env = {k: v for k, v in os.environ.items() if not k.startswith("WEZTERM")}
    server = subprocess.Popen([mux_server(), "--config-file", str(home / "c.lua")], env={**env, "HOME": str(home)},
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    monkeypatch.setattr(wezterm_cli, "real_home", lambda env=None: home)

    async def until(check):
        end = time.monotonic() + 8
        while time.monotonic() < end:
            try:
                got = await check()
            except WezTermError:
                got = None
            if got:
                return got
            await asyncio.sleep(0.05)
        raise AssertionError("no answer in time")

    async def go():
        term = WezTermBackend(sock, server.pid)

        async def started():
            await term.refresh()
            return term.panes()
        first = (await until(started))[0]
        new = await term.create_tab(first.window_id)
        assert tabs_of(term, first.window_id) == [first.sid, new] and await term.alone(new)
        await term.send_text(new, "cd /usr/bin; echo a$((40+2))b\n")

        async def answered():
            return "a42b" in await term.screen(new)
        await until(answered)

        async def moved():
            await term.refresh()
            return await term.get(new, "cwd") == "/usr/bin"
        await until(moved)
        assert (await term.get(new, "job_name")).lstrip("-") in ("sh", "bash")
        await term.bury(new)
        assert term.buried() == [new] and tabs_of(term, first.window_id) == [first.sid]
        assert "a42b" in await term.screen(new)  # the peek of a hidden tab
        await term.send_text(new, "sleep 77\n")

        async def runs():
            await term.refresh()
            return await term.get(new, "command_line") == "sleep 77"
        await until(runs)
        assert await term.unbury(new, {"window": first.window_id})
        assert term.buried() == [] and tabs_of(term, first.window_id) == [first.sid, new]
        window, other = await term.create_window()
        assert window != first.window_id
        await term.bury(other)  # the only tab of its window: the window closes
        assert await term.unbury(other, {"window": window}) and term.exists(other)
        for s in (new, other):
            await term.close(s)

        async def closed():
            await term.refresh()
            return term.session_ids() == [first.sid]
        await until(closed)
    try:
        asyncio.run(go())
    finally:
        server.terminate()
        server.wait(5)
