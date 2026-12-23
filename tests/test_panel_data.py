import json

from agent_hover import daemon
from agent_hover.backends.iterm2_backend import ITerm2Backend


def test_clean_name_drops_status_glyphs():
    assert daemon.clean_name("✳ Docs site") == "Docs site"
    assert daemon.clean_name("◑ Agent-board fork vs rewrite") == "Agent-board fork vs rewrite"
    assert daemon.clean_name("⠂ 測試專案 feasibility") == "測試專案 feasibility"
    assert daemon.clean_name("(ssh) host") == "(ssh) host"
    assert daemon.clean_name(None) == ""


def test_panel_rows_follow_the_tab_bar(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon, "PANEL_FILE", tmp_path / "panel.json")
    monkeypatch.setattr(daemon.states, "HOME", tmp_path)
    # Window w1: tabs a, b, c (b2 was buried at index 1, before b; b1 at index 1 earlier still).
    # Window w2: split tab with panes x, y. Remote rows after all local tabs, then rows with no place.
    orders = daemon.tab_order(["w1", "w2"],
                              {"a": ("w1", 0, 0), "b": ("w1", 1, 0), "c": ("w1", 2, 0),
                               "y": ("w2", 0, 1), "x": ("w2", 0, 0)},
                              {"b2": {"window": "w1", "index": 1, "ts": 20.0},
                               "b1": {"window": "w1", "index": 1, "ts": 10.0},
                               "gone": {"window": "w9", "index": 0, "ts": 5.0},
                               "a": {"window": "w1", "index": 0}})  # unburied by hand: its real place wins
    far = daemon.remote_order(0, {"tmux-1-10": {"tmux_session": "a", "window": "10", "pane": "%3"},
                                  "tmux-1-2": {"tmux_session": "a", "window": "2", "pane": "%7"},
                                  "tmux-2-0": {"tmux_session": "b", "window": "0", "pane": "%1"}})
    rows = [{"session": s, "name": s, "state": "idle", "since": 1, "buried": s.startswith("b"),
             "order": orders.get(s) or [daemon.LOCAL_END, 0, 0]}  # as the daemon sends it
            for s in ["c", "y", "b2", "gone", "a", "x", "b1", "b", "none"]]
    rows += [{"session": f"gpu:{k}", "name": k, "state": "idle", "since": 1, "buried": False, "order": o}
             for k, o in far.items()]
    daemon.write_panel(rows, apply=True)
    order = [r["session"] for r in json.loads((tmp_path / "panel.json").read_text())["rows"]]
    # "none": buried by the person in iTerm2 (no place known): after the windows, before remote rows.
    assert order == ["a", "b1", "b2", "b", "c", "x", "y", "none", "gone",
                     "gpu:tmux-1-2", "gpu:tmux-1-10", "gpu:tmux-2-0"]
    # Tabs A B C D: C was buried (index 2), then A (index 0). Visible now: B D.
    later = daemon.tab_order(["w"], {"B": ("w", 0, 0), "D": ("w", 1, 0)},
                             {"C": {"window": "w", "index": 2, "ts": 1.0}, "A": {"window": "w", "index": 0, "ts": 2.0}})
    assert sorted(later, key=later.get) == ["A", "B", "C", "D"]
    # The numbers only (the panel decodes [Double]).
    assert all(isinstance(v, (int, float)) for o in list(orders.values()) + list(far.values()) for v in o)


class FakeSession:
    def __init__(self, sid, process_title="claude", command_line="claude"):
        self.session_id = sid
        self.activated = False
        self.vars = {"processTitle": process_title, "commandLine": command_line}

    async def async_get_variable(self, name):
        return self.vars.get(name, "")

    async def async_activate(self, select_tab=True, order_window_front=True):
        self.activated = True

    async def async_close(self, force=False):
        self.closed = force


class FakeApp:
    def __init__(self, sid, process_title="claude", command_line="claude"):
        self.session = FakeSession(sid, process_title=process_title, command_line=command_line)
        self.buried_sessions = [self.session]
        self.app_activated = False

    async def async_refresh(self):
        pass

    def get_session_by_id(self, sid):
        return self.session if sid == self.session.session_id else None

    async def async_activate(self, raise_all_windows=True, ignoring_other_apps=False):
        self.app_activated = True


def test_panel_click_on_idle_tab_is_a_focus_not_a_pin(tmp_path, monkeypatch):
    import asyncio
    import time

    from agent_hover.rules import Config, Tab, decide

    monkeypatch.setattr(daemon.states, "HOME", tmp_path)
    monkeypatch.setattr(daemon, "REQUEST_DIR", tmp_path / "requests")
    monkeypatch.setattr(daemon.states, "BURIED_FILE", tmp_path / "buried.json")
    unburied = []

    async def fake_unbury(term, sid, info, keep_selection=True):
        unburied.append((sid, keep_selection))
        term.app.buried_sessions = []
        return True

    monkeypatch.setattr(ITerm2Backend, "unbury", fake_unbury)
    (tmp_path / "requests").mkdir()
    (tmp_path / "requests" / "r.json").write_text(json.dumps({"action": "raise", "session": "S", "ts": time.time()}))
    app, ours, last_focus = FakeApp("S"), {"S": {"window": "w1", "index": 0}}, {}
    asyncio.run(daemon.handle_requests(ITerm2Backend(app), ours, last_focus))

    assert unburied == [("S", False)] and app.session.activated and app.app_activated
    assert "S" not in ours and not list((tmp_path / "requests").glob("*.json"))
    clicked = last_focus["S"]
    assert time.time() - clicked < 5

    cfg = Config(n_active=5, idle_park_s=1200, working_park_s=30, settle_s=3)
    idle = dict(session="S", window="w1", state="idle", state_ts=clicked - 5000, state_since=clicked - 5000,
                last_focus_ts=clicked)  # no pin: the click is only a focus
    soon = decide([Tab(**idle)], clicked + 60, cfg, clicked - 60, {"w1": 9})
    assert soon.bury == []                     # just looked at: stays
    later = decide([Tab(**idle)], clicked + 1201, cfg, clicked - 60, {"w1": 9})
    assert later.bury == ["S"]                 # 20 min without focus: buried again


def test_detect_agent():
    assert daemon.detect_agent("claude", "claude --allow-dangerously-skip-permissions -") == "claude"
    assert daemon.detect_agent("2.1.305", "claude -") == "claude"          # jobName-like title
    assert daemon.detect_agent("node", "node /opt/homebrew/bin/codex") == "codex"
    assert daemon.detect_agent("codex", None) == "codex"
    assert daemon.detect_agent("ssh", "ssh devbox") is None
    assert daemon.detect_agent("-zsh", "-zsh") is None
    assert daemon.detect_agent(None, None) is None


def test_title_state_from_glyph():
    assert daemon.title_state("✳ Docs site") == "idle"
    assert daemon.title_state("◑ Agent-board fork vs rewrite") == "working"
    assert daemon.title_state("⠂ 測試專案") == "working"
    assert daemon.title_state("Plain title") == "idle"
    assert daemon.title_state(None) == "idle"


def test_seed_record():
    r = daemon.seed_record("S", "claude", "✳ Docs site", "/tmp/x", 100.0)
    assert (r["state"], r["agent"], r["event"], r["ts"], r["cwd"]) == ("idle", "claude", "seed", 100.0, "/tmp/x")


def test_restore_is_newest_first(tmp_path, monkeypatch):
    import asyncio

    monkeypatch.setattr(daemon.states, "HOME", tmp_path)
    monkeypatch.setattr(daemon.states, "BURIED_FILE", tmp_path / "buried.json")
    daemon.save_buried({"first": {"window": "w", "index": 3, "ts": 1.0},
                        "second": {"window": "w", "index": 3, "ts": 2.0},
                        "third": {"window": "w", "index": 0, "ts": 3.0}})
    order = []

    async def fake_unbury(term, sid, info, keep_selection=True):
        order.append(sid)
        return True

    monkeypatch.setattr(ITerm2Backend, "unbury", fake_unbury)
    asyncio.run(daemon.restore_all(ITerm2Backend(None)))
    assert order == ["third", "second", "first"]
    assert daemon.load_buried() == {}


def test_pin_and_unpin_requests(tmp_path, monkeypatch):
    import asyncio

    from agent_hover.rules import Config, Tab, decide

    monkeypatch.setattr(daemon, "REQUEST_DIR", tmp_path / "requests")
    monkeypatch.setattr(daemon, "PINS_FILE", tmp_path / "pins.json")
    (tmp_path / "requests").mkdir()
    (tmp_path / "requests" / "a.json").write_text(json.dumps({"action": "pin", "session": "S"}))
    asyncio.run(daemon.handle_requests(ITerm2Backend(FakeApp("S")), {}, {}))
    assert set(daemon.load_pins()) == {"S"}
    # A pinned idle tab is never parked, also far past idle_park_s and over the cap.
    cfg = Config(n_active=1, idle_park_s=60, working_park_s=30, settle_s=3)
    tabs = [Tab(session=s, window="w1", state="idle", state_ts=0, state_since=0, pinned=(s == "S"))
            for s in ("S", "T", "U")]
    d = decide(tabs, 10_000, cfg, 0, {"w1": 9})
    assert "S" not in d.bury and {"T", "U"} <= set(d.bury)
    (tmp_path / "requests" / "b.json").write_text(json.dumps({"action": "unpin", "session": "S"}))
    asyncio.run(daemon.handle_requests(ITerm2Backend(FakeApp("S")), {}, {}))
    assert set(daemon.load_pins()) == set()


def test_hide_request(tmp_path, monkeypatch):
    import asyncio

    monkeypatch.setattr(daemon, "REQUEST_DIR", tmp_path / "requests")
    monkeypatch.setattr(daemon, "PINS_FILE", tmp_path / "pins.json")
    monkeypatch.setattr(daemon.states, "read_state", lambda sid: {"state": "working"} if sid == "V" else None)
    buried = []

    async def fake_bury(term, sid, focus, ours, reason, by_hand=False):
        buried.append((sid, reason, by_hand))
        return True

    monkeypatch.setattr(daemon, "bury", fake_bury)
    (tmp_path / "requests").mkdir()
    daemon.load_pins().add("V")
    hidden = {}
    (tmp_path / "requests" / "a.json").write_text(json.dumps({"action": "hide", "session": "V"}))
    asyncio.run(daemon.handle_requests(ITerm2Backend(FakeApp("S")), {}, {}, hidden=hidden, focus=object(), apply=True))
    assert buried == [("V", "hide: by hand", True)] and hidden == {"V": "working"}
    assert set(daemon.load_pins()) == set()  # hiding ends the pin
    # A pin shows it again.
    (tmp_path / "requests" / "b.json").write_text(json.dumps({"action": "pin", "session": "V"}))
    asyncio.run(daemon.handle_requests(ITerm2Backend(FakeApp("S")), {}, {}, hidden=hidden, focus=object(), apply=True))
    assert hidden == {}
    # Dry run: nothing is hidden (nothing would raise it again). A buried tab: nothing to do.
    for name, sid, apply in (("c", "V", False), ("d", "S", True)):
        (tmp_path / "requests" / f"{name}.json").write_text(json.dumps({"action": "hide", "session": sid}))
        asyncio.run(daemon.handle_requests(ITerm2Backend(FakeApp("S")), {}, {}, hidden=hidden, focus=object(), apply=apply))
    assert len(buried) == 1 and hidden == {}


def test_close_request_only_for_an_unchanged_tab(tmp_path, monkeypatch):
    import asyncio

    monkeypatch.setattr(daemon, "REQUEST_DIR", tmp_path / "requests")
    monkeypatch.setattr(daemon.states, "BURIED_FILE", tmp_path / "buried.json")
    recs = {"S": {"state": "done", "ts": 100.0}}
    monkeypatch.setattr(daemon.states, "read_state", lambda sid: recs.get(sid))
    unburied = []

    async def fake_unbury(term, sid, info, keep_selection=True):
        unburied.append(sid)
        return True

    monkeypatch.setattr(ITerm2Backend, "unbury", fake_unbury)
    (tmp_path / "requests").mkdir()
    ours = {"S": {"window": "w1", "index": 0}}

    def close(sid, last, rec=None, overlay_recs=None, process_title="claude", command_line="claude"):
        if rec:
            recs["S"] = rec
        app = FakeApp("S", process_title=process_title, command_line=command_line)
        (tmp_path / "requests" / "a.json").write_text(json.dumps({"action": "close", "session": sid, "last": last}))
        asyncio.run(daemon.handle_requests(ITerm2Backend(app), ours, {}, overlay_recs=overlay_recs))
        return getattr(app.session, "closed", None)

    assert close("S", 100.0) is True and unburied == [] and ours == {}  # buried: closed where it is
    assert close("S", 90.0) is None                          # a hook event came after the panel listed it
    assert close("S", 100.0, {"state": "working", "ts": 100.0}) is None
    assert close("S", 100.0, {"state": "done", "ts": 100.0}, overlay_recs={"S": {"state": "working"}}) is None
    # Foreground job changed to an unrelated command (agent exited without SessionEnd): never close.
    assert close("S", 100.0, {"agent": "claude", "state": "done", "ts": 100.0},
                 process_title="vim", command_line="vim notes.md") is None
    assert close("S", 100.0, {"agent": "claude", "state": "done", "ts": 100.0},
                 process_title="claude", command_line="claude") is True
    # Live subagent or agy background task started since last 5 s scan: never close.
    monkeypatch.setattr(daemon.subagents, "scan", lambda _r, _n, prune=True: {"S": {"running": [{"kind": "self"}]}})
    assert close("S", 100.0, {"agent": "claude", "state": "done", "ts": 100.0}) is None
    monkeypatch.setattr(daemon.subagents, "scan", lambda _r, _n, prune=True: {})
    monkeypatch.setattr(daemon.subagents, "scan_agy_tasks", lambda _r, _n: {"S": 1})
    assert close("S", 100.0, {"agent": "agy", "state": "done", "ts": 100.0},
                 process_title="agy", command_line="agy") is None
    monkeypatch.setattr(daemon.subagents, "scan_agy_tasks", lambda _r, _n: {})
    # Agent starts a new turn while async foreground/background checks run: recheck blocks close.
    def start_turn_during_scan(_r, _n, prune=True):
        recs["S"] = {"agent": "claude", "state": "working", "ts": 105.0}
        return {}
    monkeypatch.setattr(daemon.subagents, "scan", start_turn_during_scan)
    assert close("S", 100.0, {"agent": "claude", "state": "done", "ts": 100.0}) is None
    monkeypatch.setattr(daemon.subagents, "scan", lambda _r, _n, prune=True: {})
    assert close("S", None) is None and close("host:tmux-a-1", 100.0) is None  # no time; a remote row
