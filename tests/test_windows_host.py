import asyncio
import json
import re
import subprocess

import pytest

from agent_hover import bus, daemon, remote, states, windows_host

NOW = 1792750000.0
SIDS = [f"d9541dca-fd05-4871-8f33-8b2eb241a82{i}" for i in range(5)]
M = remote.MARK


def config(**kw):
    return {"remote": {"hosts": [{"name": "office", "os": "windows", "connect": ["ssh", "office"],
                                  "wsl": "Ubuntu-24.04", **kw}]}}


def host(**kw):
    (h,) = remote.load_hosts(config(**kw), log=lambda kind, **k: None)
    return h


def session(pid, i, pane="-", ms=1000, kb=204800, **kw):
    info = {"pid": pid, "sessionId": SIDS[i], "cwd": "C:\\Users\\me\\Documents\\proj", "status": "idle",
            "statusUpdatedAt": NOW * 1000 - 5000, "startedAt": NOW * 1000 - 9000 + i, "name": f"proj-{i}",
            "nameSource": "derived", "entrypoint": "cli", **kw}
    return [f"{M} claude", json.dumps(info), f"{M} win", f"{pid} {pane} {ms} {kb}"]


def windows_scan(*sessions, wsl="running", end=True, nodes=None):
    lines = [f"{M} host OFFICE-PC"] + [line for s in sessions for line in s]
    lines += [f"{M} bus", nodes if isinstance(nodes, str) else json.dumps(nodes)] if nodes is not None else []
    lines += [f"{M} wsl {wsl}"]
    return "\r\n".join(lines + ([f"{M} end"] if end else [])) + "\r\n"  # PowerShell ends lines with CRLF


def linux_scan(*panes, nodes=None):
    rows = []
    for number, title in panes:
        v = {"pid": "377", "pane_id": f"%{number}", "session_name": "main", "window_index": str(number),
             "pane_pid": str(500 + number), "pane_active": "1", "window_active": "1", "session_attached": "1",
             "pane_current_path": "/home/me", "window_name": "win", "pane_index": "1", "pane_title": title}
        rows.append(remote.SEP.join(v[f] for f in remote.FIELDS))
    return "\n".join([f"{M} host wsl-box", f"{M} panes", *rows, f"{M} ps", "502 1 0.0 4000 init /init",
                      *([f"{M} bus", json.dumps(nodes)] if nodes is not None else []), f"{M} end", ""])


def answers(monkeypatch, windows, linux):
    """Fake both commands of a scan; returns the list of (command, stdin script) that ran."""
    ran = []

    def fake(cmd, input=None, **kw):
        ran.append((cmd[-1], input.decode()))
        out = linux if cmd[-1].startswith("wsl.exe") else windows
        return subprocess.CompletedProcess(cmd, 0 if out is not None else 1, (out or "").encode(), b"")
    monkeypatch.setattr(windows_host.subprocess, "run", fake)
    return ran


def test_config_makes_a_windows_host():
    h = host()
    assert isinstance(h, windows_host.WindowsHost) and h.interval == windows_host.INTERVAL_S
    assert host(interval_s=30).interval == 30
    assert type(remote.load_hosts({"remote": {"hosts": [{"name": "a", "connect": ["ssh", "a"]}]}})[0]) is remote.Host


@pytest.mark.parametrize("bad", ["a b", "x'; rm", "", 5, "Ubuntu\n"])
def test_bad_wsl_name_is_refused(bad):
    said = []
    assert remote.load_hosts(config(wsl=bad), log=lambda kind, **kw: said.append(kw["why"])) == []
    assert said == ["bad wsl name"]


def test_script_reads_only():
    script = windows_host.collect_script("Ubuntu-24.04", [("claude", SIDS[0], None), ("claude", "../../etc", None)])
    assert script.isascii() and SIDS[0] in script and "../../etc" not in script
    for word in ("Set-", "Remove-", "Out-File", "Add-", "Stop-", "Start-", "New-Item", "--shutdown", "--exec", " -d ", " > "):
        assert word not in script, word
    assert "'Open', 'Read'" in script and script.endswith('"$S end"\n' + windows_host.END_LINE + "\n")
    assert "wsl.exe" not in windows_host.collect_script()


def test_powershell_reads_the_script_up_to_the_end_line(monkeypatch):
    """The end of stdin sometimes never comes over ssh to Windows: PowerShell must stop at END_LINE,
    and give up by itself before the Mac does (it cannot stop a process on the PC)."""
    ran = answers(monkeypatch, windows_scan(session(10, 0)), linux_scan((1, "x")))
    assert host().scan(NOW)
    (command, script), (wsl_cmd, wsl_script) = ran
    lines, wsl_lines = script.splitlines(), wsl_script.splitlines()
    assert command == windows_host.POWERSHELL and lines[-1] == windows_host.END_LINE
    assert lines.count(windows_host.END_LINE) == 1
    assert wsl_cmd == windows_host.wsl_command("Ubuntu-24.04") and wsl_lines[-1] == windows_host.END_LINE
    assert wsl_lines.count(windows_host.END_LINE) == 1
    assert "%" not in wsl_cmd and wsl_cmd.count('"') == 2 and wsl_cmd.endswith('"')
    cmd = windows_host.POWERSHELL
    assert f"$l -eq '{windows_host.END_LINE}'" in cmd and "[Console]::In." not in cmd and "ReadToEnd" not in cmd
    assert f"AddSeconds({windows_host.READ_S})" in cmd and windows_host.READ_S < 30  # the Mac waits 30 s
    assert "%" not in cmd and cmd.count('"') == 2 and cmd.endswith('"')  # cmd.exe passes it on unchanged


def test_session_in_a_pane_and_outside(monkeypatch):
    ran = answers(monkeypatch, windows_scan(session(10, 0, status="busy"), session(20, 1, "tmux-377-2", status="waiting")),
                  linux_scan((1, "wsl-box"), (2, "✳ Fix the loader")))
    h = host()
    assert h.scan(NOW) and set(h.rows) == {"win-10", "tmux-377-2"}
    out, tmux = h.rows["win-10"], h.rows["tmux-377-2"]
    assert (out["name"], out["state"], out["cwd"], out["pane"]) == (
        "proj-0", states.WORKING, "C:/Users/me/Documents/proj", "")
    assert (tmux["name"], tmux["state"], tmux["pane"], tmux["tmux_session"], tmux["window"]) == (
        "Fix the loader", states.WAITING, "%2", "main", "2")
    assert out["since"] == NOW - 5 and out["mem_mb"] == 200 and out["agent_session"] == SIDS[0]
    assert [c for c, _ in ran] == [windows_host.POWERSHELL, windows_host.wsl_command("Ubuntu-24.04")]


@pytest.mark.parametrize("title, source, name", [
    ("✳ Claude Code", "derived", "proj-1"), ("wsl-box", "derived", "proj-1"),
    ("✳ Fix the loader", "user", "proj-1"), ("✳ Fix the loader", "derived", "Fix the loader")])
def test_row_name(monkeypatch, title, source, name):
    answers(monkeypatch, windows_scan(session(20, 1, "tmux-377-2", nameSource=source)), linux_scan((2, title)))
    h = host()
    assert h.scan(NOW) and h.rows["tmux-377-2"]["name"] == name


def test_stopped_wsl_is_never_started(monkeypatch):
    ran = answers(monkeypatch, windows_scan(session(20, 1, "tmux-377-2"), wsl="stopped"), linux_scan((2, "x")))
    h = host()
    assert h.scan(NOW) and set(h.rows) == {"win-20"}
    assert h.peek("%2") == [] and h.select("%2") is False and h.client_snapshot() == ([], None)
    assert [c for c, _ in ran] == [windows_host.POWERSHELL]


def test_pane_of_an_older_tmux_server_or_used_twice(monkeypatch):
    answers(monkeypatch, windows_scan(session(30, 2, "tmux-377-2"), session(20, 1, "tmux-377-2"), session(40, 3, "tmux-99-2")),
            linux_scan((2, "x")))
    h = host()
    assert h.scan(NOW) and {k: r["agent_session"] for k, r in h.rows.items()} == {
        "tmux-377-2": SIDS[1], "win-30": SIDS[2], "win-40": SIDS[3]}  # the older session has the pane


def test_failed_wsl_scan_keeps_the_panes_for_a_while(monkeypatch):
    windows = windows_scan(session(20, 1, "tmux-377-2"))
    answers(monkeypatch, windows, linux_scan((2, "x")))
    h = host()
    assert h.scan(NOW)
    answers(monkeypatch, windows, None)
    assert h.scan(NOW + 10) and set(h.rows) == {"tmux-377-2"}
    assert h.scan(NOW + 10 + windows_host.LINUX_KEEP_S) and set(h.rows) == {"win-20"}


def test_no_full_answer_is_offline(monkeypatch):
    answers(monkeypatch, windows_scan(session(10, 0), end=False), None)
    h = host()
    assert h.scan(NOW) is False and not h.online and h.rows == {}


def test_skips_print_mode_and_unknown_process(monkeypatch):
    lost = session(50, 4)[:2]  # a status file with no process line
    answers(monkeypatch, windows_scan(session(10, 0, entrypoint="sdk-cli"), lost, wsl="stopped"), None)
    h = host()
    assert h.scan(NOW) and h.rows == {}


def test_cpu_from_two_scans(monkeypatch):
    h = host()
    answers(monkeypatch, windows_scan(session(10, 0, ms=1000), wsl="stopped"), None)
    assert h.scan(NOW) and h.rows["win-10"]["cpu"] is None
    answers(monkeypatch, windows_scan(session(10, 0, ms=6000), wsl="stopped"), None)
    assert h.scan(NOW + 10) and h.rows["win-10"]["cpu"] == 50.0
    answers(monkeypatch, windows_scan(session(10, 0, ms=2000), wsl="stopped"), None)  # a child ended
    assert h.scan(NOW + 20) and h.rows["win-10"]["cpu"] == 0.0


def test_attach_command():
    h = host()
    assert h.attach_command({"pane": "%2", "window": "2", "tmux_session": "main"}) == (
        'ssh -t office \'wsl.exe -d Ubuntu-24.04 -- sh -c "tmux attach -t %2 \\; select-window -t %2 \\; select-pane -t %2"\'')
    assert h.attach_command({"pane": ""}) is None and host(wsl=None).attach is None


def test_keys_and_panel_row(monkeypatch):
    assert remote.split_sid("office:win-10") == ("office", "win-10") and remote.split_sid("office:win-x") is None
    answers(monkeypatch, windows_scan(session(10, 0), session(20, 1, "tmux-377-2")), linux_scan((2, "x")))
    h = host()
    h.scan(NOW)
    rows = daemon.remote_panel_rows([h], NOW, NOW, "", {}, set(), {}, set(), False)
    assert {r["session"]: r["place"] for r in rows} == {"office:win-10": None, "office:tmux-377-2": "main:2"}


def test_click_and_peek_outside_tmux(monkeypatch):
    said = []
    monkeypatch.setattr(daemon, "log", lambda kind, **kw: said.append((kind, kw)))
    h = host()
    assert h.peek("") == [windows_host.NO_PANE]
    assert asyncio.run(daemon.raise_remote(None, h, {"pane": "", "tmux_session": ""}, {})) is False
    assert said == [("remote_raise", {"host": "office", "pane": "", "ok": False, "why": "not in tmux"})]


def test_marker_matches_the_key_format():
    pattern = re.search(r"AGENT_HOVER_PANE='\((.*?)\)'", windows_host.SCRIPT).group(1)
    assert re.fullmatch(pattern, remote.tmux_key("377", "%2"))


def node(name, i, role="worker", lead=None, device="office", **kw):
    return {"name": name, "kind": "claude", "native_id": SIDS[i], "role": role, "lead": lead, "label": "",
            "term_slot": None, "gone_at": None, "team_name": None, "device": device,
            "tasks": 0, "worker_tasks": 0, "created_tasks": 0, **kw}


def test_bus_sessions_in_a_pane_and_outside(monkeypatch):
    nodes = [node("lead", 0, "orchestrator", team_name="Reports", tasks=1, created_tasks=1),
             node("w1", 1, lead="lead", tasks=1, worker_tasks=1), node("closed", 4)]
    wsl_nodes = [node("wsl-one", 2, device="wsl-box")]  # the bus in WSL does not name a Windows session
    answers(monkeypatch, windows_scan(session(10, 0), session(20, 1, "tmux-377-2"), session(30, 2), nodes=nodes),
            linux_scan((2, "x"), nodes=wsl_nodes))
    h = host()
    assert h.scan(NOW) and set(h.rows) == {"win-10", "tmux-377-2", "win-30"}
    lead, w1 = h.rows["win-10"]["bus"], h.rows["tmux-377-2"]["bus"]
    assert (lead["name"], lead["role"], lead["team_name"], lead["device"], lead["created_tasks"]) == (
        "lead", "orchestrator", "Reports", "office", 1)
    assert (w1["name"], w1["team"], w1["worker_tasks"], w1["native_id"]) == ("w1", "lead", 1, SIDS[1])
    assert "bus" not in h.rows["win-30"]
    rows = {r["session"]: r["bus"] for r in daemon.remote_panel_rows([h], NOW, NOW, "", {}, set(), {}, set(), False)}
    assert rows["office:win-10"]["name"] == "lead" and rows["office:win-30"] is None


@pytest.mark.parametrize("devices", [("office", "wsl-box"), ("local", "local")])
def test_windows_and_wsl_teams_with_the_same_lead_name_stay_apart(monkeypatch, devices):
    win, wsl = devices
    linux = linux_scan((1, "x"), (3, "y"), nodes=[node("lead", 2, "orchestrator", device=wsl),
                                                 node("w1", 3, lead="lead", device=wsl)])
    claude = [line for pid, i in ((501, 2), (503, 3)) for line in (f"{M} claude", json.dumps(
        {"pid": pid, "sessionId": SIDS[i], "cwd": "/home/me", "status": "idle", "statusUpdatedAt": NOW * 1000}))]
    linux = linux.replace("502 1 0.0 4000 init /init", "\n".join(
        ["501 1 0.0 4000 claude claude", "503 1 0.0 4000 claude claude", *claude]))
    answers(monkeypatch, windows_scan(session(10, 0), session(20, 1), nodes=[
        node("lead", 0, "orchestrator", device=win), node("w1", 1, lead="lead", device=win)]), linux)
    h = host()
    assert h.scan(NOW)
    rows = daemon.remote_panel_rows([h], NOW, NOW, "", {}, set(), {}, set(), False)
    assert len(rows) == 4 and all(r["bus"]["team"] == "lead" for r in rows)
    by_id = {r["agent_session"]: r for r in rows}
    mixed = [SIDS[3], SIDS[0], SIDS[2], SIDS[1]]  # WSL worker, Windows lead, WSL lead, Windows worker
    for i, sid in enumerate(mixed):
        by_id[sid]["order"] = [i]
    bus.group_rows(rows)
    rows.sort(key=lambda r: r["order"])
    assert [(r["agent_session"], r["bus"]["name"], r["bus"].get("scope")) for r in rows] == [
        (SIDS[0], "lead", "windows"), (SIDS[1], "w1", "windows"), (SIDS[2], "lead", None), (SIDS[3], "w1", None)]


@pytest.mark.parametrize("wsl_device", ["office", "wsl-box"])
def test_windows_and_wsl_rows_cannot_share_a_bus_address(monkeypatch, tmp_path, wsl_device):
    linux = linux_scan((1, "x"), (3, "y"), nodes=[node("lead", 2, "orchestrator", device=wsl_device),
                                                 node("w1", 3, lead="lead", device=wsl_device)])
    claude = [line for pid, i in ((501, 2), (503, 3)) for line in (f"{M} claude", json.dumps(
        {"pid": pid, "sessionId": SIDS[i], "cwd": "/home/me", "status": "idle", "statusUpdatedAt": NOW * 1000}))]
    linux = linux.replace("502 1 0.0 4000 init /init", "\n".join(
        ["501 1 0.0 4000 claude claude", "503 1 0.0 4000 claude claude", *claude]))
    answers(monkeypatch, windows_scan(session(10, 0), session(20, 1), session(30, 4), nodes=[
        node("lead", 0, "orchestrator"), node("w1", 1, lead="lead"), node("w2", 4, lead="lead")]), linux)
    h = host()
    assert h.scan(NOW)
    rows = daemon.remote_panel_rows([h], NOW, NOW, "", {}, set(), {}, set(), False)
    live = [{"device": "office", "address": "@w2", "kind": "claude", "role": "worker", "lead": "lead",
             "cwd": "", "state": "idle", "updated_at": NOW},
            {"device": "office", "address": "@lead", "kind": "claude", "role": "orchestrator", "lead": "",
             "cwd": "", "state": "idle", "updated_at": NOW},
            {"device": "office", "address": "@w1", "kind": "claude", "role": "worker", "lead": "lead",
             "cwd": "", "state": "idle", "updated_at": NOW}]
    bus.attach_remote_presence(rows, live)
    bus.attach_join_leads(rows, [], ["office/@lead"], db_path=tmp_path / "bus.db")
    by_id = {r["agent_session"]: r["bus"] for r in rows}
    assert {by_id[s].get("scope") for s in (*SIDS[:2], SIDS[4])} == {"windows"} and {by_id[s].get("scope") for s in SIDS[2:4]} == {None}
    linked = sorted(s for s, b in by_id.items() if "remote_presence" in b)
    joins = sorted(s for s, b in by_id.items() if "join_lead" in b)
    shown = [s["address"] for s in bus.panel_remote_sessions(live, rows)]
    if wsl_device == "office":  # both buses claim office/@lead and office/@w1: no row may take them
        assert all(by_id[s]["presence_conflict"] is True for s in SIDS[:4])
        # w2 is only in the Windows bus: it keeps its link and its join, though its device is shared
        assert linked == joins == [SIDS[4]] and by_id[SIDS[4]]["join_lead"] == "office/@lead"
        assert "presence_conflict" not in by_id[SIDS[4]]
        assert shown == ["@lead", "@w1"]  # the published sessions show once, in rows of their own
    else:  # the WSL bus has its own device name: only the Windows rows are office/@...
        assert linked == joins == sorted((*SIDS[:2], SIDS[4]))
        assert {by_id[s]["join_lead"] for s in (*SIDS[:2], SIDS[4])} == {"office/@lead"}
        assert shown == []


def test_bus_session_shows_once_when_the_host_has_the_device_name(monkeypatch):
    answers(monkeypatch, windows_scan(session(10, 0), wsl="stopped", nodes=[node("w1", 0)]), None)
    h = host()
    assert h.scan(NOW)
    rows = daemon.remote_panel_rows([h], NOW, NOW, "", {}, set(), {}, set(), False)
    live = [{"device": "office", "address": f"@{name}", "kind": "claude", "role": "worker", "lead": "", "cwd": "",
             "state": "idle", "updated_at": NOW} for name in ("w1", "w2")]
    assert [s["address"] for s in bus.panel_remote_sessions(live, rows)] == ["@w2"]


@pytest.mark.parametrize("nodes", [None, [], "", "Traceback: no such table", '{"name": "w1"}'])
def test_no_bus_or_a_broken_one_keeps_the_rows(monkeypatch, nodes):
    answers(monkeypatch, windows_scan(session(10, 0), wsl="stopped", nodes=nodes), None)
    h = host()
    assert h.scan(NOW) and "bus" not in h.rows["win-10"]


def test_bus_script_fits_powershell():
    """BUS_PY goes through a PowerShell here-string and an ASCII pipe."""
    assert remote.BUS_PY.isascii() and not re.search(r"^\s*'@", remote.BUS_PY, re.M)
    assert "mode=ro" in remote.BUS_PY and remote.BUS_PY in windows_host.collect_script()
    compile(remote.BUS_PY, "BUS_PY", "exec")


def test_wsl_reader_exits_at_end_line_without_stdin_eof_and_times_out():
    """Simulates Win32-OpenSSH dropping stdin EOF: WSL reader must finish as soon as END_LINE arrives,
    run the script with stdin detached (/dev/null), and time out cleanly when END_LINE never arrives."""
    import time

    reader = windows_host.wsl_reader_script(read_s=1)
    # 1) Open stdin pipe (never closed): script runs and exits immediately upon END_LINE.
    proc = subprocess.Popen(["/bin/sh", "-c", reader],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        t0 = time.monotonic()
        payload = f'x="a   b * ?"; printf "%s\\n" "$x"\ncat\n{windows_host.END_LINE}\n'
        proc.stdin.write(payload.encode())
        proc.stdin.flush()
        # Deliberately keep proc.stdin open: both the reader and `cat` (stdin=/dev/null) must finish at once.
        out = proc.stdout.read()
        rc = proc.wait(timeout=3)
        assert rc == 0 and out == b"a   b * ?\n" and (time.monotonic() - t0) < 1.0
    finally:
        proc.stdin.close()
        if proc.poll() is None:
            proc.kill()
            proc.wait()

    # 2) Missing END_LINE with open stdin pipe: times out with code 3 without running partial commands.
    proc2 = subprocess.Popen(["/bin/sh", "-c", reader],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        proc2.stdin.write(b"echo NEVER_RUN\n")
        proc2.stdin.flush()
        out2 = proc2.stdout.read()
        err2 = proc2.stderr.read()
        rc2 = proc2.wait(timeout=4)
        assert rc2 == 3 and out2 == b"" and b"no end line" in err2
    finally:
        proc2.stdin.close()
        if proc2.poll() is None:
            proc2.kill()
            proc2.wait()
