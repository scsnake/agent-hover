"""Remote hosts: agents in the tmux panes of other machines, shown in the panel next to the local tabs.

Read-only, nothing to install: each interval the daemon runs one shell script on the host
(through the "connect" command) that only reads. It lists the tmux panes, runs ps, reads Claude
Code's own status files (~/.claude/sessions/<pid>.json) and the end of each running Codex
session file. Codex writes nothing when it waits for an approval, and agy keeps its state in
files the script does not read, so the script also reads the last screen lines of each Codex
and agy pane (tmux capture-pane) and looks for their prompts (agy: also its working footer).
`python -m agent_hover.remote script` prints the exact script. Only a click on a
remote row changes something: in a local iTerm2 tab already attached to that tmux session, it
selects the row's tmux window and pane; else it opens a tab with the "attach" command. A tab
the person attached by hand is found when its ssh connection is the one a tmux client of that
session came in on (SSH_CONNECTION, Linux hosts).

config.json (no "remote" hosts: nothing connects):
  "remote": {"hosts": [
    {"name": "gpu-box",                 # shown in the panel
     "connect": ["ssh", "gpu-box"],     # needed: runs the script, connect + [one command]
     "attach": "ssh -t gpu-box 'tmux attach -t {pane} \\; select-window -t {pane} \\; select-pane -t {pane}'",
     "interval_s": 5}
  ]}
"connect" can be any command that runs its last argument as a shell command on the host (ssh
with options, a jump host, tailscale ssh). To an ssh command the daemon adds BatchMode,
ConnectTimeout, Compression and a shared connection (ControlMaster), each only when the command
does not set it ("share_connection": false: no shared connection). "attach" is typed into the
new local tab; {pane} {session} {window} {host} are filled in. Without an "attach", it comes
from an ssh "connect" (ssh ... -t HOST 'tmux attach ...').
A Windows PC ("os": "windows"): see windows_host.py.

  python -m agent_hover.remote script [NAME]     the script the daemon runs on each host (NAME: on that one)
  python -m agent_hover.remote check NAME        run it once on a host and print the rows
"""
import argparse
import contextlib
import io
import json
import os
import posixpath
import re
import shlex
import signal
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import NamedTuple

from agent_hover import agents, bus, herdr_cli, quota, states, trusted

NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}")
PANE_RE = re.compile(r"%\d+")
HERDR_REMOTE_KEY_RE = re.compile(r"herdr-w(\d+)-p(\d+)")
KEY_RE = re.compile(r"tmux-(\d+)-(\d+)|win-(?:(?:claude|codex|agy)-)?(\d+)|herdr-w(\d+)-p(\d+)")  # win-*: Windows session outside tmux
HOST_TYPES = ("tmux", "herdr")
REMOTE_TERMINALS = ("auto", "wezterm", "iterm2")
MARK = "@@section"
# The pane title is last: it is split off last, so it can hold any text (also the separator).
FIELDS = ["pid", "pane_id", "session_name", "window_index", "pane_pid", "pane_active", "window_active",
          "session_attached", "pane_current_path", "window_name", "pane_index", "pane_title"]
SEP = "|~|"  # tmux prints control characters as \ooo, so not \x1f
CODEX_TAIL = 65536  # bytes of each Codex session file per scan: the last turn record and limits
TRUST_EVERY_S = 60.0
MODEL_EVERY_S = 60.0
ATTACH_TMUX = "tmux attach -t {pane} \\; select-window -t {pane} \\; select-pane -t {pane}"
SCREEN_LINES = 30  # last non-empty screen lines of a Codex or agy pane per scan
# Codex prompts that wait for the person (approval, question, trust), from herdr's Codex
# detection rules (github.com/herdrdev/herdr, Apache-2.0). Codex sets its terminal title (the
# tmux pane title) to "Action Required" while it waits; older Codex versions only show the
# prompt. Only the bottom lines are read: older output can quote the same words.
CODEX_TITLE_BLOCKED = "Action Required"
CODEX_BLOCKERS = ("press enter to confirm or esc to cancel", "enter to submit answer", "enter to submit all",
                  "allow command?", "do you trust the contents of this directory?", "trust this folder?")
CODEX_BLOCKER_LINES = 20
# agy (Antigravity CLI) screens, from herdr's antigravity rules (same source): a dialog replaces
# the prompt box and ends with a key-hint row above the "esc to cancel" footer; a working turn
# shows "esc to cancel" under the prompt box, or a braille spinner above it.
AGY_DIALOGS = ((("navigate", "tab amend"), 2, "approve"),  # permission: "↑/↓ Navigate · tab Amend · ..."
               (("navigate", "esc skip"), 2, "answer"),  # question
               (("do you trust the contents of this project?", "yes, i trust this folder", "enter confirm"), 8,
                "trust"))
AGY_WORKING_FOOTER = re.compile(r"(?m)^\s*─{3,}\s*esc to cancel\b")
AGY_SPINNER = re.compile(r"(?m)^\s*[\u2801-\u28FF]+\s+\S")
AGY_TITLE = "agi"  # agy's fixed terminal title: no name
AGY_TITLES = {"agi", "agy"}
SHELLS = {"zsh", "bash", "fish", "sh", "dash", "-zsh", "-bash", "login"}

# Each running Codex (not `codex exec`): its open session files whose first line says
# "thread_source":"user" (sub-agents have their own files). /proc on Linux, lsof elsewhere.
CODEX_PART = r"""codex_files=""
for p in $(ps -A -o pid=,args= | awk '{a=$2; sub(".*/","",a); b=$3; sub(".*/","",b); if ((a=="codex" || b=="codex") && $0 !~ / exec( |$)/) print $1}'); do
  if [ -d /proc/$p/fd ]; then files=$(ls -l /proc/$p/fd 2>/dev/null | sed -n 's#.* -> \(/.*/\.codex/sessions/.*/rollout-[^/]*\.jsonl\)$#\1#p' | sort -u)
  else files=$(lsof -p $p -Fn 2>/dev/null | sed -n 's#^n\(/.*/\.codex/sessions/.*/rollout-[^/]*\.jsonl\)$#\1#p' | sort -u); fi
  for f in $files; do
    head -c 8192 "$f" | head -n 1 | grep -q '"thread_source": *"user"' || continue
    codex_files="${codex_files}${f}
"
    echo "$S codex $p $(stat -c %Y "$f" 2>/dev/null || stat -f %m "$f" 2>/dev/null) $f"
    tail -c TAIL "$f"; echo
  done
done"""

# Codex /rename index: filter on the remote host to only active Codex session IDs.
CODEX_INDEX_PART = r"""idx="$HOME/.codex/session_index.jsonl"
if [ -n "$codex_files" ] && [ -f "$idx" ]; then
  echo "$S codex_index"
  printf '%s' "$codex_files" | python3 -c '
import json, pathlib, sys
sids = {pathlib.Path(l.strip()).stem[-36:] for l in sys.stdin if l.strip()}
titles = {}
try:
    with open(sys.argv[1], "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            sid, name = obj.get("id"), obj.get("thread_name")
            if sid in sids and isinstance(name, str):
                cleaned = name.strip()
                if cleaned:
                    titles[sid] = cleaned
                else:
                    titles.pop(sid, None)
except OSError:
    pass
if titles:
    print(json.dumps(titles))
' "$idx" 2>/dev/null
fi"""

# Running agy processes: match single presence/<uuid>.lock fd to conversation_summaries.db title (read-only).
AGY_PART = r"""agy_locks=""
for p in $(ps -A -o pid=,args= | awk '{a=$2; sub(".*/","",a); b=$3; sub(".*/","",b); if (a=="agy" || b=="agy" || a=="agi" || b=="agi" || a=="antigravity" || b=="antigravity") print $1}'); do
  if [ -d /proc/$p/fd ]; then locks=$(ls -l /proc/$p/fd 2>/dev/null | sed -n 's#.* -> \(/.*/presence/[0-9a-fA-F-]\{36\}\.lock\)$#\1#p' | sort -u)
  else locks=$(lsof -p $p -Fn 2>/dev/null | sed -n 's#^n\(/.*/presence/[0-9a-fA-F-]\{36\}\.lock\)$#\1#p' | sort -u); fi
  n=$(printf '%s\n' "$locks" | awk 'NF{c++} END{print c+0}')
  [ "$n" = 1 ] && agy_locks="${agy_locks}${p}	${locks}
"
done
if [ -n "$agy_locks" ]; then
  echo "$S agy"
  printf '%s' "$agy_locks" | python3 -c '
import json, pathlib, sqlite3, sys
items, by_db = [], {}
for line in sys.stdin:
    line = line.rstrip("\n")
    if "\t" not in line:
        continue
    pid_s, lock_s = line.split("\t", 1)
    if not pid_s.isdigit():
        continue
    p = pathlib.Path(lock_s)
    cid = p.stem
    db = p.parent.parent / "conversation_summaries.db"
    items.append((int(pid_s), cid, db))
    by_db.setdefault(db, set()).add(cid)
titles = {}
for db, cids in by_db.items():
    if not db.is_file():
        continue
    try:
        con = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=0.5)
        try:
            q = ",".join("?" * len(cids))
            for cid, title in con.execute("SELECT conversation_id, title FROM conversation_summaries WHERE conversation_id IN (" + q + ")", list(cids)):
                if isinstance(title, str) and title.strip():
                    titles[(db, cid)] = title.strip()
        finally:
            con.close()
    except sqlite3.Error:
        pass
out = [{"pid": pid, "conversation": cid, "title": titles.get((db, cid), "")} for pid, cid, db in items]
print(json.dumps(out))
' 2>/dev/null
fi"""

# Read-only snapshot of agent-bus nodes and open task counts, as JSON; the argument is the bus.db path.
# windows_host.py runs it too: ASCII only, and no line may start with '@ (the end of a PowerShell here-string).
BUS_PY = r"""import json, pathlib, sqlite3, sys
p = pathlib.Path(sys.argv[1]).resolve()
dev = "local"
try:
    cfg = json.loads((p.parent / "config.json").read_text(encoding="utf-8"))
    raw = (cfg.get("settings") or {}).get("device_id") if isinstance(cfg, dict) else None
    if isinstance(raw, str) and raw.strip():
        dev = raw.strip()
except (OSError, ValueError):
    pass
def norm(a):
    if not isinstance(a, str) or not a:
        return None
    if a.startswith("@"):
        return a if len(a) != 1 else None
    pre = dev + "/@"
    if a.startswith(pre) and len(a) != len(pre):
        return "@" + a[len(pre):]
    return None
con = sqlite3.connect(f"{p.as_uri()}?mode=ro", uri=True, timeout=0.5)
con.row_factory = sqlite3.Row
cols = {r["name"] for r in con.execute("PRAGMA table_info(nodes)")}
if {"name", "kind", "native_id", "role", "lead"} <= cols:
    sel = ["name", "kind", "native_id", "role", "lead",
           "cwd" if "cwd" in cols else "'' AS cwd",
           "label" if "label" in cols else "'' AS label",
           "term_slot" if "term_slot" in cols else "NULL AS term_slot",
           "gone_at" if "gone_at" in cols else "NULL AS gone_at",
           "team_name" if "team_name" in cols else "NULL AS team_name"]
    nodes = [dict(r) for r in con.execute("SELECT " + ", ".join(sel) + " FROM nodes")]
    total, worker, created = {}, {}, {}
    try:
        for r in con.execute("SELECT creator, assignee, owner FROM tasks WHERE state NOT IN ('done','failed','cancelled','orphaned')"):
            cr = norm(r["creator"])
            ws = {norm(raw) for raw in (r["assignee"], r["owner"])}
            ws.discard(None)
            alls = set(ws)
            if cr:
                created[cr] = created.get(cr, 0) + 1
                alls.add(cr)
            for a in ws:
                worker[a] = worker.get(a, 0) + 1
            for a in alls:
                total[a] = total.get(a, 0) + 1
    except sqlite3.Error:
        pass
    for n in nodes:
        a = "@" + n["name"]
        n["device"] = dev
        n["tasks"] = total.get(a, 0)
        n["worker_tasks"] = worker.get(a, 0)
        n["created_tasks"] = created.get(a, 0)
    print(json.dumps(nodes))
con.close()
"""
# The same on the remote host (no-op if bus.db is absent; emits bus_device from config.json even with 0 nodes).
BUS_PART = r"""broot="${AGENT_BUS_DIR:-$HOME/.agent-bus}"
if [ -f "$broot/config.json" ]; then
  bdev=$(python3 -c '
import json, sys
try:
    d = json.load(open(sys.argv[1], encoding="utf-8"))
    v = (d.get("settings") or {}).get("device_id") if isinstance(d, dict) else None
    if isinstance(v, str) and v.strip():
        print(v.strip())
except Exception:
    pass
' "$broot/config.json" 2>/dev/null)
  [ -n "$bdev" ] && echo "$S bus_device $bdev"
fi
db="$broot/bus.db"
if [ -f "$db" ]; then
  echo "$S bus"
  python3 -c '
""" + BUS_PY.replace("'", r"'\''") + r"""' "$db" 2>/dev/null
fi"""

# The tmux clients and the ssh connection each one came in on: its SSH_CONNECTION
# ("client-ip client-port server-ip server-port", from /proc, so Linux only), and the age in
# seconds of its ssh session (the process under sshd). A local tab whose own ssh has that
# address and port is the tab of that client; tabs that share one ControlMaster also share its
# connection, and then the age tells them apart.
CLIENTS_SCRIPT = r"""tmux list-clients -F '#{client_pid}|~|#{client_session}' 2>/dev/null
echo @@section ssh
for p in $(tmux list-clients -F '#{client_pid}' 2>/dev/null); do
  [ -r /proc/$p/environ ] || continue
  q=$p
  while :; do
    pp=$(ps -o ppid= -p $q | tr -d ' ')
    { [ -z "$pp" ] || [ "$pp" -le 1 ]; } && break
    case "$(ps -o comm= -p $pp)" in sshd*) break;; esac
    q=$pp
  done
  echo "$p $(ps -o etimes= -p $q | tr -d ' ') $(tr '\0' '\n' < /proc/$p/environ | grep '^SSH_CONNECTION=')"
done
echo @@section self
echo "$SSH_CONNECTION"
"""
AGE_SLACK_S = 10.0  # a local ssh and the remote session it started: ages this close


def tmux_key(server_pid, pane_id):
    """'tmux-<server pid>-<pane number>' for pane '%4'. Pane numbers start again when the tmux
    server restarts; the server's process ID keeps them apart. None for a bad value."""
    m = re.fullmatch(r"%(\d+)", str(pane_id or ""))
    pid = str(server_pid or "")
    return f"tmux-{pid}-{m.group(1)}" if m and pid.isdigit() else None


def split_sid(sid):
    """'gpu-box:tmux-4012-4' -> ('gpu-box', 'tmux-4012-4'); None for a local session."""
    host, _, key = str(sid).partition(":")
    return (host, key) if NAME_RE.fullmatch(host) and KEY_RE.fullmatch(key) else None


def parse_clients_detail(text):
    """`(identified_clients, unidentified_sessions)` from `CLIENTS_SCRIPT`.

    `identified_clients`: `[(tmux_session, client_ip, client_port, age_s_or_None)]` for clients
    with `SSH_CONNECTION` in `/proc`.
    `unidentified_sessions`: `{tmux_session}` for attached tmux clients with no `/proc`
    `SSH_CONNECTION` (e.g. `mosh`, local console, or non-Linux remote hosts).
    """
    sessions, conns, part = {}, {}, "clients"
    for line in text.splitlines():
        if line == f"{MARK} ssh":
            part = "ssh"
        elif part == "clients" and SEP in line:
            pid, session = line.split(SEP, 1)
            sessions[pid] = session
        elif part == "ssh":
            m = re.fullmatch(r"(\d+) +(\d+)? *SSH_CONNECTION=(\S+) (\d+) \S+ \d+", line.strip())
            if m:
                conns[m[1]] = (m[3], int(m[4]), float(m[2]) if m[2] else None)
    identified = [(sessions[pid], *conns[pid]) for pid in sessions if pid in conns]
    unidentified = {sessions[pid] for pid in sessions if pid not in conns}
    return identified, unidentified


def parse_seen_end(text):
    """(ip, port) that the host sees this Mac's own query come from (CLIENTS_SCRIPT), or None."""
    _, found, rest = text.partition(f"{MARK} self\n")
    m = re.match(r"(\S+) (\d+) \S+ \d+\s", rest) if found else None
    return (m[1], int(m[2])) if m else None


def ssh_owns_end(end):
    """True when a local ssh process has this (ip, port) as its own end of a TCP connection: then
    nothing between here and who saw it (NAT, proxy, port forward) changes the address. The
    address alone is no proof: through a port forward the host sees 127.0.0.1."""
    if not end:
        return False
    try:
        out = subprocess.run(["lsof", "-b", "-nP", "-a", "-c", "ssh", f"-iTCP:{end[1]}", "-Fn"], capture_output=True,
                             text=True, timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        return False
    for line in out.splitlines():
        ip, _, port = line[1:].partition("->")[0].rpartition(":")
        if line[:1] == "n" and "->" in line and (ip.strip("[]"), port) == (end[0], str(end[1])):
            return True
    return False


def parse_clients(text):
    """[(tmux session, client ip, client port, session age in s or None)] of the clients that
    came in over ssh."""
    return parse_clients_detail(text)[0]


def elapsed_s(text):
    """Seconds of a ps etime value, [[dd-]hh:]mm:ss, or None."""
    days, _, rest = text.strip().rpartition("-")
    parts = rest.split(":")
    if not (1 < len(parts) < 4 and all(x.isdigit() for x in parts) and (not days or days.isdigit())):
        return None
    secs = 0
    for x in parts:
        secs = secs * 60 + int(x)
    return float(secs + int(days or 0) * 86400)


def local_ssh_ends(ttys=None):
    """{tty: {(local ip, local port): age in s}} of the ssh processes on these ttys ("/dev/ttys003"),
    or on every local terminal tty when `ttys is None`:
    the TCP connection each one has, or, for one that goes through a ControlMaster (a unix
    socket to the master process), the master's."""
    try:
        ps = subprocess.run(["ps", "-axo", "pid=,etime=,tty=,comm="], capture_output=True, text=True,
                            timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        return {}
    ssh, tabs = [], {}
    for line in ps.splitlines():
        parts = line.split(None, 3)
        if len(parts) == 4 and Path(parts[3].split()[0].rstrip(":")).name == "ssh":  # a master: "ssh: /path [mux]"
            ssh.append(parts[0])
            tty_dev = f"/dev/{parts[2]}" if parts[2] and not parts[2].startswith("?") else ""
            if tty_dev and (ttys is None or tty_dev in ttys):
                tabs[parts[0]] = (tty_dev, elapsed_s(parts[1]))
    if not tabs:
        return {}
    try:
        out = subprocess.run(["lsof", "-b", "-nP", "-p", ",".join(ssh), "-Fptdn"], capture_output=True, text=True,
                             timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        return {}
    tcp, peers, owner = {}, {}, {}  # pid -> {(ip, port)}; pid -> {peer socket}; socket -> pid
    pid = kind = dev = None
    for line in out.splitlines():
        tag, value = line[:1], line[1:]
        if tag == "p":
            pid = value
        elif tag == "f":
            kind = dev = None
        elif tag == "t":
            kind = value
        elif tag == "d":
            dev = value
        elif tag == "n" and kind in ("IPv4", "IPv6") and "->" in value:
            ip, _, port = value.split("->")[0].rpartition(":")
            if port.isdigit():
                tcp.setdefault(pid, set()).add((ip.strip("[]"), int(port)))
        elif tag == "n" and kind == "unix":
            if dev:
                owner[dev] = pid
            if value.startswith("->"):
                peers.setdefault(pid, set()).add(value[2:])
    ends = {}
    for pid, (tty, age) in tabs.items():
        found = set(tcp.get(pid, ()))
        for peer in peers.get(pid, ()):
            if owner.get(peer) not in (None, pid):
                found |= tcp.get(owner[peer], set())
        for end in found:
            ends.setdefault(tty, {})[end] = age
    return ends


def match_tabs(clients, local, tmux_session, excluded_ttys=None, ambiguous_excluded_ttys=None):
    """All local ttys where a tmux client of `tmux_session` runs (in client order, deduplicated).

    Pass `local` containing all local ssh ttys (`local_ssh_ends(None)`) when multiple terminals run
    so shared ControlMaster connections disambiguate by ssh session age (`AGE_SLACK_S`).
    `excluded_ttys` filters out server/socket/distro/nested conflicts without reducing ControlMaster
    multiplicity; `ambiguous_excluded_ttys` (e.g. command-line user mismatches) applies only when
    disambiguating shared ControlMaster endpoints so a unique TCP `(ip, port)` proof is preserved.
    """
    excluded = set(excluded_ttys or ())
    ambig_excluded = excluded | set(ambiguous_excluded_ttys or ())
    out = []
    for session, ip, port, age in clients:
        if session != tmux_session:
            continue
        end = (ip, port)
        tabs = {tty: ends[end] for tty, ends in local.items() if end in ends}
        tty = None
        if len(tabs) == 1 and sum((c[1], c[2]) == end for c in clients) == 1:
            cand = next(iter(tabs))
            if cand not in excluded:
                tty = cand
        else:
            near = [(abs(a - age), t) for t, a in tabs.items()
                    if t not in ambig_excluded and age is not None and a is not None and abs(a - age) <= AGE_SLACK_S]
            if near:
                tty = min(near)[1]
        if tty and tty not in out:
            out.append(tty)
    return out


def _session_row_probes(host, tmux_session: str = "", row: dict | None = None) -> list[dict]:
    probes: list[dict] = []
    seen_pairs: set[tuple[str, str]] = set()
    if isinstance(row, dict) and row.get("pane"):
        w_s = str(row.get("window", "0"))
        pair = (str(row["pane"]), w_s)
        seen_pairs.add(pair)
        probes.append({
            "pane": str(row["pane"]),
            "window": w_s if w_s.isdigit() else "0",
            "tmux_session": tmux_session or str(row.get("tmux_session", "")),
        })
    with getattr(host, "lock", None) or contextlib.nullcontext():
        rows_snap = list((getattr(host, "rows", None) or {}).values())
    for r in rows_snap:
        if not isinstance(r, dict) or not r.get("pane"):
            continue
        if tmux_session and r.get("tmux_session") != tmux_session:
            continue
        w_s = str(r.get("window", "0"))
        pair = (str(r["pane"]), w_s)
        if pair not in seen_pairs:
            seen_pairs.add(pair)
            probes.append({
                "pane": str(r["pane"]),
                "window": w_s if w_s.isdigit() else "0",
                "tmux_session": str(r.get("tmux_session", tmux_session)),
            })
    return probes


def _resolve_argv_cached(resolver, argv: list[str], dest_cache: dict | None = None) -> tuple | None:
    if dest_cache is None:
        return resolver(argv)
    key = ("argv", tuple(argv))
    if key not in dest_cache:
        dest_cache[key] = resolver(argv)
    return dest_cache[key]


def _dest_network_route(dest: tuple | None) -> tuple[str, str, str] | None:
    """Network route `(hostname, port, proxy)` of a resolved SSH destination, excluding login user."""
    if not isinstance(dest, tuple) or len(dest) < 3 or not dest[1]:
        return None
    return (str(dest[1]), str(dest[2]), str(dest[3]) if len(dest) > 3 else "")


def _host_primary_dest(host, resolver, dest_cache: dict | None = None) -> tuple | None:
    if callable(getattr(host, "ssh_destination", None)):
        try:
            return host.ssh_destination(dest_resolver=resolver, dest_cache=dest_cache)
        except TypeError:
            if dest_cache is not None and resolver is not ssh_destination:
                p_key = ("primary_dest", id(host), tuple(getattr(host, "user_connect", ()) or ()))
                if p_key not in dest_cache:
                    dest_cache[p_key] = host.ssh_destination(dest_resolver=resolver)
                return dest_cache[p_key]
            return host.ssh_destination(dest_resolver=resolver)
    return _resolve_argv_cached(resolver, list(getattr(host, "user_connect", ()) or ()), dest_cache)


def _fresh_or_seeded_primary_dest(h_c, resolver, cache: dict) -> tuple | None:
    """Honor manually seeded unit-test `_ssh_dest_cache` (`_ssh_dest_ts == 0.0`), while refreshing
    live `ssh -G` destinations via `cache` so `~/.ssh/config` edits take effect immediately."""
    if resolver is ssh_destination:
        with getattr(h_c, "lock", None) or contextlib.nullcontext():
            seeded = getattr(h_c, "_ssh_dest_cache", None)
            ts_val = getattr(h_c, "_ssh_dest_ts", 0.0)
        if seeded is not None and ts_val == 0.0:
            return seeded
        u_conn = list(getattr(h_c, "user_connect", ()) or ())
        if not u_conn:
            return _host_primary_dest(h_c, resolver, cache)
        if Path(u_conn[0]).name.lower() not in ("ssh", "tailscale"):
            return None
        fresh = _resolve_argv_cached(resolver, u_conn, cache)
        if fresh is not None:
            now_mono = time.monotonic()
            with getattr(h_c, "lock", None) or contextlib.nullcontext():
                if getattr(h_c, "_dest_resolver_ref", None) in (None, ssh_destination):
                    h_c._dest_resolver_ref = ssh_destination
                    h_c._ssh_dest_for = tuple(u_conn)
                    h_c._ssh_dest_cache = fresh
                    h_c._ssh_dest_ts = now_mono
        return fresh
    return _host_primary_dest(h_c, resolver, cache)


def _call_host_ssh_destinations(host, resolver, row: dict | None, dest_cache: dict | None = None) -> set[tuple]:
    try:
        return set(host.ssh_destinations(dest_resolver=resolver, row=row, dest_cache=dest_cache))
    except TypeError:
        try:
            return set(host.ssh_destinations(dest_resolver=resolver, row=row))
        except TypeError:
            return set(host.ssh_destinations(dest_resolver=resolver))


def _resolve_attach_network_routes(
    host, resolver, tmux_session: str = "", row: dict | None = None, *, dest_cache: dict | None = None,
) -> tuple[set[tuple[str, str, str]], bool]:
    """Return `(known_attach_routes, all_resolved)` for `host.attach` across `(tmux_session, row)`."""
    row_sig = (
        (str(row.get("pane", "")), str(row.get("window", "")), str(row.get("tmux_session", "")))
        if isinstance(row, dict) else None
    )
    cache_key = ("att_routes", id(host), getattr(host, "attach", None), tmux_session, row_sig)
    if dest_cache is not None and cache_key in dest_cache:
        return dest_cache[cache_key]

    def _store(res: tuple[set[tuple[str, str, str]], bool]) -> tuple[set[tuple[str, str, str]], bool]:
        if dest_cache is not None:
            dest_cache[cache_key] = res
        return res

    fn_static = getattr(host, "_static_or_row_attach_argv", None)
    if callable(fn_static):
        att_argv_static, is_static = fn_static(row=None)
        if is_static:
            if att_argv_static is None:
                return _store((set(), False))
            r = _dest_network_route(_resolve_argv_cached(resolver, att_argv_static, dest_cache))
            return _store(({r}, True) if r is not None else (set(), False))
        if tmux_session and callable(getattr(host, "attach_command", None)):
            cmd_a = host.attach_command({"pane": "%1", "window": "1", "tmux_session": tmux_session})
            cmd_b = host.attach_command({"pane": "%2", "window": "2", "tmux_session": tmux_session})
            argv_a, _, _, rem_a = _parse_local_ssh_detail_full(cmd_a or "")
            argv_b, _, _, rem_b = _parse_local_ssh_detail_full(cmd_b or "")
            if argv_a and argv_a == argv_b and not _has_nested_remote_transport(rem_a) and not _has_nested_remote_transport(rem_b):
                r = _dest_network_route(_resolve_argv_cached(resolver, argv_a, dest_cache))
                return _store(({r}, True) if r is not None else (set(), False))
    probes = _session_row_probes(host, tmux_session=tmux_session, row=row)
    raw_att = getattr(host, "attach", None)
    if not probes:
        if not callable(fn_static) and isinstance(raw_att, str) and raw_att.strip():
            if not any(ph in raw_att for ph in ("{window}", "{pane}", "{session}")):
                a_argv, _, _, a_rem = _parse_local_ssh_detail_full(raw_att)
                if a_argv and not _has_nested_remote_transport(a_rem):
                    r = _dest_network_route(_resolve_argv_cached(resolver, a_argv, dest_cache))
                    return _store(({r}, True) if r is not None else (set(), False))
        return _store((set(), False))
    routes: set[tuple[str, str, str]] = set()
    seen_argvs: set[tuple[str, ...]] = set()
    for rp in probes:
        if callable(fn_static):
            r_argv, _ = fn_static(row=rp)
        else:
            cmds = _expanded_attach_commands(host, row=rp)
            if not cmds:
                return _store((set(), False))
            r_argv, _, _, a_rem = _parse_local_ssh_detail_full(cmds[0])
            if not r_argv or _has_nested_remote_transport(a_rem):
                return _store((set(), False))
        if not r_argv:
            return _store((set(), False))
        argv_t = tuple(r_argv)
        if argv_t in seen_argvs:
            continue
        seen_argvs.add(argv_t)
        r_route = _dest_network_route(_resolve_argv_cached(resolver, r_argv, dest_cache))
        if r_route is None:
            return _store((set(), False))
        routes.add(r_route)
    return _store((routes, True) if routes else (set(), False))


def _has_alternate_attach_route(
    host, tty: str = "", tmux_session: str = "", tty_cmds_fn=None, dest_resolver=None, row: dict | None = None,
    *, dest_cache: dict | None = None,
) -> bool:
    """True when `host` has a custom `attach` that is unresolved, uses a nested hop, or resolves to
    a known alternate network route `(hostname, port, proxy)` that `tty` may actually be using."""
    default_att = host.default_attach() if callable(getattr(host, "default_attach", None)) else None
    if getattr(host, "attach", None) == default_att and not _host_uses_nested_transport(host):
        return False
    if _host_uses_nested_transport(host):
        return True
    resolver = ssh_destination if dest_resolver is None else dest_resolver
    primary_route = _dest_network_route(_host_primary_dest(host, resolver, dest_cache))
    if primary_route is None:
        return True
    att_routes, att_ok = _resolve_attach_network_routes(
        host, resolver, tmux_session=tmux_session, row=row, dest_cache=dest_cache,
    )
    if not att_ok:
        return True
    if att_routes <= {primary_route}:
        return False
    alt_routes = att_routes - {primary_route}
    if tty and tty_cmds_fn is not None:
        cmds = (tty_cmds_fn({tty}) or {}).get(tty) or []
        multiword_opts = _host_multiword_ssh_opts(host, row=row)
        saw_ssh_session = False
        saw_alt_or_unknown = False
        for cmd_str in cmds:
            norm_cmd = _restore_known_multiword_ssh_opts(cmd_str, multiword_opts)
            ssh_argv, _, _, rem_cmd = _parse_local_ssh_detail_full(norm_cmd)
            if not ssh_argv or _ssh_is_non_session_helper(ssh_argv, rem_cmd):
                continue
            saw_ssh_session = True
            if _has_flattened_proxycommand(norm_cmd, ssh_argv):
                saw_alt_or_unknown = True
                break
            cand_route = _dest_network_route(_resolve_argv_cached(resolver, ssh_argv, dest_cache))
            if cand_route is None or (cand_route in alt_routes and not _has_nested_remote_transport(rem_cmd)):
                saw_alt_or_unknown = True
                break
        if saw_alt_or_unknown:
            return True
        if saw_ssh_session:
            return False
    return True


def _tty_matches_non_direct_sibling_route(
    tty: str,
    sibling_hosts,
    tmux_session: str,
    row: dict | None,
    tty_cmds_fn,
    resolver,
    dest_cache: dict | None,
) -> bool:
    if not tty or not sibling_hosts:
        return False
    cmds_fn = local_tty_commands if tty_cmds_fn is None else tty_cmds_fn
    cmds = (cmds_fn({tty}) or {}).get(tty) or []
    if not cmds:
        return False
    cache = {} if dest_cache is None else dest_cache
    row_ctx = (
        row
        if isinstance(row, dict) and row.get("pane")
        else {"pane": "%0", "window": "0", "tmux_session": tmux_session}
    )
    direct_sib_routes: set[tuple[str, str, str]] = set()
    nested_sib_routes: set[tuple[str, str, str]] = set()
    multiword_opts_set: set[str] = set()
    for sib in sibling_hosts:
        for opt in _host_multiword_ssh_opts(sib, row=row_ctx):
            multiword_opts_set.add(opt)
        sib_primary = _fresh_or_seeded_primary_dest(sib, resolver, cache)
        sib_p_route = _dest_network_route(sib_primary)
        if _host_uses_nested_transport(sib):
            if sib_p_route is not None:
                nested_sib_routes.add(sib_p_route)
            continue
        prof, _, _ = _build_fallback_profile(sib, tmux_session, row_ctx, resolver, cache)
        if prof is not None:
            for d in prof.allowed_dests:
                r = _dest_network_route(d)
                if r is not None:
                    direct_sib_routes.add(r)
    if not direct_sib_routes and not nested_sib_routes:
        return False
    multiword_opts = sorted(multiword_opts_set, key=len, reverse=True)
    for raw_cmd in cmds:
        norm_cmd = _restore_known_multiword_ssh_opts(raw_cmd, multiword_opts)
        ssh_argv, _, _, rem_cmd = _parse_local_ssh_detail_full(norm_cmd)
        if not ssh_argv or _ssh_is_non_session_helper(ssh_argv, rem_cmd):
            continue
        cand_route = _dest_network_route(_resolve_argv_cached(resolver, ssh_argv, cache))
        if cand_route is None:
            continue
        if _has_nested_remote_transport(rem_cmd):
            if cand_route in nested_sib_routes:
                return True
        elif cand_route in direct_sib_routes:
            return True
    return False


def runs_elsewhere(
    host, tty, clients, unidentified, local, tmux_session, *,
    tty_cmds_fn=None, dest_resolver=None, row: dict | None = None,
    dest_cache: dict | None = None, sibling_hosts=(),
):
    """True when the ssh on `tty` is proven not to show `tmux_session`, although the session has a
    client: for example the pane went on to another host, and a phone is attached to the session.

    False means "not proven": behind NAT or a proxy the host sees another address than the local
    ssh has, so no match says nothing there."""
    ends = local.get(tty)
    ours = [c for c in clients if c[0] == tmux_session]
    if not ends or not ours or tmux_session in (unidentified or ()):
        return False
    matched = match_tabs(clients, local, tmux_session)
    if tty in matched:
        return False
    if len(matched) == len(ours):
        return True  # each client of the session runs in another local tab
    resolver = ssh_destination if dest_resolver is None else dest_resolver
    return (
        bool(getattr(host, "direct", False))
        and not _has_alternate_attach_route(
            host, tty=tty, tmux_session=tmux_session, tty_cmds_fn=tty_cmds_fn,
            dest_resolver=dest_resolver, row=row, dest_cache=dest_cache,
        )
        and not any((ip, port) in ends for _, ip, port, _ in ours)
        and not _tty_matches_non_direct_sibling_route(
            tty, sibling_hosts, tmux_session, row, tty_cmds_fn, resolver, dest_cache,
        )
    )


def match_tab(clients, local, tmux_session):
    """The tty of the local tab where a tmux client of this session runs, or None."""
    found = match_tabs(clients, local, tmux_session)
    return found[0] if found else None


def _local_os_user() -> str:
    try:
        import pwd
        return pwd.getpwuid(os.getuid()).pw_name
    except Exception:  # noqa: BLE001
        return os.environ.get("USER") or ""


def ssh_destination(connect: list[str]) -> tuple | None:
    """Resolved `(user, hostname, port[, proxy])` from `ssh -G` (or `tailscale ssh`), or None."""
    if not connect:
        return None
    prog = Path(connect[0]).name.lower()
    if prog == "tailscale":
        user, target = trusted.tailscale_ssh_user_and_target(connect)
        if not target:
            return None
        return (user or _local_os_user(), target, "22")
    if prog != "ssh":
        return None
    try:
        proc = subprocess.Popen(
            [connect[0], "-G", *connect[1:]],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        return None
    try:
        out_b, _ = proc.communicate(timeout=3.0)
    except subprocess.TimeoutExpired:
        _kill_and_reap(proc)
        return None
    if proc.returncode != 0:
        return None
    got = {}
    for line in out_b.decode("utf-8", "replace").splitlines():
        key, _, val = line.partition(" ")
        got.setdefault(key.lower(), val.strip())
    user = got.get("user", "").strip() or _local_os_user()
    host = got.get("hostname", "").rstrip(".").lower()
    port = got.get("port", "22").strip() or "22"
    if not host:
        return None
    pjump = got.get("proxyjump", "").strip()
    pcmd = got.get("proxycommand", "").strip()
    proxy = ""
    if pjump and pjump.lower() != "none":
        proxy = f"jump:{pjump}"
    elif pcmd and pcmd.lower() != "none":
        proxy = f"cmd:{pcmd}"
    return (user, host, port, proxy) if proxy else (user, host, port)


def _split_with_end_offsets(raw: str) -> list[tuple[str, int]]:
    buf = io.StringIO(raw)
    lex = shlex.shlex(buf, posix=True)
    lex.whitespace_split = True
    lex.commenters = ""
    out: list[tuple[str, int]] = []
    try:
        while True:
            tok = lex.get_token()
            if tok is None:
                break
            out.append((tok, buf.tell() - len(lex.pushback)))
        return out
    except ValueError:
        last_end = out[-1][1] if out else 0
        out.extend((m.group(0), last_end + m.end()) for m in re.finditer(r"\S+", raw[last_end:]))
        return out


def _ssh_flag_takes_next_arg(tok: str) -> bool:
    """True when OpenSSH short flag token `tok` (e.g. `'-p'`, `'-tp'`) consumes the next argv token."""
    if not tok.startswith("-") or tok.startswith("--") or len(tok) < 2:
        return False
    for pos in range(1, len(tok)):
        if tok[pos] in _SSH_ARG_FLAGS:
            return pos + 1 == len(tok)
    return False


_LOCAL_SSH_STARTERS = frozenset({"ssh", "autossh", "wez-ssh", "tailscale", "env", *(s.lstrip("-").lower() for s in SHELLS)})


def _parse_local_ssh_detail_full(args_str: str) -> tuple[list[str] | None, str | None, bool, str]:
    """Parse a local TTY's foreground command into `(ssh_connect_argv, explicit_tmux_target, has_tmux, rem_cmd)`."""
    raw = (args_str or "").strip()
    if not raw:
        return None, None, False, ""
    first_chunk = raw.split(None, 1)[0]
    if not first_chunk.startswith(("'", '"')) and "\\" not in first_chunk:
        b0 = Path(first_chunk).name.lstrip("-")
        if b0.lower() not in _LOCAL_SSH_STARTERS or (b0 in SHELLS and len(raw) == len(first_chunk)):
            return None, None, False, ""
    token_offsets = _split_with_end_offsets(raw)
    if not token_offsets:
        return None, None, False, ""
    words = [t for t, _ in token_offsets]
    idx = 0
    if Path(words[0]).name == "env":
        idx = 1
        while idx < len(words) and (words[idx].startswith("-") or "=" in words[idx]):
            if words[idx] == "--":
                idx += 1
                break
            idx += 1
        if idx >= len(words):
            return None, None, False, ""
    first_base = Path(words[idx]).name.lstrip("-")
    if first_base in SHELLS and idx + 1 < len(words) and not words[idx + 1].startswith("-"):
        idx += 1
        first_base = Path(words[idx]).name
    if first_base == "wez-ssh":
        ssh_args = ["ssh"]
        pos = []
        i = idx + 1
        while i < len(words):
            tok = words[i]
            if tok == "--":
                pos.extend(words[i + 1:])
                break
            if tok.startswith("-") and len(tok) > 1 and not pos:
                ssh_args.append(tok)
                if _ssh_flag_takes_next_arg(tok) and i + 1 < len(words):
                    i += 1
                    ssh_args.append(words[i])
                i += 1
                continue
            pos.append(tok)
            i += 1
        if not pos:
            return None, None, False, ""
        ssh_args.append(pos[0])
        sess = pos[1] if len(pos) >= 2 and not pos[1].startswith("-") else None
        return ssh_args, sess, True, ""
    if first_base == "tailscale" and idx + 2 < len(words) and words[idx + 1] == "ssh":
        i = idx + 2
        while i < len(words):
            tok = words[i]
            if tok == "--":
                i += 1
                break
            if tok in trusted._TS_SSH_VALUE_FLAGS:
                i += 2
                continue
            if tok.startswith("-"):
                i += 1
                continue
            break
        if i >= len(token_offsets):
            return None, None, False, ""
        rem_cmd = raw[token_offsets[i][1]:].strip()
        info = _inspect_remote_command(rem_cmd)
        return words[idx:i + 1], info[7], info[6], rem_cmd
    if first_base in ("ssh", "autossh"):
        is_auto = first_base == "autossh"
        ssh_only = ["ssh"]
        dest_found = False
        rem_start_idx = None
        i = idx + 1
        while i < len(token_offsets):
            tok, _ = token_offsets[i]
            if is_auto and tok == "-M" and i + 1 < len(token_offsets):
                i += 2
                continue
            if is_auto and tok == "-f":
                i += 1
                continue
            if tok == "--":
                i += 1
                if not dest_found and i < len(token_offsets):
                    ssh_only.extend(["--", token_offsets[i][0]])
                    dest_found = True
                    i += 1
                if i < len(token_offsets):
                    rem_start_idx = i
                break
            if tok.startswith("-") and len(tok) > 1:
                ssh_only.append(tok)
                if _ssh_flag_takes_next_arg(tok) and i + 1 < len(token_offsets):
                    i += 1
                    ssh_only.append(token_offsets[i][0])
                i += 1
                continue
            if not dest_found:
                ssh_only.append(tok)
                dest_found = True
                i += 1
                continue
            rem_start_idx = i
            break
        if not dest_found:
            return None, None, False, ""
        rem_cmd = raw[token_offsets[rem_start_idx - 1][1]:].strip() if rem_start_idx is not None else ""
        info = _inspect_remote_command(rem_cmd)
        return ssh_only, info[7], info[6], rem_cmd
    return None, None, False, ""


def _parse_local_ssh_detail(args_str: str) -> tuple[list[str] | None, str | None, bool]:
    ssh_only, target_tok, has_tmux, _ = _parse_local_ssh_detail_full(args_str)
    if target_tok and not target_tok.startswith("%"):
        target_tok = target_tok.removeprefix("=") or None
    return ssh_only, target_tok, has_tmux


def parse_local_ssh_command(args_str: str) -> tuple[list[str] | None, str | None]:
    """Parse a local TTY's foreground command (`ssh ...`, `wez-ssh ...`, `autossh ...`) into
    `(ssh_connect_argv, explicit_tmux_target_or_None)`."""
    ssh_argv, target_tok, _ = _parse_local_ssh_detail(args_str)
    return ssh_argv, target_tok


def _is_direct_ssh_session_cmd(args_str: str) -> bool:
    """True when `args_str` is a direct `ssh` or `tailscale ssh` client session (not a `wez-ssh` /
    `autossh` reconnect wrapper, and not a `-W`/`-N`/`-O` forwarding helper)."""
    raw = (args_str or "").strip()
    if not raw:
        return False
    token_offsets = _split_with_end_offsets(raw)
    if not token_offsets:
        return False
    words = [t for t, _ in token_offsets]
    idx = 0
    if Path(words[0]).name == "env":
        idx = 1
        while idx < len(words) and (words[idx].startswith("-") or "=" in words[idx]):
            if words[idx] == "--":
                idx += 1
                break
            idx += 1
        if idx >= len(words):
            return False
    first_base = Path(words[idx]).name.lstrip("-")
    if first_base in SHELLS and idx + 1 < len(words) and not words[idx + 1].startswith("-"):
        idx += 1
        first_base = Path(words[idx]).name
    if first_base == "tailscale":
        return idx + 1 < len(words) and words[idx + 1] == "ssh"
    if first_base != "ssh":
        return False
    ssh_argv, _, _, rem_cmd = _parse_local_ssh_detail_full(raw)
    return bool(ssh_argv) and not _ssh_is_non_session_helper(ssh_argv, rem_cmd)


def local_tty_commands(ttys: set[str]) -> dict[str, list[str]]:
    """Map `{tty: [foreground_args, ...]}` for the given `/dev/ttys*` paths (one `ps` call),
    omitting helper child processes (e.g. `ProxyJump` / `ProxyCommand` `ssh`) spawned by a
    direct `ssh` / `tailscale ssh` ancestor on the same TTY while keeping the real `ssh` child
    of `wez-ssh` / `autossh` reconnect wrappers."""
    shorts = {t.removeprefix("/dev/"): t for t in ttys if isinstance(t, str) and t.startswith("/dev/")}
    if not shorts:
        return {}
    try:
        out = subprocess.run(["ps", "-axo", "pid=,ppid=,tty=,stat=,args="], check=False, capture_output=True,
                             text=True, timeout=3).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    procs_by_tty: dict[str, dict[int, tuple[int, bool, str]]] = {}
    order_by_tty: dict[str, list[int]] = {}
    for line in out.splitlines():
        parts = line.strip().split(None, 4)
        if len(parts) < 5 or not parts[0].isdigit() or not parts[1].isdigit():
            continue
        pid, ppid, short_tty, stat_s, args_s = int(parts[0]), int(parts[1]), parts[2], parts[3], parts[4]
        if short_tty not in shorts or "Z" in stat_s:
            continue
        full_tty = shorts[short_tty]
        procs_by_tty.setdefault(full_tty, {})[pid] = (ppid, "+" in stat_s, args_s)
        order_by_tty.setdefault(full_tty, []).append(pid)

    result: dict[str, list[str]] = {}
    for full_tty, pids in order_by_tty.items():
        proc_map = procs_by_tty[full_tty]
        direct_ssh_pids = {
            pid for pid, (_, _, args_s) in proc_map.items()
            if _is_direct_ssh_session_cmd(args_s)
        }

        def has_direct_ssh_ancestor(pid: int) -> bool:
            cur = proc_map[pid][0]
            seen_anc: set[int] = {pid}
            while cur in proc_map and cur not in seen_anc:
                if cur in direct_ssh_pids:
                    return True
                seen_anc.add(cur)
                cur = proc_map[cur][0]
            return False

        fg_cmds = [proc_map[p][2] for p in pids if proc_map[p][1] and not has_direct_ssh_ancestor(p)]
        if fg_cmds:
            result[full_tty] = fg_cmds
        else:
            bg_cmds = [proc_map[p][2] for p in pids if not has_direct_ssh_ancestor(p)]
            if bg_cmds:
                result[full_tty] = bg_cmds
    return result


# Minimal SSH, WSL, and tmux command matching (opaque/container wrappers are treated conservatively).
_NESTED_TRANSPORTS = frozenset({"ssh", "autossh", "mosh", "mosh-client", "wez-ssh"})
_CONTAINER_CMDS = frozenset({"docker", "podman", "nerdctl", "kubectl", "lxc", "incus", "machinectl"})
_OPAQUE_USER_CMDS = frozenset({"su", "runuser", "doas", "systemd-run"})
_SHELL_PUNCT_CHARS = frozenset(";&|()")
_SHELL_CMD_KEYWORDS = frozenset({"if", "then", "elif", "else", "do", "while", "until", "!", "fi", "done"})
_SUDO_SHORT_VAL_CHARS = frozenset("CDghpRrTtUu")
_SUDO_LONG_VAL_FLAGS = frozenset({
    "--user", "--group", "--close-from", "--chdir", "--host", "--prompt",
    "--chroot", "--role", "--type", "--command-timeout", "--other-user",
})
_WIN_DRIVE_PATH_RE = re.compile(r"(?<![/\w])([A-Za-z]):\\([^\s'\";&|()]+)")
_SHELL_VAR_RE = re.compile(r"^\$(?:SHELL|\{SHELL(?::?[-=?+][^}]*)?\})$", re.IGNORECASE)
_ESC_SEMI_RE = re.compile(r"(?<!\\)\\;")
_ESC_SEMI_TOK = "__AH_ESC_SEMI__"
_TMUX_GLOBAL_VAL_CHARS = frozenset("cfLST")
_TMUX_ATTACH_VAL_CHARS = frozenset("cft")
_TMUX_NEW_VAL_CHARS = frozenset("cefFnstxy")
_DEFAULT_TMUX_SOCKET = ("L", "default")
_UNEXPANDED_SHELL_RE = re.compile(r"[\$`*?\[\]]|^~(?:/|$)")
_DEFAULT_SOCKET_PATH_RE = re.compile(r"(?:/private)?/tmp/tmux-(\d+)/default")


def _split_shell_tokens(cmd: str) -> list[str]:
    norm = _WIN_DRIVE_PATH_RE.sub(lambda m: f"{m.group(1)}:/" + m.group(2).replace("\\", "/"), cmd)
    norm = _ESC_SEMI_RE.sub(f" {_ESC_SEMI_TOK} ", norm)
    try:
        lex = shlex.shlex(norm, posix=True, punctuation_chars=";&|()")
        lex.whitespace_split = True
        lex.commenters = ""
        return list(lex)
    except ValueError:
        return [t.strip("'\"") for t in norm.split()]


def _cmd_basename(tok: str) -> str:
    cleaned = tok.lstrip("(")
    part = re.split(r"[/\\]", cleaned)[-1].lstrip("-").lower()
    if len(part) > 7 and part[1] == ":":
        if part.endswith(("system32wsl.exe", "system32wsl")):
            return "wsl.exe"
        if part.endswith(("opensshssh.exe", "opensshssh")):
            return "ssh.exe"
        if part.endswith(("system32cmd.exe", "system32cmd")):
            return "cmd.exe"
    return part


def _parse_ssh_argv_fields(ssh_argv: list[str] | None) -> tuple[str, str, str, str] | None:
    """Extract normalized `(explicit_user, host, port, proxy)` from `ssh_argv` without spawning `ssh -G`."""
    if not ssh_argv:
        return None
    prog = Path(ssh_argv[0]).name.lower()
    if prog == "tailscale":
        user, target = trusted.tailscale_ssh_user_and_target(ssh_argv)
        host = (target or "").rstrip(".").lower()
        return ((user or "").strip(), host, "22", "") if host else None
    if prog != "ssh":
        return None
    explicit_user = ""
    port = "22"
    pjump = ""
    pcmd = ""
    raw_host = ""
    i = 1
    while i < len(ssh_argv):
        tok = ssh_argv[i]
        if tok == "--":
            i += 1
            if not raw_host and i < len(ssh_argv):
                raw_host = ssh_argv[i]
            break
        if tok.startswith("-") and len(tok) > 1:
            takes_next = False
            for pos in range(1, len(tok)):
                ch = tok[pos]
                if ch not in _SSH_ARG_FLAGS:
                    continue
                if pos + 1 < len(tok):
                    val = tok[pos + 1:]
                elif i + 1 < len(ssh_argv):
                    val = ssh_argv[i + 1]
                    takes_next = True
                else:
                    val = ""
                sval = val.strip()
                if ch == "p" and sval:
                    port = sval
                elif ch == "l" and sval:
                    explicit_user = sval
                elif ch == "J" and sval:
                    pjump = sval
                elif ch == "o" and sval:
                    opt_key = _parse_ssh_opt_key(sval)
                    parts = re.split(r"[\s=]+", sval, maxsplit=1)
                    oval = parts[1].strip() if len(parts) == 2 else ""
                    if opt_key == "port" and oval:
                        port = oval
                    elif opt_key == "user" and oval and not explicit_user:
                        explicit_user = oval
                    elif opt_key == "proxyjump" and oval and not pjump:
                        pjump = oval
                    elif opt_key == "proxycommand" and oval and not pcmd:
                        pcmd = oval
                break
            i += 2 if takes_next else 1
            continue
        if not raw_host:
            raw_host = tok
            i += 1
            continue
        break
    if not raw_host:
        return None
    if raw_host.lower().startswith("ssh://"):
        authority = raw_host[6:].split("/", 1)[0]
        if "@" in authority:
            uri_user, _, authority = authority.rpartition("@")
            if uri_user.strip() and not explicit_user:
                explicit_user = uri_user.strip()
        if authority.startswith("["):
            host_part, _, rest = authority[1:].partition("]")
            raw_host = host_part
            if rest.startswith(":") and rest[1:].strip():
                port = rest[1:].strip()
        elif ":" in authority:
            raw_host, _, uri_port = authority.partition(":")
            if uri_port.strip():
                port = uri_port.strip()
        else:
            raw_host = authority
    elif "@" in raw_host:
        inline_user, _, raw_host = raw_host.rpartition("@")
        if inline_user.strip() and not explicit_user:
            explicit_user = inline_user.strip()
    host = raw_host.strip("[]").rstrip(".").lower()
    if not host:
        return None
    proxy = ""
    if pjump and pjump.lower() != "none":
        proxy = f"jump:{pjump}"
    elif pcmd and pcmd.lower() != "none":
        proxy = f"cmd:{pcmd}"
    return (explicit_user, host, port, proxy)


def _ssh_argv_target_endpoint(ssh_argv: list[str] | None) -> tuple | None:
    parsed = _parse_ssh_argv_fields(ssh_argv)
    if not parsed:
        return None
    _, host, port, proxy = parsed
    return (host, port, proxy) if proxy else (host, port)


def _ssh_argv_explicit_user(ssh_argv: list[str] | None) -> str:
    parsed = _parse_ssh_argv_fields(ssh_argv)
    return parsed[0] if parsed else ""


def _ssh_is_non_session_helper(ssh_argv: list[str] | None, rem_cmd: str = "") -> bool:
    """True when `ssh_argv` is a forwarding/control helper (`-W`, `-N`, `-O`, or `nc`/`socat` proxy)."""
    if not ssh_argv:
        return False
    if Path(ssh_argv[0]).name.lower() == "ssh":
        i = 1
        saw_dest = False
        while i < len(ssh_argv):
            tok = ssh_argv[i]
            if tok == "--":
                break
            if tok.startswith("-") and len(tok) > 1:
                takes_next = False
                for pos in range(1, len(tok)):
                    ch = tok[pos]
                    if ch in ("W", "N", "O"):
                        return True
                    if ch in _SSH_ARG_FLAGS:
                        if pos + 1 == len(tok):
                            takes_next = True
                        break
                i += 2 if takes_next else 1
                continue
            if not saw_dest:
                saw_dest = True
                i += 1
                continue
            break
    if rem_cmd:
        toks = _split_shell_tokens(rem_cmd)
        if toks and _cmd_basename(toks[0]).removesuffix(".exe") in ("nc", "ncat", "netcat", "socat", "connect", "corkscrew"):
            return True
    return False


def _is_punct_tok(tok: str) -> bool:
    return bool(tok) and set(tok) <= _SHELL_PUNCT_CHARS


def _norm_tmux_target(cand: str | None) -> str | None:
    if not cand:
        return None
    val = cand.strip()
    if not val:
        return None
    if ":" in val and not val.startswith("%"):
        val = val.split(":", 1)[0]
    if not val.startswith("%"):
        val = val.removeprefix("=")
    return val or None


def _parse_tmux_invocation(toks: list[str], start: int) -> tuple[str | None, tuple[str, str], bool, int, bool]:
    """Parse `tmux [global-opts] [subcmd [opts] [\\; subcmd ...]]` starting at `toks[start]`.
    Returns `(normalized_target, socket_tuple, can_own_attached_client, next_index, is_exact_target)`."""
    i = start + 1
    sock: tuple[str, str] = _DEFAULT_TMUX_SOCKET
    while i < len(toks):
        t = toks[i]
        if _is_punct_tok(t) or t == _ESC_SEMI_TOK:
            return None, sock, True, (i + 1 if t == _ESC_SEMI_TOK else i), False
        if t == "--":
            i += 1
            break
        if t.startswith("-") and not t.startswith("--") and len(t) > 1:
            consumed_next = False
            for pos in range(1, len(t)):
                ch = t[pos]
                if ch not in _TMUX_GLOBAL_VAL_CHARS:
                    continue
                if pos + 1 < len(t):
                    val = t[pos + 1:]
                elif i + 1 < len(toks) and not _is_punct_tok(toks[i + 1]) and toks[i + 1] != _ESC_SEMI_TOK:
                    val = toks[i + 1]
                    consumed_next = True
                else:
                    val = ""
                if ch == "L":
                    sock = ("L", val)
                elif ch == "S":
                    sock = ("S", val)
                break
            i += 2 if consumed_next else 1
            continue
        if t.startswith("-"):
            i += 1
            continue
        break
    if i >= len(toks) or _is_punct_tok(toks[i]):
        return None, sock, True, i, False

    is_client = False
    chosen_target: str | None = None
    chosen_exact = False
    while i < len(toks) and not _is_punct_tok(toks[i]):
        if toks[i] == _ESC_SEMI_TOK:
            i += 1
            continue
        sub = toks[i]
        i += 1
        is_attach = bool(sub) and "attach-session".startswith(sub)
        is_new = sub == "new" or (len(sub) >= 5 and "new-session".startswith(sub))
        sub_val_chars = _TMUX_NEW_VAL_CHARS if is_new else _TMUX_ATTACH_VAL_CHARS
        s_target = None
        t_target = None
        has_d = False
        has_A = False
        opts_done = False
        while i < len(toks) and not _is_punct_tok(toks[i]) and toks[i] != _ESC_SEMI_TOK:
            t = toks[i]
            if not opts_done and (is_attach or is_new):
                if t == "--":
                    opts_done = True
                    i += 1
                    continue
                if t.startswith("-") and not t.startswith("--") and len(t) > 1:
                    consumed_next = False
                    for pos in range(1, len(t)):
                        ch = t[pos]
                        if is_new and ch == "d":
                            has_d = True
                        elif is_new and ch == "A":
                            has_A = True
                        if ch not in sub_val_chars:
                            continue
                        if pos + 1 < len(t):
                            val = t[pos + 1:]
                        elif i + 1 < len(toks) and not _is_punct_tok(toks[i + 1]) and toks[i + 1] != _ESC_SEMI_TOK:
                            val = toks[i + 1]
                            consumed_next = True
                        else:
                            val = None
                        if val is not None:
                            if ch == "s" and is_new:
                                s_target = val
                            elif ch == "t" and t_target is None:
                                t_target = val
                        break
                    i += 2 if consumed_next else 1
                    continue
                if not t.startswith("-") or t == "-":
                    opts_done = True
            i += 1
        if is_attach or (is_new and not (has_d and not has_A)):
            is_client = True
            cand = s_target if is_new else t_target
            if chosen_target is None and cand is not None:
                s_cand = cand.strip()
                if is_new:
                    norm_s = s_cand if _UNEXPANDED_SHELL_RE.search(s_cand) else re.sub(r"[.:]", "_", s_cand)
                    chosen_target = norm_s or None
                    chosen_exact = bool(chosen_target)
                else:
                    chosen_target = s_cand
                    chosen_exact = bool(not s_cand.startswith("%") and s_cand.startswith("="))
        if i < len(toks) and toks[i] == _ESC_SEMI_TOK:
            i += 1
            continue
        break
    final_target = chosen_target if chosen_exact and chosen_target and not chosen_target.startswith("=") else _norm_tmux_target(chosen_target)
    return final_target, sock, is_client, i, chosen_exact


class _CmdBranch(NamedTuple):
    kind: str  # "tmux" | "nested" | "container" | "opaque" | "cmd"
    is_fallback: bool
    uses_wsl: bool
    wsl_distro: str
    user: str
    tmux_socket: tuple[str, str] | None
    tmux_target: str | None
    tmux_exact: bool = False


def _inspect_remote_branches(rem_cmd: str) -> list[_CmdBranch]:
    """Minimal command-position inspector for SSH, POSIX shell / `cmd.exe`, `wsl.exe`, and `tmux`."""
    raw = (rem_cmd or "").strip()
    if not raw:
        return []
    branches: list[_CmdBranch] = []
    seen: set[tuple[str, str | None, str, bool, bool]] = set()

    def walk(
        cmd_str: str,
        inherited_user: str | None,
        inherited_distro: str,
        inherited_wsl: bool,
        inherited_fallback: bool,
        depth: int = 0,
    ) -> bool:
        cur = (cmd_str or "").strip()
        state_key = (cur, inherited_user, inherited_distro, inherited_wsl, inherited_fallback)
        if not cur or depth > 6 or state_key in seen:
            return False
        seen.add(state_key)
        toks = _split_shell_tokens(cur)
        if len(toks) == 1 and toks[0] != cur:
            return walk(toks[0], inherited_user, inherited_distro, inherited_wsl, inherited_fallback, depth + 1)

        at_cmd = True
        seg_user: str | None = inherited_user
        seg_distro: str = inherited_distro
        seg_wsl: bool = inherited_wsl
        cur_base_fallback: bool = inherited_fallback
        seg_is_fallback: bool = inherited_fallback
        group_stack: list[tuple[bool, bool]] = []
        seg_touched = False
        seg_emitted = False
        had_client_in_scope = False

        def flush_segment() -> None:
            nonlocal seg_touched, seg_emitted
            if seg_touched and not seg_emitted:
                branches.append(_CmdBranch("cmd", seg_is_fallback, seg_wsl, seg_distro, seg_user or "", None, None))
            seg_touched = False
            seg_emitted = False

        i = 0
        while i < len(toks):
            tok = toks[i]
            if _is_punct_tok(tok):
                flush_segment()
                at_cmd = True
                seg_user = inherited_user
                seg_distro = inherited_distro
                seg_wsl = inherited_wsl
                idx_p = 0
                while idx_p < len(tok):
                    if tok.startswith("||", idx_p):
                        if had_client_in_scope:
                            seg_is_fallback = True
                        idx_p += 2
                    elif tok.startswith("&&", idx_p):
                        seg_is_fallback = cur_base_fallback
                        idx_p += 2
                    elif tok[idx_p] == "(":
                        group_stack.append((cur_base_fallback, had_client_in_scope))
                        cur_base_fallback = seg_is_fallback
                        had_client_in_scope = False
                        idx_p += 1
                    elif tok[idx_p] == ")":
                        if group_stack:
                            prev_base, prev_had = group_stack.pop()
                            had_client_in_scope = prev_had or had_client_in_scope
                            cur_base_fallback = prev_base
                        seg_is_fallback = cur_base_fallback
                        idx_p += 1
                    else:
                        seg_is_fallback = cur_base_fallback
                        idx_p += 1
                i += 1
                continue
            if tok == _ESC_SEMI_TOK:
                i += 1
                continue
            if not at_cmd:
                if tok.endswith(";"):
                    flush_segment()
                    at_cmd = True
                    seg_user = inherited_user
                    seg_distro = inherited_distro
                    seg_wsl = inherited_wsl
                    seg_is_fallback = cur_base_fallback
                i += 1
                continue
            if tok == "{":
                group_stack.append((cur_base_fallback, had_client_in_scope))
                cur_base_fallback = seg_is_fallback
                had_client_in_scope = False
                i += 1
                continue
            if tok == "}":
                flush_segment()
                if group_stack:
                    prev_base, prev_had = group_stack.pop()
                    had_client_in_scope = prev_had or had_client_in_scope
                    cur_base_fallback = prev_base
                seg_is_fallback = cur_base_fallback
                i += 1
                continue
            if tok in _SHELL_CMD_KEYWORDS or ("=" in tok and not tok.startswith("-")):
                i += 1
                continue
            is_shell_var = bool(_SHELL_VAR_RE.fullmatch(tok.lstrip("(")))
            base = "sh" if is_shell_var else _cmd_basename(tok)
            if base == "sudo":
                target_u: str | None = None
                non_exec = False
                i += 1
                while i < len(toks) and not _is_punct_tok(toks[i]):
                    st = toks[i]
                    if st == "--":
                        i += 1
                        break
                    if st.startswith("--"):
                        low_st = st.lower()
                        if "=" in st:
                            k_st, v_st = st.split("=", 1)
                            if k_st.lower() == "--user" and v_st.strip():
                                target_u = v_st.strip()
                            i += 1
                            continue
                        if low_st in ("--list", "--version", "--remove-timestamp", "--reset-timestamp", "--validate"):
                            non_exec = True
                            i += 1
                            continue
                        if low_st in _SUDO_LONG_VAL_FLAGS:
                            if low_st == "--user" and i + 1 < len(toks) and not _is_punct_tok(toks[i + 1]):
                                target_u = toks[i + 1].strip()
                            i += 2
                            continue
                        i += 1
                        continue
                    if st.startswith("-") and len(st) > 1:
                        consumed_next = False
                        for pos in range(1, len(st)):
                            ch = st[pos]
                            if ch in ("l", "V", "K", "v"):
                                non_exec = True
                            if ch in _SUDO_SHORT_VAL_CHARS:
                                if pos + 1 < len(st):
                                    val = st[pos + 1:]
                                elif i + 1 < len(toks) and not _is_punct_tok(toks[i + 1]):
                                    val = toks[i + 1]
                                    consumed_next = True
                                else:
                                    val = ""
                                if ch == "u" and val.strip():
                                    target_u = val.strip()
                                break
                        i += 2 if consumed_next else 1
                        continue
                    if "=" in st and not st.startswith("-"):
                        i += 1
                        continue
                    break
                if not non_exec:
                    seg_user = target_u or "root"
                    seg_touched = True
                at_cmd = True
                continue
            if base == "env":
                i += 1
                while i < len(toks) and not _is_punct_tok(toks[i]):
                    et = toks[i]
                    if et == "--":
                        i += 1
                        break
                    if et in ("-u", "--unset", "-C", "--chdir", "-S", "--split-string"):
                        i += 2
                        continue
                    if et.startswith("-") or "=" in et:
                        i += 1
                        continue
                    break
                at_cmd = True
                continue
            if base in ("exec", "command", "nohup", "nice"):
                i += 1
                while i < len(toks) and not _is_punct_tok(toks[i]) and toks[i].startswith("-"):
                    opt_t = toks[i]
                    if opt_t == "--":
                        i += 1
                        break
                    if (base == "exec" and opt_t == "-a") or (base == "nice" and opt_t in ("-n", "--adjustment")):
                        i += 2
                        continue
                    i += 1
                at_cmd = True
                continue
            if base in ("wsl", "wsl.exe"):
                seg_wsl = True
                seg_touched = True
                i += 1
                while i < len(toks) and not _is_punct_tok(toks[i]):
                    wt = toks[i]
                    if wt in ("--", "-e", "--exec"):
                        i += 1
                        break
                    if wt in ("-d", "--distribution"):
                        if i + 1 < len(toks) and toks[i + 1] and not toks[i + 1].startswith("-"):
                            seg_distro = toks[i + 1].lower()
                        i += 2
                        continue
                    if wt.lower().startswith("--distribution="):
                        val = wt.split("=", 1)[1].strip()
                        if val and not val.startswith("-"):
                            seg_distro = val.lower()
                        i += 1
                        continue
                    if wt in ("-u", "--user"):
                        if i + 1 < len(toks) and toks[i + 1] and not toks[i + 1].startswith("-"):
                            seg_user = toks[i + 1]
                        i += 2
                        continue
                    if wt.lower().startswith("--user="):
                        val = wt.split("=", 1)[1].strip()
                        if val and not val.startswith("-"):
                            seg_user = val
                        i += 1
                        continue
                    if wt in ("--cd", "--shell-type"):
                        i += 2
                        continue
                    if wt.lower().startswith(("--cd=", "--shell-type=")) or wt == "~" or wt.startswith("-"):
                        i += 1
                        continue
                    break
                at_cmd = True
                continue
            stem = base.removesuffix(".exe")
            if stem in _CONTAINER_CMDS or stem in _OPAQUE_USER_CMDS:
                b_kind = "container" if stem in _CONTAINER_CMDS else "opaque"
                branches.append(_CmdBranch(b_kind, seg_is_fallback, seg_wsl, seg_distro, "", None, None))
                seg_emitted = True
                i += 1
                while i < len(toks) and not _is_punct_tok(toks[i]):
                    i += 1
                at_cmd = False
                continue
            seg_touched = True
            if stem == "cmd":
                j = i + 1
                found_c = False
                inline_payload = ""
                while j < len(toks) and not _is_punct_tok(toks[j]):
                    opt = toks[j]
                    low = opt.lower()
                    if low in ("/c", "/k", "-c", "-k"):
                        found_c = True
                        j += 1
                        break
                    if low.startswith(("/c", "/k")) and len(opt) > 2 and low[2] not in (":", "/"):
                        found_c = True
                        inline_payload = opt[2:]
                        j += 1
                        break
                    if opt.startswith(("/", "-")):
                        j += 1
                        continue
                    break
                if found_c:
                    if inline_payload:
                        before_len = len(branches)
                        if walk(inline_payload, seg_user, seg_distro, seg_wsl, seg_is_fallback, depth + 1):
                            had_client_in_scope = True
                        if len(branches) > before_len:
                            seg_emitted = True
                        i, at_cmd = j, False
                        continue
                    if j < len(toks):
                        if j + 1 == len(toks) or any(c.isspace() or c in _SHELL_PUNCT_CHARS for c in toks[j]):
                            before_len = len(branches)
                            if walk(toks[j], seg_user, seg_distro, seg_wsl, seg_is_fallback, depth + 1):
                                had_client_in_scope = True
                            if len(branches) > before_len:
                                seg_emitted = True
                            i, at_cmd = j + 1, False
                            continue
                        i, at_cmd = j, True
                        continue
                i, at_cmd = j, False
                continue
            if stem in SHELLS:
                j = i + 1
                found_c = False
                sh_payload: str | None = None
                while j < len(toks) and not _is_punct_tok(toks[j]):
                    opt = toks[j]
                    if opt == "--":
                        j += 1
                        break
                    if opt.startswith("--"):
                        low_opt = opt.lower()
                        if low_opt in ("--rcfile", "--init-file") and j + 1 < len(toks) and not _is_punct_tok(toks[j + 1]):
                            j += 2
                            continue
                        if low_opt == "--command" and j + 1 < len(toks) and not _is_punct_tok(toks[j + 1]):
                            found_c = True
                            j += 1
                            break
                        if low_opt.startswith("--command="):
                            sh_payload = opt.split("=", 1)[1]
                            j += 1
                            found_c = False
                            break
                        j += 1
                        continue
                    if (opt.startswith("-") or opt.startswith("+")) and len(opt) > 1:
                        takes_val = False
                        for pos in range(1, len(opt)):
                            ch = opt[pos]
                            if ch == "c" and opt.startswith("-"):
                                found_c = True
                            elif ch in ("o", "O"):
                                if pos + 1 == len(opt):
                                    takes_val = True
                                break
                        j += 2 if (takes_val and j + 1 < len(toks) and not _is_punct_tok(toks[j + 1])) else 1
                        continue
                    break
                if sh_payload is None and found_c and j < len(toks) and not _is_punct_tok(toks[j]):
                    sh_payload = toks[j]
                    j += 1
                if sh_payload is not None:
                    before_len = len(branches)
                    if walk(sh_payload, seg_user, seg_distro, seg_wsl, seg_is_fallback, depth + 1):
                        had_client_in_scope = True
                    if len(branches) > before_len:
                        seg_emitted = True
                i, at_cmd = j, False
                continue
            if stem == "tmux":
                cand_t, cand_sock, is_client, next_i, cand_exact = _parse_tmux_invocation(toks, i)
                if is_client:
                    branches.append(
                        _CmdBranch("tmux", seg_is_fallback, seg_wsl, seg_distro, seg_user or "", cand_sock, cand_t, cand_exact)
                    )
                    had_client_in_scope = True
                    seg_emitted = True
                i, at_cmd = next_i, False
                continue
            if stem in _NESTED_TRANSPORTS or (stem == "tailscale" and i + 1 < len(toks) and toks[i + 1].lower() == "ssh"):
                seg_end = i + 1
                while seg_end < len(toks) and not _is_punct_tok(toks[seg_end]):
                    seg_end += 1
                if stem == "ssh" and _ssh_is_non_session_helper(["ssh", *toks[i + 1:seg_end]]):
                    i, at_cmd = seg_end, False
                    continue
                branches.append(_CmdBranch("nested", seg_is_fallback, seg_wsl, seg_distro, seg_user or "", None, None))
                had_client_in_scope = True
                seg_emitted = True
                i, at_cmd = seg_end, False
                continue
            i += 1
            at_cmd = False
        flush_segment()
        return had_client_in_scope

    walk(raw, None, "", False, False, 0)
    return branches


def _inspect_remote_command(
    rem_cmd: str,
) -> tuple[bool, bool, bool, bool, set[str], set[str], bool, str | None, bool, set[tuple[str, str]]]:
    """Inspect a remote SSH command string over active (non-`||`-fallback) execution branches.
    Returns `(has_nested, has_container, has_opaque, uses_wsl, wsl_distros, effective_users,
    has_tmux, tmux_target, tmux_exact, tmux_sockets)`."""
    branches = _inspect_remote_branches(rem_cmd)
    if not branches:
        return False, False, False, False, set(), set(), False, None, False, set()
    prim = [b for b in branches if not b.is_fallback]
    has_nested = any(b.kind == "nested" for b in prim)
    has_container = any(b.kind == "container" for b in prim)
    has_opaque = any(b.kind == "opaque" for b in prim)
    uses_wsl = any(b.uses_wsl for b in prim)
    tmux_prim = [b for b in prim if b.kind == "tmux"]
    eval_b = tmux_prim if tmux_prim else (prim[-1:] if prim else [])
    wsl_distros = {b.wsl_distro for b in eval_b if b.wsl_distro}
    effective_users = {b.user for b in eval_b if b.user}
    tmux_sockets = {b.tmux_socket for b in tmux_prim if b.tmux_socket is not None}
    valid_tmux = [
        b for b in tmux_prim
        if (
            b.tmux_socket == _DEFAULT_TMUX_SOCKET
            or (b.tmux_socket is not None and b.tmux_socket[0] == "S" and b.tmux_socket[1])
            or (b.tmux_socket is not None and bool(_UNEXPANDED_SHELL_RE.search(b.tmux_socket[1])))
        )
    ]
    first_tb = next((b for b in valid_tmux if b.tmux_target is not None), None)
    return (
        has_nested,
        has_container,
        has_opaque,
        uses_wsl,
        wsl_distros,
        effective_users,
        bool(valid_tmux),
        first_tb.tmux_target if first_tb else None,
        first_tb.tmux_exact if first_tb else False,
        tmux_sockets,
    )


def _has_nested_remote_transport(rem_cmd: str) -> bool:
    """True when `rem_cmd` invokes an interactive nested remote transport (`ssh`, `mosh`, `tailscale ssh`, ...)."""
    return _inspect_remote_command(rem_cmd)[0]


def _expanded_attach_commands(host, row: dict | None = None) -> list[str]:
    probes = (
        [row]
        if isinstance(row, dict) and row.get("pane")
        else [
            {"pane": "%1", "window": "1", "tmux_session": "__ah_probe_a__"},
            {"pane": "%2", "window": "2", "tmux_session": "__ah_probe_b__"},
        ]
    )
    fn = getattr(host, "attach_command", None)
    out: list[str] = []
    if callable(fn):
        for p in probes:
            cmd = fn(p)
            if isinstance(cmd, str) and cmd.strip():
                out.append(cmd)
        return out
    raw_attach = getattr(host, "attach", None)
    if not isinstance(raw_attach, str) or not raw_attach.strip():
        return []
    hname = str(getattr(host, "name", "") or "")
    for p in probes:
        try:
            out.append(
                raw_attach.format(
                    host=hname,
                    pane=p["pane"],
                    window=str(p.get("window", "0")),
                    session=shlex.quote(str(p.get("tmux_session", ""))),
                )
            )
        except (KeyError, IndexError, ValueError):
            pass
    return out


def _host_rem_snippets(host, row: dict | None = None) -> list[str]:
    out: list[str] = []
    raw_connect = shlex.join(getattr(host, "user_connect", ()) or ())
    if raw_connect.strip():
        c_argv, _, _, c_rem = _parse_local_ssh_detail_full(raw_connect)
        out.append(c_rem if c_argv else raw_connect)
    for att_cmd in _expanded_attach_commands(host, row=row):
        a_argv, _, _, a_rem = _parse_local_ssh_detail_full(att_cmd)
        out.append(a_rem if a_argv else att_cmd)
    return out


def _host_uses_container_wrapper(host, row: dict | None = None) -> bool:
    return any(_inspect_remote_command(rem)[1] for rem in _host_rem_snippets(host, row=row) if rem)


def _host_uses_opaque_wrapper(host, row: dict | None = None) -> bool:
    return any(_inspect_remote_command(rem)[2] for rem in _host_rem_snippets(host, row=row) if rem)


def _connect_uses_nested_transport(host) -> bool:
    raw_connect = shlex.join(getattr(host, "user_connect", ()) or ())
    if not raw_connect.strip():
        return False
    _, _, _, rem = _parse_local_ssh_detail_full(raw_connect)
    return bool(rem and _has_nested_remote_transport(rem))


def _host_uses_nested_transport(host) -> bool:
    for raw_cmd in [shlex.join(getattr(host, "user_connect", ()) or ()), *_expanded_attach_commands(host)]:
        if not isinstance(raw_cmd, str) or not raw_cmd.strip():
            continue
        _, _, _, rem = _parse_local_ssh_detail_full(raw_cmd)
        if rem and _has_nested_remote_transport(rem):
            return True
    return False


def _host_requires_nested_transport(host) -> bool:
    raw_cmds = [c for c in [shlex.join(getattr(host, "user_connect", ()) or ()), *_expanded_attach_commands(host)] if isinstance(c, str) and c.strip()]
    if not raw_cmds:
        return False
    for raw_cmd in raw_cmds:
        c_argv, _, _, rem = _parse_local_ssh_detail_full(raw_cmd)
        if not c_argv or not rem or not _has_nested_remote_transport(rem):
            return False
    return True


def _expected_wsl_distro(host, row: dict | None = None) -> str:
    expected = (getattr(host, "wsl", None) or "").strip().lower()
    if expected:
        return expected
    with getattr(host, "lock", None) or contextlib.nullcontext():
        scanned_distro = (getattr(host, "scanned_wsl_distro", "") or "").strip().lower()
    if scanned_distro:
        return scanned_distro
    raw_connect = shlex.join(getattr(host, "user_connect", ()) or ())
    if raw_connect.strip():
        _, _, _, rem = _parse_local_ssh_detail_full(raw_connect)
        distros = _inspect_remote_command(rem or raw_connect)[4]
        clean = {d for d in distros if "{" not in d and "}" not in d}
        if len(clean) == 1:
            return next(iter(clean))
    att_cmds = _expanded_attach_commands(host, row=row)
    if att_cmds:
        per_probe: list[str] = []
        for cmd in att_cmds:
            _, _, _, rem = _parse_local_ssh_detail_full(cmd)
            distros = _inspect_remote_command(rem or cmd)[4]
            clean = {d for d in distros if "{" not in d and "}" not in d}
            if len(clean) != 1:
                return ""
            per_probe.append(next(iter(clean)))
        if len(set(per_probe)) == 1 and per_probe[0] not in ("__ah_probe_a__", "__ah_probe_b__"):
            return per_probe[0]
    return ""


def _expected_wsl_user(host, row: dict | None = None) -> str:
    with getattr(host, "lock", None) or contextlib.nullcontext():
        scanned_user = (getattr(host, "tmux_user", "") or "").strip()
    if scanned_user:
        return scanned_user
    raw_connect = shlex.join(getattr(host, "user_connect", ()) or ())
    if raw_connect.strip():
        _, _, _, rem = _parse_local_ssh_detail_full(raw_connect)
        users = _inspect_remote_command(rem or raw_connect)[5]
        clean = {u for u in users if "{" not in u and "}" not in u}
        if len(clean) == 1:
            return next(iter(clean))
    att_cmds = _expanded_attach_commands(host, row=row)
    if att_cmds:
        per_probe: list[str] = []
        for cmd in att_cmds:
            _, _, _, rem = _parse_local_ssh_detail_full(cmd)
            users = _inspect_remote_command(rem or cmd)[5]
            clean = {u for u in users if "{" not in u and "}" not in u}
            if len(clean) != 1:
                return ""
            per_probe.append(next(iter(clean)))
        if len(set(per_probe)) == 1 and per_probe[0] not in ("__ah_probe_a__", "__ah_probe_b__"):
            return per_probe[0]
    return ""


def _norm_socket_path(p: str) -> str:
    norm = posixpath.normpath(p)
    return norm.removeprefix("/private") if norm.startswith("/private/tmp/") else norm


def _is_conflicting_tmux_socket(host, sock: tuple[str, str]) -> bool:
    kind, val = sock
    if kind == "L":
        if not val or _UNEXPANDED_SHELL_RE.search(val):
            return False
        return val != "default"
    if kind == "S":
        if not val or not val.strip():
            return True
        sval = val.strip()
        if _UNEXPANDED_SHELL_RE.search(sval):
            return False
        norm_val = _norm_socket_path(sval)
        with getattr(host, "lock", None) or contextlib.nullcontext():
            known_sock = (getattr(host, "tmux_socket_path", "") or "").strip()
            known_user = (getattr(host, "tmux_user", "") or "").strip()
        if known_sock:
            return norm_val != _norm_socket_path(known_sock)
        m = _DEFAULT_SOCKET_PATH_RE.fullmatch(norm_val)
        if not m:
            return True
        if known_user and ((known_user == "root") != (m.group(1) == "0")):
            return True
        return False
    return True


def _host_multiword_ssh_opts(host, row: dict | None = None) -> list[str]:
    found: set[str] = set()
    raw_connect = shlex.join(getattr(host, "user_connect", ()) or ())
    cmds = ([raw_connect] if raw_connect.strip() else []) + _expanded_attach_commands(host, row=row)
    for cmd in cmds:
        ssh_argv, _, _, _ = _parse_local_ssh_detail_full(cmd)
        for tok in (ssh_argv or ())[1:]:
            if isinstance(tok, str) and any(c.isspace() for c in tok.strip()):
                found.add(" ".join(tok.split()))
    return sorted(found, key=len, reverse=True)


def _restore_known_multiword_ssh_opts(cmd_str: str, multiword_opts: list[str]) -> str:
    if not cmd_str or not multiword_opts:
        return cmd_str
    out = cmd_str
    for flat in multiword_opts:
        pat = re.compile(rf"(?:^|(?<=\s)|(?<=-o)){re.escape(flat)}(?=$|\s)")
        out = pat.sub(lambda m: shlex.quote(m.group(0)), out)
    return out


_UNQUOTED_PROXYCMD_RE = re.compile(r"(?:^|\s)-o\s*[Pp]roxy[Cc]ommand=(?!['\"])(\S+)")


def _has_flattened_proxycommand(raw_cmd_str: str, ssh_argv: list[str] | None) -> bool:
    m = _UNQUOTED_PROXYCMD_RE.search(raw_cmd_str or "")
    if not m or m.group(1).strip().lower() == "none":
        return False
    for tok in (ssh_argv or ()):
        if "proxycommand" in tok.lower() and any(c.isspace() for c in tok):
            return False
    return True


def _attach_uses_unscoped_wsl(host, row: dict | None = None) -> bool:
    att_cmds = _expanded_attach_commands(host, row=row)
    if not att_cmds:
        return False
    for cmd in att_cmds:
        _, _, _, rem = _parse_local_ssh_detail_full(cmd)
        info = _inspect_remote_command(rem or cmd)
        if not (info[3] and not info[4]):
            return False
    return True


def _host_route_user_sets(host, row: dict | None = None) -> tuple[set[str], set[str], bool]:
    with getattr(host, "lock", None) or contextlib.nullcontext():
        scanned_user = (getattr(host, "tmux_user", "") or "").strip()
        cached_conn = getattr(host, "_ssh_dest_cache", None)
        cached_att = getattr(host, "_attach_dest_cache", None)
    valid_explicit: set[str] = {scanned_user} if scanned_user else set()
    valid_unswitched: set[str] = {scanned_user} if scanned_user else set()

    user_connect = list(getattr(host, "user_connect", ()) or ())
    raw_connect = shlex.join(user_connect)
    conn_users: set[str] = set()
    if raw_connect.strip():
        conn_argv, _, _, conn_rem = _parse_local_ssh_detail_full(raw_connect)
        raw_cu = _inspect_remote_command(conn_rem if conn_argv else raw_connect)[5]
        conn_users = {u for u in raw_cu if "{" not in u and "}" not in u}
        valid_explicit |= conn_users
    conn_explicit_ssh_u = _ssh_argv_explicit_user(user_connect)
    if not conn_users:
        if conn_explicit_ssh_u:
            valid_unswitched.add(conn_explicit_ssh_u)
        if isinstance(cached_conn, tuple) and cached_conn and cached_conn[0]:
            valid_unswitched.add(str(cached_conn[0]))

    is_wsl_host = bool(getattr(host, "wsl", None))
    conn_unknown_win_u = bool(
        is_wsl_host and not conn_users and not conn_explicit_ssh_u and not (isinstance(cached_conn, tuple) and cached_conn)
    )

    for att_cmd in _expanded_attach_commands(host, row=row):
        att_argv, _, _, att_rem = _parse_local_ssh_detail_full(att_cmd)
        raw_au = _inspect_remote_command(att_rem if att_argv else att_cmd)[5]
        att_users = {u for u in raw_au if "{" not in u and "}" not in u and u not in ("__ah_probe_a__", "__ah_probe_b__")}
        valid_explicit |= att_users
        if not att_users and att_argv:
            au_ssh = _ssh_argv_explicit_user(att_argv)
            if au_ssh and "{" not in au_ssh and "}" not in au_ssh and au_ssh not in ("__ah_probe_a__", "__ah_probe_b__"):
                valid_unswitched.add(au_ssh)
            if isinstance(cached_att, tuple) and cached_att and cached_att[0]:
                valid_unswitched.add(str(cached_att[0]))
    return valid_explicit, valid_unswitched, conn_unknown_win_u


def _host_known_target_names(host) -> set[str]:
    names: set[str] = set()
    fn_cached = getattr(host, "cached_ssh_destinations", None)
    if callable(fn_cached):
        for d in fn_cached() or ():
            if isinstance(d, tuple) and len(d) >= 3 and d[1]:
                names.add(str(d[1]).lower())
    fn_cfg = getattr(host, "configured_ssh_endpoints", None)
    if callable(fn_cfg):
        for e in fn_cfg() or ():
            if isinstance(e, tuple) and len(e) >= 2 and e[0]:
                names.add(str(e[0]).lower())
    return names


def conflicting_wsl_ttys(
    host,
    ttys: set[str],
    tty_cmds_fn=None,
    *,
    include_user: bool = True,
) -> set[str]:
    """Return local TTYs with proven literal server-boundary conflicts: a different WSL `-d` distro,
    conflicting tmux `-L`/`-S` socket, unexpected container/nested hop, or (when `include_user=True`)
    explicit user mismatch. Opaque wrappers (`su`, `doas`, `systemd-run`) are treated as inconclusive."""
    candidates = {t for t in (ttys or set()) if t}
    if not candidates:
        return set()
    cmds_fn = local_tty_commands if tty_cmds_fn is None else tty_cmds_fn
    host_has_ctr = _host_uses_container_wrapper(host)
    host_has_opaque = _host_uses_opaque_wrapper(host)
    expected_wsl = _expected_wsl_distro(host)
    multiword_opts = _host_multiword_ssh_opts(host)
    valid_explicit_u, valid_unswitched_u, conn_unknown_win_u = _host_route_user_sets(host)
    primary_ep = _ssh_argv_target_endpoint(list(getattr(host, "user_connect", ()) or ()))
    primary_cfg_host = str(primary_ep[0]).lower() if primary_ep else ""
    allow_nested = _host_uses_nested_transport(host)
    requires_nested = _host_requires_nested_transport(host)
    known_targets = _host_known_target_names(host)
    cmds_by_tty = cmds_fn(candidates)
    bad: set[str] = set()

    def _branch_conflicts(b: _CmdBranch, explicit_ssh_u: str) -> bool:
        if b.kind == "opaque":
            return False
        if b.kind == "container":
            return not host_has_ctr
        if b.kind == "nested":
            return not allow_nested
        if b.kind == "tmux" and b.tmux_socket is not None and _is_conflicting_tmux_socket(host, b.tmux_socket):
            return True
        if host_has_ctr:
            return False
        if expected_wsl and b.uses_wsl and b.wsl_distro and b.wsl_distro != expected_wsl:
            return True
        if include_user and not host_has_opaque:
            if b.user:
                if valid_explicit_u and b.user not in valid_explicit_u:
                    return True
            elif explicit_ssh_u and not b.uses_wsl:
                if valid_unswitched_u and explicit_ssh_u not in valid_unswitched_u:
                    return True
        return False

    for tty, cmds in cmds_by_tty.items():
        parsed_cmds: list[tuple[list[str], str, str]] = []
        saw_helper_ssh = False
        saw_inconclusive_ssh = False
        saw_non_ssh_transport = False
        for raw_cmd_str in cmds or ():
            cmd_str = _restore_known_multiword_ssh_opts(raw_cmd_str, multiword_opts)
            ssh_argv, _, _, rem_cmd = _parse_local_ssh_detail_full(cmd_str)
            if not ssh_argv:
                toks0 = _split_shell_tokens(raw_cmd_str)
                b0 = _cmd_basename(toks0[0]).removesuffix(".exe") if toks0 else ""
                if b0 in ("mosh", "mosh-client"):
                    saw_non_ssh_transport = True
                continue
            if _ssh_is_non_session_helper(ssh_argv, rem_cmd):
                saw_helper_ssh = True
                continue
            ep = _ssh_argv_target_endpoint(ssh_argv)
            ep_host = str(ep[0]).lower() if ep else ""
            if _has_flattened_proxycommand(cmd_str, ssh_argv) and not (known_targets and ep_host in known_targets):
                saw_inconclusive_ssh = True
                continue
            parsed_cmds.append((ssh_argv, rem_cmd, ep_host))
        if not parsed_cmds and saw_helper_ssh and not saw_inconclusive_ssh and not saw_non_ssh_transport:
            bad.add(tty)
            continue
        if len(parsed_cmds) > 1 and known_targets and any(t in known_targets for _, _, t in parsed_cmds):
            parsed_cmds = [item for item in parsed_cmds if item[2] in known_targets]
        for ssh_argv, rem_cmd, target_h in parsed_cmds:
            skip_login_u = conn_unknown_win_u and bool(primary_cfg_host) and target_h == primary_cfg_host
            explicit_ssh_u = "" if skip_login_u else _ssh_argv_explicit_user(ssh_argv)
            branches = _inspect_remote_branches(rem_cmd)
            prim_b = [b for b in branches if not b.is_fallback]
            if requires_nested and any(b.kind == "tmux" for b in prim_b) and not any(b.kind == "nested" for b in prim_b):
                bad.add(tty)
                break
            client_b = [b for b in branches if b.kind in ("tmux", "nested", "container", "opaque")]
            if client_b:
                if all(_branch_conflicts(b, explicit_ssh_u) for b in client_b):
                    bad.add(tty)
                    break
            elif branches:
                last_b = prim_b[-1] if prim_b else branches[-1]
                if _branch_conflicts(last_b, explicit_ssh_u):
                    bad.add(tty)
                    break
            elif (
                include_user
                and not host_has_ctr
                and not host_has_opaque
                and not allow_nested
                and explicit_ssh_u
                and valid_unswitched_u
                and explicit_ssh_u not in valid_unswitched_u
            ):
                bad.add(tty)
                break
    return bad


def _known_host_tmux_sessions(hosts, all_attached: set[str] | None = None) -> set[str]:
    out: set[str] = {s for s in (all_attached or ()) if s}
    for h_c in hosts:
        with getattr(h_c, "lock", None) or contextlib.nullcontext():
            out.update(s for s in (getattr(h_c, "tmux_session_keys", None) or ()) if s)
            for r in (getattr(h_c, "rows", None) or {}).values():
                if isinstance(r, dict) and r.get("tmux_session"):
                    out.add(str(r["tmux_session"]))
            for vals in (getattr(h_c, "pane_sessions", None) or {}).values():
                if isinstance(vals, set):
                    out.update(s for s in vals if s)
                elif isinstance(vals, str) and vals:
                    out.add(vals)
    return out


def _classify_tmux_target(
    raw_tok: str | None,
    tmux_session: str,
    row_pane: str,
    pane_to_sess: dict[str, str | None],
    known_sessions: set[str],
    *,
    in_tagged: bool,
    force_exact: bool = False,
) -> str:
    if not raw_tok:
        return "none"
    tok = raw_tok.strip()
    if not tok:
        return "none"
    has_eq = tok.startswith("=") and not tok.startswith("%")
    is_exact = force_exact or has_eq
    name = tok[1:] if has_eq else tok
    if not name:
        return "none"
    if name.startswith(("$", "@")) or _UNEXPANDED_SHELL_RE.search(name):
        return "inconclusive"
    if not has_eq and tok.startswith("%"):
        in_known = tok in pane_to_sess
        tok_sess = pane_to_sess.get(tok) if in_known else None
        if in_known and tok_sess is None:
            if in_tagged:
                return "exact_pane" if (row_pane and tok == row_pane) else "exact_session"
            return "conflict"
        if row_pane and tok == row_pane:
            return "exact_pane"
        if tok_sess is not None and tok_sess == tmux_session:
            return "sibling_pane"
        return "inconclusive" if in_tagged else "conflict"
    if is_exact:
        return "exact_session" if name == tmux_session else "conflict"
    if name == tmux_session:
        return "exact_session"
    if name in (known_sessions or ()):
        return "conflict"
    if tmux_session.startswith(name):
        others = {s for s in (known_sessions or ()) if s and s != tmux_session and s.startswith(name)}
        return "exact_session" if not others else "ambig_prefix"
    return "conflict"


def conflicting_session_ttys(
    host,
    tmux_session: str,
    ttys: set[str],
    tty_cmds_fn=None,
    *,
    sibling_hosts=(),
    all_attached: set[str] | None = None,
) -> set[str]:
    """Return local TTYs whose active `tmux` client command explicitly targets a different session."""
    candidates = {t for t in (ttys or set()) if t}
    if not tmux_session or not candidates:
        return set()
    cmds_fn = local_tty_commands if tty_cmds_fn is None else tty_cmds_fn
    all_hosts = (host, *(sibling_hosts or ()))
    known_sessions = _known_host_tmux_sessions(all_hosts, all_attached=all_attached)
    mw_set: set[str] = set()
    pane_to_sess: dict[str, str | None] = {}
    for idx_h, h_c in enumerate(all_hosts):
        for opt in _host_multiword_ssh_opts(h_c):
            mw_set.add(opt)
        p2s = (
            h_c.known_pane_sessions()
            if hasattr(h_c, "known_pane_sessions")
            else {
                r.get("pane"): r.get("tmux_session")
                for r in (getattr(h_c, "rows", None) or {}).values()
                if isinstance(r, dict) and r.get("pane") and r.get("tmux_session")
            }
        )
        for p_id, s_val in p2s.items():
            if idx_h == 0 or p_id not in pane_to_sess:
                pane_to_sess[p_id] = s_val
            elif pane_to_sess[p_id] != s_val:
                pane_to_sess[p_id] = None
    multiword_opts = sorted(mw_set, key=len, reverse=True)
    cmds_by_tty = cmds_fn(candidates)
    bad: set[str] = set()
    any_nested_host = any(_host_uses_nested_transport(h_c) for h_c in all_hosts)

    for tty, cmds in cmds_by_tty.items():
        for raw_cmd_str in cmds or ():
            cmd_str = _restore_known_multiword_ssh_opts(raw_cmd_str, multiword_opts)
            ssh_argv, target_tok, _, rem_cmd = _parse_local_ssh_detail_full(cmd_str)
            if not ssh_argv or _ssh_is_non_session_helper(ssh_argv, rem_cmd):
                continue
            if not rem_cmd:
                if (
                    target_tok
                    and not target_tok.startswith("%")
                    and _classify_tmux_target(
                        target_tok, tmux_session, "", pane_to_sess, known_sessions, in_tagged=True,
                    ) == "conflict"
                ):
                    bad.add(tty)
                    break
                continue
            branches = [b for b in _inspect_remote_branches(rem_cmd) if not b.is_fallback]
            if any(b.kind in ("opaque", "container") for b in branches):
                continue
            if any_nested_host and any(b.kind == "nested" for b in branches):
                continue
            tmux_b = [b for b in branches if b.kind == "tmux"]
            if tmux_b and all(
                _classify_tmux_target(
                    b.tmux_target, tmux_session, "", pane_to_sess, known_sessions,
                    in_tagged=True, force_exact=b.tmux_exact,
                ) == "conflict"
                for b in tmux_b
            ):
                bad.add(tty)
                break
    return bad


def _build_host_outer_route_spec(
    h_c, tmux_session: str, resolver, cache: dict,
) -> tuple[set[tuple[str, str, str]], set[tuple[str, str, str]], set[tuple[str, str, str, str]], bool, list[str], bool]:
    """Return `(direct_routes, nested_routes, unswitched_direct_dests, ignore_user, multiword_opts, complete_ok)`."""
    mw_opts = _host_multiword_ssh_opts(h_c)
    ignore_user = _host_uses_container_wrapper(h_c) or _host_uses_opaque_wrapper(h_c)
    p_dest = _fresh_or_seeded_primary_dest(h_c, resolver, cache)
    p_route = _dest_network_route(p_dest)
    if p_route is None:
        return set(), set(), set(), ignore_user, mw_opts, False
    direct_routes: set[tuple[str, str, str]] = set()
    nested_routes: set[tuple[str, str, str]] = set()
    unswitched_direct_dests: set[tuple[str, str, str, str]] = set()
    is_wsl_host = bool(getattr(h_c, "wsl", None))
    valid_explicit_u, _, _ = _host_route_user_sets(h_c)
    raw_conn = shlex.join(getattr(h_c, "user_connect", ()) or ())
    c_argv, _, _, c_rem = _parse_local_ssh_detail_full(raw_conn) if raw_conn.strip() else (None, None, False, "")
    conn_switches = bool(_inspect_remote_command(c_rem if c_argv else raw_conn)[5]) if raw_conn.strip() else False
    if _connect_uses_nested_transport(h_c):
        nested_routes.add(p_route)
    else:
        direct_routes.add(p_route)
        if not conn_switches and isinstance(p_dest, tuple) and p_dest and p_dest[0]:
            unswitched_direct_dests.add((str(p_dest[0]), *p_route))
        if not is_wsl_host:
            for u in valid_explicit_u:
                unswitched_direct_dests.add((u, *p_route))
    default_att = h_c.default_attach() if callable(getattr(h_c, "default_attach", None)) else None
    raw_att = getattr(h_c, "attach", None)
    if raw_att and raw_att != default_att:
        probes = _session_row_probes(h_c, tmux_session=tmux_session)
        att_cmds = (
            [cmd for rp in probes for cmd in _expanded_attach_commands(h_c, row=rp)]
            if probes
            else _expanded_attach_commands(h_c)
        )
        if not att_cmds:
            return set(), set(), set(), ignore_user, mw_opts, False
        for att_cmd in att_cmds:
            a_argv, _, _, a_rem = _parse_local_ssh_detail_full(att_cmd)
            if not a_argv:
                att_toks = _split_shell_tokens(att_cmd)
                first_att = _cmd_basename(att_toks[0]).removesuffix(".exe") if att_toks else ""
                if first_att in ("mosh", "mosh-client"):
                    continue
                return set(), set(), set(), ignore_user, mw_opts, False
            if any("{" in tok or "}" in tok or "__ah_probe_" in tok for tok in a_argv):
                return set(), set(), set(), ignore_user, mw_opts, False
            a_dest = _resolve_argv_cached(resolver, a_argv, cache)
            a_route = _dest_network_route(a_dest)
            if a_route is None:
                return set(), set(), set(), ignore_user, mw_opts, False
            if _has_nested_remote_transport(a_rem):
                nested_routes.add(a_route)
            else:
                direct_routes.add(a_route)
                att_switches = bool(_inspect_remote_command(a_rem)[5])
                if not att_switches and isinstance(a_dest, tuple) and a_dest and a_dest[0]:
                    unswitched_direct_dests.add((str(a_dest[0]), *a_route))
                if not is_wsl_host:
                    for u in valid_explicit_u:
                        unswitched_direct_dests.add((u, *a_route))
    return direct_routes, nested_routes, unswitched_direct_dests, ignore_user, mw_opts, True


def conflicting_dest_ttys(
    host,
    tmux_session: str,
    ttys: set[str],
    tty_cmds_fn=None,
    *,
    dest_resolver=None,
    dest_cache: dict | None = None,
    sibling_hosts=(),
) -> set[str]:
    """Return local TTYs whose active SSH session commands do not match any single host in
    `(host, *sibling_hosts)` as a complete route (outer destination + nested/direct hop + host boundary)."""
    candidates = {t for t in (ttys or set()) if t}
    if not candidates:
        return set()
    resolver = ssh_destination if dest_resolver is None else dest_resolver
    cmds_fn = local_tty_commands if tty_cmds_fn is None else tty_cmds_fn
    cache = {} if dest_cache is None else dest_cache
    cmds_by_tty = cmds_fn(candidates)
    cached_fn = lambda cands: {t: cmds_by_tty.get(t, []) for t in cands}
    host_specs = []
    for h_c in (host, *(sibling_hosts or ())):
        wsl_bad = conflicting_wsl_ttys(h_c, candidates, tty_cmds_fn=cached_fn, include_user=True)
        d_routes, n_routes, unswitched_d_dests, ignore_u, mw_opts, ok_spec = _build_host_outer_route_spec(
            h_c, tmux_session, resolver, cache,
        )
        host_specs.append((wsl_bad, d_routes, n_routes, unswitched_d_dests, ignore_u, mw_opts, ok_spec))

    def _host_accepts_tty(tty: str, spec) -> bool:
        wsl_bad, d_routes, n_routes, unswitched_d_dests, ignore_u, mw_opts, ok_spec = spec
        if tty in wsl_bad:
            return False
        if not ok_spec:
            return True
        cmds = cmds_by_tty.get(tty) or []
        saw_ssh = False
        saw_helper_ssh = False
        for raw_cmd_str in cmds:
            cmd_str = _restore_known_multiword_ssh_opts(raw_cmd_str, mw_opts)
            ssh_argv, _, _, rem_cmd = _parse_local_ssh_detail_full(cmd_str)
            if not ssh_argv:
                continue
            if _ssh_is_non_session_helper(ssh_argv, rem_cmd):
                saw_helper_ssh = True
                continue
            saw_ssh = True
            if _has_flattened_proxycommand(cmd_str, ssh_argv):
                return True
            cand_dest = _resolve_argv_cached(resolver, ssh_argv, cache)
            cand_route = _dest_network_route(cand_dest)
            if cand_route is None:
                return True
            prim_b = [b for b in _inspect_remote_branches(rem_cmd) if not b.is_fallback]
            has_nested = any(b.kind == "nested" for b in prim_b)
            has_tmux = any(b.kind == "tmux" for b in prim_b)
            if cand_route in d_routes and (not has_nested or has_tmux):
                is_unswitched_cmd = not ignore_u and not any(
                    b.user or b.uses_wsl or b.kind in ("opaque", "container") for b in prim_b
                )
                cand_u = str(cand_dest[0]) if isinstance(cand_dest, tuple) and cand_dest and cand_dest[0] else ""
                if is_unswitched_cmd and cand_u and unswitched_d_dests and (cand_u, *cand_route) not in unswitched_d_dests:
                    pass
                else:
                    return True
            if cand_route in n_routes and (has_nested or not rem_cmd):
                return True
        return not saw_ssh and not saw_helper_ssh

    return {tty for tty in candidates if not any(_host_accepts_tty(tty, spec) for spec in host_specs)}


class _FallbackRouteProfile(NamedTuple):
    host: object
    allowed_dests: set[tuple]
    expected_wsl: str
    allow_unscoped_wsl: bool
    valid_explicit_u: set[str]
    unswitched_dests: set[tuple]


def _build_fallback_profile(
    h_cand,
    tmux_session: str,
    row_ctx: dict,
    resolver,
    dest_cache: dict,
) -> tuple[_FallbackRouteProfile | None, list[str], dict[str, str | None]]:
    multiword_opts = _host_multiword_ssh_opts(h_cand, row=row_ctx)
    p2s = (
        h_cand.known_pane_sessions()
        if hasattr(h_cand, "known_pane_sessions")
        else {
            r.get("pane"): r.get("tmux_session")
            for r in (getattr(h_cand, "rows", None) or {}).values()
            if isinstance(r, dict) and r.get("pane") and r.get("tmux_session")
        }
    )
    if (
        _host_uses_container_wrapper(h_cand, row=row_ctx)
        or _host_uses_opaque_wrapper(h_cand, row=row_ctx)
        or _host_uses_nested_transport(h_cand)
    ):
        return None, multiword_opts, p2s
    primary_dest = _fresh_or_seeded_primary_dest(h_cand, resolver, dest_cache)
    primary_route = _dest_network_route(primary_dest)
    is_direct = bool(getattr(h_cand, "direct", False))
    row_probes = _session_row_probes(h_cand, tmux_session=tmux_session) or [row_ctx]
    allowed_dests: set[tuple] = {primary_dest} if primary_dest else set()
    if not callable(getattr(h_cand, "attach_command", None)) and callable(getattr(h_cand, "ssh_destinations", None)):
        for rp in row_probes:
            allowed_dests |= _call_host_ssh_destinations(h_cand, resolver, rp, dest_cache)

    is_wsl_host = bool(getattr(h_cand, "wsl", None))
    expected_wsl = _expected_wsl_distro(h_cand, row=row_ctx)
    valid_explicit_u, _, _ = _host_route_user_sets(h_cand, row=row_ctx)
    if (
        not valid_explicit_u
        and not is_wsl_host
        and isinstance(primary_dest, tuple)
        and primary_dest
        and primary_dest[0]
    ):
        valid_explicit_u = {str(primary_dest[0])}

    unswitched_dests: set[tuple] = set()
    raw_connect = shlex.join(getattr(h_cand, "user_connect", ()) or ())
    if raw_connect.strip():
        c_argv, _, _, c_rem = _parse_local_ssh_detail_full(raw_connect)
        conn_has_switch = bool(_inspect_remote_command(c_rem if c_argv else raw_connect)[5])
        if primary_dest is not None and not conn_has_switch:
            unswitched_dests.add(primary_dest)
    elif primary_dest is not None:
        unswitched_dests.add(primary_dest)

    att_cmds_for_row = [cmd for rp in row_probes for cmd in _expanded_attach_commands(h_cand, row=rp)]
    for att_cmd in att_cmds_for_row:
        a_argv, _, _, a_rem = _parse_local_ssh_detail_full(att_cmd)
        if not a_argv or _has_nested_remote_transport(a_rem):
            continue
        d_att = _resolve_argv_cached(resolver, a_argv, dest_cache)
        if d_att is None:
            continue
        allowed_dests.add(d_att)
        if not _inspect_remote_command(a_rem)[5]:
            unswitched_dests.add(d_att)

    if is_direct and primary_route is not None:
        allowed_dests = {d for d in allowed_dests if _dest_network_route(d) != primary_route}
    if not raw_connect.strip() and not att_cmds_for_row:
        unswitched_dests |= {d for d in allowed_dests if d is not None}
    if not allowed_dests:
        return None, multiword_opts, p2s

    prof = _FallbackRouteProfile(
        host=h_cand,
        allowed_dests=allowed_dests,
        expected_wsl=expected_wsl,
        allow_unscoped_wsl=_attach_uses_unscoped_wsl(h_cand, row=row_ctx),
        valid_explicit_u=valid_explicit_u,
        unswitched_dests=unswitched_dests,
    )
    return prof, multiword_opts, p2s


def _cmd_passes_fallback_profile(
    prof: _FallbackRouteProfile,
    cand_dest: tuple,
    uses_wsl: bool,
    distros: set[str],
    users: set[str],
    tmux_sockets: set[tuple[str, str]],
    in_tagged: bool,
) -> bool:
    if any(_is_conflicting_tmux_socket(prof.host, sock) for sock in tmux_sockets):
        return False
    if uses_wsl:
        if prof.expected_wsl:
            if distros:
                if any(d != prof.expected_wsl for d in distros):
                    return False
            elif not prof.allow_unscoped_wsl and not in_tagged:
                return False
        elif distros and not in_tagged:
            return False
    if users:
        if prof.valid_explicit_u:
            if any(u not in prof.valid_explicit_u for u in users):
                return False
        elif uses_wsl and not in_tagged:
            return False
    elif cand_dest not in prof.unswitched_dests:
        cand_login_u = str(cand_dest[0]) if isinstance(cand_dest, tuple) and cand_dest and cand_dest[0] else ""
        if uses_wsl or not (cand_login_u and prof.valid_explicit_u and cand_login_u in prof.valid_explicit_u):
            return False
    return True


def fallback_target_ttys(
    host,
    tmux_session: str,
    tty_titles: dict[str, str],
    all_attached: set[str] | None,
    other_matched: set[str],
    row_pane: str = "",
    dest_resolver=None,
    tty_cmds_fn=None,
    tagged_ttys: set[str] | None = None,
    *,
    sibling_hosts=(),
    dest_cache: dict | None = None,
) -> list[str]:
    """Portproxy / NAT fallback when `SSH_CONNECTION` IP:port was rewritten (e.g. Windows `:2222`
    `portproxy` into WSL2): match a single unambiguous local pane running `ssh`/`wez-ssh` whose
    resolved `ssh -G` `(hostname, port)` and `tmux` invocation (or pane tag) match the clicked row."""
    if not tmux_session or all_attached is None or tmux_session not in all_attached:
        return []
    resolver = ssh_destination if dest_resolver is None else dest_resolver
    cmds_fn = local_tty_commands if tty_cmds_fn is None else tty_cmds_fn
    cache = {} if dest_cache is None else dest_cache
    row_window = "0"
    with getattr(host, "lock", None) or contextlib.nullcontext():
        host_rows = list((getattr(host, "rows", None) or {}).values())
    for r in host_rows:
        if isinstance(r, dict) and r.get("tmux_session") == tmux_session:
            if not row_pane or r.get("pane") == row_pane:
                w = str(r.get("window", ""))
                if w.isdigit():
                    row_window = w
                break
    row_ctx = {"pane": row_pane or "%0", "window": row_window, "tmux_session": tmux_session}
    all_hosts = (host, *(sibling_hosts or ()))
    profiles: list[_FallbackRouteProfile] = []
    multiword_set: set[str] = set()
    pane_to_sess: dict[str, str | None] = {}
    for idx_h, h_cand in enumerate(all_hosts):
        prof, mw_opts, p2s = _build_fallback_profile(h_cand, tmux_session, row_ctx, resolver, cache)
        for opt in mw_opts:
            multiword_set.add(opt)
        for p_id, s_val in p2s.items():
            if idx_h == 0 or p_id not in pane_to_sess:
                pane_to_sess[p_id] = s_val
            elif pane_to_sess[p_id] != s_val:
                pane_to_sess[p_id] = None
        if prof is not None:
            profiles.append(prof)
    if not profiles:
        return []
    candidates = {t for t in tty_titles if t and t not in (other_matched or set())}
    if not candidates:
        return []
    cmds_by_tty = cmds_fn(candidates)
    multiword_opts = sorted(multiword_set, key=len, reverse=True)
    known_sessions = _known_host_tmux_sessions(all_hosts, all_attached=all_attached)
    pane_hits: list[str] = []
    session_hits: list[str] = []
    sibling_hits: list[str] = []
    implicit_hits: list[str] = []
    sess_pat = re.compile(rf"(?:^|[\s\[\(❐:])({re.escape(tmux_session)})(?:$|[\s\]\):])")
    tagged_set = set(tagged_ttys or ())

    for tty in sorted(candidates):
        cmds = cmds_by_tty.get(tty) or []
        matched_dest = False
        in_tagged = tty in tagged_set
        has_tmux_evidence = in_tagged
        exact_pane_match = False
        explicit_session_match = False
        sibling_pane_match = False
        saw_target_tok = False
        wrong_session = False
        for raw_cmd_str in cmds:
            cmd_str = _restore_known_multiword_ssh_opts(raw_cmd_str, multiword_opts)
            ssh_argv, target_tok, cmd_has_tmux, rem_cmd = _parse_local_ssh_detail_full(cmd_str)
            if not ssh_argv or _ssh_is_non_session_helper(ssh_argv, rem_cmd):
                continue
            cand_dest = _resolve_argv_cached(resolver, ssh_argv, cache)
            if cand_dest is None:
                continue
            matching_profs = [p for p in profiles if cand_dest in p.allowed_dests]
            if not matching_profs:
                continue
            (
                has_nested,
                has_ctr,
                has_opaque,
                uses_wsl,
                distros,
                users,
                _,
                _,
                target_exact,
                tmux_sockets,
            ) = _inspect_remote_command(rem_cmd)
            if has_ctr or has_nested or has_opaque:
                wrong_session = True
                continue
            if not any(
                _cmd_passes_fallback_profile(p, cand_dest, uses_wsl, distros, users, tmux_sockets, in_tagged)
                for p in matching_profs
            ):
                wrong_session = True
                continue
            matched_dest = True
            if cmd_has_tmux:
                has_tmux_evidence = True
            if target_tok:
                saw_target_tok = True
                t_kind = _classify_tmux_target(
                    target_tok, tmux_session, row_pane, pane_to_sess, known_sessions,
                    in_tagged=in_tagged, force_exact=target_exact,
                )
                if t_kind == "exact_pane":
                    exact_pane_match = True
                elif t_kind == "exact_session":
                    explicit_session_match = True
                elif t_kind == "sibling_pane":
                    sibling_pane_match = True
                elif t_kind == "ambig_prefix":
                    if not in_tagged:
                        wrong_session = True
                elif t_kind == "conflict":
                    wrong_session = True
        if not matched_dest or not has_tmux_evidence or wrong_session:
            continue
        title = tty_titles.get(tty) or ""
        if exact_pane_match:
            pane_hits.append(tty)
        elif explicit_session_match or in_tagged or (not saw_target_tok and sess_pat.search(title)):
            session_hits.append(tty)
        elif sibling_pane_match:
            sibling_hits.append(tty)
        elif len(all_attached) == 1:
            implicit_hits.append(tty)

    for tier in (pane_hits, session_hits, sibling_hits, implicit_hits):
        if tier:
            return tier if len(tier) == 1 else []
    return []


_WSL_DISTRO_SNIPPET = (
    'WSL_D=${WSL_DISTRO_NAME:-$(tmux show-environment -g WSL_DISTRO_NAME 2>/dev/null'
    ' | sed -n "s/^WSL_DISTRO_NAME=//p" | head -n 1)}; [ -n "$WSL_D" ] && echo "$S wsl_distro $WSL_D"'
)


_MACHINE_ID_SNIPPET = (
    '[ -s /etc/machine-id ] && echo "$S machine $( { sha256sum /etc/machine-id 2>/dev/null'
    " || cksum /etc/machine-id 2>/dev/null; } | awk '{print $1}' )\""
)


def panes_only_script(screens=()):
    """Lightweight WSL tmux pane + screen scan when a dedicated Linux host already scans WSL agents."""
    fmt = SEP.join("#{%s}" % f for f in FIELDS)
    lines = [
        f"S={MARK}",
        'echo "$S host $(hostname)"',
        'echo "$S user $(id -un 2>/dev/null)"',
        _WSL_DISTRO_SNIPPET,
        _MACHINE_ID_SNIPPET,
        'echo "$S tmux_socket $(tmux display-message -p \'#{socket_path}\' 2>/dev/null)"',
        'echo "$S panes"',
        f"tmux list-panes -a -F {shlex.quote(fmt)} 2>/dev/null",
    ]
    for pane in screens:
        if PANE_RE.fullmatch(str(pane)):
            lines.append(f'echo "$S screen {pane}"; tmux capture-pane -p -J -t {pane} 2>/dev/null'
                         f" | awk 'NF' | tail -n {SCREEN_LINES}")
    lines.append('echo "$S end"')
    return "\n".join(lines) + "\n"


def collect_script(models=(), screens=(), *, include_bus: bool | None = None):
    """The read-only script for one scan. models: ("claude" | "codex", session ID, file or None)
    whose model line to read this time (once a minute). screens: tmux panes whose last screen
    lines to read (the Codex panes of the last scan)."""
    want_bus = bus.is_enabled() if include_bus is None else bool(include_bus)
    fmt = SEP.join("#{%s}" % f for f in FIELDS)
    lines = [f"S={MARK}",
             'echo "$S host $(hostname)"',
             'echo "$S user $(id -un 2>/dev/null)"',
             _WSL_DISTRO_SNIPPET,
             _MACHINE_ID_SNIPPET,
             'echo "$S tmux_socket $(tmux display-message -p \'#{socket_path}\' 2>/dev/null)"',
             'echo "$S panes"', f"tmux list-panes -a -F {shlex.quote(fmt)} 2>/dev/null",
             # Agent detection needs only the first two words of each command line.
             'echo "$S ps"', "ps -A -o pid=,ppid=,pcpu=,rss=,comm=,args= 2>/dev/null | awk '{print $1,$2,$3,$4,$5,$6,$7}'",
             'for f in "$HOME"/.claude/sessions/*.json; do [ -f "$f" ] && { echo "$S claude"; cat "$f"; echo; }; done',
             CODEX_PART.replace("TAIL", str(CODEX_TAIL)),
             CODEX_INDEX_PART,
             AGY_PART]
    if want_bus:
        lines.extend([
            '[ -n "$(PATH="$HOME/.local/bin:$PATH" command -v bus)" ] && echo "$S hasbus"',
            BUS_PART,
        ])
    for agent, sid, path in models:
        if not states.UUID_RE.fullmatch(str(sid)):
            continue
        if agent == "claude":
            lines.append(f'for f in "$HOME"/.claude/projects/*/{sid}.jsonl; do [ -f "$f" ] && '
                         f'{{ echo "$S model {sid}"; tail -c 1048576 "$f" | grep -o \'"model": *"[^"]*"\' | tail -n 1; }}; done')
        elif agent == "codex" and path:
            lines.append(f'echo "$S model {sid}"; grep -o \'"model": *"[^"]*"\' {shlex.quote(path)} 2>/dev/null | tail -n 1')
    for pane in screens:
        if PANE_RE.fullmatch(str(pane)):
            lines.append(f'echo "$S screen {pane}"; tmux capture-pane -p -J -t {pane} 2>/dev/null'
                         f" | awk 'NF' | tail -n {SCREEN_LINES}")
    lines.append('echo "$S end"')
    return "\n".join(lines) + "\n"


def parse_output(text):
    """The script's output -> {"host", "panes", "ps", "claude", "codex", "codex_titles", "agy", "models", "screens", "bus", "bus_device", "has_bus", "win", "wsl", "complete"}.
    "win" and "wsl" come only from a Windows PC (windows_host.py)."""
    out = {"host": "", "user": "", "wsl_distro": "", "machine": "", "tmux_socket": "", "panes": [], "ps": {}, "claude": [], "codex": [], "codex_titles": {}, "agy": [],
           "models": {}, "screens": {}, "bus": [], "bus_device": "", "has_bus": False, "win": {}, "wsl": "", "complete": False}
    section, body = None, []

    def close():
        if section is None:
            return
        kind, args = section
        if kind == "panes":
            for line in body:
                parts = line.split(SEP, len(FIELDS) - 1)
                if len(parts) == len(FIELDS):
                    out["panes"].append(dict(zip(FIELDS, parts)))
        elif kind == "ps":
            for line in body:
                parts = line.split(None, 5)
                try:
                    out["ps"][int(parts[0])] = (int(parts[1]), float(parts[2]), int(parts[3]), parts[4],
                                                parts[5] if len(parts) > 5 else "")
                except (IndexError, ValueError):
                    continue
        elif kind == "claude":
            try:
                data = json.loads("\n".join(body))
            except ValueError:
                return
            if isinstance(data, dict):
                out["claude"].append(data)
        elif kind == "codex":
            parts = args.split(None, 2)
            if len(parts) == 3 and parts[0].isdigit():
                out["codex"].append({"pid": int(parts[0]), "mtime": float(parts[1]) if parts[1].isdigit() else 0.0,
                                     "path": parts[2], "tail": "\n".join(body)})
        elif kind == "codex_index":
            raw = "\n".join(body).strip()
            if raw:
                try:
                    data = json.loads(raw)
                except ValueError:
                    data = None
                if isinstance(data, dict) and "id" not in data:
                    for sid, name in data.items():
                        if isinstance(sid, str) and states.UUID_RE.fullmatch(sid) and isinstance(name, str) and name.strip():
                            out["codex_titles"][sid] = name.strip()
                else:
                    out["codex_titles"].update(agents.parse_codex_index(raw))
        elif kind == "agy":
            try:
                data = json.loads("\n".join(body))
            except ValueError:
                return
            if isinstance(data, dict):
                data = [data]
            if isinstance(data, list):
                for item in data:
                    if not isinstance(item, dict):
                        continue
                    pid, conv = item.get("pid"), item.get("conversation")
                    title = item.get("title")
                    valid_conv = conv if isinstance(conv, str) and states.UUID_RE.fullmatch(conv) else None
                    if isinstance(pid, int) and (valid_conv is not None or conv in ("", None)):
                        out["agy"].append({"pid": pid, "conversation": valid_conv,
                                           "title": title.strip() if isinstance(title, str) else "",
                                           "cwd": item.get("cwd").strip() if isinstance(item.get("cwd"), str) else ""})
        elif kind == "model":
            m = re.search(r'"model": *"([^"]{1,80})"', "\n".join(body))
            if m and states.UUID_RE.fullmatch(args.strip()):
                out["models"][args.strip()] = m.group(1)
        elif kind == "screen":
            if PANE_RE.fullmatch(args.strip()):
                out["screens"][args.strip()] = body[-SCREEN_LINES:]
        elif kind == "hasbus":
            out["has_bus"] = True
        elif kind == "bus":
            try:
                data = json.loads("\n".join(body))
            except ValueError:
                return
            if isinstance(data, list):
                out["bus"] = [n for n in data if isinstance(n, dict)]
        elif kind == "win":
            for line in body:
                parts = line.split()
                if len(parts) == 4 and all(parts[i].isdigit() for i in (0, 2, 3)):
                    out["win"][int(parts[0])] = {"pane": parts[1], "ms": int(parts[2]), "kb": int(parts[3])}

    for line in text.splitlines():
        if line.startswith(MARK + " "):
            close()
            kind, _, args = line[len(MARK) + 1:].partition(" ")
            if kind == "host":
                out["host"], section = args.strip(), None
            elif kind == "user":
                out["user"], section = args.strip(), None
            elif kind == "wsl_distro":
                out["wsl_distro"], section = args.strip(), None
            elif kind == "machine":
                out["machine"], section = args.strip(), None
            elif kind == "tmux_socket":
                out["tmux_socket"], section = args.strip(), None
            elif kind == "wsl":
                out["wsl"], section = args.strip(), None
            elif kind == "bus_device":
                out["bus_device"], section = args.strip(), None
            elif kind == "end":
                out["complete"], section = True, None
            else:
                section = (kind, args)
            body = []
        elif section is not None:
            body.append(line)
    close()
    return out


def screen_text(lines):
    """The panel's question text from screen lines: the last ones, long space runs cut."""
    return "\n".join(re.sub(r" {3,}", "  ", line) for line in lines[-CODEX_BLOCKER_LINES:])[-1500:]


def codex_blocker(title, screen):
    """The prompt text when a Codex pane waits for the person (its title or its last screen
    lines show an approval, question or trust prompt), else None."""
    bottom = [line.rstrip() for line in (screen or []) if line.strip()][-CODEX_BLOCKER_LINES:]
    text = "\n".join(bottom)
    low = text.lower()
    update = "update available" in low and low.endswith(("esc skip", "press enter to continue"))  # start-up picker
    if CODEX_TITLE_BLOCKED in (title or "") or update or any(b in low for b in CODEX_BLOCKERS):
        return screen_text(bottom) or "Codex waits for you (see the pane)."
    return None


def agy_screen_state(screen):
    """(state, detail, question) of an agy pane from its last screen lines, or None (no screen
    read yet). A prompt waits, the working footer or a spinner works, else idle."""
    if screen is None:
        return None
    lines = [line.rstrip() for line in screen if line.strip()]
    for words, last, detail in AGY_DIALOGS:
        if all(w in "\n".join(lines[-last:]).lower() for w in words):
            return states.WAITING, detail, screen_text(lines)
    whole = "\n".join(lines).lower()
    if "requesting permission for:" in whole and ("do you want to proceed?" in whole
                                                  or ("tab amend" in whole and "edit command" in whole)):
        return states.WAITING, "approve", screen_text(lines)  # before agy 1.1.28
    if AGY_WORKING_FOOTER.search("\n".join(lines[-2:]).lower()) or AGY_SPINNER.search("\n".join(lines[-12:])):
        return states.WORKING, "", None
    return states.IDLE, "", None


def build_rows(parsed, now):
    """key -> row for each tmux pane with an agent. A Claude row comes from Claude's own status
    file (status, folder, session ID, pane); a Codex row from the end of its session file; any
    other agent process in a pane from the pane title (Claude's glyph) only. A Codex pane whose
    title or screen shows a prompt waits (codex_blocker); an agy pane's state comes from its
    screen (agy_screen_state)."""
    table = parsed["ps"]
    children = {}
    for pid, row in table.items():
        children.setdefault(row[0], []).append(pid)
    panes = {p["pane_id"]: p for p in parsed["panes"] if PANE_RE.fullmatch(p["pane_id"])}
    shells = {}
    for p in panes.values():
        if p["pane_pid"].isdigit():
            shells[int(p["pane_pid"])] = p["pane_id"]

    def pane_of(pid):
        for _ in range(64):
            if pid in shells:
                return shells[pid]
            if pid not in table or table[pid][0] == pid:
                return None
            pid = table[pid][0]
        return None

    usage = {pid: row[:3] for pid, row in table.items()}
    found = {}  # pane -> row fields

    for info in parsed["claude"]:
        pid = info.get("pid")
        if not isinstance(pid, int) or pid not in table or info.get("entrypoint") == "sdk-cli":
            continue  # a stale file, or `claude -p`
        if agents.detect_agent(table[pid][3].rsplit("/", 1)[-1], table[pid][4]) != "claude":
            continue
        pane = pane_of(pid)
        if not pane:
            continue
        changed = info.get("statusUpdatedAt")
        sid = info.get("sessionId")
        found[pane] = {"agent": "claude", "pid": pid,
                       "state": agents.CLAUDE_STATUS.get(info.get("status"))
                                or agents.title_state(panes[pane]["pane_title"]),
                       "since": changed / 1000 if isinstance(changed, (int, float)) else now,
                       "cwd": info.get("cwd") if isinstance(info.get("cwd"), str) else "",
                       "agent_session": sid if isinstance(sid, str) and states.UUID_RE.fullmatch(sid) else None,
                       "name": info.get("name") if isinstance(info.get("name"), str) else "",
                       "name_source": info.get("nameSource") if isinstance(info.get("nameSource"), str) else ""}

    for c in parsed["codex"]:
        pane = pane_of(c["pid"])
        if not pane or pane in found:
            continue
        turn = states.codex_last_turn(None, text=c["tail"])
        seen = states.codex_seed_state(turn)
        if seen:
            state, detail, question = seen
        else:  # no turn record in the tail: a long turn still writes, an old file is idle
            state, detail, question = (states.WORKING if now - c["mtime"] < 120 else states.IDLE), "", None
        when = (turn or {}).get("completed_at") or (turn or {}).get("started_at") or c["mtime"] or now
        sid = Path(c["path"]).stem[-36:]
        valid_sid = sid if states.UUID_RE.fullmatch(sid) else None
        cname = parsed.get("codex_titles", {}).get(valid_sid) if valid_sid else None
        found[pane] = {"agent": "codex", "pid": c["pid"], "state": state, "detail": detail, "question": question,
                       "since": float(when) if isinstance(when, (int, float)) else now,
                       "cwd": panes[pane]["pane_current_path"], "path": c["path"],
                       "agent_session": valid_sid, "name": cname or "",
                       "resets_at": states.codex_resets_at(None, text=c["tail"]) if detail == "usage limit" else None,
                       "quota": quota.codex_quota(c["tail"], c["mtime"] or None),
                       "status": quota.codex_status(c["tail"], c["mtime"] or None)}

    for pane, p in panes.items():  # an agent with no status file (an older Claude, another agent)
        if pane in found or not p["pane_pid"].isdigit():
            continue
        todo, seen_pids = [int(p["pane_pid"])], set()
        while todo:
            pid = todo.pop(0)
            if pid in seen_pids or pid not in table:
                continue
            seen_pids.add(pid)
            agent = agents.detect_agent(table[pid][3].rsplit("/", 1)[-1], table[pid][4])
            if agent:
                # agy's state comes from its screen (agy_screen_state); do not feed agy 1.6.4
                # terminalTitle status glyphs (e.g. "🟢 project") into Claude's title_state().
                found[pane] = {"agent": agent, "pid": pid,
                               "state": states.IDLE if agent == "agy" else agents.title_state(p["pane_title"]),
                               "since": now, "cwd": p["pane_current_path"], "agent_session": None}
                break
            todo.extend(sorted(children.get(pid, [])))

    def is_self_or_descendant(pid, root):
        cur = pid
        for _ in range(32):
            if cur == root:
                return True
            if cur not in table or table[cur][0] == cur:
                return False
            cur = table[cur][0]
        return False

    agy_items = [a for a in parsed.get("agy", [])
                 if a["pid"] not in table
                 or agents.detect_agent(table[a["pid"]][3].rsplit("/", 1)[-1], table[a["pid"]][4]) == "agy"]
    for pane, f in found.items():
        if f["agent"] == "agy":
            exact = [a for a in agy_items if a["pid"] == f["pid"]]
            if exact:
                pick = exact[0]
            else:
                desc = [a for a in agy_items if is_self_or_descendant(a["pid"], f["pid"])]
                pick = desc[0] if len(desc) == 1 else None
            if pick and pick.get("conversation"):
                f["agent_session"], f["session_pid"] = pick["conversation"], pick["pid"]
                if pick["title"]:
                    f["name"] = pick["title"]
        if f["agent"] == "codex" and f["state"] in (states.WORKING, states.IDLE):
            question = codex_blocker(panes[pane]["pane_title"], parsed["screens"].get(pane))
            if question:
                f.update(state=states.WAITING, detail="approve", question=question, screen=True)
        elif f["agent"] == "agy":
            seen = agy_screen_state(parsed["screens"].get(pane))
            if seen:
                f.update(state=seen[0], detail=seen[1], question=seen[2], screen=True)

    rows = {}
    host = parsed["host"].split(".")[0]
    for pane, f in found.items():
        p = panes[pane]
        key = tmux_key(p["pid"], pane)
        if not key:
            continue
        title = agents.clean_name(p["pane_title"])
        if title.split(".")[0] == host or (f["agent"] == "agy" and title in AGY_TITLES):
            title = ""  # tmux's default title (the host name), or agy's fixed one
        cpu, mem = agents.tree_usage(usage, f["pid"], children)
        waiting = f["state"] == states.WAITING
        if f["agent"] in ("codex", "agy") or f.get("name_source") == "user":
            row_name = f.get("name") or title or Path(f["cwd"] or "?").name
        else:
            row_name = title or f.get("name") or Path(f["cwd"] or "?").name
        rows[key] = {"key": key, "pane": pane, "tmux_session": p["session_name"], "window": p["window_index"],
                     "pane_index": p["pane_index"],
                     "window_name": p["window_name"], "name": row_name,
                     "agent": f["agent"], "state": f["state"], "detail": f.get("detail", ""), "cwd": f["cwd"],
                     "question": f.get("question") if waiting else None,
                     "resets_at": f.get("resets_at") if waiting else None,
                     "since": f["since"], "agent_session": f.get("agent_session"), "path": f.get("path"),
                     "session_pid": f.get("session_pid", f["pid"]), "pane_pid": p["pane_pid"], "tmux_pid": p["pid"],
                     "blocked": f["agent"] == "codex" and bool(  # a prompt, also after a finished turn (done)
                         codex_blocker(p["pane_title"], parsed["screens"].get(pane))),
                     "screen_read": bool(parsed["screens"].get(pane)),
                     "screen_state": bool(f.get("screen")), "quota": f.get("quota"), "status": f.get("status"),
                     "cpu": cpu, "mem_mb": mem,
                     "active": p["pane_active"] == "1" and p["window_active"] == "1"
                               and p["session_attached"] not in ("", "0")}
    if bus.is_enabled():
        bus_info = bus.match_rows(
            list(rows), rows, parsed.get("bus") or [],
            slot_for=lambda k: f"tmux:{rows[k]['tmux_session']}:{rows[k]['window']}.{rows[k]['pane_index']}",
        )
        for k, info in bus_info.items():
            rows[k]["bus"] = info
    return rows


_SSH_ARG_FLAGS = set("BbcDeEFIiJLlmOopPQRSWw")
_MUX_ERR_RE = re.compile(r"mux_client_|ControlSocket|Control socket|muxserver|master.*dead", re.IGNORECASE)
_SOCK_ERR_RE = re.compile(r"Control socket connect\(([^)]+)\):")


def ssh_options(share):
    """Options added to an ssh connect command, each only when the command does not set it:
    no password prompt (the daemon has no terminal), a short connect timeout, server-alive probes
    so broken post-sleep TCP links fail fast, compression, and one shared connection (ControlMaster)
    for all scans and peeks (or explicit ControlMaster=no / ControlPath=none when disabled so
    ~/.ssh/config ControlMaster auto does not override share_connection=false)."""
    opts = {
        "BatchMode": "yes",
        "ConnectTimeout": "5",
        "ServerAliveInterval": "5",
        "ServerAliveCountMax": "2",
        "Compression": "yes",
    }
    if share:
        opts.update(ControlMaster="auto", ControlPath=f"{states.HOME}/ssh-%C", ControlPersist="120")
    else:
        opts.update(ControlMaster="no", ControlPath="none")
    return opts


def _parse_ssh_opt_key(opt_str: str) -> str | None:
    m = re.match(r"\s*([A-Za-z][A-Za-z0-9]*)\s*(?:=|\s|$)", opt_str or "")
    return m.group(1).lower() if m else None


def _configured_ssh_options(connect: list[str]) -> set[str]:
    """Option names (lowercased) explicitly configured via `-o` or short flags (`-C`, `-M`, `-S`) in `connect`."""
    configured: set[str] = set()
    i = 1
    while i < len(connect):
        tok = connect[i]
        if tok == "--":
            break
        if tok.startswith("-") and not tok.startswith("--") and len(tok) > 1:
            j = 1
            while j < len(tok):
                ch = tok[j]
                if ch == "o":
                    if j + 1 < len(tok):
                        val = tok[j + 1:]
                    elif i + 1 < len(connect):
                        i += 1
                        val = connect[i]
                    else:
                        val = ""
                    key = _parse_ssh_opt_key(val)
                    if key:
                        configured.add(key)
                    break
                if ch == "C":
                    configured.add("compression")
                    j += 1
                    continue
                if ch == "M":
                    configured.add("controlmaster")
                    j += 1
                    continue
                if ch == "S":
                    configured.add("controlpath")
                    if j + 1 == len(tok):
                        i += 1
                    break
                if ch in _SSH_ARG_FLAGS:
                    if j + 1 == len(tok):
                        i += 1
                    break
                j += 1
        i += 1
    return configured


def with_ssh_options(connect, share=True):
    if Path(connect[0]).name != "ssh":
        return list(connect)
    configured = _configured_ssh_options(connect)
    added = []
    for key, value in ssh_options(share).items():
        if key.lower() not in configured:
            added += ["-o", f"{key}={value}"]
    return [connect[0]] + added + connect[1:]


def _kill_process_group(proc):
    """Kill the entire process group of a `start_new_session=True` Popen."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass


def _kill_and_reap(proc):
    """Kill `proc`'s process group, close inherited pipes (so detached setsid descendants holding
    stdout/stderr never block EOF), and reap `proc` with a bounded wait."""
    _kill_process_group(proc)
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass
    try:
        proc.wait(timeout=2.0)
    except (subprocess.TimeoutExpired, OSError):
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=0.5)
        except (subprocess.TimeoutExpired, OSError):
            pass


IDLE_AFTER_S = 600.0  # ease remote scan interval after all rows are idle/done (or 0 rows) this long
IDLE_EASE_S = 300.0  # ramp smoothly from interval_s up to idle_interval_s over this window


def _norm_terminal(value, default="auto"):
    raw = value.strip().lower() if isinstance(value, str) else ""
    return raw if raw in REMOTE_TERMINALS else default


def _resolve_idle_interval(interval: float, raw_idle) -> float:
    """Target idle scan interval: adaptive `min(max(interval, 30), interval * 3)` by default,
    fixed `interval` when `raw_idle` is 0/False, or `max(interval, raw_idle)` when > 0."""
    if raw_idle is False:
        return interval
    if isinstance(raw_idle, (int, float)) and not isinstance(raw_idle, bool):
        return interval if raw_idle <= 0 else max(interval, float(raw_idle))
    return min(max(interval, 30.0), interval * 3.0)


class Host:
    """One remote host: a thread scans it each interval; peek and select run on request. On a trusted host
    (trusted.py), the panel's agent-bus actions and close run too."""
    can_act = True

    def __init__(self, cfg, log=None, default_terminal="auto", default_trust=False,
                 default_idle_interval=None, default_trusted_tags=None, default_permissions=None):
        self.name = cfg["name"]
        self.user_connect = list(cfg["connect"])
        raw_dev = cfg.get("device")
        self.configured_device = (
            raw_dev.strip() if isinstance(raw_dev, str) and NAME_RE.fullmatch(raw_dev.strip()) else None
        )
        self.bus_device = None
        self.share_connection = cfg.get("share_connection", True) is not False
        self._owned_home = Path(states.HOME)
        self.owns_mux = bool(
            self.share_connection
            and Path(self.user_connect[0]).name == "ssh"
            and not ({"controlpath", "controlmaster"} & _configured_ssh_options(self.user_connect))
        )
        self.connect = with_ssh_options(self.user_connect, self.share_connection)
        self._control_sock_cache = None
        self._ssh_dest_cache = None
        self._ssh_dest_ts = 0.0
        self._ssh_dest_for = None
        self._ssh_dest_non_ssh = False
        self._attach_dest_cache = None
        self._attach_dest_ts = 0.0
        self._attach_dest_for = None
        self._attach_dest_resolved = False
        self._attach_dest_row_dependent = False
        self._dest_resolver_ref = None
        self._dest_warm_ts = 0.0
        self.pane_sessions: dict[str, set[str]] = {}
        self.tmux_ts = 0.0
        self.tmux_host = ""
        self.tmux_user = ""
        self.scanned_wsl_distro = ""
        self.tmux_machine_id = ""
        self.tmux_socket_path = ""
        self.tmux_session_keys: dict[str, set[str]] = {}
        self.tmux_active_keys: dict[str, set[str]] = {}
        self._tracks_tmux_topology = False
        attach = cfg.get("attach")
        self.attach = attach if isinstance(attach, str) and attach else self.default_attach()
        self.terminal = _norm_terminal(cfg.get("terminal"), default=_norm_terminal(default_terminal))
        interval = cfg.get("interval_s", 5)
        self.interval = float(interval) if isinstance(interval, (int, float)) and not isinstance(interval, bool) and interval >= 1 else 5.0
        raw_idle = cfg["idle_interval_s"] if "idle_interval_s" in cfg else default_idle_interval
        self.idle_interval = _resolve_idle_interval(self.interval, raw_idle)
        self.current_interval = self.interval
        self._active_ts = 0.0
        self._touch_ts = 0.0
        self._scanned_once = False
        self.log = log or (lambda kind, **kw: None)
        self.trust_rule = cfg.get("trusted", default_trust)
        if not trusted.valid_rule(self.trust_rule):
            self.log("remote_trust", host=self.name, why='"trusted" must be true, false, "tailscale" or "tailscale-all"')
            self.trust_rule = False
        raw_tags = cfg.get("trusted_tags", default_trusted_tags)
        self.trusted_tags = (
            [t.strip() for t in raw_tags if isinstance(t, str) and t.strip()]
            if isinstance(raw_tags, list) else None
        )
        if "permissions" in cfg:
            raw_perms = cfg["permissions"]
            if not trusted.valid_permissions(raw_perms):
                self.log("remote_permissions", host=self.name, why='invalid "permissions"; falling back to "observe"')
                self.configured_permissions = trusted.PERMISSION_PRESETS["observe"]
            else:
                self.configured_permissions = trusted.parse_permissions(raw_perms, default="full")
        elif default_permissions is not None:
            if not trusted.valid_permissions(default_permissions):
                self.log("remote_permissions", host=self.name, why='invalid default "permissions"; falling back to "observe"')
                self.configured_permissions = trusted.PERMISSION_PRESETS["observe"]
            else:
                self.configured_permissions = trusted.parse_permissions(default_permissions, default="full")
        else:
            self.configured_permissions = trusted.PERMISSION_PRESETS["full"]
        self.trusted, self.trust_ts = False, 0.0  # the last check_trust, for the panel
        self.has_bus = False  # the bus command is installed there
        self.nodes = []  # its agent-bus nodes in the last scan, also those of sessions with no row
        self.rows, self.ts, self.online = {}, 0.0, False
        self.direct = False  # the host sees our ssh connections with their local address and port
        self.models, self.models_ts = {}, 0.0  # agent session -> model
        self.lock = threading.Lock()
        self._stopped = False
        self.stopped = threading.Event()
        self._wake = threading.Event()

    def config_signature(self):
        """Immutable tuple identifying this host's configuration for live `config.json` reconciliation."""
        return (
            type(self).__name__,
            self.name,
            self.configured_device,
            tuple(self.user_connect),
            self.share_connection,
            self.attach,
            self.terminal,
            self.interval,
            self.idle_interval,
            self.trust_rule,
            tuple(self.trusted_tags) if self.trusted_tags is not None else None,
            tuple(sorted(self.configured_permissions)),
            getattr(self, "wsl", None),
            getattr(self, "wsl_agents", True),
        )

    @property
    def effective_device(self) -> str:
        with self.lock:
            bdev = self.bus_device
        if isinstance(bdev, str) and bdev and bdev != "local":
            return bdev
        return self.configured_device or self.name

    def authorized_devices(self) -> set[str]:
        with self.lock:
            bdev = self.bus_device
            wdev = getattr(self, "wsl_bus_device", None)
        out = {self.name}
        if self.configured_device:
            out.add(self.configured_device)
        for d in (bdev, wdev):
            if isinstance(d, str) and d and d != "local":
                out.add(d)
        return out

    def known_pane_sessions(self) -> dict[str, str | None]:
        """Map known `pane_id` (`'%2'`) -> unique `tmux_session` (`'main'`), or `None` when `%2`
        appears in multiple linked/grouped sessions."""
        with self.lock:
            merged: dict[str, set[str]] = {}
            for pid_s, vals in (self.pane_sessions or {}).items():
                if isinstance(vals, set):
                    merged[pid_s] = set(vals)
                elif isinstance(vals, str) and vals:
                    merged[pid_s] = {vals}
            for r in (self.rows or {}).values():
                if isinstance(r, dict) and r.get("pane") and r.get("tmux_session"):
                    merged.setdefault(r["pane"], set()).add(r["tmux_session"])
        return {
            pid_s: (next(iter(snames)) if len(snames) == 1 else None)
            for pid_s, snames in merged.items()
            if snames
        }

    def fresh_tmux_topology(self, now=None) -> tuple[float, str, str, dict[str, set[str]], dict[str, set[str]]] | None:
        """Non-blocking `(tmux_ts, tmux_host, tmux_machine_id, session_keys, active_keys)` when fresh, else None."""
        now = time.time() if now is None else now
        with self.lock:
            max_age = max(3 * max(self.interval, self.current_interval), 30.0)
            if not self.tmux_ts or now - self.ts > max_age or now - self.tmux_ts > max_age:
                return None
            return (
                self.tmux_ts,
                self.tmux_host,
                self.tmux_machine_id,
                {s: set(ks) for s, ks in self.tmux_session_keys.items()},
                {s: set(ks) for s, ks in self.tmux_active_keys.items()},
            )

    def tmux_identity_for_pairing(self, now=None) -> tuple[bool, float, str, str, dict[str, set[str]], dict[str, set[str]]] | None:
        """Return `(is_fresh, tmux_ts, tmux_host, tmux_machine_id, session_keys, active_keys)` when
        fresh or still within the 60 s WSL pane-retention window (`LINUX_KEEP_S`), else None."""
        fresh = self.fresh_tmux_topology(now)
        if fresh is not None:
            return (True, *fresh)
        now = time.time() if now is None else now
        with self.lock:
            max_age = max(3 * max(self.interval, self.current_interval), 30.0)
            keep_age = max(max_age, 60.0)
            if not self.tmux_ts or now - self.ts > max_age or now - self.tmux_ts > keep_age:
                return None
            return (
                False,
                self.tmux_ts,
                self.tmux_host,
                self.tmux_machine_id,
                {s: set(ks) for s, ks in self.tmux_session_keys.items()},
                {},
            )

    def cached_ssh_destinations(self) -> set[tuple]:
        """Non-blocking snapshot of already-cached SSH destinations (zero subprocesses)."""
        with self.lock:
            return {d for d in (self._ssh_dest_cache, self._attach_dest_cache) if d is not None}

    def configured_ssh_endpoints(self, tmux_session: str = "") -> set[tuple]:
        """Non-blocking normalized `(host, port[, proxy])` endpoints from `user_connect` and `attach` (zero subprocesses)."""
        out: set[tuple] = set()
        primary = _ssh_argv_target_endpoint(self.user_connect)
        if primary:
            out.add(primary)
        att_argv, is_static = self._static_or_row_attach_argv(row=None)
        if is_static:
            att_ep = _ssh_argv_target_endpoint(att_argv)
            if att_ep:
                out.add(att_ep)
            return out
        probes = _session_row_probes(self, tmux_session=tmux_session)
        if probes:
            for rp in probes:
                r_argv, _ = self._static_or_row_attach_argv(row=rp)
                r_ep = _ssh_argv_target_endpoint(r_argv)
                if r_ep:
                    out.add(r_ep)
            return out
        if tmux_session:
            cmd_a = self.attach_command({"pane": "%1", "window": "1", "tmux_session": tmux_session})
            cmd_b = self.attach_command({"pane": "%2", "window": "2", "tmux_session": tmux_session})
            argv_a, _, _, rem_a = _parse_local_ssh_detail_full(cmd_a or "")
            argv_b, _, _, rem_b = _parse_local_ssh_detail_full(cmd_b or "")
            if argv_a and argv_a == argv_b and not _has_nested_remote_transport(rem_a) and not _has_nested_remote_transport(rem_b):
                s_ep = _ssh_argv_target_endpoint(argv_a)
                if s_ep:
                    out.add(s_ep)
        return out

    def _sync_dest_resolver_cache_locked(self, resolver) -> None:
        cur_conn = tuple(self.user_connect or ())
        cur_att = self.attach
        if (
            resolver is ssh_destination
            and self._dest_resolver_ref is not ssh_destination
        ):
            self._ssh_dest_cache = None
            self._ssh_dest_ts = 0.0
            self._ssh_dest_for = cur_conn
            self._ssh_dest_non_ssh = False
            self._attach_dest_cache = None
            self._attach_dest_ts = 0.0
            self._attach_dest_for = cur_att
            self._attach_dest_resolved = False
            self._attach_dest_row_dependent = False
            self._dest_resolver_ref = ssh_destination
            return
        if self._ssh_dest_for != cur_conn:
            self._ssh_dest_cache = None
            self._ssh_dest_ts = 0.0
            self._ssh_dest_non_ssh = False
            self._ssh_dest_for = cur_conn
        if self._attach_dest_for != cur_att:
            self._attach_dest_cache = None
            self._attach_dest_ts = 0.0
            self._attach_dest_resolved = False
            self._attach_dest_row_dependent = False
            self._attach_dest_for = cur_att

    def _static_or_row_attach_argv(self, row: dict | None = None) -> tuple[list[str] | None, bool]:
        """Return `(ssh_argv, is_row_independent)` for `self.attach` (rejecting nested remote `ssh` hops)."""
        if not (isinstance(self.attach, str) and self.attach.strip()):
            return None, True
        cmd_a = self.attach_command({"pane": "%1", "window": "1", "tmux_session": "__ah_probe_a__"})
        cmd_b = self.attach_command({"pane": "%2", "window": "2", "tmux_session": "__ah_probe_b__"})
        argv_a, _, _, rem_a = _parse_local_ssh_detail_full(cmd_a or "")
        argv_b, _, _, rem_b = _parse_local_ssh_detail_full(cmd_b or "")
        if _has_nested_remote_transport(rem_a) or _has_nested_remote_transport(rem_b):
            return None, True
        if argv_a == argv_b:
            return argv_a, True
        if isinstance(row, dict) and row.get("pane"):
            cmd_row = self.attach_command(row)
            argv_row, _, _, rem_row = _parse_local_ssh_detail_full(cmd_row or "")
            if _has_nested_remote_transport(rem_row):
                return None, False
            return argv_row, False
        return None, False

    def ssh_destination(self, dest_resolver=None, *, dest_cache: dict | None = None) -> tuple | None:
        resolver = ssh_destination if dest_resolver is None else dest_resolver
        prog = Path(self.user_connect[0]).name.lower() if self.user_connect else ""
        now_mono = time.monotonic()
        with self.lock:
            self._sync_dest_resolver_cache_locked(resolver)
            if resolver is ssh_destination:
                if self._ssh_dest_cache is not None and (
                    self._ssh_dest_ts == 0.0 or now_mono - self._ssh_dest_ts < TRUST_EVERY_S
                ):
                    return self._ssh_dest_cache
                if self._ssh_dest_non_ssh:
                    return None
                if prog not in ("ssh", "tailscale"):
                    self._ssh_dest_non_ssh = True
                    return None
        res = _resolve_argv_cached(resolver, self.user_connect, dest_cache)
        if resolver is ssh_destination and res is not None:
            now_done = time.monotonic()
            with self.lock:
                if self._dest_resolver_ref is resolver:
                    self._ssh_dest_cache = res
                    self._ssh_dest_ts = now_done
        return res

    def ssh_destinations(self, dest_resolver=None, row: dict | None = None, *, dest_cache: dict | None = None) -> set[tuple]:
        """Resolved SSH destinations for `user_connect` and any custom `attach` SSH route."""
        resolver = ssh_destination if dest_resolver is None else dest_resolver
        out = set()
        primary = self.ssh_destination(dest_resolver=resolver, dest_cache=dest_cache)
        if primary:
            out.add(primary)
        att_dest = None
        use_cached = False
        now_mono = time.monotonic()
        with self.lock:
            self._sync_dest_resolver_cache_locked(resolver)
            if (
                resolver is ssh_destination
                and self._attach_dest_resolved
                and (not self._attach_dest_row_dependent or row is None)
                and (self._attach_dest_ts == 0.0 or now_mono - self._attach_dest_ts < TRUST_EVERY_S)
            ):
                att_dest = self._attach_dest_cache
                use_cached = True
        if not use_cached:
            att_argv, is_static = self._static_or_row_attach_argv(row=row)
            now_done = time.monotonic()
            if not is_static:
                if resolver is ssh_destination:
                    with self.lock:
                        if self._dest_resolver_ref is resolver:
                            self._attach_dest_cache = None
                            self._attach_dest_ts = now_done
                            self._attach_dest_row_dependent = True
                            self._attach_dest_resolved = True
                if att_argv is not None:
                    att_dest = _resolve_argv_cached(resolver, att_argv, dest_cache)
            elif att_argv is None:
                if resolver is ssh_destination:
                    with self.lock:
                        if self._dest_resolver_ref is resolver:
                            self._attach_dest_cache = None
                            self._attach_dest_ts = now_done
                            self._attach_dest_row_dependent = False
                            self._attach_dest_resolved = True
            else:
                att_dest = _resolve_argv_cached(resolver, att_argv, dest_cache)
                if resolver is ssh_destination and att_dest is not None:
                    with self.lock:
                        if self._dest_resolver_ref is resolver:
                            self._attach_dest_cache = att_dest
                            self._attach_dest_ts = now_done
                            self._attach_dest_row_dependent = False
                            self._attach_dest_resolved = True
        if att_dest:
            out.add(att_dest)
        return out

    def warm_ssh_destinations(self) -> None:
        """Resolve and cache SSH destinations on the background scan thread with a 60 s refresh TTL."""
        now = time.monotonic()
        with self.lock:
            self._sync_dest_resolver_cache_locked(ssh_destination)
            primary_fresh = (
                self._ssh_dest_cache is not None
                and (self._ssh_dest_ts == 0.0 or now - self._ssh_dest_ts < TRUST_EVERY_S)
            ) or self._ssh_dest_non_ssh
            attach_fresh = self._attach_dest_resolved and (
                self._attach_dest_ts == 0.0 or now - self._attach_dest_ts < TRUST_EVERY_S
            )
            if primary_fresh and attach_fresh:
                return
            if self._dest_warm_ts and now - self._dest_warm_ts < TRUST_EVERY_S:
                return
            self._dest_warm_ts = now
        self.ssh_destinations()

    def touch(self, now=None):
        """Record recent panel interaction (peek, select, look, action) and snap back to `self.interval`."""
        ts = time.time() if now is None else float(now)
        with self.lock:
            self._touch_ts = ts
            self.current_interval = self.interval
        self._wake.set()

    def next_interval(self, now=None) -> float:
        """Current adaptive scan interval in seconds."""
        ts = time.time() if now is None else float(now)
        with self.lock:
            if self.idle_interval <= self.interval:
                self.current_interval = self.interval
                return self.interval
            if not self._scanned_once:
                self.current_interval = self.interval
                return self.interval
            if any(r.get("state") in (states.WORKING, states.WAITING) for r in self.rows.values()):
                self._active_ts = ts
                self.current_interval = self.interval
                return self.interval
            row_latest = max(
                (float(r["since"]) for r in self.rows.values()
                 if isinstance(r.get("since"), (int, float)) and not isinstance(r.get("since"), bool)
                 and r["since"] <= ts + 1.0),
                default=0.0,
            )
            candidates = [t for t in (self._active_ts, self._touch_ts, row_latest) if t > 0 and t <= ts + 1.0]
            last_active = max(candidates) if candidates else ts
            idle_for = ts - last_active
            if idle_for < IDLE_AFTER_S:
                self.current_interval = self.interval
                return self.interval
            span = self.idle_interval - self.interval
            frac = min(1.0, (idle_for - IDLE_AFTER_S + 60.0) / IDLE_EASE_S)
            nxt = round(self.interval + span * frac, 2)
            self.current_interval = min(self.idle_interval, max(self.interval, nxt))
            return self.current_interval

    def default_attach(self):
        """'ssh [options] -t HOST <tmux attach ...>' from an ssh connect command, else None."""
        if Path(self.user_connect[0]).name != "ssh":
            return None
        return shlex.join(self.user_connect[:-1] + ["-t", self.user_connect[-1]]) + " " + shlex.quote(ATTACH_TMUX)

    def _configured_control_path(self) -> str | None:
        """Raw ControlPath value in `self.connect` (`-S` or `-o ControlPath=...`), if present."""
        i = 1
        while i < len(self.connect):
            tok = self.connect[i]
            if tok == "--":
                break
            if tok == "-S" and i + 1 < len(self.connect):
                return self.connect[i + 1]
            if tok.startswith("-S") and len(tok) > 2:
                return tok[2:]
            if tok == "-o" and i + 1 < len(self.connect):
                opt = self.connect[i + 1]
                if _parse_ssh_opt_key(opt) == "controlpath":
                    return re.split(r"[\s=]+", opt.strip(), maxsplit=1)[1] if re.search(r"[\s=]", opt.strip()) else None
                i += 2
                continue
            if tok.startswith("-o") and len(tok) > 2:
                opt = tok[2:]
                if _parse_ssh_opt_key(opt) == "controlpath":
                    return re.split(r"[\s=]+", opt.strip(), maxsplit=1)[1] if re.search(r"[\s=]", opt.strip()) else None
            i += 1
        return None

    def _control_socket_path(self) -> Path | None:
        """Concrete path to the SSH ControlMaster socket file, expanding `%C` via `ssh -G` when needed."""
        if self._control_sock_cache is not None:
            return self._control_sock_cache
        if not self.share_connection or Path(self.connect[0]).name != "ssh":
            return None
        raw = self._configured_control_path()
        if raw and raw.lower() == "none":
            return None
        if raw and "%" not in raw:
            p = Path(raw).expanduser()
            self._control_sock_cache = p
            return p
        try:
            proc = subprocess.Popen(
                [self.connect[0], "-G", *self.connect[1:]],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError:
            return None
        try:
            out_b, _ = proc.communicate(timeout=3.0)
        except subprocess.TimeoutExpired:
            _kill_and_reap(proc)
            return None
        if proc.returncode != 0:
            return None
        for line in out_b.decode("utf-8", "replace").splitlines():
            key, _, val = line.partition(" ")
            if key.lower() == "controlpath":
                val = val.strip()
                if val and val.lower() != "none":
                    p = Path(val).expanduser()
                    self._control_sock_cache = p
                    return p
                return None
        return None

    @staticmethod
    def _unlink_if_socket(path: Path | None) -> bool:
        if path is None:
            return False
        try:
            st = os.lstat(path)
            if stat.S_ISSOCK(st.st_mode):
                path.unlink(missing_ok=True)
                return True
        except OSError:
            pass
        return False

    def _is_owned_control_socket(self, path: Path | None) -> bool:
        """True only when `path` is an agent-hover-managed ControlPath (`<HOME>/ssh-*`)."""
        if path is None or not path.name.startswith("ssh-"):
            return False
        for base in (self._owned_home, Path(states.HOME)):
            try:
                if path.parent.resolve() == base.resolve():
                    return True
            except OSError:
                if path.parent == base:
                    return True
        return False

    @property
    def control_path(self) -> Path | None:
        """Concrete owned ControlMaster socket path (`~/.agent-hover/ssh-*`), or None when unowned."""
        if not self.owns_mux:
            return None
        sock = self._control_socket_path()
        return sock if self._is_owned_control_socket(sock) else None

    def close_mux(self, unlink_on_fail=False):
        """Close the shared SSH ControlMaster (`ssh -O exit`) ONLY when `agent-hover` owns the
        ControlPath (`~/.agent-hover/ssh-*`). Never disconnects or unlinks user-managed sockets."""
        if not self.owns_mux or Path(self.connect[0]).name != "ssh":
            return
        sock = self.control_path
        if sock is None:
            return
        timed_out = False
        rc = None
        try:
            proc = subprocess.Popen(
                [self.connect[0], "-S", str(sock), "-O", "exit", *self.connect[1:]],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                start_new_session=True,
            )
        except OSError:
            proc = None
        if proc is not None:
            try:
                proc.communicate(timeout=3.0)
                rc = proc.returncode
            except subprocess.TimeoutExpired:
                timed_out = True
                _kill_and_reap(proc)
        if unlink_on_fail and (proc is None or timed_out or rc != 0):
            self._unlink_if_socket(sock)

    def _exec_remote(self, extra_args, input_bytes=None, timeout=20.0):
        """Run `self.connect + extra_args` in its own process group. On timeout, kills the whole
        process group, closes inherited pipes without hanging on detached descendants, and resets
        any wedged owned ControlMaster."""
        if self._stopped or self.stopped.is_set():
            return None, "host stopped"
        try:
            proc = subprocess.Popen(
                self.connect + list(extra_args),
                stdin=subprocess.PIPE if input_bytes is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as e:
            return None, str(e)
        try:
            out_b, err_b = proc.communicate(input=input_bytes, timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_and_reap(proc)
            if self.owns_mux:
                self.close_mux(unlink_on_fail=True)
            return None, ""
        err_text = err_b.decode("utf-8", "replace")
        if proc.returncode != 0 and self.owns_mux and _MUX_ERR_RE.search(err_text):
            self.close_mux(unlink_on_fail=True)
        out_text = out_b.decode("utf-8", "replace")
        return proc.returncode, out_text + ("" if proc.returncode == 0 else "\n" + err_text[-300:])

    def run(self, script, timeout=20.0):
        """(exit code, output) of a script run with sh on the host; code None on a timeout."""
        if self._stopped or self.stopped.is_set():
            return None, "host stopped"
        return self._exec_remote(["sh -c " + shlex.quote(script)], timeout=timeout)

    def _set_tmux_topology_locked(self, parsed: dict | None, tmux_ts: float) -> None:
        """Populate cached tmux server identity, pane-to-session map, and active keys under `self.lock`."""
        src = parsed if isinstance(parsed, dict) else {}
        panes_map: dict[str, set[str]] = {}
        sess_keys: dict[str, set[str]] = {}
        active_keys: dict[str, set[str]] = {}
        for p in (src.get("panes") or ()):
            if not isinstance(p, dict):
                continue
            pid_s, sname = p.get("pane_id"), p.get("session_name")
            if pid_s and sname:
                panes_map.setdefault(pid_s, set()).add(sname)
                tkey = tmux_key(p.get("pid"), pid_s)
                if tkey:
                    sess_keys.setdefault(sname, set()).add(tkey)
                    if (p.get("pane_active") == "1" and p.get("window_active") == "1"
                            and p.get("session_attached") not in ("", "0")):
                        active_keys.setdefault(sname, set()).add(tkey)
        self.pane_sessions = panes_map
        self.tmux_ts = float(tmux_ts) if parsed is not None else 0.0
        self.tmux_host = (src.get("host") or "").strip().lower()
        self.tmux_user = (src.get("user") or "").strip()
        self.scanned_wsl_distro = (src.get("wsl_distro") or "").strip().lower()
        self.tmux_machine_id = (src.get("machine") or "").strip().lower()
        self.tmux_socket_path = (src.get("tmux_socket") or "").strip()
        self.tmux_session_keys = sess_keys
        self.tmux_active_keys = active_keys
        self._tracks_tmux_topology = True

    def collect(self, models, screens, now):
        """Read the host once: (rows, or None without a full answer; models; exit code; output)."""
        bus_on = bus.is_enabled()
        tmux_query_ts = float(now)
        code, out = self.run(collect_script(models, screens, include_bus=bus_on))
        parsed = parse_output(out) if code == 0 else None
        if not parsed or not parsed["complete"]:
            return None, {}, code, out
        with self.lock:
            self._set_tmux_topology_locked(parsed, tmux_query_ts)
            if bus_on:
                self.has_bus, self.nodes = parsed["has_bus"], list(parsed["bus"])
                if parsed.get("bus_device"):
                    self.bus_device = parsed["bus_device"]
            else:
                self.has_bus, self.nodes = False, []
        return build_rows(parsed, now), parsed["models"], code, out

    def scan(self, now=None):
        """One scan: True if the host answered."""
        now = time.time() if now is None else now
        with self.lock:
            rows = list(self.rows.values())
            models_ts = self.models_ts
            known_models = set(self.models)
        want = [(r["agent"], r["agent_session"], r.get("path")) for r in rows if r.get("agent_session")]
        due = now - models_ts > MODEL_EVERY_S or any(r["agent_session"] not in known_models
                                                     for r in rows if r.get("agent_session"))
        screens = [r["pane"] for r in rows if r["agent"] in ("codex", "agy")]
        rows, models, code, out = self.collect(want if due else (), screens, now)
        if rows is None:
            with self.lock:
                was, self.online = self.online, False
                first_down = bool(was or not self.ts)
                if first_down:
                    self.ts = self.ts or -1.0
            if first_down:
                self.log("remote_down", host=self.name, code=code, out=out.strip()[-300:])
            return False
        with self.lock:
            for key, r in rows.items():  # a state seen on the screen lasts since the first scan that saw it
                old = self.rows.get(key)
                if r["screen_state"]:
                    same = (old and old.get("screen_state") and old["state"] == r["state"]
                            and old.get("agent_session") == r.get("agent_session")
                            and old.get("question") == r.get("question"))  # a new prompt: a new time
                    r["since"] = old["since"] if same else now
                elif old and r.get("synthetic_since"):
                    if (old.get("agent"), old.get("agent_session"), old.get("state")) == (
                        r.get("agent"), r.get("agent_session"), r.get("state")
                    ):
                        r["since"] = old["since"]
            for sid, mval in (models or {}).items():
                if mval:
                    self.models[sid] = mval
            if due:  # a session with no model line is asked again only at the next minute
                for _, sid, _ in want:
                    self.models[sid] = models.get(sid, self.models.get(sid))
                self.models_ts = now
            for r in rows.values():
                r["model"] = self.models.get(r.get("agent_session"))
            busy = any(r.get("state") in (states.WORKING, states.WAITING) for r in rows.values())
            if not self._scanned_once:
                self._scanned_once = True
                if busy or not rows:
                    self._active_ts = now
                else:
                    self._active_ts = max(
                        (float(r["since"]) for r in rows.values()
                         if isinstance(r.get("since"), (int, float)) and not isinstance(r.get("since"), bool)
                         and r["since"] <= now + 1.0),
                        default=now,
                    )
            else:
                changed = set(rows) != set(self.rows) or any(
                    (rows[k].get("state"), rows[k].get("agent_session"), rows[k].get("question"))
                    != (self.rows[k].get("state"), self.rows[k].get("agent_session"), self.rows[k].get("question"))
                    for k in rows
                )
                if busy or changed:
                    self._active_ts = now
                    self.current_interval = self.interval
            was, self.rows, self.ts, self.online = self.online, rows, now, True
        self.next_interval(now)
        if not was:
            self.log("remote_up", host=self.name, rows=len(rows))
        return True

    def check_trust(self):
        """Is the host trusted now? The scan thread asks each minute, and each action asks again."""
        with self.lock:
            if self._stopped or self.stopped.is_set():
                self.trusted = False
                return False
            rule = self.trust_rule
            tags = self.trusted_tags
        if not (self.can_act and rule):
            now = False
        elif rule is True:
            now = True
        elif rule == "tailscale" and tags is None:
            now = bool(trusted.in_tailnet(self.user_connect))
        else:
            try:
                now = bool(trusted.in_tailnet(self.user_connect, rule=str(rule), trusted_tags=tags))
            except TypeError:
                now = bool(trusted.in_tailnet(self.user_connect))
        ts = time.time()
        with self.lock:
            if self._stopped or self.stopped.is_set():
                self.trusted = False
                return False
            changed = now != self.trusted
            self.trusted, self.trust_ts = now, ts
        if changed:
            self.log("remote_trust", host=self.name, trusted=now, rule=rule)
        return now

    def look(self, screens=()):
        """(rows, agent-bus nodes) of the host right now, for a check before an action; None: no answer."""
        self.touch()
        bus_on = bus.is_enabled()
        code, out = self.run(collect_script((), screens, include_bus=bus_on))
        parsed = parse_output(out) if code == 0 else None
        if not parsed or not parsed["complete"]:
            return None
        now = time.time()
        rows = build_rows(parsed, now)
        with self.lock:
            old_rows = dict(self.rows)
        for key, r in rows.items():
            old = old_rows.get(key)
            if r["screen_state"]:
                same = (old and old.get("screen_state") and old["state"] == r["state"]
                        and old.get("agent_session") == r.get("agent_session")
                        and old.get("question") == r.get("question"))
                r["since"] = old["since"] if same else now
        return rows, (parsed["bus"] if bus_on else [])

    def script(self):
        return collect_script()

    def start(self):
        self.log("remote_start", host=self.name, connect=self.connect, script=self.script())
        threading.Thread(target=self._loop, name=f"remote-{self.name}", daemon=True).start()

    def _loop(self):
        fails = 0
        while not self.stopped.is_set():
            try:
                self.warm_ssh_destinations()
                with self.lock:
                    trust_ts = self.trust_ts
                if time.time() - trust_ts > TRUST_EVERY_S:
                    self.check_trust()
                ok = self.scan()
            except Exception as e:  # noqa: BLE001 - a parse bug must not end the scans
                self.log("remote_error", host=self.name, error=f"{type(e).__name__}: {e}"[:300])
                ok = False
            fails = 0 if ok else fails + 1
            wait_s = self.next_interval() if ok else min(self.interval * 2 ** fails, 120.0)
            self._wake.wait(wait_s)
            if not self.stopped.is_set():
                self._wake.clear()

    def mark_stopped(self):
        """Immediately halt scans and revoke trust in 0 ms before non-blocking mux teardown."""
        with self.lock:
            self._stopped = True
            self.trusted = False
        self.stopped.set()
        self._wake.set()

    def stop(self):
        self.mark_stopped()
        if self.owns_mux:
            self.close_mux(unlink_on_fail=True)

    def fresh_rows(self, now=None):
        """The last scan's rows, or {} when it is too old (host down)."""
        now = time.time() if now is None else now
        with self.lock:
            max_age = max(3 * max(self.interval, self.current_interval), 30.0)
            return dict(self.rows) if now - self.ts <= max_age else {}

    def fresh_nodes(self, now=None):
        """The last scan's agent-bus nodes, or [] when it is too old."""
        now = time.time() if now is None else now
        with self.lock:
            max_age = max(3 * max(self.interval, self.current_interval), 30.0)
            return list(self.nodes) if now - self.ts <= max_age else []

    def peek(self, pane):
        """The last screen lines of a pane (tmux capture-pane), or []."""
        self.touch()
        if not PANE_RE.fullmatch(str(pane)):
            return []
        self.log("remote_command", host=self.name, command=f"tmux capture-pane -p -J -t {pane}")
        code, out = self.run(f"tmux capture-pane -p -J -t {pane}", timeout=10)
        return [line.rstrip() for line in out.splitlines()] if code == 0 else []

    def select(self, pane):
        """Make the pane the current one of its tmux window and session (a click on its row).
        Returns True when tmux accepted the selection, False otherwise."""
        self.touch()
        if not PANE_RE.fullmatch(str(pane)):
            return False
        command = f"tmux select-window -t {pane} \\; select-pane -t {pane}"
        self.log("remote_command", host=self.name, command=command)
        code, _ = self.run(command, timeout=10)
        return code == 0

    def clients(self):
        """The host's tmux clients now (see parse_clients)."""
        code, out = self.run(CLIENTS_SCRIPT, timeout=10)
        return parse_clients(out) if code == 0 else []

    def client_snapshot(self):
        """Return `(identified_clients, unidentified_sessions_or_None)`.

        `unidentified_sessions_or_None` is `None` when the remote query failed (transient SSH error).
        Honors instance-level `host.clients` monkeypatches in tests.
        """
        if "clients" in self.__dict__:
            return self.clients(), set()
        code, out = self.run(CLIENTS_SCRIPT, timeout=10)
        if code != 0:
            return [], None
        is_direct = ssh_owns_end(parse_seen_end(out))
        with self.lock:
            self.direct = is_direct
        return parse_clients_detail(out)

    def attach_command(self, row):
        """The attach command for one row, or None (no "attach" for a non-ssh connect)."""
        if not self.attach or not PANE_RE.fullmatch(str(row.get("pane", ""))):
            return None
        window = str(row.get("window", ""))
        try:
            return self.attach.format(host=self.name, pane=row["pane"], window=window if window.isdigit() else "",
                                      session=shlex.quote(str(row.get("tmux_session", ""))))
        except (KeyError, IndexError, ValueError):
            return None


def herdr_remote_key(pane_id: str | None) -> str | None:
    """'herdr-w<N>-p<M>' key for remote Herdr pane 'w<N>:p<M>'."""
    pm = states.HERDR_PANE_ID_RE.fullmatch(str(pane_id or "").strip())
    return f"herdr-{pm.group(1)}-{pm.group(2)}" if pm else None


def build_herdr_remote_rows(
    snapshot: dict,
    now: float,
    *,
    prev_rows: dict[str, dict] | None = None,
    bus_nodes: list[dict] | None = None,
    read_pane_fn=None,
) -> dict[str, dict]:
    """Build remote `{key: row}` from a Herdr `SessionSnapshot` (`herdr --machine <label> api snapshot`)."""
    extra = [a for a in agents.AGENTS if a not in ("claude", "codex", "agy")]
    panes, focused_sid = herdr_cli.parse_snapshot(
        snapshot, Path("/remote/herdr.sock"), extra_agents=extra,
    )
    rows: dict[str, dict] = {}
    prev_map = prev_rows if isinstance(prev_rows, dict) else {}
    nodes = list(bus_nodes or ())
    slot_by_native: dict[tuple[str, str], str] = {}
    for n in nodes:
        if (
            isinstance(n, dict)
            and n.get("gone_at") is None
            and isinstance(n.get("kind"), str)
            and isinstance(n.get("native_id"), str)
            and isinstance(n.get("term_slot"), str)
            and n["term_slot"].startswith("herdr:")
        ):
            slot_by_native[(n["kind"], n["native_id"])] = n["term_slot"]
    for p in panes:
        if not p.agent:
            continue
        key = herdr_remote_key(p.pane_id)
        pm = states.HERDR_PANE_ID_RE.fullmatch(p.pane_id)
        if not key or not pm:
            continue
        prev = prev_map.get(key) if isinstance(prev_map.get(key), dict) else None
        raw_st_low = (p.agent_status or "").strip().lower()
        status_known = raw_st_low in ("idle", "done", "working", "blocked")
        mapped = herdr_cli.map_agent_status(p.agent_status) or states.IDLE
        same_session = bool(
            prev
            and prev.get("agent") == p.agent
            and prev.get("agent_session") == p.agent_session_id
        )
        prev_seq = prev.get("herdr_completion_seq") if same_session else None
        seq_bumped = (
            prev_seq is not None
            and p.completion_seq is not None
            and p.completion_seq > prev_seq
        )
        force_new_since = False
        if seq_bumped and mapped in (states.IDLE, states.DONE):
            mapped = states.DONE
            force_new_since = True
        elif same_session and prev.get("state") == states.DONE and not seq_bumped and mapped == states.IDLE:
            mapped = states.DONE
        is_blocked = raw_st_low == "blocked"
        waiting = mapped == states.WAITING
        question = None
        if waiting and callable(read_pane_fn):
            scr_lines = [ln for ln in (read_pane_fn(p.pane_id) or ()) if isinstance(ln, str) and ln.strip()]
            question = screen_text(scr_lines) if scr_lines else (
                prev.get("question") if (same_session and prev.get("state") == states.WAITING) else None
            )
        row_since = now
        if (
            not force_new_since
            and same_session
            and prev.get("state") == mapped
            and (not waiting or prev.get("question") == question)
            and isinstance(prev.get("since"), (int, float))
        ):
            row_since = float(prev["since"])
        title = agents.clean_name(p.title)
        if p.agent == "agy" and title in AGY_TITLES:
            title = ""
        row_name = title or Path(p.cwd or p.agent).name
        slot = slot_by_native.get((p.agent, p.agent_session_id)) if p.agent_session_id else None
        if slot and not slot.endswith(f":{p.pane_id}"):
            slot = None
        rows[key] = {
            "key": key,
            "pane": p.pane_id,
            "herdr_workspace_id": p.workspace_id,
            "herdr_tab_id": p.tab_id,
            "term_slot": slot,
            "tmux_session": p.workspace_label or p.workspace_id,
            "window": str(p.tab_num),
            "pane_index": pm.group(2)[1:],
            "window_name": p.tab_label,
            "name": row_name,
            "agent": p.agent,
            "state": mapped,
            "detail": "blocked" if waiting else "",
            "cwd": p.cwd,
            "question": question if waiting else None,
            "resets_at": None,
            "since": row_since,
            "synthetic_since": False,
            "herdr_completion_seq": p.completion_seq,
            "agent_session": p.agent_session_id,
            "path": p.agent_session_path,
            "blocked": is_blocked,
            "screen_read": status_known,
            "status_known": status_known,
            "screen_state": False,
            "quota": None,
            "status": None,
            "cpu": None,
            "mem_mb": None,
            "active": bool(p.focused or (focused_sid and p.sid == focused_sid)),
        }
    if bus.is_enabled() and nodes:
        bus_info = bus.match_rows(
            list(rows), rows, nodes,
            slot_for=lambda _k: None,
        )
        for k, info in bus_info.items():
            rows[k]["bus"] = info
    return rows


def valid_herdr_machine(value) -> bool:
    return (
        isinstance(value, str)
        and bool(value.strip())
        and not value.strip().startswith("-")
        and not any(ord(c) < 32 or ord(c) == 127 or c.isspace() for c in value.strip())
    )


class HerdrRemoteHost(Host):
    """Remote host backed by `herdr --machine <label> api snapshot` (zero tmux required)."""

    is_herdr = True

    def __init__(self, cfg, log=None, default_terminal="auto", default_trust=False,
                 default_idle_interval=None, default_trusted_tags=None, default_permissions=None):
        raw_machine = cfg.get("machine") if cfg.get("machine") is not None else cfg.get("name")
        if not valid_herdr_machine(raw_machine):
            raise ValueError(f'invalid Herdr "machine" selector: {raw_machine!r}')
        self.machine = str(raw_machine).strip()
        self.host_os = str(cfg.get("os") or "").strip().lower()
        minfo = herdr_cli.machine_info(self.machine)
        saved_target = (minfo.get("target") if isinstance(minfo, dict) else None) or ""
        saved_sess = (minfo.get("session") if isinstance(minfo, dict) else None) or "default"
        self._herdr_session = saved_sess.strip() if isinstance(saved_sess, str) and saved_sess.strip() else "default"
        eff_cfg = dict(cfg)
        raw_conn = eff_cfg.get("connect")
        self._explicit_connect = bool(
            isinstance(raw_conn, list) and raw_conn and all(isinstance(x, str) and x for x in raw_conn)
        )
        resolved_target = (saved_target.strip() if isinstance(saved_target, str) and saved_target.strip() else "") or self.machine
        if resolved_target.startswith("-"):
            raise ValueError(f"invalid Herdr SSH target: {resolved_target!r}")
        self._ssh_target = resolved_target
        if not self._explicit_connect:
            eff_cfg["connect"] = ["ssh", resolved_target]
        super().__init__(
            eff_cfg,
            log=log,
            default_terminal=default_terminal,
            default_trust=default_trust,
            default_idle_interval=default_idle_interval,
            default_trusted_tags=default_trusted_tags,
            default_permissions=default_permissions,
        )

    def config_signature(self):
        return (*super().config_signature(), self.machine, self.host_os, self._explicit_connect)

    @property
    def ssh_target_host(self) -> str:
        return self._ssh_target

    @property
    def herdr_session(self) -> str:
        return self._herdr_session

    def _machine_matches_connect(self, machine_target: str) -> bool:
        """True when `self.user_connect` (explicit or synthesized) targets the exact same endpoint as `machine_target`."""
        if not machine_target or machine_target.startswith("-"):
            return False
        m_dest = ssh_destination(["ssh", machine_target])
        c_dest = self.ssh_destination()
        if m_dest is not None and c_dest is not None:
            return _dest_network_route(m_dest) == _dest_network_route(c_dest) and m_dest[0] == c_dest[0]
        if (
            len(self.user_connect) == 2
            and Path(self.user_connect[0]).name.lower() == "ssh"
        ):
            return self.user_connect[1].strip().lower() == machine_target.strip().lower()
        return False

    def check_trust(self):
        """Verify trust against BOTH `self.machine`'s live saved Herdr target and `self.user_connect`."""
        with self.lock:
            if self._stopped or self.stopped.is_set():
                self.trusted = False
                return False
            rule = self.trust_rule
            tags = self.trusted_tags
        minfo = herdr_cli.machine_info(self.machine)
        live_target = (
            minfo.get("target").strip()
            if isinstance(minfo, dict) and isinstance(minfo.get("target"), str) and minfo.get("target").strip()
            else ""
        )
        if isinstance(minfo, dict) and isinstance(minfo.get("session"), str) and minfo.get("session").strip():
            self._herdr_session = minfo["session"].strip()
        if not (self.can_act and rule) or not live_target or not self._machine_matches_connect(live_target):
            now = False
        elif rule is True:
            self._ssh_target = live_target
            now = True
        else:
            m_connect = ["ssh", live_target]
            try:
                m_ok = bool(trusted.in_tailnet(m_connect, rule=str(rule), trusted_tags=tags))
            except TypeError:
                m_ok = bool(trusted.in_tailnet(m_connect))
            if m_ok and self._explicit_connect:
                try:
                    c_ok = bool(trusted.in_tailnet(self.user_connect, rule=str(rule), trusted_tags=tags))
                except TypeError:
                    c_ok = bool(trusted.in_tailnet(self.user_connect))
                now = m_ok and c_ok
            else:
                now = m_ok
            if now:
                self._ssh_target = live_target
        ts = time.time()
        with self.lock:
            if self._stopped or self.stopped.is_set():
                self.trusted = False
                return False
            changed = now != self.trusted
            self.trusted, self.trust_ts = now, ts
        if changed:
            self.log("remote_trust", host=self.name, trusted=now, rule=rule)
        return now

    def default_attach(self):
        cmd = ["herdr", "--remote", self._ssh_target]
        if self._herdr_session and self._herdr_session != "default" and not self._herdr_session.startswith("-"):
            cmd.extend(["--session", self._herdr_session])
        return shlex.join(cmd)

    def attach_command(self, row):
        if not self.attach or not states.HERDR_PANE_ID_RE.fullmatch(str(row.get("pane", ""))):
            return None
        window = str(row.get("window", ""))
        try:
            return self.attach.format(
                host=self.name,
                machine=shlex.quote(self.machine),
                pane=row["pane"],
                window=window if window.isdigit() else "",
                session=shlex.quote(str(row.get("tmux_session", ""))),
            )
        except (KeyError, IndexError, ValueError):
            return None

    def script(self):
        return f"herdr --machine {shlex.quote(self.machine)} api snapshot\n"

    def _probe_remote_bus(self) -> tuple[bool, list[dict], str]:
        """Best-effort read-only `agent-bus` node snapshot over SSH on POSIX hosts (never fails Herdr scan)."""
        if not bus.is_enabled() or self.host_os == "windows":
            return False, [], ""
        probe_sh = "\n".join([
            f"S={MARK}",
            '[ -n "$(PATH="$HOME/.local/bin:$PATH" command -v bus)" ] && echo "$S hasbus"',
            BUS_PART,
            'echo "$S end"',
        ])
        code, out = self.run(probe_sh, timeout=8.0)
        parsed = parse_output(out) if code == 0 else None
        if not parsed or not parsed["complete"]:
            return False, [], ""
        return bool(parsed["has_bus"]), list(parsed["bus"]), str(parsed.get("bus_device") or "")

    def collect(self, models, screens, now):
        _ = (models, screens)
        snap, code, err = herdr_cli.machine_snapshot(self.machine, timeout=15.0)
        if snap is None:
            return None, {}, code, err
        has_bus, bus_nodes, bdev = self._probe_remote_bus()
        with self.lock:
            prev_rows = dict(self.rows)
        rows = build_herdr_remote_rows(
            snap,
            now,
            prev_rows=prev_rows,
            bus_nodes=bus_nodes,
            read_pane_fn=lambda pid: herdr_cli.machine_pane_read(self.machine, pid, lines=25, timeout=5.0),
        )
        with self.lock:
            self.has_bus = has_bus
            self.nodes = bus_nodes
            if bdev:
                self.bus_device = bdev
        return rows, {}, 0, ""

    def look(self, screens=()):
        _ = screens
        self.touch()
        now = time.time()
        snap, _, _ = herdr_cli.machine_snapshot(self.machine, timeout=15.0)
        if snap is None:
            return None
        _, bus_nodes, _ = self._probe_remote_bus()
        with self.lock:
            prev_rows = dict(self.rows)
        rows = build_herdr_remote_rows(snap, now, prev_rows=prev_rows, bus_nodes=bus_nodes)
        return rows, bus_nodes

    def peek(self, pane):
        self.touch()
        if not states.HERDR_PANE_ID_RE.fullmatch(str(pane or "")):
            return []
        self.log("remote_command", host=self.name, command=f"herdr --machine {self.machine} pane read {pane}")
        return herdr_cli.machine_pane_read(self.machine, str(pane), lines=60, timeout=10.0)

    def select(self, pane):
        self.touch()
        p_str = str(pane or "").strip()
        if not states.HERDR_PANE_ID_RE.fullmatch(p_str):
            return False
        ws_id, tab_id, has_ag = "", "", True
        with self.lock:
            for r in self.rows.values():
                if r.get("pane") == p_str:
                    ws_id = str(r.get("herdr_workspace_id") or "")
                    tab_id = str(r.get("herdr_tab_id") or "")
                    has_ag = bool(r.get("agent"))
                    break
        self.log("remote_command", host=self.name, command=f"herdr --machine {self.machine} agent focus {p_str}")
        return herdr_cli.machine_focus_pane(
            self.machine, p_str, workspace_id=ws_id, tab_id=tab_id, has_agent=has_ag, timeout=10.0,
        )

    def clients(self):
        return []

    def client_snapshot(self):
        return [], set()


def load_hosts(config, log=None, start=False):
    """Hosts from config.json "remote": {"hosts": [...]}. A tmux/Windows host needs a "name" and a "connect"
    command; a `"type": "herdr"` host needs a "name" (with optional `"machine"` and `"connect"`)."""
    from agent_hover import windows_host  # it imports this module
    remote = config.get("remote") if isinstance(config.get("remote"), dict) else {}
    default_terminal = _norm_terminal(remote.get("terminal"), default="auto")
    default_idle_interval = remote.get("idle_interval_s")
    default_trusted_tags = remote.get("trusted_tags")
    say = log or (lambda kind, **kw: print(kind, kw, file=sys.stderr))
    if "permissions" in remote:
        raw_remote_perms = remote["permissions"]
        if not trusted.valid_permissions(raw_remote_perms):
            say("remote_permissions", host="*", why='invalid "remote.permissions"; falling back to "observe"')
            default_permissions = "observe"
        else:
            default_permissions = raw_remote_perms
    else:
        default_permissions = None
    hosts, names = [], set()
    for cfg in remote.get("hosts") or []:
        if not isinstance(cfg, dict) or cfg.get("enabled", True) is False:
            continue
        name, connect = cfg.get("name"), cfg.get("connect")
        raw_type = str(cfg.get("type") or "tmux").strip().lower()
        if raw_type not in HOST_TYPES:
            say("remote_skip", why="bad host type", name=str(name)[:64])
            continue
        is_herdr = raw_type == "herdr"
        if not (isinstance(name, str) and NAME_RE.fullmatch(name) and name not in names):
            say("remote_skip", why="bad or repeated name", name=str(name)[:64])
            continue
        if is_herdr:
            raw_machine = cfg.get("machine") if cfg.get("machine") is not None else name
            if not valid_herdr_machine(raw_machine):
                say("remote_skip", why="bad herdr machine", name=name)
                continue
            if connect is not None and not (
                isinstance(connect, list) and connect and all(isinstance(x, str) and x for x in connect)
            ):
                say("remote_skip", why="bad connect command", name=name)
                continue
        else:
            if not (isinstance(connect, list) and connect and all(isinstance(x, str) and x for x in connect)):
                say("remote_skip", why="no connect command", name=name)
                continue  # no connect command, no connection
        windows = cfg.get("os") == "windows"
        if windows and not is_herdr and not windows_host.valid_wsl(cfg.get("wsl")):
            say("remote_skip", why="bad wsl name", name=name)
            continue
        if "wsl_agents" in cfg and not isinstance(cfg["wsl_agents"], bool):
            say("remote_skip", why="bad wsl_agents value", name=name)
            continue
        names.add(name)
        kind = HerdrRemoteHost if is_herdr else (windows_host.WindowsHost if windows else Host)
        hosts.append(kind(cfg, log=log, default_terminal=default_terminal,
                          default_trust=remote.get("trusted", False),
                          default_idle_interval=default_idle_interval,
                          default_trusted_tags=default_trusted_tags,
                          default_permissions=default_permissions))
    if start:
        for h in hosts:
            h.start()
    return hosts


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("action", choices=["script", "check"])
    p.add_argument("name", nargs="?")
    args = p.parse_args()
    host = next((h for h in load_hosts(states.load_config()) if h.name == args.name), None) if args.name else None
    if args.action == "script" and (host or not args.name):
        print(host.script() if host else collect_script())
        return
    if host is None:
        sys.exit(f'No host "{args.name}" in {states.HOME / "config.json"} "remote": {{"hosts": [...]}}')
    if not host.scan() or not host.scan(time.time()):  # the second scan reads the models
        sys.exit(f"{host.name}: no answer (see the command above, or run it by hand)")
    print(f"{host.name}: {len(host.rows)} agent pane(s); connect: {shlex.join(host.connect)}")
    for r in host.rows.values():
        print(f"  {r['tmux_session']}:{r['window']} {r['pane'] or '-':<5} {r['agent']:<7} {r['state']:<8} "
              f"{r['name'][:40]:<40} {r.get('model') or ''}")
    first = next((r for r in host.rows.values() if r["pane"]), None)
    print(f"trusted: {'yes' if host.check_trust() else 'no'} (rule: {json.dumps(host.trust_rule)})")
    print(f"attach: {host.attach_command(first) if first else host.attach}")


if __name__ == "__main__":
    main()
