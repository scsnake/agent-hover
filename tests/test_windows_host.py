import asyncio
import json
import re
import shutil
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
    assert "%" not in wsl_cmd and "$" not in wsl_cmd and "`" not in wsl_cmd
    assert "\n" not in wsl_cmd and "\r" not in wsl_cmd
    assert wsl_cmd.count('"') == 2 and wsl_cmd.endswith('"')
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
        rc = proc.wait(timeout=3)
        out = proc.stdout.read()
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
        rc2 = proc2.wait(timeout=4)
        out2 = proc2.stdout.read()
        err2 = proc2.stderr.read()
        assert rc2 == 3 and out2 == b"" and b"no end line" in err2
    finally:
        proc2.stdin.close()
        if proc2.poll() is None:
            proc2.kill()
            proc2.wait()

    # 3) Double-quoted outer shell simulation (`wsl.exe` passes `"..."` to `$SHELL -c`):
    # zero `$` or backticks may expand before stdin is read, both with and without `python3`.
    for candidate in (reader, reader.replace("command -v python3", "command -v __no_such_python3_bin__")):
        if "__no_such_python3_bin__" in candidate and not shutil.which("timeout"):
            continue
        outer_wrapped = f'sh -c "{candidate}"'
        proc3 = subprocess.Popen(["/bin/bash", "-c", outer_wrapped],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            proc3.stdin.write(
                (
                    'S=@@section; echo "$S ok"\n'
                    f"{windows_host.END_LINE}-partial\n"
                    f"{windows_host.END_LINE}\t\n"
                    "yes y 2>/dev/null | head -n 1; echo after; cat; exit 42\n"
                    f"{windows_host.END_LINE}\r\n"
                ).encode()
            )
            proc3.stdin.flush()
            rc3 = proc3.wait(timeout=3)
            out3 = proc3.stdout.read()
            err3 = proc3.stderr.read()
            assert rc3 == 42 and out3 == b"@@section ok\ny\nafter\n" and b"Broken pipe" not in err3
        finally:
            proc3.stdin.close()
            if proc3.poll() is None:
                proc3.kill()
                proc3.wait()

    if shutil.which("timeout"):
        no_py_timeout = reader.replace("command -v python3", "command -v __no_such_python3_bin__")
        proc4 = subprocess.Popen(["/bin/bash", "-c", f'sh -c "{no_py_timeout}"'],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            proc4.stdin.write(f"echo NEVER_RUN\n{windows_host.END_LINE}-partial\n{windows_host.END_LINE}\t\n".encode())
            proc4.stdin.flush()
            rc4 = proc4.wait(timeout=4)
            out4 = proc4.stdout.read()
            err4 = proc4.stderr.read()
            assert rc4 == 3 and out4 == b"" and b"no end line" in err4
        finally:
            proc4.stdin.close()
            if proc4.poll() is None:
                proc4.kill()
                proc4.wait()


def test_wsl_agents_false_partitions_linux_rows_and_matches_custom_attach_route(monkeypatch):
    """When a dedicated Linux `winpc-wsl` host (:2222) runs alongside Windows `winpc`
    (`"wsl_agents": false`), `winpc` runs `panes_only_script` to attach `win-console` panes
    without duplicating Linux rows or WSL bus nodes, and clicking `%2` matches a `:2222` tab."""
    win_h = windows_host.WindowsHost({
        "name": "winpc",
        "os": "windows",
        "connect": ["ssh", "office"],
        "attach": "ssh -t {host}-wsl 'tmux attach -t {pane} \\; select-window -t {pane} \\; select-pane -t {pane}'",
        "wsl": "Ubuntu-24.04",
        "wsl_agents": False,
        "share_connection": False,
    })
    assert win_h.wsl_agents is False
    assert win_h.config_signature()[-1] is False

    # Simulate pure Linux Claude running in pane %9 inside WSL alongside win-console Claude in %2.
    wsl_out = (
        "@@section host wsl-box\n"
        "@@section panes\n"
        "377|~|%2|~|main|~|1|~|500|~|1|~|1|~|1|~|/mnt/c/proj|~|win|~|0|~|✳ Win-console Claude\n"
        "377|~|%9|~|main|~|2|~|600|~|0|~|0|~|1|~|/home/me/linux-proj|~|lin|~|0|~|✳ Pure Linux Claude\n"
        "@@section ps\n"
        "600 377 0.0 1000 zsh -zsh\n"
        "601 600 1.0 50000 claude claude\n"
        "@@section claude\n"
        f'{{"pid": 601, "sessionId": "{SIDS[4]}", "cwd": "/home/me/linux-proj", "status": "idle", "statusUpdatedAt": {int(NOW * 1000)}}}\n'
        "@@section hasbus\n"
        "@@section bus_device winpc-wsl\n"
        '@@section bus\n[{"name": "lin-w", "kind": "claude", "native_id": "' + SIDS[4] + '", "role": "worker", "lead": null}]\n'
        "@@section end\n"
    )
    ran = answers(monkeypatch, windows_scan(session(20, 1, "tmux-377-2", status="waiting")), wsl_out)
    assert win_h.scan(NOW)
    # `winpc` runs lightweight `panes_only_script` (no `ps`, no `bus.db`), attaches `%2`, and ignores `%9` + WSL bus.
    assert "ps -A" not in ran[1][1] and "bus.db" not in ran[1][1]
    assert set(win_h.rows) == {"tmux-377-2"}
    assert win_h.wsl_bus_device is None and win_h.nodes == []

    wsl_h = remote.Host({"name": "winpc-wsl", "device": "winpc-wsl", "connect": ["ssh", "winpc-wsl"]})
    monkeypatch.setattr(wsl_h, "run", lambda script, timeout=20.0: (0, wsl_out))
    assert wsl_h.scan(NOW)
    assert set(wsl_h.rows) == {"tmux-377-9"}

    rows = daemon.remote_panel_rows([wsl_h, win_h], NOW, NOW, "", {}, set(), {}, set(), False)
    assert [r["session"] for r in rows] == ["winpc-wsl:tmux-377-9", "winpc:tmux-377-2"]

    # Shared WSL tmux session focus tracking across split Windows (`winpc`) + Linux (`winpc-wsl`) hosts:
    # even when `win_h` still holds an older snapshot (`NOW`) reporting `%2` active while `wsl_h` has a newer
    # snapshot (`NOW + 2`) reporting `%9` active, ONLY `%9` receives `focused=True` (keeping `%2` DONE/unseen).
    answers(monkeypatch, windows_scan(session(20, 1, "tmux-377-2", status="idle")), wsl_out)
    assert win_h.scan(NOW)
    last_focus, done_at = {}, {"winpc-wsl:tmux-377-9": NOW - 1, "winpc:tmux-377-2": NOW - 1}
    wsl_out_pane9_active = (
        "@@section host wsl-box\n"
        "@@section panes\n"
        "377|~|%2|~|main|~|1|~|500|~|0|~|0|~|1|~|/mnt/c/proj|~|win|~|0|~|✳ Win-console Claude\n"
        "377|~|%9|~|main|~|2|~|600|~|1|~|1|~|1|~|/home/me/linux-proj|~|lin|~|0|~|✳ Pure Linux Claude\n"
        "@@section ps\n"
        "600 377 0.0 1000 zsh -zsh\n"
        "601 600 1.0 50000 claude claude\n"
        "@@section claude\n"
        f'{{"pid": 601, "sessionId": "{SIDS[4]}", "cwd": "/home/me/linux-proj", "status": "idle", "statusUpdatedAt": {int(NOW * 1000)}}}\n'
        "@@section end\n"
    )
    monkeypatch.setattr(wsl_h, "run", lambda script, timeout=20.0: (0, wsl_out_pane9_active))
    assert wsl_h.scan(NOW + 2)
    focused_rows = {
        r["session"]: r
        for r in daemon.remote_panel_rows([wsl_h, win_h], NOW + 2, NOW - 100, "winpc:main", last_focus, set(), done_at, set(), False)
    }
    assert focused_rows["winpc-wsl:tmux-377-9"]["focused"] is True
    assert focused_rows["winpc-wsl:tmux-377-9"]["state"] == "idle"
    assert focused_rows["winpc-wsl:tmux-377-9"]["unseen"] is False
    assert focused_rows["winpc:tmux-377-2"]["focused"] is False
    assert focused_rows["winpc:tmux-377-2"]["state"] == "done"
    assert focused_rows["winpc:tmux-377-2"]["unseen"] is True
    # Unrelated host without machine-id and disjoint SSH targets/ports never shares focus even with `wsl_agents=False`.
    unrelated_h = remote.Host({"name": "unrelated-box", "connect": ["ssh", "unrelated-box"]})
    monkeypatch.setattr(unrelated_h, "run", lambda script, timeout=20.0: (0, wsl_out_pane9_active))
    assert unrelated_h.scan(NOW + 2)
    unrelated_rows = daemon.remote_panel_rows([unrelated_h, win_h], NOW + 2, NOW - 100, "winpc:main", {}, set(), {}, set(), False)
    assert next(r for r in unrelated_rows if r["session"] == "unrelated-box:tmux-377-9")["focused"] is False
    gw_a = remote.Host({"name": "gw-a", "connect": ["ssh", "-p", "2201", "10.0.0.5"]})
    gw_b = remote.Host({"name": "gw-b", "connect": ["ssh", "-p", "2202", "10.0.0.5"]})
    gw_a._ssh_dest_cache = ("u", "10.0.0.5", "2201")
    gw_b._ssh_dest_cache = ("u", "10.0.0.5", "2202")
    monkeypatch.setattr(gw_a, "run", lambda script, timeout=20.0: (0, wsl_out))
    monkeypatch.setattr(gw_b, "run", lambda script, timeout=20.0: (0, wsl_out_pane9_active))
    assert gw_a.scan(NOW) and gw_b.scan(NOW + 2)
    gw_rows = daemon.remote_panel_rows([gw_b, gw_a], NOW + 2, NOW - 100, "gw-a:main", {}, set(), {}, set(), False)
    assert next(r for r in gw_rows if r["session"] == "gw-b:tmux-377-9")["focused"] is False
    # Dynamic row-dependent attach (`ssh -t wsl-{session} ...`) shares focus both before and after destination warming.
    dyn_win_h = windows_host.WindowsHost({
        "name": "dyn-win",
        "os": "windows",
        "connect": ["ssh", "office"],
        "attach": "ssh -t wsl-{session} 'tmux attach -t {pane}'",
        "wsl": "Ubuntu-24.04",
        "wsl_agents": False,
    })
    dyn_wsl_h = remote.Host({"name": "wsl-main", "connect": ["ssh", "wsl-main"]})
    answers(monkeypatch, windows_scan(session(20, 1, "tmux-377-2", status="idle")), wsl_out)
    assert dyn_win_h.scan(NOW)
    monkeypatch.setattr(dyn_wsl_h, "run", lambda script, timeout=20.0: (0, wsl_out_pane9_active))
    assert dyn_wsl_h.scan(NOW + 2)
    dyn_win_h._ssh_dest_cache = ("bob", "office.example.test", "22")
    dyn_win_h._attach_dest_row_dependent = True
    dyn_win_h._attach_dest_resolved = True
    dyn_wsl_h._ssh_dest_cache = ("alice", "wsl-main", "22")
    dyn_wsl_h._attach_dest_cache = ("alice", "wsl-main", "22")
    dyn_wsl_h._attach_dest_resolved = True
    dyn_focus_rows = {
        r["session"]: r
        for r in daemon.remote_panel_rows([dyn_wsl_h, dyn_win_h], NOW + 2, NOW - 100, "dyn-win:main", {}, set(), {}, set(), False)
    }
    assert dyn_focus_rows["wsl-main:tmux-377-9"]["focused"] is True
    # A different WSL distro / machine-id on the same hostname never cross-focuses.
    wsl_out_with_mid = "@@section machine 0123456789abcdef0123456789abcdef\n" + wsl_out_pane9_active
    answers(monkeypatch, windows_scan(session(20, 1, "tmux-377-2", status="idle")), wsl_out_with_mid)
    assert win_h.scan(NOW + 3)
    other_distro_h = remote.Host({"name": "winpc-debian", "connect": ["ssh", "winpc-debian"]})
    monkeypatch.setattr(
        other_distro_h,
        "run",
        lambda script, timeout=20.0: (0, wsl_out_with_mid.replace("0123456789abcdef0123456789abcdef", "fedcba9876543210fedcba9876543210")),
    )
    assert other_distro_h.scan(NOW + 3)
    other_rows = daemon.remote_panel_rows([other_distro_h, win_h], NOW + 3, NOW - 100, "winpc:main", {}, set(), {}, set(), False)
    assert next(r for r in other_rows if r["session"] == "winpc-debian:tmux-377-9")["focused"] is False
    # `WindowsHost.tmux_ts` reflects when the WSL pane query starts (after PowerShell), not `scan()` start.
    fake_mono = [1000.0]
    monkeypatch.setattr(windows_host.time, "monotonic", lambda: fake_mono[0])
    monkeypatch.setattr(remote.time, "monotonic", lambda: fake_mono[0])
    monkeypatch.setattr(wsl_h, "run", lambda script, timeout=20.0: (0, wsl_out_pane9_active))
    assert wsl_h.scan(NOW + 11)  # Linux scanned at NOW + 11 (%9 active)

    def slow_ps_pipe(command, script, timeout):
        if command == windows_host.POWERSHELL:
            fake_mono[0] += 2.5  # PowerShell took 2.5 s; WSL query starts at NOW + 12.5 (%2 active)
            return 0, windows_scan(session(20, 1, "tmux-377-2", status="idle"))
        return 0, wsl_out

    monkeypatch.setattr(win_h, "_pipe", slow_ps_pipe)
    assert win_h.scan(NOW + 10)
    assert win_h.tmux_ts > wsl_h.tmux_ts
    race_rows = {
        r["session"]: r
        for r in daemon.remote_panel_rows([wsl_h, win_h], NOW + 13, NOW - 100, "winpc:main", {}, set(), {}, set(), False)
    }
    assert race_rows["winpc:tmux-377-2"]["focused"] is True
    assert race_rows["winpc-wsl:tmux-377-9"]["focused"] is False

    # No-argument `ssh_destinations()` works without class-scope shadowing, retries transient `None`,
    # and expands `{host}` in `attach`.
    calls = []

    def fake_global_dest(argv):
        calls.append(tuple(argv))
        if "winpc-wsl" in argv:
            return None if len(calls) == 2 else ("alice", "winpc.example.test", "2222")
        if "office" in argv:
            return ("bob", "winpc.example.test", "22")
        if "gateway" in argv:
            return ("me", "gateway.example.org", "22")
        return None

    monkeypatch.setattr(remote, "ssh_destination", fake_global_dest)
    assert win_h.ssh_destinations() == {("bob", "winpc.example.test", "22")}
    assert win_h.ssh_destinations() == {
        ("bob", "winpc.example.test", "22"),
        ("alice", "winpc.example.test", "2222"),
    }

    # Clicking pane `%2` reuses an existing `:2222` tab opened via `-t %9`, while rejecting `-d Debian`,
    # rejecting non-ASCII / `#` wrong-session targets (`工作`, `work#1`), rejecting `tmux attach -x -t other`,
    # rejecting `-L alt`, and rejecting flattened `ps` nested SSH commands (`cd /tmp&&ssh inner ...`).
    expanded_attach_for_9 = win_h.attach_command({"pane": "%9", "window": "2", "tmux_session": "main"})
    hits = remote.fallback_target_ttys(
        win_h,
        "main",
        {
            "/dev/ttys009": "✳ Pure Linux Claude",
            "/dev/ttys010": "✳ Pure Linux Claude",
            "/dev/ttys011": "main",
            "/dev/ttys012": "main",
            "/dev/ttys013": "main",
            "/dev/ttys014": "main",
            "/dev/ttys015": "main",
        },
        {"main"},
        set(),
        row_pane="%2",
        dest_resolver=fake_global_dest,
        tty_cmds_fn=lambda _: {
            "/dev/ttys009": [expanded_attach_for_9],
            "/dev/ttys010": ['ssh -t office \'wsl.exe -d Debian -- sh -c "tmux attach -t %9"\''],
            "/dev/ttys011": ['ssh gateway sh -c "exec ssh other tmux attach -t main"'],
            "/dev/ttys012": ["ssh winpc-wsl cd /tmp&&ssh inner tmux attach -t main"],
            "/dev/ttys013": ["ssh winpc-wsl tmux attach -t 工作"],
            "/dev/ttys014": ["ssh winpc-wsl tmux -L alt attach -t %9"],
            "/dev/ttys015": ["ssh winpc-wsl tmux attach -x -t other"],
        },
    )
    assert hits == ["/dev/ttys009"]

    # Unscoped `wsl.exe` custom `attach` on a Linux host rejects unverified explicit `-d Debian` tabs.
    unscoped_wsl_h = remote.Host({
        "name": "box-wsl",
        "connect": ["ssh", "winpc-wsl"],
        "attach": "ssh -t office 'wsl.exe -- tmux attach -t {pane}'",
    })
    assert remote.fallback_target_ttys(
        unscoped_wsl_h,
        "main",
        {"/dev/ttys016": "main"},
        {"main"},
        set(),
        row_pane="%1",
        dest_resolver=fake_global_dest,
        tty_cmds_fn=lambda _: {"/dev/ttys016": ["ssh -t office 'wsl.exe -d Debian -- tmux attach -t main'"]},
    ) == []

    # Post-destination SSH options, Windows shell wrappers, `sudo`, shell conditionals, `wsl.exe ~`, and `-x`.
    assert remote._parse_local_ssh_detail_full("ssh pc -t tmux attach -t main")[:3] == (["ssh", "pc", "-t"], "main", True)
    assert remote._parse_local_ssh_detail_full("ssh pc -- tmux attach -t main")[:3] == (["ssh", "pc"], "main", True)
    assert remote._parse_local_ssh_detail_full("ssh -t pc 'sudo -u alice tmux attach -x -t main'")[:3] == (
        ["ssh", "-t", "pc"],
        "main",
        True,
    )
    assert remote._parse_local_ssh_detail_full(
        "ssh -t pc 'if tmux has-session -t main; then tmux attach -t main; else tmux new -s main; fi'"
    )[:3] == (["ssh", "-t", "pc"], "main", True)
    assert remote._parse_local_ssh_detail_full("ssh -t pc cmd.exe /c wsl.exe -d Ubuntu -- tmux attach -t main")[:3] == (
        ["ssh", "-t", "pc"],
        "main",
        True,
    )
    assert remote._parse_local_ssh_detail_full('ssh -t pc sh -lc "wsl.exe -d Debian -- tmux attach -t 工作"')[:3] == (
        ["ssh", "-t", "pc"],
        "工作",
        True,
    )
    assert remote._parse_local_ssh_detail_full("ssh pc tmux attach -t 工作")[:3] == (["ssh", "pc"], "工作", True)
    assert remote._parse_local_ssh_detail_full("ssh pc tmux attach -dt 'work#1'")[:3] == (["ssh", "pc"], "work#1", True)
    assert remote._parse_local_ssh_detail_full("tailscale ssh pc tmux new -As 工作")[:3] == (
        ["tailscale", "ssh", "pc"],
        "工作",
        True,
    )

    # Nested remote transport & WSL/socket conflict detection (including `wsl.exe ~ -d Debian` and `then ssh other`).
    assert remote._has_nested_remote_transport("tmux attach -t ssh \\; select-window -t ssh") is False
    assert remote._has_nested_remote_transport("ssh -t serverA 'tmux attach -t main'") is True
    assert remote._has_nested_remote_transport("if true; then ssh -t serverA 'tmux attach -t main'; fi") is True
    assert remote._has_nested_remote_transport("wsl.exe -d Ubuntu -- ssh -t serverA 'tmux attach -t main'") is True
    assert remote._has_nested_remote_transport("cmd.exe /c ssh -t serverA 'tmux attach -t main'") is True
    assert remote._has_nested_remote_transport("sh -c 'cd /tmp&&ssh.exe other tmux attach -t main'") is True
    assert remote._has_nested_remote_transport("env -u TMUX FOO=1 exec -a myssh ssh other") is True
    assert remote._parse_local_ssh_detail_full("ssh winpc-wsl cd /tmp&&ssh inner tmux attach -t main")[3] == (
        "cd /tmp&&ssh inner tmux attach -t main"
    )
    assert remote._has_nested_remote_transport(
        remote._parse_local_ssh_detail_full("ssh winpc-wsl cd /tmp&&ssh inner tmux attach -t main")[3]
    ) is True
    assert remote._parse_local_ssh_detail_full('ssh gateway sh -c "exec ssh other tmux attach -t main"')[3] == (
        'sh -c "exec ssh other tmux attach -t main"'
    )
    assert remote._has_nested_remote_transport(
        remote._parse_local_ssh_detail_full('ssh gateway sh -c "exec ssh other tmux attach -t main"')[3]
    ) is True
    assert remote._parse_local_ssh_detail_full("wez-ssh myhost ssh") == (["ssh", "myhost"], "ssh", True, "")
    bad_ttys = remote.conflicting_wsl_ttys(
        win_h,
        {"/dev/ttys020", "/dev/ttys021", "/dev/ttys022", "/dev/ttys023", "/dev/ttys024", "/dev/ttys025"},
        tty_cmds_fn=lambda _: {
            "/dev/ttys020": ['ssh -t office \'wsl.exe -- sh -c "tmux attach -d -t %9"\''],
            "/dev/ttys021": ["ssh -t office-wsl 'tmux new -A -s main -c /home/me/wsl'"],
            "/dev/ttys022": [r"ssh -t office 'C:\Windows\System32\wsl.exe --distribution=Debian tmux a'"],
            "/dev/ttys023": ["ssh -t winpc-wsl tmux -L alt attach -t main"],
            "/dev/ttys024": ["ssh -t office cmd.exe /c wsl.exe -d Debian -- tmux attach -t main"],
            "/dev/ttys025": ["ssh -t office 'wsl.exe ~ -d Debian -- tmux attach -t main'"],
        },
    )
    assert bad_ttys == {"/dev/ttys022", "/dev/ttys023", "/dev/ttys024", "/dev/ttys025"}
    assert daemon._tagged_pane_disposition("ssh", "/dev/ttys023", wsl_h, "main", {"main"}, bad_ttys) == "stale"

    # `{host}` placeholder in `attach` expands before inferring expected WSL distribution.
    tmpl_wsl_h = remote.Host({
        "name": "Ubuntu",
        "connect": ["ssh", "office-wsl"],
        "attach": "ssh -t office 'wsl.exe -d {host} -- tmux attach -t {pane}'",
    })
    assert remote._expected_wsl_distro(tmpl_wsl_h) == "ubuntu"
    assert remote.conflicting_wsl_ttys(
        tmpl_wsl_h,
        {"/dev/ttys030", "/dev/ttys031"},
        tty_cmds_fn=lambda _: {
            "/dev/ttys030": ["ssh -t office 'wsl.exe -d Ubuntu -- tmux attach -t %1'"],
            "/dev/ttys031": ["ssh -t office 'wsl.exe -d Debian -- tmux attach -t %1'"],
        },
    ) == {"/dev/ttys031"}

    # WezTerm background SSH probe rejects `tmux -L alt`, retains ControlMaster multiplicity so an unrelated
    # old plain SSH shell (`age=7200`) sharing the socket with a headless client (`age=600`) is NOT falsely
    # matched, and runs `local_tty_commands` only once across multiple online hosts.
    from agent_hover import wezterm_cli
    monkeypatch.setattr(
        remote,
        "local_ssh_ends",
        lambda ttys=None: {
            "/dev/ttys023": {("100.64.0.10", 51000): 5.0},
            "/dev/ttys029": {("100.64.0.10", 51000): 7200.0},
        },
    )
    ps_calls = [0]

    def count_tty_cmds(ttys):
        ps_calls[0] += 1
        return {
            "/dev/ttys023": ["ssh -t winpc-wsl tmux -L alt attach -t main"],
            "/dev/ttys029": ["ssh winpc-wsl"],
        }

    monkeypatch.setattr(remote, "local_tty_commands", count_tty_cmds)
    monkeypatch.setattr(wsl_h, "clients", lambda: [("main", "100.64.0.10", 51000, 600.0)])
    monkeypatch.setattr(unrelated_h, "clients", lambda: [("main", "10.99.0.1", 51000, 15.0)])
    monkeypatch.setattr(wezterm_cli, "tty_foreground_process", lambda tty: (777, "ssh"))
    monkeypatch.setattr(wezterm_cli, "save_remote_tabs", lambda tabs: None)
    wz_tabs = {"wz-1-0": "winpc-wsl:main"}
    wz_state = daemon.new_wz_focus_state()
    asyncio.run(daemon._probe_wezterm_ssh("wz-1-0", "/dev/ttys023", 777, [wsl_h, unrelated_h], wz_tabs, wz_state, probe_ts=NOW))
    assert "wz-1-0" not in wz_tabs and "wz-1-0" not in wz_state["verified_pids"]
    assert ps_calls[0] == 1
    wz_plain_tabs = {}
    asyncio.run(daemon._probe_wezterm_ssh("wz-1-9", "/dev/ttys029", 777, [wsl_h], wz_plain_tabs, wz_state, probe_ts=NOW))
    assert "wz-1-9" not in wz_plain_tabs

    # Case-sensitive WSL user conflicts (`-u Alice` vs `alice`), explicit default socket paths (`-S /tmp/tmux-1000/default`),
    # linked/grouped ambiguous pane IDs, and custom `attach` fallback when `host.direct` is True.
    linked_wsl_out = (
        "@@section host wsl-box\n"
        "@@section user alice\n"
        "@@section tmux_socket /tmp/tmux-1000/default\n"
        "@@section panes\n"
        "377|~|%2|~|main|~|1|~|500|~|1|~|1|~|1|~|/mnt/c/proj|~|win|~|0|~|✳ Win\n"
        "377|~|%9|~|main|~|2|~|600|~|0|~|0|~|1|~|/home/me/p|~|lin|~|0|~|✳ Shared\n"
        "377|~|%9|~|view2|~|2|~|600|~|0|~|0|~|1|~|/home/me/p|~|lin|~|0|~|✳ Shared\n"
        "@@section end\n"
    )
    monkeypatch.setattr(wsl_h, "run", lambda script, timeout=20.0: (0, linked_wsl_out))
    assert wsl_h.scan(NOW + 20)
    assert wsl_h.known_pane_sessions() == {"%2": "main", "%9": None}
    assert remote.conflicting_wsl_ttys(
        win_h,
        {"/dev/ttys040", "/dev/ttys041", "/dev/ttys042"},
        tty_cmds_fn=lambda _: {
            "/dev/ttys040": ["ssh -t office 'wsl.exe -d Ubuntu-24.04 -u root -- tmux attach -t %2'"],
            "/dev/ttys041": ["ssh -t winpc-wsl 'tmux -S /tmp/tmux-1000/default attach -t main'"],
            "/dev/ttys042": ["ssh -t winpc-wsl 'tmux -S /tmp/alt.sock attach -t main'"],
        },
    ) == {"/dev/ttys042"}
    win_h.tmux_user = "alice"
    win_h.tmux_socket_path = "/tmp/tmux-1000/default"
    win_h.pane_sessions = {"%2": {"main"}, "%9": {"main", "view2"}}
    assert remote.conflicting_wsl_ttys(
        win_h,
        {"/dev/ttys040", "/dev/ttys041", "/dev/ttys043", "/dev/ttys045"},
        tty_cmds_fn=lambda _: {
            "/dev/ttys040": ["ssh -t office 'wsl.exe -d Ubuntu-24.04 -u Alice -- tmux attach -t %2'"],
            "/dev/ttys041": ["ssh -t winpc-wsl 'tmux -S /tmp/tmux-1000/default attach -t main'"],
            "/dev/ttys043": ["ssh -t winpc-wsl 'tmux -S /tmp/tmux-0/default attach -t main'"],
            "/dev/ttys045": ["ssh -t office 'wsl.exe -d Ubuntu-24.04 -u alice -- tmux attach -t %2'"],
        },
    ) == {"/dev/ttys040", "/dev/ttys043"}
    # Ambiguous `%9` (in both `main` and `view2`) is rejected as sibling-pane evidence for `%2`,
    # while `-S /tmp/tmux-1000/default attach -t main` succeeds even when `win_h.direct` is True!
    win_h.direct = True
    monkeypatch.setattr(win_h, "client_snapshot", lambda: ([("main", "172.18.0.1", 59000, 10.0)], set()))
    monkeypatch.setattr(remote, "local_ssh_ends", lambda ttys=None: {"/dev/ttys041": {("100.64.0.1", 60000): 10.0}})
    monkeypatch.setattr(
        remote,
        "local_tty_commands",
        lambda ttys: {
            "/dev/ttys041": ["ssh -t winpc-wsl 'tmux -S /tmp/tmux-1000/default attach -t main'"],
            "/dev/ttys044": ["ssh -t winpc-wsl 'tmux attach -t %9'"],
        },
    )
    wz_p41 = wezterm_cli.WezPane(sid="wz-1-41", pane_id=41, tab_id=41, window_id=1, gui_pid=1,
                                 tty="/dev/ttys041", cwd="", title="main", workspace="default", is_active=True)
    wz_p44 = wezterm_cli.WezPane(sid="wz-1-44", pane_id=44, tab_id=44, window_id=1, gui_pid=1,
                                 tty="/dev/ttys044", cwd="", title="✳ Shared", workspace="default", is_active=False)
    hit_target, _, _, _ = asyncio.run(
        daemon._attached_remote_target(None, win_h, "main", [wz_p41, wz_p44], row_pane="%2", remote_tabs={})
    )
    assert hit_target == ("wezterm", wz_p41)

    # `wsl_agents` boolean validation in `validate_config`, `load_hosts`, and `WindowsHost`.
    for bad_flag in ("false", 0, 1, None):
        with pytest.raises(TypeError, match="wsl_agents"):
            daemon.validate_config({
                "remote": {"hosts": [{"name": "winpc", "os": "windows", "connect": ["ssh", "office"], "wsl_agents": bad_flag}]}
            })
        with pytest.raises(TypeError, match="wsl_agents"):
            windows_host.WindowsHost({"name": "winpc", "os": "windows", "connect": ["ssh", "office"], "wsl_agents": bad_flag})
        assert remote.load_hosts({
            "remote": {"hosts": [{"name": "winpc", "os": "windows", "connect": ["ssh", "office"], "wsl_agents": bad_flag}]}
        }, log=lambda *a, **k: None) == []

    # `wsl_agents: false` keeps all bus scope/device routing on Windows (`winpc`), even if row caches expire.
    from agent_hover import trusted
    assert daemon._host_bus_scope(win_h, "tmux-377-2", None) == "windows"
    assert trusted._is_windows_scope(win_h, {"action": "bus_leave", "session": "winpc:tmux-999-9"}) is True
    monkeypatch.setattr(
        win_h,
        "_pipe",
        lambda command, script, timeout: (
            0,
            json.dumps({"settings": {"device_id": "winpc", "cross_device": True}}),
        ),
    )
    assert win_h.device_of() == ("winpc", True)

    # Row-dependent `{session}` attach templates resolve per-row without poisoning host-wide cached endpoints.
    dyn_h = remote.Host({
        "name": "dyn",
        "connect": ["ssh", "office"],
        "attach": "ssh -t {host}-{session} 'tmux attach -t {pane}'",
    })
    dyn_dests = dyn_h.ssh_destinations(
        dest_resolver=lambda argv: ("u", argv[-1], "22"),
        row={"pane": "%2", "window": "1", "tmux_session": "work"},
    )
    assert ("u", "dyn-work", "22") in dyn_dests
    assert dyn_h._attach_dest_cache is None

    # OpenSSH `-B`, `-E`, `-P` value flags, command prefixes (`sudo -iu`, `su -`, `systemd-run`, `bash -o`),
    # effective user checks on pure Linux hosts, and non-attaching `tmux -L archive list-sessions` queries.
    assert remote._ssh_argv_target_endpoint(["ssh", "-E", "/tmp/ssh.log", "-B", "en0", "-P", "tag1", "office"]) == (
        "office", "22",
    )
    assert remote.conflicting_wsl_ttys(
        win_h,
        {"/dev/ttys050"},
        tty_cmds_fn=lambda _: {
            "/dev/ttys050": ["ssh -E /tmp/ssh.log office 'wsl.exe -d Debian -- tmux attach -t main'"],
        },
    ) == {"/dev/ttys050"}
    assert remote.conflicting_wsl_ttys(
        wsl_h,
        {"/dev/ttys051", "/dev/ttys052", "/dev/ttys053", "/dev/ttys054", "/dev/ttys055", "/dev/ttys056"},
        tty_cmds_fn=lambda _: {
            "/dev/ttys051": ["ssh -t winpc-wsl 'tmux -L archive list-sessions; exec tmux attach -t main'"],
            "/dev/ttys052": ["ssh -t winpc-wsl 'sudo -iu alice tmux attach -t main'"],
            "/dev/ttys053": ["ssh -t winpc-wsl 'sudo -u bob tmux attach -t main'"],
            "/dev/ttys054": ["ssh -t winpc-wsl 'su - bob -c \"tmux attach -t main\"'"],
            "/dev/ttys055": ["ssh -t winpc-wsl 'bash -euo pipefail -c \"tmux -L alt attach -t main\"'"],
            "/dev/ttys056": ["ssh -t winpc-wsl 'sudo systemctl start helper; tmux attach -t main'"],
        },
    ) == {"/dev/ttys053", "/dev/ttys055"}

    # Prefix parsing + tagged wrong-session rejection + effective user rejection in `fallback_target_ttys`.
    wsl_h.pane_sessions = {"%2": {"main"}, "%5": {"main"}}
    wsl_h.rows = {
        "tmux-377-2": {"pane": "%2", "tmux_session": "main", "window": "1"},
        "tmux-377-5": {"pane": "%5", "tmux_session": "main", "window": "2"},
    }
    wsl_dest_fn = lambda argv: ("alice", "100.64.0.9", "2222")
    for prefix_cmd in (
        "ssh -t winpc-wsl 'sudo -iu alice tmux attach -t main'",
        "ssh -t winpc-wsl 'bash -o pipefail -c \"tmux attach -t main\"'",
        "ssh -t winpc-wsl 'tmux -L archive list-sessions; tmux new-session -d -s helper; exec tmux attach -t main'",
    ):
        assert remote.fallback_target_ttys(
            wsl_h, "main", {"/dev/ttys060": ""}, {"main"}, set(), row_pane="%2",
            dest_resolver=wsl_dest_fn, tty_cmds_fn=lambda _, c=prefix_cmd: {"/dev/ttys060": [c]},
        ) == ["/dev/ttys060"]
    for bad_user_cmd in (
        "ssh -t winpc-wsl 'sudo -u bob tmux attach -t main'",
        "ssh -t winpc-wsl 'sudo tmux attach -t main'",
        "ssh -t winpc-wsl 'su - bob -c \"tmux attach -t main\"'",
        "ssh -t winpc-wsl 'systemd-run --uid=bob --pty tmux attach -t main'",
        "ssh -t winpc-wsl 'sudo -iu alice tmux attach -t other'",
    ):
        assert remote.fallback_target_ttys(
            wsl_h, "main", {"/dev/ttys061": "main"}, {"main"}, set(), row_pane="%2",
            dest_resolver=wsl_dest_fn, tty_cmds_fn=lambda _, c=bad_user_cmd: {"/dev/ttys061": [c]},
            tagged_ttys={"/dev/ttys061"},
        ) == []

    # Exact `row_pane` match ranks ahead of sibling-pane matches in the same session.
    assert remote.fallback_target_ttys(
        wsl_h,
        "main",
        {"/dev/ttys062": "main", "/dev/ttys063": "main"},
        {"main"},
        set(),
        row_pane="%2",
        dest_resolver=wsl_dest_fn,
        tty_cmds_fn=lambda _: {
            "/dev/ttys062": ["ssh -t winpc-wsl 'tmux attach -t %2'"],
            "/dev/ttys063": ["ssh -t winpc-wsl 'tmux attach -t %5'"],
        },
    ) == ["/dev/ttys062"]

    # Same-route custom `attach` on a `direct=True` host does NOT raise a detached shell when another
    # client (e.g. a phone) is attached to `main`, and marks a stale tagged detached shell as elsewhere.
    same_route_h = remote.Host({
        "name": "box",
        "connect": ["ssh", "box"],
        "attach": "ssh -t box 'tmux attach -t {pane}; exec zsh'",
    })
    same_route_h.direct = True
    same_route_h.rows = {"tmux-10-2": {"pane": "%2", "tmux_session": "main", "window": "1"}}
    box_dest = lambda argv: ("alice", "10.0.0.5", "22")
    detached_cmd = lambda _: {"/dev/ttys070": ["ssh -t box 'tmux attach -t %2; exec zsh'"]}
    assert remote.fallback_target_ttys(
        same_route_h, "main", {"/dev/ttys070": "main"}, {"main"}, set(), row_pane="%2",
        dest_resolver=box_dest, tty_cmds_fn=detached_cmd,
    ) == []
    assert remote.runs_elsewhere(
        same_route_h,
        "/dev/ttys070",
        [("main", "100.64.9.9", 44444, 30.0)],
        set(),
        {"/dev/ttys070": {("10.0.0.1", 55555): 120.0}},
        "main",
        tty_cmds_fn=detached_cmd,
        dest_resolver=box_dest,
    ) is True


def test_expired_wsl_pane_snapshot_never_restores_stale_focus_or_clears_unseen_done(monkeypatch):
    win_h = windows_host.WindowsHost({
        "name": "winpc",
        "os": "windows",
        "wsl": "Ubuntu-24.04",
        "wsl_agents": False,
        "connect": ["ssh", "office"],
        "attach": "ssh -t winpc-wsl 'tmux attach -t {pane}'",
    })
    wsl_h = remote.Host({
        "name": "winpc-wsl",
        "connect": ["ssh", "office-wsl"],
    })
    t0 = 10_000.0
    ps_working = (
        f"@@section wsl running\n"
        f"@@section win\n4100 tmux-377-2 2000 102400\n"
        f"@@section claude\n"
        f'{{"pid": 4100, "sessionId": "{SIDS[0]}", "cwd": "C:\\\\proj", "status": "busy", "statusUpdatedAt": {int(t0 * 1000)}}}\n'
        f"@@section end\n"
    )
    wsl_active_p2 = (
        "@@section host wsl-box\n"
        "@@section user alice\n"
        "@@section wsl_distro Ubuntu-24.04\n"
        "@@section machine aabbccddeeff00112233445566778899\n"
        "@@section panes\n"
        "377|~|%2|~|main|~|1|~|500|~|1|~|1|~|1|~|/mnt/c/proj|~|win|~|0|~|✳ Win\n"
        "377|~|%5|~|main|~|2|~|600|~|0|~|0|~|1|~|/home/alice/p|~|lin|~|0|~|✳ Lin\n"
        "@@section ps\n"
        "600 1 0.0 1000 zsh -zsh\n"
        "601 600 1.0 50000 claude claude\n"
        "@@section claude\n"
        f'{{"pid": 601, "sessionId": "{SIDS[1]}", "cwd": "/home/alice/p", "status": "idle", "statusUpdatedAt": {int(t0 * 1000)}}}\n'
        "@@section end\n"
    )
    monkeypatch.setattr(
        win_h,
        "_pipe",
        lambda command, script, timeout: (0, ps_working if command == windows_host.POWERSHELL else wsl_active_p2),
    )
    monkeypatch.setattr(wsl_h, "run", lambda script, timeout=20.0: (0, wsl_active_p2))
    assert win_h.scan(t0)
    assert wsl_h.scan(t0)

    last_focus: dict[str, float] = {}
    done_at: dict[str, float | None] = {}
    notified: set = set()
    rows0 = daemon.remote_panel_rows([win_h, wsl_h], t0, t0 - 100, "", last_focus, set(), done_at, notified, False)
    assert done_at.get("winpc:tmux-377-2") is None

    # At t0 + 45: WSL queries on `win_h` fail (retaining the t0 `LINUX_KEEP_S=60s` snapshot where `%2` was active),
    # while PowerShell succeeds and reports the Windows agent finished its turn (`idle` at `t0 + 40`),
    # and `wsl_h` scans freshly with `%5` active (`%2` inactive).
    t1 = t0 + 45.0
    ps_idle = (
        f"@@section wsl running\n"
        f"@@section win\n4100 tmux-377-2 2500 102400\n"
        f"@@section claude\n"
        f'{{"pid": 4100, "sessionId": "{SIDS[0]}", "cwd": "C:\\\\proj", "status": "idle", "statusUpdatedAt": {int((t0 + 40) * 1000)}}}\n'
        f"@@section end\n"
    )
    wsl_active_p5 = wsl_active_p2.replace(
        "377|~|%2|~|main|~|1|~|500|~|1|~|1|~|1|", "377|~|%2|~|main|~|1|~|500|~|0|~|0|~|1|",
    ).replace(
        "377|~|%5|~|main|~|2|~|600|~|0|~|0|~|1|", "377|~|%5|~|main|~|2|~|600|~|1|~|1|~|1|",
    )
    monkeypatch.setattr(
        win_h,
        "_pipe",
        lambda command, script, timeout: (0, ps_idle) if command == windows_host.POWERSHELL else (255, "wsl timeout"),
    )
    monkeypatch.setattr(wsl_h, "run", lambda script, timeout=20.0: (0, wsl_active_p5))
    assert win_h.scan(t1)
    assert win_h.fresh_tmux_topology(t1) is None
    assert wsl_h.scan(t1)

    rows_paired = daemon.remote_panel_rows(
        [win_h, wsl_h], t1, t0 - 100, "winpc:main", last_focus, set(), done_at, notified, False,
    )
    by_sid_paired = {r["session"]: r for r in rows_paired}
    assert by_sid_paired["winpc:tmux-377-2"]["focused"] is False
    assert by_sid_paired["winpc:tmux-377-2"]["state"] == states.DONE
    assert by_sid_paired["winpc:tmux-377-2"]["unseen"] is True
    assert by_sid_paired["winpc-wsl:tmux-377-5"]["focused"] is True

    # Standalone `win_h` (no fresh sibling host) with expired WSL topology also refuses stale `active=True`.
    rows_solo = daemon.remote_panel_rows(
        [win_h], t1, t0 - 100, "winpc:main", last_focus, set(), done_at, notified, False,
    )
    assert rows_solo[0]["session"] == "winpc:tmux-377-2"
    assert rows_solo[0]["focused"] is False
    assert rows_solo[0]["unseen"] is True


def test_route_boundaries_inactive_branches_and_machine_id_free_pairing(monkeypatch):
    # 1. Focus sharing works for split Windows (:22, default attach) + WSL (:2222) even without `/etc/machine-id`
    # when both scans confirm the same `wsl_distro`, hostname, user, and tmux server PID.
    win_default_h = windows_host.WindowsHost({
        "name": "winpc",
        "os": "windows",
        "wsl": "Ubuntu-24.04",
        "wsl_agents": False,
        "connect": ["ssh", "office"],
    })
    wsl_2222_h = remote.Host({
        "name": "winpc-wsl",
        "connect": ["ssh", "-p", "2222", "office"],
    })
    t0 = 20_000.0
    ps_out = (
        "@@section wsl running\n"
        "@@section win\n4100 tmux-377-2 1000 102400\n"
        "@@section claude\n"
        f'{{"pid": 4100, "sessionId": "{SIDS[0]}", "cwd": "C:\\\\proj", "status": "idle", "statusUpdatedAt": {int(t0 * 1000)}}}\n'
        "@@section end\n"
    )
    no_mid_wsl_out = (
        "@@section host wsl-box\n"
        "@@section user alice\n"
        "@@section wsl_distro Ubuntu-24.04\n"
        "@@section panes\n"
        "377|~|%2|~|main|~|1|~|500|~|1|~|1|~|1|~|/mnt/c/proj|~|win|~|0|~|✳ Win\n"
        "377|~|%5|~|main|~|2|~|600|~|0|~|0|~|1|~|/home/alice/p|~|lin|~|0|~|✳ Lin\n"
        "@@section ps\n"
        "600 1 0.0 1000 zsh -zsh\n"
        "601 600 1.0 50000 claude claude\n"
        "@@section claude\n"
        f'{{"pid": 601, "sessionId": "{SIDS[1]}", "cwd": "/home/alice/p", "status": "idle", "statusUpdatedAt": {int(t0 * 1000)}}}\n'
        "@@section end\n"
    )
    monkeypatch.setattr(
        win_default_h,
        "_pipe",
        lambda command, script, timeout: (0, ps_out if command == windows_host.POWERSHELL else no_mid_wsl_out),
    )
    monkeypatch.setattr(wsl_2222_h, "run", lambda script, timeout=20.0: (0, no_mid_wsl_out))
    win_default_h._ssh_dest_cache = ("winuser", "100.64.0.9", "22")
    win_default_h._attach_dest_cache = ("winuser", "100.64.0.9", "22")
    win_default_h._attach_dest_resolved = True
    wsl_2222_h._ssh_dest_cache = ("alice", "100.64.0.9", "2222")
    wsl_2222_h._attach_dest_cache = ("alice", "100.64.0.9", "2222")
    wsl_2222_h._attach_dest_resolved = True
    assert win_default_h.scan(t0)
    assert wsl_2222_h.scan(t0)
    assert daemon._hosts_share_tmux_session(win_default_h, wsl_2222_h, "main", t0) is True
    rows_focus = daemon.remote_panel_rows(
        [win_default_h, wsl_2222_h], t0, t0 - 100, "winpc-wsl:main", {}, set(), {}, set(), False,
    )
    by_sid = {r["session"]: r for r in rows_focus}
    assert by_sid["winpc:tmux-377-2"]["focused"] is True
    assert by_sid["winpc-wsl:tmux-377-5"]["focused"] is False

    # 2. Hosts behind different ProxyJump bastions (`jump1` vs `jump2`) sharing private IP, port,
    # hostname, user, and tmux PID without `/etc/machine-id` never falsely share focus.
    vpc1_h = remote.Host({"name": "vpc1", "connect": ["ssh", "-J", "jump1", "10.0.0.5"]})
    vpc2_h = remote.Host({"name": "vpc2", "connect": ["ssh", "-J", "jump2", "10.0.0.5"]})
    for vh, jname in ((vpc1_h, "jump:jump1"), (vpc2_h, "jump:jump2")):
        vh._ssh_dest_cache = ("alice", "10.0.0.5", "22", jname)
        vh._attach_dest_cache = ("alice", "10.0.0.5", "22", jname)
        vh._attach_dest_resolved = True
        vh.ts = vh.tmux_ts = t0
        vh.tmux_host = "worker"
        vh.tmux_user = "alice"
        vh.tmux_session_keys = {"main": {"tmux-42-2"}}
    assert daemon._hosts_share_tmux_session(vpc1_h, vpc2_h, "main", t0) is False

    # 3. Exact-match `=` tmux target prefix (`-t =main`, `-t =main:2`) and inactive `||` fallback
    # branches (`tmux attach -t main || ssh backup`) succeed without false rejection.
    assert remote.conflicting_wsl_ttys(
        wsl_2222_h,
        {"/dev/ttys080", "/dev/ttys081", "/dev/ttys082"},
        tty_cmds_fn=lambda _: {
            "/dev/ttys080": ["ssh -t office -p 2222 'tmux attach -t =main || ssh backup'"],
            "/dev/ttys081": ["ssh -t office -p 2222 'tmux -L alt attach -t main || ssh backup'"],
            "/dev/ttys082": ["ssh -t bob@office -p 2222 'tmux attach -t main'"],
        },
    ) == {"/dev/ttys081", "/dev/ttys082"}
    for eq_cmd in (
        "ssh -t office -p 2222 'tmux attach -t =main'",
        "ssh -t office -p 2222 'tmux attach -t =main:2'",
        "ssh -t office -p 2222 'tmux attach -t main || ssh backup'",
    ):
        assert remote.fallback_target_ttys(
            wsl_2222_h, "main", {"/dev/ttys080": ""}, {"main"}, set(), row_pane="%5",
            dest_resolver=lambda argv: ("alice", "100.64.0.9", "2222"),
            tty_cmds_fn=lambda _, c=eq_cmd: {"/dev/ttys080": [c]},
        ) == ["/dev/ttys080"]

    # 4. Custom SSH attach route via `bob@box` with `sudo -u alice` rejects `ssh bob@box tmux attach`
    # (Bob's tmux server) while accepting `ssh -t bob@box 'sudo -u alice tmux attach -t main'`.
    cross_u_h = remote.Host({
        "name": "box",
        "connect": ["ssh", "alice@box"],
        "attach": "ssh -t bob@box 'sudo -u alice tmux attach -t {pane}'",
    })
    cross_u_h.rows = {"tmux-10-2": {"pane": "%2", "tmux_session": "main", "window": "1"}}
    cross_resolver = lambda argv: ("bob" if any("bob@" in a for a in argv) else "alice", "10.0.0.5", "22")
    assert remote.fallback_target_ttys(
        cross_u_h, "main", {"/dev/ttys085": "main"}, {"main"}, set(), row_pane="%2",
        dest_resolver=cross_resolver,
        tty_cmds_fn=lambda _: {"/dev/ttys085": ["ssh -t bob@box 'tmux attach -t main'"]},
    ) == []
    assert remote.fallback_target_ttys(
        cross_u_h, "main", {"/dev/ttys086": "main"}, {"main"}, set(), row_pane="%2",
        dest_resolver=cross_resolver,
        tty_cmds_fn=lambda _: {"/dev/ttys086": ["ssh -t bob@box 'sudo -u alice tmux attach -t main'"]},
    ) == ["/dev/ttys086"]

    # 5. Unresolved custom attach wrapper on a `direct=True` host stays inconclusive (`runs_elsewhere` False).
    wrap_h = remote.Host({
        "name": "box",
        "connect": ["ssh", "box"],
        "attach": "my-local-tunnel-ssh box {pane}",
    })
    wrap_h.direct = True
    assert remote.runs_elsewhere(
        wrap_h,
        "/dev/ttys089",
        [("main", "127.0.0.1", 40001, 30.0)],
        set(),
        {"/dev/ttys089": {("127.0.0.1", 61000): 30.0}},
        "main",
        dest_resolver=lambda argv: ("alice", "10.0.0.5", "22"),
    ) is False

    # 6. Two separate WSL PCs (`192.168.1.2` vs `192.168.1.3`) sharing hostname, distro, user, and tmux PID
    # without `/etc/machine-id` do NOT falsely share focus.
    wsl_pc1 = remote.Host({"name": "node1", "connect": ["ssh", "alice@192.168.1.2"]})
    wsl_pc2 = remote.Host({"name": "node2", "connect": ["ssh", "alice@192.168.1.3"]})
    for idx, ph in enumerate((wsl_pc1, wsl_pc2), start=2):
        ph.ts = ph.tmux_ts = t0
        ph.tmux_host = "workstation"
        ph.tmux_user = "alice"
        ph.scanned_wsl_distro = "ubuntu"
        ph.tmux_session_keys = {"main": {"tmux-372-1"}}
        ph._ssh_dest_cache = ("alice", f"192.168.1.{idx}", "22")
        ph._attach_dest_cache = ("alice", f"192.168.1.{idx}", "22")
        ph._attach_dest_resolved = True
    assert daemon._hosts_share_tmux_session(wsl_pc1, wsl_pc2, "main", t0) is False

    # 7. ProxyJump `-W` and `ProxyCommand` helper processes on the same TTY are ignored in both
    # `local_tty_commands`, `conflicting_wsl_ttys`, and `fallback_target_ttys`.
    import types
    fake_ps = (
        "  100     1 ttys090 Ss   -zsh\n"
        "  200   100 ttys090 S+   ssh -J bob@jump -t alice@box tmux attach -t main\n"
        "  201   200 ttys090 S+   ssh -l bob -W [box]:22 jump\n"
        "  202   200 ttys090 S+   ssh bob@jump custom-proxy-pipe box 22\n"
    )
    orig_run = remote.subprocess.run
    monkeypatch.setattr(
        remote.subprocess,
        "run",
        lambda cmd, **kw: types.SimpleNamespace(stdout=fake_ps) if cmd[:2] == ["ps", "-axo"] else orig_run(cmd, **kw),
    )
    assert remote.local_tty_commands({"/dev/ttys090"}) == {
        "/dev/ttys090": ["ssh -J bob@jump -t alice@box tmux attach -t main"],
    }
    monkeypatch.setattr(remote.subprocess, "run", orig_run)

    jump_h = remote.Host({"name": "box", "connect": ["ssh", "-J", "bob@jump", "alice@box"]})
    jump_h.tmux_user = "alice"
    jump_h.rows = {"tmux-10-2": {"pane": "%2", "tmux_session": "main", "window": "1"}}
    both_on_tty = lambda _: {
        "/dev/ttys090": [
            "ssh -J bob@jump -t alice@box 'tmux at -t main'",
            "ssh -l bob -W [box]:22 jump",
            "ssh bob@jump nc box 22",
        ],
    }
    assert remote.conflicting_wsl_ttys(jump_h, {"/dev/ttys090"}, tty_cmds_fn=both_on_tty) == set()
    assert remote.fallback_target_ttys(
        jump_h, "main", {"/dev/ttys090": "main"}, {"main"}, set(), row_pane="%2",
        dest_resolver=lambda argv: ("alice", "box", "22", "jump:bob@jump"),
        tty_cmds_fn=both_on_tty,
    ) == ["/dev/ttys090"]

    # 8. Abbreviated tmux subcommands (`tmux at`, `tmux att`, `tmux new-s`, `tmux -L alt at`).
    assert remote.conflicting_wsl_ttys(
        jump_h,
        {"/dev/ttys091", "/dev/ttys092"},
        tty_cmds_fn=lambda _: {
            "/dev/ttys091": ["ssh -t alice@box 'tmux -L alt at -t main'"],
            "/dev/ttys092": ["ssh -t alice@box 'tmux new-s -A -s main'"],
        },
    ) == {"/dev/ttys091"}

    # 9. `WindowsHost` with `wsl.exe` (Windows login user `winuser` != WSL `tmux_user` `alice`)
    # does not compare the Windows SSH login user against the WSL user.
    win_launcher_h = windows_host.WindowsHost({
        "name": "winpc",
        "os": "windows",
        "wsl": "Ubuntu-24.04",
        "connect": ["ssh", "winuser@office"],
        "attach": "ssh -t winuser@office 'wsl.exe -d Ubuntu-24.04 -- tmux attach -t {pane}'",
    })
    win_launcher_h.tmux_user = "alice"
    win_launcher_h.rows = {"tmux-377-2": {"pane": "%2", "tmux_session": "main", "window": "1"}}
    assert remote.conflicting_wsl_ttys(
        win_launcher_h,
        {"/dev/ttys093", "/dev/ttys094", "/dev/ttys098"},
        tty_cmds_fn=lambda _: {
            "/dev/ttys093": ["ssh -t winuser@office 'wsl.exe -d Ubuntu-24.04 -- tmux attach -t %2'"],
            "/dev/ttys094": ["ssh -t winuser@office 'wsl.exe -d Ubuntu-24.04 -- sudo -u bob tmux attach -t %2'"],
            "/dev/ttys098": ["ssh -t winuser@office 'wsl.exe -d Debian -- tmux attach -t %2'"],
        },
    ) == {"/dev/ttys094", "/dev/ttys098"}
    assert remote.fallback_target_ttys(
        win_launcher_h, "main", {"/dev/ttys093": "main", "/dev/ttys098": "main"}, {"main"}, set(), row_pane="%2",
        dest_resolver=lambda argv: ("winuser", "100.64.0.9", "22"),
        tty_cmds_fn=lambda _: {
            "/dev/ttys093": ["ssh -t winuser@office 'wsl.exe -d Ubuntu-24.04 -- tmux attach -t %2'"],
            "/dev/ttys098": ["ssh -t winuser@office 'wsl.exe -d Debian -- tmux attach -t %2'"],
        },
    ) == ["/dev/ttys093"]

    # 10. A unique TCP `(ip, port)` match (`ssh root@box` -> interactive `su alice` -> `tmux attach`)
    # is preserved over command-line user inference, while ambiguous ControlMaster user conflicts still filter.
    from agent_hover import wezterm_cli
    root_su_h = remote.Host({"name": "box", "connect": ["ssh", "alice@box"]})
    root_su_h.tmux_user = "alice"
    monkeypatch.setattr(root_su_h, "client_snapshot", lambda: ([("main", "10.0.0.2", 54321, 20.0)], set()))
    monkeypatch.setattr(remote, "local_ssh_ends", lambda ttys=None: {"/dev/ttys095": {("10.0.0.2", 54321): 20.0}})
    orig_tty_cmds = remote.local_tty_commands
    monkeypatch.setattr(remote, "local_tty_commands", lambda ttys: {"/dev/ttys095": ["ssh root@box"]})
    wz_p95 = wezterm_cli.WezPane(sid="wz-1-95", pane_id=95, tab_id=95, window_id=1, gui_pid=1,
                                 tty="/dev/ttys095", cwd="", title="main", workspace="default", is_active=True)
    hit95, _, _, _ = asyncio.run(
        daemon._attached_remote_target(None, root_su_h, "main", [wz_p95], row_pane="%2", remote_tabs={})
    )
    assert hit95 == ("wezterm", wz_p95)
    monkeypatch.setattr(remote, "local_tty_commands", orig_tty_cmds)
    # ControlMaster ambiguity (`len(tabs) == 2` on same endpoint): `ambiguous_excluded_ttys` filters Bob.
    cm_local = {"/dev/ttys096": {("10.0.0.2", 54321): 20.0}, "/dev/ttys097": {("10.0.0.2", 54321): 21.0}}
    assert remote.match_tabs(
        [("main", "10.0.0.2", 54321, 20.0)],
        cm_local,
        "main",
        excluded_ttys=set(),
        ambiguous_excluded_ttys={"/dev/ttys096"},
    ) == ["/dev/ttys097"]

    # 12. Reconnect wrappers (`wez-ssh`, `autossh`) retain their direct `ssh` session child while hiding
    # any ProxyJump `-W` grandchild of that `ssh` child.
    wrapper_ps = (
        "  100     1 ttys099 Ss   -zsh\n"
        "  300   100 ttys099 S+   wez-ssh gateway\n"
        "  301   300 ttys099 S+   ssh -J bob@jump -t gateway tmux -L alt attach -t main\n"
        "  302   301 ttys099 S+   ssh -l bob -W [gateway]:22 jump\n"
    )
    monkeypatch.setattr(
        remote.subprocess,
        "run",
        lambda cmd, **kw: types.SimpleNamespace(stdout=wrapper_ps) if cmd[:2] == ["ps", "-axo"] else orig_run(cmd, **kw),
    )
    assert remote.local_tty_commands({"/dev/ttys099"}) == {
        "/dev/ttys099": [
            "wez-ssh gateway",
            "ssh -J bob@jump -t gateway tmux -L alt attach -t main",
        ],
    }
    gw_h = remote.Host({"name": "gateway", "connect": ["ssh", "gateway"]})
    assert remote.conflicting_wsl_ttys(gw_h, {"/dev/ttys099"}) == {"/dev/ttys099"}
    monkeypatch.setattr(remote.subprocess, "run", orig_run)

    # 13. Container hosts (`docker exec`) are treated conservatively: existing tags are preserved
    # (`conflicting_wsl_ttys` empty), untagged tabs are never guessed (`fallback_target_ttys` empty),
    # and `WindowsHost` direct WSL custom attach `bob@office-wsl sudo -u alice` rejects unswitched `bob@office-wsl`.
    docker_h = remote.Host({
        "name": "devbox",
        "connect": ["ssh", "me@box", "docker", "exec", "-i", "dev"],
        "attach": "ssh -t me@box docker exec -it dev tmux attach -t {pane}",
    })
    docker_h.tmux_user = "root"
    docker_h.rows = {"tmux-10-2": {"pane": "%2", "tmux_session": "main", "window": "1"}}
    docker_tty_fn = lambda _: {"/dev/ttys100": ["ssh -t me@box docker exec -it dev tmux attach -t %2"]}
    assert remote._host_uses_container_wrapper(docker_h) is True
    assert remote.conflicting_wsl_ttys(docker_h, {"/dev/ttys100"}, tty_cmds_fn=docker_tty_fn) == set()
    assert remote.fallback_target_ttys(
        docker_h, "main", {"/dev/ttys100": "main"}, {"main"}, set(), row_pane="%2",
        dest_resolver=lambda argv: ("me", "10.0.0.5", "22"),
        tty_cmds_fn=docker_tty_fn,
    ) == []

    win_sudo_wsl_h = windows_host.WindowsHost({
        "name": "winpc",
        "os": "windows",
        "wsl": "Ubuntu-24.04",
        "connect": ["ssh", "bob@office"],
        "attach": "ssh -t bob@office-wsl 'sudo -u alice tmux attach -t {pane}'",
    })
    win_sudo_wsl_h.tmux_user = "alice"
    win_sudo_wsl_h.rows = {"tmux-377-2": {"pane": "%2", "tmux_session": "main", "window": "1"}}
    win_sudo_resolver = lambda argv: ("bob", "100.64.0.9", "2222" if "bob@office-wsl" in argv else "22")
    assert remote.fallback_target_ttys(
        win_sudo_wsl_h, "main", {"/dev/ttys101": "main"}, {"main"}, set(), row_pane="%2",
        dest_resolver=win_sudo_resolver,
        tty_cmds_fn=lambda _: {"/dev/ttys101": ["ssh -t bob@office-wsl 'tmux attach -t main'"]},
    ) == []
    assert remote.fallback_target_ttys(
        win_sudo_wsl_h, "main", {"/dev/ttys102": "main"}, {"main"}, set(), row_pane="%2",
        dest_resolver=win_sudo_resolver,
        tty_cmds_fn=lambda _: {"/dev/ttys102": ["ssh -t bob@office-wsl 'sudo -u alice tmux attach -t main'"]},
    ) == ["/dev/ttys102"]

    # 14. Two Linux WSL hosts behind one gateway on different ports (`:2221` vs `:2222`) without
    # `/etc/machine-id` preserve their port boundary and do NOT share focus.
    lin_gw1 = remote.Host({"name": "wsl1", "connect": ["ssh", "-p", "2221", "gateway"]})
    lin_gw2 = remote.Host({"name": "wsl2", "connect": ["ssh", "-p", "2222", "gateway"]})
    for p_str, lh in (("2221", lin_gw1), ("2222", lin_gw2)):
        lh.ts = lh.tmux_ts = t0
        lh.tmux_host = "workstation"
        lh.tmux_user = "alice"
        lh.scanned_wsl_distro = "ubuntu-24.04"
        lh.tmux_session_keys = {"main": {"tmux-377-1"}}
        lh._ssh_dest_cache = ("alice", "10.0.0.1", p_str)
        lh._attach_dest_cache = ("alice", "10.0.0.1", p_str)
        lh._attach_dest_resolved = True
    assert daemon._hosts_share_tmux_session(lin_gw1, lin_gw2, "main", t0) is False

    # 15. Slow full Linux scan (`T+0.5` pane read -> `T+8.0` finish) loses to a newer fast Windows
    # `panes_only_script` scan (`T+2.0` PowerShell -> `T+3.0` WSL pane read -> `T+4.0` finish).
    fake_mono = [100.5]
    monkeypatch.setattr(remote.time, "monotonic", lambda: fake_mono[0])
    monkeypatch.setattr(windows_host.time, "monotonic", lambda: fake_mono[0])
    slow_wsl_p5 = no_mid_wsl_out.replace(
        "377|~|%2|~|main|~|1|~|500|~|1|~|1|~|1|", "377|~|%2|~|main|~|1|~|500|~|0|~|0|~|1|",
    ).replace(
        "377|~|%5|~|main|~|2|~|600|~|0|~|0|~|1|", "377|~|%5|~|main|~|2|~|600|~|1|~|1|~|1|",
    )

    def slow_linux_run(script, timeout=20.0):
        fake_mono[0] = 108.0
        return 0, slow_wsl_p5

    monkeypatch.setattr(wsl_2222_h, "run", slow_linux_run)
    assert wsl_2222_h.scan(t0 + 0.5)
    assert wsl_2222_h.tmux_ts == pytest.approx(t0 + 0.5)

    fake_mono[0] = 102.0

    def fast_win_pipe(command, script, timeout):
        if command == windows_host.POWERSHELL:
            fake_mono[0] = 103.0
            return 0, ps_out
        fake_mono[0] = 104.0
        return 0, no_mid_wsl_out

    monkeypatch.setattr(win_default_h, "_pipe", fast_win_pipe)
    assert win_default_h.scan(t0 + 2.0)
    assert win_default_h.tmux_ts == pytest.approx(t0 + 3.0)
    rows_after_slow = daemon.remote_panel_rows(
        [win_default_h, wsl_2222_h], t0 + 9.0, t0 - 100, "winpc-wsl:main", {}, set(), {}, set(), False,
    )
    by_sid_slow = {r["session"]: r for r in rows_after_slow}
    assert by_sid_slow["winpc:tmux-377-2"]["focused"] is True
    assert by_sid_slow["winpc-wsl:tmux-377-5"]["focused"] is False

    # 16. Flattened `ps` `-o ProxyCommand=cloudflared access ssh --hostname %h` (containing `ssh` as a word)
    # is NOT misclassified as a nested SSH conflict, and matches in `fallback_target_ttys`.
    cf_h = remote.Host({
        "name": "cfbox",
        "connect": ["ssh", "-o", "ProxyCommand=cloudflared access ssh --hostname %h", "box"],
    })
    cf_h.rows = {"tmux-10-2": {"pane": "%2", "tmux_session": "main", "window": "1"}}
    flat_cf_cmds = lambda _: {
        "/dev/ttys110": ["ssh -o ProxyCommand=cloudflared access ssh --hostname %h -t box tmux attach -t %2"],
        "/dev/ttys111": ["ssh -o ProxyCommand=tsh proxy ssh other -t box tmux attach -t %2"],
    }
    assert remote.conflicting_wsl_ttys(cf_h, {"/dev/ttys110", "/dev/ttys111"}, tty_cmds_fn=flat_cf_cmds) == set()
    assert remote.fallback_target_ttys(
        cf_h, "main", {"/dev/ttys110": "main"}, {"main"}, set(), row_pane="%2",
        dest_resolver=lambda argv: ("alice", "box", "22", "cmd:cloudflared"),
        tty_cmds_fn=lambda _: {"/dev/ttys110": flat_cf_cmds(None)["/dev/ttys110"]},
    ) == ["/dev/ttys110"]

    # 17. `||` fallback state survives `{ ... }` and `( ... )` groups, and opaque `runuser` is treated conservatively
    # (inconclusive in `conflicting_wsl_ttys`, never guessed in `fallback_target_ttys`).
    assert remote._has_nested_remote_transport("tmux attach -t main || { echo lost; ssh backup; }") is False
    assert remote._has_nested_remote_transport("tmux attach -t main || (cd /tmp && ssh backup)") is False
    assert remote.conflicting_wsl_ttys(
        wsl_2222_h,
        {"/dev/ttys112"},
        tty_cmds_fn=lambda _: {"/dev/ttys112": ["ssh -t office -p 2222 'runuser -u alice tmux attach -t main'"]},
    ) == set()
    assert remote.fallback_target_ttys(
        wsl_2222_h, "main", {"/dev/ttys112": ""}, {"main"}, set(), row_pane="%5",
        dest_resolver=lambda argv: ("alice", "100.64.0.9", "2222"),
        tty_cmds_fn=lambda _: {"/dev/ttys112": ["ssh -t office -p 2222 'runuser -u alice tmux attach -t main'"]},
    ) == []

    # 18. On a `direct=True` host, an SSH login user change (`alice@box` vs `bob@box` on the same
    # `(hostname, port, proxy)`) is NOT treated as an alternate network route when detached.
    cross_u_h.direct = True
    detached_bob_fn = lambda _: {"/dev/ttys114": ["ssh -t bob@box 'sudo -u alice tmux attach -t %2; exec zsh'"]}
    assert remote.fallback_target_ttys(
        cross_u_h, "main", {"/dev/ttys114": "main"}, {"main"}, set(), row_pane="%2",
        dest_resolver=cross_resolver, tty_cmds_fn=detached_bob_fn,
    ) == []
    assert remote.runs_elsewhere(
        cross_u_h,
        "/dev/ttys114",
        [("main", "100.64.9.9", 44444, 30.0)],
        set(),
        {"/dev/ttys114": {("10.0.0.1", 55555): 120.0}},
        "main",
        tty_cmds_fn=detached_bob_fn,
        dest_resolver=cross_resolver,
    ) is True

    # 19. Non-container hosts flag `docker exec` tabs as conflicting in `conflicting_wsl_ttys` and reject them
    # in `fallback_target_ttys`.
    ctr_cmds = lambda _: {
        "/dev/ttys115": ["ssh -t office -p 2222 'tmux attach -t main'"],
        "/dev/ttys116": ["ssh -t office -p 2222 'docker exec -it staging tmux attach -t main'"],
    }
    assert remote.conflicting_wsl_ttys(
        wsl_2222_h, {"/dev/ttys115", "/dev/ttys116"}, tty_cmds_fn=ctr_cmds,
    ) == {"/dev/ttys116"}
    assert remote.fallback_target_ttys(
        wsl_2222_h,
        "main",
        {"/dev/ttys115": "main", "/dev/ttys116": "main"},
        {"main"},
        set(),
        row_pane="%5",
        dest_resolver=lambda argv: ("alice", "100.64.0.9", "2222"),
        tty_cmds_fn=ctr_cmds,
    ) == ["/dev/ttys115"]

    # 20. Nested SSH gateway hosts (`ssh gateway ssh siteA` vs `ssh gateway ssh siteB` without
    # `/etc/machine-id`) never falsely pair on their shared outer gateway endpoint.
    site_a = remote.Host({"name": "site-a", "connect": ["ssh", "gateway", "ssh", "siteA"]})
    site_b = remote.Host({"name": "site-b", "connect": ["ssh", "gateway", "ssh", "siteB"]})
    for sh in (site_a, site_b):
        sh.ts = sh.tmux_ts = t0
        sh.tmux_host = "worker"
        sh.tmux_user = "alice"
        sh.tmux_session_keys = {"main": {"tmux-42-1"}}
        sh._ssh_dest_cache = ("me", "gateway.example.org", "22")
        sh._attach_dest_resolved = True
    assert daemon._hosts_share_tmux_session(site_a, site_b, "main", t0) is False

    # 21. Unexpanded shell variables in `tmux -S /tmp/tmux-$UID/default` are inconclusive (not conflicting).
    wsl_2222_h.tmux_socket_path = "/tmp/tmux-1000/default"
    dyn_sock_fn = lambda _: {
        "/dev/ttys118": ["ssh -t office -p 2222 'tmux -S /tmp/tmux-$UID/default attach -t main'"],
        "/dev/ttys119": ["ssh -t office -p 2222 'tmux -S \"/tmp/tmux-$(id -u)/default\" attach -t main'"],
    }
    assert remote.conflicting_wsl_ttys(wsl_2222_h, {"/dev/ttys118", "/dev/ttys119"}, tty_cmds_fn=dyn_sock_fn) == set()
    assert remote.fallback_target_ttys(
        wsl_2222_h, "main", {"/dev/ttys118": ""}, {"main"}, set(), row_pane="%5",
        dest_resolver=lambda argv: ("alice", "100.64.0.9", "2222"),
        tty_cmds_fn=lambda _: {"/dev/ttys118": dyn_sock_fn(None)["/dev/ttys118"]},
    ) == ["/dev/ttys118"]

    # 22. Both `panes_only_script` and `collect_script` pass POSIX `sh -n` syntax validation (never `$((` arithmetic).
    for script_src in (remote.panes_only_script(["%1"]), remote.collect_script()):
        assert "$((" not in script_src
        chk = subprocess.run(["/bin/sh", "-n"], input=script_src, text=True, capture_output=True, timeout=5)
        assert chk.returncode == 0, chk.stderr

    # 23. Multi-word remote command in `connect` is NOT quoted as an SSH option, and 1-word
    # `ProxyCommand=/usr/local/bin/px` on a known host still detects `tmux -L alt`.
    px_h = remote.Host({
        "name": "pxbox",
        "connect": ["ssh", "box", "sh -c true"],
        "attach": "ssh -t box 'tmux attach -t {pane}'",
    })
    px_h.rows = {"tmux-10-2": {"pane": "%2", "tmux_session": "main", "window": "1"}}
    px_ps_fn = lambda _: {
        "/dev/ttys120": ["ssh -t box tmux attach -t %2"],
        "/dev/ttys121": ["ssh -o ProxyCommand=/usr/local/bin/px -t box tmux -L alt attach -t %2"],
    }
    assert remote._host_multiword_ssh_opts(px_h) == []
    assert remote.conflicting_wsl_ttys(px_h, {"/dev/ttys120", "/dev/ttys121"}, tty_cmds_fn=px_ps_fn) == {"/dev/ttys121"}
    assert remote.fallback_target_ttys(
        px_h, "main", {"/dev/ttys120": "main"}, {"main"}, set(), row_pane="%2",
        dest_resolver=lambda argv: ("alice", "10.0.0.5", "22"),
        tty_cmds_fn=lambda _: {"/dev/ttys120": px_ps_fn(None)["/dev/ttys120"]},
    ) == ["/dev/ttys120"]

    # 24. Container hosts on the same SSH endpoint never share tmux focus or guess untagged tabs.
    compose_dev_h = remote.Host({
        "name": "c-dev",
        "connect": ["ssh", "me@box", "docker", "compose", "-p", "dev", "exec", "-T", "app"],
        "attach": "ssh -t me@box 'docker compose -p dev exec app tmux attach -t {pane}'",
    })
    compose_prod_h = remote.Host({
        "name": "c-prod",
        "connect": ["ssh", "me@box", "docker", "compose", "-p", "prod", "exec", "-T", "app"],
        "attach": "ssh -t me@box 'docker compose -p prod exec app tmux attach -t {pane}'",
    })
    for ch in (compose_dev_h, compose_prod_h):
        ch.ts = ch.tmux_ts = t0
        ch.tmux_host = "app"
        ch.tmux_user = "root"
        ch.tmux_session_keys = {"main": {"tmux-10-2"}}
        ch.rows = {"tmux-10-2": {"pane": "%2", "tmux_session": "main", "window": "1"}}
        ch._ssh_dest_cache = ("me", "10.0.0.5", "22")
        ch._attach_dest_cache = ("me", "10.0.0.5", "22")
        ch._attach_dest_resolved = True
    assert daemon._hosts_share_tmux_session(compose_dev_h, compose_prod_h, "main", t0) is False
    assert remote.fallback_target_ttys(
        compose_dev_h,
        "main",
        {"/dev/ttys122": "main", "/dev/ttys123": "main"},
        {"main"},
        set(),
        row_pane="%2",
        dest_resolver=lambda argv: ("me", "10.0.0.5", "22"),
        tty_cmds_fn=lambda _: {
            "/dev/ttys122": ["ssh -t me@box 'docker compose -p prod exec app tmux attach -t %2'"],
            "/dev/ttys123": ["ssh -t me@box 'docker compose -p dev exec app tmux attach -t %2'"],
        },
    ) == []

    # 25. Plain `ssh bob@box` (empty remote command) is flagged for `include_user=True` (ControlMaster
    # disambiguation) while staying unflagged for `include_user=False` (unique TCP proof).
    plain_u_h = remote.Host({"name": "box", "connect": ["ssh", "alice@box"]})
    plain_u_h.tmux_user = "alice"
    plain_u_cmds = lambda _: {"/dev/ttys124": ["ssh bob@box"], "/dev/ttys125": ["ssh alice@box"]}
    assert remote.conflicting_wsl_ttys(plain_u_h, {"/dev/ttys124", "/dev/ttys125"}, tty_cmds_fn=plain_u_cmds, include_user=True) == {
        "/dev/ttys124",
    }
    assert remote.conflicting_wsl_ttys(plain_u_h, {"/dev/ttys124", "/dev/ttys125"}, tty_cmds_fn=plain_u_cmds, include_user=False) == set()

    # 26. `{window}`-dependent attach route (`ssh -t box-{window} ...`) resolves with actual row values
    # instead of fake window `0`, keeping `runs_elsewhere` inconclusive when window `2` uses a forwarded route.
    win_route_h = remote.Host({
        "name": "wbox",
        "connect": ["ssh", "box-0"],
        "attach": "ssh -t box-{window} 'tmux attach -t {pane}'",
    })
    win_route_h.direct = True
    win_route_h.rows = {"tmux-10-5": {"pane": "%5", "tmux_session": "main", "window": "2"}}
    win_route_res = lambda argv: ("alice", "10.0.0.5", "2222" if "box-2" in argv else "22")
    assert remote.runs_elsewhere(
        win_route_h,
        "/dev/ttys126",
        [("main", "127.0.0.1", 59000, 30.0)],
        set(),
        {"/dev/ttys126": {("10.0.0.1", 60000): 30.0}},
        "main",
        tty_cmds_fn=lambda _: {"/dev/ttys126": ["ssh -t box-2 'tmux attach -t %5'"]},
        dest_resolver=win_route_res,
        row=win_route_h.rows["tmux-10-5"],
    ) is False
    assert remote.fallback_target_ttys(
        win_route_h,
        "main",
        {"/dev/ttys126": "main"},
        {"main"},
        set(),
        row_pane="%5",
        dest_resolver=win_route_res,
        tty_cmds_fn=lambda _: {"/dev/ttys126": ["ssh -t box-2 'tmux attach -t %5'"]},
    ) == ["/dev/ttys126"]


def test_dual_review_round_fixes(monkeypatch):
    from agent_hover import wezterm_cli

    # 1. `$SHELL`, `${SHELL}`, and `${SHELL:-...}` unwrap `-c` / `-lc` payloads for tmux matching and `-L` conflicts.
    mac_h = remote.Host({"name": "mac", "connect": ["ssh", "alice@mac"]})
    mac_h.tmux_user = "alice"
    mac_h.rows = {"tmux-10-2": {"pane": "%2", "tmux_session": "main", "window": "1"}}
    mac_res = lambda argv: ("alice", "10.0.0.8", "22")
    shell_var_cmds = lambda _: {
        "/dev/ttys200": ['ssh -t alice@mac \'$SHELL -lc "tmux attach -t main"\''],
        "/dev/ttys201": ['ssh -t alice@mac \'${SHELL:-/bin/zsh} -lc "tmux -L alt attach -t main"\''],
    }
    assert remote.conflicting_wsl_ttys(mac_h, {"/dev/ttys200", "/dev/ttys201"}, tty_cmds_fn=shell_var_cmds) == {
        "/dev/ttys201",
    }
    assert remote.fallback_target_ttys(
        mac_h,
        "main",
        {"/dev/ttys200": "main", "/dev/ttys201": "main"},
        {"main"},
        set(),
        row_pane="%2",
        dest_resolver=mac_res,
        tty_cmds_fn=shell_var_cmds,
    ) == ["/dev/ttys200"]

    # 3. Unscoped `wsl` / `wsl.exe` tabs are NOT guessed on a distro-scoped host unless already tagged
    # (preventing hijacking when Windows' default WSL distro differs from `host.wsl`).
    win_h = windows_host.WindowsHost({
        "name": "winpc",
        "os": "windows",
        "wsl": "Ubuntu-24.04",
        "wsl_agents": False,
        "connect": ["ssh", "winuser@office"],
    })
    win_h.tmux_user = "alice"
    win_h.rows = {"tmux-377-2": {"pane": "%2", "tmux_session": "main", "window": "1"}}
    win_res = lambda argv: ("winuser", "100.64.0.9", "22")
    assert remote.fallback_target_ttys(
        win_h,
        "main",
        {"/dev/ttys204": "main"},
        {"main"},
        set(),
        row_pane="%2",
        dest_resolver=win_res,
        tty_cmds_fn=lambda _: {"/dev/ttys204": ["ssh -t winuser@office 'wsl tmux attach -t main'"]},
    ) == []
    assert remote.fallback_target_ttys(
        win_h,
        "main",
        {"/dev/ttys204": "main"},
        {"main"},
        set(),
        row_pane="%2",
        dest_resolver=win_res,
        tty_cmds_fn=lambda _: {"/dev/ttys204": ["ssh -t winuser@office 'wsl tmux attach -t main'"]},
        tagged_ttys={"/dev/ttys204"},
    ) == ["/dev/ttys204"]
    assert remote.fallback_target_ttys(
        win_h,
        "main",
        {"/dev/ttys204": "main", "/dev/ttys205": ""},
        {"main"},
        set(),
        row_pane="%2",
        dest_resolver=win_res,
        tty_cmds_fn=lambda _: {
            "/dev/ttys204": ["ssh -t winuser@office 'wsl tmux attach -t %2'"],
            "/dev/ttys205": ["ssh -t winuser@office 'wsl -d Ubuntu-24.04 tmux attach'"],
        },
    ) == ["/dev/ttys205"]

    # 5. `configured_ssh_endpoints` derives dynamic `{window}` endpoints from actual session rows (never fake `box-0`).
    t0 = 30_000.0
    dyn_win_h = remote.Host({
        "name": "wbox",
        "connect": ["my-tunnel", "wbox"],
        "attach": "ssh -t box-{window} 'tmux attach -t {pane}'",
    })
    box2_h = remote.Host({"name": "box2", "connect": ["ssh", "box-2"]})
    box0_h = remote.Host({"name": "box0", "connect": ["ssh", "box-0"]})
    for bh in (dyn_win_h, box2_h, box0_h):
        bh.ts = bh.tmux_ts = t0
        bh.tmux_host = "worker"
        bh.tmux_user = "alice"
        bh.tmux_session_keys = {"main": {"tmux-42-5"}}
    dyn_win_h.rows = {"tmux-42-5": {"pane": "%5", "tmux_session": "main", "window": "2"}}
    assert dyn_win_h.configured_ssh_endpoints("main") == {("box-2", "22")}
    assert daemon._hosts_share_tmux_session(dyn_win_h, box2_h, "main", t0) is True
    assert daemon._hosts_share_tmux_session(dyn_win_h, box0_h, "main", t0) is False

    # 6. Destination and attach-route resolution is cached across N terminals and M panes per search.
    direct_dyn_h = remote.Host({
        "name": "dbox",
        "connect": ["ssh", "box-main"],
        "attach": "ssh -t box-{window} 'tmux attach -t {pane}'",
    })
    direct_dyn_h.direct = True
    direct_dyn_h.rows = {
        f"tmux-50-{idx}": {"pane": f"%{idx}", "tmux_session": "main", "window": "2"}
        for idx in range(1, 7)
    }
    resolve_calls: list[tuple[str, ...]] = []

    def counting_ssh_dest(argv):
        resolve_calls.append(tuple(argv))
        host_arg = argv[-1]
        return ("alice", "10.0.0.2", "2222" if host_arg == "box-2" else "22")

    monkeypatch.setattr(remote, "ssh_destination", counting_ssh_dest)
    monkeypatch.setattr(direct_dyn_h, "client_snapshot", lambda: ([("main", "172.18.0.1", 50000, 15.0)], set()))
    wz_multi = [
        wezterm_cli.WezPane(
            sid=f"wz-1-{210 + k}", pane_id=210 + k, tab_id=210 + k, window_id=1, gui_pid=1,
            tty=f"/dev/ttys{210 + k}", cwd="", title="main", workspace="default", is_active=(k == 0),
        )
        for k in range(4)
    ]
    monkeypatch.setattr(
        remote,
        "local_ssh_ends",
        lambda ttys=None: {f"/dev/ttys{210 + k}": {("10.0.0.1", 61000 + k): 15.0} for k in range(4)},
    )
    monkeypatch.setattr(
        remote,
        "local_tty_commands",
        lambda ttys: {
            "/dev/ttys210": ["ssh -t box-2 'tmux attach -t %1'"],
            "/dev/ttys211": ["ssh -t box-other 'tmux attach -t %1'"],
            "/dev/ttys212": ["ssh -t box-other 'tmux attach -t %1'"],
            "/dev/ttys213": ["ssh -t box-other 'tmux attach -t %1'"],
        },
    )
    hit_dyn, _, _, _ = asyncio.run(
        daemon._attached_remote_target(None, direct_dyn_h, "main", wz_multi, row_pane="%1", remote_tabs={})
    )
    assert hit_dyn == ("wezterm", wz_multi[0])
    # Only 3 unique SSH argvs exist (`["ssh", "box-main"]`, `["ssh", "-t", "box-2"]`, `["ssh", "-t", "box-other"]`).
    assert len(resolve_calls) == 3

    # 7. Split Windows (`:22`, `wsl_agents: false`, default `:22` attach) + WSL (`:2222`) reuse existing tabs
    # in BOTH directions without opening duplicate tabs.
    import time
    wsl_sib_h = remote.Host({"name": "winpc-wsl", "connect": ["ssh", "-p", "2222", "alice@office"]})
    now_live = time.time()
    for sh, u_dest, p_num in ((win_h, "winuser", "22"), (wsl_sib_h, "alice", "2222")):
        sh.ts = sh.tmux_ts = now_live
        sh.tmux_host = "wsl-box"
        sh.tmux_user = "alice"
        sh.scanned_wsl_distro = "ubuntu-24.04"
        sh.tmux_machine_id = "deadbeef1234"
        sh.tmux_session_keys = {"main": {"tmux-377-2", "tmux-377-5"}}
        sh._ssh_dest_cache = (u_dest, "100.64.0.9", p_num)
        sh._attach_dest_cache = (u_dest, "100.64.0.9", p_num)
        sh._attach_dest_resolved = True
        sh._dest_resolver_ref = remote.ssh_destination
    win_h.rows = {"tmux-377-2": {"key": "tmux-377-2", "pane": "%2", "tmux_session": "main", "window": "1"}}
    wsl_sib_h.rows = {"tmux-377-5": {"key": "tmux-377-5", "pane": "%5", "tmux_session": "main", "window": "2"}}

    def split_ssh_dest(argv):
        return ("alice", "100.64.0.9", "2222") if "2222" in argv else ("winuser", "100.64.0.9", "22")

    monkeypatch.setattr(remote, "ssh_destination", split_ssh_dest)
    win_h._dest_resolver_ref = wsl_sib_h._dest_resolver_ref = split_ssh_dest
    monkeypatch.setattr(win_h, "client_snapshot", lambda: ([("main", "172.18.0.1", 52000, 12.0)], set()))
    monkeypatch.setattr(wsl_sib_h, "client_snapshot", lambda: ([("main", "172.18.0.1", 52000, 12.0)], set()))
    monkeypatch.setattr(remote, "local_ssh_ends", lambda ttys=None: {"/dev/ttys220": {("100.64.0.1", 62000): 12.0}})
    monkeypatch.setattr(
        remote,
        "local_tty_commands",
        lambda ttys: {"/dev/ttys220": ["ssh -p 2222 -t alice@office 'tmux attach -t %5'"]},
    )
    wz_p220 = wezterm_cli.WezPane(
        sid="wz-1-220", pane_id=220, tab_id=220, window_id=1, gui_pid=1,
        tty="/dev/ttys220", cwd="", title="main", workspace="default", is_active=True,
    )

    async def self_async(val):
        return val

    activated_panes: list[int] = []
    selected_panes: list[tuple[str, str]] = []
    spawned_tabs: list[int] = []
    monkeypatch.setattr(wezterm_cli, "gui_socket_and_pid", lambda: ("/tmp/wz.sock", 1))
    monkeypatch.setattr(wezterm_cli, "snapshot", lambda sock_info=None: self_async(([wz_p220], "wz-1-220", "default", 1)))
    monkeypatch.setattr(wezterm_cli, "activate_pane", lambda pid, **kw: (activated_panes.append(pid) or self_async(True)))
    monkeypatch.setattr(wezterm_cli, "spawn_tab", lambda **kw: (spawned_tabs.append(1) or self_async(("wz-1-999", 999))))
    monkeypatch.setattr(wezterm_cli, "save_remote_tabs", lambda tabs: None)
    monkeypatch.setattr(win_h, "select", lambda pane: (selected_panes.append(("winpc", pane)) or True))
    monkeypatch.setattr(wsl_sib_h, "select", lambda pane: (selected_panes.append(("winpc-wsl", pane)) or True))

    rtabs = {"wz-1-220": "winpc-wsl:main"}
    ok_win = asyncio.run(
        daemon.raise_remote(None, win_h, win_h.rows["tmux-377-2"], rtabs, hosts=[win_h, wsl_sib_h])
    )
    assert ok_win is True
    assert spawned_tabs == []
    assert selected_panes == [("winpc", "%2")]
    assert activated_panes == [220]
    assert rtabs["wz-1-220"] == "winpc:main"

    # Reverse direction: tab opened via `winpc` (`:22` `wsl.exe`) is reused when clicking `winpc-wsl` (`:2222`),
    # even if `winpc-wsl.direct` is True!
    wsl_sib_h.direct = True
    monkeypatch.setattr(wsl_sib_h, "client_snapshot", lambda: ([], {"main"}))
    monkeypatch.setattr(
        remote,
        "local_tty_commands",
        lambda ttys: {
            "/dev/ttys220": [
                'ssh -t winuser@office \'wsl.exe -d Ubuntu-24.04 -- sh -c "tmux attach -t %2"\'',
            ],
        },
    )
    rtabs2 = {}
    selected_panes.clear()
    activated_panes.clear()
    ok_wsl = asyncio.run(
        daemon.raise_remote(None, wsl_sib_h, wsl_sib_h.rows["tmux-377-5"], rtabs2, hosts=[win_h, wsl_sib_h])
    )
    assert ok_wsl is True
    assert spawned_tabs == []
    assert selected_panes == [("winpc-wsl", "%5")]
    assert activated_panes == [220]
    assert rtabs2["wz-1-220"] == "winpc-wsl:main"


def test_dual_review_round2_fixes(monkeypatch):
    import time
    from agent_hover import wezterm_cli

    # 1. `tmux new-session` stops parsing tmux options at `--` or first positional `shell-command` argument.
    assert remote._parse_local_ssh_detail_full("ssh -t box 'tmux new-session -s main -- vim -d left right'")[:3] == (
        ["ssh", "-t", "box"],
        "main",
        True,
    )
    assert remote._parse_local_ssh_detail_full("ssh -t box 'tmux new -As main bash -lc \"prog -d -s wrong\"'")[:3] == (
        ["ssh", "-t", "box"],
        "main",
        True,
    )

    # 2. Container hosts remain inconclusive in `conflicting_wsl_ttys` and skip untagged guessing in `fallback_target_ttys`.
    ctr_alice_h = remote.Host({
        "name": "devbox",
        "connect": ["ssh", "bob@box", "docker", "exec", "-i", "dev"],
        "attach": "ssh -t bob@box 'docker exec -it dev tmux attach -t {pane}'",
    })
    ctr_alice_h.tmux_user = "alice"
    ctr_alice_h.rows = {"tmux-10-2": {"pane": "%2", "tmux_session": "main", "window": "1"}}
    sudo_docker_cmds = lambda _: {
        "/dev/ttys230": ["ssh -t bob@box 'sudo docker exec -it dev tmux attach -t %2'"],
    }
    assert remote.conflicting_wsl_ttys(ctr_alice_h, {"/dev/ttys230"}, tty_cmds_fn=sudo_docker_cmds) == set()
    assert remote.fallback_target_ttys(
        ctr_alice_h,
        "main",
        {"/dev/ttys230": "main"},
        {"main"},
        set(),
        row_pane="%2",
        dest_resolver=lambda argv: ("bob", "10.0.0.5", "22"),
        tty_cmds_fn=sudo_docker_cmds,
    ) == []

    # 3. Direct host with custom `attach` rejects tagged tabs that reconnected to an unrelated third SSH destination.
    alt_att_h = remote.Host({
        "name": "gpubox",
        "connect": ["ssh", "gpubox"],
        "attach": "ssh -p 2222 -t gpubox 'tmux attach -t {pane}'",
    })
    alt_att_h.direct = True
    alt_res = lambda argv: (
        ("alice", "10.0.0.99", "22")
        if "unrelated" in argv
        else ("alice", "10.0.0.5", "2222" if "2222" in argv else "22")
    )
    assert remote.runs_elsewhere(
        alt_att_h,
        "/dev/ttys232",
        [("main", "10.0.0.88", 40000, 30.0)],
        set(),
        {"/dev/ttys232": {("10.0.0.1", 61000): 30.0}},
        "main",
        tty_cmds_fn=lambda _: {"/dev/ttys232": ["ssh unrelated"]},
        dest_resolver=alt_res,
    ) is True
    assert remote.runs_elsewhere(
        alt_att_h,
        "/dev/ttys233",
        [("main", "10.0.0.88", 40000, 30.0)],
        set(),
        {"/dev/ttys233": {("10.0.0.1", 61001): 30.0}},
        "main",
        tty_cmds_fn=lambda _: {"/dev/ttys233": ["ssh -p 2222 -t gpubox 'tmux attach -t %2'"]},
        dest_resolver=alt_res,
    ) is False

    # 4. Nested SSH hop hosts (`ssh jump ssh box`) reject direct-on-jump `ssh jump 'tmux attach'` tabs,
    # skip untagged multi-hop guessing in `fallback_target_ttys`, and preserve valid sibling tags
    # when paired via `/etc/machine-id` with a direct Windows host!
    nested_wsl_h = remote.Host({
        "name": "winpc-wsl",
        "connect": ["ssh", "jump", "ssh", "wslbox"],
    })
    nested_wsl_h.rows = {"tmux-377-5": {"key": "tmux-377-5", "pane": "%5", "tmux_session": "main", "window": "2"}}
    jump_res = lambda argv: ("me", "jump.example.org", "22") if "jump" in argv else ("winuser", "100.64.0.9", "22")
    nested_cmds = lambda _: {
        "/dev/ttys234": ["ssh jump ssh -t wslbox 'tmux attach -t %5'"],
        "/dev/ttys236": ["ssh jump 'tmux attach -t %5'"],
    }
    assert remote.conflicting_wsl_ttys(
        nested_wsl_h, {"/dev/ttys234", "/dev/ttys236"}, tty_cmds_fn=nested_cmds,
    ) == {"/dev/ttys236"}
    assert remote.fallback_target_ttys(
        nested_wsl_h,
        "main",
        {"/dev/ttys234": "main", "/dev/ttys236": "main"},
        {"main"},
        set(),
        row_pane="%5",
        dest_resolver=jump_res,
        tty_cmds_fn=nested_cmds,
    ) == []

    # Paired direct `win_h` + nested `nested_wsl_h` (via matching `tmux_machine_id`), plus explicit wrong-session
    # direct sibling tag rejection (`wsl.exe -d Ubuntu-24.04 -- tmux attach -t other` must NOT be selected!).
    win_direct_h = windows_host.WindowsHost({
        "name": "winpc",
        "os": "windows",
        "wsl": "Ubuntu-24.04",
        "wsl_agents": False,
        "connect": ["ssh", "winuser@office"],
    })
    now_ts = time.time()
    for ph in (win_direct_h, nested_wsl_h):
        ph.ts = ph.tmux_ts = now_ts
        ph.tmux_host = "wsl-box"
        ph.tmux_user = "alice"
        ph.scanned_wsl_distro = "ubuntu-24.04"
        ph.tmux_machine_id = "same-mid-999"
        ph.tmux_session_keys = {"main": {"tmux-377-2", "tmux-377-5"}}
    win_direct_h.rows = {"tmux-377-2": {"key": "tmux-377-2", "pane": "%2", "tmux_session": "main", "window": "1"}}
    monkeypatch.setattr(remote, "ssh_destination", jump_res)
    monkeypatch.setattr(win_direct_h, "client_snapshot", lambda: ([], {"main"}))

    async def self_async(val):
        return val

    wz_p234 = wezterm_cli.WezPane(
        sid="wz-1-234", pane_id=234, tab_id=234, window_id=1, gui_pid=1,
        tty="/dev/ttys234", cwd="", title="main", workspace="default", is_active=True,
    )
    activated: list[int] = []
    spawned: list[int] = []
    monkeypatch.setattr(wezterm_cli, "gui_socket_and_pid", lambda: ("/tmp/wz.sock", 1))
    monkeypatch.setattr(wezterm_cli, "snapshot", lambda sock_info=None: self_async(([wz_p234], "wz-1-234", "default", 1)))
    monkeypatch.setattr(wezterm_cli, "tty_foreground_job", lambda tty: "ssh")
    monkeypatch.setattr(wezterm_cli, "activate_pane", lambda pid, **kw: (activated.append(pid) or self_async(True)))
    monkeypatch.setattr(wezterm_cli, "spawn_tab", lambda **kw: (spawned.append(1) or self_async(("wz-1-999", 999))))
    monkeypatch.setattr(wezterm_cli, "send_text", lambda *a, **kw: self_async(True))
    monkeypatch.setattr(wezterm_cli, "socket_for_sid", lambda sid: ("/tmp/wz.sock", 1))
    monkeypatch.setattr(wezterm_cli, "pid_alive", lambda pid: True)
    monkeypatch.setattr(wezterm_cli, "save_remote_tabs", lambda tabs: None)
    monkeypatch.setattr(win_direct_h, "select", lambda pane: True)
    monkeypatch.setattr(remote, "local_ssh_ends", lambda ttys=None: {"/dev/ttys234": {("10.0.0.1", 63000): 15.0}})

    # Case A: `/dev/ttys234` runs valid nested `ssh jump ssh -t wslbox 'tmux attach -t %5'`, tagged `winpc-wsl:main`
    # -> clicking `winpc` reuses `/dev/ttys234` and retags it to `winpc:main` (never deletes the valid tag or spawns!).
    monkeypatch.setattr(
        remote,
        "local_tty_commands",
        lambda ttys: {"/dev/ttys234": ["ssh jump ssh -t wslbox 'tmux attach -t %5'"]},
    )
    tabs_nested = {"wz-1-234": "winpc-wsl:main"}
    assert asyncio.run(
        daemon.raise_remote(None, win_direct_h, win_direct_h.rows["tmux-377-2"], tabs_nested, hosts=[win_direct_h, nested_wsl_h])
    ) is True
    assert spawned == []
    assert activated == [234]
    assert tabs_nested["wz-1-234"] == "winpc:main"

    # Case B: `/dev/ttys234` retains sibling tag `winpc-wsl:main` but now runs `wsl.exe` attached to `other`!
    # Clicking `winpc` (`main`) MUST reject `/dev/ttys234` (not select the wrong session) and spawn a new tab!
    activated.clear()
    spawned.clear()
    monkeypatch.setattr(
        remote,
        "local_tty_commands",
        lambda ttys: {"/dev/ttys234": ["ssh -t winuser@office 'wsl.exe -d Ubuntu-24.04 -- tmux attach -t other'"]},
    )
    tabs_wrong_sess = {"wz-1-234": "winpc-wsl:main"}
    assert asyncio.run(
        daemon.raise_remote(None, win_direct_h, win_direct_h.rows["tmux-377-2"], tabs_wrong_sess, hosts=[win_direct_h, nested_wsl_h])
    ) is True
    assert spawned == [1]
    assert activated == [999]


def test_dual_review_round3_fixes(monkeypatch):
    import time
    from agent_hover import wezterm_cli

    # 1. Tmux unambiguous session prefixes (`-t ma` -> `main`), exact `=ma` rejection (`-t =ma` != `main`),
    # unexpanded shell variables (`-s $USER`, `$(hostname)`), tmux IDs (`$3`, `@5`), and moved `%pane` on tagged tabs.
    pref_h = remote.Host({"name": "box", "connect": ["ssh", "alice@box"]})
    pref_h.tmux_user = "alice"
    pref_h.tmux_session_keys = {"main": {"tmux-10-2"}, "work": {"tmux-10-9"}}
    pref_h.pane_sessions = {"%2": {"main"}, "%9": {"work"}}
    pref_h.rows = {"tmux-10-2": {"pane": "%2", "tmux_session": "main", "window": "1"}}
    box_res = lambda argv: ("alice", "10.0.0.5", "22")
    pref_cmds = lambda _: {
        "/dev/ttys240": ["ssh -t alice@box 'tmux attach -t ma'"],
        "/dev/ttys241": ["ssh -t alice@box 'tmux attach -t =ma'"],
        "/dev/ttys242": ["ssh -t alice@box 'tmux new -A -s $USER'"],
        "/dev/ttys243": ["ssh -t alice@box 'tmux attach -t @5'"],
        "/dev/ttys244": ["ssh -t alice@box 'tmux attach -t %9'"],  # `%9` moved to `work`, but tab is tagged `box:main`
    }
    assert remote.conflicting_session_ttys(
        pref_h, "main", {"/dev/ttys240", "/dev/ttys241", "/dev/ttys242", "/dev/ttys243", "/dev/ttys244"},
        tty_cmds_fn=pref_cmds,
    ) == {"/dev/ttys241"}
    assert remote.fallback_target_ttys(
        pref_h, "main", {"/dev/ttys240": "", "/dev/ttys241": "main"}, {"main"}, set(), row_pane="%2",
        dest_resolver=box_res, tty_cmds_fn=lambda _: {k: pref_cmds(None)[k] for k in ("/dev/ttys240", "/dev/ttys241")},
    ) == ["/dev/ttys240"]
    assert remote.fallback_target_ttys(
        pref_h, "main", {"/dev/ttys242": ""}, {"main"}, set(), row_pane="%2",
        dest_resolver=box_res, tty_cmds_fn=lambda _: {"/dev/ttys242": pref_cmds(None)["/dev/ttys242"]},
        tagged_ttys={"/dev/ttys242"},
    ) == ["/dev/ttys242"]
    assert remote.fallback_target_ttys(
        pref_h, "main", {"/dev/ttys244": ""}, {"main"}, set(), row_pane="%2",
        dest_resolver=box_res, tty_cmds_fn=lambda _: {"/dev/ttys244": pref_cmds(None)["/dev/ttys244"]},
        tagged_ttys={"/dev/ttys244"},
    ) == ["/dev/ttys244"]
    # Ambiguous prefix (`main` and `maint` both exist): untagged `-t ma` does NOT guess!
    pref_h.tmux_session_keys["maint"] = {"tmux-10-12"}
    assert remote.fallback_target_ttys(
        pref_h, "main", {"/dev/ttys240": ""}, {"main"}, set(), row_pane="%2",
        dest_resolver=box_res, tty_cmds_fn=lambda _: {"/dev/ttys240": pref_cmds(None)["/dev/ttys240"]},
    ) == []

    # 3. Direct host + paired nested-SSH sibling with identified jump-host `clients` (`runs_elsewhere` recognizes
    # sibling nested hop), sibling destination-conflict rejection (`ssh -t other tmux attach -t main`), and
    # sibling `mosh` transport preservation on click and focus.
    now_ts = time.time()
    win_d = windows_host.WindowsHost({
        "name": "winpc",
        "os": "windows",
        "wsl": "Ubuntu-24.04",
        "wsl_agents": False,
        "connect": ["ssh", "winuser@office"],
    })
    win_d.direct = True
    wsl_nested = remote.Host({
        "name": "winpc-wsl",
        "connect": ["ssh", "jump", "ssh", "wslbox"],
        "attach": "mosh wslbox -- tmux attach -t {pane}",
    })
    for sh in (win_d, wsl_nested):
        sh.ts = sh.tmux_ts = now_ts
        sh.tmux_host = "wsl-box"
        sh.tmux_user = "alice"
        sh.scanned_wsl_distro = "ubuntu-24.04"
        sh.tmux_machine_id = "mid-round3"
        sh.tmux_session_keys = {"main": {"tmux-377-2", "tmux-377-5"}}
    win_d.rows = {"tmux-377-2": {"key": "tmux-377-2", "pane": "%2", "tmux_session": "main", "window": "1"}}
    wsl_nested.rows = {"tmux-377-5": {"key": "tmux-377-5", "pane": "%5", "tmux_session": "main", "window": "2"}}

    def r3_dest(argv):
        if "jump" in argv:
            return ("me", "jump.example.org", "22")
        if "other" in argv:
            return ("me", "other.example.org", "22")
        return ("winuser", "100.64.0.9", "22")

    monkeypatch.setattr(remote, "ssh_destination", r3_dest)
    assert remote.runs_elsewhere(
        win_d,
        "/dev/ttys250",
        [("main", "10.0.0.88", 52000, 15.0)],  # identified jump-host client IP!
        set(),
        {"/dev/ttys250": {("10.0.0.1", 63000): 15.0}},
        "main",
        tty_cmds_fn=lambda _: {"/dev/ttys250": ["ssh jump ssh -t wslbox 'tmux attach -t %5'"]},
        dest_resolver=r3_dest,
        row=win_d.rows["tmux-377-2"],
        sibling_hosts=[wsl_nested],
    ) is False

    async def self_async(val):
        return val

    wz_p250 = wezterm_cli.WezPane(
        sid="wz-1-250", pane_id=250, tab_id=250, window_id=1, gui_pid=1,
        tty="/dev/ttys250", cwd="", title="main", workspace="default", is_active=True,
    )
    activated: list[int] = []
    spawned: list[int] = []
    fg_job = ["ssh"]
    monkeypatch.setattr(wezterm_cli, "gui_socket_and_pid", lambda: ("/tmp/wz.sock", 1))
    monkeypatch.setattr(wezterm_cli, "is_frontmost", lambda: True)
    monkeypatch.setattr(wezterm_cli, "snapshot", lambda sock_info=None: self_async(([wz_p250], "wz-1-250", "default", 1)))
    monkeypatch.setattr(wezterm_cli, "tty_foreground_job", lambda tty: fg_job[0])
    monkeypatch.setattr(wezterm_cli, "tty_foreground_process", lambda tty: (888, fg_job[0]))
    monkeypatch.setattr(wezterm_cli, "activate_pane", lambda pid, **kw: (activated.append(pid) or self_async(True)))
    monkeypatch.setattr(wezterm_cli, "spawn_tab", lambda **kw: (spawned.append(1) or self_async(("wz-1-999", 999))))
    monkeypatch.setattr(wezterm_cli, "send_text", lambda *a, **kw: self_async(True))
    monkeypatch.setattr(wezterm_cli, "socket_for_sid", lambda sid: ("/tmp/wz.sock", 1))
    monkeypatch.setattr(wezterm_cli, "pid_alive", lambda pid: True)
    monkeypatch.setattr(wezterm_cli, "save_remote_tabs", lambda tabs: None)
    monkeypatch.setattr(win_d, "select", lambda pane: True)
    monkeypatch.setattr(win_d, "client_snapshot", lambda: ([("main", "10.0.0.88", 52000, 15.0)], set()))
    monkeypatch.setattr(remote, "local_ssh_ends", lambda ttys=None: {"/dev/ttys250": {("10.0.0.1", 63000): 15.0}})

    # Sibling tag `winpc-wsl:main` now running `ssh -t other tmux attach -t main` MUST be rejected (not activated!),
    # EVEN when `win_d.direct` is False (so `mosh` custom attach on `winpc-wsl` never disables SSH route checks)!
    win_d.direct = False
    monkeypatch.setattr(
        remote,
        "local_tty_commands",
        lambda ttys: {"/dev/ttys250": ["ssh -t other 'tmux attach -t main'"]},
    )
    tabs_other_dest = {"wz-1-250": "winpc-wsl:main"}
    assert asyncio.run(
        daemon.raise_remote(None, win_d, win_d.rows["tmux-377-2"], tabs_other_dest, hosts=[win_d, wsl_nested])
    ) is True
    assert spawned == [1]
    assert activated == [999]
    win_d.direct = True

    # Sibling tag `winpc-wsl:main` running `mosh-client` is reused by `winpc` AND preserves its `mosh` owner tag
    # so `wezterm_focus_tag` continues to report focus!
    activated.clear()
    spawned.clear()
    fg_job[0] = "mosh-client"
    monkeypatch.setattr(win_d, "client_snapshot", lambda: ([], {"main"}))
    monkeypatch.setattr(remote, "local_ssh_ends", lambda ttys=None: {})
    monkeypatch.setattr(remote, "local_tty_commands", lambda ttys: {"/dev/ttys250": ["mosh-client wslbox 60001"]})
    tabs_mosh = {"wz-1-250": "winpc-wsl:main"}
    assert asyncio.run(
        daemon.raise_remote(None, win_d, win_d.rows["tmux-377-2"], tabs_mosh, hosts=[win_d, wsl_nested])
    ) is True
    assert spawned == []
    assert activated == [250]
    assert tabs_mosh["wz-1-250"] == "winpc-wsl:main"
    assert asyncio.run(
        daemon.wezterm_focus_tag([win_d, wsl_nested], tabs_mosh, daemon.new_wz_focus_state(), now_ts, background=False)
    ) == "winpc-wsl:main"


def test_dual_review_round4_fixes(monkeypatch):
    import time
    from agent_hover import wezterm_cli

    # 1. Exact tmux session names (`main` vs `main2`) and `tmux new -s NAME` (always exact) conflict on `main2`.
    ex_h = remote.Host({"name": "box", "connect": ["ssh", "alice@box"]})
    ex_h.tmux_user = "alice"
    ex_h.tmux_session_keys = {"main": {"tmux-10-1"}, "main2": {"tmux-10-2"}}
    ex_h.rows = {"tmux-10-2": {"pane": "%2", "tmux_session": "main2", "window": "1"}}
    ex_cmds = lambda _: {
        "/dev/ttys260": ["ssh -t alice@box 'tmux attach -t main'"],
        "/dev/ttys261": ["ssh -t alice@box 'tmux new -A -s dev'"],
        "/dev/ttys262": ["ssh -t alice@box 'tmux attach -t main2'"],
    }
    assert remote.conflicting_session_ttys(
        ex_h, "main2", {"/dev/ttys260", "/dev/ttys261", "/dev/ttys262"}, tty_cmds_fn=ex_cmds,
    ) == {"/dev/ttys260", "/dev/ttys261"}
    assert remote.fallback_target_ttys(
        ex_h, "main2", {"/dev/ttys260": "main2", "/dev/ttys261": "dev2"}, {"main", "main2"}, set(), row_pane="%2",
        dest_resolver=lambda argv: ("alice", "10.0.0.5", "22"),
        tty_cmds_fn=lambda _: {k: ex_cmds(None)[k] for k in ("/dev/ttys260", "/dev/ttys261")},
        tagged_ttys={"/dev/ttys260", "/dev/ttys261"},
    ) == []

    # 2. `ssh -fN -L ...; tmux attach -t main` and `tmux attach -t main; ssh backup` preserve compatible tmux branches!
    tun_cmds = lambda _: {
        "/dev/ttys263": ["ssh -t alice@box 'ssh -fN -L 8080:x:80 db; tmux attach -t main2'"],
        "/dev/ttys264": ["ssh -t alice@box 'tmux attach -t main2; ssh backup'"],
    }
    assert remote.conflicting_wsl_ttys(ex_h, {"/dev/ttys263", "/dev/ttys264"}, tty_cmds_fn=tun_cmds, include_user=False) == set()
    assert remote.conflicting_wsl_ttys(ex_h, {"/dev/ttys263", "/dev/ttys264"}, tty_cmds_fn=tun_cmds, include_user=True) == set()
    assert remote.fallback_target_ttys(
        ex_h, "main2", {"/dev/ttys263": "main2"}, {"main2"}, set(), row_pane="%2",
        dest_resolver=lambda argv: ("alice", "10.0.0.5", "22"),
        tty_cmds_fn=lambda _: {"/dev/ttys263": tun_cmds(None)["/dev/ttys263"]},
    ) == ["/dev/ttys263"]

    # 3. Complete-route sibling check: direct `box` + nested sibling `ssh jump ssh box` MUST reject a stale tab
    # running `ssh jump tmux attach -t main` (attached to `jump`'s tmux, NOT `box`'s tmux!).
    now_ts = time.time()
    direct_box = remote.Host({"name": "box", "connect": ["ssh", "alice@box"]})
    jump_sib = remote.Host({"name": "box-jump", "connect": ["ssh", "jump", "ssh", "alice@box"]})
    for bh in (direct_box, jump_sib):
        bh.ts = bh.tmux_ts = now_ts
        bh.tmux_host = "box"
        bh.tmux_user = "alice"
        bh.tmux_machine_id = "mid-box-42"
        bh.tmux_session_keys = {"main": {"tmux-42-2"}}
    direct_box.rows = {"tmux-42-2": {"key": "tmux-42-2", "pane": "%2", "tmux_session": "main", "window": "1"}}
    r4_dest = lambda argv: ("me", "jump.example.org", "22") if "jump" in argv else ("alice", "10.0.0.5", "22")
    assert remote.conflicting_dest_ttys(
        direct_box,
        "main",
        {"/dev/ttys265", "/dev/ttys266"},
        tty_cmds_fn=lambda _: {
            "/dev/ttys265": ["ssh jump 'tmux attach -t main'"],
            "/dev/ttys266": ["ssh jump 'ssh -t alice@box tmux attach -t main'"],
        },
        dest_resolver=r4_dest,
        sibling_hosts=[jump_sib],
    ) == {"/dev/ttys265"}

    # 4. Direct TCP match returns immediately with ZERO `ssh -G` (`ssh_destination`) calls!
    ssh_g_calls = [0]

    def fail_if_called(argv):
        ssh_g_calls[0] += 1
        return ("alice", "10.0.0.5", "22")

    monkeypatch.setattr(remote, "ssh_destination", fail_if_called)
    monkeypatch.setattr(direct_box, "client_snapshot", lambda: ([("main", "10.0.0.2", 54321, 10.0)], set()))
    monkeypatch.setattr(
        remote,
        "local_ssh_ends",
        lambda ttys=None: {
            "/dev/ttys267": {("10.0.0.2", 54321): 10.0},
            "/dev/ttys268": {("10.0.0.2", 59999): 40.0},
        },
    )
    monkeypatch.setattr(
        remote,
        "local_tty_commands",
        lambda ttys: {
            "/dev/ttys267": ["ssh -t alice@box 'tmux attach -t main; ssh backup'"],
            "/dev/ttys268": ["ssh -t slow-unrelated-host 'tmux attach -t main'"],
        },
    )
    wz_p267 = wezterm_cli.WezPane(
        sid="wz-1-267", pane_id=267, tab_id=267, window_id=1, gui_pid=1,
        tty="/dev/ttys267", cwd="", title="main", workspace="default", is_active=True,
    )
    wz_p268 = wezterm_cli.WezPane(
        sid="wz-1-268", pane_id=268, tab_id=268, window_id=1, gui_pid=1,
        tty="/dev/ttys268", cwd="", title="main", workspace="default", is_active=False,
    )
    hit_fast, _, _, _ = asyncio.run(
        daemon._attached_remote_target(None, direct_box, "main", [wz_p267, wz_p268], row_pane="%2", remote_tabs={})
    )
    assert hit_fast == ("wezterm", wz_p267)
    assert ssh_g_calls[0] == 0

    # 5. Dynamic `~/.ssh/config` route change: a previously cached `Host._ssh_dest_cache` with `_ssh_dest_ts > 0`
    # refreshes via `ssh_destination` and never falsely flags a newly resolved tab route as conflicting!
    cfg_change_h = remote.Host({"name": "dynbox", "connect": ["ssh", "dynbox"]})
    cur_host_ip = ["10.0.0.10"]
    monkeypatch.setattr(remote, "ssh_destination", lambda argv: ("alice", cur_host_ip[0], "22"))
    assert cfg_change_h.ssh_destination() == ("alice", "10.0.0.10", "22")
    assert cfg_change_h._ssh_dest_ts > 0.0
    # Simulate `~/.ssh/config` editing `HostName` from `10.0.0.10` to `10.0.0.20` BEFORE 60 s TTL expires:
    cur_host_ip[0] = "10.0.0.20"
    assert remote.conflicting_dest_ttys(
        cfg_change_h,
        "main",
        {"/dev/ttys269"},
        tty_cmds_fn=lambda _: {"/dev/ttys269": ["ssh -t dynbox 'tmux attach -t main'"]},
    ) == set()
    assert cfg_change_h._ssh_dest_cache == ("alice", "10.0.0.20", "22")

    # 6. Resolved `~/.ssh/config` user mismatch (`ssh box-bob` vs `box-alice` on same `(host, port)`) is flagged
    # by `conflicting_dest_ttys`, while detached sessions skip `ssh -G` completely (zero `ssh_destination` calls).
    alias_alice_h = remote.Host({"name": "box-alice", "connect": ["ssh", "box-alice"]})
    alias_alice_h.tmux_user = "alice"
    alias_res = lambda argv: ("bob" if "box-bob" in argv else "alice", "10.0.0.5", "2222")
    assert remote.conflicting_dest_ttys(
        alias_alice_h,
        "main",
        {"/dev/ttys270", "/dev/ttys271"},
        tty_cmds_fn=lambda _: {
            "/dev/ttys270": ["ssh -t box-bob 'tmux attach -t main'"],
            "/dev/ttys271": ["ssh -t box-alice 'tmux attach -t main'"],
        },
        dest_resolver=alias_res,
    ) == {"/dev/ttys270"}

    detached_ssh_g = [0]
    monkeypatch.setattr(
        remote,
        "ssh_destination",
        lambda argv: (detached_ssh_g.__setitem__(0, detached_ssh_g[0] + 1) or ("alice", "10.0.0.5", "22")),
    )
    monkeypatch.setattr(direct_box, "client_snapshot", lambda: ([], set()))
    hit_detached, _, _, _ = asyncio.run(
        daemon._attached_remote_target(None, direct_box, "main", [wz_p268], row_pane="%2", remote_tabs={})
    )
    assert hit_detached is None
    assert detached_ssh_g[0] == 0

    # 7. Tunnel-only SSH tabs (`ssh -N -L ...`, `autossh -M 0 -N ...`) are rejected as non-tmux tabs;
    # `tmux new-session` uses `-s` (normalizing `.` and `:` to `_`) and ignores `-t` group targets;
    # `WindowsHost.script()` includes `panes_only_script` when `wsl_agents=False`;
    # persisted iTerm2 tags load before conflict checks; and wake-from-sleep stale sibling topology preserves tags.
    tunnel_cmds = lambda _: {
        "/dev/ttys280": ["ssh -N -L 8080:localhost:80 dynbox"],
        "/dev/ttys281": ["autossh -M 0 -N -L 8081:localhost:80 dynbox"],
    }
    assert remote.conflicting_wsl_ttys(cfg_change_h, {"/dev/ttys280", "/dev/ttys281"}, tty_cmds_fn=tunnel_cmds) == {
        "/dev/ttys280", "/dev/ttys281",
    }
    assert remote.conflicting_dest_ttys(
        cfg_change_h, "main", {"/dev/ttys280", "/dev/ttys281"},
        tty_cmds_fn=tunnel_cmds, dest_resolver=lambda argv: ("alice", "10.0.0.20", "22"),
    ) == {"/dev/ttys280", "/dev/ttys281"}

    assert remote._parse_local_ssh_detail_full("ssh -t box 'tmux new-session -t main'")[:3] == (
        ["ssh", "-t", "box"], None, True,
    )
    assert remote._parse_local_ssh_detail_full("ssh -t box 'tmux new -A -s my.proj:1'")[:3] == (
        ["ssh", "-t", "box"], "my_proj_1", True,
    )
    dot_h = remote.Host({"name": "box", "connect": ["ssh", "alice@box"]})
    dot_h.tmux_user = "alice"
    dot_h.tmux_session_keys = {"my_proj": {"tmux-10-2"}}
    dot_h.rows = {"tmux-10-2": {"pane": "%2", "tmux_session": "my_proj", "window": "1"}}
    assert remote.fallback_target_ttys(
        dot_h, "my_proj", {"/dev/ttys282": ""}, {"my_proj"}, set(), row_pane="%2",
        dest_resolver=lambda argv: ("alice", "10.0.0.5", "22"),
        tty_cmds_fn=lambda _: {"/dev/ttys282": ["ssh -t alice@box 'tmux new -A -s my.proj'"]},
    ) == ["/dev/ttys282"]
    assert remote.fallback_target_ttys(
        dot_h, "main", {"/dev/ttys283": ""}, {"main", "other"}, set(), row_pane="%2",
        dest_resolver=lambda argv: ("alice", "10.0.0.5", "22"),
        tty_cmds_fn=lambda _: {"/dev/ttys283": ["ssh -t alice@box 'tmux new-session -t main'"]},
    ) == []

    win_script_h = windows_host.WindowsHost({
        "name": "winpc", "os": "windows", "wsl": "Ubuntu-24.04", "wsl_agents": False, "connect": ["ssh", "office"],
    })
    assert "wsl_agents=false" in win_script_h.script()
    assert "ps -A" not in win_script_h.script()

    # Wake-from-sleep / expired sibling topology: a `:2222` tab retagged `winpc:main` is NOT dropped by `_probe_wezterm_ssh`.
    win_wake = windows_host.WindowsHost({
        "name": "winpc", "os": "windows", "wsl": "Ubuntu-24.04", "wsl_agents": False, "connect": ["ssh", "winuser@office"],
    })
    wsl_wake = remote.Host({"name": "winpc-wsl", "connect": ["ssh", "-p", "2222", "alice@office"]})
    for wh in (win_wake, wsl_wake):
        wh.online = True
        wh.ts = wh.tmux_ts = now_ts - 300.0  # 5 min old after Mac wake-up!
        wh.tmux_host = "wsl-box"
        wh.tmux_user = "alice"
        wh.tmux_machine_id = "mid-wake-1"
        wh.tmux_session_keys = {"main": {"tmux-377-2"}}
    monkeypatch.setattr(
        remote,
        "ssh_destination",
        lambda argv: ("alice", "100.64.0.9", "2222") if "2222" in argv else ("winuser", "100.64.0.9", "22"),
    )
    monkeypatch.setattr(win_wake, "client_snapshot", lambda: ([("main", "172.18.0.1", 52000, 10.0)], set()))
    monkeypatch.setattr(wsl_wake, "client_snapshot", lambda: ([], None))
    monkeypatch.setattr(remote, "local_ssh_ends", lambda ttys=None: {"/dev/ttys284": {("100.64.0.1", 62000): 10.0}})
    monkeypatch.setattr(
        remote, "local_tty_commands", lambda ttys: {"/dev/ttys284": ["ssh -p 2222 -t alice@office 'tmux attach -t %5'"]},
    )
    monkeypatch.setattr(wezterm_cli, "tty_foreground_process", lambda tty: (901, "ssh"))
    monkeypatch.setattr(wezterm_cli, "save_remote_tabs", lambda tabs: None)
    wake_tabs = {"wz-1-284": "winpc:main"}
    asyncio.run(
        daemon._probe_wezterm_ssh("wz-1-284", "/dev/ttys284", 901, [win_wake, wsl_wake], wake_tabs, daemon.new_wz_focus_state(), probe_ts=now_ts)
    )
    assert wake_tabs.get("wz-1-284") == "winpc:main"

    # Uncached iTerm2 tag after daemon restart (`remote_tabs` initially empty, tag stored in iTerm2 session variable)
    # is loaded BEFORE conflict checks so a stale direct-host iTerm2 tab connected elsewhere is rejected!
    class FakePostRestartITerm:
        name = "iterm2"

        def session_ids(self, managed=False, minimized=False):
            return ["it-stale-1"]

        async def get_tag(self, sid):
            return "box:main"

        async def get(self, sid, field):
            if field == "tty":
                return "/dev/ttys285"
            if field == "title":
                return "main"
            if field == "job_name":
                return "ssh"
            return ""

    it_direct_h = remote.Host({"name": "box", "connect": ["ssh", "alice@box"]})
    it_direct_h.direct = True
    it_direct_h.rows = {"tmux-42-2": {"key": "tmux-42-2", "pane": "%2", "tmux_session": "main", "window": "1"}}
    monkeypatch.setattr(it_direct_h, "client_snapshot", lambda: ([("main", "10.0.0.99", 55000, 20.0)], set()))
    monkeypatch.setattr(remote, "local_ssh_ends", lambda ttys=None: {"/dev/ttys285": {("10.0.0.1", 61000): 20.0}})
    monkeypatch.setattr(remote, "local_tty_commands", lambda ttys: {"/dev/ttys285": ["ssh -t alice@otherhost 'tmux attach -t main'"]})
    monkeypatch.setattr(remote, "ssh_destination", lambda argv: ("alice", "10.0.0.88" if "otherhost" in str(argv) else "10.0.0.5", "22"))
    _, _, _, post_restart_other = asyncio.run(
        daemon._attached_remote_target(FakePostRestartITerm(), it_direct_h, "main", [], row_pane="%2", remote_tabs={})
    )
    assert "/dev/ttys285" in post_restart_other
