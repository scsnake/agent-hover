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
import json
import os
import re
import shlex
import signal
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

from agent_hover import agents, bus, quota, states, trusted

NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}")
PANE_RE = re.compile(r"%\d+")
KEY_RE = re.compile(r"tmux-(\d+)-(\d+)|win-(?:(?:claude|codex|agy)-)?(\d+)")  # win-*: Windows session outside tmux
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


def match_tabs(clients, local, tmux_session):
    """All local ttys where a tmux client of `tmux_session` runs (in client order, deduplicated).

    Pass `local` containing all local ssh ttys (`local_ssh_ends(None)`) when multiple terminals run
    so shared ControlMaster connections disambiguate by ssh session age (`AGE_SLACK_S`).
    """
    out = []
    for session, ip, port, age in clients:
        if session != tmux_session:
            continue
        end = (ip, port)
        tabs = {tty: ends[end] for tty, ends in local.items() if end in ends}
        tty = None
        if len(tabs) == 1 and sum((c[1], c[2]) == end for c in clients) == 1:
            tty = next(iter(tabs))
        else:
            near = [(abs(a - age), t) for t, a in tabs.items()
                    if age is not None and a is not None and abs(a - age) <= AGE_SLACK_S]
            if near:
                tty = min(near)[1]
        if tty and tty not in out:
            out.append(tty)
    return out


def runs_elsewhere(host, tty, clients, unidentified, local, tmux_session):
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
    # The host sees our connections unchanged, and the pane uses the same route: the pane's
    # connection would be in the list. A custom "attach" can take another route.
    return host.direct and host.attach == host.default_attach() and not any((ip, port) in ends for _, ip, port, _ in ours)


def match_tab(clients, local, tmux_session):
    """The tty of the local tab where a tmux client of this session runs, or None. A client
    matches the tab whose ssh has the client's connection. When several tabs (one ControlMaster)
    or several clients share that connection: the tab whose ssh age is closest to the age of the
    client's ssh session, within AGE_SLACK_S."""
    found = match_tabs(clients, local, tmux_session)
    return found[0] if found else None


def _local_os_user() -> str:
    try:
        import pwd
        return pwd.getpwuid(os.getuid()).pw_name
    except Exception:  # noqa: BLE001
        return os.environ.get("USER") or ""


def ssh_destination(connect: list[str]) -> tuple[str, str, str] | None:
    """Resolved `(user, hostname, port)` from `ssh -G` (or `tailscale ssh`), or None."""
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
    return (user, host, port) if host else None


_TMUX_TARGET_RE = re.compile(r"\btmux\b.*?\b(?:attach(?:-session)?|new(?:-session)?|a)\b.*?-(?:t|s)\s+([^\s;\"'\\]+)")
_TMUX_WORD_RE = re.compile(r"\btmux\b")


def _parse_local_ssh_detail(args_str: str) -> tuple[list[str] | None, str | None, bool]:
    """Parse a local TTY's foreground command into `(ssh_connect_argv, explicit_tmux_target, has_tmux)`."""
    raw = (args_str or "").strip()
    if not raw:
        return None, None, False
    try:
        words = shlex.split(raw)
    except ValueError:
        words = raw.split()
    if not words:
        return None, None, False
    idx = 0
    if Path(words[0]).name == "env":
        idx = 1
        while idx < len(words) and (words[idx].startswith("-") or "=" in words[idx]):
            if words[idx] == "--":
                idx += 1
                break
            idx += 1
        if idx >= len(words):
            return None, None, False
    first_base = Path(words[idx]).name.lstrip("-")
    if first_base in SHELLS and idx + 1 < len(words) and not words[idx + 1].startswith("-"):
        idx += 1
        first_base = Path(words[idx]).name
    if first_base == "wez-ssh":
        # `wez-ssh [ssh-opts] <host> [tmux_session]` (tmux wrapper script)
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
                if tok[-1] in _SSH_ARG_FLAGS and len(tok) == 2 and i + 1 < len(words):
                    i += 1
                    ssh_args.append(words[i])
                i += 1
                continue
            pos.append(tok)
            i += 1
        if not pos:
            return None, None, False
        ssh_args.append(pos[0])
        sess = pos[1] if len(pos) >= 2 and not pos[1].startswith("-") else None
        return ssh_args, sess, True
    if first_base == "tailscale" and idx + 2 < len(words) and words[idx + 1] == "ssh":
        # `tailscale ssh [opts] [user@]host [remote_cmd...]`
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
        if i >= len(words):
            return None, None, False
        rem_cmd = " ".join(words[i + 1:])
        has_tmux = bool(_TMUX_WORD_RE.search(rem_cmd))
        m = _TMUX_TARGET_RE.search(rem_cmd)
        target_tok = m.group(1).strip("'\"") if m else None
        if target_tok and ":" in target_tok and not target_tok.startswith("%"):
            target_tok = target_tok.split(":", 1)[0]
        return words[idx:i + 1], target_tok, has_tmux
    if first_base in ("ssh", "autossh"):
        if first_base == "autossh":
            # Strip autossh's `-M port` monitor flag before passing to `ssh -G`.
            cleaned = ["ssh"]
            i = idx + 1
            while i < len(words):
                if words[i] == "-M" and i + 1 < len(words):
                    i += 2
                    continue
                if words[i] in ("-f", "-N"):
                    i += 1
                    continue
                cleaned.append(words[i])
                i += 1
            words_ssh = cleaned
        else:
            words_ssh = ["ssh", *words[idx + 1:]]
        ssh_only = [words_ssh[0]]
        dest_found = False
        rem_tokens = []
        i = 1
        while i < len(words_ssh):
            tok = words_ssh[i]
            if dest_found:
                rem_tokens.append(tok)
                i += 1
                continue
            if tok == "--":
                i += 1
                if i < len(words_ssh):
                    ssh_only.append(words_ssh[i])
                    dest_found = True
                    rem_tokens.extend(words_ssh[i + 1:])
                break
            if tok.startswith("-") and len(tok) > 1:
                ssh_only.append(tok)
                if len(tok) == 2 and tok[1] in _SSH_ARG_FLAGS and i + 1 < len(words_ssh):
                    i += 1
                    ssh_only.append(words_ssh[i])
                i += 1
                continue
            ssh_only.append(tok)
            dest_found = True
            i += 1
        if not dest_found:
            return None, None, False
        rem_cmd = " ".join(rem_tokens)
        has_tmux = bool(_TMUX_WORD_RE.search(rem_cmd))
        m = _TMUX_TARGET_RE.search(rem_cmd)
        target_tok = m.group(1).strip("'\"") if m else None
        if target_tok and ":" in target_tok and not target_tok.startswith("%"):
            target_tok = target_tok.split(":", 1)[0]
        return ssh_only, target_tok, has_tmux
    return None, None, False


def parse_local_ssh_command(args_str: str) -> tuple[list[str] | None, str | None]:
    """Parse a local TTY's foreground command (`ssh ...`, `wez-ssh ...`, `autossh ...`) into
    `(ssh_connect_argv, explicit_tmux_target_or_None)`."""
    ssh_argv, target_tok, _ = _parse_local_ssh_detail(args_str)
    return ssh_argv, target_tok


def local_tty_commands(ttys: set[str]) -> dict[str, list[str]]:
    """Map `{tty: [foreground_args, ...]}` for the given `/dev/ttys*` paths (one `ps` call)."""
    shorts = {t.removeprefix("/dev/"): t for t in ttys if isinstance(t, str) and t.startswith("/dev/")}
    if not shorts:
        return {}
    try:
        out = subprocess.run(["ps", "-axo", "tty=,stat=,args="], check=False, capture_output=True,
                             text=True, timeout=3).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    by_tty: dict[str, list[str]] = {}
    fallback: dict[str, list[str]] = {}
    for line in out.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) < 3 or parts[0] not in shorts or "Z" in parts[1]:
            continue
        full_tty = shorts[parts[0]]
        if "+" in parts[1]:
            by_tty.setdefault(full_tty, []).append(parts[2])
        else:
            fallback.setdefault(full_tty, []).append(parts[2])
    for t, cmds in fallback.items():
        by_tty.setdefault(t, cmds)
    return by_tty


def fallback_target_ttys(
    host,
    tmux_session: str,
    tty_titles: dict[str, str],
    all_attached: set[str] | None,
    other_matched: set[str],
    row_pane: str = "",
    dest_resolver=ssh_destination,
    tty_cmds_fn=local_tty_commands,
    tagged_ttys: set[str] | None = None,
) -> list[str]:
    """Portproxy / NAT fallback when `SSH_CONNECTION` IP:port was rewritten (e.g. Windows `:2222`
    `portproxy` into WSL2): match a single unambiguous local pane running `ssh`/`wez-ssh` whose
    resolved `ssh -G` `(hostname, port)` and `tmux` invocation (or pane tag) match the clicked row."""
    if not tmux_session or all_attached is None or tmux_session not in all_attached:
        return []
    host_dest = host.ssh_destination(dest_resolver=dest_resolver) if hasattr(host, "ssh_destination") else dest_resolver(getattr(host, "user_connect", []))
    if not host_dest:
        return []
    candidates = {t for t in tty_titles if t and t not in (other_matched or set())}
    if not candidates:
        return []
    cmds_by_tty = tty_cmds_fn(candidates)
    dest_cache: dict[tuple[str, ...], tuple[str, str] | None] = {}
    explicit_hits: list[str] = []
    implicit_hits: list[str] = []
    sess_pat = re.compile(rf"(?:^|[\s\[\(❐:])({re.escape(tmux_session)})(?:$|[\s\]\):])")
    tagged_set = set(tagged_ttys or ())

    for tty in sorted(candidates):
        cmds = cmds_by_tty.get(tty) or []
        matched_dest = False
        has_tmux_evidence = tty in tagged_set
        explicit_match = False
        wrong_session = False
        for cmd_str in cmds:
            ssh_argv, target_tok, cmd_has_tmux = _parse_local_ssh_detail(cmd_str)
            if not ssh_argv:
                continue
            key = tuple(ssh_argv)
            if key not in dest_cache:
                dest_cache[key] = dest_resolver(ssh_argv)
            if dest_cache[key] != host_dest:
                continue
            matched_dest = True
            if cmd_has_tmux:
                has_tmux_evidence = True
            if target_tok:
                if target_tok == tmux_session or (row_pane and target_tok == row_pane):
                    explicit_match = True
                else:
                    wrong_session = True
        if not matched_dest or not has_tmux_evidence or wrong_session:
            continue
        title = tty_titles.get(tty) or ""
        if explicit_match or tty in tagged_set or sess_pat.search(title):
            explicit_hits.append(tty)
        elif len(all_attached) == 1:
            implicit_hits.append(tty)

    if len(explicit_hits) == 1:
        return explicit_hits
    if not explicit_hits and len(implicit_hits) == 1:
        return implicit_hits
    return []


def collect_script(models=(), screens=()):
    """The read-only script for one scan. models: ("claude" | "codex", session ID, file or None)
    whose model line to read this time (once a minute). screens: tmux panes whose last screen
    lines to read (the Codex panes of the last scan)."""
    fmt = SEP.join("#{%s}" % f for f in FIELDS)
    lines = [f"S={MARK}",
             'echo "$S host $(hostname)"',
             'echo "$S panes"', f"tmux list-panes -a -F {shlex.quote(fmt)} 2>/dev/null",
             # Agent detection needs only the first two words of each command line.
             'echo "$S ps"', "ps -A -o pid=,ppid=,pcpu=,rss=,comm=,args= 2>/dev/null | awk '{print $1,$2,$3,$4,$5,$6,$7}'",
             'for f in "$HOME"/.claude/sessions/*.json; do [ -f "$f" ] && { echo "$S claude"; cat "$f"; echo; }; done',
             CODEX_PART.replace("TAIL", str(CODEX_TAIL)),
             CODEX_INDEX_PART,
             AGY_PART,
             '[ -n "$(PATH="$HOME/.local/bin:$PATH" command -v bus)" ] && echo "$S hasbus"',
             BUS_PART]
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
    out = {"host": "", "panes": [], "ps": {}, "claude": [], "codex": [], "codex_titles": {}, "agy": [],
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
    bus_info = bus.match_rows(
        list(rows), rows, parsed.get("bus") or [],
        slot_for=lambda k: f"tmux:{rows[k]['tmux_session']}:{rows[k]['window']}.{rows[k]['pane_index']}",
    )
    for k, info in bus_info.items():
        rows[k]["bus"] = info
    return rows


_SSH_ARG_FLAGS = set("bcDeFIiJLlmOopQRSWw")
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

    def ssh_destination(self, dest_resolver=ssh_destination) -> tuple[str, str] | None:
        if dest_resolver is ssh_destination and self._ssh_dest_cache is not None:
            return self._ssh_dest_cache
        res = dest_resolver(self.user_connect)
        if dest_resolver is ssh_destination:
            self._ssh_dest_cache = res
        return res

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

    def collect(self, models, screens, now):
        """Read the host once: (rows, or None without a full answer; models; exit code; output)."""
        code, out = self.run(collect_script(models, screens))
        parsed = parse_output(out) if code == 0 else None
        if not parsed or not parsed["complete"]:
            return None, {}, code, out
        with self.lock:
            self.has_bus, self.nodes = parsed["has_bus"], list(parsed["bus"])
            if parsed.get("bus_device"):
                self.bus_device = parsed["bus_device"]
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
        code, out = self.run(collect_script((), screens))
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
        return rows, parsed["bus"]

    def script(self):
        return collect_script()

    def start(self):
        self.log("remote_start", host=self.name, connect=self.connect, script=self.script())
        threading.Thread(target=self._loop, name=f"remote-{self.name}", daemon=True).start()

    def _loop(self):
        fails = 0
        while not self.stopped.is_set():
            try:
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


def load_hosts(config, log=None, start=False):
    """Hosts from config.json "remote": {"hosts": [...]}. A host needs a "name" and a "connect"
    command; without them it is skipped, and nothing connects. None by default."""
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
        if not (isinstance(name, str) and NAME_RE.fullmatch(name) and name not in names):
            say("remote_skip", why="bad or repeated name", name=str(name)[:64])
            continue
        if not (isinstance(connect, list) and connect and all(isinstance(x, str) and x for x in connect)):
            say("remote_skip", why="no connect command", name=name)
            continue  # no connect command, no connection
        windows = cfg.get("os") == "windows"
        if windows and not windows_host.valid_wsl(cfg.get("wsl")):
            say("remote_skip", why="bad wsl name", name=name)
            continue
        names.add(name)
        kind = windows_host.WindowsHost if windows else Host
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
