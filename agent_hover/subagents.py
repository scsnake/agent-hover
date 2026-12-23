"""Subagents of an agent session, for the panel: which run now, and what they do. Read only from
the files the agents write themselves (Codex: what its subagent hooks saved); no request.

  Claude: <transcript without .jsonl>/subagents/agent-<id>.meta.json (type and description; it
          gets "finished": true at the end) and the agent-<id>.jsonl beside it.
  Codex:  the SubagentStart and SubagentStop hooks (hook.py) list each spawned subagent of a
          session in ~/.agent-hover/subagents/codex-<session>.json, with its own session file.
          That file's first line has its role and task, its last turn record says if it runs.
          Internal subagents (for example a review thread) have no hooks and are not shown.
  agy:    the "subagents" list of its last status-line input (quota_tee.py writes it to
          ~/.agent-hover/status/agy-<conversation>.json): role, model and status of each. No
          last tool or message; "since" and "ended" are when the daemon first saw it so. agy
          does not always send a new input when a subagent ends, so after AGY_FRESH_S a
          "running" entry counts only while agy's summary database lists a running subagent.

A subagent that crashed never says that it ended, so one with no write for STALE_S is not running.
Each running subagent and the last RECENT that ended also get their model, last tool and last
message (for the panel's subagent frame), from the end of their log.
"""
import json
import time
from pathlib import Path

from agent_hover import agents, quota, search, states

STALE_S = 15 * 60
HEAD_BYTES = 1 << 20    # a Codex session file's first line holds the agent's whole instructions
TAIL_BYTES = 1 << 16
MAX_TEXT = 80
MAX_TOOL = 160
MAX_MESSAGE = 600
RECENT = 3

_metas = {}     # meta file -> (mtime, data)
_headers = {}   # Codex session file -> (root session, kind, what), or None for a main thread
_paths = {}     # Claude session -> transcript
_lasts = {}     # log file -> (mtime, (last tool, last message))
_codex_files = {}  # Codex subagent ID -> its session file, found by name
CODEX_SESSIONS = search.CODEX_SESSIONS
_agy_seen = {}  # (conversation, index, name) -> [first seen, first seen ended or None]
AGY_FRESH_S = 15  # a newer status-line input is trusted alone (agy's database can lag at a start)
AGY_ENDED = {"completed", "failed", "error", "cancelled", "canceled", "killed", "stopped", "done"}


def _short(text, limit):
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _lines_back(path):
    """The last lines of a log as records, newest first (a cut first line is left out)."""
    for line in reversed(states._file_part(path, TAIL_BYTES, tail=True).splitlines()):
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict):
            yield rec


def _claude_last(path):
    tool = message = None
    for rec in _lines_back(path):
        content = (rec.get("message") or {}).get("content") if rec.get("type") == "assistant" else None
        for item in reversed(content) if isinstance(content, list) else []:
            args = item.get("input") if isinstance(item.get("input"), dict) else {}
            if item.get("name") == "SubagentHandback":  # its final report, not work
                message = message or args.get("message")
            elif item.get("type") == "tool_use" and tool is None:
                value = next((args[k] for k in ("description", "command", "pattern", "query", "file_path",
                                                "url", "prompt") if args.get(k)), "")
                tool = f"{item.get('name')}: {value}" if value else str(item.get("name"))
            elif item.get("type") == "text" and message is None and str(item.get("text") or "").strip():
                message = item["text"]
        if tool is not None and message is not None:
            break
    return tool, message


def _codex_last(path):
    tool = message = None
    for rec in _lines_back(path):
        payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
        kind = payload.get("type")
        if rec.get("type") == "event_msg" and kind == "task_complete" and message is None:
            message = payload.get("last_agent_message")
        elif rec.get("type") != "response_item":
            continue
        elif kind in ("custom_tool_call", "function_call") and tool is None:
            tool = f"{payload.get('name')}: {payload.get('input') or payload.get('arguments') or ''}"
        elif kind == "message" and payload.get("role") == "assistant" and message is None:
            parts = [c.get("text") for c in payload.get("content") or [] if isinstance(c, dict)]
            message = "\n".join(t for t in parts if t) or None
        if tool is not None and message is not None:
            break
    return tool, message


def _detail(found, reader):
    """The panel entry of one subagent. found: (kind, what, stat, log file)."""
    kind, what, st, path = found
    cached = _lasts.get(path)
    if not cached or cached[0] != st.st_mtime:
        cached = _lasts[path] = st.st_mtime, reader(path)
    tool, message = cached[1]
    return {"kind": str(kind)[:40], "what": _short(what, MAX_TEXT),
            "since": getattr(st, "st_birthtime", st.st_mtime), "ended": st.st_mtime,
            "model": search.transcript_model(path), "tool": _short(tool, MAX_TOOL), "message": _short(message, MAX_MESSAGE)}


def _info(running, ended, reader):
    """{running: [...], recent: [...], done: count} from (kind, what, stat, log file) lists, or None."""
    if not running and not ended:
        return None
    ended = sorted(ended, key=lambda f: f[2].st_mtime, reverse=True)
    return {"running": sorted((_detail(f, reader) for f in running), key=lambda r: r["since"]),
            "recent": [_detail(f, reader) for f in ended[:RECENT]], "done": len(ended)}


def _meta(path):
    try:
        mtime = path.stat().st_mtime
        if _metas.get(path, (None,))[0] != mtime:
            data = json.loads(path.read_text())
            _metas[path] = (mtime, data if isinstance(data, dict) else {})
    except (OSError, ValueError):
        return None
    return _metas[path][1]


def claude(transcript, now):
    """{running, recent, done} of a Claude session, or None."""
    folder = Path(transcript).with_suffix("") / "subagents"
    running, ended = [], []
    for path in folder.rglob("*.meta.json") if folder.is_dir() else []:
        meta = _meta(path)
        log = path.with_name(path.name[: -len(".meta.json")] + ".jsonl")
        try:
            st = log.stat()
        except OSError:
            continue  # just started
        if meta is None:
            continue
        found = (meta.get("agentType") or "agent", meta.get("description"), st, log)
        (running if not meta.get("finished") and now - st.st_mtime < STALE_S else ended).append(found)
    return _info(running, ended, _claude_last)


def _codex_header(path):
    """(root session, kind, what) from the first line of a subagent's session file, else None."""
    if path in _headers:
        return _headers[path]
    try:
        with open(path, "rb") as f:
            line = f.readline(HEAD_BYTES)
    except OSError:
        return None
    if not line.endswith(b"\n"):
        if len(line) < HEAD_BYTES:
            return None  # being written: look again at the next scan
        _headers[path] = None
        return None
    found = None
    try:
        payload = json.loads(line).get("payload") or {}
        source = payload.get("source")
        sub = source.get("subagent") if isinstance(source, dict) else None
        root = payload.get("session_id") or payload.get("parent_thread_id")
        if sub and root and root != payload.get("id"):
            spawn = sub.get("thread_spawn") if isinstance(sub, dict) else None
            if isinstance(spawn, dict):
                what = str(spawn.get("agent_path") or "").rsplit("/", 1)[-1].replace("_", " ")
                found = root, spawn.get("agent_role") or spawn.get("agent_nickname") or "agent", what
            else:
                found = root, str(sub), ""
    except (ValueError, AttributeError):
        pass
    _headers[path] = found
    return found


def _codex_file(agent_id, start):
    """A Codex subagent's session file by its name (rollout-<time>-<thread ID>.jsonl), in the
    folder of its start day or the day before. For a SubagentStart that gave no path."""
    if agent_id in _codex_files:
        return _codex_files[agent_id]
    if not states.ID_RE.fullmatch(str(agent_id)) or not isinstance(start, (int, float)):
        return None
    for day in (start, start - 86400):
        folder = CODEX_SESSIONS / time.strftime("%Y/%m/%d", time.localtime(day))
        found = next(iter(folder.glob(f"rollout-*-{agent_id}.jsonl")), None) if folder.is_dir() else None
        if found:
            _codex_files[agent_id] = str(found)
            return str(found)
    return None


def codex(session, now):
    """{running, recent, done} of a Codex session from its subagent hooks, or None. A subagent
    runs while it has no SubagentStop after its last write and its last turn record is open:
    a later turn (send_input) writes again, a crash stops writing."""
    running, ended = [], []
    for agent_id, entry in states.load_codex_subagents(session).items():
        if not isinstance(entry, dict):
            continue
        path = entry.get("file") or _codex_file(agent_id, entry.get("start"))
        try:
            st = Path(path).stat()
        except (OSError, TypeError):
            continue  # no session file yet, or it was moved
        head = _codex_header(path)  # (root, role or nickname, task from agent_path)
        kind, what = (head[1], head[2]) if head else (entry.get("type") or "agent", "")
        stop, turn = entry.get("stop"), None
        if now - st.st_mtime < STALE_S and not (isinstance(stop, (int, float)) and st.st_mtime <= stop + 1):
            turn = states.codex_last_turn(path, TAIL_BYTES, main_only=False)
            turn = turn or {"type": "task_started"}  # a long turn: its start is before the tail
        (running if turn and turn.get("type") == "task_started" else ended).append((kind, what, st, path))
    return _info(running, ended, _codex_last)


def agy(conversation, now, tree=None):
    """{running, recent, done} of an agy session from its last status-line input, or None. A
    "running" entry in an input older than STALE_S counts as ended: agy may have quit. tree:
    agents.agy_tree(), read when not given."""
    status = quota.session_status("agy", conversation) or {}
    subs, ts = status.get("subagents"), status.get("ts")
    if not isinstance(subs, list) or not isinstance(ts, (int, float)):
        return None
    tree = agents.agy_tree() if tree is None else tree
    db_says = len(agents.agy_running_family(conversation, tree)) > 1 if conversation in tree else True
    trusted = now - ts <= AGY_FRESH_S or (db_says and now - ts <= STALE_S)
    running, ended = [], []
    for i, s in enumerate(subs):
        if not isinstance(s, dict):
            continue
        seen = _agy_seen.setdefault((conversation, i, s.get("name")), [now, None])
        raw_status = str(s.get("status") or "").lower()
        over = raw_status in AGY_ENDED or not trusted
        if not over:
            seen[1] = None
        elif seen[1] is None:
            seen[1] = now if seen[0] < now else min(now, ts)  # ended before the daemon saw it
        entry = {"kind": _short(s.get("name") or "agent", 40), "what": _short(s.get("role"), MAX_TEXT),
                 "since": seen[0], "ended": seen[1] or ts, "model": s.get("model") or None,
                 "tool": None, "message": None}
        if not over and raw_status == "waiting":
            entry["waiting"] = True
        (ended if over else running).append(entry)
    if not running and not ended:
        return None
    return {"running": running, "recent": sorted(ended, key=lambda r: r["ended"], reverse=True)[:RECENT],
            "done": len(ended)}


def scan(recs, now, prune=True):
    """iTerm session -> {running, recent, done}, for the Claude, Codex and agy records given."""
    out, tree = {}, None
    if prune:
        live = {rec.get("agent_session") for rec in recs.values() if rec.get("agent") == "agy"}
        for key in [k for k in _agy_seen if k[0] not in live]:
            del _agy_seen[key]  # the tab closed or left the panel
    for sid, rec in recs.items():
        agent, aid = rec.get("agent"), rec.get("agent_session")
        info = None
        if aid and agent == "claude":
            path = _paths.get(aid) or search.transcript("claude", aid)
            if path:
                _paths[aid] = path
                info = claude(path, now)
        elif aid and agent == "codex":
            info = codex(aid, now)
        elif aid and agent == "agy":
            if tree is None:
                roots = agents.agy_roots(r for r in recs.values() if r.get("agent") == "agy")
                tree = agents.agy_tree(roots) if roots else agents.agy_tree()
            info = agy(aid, now, tree)
        if info:
            out[sid] = info
    return out


def agy_has_tasks(status, now):
    """True when an agy status-line record reports running background tasks and is not stale."""
    if not isinstance(status, dict):
        return False
    tc, ts = status.get("task_count"), status.get("ts")
    return (isinstance(tc, int) and not isinstance(tc, bool) and tc > 0
            and isinstance(ts, (int, float)) and now - ts <= STALE_S)


def scan_agy_tasks(recs, now):
    """iTerm session -> running background task count for agy records with fresh task_count > 0."""
    out = {}
    for sid, rec in recs.items():
        aid = rec.get("agent_session")
        if rec.get("agent") == "agy" and aid:
            st = quota.session_status("agy", aid)
            if agy_has_tasks(st, now):
                out[sid] = st["task_count"]
    return out


def overlay(recs, subs, tasks=None):
    """The records with a done or idle tab as working while its subagents or background tasks
    run: the main agent ended its turn, but the work goes on and it will come back. The state
    files keep the real state, so this never outlives them."""
    out = dict(recs)
    tasks = tasks or {}
    for sid, rec in recs.items():
        if not rec or rec.get("state") not in (states.DONE, states.IDLE):
            continue
        has_subs = bool((subs.get(sid) or {}).get("running"))
        has_tasks = rec.get("agent") == "agy" and bool(tasks.get(sid))
        if has_subs or has_tasks:
            out[sid] = {**rec, "state": states.WORKING}
    return out
