"""Each agent tab's last activity, kept across daemon restarts.

Over n_active, the rules park the tab with the oldest activity first (rules.activity_ts: the
later of the last focus and the start of the state). The daemon keeps both times in memory.
Without this file, a restart gives every visible tab the start time as its last activity: no
tab is parked by the n_active cap for cap_grace_s, and none by time for idle_park_s.

The file is {"saved": time, "tabs": {tab ID: {"focus": time, "state": state, "since": time}}}.
A file older than FRESH_S is not used: the person may have used the tabs while no daemon ran.
"""
import json
import os
from pathlib import Path

from agent_hover import states

FILE = states.HOME / "activity.json"
_ORIG_FILE = FILE
FRESH_S = 600.0  # a restart (an update, ./run.sh stop) is quicker than this
SAVE_S = 10.0  # the daemon saves this often (and at its stop)
KEEP_S = 7 * 86400  # a tab with no activity this long is left out (closed long ago)
_save_cache = {}  # str(path) -> last canonical JSON payload


def _time(value):
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _target_path(path=None):
    if path is not None:
        return Path(path)
    return FILE if FILE != _ORIG_FILE else (states.HOME / "activity.json")


def load(now, path=None):
    """(last focus {tab: time}, state start {tab: (state, time)}) from the file, or ({}, {})."""
    try:
        data = json.loads(_target_path(path).read_text())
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
    """Write the daemon's last focus and state start times (atomic, skipping unchanged writes)."""
    tabs = {}
    for sid in set(last_focus) | set(since):
        e = {}
        if _time(last_focus.get(sid)) is not None:
            e["focus"] = last_focus[sid]
        if sid in since:
            e["state"], e["since"] = since[sid]
        if e and max(e[k] for k in ("focus", "since") if k in e) >= now - KEEP_S:
            tabs[sid] = e
    target = _target_path(path)
    tabs_json = json.dumps(tabs, sort_keys=True)
    key = str(target)
    cached = _save_cache.get(key)
    now_val = _time(now)
    if (isinstance(cached, tuple) and len(cached) == 2
            and cached[0] == tabs_json
            and now_val is not None
            and 0 <= now_val - cached[1] < (FRESH_S / 3.0)
            and target.exists()):
        return False
    payload = json.dumps({"saved": now, "tabs": tabs}, sort_keys=True)
    states.ensure_dir(target.parent)
    tmp = target.with_suffix(f".tmp{os.getpid()}")
    tmp.write_text(payload)
    os.replace(tmp, target)
    _save_cache[key] = (tabs_json, now_val if now_val is not None else 0.0)
    return True
