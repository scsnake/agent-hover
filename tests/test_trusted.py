"""Trusted devices: the trust rules, and the panel's actions on a remote host. The host is a fake."""
import asyncio
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

import pytest

from agent_hover import bus, daemon, remote, trusted, windows_host
from test_bus import _BOSS, _W1, _DropBench, _make_bus_db

SID_A, SID_B = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"
STATUS = json.dumps({
    "BackendState": "Running", "CurrentTailnet": {"MagicDNSSuffix": "tail1.ts.net"},
    "Peer": {"a": {"DNSName": "gpu.tail1.ts.net.", "TailscaleIPs": ["100.1.1.1"]},
             "b": {"DNSName": "friend.tail2.ts.net.", "TailscaleIPs": ["100.1.1.2"]},
             "c": {"DNSName": "shared.tail1.ts.net.", "TailscaleIPs": ["100.1.1.3"], "ShareeNode": True}}})


def test_tailnet_addresses():
    assert trusted.tailnet_addresses(STATUS) == {"gpu.tail1.ts.net", "100.1.1.1"}
    assert trusted.tailnet_addresses(STATUS.replace("Running", "Stopped")) == set()
    for bad in ("", "[]", "{}", '{"BackendState": "Running"}'):
        assert trusted.tailnet_addresses(bad) == set()


@pytest.mark.parametrize("config, ok", [
    ("hostname gpu.tail1.ts.net\nport 22\n", True),
    ("hostname 100.1.1.1\nproxyjump none\n", True),
    ("hostname gpu\n", False),  # a short name: DNS or /etc/hosts could give another machine
    ("hostname example.com\n", False),
    ("hostname gpu.tail1.ts.net\nproxyjump other\n", False),
    ("hostname gpu.tail1.ts.net\nproxycommand nc x 22\n", False),
    ("", False),
])
def test_in_tailnet(monkeypatch, config, ok):
    monkeypatch.setattr(trusted.shutil, "which", lambda name: "/bin/tailscale")
    monkeypatch.setattr(trusted, "_output", lambda cmd: config if "-G" in cmd else STATUS)
    assert trusted.in_tailnet(["ssh", "gpu"]) is ok
    assert trusted.in_tailnet(["docker", "exec", "gpu"]) is False


def test_trust_comes_only_from_the_config(monkeypatch):
    monkeypatch.setattr(trusted, "in_tailnet", lambda connect: connect[-1] == "ts")

    def check(default, **host):
        cfg = {"name": "h", "connect": ["ssh", "ts"], **host}
        h = remote.load_hosts({"remote": {**default, "hosts": [cfg]}}, log=lambda kind, **kw: None)[0]
        assert h.trusted is False  # before the first check
        return h.check_trust()

    assert check({}) is False
    assert check({}, trusted=True) and check({}, trusted="tailscale") and check({"trusted": "tailscale"})
    assert check({"trusted": True}, trusted=False) is False
    assert check({"trusted": "tailscale"}, connect=["ssh", "other"]) is False
    for bad in ("yes", 1, "true", ["tailscale"], None):
        assert check({}, trusted=bad) is False
    assert check({}, trusted=True, os="windows") is True
    assert windows_host.WindowsHost.can_act is True


def test_lead_for_names_the_lead_as_the_other_device_does():
    assert trusted.lead_for("boss", "gpu", "mac") == "mac/@boss"
    assert trusted.lead_for("gpu/@lead", "gpu", "mac") == "lead"
    assert trusted.lead_for("pc/@lead", "gpu", "mac") == "pc/@lead"
    assert trusted.lead_for("mac/@app", "mac", "mac") == "app"
    assert trusted.lead_for("none", "gpu", "mac") == trusted.lead_for(None, "gpu", "mac") == "none"


CLI_STUB = """
import json, sys
def main():
    with open(LOG, "a") as f:
        f.write(json.dumps(sys.argv) + "\\n")
    if "fail" in sys.argv:
        sys.exit("no such node")
"""
STORE_STUB = """
import os, sqlite3
class Bus:
    def __init__(self):
        self.db = sqlite3.connect(os.environ["AGENT_BUS_DIR"] + "/bus.db")
        self.db.row_factory = sqlite3.Row
    def node(self, name):
        r = self.db.execute("SELECT * FROM nodes WHERE name = ?", (name,)).fetchone()
        return dict(r) if r else None
    def close(self):
        self.db.close()
"""


class _Shell:
    """A host whose scripts run in a real shell here, with an own HOME and bus.db. Its agent-bus is a stub
    with the same interface: Bus().node() and cli.main()."""

    def __init__(self, tmp_path, nodes):
        self.home, pkg = tmp_path / "home", tmp_path / "stub" / "agent_bus"
        (self.home / ".local/bin").mkdir(parents=True)
        pkg.mkdir(parents=True)
        self.log = tmp_path / "ran"
        (pkg / "__init__.py").write_text("")
        (pkg / "cli.py").write_text(f"LOG = {str(self.log)!r}\n" + CLI_STUB)
        (pkg / "store.py").write_text(STORE_STUB)
        _make_bus_db(tmp_path / "bus.db", nodes=nodes)
        self.py = tmp_path / "python"
        self.py.write_text(f'#!/bin/sh\n[ "$1" = -I ] || exit 9\nshift\nPYTHONPATH={pkg.parent} exec {sys.executable} "$@"\n')
        self.bus = self.home / ".local/bin/bus"
        self.bus.write_text(f"#!{self.py}\n")
        for f in (self.py, self.bus):
            f.chmod(0o755)
        self.host = remote.Host({"name": "gpu", "trusted": True, "connect": [
            "env", f"HOME={self.home}", f"AGENT_BUS_DIR={tmp_path}", "sh", "-c"]}, log=lambda kind, **kw: None)

    def ran(self):
        return [json.loads(x)[1:] for x in self.log.read_text().splitlines()] if self.log.exists() else []


def test_scripts_run_through_a_real_shell(tmp_path, monkeypatch):
    """The quoting of a bus command and of a registration."""
    h = _Shell(tmp_path, [_BOSS])
    req = {"action": "bus_team", "node": "boss", "agent": "claude", "native_id": "c-9", "team_name": "it's; $(x) `y`"}
    assert trusted.run_action(h.host, req) == (True, "")
    assert h.ran() == [["--as", "user:hover", "team", "boss", "it's; $(x) `y`"]]
    assert trusted.run_action(h.host, {**req, "team_name": "fail"}) == (False, "no such node")
    h.py.write_text(f'#!/bin/sh\ncat > {tmp_path}/stdin\necho \'{{"ok": true, "address": "@app", "delivered": true}}\'\n')
    row = {"agent": "claude", "agent_session": SID_A, "cwd": "/it's $HOME; `x`", "pane": "%1", "tmux_session": "a b",
           "window": "2", "pane_index": "0"}
    assert trusted.register(h.host, {"action": "bus_join", "session": "gpu:tmux-1-1", "lead": "mac/@boss"}, row)[0]
    sent = json.loads((tmp_path / "stdin").read_text())
    assert (sent["cwd"], sent["term_slot"], sent["lead"]) == (row["cwd"], "tmux:a b:2.0", "mac/@boss")
    h.bus.unlink()
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    assert trusted.run_action(h.host, req) == (False, "agent-bus is not installed on this host")


def test_the_host_checks_the_node_and_the_lead_before_the_command(tmp_path):
    """Codex 5, 3 and 12: a name that went to another session. The check is in the script of the change."""
    h = _Shell(tmp_path, [_BOSS, _W1, {**_BOSS, "name": "gone", "native_id": "c-8", "gone_at": 5.0}])
    move = {"action": "bus_move", "node": "w1", "agent": "codex", "native_id": "t-1", "lead": "boss",
            "lead_agent": "claude", "lead_native_id": "c-9"}
    promote = {"action": "bus_role", "role": "orchestrator", "node": "w1", "agent": "codex", "native_id": "t-1"}
    for req, name in (({**move, "native_id": "t-2"}, "w1"), ({**move, "agent": "claude"}, "w1"), ({**move, "node": "w7"}, "w7"),
                      ({**promote, "native_id": "t-2"}, "w1"), ({**move, "lead_native_id": "c-1"}, "boss")):
        assert trusted.run_action(h.host, req) == (False, f"@{name} is another session now; try again")
    for lead, sid, agent in (("gone", "c-8", "claude"), ("w1", "t-1", "codex")):
        req = {**move, "lead": lead, "lead_agent": agent, "lead_native_id": sid}
        assert trusted.run_action(h.host, req) == (False, f"@{lead} is not a live lead now; try again")
    assert trusted.run_action(h.host, {**move, "native_id": None}) == (False, "cannot verify the session")
    assert trusted.run_action(h.host, {**move, "lead_native_id": None}) == (False, "cannot verify the lead @boss")
    assert h.ran() == []
    assert trusted.run_action(h.host, move)[0] and trusted.run_action(h.host, promote)[0]
    assert trusted.run_action(h.host, {**move, "lead": "mac/@boss"})[0]  # another device: no ID to check here
    assert [r[2:] for r in h.ran()] == [["move", "w1", "boss"], ["role", "w1", "orchestrator"], ["move", "w1", "mac/@boss"]]


@pytest.mark.skipif(not bus.bus_python(), reason="agent-bus is not installed")
def test_the_host_check_with_the_real_agent_bus(tmp_path):
    db = tmp_path / "bus"
    home = tmp_path / "home"
    (home / ".local/bin").mkdir(parents=True)
    (home / ".local/bin/bus").symlink_to(bus.bus_cli())
    env = {**os.environ, "HOME": str(home), "AGENT_BUS_DIR": str(db)}
    add = ("from agent_bus.store import Bus; b = Bus(); b.add_node('boss', 'claude', %r, 'orchestrator', None); "
           "b.add_node('w1', 'claude', %r, 'worker', None); b.close()" % (SID_A, SID_B))
    subprocess.run([bus.bus_python(), "-c", add], env=env, check=True)
    h = remote.Host({"name": "gpu", "trusted": True, "connect": ["env", f"HOME={home}", f"AGENT_BUS_DIR={db}", "sh", "-c"]},
                    log=lambda kind, **kw: None)

    def lead():
        return next(n["lead"] for n in sqlite3.connect(db / "bus.db").execute("SELECT lead FROM nodes WHERE name='w1'")
                    .fetchall() for n in [{"lead": n[0]}])

    move = {"action": "bus_move", "node": "w1", "agent": "claude", "native_id": SID_B, "lead": "boss",
            "lead_agent": "claude", "lead_native_id": SID_A}
    assert trusted.run_action(h, {**move, "lead_native_id": SID_B}) == (False, "@boss is another session now; try again")
    assert lead() is None
    assert trusted.run_action(h, move) == (True, "") and lead() == "boss"
    row = {"agent": "claude", "agent_session": "33333333-3333-4333-8333-333333333333", "cwd": "/", "pane": ""}

    def gone(at):
        con = sqlite3.connect(db / "bus.db")
        with con:
            con.execute("UPDATE nodes SET gone_at = ? WHERE name = 'boss'", (at,))
        con.close()

    join = {"action": "bus_join", "session": "gpu:x", "lead": "boss", "lead_agent": "claude", "lead_native_id": SID_B}
    assert trusted.register(h, join, row) == (False, "", "@boss is another session now; try again")
    join["lead_native_id"] = SID_A
    gone(5.0)  # second review 7: agent-bus itself lets a session join a lead that is gone
    assert trusted.register(h, join, row) == (False, "", "@boss is not a live lead now; try again")
    gone(None)
    assert "socket not found" in trusted.register(h, join, row)[2]  # past the lead check


@pytest.fixture
def tmux():
    """A private tmux server: never the person's own one."""
    if not shutil.which("tmux"):
        pytest.skip("no tmux")
    d = tempfile.mkdtemp(prefix="ah-", dir="/tmp")  # a short path: a socket path has a limit
    env = {k: v for k, v in os.environ.items() if k != "TMUX"} | {"TMUX_TMPDIR": d, "HOME": d}

    def run(*args):
        return subprocess.run(["tmux", *args], env=env, capture_output=True, text=True, check=True).stdout.strip()

    run("-f", "/dev/null", "new-session", "-d", "-s", "a", "sleep 300 & wait")
    run("new-window", "-d", "-t", "a", "sleep 300 & wait")
    socket = run("display-message", "-p", "#{socket_path}")
    assert socket.startswith(("/tmp/ah-", "/private/tmp/ah-"))
    yield d, run
    subprocess.run(["tmux", "-S", socket, "kill-server"], env=env, capture_output=True)
    shutil.rmtree(d)


def test_close_checks_the_tmux_server_the_pane_and_the_agent(tmux):
    """Codex 6: the pane number alone can be another pane after a restart of the tmux server."""
    d, run = tmux
    h = remote.Host({"name": "gpu", "trusted": True, "connect": ["env", "-u", "TMUX", f"TMUX_TMPDIR={d}", f"HOME={d}", "sh", "-c"]},
                    log=lambda kind, **kw: None)
    server, pane, shell = run("list-panes", "-t", "a:1", "-F", "#{pid} #{pane_id} #{pane_pid}").split()
    agent = ""
    for _ in range(50):
        agent = subprocess.run(["pgrep", "-P", shell], capture_output=True, text=True).stdout.strip()
        if agent:
            break
        time.sleep(0.05)
    status = os.path.join(d, ".claude", "sessions")
    os.makedirs(status)

    def session(sid):
        with open(os.path.join(status, f"{agent}.json"), "w") as f:
            json.dump({"pid": int(agent), "sessionId": sid}, f)

    row = {"agent": "claude", "agent_session": SID_A, "pane": pane, "session_pid": int(agent), "pane_pid": shell, "tmux_pid": server}
    other = run("list-panes", "-t", "a:0", "-F", "#{pane_pid}")
    session(SID_A)
    changed = "another session runs in that pane now; try again"
    for bad in ({"tmux_pid": "1"}, {"pane_pid": other}, {"session_pid": int(other)}, {"session_pid": 999999}, {"pane": "%0"}):
        assert trusted.close_pane(h, {**row, **bad}) == changed, bad
    session(SID_B)
    assert trusted.close_pane(h, row) == changed
    for bad in ({"tmux_pid": None}, {"pane": "%1; x"}, {"agent_session": "$(x)"}):
        assert trusted.close_pane(h, {**row, **bad}) == "cannot verify the pane"
    session(SID_A)
    h.trust_rule = False
    assert trusted.close_pane(h, row) == "gpu is not a trusted device"
    assert len(run("list-panes", "-a").splitlines()) == 2
    h.trust_rule = True
    assert trusted.close_pane(h, row) is None
    assert pane not in run("list-panes", "-a", "-F", "#{pane_id}").split()


class _Gpu:
    """A trusted host with sessions and its own agent-bus nodes. trusted.py is real (its trust check too);
    only the machine that would run the scripts is a fake."""

    def __init__(self, bench, monkeypatch, device="gpu", cross=True):
        self.name, self.device, self.trust, self.bench, self.killed = "gpu", device, True, bench, []
        self.rows = {f"tmux-1-{i}": self.row(i, sid) for i, sid in ((1, SID_A), (2, SID_B))}
        self.nodes, self.unsynced, self.asked, self.sent = [], 0, [], []
        self.log = lambda kind, **kw: None
        monkeypatch.setattr(trusted, "device_of", lambda host: (host.device, cross))
        monkeypatch.setattr(trusted, "_program", lambda code, payload: payload)
        monkeypatch.setattr(trusted, "close_script", lambda row: {"close": row["pane"]})

    @staticmethod
    def row(i, sid):
        return {"agent": "claude", "agent_session": sid, "cwd": "/w", "state": "idle", "pane": f"%{i}", "since": 50.0,
                "name": f"s{i}", "tmux_session": "a", "window": "1", "pane_index": "0", "session_pid": 100 + i}

    def check_trust(self):
        return self.trust

    def fresh_rows(self, now=None):
        return self.rows

    def fresh_nodes(self, now=None):
        return [{"device": self.device, **n} for n in self.nodes]

    def look(self, screens=()):
        self.asked.append(list(screens))
        return self.rows, self.nodes

    def run(self, job, timeout=20.0):
        if "close" in job:
            self.killed.append(job["close"])
            return 0, trusted.CLOSED
        self.sent.append(job)
        argv = job.get("argv")
        lead = job.get("lead") if argv is None else argv[-1]
        if "/" in (lead or "") and self.unsynced:
            self.unsynced -= 1
            err = f"{lead} {trusted.NOT_SYNCED}"
            return (1, err) if argv else (0, json.dumps({"ok": False, "error": err}))
        if argv:  # --as user:hover VERB NODE ...
            verb, node, rest = argv[2], argv[3], argv[4:]
            role = rest[0] if verb == "role" else None
            lead = rest[-1] if verb == "move" or "--lead" in rest else None
            self.bench.calls.append(("gpu", f"bus_{verb}", node, role, lead))
            return 0, ""
        self.bench.calls.append(("gpu", job["action"], job["agent_session"], job["lead"]))
        if job["action"] == "bus_lead":
            self.nodes.append({"name": "far", "kind": "claude", "native_id": job["agent_session"], "role": "orchestrator"})
        return 0, json.dumps({"ok": True, "address": "@far", "delivered": True})


class _Pc:
    """A second host: only what the daemon reads of the owner of a lead."""

    def __init__(self, name="pc", device=None, lead=SID_B, trust=True, **row_bus):
        self.name, self.device, self.trust, self.looks = name, device or name, trust, 0
        self.nodes = [{"name": "boss", "kind": "claude", "native_id": lead, "role": "orchestrator"}] if lead else []
        self.rows = {"tmux-1-1": {"bus": row_bus}} if row_bus else {}

    def check_trust(self):
        return self.trust

    def fresh_rows(self, now=None):
        return self.rows

    def fresh_nodes(self, now=None):
        return [{"device": self.device, **n} for n in self.nodes]

    def look(self, screens=()):
        self.looks += 1
        return {}, self.nodes


PC_BOSS = {"lead": "pc/@boss", "lead_host": "pc", "lead_agent": "claude", "lead_native_id": SID_B}


@pytest.fixture
def far(tmp_path, monkeypatch):
    def make(nodes=(), mac=("mac", True), **kw):
        b = _DropBench(tmp_path, monkeypatch, nodes)
        gpu = _Gpu(b, monkeypatch, **kw)
        monkeypatch.setattr(bus, "device_settings", lambda: mac)
        real, real_sleep = daemon.handle_requests, asyncio.sleep
        gpu.others = []  # more hosts
        monkeypatch.setattr(daemon, "handle_requests", lambda *a, **k: real(*a, hosts=[gpu, *gpu.others], **k))
        monkeypatch.setattr(daemon.asyncio, "sleep", lambda s: real_sleep(0))
        return b, gpu
    return make


FAR_A = {"action": "bus_drop", "session": "gpu:tmux-1-1", "agent": "claude", "agent_session": SID_A}
MAC_1 = {"action": "bus_drop", "session": "S1", "agent": "codex", "agent_session": "t-1"}
TO_BOSS = {"lead": "boss", "lead_agent": "claude", "lead_native_id": "c-9"}
TO_FAR_B = {"target_session": "gpu:tmux-1-2", "target_agent": "claude", "target_agent_session": SID_B}
TO_S2 = {"target_session": "S2", "target_agent": "claude", "target_agent_session": "c-2"}
SHOWN = {"row_agent": "claude", "row_agent_session": SID_A}
FAR_LEAD = {"name": "lead", "kind": "claude", "native_id": SID_B, "role": "orchestrator"}
FAR_NODE = {"name": "w9", "kind": "claude", "native_id": SID_A, "role": "worker", "lead": None}


def test_remote_session_joins_a_team_on_this_mac(far):
    b, gpu = far([_BOSS])
    gpu.unsynced = 2  # gpu does not know the lead yet
    assert b.run({**FAR_A, **TO_BOSS}) == [("gpu", "bus_join", SID_A, "mac/@boss")]
    assert b.notice[0]["ok"] and "on gpu joined mac/@boss" in b.notice[0]["text"]


def test_remote_node_moves_and_a_remote_lead_steps_down(far):
    b, gpu = far([_BOSS])
    gpu.nodes = [FAR_NODE]
    assert b.run({**FAR_A, **TO_BOSS, "node": "w9", "role": "worker"}) == [("gpu", "bus_move", "w9", None, "mac/@boss")]
    b.calls.clear()
    gpu.nodes = [{**FAR_NODE, "role": "orchestrator"}]
    assert b.run({**FAR_A, **TO_BOSS, "node": "w9", "role": "orchestrator"}) == [
        ("gpu", "bus_role", "w9", "worker", "mac/@boss")]


def test_both_sessions_on_the_remote_host(far):
    b, _ = far(device="local", cross=False)  # no cross-device mode needed: one machine
    assert b.run({**FAR_A, **TO_FAR_B}) == [("gpu", "bus_lead", SID_B, None), ("gpu", "bus_join", SID_A, "far")]


def test_remote_session_joins_a_team_on_its_own_host(far):
    b, gpu = far()
    gpu.nodes = [FAR_LEAD]
    assert b.run({**FAR_A, "lead": "gpu/@lead"}) == [("gpu", "bus_join", SID_A, "lead")]
    assert gpu.sent[-1]["lead_session"] == ["claude", SID_B]  # the host checks it again


def test_third_session_joins_a_team_on_one_host_without_any_sync(far):
    """Codex 10: no cross-device mode, so this Mac does not know the lead."""
    b, gpu = far(device="local", cross=False, mac=("local", False))
    gpu.nodes = [FAR_LEAD]
    drop = {**FAR_A, "lead": "lead", "lead_host": "gpu", "lead_agent": "claude", "lead_native_id": SID_B}
    assert b.run(drop) == [("gpu", "bus_join", SID_A, "lead")]
    assert gpu.sent[-1]["lead_session"] == ["claude", SID_B]
    b.calls.clear()
    menu = {**drop, "action": "bus_join"}
    assert b.run(menu) == [("gpu", "bus_join", SID_A, "lead")]
    b.calls.clear()
    # The lead is another session now, the team is on another host, or the dragged session is on this Mac.
    assert b.run({**drop, "lead_native_id": "x"}, {**drop, "lead_host": "pc"}, {**menu, "lead_host": "pc"},
                 {**drop, **MAC_1}) == []
    assert len(b.notes) == 4


def test_remote_target_becomes_the_lead_of_a_local_session(far, monkeypatch):
    b, _ = far()
    known = iter([False, False, True])
    monkeypatch.setattr(bus, "knows_lead", lambda lead: lead == "gpu/@far" and next(known))
    assert b.run({**MAC_1, **TO_FAR_B}) == [("gpu", "bus_lead", SID_B, None), ("bus_join", "S1", "gpu/@far")]


def test_local_target_becomes_the_lead_of_a_remote_session(far):
    b, _ = far()
    assert b.run({**FAR_A, **TO_S2}) == [("bus_lead", "S2", None), ("gpu", "bus_join", SID_A, "mac/@app")]


def test_the_lead_never_syncs(far, monkeypatch):
    b, gpu = far()
    monkeypatch.setattr(daemon, "BUS_DROP_SYNC_S", 0.05)
    gpu.unsynced = 10**9
    assert b.run({**FAR_A, **TO_S2}) == [("bus_lead", "S2", None)]
    assert "@app is now a lead, but the dragged session did not join" in b.notes[0]


def test_the_remote_session_changes_during_the_wait(far):
    b, gpu = far([_BOSS])
    gpu.unsynced = 1
    look = gpu.look

    def changed(screens=()):
        if len(gpu.asked) == 1:
            gpu.rows["tmux-1-1"] = gpu.row(1, SID_B)
        return look(screens)

    gpu.look = changed
    assert b.run({**FAR_A, **TO_BOSS}) == []
    assert "another session" in b.notes[0]


def test_trust_is_checked_again_before_each_change(far):
    """Codex 2: the host leaves the tailnet while the drop waits for the sync."""
    b, gpu = far([_BOSS])
    gpu.unsynced = 1
    look = gpu.look

    def leaves(screens=()):
        gpu.trust = len(gpu.asked) == 0
        return look(screens)

    gpu.look = leaves
    assert b.run({**FAR_A, **TO_BOSS}) == [] and len(gpu.sent) == 1
    assert b.notes == ["gpu is not a trusted device"]


@pytest.mark.parametrize("nodes, shown", [
    ([{"name": "w1", "kind": "claude", "native_id": "other", "role": "worker", "lead": None}], "w1"),  # w1 moved on
    ([{"name": "w2", "kind": "claude", "native_id": SID_B, "role": "worker", "lead": None}], "w1"),    # a new name
    ([{"name": "w1", "kind": "claude", "native_id": SID_B, "role": "worker", "lead": "x"}], "w1"),     # in a team now
    ([{"name": "w1", "kind": "claude", "native_id": SID_B, "role": "worker", "lead": None}], None),    # joined the bus
])
def test_the_target_node_is_checked_before_the_promotion(far, nodes, shown):
    """Codex 3."""
    b, gpu = far()
    gpu.nodes = nodes
    assert b.run({**MAC_1, **TO_FAR_B, **({"target_node": shown} if shown else {})}) == []
    assert "the target session" in b.notes[0]


def test_the_promotion_names_the_session(far, monkeypatch):
    b, gpu = far()
    monkeypatch.setattr(daemon, "BUS_DROP_AGY_S", 0)
    gpu.nodes = [{"name": "w1", "kind": "claude", "native_id": SID_B, "role": "worker", "lead": None}]
    b.run({**MAC_1, **TO_FAR_B, "target_node": "w1"})
    assert gpu.sent[0]["node"] == ["w1", "claude", SID_B]


def test_the_promoted_lead_is_replaced_during_the_wait(far):
    """Codex 12."""
    b, gpu = far()
    gpu.unsynced = 1
    look = gpu.look

    def replaced(screens=()):
        if gpu.sent:
            b.sql("UPDATE nodes SET native_id='other' WHERE name='app'")
        return look(screens)

    gpu.look = replaced
    assert b.run({**FAR_A, **TO_S2}) == [("bus_lead", "S2", None)]
    assert "@app is not that session any more" in b.notes[0]


def test_a_promoted_lead_on_the_same_host_is_checked_there(far):
    b, gpu = far()
    b.run({**FAR_A, **TO_FAR_B})
    assert gpu.sent[-1]["lead_session"] == ["claude", SID_B]


def test_two_hosts_with_one_device_name(far):
    """Codex 9: gpu/@boss is on the other host, and must not become @boss here."""
    b, gpu = far()
    gpu.nodes = [{**FAR_LEAD, "name": "boss"}, FAR_NODE]

    drop = {**FAR_A, "node": "w9", "role": "worker", "lead": "gpu/@boss"}
    move = {**SHOWN, "action": "bus_move", "session": FAR_A["session"], "node": "w9", "agent": "claude", "native_id": SID_A,
            "lead": "gpu/@boss"}
    gpu.others = [_Pc("gpu2", device="gpu")]
    assert b.run(drop, move) == [] and all("the same agent-bus device name" in n for n in b.notes) and len(b.notes) == 2
    gpu.others = []
    b.run({**drop, "lead_host": "gpu2"})  # the panel saw the lead on a row of the other host
    assert b.calls == [] and len(b.notes) == 3
    assert b.run(move) == [("gpu", "bus_move", "w9", None, "boss")]


@pytest.mark.parametrize("mac, device, cross", [
    (("local", True), "local", True), (("mac", True), "mac", True), (("mac", True), "gpu", False),
    (("mac", False), "gpu", True), (("local", False), "local", False)])
def test_two_machines_need_cross_device_mode_and_their_own_names(far, mac, device, cross):
    b, gpu = far([_BOSS], mac=mac, device=device, cross=cross)
    gpu.nodes = [FAR_NODE]
    move = {"action": "bus_move", "session": "gpu:tmux-1-1", "node": "w9", "agent": "claude", "native_id": SID_A, "lead": "boss",
            **SHOWN}
    assert b.run({**FAR_A, **TO_BOSS, "node": "w9", "role": "worker"}, {**FAR_A, **TO_S2, "node": "w9", "role": "worker"},
                 move) == []
    assert b.notes == [trusted.NO_CROSS] * 3


def test_an_untrusted_host_gets_nothing(far):
    b, gpu = far([_BOSS, _W1])
    gpu.trust = False
    gpu.nodes = [FAR_NODE]
    assert b.run({**FAR_A, **TO_BOSS}, {**MAC_1, "node": "w1", "role": "worker", **TO_FAR_B},
                 {"action": "bus_rm", "session": "gpu:tmux-1-1", "node": "w9", "agent": "claude", "native_id": SID_A},
                 {"action": "close", "session": "gpu:tmux-1-1", "agent": "claude", "agent_session": SID_A, "last": 50.0},
                 ) == []
    assert not gpu.killed and not gpu.asked
    assert b.notes == ["gpu is not a trusted device"] * 4


def test_menu_actions_on_a_trusted_host(far):
    b, gpu = far([_BOSS])
    gpu.nodes = [FAR_NODE, FAR_LEAD]
    act = {**SHOWN, "session": "gpu:tmux-1-1", "node": "w9", "agent": "claude", "native_id": SID_A}
    assert b.run({**act, "action": "bus_move", "lead": "gpu/@lead"}) == [("gpu", "bus_move", "w9", None, "lead")]
    b.calls.clear()
    assert b.run({**act, "action": "bus_move", "lead": "none"}) == [("gpu", "bus_move", "w9", None, "none")]
    b.calls.clear()
    assert b.run({**act, "action": "bus_rm", "native_id": SID_B}, {**act, "action": "bus_rm", "native_id": None}) == []
    join = {"action": "bus_join", "session": "gpu:tmux-1-2", "agent": "claude", **TO_BOSS}
    assert b.run({**join, "agent_session": SID_A}) == []  # another session runs there now
    assert b.run({**join, "agent_session": SID_B}) == [("gpu", "bus_join", SID_B, "mac/@boss")]


def test_an_existing_lead_on_another_host_must_be_the_same_session(far, monkeypatch):
    """Second review 1: checked on the lead's own host, just before the join, also after a wait."""
    b, gpu = far()
    monkeypatch.setattr(bus, "knows_lead", lambda lead: True)
    pc = _Pc()
    gpu.others, gpu.nodes = [pc], [FAR_NODE]
    move = {**SHOWN, "action": "bus_move", "session": "gpu:tmux-1-1", "node": "w9", "agent": "claude", "native_id": SID_A}
    drop = {**FAR_A, "node": "w9", "role": "worker"}
    local = {"action": "bus_move", "session": "S1", "node": "w1", "agent": "codex", "native_id": "t-1"}
    assert b.run({**drop, **PC_BOSS}) == [("gpu", "bus_move", "w9", None, "pc/@boss")]
    assert b.run({**move, **PC_BOSS})[1:] == [("gpu", "bus_move", "w9", None, "pc/@boss")]
    assert b.run({**MAC_1, **PC_BOSS}, {**local, **PC_BOSS})[2:] == [("bus_join", "S1", "pc/@boss"),
                                                                     ("bus_move", "w1", None, "pc/@boss")]
    b.calls.clear()
    pc.nodes[0]["native_id"] = "replacement"
    assert b.run({**drop, **PC_BOSS}, {**move, **PC_BOSS}, {**MAC_1, **PC_BOSS}, {**local, **PC_BOSS}) == []
    assert b.notes == ["@boss now belongs to another session; try again"] * 4
    pc.nodes[0].update(native_id=SID_B, gone_at=5.0)
    assert b.run({**drop, **PC_BOSS}) == [] and "not a live lead" in b.notes[-1]
    assert b.run({**drop, **PC_BOSS, "lead_native_id": None}) == [] and "cannot verify the lead" in b.notes[-1]
    pc.device = "other"
    assert b.run({**drop, **PC_BOSS}) == []
    pc.trust, looks = False, pc.looks  # not trusted: agent-bus checks the name only
    assert len(b.run({**drop, **PC_BOSS})) == 1 and pc.looks == looks


def test_the_lead_on_another_host_is_replaced_during_the_wait(far):
    b, gpu = far()
    gpu.others, gpu.unsynced = [_Pc()], 1
    run = gpu.run
    gpu.run = lambda job, timeout=20.0: (gpu.others[0].nodes[0].update(native_id="x"), run(job))[1]
    assert b.run({**FAR_A, **PC_BOSS}) == [] and len(gpu.sent) == 1
    assert "@boss now belongs to another session" in b.notes[0]


def test_a_menu_choice_of_a_lead_on_this_mac_must_be_the_same_session(far):
    """Second review 2."""
    b, gpu = far([_BOSS])
    gpu.nodes = [FAR_NODE]
    move = {**SHOWN, "action": "bus_move", "session": "gpu:tmux-1-1", "node": "w9", "agent": "claude", "native_id": SID_A}
    assert b.run({**move, **TO_BOSS}) == [("gpu", "bus_move", "w9", None, "mac/@boss")]
    b.calls.clear()
    b.sql("UPDATE nodes SET native_id='replacement' WHERE name='boss'")
    join = {"action": "bus_join", "session": "gpu:tmux-1-2", "agent": "claude", "agent_session": SID_B}
    down = {**move, "action": "bus_role", "role": "worker"}
    assert b.run({**move, **TO_BOSS}, {**down, **TO_BOSS}, {**join, **TO_BOSS}, {**move, "lead": "boss"}) == []
    assert b.notes == ["@boss now belongs to another session; try again"] * 3 + ["cannot verify the lead @boss"]


def test_the_same_device_name_is_seen_without_a_row(far):
    """Second review 4: the lead on the session's own host has no tmux pane, so no row."""
    b, gpu = far()
    gpu.nodes = [{**FAR_LEAD, "name": "boss"}]
    gpu.others = [_Pc("gpu2", device="gpu")]
    join = {"action": "bus_join", "session": "gpu:tmux-1-1", "agent": "claude", "agent_session": SID_A, "lead": "gpu/@boss"}
    drop = {**FAR_A, "lead": "gpu/@boss"}
    assert b.run(join, drop) == [] and all("the same agent-bus device name (gpu)" in n for n in b.notes)
    gpu.nodes = []  # the session's own host has no node at all: its device name is read fresh
    assert b.run(join, drop) == [] and len(b.notes) == 4
    assert all("the same agent-bus device name (gpu)" in n for n in b.notes)


@pytest.mark.parametrize("trust", [True, False])
def test_a_worker_whose_lead_is_on_a_third_host(far, monkeypatch, trust):
    """Second review 5: the row under the cursor is on rad, its lead is on pc. For a session of this Mac this
    worked before trusted devices, so also with trust off."""
    b, gpu = far()
    monkeypatch.setattr(bus, "knows_lead", lambda lead: lead == "pc/@boss")
    pc, rad = _Pc(trust=trust), _Pc("rad", lead=None, trust=trust)
    rad.rows = {"tmux-1-1": {"bus": {"name": "w", "device": "rad", "lead": "pc/@boss"}}}
    gpu.others = [pc, rad]
    assert b.run({**MAC_1, **PC_BOSS}) == [("bus_join", "S1", "pc/@boss")]
    assert b.run({**FAR_A, **PC_BOSS})[1:] == [("gpu", "bus_join", SID_A, "pc/@boss")]
    assert b.run({**MAC_1, "lead": "pc/@boss"})[2:] == [("bus_join", "S1", "pc/@boss")]  # a lead of unknown host


def test_an_existing_team_on_another_host_without_agent_bus_on_this_mac(far):
    """Second review 6."""
    b, gpu = far(mac=("local", False))
    gpu.others = [_Pc()]
    assert b.run({**FAR_A, **PC_BOSS}) == [("gpu", "bus_join", SID_A, "pc/@boss")]


def test_the_panel_gets_the_leads_of_each_host():
    """Second review 4 and 6: from the nodes, not from the rows, and only what the panel can decode."""
    h = remote.Host({"name": "gpu", "connect": ["true"]})
    lead = {"name": "boss", "kind": "claude", "native_id": SID_A, "role": "orchestrator", "device": "gpu", "team_name": " T "}
    h.nodes = [lead, {**lead, "name": "w", "role": "worker"}, {**lead, "name": "old", "gone_at": 5.0}, {**lead, "name": 7},
               {**lead, "native_id": None}, {**lead, "name": "b2", "device": "local", "team_name": 3}]
    assert trusted.host_leads([h]) == []  # no fresh scan
    h.ts = time.time()
    first = {"host": "gpu", "trusted": False, "name": "boss", "agent": "claude", "native_id": SID_A, "device": "gpu",
             "team_name": "T"}
    assert trusted.host_leads([h]) == [first, {**first, "name": "b2", "device": None, "team_name": None}]
    assert trusted.named_by([h], "gpu") == {"gpu"} and trusted.named_by([h], "pc") == set()


def test_menu_actions_need_the_conversation_of_the_row(far):
    """Codex 4: the pane runs a new conversation, and the node of the old one is still there."""
    b, gpu = far()
    gpu.nodes = [FAR_NODE, FAR_LEAD]
    act = {**SHOWN, "action": "bus_rm", "session": "gpu:tmux-1-1", "node": "w9", "agent": "claude", "native_id": SID_A}
    team = {**act, "action": "bus_team", "node": "lead", "native_id": SID_B, "team_name": "T"}
    gpu.rows["tmux-1-1"] = gpu.row(1, SID_B)
    assert b.run(act, team) == []
    gpu.rows["tmux-1-1"] = gpu.row(1, SID_A)
    no_row = {k: v for k, v in act.items() if k not in SHOWN}
    assert b.run(no_row, {**act, "node": "lead", "native_id": SID_B}) == []  # not named, or a node of another row
    assert b.run(act, team) == [("gpu", "bus_rm", "w9", None, None), ("gpu", "bus_team", "lead", None, None)]


def test_close_needs_the_screen_of_codex_and_agy(far):
    """Codex 7: with no screen, an agy session always looks idle."""
    b, gpu = far()
    row = gpu.rows["tmux-1-1"]
    close = {"action": "close", "session": "gpu:tmux-1-1", "agent_session": SID_A, "last": 50.0}
    for agent in ("agy", "codex"):
        row["agent"] = agent
        for read in (False, None):
            row["screen_read"] = read
            b.run({**close, "agent": agent})
        assert not gpu.killed and "cannot read the screen" in b.notes[-1]
        row["screen_read"] = True
        b.run({**close, "agent": agent})
        assert gpu.killed.pop() == "%1"


def test_close_a_codex_session_after_a_normal_turn(far):
    """Codex 8: its state is "done", not "idle"."""
    b, gpu = far()
    gpu.rows["tmux-1-1"].update(agent="codex", state=daemon.states.codex_seed_state({"type": "task_complete"})[0],
                                screen_read=True)
    close = {"action": "close", "session": "gpu:tmux-1-1", "agent": "codex", "agent_session": SID_A, "last": 50.0}
    b.run({**close, "last": 20.0})
    assert not gpu.killed  # it ran again
    b.run(close)
    assert gpu.killed == ["%1"]


def test_the_scan_says_if_a_screen_was_read_and_if_bus_is_there(tmp_path):
    """Codex 7 and 11."""
    from test_remote import NOW, scan_output

    out = scan_output("")
    end = f"{remote.MARK} end"
    pane = next(p["pane_id"] for p in remote.parse_output(out)["panes"])
    key = next(k for k, r in remote.build_rows(remote.parse_output(out), NOW).items())
    pane = remote.build_rows(remote.parse_output(out), NOW)[key]["pane"]
    for body, read in (("", False), ("\nhello", True)):
        parsed = remote.parse_output(out.replace(end, f"{remote.MARK} screen {pane}{body}\n{end}"))
        row = remote.build_rows(parsed, NOW)[key]
        assert row["screen_read"] is read and all(str(row[k]).isdigit() for k in ("session_pid", "pane_pid", "tmux_pid"))
    line = next(x for x in remote.collect_script().splitlines() if "hasbus" in x)
    for there in (False, True):
        if there:
            (tmp_path / ".local/bin").mkdir(parents=True)
            (tmp_path / ".local/bin/bus").write_text("#!/bin/sh\n")
            (tmp_path / ".local/bin/bus").chmod(0o755)
        got = subprocess.run(["sh", "-c", f"S={remote.MARK}\n{line}\necho \"$S end\""], capture_output=True, text=True,
                             env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}).stdout
        assert remote.parse_output(got)["has_bus"] is there


def test_close_refuses_a_finished_codex_session_with_a_prompt(far):
    """Second review 8."""
    b, gpu = far()
    gpu.rows["tmux-1-1"].update(agent="codex", state="done", screen_read=True, blocked=True)
    close = {"action": "close", "session": "gpu:tmux-1-1", "agent": "codex", "agent_session": SID_A, "last": 50.0}
    b.run(close)
    assert not gpu.killed and "waits for you" in b.notes[0]
    pane = dict.fromkeys(remote.FIELDS, "1") | {"pane_id": "%5", "pane_pid": "10", "pane_title": "x"}
    done = json.dumps({"type": "event_msg", "payload": {"type": "task_complete"}})
    for screen, blocked in ((["Update available!", "Press enter to continue"], True), (["hello"], False)):
        parsed = {**remote.parse_output(""), "host": "h", "panes": [pane], "screens": {"%5": screen},
                  "ps": {10: (1, 0, 0, "zsh", "zsh"), 11: (10, 0, 0, "codex", "codex")},
                  "codex": [{"pid": 11, "path": f"/x/rollout-{SID_A}.jsonl", "mtime": 100.0, "tail": done}]}
        row = remote.build_rows(parsed, time.time())["tmux-1-5"]
        assert (row["state"], row["blocked"], row["session_pid"]) == ("done", blocked, 11)


@pytest.mark.parametrize("agent", ["codex", "agy"])
def test_close_checks_the_conversation_of_codex_and_agy(tmux, agent):
    """Second review 3: the person can switch the conversation in the same process. A real process has the file open."""
    d, run = tmux
    h = remote.Host({"name": "gpu", "trusted": True, "connect": ["env", "-u", "TMUX", f"TMUX_TMPDIR={d}", f"HOME={d}", "sh", "-c"]},
                    log=lambda kind, **kw: None)
    folder = os.path.join(d, ".codex/sessions/2026" if agent == "codex" else "agy/presence")
    os.makedirs(folder)

    def file(sid, source="user"):
        path = os.path.join(folder, f"rollout-2026-12-28T10-00-00-{sid}.jsonl" if agent == "codex" else f"{sid}.lock")
        with open(path, "w") as f:
            f.write(json.dumps({"payload": {"thread_source": source}}) + "\n")
        return path

    def pane(*paths):
        """A pane whose agent process (a sleep) has these files open."""
        opened = " ".join(f"{i}<{p}" for i, p in enumerate(paths, 3))
        server, pane_id, shell = run("new-window", "-d", "-P", "-F", "#{pid} #{pane_id} #{pane_pid}", "-t", "a",
                                     f"sleep 300 {opened} & wait").split()
        for _ in range(100):
            pid = subprocess.run(["pgrep", "-P", shell], capture_output=True, text=True).stdout.strip()
            if pid and all(os.path.realpath(p) in subprocess.run(
                    ["sh", "-c", trusted.OPEN_FILES.replace("{pid}", pid)], capture_output=True, text=True).stdout for p in paths):
                break
            time.sleep(0.05)
        return {"agent": agent, "agent_session": SID_A, "pane": pane_id, "session_pid": int(pid), "pane_pid": shell,
                "tmux_pid": server}

    a, b = file(SID_A), file(SID_B)
    changed = "another session runs in that pane now; try again"
    for row in (pane(b), pane(a, b), pane()):  # switched; two at once: not clear; none
        assert trusted.close_pane(h, row) == changed
    paths = [a, file("33333333-3333-4333-8333-333333333333", "subagent")] if agent == "codex" else [a]
    row = pane(*paths)
    assert trusted.close_pane(h, {**row, "tmux_pid": "1"}) == changed
    assert trusted.close_pane(h, row) is None
    assert len(run("list-panes", "-s", "-t", "a").splitlines()) == 5  # two of the fixture, three refused


def test_close_on_a_trusted_host(far):
    b, gpu = far()
    close = {"action": "close", "session": "gpu:tmux-1-1", "agent": "claude", "agent_session": SID_A, "last": 50.0}
    b.run({**close, "agent_session": SID_B}, {**close, "last": 20.0}, {**close, "last": None},
          {**close, "session": "gpu:tmux-1-9"})
    for state in ("working", "waiting"):
        gpu.rows["tmux-1-1"]["state"] = state
        b.run(close)
    assert not gpu.killed and len(b.notes) == 6
    gpu.rows["tmux-1-1"]["state"] = "idle"
    b.run(close)
    assert gpu.killed == ["%1"] and gpu.asked[-1] == ["%1"]  # its screen was read for a prompt


def test_panel_rows_say_if_the_host_is_trusted():
    h = remote.Host({"name": "gpu", "connect": ["true"], "trusted": True})
    h.rows, h.ts = {"tmux-1-1": {**_Gpu.row(1, SID_A), "key": "tmux-1-1", "active": False}}, time.time()

    def rows():
        return daemon.remote_panel_rows([h], time.time(), 0, None, {}, set(), {}, set(), False)

    assert rows()[0]["trusted"] is False and rows()[0]["bus_ok"] is False
    h.has_bus = True
    assert rows()[0]["bus_ok"] is True  # from the host, not from this Mac
    h.check_trust()
    assert rows()[0]["trusted"] is True and rows()[0]["agent_session"] == SID_A


def test_program_supports_env_trampoline_and_direct_python_shebangs(tmp_path):
    """Test all 3 remote `bus` shebang styles (env python3, /bin/sh trampoline with spaces + uv fallback, direct)."""
    h = _Shell(tmp_path, [_BOSS])
    req = {"action": "bus_team", "node": "boss", "agent": "claude", "native_id": "c-9", "team_name": "Alpha"}
    space_dir = tmp_path / "venv with spaces" / "bin"
    space_dir.mkdir(parents=True)
    spaced_py = space_dir / "python3"
    spaced_py.write_text(h.py.read_text())
    spaced_py.chmod(0o755)

    # 1) Direct `#! /path/with spaces/python3` (with leading space and CRLF).
    h.bus.write_bytes(f"#! {spaced_py}\r\n".encode())
    h.bus.chmod(0o755)
    assert trusted.run_action(h.host, req) == (True, "")

    # 2) `#!/usr/bin/env python3` (and `#!/usr/bin/env -S python3`) with `python3` on remote PATH.
    env_host = remote.Host({"name": "gpu", "trusted": True, "connect": [
        "env", f"HOME={h.home}", f"AGENT_BUS_DIR={tmp_path}",
        f"PATH={space_dir}:/usr/bin:/bin", "sh", "-c"]}, log=lambda kind, **kw: None)
    for shebang in ("#!/usr/bin/env python3\n", "#!/usr/bin/env -S python3\n"):
        h.bus.write_text(shebang)
        h.bus.chmod(0o755)
        assert trusted.run_action(env_host, req) == (True, "")

    # 3a) `#!/bin/sh` pip/uv trampoline pointing to a venv path with spaces.
    h.bus.write_text(f"#!/bin/sh\n'''exec' \"{spaced_py}\" \"$0\" \"$@\"\n' '''\n")
    h.bus.chmod(0o755)
    assert trusted.run_action(h.host, req) == (True, "")

    # 3b) Generic `#!/bin/sh` wrapper with no inline python path -> falls back to ~/.local/share/uv/tools/agent-bus/bin/python3.
    uv_py = h.home / ".local" / "share" / "uv" / "tools" / "agent-bus" / "bin" / "python3"
    uv_py.parent.mkdir(parents=True)
    uv_py.write_text(h.py.read_text())
    uv_py.chmod(0o755)
    h.bus.write_text("#!/bin/sh\necho wrapper\n")
    h.bus.chmod(0o755)
    assert trusted.run_action(h.host, req) == (True, "")
    assert len(h.ran()) == 5


def test_close_script_rejects_leading_dash_and_agy_close_enforces_last(far):
    base = {"agent": "claude", "agent_session": SID_A, "pane": "%1", "session_pid": 101,
            "pane_pid": "100", "tmux_pid": "99"}
    for bad_sid in ("-q", "--help", "-e", "-f/etc/passwd", "", "a b", "a;b"):
        assert trusted.close_script({**base, "agent_session": bad_sid}) is None
    script = trusted.close_script(base)
    assert script is not None and f"grep -Fq -- {SID_A}" in script

    # Remote agy close enforces `last` timestamp guard when `last` is provided.
    b, gpu = far()
    gpu.rows["tmux-1-1"].update(agent="agy", state="idle", screen_read=True, since=50.0)
    close_stale = {"action": "close", "session": "gpu:tmux-1-1", "agent": "agy", "agent_session": SID_A, "last": 20.0}
    b.run(close_stale)
    assert not gpu.killed and "ran again since the list" in b.notes[-1]
    b.run({**close_stale, "last": 50.0})
    assert gpu.killed == ["%1"]
