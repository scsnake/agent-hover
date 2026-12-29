"""Agent helpers with no iTerm2 part: find the agent in a process tree, read Claude's and Codex's
own session files, and measure CPU and memory. The Mac daemon and the remote tmux watcher
(tmux_watch.py) both use them.
"""
import ctypes
import errno
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from agent_hover import states


def _real_home():
    return states.real_home()


def clean_name(name):
    """'✳ Docs site' -> 'Docs site': drop the status glyph or spinner that agents put first."""
    return re.sub(r"^[^\w(\[]+", "", name or "").strip()


# Tab names that do not come from the agent. iTerm2 3.7's Claude Code trigger names a Claude
# tab "Chat"; after an iTerm2 crash restore that name stays and the agent's own title is gone
# until the agent sets it again (an idle agent does not).
PLACEHOLDER_NAMES = {"", "Chat"}


AGENTS = ["claude", "codex", "agy"]  # plus config.json "agents": {"extra": [...]}
# Claude Code keeps one file per running process: {"pid", "sessionId", "cwd", "status", ...}.
CLAUDE_SESSIONS = _real_home() / ".claude" / "sessions"
# "shell": Claude Code 2.1.336 writes it in place of "idle" while a shell command runs (seen in a turn).
CLAUDE_STATUS = {"busy": states.WORKING, "shell": states.WORKING, "idle": states.IDLE, "waiting": states.WAITING}
CLAUDE_SETTLE_S = 1.5  # a newer status file waits this long for its hook event before it counts
# waitingFor of a dialog the person opened (a local command such as /config): they are at the tab.
CLAUDE_OWN_DIALOGS = {"dialog open"}
# Waits with no dialog: Claude is idle while it waits for a usage reset or a sign-in.
CLAUDE_LIMIT_DETAILS = {"usage limit", "sign-in or account"}


AGY_NON_SESSION_SUBCMDS = states.AGY_NON_SESSION_SUBCMDS
AGY_NON_SESSION_FLAGS = {"-p", "--print", "--prompt", "--hub", "--help", "-h", "--version", "-v"}


def _is_agy_non_session(command_line):
    """True when an `agy ...` command line is a daemon, dashboard, web hub, or print-mode run
    rather than an interactive chat tab (agy 1.6.0+: server, agentview, --hub, -p, stream-json)."""
    tokens = (command_line or "").split()
    idx = next((i for i, w in enumerate(tokens[:2]) if w.rsplit("/", 1)[-1] == "agy"), None)
    if idx is None:
        return False
    rest = tokens[idx + 1:]
    for i, tok in enumerate(rest):
        if tok == "--":
            break
        if tok in AGY_NON_SESSION_FLAGS or tok.startswith("--prompt=") or tok.startswith("--print="):
            return True
        if tok == "--input-format=stream-json" or (tok == "--input-format" and i + 1 < len(rest)
                                                   and rest[i + 1] == "stream-json"):
            return True
    first_pos = next((t for t in rest if not t.startswith("-")), None)
    return first_pos in AGY_NON_SESSION_SUBCMDS


def detect_agent(process_title, command_line):
    """'claude' or 'codex' if the tab's foreground job is that agent, else None.

    iTerm2's jobName is Claude's version (for example 2.1.305), so use processTitle and the
    first two words of commandLine (the second covers 'node .../codex')."""
    names = [process_title or ""] + [w.rsplit("/", 1)[-1] for w in (command_line or "").split()[:2]]
    agent = next((a for a in AGENTS if a in names), None)
    if agent == "agy" and _is_agy_non_session(command_line):
        return None
    return agent


def title_state(auto_name):
    """Claude's title glyph: '✳' = idle, another leading glyph (a spinner) = working."""
    m = re.match(r"^[^\w(\[]+", auto_name or "")
    glyph = m.group(0).strip() if m else ""
    if not glyph or glyph.startswith("✳"):
        return states.IDLE
    return states.WORKING


def seed_record(sid, agent, auto_name, path, now):
    """State for an agent tab that has sent no hook event since the install."""
    return {"iterm": sid, "agent": agent, "state": title_state(auto_name), "detail": "seen by daemon",
            "event": "seed", "ts": now, "agent_session": None, "cwd": path}


def claude_session(pid):
    """Claude Code's own file for a running process, or None."""
    try:
        pid = int(pid)
        data = json.loads((CLAUDE_SESSIONS / f"{pid}.json").read_text())
    except (OSError, ValueError, TypeError):
        return None
    return data if isinstance(data, dict) and data.get("pid") == pid else None


def running_claude():
    """{session ID: ("claude", pid)} of the running Claude processes (their own files)."""
    out = {}
    for path in CLAUDE_SESSIONS.glob("*.json"):
        info = claude_session(path.stem) if path.stem.isdigit() else None
        if info and isinstance(info.get("sessionId"), str):
            out[info["sessionId"]] = ("claude", info["pid"])
    return out


CODEX_PIDS = {}  # Codex process ID -> its main session file (bounded TTL + live-PID pruned)
_CODEX_PID_TS = {}
_AGY_PID_TS = {}
PID_CACHE_TTL_S = 10.0

_PROC_PIDLISTFDS = 1
_PROX_FDTYPE_VNODE = 1
_PROC_PIDFDVNODEPATHINFO = 2
_VNODE_PATHINFO_SIZE = 1200  # sizeof(struct vnode_fdinfowithpath) on 64-bit Darwin
_VIP_PATH_OFFSET = 176       # offsetof(struct vnode_fdinfowithpath, pvip.vip_path)


class _ProcFdInfo(ctypes.Structure):
    _fields_ = [("proc_fd", ctypes.c_int32), ("proc_fdtype", ctypes.c_uint32)]


def _init_libproc():
    if sys.platform != "darwin":
        return None
    try:
        lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        lib.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
        lib.proc_pidinfo.restype = ctypes.c_int
        lib.proc_pidfdinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
        lib.proc_pidfdinfo.restype = ctypes.c_int
        return lib
    except (OSError, AttributeError):
        return None


_LIBPROC = _init_libproc()


def _pid_alive(pid):
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError as e:
        return e.errno == errno.EPERM


def prune_pid_caches(live_pids=None, now=None):
    """Drop dead PIDs and expired entries from CODEX_PIDS and AGY_PIDS so recycled PIDs and
    in-place conversation switches never stick on stale session files."""
    now = time.time() if now is None else now
    for cache, ts_map in ((CODEX_PIDS, _CODEX_PID_TS), (AGY_PIDS, _AGY_PID_TS)):
        for p in list(cache):
            alive = (p in live_pids) if live_pids is not None else _pid_alive(p)
            ts = ts_map.get(p)
            if not alive or (ts is not None and now - ts >= PID_CACHE_TTL_S):
                cache.pop(p, None)
                ts_map.pop(p, None)
            elif ts is None:
                ts_map[p] = now
        for p in list(ts_map):
            if p not in cache:
                ts_map.pop(p, None)


def _darwin_open_files(pid):
    """Paths of vnode file descriptors open in `pid` via XNU libproc (zero subprocesses, immune
    to dead SMB/NAS mounts that wedge `lsof`)."""
    pid = int(pid)
    if pid <= 0 or _LIBPROC is None:
        return []
    fd_size = ctypes.sizeof(_ProcFdInfo)
    byte_size = _LIBPROC.proc_pidinfo(pid, _PROC_PIDLISTFDS, 0, None, 0)
    if byte_size <= 0:
        return []
    count = (byte_size // fd_size) + 64
    fds = (_ProcFdInfo * count)()
    got = _LIBPROC.proc_pidinfo(pid, _PROC_PIDLISTFDS, 0, ctypes.byref(fds), ctypes.sizeof(fds))
    if got <= 0:
        return []
    vbuf = ctypes.create_string_buffer(_VNODE_PATHINFO_SIZE)
    paths = []
    for i in range(got // fd_size):
        if fds[i].proc_fdtype != _PROX_FDTYPE_VNODE:
            continue
        r = _LIBPROC.proc_pidfdinfo(pid, fds[i].proc_fd, _PROC_PIDFDVNODEPATHINFO, vbuf, _VNODE_PATHINFO_SIZE)
        if r > _VIP_PATH_OFFSET:
            raw = vbuf.raw[_VIP_PATH_OFFSET:_VNODE_PATHINFO_SIZE].split(b"\x00", 1)[0]
            if raw:
                paths.append(raw.decode("utf-8", "replace"))
    return paths


def open_files(pid):
    """Paths of the files a process keeps open: /proc on Linux, libproc on macOS, lsof fallback."""
    fd_dir = Path(f"/proc/{int(pid)}/fd")
    if fd_dir.is_dir():
        paths = []
        try:
            for fd in fd_dir.iterdir():
                try:
                    paths.append(os.readlink(fd))
                except OSError:
                    continue
        except OSError:
            pass
        return paths
    if sys.platform == "darwin" and _LIBPROC is not None:
        return _darwin_open_files(pid)
    try:
        out = subprocess.run(["lsof", "-b", "-p", str(int(pid)), "-Fn"], capture_output=True, text=True,
                             timeout=5).stdout
    except (OSError, ValueError, subprocess.SubprocessError):
        out = ""
    return [line[1:] for line in out.splitlines() if line.startswith("n")]


def codex_main_rollout(pid):
    """The session file of a running Codex process's main thread (it keeps its session files
    open; sub-agent threads have their own, marked "thread_source":"subagent"), or None."""
    now = time.time()
    prune_pid_caches(now=now)
    if pid in CODEX_PIDS:
        cached = CODEX_PIDS[pid]
        if cached and Path(cached).is_file():
            return cached
        CODEX_PIDS.pop(pid, None)
        _CODEX_PID_TS.pop(pid, None)
    found = None
    try:
        paths = open_files(pid)
    except (TypeError, ValueError):
        paths = []
    for path in paths:
        if "/.codex/sessions/" in path and Path(path).name.startswith("rollout-"):
            head = states._file_part(path, 8192, tail=False)
            if re.search(r'"thread_source":\s*"user"', head) and not states.CODEX_EXEC_RE.search(head):
                found = path
                break
    if found:  # none yet (a new Codex may not have written its file): look again next scan
        CODEX_PIDS[pid] = found
        _CODEX_PID_TS[pid] = now
    return found




def with_codex_session(rec, path):
    """A seeded Codex record with the session ID, folder and state from its session file."""
    if not path:
        return rec
    new = dict(rec)
    sid = Path(path).stem[-36:]
    if states.UUID_RE.fullmatch(sid):
        new["agent_session"] = sid
    m = re.search(r'"cwd":\s*"((?:[^"\\]|\\.)*)"', states._file_part(path, 8192, tail=False))
    if m:
        new["cwd"] = json.loads(f'"{m.group(1)}"')
    turn = states.codex_last_turn(path)
    found = states.codex_seed_state(turn)
    if found and found[0] != rec.get("state"):
        state, detail, question = found
        when = turn.get("completed_at") or turn.get("started_at")
        new.update(state=state, detail=detail, ts=float(when) if isinstance(when, (int, float)) else time.time())
        if question:
            new["question"] = question
    if new.get("detail") == "usage limit" and new.get("state") == states.WAITING and not new.get("resets_at"):
        new["resets_at"] = states.codex_resets_at(path)
    if new.get("detail") == "seen by daemon":
        new["detail"] = ""
    return new


def with_claude_session(rec, info, now):
    """A seeded record with the session ID, folder and state from Claude's own file (a tab with
    no hook event yet: Claude started before the install, or its hooks do not reach us)."""
    if not info:
        return rec
    new = dict(rec)
    sid = info.get("sessionId")
    if isinstance(sid, str) and states.UUID_RE.fullmatch(sid):
        new["agent_session"] = sid
    if isinstance(info.get("cwd"), str) and info["cwd"]:
        new["cwd"] = info["cwd"]
    state = CLAUDE_STATUS.get(info.get("status"))
    if state and state != rec.get("state"):
        new["state"] = state
        changed = info.get("statusUpdatedAt")
        new["ts"] = changed / 1000 if isinstance(changed, (int, float)) else now
    if new.get("detail") in ("seen by daemon", "Claude session file"):
        new["detail"] = ""  # internal notes, not for the panel (it shows a waiting row's detail)
    return new


def claude_status_update(rec, info, now):
    """A hook-reported Claude record corrected from Claude's own session file, or None.

    Safety net for hook gaps: Claude writes "waiting" while a prompt or dialog shows and "busy",
    "shell" or "idle" when it closes (Claude Code 2.1.336). A wait can end with no hook event
    (Esc, a deny with no text, a long approved command: "shell"), and a prompt can show while
    other events set the tab working. A status change counts after CLAUDE_SETTLE_S."""
    if not info or not rec.get("agent_session") or info.get("sessionId") != rec["agent_session"]:
        return None
    changed = info.get("statusUpdatedAt")
    if not isinstance(changed, (int, float)) or now - changed / 1000 < CLAUDE_SETTLE_S:
        return None
    status, state = info.get("status"), rec.get("state")
    if (state == states.WAITING and CLAUDE_STATUS.get(status) in (states.WORKING, states.IDLE)
            and changed / 1000 > rec.get("ts", now) and rec.get("detail") not in CLAUDE_LIMIT_DETAILS):
        working = CLAUDE_STATUS[status] == states.WORKING
        new = {**rec, "state": states.WORKING if working else states.IDLE,
               "detail": "" if working else "interrupted", "event": "claude_status", "ts": now}
        new.pop("question", None)
        new.pop("pending", None)
        return new
    # Not "newer than the record": the tool events of a parallel call or a subagent can come
    # after the prompt showed.
    if (state == states.WORKING and status == "waiting"
            and info.get("waitingFor") not in CLAUDE_OWN_DIALOGS):
        return {**rec, "state": states.WAITING, "detail": info.get("waitingFor") or "waiting",
                "event": "claude_status", "ts": now}
    return None


def process_table():
    """pid -> (parent pid, % CPU, resident memory in KB) for all processes (one `ps` call)."""
    try:
        out = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,pcpu=,rss="], capture_output=True,
                             text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    table = {}
    for line in out.splitlines():
        parts = line.split()
        try:
            table[int(parts[0])] = (int(parts[1]), float(parts[2]), int(parts[3]))
        except (IndexError, ValueError):
            continue
    return table


def as_pid(value):
    """iTerm2's jobPid as a positive int, or None."""
    try:
        pid = int(value)
    except (TypeError, ValueError):
        return None
    return pid if pid > 0 else None


def child_map(table):
    """parent pid -> child pids, built once per scan."""
    children = {}
    for pid, (ppid, _, _) in table.items():
        children.setdefault(ppid, []).append(pid)
    return children


def tree_usage(table, root, children=None):
    """(% CPU, memory in MB) of a process and all its children: the agent, its MCP servers and
    the commands it runs. macOS %CPU is a decaying recent average."""
    children = child_map(table) if children is None else children
    cpu = kb = 0.0
    todo, seen = [root], set()
    while todo:
        pid = todo.pop()
        if pid in seen or pid not in table:
            continue
        seen.add(pid)
        cpu += table[pid][1]
        kb += table[pid][2]
        todo.extend(children.get(pid, []))
    return round(cpu, 1), round(kb / 1024)



AGY_PIDS = {}  # agy process ID -> (conversation ID, .gemini/antigravity-cli Path), bounded TTL + live-PID pruned
AGY_LOCK_RE = re.compile(r"^(.+?/\.gemini/antigravity-cli)/presence/([0-9a-fA-F-]{36})\.lock$")


def agy_process_info(pid):
    """(conversation ID, .gemini/antigravity-cli Path) of a running agy CLI from its open
    presence/<conversation ID>.lock file, or (None, None)."""
    now = time.time()
    prune_pid_caches(now=now)
    if pid in AGY_PIDS:
        cached = AGY_PIDS[pid]
        return cached if isinstance(cached, tuple) else (cached, None)
    found = None
    try:
        matches = {}
        for path in open_files(pid):
            m = AGY_LOCK_RE.search(path)
            if m:
                matches[m.group(2)] = Path(m.group(1))
        if len(matches) == 1:  # multiple locks (e.g. shared `agy server`): ambiguous, skip
            cid, root = next(iter(matches.items()))
            found = (cid, root)
    except (TypeError, ValueError):
        found = None
    if found:
        AGY_PIDS[pid] = found
        _AGY_PID_TS[pid] = now
    return found or (None, None)


def agy_conversation(pid):
    """The conversation of a running agy CLI: it keeps presence/<conversation ID>.lock open."""
    return agy_process_info(pid)[0]


AGY_SUMMARIES = _real_home() / ".gemini" / "antigravity-cli" / "conversation_summaries.db"
AGY_PROFILES = _real_home() / ".local" / "share" / "agy-profiles"
AGY_TRANSCRIPT_ROOT_RE = re.compile(r"^(.+?)/brain/[0-9a-fA-F-]{36}/")


def agy_profile_dirs():
    """Existing .gemini/antigravity-cli folders under ~/.local/share/agy-profiles/*."""
    if not AGY_PROFILES.is_dir():
        return []
    out = []
    try:
        for p in sorted(AGY_PROFILES.iterdir()):
            d = p / ".gemini" / "antigravity-cli"
            if d.is_dir():
                out.append(d)
    except OSError:
        pass
    return out


def agy_dir_from_transcript(transcript):
    """The .gemini/antigravity-cli folder from a hook's transcript path, or None."""
    m = AGY_TRANSCRIPT_ROOT_RE.match(transcript) if isinstance(transcript, str) else None
    return Path(m.group(1)) if m else None


def _unique_paths(primary, others):
    """Deduplicated list starting with primary, then others (comparing resolved paths)."""
    out, seen = [], set()
    for p in (primary, *others):
        if not p:
            continue
        try:
            key = p.resolve()
        except OSError:
            key = p
        if key not in seen:
            seen.add(key)
            out.append(p)
    return out


def agy_roots(records):
    """Unique existing .gemini/antigravity-cli folders seen in agy state records (from hook
    "transcript" paths and seeded "agy_dir" paths)."""
    candidates = []
    for rec in records:
        if not isinstance(rec, dict):
            continue
        root = agy_dir_from_transcript(rec.get("transcript"))
        if root:
            candidates.append(root)
        elif isinstance(rec.get("agy_dir"), str) and rec["agy_dir"]:
            candidates.append(Path(rec["agy_dir"]))
    return [p for p in _unique_paths(None, candidates) if p.is_dir()]


def _agy_extra_dirs(roots=()):
    """Alternate agy data folders passed in (Path objects or hook transcript paths). Existing
    folders only, deduplicated."""
    candidates = []
    for item in roots or ():
        if not item:
            continue
        p = item if isinstance(item, Path) else (agy_dir_from_transcript(item) or Path(item))
        candidates.append(p)
    return [p for p in _unique_paths(None, candidates) if p.is_dir()]


def claude_titles(session_ids=None):
    """session ID -> (name, name_source) from ~/.claude/sessions/*.json. {} on error."""
    out = {}
    wanted = set(session_ids) if session_ids is not None else None
    try:
        files = list(CLAUDE_SESSIONS.glob("*.json")) if CLAUDE_SESSIONS.is_dir() else []
    except OSError:
        return {}
    for p in files:
        try:
            data = json.loads(p.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        sid, name = data.get("sessionId"), data.get("name")
        if not (isinstance(sid, str) and states.UUID_RE.fullmatch(sid) and isinstance(name, str)):
            continue
        if wanted is not None and sid not in wanted:
            continue
        cleaned = name.strip()
        if cleaned:
            src = data.get("nameSource") if isinstance(data.get("nameSource"), str) else ""
            out[sid] = (cleaned, src)
    return out


def agy_uses_vim(roots=()):
    """True if agy's settings.json enables Vim editor mode for the target session's active profile.

    Consults ONLY the target session's explicit profile `roots` when known (never unrelated
    profiles in `agy_profile_dirs()` or another HOME), falling back only to default HOME
    `AGY_SUMMARIES.parent` when `roots` is empty.
    """
    extra = _agy_extra_dirs(roots)
    base_dirs = extra if extra else [AGY_SUMMARIES.parent]
    candidates = []
    for d in _unique_paths(None, base_dirs):
        candidates.append(d / "settings.json")
        if d.parent.name == ".gemini":
            candidates.append(d.parent / "settings.json")
    for cfg in candidates:
        if not cfg.is_file():
            continue
        try:
            data = json.loads(cfg.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and "editorMode" in data:
            return str(data.get("editorMode") or "").lower() == "vim"
    return False


def agy_titles(conversations, roots=()):
    """conversation ID -> title (agy's /rename, or its own summary title) from agy's summary
    database (session profile roots first, then default HOME), read-only. agy sets a fixed
    terminal title, so this is the row name. {} on error."""
    ids = [c for c in conversations if c and states.UUID_RE.fullmatch(c)]
    if not ids:
        return {}
    dbs = [p for p in _unique_paths(None, [*(d / "conversation_summaries.db" for d in _agy_extra_dirs(roots)),
                                           AGY_SUMMARIES,
                                           *(d / "conversation_summaries.db" for d in agy_profile_dirs())])
           if p.exists()]
    if not dbs:
        return {}
    import sqlite3
    titles = {}
    for db in dbs:
        missing = [c for c in ids if c not in titles]
        if not missing:
            break
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=0.5)
            try:
                rows = con.execute("select conversation_id, title from conversation_summaries where conversation_id in "
                                   f"({','.join('?' * len(missing))})", missing).fetchall()
            finally:
                con.close()
        except sqlite3.Error:
            continue
        for cid, title in rows:
            if isinstance(title, str) and title.strip():
                titles[cid] = title.strip()
    return titles


def agy_tree(roots=()):
    """conversation ID -> (parent ID or "", status) for all agy conversations (session profile
    roots first, then default HOME), read-only. A sub-agent has its own conversation, with
    the main one as parent. {} on error."""
    dbs = [p for p in _unique_paths(None, [*(d / "conversation_summaries.db" for d in _agy_extra_dirs(roots)),
                                           AGY_SUMMARIES,
                                           *(d / "conversation_summaries.db" for d in agy_profile_dirs())])
           if p.exists()]
    if not dbs:
        return {}
    import sqlite3
    tree = {}
    for db in reversed(dbs):
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=0.5)
            try:
                rows = con.execute("select conversation_id, parent_conversation_id, status from conversation_summaries").fetchall()
            finally:
                con.close()
        except sqlite3.Error:
            continue
        for cid, parent, status in rows:
            if cid:
                tree[cid] = (parent or "", status or "")
    return tree


def agy_root(conversation, tree=None):
    """(main conversation ID, is_sub_agent) for an agy conversation, through its parents.
    (conversation, False) if agy has no row for it yet (unknown)."""
    tree = agy_tree() if tree is None else tree
    cid, seen = conversation, set()
    while cid in tree and tree[cid][0] and cid not in seen and len(seen) < 16:
        seen.add(cid)
        cid = tree[cid][0]
    return cid, cid != conversation


def agy_running_family(root, tree=None):
    """The main conversation and its sub-agents that run now (they can ask for permission)."""
    tree = agy_tree() if tree is None else tree
    out = [root]
    for cid, (_, status) in tree.items():
        if cid != root and status in ("CASCADE_RUN_STATUS_RUNNING", "CASCADE_RUN_STATUS_BUSY") \
                and agy_root(cid, tree)[0] == root:
            out.append(cid)
    return out


def agy_idle(root, tree=None):
    """True when agy lists the main conversation as idle and none of its sub-agents runs."""
    tree = agy_tree() if tree is None else tree
    return tree.get(root, ("", ""))[1] == "CASCADE_RUN_STATUS_IDLE" and agy_running_family(root, tree) == [root]


AGY_BRAIN = _real_home() / ".gemini" / "antigravity-cli" / "brain"


def agy_first_prompt(conversation, limit=40, roots=()):
    """The first line of the first prompt in an agy conversation, cut to limit characters: the
    row name until agy has made its own title. None if not found."""
    if not conversation or not states.UUID_RE.fullmatch(conversation):
        return None
    brains = _unique_paths(AGY_BRAIN, [*(d / "brain" for d in _agy_extra_dirs(roots)),
                                       *(d / "brain" for d in agy_profile_dirs())])
    for brain in brains:
        path = brain / conversation / ".system_generated" / "logs" / "transcript.jsonl"
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                for _, line in zip(range(50), f):
                    try:
                        step = json.loads(line)
                    except ValueError:
                        continue
                    if step.get("type") == "USER_INPUT" and isinstance(step.get("content"), str):
                        text = re.sub(r"</?USER_REQUEST>", "", step["content"])
                        first = next((x.strip() for x in text.splitlines() if x.strip()), "")
                        return (first[: limit - 1] + "…" if len(first) > limit else first) or None
        except OSError:
            continue
        return None
    return None


AGY_CONVERSATIONS = _real_home() / ".gemini" / "antigravity-cli" / "conversations"
AGY_STEP_WAITING = 9  # CORTEX_STEP_STATUS_WAITING (enum in agy's protobuf descriptor): asks the person


def agy_waiting_step(conversation, roots=()):
    """(tool, args) of the step an agy conversation waits on ("Run this command?"), or None.
    agy sends no hook event for its permission prompt; its conversation database marks the step
    WAITING, and the step's data holds the tool call as JSON. Read-only."""
    if not conversation or not states.UUID_RE.fullmatch(conversation):
        return None
    conv_dirs = _unique_paths(AGY_CONVERSATIONS, [*(d / "conversations" for d in _agy_extra_dirs(roots)),
                                                  *(d / "conversations" for d in agy_profile_dirs())])
    path = next((d / f"{conversation}.db" for d in conv_dirs if (d / f"{conversation}.db").exists()), None)
    if path is None:
        return None
    import sqlite3
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=0.5)
        try:
            row = con.execute("select metadata from steps where status = ? order by idx desc limit 1",
                              (AGY_STEP_WAITING,)).fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    text = bytes(row[0] or b"").decode("utf-8", "replace")
    start = text.find('{"')
    args = {}
    if start >= 0:
        try:
            found, _ = json.JSONDecoder().raw_decode(text[start:])
            args = found if isinstance(found, dict) else {}
        except ValueError:
            args = {}
    names = re.findall(r"[a-z][a-z_]{2,40}", text[:start] if start >= 0 else text[:200])
    return (names[-1] if names else "tool"), args


def agy_question(tool, args):
    """The panel's question text for an agy permission prompt."""
    if tool == "run_command" and isinstance(args.get("CommandLine"), str):
        where = f"\n(in {args['Cwd']})" if isinstance(args.get("Cwd"), str) else ""
        return f"Run this command?\n{args['CommandLine']}{where}"
    return f"Allow {tool}?" + (f"\n{json.dumps(args, ensure_ascii=False)}" if args else "")


def with_agy_session(rec, conversation, data_dir=None):
    """A seeded agy record with its conversation ID (and its .gemini/antigravity-cli folder when
    different from the default HOME). agy has no status file: the state stays idle until its
    first hook event."""
    new = dict(rec)
    if conversation and states.UUID_RE.fullmatch(conversation):
        new["agent_session"] = conversation
    if data_dir and not new.get("transcript"):
        try:
            default_dir = AGY_SUMMARIES.parent.resolve()
            given_dir = Path(data_dir).resolve()
        except OSError:
            default_dir, given_dir = AGY_SUMMARIES.parent, Path(data_dir)
        if given_dir != default_dir:
            new["agy_dir"] = str(data_dir)
    if new.get("detail") == "seen by daemon":
        new["detail"] = ""
    return new


def codex_turn_update(rec, path, now):
    """A working Codex record, updated from the end of its session file: Codex sends no Stop hook
    when a turn ends with an error (a usage limit, for example). None if the turn still runs."""
    turn = states.codex_last_turn(path)
    end = states.codex_turn_state(turn)
    if not end:
        return None
    state, detail, question = end
    ended = turn.get("completed_at")
    new = {**rec, "state": state, "detail": detail, "event": "codex_turn_end",
           "ts": float(ended) if isinstance(ended, (int, float)) and ended <= now else now}
    if question:
        new["question"] = question
    if detail == "usage limit":
        new["resets_at"] = states.codex_resets_at(path)
    return new


CODEX_SESSION_INDEX = _real_home() / ".codex" / "session_index.jsonl"
_codex_index_cache = {"path": None, "sig": None, "titles": {}}


def parse_codex_index(text):
    """Parse Codex session_index.jsonl lines into {session_id: thread_name} (last entry wins)."""
    titles = {}
    for line in (text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        sid = obj.get("id")
        name = obj.get("thread_name")
        if isinstance(sid, str) and states.UUID_RE.fullmatch(sid) and isinstance(name, str):
            cleaned = name.strip()
            if cleaned:
                titles[sid] = cleaned
            else:
                titles.pop(sid, None)
    return titles


def codex_titles(session_ids=None, index_path=None):
    """session ID -> thread_name (from Codex /rename) in ~/.codex/session_index.jsonl. {} on error."""
    path = Path(index_path) if index_path is not None else CODEX_SESSION_INDEX
    try:
        st = path.stat()
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        return {}
    key = str(path)
    if _codex_index_cache["path"] != key or _codex_index_cache["sig"] != sig:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return {}
        _codex_index_cache.update(path=key, sig=sig, titles=parse_codex_index(text))
    titles = _codex_index_cache["titles"]
    if session_ids is None:
        return dict(titles)
    return {sid: titles[sid] for sid in session_ids if sid in titles}
