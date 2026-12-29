import json
import re
import shlex

from agent_hover import daemon, remote, states

SID = "d9541dca-fd05-4871-8f33-8b2eb241a824"
CODEX_SID = "01a16727-88f9-7c72-85b6-30d19b5ef933"
NOW = 1792750000.0


def pane(pid, pane_id, session, window, shell, path, title, active="1", pane_index="0"):
    values = {"pid": pid, "pane_id": pane_id, "session_name": session, "window_index": window, "pane_pid": shell,
              "pane_active": active, "window_active": active, "session_attached": "1",
              "pane_current_path": path, "window_name": "zsh", "pane_index": pane_index, "pane_title": title}
    return remote.SEP.join(values[f] for f in remote.FIELDS)


def scan_output(codex_tail):
    m = remote.MARK
    claude = {"pid": 300, "sessionId": SID, "cwd": "/data/proj", "status": "busy", "statusUpdatedAt": NOW * 1000 - 5000,
              "tmux": "a:@4.%4", "name": "proj-1", "entrypoint": "cli"}
    stale = {"pid": 999, "sessionId": SID, "status": "idle"}  # no such process
    return "\n".join([
        f"{m} host gpu-box.lan",
        f"{m} panes",
        pane("2538", "%4", "a", "3", "200", "/data/proj", "⠂ Fix the loader"),
        pane("2538", "%5", "a", "4", "210", "/data/other", "gpu-box", active="0"),
        pane("2538", "%6", "b", "1", "220", "/home/me", "gpu-box"),
        f"{m} ps",
        "200 1 0.0 4000 zsh -zsh",
        "300 200 12.5 300000 claude claude --resume",
        "301 300 2.0 50000 node node mcp.js",
        "210 1 0.0 4000 zsh -zsh",
        "400 210 1.0 90000 codex codex",
        "220 1 0.0 4000 zsh -zsh",
        f"{m} claude", json.dumps(claude),
        f"{m} claude", json.dumps(stale),
        f"{m} codex 400 {int(NOW) - 30} /home/me/.codex/sessions/2026/10/23/rollout-2026-10-23T13-06-46-{CODEX_SID}.jsonl",
        codex_tail,
        f"{m} model {SID}", '"model":"claude-opus-5-5"',
        f"{m} end", ""])


def codex_limit_tail():
    limits = {"timestamp": "x", "type": "event_msg", "payload": {"type": "token_count", "rate_limits": {
        "primary": {"used_percent": 99.0, "resets_at": NOW + 600}, "secondary": {"used_percent": 40.0, "resets_at": NOW + 9000}}}}
    done = {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t1", "completed_at": NOW - 60,
                                             "error": {"codex_error_info": "usage_limit_exceeded",
                                                       "message": "You've hit your usage limit."}}}
    return 'cut first line"}\n' + json.dumps(limits) + "\n" + json.dumps(done)


def test_no_connect_no_host():
    said = []
    hosts = remote.load_hosts({"remote": {"hosts": [{"name": "a"}, {"name": "b", "connect": []},
                                                    {"name": "bad name", "connect": ["ssh", "x"]}]}},
                              log=lambda kind, **kw: said.append((kind, kw["why"])))
    assert hosts == [] and [w for _, w in said] == ["no connect command"] * 2 + ["bad or repeated name"]
    assert remote.load_hosts({}) == []


def test_ssh_options_only_when_not_set():
    (h,) = remote.load_hosts({"remote": {"hosts": [{"name": "gpu", "connect": ["ssh", "-o", "ConnectTimeout=20", "gpu"]}]}})
    assert h.connect[0] == "ssh" and h.connect[-1] == "gpu"
    opts = " ".join(h.connect)
    assert "ConnectTimeout=20" in opts and "ConnectTimeout=5" not in opts
    assert "BatchMode=yes" in opts and "ControlMaster=auto" in opts and "Compression=yes" in opts
    # The attach command comes from the person's own connect command, without the added options.
    assert h.attach == "ssh -o ConnectTimeout=20 -t gpu " + shlex.quote(remote.ATTACH_TMUX)
    (plain,) = remote.load_hosts({"remote": {"hosts": [{"name": "w", "connect": ["ssh", "w"], "share_connection": False}]}})
    plain_opts = " ".join(plain.connect)
    assert "ControlMaster=auto" not in plain_opts and "ControlMaster=no" in plain_opts and "ControlPath=none" in plain_opts
    (other,) = remote.load_hosts({"remote": {"hosts": [{"name": "t", "connect": ["et", "t"]}]}})
    assert other.connect == ["et", "t"] and other.attach is None


def test_attach_command_fills_safe_values():
    (h,) = remote.load_hosts({"remote": {"hosts": [{"name": "gpu", "connect": ["ssh", "gpu"],
                                                    "attach": "ssh -t gpu tmux attach -t {session} {window} {pane}"}]}})
    row = {"pane": "%4", "window": "3", "tmux_session": "a; rm -rf x"}
    assert h.attach_command(row) == "ssh -t gpu tmux attach -t 'a; rm -rf x' 3 %4"
    assert h.attach_command({**row, "pane": "%4; ls"}) is None


def test_script_reads_only_and_quotes_paths():
    script = remote.collect_script([("claude", SID, None), ("codex", CODEX_SID, "/tmp/a b'c.jsonl"),
                                    ("claude", "../../etc", None)])
    assert "/tmp/a b'\"'\"'c.jsonl" in script and "../../etc" not in script
    for word in ("rm ", "mv ", "tee", "kill", "send-keys", "touch", "mkdir"):
        assert word not in script
    # No file is written: the only redirect sends errors to /dev/null ("->" is sed text).
    assert re.findall(r">", script.replace("2>/dev/null", "").replace(" -> ", "")) == []


def test_rows_from_scan():
    parsed = remote.parse_output(scan_output(codex_limit_tail()))
    assert parsed["complete"] and parsed["host"] == "gpu-box.lan" and parsed["models"] == {SID: "claude-opus-5-5"}
    rows = remote.build_rows(parsed, NOW)
    assert set(rows) == {"tmux-2538-4", "tmux-2538-5"}  # pane %6 has no agent
    c = rows["tmux-2538-4"]
    assert (c["agent"], c["state"], c["cwd"], c["agent_session"], c["name"]) == (
        "claude", states.WORKING, "/data/proj", SID, "Fix the loader")
    assert c["since"] == NOW - 5 and c["cpu"] == 14.5 and c["active"]
    x = rows["tmux-2538-5"]
    assert (x["agent"], x["state"], x["detail"]) == ("codex", states.WAITING, "usage limit")
    assert x["resets_at"] == NOW + 600 and x["question"].startswith("Codex hit its usage limit.")
    assert [w["used"] for w in x["quota"]["windows"]] == [99.0, 40.0]
    assert x["name"] == "other" and x["cwd"] == "/data/other" and not x["active"]  # title is the host name


def test_incomplete_scan_is_not_used():
    parsed = remote.parse_output(scan_output("")[:200])
    assert not parsed["complete"]


def test_remote_done_until_seen(monkeypatch):
    sent = []
    monkeypatch.setattr(daemon, "notify", lambda title, text: sent.append(text))
    monkeypatch.setattr(daemon, "log", lambda *a, **k: None)

    class FakeHost:
        name = "gpu"
        trusted = has_bus = False
        rows = {}

        def fresh_rows(self, now):
            return self.rows

    h = FakeHost()
    base = {"key": "tmux-1-4", "pane": "%4", "tmux_session": "a", "window": "3", "name": "Fix", "agent": "claude",
            "cwd": "/p", "since": NOW - 100, "active": True}
    last_focus, done_at, notified = {}, {}, set()

    def tick(now, focus_tag="", **row):
        h.rows = {"tmux-1-4": {**base, **row}}
        return daemon.remote_panel_rows([h], now, NOW - 1000, focus_tag, last_focus, set(), done_at, notified, True)[0]

    assert tick(NOW, state="working")["state"] == "working"
    r = tick(NOW + 5, state="idle", since=NOW + 4)
    assert (r["state"], r["unseen"], r["session"], r["place"], r["host"]) == ("done", True, "gpu:tmux-1-4", "a:3", "gpu")
    assert tick(NOW + 10, focus_tag="gpu:a", state="idle", since=NOW + 4)["focused"]
    assert tick(NOW + 15, state="idle", since=NOW + 4)["state"] == "idle"  # seen: back to idle
    # An idle agent that was never seen working stays idle.
    last_focus.clear(), done_at.clear()
    assert tick(NOW + 20, state="idle", since=NOW - 900)["state"] == "idle"
    # A usage limit that is over: one notification.
    tick(NOW + 25, state="waiting", resets_at=NOW + 24)
    tick(NOW + 30, state="waiting", resets_at=NOW + 24)
    assert len(sent) == 1


def test_split_sid():
    assert remote.split_sid("gpu:tmux-1-4") == ("gpu", "tmux-1-4")
    assert remote.split_sid("243CB74F-A646-4BFE-A2AB-E462597C654F") is None
    assert remote.split_sid("gpu:../x") is None


def test_clients_and_local_ssh_ends(monkeypatch):
    out = "\n".join(["2258093|~|a", "1852973|~|claude bot", "77|~|local", "88|~|old", f"{remote.MARK} ssh",
                     "2258093 10326 SSH_CONNECTION=192.0.2.10 56549 198.51.100.20 22",
                     "1852973 14628 SSH_CONNECTION=fe80::1 64759 fe80::2 22", "77  ",
                     "88  SSH_CONNECTION=10.0.0.1 5000 10.0.0.2 22"])
    assert remote.parse_clients(out) == [("a", "192.0.2.10", 56549, 10326.0),
                                         ("claude bot", "fe80::1", 64759, 14628.0), ("old", "10.0.0.1", 5000, None)]
    assert [remote.elapsed_s(x) for x in ("02:52:08", "04:03", "1-00:00:01", "x", "1:2:3:4")] == [
        10328.0, 243.0, 86401.0, None, None]

    class R:
        def __init__(self, stdout):
            self.stdout = stdout

    def fake_run(cmd, **kw):
        if cmd[0] == "ps":
            return R("52680 02:52:08 ttys000 ssh\n52569 02:52:09 ttys000 -zsh\n60000 04:03:49 ttys009 /usr/bin/ssh\n"
                     "61000 04:25:40 ?? ssh: /Users/me/.ssh/cp-d890 [mux]\n62000 01:00 ttys012 ssh\n")
        assert cmd[cmd.index("-p") + 1] == "52680,60000,61000,62000"
        return R("p52680\nf4\ntIPv4\nd0x30\nn192.0.2.10:56549->198.51.100.20:22\n"
                 "p60000\nf3\ntunix\nd0xcc\nn->0xe8\n"  # a ControlMaster client: no TCP of its own
                 "p61000\nf4\ntIPv6\nd0x39\nn[fe80::1]:64759->[fe80::2]:22\nf10\ntunix\nd0xe8\nn/Users/me/.ssh/cp-d890\n"
                 "p62000\nf3\ntunix\nd0xdd\nn->0xff\n")  # its master is gone

    monkeypatch.setattr(remote.subprocess, "run", fake_run)
    assert remote.local_ssh_ends({"/dev/ttys000", "/dev/ttys009", "/dev/ttys012"}) == {
        "/dev/ttys000": {("192.0.2.10", 56549): 10328.0}, "/dev/ttys009": {("fe80::1", 64759): 14629.0}}


def test_match_tab():
    master = ("10.0.0.1", 64759)
    clients = [("a", "10.0.0.1", 56549, 10326.0), ("bot", *master, 14628.0), ("c", *master, 300.0)]
    local = {"/dev/ttys000": {("10.0.0.1", 56549): 10328.0},
             "/dev/ttys009": {master: 14629.0}, "/dev/ttys010": {master: 301.0}, "/dev/ttys011": {master: 50.0}}
    assert remote.match_tab(clients, local, "a") == "/dev/ttys000"
    # Three tabs share one ControlMaster connection: the ages tell which one runs which client.
    assert remote.match_tab(clients, local, "bot") == "/dev/ttys009"
    assert remote.match_tab(clients, local, "c") == "/dev/ttys010"
    assert remote.match_tab(clients, local, "none") is None
    # One tab on the connection, one client: no age needed. Two tabs, no age: no guess.
    assert remote.match_tab([("bot", *master, None)], {"/dev/ttys009": {master: 1.0}}, "bot") == "/dev/ttys009"
    assert remote.match_tab([("bot", *master, None)], local, "bot") is None
    assert remote.match_tab([("bot", *master, 9000.0)], local, "bot") is None  # no tab that old


def codex_working_tail():
    started = {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t2", "started_at": NOW - 40}}
    return 'cut first line"}\n' + json.dumps(started)


APPROVAL = ["• Running ls", "", "  Would you like to run the following command?", "  $ rm -rf build",
            "› 1. Yes, proceed (y)", "  2. No, and tell Codex what to do differently (esc)",
            "  Press enter to confirm or esc to cancel"]


def test_codex_prompt_on_screen_waits():
    out = scan_output(codex_working_tail())
    rows = remote.build_rows(remote.parse_output(out), NOW)
    assert rows["tmux-2538-5"]["state"] == states.WORKING  # no screen read yet
    m = remote.MARK
    screen = "\n".join([f"{m} screen %5", *APPROVAL])
    rows = remote.build_rows(remote.parse_output(out.replace(f"{m} end", screen + f"\n{m} end")), NOW)
    x = rows["tmux-2538-5"]
    assert (x["state"], x["detail"], x["screen_state"]) == (states.WAITING, "approve", True)
    assert "rm -rf build" in x["question"] and "Press enter to confirm" in x["question"]
    # The same words far above the bottom (older output) do not count.
    old = "\n".join([f"{m} screen %5", *APPROVAL, *[f"line {i}" for i in range(25)]])
    rows = remote.build_rows(remote.parse_output(out.replace(f"{m} end", old + f"\n{m} end")), NOW)
    assert rows["tmux-2538-5"]["state"] == states.WORKING
    # Codex's own title for a prompt is enough.
    titled = out.replace(pane("2538", "%5", "a", "4", "210", "/data/other", "gpu-box", active="0"),
                         pane("2538", "%5", "a", "4", "210", "/data/other", "Action Required", active="0"))
    assert remote.build_rows(remote.parse_output(titled), NOW)["tmux-2538-5"]["state"] == states.WAITING
    # A usage-limit stop stays as it is.
    limit = remote.build_rows(remote.parse_output(scan_output(codex_limit_tail()).replace(
        f"{m} end", screen + f"\n{m} end")), NOW)["tmux-2538-5"]
    assert limit["detail"] == "usage limit" and not limit["screen_state"]


def test_screen_panes_in_script():
    script = remote.collect_script((), ["%5", "%6; ls", "x"])
    assert "capture-pane -p -J -t %5 " in script and "%6" not in script and " -t x" not in script


def test_codex_update_picker_waits():
    picker = ["  Update available · 0.164.0 → 0.165.0", "› 1. Update now", "  2. Skip", "  3. Skip until next version",
              "  enter continue · esc skip"]
    assert remote.codex_blocker("MacBookPro", picker)
    notice = ["│ ✨ Update available! 0.164.0 -> 0.165.0 │", "› Ask Codex to do anything", "  ? for shortcuts"]
    assert remote.codex_blocker("⠋ cxa", notice) is None


AGY_PERMISSION = ["  Requesting permission for:", "  $ rm -rf build", "  > Allow once", "    Deny",
                  "  ↑/↓ Navigate · tab Amend · ctrl+g edit/expand command", "  esc to cancel"]
AGY_QUESTION = ["  Which database?", "  > Postgres", "    SQLite", "  ↑/↓ Navigate · enter Select · esc Skip",
                "  esc to cancel"]
AGY_WORKING = ["⠙ Reading the loader…", "╭──────────────────────╮", "│ >                    │",
               "╰──────────────────────╯", "  ──────── esc to cancel"]
AGY_IDLE = ["• Done: the loader reads gzip now.", "╭──────────────────────╮", "│ >                    │",
            "╰──────────────────────╯", "  ? for shortcuts"]


def agy_scan(screen=None, title="agi"):
    m = remote.MARK
    out = scan_output(codex_limit_tail())
    out = out.replace(f"{m} ps\n", pane("2538", "%7", "a", "5", "230", "/data/agyproj", title) + f"\n{m} ps\n"
                      + "230 1 0.0 4000 zsh -zsh\n500 230 3.0 120000 agy agy\n")
    if screen is not None:
        out = out.replace(f"{m} end", "\n".join([f"{m} screen %7", *screen, f"{m} end"]))
    return remote.build_rows(remote.parse_output(out), NOW)["tmux-2538-7"]


def test_agy_state_from_screen():
    first = agy_scan()
    assert (first["agent"], first["state"], first["name"]) == ("agy", states.IDLE, "agyproj")  # no screen yet
    # agy 1.6.4 terminalTitle status glyphs must not trigger Claude's title_state() WORKING fallback.
    titled = agy_scan(title="🟢 My Session · agyproj")
    assert (titled["state"], titled["name"]) == (states.IDLE, "My Session · agyproj")
    assert agy_scan(title="agy")["name"] == "agyproj"
    p = agy_scan(AGY_PERMISSION)
    assert (p["state"], p["detail"], p["screen_state"]) == (states.WAITING, "approve", True)
    assert "rm -rf build" in p["question"]
    q = agy_scan(AGY_QUESTION)
    assert (q["state"], q["detail"]) == (states.WAITING, "answer") and "Which database?" in q["question"]
    trust = agy_scan(["  Do you trust the contents of this project?", "  > Yes, I trust this folder", "    No",
                      "  ↑/↓ Navigate · enter Confirm"])
    assert (trust["state"], trust["detail"]) == (states.WAITING, "trust")
    w = agy_scan(AGY_WORKING)
    assert (w["state"], w["question"]) == (states.WORKING, None)
    assert agy_scan(["⠋ Thinking about the schema", *AGY_IDLE[1:4], "  · 1 task"])["state"] == states.WORKING
    assert agy_scan(AGY_IDLE)["state"] == states.IDLE
    # Old dialog text above the bottom rows does not count.
    assert agy_scan([*AGY_QUESTION[:4], *AGY_IDLE])["state"] == states.IDLE


def test_screen_state_since_kept(monkeypatch):
    (h,) = remote.load_hosts({"remote": {"hosts": [{"name": "gpu", "connect": ["ssh", "gpu"]}]}})
    outputs = []
    monkeypatch.setattr(h, "run", lambda script, timeout=20.0: (0, outputs.pop(0)))
    m = remote.MARK
    base = scan_output(codex_working_tail())
    with_screen = base.replace(f"{m} end", "\n".join([f"{m} screen %5", *APPROVAL, f"{m} end"]))
    outputs[:] = [base, with_screen, with_screen, base]
    h.scan(NOW)
    assert h.rows["tmux-2538-5"]["state"] == states.WORKING
    h.scan(NOW + 5)
    assert h.rows["tmux-2538-5"]["since"] == NOW + 5
    h.scan(NOW + 10)
    assert h.rows["tmux-2538-5"]["since"] == NOW + 5  # still the same prompt
    h.scan(NOW + 15)
    assert h.rows["tmux-2538-5"]["state"] == states.WORKING
    # Another prompt right after the first one: its own time.
    other = base.replace(f"{m} end", "\n".join([f"{m} screen %5", *APPROVAL[:3], "  $ make clean", *APPROVAL[4:],
                                                f"{m} end"]))
    outputs[:] = [with_screen, other]
    h.scan(NOW + 20)
    h.scan(NOW + 25)
    assert h.rows["tmux-2538-5"]["since"] == NOW + 25


def test_remote_bus_matching_and_grouping(tmp_path, monkeypatch):
    m = remote.MARK
    bus_nodes = [
        {"name": "gpu-lead", "kind": "codex", "native_id": CODEX_SID, "role": "orchestrator", "lead": None, "tasks": 2},
        {"name": "gpu-w1", "kind": "claude", "native_id": SID, "role": "worker", "lead": "gpu-lead", "tasks": 1},
        {"name": "gpu-agy", "kind": "agy", "native_id": "conv-1", "role": "worker", "lead": "gpu-lead",
         "term_slot": "tmux:b:1.0", "gone_at": None, "tasks": 0},
    ]
    out_text = "\n".join([
        f"{m} host gpu-box.lan",
        f"{m} panes",
        pane("2538", "%4", "a", "3", "200", "/data/proj", "Fix the loader"),
        pane("2538", "%5", "a", "4", "210", "/data/other", "gpu-box", active="0"),
        pane("2538", "%6", "b", "1", "220", "/data/agy", "agi", active="0", pane_index="0"),
        f"{m} ps",
        "200 1 0.0 4000 zsh -zsh",
        "300 200 12.5 300000 claude claude --resume",
        "210 1 0.0 4000 zsh -zsh",
        "400 210 1.0 90000 codex codex",
        "220 1 0.0 4000 zsh -zsh",
        "500 220 1.0 90000 agy agy",
        f"{m} claude", json.dumps({"pid": 300, "sessionId": SID, "cwd": "/data/proj", "status": "busy",
                                   "statusUpdatedAt": NOW * 1000 - 5000, "tmux": "a:@3.%4", "name": "proj-1"}),
        f"{m} codex 400 {int(NOW) - 30} /home/me/.codex/sessions/2026/10/23/rollout-2026-10-23T13-06-46-{CODEX_SID}.jsonl",
        codex_working_tail(),
        f"{m} bus", json.dumps(bus_nodes),
        f"{m} end", "",
    ])
    parsed = remote.parse_output(out_text)
    rows = remote.build_rows(parsed, NOW)
    assert rows["tmux-2538-5"]["bus"]["name"] == "gpu-lead"
    assert rows["tmux-2538-4"]["bus"]["name"] == "gpu-w1"
    assert rows["tmux-2538-6"]["bus"]["name"] == "gpu-agy"  # matched via tmux:b:1.0 slot!

    # Remote panel rows carry bus info and group lead-first inside the host's section.
    (h,) = remote.load_hosts({"remote": {"hosts": [{"name": "gpu", "connect": ["ssh", "gpu"]}]}})
    h.rows, h.ts, h.online = rows, NOW, True
    monkeypatch.setattr(daemon, "PANEL_FILE", tmp_path / "panel.json")
    monkeypatch.setattr(daemon.states, "HOME", tmp_path)
    far = daemon.remote_panel_rows([h], NOW, NOW - 100, "", {}, set(), {}, set(), False)
    daemon.write_panel(far, apply=True)
    panel_rows = json.loads((tmp_path / "panel.json").read_text())["rows"]
    assert [r["bus"]["name"] for r in panel_rows] == ["gpu-lead", "gpu-w1", "gpu-agy"]


def test_remote_codex_and_agy_rename_titles():
    m = remote.MARK
    agy_conv = "533f01f4-0567-4b40-acf3-4bb2f1ee4215"
    bus_nodes = [
        {"name": "gpu-codex", "kind": "codex", "native_id": CODEX_SID, "role": "orchestrator", "lead": None, "tasks": 0},
        {"name": "gpu-agy", "kind": "agy", "native_id": agy_conv, "role": "worker", "lead": "gpu-codex", "tasks": 0},
    ]
    out_text = "\n".join([
        f"{m} host gpu-box.lan",
        f"{m} panes",
        pane("2538", "%5", "a", "4", "210", "/data/other", "Action Required", active="0"),
        pane("2538", "%6", "b", "1", "220", "/data/agy", "agi", active="0", pane_index="0"),
        f"{m} ps",
        "210 1 0.0 4000 zsh -zsh",
        "400 210 1.0 90000 codex codex",
        "220 1 0.0 4000 zsh -zsh",
        "500 220 1.0 90000 agy agy",
        f"{m} codex 400 {int(NOW) - 30} /home/me/.codex/sessions/2026/10/23/rollout-2026-10-23T13-06-46-{CODEX_SID}.jsonl",
        codex_working_tail(),
        f"{m} codex_index",
        json.dumps({CODEX_SID: "Renamed Remote Codex"}),
        f"{m} agy",
        json.dumps([{"pid": 500, "conversation": agy_conv, "title": "ddpm-carbon"}]),
        f"{m} bus", json.dumps(bus_nodes),
        f"{m} end", "",
    ])
    parsed = remote.parse_output(out_text)
    rows = remote.build_rows(parsed, NOW)
    # In-session /rename titles override generic pane titles without altering agent-bus @name.
    assert rows["tmux-2538-5"]["name"] == "Renamed Remote Codex"
    assert rows["tmux-2538-5"]["bus"]["name"] == "gpu-codex"
    assert rows["tmux-2538-6"]["name"] == "ddpm-carbon"
    assert rows["tmux-2538-6"]["agent_session"] == agy_conv
    assert rows["tmux-2538-6"]["bus"]["name"] == "gpu-agy"


def test_remote_agy_ignores_sibling_and_non_session_pids():
    m = remote.MARK
    wrong_conv = "99999999-9999-4999-8999-999999999999"
    child_conv = "533f01f4-0567-4b40-acf3-4bb2f1ee4215"
    bus_nodes = [
        {"name": "slot-agy", "kind": "agy", "native_id": "11111111-1111-4111-8111-111111111111",
         "role": "worker", "lead": None, "term_slot": "tmux:b:1.0", "tasks": 0},
    ]
    out_text = "\n".join([
        f"{m} host gpu-box.lan",
        f"{m} panes",
        pane("2538", "%6", "b", "1", "220", "/data/agy", "agi", active="0", pane_index="0"),
        pane("2538", "%7", "b", "2", "230", "/data/wrap", "agi", active="0", pane_index="0"),
        f"{m} ps",
        "220 1 0.0 4000 zsh -zsh",
        "500 220 1.0 90000 agy agy",
        "501 220 1.0 50000 agy agy -p review",  # sibling non-session agy in same pane
        "230 1 0.0 4000 zsh -zsh",
        "600 230 0.1 4000 agi agi",
        "601 600 1.0 90000 agy agy --resume",  # unique real agy child of wrapper
        f"{m} agy",
        json.dumps([
            {"pid": 501, "conversation": wrong_conv, "title": "Wrong Review Title"},
            {"pid": 601, "conversation": child_conv, "title": "Wrapped Session"},
        ]),
        f"{m} bus", json.dumps(bus_nodes),
        f"{m} end", "",
    ])
    parsed = remote.parse_output(out_text)
    rows = remote.build_rows(parsed, NOW)
    # Pane %6: main agy (pid 500) has no lock; sibling agy -p (pid 501) must NOT hijack it.
    assert rows["tmux-2538-6"]["agent_session"] is None
    assert rows["tmux-2538-6"]["name"] == "agy"
    assert rows["tmux-2538-6"]["bus"]["name"] == "slot-agy"
    # Pane %7: wrapper (pid 600) cleanly inherits its unique child agy (pid 601).
    assert rows["tmux-2538-7"]["agent_session"] == child_conv
    assert rows["tmux-2538-7"]["name"] == "Wrapped Session"


def test_remote_claude_user_rename_overrides_stale_pane_title():
    m = remote.MARK
    out_text = "\n".join([
        f"{m} host gpu-box.lan",
        f"{m} panes",
        pane("2538", "%4", "a", "3", "200", "/data/proj", "Claude Code"),
        f"{m} ps",
        "200 1 0.0 4000 zsh -zsh",
        "300 200 12.5 300000 claude claude --resume",
        f"{m} claude", json.dumps({"pid": 300, "sessionId": SID, "cwd": "/data/proj", "status": "idle",
                                   "statusUpdatedAt": NOW * 1000 - 5000, "tmux": "a:@3.%4",
                                   "name": "Renamed Claude", "nameSource": "user"}),
        f"{m} end", "",
    ])
    rows = remote.build_rows(remote.parse_output(out_text), NOW)
    assert rows["tmux-2538-4"]["name"] == "Renamed Claude"


def test_remote_claude_in_other_tmux_server_does_not_hijack_pane():
    m = remote.MARK
    other_sid = "f6d61798-ad4e-42aa-a7d2-bbedd1bb481f"
    other_sid2 = "5280bdf9-43d9-4148-9fca-f11b09d3bb86"
    out_text = "\n".join([
        f"{m} host gpu-box.lan",
        f"{m} panes",
        pane("2538", "%5", "a", "2", "210", "/data/other", "Join bus as phd-astra", active="0"),
        pane("2538", "%6", "b", "1", "220", "/home/me", "gpu-box", active="0"),
        f"{m} ps",
        "210 1 0.0 4000 zsh -zsh",
        "400 210 1.0 90000 codex codex --resume",
        "220 1 0.0 4000 zsh -zsh",
        # Processes running under a second tmux server (PID 9000), not under scanned server 2538:
        "9000 1 0.0 4000 tmux tmux -S /tmp/other/default",
        "9010 9000 0.0 4000 zsh -zsh",
        "9011 9010 1.0 90000 claude claude --resume",
        "9020 9000 0.0 4000 zsh -zsh",
        "9021 9020 1.0 90000 claude claude --resume",
        f"{m} claude", json.dumps({"pid": 9011, "sessionId": other_sid, "cwd": "/data/bot", "status": "idle",
                                   "statusUpdatedAt": NOW * 1000 - 5000, "tmux": "13:@5.%5", "name": "other-server-5"}),
        f"{m} claude", json.dumps({"pid": 9021, "sessionId": other_sid2, "cwd": "/data/bot", "status": "idle",
                                   "statusUpdatedAt": NOW * 1000 - 5000, "tmux": "bot:@1.%6", "name": "other-server-6"}),
        f"{m} codex 400 {int(NOW) - 30} /home/me/.codex/sessions/2026/10/23/rollout-2026-10-23T13-06-46-{CODEX_SID}.jsonl",
        codex_working_tail(),
        f"{m} bus", json.dumps([
            {"name": "phd-astra", "kind": "codex", "native_id": CODEX_SID, "role": "worker", "lead": "phd-lead", "tasks": 0},
        ]),
        f"{m} end", "",
    ])
    rows = remote.build_rows(remote.parse_output(out_text), NOW)
    # Pane %5 keeps its real Codex process and bus binding; idle shell pane %6 is not hijacked.
    assert set(rows) == {"tmux-2538-5"}
    assert rows["tmux-2538-5"]["agent"] == "codex"
    assert rows["tmux-2538-5"]["agent_session"] == CODEX_SID
    assert rows["tmux-2538-5"]["bus"]["name"] == "phd-astra"
    assert rows["tmux-2538-5"]["bus"]["team"] == "phd-lead"




