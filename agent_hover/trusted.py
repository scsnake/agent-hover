"""Trusted devices: remote hosts where the panel can act as on this Mac (agent-bus teams, close a session).

A host is trusted only by config.json: "trusted": true for a host, or "trusted": "tailscale" (for a host, or
in "remote" for all of them) = its ssh target is a device of the person's own tailnet now. A tailnet can also
have phones, a NAS or the devices of other people: a device that is not in "remote.hosts" is never trusted.
Trust goes one way: this Mac acts on the host through its "connect" command. The host gets no new right here.
"""
import contextlib
import ipaddress
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
from pathlib import Path

from agent_hover import agents, bus, herdr_cli, states

TAILSCALE = ("/opt/homebrew/bin/tailscale", "/usr/local/bin/tailscale",
             "/Applications/Tailscale.app/Contents/MacOS/Tailscale")
BUS_TIMEOUT_S = 30.0
NOT_SYNCED = "is not a live remote orchestrator"  # agent-bus: this device does not know the lead yet
OUTSIDE_TMUX_CLOSE_ERR = "cannot close a Windows session outside tmux"
# `bus` is often not on the PATH of an ssh command (uv installs it in ~/.local/bin).
FIND_BUS = ('PATH="$HOME/.local/bin:$PATH"; export PATH; '
            'command -v bus >/dev/null 2>&1 || { echo "agent-bus is not installed on this host"; exit 127; }; ')

CAPABILITIES = frozenset({"observe", "file_drop", "team", "close", "full"})
PERMISSION_PRESETS: dict[str, frozenset[str]] = {
    "observe": frozenset({"observe"}),
    "peer": frozenset({"observe", "file_drop", "team"}),
    "full": frozenset({"observe", "file_drop", "team", "close", "full"}),
}
_SHARED_NAS_TAG_RE = re.compile(r"shared|nas", re.IGNORECASE)


def valid_rule(value) -> bool:
    return value is True or value is False or value in ("tailscale", "tailscale-all")


def valid_permissions(value) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in PERMISSION_PRESETS
    if isinstance(value, list):
        return all(isinstance(x, str) and x.strip().lower() in CAPABILITIES for x in value)
    return False


def parse_permissions(value, default: str = "full") -> frozenset[str]:
    if value is None:
        return PERMISSION_PRESETS[default]
    if isinstance(value, str):
        key = value.strip().lower()
        return PERMISSION_PRESETS.get(key, PERMISSION_PRESETS[default])
    if isinstance(value, list):
        caps = {"observe"}
        for item in value:
            if isinstance(item, str):
                k = item.strip().lower()
                if k == "full":
                    caps |= PERMISSION_PRESETS["full"]
                elif k in CAPABILITIES:
                    caps.add(k)
        return frozenset(caps)
    return PERMISSION_PRESETS[default]


def host_capabilities(host, *, trusted_already: bool | None = None) -> frozenset[str]:
    """Effective capabilities of `host`: configured permissions intersected with `{'observe'}` when untrusted."""
    with getattr(host, "lock", None) or contextlib.nullcontext():
        if trusted_already is not None:
            is_trusted = bool(trusted_already)
        elif hasattr(host, "trusted"):
            is_trusted = bool(host.trusted)
        else:
            is_trusted = bool(getattr(host, "trust", False))
        is_stopped = bool(getattr(host, "_stopped", False))
    if not is_trusted or is_stopped:
        return frozenset({"observe"})
    configured = getattr(host, "configured_permissions", None)
    return configured if isinstance(configured, frozenset) else PERMISSION_PRESETS["full"]


def host_allows(host, capability: str, *, trusted_already: bool | None = None) -> bool:
    if host is None:
        return False
    caps = host_capabilities(host, trusted_already=trusted_already)
    return capability in caps or ("full" in caps and capability in CAPABILITIES)


def _output(cmd):
    try:
        r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return ""
    return r.stdout if r.returncode == 0 else ""


def _etc_hosts_names(path: str | Path = "/etc/hosts") -> set[str]:
    """Lowercased hostnames explicitly mapped in `/etc/hosts` (which override MagicDNS short names)."""
    names: set[str] = set()
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return names
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        for host in parts[1:]:
            names.add(host.rstrip(".").lower())
    return names


def _normalize_ip(raw: str) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.split("%", 1)[0].strip()
    if not cleaned:
        return None
    try:
        return str(ipaddress.ip_address(cleaned)).lower()
    except ValueError:
        return None


def _resolve_ips(hostname: str) -> set[str]:
    """Resolve `hostname` via the system DNS resolver (`socket.getaddrinfo`), returning normalized IP strings."""
    if not hostname:
        return set()
    try:
        infos = socket.getaddrinfo(hostname, None)
    except OSError:
        return set()
    out: set[str] = set()
    for info in infos:
        sockaddr = info[4]
        if isinstance(sockaddr, tuple) and sockaddr and isinstance(sockaddr[0], str):
            norm = _normalize_ip(sockaddr[0])
            if norm:
                out.add(norm)
    return out


def tailnet_addresses(
    status_json: str,
    *,
    rule: str = "tailscale",
    trusted_tags: list[str] | tuple[str, ...] | None = None,
    etc_hosts_path: str | Path = "/etc/hosts",
    target_hint: str | None = None,
) -> set[str]:
    """Names and IPs of trusted peers in this tailnet from `tailscale status --json`.

    Rejects expired and sharee peers, untagged peers belonging to another human user (`UserID != Self.UserID`
    unless `rule == 'tailscale-all'`), and tagged peers with `*shared*`/`*nas*` tags unless explicitly listed
    in `trusted_tags` or `rule == 'tailscale-all'`. Short MagicDNS names are included only when
    `CurrentTailnet.MagicDNSEnabled` is True, `/etc/hosts` does not shadow them, AND the system DNS resolver
    resolves the short name to >=1 IP belonging exclusively to that peer's `TailscaleIPs`.
    """
    try:
        data = json.loads(status_json)
        if data["BackendState"] != "Running":
            return set()
        ct = data["CurrentTailnet"]
        suffix_raw = ct["MagicDNSSuffix"].strip(".").lower()
        if not suffix_raw:
            return set()
        suffix = "." + suffix_raw
        magic_dns = ct.get("MagicDNSEnabled") is True
        etc_names = _etc_hosts_names(etc_hosts_path) if magic_dns else set()
        self_uid = (data.get("Self") or {}).get("UserID")
        has_self_uid = isinstance(self_uid, int) and not isinstance(self_uid, bool) and self_uid != 0
        allow_all = (rule == "tailscale-all")
        allowed_tags = (
            {t.strip().lower() for t in trusted_tags if isinstance(t, str) and t.strip()}
            if trusted_tags is not None else None
        )
        out: set[str] = set()
        for p in (data.get("Peer") or {}).values():
            if not isinstance(p, dict):
                continue
            if p.get("ShareeNode") is True or p.get("Expired") is True:
                continue
            name = p["DNSName"].rstrip(".").lower()
            if not name.endswith(suffix):
                continue
            raw_tags = p.get("Tags")
            tags = [t.strip().lower() for t in raw_tags if isinstance(t, str) and t.strip()] if isinstance(raw_tags, list) else []
            if tags:
                if allowed_tags is not None:
                    if not (set(tags) & allowed_tags):
                        continue
                elif not allow_all and any(_SHARED_NAS_TAG_RE.search(t) for t in tags):
                    continue
            else:
                peer_uid = p.get("UserID")
                if not allow_all and has_self_uid and peer_uid not in (None, 0, self_uid):
                    continue
            peer_ips = set()
            for raw_ip in (p.get("TailscaleIPs") or []):
                if isinstance(raw_ip, str) and raw_ip:
                    peer_ips.add(_normalize_ip(raw_ip) or raw_ip.lower())
            out.add(name)
            out.update(peer_ips)
            if magic_dns and peer_ips:
                short = name[:-len(suffix)]
                if (short and "." not in short and short not in etc_names
                        and (target_hint is None or short == target_hint)):
                    resolved = {_normalize_ip(ip) or ip.lower() for ip in _resolve_ips(short) if ip}
                    if resolved and resolved <= peer_ips:
                        out.add(short)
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


_TS_SSH_VALUE_FLAGS = {"-l", "-i", "-o", "-p"}


def tailscale_ssh_user_and_target(connect: list[str]) -> tuple[str | None, str | None]:
    """`(user_or_None, target_host)` of a `['tailscale', 'ssh', ...]` connect command, or `(None, None)`."""
    if len(connect) < 3 or Path(connect[0]).name.lower() != "tailscale" or connect[1] != "ssh":
        return None, None
    explicit_user: str | None = None
    i = 2
    while i < len(connect):
        tok = connect[i]
        if tok == "--":
            i += 1
            break
        if tok == "-l" and i + 1 < len(connect):
            explicit_user = connect[i + 1].strip() or None
            i += 2
            continue
        if tok.startswith("-l") and len(tok) > 2:
            explicit_user = tok[2:].strip() or None
            i += 1
            continue
        if tok in _TS_SSH_VALUE_FLAGS:
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        break
    if i >= len(connect):
        return None, None
    raw = connect[i]
    if "@" in raw:
        raw_user, _, host = raw.rpartition("@")
        user = raw_user.strip() or explicit_user
    else:
        user, host = explicit_user, raw
    host = host.strip("[]").rstrip(".").lower()
    if not host or any(c.isspace() or c in "/\\" for c in host):
        return None, None
    return user, host


def tailscale_ssh_target(connect: list[str]) -> str | None:
    """Target host of a `['tailscale', 'ssh', ...]` connect command, or None."""
    return tailscale_ssh_user_and_target(connect)[1]


def in_tailnet(
    connect: list[str],
    *,
    rule: str = "tailscale",
    trusted_tags: list[str] | tuple[str, ...] | None = None,
    etc_hosts_path: str | Path = "/etc/hosts",
) -> bool:
    """True when `connect` (`ssh ...` or `tailscale ssh ...`) goes straight to an allowed tailnet peer."""
    if not connect:
        return False
    prog = Path(connect[0]).name.lower()
    if prog == "ssh":
        target = ssh_target(_output([connect[0], "-G", *connect[1:]]))
    elif prog == "tailscale":
        target = tailscale_ssh_target(connect)
    else:
        return False
    exe = shutil.which("tailscale") or next((p for p in TAILSCALE if os.access(p, os.X_OK)), None)
    if not (target and exe):
        return False
    addrs = tailnet_addresses(
        _output([exe, "status", "--json"]),
        rule=rule,
        trusted_tags=trusted_tags,
        etc_hosts_path=etc_hosts_path,
        target_hint=target,
    )
    norm_target = _normalize_ip(target) or target
    return norm_target in addrs or target in addrs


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
        is_team_trusted = host_allows(h, "team")
        for n in h.fresh_nodes():
            ids = [n.get("name"), n.get("kind"), n.get("native_id")]
            if n.get("role") != "orchestrator" or n.get("gone_at") is not None or not all(
                    isinstance(x, str) and x for x in ids):  # another host sent this: the panel must decode it
                continue
            device, team, scope = n.get("device"), n.get("team_name"), n.get("scope")
            if isinstance(device, str) and device not in ("", "local"):
                eff_device = device
            elif scope == "windows":
                bdev = getattr(h, "bus_device", None)
                eff_device = bdev if isinstance(bdev, str) and bdev not in ("", "local") else None
            elif scope == "wsl":
                wdev = getattr(h, "wsl_bus_device", None) or getattr(h, "configured_device", None)
                eff_device = wdev if isinstance(wdev, str) and wdev not in ("", "local") else None
            else:
                cdev = getattr(h, "bus_device", None) or getattr(h, "configured_device", None)
                eff_device = cdev if isinstance(cdev, str) and cdev not in ("", "local") else None
            entry = {
                "host": h.name,
                "trusted": is_team_trusted,
                "name": ids[0],
                "agent": ids[1],
                "native_id": ids[2],
                "device": eff_device,
                "team_name": team.strip() or None if isinstance(team, str) else None,
            }
            if isinstance(scope, str) and scope:
                entry["scope"] = scope
            out.append(entry)
    return out


def _error(out: str, what: str) -> str:
    lines = [x.strip() for x in out.splitlines() if x.strip() and not x.startswith("Pseudo-terminal")]
    return (lines[0] if lines else what)[:200]


def _is_windows_scope(host, req: dict | None = None, row: dict | None = None) -> bool:
    """True when `host` is a `WindowsHost` and the target session/node lives in Windows (`win-*` / Windows `bus.db`)."""
    if not callable(getattr(host, "change_windows_bus", None)):
        return False
    if getattr(host, "wsl_agents", True) is False:
        return True
    if isinstance(row, dict):
        if row.get("win_native") is True or ((row.get("bus") or {}).get("scope") == "windows"):
            return True
        if str(row.get("key") or "").startswith("win-"):
            return True
        if row.get("pane") and str(row.get("key") or "").startswith("tmux-"):
            return False
    sess_key = str((req or {}).get("session") or "").partition(":")[2]
    if sess_key.startswith("win-"):
        return True
    if sess_key.startswith("tmux-"):
        # Check if a Windows process inside a WSL tmux pane (`AGENT_HOVER_PANE`) owns this key.
        fresh = host.fresh_rows() if callable(getattr(host, "fresh_rows", None)) else {}
        cand_row = fresh.get(sess_key)
        if isinstance(cand_row, dict):
            return bool(cand_row.get("win_native") or (cand_row.get("bus") or {}).get("scope") == "windows")
        return False
    node_name = bus._clean_name((req or {}).get("node"))
    if node_name and callable(getattr(host, "fresh_nodes", None)):
        matches = [n for n in host.fresh_nodes() if n.get("name") == node_name]
        if matches and all(n.get("scope") == "windows" for n in matches):
            return True
    return not bool(getattr(host, "wsl_running", False))


def device_of(host, scope: str | None = None) -> tuple[str, bool]:
    """(agent-bus device name, cross-device mode on) of the host."""
    custom = getattr(host, "device_of", None)
    if callable(custom):
        return custom(scope=scope)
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


FIND_BUS_PY = (
    'bus_bin=$(command -v bus); '
    'py=$(head -n 1 "$bus_bin" | tr -d "\\r"); py=${py#"#!"}; '
    'py=${py#"${py%%[![:space:]]*}"}; py=${py%"${py##*[![:space:]]}"}; '
    'first=${py%%[[:space:]]*}; base=${first##*/}; '
    'if [ "$base" = env ]; then '
    '  rest=${py#"$first"}; py=""; '
    '  for tok in $rest; do '
    '    case "$tok" in -*|*=*) continue;; *) py=$(command -v "$tok" 2>/dev/null || printf %s "$tok"); break;; esac; '
    '  done; '
    '  first="$py"; base=${first##*/}; '
    'fi; '
    'if [ "$base" = sh ] || [ "$base" = bash ] || [ "$base" = dash ] || [ "$base" = zsh ]; then '
    '  py=""; '
    '  tramp=$(awk \'NR>1 && NR<=10 && /exec/ { '
    '    s=$0; '
    '    if (match(s, /\\042[^\\042]*python[^\\042]*\\042/)) { print substr(s, RSTART+1, RLENGTH-2); exit } '
    '    if (match(s, /\\047[^\\047]*python[^\\047]*\\047/)) { print substr(s, RSTART+1, RLENGTH-2); exit } '
    '    if (match(s, /[^ \\t\\042\\047]*python[^ \\t\\042\\047]*/)) { print substr(s, RSTART, RLENGTH); exit } '
    '  }\' "$bus_bin" 2>/dev/null); '
    '  for cand in '
    '    "$tramp" '
    '    "${UV_TOOL_DIR:-$HOME/.local/share/uv/tools}/agent-bus/bin/python3" '
    '    "$HOME/.local/share/uv/tools/agent-bus/bin/python3" '
    '    "$HOME/.local/share/uv/tools/agent-bus/bin/python"; do '
    '    if [ -n "$cand" ] && [ -x "$cand" ]; then py="$cand"; break; fi; '
    '  done; '
    '  [ -n "$py" ] || py=$(command -v python3 2>/dev/null || printf %s python3); '
    'elif [ ! -x "$py" ] && [ -x "$first" ]; then '
    '  py="$first"; '
    'fi; '
)


def _program(code: str, payload: dict) -> str:
    """The sh script that runs a Python program on the host, with the payload on its stdin."""
    return (FIND_BUS + FIND_BUS_PY
            + f'printf %s {shlex.quote(json.dumps(payload))} | "$py" -I -c {shlex.quote(code)}')


def _change(host, script: str) -> tuple[int | None, str]:
    """Run a script that changes something on the host. The only way to do that: each change asks for the
    trust again, because a drop can wait for a minute between its steps."""
    if not host.check_trust():
        return None, f"{host.name} is not a trusted device"
    touch = getattr(host, "touch", None)
    if callable(touch):
        touch()
    return host.run(script, timeout=BUS_TIMEOUT_S)


def run_action(host, req: dict, row: dict | None = None) -> tuple[bool, str]:
    """bus.run_action on the host. The request gives the lead as the host names it. Returns (ok, error)."""
    if not bus.is_enabled():
        return False, "agent-bus integration is disabled in config.json"
    if getattr(host, "is_herdr", False) and getattr(host, "host_os", "") == "windows":
        return False, "Windows Herdr hosts do not support POSIX sh remote bus actions"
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
    payload = {"argv": cmd[1:], "node": node, "lead": lead_ids}
    if _is_windows_scope(host, req=req, row=row):
        code, out = host.change_windows_bus(GUARD_SCRIPT, payload)
    else:
        code, out = _change(host, _program(GUARD_SCRIPT, payload))
    return (True, "") if code == 0 else (False, _error(out, f"{host.name} did not answer"))


def register(host, req: dict, row: dict) -> tuple[bool, str, str]:
    """bus.register_session on the host, for a session that is not on its bus: (ok, code, message)."""
    if not bus.is_enabled():
        return False, "", "agent-bus integration is disabled in config.json"
    if getattr(host, "is_herdr", False) and getattr(host, "host_os", "") == "windows":
        return False, "", "Windows Herdr hosts do not support POSIX sh remote bus registration"
    payload, err = bus.validate_register(req, row)
    if err or not payload:
        return False, "", err or "invalid request"
    if payload["lead"] not in (None, "none") and "/" not in payload["lead"] and not payload.get("lead_session"):
        return False, "", f"cannot verify the lead @{payload['lead']}"
    if getattr(host, "is_herdr", False):
        slot = row.get("term_slot")
        payload["term_slot"] = slot if isinstance(slot, str) and slot.startswith("herdr:") else None
    else:
        payload["term_slot"] = (
            f"tmux:{row['tmux_session']}:{row['window']}.{row['pane_index']}"
            if row.get("pane") and row.get("tmux_session") else None
        )
    host.log("remote_command", host=host.name, command=f"agent-bus {payload['action']}",
             agent=payload["agent"], agent_session=payload["agent_session"], lead=payload["lead"])
    if _is_windows_scope(host, req=req, row=row):
        code, out = host.change_windows_bus(bus.REGISTER_SCRIPT, payload)
    else:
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


SID_RE = re.compile(r"[0-9A-Za-z][0-9A-Za-z_-]*")


def close_script(row: dict) -> str | None:
    """The sh script that closes a row's tmux pane, only while it is still the pane of that conversation: the
    agent process runs under the pane's shell, it has the conversation now (Claude: its status file; Codex and
    agy: the one conversation file that it has open), and (checked by tmux itself, in the command that closes
    the pane) the tmux server and the pane's shell are the same."""
    pane, sid, agent = str(row.get("pane") or ""), str(row.get("agent_session") or ""), row.get("agent")
    pid, shell, server = (str(row.get(k) or "") for k in ("session_pid", "pane_pid", "tmux_pid"))
    if not (re.fullmatch(r"%\d+", pane) and all(re.fullmatch(r"\d+", x) for x in (pid, shell, server))
            and SID_RE.fullmatch(sid)):
        return None
    q_sid = shlex.quote(sid)
    files = OPEN_FILES.replace("{pid}", pid)
    if agent == "claude":
        has = f'grep -Fq -- {q_sid} "$HOME/.claude/sessions/{pid}.json" 2>/dev/null'
    elif agent == "codex":  # a subagent's file can be open too: only the person's threads count, as in the scan
        has = (f"[ \"$({files} | grep '/rollout-[^/]*\\.jsonl$' | sort -u | while IFS= read -r f; do "
               "head -c 8192 \"$f\" | head -n 1 | grep -q '\"thread_source\": *\"user\"' && printf '%s\\n' \"$f\"; done "
               f"| sed 's#.*\\(.\\{{36\\}}\\)\\.jsonl$#\\1#')\" = {q_sid} ]")
    elif agent == "agy":
        has = f"[ \"$({files} | sed -n 's#.*/presence/\\([0-9a-fA-F-]*\\)\\.lock$#\\1#p' | sort -u)\" = {q_sid} ]"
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


def _close_herdr_pane(host, row: dict) -> str | None:
    """Close a remote Herdr pane after re-verifying trust, `(agent, agent_session)`, and idle/done status."""
    if not host.check_trust():
        return f"{host.name} is not a trusted device"
    touch = getattr(host, "touch", None)
    if callable(touch):
        touch()
    pane = str(row.get("pane") or "").strip()
    expected_agent = row.get("agent")
    expected_sid = str(row.get("agent_session") or "").strip()
    machine = str(getattr(host, "machine", "") or "").strip()
    if not (machine and states.HERDR_PANE_ID_RE.fullmatch(pane) and expected_agent and SID_RE.fullmatch(expected_sid)):
        return "cannot verify the pane"
    snap, _, _ = herdr_cli.machine_snapshot(machine, timeout=10.0)
    if snap is None:
        return f"{host.name} did not answer"
    extra = [a for a in agents.AGENTS if a not in ("claude", "codex", "agy")]
    panes, _ = herdr_cli.parse_snapshot(snap, Path("/remote/herdr.sock"), extra_agents=extra)
    match = next((p for p in panes if p.pane_id == pane), None)
    if match is None or (match.agent, match.agent_session_id) != (expected_agent, expected_sid):
        return "another session runs in that pane now; try again"
    raw_st = (match.agent_status or "").strip().lower()
    if raw_st not in ("idle", "done"):
        return f"{row.get('name') or pane} works or waits now"
    host.log("remote_command", host=host.name, command=f"herdr --machine {machine} pane close {pane}")
    ok, err = herdr_cli.machine_close_pane(machine, pane, timeout=10.0)
    return None if ok else (err or "herdr did not close the pane")


def close_pane(host, row: dict) -> str | None:
    """Close the pane of a row from a fresh look, with its agent. None, or why not."""
    if getattr(host, "is_herdr", False):
        return _close_herdr_pane(host, row)
    if (str(row.get("key") or "").startswith("win-")
            or row.get("win_native") is True
            or (row.get("bus") or {}).get("scope") == "windows"
            or (callable(getattr(host, "change_windows_bus", None)) and not row.get("pane"))):
        if not host.check_trust():
            return f"{host.name} is not a trusted device"
        return OUTSIDE_TMUX_CLOSE_ERR
    script = close_script(row)
    if not script:
        return "cannot verify the pane"
    host.log("remote_command", host=host.name, command=f"tmux kill-pane -t {row['pane']}", agent_pid=row["session_pid"])
    code, out = _change(host, script)
    if CHANGED in out:
        return "another session runs in that pane now; try again"
    return None if code == 0 and CLOSED in out else _error(out, "tmux did not close the pane")
