"""A daemon restart keeps each tab's last activity (activity.py, daemon.rule_times)."""
import json

from agent_hover import activity, daemon
from agent_hover.rules import Config, Tab, decide

START = 100_000.0


def test_save_and_load(tmp_path):
    path = tmp_path / "activity.json"
    activity.save({"a": START - 50, "gone": START - 8 * 86400}, {"a": ("idle", START - 3000), "b": ("done", START - 10)},
                  START - 5, path)
    focus, since = activity.load(START, path)
    assert focus == {"a": START - 50}  # a tab with no activity for a week is left out
    assert since == {"a": ("idle", START - 3000), "b": ("done", START - 10)}


def test_old_or_broken_file_is_not_used(tmp_path):
    path = tmp_path / "activity.json"
    activity.save({"a": START - 50}, {}, START - activity.FRESH_S - 1, path)
    assert activity.load(START, path) == ({}, {})  # the daemon was off long: the tabs may have been used
    path.write_text("{not json")
    assert activity.load(START, path) == ({}, {})
    path.write_text(json.dumps({"saved": START, "tabs": {"a": {"focus": "x", "state": 3, "since": START}, "b": 7}}))
    assert activity.load(START, path) == ({}, {})
    assert activity.load(START, tmp_path / "missing.json") == ({}, {})


def test_known_tab_keeps_its_real_times():
    since, last_focus = {"a": ("idle", START - 3000)}, {"a": START - 2500}
    r = {"state": "idle", "ts": START - 3000}
    assert daemon.rule_times("a", r, since, last_focus, {"a"}, False, START) == (START - 3000, START - 2500)


def test_unknown_tab_counts_from_the_start():
    since, last_focus = {}, {}
    r = {"state": "idle", "ts": START - 3000}
    assert daemon.rule_times("a", r, since, last_focus, set(), False, START) == (START, START)
    assert since["a"] == ("idle", START - 3000)  # the real time stays for the panel
    # A tab that we had buried: not seen, real state time.
    assert daemon.rule_times("b", {"state": "done", "ts": START - 3000}, since, last_focus, set(), True, START) == (
        START - 3000, 0.0)


def test_state_changed_while_the_daemon_was_off():
    since, last_focus = {"a": ("working", START - 3000)}, {"a": START - 2500}
    r = {"state": "done", "ts": START - 200}
    assert daemon.rule_times("a", r, since, last_focus, {"a"}, False, START) == (START - 200, START - 2500)


def test_restart_parks_old_tabs_at_once():
    """Before: every visible tab looked used at the start, so nothing parked for cap_grace_s."""
    cfg = Config(n_active=2, idle_park_s=1200, cap_grace_s=300, settle_s=3)
    old = {"a": START - 4000, "b": START - 3000, "c": START - 60, "d": START - 30}  # last focus

    def tabs(known):
        out = []
        for sid, focus in old.items():
            since, last_focus = {sid: ("done" if sid in "ab" else "idle", START - 5000)}, {sid: focus}
            r = {"state": since[sid][0], "ts": START - 5000}
            state_since, lf = daemon.rule_times(sid, r, since, last_focus if known else {}, set(old) if known else set(),
                                                False, START)
            out.append(Tab(session=sid, window="w1", state=r["state"], state_ts=r["ts"], last_focus_ts=lf,
                           state_since=state_since))
        return out

    now = START + 10
    assert decide(tabs(known=False), now, cfg, START, {"w1": 9}).bury == []
    d = decide(tabs(known=True), now, cfg, START, {"w1": 9})
    assert sorted(d.bury) == ["a", "b"] and {d.reasons["a"], d.reasons["b"]} == {"park: done"}
