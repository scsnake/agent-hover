import asyncio
import json

from agent_hover import daemon, marks, reopen, states
from agent_hover.backends import iterm2_backend
from agent_hover.backends.iterm2_backend import ITerm2Backend

A = "11111111-1111-4111-8111-111111111111"
B = "22222222-2222-4222-8222-222222222222"
C = "33333333-3333-4333-8333-333333333333"


def e(aid, window="W1", index=0, agent="claude", cwd="/tmp", **kw):
    return {"agent": agent, "agent_session": aid, "cwd": cwd, "name": aid[:4], "window": window, "index": index, **kw}


# --- what is saved ---------------------------------------------------------------------------

def test_entry_needs_a_resumable_agent_session():
    rec = {"agent": "claude", "agent_session": A, "cwd": "/x"}
    assert reopen.entry(rec, "n", "W", 2, pinned=True) == {
        "agent": "claude", "agent_session": A, "cwd": "/x", "name": "n", "window": "W", "index": 2, "pinned": True}
    assert reopen.entry({**rec, "agent": "agy"}, "n", "W", 0)["agent"] == "agy"
    assert reopen.entry({**rec, "agent": "agy", "agy_dir": "/alt/.gemini/antigravity-cli"}, "n", "W", 0)["agy_dir"] == "/alt/.gemini/antigravity-cli"
    assert reopen.entry({**rec, "agent": "vim"}, "n", "W", 0) is None  # unknown agent
    assert reopen.entry({**rec, "agent_session": None}, "n", "W", 0) is None  # seeded, no hook event yet
    assert reopen.entry(rec, "n", "W", 0, hidden="done")["hidden"] == "done"


def test_before_end_skips_the_restart_cascade():
    # The agents end one by one in the last seconds of a reboot: take the list from before.
    full, fewer = [e(A), e(B)], [e(B)]
    data = {"heartbeat": 1000.0, "history": [{"ts": 100.0, "sessions": full}, {"ts": 990.0, "sessions": fewer},
                                             {"ts": 995.0, "sessions": []}]}
    assert reopen.before_end(data) == (full, 1000.0)


def test_before_end_keeps_a_close_long_before_the_end():
    # A tab closed by hand 10 min before the daemon went away (no cascade seen): not reopened.
    data = {"heartbeat": 1000.0, "history": [{"ts": 100.0, "sessions": [e(A), e(B)]},
                                             {"ts": 400.0, "sessions": [e(B)]}]}
    assert reopen.before_end(data) == ([e(B)], 1000.0)


def test_before_end_short_run_and_empty():
    assert reopen.before_end({}) == ([], 0.0)
    data = {"heartbeat": 1000.0, "history": [{"ts": 980.0, "sessions": [e(A)]}, {"ts": 999.0, "sessions": []}]}
    assert reopen.before_end(data)[0] == [e(A)]  # the run was shorter than SETTLE_S: its first list


def test_recorder_saves_changes_and_heartbeat(tmp_path):
    path = tmp_path / "sessions.json"
    r = reopen.Recorder(path)
    assert r.prev == []
    r.update([e(A)], 1000.0)
    assert json.loads(path.read_text())["heartbeat"] == 1000.0
    r.update([e(A)], 1003.0)  # no change, heartbeat not due: not written
    assert json.loads(path.read_text())["heartbeat"] == 1000.0
    r.update([e(A)], 1000.0 + reopen.HEARTBEAT_S)
    assert json.loads(path.read_text())["heartbeat"] == 1000.0 + reopen.HEARTBEAT_S
    r.update([e(A), e(B)], 2000.0)
    r.update([e(B)], 2000.0 + reopen.HISTORY_S + 5)
    hist = json.loads(path.read_text())["history"]
    assert [h["ts"] for h in hist] == [2000.0, 2000.0 + reopen.HISTORY_S + 5]  # old changes pruned, last old kept
    # The next run reads the list from before its own writes. The last change came at the last
    # heartbeat (within SETTLE_S of the end): it counts as the restart, so A is in the list.
    assert reopen.Recorder(path).prev == [e(A), e(B)]


def test_missing_leaves_out_open_running_and_repeated_sessions(monkeypatch):
    prev = [e(A), e(B), e(B, window="W2"), e(C), {"agent": "claude", "agent_session": "x; rm -rf ~"}]
    out = reopen.missing(prev, {("claude", A)}, check=lambda x: x["agent_session"] != C)
    assert [x["agent_session"] for x in out] == [B]


def test_running_compares_the_saved_command_line(monkeypatch):
    saved = {A: {"agent": "claude", "pid": 42, "argv": ["claude", "--model", "opus"]}}
    monkeypatch.setattr(reopen.commands, "process_argv", lambda pid: ["claude", "--model", "opus"])
    assert reopen.running("claude", A, saved)
    monkeypatch.setattr(reopen.commands, "process_argv", lambda pid: ["vim"])  # the pid is reused after a reboot
    assert not reopen.running("claude", A, saved)
    assert not reopen.running("claude", B, saved)


def test_offer_merge_drop_expire(tmp_path):
    path = tmp_path / "reopen.json"
    o = reopen.Offer(path)
    assert o.merge([e(A), e(B)], 900.0, 1000.0) == [e(A), e(B)]
    assert o.merge([e(B, name="new"), e(C)], 950.0, 1100.0) == [e(C)]  # B is offered already
    assert reopen.Offer(path).panel()["sessions"][1]["name"] == B[:4]
    assert [x["agent_session"] for x in o.pick({C, A})] == [A, C]
    assert o.drop({("claude", A)}) and not o.drop({("claude", A)})
    o.expire(1100.0 + reopen.OFFER_DAYS * 86400 + 1)
    assert o.sessions == [] and not path.exists() and o.panel() is None


def test_groups_and_typed_line(monkeypatch):
    monkeypatch.setattr(reopen.commands, "load", lambda: {})
    g = reopen.groups([e(A, "W1", 3), e(B, "W2", 0), e(C, "W1", 1)])
    assert [[x["agent_session"] for x in grp] for grp in g] == [[C, A], [B]]
    assert reopen.line(e(A, cwd="/my app")) == f"cd '/my app' && claude --resume {A}\n"
    assert reopen.line(e(A, agent="codex", cwd="/x")) == f"cd /x && codex resume {A}\n"


def test_marks_put(tmp_path):
    m = marks.Marks(tmp_path / "hidden.json")
    m.put("T9", value="idle", agent="claude", agent_session=A)
    assert m["T9"] == "idle"
    assert json.loads((tmp_path / "hidden.json").read_text()) == [
        {"tab": "T9", "agent": "claude", "agent_session": A, "value": "idle"}]


# --- the reopen in iTerm2 --------------------------------------------------------------------

class FakeSession:
    n = 0

    def __init__(self, job="zsh", path=None):
        FakeSession.n += 1
        self.session_id = f"S{FakeSession.n}"
        self.vars = {"jobName": job, "path": path}
        self.typed, self.activated = [], False

    async def async_get_variable(self, name):
        return self.vars.get(name)

    async def async_send_text(self, text):
        self.typed.append(text)

    async def async_activate(self, select_tab=True, order_window_front=True):
        self.activated = True


class FakeTab:
    def __init__(self, session=None):
        self.current_session = session or FakeSession()
        self.all_sessions = [self.current_session]
        self.tab_id = self.current_session.session_id


class FakeWindow:
    n = 0

    def __init__(self, tabs=()):
        FakeWindow.n += 1
        self.window_id = f"W{FakeWindow.n}"
        self.tabs = list(tabs) or [FakeTab()]

    @property
    def current_tab(self):
        return self.tabs[0]

    async def async_create_tab(self):
        self.tabs.append(FakeTab())
        return self.tabs[-1]


class FakeApp:
    connection = None

    def __init__(self, wins):
        self.terminal_windows = wins
        self.current_terminal_window = wins[0] if wins else None

    async def async_activate(self, raise_all_windows=True, ignoring_other_apps=False):
        pass


def reopen_in(app, entries, monkeypatch, tmp_path, recs=None, focused=None):
    real_sleep = asyncio.sleep
    monkeypatch.setattr(daemon.asyncio, "sleep", lambda s: real_sleep(0))
    monkeypatch.setattr(reopen.commands, "load", lambda: {})

    async def new_window(conn):
        w = FakeWindow()
        app.terminal_windows.append(w)
        return w
    monkeypatch.setattr(iterm2_backend.iterm2.Window, "async_create", new_window)
    pins, hidden = marks.Marks(tmp_path / "pins.json"), marks.Marks(tmp_path / "hidden.json")
    done = asyncio.run(daemon.reopen_tabs(ITerm2Backend(app), entries, recs or {}, pins, hidden, focused))
    return done, pins, hidden


def test_reopen_keeps_windows_and_reuses_a_shell_in_the_folder(monkeypatch, tmp_path):
    one, two = tmp_path / "one", tmp_path / "two"
    one.mkdir()
    two.mkdir()
    restored = FakeSession(path=str(two))  # iTerm2 restored this tab with a new shell in "two"
    busy = FakeSession(job="node", path=str(one))  # a dev server: never used
    front = FakeWindow([FakeTab(busy), FakeTab(restored)])
    app = FakeApp([front])
    entries = [e(A, "old1", 0, cwd=str(one), pinned=True), e(B, "old1", 1, cwd=str(one), hidden="done"),
               e(C, "old2", 0, agent="codex", cwd=str(two))]
    done, pins, hidden = reopen_in(app, entries, monkeypatch, tmp_path)
    assert done == {("claude", A), ("claude", B), ("codex", C)}
    # Window old1 -> new tabs in the front window; old2 -> its folder's restored shell (front too).
    assert len(front.tabs) == 4 and len(app.terminal_windows) == 1
    a, b = front.tabs[2].current_session, front.tabs[3].current_session
    assert a.typed == [f"cd {one} && claude --resume {A}\n"]
    assert b.typed == [f"cd {one} && claude --resume {B}\n"]
    # The reused shell first drops any text typed but not run (Ctrl-C), so the command runs alone.
    assert restored.typed == [reopen.CANCEL_LINE, f"cd {two} && codex resume {C}\n"] and busy.typed == []
    assert a.typed[0] != reopen.CANCEL_LINE  # a new tab needs no Ctrl-C
    assert a.session_id in pins and b.session_id in hidden and hidden[b.session_id] == states.IDLE
    assert a.activated and not b.activated  # the first tab that is not hidden comes to the front


def test_reopen_second_window_is_new_and_bad_folder_is_skipped(monkeypatch, tmp_path):
    front = FakeWindow()
    focused = front.tabs[0].current_session
    focused.vars["path"] = str(tmp_path)  # the tab in use is never typed into
    app = FakeApp([front])
    entries = [e(A, "old1", cwd=str(tmp_path)), e(B, "old2", cwd=str(tmp_path)),
               e(C, "old3", cwd=str(tmp_path / "gone"))]
    done, _, _ = reopen_in(app, entries, monkeypatch, tmp_path, focused=focused.session_id)
    assert done == {("claude", A), ("claude", B), ("claude", C)}  # C: folder gone, dropped from the offer
    assert focused.typed == []
    assert len(app.terminal_windows) == 2 and len(front.tabs) == 2
    assert app.terminal_windows[1].tabs[0].current_session.typed == [f"cd {tmp_path} && claude --resume {B}\n"]


def test_dismiss_hides_the_line_and_keeps_the_sessions(monkeypatch, tmp_path):
    req_dir = tmp_path / "requests"
    req_dir.mkdir()
    monkeypatch.setattr(daemon, "REQUEST_DIR", req_dir)
    offer = reopen.Offer(tmp_path / "reopen.json")
    offer.merge([e(A), e(B)], 1.0, 2.0)
    (req_dir / "1.json").write_text(json.dumps({"action": "reopen_dismiss", "session": "", "sessions": [A, B]}))
    term = ITerm2Backend(FakeApp([]))
    asyncio.run(daemon.handle_requests(term, {}, {}, offer=offer))
    assert offer.panel() is None
    again = reopen.Offer(tmp_path / "reopen.json")  # also after a daemon restart
    assert again.panel() is None
    assert [x["agent_session"] for x in again.pick()] == [A, B]  # ./run.sh reopen --all
    # The next restart shows the line again, with only its new sessions.
    again.merge([e(A), e(C)], 3.0, 4.0)
    assert [x["agent_session"] for x in again.panel()["sessions"]] == [C]


def test_reopen_never_types_into_a_tab_with_no_current_session(monkeypatch, tmp_path):
    shell = FakeSession(path=str(tmp_path))
    front = FakeWindow([FakeTab(shell)])
    front.tabs[0].current_session = None  # iTerm2 could not tell
    reopen_in(FakeApp([front]), [e(A, "old1", cwd=str(tmp_path))], monkeypatch, tmp_path)
    assert shell.typed == [] and len(front.tabs) == 2  # a new tab instead


def test_reopen_never_types_into_a_tab_split_meanwhile(monkeypatch, tmp_path):
    one, two = tmp_path / "one", tmp_path / "two"
    one.mkdir()
    two.mkdir()

    def split(tab):
        if len(tab.all_sessions) == 1:
            tab.all_sessions.append(FakeSession())

    # While the daemon reads the first tab, the person splits the second one.
    first, second = FakeSession(path=str(one)), FakeSession(path=str(two))
    front = FakeWindow([FakeTab(first), FakeTab(second)])
    read = first.async_get_variable

    async def read_slowly(name):
        split(front.tabs[1])
        return await read(name)
    first.async_get_variable = read_slowly
    reopen_in(FakeApp([front]), [e(A, "old1", cwd=str(two))], monkeypatch, tmp_path)
    assert second.typed == [] and len(front.tabs) == 3
    # The same while the daemon opens a new tab for another session.
    shell = FakeSession(path=str(two))
    front = FakeWindow([FakeTab(shell)])
    create = front.async_create_tab

    async def create_slowly():
        split(front.tabs[0])
        return await create()
    front.async_create_tab = create_slowly
    reopen_in(FakeApp([front]), [e(A, "old1", 0, cwd=str(one)), e(B, "old1", 1, cwd=str(two))], monkeypatch, tmp_path)
    assert shell.typed == [] and len(front.tabs) == 3


def test_reopen_request_uses_only_the_offer(monkeypatch, tmp_path):
    folder = tmp_path / "f"
    folder.mkdir()
    offer = reopen.Offer(tmp_path / "reopen.json")
    offer.merge([e(A, cwd=str(folder)), e(B, cwd=str(folder))], 1.0, 2.0)
    req_dir = tmp_path / "requests"
    req_dir.mkdir()
    monkeypatch.setattr(daemon, "REQUEST_DIR", req_dir)
    # A request names session IDs only: an ID not offered, and any other field, do nothing.
    (req_dir / "1.json").write_text(json.dumps({"action": "reopen", "sessions": [A, C], "cwd": "/etc"}))
    app = FakeApp([FakeWindow()])
    real_sleep = asyncio.sleep
    monkeypatch.setattr(daemon.asyncio, "sleep", lambda s: real_sleep(0))
    monkeypatch.setattr(reopen.commands, "load", lambda: {})
    pins, hidden = marks.Marks(tmp_path / "pins.json"), marks.Marks(tmp_path / "hidden.json")
    app.buried_sessions = []
    asyncio.run(daemon.handle_requests(ITerm2Backend(app), {}, {}, hidden=hidden, pins=pins, offer=offer, recs={}))
    typed = [t.current_session.typed for t in app.terminal_windows[0].tabs]
    assert typed == [[], [f"cd {folder} && claude --resume {A}\n"]]
    assert [x["agent_session"] for x in offer.sessions] == [B]
    (req_dir / "2.json").write_text(json.dumps({"action": "reopen_discard"}))
    asyncio.run(daemon.handle_requests(ITerm2Backend(app), {}, {}, hidden=hidden, pins=pins, offer=offer, recs={}))
    assert offer.sessions == [] and not (tmp_path / "reopen.json").exists()


def test_reopen_prefers_the_old_tab_and_leaves_other_old_tabs(monkeypatch, tmp_path):
    # After a logout iTerm2 restores tabs with their old IDs. Two shells in one folder: each
    # session goes back to its own tab, not to the first shell in that folder.
    d = tmp_path / "scripts"
    d.mkdir()
    other, mine = FakeSession(path=str(d)), FakeSession(path=str(d))
    front = FakeWindow([FakeTab(other), FakeTab(mine)])
    app = FakeApp([front])
    entries = [e(A, "o1", 0, cwd=str(d), tab=mine.session_id), e(B, "o1", 1, cwd=str(d), tab="GONE")]
    reopen_in(app, entries, monkeypatch, tmp_path)
    assert mine.typed[-1] == f"cd {d} && claude --resume {A}\n"
    assert other.typed[-1] == f"cd {d} && claude --resume {B}\n"  # B's old tab is gone: folder match
    # A third session whose old tab still exists elsewhere does not take "mine" by folder.
    mine2, spare = FakeSession(path=str(d)), FakeSession(path=str(d))
    front2 = FakeWindow([FakeTab(spare), FakeTab(mine2)])
    app2 = FakeApp([front2])
    reopen_in(app2, [e(C, "o1", 0, cwd=str(d)), e(A, "o1", 1, cwd=str(d), tab=mine2.session_id)],
              monkeypatch, tmp_path)
    assert spare.typed[-1].endswith(f"--resume {C}\n") and mine2.typed[-1].endswith(f"--resume {A}\n")


def test_entry_saves_the_tab_id():
    rec = {"agent": "claude", "agent_session": A, "cwd": "/x"}
    assert reopen.entry(rec, "n", "W", 0, tab="T1")["tab"] == "T1"


def test_agy_reopen_resumable_and_bus_capture_prompt(monkeypatch, tmp_path):
    import sqlite3
    monkeypatch.setattr(reopen.commands, "load", lambda: {})
    monkeypatch.setattr(reopen, "bus_executable", lambda: "/usr/local/bin/bus")
    conv_dir = tmp_path / "conversations"
    conv_dir.mkdir()
    (conv_dir / f"{A}.db").write_bytes(b"")
    monkeypatch.setattr(reopen, "AGY_CONVERSATIONS", conv_dir)
    assert reopen.resumable("agy", A) is True
    assert reopen.resumable("agy", B) is False

    # Plain agy session: no -i prompt appended.
    assert reopen.line(e(A, agent="agy", cwd="/x")) == f"cd /x && agy --resume {A}\n"

    # Alternate-account agy session restores HOME and AGY_PROFILE_REAL_HOME before agy.
    import shlex
    alt_entry = e(A, agent="agy", cwd="/x", agy_dir="/tmp/alt acct/.gemini/antigravity-cli")
    real_q = shlex.quote(str(states.real_home()))
    assert reopen.line(alt_entry) == f"cd /x && HOME='/tmp/alt acct' AGY_PROFILE_REAL_HOME={real_q} agy --resume {A}\n"

    # Bus-joined agy node: skips -i when agent-bus supports daemon discovery (agent-bus >= 0.3.1),
    # injects -i for older agent-bus or when opted in via daemon.reopen_agy_bus_capture / bus_capture=True.
    bus_db = tmp_path / "bus.db"
    con = sqlite3.connect(bus_db)
    con.execute("CREATE TABLE nodes (name TEXT PRIMARY KEY, kind TEXT, native_id TEXT)")
    con.execute("INSERT INTO nodes VALUES ('boss', 'agy', ?)", (A,))
    con.commit()
    con.close()
    monkeypatch.setattr(reopen, "BUS_DB", bus_db)
    assert reopen.bus_agy_node(A) == "@boss"
    assert reopen.bus_agy_node(B) is None

    # Zero-capture agent-bus: plain resume command (no -i turn spent).
    monkeypatch.setattr(reopen, "bus_supports_daemon_discovery", lambda _exe=None: True)
    assert reopen.line(e(A, agent="agy", cwd="/x")) == f"cd /x && agy --resume {A}\n"

    # Explicit opt-in via config.json or bus_capture=True restores -i.
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"daemon": {"reopen_agy_bus_capture": True}}))
    monkeypatch.setattr(reopen.states, "CONFIG_FILE", cfg)
    opted_line = reopen.line(e(A, agent="agy", cwd="/x"))
    assert opted_line.startswith(f"cd /x && agy --resume {A} -i ") and "bus agy-capture" in opted_line
    cfg.write_text(json.dumps({"daemon": {}}))
    assert "bus agy-capture" in reopen.line(e(A, agent="agy", cwd="/x"), bus_capture=True)

    # Older agent-bus without daemon discovery still receives -i.
    monkeypatch.setattr(reopen, "bus_supports_daemon_discovery", lambda _exe=None: False)
    bus_line = reopen.line(e(A, agent="agy", cwd="/x"))
    assert bus_line.startswith(f"cd /x && agy --resume {A} -i ")
    assert "bus agy-capture" in bus_line
    assert reopen.line(e(B, agent="agy", cwd="/x")) == f"cd /x && agy --resume {B}\n"

    # Without the bus CLI installed, do not inject -i even if bus.db still exists.
    monkeypatch.setattr(reopen, "bus_executable", lambda: None)
    assert reopen.line(e(A, agent="agy", cwd="/x")) == f"cd /x && agy --resume {A}\n"


def test_bus_supports_daemon_discovery_checks_python_shebang(monkeypatch, tmp_path):
    import subprocess
    reopen._bus_discovery_cache.clear()
    # Missing file -> False
    assert reopen.bus_supports_daemon_discovery(str(tmp_path / "missing")) is False

    # Shell script (non-Python shebang) -> False without spawning subprocess.
    sh_bus = tmp_path / "sh_bus"
    sh_bus.write_text("#!/bin/sh\necho hi\n")
    calls = []
    monkeypatch.setattr(reopen.subprocess, "run", lambda cmd, **_kw: (calls.append(cmd), subprocess.CompletedProcess(cmd, 0))[1])
    assert reopen.bus_supports_daemon_discovery(str(sh_bus)) is False
    assert calls == []

    # Python shebang script -> probes once and caches by (resolved path, mtime_ns).
    py_bus = tmp_path / "py_bus"
    py_bus.write_text("#!/usr/bin/env python3\nfrom agent_bus.cli import main\n")
    assert reopen.bus_supports_daemon_discovery(str(py_bus)) is True
    assert reopen.bus_supports_daemon_discovery(str(py_bus)) is True
    assert len(calls) == 1
    assert calls[0][:2] == ["/usr/bin/env", "python3"] and "discover_daemon" in calls[0][-1]


def test_trigger_bus_recover_runs_only_when_bus_present(monkeypatch, tmp_path):
    called = []
    # No bus.db -> False
    assert reopen.trigger_bus_recover(bus_db=tmp_path / "missing.db", runner=lambda exe, d: called.append((exe, d))) is False
    assert called == []

    bus_db = tmp_path / "bus.db"
    bus_db.write_bytes(b"")
    monkeypatch.setattr(reopen, "bus_executable", lambda: "/usr/local/bin/bus")
    assert reopen.trigger_bus_recover(delay_s=2.0, bus_db=bus_db, runner=lambda exe, d: called.append((exe, d))) is True
    assert called == [("/usr/local/bin/bus", 2.0)]


def test_trigger_bus_recover_retries_while_needs_token_non_empty(monkeypatch, tmp_path):
    import subprocess
    import threading
    bus_db = tmp_path / "bus.db"
    bus_db.write_bytes(b"")
    monkeypatch.setattr(reopen, "bus_executable", lambda: "/usr/local/bin/bus")
    monkeypatch.setattr(reopen.time, "sleep", lambda _s: None)

    responses = [
        subprocess.CompletedProcess([], 0, stdout=json.dumps({"needs_token": [{"address": "@a"}]}), stderr=""),
        subprocess.CompletedProcess([], 0, stdout=json.dumps({"needs_token": []}), stderr=""),
        subprocess.CompletedProcess([], 0, stdout=json.dumps({"needs_token": []}), stderr=""),
    ]
    calls = []

    def fake_run(cmd, **_kw):
        calls.append(cmd)
        return responses[len(calls) - 1]

    monkeypatch.setattr(reopen.subprocess, "run", fake_run)
    threads = []
    orig_thread = threading.Thread

    def capture_thread(*args, **kwargs):
        t = orig_thread(*args, **kwargs)
        threads.append(t)
        return t

    monkeypatch.setattr(reopen.threading, "Thread", capture_thread)
    assert reopen.trigger_bus_recover(delays=(1.0, 2.0, 3.0), bus_db=bus_db) is True
    threads[0].join(timeout=2)
    assert len(calls) == 2
    assert calls[0] == ["/usr/local/bin/bus", "recover", "--apply", "--json"]


def test_reopen_tabs_reopens_agy_and_triggers_bus_recover(monkeypatch, tmp_path):
    folder = tmp_path / "proj"
    folder.mkdir()
    bus_db = tmp_path / "bus.db"
    bus_db.write_bytes(b"")
    monkeypatch.setattr(reopen, "BUS_DB", bus_db)
    scheduled = []
    monkeypatch.setattr(reopen, "trigger_bus_recover", lambda: (scheduled.append(True), True)[1])
    app = FakeApp([FakeWindow()])
    done, _, _ = reopen_in(app, [e(A, "old1", 0, agent="agy", cwd=str(folder))], monkeypatch, tmp_path)
    assert done == {("agy", A)}
    assert app.terminal_windows[0].tabs[1].current_session.typed == [f"cd {folder} && agy --resume {A}\n"]
    assert scheduled == [True]
