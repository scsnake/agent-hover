"""Trusted devices: remote hosts where the panel can act as on this Mac (agent-bus teams, close a session).

A host is trusted only by config.json: "trusted": true for a host, or "trusted": "tailscale" (for a host, or
in "remote" for all of them) = its ssh target is a device of the person's own tailnet now. A tailnet can also
have phones, a NAS or the devices of other people: a device that is not in "remote.hosts" is never trusted.
Trust goes one way: this Mac acts on the host through its "connect" command. The host gets no new right here.
"""
import json
import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path

from agent_hover import bus

TAILSCALE = ("/opt/homebrew/bin/tailscale", "/usr/local/bin/tailscale",
             "/Applications/Tailscale.app/Contents/MacOS/Tailscale")
BUS_TIMEOUT_S = 30.0
NOT_SYNCED = "is not a live remote orchestrator"  # agent-bus: this device does not know the lead yet
# `bus` is often not on the PATH of an ssh command (uv installs it in ~/.local/bin).
FIND_BUS = ('PATH="$HOME/.local/bin:$PATH"; export PATH; '
            'command -v bus >/dev/null 2>&1 || { echo "agent-bus is not installed on this host"; exit 127; }; ')


def valid_rule(value) -> bool:
    return value is True or value is False or value == "tailscale"


def _output(cmd):
    try:
        r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return ""
    return r.stdout if r.returncode == 0 else ""


def tailnet_addresses(status_json: str) -> set[str]:
    """The names and IPs of the devices of this tailnet, from `tailscale status --json`. Not the devices
    that another tailnet shares with this one."""
    try:
        data = json.loads(status_json)
        if data["BackendState"] != "Running":
            return set()
        suffix = "." + data["CurrentTailnet"]["MagicDNSSuffix"]
        out = set()
        for p in (data.get("Peer") or {}).values():
            name = p["DNSName"].rstrip(".").lower()
            if name.endswith(suffix) and not p.get("ShareeNode"):
                out.add(name)
                out.update(p.get("TailscaleIPs") or [])
        return out
    except (ValueError, KeyError, TypeError, AttributeError):
        return set()


def ssh_target(config_text: str) -> str | None:
    """The host name in the output of `ssh -G`. None through a jump host or a proxy command: the name is
    then looked up on another machine."""
    got = {}
    for line in config_text.splitlines():
        key, _, value = line.partition(" ")
        got.setdefault(key.lower(), value.strip())
    if any(got.get(k, "none") != "none" for k in ("proxyjump", "proxycommand")):
        return None
    return got.get("hostname", "").rstrip(".").lower() or None


def in_tailnet(connect: list[str]) -> bool:
    """True when this ssh command goes straight to a device of the person's tailnet."""
    if Path(connect[0]).name != "ssh":
        return False
    target = ssh_target(_output([connect[0], "-G", *connect[1:]]))
    exe = shutil.which("tailscale") or next((p for p in TAILSCALE if os.access(p, os.X_OK)), None)
    return bool(target and exe) and target in tailnet_addresses(_output([exe, "status", "--json"]))


def lead_for(lead, device: str, local_device: str) -> str:
    """A lead as the panel names it (bare: on this Mac) -> as `device` must name it."""
    if lead in (None, "", "none"):
        return "none"
    full = lead if "/" in lead else f"{local_device}/@{lead.lstrip('@')}"
    return full[len(device) + 2:] if full.startswith(f"{device}/@") else full


NO_CROSS = "the two devices need the cross-device mode of agent-bus, each with its own name (bus remote init)"


def can_cross(device: str, cross: bool, lead_device: str, lead_cross: bool) -> bool:
    """Can a session on one machine join a lead on another one? Their agent-bus names must be different."""
    return cross and lead_cross and device != lead_device and "local" not in (device, lead_device)


SAME_NAME = "two hosts use the same agent-bus device name ({}); give each its own (bus remote init)"


def named_by(hosts, device: str) -> set[str]:
    """The hosts that said, in the last scan, that their agent-bus device has this name. The nodes also have
    the sessions with no row; a Windows PC gives only rows."""
    return {h.name for h in hosts
            if any(n.get("device") == device for n in h.fresh_nodes())
            or any((r.get("bus") or {}).get("device") == device for r in h.fresh_rows().values())}


def host_leads(hosts) -> list[dict]:
    """The live leads on the remote hosts, for the panel: also those with no row and those that this Mac's
    agent-bus does not know. device: None when the host has no own device name (no lead for other devices)."""
    out = []
    for h in hosts:
        for n in h.fresh_nodes():
            ids = [n.get("name"), n.get("kind"), n.get("native_id")]
            if n.get("role") != "orchestrator" or n.get("gone_at") is not None or not all(
                    isinstance(x, str) and x for x in ids):  # another host sent this: the panel must decode it
                continue
            device, team = n.get("device"), n.get("team_name")
            out.append({"host": h.name, "trusted": h.trusted, "name": ids[0], "agent": ids[1], "native_id": ids[2],
                        "device": device if isinstance(device, str) and device not in ("", "local") else None,
                        "team_name": team.strip() or None if isinstance(team, str) else None})
    return out


def _error(out: str, what: str) -> str:
    lines = [x.strip() for x in out.splitlines() if x.strip() and not x.startswith("Pseudo-terminal")]
    return (lines[0] if lines else what)[:200]


def device_of(host) -> tuple[str, bool]:
    """(agent-bus device name, cross-device mode on) of the host."""
    code, out = host.run(FIND_BUS + "bus remote status", timeout=BUS_TIMEOUT_S)
    try:
        data = json.loads(out) if code == 0 else {}
        return str(data.get("device_id") or "local"), data.get("cross_device") is True
    except (ValueError, AttributeError):
        return "local", False


def ids_of(req: dict, lead: str | None = None) -> list | None:
    """[name, kind, native ID] of the node that a request changes, or of its lead (lead: the lead's name on
    the device that runs the change; None when that is another device: it has no ID of the lead)."""
    if lead is None:
        found = [bus._clean_name(req.get("node")), req.get("agent"), req.get("native_id")]
    else:
        found = [lead, req.get("lead_agent"), req.get("lead_native_id")]
    return found if all(isinstance(x, str) and x for x in found) else None


# Runs on the host with the Python of agent-bus: is each name still the session that the panel showed? Then
# the bus command, in the same process. So the name cannot go to another session between check and change
# (but for some milliseconds: bus opens its own transaction).
GUARD_SCRIPT = """
import json, sys
from agent_bus import cli
from agent_bus.store import Bus

req = json.loads(sys.stdin.read())
b = Bus()
try:
    for who, is_lead in ((req["node"], False), (req["lead"], True)):
        if who:
            n = b.node(who[0])
            if n is None or [n["kind"], n["native_id"]] != who[1:]:
                sys.exit(f"@{who[0]} is another session now; try again")
            if is_lead and (n["role"] != "orchestrator" or n["gone_at"] is not None):
                sys.exit(f"@{who[0]} is not a live lead now; try again")
finally:
    b.close()
sys.argv = ["bus"] + req["argv"]
cli.main()
"""


def _program(code: str, payload: dict) -> str:
    """The sh script that runs a Python program on the host, with the payload on its stdin."""
    return (FIND_BUS + 'py=$(head -n 1 "$(command -v bus)"); py=${py#"#!"}; '
            + f'printf %s {shlex.quote(json.dumps(payload))} | "$py" -I -c {shlex.quote(code)}')


def _change(host, script: str) -> tuple[int | None, str]:
    """Run a script that changes something on the host. The only way to do that: each change asks for the
    trust again, because a drop can wait for a minute between its steps."""
    if not host.check_trust():
        return None, f"{host.name} is not a trusted device"
    return host.run(script, timeout=BUS_TIMEOUT_S)


def run_action(host, req: dict) -> tuple[bool, str]:
    """bus.run_action on the host. The request gives the lead as the host names it. Returns (ok, error)."""
    cmd, err = bus.build_command(req, cli="bus")
    if err or not cmd:
        return False, err or "invalid request"
    node, lead, lead_ids = ids_of(req), req.get("lead"), None
    if not node:
        return False, "cannot verify the session"
    if req["action"] in ("bus_move", "bus_role") and lead not in (None, "", "none") and "/" not in lead:
        lead_ids = ids_of(req, bus._clean_name(lead) or "")
        if not lead_ids:
            return False, f"cannot verify the lead @{lead}"
    host.log("remote_command", host=host.name, command=shlex.join(cmd))
    code, out = _change(host, _program(GUARD_SCRIPT, {"argv": cmd[1:], "node": node, "lead": lead_ids}))
    return (True, "") if code == 0 else (False, _error(out, f"{host.name} did not answer"))


def register(host, req: dict, row: dict) -> tuple[bool, str, str]:
    """bus.register_session on the host, for a session that is not on its bus: (ok, code, message)."""
    payload, err = bus.validate_register(req, row)
    if err or not payload:
        return False, "", err or "invalid request"
    if payload["lead"] not in (None, "none") and "/" not in payload["lead"] and not payload.get("lead_session"):
        return False, "", f"cannot verify the lead @{payload['lead']}"
    payload["term_slot"] = f"tmux:{row['tmux_session']}:{row['window']}.{row['pane_index']}" if row.get("pane") else None
    host.log("remote_command", host=host.name, command=f"agent-bus {payload['action']}",
             agent=payload["agent"], agent_session=payload["agent_session"], lead=payload["lead"])
    code, out = _change(host, _program(bus.REGISTER_SCRIPT, payload))
    if code != 0:
        return False, "", _error(out, f"{host.name} did not answer")
    ok, code, msg = bus.parse_register(out.strip())
    if code == "no_agy_token":
        msg = f"this agy session has no agent-bus token yet: type /bus {payload['action'][4:]} in it"
    return ok, code, msg


CLOSED, CHANGED = "@@closed", "@@changed"


# The files that process {pid} has open, one per line.
OPEN_FILES = ("if [ -d /proc/{pid}/fd ]; then ls -l /proc/{pid}/fd 2>/dev/null | sed -n 's#.* -> ##p'; "
              "else lsof -p {pid} -Fn 2>/dev/null | sed -n 's#^n##p'; fi")


def close_script(row: dict) -> str | None:
    """The sh script that closes a row's tmux pane, only while it is still the pane of that conversation: the
    agent process runs under the pane's shell, it has the conversation now (Claude: its status file; Codex and
    agy: the one conversation file that it has open), and (checked by tmux itself, in the command that closes
    the pane) the tmux server and the pane's shell are the same."""
    pane, sid, agent = str(row.get("pane") or ""), str(row.get("agent_session") or ""), row.get("agent")
    pid, shell, server = (str(row.get(k) or "") for k in ("session_pid", "pane_pid", "tmux_pid"))
    if not (re.fullmatch(r"%\d+", pane) and all(re.fullmatch(r"\d+", x) for x in (pid, shell, server))
            and re.fullmatch(r"[0-9A-Za-z-]+", sid)):
        return None
    files = OPEN_FILES.replace("{pid}", pid)
    if agent == "claude":
        has = f'grep -q {sid} "$HOME/.claude/sessions/{pid}.json" 2>/dev/null'
    elif agent == "codex":  # a subagent's file can be open too: only the person's threads count, as in the scan
        has = (f"[ \"$({files} | grep '/rollout-[^/]*\\.jsonl$' | sort -u | while IFS= read -r f; do "
               "head -c 8192 \"$f\" | head -n 1 | grep -q '\"thread_source\": *\"user\"' && printf '%s\\n' \"$f\"; done "
               f"| sed 's#.*\\(.\\{{36\\}}\\)\\.jsonl$#\\1#')\" = {sid} ]")
    elif agent == "agy":
        has = f"[ \"$({files} | sed -n 's#.*/presence/\\([0-9a-fA-F-]*\\)\\.lock$#\\1#p' | sort -u)\" = {sid} ]"
    else:
        return None
    same = "#{&&:#{==:#{pid},%s},#{==:#{pane_pid},%s}}" % (server, shell)
    return "\n".join([
        f"p={pid}",
        f'while [ "$p" != {shell} ]; do',
        "  p=$(ps -o ppid= -p \"$p\" 2>/dev/null | tr -d ' ')",
        f"  case \"$p\" in ''|0|1) echo {CHANGED}; exit 0;; esac",
        "done",
        f"kill -0 {pid} 2>/dev/null || {{ echo {CHANGED}; exit 0; }}",
        f"{has} || {{ echo {CHANGED}; exit 0; }}",
        f"tmux if-shell -F -t '{pane}' '{same}' 'display-message -p {CLOSED} ; kill-pane -t {pane}' "
        f"'display-message -p {CHANGED}'"])


def close_pane(host, row: dict) -> str | None:
    """Close the pane of a row from a fresh look, with its agent. None, or why not."""
    script = close_script(row)
    if not script:
        return "cannot verify the pane"
    host.log("remote_command", host=host.name, command=f"tmux kill-pane -t {row['pane']}", agent_pid=row["session_pid"])
    code, out = _change(host, script)
    if CHANGED in out:
        return "another session runs in that pane now; try again"
    return None if code == 0 and CLOSED in out else _error(out, "tmux did not close the pane")
