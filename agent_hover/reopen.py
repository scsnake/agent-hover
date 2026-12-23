"""Reopen the agent sessions that were open before a restart (reboot, logout, iTerm2 quit).

While it runs, the daemon saves the open Claude Code and Codex sessions in sessions.json: a short
history of changes, and a heartbeat. A restart ends the agents a few seconds before the daemon (or
its iTerm2 link) goes away, so the list that counts is the one from SETTLE_S before the last
heartbeat, not the last list. At the next start, the sessions of that list that run nowhere now
are offered in the panel (reopen.json), until the person reopens or discards them.

A session is reopened with its resume command (commands.py), in a new tab of a window per old
window, or in a plain shell tab in the same folder (iTerm2 may restore its windows with a new
shell in each tab). Its pin or hide comes back with it.
"""
import json
import os
import shlex
import shutil
import sqlite3
import subprocess
import threading
import time
from pathlib import Path

from agent_hover import agents, commands, search, states

SESSIONS_FILE = states.HOME / "sessions.json"  # {"heartbeat": ts, "history": [{"ts", "sessions"}]}
OFFER_FILE = states.HOME / "reopen.json"  # {"ts": made, "ended": ts, "sessions": [entry]}
HEARTBEAT_S = 10.0  # the heartbeat is saved this often (and on each change)
SETTLE_S = 60.0  # sessions that went away this short a time before the end went with the restart
HISTORY_S = 600.0  # history kept: changes in this time, and the last list before it
HISTORY_MAX = 100
CHECK_AFTER_S = 75.0  # after a start, wait this long before the offer: seeding, and a stale record ends (daemon.AGENT_GONE_S)
OFFER_DAYS = 3.0  # an offer nobody answered goes away after this many days
AGENTS = ("claude", "codex", "agy")  # agents with a resume command
AGY_CONVERSATIONS = Path.home() / ".gemini" / "antigravity-cli" / "conversations"
BUS_DB = Path.home() / ".agent-bus" / "bus.db"
AGY_BUS_CAPTURE_PROMPT = "Run `bus agy-capture` so agent-bus can reach this session, then wait."
BUS_RECOVER_DELAY_S = 5.0
BUS_RECOVER_DELAYS_S = (5.0, 15.0, 30.0)
CANCEL_LINE = "\x03"  # Ctrl-C: a reused shell drops a line typed but not run
SHELLS = {"zsh", "bash", "fish", "sh", "dash", "tcsh", "csh", "ksh", "nu", "login"}


def entry(rec, name, window, index, pinned=False, hidden=None, tab=None):
    """One open session to save, or None if it cannot be resumed (no agent session yet).
    tab: its iTerm2 session ID; iTerm2 keeps it when it restores the tab after a logout."""
    agent, aid = rec.get("agent"), rec.get("agent_session")
    if agent not in AGENTS or not isinstance(aid, str) or not states.UUID_RE.fullmatch(aid):
        return None
    out = {"agent": agent, "agent_session": aid, "cwd": rec.get("cwd") or "", "name": name or "",
           "window": str(window), "index": index}
    if agent == "agy":
        agy_dir = rec.get("agy_dir") or (
            str(d) if (d := agents.agy_dir_from_transcript(rec.get("transcript"))) else ""
        )
        if agy_dir:
            out["agy_dir"] = agy_dir
    if tab:
        out["tab"] = tab
    if pinned:
        out["pinned"] = True
    if hidden is not None:
        out["hidden"] = hidden
    return out


def _read(path, default):
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return default
    return data if isinstance(data, type(default)) else default


def _write(path, data):
    states.ensure_dir(path.parent)
    tmp = path.with_suffix(f".tmp{os.getpid()}")
    tmp.write_text(json.dumps(data, ensure_ascii=False))
    os.replace(tmp, path)


def before_end(data):
    """(sessions, end time): the sessions open SETTLE_S before the last heartbeat of a run."""
    beat = data.get("heartbeat") if isinstance(data.get("heartbeat"), (int, float)) else 0.0
    hist = [h for h in data.get("history") or [] if isinstance(h, dict) and isinstance(h.get("sessions"), list)]
    if not hist:
        return [], beat
    older = [h for h in hist if h.get("ts", 0) <= beat - SETTLE_S]
    return (older[-1] if older else hist[0])["sessions"], beat


class Recorder:
    """The open sessions of this run, saved for the next one. prev / ended: the list and end
    time of the run before (read once, before this run writes)."""

    def __init__(self, path=None):
        self.path = path or SESSIONS_FILE
        self.data = _read(self.path, {})
        self.prev, self.ended = before_end(self.data)
        self.data = {"heartbeat": self.data.get("heartbeat", 0.0), "history": list(self.data.get("history") or [])}

    def update(self, sessions, now):
        hist = self.data["history"]
        changed = not hist or hist[-1].get("sessions") != sessions
        if changed:
            hist.append({"ts": now, "sessions": sessions})
            recent = [h for h in hist if h.get("ts", 0) >= now - HISTORY_S]
            older = [h for h in hist if h.get("ts", 0) < now - HISTORY_S]
            self.data["history"] = (older[-1:] + recent)[-HISTORY_MAX:]
        if changed or now - self.data["heartbeat"] >= HEARTBEAT_S:
            self.data["heartbeat"] = now
            _write(self.path, self.data)


def running(agent, aid, saved=None):
    """True if a process still runs this session: the pid saved for it has the same command line."""
    saved = commands.load() if saved is None else saved
    s = saved.get(aid) or {}
    return bool(s.get("agent") == agent and s.get("pid") and s.get("argv")
                and commands.process_argv(s["pid"]) == s["argv"])


def resumable(agent, aid, agy_dir=None):
    """True when this session has saved state on disk that its CLI can resume."""
    if agent == "agy":
        conv_dir = (Path(agy_dir) / "conversations") if agy_dir else AGY_CONVERSATIONS
        return (conv_dir / f"{aid}.db").is_file()
    return search.transcript(agent, aid) is not None


def title_for(e):
    """Best saved title for a session entry (Claude/Codex transcript or agy summary DB)."""
    agent, aid = e["agent"], e["agent_session"]
    if agent == "agy":
        roots = [Path(e["agy_dir"])] if e.get("agy_dir") else ()
        return agents.agy_titles([aid], roots=roots).get(aid) or agents.agy_first_prompt(aid, roots=roots) or ""
    return search.session_title(agent, aid)


def missing(prev, live, check=None):
    """The sessions of prev that no tab shows now (live: {(agent, agent session)}), that no
    process runs, and that have a transcript/conversation to resume. First of each session only."""
    saved = commands.load()
    given_check = check is not None
    check = check or (lambda e: not running(e["agent"], e["agent_session"], saved)
                      and resumable(e["agent"], e["agent_session"], e.get("agy_dir")))
    out, seen = [], set()
    for e in prev:
        if not isinstance(e, dict):
            continue
        key = (e.get("agent"), e.get("agent_session"))
        if key in live or key in seen or e.get("agent") not in AGENTS:
            continue
        if not states.UUID_RE.fullmatch(str(e.get("agent_session", ""))):
            continue
        seen.add(key)
        if check(e):
            # The saved name may be the folder: a restored tab's shell renamed it before the save.
            title = title_for(e) if not given_check else ""
            out.append({**e, "name": title or e.get("name", "")})
    return out


class Offer:
    """The sessions offered for reopen (reopen.json). Every change is saved."""

    def __init__(self, path=None):
        self.path = path or OFFER_FILE
        data = _read(self.path, {})
        self.ts, self.ended = data.get("ts", 0.0), data.get("ended", 0.0)
        self.sessions = [e for e in data.get("sessions") or [] if isinstance(e, dict)]

    def save(self):
        if self.sessions:
            _write(self.path, {"ts": self.ts, "ended": self.ended, "sessions": self.sessions})
        else:
            self.path.unlink(missing_ok=True)

    def merge(self, found, ended, now):
        """Add the sessions of a new restart; a session offered already keeps its old entry."""
        have = {(e["agent"], e["agent_session"]) for e in self.sessions}
        new = [e for e in found if (e["agent"], e["agent_session"]) not in have]
        if new:
            self.sessions += new
            self.ts, self.ended = now, max(self.ended or 0.0, ended)
            self.save()
        return new

    def drop(self, keys):
        """Remove these sessions ({(agent, agent session)}): reopened, or open again by hand."""
        keep = [e for e in self.sessions if (e["agent"], e["agent_session"]) not in keys]
        if len(keep) != len(self.sessions):
            self.sessions = keep
            self.save()
            return True
        return False

    def expire(self, now):
        if self.sessions and now - self.ts > OFFER_DAYS * 86400:
            self.sessions = []
            self.save()

    def pick(self, ids=None):
        """The entries to reopen: these agent session IDs (None: all), in the saved order."""
        return [e for e in self.sessions if ids is None or e["agent_session"] in ids]

    def dismiss(self, ids=None):
        """Hide these sessions (None: all) from the panel's line. They stay in the offer, for
        `./run.sh reopen`: the search cannot resume an agy session. Returns how many."""
        found = [e for e in self.pick(ids) if not e.get("dismissed")]
        for e in found:
            e["dismissed"] = True
        if found:
            self.save()
        return len(found)

    def panel(self):
        """For panel.json: what the panel lists, or None."""
        shown = [e for e in self.sessions if not e.get("dismissed")]
        if not shown:
            return None
        return {"ended": self.ended, "sessions": [{k: e.get(k) for k in ("agent", "agent_session", "name", "cwd")}
                                                   for e in shown]}


def groups(entries):
    """The entries by old window, windows in their saved order, tabs by their old index."""
    out = {}
    for e in entries:
        out.setdefault(e.get("window", ""), []).append(e)
    return [sorted(g, key=lambda e: e.get("index", 0)) for g in out.values()]


def bus_agy_node(aid, bus_db=None):
    """'@name' when this agy conversation is a joined agent-bus node, else None (read-only)."""
    db = Path(bus_db) if bus_db is not None else BUS_DB
    if not db.is_file():
        return None
    try:
        con = sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True, timeout=0.5)
        try:
            row = con.execute("SELECT name FROM nodes WHERE kind='agy' AND native_id=?", (aid,)).fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return None
    return f"@{row[0]}" if row and row[0] else None


def agy_home_prefix(agy_dir):
    """'HOME=<alt_home> ' when agy_dir is an alternate-account .gemini/antigravity-cli path, else ''."""
    if not agy_dir:
        return ""
    p = Path(agy_dir)
    try:
        if p.resolve() == AGY_CONVERSATIONS.parent.resolve():
            return ""
    except OSError:
        if p == AGY_CONVERSATIONS.parent:
            return ""
    if p.name == "antigravity-cli" and p.parent.name == ".gemini":
        return f"HOME={shlex.quote(str(p.parent.parent))} "
    return ""


_bus_discovery_cache = {}  # (resolved path, mtime_ns) -> bool


def bus_supports_daemon_discovery(exe=None):
    """True when the installed agent-bus CLI supports zero-capture agy daemon discovery
    (agent-bus >= 0.3.1: daemon/cli_*.json + presence/<id>.lock)."""
    exe = bus_executable() if exe is None else exe
    if not exe:
        return False
    try:
        p = Path(exe).resolve()
        key = (str(p), p.stat().st_mtime_ns)
    except OSError:
        return False
    if key in _bus_discovery_cache:
        return _bus_discovery_cache[key]
    supported = False
    try:
        with open(p, "rb") as f:
            first = f.readline(512).decode("utf-8", "replace").strip()
        if first.startswith("#!"):
            argv = shlex.split(first[2:].strip())
            if argv and any("python" in Path(a).name.lower() for a in argv):
                r = subprocess.run(
                    [*argv, "-c",
                     "import agent_bus.adapters.agy as a; raise SystemExit(0 if hasattr(a, 'discover_daemon') else 1)"],
                    stdin=subprocess.DEVNULL, capture_output=True, timeout=2,
                )
                supported = r.returncode == 0
    except (OSError, ValueError, subprocess.SubprocessError):
        supported = False
    _bus_discovery_cache[key] = supported
    return supported


def _reopen_agy_bus_capture():
    """True when config.json explicitly opts in to -i bus agy-capture on reopened agy tabs."""
    dcfg = states.load_config().get("daemon")
    return isinstance(dcfg, dict) and dcfg.get("reopen_agy_bus_capture") is True


def line(e, bus_capture=None):
    """The text typed into the tab: cd to the folder, then the resume command (it runs).
    Alternate-account agy sessions restore their HOME prefix. Bus-joined agy nodes skip the -i
    capture prompt when agent-bus supports zero-capture daemon discovery (agent-bus >= 0.3.1),
    unless opted in via config daemon.reopen_agy_bus_capture or bus_capture=True."""
    cwd = e.get("cwd", "")
    run = search.resume_command(e["agent"], e["agent_session"], "")
    if e["agent"] == "agy":
        run = f"{agy_home_prefix(e.get('agy_dir'))}{run}"
        exe = bus_executable()
        if exe and bus_agy_node(e["agent_session"]):
            want_capture = _reopen_agy_bus_capture() if bus_capture is None else bool(bus_capture)
            if want_capture or not bus_supports_daemon_discovery(exe):
                run = f"{run} -i {shlex.quote(AGY_BUS_CAPTURE_PROMPT)}"
    cmd = f"cd {shlex.quote(cwd)} && {run}" if cwd else run
    return f"{cmd}\n"


def bus_executable():
    """Path to the optional agent-bus CLI (`bus`), or None if not installed."""
    found = shutil.which("bus")
    if found:
        return found
    local = Path.home() / ".local" / "bin" / "bus"
    return str(local) if local.is_file() and os.access(local, os.X_OK) else None


def trigger_bus_recover(delays=BUS_RECOVER_DELAYS_S, delay_s=None, bus_db=None, runner=None):
    """Optional post-reopen hook: run `bus recover --apply --json` after sessions start, retrying
    with bounded backoff while any resumed agy node still awaits token capture.
    Does nothing when agent-bus is not installed or has no bus.db."""
    if delay_s is not None:
        delays = (delay_s,)
    db = Path(bus_db) if bus_db is not None else BUS_DB
    if not db.is_file():
        return False
    exe = bus_executable()
    if not exe:
        return False
    if runner is not None:
        runner(exe, delays[0] if len(delays) == 1 else delays)
        return True

    def _run():
        for d in delays:
            if d > 0:
                time.sleep(d)
            try:
                r = subprocess.run([exe, "recover", "--apply", "--json"], stdin=subprocess.DEVNULL,
                                   capture_output=True, text=True, timeout=30)
            except (OSError, subprocess.SubprocessError):
                return
            if r.returncode == 0:
                try:
                    data = json.loads(r.stdout or "{}")
                except ValueError:
                    return
                if not data.get("needs_token"):
                    return

    threading.Thread(target=_run, name="agent-hover-bus-recover", daemon=True).start()
    return True


def main():
    """./run.sh reopen [--list | --all | --discard]: the panel's reopen line, in a terminal."""
    import argparse
    p = argparse.ArgumentParser(description=main.__doc__)
    g = p.add_mutually_exclusive_group()
    g.add_argument("--all", action="store_true", help="reopen every offered session (the daemon opens the tabs)")
    g.add_argument("--discard", action="store_true", help="forget the offered sessions")
    args = p.parse_args()
    offer = Offer()
    if not offer.sessions:
        print("Nothing to reopen.")
        return
    if args.all or args.discard:
        req = states.HOME / "requests"
        states.ensure_dir(req)
        name = f"{time.time():.6f}-reopen"
        tmp = req / f".{name}.tmp"
        tmp.write_text(json.dumps({"action": "reopen_discard" if args.discard else "reopen", "session": "",
                                   "ts": time.time()}))
        tmp.replace(req / f"{name}.json")
        print("Sent to the daemon (it must run).")
        return
    ended = time.strftime("%Y-%m-%d %H:%M", time.localtime(offer.ended)) if offer.ended else "?"
    print(f"Open before the restart ({ended}):")
    for e in offer.sessions:
        print(f"  {e['agent']:6} {e.get('name') or '?'}  ({e.get('cwd')})")
    print("\n./run.sh reopen --all reopens them; --discard forgets them.")


if __name__ == "__main__":
    main()
