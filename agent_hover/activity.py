"""Each agent tab's last activity, kept across daemon restarts.

Over n_active, the rules park the tab with the oldest activity first (rules.activity_ts: the
later of the last focus and the start of the state). The daemon keeps both times in memory.
Without this file, a restart gives every visible tab the start time as its last activity: no
tab is parked by the n_active cap for cap_grace_s, and none by time for idle_park_s.

The file is {"saved": time, "tabs": {tab ID: {"focus": time, "state": state, "since": time}}}.
A file older than FRESH_S is not used: the person may have used the tabs while no daemon ran.
"""
import json

from agent_hover import states

FILE = states.HOME / "activity.json"
FRESH_S = 600.0  # a restart (an update, ./run.sh stop) is quicker than this
SAVE_S = 10.0  # the daemon saves this often (and at its stop)
KEEP_S = 7 * 86400  # a tab with no activity this long is left out (closed long ago)


def _time(value):
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def load(now, path=None):
    """(last focus {tab: time}, state start {tab: (state, time)}) from the file, or ({}, {})."""
    try:
        data = json.loads((path or FILE).read_text())
    except (OSError, ValueError):
        return {}, {}
    saved = _time(data.get("saved")) if isinstance(data, dict) else None
    if saved is None or not 0 <= now - saved <= FRESH_S or not isinstance(data.get("tabs"), dict):
        return {}, {}
    focus, since = {}, {}
    for sid, e in data["tabs"].items():
        if not isinstance(e, dict):
            continue
        if _time(e.get("focus")) is not None:
            focus[sid] = _time(e["focus"])
        if isinstance(e.get("state"), str) and _time(e.get("since")) is not None:
            since[sid] = (e["state"], _time(e["since"]))
    return focus, since


def save(last_focus, since, now, path=None):
    """Write the daemon's last focus and state start times (atomic)."""
    tabs = {}
    for sid in set(last_focus) | set(since):
        e = {}
        if _time(last_focus.get(sid)) is not None:
            e["focus"] = last_focus[sid]
        if sid in since:
            e["state"], e["since"] = since[sid]
        if e and max(e[k] for k in ("focus", "since") if k in e) >= now - KEEP_S:
            tabs[sid] = e
    path = path or FILE
    states.ensure_dir(path.parent)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"saved": now, "tabs": tabs}, sort_keys=True))
    tmp.replace(path)
