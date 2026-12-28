"""A Windows PC as a remote host: its Claude Code sessions, in tmux inside WSL or not.

config.json, next to the tmux hosts of remote.py:
  {"name": "office", "os": "windows", "connect": ["ssh", "office"],
   "wsl": "Ubuntu-24.04",              # the WSL system with tmux; leave it out without WSL
   "interval_s": 10}

Read-only, nothing to install. Each interval runs one PowerShell script on the PC (through
"connect", script on stdin) that reads Claude Code's own status files (~/.claude/sessions) and
the process list. A session outside tmux gets a row with its state, but no preview and no click.
If the WSL system already runs, the same script as for a Linux host (remote.collect_script) then
runs in it: agents that run in WSL itself get their rows from there. The scan never starts WSL: WSL
belongs to the Windows logon session that starts it, and over ssh that session has no desktop.

A Windows program in a WSL tmux pane is not in WSL's process list. So the shell in the pane says
where it is, in its own command line, for example in the tmux.conf of the WSL system:
  bind W new-window '~/.local/bin/win-pwsh'
with a win-pwsh that runs pwsh.exe -NoExit -Command "$env:AGENT_HOVER_PANE='tmux-<server pid>-<pane number>'".
A Claude session below that shell gets the pane's preview and click.

agent-bus on the PC (optional): the scan also reads its bus.db, so a session that joined the bus shows
its team. Give the host the PC's agent-bus device name (`bus remote status` there) as its "name": the
panel needs it to see that the row and the bus session of that device are the same one.
"""
import shlex
import subprocess
import time
from pathlib import Path, PureWindowsPath

from agent_hover import agents, bus, remote, states

INTERVAL_S = 10.0
LINUX_KEEP_S = 60.0  # after a failed scan in WSL, its last panes count this long
NO_PANE = "This session is not in tmux on the PC: no preview, and a click cannot open it."
# The script comes on stdin: a Windows command line is too short for it. PowerShell reads it up to
# END_LINE, not up to the end of stdin: over ssh to Windows, that end sometimes never comes, and the
# process then waited for ever, also after the Mac gave up (one in about 20 scans, 2026-12-28). With
# no END_LINE in READ_S seconds it exits with code 3. [Console]::In cannot do that: its ReadLineAsync
# blocks. cmd.exe, PowerShell and sh pass the command on unchanged: no %, and no " inside the quotes.
END_LINE = "#agent-hover-end"
READ_S = 20
POWERSHELL = (
    'powershell -NoProfile -NonInteractive -Command "'
    f'$d = [DateTime]::Now.AddSeconds({READ_S}); $r = New-Object IO.StreamReader([Console]::OpenStandardInput()); '
    '$b = New-Object Text.StringBuilder; while (1) { $t = $r.ReadLineAsync(); '
    'if (-not $t.Wait([Math]::Max(0, [int]($d - [DateTime]::Now).TotalMilliseconds))) '
    f"{{ [Console]::Error.WriteLine('agent-hover: no end line in {READ_S} s'); exit 3 }}; "
    f"$l = $t.Result; if ($l -eq $null -or $l -eq '{END_LINE}') {{ break }}; [void]$b.Append($l).Append([char]10) }}; "
    'Invoke-Expression $b.ToString()"')

SCRIPT = r"""$ErrorActionPreference = 'SilentlyContinue'; $ProgressPreference = 'SilentlyContinue'; $env:WSL_UTF8 = '1'
[Console]::OutputEncoding = New-Object Text.UTF8Encoding $false
$S = '@@section'
"$S host $env:COMPUTERNAME"
$all = @{}; $kids = @{}
foreach ($p in Get-CimInstance Win32_Process -Property ProcessId, ParentProcessId, Name, CommandLine, WorkingSetSize, KernelModeTime, UserModeTime) {
  $all[[int]$p.ProcessId] = $p
  $kids[[int]$p.ParentProcessId] += @([int]$p.ProcessId)
}
foreach ($f in Get-ChildItem "$HOME\.claude\sessions\*.json") {
  $j = Get-Content -LiteralPath $f.FullName -Raw -Encoding UTF8 | ConvertFrom-Json
  $p = $all[[int]$j.pid]
  if (-not $p -or $p.Name -ne 'claude.exe') { continue }
  "$S claude"
  $j | Select-Object pid, sessionId, cwd, status, statusUpdatedAt, startedAt, name, nameSource, entrypoint | ConvertTo-Json -Compress
  $pane = '-'; $q = $p
  for ($i = 0; $q -and $i -lt 16; $i++) {
    if ($q.CommandLine -match "AGENT_HOVER_PANE='(tmux-\d+-\d+)'") { $pane = $Matches[1]; break }
    $q = $all[[int]$q.ParentProcessId]
  }
  $ms = 0; $kb = 0; $seen = @{}; $todo = New-Object Collections.Queue; $todo.Enqueue([int]$j.pid)
  while ($todo.Count) {
    $id = $todo.Dequeue()
    if ($seen[$id] -or -not $all[$id]) { continue }
    $seen[$id] = $true; $q = $all[$id]
    $ms += ($q.KernelModeTime + $q.UserModeTime) / 10000; $kb += $q.WorkingSetSize / 1024
    foreach ($k in $kids[$id]) { $todo.Enqueue($k) }
  }
  "$S win"
  '{0} {1} {2:f0} {3:f0}' -f $j.pid, $pane, $ms, $kb
}
"""
# The last model line of a transcript, from its last MB (Claude keeps the file open).
MODEL_PART = r"""foreach ($f in Get-ChildItem "$HOME\.claude\projects\*\SID.jsonl") {
  $h = [IO.File]::Open($f.FullName, 'Open', 'Read', 'ReadWrite, Delete')
  [void]$h.Seek(-[Math]::Min($h.Length, 1048576), 'End')
  $t = (New-Object IO.StreamReader $h).ReadToEnd(); $h.Close()
  $m = [regex]::Matches($t, '"model": *"[^"]*"')
  if ($m.Count) { "$S model SID"; $m[$m.Count - 1].Value }
}
"""
# The agent-bus nodes, read by the Python of the agent-bus install (uv tool), else the one on PATH.
BUS_PART = r"""$db = Join-Path $(if ($env:AGENT_BUS_DIR) { $env:AGENT_BUS_DIR } else { "$HOME\.agent-bus" }) 'bus.db'
if (Test-Path -LiteralPath $db) {
  $py = Join-Path $(if ($env:UV_TOOL_DIR) { $env:UV_TOOL_DIR } else { "$env:APPDATA\uv\tools" }) 'agent-bus\Scripts\python.exe'
  if (-not (Test-Path -LiteralPath $py)) { $py = 'python.exe' }
  "$S bus"
  @'
""" + remote.BUS_PY + r"""'@ | & $py -I - $db 2>$null
}
"""
WSL_PART = "\"$S wsl $(if (@(wsl.exe --list --running --quiet) -contains 'DISTRO') { 'running' } else { 'stopped' })\"\n"


def collect_script(wsl=None, models=()):
    """The read-only PowerShell script for one scan. models: as in remote.collect_script."""
    parts = [SCRIPT]
    parts += [MODEL_PART.replace("SID", sid) for agent, sid, _ in models
              if agent == "claude" and states.UUID_RE.fullmatch(str(sid))]
    parts.append(BUS_PART)
    if wsl:
        parts.append(WSL_PART.replace("DISTRO", wsl))
    return "".join(parts) + '"$S end"\n' + END_LINE + "\n"


def build_rows(parsed, linux, now, cpu=None):
    """key -> row, like remote.build_rows. parsed: the PowerShell scan; linux: the parsed scan of
    the WSL system or None; cpu: pid -> % CPU. A session in a tmux pane has that pane's key, any
    other one 'win-<pid>' and no pane."""
    rows = remote.build_rows(linux, now) if linux else {}
    panes = {remote.tmux_key(p["pid"], p["pane_id"]): p for p in linux["panes"]} if linux else {}
    wsl_host = linux["host"].split(".")[0] if linux else ""

    mine = []  # the keys of the Windows sessions: the bus on the PC does not know the ones in WSL

    def started(info):
        return info["startedAt"] if isinstance(info.get("startedAt"), (int, float)) else 0

    for info in sorted(parsed["claude"], key=started):  # two in one pane: the first one has it
        pid = info.get("pid")
        win = parsed["win"].get(pid) if isinstance(pid, int) else None
        if not win or info.get("entrypoint") == "sdk-cli":
            continue
        key = win["pane"] if win["pane"] in panes and win["pane"] not in rows else f"win-{pid}"
        p = panes.get(key) or {}
        # "/" also on Windows paths: the panel and Path().name split only there.
        cwd = PureWindowsPath(info["cwd"]).as_posix() if isinstance(info.get("cwd"), str) else ""
        title = agents.clean_name(p.get("pane_title", ""))
        if title.split(".")[0] == wsl_host or title == "Claude Code":  # no topic yet
            title = ""
        name = info["name"] if isinstance(info.get("name"), str) else ""
        if info.get("nameSource") == "user":
            title = ""
        changed, sid = info.get("statusUpdatedAt"), info.get("sessionId")
        rows[key] = {"key": key, "pane": p.get("pane_id", ""), "tmux_session": p.get("session_name", ""),
                     "window": p.get("window_index", ""), "pane_index": p.get("pane_index", ""),
                     "window_name": p.get("window_name", ""), "name": title or name or Path(cwd or "?").name,
                     "agent": "claude",
                     "state": agents.CLAUDE_STATUS.get(info.get("status"))
                              or agents.title_state(p.get("pane_title", "")),
                     "detail": "", "cwd": cwd, "question": None, "resets_at": None,
                     "since": changed / 1000 if isinstance(changed, (int, float)) else now,
                     "agent_session": sid if isinstance(sid, str) and states.UUID_RE.fullmatch(sid) else None,
                     "path": None, "screen_state": False, "quota": None, "status": None,
                     "cpu": (cpu or {}).get(pid), "mem_mb": round(win["kb"] / 1024),
                     "active": bool(p) and p["pane_active"] == "1" and p["window_active"] == "1"
                               and p["session_attached"] not in ("", "0")}
        mine.append(key)
    for key, info in bus.match_rows(mine, rows, parsed["bus"], slot_for=lambda key: None).items():
        rows[key]["bus"] = {**info, "scope": "windows"}  # WSL can have its own bus with the same names
    return rows


class WindowsHost(remote.Host):
    can_act = False  # trusted.py runs sh scripts; a Windows PC has its bus in PowerShell

    def __init__(self, cfg, log=None, default_terminal="auto", default_trust=False):
        self.wsl = cfg.get("wsl")
        super().__init__({"interval_s": INTERVAL_S, **cfg}, log=log, default_terminal=default_terminal,
                         default_trust=default_trust)
        self.wsl_running = False
        self.linux, self.linux_ts = None, 0.0  # the last good scan in WSL
        self.cpu_ms = {}  # pid -> (time, CPU ms used so far) of the last scan

    def default_attach(self):
        if not self.wsl or Path(self.user_connect[0]).name != "ssh":
            return None
        # attach -t %4 also selects the pane and its window, so no ";", which PowerShell would read.
        return (shlex.join(self.user_connect[:-1] + ["-t", self.user_connect[-1]]) + " "
                + shlex.quote(f"wsl.exe -d {self.wsl} -- tmux attach -t {{pane}}"))

    def script(self):
        return collect_script(self.wsl)

    def _pipe(self, command, script, timeout):
        """(exit code, output) of a command on the PC with the script on its stdin; code None on a timeout."""
        try:
            r = subprocess.run(self.connect + [command], input=script.encode(), capture_output=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            return None, ""
        except OSError as e:
            return None, str(e)
        return r.returncode, r.stdout.decode("utf-8", "replace") + (
            "" if r.returncode == 0 else "\n" + r.stderr.decode("utf-8", "replace")[-300:])

    def run(self, script, timeout=20.0):
        """A shell script in the WSL system, only while that runs (see the top of this file)."""
        if not self.wsl or not self.wsl_running:
            return None, "WSL does not run"
        return self._pipe(f"wsl.exe -d {self.wsl} -- sh", script, timeout)

    def collect(self, models, screens, now):
        code, out = self._pipe(POWERSHELL, collect_script(self.wsl, models), 30.0)
        parsed = remote.parse_output(out) if code == 0 else None
        if not parsed or not parsed["complete"]:
            return None, {}, code, out
        found = parsed["models"]
        self.wsl_running = parsed["wsl"] == "running"
        if self.wsl_running:
            code, text = self.run(remote.collect_script(models, screens))
            linux = remote.parse_output(text) if code == 0 else None
            if linux and linux["complete"]:
                self.linux, self.linux_ts = linux, now
                found = {**found, **linux["models"]}
        if not self.wsl_running or now - self.linux_ts > LINUX_KEEP_S:
            self.linux = None
        cpu, used = {}, {}
        for pid, w in parsed["win"].items():
            used[pid] = (now, w["ms"])
            ts, ms = self.cpu_ms.get(pid, (now, w["ms"]))
            if now > ts:  # max: a child process that ended takes its time with it
                cpu[pid] = round(max(0.0, w["ms"] - ms) / (now - ts) / 10, 1)
        self.cpu_ms = used
        return build_rows(parsed, self.linux, now, cpu), found, 0, out

    def peek(self, pane):
        return super().peek(pane) if pane else [NO_PANE]


def valid_wsl(value):
    return value is None or (isinstance(value, str) and remote.NAME_RE.fullmatch(value) is not None)
