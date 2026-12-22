"""agent-hover daemon: keep N active agent tabs in iTerm2; bury and unbury by agent state.

  uv run python -m agent_hover.daemon [--apply] [--n 5] [--cap-grace-min 5] [--idle-min 20] [--working-park-s 120]
  uv run python -m agent_hover.daemon --restore     # unbury every session this tool buried, then exit

Without --apply it only logs what it would do (dry run).
On SIGTERM / SIGINT it unburies every session it buried.
"""
import argparse
import asyncio
import ctypes
import fcntl
import json
import os
import plistlib
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import iterm2

from agent_hover import activity, agents, bus, commands, marks, quota, remote, reopen, search, sleeps, states, subagents, wezterm_cli
from agent_hover.agents import (CLAUDE_SESSIONS, CLAUDE_STATUS, CODEX_PIDS, as_pid, child_map,  # noqa: F401
                               claude_session, clean_name, codex_main_rollout, codex_turn_update,
                               agy_conversation, agy_process_info, detect_agent, process_table, seed_record, title_state,
                               tree_usage, with_agy_session, with_claude_session, with_codex_session)
from agent_hover.rules import Config, Tab, decide

TICK_S = 1.0
NAME_REFRESH_S = 1.5
MODEL_REFRESH_S = 30.0  # read each tab's model from its transcript this often
COMMANDS_SCAN_S = 30.0  # save the command line of running Claude sessions (for resume), this often
USAGE_SCAN_S = 5.0  # CPU and memory of each agent's process tree, this often
CODEX_SCAN_S = 5.0  # read the end of each working Codex tab's session file this often
AGY_IDLE_S = 120.0  # a working agy tab with no hook event this long: ask agy's own list if it is idle
AGY_SCAN_S = 2.0  # look for a permission prompt in each working agy tab's conversation this often
CLAUDE_SCAN_S = 2.0  # compare each working or waiting Claude tab with Claude's own status file this often
UPDATE_FILE = states.HOME / "update.json"
UPDATE_EVERY_S = 86400.0  # the opt-in update check ("update_check": true in config.json), once a day
REPO = Path(__file__).resolve().parent.parent
SLOW_TICK_S = 0.5
TYPING_QUIET_S = 3.0  # automatic unbury waits until no key was pressed for this long  # log a "slow_tick" line when one tick (without the wait) takes longer
REQUEST_DIR = states.HOME / "requests"
PANEL_FILE = states.HOME / "panel.json"
PEEK_FILE = states.HOME / "peek.json"  # last screen lines of one tab, for the panel's hover preview
PINS_FILE = states.HOME / "pins.json"  # tabs pinned in the panel: never parked (marks.py)
HIDDEN_FILE = states.HOME / "hidden.json"  # tabs hidden in the panel: buried until their state changes
SEED_SCAN_S = 5.0
ENDED_GRACE_S = 10.0  # an agent that wrote SessionEnd may still be the tab's job for a moment
QUOTA_SCAN_S = 30.0  # usage limits for the hover frame: local files only, no request
SUBAGENT_SCAN_S = 5.0  # running subagents keep a tab working: local files only
AGENT_GONE_S = 60.0  # a hook record with no agent in its tab this long: the agent quit without SessionEnd


def notify(title, text):
    """A macOS notification through osascript (local; the first one may ask to allow
    notifications for Script Editor in System Settings)."""
    script = f"display notification {json.dumps(text, ensure_ascii=False)} with title {json.dumps(title, ensure_ascii=False)}"
    try:
        subprocess.Popen(["osascript", "-e", script], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        pass


def agy_waiting_update(rec, step, asker, root, status, idle, now):
    """Next state record for an agy tab's approval check, or None when unchanged.

    Prefers SQLite `step` (exact tool + question). Falls back to agy 1.6.0's statusLine
    `tool_confirmation_pending: true` (e.g. /swarm or run_workflow prompts, or SQLite lag),
    upgrading to SQLite when `step` appears and clearing cleanly when resolved.
    """
    ev = rec.get("event")
    by_sqlite = ev == "agy_waiting"
    by_status = ev == "agy_waiting_status"
    st = status if isinstance(status, dict) else {}
    st_ts = st.get("ts") if isinstance(st.get("ts"), (int, float)) else None
    pending = st.get("tool_confirmation_pending") is True and st_ts is not None
    rec_ts = rec.get("ts", 0) if isinstance(rec.get("ts"), (int, float)) else 0
    fresh_pending = pending and st_ts >= rec_ts and now - st_ts <= subagents.AGY_FRESH_S
    still_pending = pending and (now - st_ts <= subagents.AGY_FRESH_S
                                 or (now - st_ts <= subagents.STALE_S and not idle))

    if step:
        if not by_sqlite:
            tool, call = step
            return {**rec, "state": states.WAITING, "event": "agy_waiting", "ts": now,
                    "detail": f"approve {tool}" + (" (sub-agent)" if asker != root else ""),
                    "question": agents.agy_question(tool, call)[:1500]}
        return None
    if by_sqlite:
        new = {**rec, "state": states.DONE if idle else states.WORKING, "detail": "",
               "event": "agy_idle" if idle else "agy_resumed", "ts": now}
        new.pop("question", None)
        return new
    if by_status:
        if still_pending:
            return None
        new = {**rec, "state": states.DONE if idle else states.WORKING, "detail": "",
               "event": "agy_idle" if idle else "agy_resumed", "ts": now}
        new.pop("question", None)
        return new
    if fresh_pending:
        waiting_subs = [s for s in (st.get("subagents") or [])
                        if isinstance(s, dict) and str(s.get("status") or "").lower() == "waiting"]
        if waiting_subs:
            who = ", ".join((s.get("role") or s.get("name") or "sub-agent")[:60] for s in waiting_subs[:3])
            detail = "approve tool (sub-agent)"
            question = f"Subagent waiting for tool approval: {who}"
        else:
            detail = "approve tool"
            question = "Waiting for tool approval."
        return {**rec, "state": states.WAITING, "event": "agy_waiting_status", "ts": now,
                "detail": detail, "question": question[:1500]}
    return None


def row_quotas(listed, recs, statuses, models, codex_q):
    """session -> usage limits for its row. Claude and agy rows use the account that their status
    file names (none: the default account); agy also the row's model. Codex rows share codex_q."""
    accounts = {sid: (statuses.get(sid) or {}).get("account") for sid in listed}
    claude_q = {a: quota.claude_quota(account=a) for a in
                {accounts[sid] for sid in listed if recs[sid].get("agent") == "claude"}}
    out = {}
    for sid in listed:
        agent = recs[sid].get("agent")
        out[sid] = (claude_q[accounts[sid]] if agent == "claude" else codex_q if agent == "codex"
                    else quota.agy_quota(models.get(sid, (0, None))[1], accounts[sid]) if agent == "agy" else None)
    return out


async def seed_agents(app, known, checked):
    """Add agent tabs (job claude/codex), visible or buried, that have no state file yet, and keep seeded Claude tabs
    up to date from Claude's own session file (session ID, folder, busy / idle / waiting).

    known: the state records. checked: session -> jobPid already looked at, so a tab with no
    record is read again only when its job changes."""
    now = time.time()
    # Also the buried (hidden) tabs: an agent hidden by hand, or by an older run, must be known
    # too, or it is missing from the panel and from the sessions saved for a reopen.
    tabs = [s for w in windows(app) for t in w.tabs for s in t.all_sessions]
    tabs += [] if ONLY_WINDOWS else list(getattr(app, "buried_sessions", []) or [])
    for s in tabs:
        sid = s.session_id
        rec = known.get(sid)
        pid = await s.async_get_variable("jobPid")
        reseed = False
        if rec is not None and rec.get("event") != "seed":
            # The hooks report this tab. Safety net: a record from another agent, or
            # "ended", while an agent is the tab's foreground job (for example a nested
            # `claude -p` ended inside a Codex tab) must not hide that agent: seed it again.
            # Read the tab again when its job or the record's agent or state changes.
            key = (pid, rec.get("agent"), rec.get("state"))
            if checked.get(sid) == key:
                continue
            checked[sid] = key
            agent = detect_agent(await s.async_get_variable("processTitle"),
                                 await s.async_get_variable("commandLine"))
            ended_long = rec.get("state") == states.ENDED and now - rec.get("ts", now) > ENDED_GRACE_S
            if not agent and rec.get("state") != states.ENDED:
                # No agent in the tab, but the record says one runs: it quit with no
                # SessionEnd (crash, kill). After AGENT_GONE_S, mark the record ended.
                # A Codex SessionEnd from its app-server kept the state: end it now.
                if now - rec.get("ts", now) > AGENT_GONE_S or rec.get("event") == "SessionEnd":
                    if (states.read_state(sid) or {}).get("ts") == rec.get("ts"):
                        states.write_state(sid, {**rec, "state": states.ENDED, "ts": now,
                                                 "event": "agent_gone", "detail": ""})
                        log("agent_gone", session=sid, agent=rec.get("agent"), was_state=rec.get("state"))
                else:
                    checked.pop(sid, None)  # look again at the next scan
                continue
            if not agent or (agent == rec.get("agent") and not ended_long):
                if rec.get("state") == states.ENDED and not ended_long:
                    checked.pop(sid, None)  # look again after the grace time
                continue
            log("reseed", session=sid, agent=agent, was_agent=rec.get("agent"), was_state=rec.get("state"))
            rec, reseed = None, True
            checked.pop(sid, None)
        if rec is not None:
            # Did the agent quit? Look when the job changed, and at the first look of this run:
            # after a logout or reboot, iTerm2 restores the tab with the same ID and a new shell,
            # and the old seeded record must not keep a gone agent in the list.
            if checked.get(sid) != pid:
                if not detect_agent(await s.async_get_variable("processTitle"),
                                    await s.async_get_variable("commandLine")):
                    latest = states.read_state(sid) or {}
                    if latest.get("event") == "seed":
                        states.write_state(sid, {**latest, "state": states.ENDED, "ts": now,
                                                 "event": "seed_end", "detail": ""})
                        log("seed_end", session=sid)
                    checked[sid] = pid
                    continue
            checked[sid] = pid
            if rec.get("agent") in ("claude", "codex", "agy"):
                new = (with_claude_session(rec, claude_session(pid), now) if rec["agent"] == "claude"
                       else with_codex_session(rec, codex_main_rollout(pid)) if rec["agent"] == "codex"
                       else with_agy_session(rec, *agy_process_info(pid)))
                latest = states.read_state(sid) or {}
                if new != rec and latest.get("event") == "seed":  # a hook may have just written
                    states.write_state(sid, new)
                    if new.get("agent_session") != rec.get("agent_session"):
                        log("seed_session", session=sid, agent_session=new.get("agent_session"))
            continue
        # A tab with no record: read again only when its job changes. ("no agent", pid), not
        # the pid alone: a seeded tab whose state file went away must be seeded again.
        if checked.get(sid) == ("no agent", pid):
            continue
        checked[sid] = pid
        agent = detect_agent(await s.async_get_variable("processTitle"),
                             await s.async_get_variable("commandLine"))
        if not agent:
            checked[sid] = ("no agent", pid)
        latest = states.read_state(sid) if reseed else None  # a hook may have just written it
        if agent and (not states.state_path(sid).exists()
                      or (reseed and (latest or {}).get("ts") == (known.get(sid) or {}).get("ts"))):
            rec = seed_record(sid, agent, await s.async_get_variable("autoName"),
                              await s.async_get_variable("path"), now)
            if agent == "claude":
                rec = with_claude_session(rec, claude_session(pid), now)
            elif agent == "codex":
                rec = with_codex_session(rec, codex_main_rollout(pid))
            elif agent == "agy":
                rec = with_agy_session({**rec, "state": states.IDLE}, *agy_process_info(pid))
            states.write_state(sid, rec)
            log("seed", session=sid, agent=agent, state=rec["state"],
                agent_session=rec.get("agent_session"))


def rule_times(sid, r, since, last_focus, known, buried_by_us, started):
    """(state start, last focus) of a tab for the rules; updates since and last_focus.

    known: tabs with times saved before a restart (activity.py): their times are real. For
    another tab seen at the start, they are not known: a visible tab's old state counts from
    the start, and so does its last focus (it counts as seen, so an old "done" tab can park
    later). Else the park order (oldest activity first) would put it before the old tabs. A
    tab that we had buried (for example during a crash) is not seen: it must come back."""
    if since.get(sid, (None,))[0] != r["state"]:
        since[sid] = (r["state"], r["ts"])
    real = buried_by_us or sid in known
    state_since = since[sid][1] if real else max(since[sid][1], started)
    old_visible = r["ts"] < started - 60 and not buried_by_us
    lf = last_focus.setdefault(sid, started if old_visible else 0.0)
    return state_since, lf


def hot_update(hot_since, sid, state, cpu, now, cfg_pct, cfg_min):
    """True when an agent that is not working has used cfg_pct % CPU or more for cfg_min minutes
    (a stuck agent, or a command it left running)."""
    if cfg_pct > 0 and cpu >= cfg_pct and state != states.WORKING:
        start = hot_since.setdefault(sid, now)
        return now - start >= cfg_min * 60
    hot_since.pop(sid, None)
    return False


def check_update(repo=REPO):
    """Compare this checkout's commit with the HEAD of its "origin" remote (git ls-remote: about
    1 s, no download). Only tells; never pulls (./run.sh update does that, when the person runs it).
    None when there is no remote or no network."""
    def git(*args):
        return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=20)
    try:
        if git("remote", "get-url", "origin").returncode != 0:
            return None
        local = git("rev-parse", "HEAD").stdout.strip()
        found = git("ls-remote", "origin", "HEAD").stdout.split()
        remote = found[0] if found else ""
        if not local or not remote:
            return None
        # Behind: the remote commit differs and is not already in the local history.
        behind = remote != local and git("merge-base", "--is-ancestor", remote, "HEAD").returncode != 0
    except (OSError, subprocess.SubprocessError):
        return None
    return {"checked": time.time(), "local": local, "remote": remote, "available": behind}


def load_update():
    try:
        data = json.loads(UPDATE_FILE.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


LOCAL_END = 1e6  # tabs with no place in a window (buried by the person in iTerm2): after the windows
REMOTE_RANK = 2e6  # remote rows: after all local tabs


def tab_order(win_ids, places, ours):
    """Panel order: the order of the iTerm2 tab bars, so the rows match the person's memory of
    the tabs. session -> [window, place, pane], compared as a list.

    win_ids: window IDs in iTerm2's order. places: session -> (window ID, tab index, pane index)
    of the visible tabs. ours: tabs we buried -> {"window", "index", "ts"}. Each index is the
    tab's place when it was buried, so the buries are undone in reverse order (the last one
    first, each at its index): that gives the window's tabs as they were before the buries."""
    rank = {w: i for i, w in enumerate(win_ids)}
    slots = {}  # window -> its tabs: ("tab", tab index) or ("buried", session)
    for w, i, _ in places.values():
        slots.setdefault(w, set()).add(i)
    slots = {w: [("tab", i) for i in sorted(tabs)] for w, tabs in slots.items()}
    out = {}

    def when(e):
        return e[1].get("ts") if isinstance(e[1].get("ts"), (int, float)) else 0

    for sid, info in sorted(((s, i) for s, i in ours.items() if s not in places), key=when, reverse=True):
        w = info.get("window")
        if w not in rank:
            out[sid] = [LOCAL_END, when((sid, info)), 0]  # its window is gone
            continue
        tabs = slots.setdefault(w, [])
        index = info.get("index") if isinstance(info.get("index"), int) else len(tabs)
        tabs.insert(min(max(index, 0), len(tabs)), ("buried", sid))
    place = {}
    for w, tabs in slots.items():
        for pos, (kind, x) in enumerate(tabs):
            if kind == "buried":
                out[x] = [rank[w], pos, 0]
            else:
                place[(w, x)] = [rank.get(w, LOCAL_END), pos]
    for sid, (w, i, p) in places.items():
        out[sid] = place[(w, i)] + [p]
    return out


def remote_order(host_rank, rows):
    """Panel order of one host's rows ({key: row}): after the local tabs, by host (config order),
    tmux session, window and pane. key -> [rank, place]."""
    def num(value):
        digits = str(value or "").lstrip("%")
        return int(digits) if digits.isdigit() else 0
    keys = sorted(rows, key=lambda k: (str(rows[k].get("tmux_session") or ""), num(rows[k].get("window")),
                                       num(rows[k].get("pane")), k))
    return {k: [REMOTE_RANK + host_rank, i] for i, k in enumerate(keys)}


def write_panel(rows, apply, update=False, reopen_offer=None, asleep=None, bus_leads=None,
                bus_team_names=None, bus_available=None, bus_remote=None, bus_notice=None):
    """Snapshot for the hover panel, in tab bar order (tab_order; the panel sorts by "order"
    too, and keeps a row in place while the list is open). reopen_offer:
    sessions open before a restart, for the panel's reopen line (reopen.Offer.panel). asleep:
    sleeps.Sleeps.asleep; each row gets asleep_s, the time the Mac slept since its last event,
    which the panel leaves out of the idle time that folds a row."""
    bus.group_rows(rows)
    rows.sort(key=lambda r: (r.get("order") or [REMOTE_RANK * 2], r.get("name") or ""))  # no order: older callers
    if asleep is not None:
        now = time.time()
        for r in rows:
            r["asleep_s"] = round(asleep(r.get("last") or r["since"], now))
    states.HOME.mkdir(parents=True, exist_ok=True)
    tmp = PANEL_FILE.with_suffix(".tmp")
    payload = {"ts": time.time(), "apply": apply, "update": update, "rows": rows, "reopen": reopen_offer}
    if bus_leads is not None:
        payload["bus_leads"] = list(bus_leads)
    if bus_team_names is not None:
        payload["bus_team_names"] = dict(bus_team_names)
    if bus_available is not None:
        payload["bus_available"] = bool(bus_available)
    if bus_remote:
        payload["bus_remote"] = list(bus_remote)
    if isinstance(bus_notice, dict) and time.time() - bus_notice.get("ts", 0) < 6.0:
        payload["bus_notice"] = dict(bus_notice)
    tmp.write_text(json.dumps(payload))
    tmp.replace(PANEL_FILE)


def pending_requests():
    try:
        return sorted(REQUEST_DIR.glob("*.json"))
    except OSError:
        return []


def log(kind, **kw):
    rec = {"ts": round(time.time(), 3), "kind": kind, **kw}
    states.append_log("daemon.jsonl", rec)
    print(json.dumps(rec), flush=True)


def load_buried():
    try:
        return json.loads(states.BURIED_FILE.read_text())
    except (OSError, ValueError):
        return {}


def load_pins():
    return marks.Marks(PINS_FILE)


def load_hidden():
    return marks.Marks(HIDDEN_FILE)


def rest_state_moved(entry, rec):
    """A hidden tab found again after an iTerm2 restore: its new record is seeded ("idle"). If it
    was hidden at rest (done or idle) and is at rest now, it did not change: keep it hidden."""
    rest = (states.DONE, states.IDLE)
    if entry.get("value") in rest and rec.get("state") in rest:
        entry["value"] = rec["state"]


def save_buried(data):
    states.HOME.mkdir(parents=True, exist_ok=True)
    tmp = states.BURIED_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1))
    tmp.replace(states.BURIED_FILE)


class Focus:
    """Polled from iTerm2 on each tick and before each bury; no event stream to miss."""

    def __init__(self):
        self.session = None
        self.app_active = False
        self.changed_ts = 0.0

    async def refresh(self, app):
        await app.async_refresh_focus()
        win = app.current_terminal_window
        tab = win.current_tab if win else None
        sid = tab.current_session.session_id if tab and tab.current_session else None
        active = bool(app.app_active)
        if (sid, active) != (self.session, self.app_active):
            self.session, self.app_active, self.changed_ts = sid, active, time.time()

    def has(self, sid):
        return self.app_active and sid == self.session


ONLY_WINDOWS = set()  # --only-window: manage only these windows (tests); empty = all


def windows(app):
    return [w for w in app.terminal_windows if not ONLY_WINDOWS or w.window_id in ONLY_WINDOWS]


def layout(app):
    """session -> (window, tab, sessions in tab, index), and visible tab count per window.

    Uses all_sessions, so a tab with a maximized or floating pane counts as split."""
    where, counts = {}, {}
    for w in windows(app):
        counts[w.window_id] = len(w.tabs)
        for i, t in enumerate(w.tabs):
            for s in t.all_sessions:
                where[s.session_id] = (w, t, len(t.all_sessions), i)
    return where, counts


try:
    _CG = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
    _CG.CGEventSourceSecondsSinceLastEventType.restype = ctypes.c_double
    _CG.CGEventSourceSecondsSinceLastEventType.argtypes = [ctypes.c_int32, ctypes.c_uint32]
except (OSError, AttributeError):
    _CG = None


def keyboard_idle_s():
    """Seconds since the last key press in any app (HID state; needs no permission).

    An unbury opens the tab as a new selected tab in the front window for a moment, so keys
    typed then would go to the wrong agent: unbury only when the keyboard is quiet."""
    if _CG is None:
        return 1e9
    since = _CG.CGEventSourceSecondsSinceLastEventType
    return min(since(1, 10), since(1, 12))  # HID system state; kCGEventKeyDown, kCGEventFlagsChanged


async def wait_keyboard_quiet(max_wait_s):
    """Wait until no key was pressed for TYPING_QUIET_S, or max_wait_s passed."""
    end = time.time() + max_wait_s
    while keyboard_idle_s() < TYPING_QUIET_S and time.time() < end:
        await asyncio.sleep(0.25)


def find_tab(app, sid):
    for w in app.terminal_windows:
        for t in w.tabs:
            if any(s.session_id == sid for s in t.all_sessions):
                return w, t
    return None, None


async def unbury(app, sid, info, keep_selection=True):
    """Unbury, then move the tab back to its old window and place.

    iTerm2 puts an unburied session in a new tab of the front window. Afterwards, every
    window gets back the tab it had selected, and the window that had the keyboard gets it
    back (the move to another window can take it)."""
    session = next((s for s in app.buried_sessions if s.session_id == sid), None)
    if session is None:
        return False
    selected = {w.window_id: w.current_tab.tab_id for w in app.terminal_windows if w.current_tab}
    await app.async_refresh_focus()
    key_window = app.current_terminal_window.window_id if app.current_terminal_window else None
    was_active = app.app_active
    await session.async_set_buried(False)
    for _ in range(20):
        await asyncio.sleep(0.05)
        await app.async_refresh()
        win, tab = find_tab(app, sid)
        if tab:
            break
    else:
        return True
    home = app.get_window_by_id(info.get("window", "")) or win
    tabs = [t for t in home.tabs if t.tab_id != tab.tab_id]
    tabs.insert(min(info.get("index", len(tabs)), len(tabs)), tab)
    if [t.tab_id for t in tabs] != [t.tab_id for t in home.tabs]:
        await home.async_set_tabs(tabs)
        await app.async_refresh()
    for w in app.terminal_windows if keep_selection else []:
        old = app.get_tab_by_id(selected.get(w.window_id, ""))
        if (old and w.current_tab and w.current_tab.tab_id != old.tab_id
                and old.tab_id in [t.tab_id for t in w.tabs]):
            await old.async_activate(order_window_front=False)
    if keep_selection and was_active and key_window:
        await app.async_refresh_focus()
        now_key = app.current_terminal_window
        if now_key is None or now_key.window_id != key_window:
            back = app.get_window_by_id(key_window)
            if back:
                await back.async_activate()
    return True


async def bury(app, sid, focus, ours, reason, by_hand=False, selected_ok=False):
    """Bury one session after a fresh check of layout and focus. Return True if buried. by_hand
    (the panel's hide): also the focused tab and the selected tab of its window. selected_ok (a
    hidden tab shown again by an iTerm2 restore): also the selected tab, not the focused one."""
    await app.async_refresh()
    await focus.refresh(app)
    where, counts = layout(app)
    if sid not in where:
        return False
    win, tab, n_sessions, index = where[sid]
    selected = win.current_tab is not None and win.current_tab.tab_id == tab.tab_id
    why_not = ("focused" if focus.has(sid) and not by_hand
               else "selected tab of its window" if selected and not (by_hand or selected_ok)
               else "split tab" if n_sessions > 1
               else "last tab of its window" if counts.get(win.window_id, 0) <= 1 else None)
    if why_not:
        log("skip_bury", session=sid, why=why_not)
        return False
    session = app.get_session_by_id(sid)
    if session is None:
        return False
    ours[sid] = {"window": win.window_id, "index": index, "ts": time.time(), "reason": reason}
    save_buried(ours)  # record first, so --restore works even after a crash
    await session.async_set_buried(True)
    return True


PEEK_LINES = 14


async def write_peek(app, sid):
    """The last screen lines of a tab (shown or buried), for the panel's hover preview."""
    lines = []
    session = app.get_session_by_id(sid)
    if session is not None:
        try:
            screen = await session.async_get_screen_contents()
            lines = [screen.line(i).string.rstrip() for i in range(screen.number_of_lines)]
        except Exception:  # noqa: BLE001 - a closed or odd session: show nothing
            lines = []
    write_peek_lines(sid, lines)


def write_peek_lines(sid, lines):
    lines = list(lines)
    while lines and not lines[-1]:
        lines.pop()
    states.HOME.mkdir(parents=True, exist_ok=True)
    tmp = PEEK_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps({"session": sid, "ts": time.time(), "lines": lines[-PEEK_LINES:]}))
    tmp.replace(PEEK_FILE)


BUS_NOTICE_S = 6.0


def _set_notice(notice_ref, text, ok):
    if notice_ref is not None:
        notice_ref[0] = {"text": str(text)[:180], "ok": bool(ok), "ts": time.time()}


async def _exec_bus_action(req, notice_ref=None):
    ok, err = await asyncio.to_thread(bus.run_action, req)
    log("bus_action", action=req.get("action"), node=req.get("node"), ok=ok,
        **({"error": err} if err else {}))
    if not ok and err:
        _set_notice(notice_ref, err, ok=False)
        notify("agent-bus action failed", err)


async def _agy_session_matches(session, expected_conv):
    """Verify the iTerm2 session's foreground job is still the expected agy conversation."""
    try:
        proc_title = await session.async_get_variable("processTitle")
        cmd_line = await session.async_get_variable("commandLine")
        pid = as_pid(await session.async_get_variable("jobPid"))
    except Exception:  # noqa: BLE001 - closed or unreachable iTerm2 session
        return False
    if detect_agent(proc_title, cmd_line) != "agy":
        return False
    if not pid:
        return False
    conv, _ = agy_process_info(pid)
    return conv == expected_conv if conv else True


async def _send_agy_prompt(session, text, vim_mode=False):
    """Send a chat prompt to an idle agy TUI safely, entering INSERT mode first when Vim mode is on."""
    if vim_mode:
        await session.async_send_text("\x1b", suppress_broadcast=True)
        await asyncio.sleep(0.08)
        await session.async_send_text("i", suppress_broadcast=True)
        await asyncio.sleep(0.08)
    await session.async_send_text(text, suppress_broadcast=True)
    await asyncio.sleep(0.15)
    await session.async_send_text("\r", suppress_broadcast=True)


async def _exec_bus_register(app, sid, req, rec, notice_ref=None):
    ok, code, msg = await asyncio.to_thread(bus.register_session, req, rec)
    if ok:
        if code == "guide_undelivered":
            log("bus_register", action=req.get("action"), session=sid, ok=True, delivered=False, warning=msg)
            _set_notice(notice_ref, f"Joined ({msg})", ok=True)
            notify("agent-bus joined (guide queued)", msg)
        else:
            log("bus_register", action=req.get("action"), session=sid, address=msg, ok=True)
            _set_notice(notice_ref, f"Joined agent-bus as {msg}", ok=True)
        return
    if code == "no_agy_token":
        latest = states.read_state(sid)
        expected_conv = (rec or {}).get("agent_session")
        payload, err = bus.validate_register(req, latest)
        if (latest and payload and not err and latest.get("agent") == "agy"
                and expected_conv and latest.get("agent_session") == expected_conv
                and latest.get("state") in (states.IDLE, states.DONE)):
            session = next((x for x in getattr(app, "buried_sessions", []) or [] if x.session_id == sid), None)
            if session is None:
                session = app.get_session_by_id(sid)
            if session is not None and await _agy_session_matches(session, expected_conv):
                try:
                    vim_mode = agents.agy_uses_vim(agents.agy_roots([latest]))
                    await _send_agy_prompt(session, bus.agy_join_prompt(payload), vim_mode=vim_mode)
                    verb = "lead" if payload["action"] == "bus_lead" else "join"
                    _set_notice(notice_ref, f"Sent agent-bus {verb} command to agy tab…", ok=True)
                    log("bus_register", action=req.get("action"), session=sid, ok=True, via="agy_prompt", vim=vim_mode)
                    return
                except Exception as e:  # noqa: BLE001 - closed or unreachable iTerm2 session
                    msg = f"could not send join prompt to agy tab: {str(e)[:120]}"
            else:
                msg = "agy session is no longer active in this tab; run /bus lead or /bus join in the agy tab."
        else:
            msg = "agy tab is busy or waiting; try again when idle (or run /bus lead in that tab)."
    log("bus_register", action=req.get("action"), session=sid, ok=False, error=msg)
    if msg:
        _set_notice(notice_ref, msg, ok=False)
        notify("agent-bus join failed", msg)


async def handle_requests(app, ours, last_focus, hosts=(), remote_tabs=None, hidden=None, focus=None, apply=True,
                          pins=None, offer=None, recs=None, bus_tasks=None, bus_notice=None):
    """Clicks from the hover panel: raise the tab (unbury if needed), select it and bring
    iTerm2 to the front. The click counts as a focus, not a pin: the normal rules apply
    from then on, so an idle tab is buried again after idle_park_s without focus.
    Works in dry run too: it is the person's own action.
    "pin" / "unpin" (panel right-click or row icon): a pinned tab is never parked; the rules
    raise it if it is buried.
    "hide" (row icon or right-click): bury the tab now, also the focused or selected one. It
    stays buried until its state changes (it waits, or ends its turn) or the person raises it.
    Not in dry run: there nothing would raise it again.
    "resume" (a closed agent in the panel's search): see open_resume_tab.
    "close" (the stale line's close icon, after the panel's confirm dialog): see close_tab.
    "reopen" / "reopen_discard" (the panel's reopen line): reopen or forget the sessions open
    before a restart ("sessions": their agent session IDs; none: all). See reopen_tabs.
    A remote row (session "host:tmux-..."): "peek" reads its tmux pane, "raise" see raise_remote."""
    buried_now = {x.session_id for x in app.buried_sessions} if app is not None else set()
    hidden = {} if hidden is None else hidden
    pins = load_pins() if pins is None else pins
    for f in pending_requests():
        try:
            req = json.loads(f.read_text())
        except (OSError, ValueError):
            req = {}
        f.unlink(missing_ok=True)
        sid = req.get("session", "")
        far = remote.split_sid(sid)
        host = next((h for h in hosts if far and h.name == far[0]), None)
        row = host.fresh_rows().get(far[1]) if host else None
        if far and req.get("action") in ("peek", "raise"):
            if row is None:
                log("remote_request", session=sid, action=req.get("action"), found=False)
            elif req["action"] == "peek":
                write_peek_lines(sid, (await asyncio.to_thread(host.peek, row["pane"]))[-PEEK_LINES:])
            else:
                if await raise_remote(app, host, row, {} if remote_tabs is None else remote_tabs):
                    last_focus[sid] = time.time()
            continue
        if req.get("action") in ("pin", "unpin") and sid:
            (pins.add if req["action"] == "pin" else pins.discard)(sid)
            if req["action"] == "pin":
                hidden.pop(sid, None)  # a pinned tab shows again
            log(req["action"], session=sid)
            continue
        if app is None:  # run_remote_only: every other action needs a local iTerm2 tab
            action = req.get("action")
            log("request_dropped", action=action, session=sid, why="iTerm2 not available")
            if action and action != "peek":  # a hover is not a click
                text = "iTerm2 is closed or its Python API is off. Open iTerm2, then click again."
                _set_notice(bus_notice, text, ok=False)
                notify("agent-hover", text)
            continue
        if req.get("action") == "peek" and sid:
            await write_peek(app, sid)
            continue
        if req.get("action") == "hide" and sid and not far:
            rec = states.read_state(sid) or {}
            ok = (apply and focus is not None and sid not in buried_now and bool(rec.get("state"))
                  and await bury(app, sid, focus, ours, "hide: by hand", by_hand=True))
            if ok:
                hidden[sid] = rec["state"]
                pins.discard(sid)  # hiding by hand ends a pin
            log("hide", session=sid, ok=ok, **({} if apply else {"why": "dry run"}))
            continue
        if req.get("action") == "resume":
            await open_resume_tab(app, req)
            continue
        if req.get("action") in ("reopen", "reopen_discard") and offer is not None:
            ids = req.get("sessions")
            entries = offer.pick(set(ids) if isinstance(ids, list) else None)
            if req["action"] == "reopen":
                handled = await reopen_tabs(app, entries, recs or {}, pins, hidden,
                                            focus.session if focus is not None else None)
            else:
                handled = {(e["agent"], e["agent_session"]) for e in entries}
                log("reopen_discard", n=len(handled))
            offer.drop(handled)
            continue
        if req.get("action") == "close" and sid and not far:
            why = await close_tab(app, sid, req.get("last"), ours)
            log("close", session=sid, ok=why is None, **({"why": why} if why else {}))
            continue
        if req.get("action") in bus.BUS_ACTIONS and not far:
            if bus_tasks is not None:
                task = asyncio.create_task(_exec_bus_action(req, notice_ref=bus_notice))
                bus_tasks.add(task)
                task.add_done_callback(bus_tasks.discard)
            else:
                await _exec_bus_action(req, notice_ref=bus_notice)
            continue
        if req.get("action") in bus.BUS_REGISTER_ACTIONS and sid and not far:
            rec = (recs or {}).get(sid) or states.read_state(sid)
            if bus_tasks is not None:
                task = asyncio.create_task(_exec_bus_register(app, sid, req, rec, notice_ref=bus_notice))
                bus_tasks.add(task)
                task.add_done_callback(bus_tasks.discard)
            else:
                await _exec_bus_register(app, sid, req, rec, notice_ref=bus_notice)
            continue
        if req.get("action") != "raise" or not sid:
            continue
        hidden.pop(sid, None)
        was_buried = sid in buried_now
        if was_buried:
            await unbury(app, sid, ours.pop(sid, {}), keep_selection=False)
            save_buried(ours)
        await app.async_refresh()
        session = app.get_session_by_id(sid)
        if session is None:
            log("raise_request", session=sid, found=False)
            continue
        await session.async_activate(select_tab=True, order_window_front=True)
        await app.async_activate(raise_all_windows=False, ignoring_other_apps=True)
        last_focus[sid] = time.time()
        log("raise_request", session=sid, found=True, was_buried=was_buried,
            lag_s=round(time.time() - req.get("ts", time.time()), 2))


async def close_tab(app, sid, last, ours):
    """Close a local tab that the person chose to close in the panel. Only if no hook event came
    since the panel listed it (last = the time of its latest event then): an agent that started
    work again in the meantime stays. force: the panel has asked already. None, or why not."""
    rec = states.read_state(sid) or {}
    if not isinstance(last, (int, float)) or not isinstance(rec.get("ts"), (int, float)):
        return "unknown"
    if rec.get("state") == states.WORKING or abs(rec["ts"] - last) > 0.5:
        return "changed"
    # A buried session closes where it is (tested on iTerm2 2026-11-03): no unbury, so it never shows.
    session = next((x for x in app.buried_sessions if x.session_id == sid), None) or app.get_session_by_id(sid)
    if session is None:
        return "not found"
    await session.async_close(force=True)
    if ours.pop(sid, None) is not None:
        save_buried(ours)
    return None


async def open_resume_tab(app, req):
    """A new tab in the front window: run `cd <folder>`, then type the agent's resume command
    without Enter, so the person checks it and starts it. The request names only the agent, the
    session ID and the folder; the command is built here, so a request file cannot type other text."""
    agent, sid, cwd = req.get("agent"), str(req.get("agent_session", "")), str(req.get("cwd", ""))
    if agent not in ("claude", "codex") or not states.UUID_RE.fullmatch(sid) or not Path(cwd).is_dir():
        log("resume_request", ok=False, agent=agent, agent_session=sid, cwd=cwd)
        return
    window = app.current_terminal_window
    if window is not None:
        session = (await window.async_create_tab()).current_session
    else:
        window = await iterm2.Window.async_create(app.connection)
        session = window.current_tab.current_session
    await asyncio.sleep(0.5)  # let the new shell start, so it reads the typed text at its prompt
    await session.async_send_text(f"cd {shlex.quote(cwd)}\n")
    await session.async_send_text(search.resume_command(agent, sid, ""))
    await session.async_activate(select_tab=True, order_window_front=True)
    await app.async_activate(raise_all_windows=False, ignoring_other_apps=True)
    log("resume_request", ok=True, agent=agent, agent_session=sid, new_session=session.session_id)


async def plain_shells(app, recs, skip=None):
    """Tabs with one pane that runs only a shell and no agent: [(window, session, folder)], in
    window order. iTerm2 may restore its windows after a restart with such a shell in each tab."""
    out = []
    for w in windows(app):
        for t in w.tabs:
            if len(t.all_sessions) != 1 or t.current_session is None:
                continue
            s = t.current_session
            r = recs.get(s.session_id)
            if s.session_id == skip or (r and r.get("state") != states.ENDED):
                continue
            try:
                job, path = await s.async_get_variable("jobName"), await s.async_get_variable("path")
            except Exception:  # noqa: BLE001 - a closed session
                continue
            if (job or "").lstrip("-") in reopen.SHELLS and path:
                out.append((w, s, path))
    return out


async def reopen_tabs(app, entries, recs, pins, hidden, focused=None):
    """Reopen saved agent sessions after a restart (the panel's reopen line). The tabs of one old
    window go to one window: the front window for the first, a new window for each other. A plain
    shell tab in the session's folder is used first (not the focused tab). Each tab runs cd and the
    resume command; a pin or hide comes back. Entries come from reopen.json, never from a request.
    A session's own old tab (same iTerm2 ID, kept after a logout) is used first, when it is a plain
    shell; another session's old tab is never taken by the folder match.
    Returns the (agent, agent session) keys handled, also the ones skipped (folder gone)."""
    shells = await plain_shells(app, recs, skip=focused)
    own = {e.get("tab") for e in entries if e.get("tab")}  # old tabs: each kept for its own session
    used, todo, fresh, handled = set(), [], False, set()
    for group in reopen.groups(entries):
        window = None
        for e in group:
            key = (e.get("agent"), e.get("agent_session"))
            handled.add(key)
            cwd = str(e.get("cwd") or "")
            if key[0] not in reopen.AGENTS or not states.UUID_RE.fullmatch(str(key[1])) or not Path(cwd).is_dir():
                log("reopen_skip", agent=key[0], agent_session=key[1], cwd=cwd)
                continue
            match = next((x for x in shells if e.get("tab") and x[1].session_id == e["tab"]), None)
            match = match or next((x for x in shells if x[2] == cwd and x[1].session_id not in own
                                   and (window is None or x[0].window_id == window.window_id)), None)
            if match is not None:
                shells.remove(match)
                window, session = window or match[0], match[1]
            elif window is None:
                front = app.current_terminal_window
                if front is not None and front.window_id not in used:
                    window = front
                    session = (await window.async_create_tab()).current_session
                else:
                    window = await iterm2.Window.async_create(app.connection)
                    session = window.current_tab.current_session
                fresh = True
            else:
                session = (await window.async_create_tab()).current_session
                fresh = True
            used.add(window.window_id)
            todo.append((session, e, match is not None))
    if any(reused for _, _, reused in todo):
        # A reused shell can hold text typed but not run: Ctrl-C drops it (zsh, bash, fish, also
        # in vi mode) and gives a new prompt, so the resume command never joins that text.
        for session, _, reused in todo:
            if reused:
                await session.async_send_text(reopen.CANCEL_LINE)
    if todo and (fresh or any(reused for _, _, reused in todo)):
        await asyncio.sleep(0.8)  # new shells start, reused ones print their new prompt
    first = None
    for session, e, reused in todo:
        await session.async_send_text(reopen.line(e))
        sid, mark = session.session_id, {"agent": e["agent"], "agent_session": e["agent_session"]}
        if e.get("hidden") is not None:
            hidden.put(sid, value=states.IDLE, **mark)  # a resumed agent starts idle: stays hidden until it changes
        else:
            if e.get("pinned"):
                pins.put(sid, **mark)
            first = first or session
        log("reopen", agent=e["agent"], agent_session=e["agent_session"], new_session=sid, reused=reused,
            pinned=bool(e.get("pinned")), hidden=e.get("hidden") is not None)
    if first is not None:
        await first.async_activate(select_tab=True, order_window_front=True)
        await app.async_activate(raise_all_windows=False, ignoring_other_apps=True)
    if todo and reopen.trigger_bus_recover():
        log("reopen_bus_recover", n=len(todo))
    return handled


REMOTE_VAR = "user.remoteTmux"  # on a local tab that the daemon opened for a remote tmux session
WZ_PROBE_S = 15.0  # a focus tag is valid this long; an untagged ssh pane is probed this often
WZ_REVALIDATE_S = 10.0  # check a valid tag again from this age, so it does not end while the check runs


async def remote_tag(session, remote_tabs):
    """'host:tmux session' of a local tab opened by raise_remote, or ''. Read once per tab."""
    if session.session_id not in remote_tabs:
        try:
            remote_tabs[session.session_id] = await session.async_get_variable(REMOTE_VAR) or ""
        except Exception:  # noqa: BLE001 - a closed session
            return ""
    return remote_tabs[session.session_id]


async def attached_tab(app, host, tmux_session):
    """The local iTerm2 tab whose ssh is the connection of a tmux client of this session on the host
    (any tab, also one the person opened), or None. See remote.match_tab."""
    if app is None:
        return None
    clients = await asyncio.to_thread(host.clients)
    if not any(c[0] == tmux_session for c in clients):
        return None
    ttys = {}
    for w in app.terminal_windows:
        for t in w.tabs:
            for s in t.sessions:
                try:
                    ttys[s] = await s.async_get_variable("tty")
                except Exception:  # noqa: BLE001 - a closed session
                    pass
    local = await asyncio.to_thread(remote.local_ssh_ends, set(ttys.values()))
    tty = remote.match_tab(clients, local, tmux_session)
    return next((s for s, t in ttys.items() if tty and t == tty), None)


def _host_transports(host):
    """Executable names that can hold a live remote connection for `host` (`ssh`, `mosh-client`, ...)."""
    names = {"ssh"}
    if getattr(host, "user_connect", None):
        names.add(Path(host.user_connect[0]).name)
    attach = getattr(host, "attach", None)
    if isinstance(attach, str) and attach.strip():
        try:
            first = shlex.split(attach)[0]
        except ValueError:
            first = attach.split()[0]
        if first:
            names.add(Path(first).name)
    if "mosh" in names:
        names.add("mosh-client")
    return names


async def _attached_remote_target(app, host, tmux_session, wz_panes):
    """Find `('wezterm', WezPane)` or `('iterm2', Session)` attached to `host` `tmux_session`,
    plus `(host_in_wezterm, all_attached_sessions_or_None, other_matched_ttys)`."""
    snap_fn = getattr(host, "client_snapshot", None)
    if callable(snap_fn):
        clients, unidentified = await asyncio.to_thread(snap_fn)
    else:
        clients, unidentified = await asyncio.to_thread(host.clients), set()
    all_attached = None if unidentified is None else ({c[0] for c in clients} | set(unidentified))
    iterm_ttys = {}
    if app is not None:
        for w in app.terminal_windows:
            for t in w.tabs:
                for s in t.sessions:
                    try:
                        tty_val = await s.async_get_variable("tty")
                        if tty_val:
                            iterm_ttys[s] = tty_val
                    except Exception:  # noqa: BLE001 - a closed session
                        pass
    wz_ttys = {p: p.tty for p in wz_panes if p.tty}
    if not iterm_ttys and not wz_ttys:
        return None, False, all_attached, set()
    # Query all local ssh ttys (`None`) so ControlMaster age disambiguation sees every terminal's ssh.
    local = await asyncio.to_thread(remote.local_ssh_ends, None)
    if not clients or not local:
        return None, False, all_attached, set()
    by_sess = {sess: remote.match_tabs(clients, local, sess) for sess in {c[0] for c in clients}}
    other_matched = {t for sess, ttys in by_sess.items() if sess != tmux_session for t in ttys}
    other_matched |= {t for t in {*iterm_ttys.values(), *wz_ttys.values()}
                      if remote.runs_elsewhere(host, t, clients, unidentified, local, tmux_session)}
    wz_tty_set = set(wz_ttys.values())
    host_in_wezterm = bool(wz_tty_set) and any(t in wz_tty_set for ttys in by_sess.values() for t in ttys)
    matched_ttys = by_sess.get(tmux_session) or []
    if not matched_ttys:
        return None, host_in_wezterm, all_attached, other_matched
    wz_hit = next((("wezterm", p) for t in matched_ttys for p, pt in wz_ttys.items() if pt == t), None)
    it_hit = next((("iterm2", s) for t in matched_ttys for s, st in iterm_ttys.items() if st == t), None)
    pref = getattr(host, "terminal", "auto")
    if pref == "iterm2":
        return it_hit or wz_hit, host_in_wezterm, all_attached, other_matched
    return wz_hit or it_hit, host_in_wezterm, all_attached, other_matched


def _tagged_pane_disposition(job, tty, host, tmux_session, all_attached, other_matched_ttys):
    """Classify an unattached tagged pane: `'reconnect'` (plain shell), `'select'` (NAT, proxy, or
    custom transport while `tmux_session` still has an attached client), or `'stale'` (unrelated
    foreground app, zero attached clients for `tmux_session`, or proven to show something else)."""
    if job in remote.SHELLS:
        return "reconnect"
    if job not in _host_transports(host):
        return "stale"
    if all_attached is not None and tmux_session not in all_attached:
        return "stale"
    if tty and tty in other_matched_ttys:
        return "stale"
    return "select"


def new_wz_focus_state():
    return {"verified_pids": {}, "probed_at": {}, "in_flight": set(), "tasks": set()}


async def cancel_wz_focus_tasks(wz_state):
    tasks = list((wz_state or {}).get("tasks") or ())
    for t in tasks:
        t.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    if isinstance(wz_state, dict):
        wz_state.get("tasks", set()).clear()
        wz_state.get("in_flight", set()).clear()


async def _probe_wezterm_ssh(sid, tty, fg_pid, hosts, remote_tabs, wz_state, probe_ts=None):
    """Background SSH probe: verify or update which `host:tmux_session` a focused WezTerm ssh pane attaches to."""
    try:
        verified_at = time.time() if probe_ts is None else probe_ts
        local = await asyncio.to_thread(remote.local_ssh_ends, None)
        matched_tag = None
        old_host, _, old_sess = remote_tabs.get(sid, "").partition(":")
        old_all_attached, old_elsewhere = "unprobed", False
        online_hosts = [h for h in hosts if getattr(h, "online", True) or getattr(h, "ts", 0.0) == 0.0]
        for h in online_hosts:
            snap_fn = getattr(h, "client_snapshot", None)
            if callable(snap_fn):
                clients, unidentified = await asyncio.to_thread(snap_fn)
            else:
                clients, unidentified = await asyncio.to_thread(h.clients), set()
            if h.name == old_host:
                old_all_attached = None if unidentified is None else ({c[0] for c in clients} | set(unidentified))
                old_elsewhere = remote.runs_elsewhere(h, tty, clients, unidentified, local, old_sess)
            if tty in local:
                for tmux_session in sorted({c[0] for c in clients}):
                    if tty in remote.match_tabs(clients, local, tmux_session):
                        matched_tag = f"{h.name}:{tmux_session}"
                        break
            if matched_tag:
                break
        cur_pid, _ = await asyncio.to_thread(wezterm_cli.tty_foreground_process, tty)
        if cur_pid != fg_pid:
            return
        if matched_tag:
            changed = remote_tabs.get(sid) != matched_tag
            remote_tabs[sid] = matched_tag
            if changed:
                wezterm_cli.save_remote_tabs(remote_tabs)
                host_name, _, sess_name = matched_tag.partition(":")
                log("remote_wezterm_attach_detected", host=host_name, tmux_session=sess_name, tab=sid)
            wz_state["verified_pids"][sid] = (fg_pid, verified_at)
        elif old_host and isinstance(old_all_attached, set):
            if old_sess in old_all_attached and not old_elsewhere:
                # NAT or ProxyCommand: endpoint match was inconclusive, but `old_sess` is attached on `old_host`.
                wz_state["verified_pids"][sid] = (fg_pid, verified_at)
            else:
                # No client is attached to `old_sess`, or its clients run elsewhere: drop the stale tag.
                wz_state["verified_pids"].pop(sid, None)
                remote_tabs.pop(sid, None)
                wezterm_cli.save_remote_tabs(remote_tabs)
        # Else the host did not answer: a valid tag stays valid until it is WZ_PROBE_S old.
    finally:
        wz_state["in_flight"].discard(sid)


async def wezterm_focus_tag(hosts, remote_tabs, wz_state, now, background=True):
    """Return `'host:tmux_session'` when WezTerm is frontmost on a verified remote ssh pane, else ''.

    Never blocks the 1 s daemon tick on `h.clients()`: unverified or expired foreground `ssh` PIDs
    are probed in a background task (`background=False` runs inline for deterministic unit tests).
    """
    if not hosts:
        return ""
    if "verified_pids" not in wz_state:
        wz_state.update(new_wz_focus_state())
    sock, gui_pid = wezterm_cli.gui_socket_and_pid()
    if sock is None or gui_pid is None:
        wezterm_cli.prune_remote_tabs(remote_tabs)
        wz_state["verified_pids"].clear()
        return ""
    if not await asyncio.to_thread(wezterm_cli.is_frontmost):
        return ""
    wz_panes, focused_sid, _, _ = await wezterm_cli.snapshot(sock_info=(sock, gui_pid))
    live_sids = {p.sid for p in wz_panes}
    if live_sids:
        wezterm_cli.prune_remote_tabs(remote_tabs, live_sids)
        for dead in [k for k in wz_state["verified_pids"] if k not in live_sids]:
            wz_state["verified_pids"].pop(dead, None)
    if not focused_sid:
        return ""
    pane = next((p for p in wz_panes if p.sid == focused_sid), None)
    if pane is None or not pane.tty:
        return ""
    fg_pid, job = await asyncio.to_thread(wezterm_cli.tty_foreground_process, pane.tty)
    if not job or job in remote.SHELLS:
        wz_state["verified_pids"].pop(pane.sid, None)
        return ""  # disconnected local shell: keep tag for re-attach, do not report focus
    remote_cmds = {cmd for h in hosts for cmd in _host_transports(h)}
    if job not in remote_cmds or fg_pid is None:
        wz_state["verified_pids"].pop(pane.sid, None)
        return ""  # local editor/tool in a previously tagged pane: not viewing remote tmux
    tag = remote_tabs.get(pane.sid, "")
    ver = wz_state["verified_pids"].get(pane.sid)
    ver_pid, ver_ts = ver if isinstance(ver, tuple) and len(ver) == 2 else (ver, 0.0)
    valid = bool(tag) and ver_pid == fg_pid and now - ver_ts < WZ_PROBE_S
    if valid and now - ver_ts < WZ_REVALIDATE_S:
        return tag
    if job != "ssh":
        if not tag:
            return ""
        tag_host = next((h for h in hosts if h.name == tag.partition(":")[0]), None)
        return tag if (tag_host is not None and job in _host_transports(tag_host)) else ""
    probe_key = (pane.sid, fg_pid)
    every = WZ_REVALIDATE_S if tag else WZ_PROBE_S
    can_probe = pane.sid not in wz_state["in_flight"] and now - wz_state["probed_at"].get(probe_key, 0.0) >= every
    if can_probe:
        wz_state["probed_at"][probe_key] = now
        wz_state["in_flight"].add(pane.sid)
        if not background:
            await _probe_wezterm_ssh(pane.sid, pane.tty, fg_pid, hosts, remote_tabs, wz_state, probe_ts=now)
            ver2 = wz_state["verified_pids"].get(pane.sid)
            vp2 = ver2[0] if isinstance(ver2, tuple) else ver2
            return remote_tabs.get(pane.sid, "") if vp2 == fg_pid else ""
        task = asyncio.create_task(_probe_wezterm_ssh(pane.sid, pane.tty, fg_pid, hosts, remote_tabs, wz_state, probe_ts=now))
        wz_state["tasks"].add(task)
        task.add_done_callback(wz_state["tasks"].discard)
    # Never report an expired tag while background revalidation is in flight or throttled.
    return tag if valid else ""


async def raise_remote(app, host, row, remote_tabs):
    """A click on a remote row. A local tab (WezTerm or iTerm2) already attached to that host and
    tmux session (found by its ssh connection, or opened here before): select the row's window and
    pane there (tmux), or attach again if the connection ended. Else open a new tab in the target
    terminal (`host.terminal`: 'wezterm', 'iterm2', or 'auto') and run the host's attach command.
    Returns True when the tab was raised/activated, False on failure."""
    tag = f"{host.name}:{row['tmux_session']}"
    pref = getattr(host, "terminal", "auto")
    sock, gui_pid = wezterm_cli.gui_socket_and_pid()
    sock_info = (sock, gui_pid) if (sock is not None and gui_pid is not None) else None
    wz_panes, wz_focused_sid, wz_active_ws, wz_gui_pid = await wezterm_cli.snapshot(sock_info=sock_info)
    if sock_info is None and wz_gui_pid is not None:
        sock_info = wezterm_cli.socket_for_sid(wezterm_cli.make_sid(wz_gui_pid, 0))
    live_wz_sids = {p.sid for p in wz_panes}
    wezterm_cli.prune_remote_tabs(remote_tabs, live_wz_sids)

    target, host_in_wezterm, all_attached, other_matched = await _attached_remote_target(
        app, host, row["tmux_session"], wz_panes,
    )
    target_mode = "select" if target is not None else None
    if target is not None:
        kind, obj = target
        if kind == "wezterm":
            if remote_tabs.get(obj.sid) != tag:
                remote_tabs[obj.sid] = tag
                wezterm_cli.save_remote_tabs(remote_tabs)
        elif await remote_tag(obj, remote_tabs) != tag:
            await obj.async_set_variable(REMOTE_VAR, tag)
            remote_tabs[obj.session_id] = tag

    if target is None:
        wz_tagged = None
        for p in wz_panes:
            if remote_tabs.get(p.sid) != tag:
                continue
            p_job = await asyncio.to_thread(wezterm_cli.tty_foreground_job, p.tty)
            disp = _tagged_pane_disposition(p_job, p.tty, host, row["tmux_session"], all_attached, other_matched)
            if disp != "stale":
                wz_tagged = ("wezterm", p, disp)
                break
            remote_tabs.pop(p.sid, None)
            wezterm_cli.save_remote_tabs(remote_tabs)
        it_tagged = None
        if app is not None:
            for w in app.terminal_windows:
                for t in w.tabs:
                    for s in t.sessions:
                        if it_tagged is None and await remote_tag(s, remote_tabs) == tag:
                            s_job = await s.async_get_variable("jobName")
                            try:
                                s_tty = await s.async_get_variable("tty")
                            except Exception:  # noqa: BLE001
                                s_tty = ""
                            disp = _tagged_pane_disposition(
                                s_job, s_tty, host, row["tmux_session"], all_attached, other_matched,
                            )
                            if disp != "stale":
                                it_tagged = ("iterm2", s, disp)
                            else:
                                await s.async_set_variable(REMOTE_VAR, "")
                                remote_tabs[s.session_id] = ""
        chosen = (it_tagged or wz_tagged) if pref == "iterm2" else (wz_tagged or it_tagged)
        if chosen is not None:
            target = (chosen[0], chosen[1])
            target_mode = chosen[2]

    command = host.attach_command(row)
    if target is not None:
        kind, obj = target
        if kind == "wezterm":
            bound_sock = sock_info if (sock_info and sock_info[1] == obj.gui_pid) else wezterm_cli.socket_for_sid(obj.sid)
            if bound_sock is None:
                log("remote_raise", host=host.name, pane=row["pane"], ok=False,
                    why="wezterm gui gone", tab=obj.sid, terminal="wezterm")
                return False
            if target_mode == "reconnect":
                if not command:
                    log("remote_raise", host=host.name, pane=row["pane"], ok=False,
                        why="no attach command", tab=obj.sid, terminal="wezterm")
                    return False
                if not await wezterm_cli.send_text(obj.pane_id, command + "\n",
                                                   sock_info=bound_sock, require_socket=True):
                    log("remote_raise", host=host.name, pane=row["pane"], ok=False,
                        why="wezterm send-text failed", tab=obj.sid, terminal="wezterm")
                    return False
            else:
                if await asyncio.to_thread(host.select, row["pane"]) is False:
                    log("remote_raise", host=host.name, pane=row["pane"], ok=False,
                        why="remote select failed", tab=obj.sid, terminal="wezterm")
                    return False
            if not await wezterm_cli.activate_pane(obj.pane_id, sock_info=bound_sock, require_socket=True):
                log("remote_raise", host=host.name, pane=row["pane"], ok=False,
                    why="wezterm activate-pane failed", tab=obj.sid, terminal="wezterm")
                return False
            log("remote_raise", host=host.name, pane=row["pane"], ok=True, tab=obj.sid, terminal="wezterm")
            return True
        if target_mode == "reconnect":
            if not command:
                log("remote_raise", host=host.name, pane=row["pane"], ok=False,
                    why="no attach command", tab=obj.session_id, terminal="iterm2")
                return False
            await obj.async_send_text(command + "\n")
        else:
            if await asyncio.to_thread(host.select, row["pane"]) is False:
                log("remote_raise", host=host.name, pane=row["pane"], ok=False,
                    why="remote select failed", tab=obj.session_id, terminal="iterm2")
                return False
        await obj.async_activate(select_tab=True, order_window_front=True)
        await app.async_activate(raise_all_windows=False, ignoring_other_apps=True)
        log("remote_raise", host=host.name, pane=row["pane"], ok=True, tab=obj.session_id, terminal="iterm2")
        return True

    if not command:
        log("remote_raise", host=host.name, pane=row["pane"], ok=False, why="no attach command")
        return False

    if pref == "wezterm" or app is None:
        use_wezterm = True
    elif pref == "iterm2":
        use_wezterm = False
    else:
        wz_has_host = host_in_wezterm or any(
            remote_tabs.get(sid, "").startswith(f"{host.name}:") for sid in live_wz_sids
        )
        wz_front = bool(wz_gui_pid) and await asyncio.to_thread(wezterm_cli.is_frontmost)
        use_wezterm = bool(wz_has_host or wz_front)

    if use_wezterm:
        focused_wp = next((p for p in wz_panes if p.sid == wz_focused_sid and p.workspace == wz_active_ws), None)
        any_vis = focused_wp or next((p for p in wz_panes if p.workspace == wz_active_ws), None)
        win_id = any_vis.window_id if any_vis is not None else None
        spawned = await wezterm_cli.spawn_tab(window_id=win_id, workspace=wz_active_ws, sock_info=sock_info)
        if spawned is not None:
            new_sid, new_pane_id = spawned
            await asyncio.sleep(0.5)  # let the new shell start, so it reads the typed text at its prompt
            bound_new = (sock_info if (sock_info and wezterm_cli.parse_sid(new_sid)
                                       and sock_info[1] == wezterm_cli.parse_sid(new_sid)[0]
                                       and wezterm_cli.pid_alive(sock_info[1]))
                         else wezterm_cli.socket_for_sid(new_sid))
            if bound_new is None:
                log("remote_raise", host=host.name, pane=row["pane"], ok=False,
                    why="wezterm gui gone", tab=new_sid, terminal="wezterm")
                return False
            if not await wezterm_cli.send_text(new_pane_id, command + "\n",
                                               sock_info=bound_new, require_socket=True):
                log("remote_raise", host=host.name, pane=row["pane"], ok=False,
                    why="wezterm send-text failed", tab=new_sid, terminal="wezterm")
                return False
            remote_tabs[new_sid] = tag
            wezterm_cli.save_remote_tabs(remote_tabs)
            if not await wezterm_cli.activate_pane(new_pane_id, sock_info=bound_new, require_socket=True):
                log("remote_raise", host=host.name, pane=row["pane"], ok=False,
                    why="wezterm activate-pane failed", tab=new_sid, terminal="wezterm")
                return False
            log("remote_raise", host=host.name, pane=row["pane"], ok=True, tab=new_sid, terminal="wezterm")
            return True
        if app is None or pref == "wezterm":
            log("remote_raise", host=host.name, pane=row["pane"], ok=False, why="wezterm spawn failed")
            return False

    window = app.current_terminal_window
    if window is not None:
        it_target = (await window.async_create_tab()).current_session
    else:
        window = await iterm2.Window.async_create(app.connection)
        it_target = window.current_tab.current_session
    await it_target.async_set_variable(REMOTE_VAR, tag)
    remote_tabs[it_target.session_id] = tag
    await asyncio.sleep(0.5)  # let the new shell start, so it reads the typed text at its prompt
    await it_target.async_send_text(command + "\n")
    await it_target.async_activate(select_tab=True, order_window_front=True)
    await app.async_activate(raise_all_windows=False, ignoring_other_apps=True)
    log("remote_raise", host=host.name, pane=row["pane"], ok=True, tab=it_target.session_id, terminal="iterm2")
    return True


def remote_panel_rows(hosts, now, started, focus_tag, last_focus, pins, done_at, notified, notify_reset):
    """Panel rows of the remote hosts' agents. Claude's status file has no "done": a remote agent
    that went from working to idle shows as done until the person looks at it (focus or click)."""
    out = []
    for rank, h in enumerate(hosts):
        fresh = h.fresh_rows(now)
        order = remote_order(rank, fresh)
        for key, r in fresh.items():
            sid = f"{h.name}:{key}"
            state = r["state"]
            if state == states.WORKING:
                done_at[sid] = None
            elif state == states.IDLE and sid in done_at and done_at[sid] is None:
                done_at[sid] = r["since"]  # seen working, now idle: the turn is done
            focused = bool(focus_tag) and focus_tag == f"{h.name}:{r['tmux_session']}" and r["active"]
            if focused:
                last_focus[sid] = now
            lf = last_focus.setdefault(sid, started if r["since"] < started - 60 else 0.0)
            if state == states.IDLE and done_at.get(sid) and lf < done_at[sid]:
                state = states.DONE
            done_at.setdefault(sid, None if state == states.WORKING else 0.0)
            resets = r.get("resets_at")
            if (notify_reset and state == states.WAITING and isinstance(resets, (int, float)) and resets <= now
                    and (sid, resets) not in notified):
                notified.add((sid, resets))
                notify("Agent can continue", f"{r['name']} ({h.name}): the usage limit is over")
                log("limit_reset_notify", session=sid)
            out.append({"session": sid, "name": r["name"], "agent": r["agent"], "state": state, "cwd": r["cwd"],
                        "detail": r.get("detail", ""), "question": r.get("question"), "resets_at": resets,
                        "since": r["since"], "last": r["since"], "buried": False, "focused": focused,
                        "pinned": sid in pins, "model": r.get("model"), "cpu": r.get("cpu"),
                        "mem_mb": r.get("mem_mb"), "hot": False, "quota": r.get("quota"), "status": r.get("status"),
                        "bus": r.get("bus"),
                        "unseen": state == states.DONE and not focused and lf < r["since"],
                        "host": h.name, "place": f"{r['tmux_session']}:{r['window']}", "order": order[key]})
    return out


async def restore_all(app):
    """Newest bury first: each saved index is exact for the window as it was at that bury."""
    buried = load_buried()
    for sid, info in sorted(buried.items(), key=lambda kv: kv[1].get("ts", 0), reverse=True):
        await wait_keyboard_quiet(5)  # run.sh stop waits up to 120 s
        ok = await unbury(app, sid, info)
        log("restore", session=sid, found=ok)
        buried.pop(sid)
        save_buried(buried)


def new_remote_runtime(shared_hosts=False):
    return {"done": {}, "notified": set(), "last_focus": {}, "hosts": None, "shared_hosts": bool(shared_hosts)}


def _acquire_remote_hosts(rt):
    """Return `(hosts, owns_hosts)`. When `rt['shared_hosts']` is True (`run_reconnecting`),
    hosts start once and keep scanning across mode transitions and failed iTerm2 connect retries."""
    if rt is not None and rt.get("shared_hosts"):
        if not rt.get("hosts"):  # none yet, or none in config.json at the last look
            hosts = remote.load_hosts(states.load_config(), log=log)
            for h in hosts:
                h.start()
            rt["hosts"] = hosts
        return rt["hosts"], False
    hosts = remote.load_hosts(states.load_config(), log=log)
    for h in hosts:
        h.start()
    return hosts, True


def stop_remote_runtime(rt):
    hosts = (rt or {}).get("hosts")
    if hosts:
        for h in hosts:
            h.stop()
        rt["hosts"] = None


async def run(conn, args, remote_rt=None):
    app = await iterm2.async_get_app(conn)
    if args.restore:
        await restore_all(app)
        return
    cfg = Config(n_active=args.n, idle_park_s=args.idle_min * 60, working_park_s=args.working_park_s,
                 cap_grace_s=args.cap_grace_min * 60)
    focus = Focus()
    await focus.refresh(app)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)

    started = time.time()
    # Last focus and state start of each tab, from before a restart (activity.py): a tab with
    # them keeps its real last activity, so a restart does not make every tab look recent.
    saved_focus, saved_since = activity.load(started)
    rt = new_remote_runtime() if remote_rt is None else remote_rt
    merged_focus = dict(saved_focus)
    for k, ts_val in rt["last_focus"].items():
        if ts_val > merged_focus.get(k, 0.0):
            merged_focus[k] = ts_val
    known = set(merged_focus)
    last_focus, pinned, last_sig = merged_focus, {}, None
    activity_ts = started
    # Pins and hides, saved by tab and agent session: they come back after an iTerm2 restore.
    pins = load_pins()
    hidden = load_hidden()  # session -> its state when the person hid it (panel): buried until that changes
    # The sessions open before a restart: saved each change; offered once at a start (reopen.py).
    saver, offer = reopen.Recorder(), reopen.Offer()
    # Time the Mac slept (lid closed): idle times leave it out (sleeps.py).
    slept = sleeps.Sleeps()
    last_sleep = sleeps.kernel_last_sleep()
    if last_sleep:
        slept.add(*last_sleep)
    slept.observe(time.time())
    offer.expire(started)
    reopen_on = not (isinstance(states.load_config().get("daemon"), dict)
                     and states.load_config()["daemon"].get("reopen") is False)
    reopen_at = started + reopen.CHECK_AFTER_S if reopen_on and saver.prev else None
    deferring = False  # automatic unburies wait while the person types
    since = dict(saved_since)  # session -> (state, time the daemon first saw that state)
    names, names_ts = {}, 0.0
    tab_titles = {}  # session -> (time read, title from its transcript): for a placeholder tab name
    models = {}  # session -> (time read, model or None)
    commands_ts, job_pids = 0.0, {}  # iTerm2 session -> its foreground job (from the usage scan)
    usage, hot, hot_since, usage_ts = {}, {}, {}, 0.0  # session -> (cpu, MB) / bool / time hot began
    codex_paths, codex_ts = {}, 0.0  # Codex session ID -> its session file
    agy_ts, claude_ts = 0.0, 0.0
    quotas, quota_ts = {}, 0.0  # session -> usage limits of its agent (quota.py)
    subs, subs_ts, held, listed = {}, 0.0, set(), []  # session -> its subagents (subagents.py)
    statuses = {}  # session -> model, effort and context use of its agent session (quota.py)
    daemon_cfg = states.load_config().get("daemon")
    notify_reset = not (isinstance(daemon_cfg, dict) and daemon_cfg.get("notify_limit_reset") is False)
    update_on = states.load_config().get("update_check") is True
    update = load_update() if update_on else {}
    update_ts = update.get("checked", 0.0) if isinstance(update.get("checked"), (int, float)) else 0.0
    seed_checked, seed_ts = {}, 0.0
    hosts, owns_hosts = _acquire_remote_hosts(rt)
    remote_tabs = wezterm_cli.load_remote_tabs()
    remote_done, remote_notified = rt["done"], rt["notified"]
    wz_focus = new_wz_focus_state()
    bus_tasks = set()
    bus_notice = [None]
    log("start", apply=args.apply, n=cfg.n_active, cap_grace_s=cfg.cap_grace_s, idle_park_s=cfg.idle_park_s,
        working_park_s=cfg.working_park_s, remote=[h.name for h in hosts])
    try:
        while not stop.is_set():
            now = time.time()
            t0 = time.monotonic()
            parts = {}  # seconds per part of this tick, logged only when the tick is slow
            found = slept.observe(now)
            if found:
                log("slept", start=round(found[0], 1), end=round(found[1], 1), s=round(found[1] - found[0]))
            await app.async_refresh()
            await focus.refresh(app)
            parts["refresh"] = time.monotonic() - t0
            if now - seed_ts > SEED_SCAN_S:
                t = time.monotonic()
                await seed_agents(app, states.read_states(), seed_checked)
                live = {s.session_id for w in app.terminal_windows for t in w.tabs for s in t.all_sessions}
                live |= {s.session_id for s in app.buried_sessions}
                if live:  # an empty list may be an iTerm2 hiccup: delete nothing then
                    for sid in states.prune_states(live):
                        log("state_pruned", session=sid)
                parts["seed"] = time.monotonic() - t
                seed_ts = now
            real = states.read_states()
            if now - subs_ts > SUBAGENT_SCAN_S:
                subs_ts = now
                subs = await asyncio.to_thread(subagents.scan, {s: real[s] for s in listed if s in real}, now)
            recs = subagents.overlay(real, subs)  # write state files only from real, not from recs
            now_held = {sid for sid, r in recs.items() if r is not real[sid]}
            for sid in now_held ^ held:
                log("subagents_hold" if sid in now_held else "subagents_release", session=sid)
            held = now_held
            where, counts = layout(app)
            buried_now = {s.session_id for s in app.buried_sessions}
            ours = load_buried()

            # The person unburied one of ours by hand: pin it until its state changes.
            for sid in list(ours):
                if sid not in buried_now:
                    ours.pop(sid)
                    if sid in recs:
                        pinned[sid] = recs[sid].get("state")
                    if sid in where:  # shown by hand; a tab that is gone (iTerm2 restore) keeps its mark
                        hidden.pop(sid, None)
                    log("manual_unbury", session=sid)
            save_buried(ours)
            for sid in list(pinned):
                if recs.get(sid, {}).get("state") != pinned[sid]:
                    pinned.pop(sid)
            # A restored tab has a new ID: move its marks to it (by agent session).
            live = set(where) | buried_now
            if live:  # an empty list may be an iTerm2 hiccup: move or drop nothing then
                pins.sync(real, live, now, keep=remote.split_sid)
                hidden.sync(real, live, now, moved=rest_state_moved)
            for sid in list(hidden):
                if sid not in live or sid not in real:
                    continue  # gone, or not found again yet (sync drops it after marks.GONE_S); no record yet (reopen)
                state = real.get(sid, {}).get("state")
                if state != hidden[sid]:
                    hidden.pop(sid)  # it waits, ends its turn, or starts work: show it by the rules
                    if state == states.IDLE:
                        pinned[sid] = state  # a turn that ends in idle (seeded Claude, Codex abort): show it too
                    log("hide_end", session=sid, state=state)

            if pending_requests():
                t = time.monotonic()
                await handle_requests(app, ours, last_focus, hosts, remote_tabs, hidden, focus, args.apply, pins,
                                      offer, real, bus_tasks=bus_tasks, bus_notice=bus_notice)
                parts["requests"] = time.monotonic() - t
                await app.async_refresh()
                await focus.refresh(app)
                where, counts = layout(app)
                buried_now = {x.session_id for x in app.buried_sessions}

            if focus.session and focus.app_active:
                last_focus[focus.session] = now
            tabs, release = [], []
            for sid in ours:
                if sid not in recs or recs[sid].get("state") == states.ENDED:
                    release.append(sid)  # agent gone or state unknown: give the tab back
            for sid, r in recs.items():
                if r.get("state") == states.ENDED or sid in release:
                    continue
                selected = False
                if sid in where:
                    win, tab, n_sessions, _ = where[sid]
                    if n_sessions > 1:
                        continue  # split panes: not managed in POC 1
                    window, is_buried = win.window_id, False
                    selected = win.current_tab is not None and win.current_tab.tab_id == tab.tab_id
                elif sid in ours:
                    window, is_buried = ours[sid]["window"], True
                else:
                    continue  # closed, or buried by the person
                state_since, lf = rule_times(sid, r, since, last_focus, known, sid in ours, started)
                tabs.append(Tab(session=sid, window=window, state=r["state"], state_ts=r["ts"],
                                buried=is_buried, focused=focus.has(sid), last_focus_ts=lf,
                                pinned=pinned.get(sid) == r["state"] or sid in pins, state_since=state_since,
                                selected=selected, hidden=sid in hidden))

            if now - activity_ts > activity.SAVE_S:
                activity_ts = now
                try:
                    activity.save(last_focus, since, now)
                except OSError as e:
                    log("activity_save_failed", error=str(e))
            # Panel snapshot: every live agent tab, visible or buried (also split tabs).
            listed = [sid for sid, r in recs.items() if r.get("state") != states.ENDED
                      and (sid in where or sid in buried_now)]
            if now - names_ts > NAME_REFRESH_S or any(sid not in names for sid in listed):
                t = time.monotonic()
                claude_ids = {sid: recs[sid].get("agent_session") for sid in listed
                              if recs[sid].get("agent") == "claude" and recs[sid].get("agent_session")}
                claude_names = agents.claude_titles(claude_ids.values()) if claude_ids else {}
                for sid in listed:
                    session = app.get_session_by_id(sid)
                    if session is not None:
                        names[sid] = clean_name(await session.async_get_variable("autoName"))
                    if sid in claude_ids and claude_ids[sid] in claude_names:
                        cname, csrc = claude_names[claude_ids[sid]]
                        if csrc == "user" or names.get(sid) in agents.PLACEHOLDER_NAMES:
                            names[sid] = cname
                    if names.get(sid) in agents.PLACEHOLDER_NAMES and recs[sid].get("agent_session"):
                        if now - tab_titles.get(sid, (0, ""))[0] > MODEL_REFRESH_S:
                            tab_titles[sid] = (now, await asyncio.to_thread(
                                search.session_title, recs[sid].get("agent", ""), recs[sid]["agent_session"]))
                        names[sid] = tab_titles[sid][1]  # "": the panel shows the folder name
                agy = {sid: recs[sid].get("agent_session") for sid in listed if recs[sid].get("agent") == "agy"}
                if agy:  # agy's terminal title is fixed: use its conversation title, else the first prompt
                    roots = agents.agy_roots(recs[sid] for sid in agy)
                    titles = agents.agy_titles(agy.values(), roots=roots)
                    for sid, conversation in agy.items():
                        name = titles.get(conversation) or agents.agy_first_prompt(conversation, roots=roots)
                        if name:
                            names[sid] = name
                        elif names.get(sid) in ("agi", "agy"):
                            names[sid] = ""  # no title yet: let the panel show the folder name
                codex = {sid: recs[sid].get("agent_session") for sid in listed
                         if recs[sid].get("agent") == "codex" and recs[sid].get("agent_session")}
                if codex:  # Codex /rename writes thread_name to ~/.codex/session_index.jsonl
                    ctitles = agents.codex_titles(codex.values())
                    for sid, aid in codex.items():
                        if aid in ctitles:
                            names[sid] = ctitles[aid]
                names_ts = now
                parts["names"] = time.monotonic() - t
            # The open sessions, saved for a reopen after a restart; and the offer of the last restart.
            order = {w.window_id: i for i, w in enumerate(windows(app))}
            saved = []
            for sid in listed:
                window, index = (where[sid][0].window_id, where[sid][3]) if sid in where else (
                    ours.get(sid, {}).get("window", ""), ours.get(sid, {}).get("index", 0))
                e = reopen.entry(real.get(sid, recs[sid]), names.get(sid), window, index,
                                 pinned=sid in pins, hidden=hidden[sid] if sid in hidden else None, tab=sid)
                if e:
                    saved.append(e)
            saved.sort(key=lambda e: (order.get(e["window"], len(order)), e["window"], e["index"]))
            saver.update(saved, now)
            offer.expire(now)
            if offer.sessions:  # reopened by hand (search, Closed): a hook event in this run
                offer.drop({(recs[s].get("agent"), recs[s].get("agent_session")) for s in listed
                            if recs[s].get("ts", 0) > started})
            if reopen_at is not None and now >= reopen_at:
                reopen_at = None
                live_keys = {(recs[s].get("agent"), recs[s].get("agent_session")) for s in listed}
                found = await asyncio.to_thread(reopen.missing, saver.prev, live_keys)
                new = offer.merge(found, saver.ended, now)
                log("reopen_offer", n=len(new), before=len(saver.prev), ended=saver.ended)
            if update_on and now - update_ts > UPDATE_EVERY_S:
                found = await asyncio.to_thread(check_update)
                # A failed check (no network after wake, for example) is tried again in an hour.
                update_ts = now if found else now - UPDATE_EVERY_S + 3600
                if found:
                    update = found
                    tmp = UPDATE_FILE.with_suffix(".tmp")
                    tmp.write_text(json.dumps(update))
                    tmp.replace(UPDATE_FILE)
                log("update_check", ok=found is not None, available=bool(found and found["available"]))
            if now - codex_ts > CODEX_SCAN_S:
                codex_ts = now
                for sid in listed:
                    rec = real.get(sid, recs[sid])
                    if rec.get("agent") != "codex" or rec.get("state") != states.WORKING or not rec.get("agent_session"):
                        continue
                    aid = rec["agent_session"]
                    if not codex_paths.get(aid):
                        codex_paths[aid] = states.codex_rollout(aid)
                    new = codex_turn_update(rec, codex_paths[aid], now)
                    latest = states.read_state(sid) or {}
                    if new and latest.get("ts") == rec.get("ts"):  # no newer hook event meanwhile
                        states.write_state(sid, new)
                        recs[sid] = new
                        log("codex_turn_end", session=sid, state=new["state"], detail=new["detail"],
                            resets_at=new.get("resets_at"))
                # The usage limit is over: tell the person once (the agent does not go on by itself).
                for sid in listed:
                    rec = recs[sid]
                    resets = rec.get("resets_at")
                    if (notify_reset and rec.get("state") == states.WAITING and isinstance(resets, (int, float))
                            and resets <= now and not rec.get("reset_notified")):
                        latest = states.read_state(sid) or {}
                        if latest.get("ts") == rec.get("ts"):
                            recs[sid] = {**rec, "reset_notified": True}
                            states.write_state(sid, recs[sid])
                            notify("Agent can continue", f"{names.get(sid) or rec.get('cwd') or sid}: the usage limit is over")
                            log("limit_reset_notify", session=sid)
            if now - agy_ts > AGY_SCAN_S:
                agy_ts = now
                agy_rows = [sid for sid in listed if recs[sid].get("agent") == "agy" and recs[sid].get("agent_session")]
                agy_roots = agents.agy_roots(recs[sid] for sid in agy_rows)
                tree = await asyncio.to_thread(agents.agy_tree, agy_roots) if agy_rows else {}
                for sid in agy_rows:
                    rec = recs[sid]
                    root, sub = agents.agy_root(rec["agent_session"], tree)
                    if sub and (states.read_state(sid) or {}).get("ts") == rec.get("ts"):
                        rec = recs[sid] = {**rec, "agent_session": root}  # linked to a sub-agent before: fix
                        states.write_state(sid, rec)
                        log("agy_main", session=sid, agent_session=root)
                    by_us = rec.get("event") in ("agy_waiting", "agy_waiting_status")
                    st = quota.session_status("agy", root)
                    st_ts = st.get("ts") if isinstance(st, dict) and isinstance(st.get("ts"), (int, float)) else None
                    rec_ts = rec.get("ts", 0) if isinstance(rec.get("ts"), (int, float)) else 0
                    fresh_pending = (isinstance(st, dict) and st.get("tool_confirmation_pending") is True
                                     and st_ts is not None and st_ts >= rec_ts and now - st_ts <= subagents.AGY_FRESH_S)
                    if not (rec.get("state") == states.WORKING or by_us or fresh_pending):
                        continue
                    idle = agents.agy_idle(root, tree)
                    if (not by_us and not fresh_pending and now - rec.get("ts", now) > AGY_IDLE_S and idle
                            and (states.read_state(sid) or {}).get("ts") == rec.get("ts")):
                        # No Stop seen (or a late PostToolUse after it), and agy says the turn is over.
                        rec = recs[sid] = {**rec, "state": states.DONE, "detail": "", "event": "agy_idle", "ts": now}
                        states.write_state(sid, rec)
                        log("agy_idle", session=sid)
                        continue
                    step, asker = None, root
                    for cid in agents.agy_running_family(root, tree):  # a sub-agent can ask too
                        step = await asyncio.to_thread(agents.agy_waiting_step, cid, agy_roots)
                        if step:
                            asker = cid
                            break
                    if (states.read_state(sid) or {}).get("ts") != rec.get("ts"):
                        continue  # a hook wrote meanwhile
                    new = agy_waiting_update(rec, step, asker, root, st, idle, now)
                    if not new:
                        continue
                    states.write_state(sid, new)
                    real[sid] = new
                    recs[sid] = subagents.overlay({sid: new}, subs)[sid]
                    subs_ts = 0.0  # refresh subagent waiting badges on next tick
                    log("agy_prompt", session=sid, state=new["state"], detail=new["detail"])
            if now - claude_ts > CLAUDE_SCAN_S:
                claude_ts = now
                for sid in listed:
                    rec = real.get(sid)
                    if not rec or rec.get("agent") != "claude" or rec.get("state") not in (states.WORKING, states.WAITING):
                        continue
                    pid = job_pids.get(sid)
                    if not pid:
                        session = app.get_session_by_id(sid)
                        pid = as_pid(await session.async_get_variable("jobPid")) if session is not None else None
                    new = agents.claude_status_update(rec, claude_session(pid), now) if pid else None
                    if new and (states.read_state(sid) or {}).get("ts") == rec.get("ts"):  # no hook event meanwhile
                        states.write_state(sid, new)
                        real[sid] = new
                        recs[sid] = subagents.overlay({sid: new}, subs)[sid]  # running subagents: idle shows working
                        log("claude_status", session=sid, state=new["state"], detail=new["detail"],
                            was=rec.get("state"))
            if now - usage_ts > USAGE_SCAN_S:
                t = time.monotonic()
                table = await asyncio.to_thread(process_table)
                children = child_map(table)
                for sid in listed:
                    session = app.get_session_by_id(sid)
                    pid = job_pids[sid] = as_pid(await session.async_get_variable("jobPid")) if session is not None else None
                    if pid:
                        usage[sid] = tree_usage(table, pid, children)
                        hot[sid] = hot_update(hot_since, sid, recs[sid]["state"], usage[sid][0], now,
                                              args.cpu_hot_pct, args.cpu_hot_min)
                usage_ts = now
                parts["usage"] = time.monotonic() - t
            if now - commands_ts > COMMANDS_SCAN_S:
                commands_ts = now
                # After the usage scan (it reads each tab's job). Codex runs its hooks in its
                # app-server, not under the tab's codex: link tab job and session here.
                found = {recs[sid]["agent_session"]: (recs[sid]["agent"], job_pids[sid]) for sid in listed
                         if recs[sid].get("agent") in ("codex", "agy") and recs[sid].get("agent_session")
                         and job_pids.get(sid)}
                await asyncio.to_thread(commands.remember, {**found, **agents.running_claude()})
            for sid in listed:
                if now - models.get(sid, (0, None))[0] > MODEL_REFRESH_S:
                    path = search.transcript(recs[sid].get("agent", ""), recs[sid].get("agent_session"))
                    # agy names its model in each hook event (no transcript lookup here)
                    models[sid] = (now, search.transcript_model(path) if path else recs[sid].get("model"))
            if now - quota_ts > QUOTA_SCAN_S:
                quota_ts = now
                # Limits are per account: Claude and Codex rows show the newest data any of their tabs
                # has; agy limits depend on the model. A Claude or agy session's status file names its
                # account (AGENT_HOVER_ACCOUNT, quota_tee.py); none is the default account.
                codex_q = None
                for sid in listed:
                    aid = recs[sid].get("agent_session")
                    if recs[sid].get("agent") == "codex" and aid:
                        if not codex_paths.get(aid):
                            codex_paths[aid] = states.codex_rollout(aid)
                        q = quota.codex_quota_file(codex_paths[aid]) if codex_paths[aid] else None
                        if q and (codex_q is None or (q["ts"] or 0) > (codex_q["ts"] or 0)):
                            codex_q = q
                statuses = {}
                for sid in listed:
                    agent, aid = recs[sid].get("agent"), recs[sid].get("agent_session")
                    if agent == "codex" and codex_paths.get(aid):
                        statuses[sid] = quota.codex_status_file(codex_paths[aid])
                    elif agent in ("claude", "agy"):
                        statuses[sid] = quota.session_status(agent, aid)
                quota.prune_status(now)
                states.prune_codex_subagents(now)
                quotas = row_quotas(listed, recs, statuses, models, codex_q)
            if hosts:
                if focus.session and focus.app_active and app.get_session_by_id(focus.session):
                    focus_tag = await remote_tag(app.get_session_by_id(focus.session), remote_tabs)
                elif not focus.app_active:
                    focus_tag = await wezterm_focus_tag(hosts, remote_tabs, wz_focus, now)
                else:
                    focus_tag = ""
            else:
                focus_tag = ""
            orders = tab_order([w.window_id for w in windows(app)],
                               {sid: (w.window_id, i, [x.session_id for x in t.all_sessions].index(sid))
                                for sid, (w, t, _, i) in where.items()}, ours)
            far_rows = remote_panel_rows(hosts, now, started, focus_tag, last_focus, pins, remote_done,
                                         remote_notified, notify_reset)
            bus_nodes, bus_remote_raw = bus.load_snapshot(now=now)
            bus_info = bus.match_rows(listed, recs, bus_nodes)
            bus_remote = bus.panel_remote_sessions(bus_remote_raw, far_rows)
            write_panel([{"session": sid, "name": names.get(sid) or Path(recs[sid].get("cwd") or "?").name,
                          "agent": recs[sid].get("agent", ""), "state": recs[sid]["state"],
                          "cwd": recs[sid].get("cwd") or "",
                          "detail": recs[sid].get("detail", ""),
                          "question": recs[sid].get("question") if recs[sid]["state"] == states.WAITING else None,
                          "resets_at": recs[sid].get("resets_at") if recs[sid]["state"] == states.WAITING else None,
                          "since": since.get(sid, (None, recs[sid]["ts"]))[1],
                          "last": recs[sid]["ts"],
                          "buried": sid in buried_now, "focused": focus.has(sid),
                          "pinned": sid in pins, "hidden": sid in hidden, "model": models.get(sid, (0, None))[1],
                          "cpu": usage.get(sid, (None, None))[0], "mem_mb": usage.get(sid, (None, None))[1],
                          "hot": hot.get(sid, False), "quota": quotas.get(sid), "status": statuses.get(sid),
                          "subagents": subs.get(sid), "bus": bus_info.get(sid),
                          "order": orders.get(sid) or [LOCAL_END, 0, 0],
                          "unseen": recs[sid]["state"] == states.DONE and not focus.has(sid)
                                    and last_focus.get(sid, 0) < recs[sid]["ts"]} for sid in listed] + far_rows,
                        args.apply, update=bool(update_on and update.get("available")),
                        reopen_offer=offer.panel() if reopen_on else None, asleep=slept.asleep,
                        bus_leads=bus.live_leads(bus_nodes, bus_remote_raw),
                        bus_team_names=bus.live_team_names(bus_nodes),
                        bus_available=bool(bus.bus_cli()),
                        bus_remote=bus_remote,
                        bus_notice=bus_notice[0])

            d = decide(tabs, now, cfg, focus.changed_ts, counts, asleep=slept.asleep)
            for sid in release:
                d.unbury.append(sid)
                d.reasons[sid] = "raise: agent ended or state unknown"
            sig = (tuple(d.bury), tuple(d.unbury))
            if (d.bury or d.unbury) and sig != last_sig:
                log("decide", apply=args.apply, bury=d.bury, unbury=d.unbury, reasons=d.reasons,
                    lag_s={s: round(now - recs[s]["ts"], 2) for s in d.unbury if s in recs},
                    focused=focus.session, app_active=focus.app_active,
                    focus_changed_s_ago=round(now - focus.changed_ts, 1))
            last_sig = sig
            unbury_now, bury_now = d.unbury, d.bury
            if args.apply and d.unbury and keyboard_idle_s() < TYPING_QUIET_S:
                if not deferring:
                    log("defer_unbury", sessions=d.unbury, keyboard_idle_s=round(keyboard_idle_s(), 1))
                # Also wait with the buries that only make room for them: if the raise never
                # comes (an unseen tab's protection ends while the person types), both stay hidden.
                deferring, unbury_now = True, []
                bury_now = [sid for sid in d.bury if sid not in d.for_room]
            else:
                deferring = False
            if args.apply and (unbury_now or bury_now):
                t = time.monotonic()
                for sid in unbury_now:
                    await unbury(app, sid, ours.get(sid, {}))
                    ours.pop(sid, None)
                    save_buried(ours)
                for sid in bury_now:
                    await bury(app, sid, focus, ours, d.reasons.get(sid, ""), selected_ok=sid in hidden)
                parts["act"] = time.monotonic() - t
            tick_s = time.monotonic() - t0
            if tick_s > SLOW_TICK_S:
                log("slow_tick", s=round(tick_s, 2), parts={k: round(v, 2) for k, v in parts.items()},
                    sessions=len(where), buried=len(buried_now))
            for _ in range(int(TICK_S / 0.2)):  # wake early for a panel click
                try:
                    await asyncio.wait_for(stop.wait(), 0.2)
                except asyncio.TimeoutError:
                    pass
                if stop.is_set() or pending_requests():
                    break
    finally:  # also when run_watched cancels this task: iTerm2 went away
        await cancel_wz_focus_tasks(wz_focus)
        if owns_hosts:
            for h in hosts:
                h.stop()
        rt["last_focus"].update(last_focus)
        try:  # the next start (an update, a restart) goes on with these times
            activity.save(last_focus, since, time.time())
        except OSError:
            pass
    if args.apply:
        await restore_all(app)
    log("stop")


LOST = "iterm2-lost"  # run_watched's result when the iTerm2 connection closed
WATCH_S = 2.0


def connection_closed(conn):
    ws = conn.websocket
    return ws is None or ws.closed


async def run_watched(conn, args, remote_rt=None):
    """Run run() and watch the websocket. When iTerm2 quits (or the connection drops), the
    library's reader task dies and every pending API call waits forever: run() would hang with
    a live pid. So cancel run() then, and return LOST: main() connects again."""
    sig_params = run.__code__.co_varnames[:run.__code__.co_argcount] if hasattr(run, "__code__") else ()
    coro = run(conn, args, remote_rt=remote_rt) if "remote_rt" in sig_params else run(conn, args)
    task = asyncio.ensure_future(coro)
    while not task.done():
        await asyncio.wait({task}, timeout=WATCH_S)
        if not task.done() and connection_closed(conn):
            task.cancel()
            try:
                await task
            except BaseException:  # noqa: BLE001 - the cancel, or an error from the dead link
                pass
            drop_signal_handlers()
            return LOST
    if not task.cancelled() and task.exception() is not None and connection_closed(conn):
        log("iterm2_lost_error", error=repr(task.exception())[:200])
        drop_signal_handlers()
        return LOST  # a call on the dead link raised instead of hanging
    return task.result()


def drop_signal_handlers():
    """Remove the SIGTERM and SIGINT handlers that run() set on this loop. The iterm2 library
    makes a new loop for the next connect and never closes this one: a handler left here
    swallows SIGTERM, so "./run.sh stop" could not stop a daemon that waits for iTerm2."""
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.remove_signal_handler(sig)


LOGIN_WATCH_S = 5.0  # how often the login watch looks at loginwindow
LOGIN_GRACE_S = 30.0  # after its SIGTERM, the time the daemon gets to stop by itself


def login_window_pids():
    """PIDs of this user's loginwindow (its GUI login session): a set, empty when there is
    none, or None when the process list cannot be read (pgrep error)."""
    try:
        r = subprocess.run(["pgrep", "-x", "-u", str(os.getuid()), "loginwindow"],
                           capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode not in (0, 1):  # 1: no match; other codes: pgrep failed
        return None
    return {int(x) for x in r.stdout.split() if x.isdigit()}


def watch_login(start, pids=login_window_pids, sleep=time.sleep, kill=os.kill, exit_=os._exit):
    """Block until the login session in which the daemon started ends, then end the daemon.
    After a logout (also one that a WindowServer crash forces) this process lives on outside
    any GUI session: it cannot reach the new iTerm2, the iterm2 library's connect retry runs
    osascript twice a second forever, and the supervisor of the next login thinks the daemon
    runs. SIGTERM first: a connected run() stops in its normal way, and in the connect retry
    (no handler) it ends the process. If the daemon still runs LOGIN_GRACE_S later: exit."""
    while True:
        sleep(LOGIN_WATCH_S)
        now = pids()
        if now is not None and not (now & start):
            break
    log("login_session_ended", was=sorted(start), now=sorted(now))
    kill(os.getpid(), signal.SIGTERM)
    sleep(LOGIN_GRACE_S)
    log("login_session_exit")
    exit_(0)


def start_login_watch():
    """Start watch_login in a thread, or do nothing without a GUI login (a start over ssh)."""
    start = login_window_pids()
    if not start:
        return None
    t = threading.Thread(target=watch_login, args=(start,), name="login-watch", daemon=True)
    t.start()
    return t


ITERM_RETRY_COOLDOWN_S = 5.0  # while remote_only runs, pause this long after a failed iTerm2 API connect


def iterm2_running():
    """True when the local iTerm2 application process is currently running.

    macOS `pgrep` hides ancestor processes unless `-a` is passed (matters when `./run.sh start`
    is launched from inside an iTerm2 tab).
    """
    try:
        return subprocess.run(["pgrep", "-a", "-x", "iTerm2"], capture_output=True, timeout=2).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def iterm2_api_enabled(home=None):
    """True when iTerm2's Python API (`EnableAPIServer`) is enabled and its Unix socket exists."""
    base = Path(home) if home is not None else wezterm_cli.real_home()
    pref = base / "Library" / "Preferences" / "com.googlecode.iterm2.plist"
    try:
        data = plistlib.loads(pref.read_bytes())
    except (OSError, plistlib.InvalidFileException, ValueError):
        return True  # unreadable prefs: let a single connect attempt check
    if not isinstance(data, dict) or not data.get("EnableAPIServer"):
        return False
    sock = base / "Library" / "Application Support" / "iTerm2" / "private" / "socket"
    return sock.exists()


def iterm2_connectable():
    return iterm2_running() and iterm2_api_enabled()


def try_run_iterm2_once(args, runner=None, remote_rt=None):
    """Run one non-retrying iTerm2 connection attempt.

    Returns `(True, result)` if the connection ran (`result == LOST` when iTerm2 later closed,
    else normal stop), or `(False, None)` immediately if iTerm2 refused/failed to connect so
    `run_remote_only` can keep remote monitoring alive without blocking.
    """
    conn = iterm2.Connection()
    try:
        fn = runner or (lambda c: conn.run_until_complete(c, retry=False))
        res = fn(lambda c: run_watched(c, args, remote_rt=remote_rt))
        return True, res
    except (ConnectionRefusedError, OSError, Exception) as e:  # noqa: BLE001 - fall back to remote_only
        log("iterm2_connect_deferred", error=repr(e)[:160])
        return False, None
    finally:
        if getattr(conn, "loop", None) is not None and not conn.loop.is_closed():
            try:
                conn.loop.close()
            except Exception:  # noqa: BLE001
                pass


async def run_remote_only(args, check_iterm=iterm2_connectable, retry_after=0.0, remote_rt=None):
    """Keep remote tmux rows (`gpubox`) and WezTerm interactions live while iTerm2 is unavailable.

    Hands off (`'iterm2-ready'`) once `check_iterm()` is True and `time.monotonic() >= retry_after`;
    returns `'stopped'` on SIGTERM/SIGINT.
    """
    rt = new_remote_runtime() if remote_rt is None else remote_rt
    hosts, owns_hosts = _acquire_remote_hosts(rt)
    if not hosts:
        return "no-hosts"
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    started = time.time()
    saved_focus, saved_since = activity.load(started)
    last_focus = dict(saved_focus)
    for k, ts_val in rt["last_focus"].items():
        if ts_val > last_focus.get(k, 0.0):
            last_focus[k] = ts_val
    remote_done, remote_notified = rt["done"], rt["notified"]
    activity_ts = started
    pins = load_pins()
    slept = sleeps.Sleeps()
    last_sleep = sleeps.kernel_last_sleep()
    if last_sleep:
        slept.add(*last_sleep)
    slept.observe(started)
    daemon_cfg = states.load_config().get("daemon")
    notify_reset = not (isinstance(daemon_cfg, dict) and daemon_cfg.get("notify_limit_reset") is False)
    update_on = states.load_config().get("update_check") is True
    update = load_update() if update_on else {}
    remote_tabs = wezterm_cli.load_remote_tabs()
    wz_focus = new_wz_focus_state()
    bus_notice = [None]
    log("start_remote_only", apply=args.apply, remote=[h.name for h in hosts])
    try:
        while not stop.is_set():
            if time.monotonic() >= retry_after and check_iterm():
                log("iterm2_detected")
                return "iterm2-ready"
            now = time.time()
            slept.observe(now)
            if pending_requests():
                await handle_requests(None, {}, last_focus, hosts, remote_tabs, apply=args.apply, pins=pins,
                                      bus_notice=bus_notice)
            focus_tag = await wezterm_focus_tag(hosts, remote_tabs, wz_focus, now)
            far_rows = remote_panel_rows(hosts, now, started, focus_tag, last_focus, pins, remote_done,
                                         remote_notified, notify_reset)
            if now - activity_ts > activity.SAVE_S:
                activity_ts = now
                rt["last_focus"].update(last_focus)
                try:
                    activity.save(last_focus, saved_since, now)
                except OSError:
                    pass
            bus_nodes, bus_remote_raw = bus.load_snapshot(now=now)
            bus_remote = bus.panel_remote_sessions(bus_remote_raw, far_rows)
            write_panel(far_rows, args.apply, update=bool(update_on and update.get("available")),
                        asleep=slept.asleep,
                        bus_leads=bus.live_leads(bus_nodes, bus_remote_raw),
                        bus_team_names=bus.live_team_names(bus_nodes),
                        bus_available=bool(bus.bus_cli()),
                        bus_remote=bus_remote,
                        bus_notice=bus_notice[0])
            for _ in range(int(TICK_S / 0.2)):
                try:
                    await asyncio.wait_for(stop.wait(), 0.2)
                except asyncio.TimeoutError:
                    pass
                if stop.is_set() or pending_requests():
                    break
    finally:
        await cancel_wz_focus_tasks(wz_focus)
        if owns_hosts:
            for h in hosts:
                h.stop()
        rt["last_focus"].update(last_focus)
        try:
            activity.save(last_focus, saved_since, time.time())
        except OSError:
            pass
    log("stop")
    return "stopped"


def run_reconnecting(args):
    """Connect to iTerm2 (or serve remote hosts via WezTerm while iTerm2 is closed or its API is off)."""
    retry_after = 0.0
    remote_rt = new_remote_runtime(shared_hosts=True)
    try:
        while True:
            if not _acquire_remote_hosts(remote_rt)[0]:
                if iterm2.run_until_complete(lambda conn: run_watched(conn, args, remote_rt=remote_rt), retry=True) != LOST:
                    return
                log("iterm2_lost")
                time.sleep(WATCH_S)
                continue
            if time.monotonic() < retry_after or not iterm2_connectable():
                ended = asyncio.run(run_remote_only(args, retry_after=retry_after, remote_rt=remote_rt))
                if ended == "stopped":
                    return
                if ended == "no-hosts":  # never loop without a pause
                    time.sleep(WATCH_S)
                    continue
                retry_after = 0.0
            connected, res = try_run_iterm2_once(args, remote_rt=remote_rt)
            if not connected:
                retry_after = time.monotonic() + ITERM_RETRY_COOLDOWN_S
                continue
            if res != LOST:
                return
            log("iterm2_lost")
            time.sleep(WATCH_S)
    finally:
        stop_remote_runtime(remote_rt)


DAEMON_DEFAULTS = {"n":("n_active", 5), "cap_grace_min": ("cap_grace_min", 5.0), "idle_min": ("idle_min", 20.0),
                   "working_park_s": ("working_park_s", 0.0),
                   "cpu_hot_pct": ("cpu_hot_pct", 50.0), "cpu_hot_min": ("cpu_hot_min", 2.0)}


def apply_config(args, config):
    """Fill the options not given as flags from config.json, then the built-in defaults.
    Also add config "agents": {"extra": [...]} to the agent names that seeding looks for."""
    daemon_cfg = config.get("daemon") if isinstance(config.get("daemon"), dict) else {}
    for attr, (key, default) in DAEMON_DEFAULTS.items():
        if getattr(args, attr) is None:
            value = daemon_cfg.get(key, default)
            setattr(args, attr, value if isinstance(value, (int, float)) else default)
    agents_cfg = config.get("agents") if isinstance(config.get("agents"), dict) else {}
    for name in agents_cfg.get("extra") or []:
        if isinstance(name, str) and name and name not in agents.AGENTS:
            agents.AGENTS.append(name)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--apply", action="store_true", help="really bury and unbury (default: dry run)")
    p.add_argument("--restore", action="store_true", help="unbury every session this tool buried, then exit")
    # Defaults come from config.json "daemon" (see config.example.json); a flag overrides it.
    p.add_argument("--n", type=int, help="max visible agent tabs (default 5)")
    p.add_argument("--cap-grace-min", type=float,
                   help="a tab used in the last N minutes is not parked by --n (default 5; 0: hard cap)")
    p.add_argument("--idle-min", type=float, help="park a seen done/idle tab after N minutes (default 20)")
    p.add_argument("--working-park-s", type=float,
                   help="park a working tab N s after it lost focus (default 120)")
    p.add_argument("--cpu-hot-pct", type=float,
                   help="mark an agent that is not working but uses this %% CPU or more (default 50; 0: off)")
    p.add_argument("--cpu-hot-min", type=float, help="... for this many minutes (default 2)")
    p.add_argument("--only-window", action="append", default=[],
                   help="manage only this iTerm2 window id (repeatable; for tests)")
    args = p.parse_args()
    apply_config(args, states.load_config())
    ONLY_WINDOWS.update(args.only_window)
    # One daemon (or restore) at a time: two would both edit buried.json.
    states.HOME.mkdir(mode=0o700, parents=True, exist_ok=True)
    states.HOME.chmod(0o700)  # state and logs hold commands and questions: this user only
    lock = open(states.HOME / "daemon.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit("agent-hover daemon already running (lock held). Use ./run.sh stop first.")
    if args.restore:
        iterm2.run_until_complete(lambda conn: run(conn, args))
    else:
        start_login_watch()
        run_reconnecting(args)


if __name__ == "__main__":
    main()
