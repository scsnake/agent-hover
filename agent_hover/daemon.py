"""agent-hover daemon: keep N active agent tabs in iTerm2; bury and unbury by agent state.

  uv run python -m agent_hover.daemon [--apply] [--n 5] [--cap-grace-min 5] [--idle-min 20] [--working-park-s 120]
  uv run python -m agent_hover.daemon --restore     # unbury every session this tool buried, then exit

Without --apply it only logs what it would do (dry run).
On SIGTERM / SIGINT it unburies every session it buried.
"""
import argparse
import asyncio
import contextlib
import ctypes
import fcntl
import json
import math
import os
import re
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from agent_hover import activity, agents, bus, commands, herdr_cli, marks, quota, remote, reopen, search, sleeps, states, subagents, trusted, wezterm_cli
from agent_hover.agents import (CLAUDE_SESSIONS, CLAUDE_STATUS, CODEX_PIDS, as_pid, child_map,  # noqa: F401
                               claude_session, clean_name, codex_main_rollout, codex_turn_update,
                               agy_conversation, agy_process_info, detect_agent, process_table, seed_record, title_state,
                               tree_usage, with_agy_session, with_claude_session, with_codex_session)
from agent_hover.backends import iterm2_backend
from agent_hover.backends.herdr_backend import (
    HerdrBackend,
    HerdrError,
    HybridBackend,
    _herdr_argv_tail,
    _is_hd_ssh_invocation,
    is_hd_ssh_client_cmdline,
    is_remote_herdr_client_cmdline,
)
from agent_hover.backends.iterm2_backend import ITerm2Backend, connection_closed, iterm2_api_enabled, iterm2_connectable  # noqa: F401
from agent_hover.backends.wezterm_backend import WezTermBackend, WezTermError
from agent_hover.rules import Config, Tab, decide

_ORIG_RUN_UNTIL_COMPLETE = iterm2_backend.run_until_complete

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
REQUEST_SOCK = states.HOME / "requests.sock"
_ORIG_REQUEST_SOCK = REQUEST_SOCK
SOL_LOCAL = 0
LOCAL_PEERPID = 0x002  # macOS <sys/un.h>: kernel-verified PID of AF_UNIX peer
MAX_IPC_LINE_BYTES = 65536
SAFE_FILE_ACTIONS = frozenset({"raise", "peek", "pin", "unpin", "hide", "reopen_dismiss", "dismiss_reopen"})
PANEL_FILE = states.HOME / "panel.json"
PEEK_FILE = states.HOME / "peek.json"  # last screen lines of one tab, for the panel's hover preview
PINS_FILE = states.HOME / "pins.json"  # tabs pinned in the panel: never parked (marks.py)
HIDDEN_FILE = states.HOME / "hidden.json"  # tabs hidden in the panel: buried until their state changes
SEED_SCAN_S = 5.0
ENDED_GRACE_S = 10.0  # an agent that wrote SessionEnd may still be the tab's job for a moment
QUOTA_SCAN_S = 30.0  # usage limits for the hover frame: local files only, no request
SUBAGENT_SCAN_S = 5.0  # running subagents keep a tab working: local files only
AGENT_GONE_S = 60.0  # a hook record with no agent in its tab this long: the agent quit without SessionEnd


def notify(title, text, timeout=5.0):
    """A macOS notification through osascript (local; the first one may ask to allow
    notifications for Script Editor in System Settings). Non-blocking, reaped, 5 s deadline."""
    script = f"display notification {json.dumps(text, ensure_ascii=False)} with title {json.dumps(title, ensure_ascii=False)}"

    def _run():
        try:
            proc = subprocess.Popen(
                ["osascript", "-e", script],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError:
            return
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                try:
                    proc.kill()
                except OSError:
                    pass
            try:
                proc.wait()
            except OSError:
                pass

    threading.Thread(target=_run, name="agent-hover-notify", daemon=True).start()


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


def _scan_codex_turn(sid, rec, path, now, codex_limit_seen):
    """Check one Codex rollout for an unhooked turn end (usage limit/error); returns `(new_rec, seen_key)` or `(None, None)`.

    For local Herdr Codex panes, also checks `herdr_sync` IDLE/DONE/blocked rows (since Herdr flips
    Codex out of WORKING within 1 s when a turn aborts on a usage limit), requiring a real numeric
    `completed_at` within 300 s and deduplicating per `(session_id, completed_at)` across both paths.
    """
    if rec.get("agent") != "codex" or not rec.get("agent_session") or not path:
        return None, None
    is_herdr = bool(states.HERDR_ID_RE.fullmatch(str(sid or "")))
    is_herdr_follow = (
        is_herdr
        and rec.get("event") == "herdr_sync"
        and (
            rec.get("state") in (states.IDLE, states.DONE)
            or (rec.get("state") == states.WAITING and rec.get("detail") == "blocked" and not rec.get("resets_at"))
        )
    )
    if rec.get("state") != states.WORKING and not is_herdr_follow:
        return None, None
    aid = rec["agent_session"]
    turn = states.codex_last_turn(path)
    end = states.codex_turn_state(turn)
    if not end:
        return None, None
    state, detail, question = end
    completed_at = turn.get("completed_at") if isinstance(turn, dict) else None
    valid_completed = (
        isinstance(completed_at, (int, float))
        and not isinstance(completed_at, bool)
        and completed_at <= now
    )
    if is_herdr_follow:
        if state != states.WAITING or not valid_completed or (now - float(completed_at)) > 300.0:
            return None, None
    seen_key = None
    if is_herdr and state == states.WAITING and valid_completed:
        seen_key = (aid, round(float(completed_at), 3))
        if seen_key in codex_limit_seen:
            return None, None
    new = {
        **rec,
        "state": state,
        "detail": detail,
        "event": "codex_turn_end",
        "ts": float(completed_at) if valid_completed else now,
    }
    if question:
        new["question"] = question
    if detail == "usage limit":
        new["resets_at"] = states.codex_resets_at(path)
    return new, seen_key


def row_quotas(listed, recs, statuses, models, codex_q):
    """session -> usage limits for its row. Claude and agy rows use the account that their status
    file names (none: the default account); agy also the row's model. Codex rows share codex_q."""
    accounts = {sid: (statuses.get(sid) or {}).get("account") for sid in listed}
    claude_q = {a: quota.claude_quota(account=a) for a in
                {accounts[sid] for sid in listed if recs[sid].get("agent") == "claude"}}
    out = {}
    for sid in listed:
        agent = recs[sid].get("agent")
        if agent == "claude":
            out[sid] = claude_q[accounts[sid]]
        elif agent == "codex":
            out[sid] = codex_q
        elif agent == "agy":
            st = statuses.get(sid) or {}
            row_model = models.get(sid, (0, None))[1]
            st_model, st_model_id = st.get("model"), st.get("model_id")
            st_ts, rec_ts = st.get("ts"), recs[sid].get("ts")
            st_newer = (
                isinstance(st_ts, (int, float)) and not isinstance(st_ts, bool)
                and isinstance(rec_ts, (int, float)) and not isinstance(rec_ts, bool)
                and st_ts > rec_ts
            )
            if not row_model or row_model in (st_model, st_model_id) or (st_newer and (st_model or st_model_id)):
                out[sid] = quota.agy_quota(
                    st_model or row_model, accounts[sid],
                    model_id=st_model_id, quota_bucket=st.get("quota_bucket"),
                )
            else:
                out[sid] = quota.agy_quota(row_model, accounts[sid])
        else:
            out[sid] = None
    return out


async def seed_agents(term, known, checked):
    """Add agent tabs (job claude/codex), visible or buried, that have no state file yet, and keep seeded Claude tabs
    up to date from Claude's own session file (session ID, folder, busy / idle / waiting).

    known: the state records. checked: session -> jobPid already looked at, so a tab with no
    record is read again only when its job changes."""
    now = time.time()
    # Also the buried (hidden) tabs: an agent hidden by hand, or by an older run, must be known
    # too, or it is missing from the panel and from the sessions saved for a reopen.
    for sid in term.session_ids() + ([] if ONLY_WINDOWS else term.buried()):
        rec = known.get(sid)
        pid = await term.get(sid, "job_pid")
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
            agent = detect_agent(await term.get(sid, "process_title"),
                                 await term.get(sid, "command_line"))
            ended_long = rec.get("state") == states.ENDED and now - _num_ts(rec.get("ts"), now) > ENDED_GRACE_S
            if not agent and rec.get("state") != states.ENDED:
                # No agent in the tab, but the record says one runs: it quit with no
                # SessionEnd (crash, kill). After AGENT_GONE_S, mark the record ended.
                # A Codex SessionEnd from its app-server kept the state: end it now.
                if now - _num_ts(rec.get("ts"), now) > AGENT_GONE_S or rec.get("event") == "SessionEnd":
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
                if not detect_agent(await term.get(sid, "process_title"),
                                    await term.get(sid, "command_line")):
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
        agent = detect_agent(await term.get(sid, "process_title"),
                             await term.get(sid, "command_line"))
        if not agent:
            checked[sid] = ("no agent", pid)
        latest = states.read_state(sid) if reseed else None  # a hook may have just written it
        if agent and (not states.state_path(sid).exists()
                      or (reseed and (latest or {}).get("ts") == (known.get(sid) or {}).get("ts"))):
            rec = seed_record(sid, agent, await term.get(sid, "title"), await term.get(sid, "cwd"), now)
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
        return _num_ts(e[1].get("ts") if isinstance(e[1], dict) else None, 0.0)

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


def _is_finite_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _num_ts(v, default=0.0):
    return float(v) if _is_finite_num(v) else default


def _sanitize_json(value):
    """Recursively replace NaN and +/-Infinity floats with None so strict JSON encoding succeeds."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: _sanitize_json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize_json(v) for v in value]
    return value


def _dumps_json(value, **kw):
    return json.dumps(_sanitize_json(value), allow_nan=False, **kw)


def _clean_row_order(order):
    if not isinstance(order, (list, tuple)):
        return None
    return [x if _is_finite_num(x) else 0 for x in order]


PANEL_STALE_S = 5.0   # matches AgentHoverPanel.swift Controller.staleSeconds
PANEL_REWRITE_S = 30.0  # full atomic rewrite interval when non-ts content is unchanged
_panel_write_cache: dict[str, tuple[str, float]] = {}  # str(path) -> (canonical_no_ts, last_write_ts)
_legacy_panel_cache: tuple[float, bool] = (-1.0, False)
_buried_write_cache: dict[str, str] = {}


def _panel_rewrite_interval(now: float) -> float:
    """Compatibility guard: if a pre-upgrade live Swift panel binary is running (`panel.pid` exists
    in `states.HOME` and `AgentHoverPanel.swift` is newer than `.build/agent-hover-panel`), rewrite
    within `PANEL_STALE_S * 0.6` (3 s) so even the un-upgraded binary never flashes 'daemon off'."""
    global _legacy_panel_cache
    if not (states.HOME / "panel.pid").is_file():
        return PANEL_REWRITE_S
    checked_at, is_legacy = _legacy_panel_cache
    if checked_at >= 0 and (now - checked_at) < 10.0:
        return PANEL_STALE_S * 0.6 if is_legacy else PANEL_REWRITE_S
    bin_file = REPO / ".build" / "agent-hover-panel"
    src_file = REPO / "panel" / "AgentHoverPanel.swift"
    try:
        is_legacy = bin_file.is_file() and src_file.is_file() and src_file.stat().st_mtime > bin_file.stat().st_mtime
    except OSError:
        is_legacy = False
    _legacy_panel_cache = (now, is_legacy)
    return PANEL_STALE_S * 0.6 if is_legacy else PANEL_REWRITE_S


def write_panel(rows, apply, update=False, reopen_offer=None, asleep=None, bus_leads=None, bus_lead_bindings=None,
                bus_team_names=None, bus_available=None, bus_remote=None, bus_notice=None, bus_root=None,
                bus_host_leads=None):
    """Snapshot for the hover panel, in tab bar order (tab_order; the panel sorts by "order"
    too, and keeps a row in place while the list is open). reopen_offer:
    sessions open before a restart, for the panel's reopen line (reopen.Offer.panel). asleep:
    sleeps.Sleeps.asleep; each row gets asleep_s, the time the Mac slept since its last event,
    which the panel leaves out of the idle time that folds a row. bus_root: the agent-bus folder that
    the bus data came from; the panel gives it back with a file send (bus.send_files).

    When the canonical JSON excluding `"ts"` is unchanged and `PANEL_FILE` exists within
    `_panel_rewrite_interval(now)`, updates `PANEL_FILE` mtime via `os.utime` instead of rewriting."""
    now = time.time()
    for r in rows:
        if "order" in r and r["order"] is not None:
            r["order"] = _clean_row_order(r["order"])
        if not _is_finite_num(r.get("since")):
            r["since"] = now
    if bus.is_enabled():
        bus.group_rows(rows)
    rows.sort(key=lambda r: (r.get("order") or [REMOTE_RANK * 2], r.get("name") or ""))  # no order: older callers
    if asleep is not None:
        for r in rows:
            when = r.get("last") if _is_finite_num(r.get("last")) else r.get("since")
            dur = asleep(when, now) if _is_finite_num(when) else 0.0
            r["asleep_s"] = round(dur) if _is_finite_num(dur) else 0
    states.HOME.mkdir(parents=True, exist_ok=True)
    body = {"apply": apply, "update": update, "rows": rows, "reopen": reopen_offer}
    if bus_leads is not None:
        body["bus_leads"] = list(bus_leads)
    if bus_lead_bindings is not None:
        body["bus_lead_bindings"] = dict(bus_lead_bindings)
    if bus_host_leads is not None:
        body["bus_host_leads"] = list(bus_host_leads)
    if bus_team_names is not None:
        body["bus_team_names"] = dict(bus_team_names)
    if bus_available is not None:
        body["bus_available"] = bool(bus_available)
    if bus_root:
        body["bus_root"] = bus_root
    if bus_remote:
        body["bus_remote"] = list(bus_remote)
    if isinstance(bus_notice, dict) and _is_finite_num(bus_notice.get("ts")) and now - bus_notice["ts"] < 6.0:
        body["bus_notice"] = dict(bus_notice)
    canonical = _dumps_json(body, sort_keys=True)
    key = str(PANEL_FILE)
    cached = _panel_write_cache.get(key)
    rewrite_s = _panel_rewrite_interval(now)
    if cached is not None and cached[0] == canonical and 0 <= now - cached[1] < rewrite_s and PANEL_FILE.exists():
        try:
            os.utime(PANEL_FILE, None)
            return False
        except OSError:
            pass
    payload = {"ts": now, **body}
    tmp = PANEL_FILE.with_suffix(f".tmp{os.getpid()}")
    tmp.write_text(_dumps_json(payload))
    os.replace(tmp, PANEL_FILE)
    _panel_write_cache[key] = (canonical, now)
    return True


def pending_requests():
    """Fast `os.scandir` check: 1 directory read when empty with 0 regex/Path allocations."""
    try:
        with os.scandir(REQUEST_DIR) as it:
            names = [e.name for e in it if e.name.endswith(".json") and not e.name.startswith(".")]
    except OSError:
        return []
    if not names:
        return []
    names.sort()
    return [REQUEST_DIR / name for name in names]


def _active_request_sock_path() -> Path:
    return REQUEST_SOCK if REQUEST_SOCK != _ORIG_REQUEST_SOCK else (states.HOME / "requests.sock")


def _socket_peer_pid(sock) -> int | None:
    """Return kernel-verified peer PID of a connected `AF_UNIX` socket (`LOCAL_PEERPID` on macOS)."""
    if sock is None:
        return None
    try:
        if sys.platform == "darwin":
            raw = sock.getsockopt(SOL_LOCAL, LOCAL_PEERPID, 4)
            pid = int.from_bytes(raw[:4], sys.byteorder)
            return pid if pid > 0 else None
        so_peercred = getattr(socket, "SO_PEERCRED", None)
        if so_peercred is not None:
            raw = sock.getsockopt(socket.SOL_SOCKET, so_peercred, 12)
            pid = int.from_bytes(raw[:4], sys.byteorder, signed=True)
            return pid if pid > 0 else None
    except OSError:
        return None
    return None


def _trusted_panel_pid() -> int | None:
    try:
        raw = (states.HOME / "panel.pid").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return int(raw) if raw.isdigit() else None


_PROC_PIDPATHINFO_MAXSIZE = 4096
_LIBPROC = None


def _proc_pidpath(pid: int) -> str | None:
    """Return kernel-verified executable image path of `pid` (`libproc.proc_pidpath` on macOS, `/proc/<pid>/exe` on Linux).
    Immune to user-controlled `argv[0]` (`exec -a`) spoofing."""
    global _LIBPROC
    if not isinstance(pid, int) or pid <= 0:
        return None
    if sys.platform == "darwin":
        try:
            if _LIBPROC is None:
                lib = ctypes.CDLL("/usr/lib/libproc.dylib")
                lib.proc_pidpath.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
                lib.proc_pidpath.restype = ctypes.c_int
                _LIBPROC = lib
            buf = ctypes.create_string_buffer(_PROC_PIDPATHINFO_MAXSIZE)
            ret = _LIBPROC.proc_pidpath(pid, buf, _PROC_PIDPATHINFO_MAXSIZE)
            if ret <= 0:
                return None
            return os.fsdecode(buf.raw[:ret])
        except Exception:  # noqa: BLE001
            return None
    try:
        return os.readlink(f"/proc/{pid}/exe")
    except OSError:
        return None


def _ps_process_tree() -> dict[int, tuple[int, str]] | None:
    """Return `{pid: (ppid, args_str)}` for all processes via one `ps` call, or None on error/timeout.
    Reads setuid-root intermediate ancestors (such as `/usr/bin/login` in iTerm2) and PID 1 (`launchd`)
    where non-root `sysctl(KERN_PROCARGS2)` returns EPERM."""
    try:
        r = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,args="],
                           capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    tree: dict[int, tuple[int, str]] = {}
    for line in r.stdout.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit() and parts[2].strip():
            tree[int(parts[0])] = (int(parts[1]), parts[2].strip())
    return tree or None


def _argv_is_agent(argv: list[str] | None) -> bool:
    if not argv:
        return False
    if any(commands.agent_index(ag, argv) is not None for ag in ("claude", "codex", "agy")):
        return True
    prog = Path(argv[0]).name.lower()
    if prog in ("claude", "codex", "agy", "antigravity"):
        return True
    if prog in ("node", "nodejs", "bun") and len(argv) > 1:
        if Path(argv[1]).stem.lower() in ("claude", "codex", "agy"):
            return True
    return False


def _split_ps_args(args_str: str) -> list[str]:
    try:
        words = shlex.split(args_str)
    except ValueError:
        words = args_str.split()
    return words


def peer_is_agent_process(
    peer_pid: int | None,
    *,
    parent_pids_fn=None,
    argv_fn=commands.process_argv,
    ps_tree_fn=_ps_process_tree,
    pidpath_fn=_proc_pidpath,
    expected_panel_bin: Path | None = None,
) -> bool:
    """True when `peer_pid` (or any ancestor up to PID 1) is an interactive `claude`, `codex`, or `agy`
    agent, OR when ancestry verification cannot read every hop cleanly all the way to PID 1 (fail-closed).
    Fast-paths the live `agent-hover-panel` binary only when BOTH `panel.pid` matches AND the kernel-verified
    executable vnode (`proc_pidpath`) resolves to `REPO / ".build/agent-hover-panel"`."""
    if not isinstance(peer_pid, int) or peer_pid <= 1:
        return True
    panel_pid = _trusted_panel_pid()
    if panel_pid is not None and peer_pid == panel_pid:
        kernel_path = pidpath_fn(peer_pid)
        panel_bin = (REPO / ".build" / "agent-hover-panel") if expected_panel_bin is None else expected_panel_bin
        try:
            if kernel_path and panel_bin.exists() and os.path.realpath(kernel_path) == os.path.realpath(panel_bin):
                return False
        except OSError:
            pass
    peer_argv = argv_fn(peer_pid)

    if parent_pids_fn is not None:
        chain = parent_pids_fn(peer_pid, depth=64)
        if not chain or chain[0] != peer_pid or chain[-1] != 1:
            return True
        for pid in chain:
            argv = peer_argv if pid == peer_pid else argv_fn(pid)
            if not argv:
                if pid == 1:
                    continue
                return True
            if _argv_is_agent(argv):
                return True
        return False

    tree = ps_tree_fn()
    if not tree or peer_pid not in tree:
        return True
    cur = peer_pid
    seen: set[int] = set()
    reached_root = False
    while len(seen) < 64:
        if cur in seen:
            return True
        seen.add(cur)
        entry = tree.get(cur)
        if entry is None:
            return True
        ppid, args_str = entry
        if not args_str:
            return True
        exact_argv = peer_argv if cur == peer_pid else argv_fn(cur)
        ps_argv = _split_ps_args(args_str)
        if not exact_argv and not ps_argv:
            return True
        if _argv_is_agent(exact_argv) or _argv_is_agent(ps_argv):
            return True
        if cur == 1:
            reached_root = True
            break
        if ppid == 1:
            if 1 in tree:
                _, root_args = tree[1]
                if not root_args:
                    return True
            reached_root = True
            break
        if ppid <= 0:
            return True
        cur = ppid
    return not reached_root


_IPC_STR_FIELDS = (
    "session", "node", "new_name", "lead", "lead_host", "lead_scope", "lead_agent", "lead_native_id",
    "current_lead", "target_session", "target_agent", "target_agent_session", "target_node",
    "agent", "agent_session", "native_id", "row_agent", "row_agent_session",
    "cwd", "team_name", "role", "mode", "to",
)


def validate_ipc_request(req) -> str | None:
    """Validate IPC request structure and field types; return None if valid, else an error message."""
    if not isinstance(req, dict):
        return "invalid request"
    action = req.get("action")
    if not isinstance(action, str) or not action.strip():
        return "invalid request"
    for field in _IPC_STR_FIELDS:
        if field in req and req[field] is not None and not isinstance(req[field], str):
            return "invalid request fields"
    if "sessions" in req and req["sessions"] is not None:
        val = req["sessions"]
        if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
            return "invalid request fields"
    for num_field in ("last", "ts"):
        if num_field in req and req[num_field] is not None and not _is_finite_num(req[num_field]):
            return "invalid request fields"
    if "cancel_open" in req and req["cancel_open"] is not None and not isinstance(req["cancel_open"], bool):
        return "invalid request fields"
    return None


class RequestSocketServer:
    """`0600` Unix domain socket (`~/.agent-hover/requests.sock`) authenticating peers via `LOCAL_PEERPID`."""

    def __init__(self, path: Path | None = None, log_fn=None, peer_checker=peer_is_agent_process,
                 queue: list[dict] | None = None):
        self.path = Path(path) if path is not None else _active_request_sock_path()
        self.log = log_fn or log
        self.peer_checker = peer_checker
        self.server: asyncio.AbstractServer | None = None
        self.queue: list[dict] = queue if isinstance(queue, list) else []
        self._client_tasks: set[asyncio.Task] = set()
        self._bound = False

    def has_pending(self) -> bool:
        return bool(self.queue)

    def drain(self) -> list[dict]:
        if not self.queue:
            return []
        items = list(self.queue)
        self.queue.clear()
        return items

    async def start(self) -> bool:
        raw_path = str(self.path)
        # macOS AF_UNIX sun_path max is 104 bytes including NUL terminator.
        if len(raw_path.encode("utf-8")) >= 103:
            return False
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.path.unlink(missing_ok=True)
            old_umask = os.umask(0o177)
            try:
                self.server = await asyncio.start_unix_server(
                    self._on_connect, path=raw_path, limit=MAX_IPC_LINE_BYTES,
                )
            finally:
                os.umask(old_umask)
            os.chmod(self.path, 0o600)
            self._bound = True
            return True
        except OSError as e:
            self.log("ipc_socket_unavailable", path=raw_path, error=str(e)[:160])
            return False

    def _on_connect(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        task = asyncio.create_task(self._handle_client(reader, writer))
        self._client_tasks.add(task)
        task.add_done_callback(self._client_tasks.discard)

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        sock = writer.get_extra_info("socket")
        peer_pid = _socket_peer_pid(sock)
        reply: dict = {"ok": False, "error": "invalid request"}
        try:
            raw_line = await asyncio.wait_for(reader.readline(), timeout=2.0)
            if len(raw_line) > MAX_IPC_LINE_BYTES:
                reply = {"ok": False, "error": "request too large"}
            elif raw_line:
                text = raw_line.decode("utf-8", "strict").strip()
                req = json.loads(text) if text else None
                verr = validate_ipc_request(req)
                if verr is not None:
                    reply = {"ok": False, "error": verr}
                else:
                    action = req["action"].strip()
                    if action == bus.BUS_SEND_FILE_ACTION:
                        self.log("request_rejected", action=bus.BUS_SEND_FILE_ACTION, to=req.get("to"),
                                 why="file sends must run directly from the panel after GUI confirmation")
                        reply = {"ok": False, "error": "file sends must run directly from the panel"}
                    elif action not in SAFE_FILE_ACTIONS:
                        is_agent = (peer_pid is None) or await asyncio.to_thread(self.peer_checker, peer_pid)
                        if is_agent:
                            self.log("untrusted_ipc", source="socket", peer_pid=peer_pid,
                                     action=action, session=req.get("session", ""))
                            reply = {"ok": False, "error": "untrusted peer process"}
                        else:
                            self.queue.append(req)
                            reply = {"ok": True}
                    else:
                        self.queue.append(req)
                        reply = {"ok": True}
        except (asyncio.LimitOverrunError, ValueError) as e:
            err_msg = "request too large" if isinstance(e, asyncio.LimitOverrunError) or "limit" in str(e).lower() else "invalid request"
            reply = {"ok": False, "error": err_msg}
        except (asyncio.TimeoutError, UnicodeDecodeError, OSError):
            reply = {"ok": False, "error": "invalid request"}
        finally:
            with contextlib.suppress(OSError):
                writer.write((json.dumps(reply) + "\n").encode("utf-8"))
                await writer.drain()
            with contextlib.suppress(OSError):
                writer.close()
                await writer.wait_closed()

    async def close(self):
        if self.server is not None:
            self.server.close()
            with contextlib.suppress(OSError):
                await self.server.wait_closed()
            self.server = None
        if self._client_tasks:
            await asyncio.gather(*list(self._client_tasks), return_exceptions=True)
            self._client_tasks.clear()
        if self._bound:
            with contextlib.suppress(OSError):
                self.path.unlink(missing_ok=True)
            self._bound = False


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
    payload = _dumps_json(data, indent=1, sort_keys=True)
    key = str(states.BURIED_FILE)
    if _buried_write_cache.get(key) == payload and states.BURIED_FILE.exists():
        return False
    states.HOME.mkdir(parents=True, exist_ok=True)
    tmp = states.BURIED_FILE.with_suffix(f".tmp{os.getpid()}")
    tmp.write_text(payload)
    os.replace(tmp, states.BURIED_FILE)
    _buried_write_cache[key] = payload
    return True


class Focus:
    """Polled from the terminal on each tick and before each bury; no event stream to miss."""

    def __init__(self):
        self.session = None
        self.app_active = False
        self.changed_ts = 0.0

    async def refresh(self, term):
        now = await term.refresh_focus()
        sid, active = now.sid, now.app_active
        if (sid, active) != (self.session, self.app_active):
            self.session, self.app_active, self.changed_ts = sid, active, time.time()

    def has(self, sid):
        return self.app_active and sid == self.session


ONLY_WINDOWS = set()  # --only-window: manage only these windows (tests); empty = all


def layout(term):
    """session -> its PaneInfo, and visible tab count per window."""
    return {p.sid: p for p in term.panes()}, term.tab_counts()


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


async def bury(term, sid, focus, ours, reason, by_hand=False, selected_ok=False):
    """Bury one session after a fresh check of layout and focus. Return True if buried. by_hand
    (the panel's hide): also the focused tab and the selected tab of its window. selected_ok (a
    hidden tab shown again by an iTerm2 restore): also the selected tab, not the focused one."""
    await term.refresh()
    await focus.refresh(term)
    where, counts = layout(term)
    if sid not in where:
        return False
    pane = where[sid]
    why_not = ("focused" if focus.has(sid) and not by_hand
               else "selected tab of its window" if pane.selected and not (by_hand or selected_ok)
               else "split tab" if pane.pane_count > 1
               else "last tab of its window" if counts.get(pane.window_id, 0) <= 1 else None)
    if why_not:
        log("skip_bury", session=sid, why=why_not)
        return False
    if not term.exists(sid):
        return False
    ours[sid] = {"window": pane.window_id, "index": pane.tab_index, "ts": time.time(), "reason": reason}
    save_buried(ours)  # record first, so --restore works even after a crash
    await term.bury(sid)
    return True


PEEK_LINES = 14


async def write_peek(term, sid):
    """The last screen lines of a tab (shown or buried), for the panel's hover preview."""
    lines = []
    if term.exists(sid):
        try:
            lines = await term.screen(sid)
        except Exception:  # noqa: BLE001 - a closed or odd session: show nothing
            lines = []
    write_peek_lines(sid, lines)


def write_peek_lines(sid, lines):
    lines = list(lines)
    while lines and not lines[-1]:
        lines.pop()
    states.HOME.mkdir(parents=True, exist_ok=True)
    tmp = PEEK_FILE.with_suffix(".tmp")
    tmp.write_text(_dumps_json({"session": sid, "ts": time.time(), "lines": lines[-PEEK_LINES:]}))
    tmp.replace(PEEK_FILE)


BUS_NOTICE_S = 6.0
BUS_DROP_SYNC_S = 90.0  # a new lead on another device: agent-bus tells its peers about every 30 s
BUS_DROP_AGY_S = 60.0  # a drop on an unjoined agy tab: how long its agent has to run the "bus lead" command


def _set_notice(notice_ref, text, ok):
    if notice_ref is not None:
        notice_ref[0] = {"text": str(text)[:180], "ok": bool(ok), "ts": time.time()}


def _lead_route(req, hosts, host, device, cross):
    """(the lead of a request as the changed session's device names it, None) or (None, why not). The panel
    names a lead: bare = on this Mac, or on lead_host when that is the session's own host; else
    <device>/@<name>, with lead_host when it knows the lead's host. host: the session's host, None = this Mac.
    Two machines can have one device name ("local" is the default), so the hosts are compared, not only it."""
    lead, lead_host = req.get("lead"), req.get("lead_host") or None
    own = host.name if host else None
    if lead in (None, "", "none"):
        return "none", None
    here, here_cross = bus.device_settings()
    if "/" not in lead:
        if lead_host:
            return (lead, None) if lead_host == own else (None, "that team is on another host")
        if own is None:
            return lead, None
        return (f"{here}/@{lead}", None) if trusted.can_cross(device, cross, here, here_cross) else (None, trusted.NO_CROSS)
    lead_device = lead.partition("/@")[0]
    named = trusted.named_by(hosts, lead_device) | ({lead_host} if lead_host else set())
    if own and device == lead_device:
        named.add(own)
    if len(named) > 1:
        return None, trusted.SAME_NAME.format(lead_device)
    if own and device == lead_device:
        return trusted.lead_for(lead, device, here), None
    return (lead, None) if trusted.can_cross(device, cross, lead_device, True) else (None, trusted.NO_CROSS)


def _device_of(host, scope=None):
    """Call `trusted.device_of(host, scope=...)`, tolerating 1-arg monkeypatches in tests."""
    if scope is None:
        return trusted.device_of(host)
    try:
        return trusted.device_of(host, scope=scope)
    except TypeError:
        return trusted.device_of(host)


def _run_remote_bus_action(host, req, row=None):
    """Call `trusted.run_action(host, req, row=...)`, tolerating 2-arg monkeypatches in tests."""
    if row is None:
        return trusted.run_action(host, req)
    try:
        return trusted.run_action(host, req, row=row)
    except TypeError:
        return trusted.run_action(host, req)


def _row_windows_scope(key: str, row: dict | None) -> str | None:
    if isinstance(key, str) and key.startswith("win-"):
        return "windows"
    if isinstance(row, dict) and (row.get("win_native") or (row.get("bus") or {}).get("scope") == "windows"):
        return "windows"
    return None


def _host_bus_scope(host, key: str = "", row: dict | None = None) -> str | None:
    """Return `'windows'` or `'wsl'` for `WindowsHost` (which has two separate `bus.db` stores), else None."""
    if host is None or not callable(getattr(host, "change_windows_bus", None)):
        return None
    if getattr(host, "wsl_agents", True) is False or _row_windows_scope(key, row) == "windows":
        return "windows"
    return "wsl" if getattr(host, "wsl", None) else "windows"


def _scoped_host_nodes(nodes: list[dict], key: str = "", row: dict | None = None,
                       explicit_scope: str | None = None) -> list[dict]:
    """Filter combined Windows+WSL `nodes` to the target row's scope (`'windows'` vs `'wsl'`) so
    identically named `@worker` nodes in separate bus stores on one PC never collide."""
    if not nodes or not any(n.get("scope") in ("windows", "wsl") for n in nodes):
        return list(nodes)
    want = explicit_scope or (_row_windows_scope(key, row) or "wsl")
    return [n for n in nodes if n.get("scope") == want]


def _is_windows_unclosable_row(key: str, row: dict | None, host=None) -> bool:
    if isinstance(key, str) and key.startswith("win-"):
        return True
    if isinstance(row, dict):
        if row.get("win_native") is True or (row.get("bus") or {}).get("scope") == "windows":
            return True
        if not row.get("pane") and callable(getattr(host, "change_windows_bus", None)):
            return True
    return False


async def _lead_error(req, hosts, own=None, own_scope=None):
    """Why the lead of a request is not the session that the panel showed, or None. Read on the lead's own
    device, just before the change: the device of the changed session does not know the ID of a lead on another
    one. A lead in the same `(host, scope)` store as the changed session is checked there with the change."""
    lead, lead_host = req.get("lead"), req.get("lead_host") or None
    if lead in (None, "", "none"):
        return None
    device, _, name = lead.rpartition("/@")
    if not lead_host:
        if device:
            return None
        bus.clear_cache()
        return bus.lead_error(name, req, await asyncio.to_thread(bus.load_nodes))
    host = next((h for h in hosts if h.name == lead_host), None)
    if host is None:
        return f"{lead_host} is not in the panel now; try again"
    cached_nodes = host.fresh_nodes()
    req_lead_scope = req.get("lead_scope") if req.get("lead_scope") in ("windows", "wsl") else None
    req_lead_ag, req_lead_nid = req.get("lead_agent"), req.get("lead_native_id")
    if req_lead_scope:
        lead_scope = req_lead_scope
    elif req_lead_ag and req_lead_nid and any(
        n.get("name") == name and n.get("kind") == req_lead_ag and n.get("native_id") == req_lead_nid
        and n.get("scope") in ("windows", "wsl")
        for n in cached_nodes
    ):
        lead_scope = next(
            n.get("scope") for n in cached_nodes
            if n.get("name") == name and n.get("kind") == req_lead_ag and n.get("native_id") == req_lead_nid
            and n.get("scope") in ("windows", "wsl")
        )
    elif any(n.get("name") == name and n.get("device") == device and n.get("scope") == "windows" for n in cached_nodes):
        lead_scope = "windows"
    elif any(n.get("name") == name and n.get("scope") == "windows" for n in cached_nodes) and not any(
        n.get("name") == name and n.get("scope") == "wsl" for n in cached_nodes
    ):
        lead_scope = "windows"
    elif device and getattr(host, "bus_device", None) == device and getattr(host, "wsl_bus_device", None) != device:
        lead_scope = "windows"
    elif callable(getattr(host, "change_windows_bus", None)):
        lead_scope = (
            "wsl"
            if (getattr(host, "wsl", None) and getattr(host, "wsl_agents", True) is not False)
            else "windows"
        )
    else:
        lead_scope = None
    if lead_host == own and lead_scope == own_scope and not device:
        return None
    if not await asyncio.to_thread(host.check_trust):
        return None
    if device and (await asyncio.to_thread(_device_of, host, lead_scope))[0] != device:
        return f"{lead_host} has another agent-bus device name now; try again"
    seen = await asyncio.to_thread(host.look)
    if not seen:
        return f"{lead_host} did not answer"
    scoped_seen = _scoped_host_nodes(seen[1], explicit_scope=(lead_scope or "wsl"))
    return bus.lead_error(name, req, scoped_seen)


async def _exec_bus_action(req, notice_ref=None, hosts=()):
    err = await _lead_error(req, hosts) if req.get("lead_host") else None
    ok, err = (False, err) if err else await asyncio.to_thread(bus.run_action, req)
    log("bus_action", action=req.get("action"), node=req.get("node"), ok=ok,
        **({"error": err} if err else {}))
    if not ok and err:
        _set_notice(notice_ref, err, ok=False)
        notify("agent-bus action failed", err)


async def _agy_live_session(term, sid, expected_conv):
    """Return `(matches, lock_agy_dir)` for `sid`'s live foreground `agy` process.
    On `WezTermBackend` (where `get()` reads the snapshot from `refresh()`), refreshes live TTY
    foreground state first before trusting `job_pid` / `process_title` / `command_line`."""
    if term is None:
        return False, None
    try:
        if getattr(term, "name", "") in ("wezterm", "herdr") or states.HERDR_ID_RE.fullmatch(str(sid)):
            refresh_fn = getattr(term, "refresh", None)
            if callable(refresh_fn):
                maybe = refresh_fn()
                if hasattr(maybe, "__await__"):
                    await maybe
        if callable(getattr(term, "exists", None)) and not term.exists(sid):
            return False, None
        proc_title = await term.get(sid, "process_title")
        cmd_line = await term.get(sid, "command_line")
        pid = as_pid(await term.get(sid, "job_pid"))
    except Exception:  # noqa: BLE001 - closed or unreachable session
        return False, None
    if detect_agent(proc_title, cmd_line) != "agy" or not pid:
        return False, None
    conv, lock_dir = agy_process_info(pid)
    if conv and conv != expected_conv:
        return False, None
    return True, lock_dir


async def _agy_session_matches(term, sid, expected_conv):
    """Verify the session's foreground job is still the expected agy conversation."""
    return (await _agy_live_session(term, sid, expected_conv))[0]


_agy_prompt_locks: dict[str, asyncio.Lock] = {}


def _get_agy_prompt_lock(sid: str) -> asyncio.Lock:
    lock = _agy_prompt_locks.get(sid)
    if lock is None:
        if len(_agy_prompt_locks) > 256:
            for k in [k for k, lk in _agy_prompt_locks.items() if not lk.locked()]:
                _agy_prompt_locks.pop(k, None)
        lock = asyncio.Lock()
        _agy_prompt_locks[sid] = lock
    return lock


async def _send_agy_prompt_locked(term, sid, text, vim_mode=False):
    if vim_mode:
        await term.send_text(sid, "\x1b", broadcast=False)
        await asyncio.sleep(0.08)
        await term.send_text(sid, "i", broadcast=False)
        await asyncio.sleep(0.08)
    await term.send_text(sid, text, broadcast=False)
    await asyncio.sleep(0.15)
    await term.send_text(sid, "\r", broadcast=False)


async def _send_agy_prompt(term, sid, text, vim_mode=False):
    """Send a chat prompt to an idle agy TUI safely, entering INSERT mode first when Vim mode is on.
    Serialized per tab `sid` so concurrent requests cannot interleave keystrokes."""
    async with _get_agy_prompt_lock(sid):
        await _send_agy_prompt_locked(term, sid, text, vim_mode=vim_mode)


async def _exec_bus_register(term, sid, req, rec, notice_ref=None, fail_prefix="", hosts=()):
    """Join an unjoined tab to agent-bus. Returns "joined", "sent" (an agy tab got the command to run) or "".
    fail_prefix: what a row drop changed already, for the error message."""
    if (isinstance(rec, dict) and rec.get("agent") == "agy" and not rec.get("agy_dir")
            and rec.get("agent_session") and term is not None and term.exists(sid)):
        matched, lock_dir = await _agy_live_session(term, sid, rec.get("agent_session"))
        if matched and lock_dir:
            rec = {**rec, "agy_dir": str(lock_dir)}
    err = await _lead_error(req, hosts) if hosts and req.get("lead_host") else None
    ok, code, msg = (False, "", err) if err else await asyncio.to_thread(bus.register_session, req, rec)
    if ok:
        if code == "guide_undelivered":
            log("bus_register", action=req.get("action"), session=sid, ok=True, delivered=False, warning=msg)
            _set_notice(notice_ref, f"Joined ({msg})", ok=True)
            notify("agent-bus joined (guide queued)", msg)
        else:
            log("bus_register", action=req.get("action"), session=sid, address=msg, ok=True)
            _set_notice(notice_ref, f"Joined agent-bus as {msg}", ok=True)
        return "joined"
    if code == "no_agy_token":
        lock = _get_agy_prompt_lock(sid)
        if lock.locked():
            msg = "agy tab is already receiving an agent-bus command; wait for it to finish."
        else:
            async with lock:
                latest = states.read_state(sid)
                expected_conv = (rec or {}).get("agent_session")
                payload, err = bus.validate_register(req, latest)
                if (latest and payload and not err and latest.get("agent") == "agy"
                        and expected_conv and latest.get("agent_session") == expected_conv
                        and latest.get("state") in (states.IDLE, states.DONE)):
                    matched, lock_dir = await _agy_live_session(term, sid, expected_conv)
                    if matched:
                        try:
                            active_roots = [lock_dir] if lock_dir else agents.agy_roots([latest])
                            vim_mode = agents.agy_uses_vim(active_roots)
                            await _send_agy_prompt_locked(term, sid, bus.agy_join_prompt(payload), vim_mode=vim_mode)
                            verb = "lead" if payload["action"] == "bus_lead" else "join"
                            _set_notice(notice_ref, f"Sent agent-bus {verb} command to agy tab…", ok=True)
                            log("bus_register", action=req.get("action"), session=sid, ok=True, via="agy_prompt", vim=vim_mode)
                            return "sent"
                        except Exception as e:  # noqa: BLE001 - closed or unreachable session
                            msg = f"could not send join prompt to agy tab: {str(e)[:120]}"
                    else:
                        msg = "agy session is no longer active in this tab; run /bus lead or /bus join in the agy tab."
                else:
                    msg = "agy tab is busy or waiting; try again when idle (or run /bus lead in that tab)."
    msg = fail_prefix + (msg or "unknown error") if fail_prefix else msg
    log("bus_register", action=req.get("action"), session=sid, ok=False, error=msg)
    if msg:
        _set_notice(notice_ref, msg, ok=False)
        notify("agent-bus join failed", msg)
    return ""


_drop_busy = set()  # the tabs of the row drops that run now: a slow one must not undo a newer choice


class _Side:
    """One session of a row drop: its tab on this Mac, or its row on a remote host."""

    def __init__(self, term, sid, hosts):
        far = remote.split_sid(sid)
        self.term, self.sid, self.key, self.far = term, sid, far[1] if far else sid, bool(far)
        self.host = next((h for h in hosts if far and h.name == far[0]), None)
        self.rec, self.nodes, self.device, self.cross, self.scope = None, [], "local", False, None

    async def error(self):
        """Why the panel may not change this session's device, or None. Reads the device name once."""
        if not self.far:
            self.device, self.cross = bus.device_settings()
            self.scope = None
            return None
        if self.host is None or not await asyncio.to_thread(self.host.check_trust):
            return f"{self.sid.partition(':')[0]} is not a trusted device"
        if not trusted.host_allows(self.host, "team"):
            return f'{self.host.name} does not allow "team" actions ("permissions" in config.json)'
        cached_row = self.host.fresh_rows().get(self.key)
        self.scope = _host_bus_scope(self.host, self.key, cached_row)
        self.device, self.cross = await asyncio.to_thread(_device_of, self.host, self.scope)
        return None

    async def look(self):
        """Read the session's state (rec) and its device's agent-bus nodes as they are now."""
        if self.far:
            rows, raw_nodes = await asyncio.to_thread(self.host.look) or ({}, [])
            self.rec = rows.get(self.key)
            new_scope = _host_bus_scope(self.host, self.key, self.rec)
            self.nodes = _scoped_host_nodes(raw_nodes, self.key, self.rec, explicit_scope=new_scope)
            if new_scope != self.scope and callable(getattr(self.host, "device_of", None)):
                self.scope = new_scope
                self.device, self.cross = await asyncio.to_thread(_device_of, self.host, self.scope)
            else:
                self.scope = new_scope
        else:
            self.rec = states.read_state(self.sid) if self.term is not None and self.term.exists(self.sid) else None
            bus.clear_cache()
            self.nodes = await asyncio.to_thread(bus.load_nodes)

    async def run(self, req, notice_ref=None, fail_prefix=""):
        """A bus action or a registration for this session: ("joined" | "sent" | "", error, shown already)."""
        if req["action"] in bus.BUS_REGISTER_ACTIONS:
            if not self.far:
                how = await _exec_bus_register(self.term, self.sid, req, self.rec, notice_ref=notice_ref,
                                               fail_prefix=fail_prefix)
                return how, "", True
            ok, _, msg = await asyncio.to_thread(trusted.register, self.host, req, self.rec)
        elif self.far:
            ok, msg = await asyncio.to_thread(_run_remote_bus_action, self.host, req, self.rec)
        else:
            ok, msg = await asyncio.to_thread(bus.run_action, req)
        return "joined" if ok else "", "" if ok else msg, False


def _same_bus_store(a: _Side, b: _Side) -> bool:
    return a.host is b.host and a.scope == b.scope


async def _route_host_lead(req, hosts, host, own_scope, device, cross):
    """Resolve `req['lead']` for `(host, own_scope)`, upgrading bare leads on the other scope of a
    dual-bus `WindowsHost` (`'windows'` vs `'wsl'`) to cross-device `<lead_dev>/@<lead>`."""
    lead, lead_host = req.get("lead"), req.get("lead_host") or None
    if (host is not None and own_scope in ("windows", "wsl")
            and isinstance(lead, str) and lead not in ("", "none") and "/" not in lead
            and lead_host == host.name):
        req_scope = req.get("lead_scope") if req.get("lead_scope") in ("windows", "wsl") else None
        if req_scope and req_scope != own_scope:
            other_dev, other_cross = await asyncio.to_thread(_device_of, host, req_scope)
            if not trusted.can_cross(device, cross, other_dev, other_cross):
                return None, trusted.NO_CROSS
            return f"{other_dev}/@{lead}", None
        live = [n for n in host.fresh_nodes()
                if n.get("name") == lead and n.get("role") == "orchestrator" and n.get("gone_at") is None]
        req_ag, req_nid = req.get("lead_agent"), req.get("lead_native_id")
        candidates = live
        if req_scope:
            scoped = [n for n in candidates if n.get("scope") == req_scope]
            if scoped:
                candidates = scoped
        elif req_ag and req_nid:
            bound = [n for n in candidates if n.get("kind") == req_ag and n.get("native_id") == req_nid]
            if bound:
                candidates = bound
        if candidates and not any(n.get("scope") == own_scope for n in candidates):
            other_scope = candidates[0].get("scope")
            other_dev, other_cross = await asyncio.to_thread(_device_of, host, other_scope)
            if not trusted.can_cross(device, cross, other_dev, other_cross):
                return None, trusted.NO_CROSS
            return f"{other_dev}/@{lead}", None
    return _lead_route(req, hosts, host, device, cross)
async def _exec_bus_drop(term, req, hosts=(), notice_ref=None):
    """A row dropped on another row: the target becomes a lead first when it has no team, then the
    dragged session joins. Each step goes the same way as its right-click action. A step for a session
    on another device runs there, and only on a trusted one (trusted.py)."""
    raw_sid, raw_target = req.get("session"), req.get("target_session")
    sid = raw_sid if isinstance(raw_sid, str) and raw_sid else None
    target = raw_target if isinstance(raw_target, str) and raw_target else None
    done = ""  # what changed already, for a later error

    def fail(text):
        log("bus_drop", session=sid, target=target, ok=False, error=done + text)
        _set_notice(notice_ref, done + text, ok=False)
        notify("agent-bus join failed", done + text)

    if not sid:
        fail("invalid request: missing session")
        return
    busy = {s for s in (sid, target) if s}
    if busy & _drop_busy:
        fail("one of these sessions is still joining a team; try again when that ends")
        return
    _drop_busy.update(busy)
    try:
        source, dest = _Side(term, sid, hosts), _Side(term, target, hosts) if target else None
        sides = [s for s in (source, dest) if s]
        for s in sides:
            err = await s.error()
            if err:
                fail(err)
                return
        for s in sides:
            await s.look()
        plan, err = bus.plan_drop(req, source.rec, dest.rec if dest else None)
        lead, promote = (plan or {}).get("lead"), (plan or {}).get("promote")
        boss = {k: req.get(k) for k in ("lead_host", "lead_scope", "lead_agent", "lead_native_id") if req.get(k) is not None}
        target_agent = req.get("target_agent") or ((dest.rec or {}).get("agent") if dest else None)
        target_sid = req.get("target_agent_session") or ((dest.rec or {}).get("agent_session") if dest else None)
        named = lead
        verify_req = req
        if promote and not err:
            err = await asyncio.to_thread(bus.verify_drop, req, None, source.nodes)
            if not err:
                if not (isinstance(target_agent, str) and target_agent and isinstance(target_sid, str) and target_sid):
                    err = "cannot verify the target session"
                else:
                    err = bus.verify_target(req, dest.nodes)
                    if not err and not _same_bus_store(dest, source) and not trusted.can_cross(
                            source.device, source.cross, dest.device, dest.cross):
                        err = trusted.NO_CROSS
        elif not err:
            named, err = await _route_host_lead(req, hosts, source.host, source.scope, source.device, source.cross)
            if not err:
                verify_req = {**req, "lead": named} if "/" in named else req
                if verify_req is not req:
                    plan, err = bus.plan_drop(verify_req, source.rec, dest.rec if dest else None)
                    if not err:
                        lead = (plan or {}).get("lead")
                if not err:
                    err = await asyncio.to_thread(bus.verify_drop, verify_req, None, source.nodes)
        if err:
            fail(err)
            return
        if promote:
            how, err, shown = await dest.run(promote, notice_ref=notice_ref)
            if not how:
                if not shown:
                    fail(f"could not make the target a lead: {err}")
                return
            boss = {"lead_agent": target_agent, "lead_native_id": target_sid}
            until = time.monotonic() + (BUS_DROP_AGY_S if how == "sent" else 0)
            while True:
                await dest.look()
                name = bus.lead_of_session(target_agent, target_sid, dest.nodes)
                if name or time.monotonic() >= until:
                    break
                await asyncio.sleep(1)
            if not name:
                fail("the target did not become a lead; the dragged session did not join")
                return
            lead = f"{dest.device}/@{name}"
            named = name if _same_bus_store(dest, source) else lead
            done = f"@{name} is now a lead, but the dragged session did not join: "
        join = {**plan["join"], **boss, "lead": named}
        if source.far and "/" not in join["lead"] and not join.get("lead_native_id"):  # a lead with no row
            join.update(bus.lead_ids(join["lead"], source.nodes))
        until = time.monotonic() + BUS_DROP_SYNC_S
        waited = False
        while True:
            # agent-bus on the source's device must know a lead of another device before the join.
            synced = source.far or "/" not in join["lead"] or await asyncio.to_thread(bus.knows_lead, join["lead"])
            if promote or waited:  # that took time: the source can be another session by now
                await source.look()
                _, err = bus.plan_drop({**req, "lead": lead} if promote else verify_req, source.rec)
                err = err or await asyncio.to_thread(
                    bus.verify_drop, req if promote else verify_req, None, source.nodes
                )
                if promote and not err:
                    await dest.look()  # the lead's own device: the source's device has no session ID of it
                    if bus.lead_of_session(target_agent, target_sid, dest.nodes) != name:
                        err = f"@{name} is not that session any more"
                if err:
                    fail(err)
                    return
            if not promote:
                check_req = {**req, "lead": named} if (req.get("lead_host") and "/" in named) else req
                err = await _lead_error(
                    check_req, hosts,
                    own=(source.host.name if source.far else None),
                    own_scope=source.scope,
                )
                if err:
                    fail(err)
                    return
            how, err, shown = (await source.run(join, notice_ref=notice_ref, fail_prefix=done) if synced
                               else ("", f"{join['lead']} {trusted.NOT_SYNCED}", False))
            if how or shown or trusted.NOT_SYNCED not in err or time.monotonic() >= until:
                break
            if not waited:
                _set_notice(notice_ref, f"Waiting until {source.device} knows {join['lead']}…", ok=True)
            waited = True
            await asyncio.sleep(3)
        if shown:
            return
        if not how:
            fail(err)
            return
        who = f"@{join['node']}" if join.get("node") else "the session"
        where = f" on {source.host.name}" if source.far else ""
        to = join["lead"] if "/" in join["lead"] else f"@{join['lead']}"
        log("bus_drop", session=sid, node=join.get("node"), lead=lead, promoted=bool(promote), ok=True)
        _set_notice(notice_ref, f"{who}{where} joined {to}", ok=True)
    finally:
        _drop_busy.difference_update(busy)


async def _exec_far_action(host, key, req, hosts=(), notice_ref=None):
    """A right-click action or a close on a row of a trusted device. It reads the host again first: the
    row must still be the session that the panel showed."""
    action = str(req.get("action") or "")

    async def act():
        """(error or None, message)"""
        if host is None or not await asyncio.to_thread(host.check_trust):
            return f"{host.name if host else 'this host'} is not a trusted device", ""
        needed_cap = "close" if action == "close" else "team"
        if not trusted.host_allows(host, needed_cap):
            return f'{host.name} does not allow "{needed_cap}" actions ("permissions" in config.json)', ""
        old = host.fresh_rows().get(key) or {}
        seen = await asyncio.to_thread(host.look, [old["pane"]] if old.get("pane") else ())
        if seen is None:
            return f"{host.name} did not answer", ""
        rows, raw_nodes = seen
        row = rows.get(key)
        nodes = _scoped_host_nodes(raw_nodes, key, row, explicit_scope=_host_bus_scope(host, key, row))
        on_node = action in bus.BUS_ACTIONS
        shown = (req.get("row_agent" if on_node else "agent"), req.get("row_agent_session" if on_node else "agent_session"))
        if not row or not row.get("agent_session"):
            err = "the session is gone"
        elif (row["agent"], row["agent_session"]) != shown:
            err = "another session runs in that pane now; try again"
        elif not on_node:
            err = None
        elif action != "bus_team" and (req.get("agent"), req.get("native_id")) != shown:  # bus_team: the lead's node
            err = "cannot verify the session"
        else:
            err = bus.node_error(req, nodes)
        if err:
            return err, ""
        if action == "close":
            if _is_windows_unclosable_row(key, row, host):
                return trusted.OUTSIDE_TMUX_CLOSE_ERR, ""
            if not old.get("pane"):  # its screen was not read: a prompt or a running turn would not show
                return "the session is gone", ""
            if row["agent"] in ("codex", "agy") and not row.get("screen_read"):
                return f"cannot read the screen of {row['name']}", ""
            if getattr(host, "is_herdr", False) and not row.get("status_known", True):
                return f"cannot verify the status of {row['name']}", ""
            if row.get("blocked"):
                return f"{row['name']} waits for you (see the pane)", ""
            if row["state"] not in (states.IDLE, states.DONE):  # done: the last turn of a Codex session ended
                return f"{row['name']} works or waits now", ""
            last = req.get("last")
            if row["agent"] != "agy" or last is not None:
                if not (_is_finite_num(last) and abs(row["since"] - last) <= 1):
                    return f"{row['name']} ran again since the list; try again", ""
            why = await asyncio.to_thread(trusted.close_pane, host, row)
            return why, "" if why else f"Closed {row['name']} on {host.name}"
        there = dict(req)
        if req.get("lead") not in (None, "", "none"):
            scope = _host_bus_scope(host, key, row)
            device, cross = await asyncio.to_thread(_device_of, host, scope)
            there["lead"], err = await _route_host_lead(req, hosts, host, scope, device, cross)
            if err:
                return err, ""
            if "/" not in there["lead"] and not req.get("lead_native_id"):
                there.update(bus.lead_ids(there["lead"], nodes))  # the panel did not see the lead's session
            check_req = {**req, "lead": there["lead"]} if (req.get("lead_host") and "/" in there["lead"]) else req
            err = await _lead_error(check_req, hosts, own=host.name, own_scope=scope)
            if err:
                return err, ""
        if action in bus.BUS_REGISTER_ACTIONS:
            ok, _, msg = await asyncio.to_thread(trusted.register, host, there, row)
            return (None, f"Joined agent-bus on {host.name} as {msg}") if ok else (msg, "")
        ok, msg = await asyncio.to_thread(_run_remote_bus_action, host, there, row)
        return (None, f"Done on {host.name}: {action[4:]} @{req.get('node') or '?'}") if ok else (msg, "")

    err, msg = await act()
    log("far_action", host=host.name if host else None, action=action, session=req.get("session"),
        node=req.get("node"), ok=err is None, **({"error": err} if err else {}))
    _set_notice(notice_ref, err or msg, ok=err is None)
    if err:
        notify("Remote action failed", err)


async def handle_requests(term, ours, last_focus, hosts=(), remote_tabs=None, hidden=None, focus=None, apply=True,
                          pins=None, offer=None, recs=None, bus_tasks=None, bus_notice=None, overlay_recs=None,
                          ipc_requests=None, ipc_queue=None):
    """Clicks from the hover panel: raise the tab (unbury if needed), select it and bring
    iTerm2/WezTerm to the front. The click counts as a focus, not a pin: the normal rules apply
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
    "reopen_dismiss" (the reopen line's x): hide the line, but keep the sessions.
    A remote row (session "host:tmux-..."): "peek" reads its tmux pane, "raise" see raise_remote. On a
    trusted host (trusted.py) also the agent-bus actions, bus_drop and "close"."""
    buried_now = set(term.buried()) if term is not None else set()
    hidden = {} if hidden is None else hidden
    pins = load_pins() if pins is None else pins
    allow_file_mutating = os.environ.get("AGENT_HOVER_ALLOW_FILE_REQUESTS") == "1"
    direct_ipc = list(ipc_requests) if ipc_requests else []

    def _iter_one_by_one():
        """Pop one IPC item or unlink one fallback file right before processing it so unstarted
        requests remain intact in `ipc_queue` / `REQUEST_DIR` if an earlier request aborts."""
        while direct_ipc:
            cand = direct_ipc.pop(0)
            if isinstance(cand, dict):
                yield cand, True
        while isinstance(ipc_queue, list) and ipc_queue:
            cand = ipc_queue.pop(0)
            if isinstance(cand, dict):
                yield cand, True
        for f in pending_requests():
            try:
                parsed = json.loads(f.read_text())
                req_obj = parsed if isinstance(parsed, dict) else {}
            except (OSError, ValueError):
                req_obj = {}
            f.unlink(missing_ok=True)
            yield req_obj, allow_file_mutating

    try:
        for req, authenticated in _iter_one_by_one():
            try:
                verr = validate_ipc_request(req)
                if verr is not None:
                    if req:
                        log("bad_request", error=verr, action=str(req.get("action") or "")[:64])
                    continue
                action = req["action"].strip()
                sid = req.get("session") or ""
                if action == bus.BUS_SEND_FILE_ACTION:
                    # File sends bypass requests/ and run directly from AgentHoverPanel after GUI confirmation;
                    # reject any file-send request written into requests/ or requests.sock.
                    log("request_rejected", action=bus.BUS_SEND_FILE_ACTION, to=req.get("to"),
                        why="file sends must run directly from the panel after GUI confirmation")
                    continue
                if not authenticated and action not in SAFE_FILE_ACTIONS:
                    log("untrusted_ipc", source="file", peer_pid=None, action=action, session=sid)
                    continue
                if action in (*bus.BUS_ACTIONS, *bus.BUS_REGISTER_ACTIONS, bus.BUS_DROP_ACTION) and not bus.is_enabled():
                    msg = "agent-bus integration is disabled in config.json"
                    log("request_rejected", action=action, session=sid, why=msg)
                    _set_notice(bus_notice, msg, ok=False)
                    notify("agent-bus disabled", msg)
                    continue
                far = remote.split_sid(sid)
                host = next((h for h in hosts if far and h.name == far[0]), None)
                row = host.fresh_rows().get(far[1]) if host else None
                if far and action in ("peek", "raise"):
                    if row is None:
                        log("remote_request", session=sid, action=action, found=False)
                    elif action == "peek":
                        write_peek_lines(sid, (await asyncio.to_thread(host.peek, row["pane"]))[-PEEK_LINES:])
                    else:
                        if await raise_remote(
                            term, host, row, {} if remote_tabs is None else remote_tabs, hosts=hosts,
                        ):
                            last_focus[sid] = time.time()
                    continue
                if far and action in (*bus.BUS_ACTIONS, *bus.BUS_REGISTER_ACTIONS, bus.BUS_DROP_ACTION, "close"):
                    if action == bus.BUS_DROP_ACTION:
                        job = _exec_bus_drop(term, req, hosts, notice_ref=bus_notice)
                    else:
                        job = _exec_far_action(host, far[1], req, hosts, notice_ref=bus_notice)
                    if bus_tasks is not None:
                        task = asyncio.create_task(job)
                        bus_tasks.add(task)
                        task.add_done_callback(bus_tasks.discard)
                    else:
                        await job
                    continue
                if action in ("pin", "unpin") and sid:
                    (pins.add if action == "pin" else pins.discard)(sid)
                    if action == "pin":
                        hidden.pop(sid, None)  # a pinned tab shows again
                    log(action, session=sid)
                    continue
                if term is None:  # run_remote_only: every other action needs a local iTerm2 tab
                    log("request_dropped", action=action, session=sid, why="iTerm2 not available")
                    if action and action != "peek":  # a hover is not a click
                        text = "iTerm2 is closed or its Python API is off. Open iTerm2, then click again."
                        _set_notice(bus_notice, text, ok=False)
                        notify("agent-hover", text)
                    continue
                if action == "peek" and sid:
                    await write_peek(term, sid)
                    continue
                if action == "hide" and sid and not far:
                    if states.HERDR_ID_RE.fullmatch(str(sid)):
                        log("hide", session=sid, ok=False, why="herdr pane")
                        continue
                    rec = states.read_state(sid) or {}
                    ok = (apply and focus is not None and sid not in buried_now and bool(rec.get("state"))
                          and await bury(term, sid, focus, ours, "hide: by hand", by_hand=True))
                    if ok:
                        hidden[sid] = rec["state"]
                        pins.discard(sid)  # hiding by hand ends a pin
                    log("hide", session=sid, ok=ok, **({} if apply else {"why": "dry run"}))
                    continue
                if action == "resume":
                    await open_resume_tab(term, req)
                    continue
                if action in ("reopen", "reopen_discard") and offer is not None:
                    ids = req.get("sessions")
                    entries = offer.pick(set(ids) if isinstance(ids, list) else None)
                    if action == "reopen":
                        handled = await reopen_tabs(term, entries, recs or {}, pins, hidden,
                                                    focus.session if focus is not None else None)
                    else:
                        handled = {(e["agent"], e["agent_session"]) for e in entries}
                        log("reopen_discard", n=len(handled))
                    offer.drop(handled)
                    continue
                if action in ("reopen_dismiss", "dismiss_reopen") and offer is not None:
                    ids = req.get("sessions")
                    log("reopen_dismiss", n=offer.dismiss(set(ids) if isinstance(ids, list) else None))
                    continue
                if action == "close" and sid and not far:
                    why = await close_tab(term, sid, req.get("last"), ours, overlay_recs=overlay_recs)
                    log("close", session=sid, ok=why is None, **({"why": why} if why else {}))
                    continue
                if action in bus.BUS_ACTIONS and not far:
                    if bus_tasks is not None:
                        task = asyncio.create_task(_exec_bus_action(req, notice_ref=bus_notice, hosts=hosts))
                        bus_tasks.add(task)
                        task.add_done_callback(bus_tasks.discard)
                    else:
                        await _exec_bus_action(req, notice_ref=bus_notice, hosts=hosts)
                    continue
                if action == bus.BUS_DROP_ACTION and sid and not far:
                    job = _exec_bus_drop(term, req, hosts, notice_ref=bus_notice)
                    if bus_tasks is not None:
                        task = asyncio.create_task(job)
                        bus_tasks.add(task)
                        task.add_done_callback(bus_tasks.discard)
                    else:
                        await job
                    continue
                if action in bus.BUS_REGISTER_ACTIONS and sid and not far:
                    rec = (recs or {}).get(sid) or states.read_state(sid)
                    if bus_tasks is not None:
                        task = asyncio.create_task(_exec_bus_register(term, sid, req, rec, notice_ref=bus_notice, hosts=hosts))
                        bus_tasks.add(task)
                        task.add_done_callback(bus_tasks.discard)
                    else:
                        await _exec_bus_register(term, sid, req, rec, notice_ref=bus_notice, hosts=hosts)
                    continue
                if action != "raise" or not sid:
                    continue
                hidden.pop(sid, None)
                was_buried = sid in buried_now
                if was_buried:
                    await term.unbury(sid, ours.pop(sid, {}), keep_selection=False)
                    save_buried(ours)
                await term.refresh()
                if not term.exists(sid):
                    log("raise_request", session=sid, found=False)
                    continue
                await term.activate(sid)
                last_focus[sid] = time.time()
                log("raise_request", session=sid, found=True, was_buried=was_buried,
                    lag_s=round(time.time() - _num_ts(req.get("ts"), time.time()), 2))
            except WezTermError as e:
                log("wezterm_request_failed",
                    action=str((req or {}).get("action") or "")[:64],
                    session=str((req or {}).get("session") or "")[:64],
                    error=str(e)[:200])
            except HerdrError as e:
                log("herdr_request_failed",
                    action=str((req or {}).get("action") or "")[:64],
                    session=str((req or {}).get("session") or "")[:64],
                    error=str(e)[:200])
            except (TypeError, ValueError, KeyError) as e:
                log("bad_request", action=str((req or {}).get("action") or "")[:64], error=str(e)[:200])
    finally:
        if direct_ipc and isinstance(ipc_queue, list):
            ipc_queue[0:0] = [item for item in direct_ipc if isinstance(item, dict)]


async def close_tab(term, sid, last, ours, overlay_recs=None):
    """Close a local tab that the person chose to close in the panel. Only if no hook event came
    since the panel listed it (last = the time of its latest event then), no subagent or
    background task runs now, and the tab's foreground job is still that agent. force: the panel
    has asked already. None, or why not."""
    rec = states.read_state(sid) or {}
    if not isinstance(last, (int, float)) or not isinstance(rec.get("ts"), (int, float)):
        return "unknown"
    if (rec.get("state") == states.WORKING
            or (overlay_recs or {}).get(sid, {}).get("state") == states.WORKING
            or abs(rec["ts"] - last) > 0.5):
        return "changed"
    if not term.exists(sid):
        return "not found"
    expected = rec.get("agent")
    if expected:
        try:
            title = await term.get(sid, "process_title")
            cmdline = await term.get(sid, "command_line")
        except Exception:  # noqa: BLE001 - closed meanwhile
            return "not found"
        if detect_agent(title, cmdline) != expected:
            return "agent gone"
    # Fresh on-demand background-activity check: avoids the 5 s subagent/task scan window
    # without pruning other agy conversations' subagent timing history.
    now = time.time()
    fresh_subs = await asyncio.to_thread(subagents.scan, {sid: rec}, now, False)
    if (fresh_subs.get(sid) or {}).get("running"):
        return "changed"
    if expected == "agy" and await asyncio.to_thread(subagents.scan_agy_tasks, {sid: rec}, now):
        return "changed"
    # Re-read hook state right before force-closing: an agent may have started a new turn during the checks.
    latest = states.read_state(sid) or {}
    if (not isinstance(latest.get("ts"), (int, float))
            or latest.get("state") == states.WORKING
            or abs(latest["ts"] - last) > 0.5):
        return "changed"
    await term.close(sid)
    if ours.pop(sid, None) is not None:
        save_buried(ours)
    return None


async def new_front_tab(term):
    """A new shell tab in the front window, or in a new window when there is none: its session ID."""
    window = term.front_window()
    return await term.create_tab(window) if window is not None else (await term.create_window())[1]


async def open_resume_tab(term, req):
    """A new tab in the front window: run `cd <folder>`, then type the agent's resume command
    without Enter, so the person checks it and starts it. The request names only the agent, the
    session ID and the folder; the command is built here, so a request file cannot type other text."""
    agent, sid, cwd = req.get("agent"), str(req.get("agent_session", "")), str(req.get("cwd", ""))
    if agent not in ("claude", "codex") or not states.UUID_RE.fullmatch(sid) or not Path(cwd).is_dir():
        log("resume_request", ok=False, agent=agent, agent_session=sid, cwd=cwd)
        return
    new = await new_front_tab(term)
    await asyncio.sleep(0.5)  # let the new shell start, so it reads the typed text at its prompt
    await term.send_text(new, f"cd {shlex.quote(cwd)}\n")
    await term.send_text(new, search.resume_command(agent, sid, ""))
    await term.activate(new)
    log("resume_request", ok=True, agent=agent, agent_session=sid, new_session=new)


async def plain_shells(term, recs, skip=None):
    """Tabs with one pane that runs only a shell and no agent: [(window, session, folder)], in
    window order. iTerm2 may restore its windows after a restart with such a shell in each tab."""
    out = []
    for p in term.panes():
        r = recs.get(p.sid)
        if p.sid == skip or (r and r.get("state") != states.ENDED) or not await term.alone(p.sid):
            continue
        try:
            job, path = await term.get(p.sid, "job_name"), await term.get(p.sid, "cwd")
            if (job or "").lstrip("-") in reopen.SHELLS:
                with contextlib.suppress(Exception):
                    cmdline = await term.get(p.sid, "command_line")
                    if cmdline:
                        refined = wezterm_cli.command_job_name(cmdline)
                        if refined:
                            job = refined
        except Exception:  # noqa: BLE001 - a closed session
            continue
        if (job or "").lstrip("-") in reopen.SHELLS and path:
            out.append((p.window_id, p.sid, path))
    return out


async def reopen_tabs(term, entries, recs, pins, hidden, focused=None):
    """Reopen saved agent sessions after a restart (the panel's reopen line). The tabs of one old
    window go to one window: the front window for the first, a new window for each other. A plain
    shell tab in the session's folder is used first (not the focused tab). Each tab runs cd and the
    resume command; a pin or hide comes back. Entries come from reopen.json, never from a request.
    A session's own old tab (same iTerm2 ID, kept after a logout) is used first, when it is a plain
    shell; another session's old tab is never taken by the folder match.
    Returns the (agent, agent session) keys handled, also the ones skipped (folder gone)."""
    shells = await plain_shells(term, recs, skip=focused)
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
            shells = [x for x in shells if await term.alone(x[1])]  # a new tab took time: the person may have split one
            match = next((x for x in shells if e.get("tab") and x[1] == e["tab"]), None)
            match = match or next((x for x in shells if x[2] == cwd and x[1] not in own
                                   and (window is None or x[0] == window)), None)
            if match is not None:
                shells.remove(match)
                window, session = window or match[0], match[1]
            elif window is None:
                front = term.front_window()
                if front is not None and front not in used:
                    window = front
                    session = await term.create_tab(window)
                else:
                    window, session = await term.create_window()
                fresh = True
            else:
                session = await term.create_tab(window)
                fresh = True
            used.add(window)
            todo.append((session, e, match is not None))
    if any(reused for _, _, reused in todo):
        # A reused shell can hold text typed but not run: Ctrl-C drops it (zsh, bash, fish, also
        # in vi mode) and gives a new prompt, so the resume command never joins that text.
        for session, _, reused in todo:
            if reused:
                await term.send_text(session, reopen.CANCEL_LINE)
    if todo and (fresh or any(reused for _, _, reused in todo)):
        await asyncio.sleep(0.8)  # new shells start, reused ones print their new prompt
    first = None
    for session, e, reused in todo:
        cmd = await asyncio.to_thread(reopen.line, e)
        await term.send_text(session, cmd)
        sid, mark = session, {"agent": e["agent"], "agent_session": e["agent_session"]}
        if e.get("hidden") is not None:
            hidden.put(sid, value=states.IDLE, **mark)  # a resumed agent starts idle: stays hidden until it changes
        else:
            if e.get("pinned"):
                pins.put(sid, **mark)
            first = first or session
        log("reopen", agent=e["agent"], agent_session=e["agent_session"], new_session=sid, reused=reused,
            pinned=bool(e.get("pinned")), hidden=e.get("hidden") is not None)
    if first is not None:
        await term.activate(first)
    if todo and reopen.trigger_bus_recover():
        log("reopen_bus_recover", n=len(todo))
    return handled


WZ_PROBE_S = 15.0  # a focus tag is valid this long; an untagged ssh pane is probed this often
WZ_REVALIDATE_S = 10.0  # check a valid tag again from this age, so it does not end while the check runs


async def remote_tag(term, sid, remote_tabs):
    """'host:tmux session' of a local tab opened by raise_remote, or ''. Read once per tab."""
    if sid not in remote_tabs:
        try:
            remote_tabs[sid] = await term.get_tag(sid)
        except Exception:  # noqa: BLE001 - a closed session
            return ""
    return remote_tabs[sid]


def _host_transports(host):
    """Executable names that can hold a live remote connection for `host` (`ssh`, `mosh-client`, ...)."""
    names = {"ssh"}
    if getattr(host, "is_herdr", False):
        names.add("herdr")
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


async def _attached_remote_target(term, host, tmux_session, wz_panes, row_pane="", remote_tabs=None, *, hosts=()):
    """Find `('wezterm', WezPane)` or `('iterm2', session ID)` attached to `host` `tmux_session`,
    plus `(host_in_wezterm, all_attached_sessions_or_None, other_matched_ttys)`."""
    snap_fn = getattr(host, "client_snapshot", None)
    if callable(snap_fn):
        clients, unidentified = await asyncio.to_thread(snap_fn)
    else:
        clients, unidentified = await asyncio.to_thread(host.clients), set()
    all_attached = None if unidentified is None else ({c[0] for c in clients} | set(unidentified))
    iterm_term = _unwrap_iterm_backend(term)
    iterm_ttys = {}
    iterm_titles = {}
    for s in iterm_term.session_ids(managed=False, minimized=False) if iterm_term is not None else ():
        try:
            tty_val = await iterm_term.get(s, "tty")
            if tty_val:
                iterm_ttys[s] = tty_val
                with contextlib.suppress(Exception):
                    iterm_titles[tty_val] = await iterm_term.get(s, "title") or ""
        except Exception:  # noqa: BLE001 - a closed session
            pass
    wz_ttys = {p: p.tty for p in wz_panes if p.tty}
    wz_titles = {p.tty: (p.title or "") for p in wz_panes if p.tty}
    if not iterm_ttys and not wz_ttys:
        return None, False, all_attached, set()
    now_ts = time.time()
    sibling_hosts = [
        cand for cand in (hosts or ())
        if cand is not host and _hosts_share_tmux_session(cand, host, tmux_session, now_ts)
    ]
    # Query all local ssh ttys (`None`) so ControlMaster age disambiguation sees every terminal's ssh.
    local = await asyncio.to_thread(remote.local_ssh_ends, None)
    all_cand_ttys = set(local or ()) | {*iterm_ttys.values(), *wz_ttys.values()}
    cand_panel_ttys = {*iterm_ttys.values(), *wz_ttys.values()}
    tty_cmds = await asyncio.to_thread(remote.local_tty_commands, all_cand_ttys) if all_cand_ttys else {}
    cached_cmds_fn = lambda cands: {t: tty_cmds.get(t, []) for t in cands}

    def _compute_fast_conflicts():
        if not all_cand_ttys:
            return set(), set()
        h_bad = remote.conflicting_wsl_ttys(host, all_cand_ttys, tty_cmds_fn=cached_cmds_fn, include_user=False)
        a_bad = remote.conflicting_wsl_ttys(host, all_cand_ttys, tty_cmds_fn=cached_cmds_fn, include_user=True)
        for sib in sibling_hosts:
            if h_bad:
                h_bad &= remote.conflicting_wsl_ttys(
                    sib, h_bad, tty_cmds_fn=cached_cmds_fn, include_user=False,
                )
            if a_bad:
                a_bad &= remote.conflicting_wsl_ttys(
                    sib, a_bad, tty_cmds_fn=cached_cmds_fn, include_user=True,
                )
        return h_bad, (a_bad | h_bad)

    hard_bad_ttys, all_bad_ttys = await asyncio.to_thread(_compute_fast_conflicts)
    by_sess = {
        sess: remote.match_tabs(
            clients, local, sess, excluded_ttys=hard_bad_ttys, ambiguous_excluded_ttys=all_bad_ttys,
        )
        for sess in {c[0] for c in clients}
    } if (clients and local) else {}
    other_matched = {t for sess, ttys in by_sess.items() if sess != tmux_session for t in ttys}
    wz_tty_set = set(wz_ttys.values())
    host_in_wezterm = bool(wz_tty_set) and any(
        t in wz_tty_set and t not in hard_bad_ttys for ttys in by_sess.values() for t in ttys
    )
    matched_ttys = [t for t in (by_sess.get(tmux_session) or []) if t not in hard_bad_ttys]
    pref = getattr(host, "terminal", "auto")
    if matched_ttys:
        wz_direct = next((("wezterm", p) for t in matched_ttys for p, pt in wz_ttys.items() if pt == t), None)
        it_direct = next((("iterm2", s) for t in matched_ttys for s, st in iterm_ttys.items() if st == t), None)
        direct_hit = (it_direct or wz_direct) if pref == "iterm2" else (wz_direct or it_direct)
        if direct_hit is not None:
            other_matched |= all_bad_ttys
            return direct_hit, host_in_wezterm, all_attached, other_matched

    # Direct TCP matching did not find an open panel tab: resolve destinations and fallback/tagged conflicts
    # only when an attached client can be selected or a tagged pane for `want_tags` exists.
    stale_sibs = _stale_potential_siblings(host, sibling_hosts, hosts, now_ts)
    want_tags = {f"{host.name}:{tmux_session}", *(f"{sib.name}:{tmux_session}" for sib in sibling_hosts)}
    tagged_ttys: set[str] = set()
    if isinstance(remote_tabs, dict):
        for p_obj, pt in wz_ttys.items():
            if remote_tabs.get(p_obj.sid) in want_tags and pt:
                tagged_ttys.add(pt)
    for s_id, st in iterm_ttys.items():
        if not st:
            continue
        it_tag = (
            (await remote_tag(iterm_term, s_id, remote_tabs))
            if iterm_term is not None
            else (remote_tabs.get(s_id, "") if isinstance(remote_tabs, dict) else "")
        )
        if it_tag in want_tags:
            tagged_ttys.add(st)
    eff_all_bad = set(all_bad_ttys)
    if stale_sibs and tagged_ttys and (eff_all_bad & tagged_ttys):
        for st_sib in stale_sibs:
            rem_tagged_bad = eff_all_bad & tagged_ttys
            if not rem_tagged_bad:
                break
            still_bad = await asyncio.to_thread(
                remote.conflicting_wsl_ttys, st_sib, rem_tagged_bad, tty_cmds_fn=cached_cmds_fn, include_user=True,
            )
            eff_all_bad -= (rem_tagged_bad - still_bad)
    other_matched |= eff_all_bad
    has_custom_attach = (
        callable(getattr(host, "default_attach", None))
        and getattr(host, "attach", None) != host.default_attach()
    )
    has_attached_session = bool(all_attached and tmux_session in all_attached)
    run_fallback = bool(
        has_attached_session
        and (not getattr(host, "direct", False) or has_custom_attach or bool(sibling_hosts))
    )
    sess_check_ttys = all_cand_ttys if run_fallback else tagged_ttys
    raw_dest_ttys = (
        cand_panel_ttys
        if run_fallback
        else (tagged_ttys if (all_attached is None or tmux_session in all_attached) else set())
    )
    dest_check_ttys = (raw_dest_ttys - tagged_ttys) if stale_sibs else raw_dest_ttys
    dest_cache: dict = {}
    if sess_check_ttys or dest_check_ttys:
        with getattr(host, "lock", None) or contextlib.nullcontext():
            host_rows = list((getattr(host, "rows", None) or {}).values())
        clicked_row = next(
            (
                r for r in host_rows
                if isinstance(r, dict)
                and r.get("tmux_session") == tmux_session
                and (not row_pane or r.get("pane") == row_pane)
            ),
            None,
        )

        def _compute_deferred_conflicts():
            w_sess = (
                remote.conflicting_session_ttys(
                    host, tmux_session, sess_check_ttys, tty_cmds_fn=cached_cmds_fn,
                    sibling_hosts=sibling_hosts, all_attached=all_attached,
                )
                if sess_check_ttys else set()
            )
            b_dest = (
                remote.conflicting_dest_ttys(
                    host, tmux_session, dest_check_ttys, tty_cmds_fn=cached_cmds_fn,
                    dest_cache=dest_cache, sibling_hosts=sibling_hosts,
                )
                if dest_check_ttys else set()
            )
            elsewhere = (
                {
                    t for t in dest_check_ttys
                    if remote.runs_elsewhere(
                        host, t, clients, unidentified, local, tmux_session,
                        tty_cmds_fn=cached_cmds_fn, row=clicked_row,
                        dest_cache=dest_cache, sibling_hosts=sibling_hosts,
                    )
                }
                if (clients and local and dest_check_ttys) else set()
            )
            return w_sess | b_dest | elsewhere

        other_matched |= await asyncio.to_thread(_compute_deferred_conflicts)

    if not matched_ttys and run_fallback:
        tty_titles = {**iterm_titles, **wz_titles}
        matched_ttys = await asyncio.to_thread(
            remote.fallback_target_ttys, host, tmux_session, tty_titles, all_attached, other_matched, row_pane,
            tty_cmds_fn=cached_cmds_fn, tagged_ttys=tagged_ttys,
            sibling_hosts=sibling_hosts, dest_cache=dest_cache,
        )
        if any(t in wz_tty_set for t in matched_ttys):
            host_in_wezterm = True
    if not matched_ttys:
        return None, host_in_wezterm, all_attached, other_matched
    wz_hit = next((("wezterm", p) for t in matched_ttys for p, pt in wz_ttys.items() if pt == t), None)
    it_hit = next((("iterm2", s) for t in matched_ttys for s, st in iterm_ttys.items() if st == t), None)
    if pref == "iterm2":
        return it_hit or wz_hit, host_in_wezterm, all_attached, other_matched
    return wz_hit or it_hit, host_in_wezterm, all_attached, other_matched


RECONNECT_WRAPPERS = {"wez-ssh", "autossh"}


def _paired_host_transports(host, tmux_session: str, hosts, now: float) -> set[str]:
    transports = set(_host_transports(host))
    if tmux_session:
        for cand in (hosts or ()):
            if cand is not host and _hosts_share_tmux_session(cand, host, tmux_session, now):
                transports |= _host_transports(cand)
    return transports


def _tagged_pane_disposition(job, tty, host, tmux_session, all_attached, other_matched_ttys, *, extra_transports=()):
    """Classify an unattached tagged pane: `'reconnect'` (plain interactive shell), `'activate'`
    (reconnect wrapper such as `wez-ssh` in its reconnect sleep), `'select'` (NAT, proxy, or
    custom transport while `tmux_session` still has an attached client), or `'stale'` (unrelated
    foreground app, zero attached clients for `tmux_session`, or proven to show something else)."""
    if job in remote.SHELLS:
        return "reconnect"
    transports = _host_transports(host) | set(extra_transports or ())
    custom_wrappers = transports - {"ssh", "mosh", "mosh-client"}
    is_wrapper = job in RECONNECT_WRAPPERS or job in custom_wrappers
    if not is_wrapper and job not in transports:
        return "stale"
    if tty and tty in other_matched_ttys:
        return "stale"
    if is_wrapper and (all_attached is None or tmux_session not in all_attached):
        return "activate"
    if all_attached is not None and tmux_session not in all_attached:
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


async def cancel_bus_tasks(bus_tasks):
    tasks = list(bus_tasks or ())
    for t in tasks:
        t.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    if isinstance(bus_tasks, set):
        bus_tasks.clear()


async def _probe_wezterm_ssh(sid, tty, fg_pid, hosts, remote_tabs, wz_state, probe_ts=None):
    """Background SSH probe: verify or update which `host:tmux_session` a focused WezTerm ssh pane attaches to."""
    try:
        verified_at = time.time() if probe_ts is None else probe_ts
        local = await asyncio.to_thread(remote.local_ssh_ends, None)
        matched_tag = None
        old_host, _, old_sess = remote_tabs.get(sid, "").partition(":")
        old_all_attached, old_elsewhere = "unprobed", False
        old_probe_ctx = None
        online_hosts = [h for h in hosts if getattr(h, "online", True) or getattr(h, "ts", 0.0) == 0.0]
        probe_ttys = set(local or ()) | ({tty} if tty else set())
        tty_cmds = await asyncio.to_thread(remote.local_tty_commands, probe_ttys) if (online_hosts and probe_ttys) else {}
        cached_cmds_fn = lambda cands: {t: tty_cmds.get(t, []) for t in cands}
        for h in online_hosts:
            snap_fn = getattr(h, "client_snapshot", None)
            if callable(snap_fn):
                clients, unidentified = await asyncio.to_thread(snap_fn)
            else:
                clients, unidentified = await asyncio.to_thread(h.clients), set()
            hard_bad, all_bad = await asyncio.to_thread(
                lambda h_cur=h: (
                    remote.conflicting_wsl_ttys(h_cur, probe_ttys, tty_cmds_fn=cached_cmds_fn, include_user=False),
                    remote.conflicting_wsl_ttys(h_cur, probe_ttys, tty_cmds_fn=cached_cmds_fn, include_user=True),
                )
            ) if probe_ttys else (set(), set())
            if h.name == old_host:
                old_all_attached = None if unidentified is None else ({c[0] for c in clients} | set(unidentified))
                old_probe_ctx = (h, clients, unidentified, all_bad)
            if local and tty in local and tty not in hard_bad:
                for tmux_session in sorted({c[0] for c in clients}):
                    if tty in remote.match_tabs(
                        clients, local, tmux_session, excluded_ttys=hard_bad, ambiguous_excluded_ttys=all_bad,
                    ):
                        matched_tag = f"{h.name}:{tmux_session}"
                        break
            if matched_tag:
                break
        if (
            not matched_tag
            and old_probe_ctx is not None
            and isinstance(old_all_attached, set)
            and old_sess in old_all_attached
        ):
            h_old, c_old, u_old, ab_old = old_probe_ctx
            old_sibs = [
                cand for cand in (hosts or ())
                if cand is not h_old and _hosts_share_tmux_session(cand, h_old, old_sess, verified_at)
            ]
            stale_old_sibs = _stale_potential_siblings(h_old, old_sibs, hosts, verified_at)
            probe_dest_cache: dict = {}

            def _check_old_elsewhere():
                eff_bad = set(ab_old)
                if (old_sibs or stale_old_sibs) and tty and tty in eff_bad:
                    if any(
                        tty not in remote.conflicting_wsl_ttys(
                            sib, {tty}, tty_cmds_fn=cached_cmds_fn, include_user=True,
                        )
                        for sib in (*old_sibs, *stale_old_sibs)
                    ):
                        eff_bad.discard(tty)
                if tty and tty in eff_bad:
                    return True
                if tty and tty in remote.conflicting_session_ttys(
                    h_old, old_sess, {tty}, tty_cmds_fn=cached_cmds_fn,
                    sibling_hosts=old_sibs, all_attached=old_all_attached,
                ):
                    return True
                if stale_old_sibs:
                    return False
                if tty and tty in remote.conflicting_dest_ttys(
                    h_old, old_sess, {tty}, tty_cmds_fn=cached_cmds_fn,
                    dest_cache=probe_dest_cache, sibling_hosts=old_sibs,
                ):
                    return True
                return remote.runs_elsewhere(
                    h_old, tty, c_old, u_old, local, old_sess,
                    tty_cmds_fn=cached_cmds_fn, dest_cache=probe_dest_cache, sibling_hosts=old_sibs,
                )

            old_elsewhere = await asyncio.to_thread(_check_old_elsewhere)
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
        t_hname, _, t_sess = tag.partition(":")
        tag_host = next((h for h in hosts if h.name == t_hname), None)
        if tag_host is None:
            return ""
        if getattr(tag_host, "is_herdr", False) and job in ("herdr", "herdr.exe"):
            cmds = (await asyncio.to_thread(remote.local_tty_commands, {pane.tty})).get(pane.tty) or []
            ok_herdr = any(
                is_remote_herdr_client_cmdline(
                    c,
                    target=getattr(tag_host, "ssh_target_host", tag_host.name),
                    session=getattr(tag_host, "herdr_session", "default"),
                )
                for c in cmds
            )
            if not ok_herdr:
                wz_state["verified_pids"].pop(pane.sid, None)
                remote_tabs.pop(pane.sid, None)
                wezterm_cli.save_remote_tabs(remote_tabs)
                return ""
            return tag
        return (
            tag
            if job in _paired_host_transports(tag_host, t_sess, hosts, now)
            else ""
        )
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


def _unwrap_iterm_backend(term):
    base = term.primary if isinstance(term, HybridBackend) else term
    return base if (base is not None and getattr(base, "name", "iterm2") == "iterm2") else None


def _is_shell_job(job: str | None) -> bool:
    return bool(job) and (job in remote.SHELLS or job.lstrip("-") in remote.SHELLS)


async def _resolve_iterm_herdr_focus_tag(
    term,
    sid: str,
    focus_tag: str,
    hosts,
    cache: dict[str, tuple],
    now: float,
) -> str:
    """Validate or discover `<host>:herdr` focus tag for iTerm2 session `sid`.

    When `herdr --remote <target>` connects, its deepest foreground child on the TTY is
    `herdr client` (`commandLine` in iTerm2), while the parent `herdr --remote <target>`
    remains visible in `remote.local_tty_commands({tty})`. Caches TTY inspection by
    `(job_pid, cand_sig)` for `WZ_REVALIDATE_S` seconds so `main_loop` does not poll `ps`
    every tick. Disconnected `hd-ssh` reconnect-sleep shells return `""`.
    """
    if focus_tag and not focus_tag.endswith(":herdr"):
        return focus_tag
    if focus_tag.endswith(":herdr"):
        f_hname = focus_tag.partition(":")[0]
        if any(h.name == f_hname and not getattr(h, "is_herdr", False) for h in (hosts or ())):
            return focus_tag
    herdr_hosts = [h for h in (hosts or ()) if getattr(h, "is_herdr", False)]
    if not herdr_hosts:
        return ""
    candidates = herdr_hosts

    it_base = _unwrap_iterm_backend(term)
    if it_base is None or not it_base.exists(sid):
        return ""
    for dead in [k for k in list(cache) if not it_base.exists(k)]:
        cache.pop(dead, None)

    f_job = ""
    with contextlib.suppress(Exception):
        f_job = await it_base.get(sid, "job_name") or ""
    f_job_low = f_job.lower()
    if not focus_tag and f_job_low not in ("herdr", "herdr.exe", "ssh"):
        cache.pop(sid, None)
        return ""

    f_cmd = ""
    with contextlib.suppress(Exception):
        f_cmd = await it_base.get(sid, "command_line") or ""
    may_have_herdr_fg = (
        f_job_low in ("herdr", "herdr.exe", "ssh")
        or _herdr_argv_tail(f_cmd) is not None
    )
    if not may_have_herdr_fg:
        cache.pop(sid, None)
        return ""

    direct_hits = [
        h for h in candidates
        if is_remote_herdr_client_cmdline(
            f_cmd,
            target=getattr(h, "ssh_target_host", h.name),
            session=getattr(h, "herdr_session", "default"),
        )
    ]
    if len(direct_hits) == 1:
        return f"{direct_hits[0].name}:herdr"
    if len(direct_hits) > 1:
        valid_tags = {f"{h.name}:herdr" for h in direct_hits}
        return focus_tag if focus_tag in valid_tags else ""

    f_tty = ""
    f_pid = None
    with contextlib.suppress(Exception):
        f_tty = await it_base.get(sid, "tty") or ""
    with contextlib.suppress(Exception):
        f_pid = as_pid(await it_base.get(sid, "job_pid"))
    if not isinstance(f_tty, str) or not f_tty.startswith("/dev/"):
        cache.pop(sid, None)
        return ""

    cand_sig = tuple(
        (h.name, getattr(h, "ssh_target_host", h.name), getattr(h, "herdr_session", "default"))
        for h in candidates
    )
    cached = cache.get(sid)
    if (
        f_pid is not None
        and cached is not None
        and cached[0] == f_pid
        and cached[1] == cand_sig
        and (now - cached[3]) < WZ_REVALIDATE_S
    ):
        hit_names = cached[2]
    else:
        cmds = (await asyncio.to_thread(remote.local_tty_commands, {f_tty})).get(f_tty) or []
        hit_names = tuple(
            h.name for h in candidates
            if any(
                is_remote_herdr_client_cmdline(
                    c,
                    target=getattr(h, "ssh_target_host", h.name),
                    session=getattr(h, "herdr_session", "default"),
                )
                for c in cmds
            )
        )
        if f_pid is not None:
            cache[sid] = (f_pid, cand_sig, hit_names, now)

    if len(hit_names) == 1:
        return f"{hit_names[0]}:herdr"
    if len(hit_names) > 1 and focus_tag in {f"{n}:herdr" for n in hit_names}:
        return focus_tag
    return ""


async def _raise_herdr_remote(term, host, row, remote_tabs) -> bool:
    """Focus `row['pane']` on a remote Herdr server and raise or open a local `herdr --remote` tab."""
    if await asyncio.to_thread(host.select, row["pane"]) is False:
        log("remote_raise", host=host.name, pane=row["pane"], ok=False, why="remote select failed")
        return False
    tag = f"{host.name}:herdr"
    target_host = getattr(host, "ssh_target_host", host.name)
    target_session = getattr(host, "herdr_session", "default")
    command = host.attach_command(row)
    pref = getattr(host, "terminal", "auto")
    sock, gui_pid = wezterm_cli.gui_socket_and_pid()
    sock_info = (sock, gui_pid) if (sock is not None and gui_pid is not None) else None
    wz_panes, wz_focused_sid, wz_active_ws, wz_gui_pid = await wezterm_cli.snapshot(sock_info=sock_info)
    if sock_info is None and wz_gui_pid is not None:
        sock_info = wezterm_cli.socket_for_sid(wezterm_cli.make_sid(wz_gui_pid, 0))
    live_wz_sids = {p.sid for p in wz_panes}
    wezterm_cli.prune_remote_tabs(remote_tabs, live_wz_sids)
    iterm_term = _unwrap_iterm_backend(term)

    wz_rows = []
    wz_probe_ttys: set[str] = set()
    for p in wz_panes:
        p_job = await asyncio.to_thread(wezterm_cli.tty_foreground_job, p.tty)
        p_job_low = (p_job or "").lower()
        wz_rows.append((p, p_job, p_job_low))
        if p.tty and (
            p_job_low in ("herdr", "herdr.exe", "ssh", "hd-ssh", "hd-ssh.sh")
            or _is_shell_job(p_job)
            or remote_tabs.get(p.sid) == tag
        ):
            wz_probe_ttys.add(p.tty)
    wz_tty_cmds = (await asyncio.to_thread(remote.local_tty_commands, wz_probe_ttys)) if wz_probe_ttys else {}

    wz_connected = None
    wz_wrapper = None
    wz_reconnect = None
    wz_lower_tagged = []
    for p, p_job, p_job_low in wz_rows:
        p_cmds = wz_tty_cmds.get(p.tty) or []
        matches_remote = any(
            is_remote_herdr_client_cmdline(c, target=target_host, session=target_session) for c in p_cmds
        )
        matches_wrapper = any(
            is_hd_ssh_client_cmdline(c, target=target_host, session=target_session) for c in p_cmds
        )
        has_any_hd_ssh = p_job_low in ("hd-ssh", "hd-ssh.sh") or any(_is_hd_ssh_invocation(c) for c in p_cmds)
        if remote_tabs.get(p.sid) == tag:
            if matches_remote:
                if wz_connected is None:
                    wz_connected = (p, "active", "connected")
                continue
            if matches_wrapper:
                wz_lower_tagged.append(p)
                if wz_wrapper is None:
                    wz_wrapper = (p, "active", "wrapper")
                continue
            if _is_shell_job(p_job) and not has_any_hd_ssh:
                wz_lower_tagged.append(p)
                if wz_reconnect is None:
                    wz_reconnect = (p, "reconnect", "reconnect")
                continue
            remote_tabs.pop(p.sid, None)
            wezterm_cli.save_remote_tabs(remote_tabs)
            continue
        if matches_remote and wz_connected is None:
            wz_connected = (p, "active", "connected")
        elif matches_wrapper and wz_wrapper is None:
            wz_wrapper = (p, "active", "wrapper")
    wz_choice = wz_connected or wz_wrapper or wz_reconnect
    if wz_choice is not None:
        dropped_wz = False
        for stale_p in wz_lower_tagged:
            if stale_p.sid != wz_choice[0].sid and remote_tabs.get(stale_p.sid) == tag:
                remote_tabs.pop(stale_p.sid, None)
                dropped_wz = True
        if dropped_wz:
            wezterm_cli.save_remote_tabs(remote_tabs)
    wz_hit = (wz_choice[0], wz_choice[1]) if wz_choice is not None else None
    wz_tier = wz_choice[2] if wz_choice is not None else None

    it_rows = []
    it_probe_ttys: set[str] = set()
    for s in iterm_term.session_ids(managed=False, minimized=False) if iterm_term is not None else ():
        try:
            s_tag = await remote_tag(iterm_term, s, remote_tabs)
            s_job = await iterm_term.get(s, "job_name")
            s_cmd = ""
            with contextlib.suppress(Exception):
                s_cmd = await iterm_term.get(s, "command_line") or ""
            s_tty = ""
            with contextlib.suppress(Exception):
                s_tty = await iterm_term.get(s, "tty") or ""
            s_job_low = (s_job or "").lower()
            eff_job = (
                (wezterm_cli.command_job_name(s_cmd) or s_job)
                if (_is_shell_job(s_job) and s_cmd)
                else (s_job or "")
            )
            eff_job_low = eff_job.lower()
            is_herdr_fg = s_job_low in ("herdr", "herdr.exe") or _herdr_argv_tail(s_cmd) is not None
            direct_herdr = is_remote_herdr_client_cmdline(
                s_cmd, target=target_host, session=target_session,
            )
            direct_wrapper = is_hd_ssh_client_cmdline(
                s_cmd, target=target_host, session=target_session,
            )
            it_rows.append((
                s, s_tag, s_job, s_cmd, s_tty,
                s_job_low, eff_job, eff_job_low, is_herdr_fg, direct_herdr, direct_wrapper,
            ))
            if (
                not direct_herdr
                and isinstance(s_tty, str)
                and s_tty.startswith("/dev/")
                and (
                    is_herdr_fg
                    or s_job_low == "ssh"
                    or eff_job_low in ("hd-ssh", "hd-ssh.sh")
                    or _is_hd_ssh_invocation(s_cmd)
                    or _is_shell_job(s_job)
                    or s_tag == tag
                )
            ):
                it_probe_ttys.add(s_tty)
        except Exception:  # noqa: BLE001
            continue
    it_tty_cmds = (await asyncio.to_thread(remote.local_tty_commands, it_probe_ttys)) if it_probe_ttys else {}

    it_connected = None
    it_wrapper = None
    it_reconnect = None
    it_lower_tagged: list[str] = []
    for (
        s, s_tag, s_job, s_cmd, s_tty,
        s_job_low, eff_job, eff_job_low, is_herdr_fg, direct_herdr, direct_wrapper,
    ) in it_rows:
        try:
            t_cmds = it_tty_cmds.get(s_tty) or []
            matches_it_remote = direct_herdr or any(
                is_remote_herdr_client_cmdline(c, target=target_host, session=target_session)
                for c in t_cmds
            )
            matches_it_wrapper = direct_wrapper or any(
                is_hd_ssh_client_cmdline(c, target=target_host, session=target_session)
                for c in t_cmds
            )
            has_any_hd_ssh = (
                _is_hd_ssh_invocation(s_cmd)
                or eff_job_low in ("hd-ssh", "hd-ssh.sh")
                or any(_is_hd_ssh_invocation(c) for c in t_cmds)
            )
            if s_tag == tag:
                if matches_it_remote:
                    if it_connected is None:
                        it_connected = (s, "active", "connected")
                    continue
                if matches_it_wrapper:
                    it_lower_tagged.append(s)
                    if it_wrapper is None:
                        it_wrapper = (s, "active", "wrapper")
                    continue
                if _is_shell_job(s_job) and _is_shell_job(eff_job) and not is_herdr_fg and s_job_low != "ssh" and not has_any_hd_ssh:
                    it_lower_tagged.append(s)
                    if it_reconnect is None:
                        it_reconnect = (s, "reconnect", "reconnect")
                    continue
                await iterm_term.set_tag(s, "")
                remote_tabs[s] = ""
                continue
            if matches_it_remote and it_connected is None:
                it_connected = (s, "active", "connected")
            elif matches_it_wrapper and it_wrapper is None:
                it_wrapper = (s, "active", "wrapper")
        except Exception:  # noqa: BLE001
            continue
    it_choice = it_connected or it_wrapper or it_reconnect
    if it_choice is not None:
        for stale_sid in it_lower_tagged:
            if stale_sid != it_choice[0] and remote_tabs.get(stale_sid) == tag:
                with contextlib.suppress(Exception):
                    await iterm_term.set_tag(stale_sid, "")
                remote_tabs[stale_sid] = ""
    it_hit = (it_choice[0], it_choice[1]) if it_choice is not None else None
    it_tier = it_choice[2] if it_choice is not None else None

    tier_rank = {"connected": 3, "wrapper": 2, "reconnect": 1, None: 0}
    picked_kind, picked = None, None
    if tier_rank[it_tier] > tier_rank[wz_tier]:
        picked_kind, picked = "iterm2", it_hit
    elif tier_rank[wz_tier] > tier_rank[it_tier]:
        picked_kind, picked = "wezterm", wz_hit
    elif pref == "iterm2" and it_hit is not None:
        picked_kind, picked = "iterm2", it_hit
    elif wz_hit is not None:
        picked_kind, picked = "wezterm", wz_hit
    elif it_hit is not None:
        picked_kind, picked = "iterm2", it_hit

    if picked is not None:
        obj, mode = picked
        if picked_kind == "wezterm":
            bound_sock = sock_info if (sock_info and sock_info[1] == obj.gui_pid) else wezterm_cli.socket_for_sid(obj.sid)
            if bound_sock is None:
                return False
            if mode == "reconnect":
                if not command or not await wezterm_cli.send_text(
                    obj.pane_id, command + "\n", sock_info=bound_sock, require_socket=True,
                ):
                    return False
            remote_tabs[obj.sid] = tag
            wezterm_cli.save_remote_tabs(remote_tabs)
            if not await wezterm_cli.activate_pane(obj.pane_id, sock_info=bound_sock, require_socket=True):
                return False
            log("remote_raise", host=host.name, pane=row["pane"], ok=True, tab=obj.sid, terminal="wezterm")
            return True
        if mode == "reconnect":
            if not command:
                return False
            await iterm_term.send_text(obj, command + "\n")
        await iterm_term.set_tag(obj, tag)
        remote_tabs[obj] = tag
        await iterm_term.activate(obj)
        log("remote_raise", host=host.name, pane=row["pane"], ok=True, tab=obj, terminal="iterm2")
        return True

    if not command:
        log("remote_raise", host=host.name, pane=row["pane"], ok=False, why="no attach command")
        return False

    if pref == "wezterm" or (iterm_term is None and wz_gui_pid):
        use_wezterm = True
    elif pref == "iterm2" and iterm_term is not None:
        use_wezterm = False
    else:
        use_wezterm = bool(wz_gui_pid) and (
            iterm_term is None or await asyncio.to_thread(wezterm_cli.is_frontmost)
        )

    if use_wezterm and wz_gui_pid:
        focused_wp = next((p for p in wz_panes if p.sid == wz_focused_sid and p.workspace == wz_active_ws), None)
        any_vis = focused_wp or next((p for p in wz_panes if p.workspace == wz_active_ws), None)
        win_id = any_vis.window_id if any_vis is not None else None
        spawned = await wezterm_cli.spawn_tab(window_id=win_id, workspace=wz_active_ws, sock_info=sock_info)
        if spawned is not None:
            new_sid, new_pane_id = spawned
            await asyncio.sleep(0.5)
            bound_new = wezterm_cli.socket_for_sid(new_sid) or sock_info
            if bound_new is None or not await wezterm_cli.send_text(
                new_pane_id, command + "\n", sock_info=bound_new, require_socket=True,
            ):
                return False
            remote_tabs[new_sid] = tag
            wezterm_cli.save_remote_tabs(remote_tabs)
            if not await wezterm_cli.activate_pane(new_pane_id, sock_info=bound_new, require_socket=True):
                return False
            log("remote_raise", host=host.name, pane=row["pane"], ok=True, tab=new_sid, terminal="wezterm")
            return True

    target_term = iterm_term or term
    if target_term is None:
        log("remote_raise", host=host.name, pane=row["pane"], ok=False, why="no local terminal")
        return False
    it_target = await new_front_tab(target_term)
    await target_term.set_tag(it_target, tag)
    remote_tabs[it_target] = tag
    await asyncio.sleep(0.5)
    await target_term.send_text(it_target, command + "\n")
    await target_term.activate(it_target)
    log("remote_raise", host=host.name, pane=row["pane"], ok=True, tab=it_target, terminal=getattr(target_term, "name", "iterm2"))
    return True


async def raise_remote(term, host, row, remote_tabs, *, hosts=()):
    """A click on a remote row. A local tab (WezTerm or iTerm2) already attached to that host and
    tmux session (found by its ssh connection, or opened here before): select the row's window and
    pane there (tmux), or attach again if the connection ended. Else open a new tab in the target
    terminal (`host.terminal`: 'wezterm', 'iterm2', or 'auto') and run the host's attach command.
    Returns True when the tab was raised/activated, False on failure."""
    if not row["pane"]:  # a Windows session outside tmux (windows_host.py)
        log("remote_raise", host=host.name, pane="", ok=False, why="not in tmux")
        return False
    if getattr(host, "is_herdr", False):
        return await _raise_herdr_remote(term, host, row, remote_tabs)
    tag = f"{host.name}:{row['tmux_session']}"
    now_ts = time.time()
    sibling_hosts = [
        cand for cand in (hosts or ())
        if cand is not host and _hosts_share_tmux_session(cand, host, row["tmux_session"], now_ts)
    ]
    tag_owners = [(tag, host), *((f"{sib.name}:{row['tmux_session']}", sib) for sib in sibling_hosts)]
    valid_tags = {t_name for t_name, _ in tag_owners}
    host_own_transports = _host_transports(host)
    paired_transports = _paired_host_transports(host, row["tmux_session"], hosts, now_ts)
    pref = getattr(host, "terminal", "auto")
    sock, gui_pid = wezterm_cli.gui_socket_and_pid()
    sock_info = (sock, gui_pid) if (sock is not None and gui_pid is not None) else None
    wz_panes, wz_focused_sid, wz_active_ws, wz_gui_pid = await wezterm_cli.snapshot(sock_info=sock_info)
    if sock_info is None and wz_gui_pid is not None:
        sock_info = wezterm_cli.socket_for_sid(wezterm_cli.make_sid(wz_gui_pid, 0))
    live_wz_sids = {p.sid for p in wz_panes}
    wezterm_cli.prune_remote_tabs(remote_tabs, live_wz_sids)
    iterm_term = _unwrap_iterm_backend(term)

    target, host_in_wezterm, all_attached, other_matched = await _attached_remote_target(
        iterm_term, host, row["tmux_session"], wz_panes,
        row_pane=row.get("pane", ""), remote_tabs=remote_tabs, hosts=hosts,
    )
    target_mode = "select" if target is not None else None
    chosen_job = ""
    if target is not None:
        kind, obj = target
        if kind == "wezterm":
            cur_t = remote_tabs.get(obj.sid, "")
            if cur_t != tag:
                w_job = (await asyncio.to_thread(wezterm_cli.tty_foreground_job, obj.tty)) if cur_t in valid_tags else ""
                if not (cur_t in valid_tags and w_job and w_job not in remote.SHELLS and w_job not in host_own_transports):
                    remote_tabs[obj.sid] = tag
                    wezterm_cli.save_remote_tabs(remote_tabs)
                chosen_job = w_job
        elif iterm_term is not None:
            cur_it = await remote_tag(iterm_term, obj, remote_tabs)
            if cur_it != tag:
                it_job = (await iterm_term.get(obj, "job_name")) if cur_it in valid_tags else ""
                if not (cur_it in valid_tags and it_job and it_job not in remote.SHELLS and it_job not in host_own_transports):
                    await iterm_term.set_tag(obj, tag)
                    remote_tabs[obj] = tag
                chosen_job = it_job or ""

    if target is None:
        wz_tagged = None
        for want_t, tag_owner in tag_owners:
            if wz_tagged is not None:
                break
            for p in wz_panes:
                if remote_tabs.get(p.sid) != want_t:
                    continue
                p_job = await asyncio.to_thread(wezterm_cli.tty_foreground_job, p.tty)
                disp = _tagged_pane_disposition(
                    p_job, p.tty, tag_owner, row["tmux_session"], all_attached, other_matched,
                    extra_transports=paired_transports,
                )
                if disp != "stale":
                    wz_tagged = ("wezterm", p, disp, p_job or "")
                    break
                if tag_owner is host:
                    remote_tabs.pop(p.sid, None)
                    wezterm_cli.save_remote_tabs(remote_tabs)
        it_tagged = None
        it_sids = list(iterm_term.session_ids(managed=False, minimized=False)) if iterm_term is not None else []
        for want_t, tag_owner in tag_owners:
            if it_tagged is not None:
                break
            for s in it_sids:
                if it_tagged is None and await remote_tag(iterm_term, s, remote_tabs) == want_t:
                    s_job = await iterm_term.get(s, "job_name")
                    if s_job in remote.SHELLS:
                        try:
                            s_cmd = await iterm_term.get(s, "command_line")
                        except Exception:  # noqa: BLE001
                            s_cmd = ""
                        if s_cmd:
                            s_job = wezterm_cli.command_job_name(s_cmd) or s_job
                    try:
                        s_tty = await iterm_term.get(s, "tty")
                    except Exception:  # noqa: BLE001
                        s_tty = ""
                    disp = _tagged_pane_disposition(
                        s_job, s_tty, tag_owner, row["tmux_session"], all_attached, other_matched,
                        extra_transports=paired_transports,
                    )
                    if disp != "stale":
                        it_tagged = ("iterm2", s, disp, s_job or "")
                    elif tag_owner is host:
                        await iterm_term.set_tag(s, "")
                        remote_tabs[s] = ""
        chosen = (it_tagged or wz_tagged) if pref == "iterm2" else (wz_tagged or it_tagged)
        if chosen is not None:
            target = (chosen[0], chosen[1])
            target_mode = chosen[2]
            chosen_job = chosen[3]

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
            elif target_mode == "activate":
                await asyncio.to_thread(host.select, row["pane"])
            else:
                if await asyncio.to_thread(host.select, row["pane"]) is False:
                    log("remote_raise", host=host.name, pane=row["pane"], ok=False,
                        why="remote select failed", tab=obj.sid, terminal="wezterm")
                    return False
            cur_wz_tag = remote_tabs.get(obj.sid, "")
            keep_sib_transport = (
                target_mode != "reconnect"
                and cur_wz_tag in valid_tags
                and cur_wz_tag != tag
                and bool(chosen_job)
                and chosen_job not in remote.SHELLS
                and chosen_job not in host_own_transports
            )
            if cur_wz_tag != tag and not keep_sib_transport:
                remote_tabs[obj.sid] = tag
                wezterm_cli.save_remote_tabs(remote_tabs)
            if not await wezterm_cli.activate_pane(obj.pane_id, sock_info=bound_sock, require_socket=True):
                log("remote_raise", host=host.name, pane=row["pane"], ok=False,
                    why="wezterm activate-pane failed", tab=obj.sid, terminal="wezterm")
                return False
            log("remote_raise", host=host.name, pane=row["pane"], ok=True, tab=obj.sid, terminal="wezterm")
            return True
        if target_mode == "reconnect":
            if not command:
                log("remote_raise", host=host.name, pane=row["pane"], ok=False,
                    why="no attach command", tab=obj, terminal="iterm2")
                return False
            await term.send_text(obj, command + "\n")
        elif target_mode == "activate":
            await asyncio.to_thread(host.select, row["pane"])
        else:
            if await asyncio.to_thread(host.select, row["pane"]) is False:
                log("remote_raise", host=host.name, pane=row["pane"], ok=False,
                    why="remote select failed", tab=obj, terminal="iterm2")
                return False
        cur_it_tag = await remote_tag(iterm_term, obj, remote_tabs) if iterm_term is not None else ""
        keep_it_transport = (
            target_mode != "reconnect"
            and cur_it_tag in valid_tags
            and cur_it_tag != tag
            and bool(chosen_job)
            and chosen_job not in remote.SHELLS
            and chosen_job not in host_own_transports
        )
        if iterm_term is not None and cur_it_tag != tag and not keep_it_transport:
            await iterm_term.set_tag(obj, tag)
            remote_tabs[obj] = tag
        await term.activate(obj)
        log("remote_raise", host=host.name, pane=row["pane"], ok=True, tab=obj, terminal="iterm2")
        return True

    if not command:
        log("remote_raise", host=host.name, pane=row["pane"], ok=False, why="no attach command")
        return False

    if pref == "wezterm" or iterm_term is None:
        use_wezterm = True
    elif pref == "iterm2":
        use_wezterm = False
    else:
        host_prefixes = (f"{host.name}:", *(f"{sib.name}:" for sib in sibling_hosts))
        wz_has_host = host_in_wezterm or any(
            remote_tabs.get(sid, "").startswith(host_prefixes) for sid in live_wz_sids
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
        if iterm_term is None or pref == "wezterm":
            log("remote_raise", host=host.name, pane=row["pane"], ok=False, why="wezterm spawn failed")
            return False

    it_target = await new_front_tab(iterm_term)
    await iterm_term.set_tag(it_target, tag)
    remote_tabs[it_target] = tag
    await asyncio.sleep(0.5)  # let the new shell start, so it reads the typed text at its prompt
    await iterm_term.send_text(it_target, command + "\n")
    await iterm_term.activate(it_target)
    log("remote_raise", host=host.name, pane=row["pane"], ok=True, tab=it_target, terminal="iterm2")
    return True


def _authorized_host_devices(hosts) -> dict[str, set[str]]:
    """Map `{host.name: allowed_bus_device_ids}` without letting one host's auto-discovered
    `bus_device` claim another host's `name` or configured `device` alias."""
    out: dict[str, set[str]] = {}
    host_list = list(hosts or ())
    for h in host_list:
        cfg_dev = getattr(h, "configured_device", None)
        reserved_by_others = {
            ident
            for o in host_list if o is not h
            for ident in (o.name, getattr(o, "configured_device", None))
            if ident
        }
        fn = getattr(h, "authorized_devices", None)
        raw = set(fn()) if callable(fn) else {h.name, *([cfg_dev] if cfg_dev else [])}
        allowed = {d for d in raw if d == h.name or d == cfg_dev or d not in reserved_by_others}
        out[h.name] = allowed
    return out


def _device_file_drop_permissions(hosts, host_devices: dict[str, set[str]] | None = None) -> dict[str, bool]:
    """Map authorized remote `agent-bus` device IDs to `can_file_drop` so `bus_remote` rows
    belonging to configured `'observe'`-only or untrusted hosts cannot accept file drops."""
    auth = host_devices if isinstance(host_devices, dict) else _authorized_host_devices(hosts)
    out: dict[str, bool] = {}
    for h in hosts or ():
        allows = trusted.host_allows(h, "file_drop")
        for dev in auth.get(h.name, ()):
            if isinstance(dev, str) and dev and dev != "local":
                out[dev] = out.get(dev, True) and allows
    return out


def _owns_tab_id(sid: str, term_name: str, *, include_herdr: bool = False) -> bool:
    """True when local session `sid` belongs to the active backend (`wz-*`, `hd-*`, or iTerm2 UUID)."""
    s = str(sid)
    if states.HERDR_ID_RE.fullmatch(s):
        return term_name == "herdr" or include_herdr
    is_wz = bool(states.WEZTERM_ID_RE.fullmatch(s))
    if term_name == "herdr":
        return False
    return is_wz if term_name == "wezterm" else not is_wz


def _tmux_server_pids(skeys: dict[str, set[str]]) -> set[str]:
    out: set[str] = set()
    for ks in (skeys or {}).values():
        for k in ks:
            if isinstance(k, str) and k.startswith("tmux-"):
                parts = k.split("-", 2)
                if len(parts) == 3 and parts[1].isdigit():
                    out.add(parts[1])
    return out


def _host_tmux_pairing_info(h, now: float):
    fn_pair = getattr(h, "tmux_identity_for_pairing", None)
    if callable(fn_pair):
        return fn_pair(now)
    fn_fresh = getattr(h, "fresh_tmux_topology", None)
    if callable(fn_fresh):
        topo = fn_fresh(now)
        return (True, *topo) if topo is not None else None
    return None


def _stale_potential_siblings(h_target, active_siblings, hosts, now: float) -> list:
    """Candidate sibling hosts whose pairing state with `h_target` is temporarily unknown
    (e.g. wake from sleep before both hosts rescan, or transient sibling scan timeout)."""
    if h_target is None or not hosts or remote._host_uses_container_wrapper(h_target):
        return []
    active_ids = {id(s) for s in (active_siblings or ())}
    target_fresh = _host_tmux_pairing_info(h_target, now) is not None
    with getattr(h_target, "lock", None) or contextlib.nullcontext():
        t_mid = (getattr(h_target, "tmux_machine_id", "") or "").strip().lower()
        t_host = (getattr(h_target, "tmux_host", "") or "").strip().lower().split(".")[0]
        t_ts = float(getattr(h_target, "tmux_ts", 0.0) or 0.0)
    t_has_wsl = bool(getattr(h_target, "wsl", None))
    out = []
    for cand in hosts:
        if cand is h_target or id(cand) in active_ids or remote._host_uses_container_wrapper(cand):
            continue
        cand_fresh = _host_tmux_pairing_info(cand, now) is not None
        if target_fresh and cand_fresh:
            continue
        with getattr(cand, "lock", None) or contextlib.nullcontext():
            c_mid = (getattr(cand, "tmux_machine_id", "") or "").strip().lower()
            c_host = (getattr(cand, "tmux_host", "") or "").strip().lower().split(".")[0]
            c_ts = float(getattr(cand, "tmux_ts", 0.0) or 0.0)
        if t_mid and c_mid:
            if t_mid == c_mid:
                out.append(cand)
            continue
        if t_host and c_host and t_host == c_host:
            out.append(cand)
            continue
        if (t_ts == 0.0 or c_ts == 0.0) and (t_has_wsl or bool(getattr(cand, "wsl", None))):
            out.append(cand)
    return out


def _hosts_share_tmux_session(h, tag_host, tag_sess: str, now: float) -> bool:
    """True when `h` and `tag_host` scan the same live WSL/Linux tmux server and share `tag_sess`."""
    if tag_host is None or not tag_sess:
        return False
    info_h = _host_tmux_pairing_info(h, now)
    info_t = _host_tmux_pairing_info(tag_host, now)
    if not info_h or not info_t:
        return False
    if h is tag_host:
        return True
    _, _, h_thost, h_mid, h_skeys, _ = info_h
    _, _, t_thost, t_mid, t_skeys, _ = info_t
    if not h_thost or not t_thost or h_thost.split(".")[0] != t_thost.split(".")[0]:
        return False
    if (h_mid or t_mid) and h_mid != t_mid:
        return False
    d_h = remote._expected_wsl_distro(h)
    d_t = remote._expected_wsl_distro(tag_host)
    if d_h and d_t and d_h != d_t:
        return False
    u_h = remote._expected_wsl_user(h)
    u_t = remote._expected_wsl_user(tag_host)
    if u_h and u_t and u_h != u_t:
        return False
    if remote._host_uses_container_wrapper(h) or remote._host_uses_container_wrapper(tag_host):
        return False
    if not (_tmux_server_pids(h_skeys) & _tmux_server_pids(t_skeys)):
        return False
    if h_mid:
        return True
    if remote._connect_uses_nested_transport(h) or remote._connect_uses_nested_transport(tag_host):
        return False
    c_h = h.cached_ssh_destinations() if callable(getattr(h, "cached_ssh_destinations", None)) else set()
    c_t = tag_host.cached_ssh_destinations() if callable(getattr(tag_host, "cached_ssh_destinations", None)) else set()
    h_ep = {(str(d[1]), str(d[2]), str(d[3]) if len(d) > 3 else "") for d in c_h if isinstance(d, tuple) and len(d) >= 3 and d[1]}
    t_ep = {(str(d[1]), str(d[2]), str(d[3]) if len(d) > 3 else "") for d in c_t if isinstance(d, tuple) and len(d) >= 3 and d[1]}
    fn_cfg_h = getattr(h, "configured_ssh_endpoints", None)
    fn_cfg_t = getattr(tag_host, "configured_ssh_endpoints", None)
    raw_cfg_h = fn_cfg_h(tag_sess) if callable(fn_cfg_h) else set()
    raw_cfg_t = fn_cfg_t(tag_sess) if callable(fn_cfg_t) else set()
    cfg_h = {(str(e[0]), str(e[1]), str(e[2]) if len(e) > 2 else "") for e in raw_cfg_h if isinstance(e, tuple) and len(e) >= 2 and e[0]}
    cfg_t = {(str(e[0]), str(e[1]), str(e[2]) if len(e) > 2 else "") for e in raw_cfg_t if isinstance(e, tuple) and len(e) >= 2 and e[0]}
    h_proxies = {e[2] for e in (h_ep or cfg_h)}
    t_proxies = {e[2] for e in (t_ep or cfg_t)}
    if h_proxies and t_proxies and not (h_proxies & t_proxies):
        return False
    with getattr(h, "lock", None) or contextlib.nullcontext():
        sd_h = (getattr(h, "scanned_wsl_distro", "") or "").strip().lower()
    with getattr(tag_host, "lock", None) or contextlib.nullcontext():
        sd_t = (getattr(tag_host, "scanned_wsl_distro", "") or "").strip().lower()
    needs_dynamic_union = (
        getattr(h, "_attach_dest_row_dependent", False)
        or getattr(tag_host, "_attach_dest_row_dependent", False)
        or not getattr(h, "_attach_dest_resolved", True)
        or not getattr(tag_host, "_attach_dest_resolved", True)
    )
    is_win_wsl_pair = callable(getattr(h, "change_windows_bus", None)) != callable(
        getattr(tag_host, "change_windows_bus", None)
    )
    if is_win_wsl_pair and sd_h and sd_t and sd_h == sd_t:
        h_hp = {(e[0], e[2]) for e in h_ep}
        t_hp = {(e[0], e[2]) for e in t_ep}
        cfg_h_hp = {(e[0], e[2]) for e in cfg_h}
        cfg_t_hp = {(e[0], e[2]) for e in cfg_t}
        if h_hp and t_hp:
            if h_hp & t_hp:
                return True
            if needs_dynamic_union:
                return bool((h_hp | cfg_h_hp) & (t_hp | cfg_t_hp))
            return False
        return bool(cfg_h_hp and cfg_t_hp and (cfg_h_hp & cfg_t_hp))
    if h_ep and t_ep:
        if h_ep & t_ep:
            return True
        if needs_dynamic_union:
            return bool((h_ep | cfg_h) & (t_ep | cfg_t))
        return False
    return bool(cfg_h and cfg_t and (cfg_h & cfg_t))


def remote_panel_rows(hosts, now, started, focus_tag, last_focus, pins, done_at, notified, notify_reset,
                      device_file_drop: dict[str, bool] | None = None):
    """Panel rows of the remote hosts' agents. Claude's status file has no "done": a remote agent
    that went from working to idle shows as done until the person looks at it (focus or click)."""
    bus_on = bus.is_enabled()
    dev_drop = (_device_file_drop_permissions(hosts) if device_file_drop is None else device_file_drop) if bus_on else {}
    tag_host_name, _, tag_sess = focus_tag.partition(":") if focus_tag else ("", "", "")
    tag_host = next((cand for cand in hosts if cand.name == tag_host_name), None) if tag_host_name else None
    shared_hosts: list = []
    shared_active_keys: set[str] | None = None
    if tag_host is not None and tag_sess:
        shared_topos = []
        for cand in hosts:
            if _hosts_share_tmux_session(cand, tag_host, tag_sess, now):
                shared_hosts.append(cand)
                topo_c = cand.fresh_tmux_topology(now) if callable(getattr(cand, "fresh_tmux_topology", None)) else None
                if topo_c is not None:
                    shared_topos.append(topo_c)
        if shared_topos:
            newest_topo = max(shared_topos, key=lambda t: t[0])
            shared_active_keys = newest_topo[4].get(tag_sess, set())
        else:
            shared_hosts = []
    out = []
    for rank, h in enumerate(hosts):
        fresh = h.fresh_rows(now)
        with getattr(h, "lock", None) or contextlib.nullcontext():
            is_trusted = getattr(h, "trusted", False)
            bus_ok = bool(bus_on and getattr(h, "has_bus", False))
        caps = sorted(trusted.host_capabilities(h))
        can_team = bool(bus_on and trusted.host_allows(h, "team"))
        can_close_host = trusted.host_allows(h, "close")
        can_file_drop = bool(bus_on and trusted.host_allows(h, "file_drop"))
        order = remote_order(rank, fresh)
        in_shared_group = shared_active_keys is not None and any(cand is h for cand in shared_hosts)
        has_fresh_active = (
            (h.fresh_tmux_topology(now) is not None)
            if (getattr(h, "_tracks_tmux_topology", False) and callable(getattr(h, "fresh_tmux_topology", None)))
            else True
        )
        for key, r in fresh.items():
            sid = f"{h.name}:{key}"
            state = r["state"]
            if state == states.WORKING:
                done_at[sid] = None
            elif state == states.IDLE and sid in done_at and done_at[sid] is None:
                done_at[sid] = r["since"]  # seen working, now idle: the turn is done
            if in_shared_group:
                row_tkey = remote.tmux_key(r.get("tmux_pid"), r.get("pane")) or (
                    key if isinstance(key, str) and key.startswith("tmux-") else None
                )
                focused = bool(r.get("pane") and r.get("tmux_session") == tag_sess and row_tkey in shared_active_keys)
            else:
                expected_focus_tag = (
                    f"{h.name}:herdr"
                    if getattr(h, "is_herdr", False)
                    else f"{h.name}:{r['tmux_session']}"
                )
                focused = (
                    has_fresh_active
                    and bool(focus_tag)
                    and focus_tag == expected_focus_tag
                    and bool(r["active"])
                )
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
            row_closable = bool(can_close_host and r.get("pane") and not _is_windows_unclosable_row(key, r, h))
            row_bus_dev = (r.get("bus") or {}).get("device") if isinstance(r.get("bus"), dict) else None
            if not (isinstance(row_bus_dev, str) and row_bus_dev and row_bus_dev != "local"):
                if callable(getattr(h, "change_windows_bus", None)) and not r.get("win_native"):
                    row_bus_dev = getattr(h, "wsl_bus_device", None) or getattr(h, "configured_device", None) or h.name
                else:
                    row_bus_dev = getattr(h, "effective_device", h.name)
            row_can_file_drop = bool(can_file_drop and dev_drop.get(row_bus_dev, True))
            out.append({"session": sid, "name": r["name"], "agent": r["agent"], "state": state, "cwd": r["cwd"],
                        "detail": r.get("detail", ""), "question": r.get("question"), "resets_at": resets,
                        "since": r["since"], "last": r["since"], "buried": False, "focused": focused,
                        "pinned": sid in pins, "model": r.get("model"), "cpu": r.get("cpu"),
                        "mem_mb": r.get("mem_mb"), "hot": False, "quota": r.get("quota"), "status": r.get("status"),
                        "bus": r.get("bus") if bus_on else None, "trusted": is_trusted, "bus_ok": bus_ok,
                        "permissions": caps, "can_team": can_team,
                        "can_close": row_closable,
                        "can_file_drop": row_can_file_drop,
                        "win_native": bool(r.get("win_native")),
                        "agent_session": r.get("agent_session"),
                        "unseen": state == states.DONE and not focused and lf < r["since"],
                        "host": h.name, "place": f"{r['tmux_session']}:{r['window']}" if r["pane"] else None, "order": order[key]})
    return out


async def restore_all(term, filter_fn=None) -> bool:
    """Newest bury first: each saved index is exact for the window as it was at that bury.
    Returns True when every targeted entry was found and unburied cleanly."""
    buried = load_buried()
    items = [(sid, info) for sid, info in buried.items() if filter_fn is None or filter_fn(sid)]
    if not items:
        return True
    all_ok = True
    await wait_keyboard_quiet(5)  # wait at most once for the whole batch
    for sid, info in sorted(items,
                            key=lambda kv: _num_ts(kv[1].get("ts") if isinstance(kv[1], dict) else None, 0.0),
                            reverse=True):
        ok = await term.unbury(sid, info)
        if not ok:
            all_ok = False
        log("restore", session=sid, found=ok)
        cur = load_buried()
        cur.pop(sid, None)
        save_buried(cur)
    return all_ok


RELOAD = "reload"
AUTORELOAD_SETTLE_S = 2.0
PACKAGE_DIR = Path(__file__).resolve().parent
_pending_reload = False
_sigusr1_managed = False
_stop_requested = False
VALID_TERMINALS = ("iterm2", "wezterm", "herdr", "auto")


def _note_usr1(_signum, _frame):
    global _pending_reload
    _pending_reload = True


def install_sigusr1_fallback():
    """Restore the process-level SIGUSR1 handler whenever an asyncio event loop detaches."""
    if _sigusr1_managed and hasattr(signal, "SIGUSR1"):
        signal.signal(signal.SIGUSR1, _note_usr1)


def configured_terminal(config=None) -> str:
    cfg = states.load_config() if config is None else config
    raw = cfg.get("terminal") if isinstance(cfg, dict) else None
    val = raw.strip().lower() if isinstance(raw, str) else "iterm2"
    return val if val in VALID_TERMINALS else "iterm2"


def wezterm_running() -> bool:
    sock, gui_pid = wezterm_cli.gui_socket_and_pid()
    return sock is not None and gui_pid is not None


def herdr_enabled(config=None) -> bool:
    """True when local Herdr integration is enabled (default True; configurable via `"herdr"`)."""
    cfg = states.load_config() if config is None else config
    if configured_terminal(cfg) == "herdr":
        return True
    if not isinstance(cfg, dict) or "herdr" not in cfg:
        return True
    val = cfg["herdr"]
    if isinstance(val, bool):
        return val
    if isinstance(val, dict):
        return val.get("enabled", True) is not False
    return True


def herdr_running(*, verify_rpc: bool = True) -> bool:
    """True when a local Herdr server socket exists (and answers `session.snapshot` when `verify_rpc=True`)."""
    if verify_rpc:
        return herdr_cli.probe_live_socket()
    return bool(herdr_cli.discover_sockets(use_cli_fallback=False))


def _higher_priority_gui_ready(rt: dict | None, *, now_mono: float | None = None) -> bool:
    """True when iTerm2 or WezTerm is ready and past its retry cooldown in `rt`."""
    now_m = time.monotonic() if now_mono is None else float(now_mono)
    it_after = float((rt or {}).get("iterm_retry_after", 0.0))
    wz_after = float((rt or {}).get("wz_retry_after", 0.0))
    return (now_m >= it_after and iterm2_connectable()) or (now_m >= wz_after and wezterm_running())


def _maybe_wrap_hybrid(primary, config=None):
    """Compose a real `ITerm2Backend` or `WezTermBackend` with `HerdrBackend` when enabled."""
    if type(primary) in (ITerm2Backend, WezTermBackend) and herdr_enabled(config):
        return HybridBackend(primary, HerdrBackend())
    return primary


def validate_config(data) -> None:
    """Validate types and bounds of `config.json` before applying live edits or passing `--check`."""
    if not isinstance(data, dict):
        raise TypeError("config root must be a JSON object")
    if "terminal" in data:
        t = data["terminal"]
        if not isinstance(t, str) or t.strip().lower() not in VALID_TERMINALS:
            raise ValueError('"terminal" must be "iterm2", "wezterm", "herdr", or "auto"')
    if "herdr" in data:
        hd = data["herdr"]
        if isinstance(hd, dict):
            if "enabled" in hd and not isinstance(hd["enabled"], bool):
                raise TypeError('"herdr.enabled" must be a boolean')
        elif not isinstance(hd, bool):
            raise TypeError('"herdr" must be a boolean or an object')
    if "bus" in data:
        bs = data["bus"]
        if isinstance(bs, dict):
            if "enabled" in bs and not isinstance(bs["enabled"], bool):
                raise TypeError('"bus.enabled" must be a boolean')
            if "herdr_metadata" in bs and not isinstance(bs["herdr_metadata"], bool):
                raise TypeError('"bus.herdr_metadata" must be a boolean')
        elif not isinstance(bs, bool):
            raise TypeError('"bus" must be a boolean or an object')
    if "update_check" in data and not isinstance(data["update_check"], bool):
        raise TypeError('"update_check" must be a boolean')
    if "panel" in data and not isinstance(data["panel"], dict):
        raise TypeError('"panel" must be an object')
    if "daemon" in data:
        d = data["daemon"]
        if not isinstance(d, dict):
            raise TypeError('"daemon" must be an object')
        if "n_active" in d:
            n = d["n_active"]
            if not isinstance(n, int) or isinstance(n, bool) or n < 1:
                raise ValueError('"daemon.n_active" must be an integer >= 1')
        for num_key in ("cap_grace_min", "idle_min", "working_park_s", "cpu_hot_pct", "cpu_hot_min"):
            if num_key in d:
                val = d[num_key]
                if not _is_finite_num(val) or val < 0:
                    raise ValueError(f'"daemon.{num_key}" must be a finite number >= 0')
        for bool_key in ("notify_limit_reset", "reopen", "reopen_agy_bus_capture"):
            if bool_key in d and not isinstance(d[bool_key], bool):
                raise TypeError(f'"daemon.{bool_key}" must be a boolean')
    if "agents" in data:
        ag = data["agents"]
        if not isinstance(ag, dict):
            raise TypeError('"agents" must be an object')
        if "extra" in ag:
            extra = ag["extra"]
            if not isinstance(extra, list) or not all(isinstance(x, str) and x.strip() for x in extra):
                raise TypeError('"agents.extra" must be a list of non-empty strings')
    if "remote" in data:
        rem = data["remote"]
        if not isinstance(rem, dict):
            raise TypeError('"remote" must be an object')
        if "terminal" in rem:
            rt = rem["terminal"]
            if not isinstance(rt, str) or rt.strip().lower() not in remote.REMOTE_TERMINALS:
                raise ValueError('"remote.terminal" must be "auto", "wezterm", or "iterm2"')
        if "trusted" in rem and not trusted.valid_rule(rem["trusted"]):
            raise ValueError('"remote.trusted" must be true, false, "tailscale", or "tailscale-all"')
        if "trusted_tags" in rem and rem["trusted_tags"] is not None:
            tt = rem["trusted_tags"]
            if not isinstance(tt, list) or not all(isinstance(x, str) and x.strip() for x in tt):
                raise TypeError('"remote.trusted_tags" must be a list of tag strings')
        if "permissions" in rem and not trusted.valid_permissions(rem["permissions"]):
            raise ValueError('"remote.permissions" must be "observe", "peer", "full", or a capability list')
        if "idle_interval_s" in rem and rem["idle_interval_s"] not in (None, False):
            ii = rem["idle_interval_s"]
            if not _is_finite_num(ii) or ii < 0:
                raise ValueError('"remote.idle_interval_s" must be >= 0')
        if "hosts" in rem:
            hs = rem["hosts"]
            if not isinstance(hs, list):
                raise TypeError('"remote.hosts" must be a list')
            seen_names: set[str] = set()
            for i, h in enumerate(hs):
                if not isinstance(h, dict):
                    raise TypeError(f'"remote.hosts[{i}]" must be an object')
                if "enabled" in h and not isinstance(h["enabled"], bool):
                    raise TypeError(f'"remote.hosts[{i}].enabled" must be a boolean')
                if "permissions" in h and not trusted.valid_permissions(h["permissions"]):
                    raise ValueError(f'"remote.hosts[{i}].permissions" is invalid')
                raw_name = h.get("name")
                if raw_name is not None:
                    if not isinstance(raw_name, str) or not remote.NAME_RE.fullmatch(raw_name):
                        raise ValueError(f'"remote.hosts[{i}].name" is invalid')
                    if raw_name in seen_names:
                        raise ValueError(f'duplicate host name "{raw_name}" in "remote.hosts"')
                    seen_names.add(raw_name)
                if h.get("enabled", True) is False:
                    continue
                if not isinstance(raw_name, str) or not remote.NAME_RE.fullmatch(raw_name):
                    raise ValueError(f'"remote.hosts[{i}].name" is required for enabled hosts')
                if "device" in h and h["device"] is not None:
                    dev = h["device"]
                    if not isinstance(dev, str) or not remote.NAME_RE.fullmatch(dev.strip()):
                        raise ValueError(f'"remote.hosts[{i}].device" is invalid')
                htype = "tmux"
                if "type" in h and h["type"] is not None:
                    if not isinstance(h["type"], str) or h["type"].strip().lower() not in remote.HOST_TYPES:
                        raise ValueError(f'"remote.hosts[{i}].type" must be "tmux" or "herdr"')
                    htype = h["type"].strip().lower()
                if "machine" in h and h["machine"] is not None:
                    if not remote.valid_herdr_machine(h["machine"]):
                        raise ValueError(f'"remote.hosts[{i}].machine" is invalid')
                conn = h.get("connect")
                if htype == "herdr" and conn is None:
                    eff_machine = h.get("machine") if h.get("machine") is not None else raw_name
                    if not remote.valid_herdr_machine(eff_machine):
                        raise ValueError(f'"remote.hosts[{i}].machine" is invalid')
                elif not isinstance(conn, list) or not conn or not all(isinstance(x, str) and x for x in conn):
                    raise TypeError(f'"remote.hosts[{i}].connect" must be a non-empty list of strings')
                if "share_connection" in h and not isinstance(h["share_connection"], bool):
                    raise TypeError(f'"remote.hosts[{i}].share_connection" must be a boolean')
                if "attach" in h and h["attach"] is not None and not isinstance(h["attach"], str):
                    raise TypeError(f'"remote.hosts[{i}].attach" must be a string')
                if "terminal" in h:
                    ht = h["terminal"]
                    if not isinstance(ht, str) or ht.strip().lower() not in remote.REMOTE_TERMINALS:
                        raise ValueError(f'"remote.hosts[{i}].terminal" must be "auto", "wezterm", or "iterm2"')
                if "interval_s" in h:
                    iv = h["interval_s"]
                    if not _is_finite_num(iv) or iv < 1:
                        raise ValueError(f'"remote.hosts[{i}].interval_s" must be >= 1')
                if "idle_interval_s" in h and h["idle_interval_s"] not in (None, False):
                    hiv = h["idle_interval_s"]
                    if not _is_finite_num(hiv) or hiv < 0:
                        raise ValueError(f'"remote.hosts[{i}].idle_interval_s" must be >= 0')
                if "trusted" in h and not trusted.valid_rule(h["trusted"]):
                    raise ValueError(f'"remote.hosts[{i}].trusted" is invalid')
                if "trusted_tags" in h and h["trusted_tags"] is not None:
                    htt = h["trusted_tags"]
                    if not isinstance(htt, list) or not all(isinstance(x, str) and x.strip() for x in htt):
                        raise TypeError(f'"remote.hosts[{i}].trusted_tags" must be a list of strings')
                if "wsl" in h and h["wsl"] is not None:
                    from agent_hover import windows_host
                    if not windows_host.valid_wsl(h["wsl"]):
                        raise ValueError(f'"remote.hosts[{i}].wsl" is invalid')
                if "wsl_agents" in h and not isinstance(h["wsl_agents"], bool):
                    raise TypeError(f'"remote.hosts[{i}].wsl_agents" must be a boolean')


def _active_config_path() -> Path:
    return states.CONFIG_FILE if states.CONFIG_FILE != states._ORIG_CONFIG_FILE else (states.HOME / "config.json")


class ConfigWatcher:
    """Watch `~/.agent-hover/config.json` `(st_ino, st_mtime_ns, st_size)` once per tick.
    Logs `config_error` once per broken file signature and keeps the last valid config."""

    def __init__(self, initial=None, log_fn=None):
        self.log = log_fn or log
        self.path = _active_config_path()
        self.sig = self._stat_sig(self.path)
        self.bad_sig = None
        if isinstance(initial, dict):
            self.config = dict(initial)
        else:
            loaded = states.load_config()
            try:
                validate_config(loaded)
                self.config = loaded
            except (TypeError, ValueError, KeyError, AttributeError) as e:
                self.bad_sig = self.sig
                self.log("config_error", path=str(self.path), error=str(e)[:200])
                self.config = {}
        bus.set_validated_config(self.path, self.config)

    @staticmethod
    def _stat_sig(path: Path):
        try:
            st = path.stat()
            return (st.st_ino, st.st_mtime_ns, st.st_size)
        except FileNotFoundError:
            return None
        except OSError:
            return "err"

    def poll(self) -> tuple[bool, dict]:
        p = _active_config_path()
        sig = self._stat_sig(p)
        if p == self.path and sig == self.sig:
            return False, self.config
        self.path = p
        if sig == "err":
            return False, self.config
        if sig is None:
            changed = bool(self.config)
            self.sig = None
            self.bad_sig = None
            self.config = {}
            bus.set_validated_config(self.path, self.config)
            return changed, self.config
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            validate_config(data)
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as e:
            self.sig = sig
            if self.bad_sig != sig:
                self.bad_sig = sig
                self.log("config_error", path=str(p), error=str(e)[:200])
            return False, self.config
        changed = data != self.config
        self.sig = sig
        self.bad_sig = None
        self.config = data
        bus.set_validated_config(self.path, self.config)
        return changed, self.config


def _host_sig(h):
    fn = getattr(h, "config_signature", None)
    if callable(fn):
        return fn()
    return (type(h).__name__, getattr(h, "name", ""), tuple(getattr(h, "connect", ())))


def reconcile_remote_hosts(current_hosts, config, log_fn=None, start=True, async_stop=True):
    """Reconcile live remote `Host` objects against `config`:
    keep unchanged hosts running with their existing mux connections and cached state;
    mark removed/disabled/reconfigured old hosts stopped synchronously in 0 ms and offload blocking
    `ssh -O exit` mux teardown to a daemon thread so the 1 s event loop never stalls."""
    say = log_fn or log
    desired = remote.load_hosts(config, log=say)
    old_by_name = {h.name: h for h in (current_hosts or ())}
    desired_by_name = {h.name: h for h in desired}
    to_stop = []
    for name, old_h in old_by_name.items():
        new_h = desired_by_name.get(name)
        if new_h is None or _host_sig(old_h) != _host_sig(new_h):
            mark_fn = getattr(old_h, "mark_stopped", None)
            if callable(mark_fn):
                mark_fn()
            to_stop.append(old_h)
    for old_h in to_stop:
        if async_stop:
            threading.Thread(
                target=old_h.stop, name=f"remote-stop-{getattr(old_h, 'name', '?')}", daemon=True,
            ).start()
        else:
            old_h.stop()
    out = []
    for new_h in desired:
        old_h = old_by_name.get(new_h.name)
        stopped_ev = getattr(old_h, "stopped", None) if old_h is not None else None
        still_alive = (old_h is not None
                       and not getattr(old_h, "_stopped", False)
                       and not (stopped_ev is not None and stopped_ev.is_set()))
        if still_alive and _host_sig(old_h) == _host_sig(new_h):
            out.append(old_h)
        else:
            if start:
                new_h.start()
            out.append(new_h)
    return out


def verify_daemon_check(python_exe=None, timeout=10.0) -> tuple[bool, str]:
    """Run `python -m agent_hover.daemon --check` in a clean subprocess before auto-reloading."""
    exe = python_exe or sys.executable
    try:
        proc = subprocess.Popen(
            [exe, "-m", "agent_hover.daemon", "--check"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=str(REPO), env={**os.environ, "AGENT_HOVER_AUTORELOAD": "0"},
            start_new_session=True,
        )
    except OSError as e:
        return False, str(e)
    try:
        out_b, err_b = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        remote._kill_and_reap(proc)
        return False, "timeout"
    out_s = out_b.decode("utf-8", "replace")
    err_s = err_b.decode("utf-8", "replace")
    ok = proc.returncode == 0 and "agent-hover: ready" in out_s
    return ok, (err_s.strip() or out_s.strip())[-200:]


def _package_py_snapshot(pkg_dir: Path = PACKAGE_DIR) -> dict[str, tuple[int, int]]:
    snap: dict[str, tuple[int, int]] = {}
    for folder in (pkg_dir, pkg_dir / "backends"):
        try:
            with os.scandir(folder) as it:
                for entry in it:
                    if entry.name.endswith(".py") and not entry.name.startswith("."):
                        try:
                            st = entry.stat()
                            snap[entry.path] = (st.st_mtime_ns, st.st_size)
                        except OSError:
                            pass
        except OSError:
            pass
    return snap


class CodeReloadWatcher:
    """Watch `agent_hover/**/*.py` for settled edits (`2.0 s`) and validate `--check` before auto-reloading."""

    def __init__(self, pkg_dir: Path = PACKAGE_DIR, settle_s: float = AUTORELOAD_SETTLE_S,
                 checker=verify_daemon_check, log_fn=None):
        self.pkg_dir = pkg_dir
        self.settle_s = settle_s
        self.checker = checker
        self.log = log_fn or log
        self.baseline = _package_py_snapshot(pkg_dir)
        self.changed_snap = None
        self.changed_at = None
        self.failed_snap = None

    @staticmethod
    def enabled() -> bool:
        return os.environ.get("AGENT_HOVER_AUTORELOAD", "1") != "0"

    def _ready_to_verify(self, now_mono: float | None = None) -> dict[str, tuple[int, int]] | None:
        if not self.enabled():
            return None
        now_m = time.monotonic() if now_mono is None else float(now_mono)
        cur = _package_py_snapshot(self.pkg_dir)
        if cur == self.baseline:
            self.changed_snap = None
            self.changed_at = None
            self.failed_snap = None
            return None
        if cur != self.changed_snap:
            self.changed_snap = cur
            self.changed_at = now_m
            self.failed_snap = None
            return None
        if self.changed_at is None or (now_m - self.changed_at) < self.settle_s:
            return None
        if self.failed_snap == cur:
            return None
        return cur

    def poll(self, now_mono: float | None = None) -> bool:
        cur = self._ready_to_verify(now_mono)
        if cur is None:
            return False
        ok, detail = self.checker()
        if ok:
            return True
        self.failed_snap = cur
        self.log("autoreload_check_failed", error=str(detail)[:200])
        return False

    async def poll_async(self, now_mono: float | None = None) -> bool:
        cur = self._ready_to_verify(now_mono)
        if cur is None:
            return False
        ok, detail = await asyncio.to_thread(self.checker)
        if ok:
            return True
        self.failed_snap = cur
        self.log("autoreload_check_failed", error=str(detail)[:200])
        return False


RELOAD_BUS_DRAIN_TIMEOUT_S = 95.0  # covers 60s agy promotion + 90s cross-device sync in _exec_bus_drop
MAX_RELOAD_IPC_FD_BYTES = 1048576


def _consume_reload_ipc_fd(fd: int | None) -> list[dict]:
    """Read and immediately close an unlinked inherited `--reload-ipc-fd` across `os.execv`."""
    if not isinstance(fd, int) or isinstance(fd, bool) or fd < 0:
        return []
    chunks: list[bytes] = []
    total = 0
    try:
        with contextlib.suppress(OSError):
            os.lseek(fd, 0, os.SEEK_SET)
        while total <= MAX_RELOAD_IPC_FD_BYTES:
            buf = os.read(fd, min(65536, MAX_RELOAD_IPC_FD_BYTES + 1 - total))
            if not buf:
                break
            chunks.append(buf)
            total += len(buf)
    except OSError:
        return []
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)
    if total > MAX_RELOAD_IPC_FD_BYTES or not chunks:
        return []
    try:
        raw = json.loads(b"".join(chunks).decode("utf-8", "strict"))
    except (UnicodeDecodeError, ValueError):
        return []
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, dict) and validate_ipc_request(item) is None]


def _open_reload_ipc_fd(items: list[dict] | None) -> int | None:
    """Write validated leftover IPC requests into an unlinked anonymous temporary file descriptor."""
    valid = [item for item in (items or ()) if isinstance(item, dict) and validate_ipc_request(item) is None]
    if not valid:
        return None
    payload = json.dumps(valid, allow_nan=False).encode("utf-8")
    if len(payload) > MAX_RELOAD_IPC_FD_BYTES:
        return None
    tmpf = tempfile.TemporaryFile(mode="w+b")
    try:
        tmpf.write(payload)
        tmpf.flush()
        os.lseek(tmpf.fileno(), 0, os.SEEK_SET)
        fd = os.dup(tmpf.fileno())
    finally:
        tmpf.close()
    try:
        os.set_inheritable(fd, True)
        return fd
    except OSError:
        with contextlib.suppress(OSError):
            os.close(fd)
        return None


def _strip_internal_reload_flags(argv: list[str]) -> list[str]:
    """Strip one-shot reload flags (`--keep-buried`, `--reload-ipc-fd`) before `os.execv`."""
    out: list[str] = []
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--keep-buried":
            i += 1
            continue
        if arg == "--reload-ipc-fd":
            i += 2
            continue
        if arg.startswith("--reload-ipc-fd="):
            i += 1
            continue
        out.append(arg)
        i += 1
    return out


def _get_shared_code_watcher(rt: dict | None) -> CodeReloadWatcher:
    if isinstance(rt, dict):
        cw = rt.get("code_watcher")
        if isinstance(cw, CodeReloadWatcher):
            return cw
        cw = CodeReloadWatcher(log_fn=log)
        rt["code_watcher"] = cw
        return cw
    return CodeReloadWatcher(log_fn=log)


def _has_active_bus_tasks(bus_tasks: set) -> bool:
    return any(not t.done() for t in list(bus_tasks))


def new_remote_runtime(shared_hosts=False, initial_ipc: list[dict] | None = None):
    return {
        "done": {},
        "notified": set(),
        "last_focus": {},
        "hosts": None,
        "shared_hosts": bool(shared_hosts),
        "cfg_watcher": None,
        "code_watcher": None,
        "ipc_queue": list(initial_ipc) if initial_ipc else [],
        "iterm_retry_after": 0.0,
        "wz_retry_after": 0.0,
        "hd_retry_after": 0.0,
    }


def _acquire_remote_hosts(rt, config=None):
    """Return `(hosts, owns_hosts)`. When `rt['shared_hosts']` is True (`run_reconnecting`),
    hosts persist across mode transitions and reconcile against `config` on every transition."""
    cfg = states.load_config() if config is None else config
    if rt is not None and rt.get("shared_hosts"):
        cur = rt.get("hosts")
        if cur is None:
            hosts = remote.load_hosts(cfg, log=log)
            for h in hosts:
                h.start()
            rt["hosts"] = hosts
        else:
            rt["hosts"] = reconcile_remote_hosts(cur, cfg, log_fn=log, start=True)
        return rt["hosts"], False
    hosts = remote.load_hosts(cfg, log=log)
    for h in hosts:
        h.start()
    return hosts, True


def stop_remote_runtime(rt):
    hosts = (rt or {}).get("hosts")
    if hosts:
        for h in hosts:
            h.stop()
        rt["hosts"] = None


async def run(conn, args, remote_rt=None, term=None):
    global _pending_reload
    if term is None:
        term = await ITerm2Backend.connect(conn, ONLY_WINDOWS)
    if args.restore:
        return await restore_all(term)
    rt = new_remote_runtime() if remote_rt is None else remote_rt
    cfg_watcher = rt.get("cfg_watcher")
    if not isinstance(cfg_watcher, ConfigWatcher):
        cfg_watcher = ConfigWatcher(log_fn=log)
        rt["cfg_watcher"] = cfg_watcher
    term = _maybe_wrap_hybrid(term, cfg_watcher.config)
    apply_config(args, cfg_watcher.config)
    cfg = Config(n_active=args.n, idle_park_s=args.idle_min * 60, working_park_s=args.working_park_s,
                 cap_grace_s=args.cap_grace_min * 60)
    focus = Focus()
    await focus.refresh(term)

    stop = asyncio.Event()
    reload_ev = asyncio.Event()
    switch_terminal_ev = asyncio.Event()
    stop_requested = [False]
    reload_reason = ["sigusr1"]
    reload_requested_at = [0.0]
    switch_requested_at = [0.0]
    bus_tasks = set()
    loop = asyncio.get_running_loop()

    def _request_stop():
        global _pending_reload
        _pending_reload = False
        stop_requested[0] = True
        reload_requested_at[0] = 0.0
        switch_requested_at[0] = 0.0
        reload_ev.clear()
        switch_terminal_ev.clear()
        stop.set()

    def _request_reload():
        if stop_requested[0]:
            return
        if not reload_requested_at[0]:
            reload_requested_at[0] = time.monotonic()
        if not _has_active_bus_tasks(bus_tasks):
            reload_ev.set()
            stop.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, _request_stop)
    if hasattr(signal, "SIGUSR1"):
        loop.add_signal_handler(signal.SIGUSR1, _request_reload)
    if _pending_reload:
        _pending_reload = False
        _request_reload()

    started = time.time()
    # Last focus and state start of each tab, from before a restart (activity.py): a tab with
    # them keeps its real last activity, so a restart does not make every tab look recent.
    saved_focus, saved_since = activity.load(started)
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
    last_saved_sessions = None
    ours = load_buried()
    # Time the Mac slept (lid closed): idle times leave it out (sleeps.py).
    slept = sleeps.Sleeps()
    last_sleep = sleeps.kernel_last_sleep()
    if last_sleep:
        slept.add(*last_sleep)
    slept.observe(time.time())
    offer.expire(started)
    init_cfg = cfg_watcher.config
    daemon_cfg = init_cfg.get("daemon") if isinstance(init_cfg.get("daemon"), dict) else {}
    reopen_on = daemon_cfg.get("reopen") is not False
    reopen_at = started + reopen.CHECK_AFTER_S if reopen_on and saver.prev else None
    deferring = False  # automatic unburies wait while the person types
    since = dict(saved_since)  # session -> (state, time the daemon first saw that state)
    names, names_ts = {}, 0.0
    tab_titles = {}  # session -> (time read, title from its transcript): for a placeholder tab name
    models = {}  # session -> (time read, model or None)
    commands_ts, job_pids = 0.0, {}  # iTerm2 session -> its foreground job (from the usage scan)
    usage, hot, hot_since, usage_ts = {}, {}, {}, 0.0  # session -> (cpu, MB) / bool / time hot began
    codex_paths, codex_ts = {}, 0.0  # Codex session ID -> its session file
    codex_limit_seen: set[tuple[str, float]] = set()
    agy_ts, claude_ts = 0.0, 0.0
    quotas, quota_ts = {}, 0.0  # session -> usage limits of its agent (quota.py)
    subs, agy_tasks, subs_ts, held, listed = {}, {}, 0.0, set(), []  # session -> its subagents / agy tasks (subagents.py)
    real, recs, where = {}, {}, {}
    statuses = {}  # session -> model, effort and context use of its agent session (quota.py)
    notify_reset = daemon_cfg.get("notify_limit_reset") is not False
    update_on = init_cfg.get("update_check") is True
    update = load_update() if update_on else {}
    update_ts = update.get("checked", 0.0) if isinstance(update.get("checked"), (int, float)) else 0.0
    seed_checked, seed_ts = {}, 0.0
    hosts, owns_hosts = _acquire_remote_hosts(rt, config=init_cfg)
    code_watcher = _get_shared_code_watcher(rt)
    shared_ipc_queue = rt.setdefault("ipc_queue", [])
    ipc_server = RequestSocketServer(log_fn=log, queue=shared_ipc_queue)
    await ipc_server.start()
    remote_tabs = wezterm_cli.load_remote_tabs()
    remote_done, remote_notified = rt["done"], rt["notified"]
    wz_focus = new_wz_focus_state()
    it_herdr_focus: dict[str, tuple] = {}
    bus_notice = [None]
    live_cfg = init_cfg
    term_name = getattr(term, "name", "iterm2")
    log("start", apply=args.apply, terminal=term_name,
        herdr=isinstance(term, (HerdrBackend, HybridBackend)),
        bus=bus.is_enabled(init_cfg),
        n=cfg.n_active, cap_grace_s=cfg.cap_grace_s,
        idle_park_s=cfg.idle_park_s, working_park_s=cfg.working_park_s, remote=[h.name for h in hosts])
    try:
        while not stop.is_set():
            now = time.time()
            t0 = time.monotonic()
            parts = {}  # seconds per part of this tick, logged only when the tick is slow
            cfg_changed, live_cfg = cfg_watcher.poll()
            if cfg_changed:
                agents_changed = apply_config(args, live_cfg)
                if agents_changed:
                    seed_checked.clear()
                    seed_ts = 0.0
                cfg = Config(n_active=args.n, idle_park_s=args.idle_min * 60, working_park_s=args.working_park_s,
                             cap_grace_s=args.cap_grace_min * 60)
                d_cfg = live_cfg.get("daemon") if isinstance(live_cfg.get("daemon"), dict) else {}
                notify_reset = d_cfg.get("notify_limit_reset") is not False
                reopen_on = d_cfg.get("reopen") is not False
                if not reopen_on:
                    reopen_at = None
                was_update_on, update_on = update_on, (live_cfg.get("update_check") is True)
                if update_on and not was_update_on:
                    update = load_update()
                    update_ts = update.get("checked", 0.0) if isinstance(update.get("checked"), (int, float)) else 0.0
                hosts = reconcile_remote_hosts(hosts, live_cfg, log_fn=log, start=True)
                if rt is not None and rt.get("shared_hosts"):
                    rt["hosts"] = hosts
                log("config_reloaded", n=cfg.n_active, cap_grace_s=cfg.cap_grace_s,
                    idle_park_s=cfg.idle_park_s, working_park_s=cfg.working_park_s,
                    remote=[h.name for h in hosts])
                want_term = configured_terminal(live_cfg)
                want_hybrid = term_name in ("iterm2", "wezterm") and herdr_enabled(live_cfg)
                cur_hybrid = isinstance(term, HybridBackend)
                raw_primary = term.primary if cur_hybrid else term
                can_toggle_hybrid = type(raw_primary) in (ITerm2Backend, WezTermBackend)
                need_term_switch = (
                    (want_term in ("iterm2", "wezterm", "herdr") and want_term != term_name)
                    or (want_term == "auto" and term_name == "herdr" and _higher_priority_gui_ready(rt))
                )
                if can_toggle_hybrid and want_hybrid != cur_hybrid and not need_term_switch:
                    if want_hybrid:
                        term = HybridBackend(raw_primary, HerdrBackend())
                    else:
                        await term.close_streams()
                        term = raw_primary
                if need_term_switch and rt.get("shared_hosts"):
                    if not switch_requested_at[0]:
                        switch_requested_at[0] = time.monotonic()
                    if not _has_active_bus_tasks(bus_tasks):
                        switch_terminal_ev.set()
                        stop.set()
                        break
                else:
                    switch_requested_at[0] = 0.0
            found = slept.observe(now)
            if found:
                log("slept", start=round(found[0], 1), end=round(found[1], 1), s=round(found[1] - found[0]))
            await term.refresh()
            await focus.refresh(term)
            parts["refresh"] = time.monotonic() - t0
            has_herdr_panes = (
                term_name == "herdr"
                or (isinstance(term, HybridBackend) and bool(term.herdr.session_ids()))
            )
            if now - seed_ts > SEED_SCAN_S:
                if (
                    term_name == "herdr"
                    and configured_terminal(live_cfg) == "auto"
                    and rt.get("shared_hosts")
                    and _higher_priority_gui_ready(rt)
                ):
                    if not switch_requested_at[0]:
                        switch_requested_at[0] = time.monotonic()
                    if not _has_active_bus_tasks(bus_tasks):
                        switch_terminal_ev.set()
                        stop.set()
                        break
                t = time.monotonic()
                await seed_agents(term, states.read_states(), seed_checked)
                live = {*term.session_ids(managed=False), *term.buried()}
                if live:  # an empty list may be an iTerm2 hiccup: delete nothing then
                    keep = live | {
                        k for k in states.read_states()
                        if not _owns_tab_id(k, term_name, include_herdr=has_herdr_panes)
                    }
                    for sid in states.prune_states(keep):
                        log("state_pruned", session=sid)
                parts["seed"] = time.monotonic() - t
                seed_ts = now
            real = states.read_states()
            if now - subs_ts > SUBAGENT_SCAN_S:
                subs_ts = now
                active = {s: real[s] for s in listed if s in real}
                subs = await asyncio.to_thread(subagents.scan, active, now)
                agy_tasks = await asyncio.to_thread(subagents.scan_agy_tasks, active, now)
            recs = subagents.overlay(real, subs, agy_tasks)  # write state files only from real, not from recs
            now_held = {sid for sid, r in recs.items() if r is not real[sid]}
            for sid in now_held ^ held:
                log("subagents_hold" if sid in now_held else "subagents_release", session=sid)
            held = now_held
            where, counts = layout(term)
            buried_now = set(term.buried())
            ours = load_buried()

            # The person unburied one of ours by hand: pin it until its state changes.
            # Preserve entries belonging to the other local terminal backend (`wz-*` vs iTerm2 UUID).
            for sid in list(ours):
                if states.HERDR_ID_RE.fullmatch(str(sid)):
                    ours.pop(sid, None)
                    continue
                if not _owns_tab_id(sid, term_name):
                    continue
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
                pins.sync(
                    real, live, now,
                    keep=lambda k: bool(remote.split_sid(k)) or not _owns_tab_id(k, term_name, include_herdr=has_herdr_panes),
                )
                hidden.sync(
                    real, live, now, moved=rest_state_moved,
                    keep=lambda k: not _owns_tab_id(k, term_name, include_herdr=has_herdr_panes),
                )
            for sid in list(hidden):
                if not _owns_tab_id(sid, term_name, include_herdr=has_herdr_panes) or sid not in live or sid not in real:
                    continue  # other backend, gone, or not found again yet; no record yet (reopen)
                state = real.get(sid, {}).get("state")
                if state != hidden[sid]:
                    hidden.pop(sid)  # it waits, ends its turn, or starts work: show it by the rules
                    if state == states.IDLE:
                        pinned[sid] = state  # a turn that ends in idle (seeded Claude, Codex abort): show it too
                    log("hide_end", session=sid, state=state)

            if ipc_server.has_pending() or pending_requests():
                t = time.monotonic()
                await handle_requests(term, ours, last_focus, hosts, remote_tabs, hidden, focus, args.apply, pins,
                                      offer, real, bus_tasks=bus_tasks, bus_notice=bus_notice, overlay_recs=recs,
                                      ipc_queue=shared_ipc_queue)
                parts["requests"] = time.monotonic() - t
                await term.refresh()
                await focus.refresh(term)
                where, counts = layout(term)
                buried_now = set(term.buried())

            if focus.session and focus.app_active:
                last_focus[focus.session] = now
            tabs, release = [], []
            for sid in ours:
                if not _owns_tab_id(sid, term_name):
                    continue
                if sid not in recs or recs[sid].get("state") == states.ENDED:
                    release.append(sid)  # agent gone or state unknown: give the tab back
            for sid, r in recs.items():
                if states.HERDR_ID_RE.fullmatch(str(sid)):
                    # Herdr manages workspaces/tabs in its own sidebar (no iTerm2/WezTerm parking).
                    if sid in where:
                        rule_times(sid, r, since, last_focus, known, False, started)
                    continue
                if not _owns_tab_id(sid, term_name) or r.get("state") == states.ENDED or sid in release:
                    continue
                selected = False
                if sid in where:
                    pane = where[sid]
                    if pane.pane_count > 1:
                        continue  # split panes: not managed in POC 1
                    window, is_buried, selected = pane.window_id, False, pane.selected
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
                    if term.exists(sid):
                        names[sid] = clean_name(await term.get(sid, "title"))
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
                    roots = agents.agy_roots(
                        {**recs[sid], "transcript": recs[sid].get("transcript") or (statuses.get(sid) or {}).get("transcript_path")}
                        for sid in agy
                    )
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
            order = {w: i for i, w in enumerate(term.window_ids())}
            saved = []
            for sid in listed:
                window, index = (where[sid].window_id, where[sid].tab_index) if sid in where else (
                    ours.get(sid, {}).get("window", ""), ours.get(sid, {}).get("index", 0))
                e = reopen.entry(real.get(sid, recs[sid]), names.get(sid), window, index,
                                 pinned=sid in pins, hidden=hidden[sid] if sid in hidden else None, tab=sid)
                if e:
                    saved.append(e)
            saved.sort(key=lambda e: (order.get(e["window"], len(order)), e["window"], e["index"]))
            last_saved_sessions = saved
            saver.update(saved, now)
            offer.expire(now)
            if offer.sessions:  # reopened by hand (search, Closed): a hook event in this run
                offer.drop({(recs[s].get("agent"), recs[s].get("agent_session")) for s in listed
                            if _num_ts(recs[s].get("ts"), 0.0) > started})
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
                    tmp.write_text(_dumps_json(update))
                    tmp.replace(UPDATE_FILE)
                log("update_check", ok=found is not None, available=bool(found and found["available"]))
            if now - codex_ts > CODEX_SCAN_S:
                codex_ts = now
                scan_now = time.time()
                for sid in listed:
                    rec = real.get(sid, recs[sid])
                    if rec.get("agent") != "codex" or not rec.get("agent_session"):
                        continue
                    aid = rec["agent_session"]
                    if not codex_paths.get(aid):
                        codex_paths[aid] = states.codex_rollout(aid)
                    new, seen_key = _scan_codex_turn(sid, rec, codex_paths[aid], scan_now, codex_limit_seen)
                    if not new:
                        continue
                    latest = states.read_state(sid) or {}
                    if latest.get("ts") == rec.get("ts"):  # no newer hook event meanwhile
                        states.write_state(sid, new)
                        recs[sid] = new
                        if seen_key is not None:
                            codex_limit_seen.add(seen_key)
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
                agy_roots = agents.agy_roots(
                    {**recs[sid], "transcript": recs[sid].get("transcript") or (statuses.get(sid) or {}).get("transcript_path")}
                    for sid in agy_rows
                )
                tree = await asyncio.to_thread(agents.agy_tree, agy_roots) if agy_rows else {}
                for sid in agy_rows:
                    rec = real.get(sid, recs[sid])
                    root, sub = agents.agy_root(rec["agent_session"], tree)
                    if sub and (states.read_state(sid) or {}).get("ts") == rec.get("ts"):
                        rec = {**rec, "agent_session": root}  # linked to a sub-agent before: fix
                        states.write_state(sid, rec)
                        real[sid] = rec
                        recs[sid] = subagents.overlay({sid: rec}, subs, agy_tasks)[sid]
                        log("agy_main", session=sid, agent_session=root)
                    by_us = rec.get("event") in ("agy_waiting", "agy_waiting_status")
                    st = quota.session_status("agy", root)
                    if subagents.agy_has_tasks(st, now):
                        agy_tasks[sid] = st["task_count"]
                    else:
                        agy_tasks.pop(sid, None)
                    st_ts = st.get("ts") if isinstance(st, dict) and isinstance(st.get("ts"), (int, float)) else None
                    rec_ts = rec.get("ts", 0) if isinstance(rec.get("ts"), (int, float)) else 0
                    fresh_pending = (isinstance(st, dict) and st.get("tool_confirmation_pending") is True
                                     and st_ts is not None and st_ts >= rec_ts and now - st_ts <= subagents.AGY_FRESH_S)
                    real_working = rec.get("state") == states.WORKING
                    shown_working = recs[sid].get("state") == states.WORKING
                    if not (shown_working or by_us or fresh_pending):
                        continue
                    idle = agents.agy_idle(root, tree)
                    if (real_working and not by_us and not fresh_pending and now - _num_ts(rec.get("ts"), now) > AGY_IDLE_S
                            and idle and (states.read_state(sid) or {}).get("ts") == rec.get("ts")):
                        # No Stop seen (or a late PostToolUse after it), and agy says the turn is over.
                        rec = {**rec, "state": states.DONE, "detail": "", "event": "agy_idle", "ts": now}
                        states.write_state(sid, rec)
                        real[sid] = rec
                        recs[sid] = subagents.overlay({sid: rec}, subs, agy_tasks)[sid]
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
                    recs[sid] = subagents.overlay({sid: new}, subs, agy_tasks)[sid]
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
                        pid = as_pid(await term.get(sid, "job_pid")) if term.exists(sid) else None
                    new = agents.claude_status_update(rec, claude_session(pid), now) if pid else None
                    if new and (states.read_state(sid) or {}).get("ts") == rec.get("ts"):  # no hook event meanwhile
                        states.write_state(sid, new)
                        real[sid] = new
                        recs[sid] = subagents.overlay({sid: new}, subs, agy_tasks)[sid]  # running subagents: idle shows working
                        log("claude_status", session=sid, state=new["state"], detail=new["detail"],
                            was=rec.get("state"))
            if now - usage_ts > USAGE_SCAN_S:
                t = time.monotonic()
                table = await asyncio.to_thread(process_table)
                agents.prune_pid_caches(set(table), now)
                children = child_map(table)
                for sid in listed:
                    pid = job_pids[sid] = as_pid(await term.get(sid, "job_pid")) if term.exists(sid) else None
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
                    agent = recs[sid].get("agent", "")
                    if agent == "agy" and recs[sid].get("model"):
                        models[sid] = (now, recs[sid].get("model"))
                    else:
                        path = search.transcript(agent, recs[sid].get("agent_session"),
                                                 hint=recs[sid].get("transcript"), agy_dir=recs[sid].get("agy_dir"))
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
                if term_name == "wezterm":
                    focus_tag = await wezterm_focus_tag(hosts, remote_tabs, wz_focus, now)
                elif focus.session and focus.app_active and term.exists(focus.session):
                    focus_tag = await remote_tag(term, focus.session, remote_tabs)
                    focus_tag = await _resolve_iterm_herdr_focus_tag(
                        term, focus.session, focus_tag, hosts, it_herdr_focus, now,
                    )
                elif not focus.app_active:
                    focus_tag = await wezterm_focus_tag(hosts, remote_tabs, wz_focus, now)
                else:
                    focus_tag = ""
            else:
                focus_tag = ""
            owned_ours = {k: v for k, v in ours.items() if _owns_tab_id(k, term_name)}
            orders = tab_order(term.window_ids(), {sid: (p.window_id, p.tab_index, p.pane_index) for sid, p in where.items()}, owned_ours)
            far_rows = remote_panel_rows(hosts, now, started, focus_tag, last_focus, pins, remote_done,
                                         remote_notified, notify_reset)
            bus_on = bus.is_enabled(live_cfg)
            if bus_on:
                bus_root = bus.bus_root()  # once: AGENT_BUS_DIR can be a symlink that moves
                bus_nodes, bus_remote_raw = bus.load_snapshot(Path(bus_root) / "bus.db", now=now)
                bus_info = bus.match_rows(listed, recs, bus_nodes)
                host_devs = _authorized_host_devices(hosts)
                bus.attach_remote_presence(far_rows, bus_remote_raw, host_devices=host_devs)
                bus_remote = bus.panel_remote_sessions(
                    bus_remote_raw, far_rows,
                    device_file_drop=_device_file_drop_permissions(hosts, host_devs),
                )
                bus_leads = bus.live_leads(bus_nodes, bus_remote_raw)
                bus.attach_join_leads(far_rows, bus_remote, bus_leads, Path(bus_root) / "bus.db")
                bus_lead_bindings = bus.live_lead_bindings(bus_nodes)
                bus_host_leads = trusted.host_leads(hosts or ())
                bus_team_names = bus.live_team_names(bus_nodes)
                bus_avail = bool(bus.bus_cli())
            else:
                bus_root = None
                bus_info = {}
                bus_remote = []
                bus_leads = []
                bus_lead_bindings = {}
                bus_host_leads = []
                bus_team_names = {}
                bus_avail = False
            if hasattr(term, "sync_bus_metadata"):
                await term.sync_bus_metadata(
                    bus_info,
                    enabled=bus_on and bus.herdr_metadata_enabled(live_cfg),
                )
            write_panel([{"session": sid, "name": names.get(sid) or Path(recs[sid].get("cwd") or "?").name,
                          "agent": recs[sid].get("agent", ""), "state": recs[sid]["state"],
                          "cwd": recs[sid].get("cwd") or "",
                          "agent_session": recs[sid].get("agent_session") or None,
                          "detail": recs[sid].get("detail", ""),
                          "question": recs[sid].get("question") if recs[sid]["state"] == states.WAITING else None,
                          "resets_at": recs[sid].get("resets_at") if recs[sid]["state"] == states.WAITING else None,
                          "since": since.get(sid, (None, recs[sid]["ts"]))[1],
                          "last": recs[sid]["ts"],
                          "buried": sid in buried_now, "focused": focus.has(sid),
                          "pinned": sid in pins, "hidden": sid in hidden,
                          "model": models.get(sid, (0, None))[1] or (statuses.get(sid) or {}).get("model"),
                          "cpu": usage.get(sid, (None, None))[0], "mem_mb": usage.get(sid, (None, None))[1],
                          "hot": hot.get(sid, False), "quota": quotas.get(sid), "status": statuses.get(sid),
                          "subagents": subs.get(sid), "bus": bus_info.get(sid) if bus_on else None,
                          "order": orders.get(sid) or [LOCAL_END, 0, 0],
                          "unseen": recs[sid]["state"] == states.DONE and not focus.has(sid)
                                    and last_focus.get(sid, 0) < recs[sid]["ts"]} for sid in listed] + far_rows,
                        args.apply, update=bool(update_on and update.get("available")),
                        reopen_offer=offer.panel() if reopen_on else None, asleep=slept.asleep,
                        bus_leads=bus_leads, bus_lead_bindings=bus_lead_bindings,
                        bus_host_leads=bus_host_leads,
                        bus_team_names=bus_team_names,
                        bus_available=bus_avail,
                        bus_remote=bus_remote, bus_root=bus_root,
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
                    await term.unbury(sid, ours.get(sid, {}))
                    ours.pop(sid, None)
                    save_buried(ours)
                for sid in bury_now:
                    await bury(term, sid, focus, ours, d.reasons.get(sid, ""), selected_ok=sid in hidden)
                parts["act"] = time.monotonic() - t
            tick_s = time.monotonic() - t0
            if tick_s > SLOW_TICK_S:
                log("slow_tick", s=round(tick_s, 2), parts={k: round(v, 2) for k, v in parts.items()},
                    sessions=len(where), buried=len(buried_now))
            if not stop_requested[0] and switch_requested_at[0] and (
                not _has_active_bus_tasks(bus_tasks)
                or time.monotonic() - switch_requested_at[0] >= RELOAD_BUS_DRAIN_TIMEOUT_S
            ):
                switch_terminal_ev.set()
                stop.set()
                break
            if not stop_requested[0] and reload_requested_at[0] and (
                not _has_active_bus_tasks(bus_tasks)
                or time.monotonic() - reload_requested_at[0] >= RELOAD_BUS_DRAIN_TIMEOUT_S
            ):
                reload_ev.set()
                stop.set()
                break
            if (not stop_requested[0] and not reload_ev.is_set()
                    and not reload_requested_at[0] and not switch_requested_at[0]
                    and not _has_active_bus_tasks(bus_tasks) and await code_watcher.poll_async()):
                if not stop_requested[0]:
                    reload_reason[0] = "autoreload"
                    reload_ev.set()
                    stop.set()
                break
            for _ in range(int(TICK_S / 0.2)):  # wake early for a panel click
                try:
                    await asyncio.wait_for(stop.wait(), 0.2)
                except asyncio.TimeoutError:
                    pass
                if not stop_requested[0] and switch_requested_at[0] and (
                    not _has_active_bus_tasks(bus_tasks)
                    or time.monotonic() - switch_requested_at[0] >= RELOAD_BUS_DRAIN_TIMEOUT_S
                ):
                    switch_terminal_ev.set()
                    stop.set()
                if not stop_requested[0] and reload_requested_at[0] and (
                    not _has_active_bus_tasks(bus_tasks)
                    or time.monotonic() - reload_requested_at[0] >= RELOAD_BUS_DRAIN_TIMEOUT_S
                ):
                    reload_ev.set()
                    stop.set()
                if (
                    stop.is_set()
                    or ipc_server.has_pending()
                    or pending_requests()
                    or (hasattr(term, "consume_dirty_events") and term.consume_dirty_events(min_interval_s=0.5))
                ):
                    break
    finally:  # also when run_watched cancels this task: iTerm2 went away
        if hasattr(term, "close_streams"):
            with contextlib.suppress(Exception):
                await term.close_streams()
        if hasattr(signal, "SIGUSR1"):
            with contextlib.suppress(Exception):
                loop.remove_signal_handler(signal.SIGUSR1)
            install_sigusr1_fallback()
        await ipc_server.close()
        is_explicit_stop = stop_requested[0]
        if not is_explicit_stop and reload_ev.is_set() and ipc_server.has_pending():
            with contextlib.suppress(Exception):
                await handle_requests(term, ours, last_focus, hosts, remote_tabs, hidden, focus, args.apply, pins,
                                      offer, real, bus_tasks=None, bus_notice=bus_notice, overlay_recs=recs,
                                      ipc_queue=shared_ipc_queue)
        if not is_explicit_stop and (reload_ev.is_set() or switch_terminal_ev.is_set()) and bus_tasks:
            with contextlib.suppress(Exception):
                await asyncio.wait(list(bus_tasks), timeout=RELOAD_BUS_DRAIN_TIMEOUT_S)
        await cancel_wz_focus_tasks(wz_focus)
        await cancel_bus_tasks(bus_tasks)
        if owns_hosts:
            for h in hosts:
                h.stop()
        rt["last_focus"].update(last_focus)
        end_now = time.time()
        try:  # the next start (an update, a reload, a restart) goes on with these times
            activity.save(last_focus, since, end_now)
        except OSError:
            pass
        if not is_explicit_stop and reload_ev.is_set():
            if last_saved_sessions is not None:
                saver.data["heartbeat"] = end_now
                with contextlib.suppress(OSError):
                    reopen.save(saver.path, saver.data)
            if ours is not None:
                with contextlib.suppress(OSError):
                    save_buried(ours)
    is_explicit_stop = stop_requested[0]
    reloading = reload_ev.is_set() and not is_explicit_stop
    switching = switch_terminal_ev.is_set() and not is_explicit_stop
    keep_buried = reloading or bool(getattr(args, "keep_buried", False))
    if args.apply and not keep_buried and term_name != "herdr":
        await restore_all(term, filter_fn=(
            (lambda k: bool(states.WEZTERM_ID_RE.fullmatch(str(k)))) if term_name == "wezterm"
            else (lambda k: not states.WEZTERM_ID_RE.fullmatch(str(k)) and not states.HERDR_ID_RE.fullmatch(str(k)))
        ))
    if reloading:
        log("reload", reason=reload_reason[0], keep_buried=True)
        return RELOAD
    if switching:
        log("terminal_switched", was=term_name)
        return "terminal-switched"
    log("stop")
    return "stopped"


LOST = "iterm2-lost"  # run_watched's result when the iTerm2 connection closed
WATCH_S = 2.0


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
    """Remove the SIGTERM, SIGINT, and SIGUSR1 handlers that run() set on this loop. The iterm2
    library makes a new loop for the next connect and never closes this one: a handler left here
    swallows signals, so "./run.sh stop" or "./run.sh reload" could miss a waiting daemon.
    Immediately restores the process-level SIGUSR1 handler so `remove_signal_handler` never
    leaves SIGUSR1 at fatal SIG_DFL."""
    loop = asyncio.get_running_loop()
    sigs = (signal.SIGTERM, signal.SIGINT, *([signal.SIGUSR1] if hasattr(signal, "SIGUSR1") else []))
    for sig in sigs:
        loop.remove_signal_handler(sig)
    install_sigusr1_fallback()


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


def try_run_iterm2_once(args, runner=None, remote_rt=None):
    """Run one non-retrying iTerm2 connection attempt.

    Returns `(True, result)` if the connection ran (`result == LOST` when iTerm2 later closed,
    else normal stop), or `(False, None)` immediately if iTerm2 refused/failed to connect so
    `run_remote_only` can keep remote monitoring alive without blocking.
    """
    try:
        return True, iterm2_backend.run_once(lambda c: run_watched(c, args, remote_rt=remote_rt), runner)
    except Exception as e:  # noqa: BLE001 - fall back to remote_only
        log("iterm2_connect_deferred", error=repr(e)[:160])
        return False, None
    finally:
        install_sigusr1_fallback()


def _remote_only_backend_handoff(
    config,
    check_iterm=None,
    check_wezterm=None,
    check_herdr=None,
    *,
    now_mono: float | None = None,
    iterm_retry_after: float = 0.0,
    wz_retry_after: float = 0.0,
    hd_retry_after: float = 0.0,
) -> str | None:
    """Return `'iterm2-ready'`, `'wezterm-ready'`, or `'herdr-ready'` when the live configured local
    terminal backend is ready and past its own independent retry cooldown."""
    now_m = time.monotonic() if now_mono is None else now_mono
    it_fn = iterm2_connectable if check_iterm is None else check_iterm
    wz_fn = wezterm_running if check_wezterm is None else check_wezterm
    hd_fn = herdr_running if check_herdr is None else check_herdr
    it_allowed = now_m >= iterm_retry_after
    wz_allowed = now_m >= wz_retry_after
    hd_allowed = now_m >= hd_retry_after
    term_pref = configured_terminal(config)
    if term_pref == "wezterm":
        return "wezterm-ready" if (wz_allowed and wz_fn()) else None
    if term_pref == "herdr":
        return "herdr-ready" if (hd_allowed and hd_fn()) else None
    if term_pref == "auto":
        if it_allowed and it_fn():
            return "iterm2-ready"
        if wz_allowed and wz_fn():
            return "wezterm-ready"
        if hd_allowed and herdr_enabled(config) and hd_fn():
            return "herdr-ready"
        return None
    return "iterm2-ready" if (it_allowed and it_fn()) else None


async def run_remote_only(
    args,
    check_iterm=None,
    retry_after=0.0,
    remote_rt=None,
    check_wezterm=None,
    *,
    iterm_retry_after: float | None = None,
    wz_retry_after: float | None = None,
):
    """Keep remote tmux rows (`gpubox`) and WezTerm interactions live while iTerm2/WezTerm is unavailable.

    Hands off (`'iterm2-ready'` / `'wezterm-ready'`) once the configured local backend becomes available
    and past its own retry deadline; returns `'stopped'` on SIGTERM/SIGINT, or `RELOAD` on SIGUSR1 / auto-reload.
    """
    global _pending_reload
    rt = new_remote_runtime() if remote_rt is None else remote_rt
    eff_it_retry = (
        iterm_retry_after
        if iterm_retry_after is not None
        else (float(rt["iterm_retry_after"]) if "iterm_retry_after" in rt and retry_after == 0.0 else retry_after)
    )
    eff_wz_retry = (
        wz_retry_after
        if wz_retry_after is not None
        else (float(rt["wz_retry_after"]) if "wz_retry_after" in rt and retry_after == 0.0 else retry_after)
    )
    if remote_rt is not None:
        if iterm_retry_after is None and "iterm_retry_after" in remote_rt:
            eff_it_retry = float(remote_rt["iterm_retry_after"])
        if wz_retry_after is None and "wz_retry_after" in remote_rt:
            eff_wz_retry = float(remote_rt["wz_retry_after"])
    cfg_watcher = rt.get("cfg_watcher")
    if not isinstance(cfg_watcher, ConfigWatcher):
        cfg_watcher = ConfigWatcher(log_fn=log)
        rt["cfg_watcher"] = cfg_watcher
    init_cfg = cfg_watcher.config
    hosts, owns_hosts = _acquire_remote_hosts(rt, config=init_cfg)
    if not hosts:
        return "no-hosts"
    code_watcher = _get_shared_code_watcher(rt)
    shared_ipc_queue = rt.setdefault("ipc_queue", [])
    ipc_server = RequestSocketServer(log_fn=log, queue=shared_ipc_queue)
    await ipc_server.start()
    stop = asyncio.Event()
    reload_ev = asyncio.Event()
    stop_requested = [False]
    clean_handoff = [False]
    handoff_started_at = [0.0]
    reload_reason = ["sigusr1"]
    reload_requested_at = [0.0]
    bus_notice, bus_tasks = [None], set()
    loop = asyncio.get_running_loop()

    def _request_stop():
        global _pending_reload
        _pending_reload = False
        stop_requested[0] = True
        reload_requested_at[0] = 0.0
        reload_ev.clear()
        stop.set()

    def _request_reload():
        if stop_requested[0]:
            return
        if not reload_requested_at[0]:
            reload_requested_at[0] = time.monotonic()
        if not _has_active_bus_tasks(bus_tasks):
            reload_ev.set()
            stop.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, _request_stop)
    if hasattr(signal, "SIGUSR1"):
        loop.add_signal_handler(signal.SIGUSR1, _request_reload)
    if _pending_reload:
        _pending_reload = False
        _request_reload()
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
    daemon_cfg = init_cfg.get("daemon") if isinstance(init_cfg.get("daemon"), dict) else {}
    notify_reset = daemon_cfg.get("notify_limit_reset") is not False
    update_on = init_cfg.get("update_check") is True
    update = load_update() if update_on else {}
    remote_tabs = wezterm_cli.load_remote_tabs()
    wz_focus = new_wz_focus_state()
    log("start_remote_only", apply=args.apply, remote=[h.name for h in hosts])
    try:
        while not stop.is_set():
            now = time.time()
            cfg_changed, live_cfg = cfg_watcher.poll()
            if cfg_changed:
                apply_config(args, live_cfg)
                d_cfg = live_cfg.get("daemon") if isinstance(live_cfg.get("daemon"), dict) else {}
                notify_reset = d_cfg.get("notify_limit_reset") is not False
                update_on = live_cfg.get("update_check") is True
                update = load_update() if update_on else {}
                hosts = reconcile_remote_hosts(hosts, live_cfg, log_fn=log, start=True)
                if rt is not None and rt.get("shared_hosts"):
                    rt["hosts"] = hosts
                log("config_reloaded", remote=[h.name for h in hosts])
                if not hosts:
                    clean_handoff[0] = True
                    return "no-hosts"
            now_m = time.monotonic()
            handoff = _remote_only_backend_handoff(
                cfg_watcher.config,
                check_iterm,
                check_wezterm,
                now_mono=now_m,
                iterm_retry_after=eff_it_retry,
                wz_retry_after=eff_wz_retry,
                hd_retry_after=float(rt.get("hd_retry_after", 0.0)),
            )
            if handoff:
                if not handoff_started_at[0]:
                    handoff_started_at[0] = now_m
                if not _has_active_bus_tasks(bus_tasks) or (now_m - handoff_started_at[0] >= RELOAD_BUS_DRAIN_TIMEOUT_S):
                    clean_handoff[0] = True
                    log(
                        "iterm2_detected" if handoff == "iterm2-ready"
                        else ("herdr_detected" if handoff == "herdr-ready" else "wezterm_detected")
                    )
                    return handoff
            else:
                handoff_started_at[0] = 0.0
            slept.observe(now)
            if ipc_server.has_pending() or pending_requests():
                await handle_requests(None, {}, last_focus, hosts, remote_tabs, apply=args.apply, pins=pins,
                                      bus_notice=bus_notice, bus_tasks=bus_tasks,
                                      ipc_queue=shared_ipc_queue)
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
            bus_on = bus.is_enabled(cfg_watcher.config)
            if bus_on:
                bus_root = bus.bus_root()  # once: AGENT_BUS_DIR can be a symlink that moves
                bus_nodes, bus_remote_raw = bus.load_snapshot(Path(bus_root) / "bus.db", now=now)
                host_devs = _authorized_host_devices(hosts)
                bus.attach_remote_presence(far_rows, bus_remote_raw, host_devices=host_devs)
                bus_remote = bus.panel_remote_sessions(
                    bus_remote_raw, far_rows,
                    device_file_drop=_device_file_drop_permissions(hosts, host_devs),
                )
                bus_leads = bus.live_leads(bus_nodes, bus_remote_raw)
                bus.attach_join_leads(far_rows, bus_remote, bus_leads, Path(bus_root) / "bus.db")
                bus_lead_bindings = bus.live_lead_bindings(bus_nodes)
                bus_host_leads = trusted.host_leads(hosts or ())
                bus_team_names = bus.live_team_names(bus_nodes)
                bus_avail = bool(bus.bus_cli())
            else:
                bus_root = None
                bus_remote = []
                bus_leads = []
                bus_lead_bindings = {}
                bus_host_leads = []
                bus_team_names = {}
                bus_avail = False
            write_panel(far_rows, args.apply, update=bool(update_on and update.get("available")),
                        asleep=slept.asleep,
                        bus_leads=bus_leads, bus_lead_bindings=bus_lead_bindings,
                        bus_host_leads=bus_host_leads,
                        bus_team_names=bus_team_names,
                        bus_available=bus_avail,
                        bus_remote=bus_remote, bus_root=bus_root,
                        bus_notice=bus_notice[0])
            if not stop_requested[0] and reload_requested_at[0] and (
                not _has_active_bus_tasks(bus_tasks)
                or time.monotonic() - reload_requested_at[0] >= RELOAD_BUS_DRAIN_TIMEOUT_S
            ):
                reload_ev.set()
                stop.set()
                break
            if (not stop_requested[0] and not reload_ev.is_set()
                    and not reload_requested_at[0] and not _has_active_bus_tasks(bus_tasks)
                    and await code_watcher.poll_async()):
                if not stop_requested[0]:
                    reload_reason[0] = "autoreload"
                    reload_ev.set()
                    stop.set()
                break
            for _ in range(int(TICK_S / 0.2)):
                try:
                    await asyncio.wait_for(stop.wait(), 0.2)
                except asyncio.TimeoutError:
                    pass
                if not stop_requested[0] and reload_requested_at[0] and (
                    not _has_active_bus_tasks(bus_tasks)
                    or time.monotonic() - reload_requested_at[0] >= RELOAD_BUS_DRAIN_TIMEOUT_S
                ):
                    reload_ev.set()
                    stop.set()
                if stop.is_set() or ipc_server.has_pending() or pending_requests():
                    break
    finally:
        if hasattr(signal, "SIGUSR1"):
            with contextlib.suppress(Exception):
                loop.remove_signal_handler(signal.SIGUSR1)
            install_sigusr1_fallback()
        await ipc_server.close()
        is_explicit_stop = stop_requested[0]
        if not is_explicit_stop and reload_ev.is_set() and ipc_server.has_pending():
            with contextlib.suppress(Exception):
                await handle_requests(None, {}, last_focus, hosts, remote_tabs, apply=args.apply, pins=pins,
                                      bus_notice=bus_notice, bus_tasks=None, ipc_queue=shared_ipc_queue)
        if not is_explicit_stop and (reload_ev.is_set() or clean_handoff[0]) and bus_tasks:
            with contextlib.suppress(Exception):
                await asyncio.wait(list(bus_tasks), timeout=RELOAD_BUS_DRAIN_TIMEOUT_S)
        await cancel_wz_focus_tasks(wz_focus)
        await cancel_bus_tasks(bus_tasks)
        if owns_hosts:
            for h in hosts:
                h.stop()
        rt["last_focus"].update(last_focus)
        try:
            activity.save(last_focus, saved_since, time.time())
        except OSError:
            pass
    if reload_ev.is_set() and not stop_requested[0]:
        log("reload", reason=reload_reason[0], keep_buried=True)
        return RELOAD
    log("stop")
    return "stopped"


async def _run_wezterm_once(args, remote_rt=None):
    """Connect `WezTermBackend` and run the main daemon loop until WezTerm closes or stop/reload fires."""
    try:
        wz_term = await WezTermBackend.connect(ONLY_WINDOWS)
    except WezTermError as e:
        log("wezterm_connect_deferred", error=repr(e)[:160])
        return False, None
    try:
        return True, await run(None, args, remote_rt=remote_rt, term=wz_term)
    except WezTermError as e:
        log("wezterm_lost_error", error=repr(e)[:200])
        return True, LOST


def try_run_wezterm_once(args, remote_rt=None):
    try:
        return asyncio.run(_run_wezterm_once(args, remote_rt=remote_rt))
    finally:
        install_sigusr1_fallback()


async def _run_herdr_once(args, remote_rt=None):
    """Connect standalone `HerdrBackend` and run the main daemon loop until Herdr stops or switches."""
    try:
        hd_term = await HerdrBackend.connect(ONLY_WINDOWS)
    except HerdrError as e:
        log("herdr_connect_deferred", error=repr(e)[:160])
        return False, None
    try:
        return True, await run(None, args, remote_rt=remote_rt, term=hd_term)
    except HerdrError as e:
        log("herdr_lost_error", error=repr(e)[:200])
        return True, LOST


def try_run_herdr_once(args, remote_rt=None):
    try:
        return asyncio.run(_run_herdr_once(args, remote_rt=remote_rt))
    finally:
        install_sigusr1_fallback()


def run_reconnecting(args, *, inherited_ipc: list[dict] | None = None, reload_ipc_out: list[dict] | None = None):
    """Connect to the configured local terminal (`"iterm2"`, `"wezterm"`, or `"auto"`), or serve
    remote hosts while the terminal is closed, keeping `config.json` and `SIGUSR1`/auto-reload watched."""
    global _pending_reload, _stop_requested
    iterm_retry_after = 0.0
    wz_retry_after = 0.0
    hd_retry_after = 0.0
    remote_rt = new_remote_runtime(shared_hosts=True, initial_ipc=inherited_ipc)
    cfg_watcher = ConfigWatcher(log_fn=log)
    remote_rt["cfg_watcher"] = cfg_watcher
    code_watcher = _get_shared_code_watcher(remote_rt)
    outcome = None
    try:
        while True:
            if _stop_requested:
                outcome = "stopped"
                return outcome
            if _pending_reload:
                _pending_reload = False
                outcome = RELOAD
                return outcome
            cfg_changed, live_cfg = cfg_watcher.poll()
            if cfg_changed:
                apply_config(args, live_cfg)
            hosts, _ = _acquire_remote_hosts(remote_rt, config=live_cfg)
            term_pref = configured_terminal(live_cfg)
            now_mono = time.monotonic()
            iterm_ready = (now_mono >= iterm_retry_after) and iterm2_connectable()
            wz_ready = (now_mono >= wz_retry_after) and wezterm_running()
            hd_ready = (now_mono >= hd_retry_after) and herdr_enabled(live_cfg) and herdr_running()
            want_herdr = term_pref == "herdr" or (
                term_pref == "auto" and not iterm_ready and not wz_ready and hd_ready
            )
            if want_herdr:
                if hd_ready:
                    remote_rt["iterm_retry_after"] = iterm_retry_after
                    remote_rt["wz_retry_after"] = wz_retry_after
                    remote_rt["hd_retry_after"] = hd_retry_after
                    connected, res = try_run_herdr_once(args, remote_rt=remote_rt)
                    if not connected:
                        if _pending_reload:
                            _pending_reload = False
                            outcome = RELOAD
                            return outcome
                        hd_retry_after = time.monotonic() + ITERM_RETRY_COOLDOWN_S
                        continue
                    if res == "terminal-switched":
                        hd_retry_after = 0.0
                        continue
                    if res != LOST:
                        outcome = res
                        return outcome
                    if _pending_reload:
                        _pending_reload = False
                        outcome = RELOAD
                        return outcome
                    log("herdr_lost")
                    time.sleep(WATCH_S)
                    continue
                if hosts:
                    remote_rt["iterm_retry_after"] = iterm_retry_after
                    remote_rt["wz_retry_after"] = wz_retry_after
                    remote_rt["hd_retry_after"] = hd_retry_after
                    try:
                        ended = asyncio.run(
                            run_remote_only(args, retry_after=hd_retry_after, remote_rt=remote_rt)
                        )
                    finally:
                        install_sigusr1_fallback()
                    if ended in ("stopped", RELOAD):
                        outcome = ended
                        return outcome
                    if ended == "no-hosts":
                        time.sleep(WATCH_S)
                        continue
                    if ended == "iterm2-ready":
                        iterm_retry_after = 0.0
                    elif ended == "wezterm-ready":
                        wz_retry_after = 0.0
                    else:
                        hd_retry_after = 0.0
                    continue
                if code_watcher.poll():
                    outcome = RELOAD
                    return outcome
                time.sleep(WATCH_S)
                continue
            want_wezterm = term_pref == "wezterm" or (
                term_pref == "auto" and not iterm_ready and wz_ready
            )
            if want_wezterm:
                if wz_ready:
                    connected, res = try_run_wezterm_once(args, remote_rt=remote_rt)
                    if not connected:
                        if _pending_reload:
                            _pending_reload = False
                            outcome = RELOAD
                            return outcome
                        wz_retry_after = time.monotonic() + ITERM_RETRY_COOLDOWN_S
                        continue
                    if res == "terminal-switched":
                        iterm_retry_after = 0.0
                        wz_retry_after = 0.0
                        continue
                    if res != LOST:
                        outcome = res
                        return outcome
                    if _pending_reload:
                        _pending_reload = False
                        outcome = RELOAD
                        return outcome
                    log("wezterm_lost")
                    time.sleep(WATCH_S)
                    continue
                if hosts:
                    remote_rt["iterm_retry_after"] = iterm_retry_after
                    remote_rt["wz_retry_after"] = wz_retry_after
                    try:
                        ended = asyncio.run(
                            run_remote_only(args, retry_after=wz_retry_after, remote_rt=remote_rt)
                        )
                    finally:
                        install_sigusr1_fallback()
                    if ended in ("stopped", RELOAD):
                        outcome = ended
                        return outcome
                    if ended == "no-hosts":
                        time.sleep(WATCH_S)
                        continue
                    if ended == "iterm2-ready":
                        iterm_retry_after = 0.0
                    else:
                        wz_retry_after = 0.0
                    continue
                if code_watcher.poll():
                    outcome = RELOAD
                    return outcome
                time.sleep(WATCH_S)
                continue

            if not hosts:
                if iterm2_backend.run_until_complete is not _ORIG_RUN_UNTIL_COMPLETE:
                    try:
                        res = iterm2_backend.run_until_complete(
                            lambda conn: run_watched(conn, args, remote_rt=remote_rt), retry=True,
                        )
                    finally:
                        install_sigusr1_fallback()
                    if res == "terminal-switched":
                        continue
                    if res != LOST:
                        outcome = res
                        return outcome
                    if _pending_reload:
                        _pending_reload = False
                        outcome = RELOAD
                        return outcome
                    log("iterm2_lost")
                    time.sleep(WATCH_S)
                    continue
                if not iterm_ready:
                    if code_watcher.poll():
                        outcome = RELOAD
                        return outcome
                    time.sleep(WATCH_S)
                    continue
                connected, res = try_run_iterm2_once(args, remote_rt=remote_rt)
                if not connected:
                    if _pending_reload:
                        _pending_reload = False
                        outcome = RELOAD
                        return outcome
                    iterm_retry_after = time.monotonic() + ITERM_RETRY_COOLDOWN_S
                    continue
                if res == "terminal-switched":
                    iterm_retry_after = 0.0
                    wz_retry_after = 0.0
                    continue
                if res != LOST:
                    outcome = res
                    return outcome
                if _pending_reload:
                    _pending_reload = False
                    outcome = RELOAD
                    return outcome
                log("iterm2_lost")
                time.sleep(WATCH_S)
                continue

            if not iterm_ready:
                remote_rt["iterm_retry_after"] = iterm_retry_after
                remote_rt["wz_retry_after"] = wz_retry_after
                remote_rt["hd_retry_after"] = hd_retry_after
                eff_retry = (
                    min(iterm_retry_after, wz_retry_after)
                    if term_pref == "auto" and wezterm_running()
                    else iterm_retry_after
                )
                try:
                    ended = asyncio.run(
                        run_remote_only(args, retry_after=eff_retry, remote_rt=remote_rt)
                    )
                finally:
                    install_sigusr1_fallback()
                if ended in ("stopped", RELOAD):
                    outcome = ended
                    return outcome
                if ended in ("terminal-switched", "wezterm-ready", "herdr-ready"):
                    if ended == "terminal-switched":
                        iterm_retry_after = 0.0
                    if ended == "herdr-ready":
                        hd_retry_after = 0.0
                    else:
                        wz_retry_after = 0.0
                    continue
                if ended == "no-hosts":  # never loop without a pause
                    time.sleep(WATCH_S)
                    continue
                iterm_retry_after = 0.0
            connected, res = try_run_iterm2_once(args, remote_rt=remote_rt)
            if not connected:
                if _pending_reload:
                    _pending_reload = False
                    outcome = RELOAD
                    return outcome
                iterm_retry_after = time.monotonic() + ITERM_RETRY_COOLDOWN_S
                continue
            if res == "terminal-switched":
                iterm_retry_after = 0.0
                wz_retry_after = 0.0
                continue
            if res != LOST:
                outcome = res
                return outcome
            if _pending_reload:
                _pending_reload = False
                outcome = RELOAD
                return outcome
            log("iterm2_lost")
            time.sleep(WATCH_S)
    finally:
        if outcome == RELOAD and remote_rt.get("ipc_queue"):
            if reload_ipc_out is not None:
                reload_ipc_out.extend(remote_rt["ipc_queue"])
            remote_rt["ipc_queue"].clear()
        stop_remote_runtime(remote_rt)


DAEMON_DEFAULTS = {"n":("n_active", 5), "cap_grace_min": ("cap_grace_min", 5.0), "idle_min": ("idle_min", 20.0),
                   "working_park_s": ("working_park_s", 0.0),
                   "cpu_hot_pct": ("cpu_hot_pct", 50.0), "cpu_hot_min": ("cpu_hot_min", 2.0)}
_added_extra_agents: set[str] = set()


def apply_config(args, config, update_globals=True) -> bool:
    """Fill options not explicitly passed as CLI flags from config.json (supporting live reload),
    and reconcile config "agents": {"extra": [...]} against `agents.AGENTS`.
    Returns True when `agents.AGENTS` changed."""
    cli_set = getattr(args, "_cli_set", None)
    if cli_set is None:
        cli_set = frozenset(attr for attr in DAEMON_DEFAULTS if getattr(args, attr, None) is not None)
        args._cli_set = cli_set
    daemon_cfg = config.get("daemon") if isinstance(config.get("daemon"), dict) else {}
    for attr, (key, default) in DAEMON_DEFAULTS.items():
        if attr not in cli_set:
            value = daemon_cfg.get(key, default)
            if attr == "n":
                ok = isinstance(value, int) and not isinstance(value, bool) and value >= 1
            else:
                ok = _is_finite_num(value) and value >= 0
            setattr(args, attr, value if ok else default)
    if not update_globals:
        return False
    before_agents = tuple(agents.AGENTS)
    agents_cfg = config.get("agents") if isinstance(config.get("agents"), dict) else {}
    want_extra = [name for name in (agents_cfg.get("extra") or []) if isinstance(name, str) and name]
    _added_extra_agents.intersection_update(agents.AGENTS)
    for old_extra in list(_added_extra_agents):
        if old_extra not in want_extra:
            while old_extra in agents.AGENTS:
                agents.AGENTS.remove(old_extra)
            _added_extra_agents.discard(old_extra)
    for name in want_extra:
        if name not in agents.AGENTS:
            agents.AGENTS.append(name)
            _added_extra_agents.add(name)
    return tuple(agents.AGENTS) != before_agents


def exec_reload(lock_file, orig_argv, leftover_ipc: list[dict] | None = None):
    """Release `daemon.lock` and replace the current process image via `os.execv` (zero-flash reload).
    Any authenticated leftover IPC items are passed via an unlinked anonymous file descriptor
    (`--reload-ipc-fd <fd>`), never via a named file on disk."""
    if lock_file is not None:
        with contextlib.suppress(OSError, ValueError):
            fcntl.flock(lock_file, fcntl.LOCK_UN)
        with contextlib.suppress(OSError, ValueError):
            lock_file.close()
    clean_argv = _strip_internal_reload_flags(list(orig_argv))
    ipc_fd = _open_reload_ipc_fd(leftover_ipc)
    if ipc_fd is not None:
        clean_argv.extend(["--reload-ipc-fd", str(ipc_fd)])
    try:
        os.execv(sys.executable, [sys.executable, "-m", "agent_hover.daemon", *clean_argv])
    except BaseException:
        if ipc_fd is not None:
            with contextlib.suppress(OSError):
                os.close(ipc_fd)
        raise


def build_parser():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--apply", action="store_true", help="really bury and unbury (default: dry run)")
    p.add_argument("--restore", action="store_true", help="unbury every session this tool buried, then exit")
    p.add_argument("--check", action="store_true", help="verify imports and config, print ready, and exit 0")
    p.add_argument("--keep-buried", action="store_true",
                   help="skip restore_all on exit so hidden tabs stay buried (for zero-flash reload)")
    p.add_argument("--reload-ipc-fd", type=int, default=None, help=argparse.SUPPRESS)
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
    return p


def run_startup_check() -> int:
    """Dry-run startup imports (`windows_host`, `wezterm_backend`, `herdr_backend`) and config validation for `--check`."""
    try:
        from agent_hover import herdr_cli as _hc, windows_host as _wh  # noqa: F401
        from agent_hover.backends import herdr_backend as _hb, wezterm_backend as _wb  # noqa: F401
        cfg_path = _active_config_path()
        if cfg_path.exists():
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
        else:
            data = {}
        validate_config(data)
        probe_args = build_parser().parse_args([])
        apply_config(probe_args, data, update_globals=False)
        remote.load_hosts(data, log=lambda *a, **k: None, start=False)
    except Exception as e:  # noqa: BLE001
        print(f"agent-hover: check failed: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    print("agent-hover: ready")
    return 0


def restore_buried(args) -> int:
    """`--restore`: dispatch `wz-*` buried entries to `WezTermBackend` and UUIDs to `ITerm2Backend`.
    Returns 0 when all buried sessions are restored, or 1 on backend/unbury failure."""
    buried = load_buried()
    if not buried:
        return 0
    hd_keys = [k for k in buried if states.HERDR_ID_RE.fullmatch(str(k))]
    if hd_keys:
        for k in hd_keys:
            buried.pop(k, None)
        save_buried(buried)
        if not buried:
            return 0
    wz_keys = [k for k in buried if states.WEZTERM_ID_RE.fullmatch(str(k))]
    it_keys = [
        k for k in buried
        if not states.WEZTERM_ID_RE.fullmatch(str(k)) and not states.HERDR_ID_RE.fullmatch(str(k))
    ]
    failed = False
    if wz_keys:
        async def _restore_wz():
            wz_term = await WezTermBackend.connect(ONLY_WINDOWS)
            return await restore_all(wz_term, filter_fn=lambda k: bool(states.WEZTERM_ID_RE.fullmatch(str(k))))

        try:
            if not asyncio.run(_restore_wz()):
                failed = True
        except Exception as e:  # noqa: BLE001
            log("restore_wezterm_failed", error=str(e)[:160])
            failed = True
    if it_keys:
        it_ok = [False]

        try:
            if not wz_keys:
                async def _run_it(conn):
                    res = await run(conn, args)
                    it_ok[0] = (res is not False)

                iterm2_backend.run_until_complete(_run_it)
            else:
                async def _restore_it(conn):
                    it_term = await ITerm2Backend.connect(conn, ONLY_WINDOWS)
                    it_ok[0] = bool(await restore_all(
                        it_term,
                        filter_fn=lambda k: not states.WEZTERM_ID_RE.fullmatch(str(k)) and not states.HERDR_ID_RE.fullmatch(str(k)),
                    ))

                iterm2_backend.run_until_complete(_restore_it)
            if not it_ok[0]:
                failed = True
        except Exception as e:  # noqa: BLE001
            log("restore_iterm2_failed", error=str(e)[:160])
            failed = True
    if load_buried():
        failed = True
    return 1 if failed else 0


def main(argv=None):
    global _pending_reload, _sigusr1_managed, _stop_requested
    orig_argv = list(sys.argv[1:] if argv is None else argv)
    args = build_parser().parse_args(orig_argv)
    inherited_ipc = _consume_reload_ipc_fd(args.reload_ipc_fd) if args.reload_ipc_fd is not None else []
    orig_argv = _strip_internal_reload_flags(orig_argv)
    if args.check:
        rc = run_startup_check()
        if rc != 0:
            sys.exit(rc)
        return 0
    apply_config(args, states.load_config())
    ONLY_WINDOWS.update(args.only_window)
    # One daemon (or restore) at a time: two would both edit buried.json.
    states.HOME.mkdir(mode=0o700, parents=True, exist_ok=True)
    states.HOME.chmod(0o700)  # state and logs hold commands and questions: this user only
    lock = open(states.HOME / "daemon.lock", "w")
    lock_held = False
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            lock_held = True
        except BlockingIOError:
            sys.exit("agent-hover daemon already running (lock held). Use ./run.sh stop first.")
        if args.restore:
            return restore_buried(args)
        _pending_reload = False
        _stop_requested = False
        if hasattr(signal, "SIGUSR1"):
            _sigusr1_managed = True
            install_sigusr1_fallback()
        start_login_watch()
        reload_leftover: list[dict] = []
        if run_reconnecting(args, inherited_ipc=inherited_ipc, reload_ipc_out=reload_leftover) == RELOAD:
            exec_reload(lock, orig_argv, leftover_ipc=reload_leftover)
        return 0
    finally:
        with contextlib.suppress(OSError, ValueError):
            if not lock.closed:
                if lock_held:
                    fcntl.flock(lock, fcntl.LOCK_UN)
                lock.close()


if __name__ == "__main__":
    sys.exit(main())
