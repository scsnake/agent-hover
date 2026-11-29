import json

from agent_hover import daemon, sleeps
from agent_hover.rules import Config, Tab, decide
from agent_hover.states import DONE, IDLE, WORKING

NOW = 100_000.0


def test_intervals_merge_and_count(tmp_path):
    s = sleeps.Sleeps(tmp_path / "sleeps.json")
    s.add(1000.0, 2000.0, now=NOW)
    s.add(1500.0, 2500.0, now=NOW)  # overlaps: one interval
    s.add(5000.0, 5100.0, now=NOW)
    assert s.items == [(1000.0, 2500.0), (5000.0, 5100.0)]
    assert s.asleep(0, NOW) == 1600.0
    assert s.asleep(2000.0, 5050.0) == 550.0  # only the parts inside
    assert s.asleep(3000.0, 4000.0) == 0.0 and s.asleep(5000.0, 4000.0) == 0.0
    assert sleeps.Sleeps(tmp_path / "sleeps.json").items == s.items  # saved
    later = NOW + sleeps.KEEP_S
    s.add(later, later + 5, now=later + 10)  # the old ones go
    assert s.items == [(later, later + 5)]


def test_observe_finds_a_sleep_from_the_two_clocks(tmp_path):
    s = sleeps.Sleeps(tmp_path / "sleeps.json")
    assert s.observe(NOW, slept=500.0) is None  # first tick: only the baseline
    assert s.observe(NOW + 1, slept=500.5) is None  # clock noise, or a daemon stall: no sleep
    assert s.observe(NOW + 3601, slept=4100.5) == (NOW + 1, NOW + 3601)  # lid closed for an hour
    assert s.asleep(NOW, NOW + 3601) == 3600.0


def test_kernel_last_sleep(monkeypatch):
    out = "{ sec = 1795930048, usec = 675764 } Sun Nov 29 13:27:28 2026\n{ sec = 1795932893, usec = 888478 } Sun\n"
    monkeypatch.setattr(sleeps.subprocess, "run", lambda *a, **k: type("R", (), {"stdout": out})())
    assert sleeps.kernel_last_sleep() == (1795930048.0, 1795932893.0)
    monkeypatch.setattr(sleeps.subprocess, "run", lambda *a, **k: type("R", (), {"stdout": "{ sec = 0 }"})())
    assert sleeps.kernel_last_sleep() is None


def test_sleep_is_not_idle_time_for_the_hide_rules():
    cfg = Config(n_active=9, idle_park_s=20 * 60, working_park_s=10 * 60, settle_s=3)
    # Done and seen 8 h ago; the lid was closed for 7 h 50 min of it: 10 min idle, not 20.
    tabs = [Tab(session="a", window="w", state=DONE, state_ts=NOW - 8 * 3600, last_focus_ts=NOW - 8 * 3600),
            Tab(session="b", window="w", state=IDLE, state_ts=NOW - 8 * 3600, last_focus_ts=NOW - 8 * 3600),
            Tab(session="c", window="w", state=WORKING, state_ts=NOW - 8 * 3600, last_focus_ts=NOW - 8 * 3600)]
    lid = lambda t0, t1: max(0.0, min(t1, NOW - 600) - max(t0, NOW - 8 * 3600))  # noqa: E731
    assert decide(tabs, NOW, cfg, NOW - 60, {"w": 9}, asleep=lid).bury == []
    assert decide(tabs, NOW, cfg, NOW - 60, {"w": 9}).bury == ["a", "b", "c"]  # no sleep known: as before
    # 30 min awake after the wake: idle again.
    assert decide(tabs, NOW + 1800, cfg, NOW, {"w": 9}, asleep=lid).bury == ["a", "b", "c"]


def test_panel_rows_carry_the_sleep_since_their_last_event(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon, "PANEL_FILE", tmp_path / "panel.json")
    monkeypatch.setattr(daemon.time, "time", lambda: NOW)
    rows = [{"session": "a", "state": DONE, "buried": False, "since": NOW - 7200, "last": NOW - 3600},
            {"session": "b", "state": DONE, "buried": False, "since": NOW - 100}]
    daemon.write_panel(rows, apply=True, asleep=lambda t0, t1: max(0.0, min(t1, NOW - 60) - max(t0, NOW - 3000)))
    got = {r["session"]: r["asleep_s"] for r in json.loads((tmp_path / "panel.json").read_text())["rows"]}
    assert got == {"a": 2940, "b": 40}  # b: its last 100 s, of which 40 asleep


def test_long_history_is_kept_and_counted(tmp_path):
    # A row waiting for 10 days, the Mac asleep 20 h of each day: all of it counts.
    s = sleeps.Sleeps(tmp_path / "sleeps.json")
    day = 86400.0
    for d in range(10):
        s.add(NOW + d * day, NOW + d * day + 20 * 3600, now=NOW + 10 * day)
    assert len(s.items) == 10
    assert s.asleep(NOW, NOW + 10 * day) == 10 * 20 * 3600
    assert s.asleep(NOW + 9 * day + 3600, NOW + 10 * day) == 19 * 3600  # starts inside the last sleep
    loaded = sleeps.Sleeps(tmp_path / "sleeps.json")
    assert loaded.items == s.items and loaded.asleep(NOW, NOW + 10 * day) == 10 * 20 * 3600
