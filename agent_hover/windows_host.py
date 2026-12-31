"""A Windows PC as a remote host: its Claude Code sessions, in tmux inside WSL or not.

config.json, next to the tmux hosts of remote.py:
  {"name": "office", "os": "windows", "connect": ["ssh", "office"],
   "wsl": "Ubuntu-24.04",              # the WSL system with tmux; leave it out without WSL
   "wsl_agents": true,                 # false: scan WSL only for tmux panes (when a separate Linux host scans WSL)
   "interval_s": 10}

Read-only, nothing to install. Each interval runs one PowerShell script on the PC (through
"connect", script on stdin) that reads Claude Code's own status files (~/.claude/sessions) and
the process list. A session outside tmux gets a row with its state, but no preview and no click.
If the WSL system already runs, the same script as for a Linux host (remote.collect_script) then
runs in it: agents that run in WSL itself get their rows from there. Set `"wsl_agents": false`
only when you also add that WSL system as its own Linux host entry (for example over its own sshd
port): the Windows scan then reads only WSL's tmux panes for Windows sessions, while the Linux
host entry shows the agents and agent-bus nodes that run inside WSL. The scan never starts WSL: WSL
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
import base64
import json
import re
import shlex
import subprocess
import time
from pathlib import Path, PureWindowsPath

from agent_hover import agents, bus, quota, remote, states, trusted

_ORIG_SUBPROCESS_RUN = subprocess.run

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


def wsl_reader_script(read_s=READ_S):
    """POSIX sh command run inside WSL: reads stdin lines up to END_LINE within `read_s` seconds
    (never waiting for Win32-OpenSSH stdin EOF) and executes the script with stdin on /dev/null.
    Single line with no `"`, `%`, `$`, backticks, or newlines: `cmd.exe` passes `"..."` unchanged,
    and `wsl.exe`'s double-quoted `$SHELL -c "..."` wrapper performs zero early expansion.
    Falls back to a zero-`$` `timeout + awk + sed + sh /dev/fd/3` pipeline when `python3` is absent."""
    py_src = (
        "import os,signal,sys\n"
        "def _t(*_):\n"
        f" sys.stderr.write('agent-hover: no end line in {read_s} s\\n');sys.stderr.flush();os._exit(3)\n"
        f"signal.signal(signal.SIGALRM,_t);signal.alarm({read_s});b=[]\n"
        "while 1:\n"
        " l=sys.stdin.readline()\n"
        " if not l:_t()\n"
        " if l.rstrip('\\r\\n')==sys.argv[2]:break\n"
        " b.append(l)\n"
        "signal.alarm(0);signal.signal(signal.SIGALRM,signal.SIG_DFL);signal.signal(signal.SIGPIPE,signal.SIG_DFL)\n"
        "d=os.open('/dev/null',os.O_RDONLY);os.dup2(d,0)\n"
        "if d>2:os.close(d)\n"
        "os.execv('/bin/sh',['/bin/sh','-c',''.join(b)])"
    )
    py_b64 = base64.b64encode(py_src.encode("ascii")).decode("ascii")
    max_end_len = len(END_LINE) + 1  # exact END_LINE or END_LINE + '\r'
    awk_prog = (
        f"'/^#agent-hover-ok/{{exit 3}} "
        f"/^{END_LINE}/ && length <= {max_end_len} && !/^{END_LINE}[^\\015]/ {{ok=1; exit}} "
        "{print} END{exit !ok}'"
    )
    no_py = (
        "{ if { if awk -W version </dev/null 2>&1 | grep -qi mawk; then "
        f"timeout {read_s} awk -W interactive {awk_prog}; "
        f"else timeout {read_s} awk {awk_prog}; fi; }}; "
        "then echo '#agent-hover-ok'; else echo '#agent-hover-eof'; fi; } "
        "| sed -n "
        "-e '/^#agent-hover-ok/{' -e g -e 's/^\\n//' -e p -e q -e '}' "
        f"-e '/^#agent-hover-eof/{{' -e 's/.*/echo agent-hover: no end line in {read_s} s >\\&2; exit 3/' -e p -e q -e '}}' "
        "-e H | sh /dev/fd/3 3<&0 </dev/null"
    )
    return (
        "if command -v python3 >/dev/null 2>&1; then "
        f"exec python3 -I -c 'import base64,sys;exec(base64.b64decode(sys.argv[1]))' {py_b64} '{END_LINE}'; "
        f"fi; {no_py}"
    )


def wsl_command(distro, read_s=READ_S):
    return f'wsl.exe -d {distro} -- sh -c "{wsl_reader_script(read_s)}"'

SCRIPT = r"""$ErrorActionPreference = 'SilentlyContinue'; $ProgressPreference = 'SilentlyContinue'; $env:WSL_UTF8 = '1'
[Console]::OutputEncoding = New-Object Text.UTF8Encoding $false
$S = '@@section'
"$S host $env:COMPUTERNAME"
$all = @{}; $kids = @{}
foreach ($p in Get-CimInstance Win32_Process -Property ProcessId, ParentProcessId, Name, CommandLine, WorkingSetSize, KernelModeTime, UserModeTime) {
  $all[[int]$p.ProcessId] = $p
  $kids[[int]$p.ParentProcessId] += @([int]$p.ProcessId)
}
$emittedWin = @{}
function EmitWin([int]$rootPid) {
  if ($emittedWin[$rootPid] -or -not $all[$rootPid]) { return }
  $emittedWin[$rootPid] = $true
  $pane = '-'; $q = $all[$rootPid]
  for ($i = 0; $q -and $i -lt 16; $i++) {
    if ($q.CommandLine -match "AGENT_HOVER_PANE='(tmux-\d+-\d+)'") { $pane = $Matches[1]; break }
    $q = $all[[int]$q.ParentProcessId]
  }
  $ms = 0; $kb = 0; $seen = @{}; $todo = New-Object Collections.Queue; $todo.Enqueue($rootPid)
  while ($todo.Count) {
    $id = $todo.Dequeue()
    if ($seen[$id] -or -not $all[$id]) { continue }
    $seen[$id] = $true; $q = $all[$id]
    $ms += ($q.KernelModeTime + $q.UserModeTime) / 10000; $kb += $q.WorkingSetSize / 1024
    foreach ($k in $kids[$id]) { $todo.Enqueue($k) }
  }
  "$S win"
  '{0} {1} {2:f0} {3:f0}' -f $rootPid, $pane, $ms, $kb
}
function ReadPart([string]$fp, [int]$maxBytes, [bool]$fromEnd) {
  $h = [IO.File]::Open($fp, 'Open', 'Read', 'ReadWrite, Delete')
  try {
    if ($fromEnd) { [void]$h.Seek(-[Math]::Min($h.Length, [long]$maxBytes), 'End') }
    $buf = New-Object byte[] ([Math]::Min($h.Length - $h.Position, [long]$maxBytes))
    $n = $h.Read($buf, 0, $buf.Length)
    return [Text.Encoding]::UTF8.GetString($buf, 0, $n)
  } finally { $h.Close() }
}
function IsOpenWrite([string]$fp) {
  try { $th = [IO.File]::Open($fp, 'Open', 'Read', 'Read'); $th.Close(); return $false } catch { return $true }
}
foreach ($f in Get-ChildItem "$HOME\.claude\sessions\*.json") {
  $j = Get-Content -LiteralPath $f.FullName -Raw -Encoding UTF8 | ConvertFrom-Json
  $p = $all[[int]$j.pid]
  $isClaude = $p -and ($p.Name -ieq 'claude.exe' -or ($p.Name -ieq 'node.exe' -and $p.CommandLine -match '(?i)((^|[\s"\\/])claude(-code)?(\.js|\.mjs|\.cjs|\.cmd|\.exe)?([\s"\\/]|$)|@anthropic-ai[\\/]claude-code\b)'))
  if (-not $isClaude) { continue }
  "$S claude"
  $j | Select-Object pid, sessionId, cwd, status, statusUpdatedAt, startedAt, name, nameSource, entrypoint | ConvertTo-Json -Compress
  EmitWin ([int]$j.pid)
}
$codexSet = @{}
foreach ($id in $all.Keys) {
  $p = $all[$id]
  $cmd = [string]$p.CommandLine
  if (($p.Name -match '^(?i)codex(-.*)?\.exe$' -or ($p.Name -ieq 'node.exe' -and $cmd -match '(?i)(^|[\s"\\/])codex(\.js|\.mjs|\.cjs|\.cmd)?([\s"]|$)')) -and $cmd -notmatch '(?i)\b(exec|app-server)\b') {
    $codexSet[$id] = $p
  }
}
$codexTop = @($codexSet.Keys | Where-Object { -not $codexSet.ContainsKey([int]$all[$_].ParentProcessId) } | Sort-Object)
if ($codexTop.Count -gt 0 -and (Test-Path -LiteralPath "$HOME\.codex\sessions")) {
  $rfiles = @(Get-ChildItem "$HOME\.codex\sessions\*\*\*\rollout-*.jsonl" | Sort-Object LastWriteTimeUtc -Descending | Select-Object -First 40)
  $userFiles = @()
  foreach ($rf in $rfiles) {
    $head = ReadPart $rf.FullName 8192 $false
    $firstLine = ($head -split "`r?`n", 2)[0]
    if ($firstLine -match '"thread_source":\s*"user"') {
      $userFiles += [PSCustomObject]@{ File = $rf; Open = (IsOpenWrite $rf.FullName); Used = $false; Sid = $rf.BaseName.Substring([Math]::Max(0, $rf.BaseName.Length - 36)) }
    }
  }
  $openUserFiles = @($userFiles | Where-Object { $_.Open })
  $matchedSids = @{}
  foreach ($cpid in $codexTop) {
    EmitWin $cpid
    $pick = $null
    if ($codexTop.Count -eq 1 -and $openUserFiles.Count -eq 1 -and -not $openUserFiles[0].Used) {
      $pick = $openUserFiles[0]
    }
    if ($pick) {
      $pick.Used = $true
      $matchedSids[$pick.Sid] = $true
      $ep = [int][DateTimeOffset]::new($pick.File.LastWriteTimeUtc).ToUnixTimeSeconds()
      "$S codex $cpid $ep $($pick.File.FullName)"
      ReadPart $pick.File.FullName 65536 $true
    } else {
      "$S codex $cpid 0 -"
    }
  }
  $idxPath = "$HOME\.codex\session_index.jsonl"
  if ($matchedSids.Count -gt 0 -and (Test-Path -LiteralPath $idxPath)) {
    "$S codex_index"
    ReadPart $idxPath 524288 $true
  }
}
$agySet = @{}
foreach ($id in $all.Keys) {
  $p = $all[$id]
  $cmd = [string]$p.CommandLine
  if (($p.Name -match '^(?i)(agy|agi|antigravity)\.exe$' -or ($p.Name -ieq 'node.exe' -and $cmd -match '(?i)(^|[\s"\\/])(agy|antigravity)(\.js|\.mjs|\.cjs|\.cmd)?([\s"]|$)')) -and $cmd -notmatch '(?i)(^|\s)(--hub|-p|--print|--prompt|server)(\s|=|$)') {
    $agySet[$id] = $p
  }
}
$agyTop = @($agySet.Keys | Where-Object { -not $agySet.ContainsKey([int]$all[$_].ParentProcessId) } | Sort-Object)
if ($agyTop.Count -gt 0) {
  $lockDirs = @("$HOME\.gemini\antigravity-cli\presence")
  if (Test-Path -LiteralPath "$HOME\.local\share\agy-profiles") {
    foreach ($pd in Get-ChildItem "$HOME\.local\share\agy-profiles" -Directory) {
      $ld = Join-Path $pd.FullName '.gemini\antigravity-cli\presence'
      if (Test-Path -LiteralPath $ld) { $lockDirs += $ld }
    }
  }
  $locks = @()
  $profileLivePids = @{}
  foreach ($ld in $lockDirs) {
    $agyRoot = Split-Path $ld -Parent
    $daemonDir = Join-Path $agyRoot 'daemon'
    $liveInRoot = @()
    if (Test-Path -LiteralPath $daemonDir) {
      foreach ($cf in Get-ChildItem "$daemonDir\cli_*.json") {
        try {
          $cj = Get-Content -LiteralPath $cf.FullName -Raw -Encoding UTF8 | ConvertFrom-Json
          $dpid = [int]$cj.pid
          $cur = $dpid
          for ($hop = 0; $hop -lt 8 -and $all.ContainsKey($cur); $hop++) {
            if ($agyTop -contains $cur) {
              if ($liveInRoot -notcontains $cur) { $liveInRoot += $cur }
              break
            }
            $cur = [int]$all[$cur].ParentProcessId
          }
        } catch {}
      }
    }
    $profileLivePids[$ld] = $liveInRoot
    if (Test-Path -LiteralPath $ld) {
      foreach ($lf in (Get-ChildItem "$ld\*.lock" | Sort-Object LastWriteTimeUtc -Descending)) {
        if ($lf.BaseName -match '^[0-9a-fA-F-]{36}$') {
          $locks += [PSCustomObject]@{ File = $lf; LockDir = $ld; Open = (IsOpenWrite $lf.FullName); Used = $false; Cid = $lf.BaseName }
        }
      }
    }
  }
  $openLocks = @($locks | Where-Object { $_.Open })
  $agyOut = @()
  foreach ($apid in $agyTop) {
    EmitWin $apid
    $pick = $null
    foreach ($lk in $openLocks) {
      if ($lk.Used) { continue }
      $ltxt = ''
      try { $ltxt = (ReadPart $lk.File.FullName 512 $false).Trim() } catch {}
      if ($ltxt -match "^\d+$" -and [int]$ltxt -eq [int]$apid) { $pick = $lk; break }
      if ($ltxt -match '"pid"\s*:\s*(\d+)' -and [int]$Matches[1] -eq [int]$apid) { $pick = $lk; break }
    }
    if (-not $pick) {
      foreach ($ld in $lockDirs) {
        $lpids = $profileLivePids[$ld]
        if ($lpids -and $lpids.Count -eq 1 -and [int]$lpids[0] -eq [int]$apid) {
          $dirOpen = @($openLocks | Where-Object { -not $_.Used -and $_.LockDir -eq $ld })
          if ($dirOpen.Count -eq 1) { $pick = $dirOpen[0]; break }
        }
      }
    }
    if (-not $pick -and $agyTop.Count -eq 1 -and $openLocks.Count -eq 1 -and -not $openLocks[0].Used) {
      $pick = $openLocks[0]
    }
    if ($pick) {
      $pick.Used = $true
      $sumDb = Join-Path (Split-Path (Split-Path $pick.File.FullName -Parent) -Parent) 'conversation_summaries.db'
      $title = ''
      $uvPy = Join-Path $(if ($env:UV_TOOL_DIR) { $env:UV_TOOL_DIR } else { "$env:APPDATA\uv\tools" }) 'agent-bus\Scripts\python.exe'
      $pyCmd = if (Test-Path -LiteralPath $uvPy) { $uvPy } else { 'python.exe' }
      if (Test-Path -LiteralPath $sumDb) {
        $title = (& $pyCmd -I -c "import pathlib,sqlite3,sys;p=pathlib.Path(sys.argv[1]).resolve();c=sqlite3.connect(f'{p.as_uri()}?mode=ro',uri=True,timeout=0.5);r=c.execute('SELECT title FROM conversation_summaries WHERE conversation_id=?',(sys.argv[2],)).fetchone();c.close();print((r[0] or '').strip() if r else '')" $sumDb $pick.Cid 2>$null | Select-Object -First 1)
      }
      $agyOut += @{ pid = [int]$apid; conversation = [string]$pick.Cid; title = [string]$title }
    } else {
      $agyOut += @{ pid = [int]$apid; conversation = ''; title = '' }
    }
  }
  if ($agyOut.Count -gt 0) {
    "$S agy"
    ConvertTo-Json -InputObject @($agyOut) -Compress
  }
}
"""
# The last model line of a transcript, from its last MB (Claude or Codex keeps the file open).
MODEL_PART = r"""foreach ($f in Get-ChildItem "$HOME\.claude\projects\*\SID.jsonl") {
  $t = ReadPart $f.FullName 1048576 $true
  $m = [regex]::Matches($t, '"model": *"[^"]*"')
  if ($m.Count) { "$S model SID"; $m[$m.Count - 1].Value }
}
"""
CODEX_MODEL_PART = r"""foreach ($f in Get-ChildItem "$HOME\.codex\sessions\*\*\*\rollout-*SID.jsonl") {
  $t = ReadPart $f.FullName 1048576 $true
  $m = [regex]::Matches($t, '"model": *"[^"]*"')
  if ($m.Count) { "$S model SID"; $m[$m.Count - 1].Value }
}
"""
# The agent-bus nodes, device_id, and bus.exe presence, read by the Python of the agent-bus install (uv tool).
BUS_PART = r"""$busDir = if ($env:AGENT_BUS_DIR) { $env:AGENT_BUS_DIR } else { "$HOME\.agent-bus" }
$uvTools = if ($env:UV_TOOL_DIR) { $env:UV_TOOL_DIR } else { "$env:APPDATA\uv\tools" }
$busExe = Join-Path $uvTools 'agent-bus\Scripts\bus.exe'
if ((Test-Path -LiteralPath $busExe) -or (Get-Command bus.exe -ErrorAction SilentlyContinue) -or (Get-Command bus -ErrorAction SilentlyContinue)) { "$S hasbus" }
$cfgPath = Join-Path $busDir 'config.json'
if (Test-Path -LiteralPath $cfgPath) {
  $bcfg = Get-Content -LiteralPath $cfgPath -Raw -Encoding UTF8 | ConvertFrom-Json
  if ($bcfg -and $bcfg.settings -and $bcfg.settings.device_id) {
    $bdev = ([string]$bcfg.settings.device_id).Trim()
    if ($bdev) { "$S bus_device $bdev" }
  }
}
$db = Join-Path $busDir 'bus.db'
if (Test-Path -LiteralPath $db) {
  $py = Join-Path $uvTools 'agent-bus\Scripts\python.exe'
  if (-not (Test-Path -LiteralPath $py)) { $py = 'python.exe' }
  "$S bus"
  @'
""" + remote.BUS_PY + r"""'@ | & $py -I - $db 2>$null
}
"""
WSL_PART = "\"$S wsl $(if (@(wsl.exe --list --running --quiet) -contains 'DISTRO') { 'running' } else { 'stopped' })\"\n"


def collect_script(wsl=None, models=(), *, include_bus: bool | None = None):
    """The read-only PowerShell script for one scan. models: as in remote.collect_script."""
    want_bus = bus.is_enabled() if include_bus is None else bool(include_bus)
    parts = [SCRIPT]
    for agent, sid, _ in models:
        if not states.UUID_RE.fullmatch(str(sid)):
            continue
        if agent == "claude":
            parts.append(MODEL_PART.replace("SID", sid))
        elif agent == "codex":
            parts.append(CODEX_MODEL_PART.replace("SID", sid))
    if want_bus:
        parts.append(BUS_PART)
    if wsl:
        parts.append(WSL_PART.replace("DISTRO", wsl))
    return "".join(parts) + '"$S end"\n' + END_LINE + "\n"


_TAIL_CWD_RE = re.compile(r'"cwd"\s*:\s*"((?:[^"\\]|\\.)+)"')
_TAIL_MODEL_RE = re.compile(r'"model"\s*:\s*"([^"]{1,80})"')


def _codex_tail_cwd(tail: str) -> str:
    for m in _TAIL_CWD_RE.finditer(tail or ""):
        try:
            raw = json.loads(f'"{m.group(1)}"')
        except ValueError:
            raw = m.group(1)
        if raw:
            return PureWindowsPath(raw).as_posix()
    return ""


def build_rows(parsed, linux, now, cpu=None, prev_rows=None, *, include_linux_rows=True):
    """key -> row, like remote.build_rows. parsed: the PowerShell scan; linux: the parsed scan of
    the WSL system or None; cpu: pid -> % CPU. A session in a tmux pane has that pane's key, any
    other one 'win-<pid>' / 'win-codex-<pid>' / 'win-agy-<pid>' and no pane."""
    rows = remote.build_rows(linux, now) if (linux and include_linux_rows) else {}
    panes = {remote.tmux_key(p["pid"], p["pane_id"]): p for p in linux["panes"]} if linux else {}
    wsl_host = linux["host"].split(".")[0] if linux else ""

    mine = []  # the keys of the Windows sessions: the bus on the PC does not know the ones in WSL
    bus_cwd_by_native = {
        (n.get("kind"), n.get("native_id")): PureWindowsPath(n["cwd"]).as_posix()
        for n in parsed.get("bus", ())
        if isinstance(n, dict) and isinstance(n.get("cwd"), str) and n["cwd"]
    }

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
        valid_sid = sid if isinstance(sid, str) and states.UUID_RE.fullmatch(sid) else None
        rows[key] = {"key": key, "pane": p.get("pane_id", ""), "tmux_session": p.get("session_name", ""),
                     "window": p.get("window_index", ""), "pane_index": p.get("pane_index", ""),
                     "window_name": p.get("window_name", ""), "name": title or name or Path(cwd or "?").name,
                     "agent": "claude",
                     "state": agents.CLAUDE_STATUS.get(info.get("status"))
                              or agents.title_state(p.get("pane_title", "")),
                     "detail": "", "cwd": cwd, "question": None, "resets_at": None,
                     "since": changed / 1000 if isinstance(changed, (int, float)) else now,
                     "agent_session": valid_sid, "session_pid": pid,
                     "pane_pid": p.get("pane_pid", ""), "tmux_pid": p.get("pid", ""),
                     "win_native": True,
                     "path": None, "screen_state": False, "quota": None, "status": None,
                     "cpu": (cpu or {}).get(pid), "mem_mb": round(win["kb"] / 1024),
                     "active": bool(p) and p["pane_active"] == "1" and p["window_active"] == "1"
                               and p["session_attached"] not in ("", "0")}
        mine.append(key)

    for c in parsed.get("codex", ()):
        pid = c.get("pid")
        win = parsed["win"].get(pid) if isinstance(pid, int) else None
        if not win:
            continue
        key = win["pane"] if win["pane"] in panes and win["pane"] not in rows else f"win-codex-{pid}"
        if key in rows:
            continue
        p = panes.get(key) or {}
        tail = c.get("tail") or ""
        turn = states.codex_last_turn(None, text=tail)
        seen = states.codex_seed_state(turn)
        if seen:
            state, detail, question = seen
        else:
            state, detail, question = (states.WORKING if now - c.get("mtime", 0.0) < 120 else states.IDLE), "", None
        screen_lines = (linux or {}).get("screens", {}).get(p.get("pane_id", "")) if p else None
        screen_state = False
        if p and state in (states.WORKING, states.IDLE):
            q_blk = remote.codex_blocker(p.get("pane_title", ""), screen_lines)
            if q_blk:
                state, detail, question, screen_state = states.WAITING, "approve", q_blk, True
        when = (turn or {}).get("completed_at") or (turn or {}).get("started_at") or c.get("mtime") or now
        sid = PureWindowsPath(c.get("path") or "").stem[-36:]
        valid_sid = sid if states.UUID_RE.fullmatch(sid) else None
        cwd = _codex_tail_cwd(tail) or bus_cwd_by_native.get(("codex", valid_sid), "") or p.get("pane_current_path", "")
        cname = parsed.get("codex_titles", {}).get(valid_sid) if valid_sid else ""
        title = agents.clean_name(p.get("pane_title", ""))
        if title.split(".")[0] == wsl_host:
            title = ""
        models_in_tail = _TAIL_MODEL_RE.findall(tail)
        if valid_sid and models_in_tail:
            parsed.setdefault("models", {})[valid_sid] = models_in_tail[-1]
        rows[key] = {"key": key, "pane": p.get("pane_id", ""), "tmux_session": p.get("session_name", ""),
                     "window": p.get("window_index", ""), "pane_index": p.get("pane_index", ""),
                     "window_name": p.get("window_name", ""),
                     "name": cname or title or Path(cwd or "codex").name,
                     "agent": "codex", "state": state, "detail": detail, "cwd": cwd,
                     "question": question if state == states.WAITING else None,
                     "resets_at": states.codex_resets_at(None, text=tail) if detail == "usage limit" else None,
                     "since": float(when) if isinstance(when, (int, float)) else now,
                     "agent_session": valid_sid, "session_pid": pid,
                     "pane_pid": p.get("pane_pid", ""), "tmux_pid": p.get("pid", ""),
                     "win_native": True, "path": c.get("path"),
                     "blocked": bool(p and remote.codex_blocker(p.get("pane_title", ""), screen_lines)),
                     "screen_read": bool(screen_lines),
                     "screen_state": screen_state,
                     "quota": quota.codex_quota(tail, c.get("mtime") or None),
                     "status": quota.codex_status(tail, c.get("mtime") or None),
                     "cpu": (cpu or {}).get(pid), "mem_mb": round(win["kb"] / 1024),
                     "active": bool(p) and p["pane_active"] == "1" and p["window_active"] == "1"
                               and p["session_attached"] not in ("", "0")}
        mine.append(key)

    for a in parsed.get("agy", ()):
        pid = a.get("pid")
        win = parsed["win"].get(pid) if isinstance(pid, int) else None
        if not win:
            continue
        key = win["pane"] if win["pane"] in panes and win["pane"] not in rows else f"win-agy-{pid}"
        if key in rows:
            continue
        p = panes.get(key) or {}
        conv = a.get("conversation")
        valid_sid = conv if isinstance(conv, str) and states.UUID_RE.fullmatch(conv) else None
        raw_cwd = a.get("cwd") or ""
        cwd = (PureWindowsPath(raw_cwd).as_posix() if raw_cwd else "") or bus_cwd_by_native.get(("agy", valid_sid), "") or p.get("pane_current_path", "")
        screen_lines = (linux or {}).get("screens", {}).get(p.get("pane_id", "")) if p else None
        seen_scr = remote.agy_screen_state(screen_lines) if p else None
        state, detail, question = seen_scr if seen_scr else (states.IDLE, "", None)
        title = agents.clean_name(p.get("pane_title", ""))
        if title.split(".")[0] == wsl_host or title in remote.AGY_TITLES:
            title = ""
        prev = (prev_rows or {}).get(key) if isinstance(prev_rows, dict) else None
        agy_since = now
        if not seen_scr and isinstance(prev, dict) and isinstance(prev.get("since"), (int, float)):
            if (prev.get("agent"), prev.get("agent_session"), prev.get("state")) == ("agy", valid_sid, state):
                agy_since = float(prev["since"])
        rows[key] = {"key": key, "pane": p.get("pane_id", ""), "tmux_session": p.get("session_name", ""),
                     "window": p.get("window_index", ""), "pane_index": p.get("pane_index", ""),
                     "window_name": p.get("window_name", ""),
                     "name": (a.get("title") or "") or title or Path(cwd or "agy").name,
                     "agent": "agy", "state": state, "detail": detail, "cwd": cwd,
                     "question": question if state == states.WAITING else None,
                     "resets_at": None, "since": agy_since,
                     "agent_session": valid_sid, "session_pid": pid,
                     "pane_pid": p.get("pane_pid", ""), "tmux_pid": p.get("pid", ""),
                     "win_native": True, "path": None,
                     "blocked": False, "screen_read": bool(screen_lines),
                     "screen_state": bool(seen_scr),
                     "synthetic_since": not bool(seen_scr),
                     "quota": None, "status": None,
                     "cpu": (cpu or {}).get(pid), "mem_mb": round(win["kb"] / 1024),
                     "active": bool(p) and p["pane_active"] == "1" and p["window_active"] == "1"
                               and p["session_attached"] not in ("", "0")}
        mine.append(key)

    if bus.is_enabled():
        for key, info in bus.match_rows(mine, rows, parsed["bus"], slot_for=lambda key: None).items():
            rows[key]["bus"] = {**info, "scope": "windows"}  # WSL can have its own bus with the same names
    return rows


class WindowsHost(remote.Host):
    can_act = True

    def __init__(self, cfg, log=None, default_terminal="auto", default_trust=False,
                 default_idle_interval=None, default_trusted_tags=None, default_permissions=None):
        self.wsl = cfg.get("wsl")
        raw_wsl_agents = cfg.get("wsl_agents", True)
        if not isinstance(raw_wsl_agents, bool):
            raise TypeError('"wsl_agents" must be a boolean')
        self.wsl_agents = raw_wsl_agents
        super().__init__({"interval_s": INTERVAL_S, **cfg}, log=log, default_terminal=default_terminal,
                         default_trust=default_trust, default_idle_interval=default_idle_interval,
                         default_trusted_tags=default_trusted_tags, default_permissions=default_permissions)
        self.wsl_running = False
        self.wsl_bus_device = None
        self.linux, self.linux_ts = None, 0.0  # the last good scan in WSL
        self.wsl_tmux_ts = 0.0  # timestamp when the WSL pane scan actually started
        self.cpu_ms = {}  # pid -> (time, CPU ms used so far) of the last scan

    def default_attach(self):
        if not self.wsl or Path(self.user_connect[0]).name != "ssh":
            return None
        inner = (
            f'wsl.exe -d {self.wsl} -- sh -c '
            '"tmux attach -t {pane} \\; select-window -t {pane} \\; select-pane -t {pane}"'
        )
        return shlex.join(self.user_connect[:-1] + ["-t", self.user_connect[-1]]) + " " + shlex.quote(inner)

    def script(self):
        ps = collect_script(self.wsl)
        if not self.wsl:
            return ps
        wsl_sh = remote.collect_script() if self.wsl_agents else remote.panes_only_script()
        return ps + f"\n# --- WSL ({self.wsl}, wsl_agents={str(self.wsl_agents).lower()}) ---\n" + wsl_sh

    def _pipe(self, command, script, timeout):
        """(exit code, output) of a command on the PC with the script on its stdin; code None on a timeout."""
        if self._stopped or self.stopped.is_set():
            return None, "host stopped"
        if subprocess.run is not _ORIG_SUBPROCESS_RUN:
            try:
                r = subprocess.run(self.connect + [command], input=script.encode(), capture_output=True,
                                   timeout=timeout, start_new_session=True)
            except subprocess.TimeoutExpired:
                if self.owns_mux:
                    self.close_mux(unlink_on_fail=True)
                return None, ""
            except OSError as e:
                return None, str(e)
            return r.returncode, r.stdout.decode("utf-8", "replace") + (
                "" if r.returncode == 0 else "\n" + r.stderr.decode("utf-8", "replace")[-300:])
        return self._exec_remote([command], input_bytes=script.encode(), timeout=timeout)

    def run(self, script, timeout=20.0, *, _wsl_verified=False):
        """A shell script in the WSL system, only while that runs (see the top of this file).
        Frames stdin with END_LINE so dropped Win32-OpenSSH stdin EOF never hangs `wsl.exe -- sh`."""
        if self._stopped or self.stopped.is_set():
            return None, "host stopped"
        if not self.wsl or (not _wsl_verified and not self.wsl_running):
            return None, "WSL does not run"
        framed = (script if script.endswith("\n") else script + "\n") + END_LINE + "\n"
        return self._pipe(wsl_command(self.wsl), framed, timeout)

    def run_windows_bus_python(self, code: str, payload: dict, timeout: float = 30.0) -> tuple[int | None, str]:
        """Execute `code` with JSON `payload` on stdin inside Windows `agent-bus` Python (`END_LINE` framed).

        Passes both `code` and JSON `payload` as pure ASCII base64 argv tokens so Windows PowerShell 5.1
        native argument quoting never strips embedded `"` characters or corrupts UTF-8 stdin bytes.
        """
        code_b64 = base64.b64encode(code.encode("utf-8")).decode("ascii")
        inp_b64 = base64.b64encode(json.dumps(payload).encode("utf-8")).decode("ascii")
        bootstrap = (
            "import base64,io,sys;"
            "sys.stdin=io.StringIO(base64.b64decode(sys.argv[2]).decode('utf-8'));"
            "exec(compile(base64.b64decode(sys.argv[1]).decode('utf-8'),'<agent-hover>','exec'))"
        )
        ps = "\n".join([
            "$ErrorActionPreference = 'Stop'",
            "[Console]::OutputEncoding = New-Object Text.UTF8Encoding $false",
            "$uvTools = if ($env:UV_TOOL_DIR) { $env:UV_TOOL_DIR } else { \"$env:APPDATA\\uv\\tools\" }",
            "$busExe = Join-Path $uvTools 'agent-bus\\Scripts\\bus.exe'",
            "if (-not (Test-Path -LiteralPath $busExe) -and -not (Get-Command bus.exe -ErrorAction SilentlyContinue) -and -not (Get-Command bus -ErrorAction SilentlyContinue)) {",
            "  [Console]::Out.WriteLine('agent-bus is not installed on this host'); exit 127",
            "}",
            "$py = Join-Path $uvTools 'agent-bus\\Scripts\\python.exe'",
            "if (-not (Test-Path -LiteralPath $py)) { $py = 'python.exe' }",
            f"$codeB64 = '{code_b64}'",
            f"$inpB64 = '{inp_b64}'",
            f"& $py -I -c \"{bootstrap}\" $codeB64 $inpB64",
            "exit $LASTEXITCODE",
            END_LINE,
            "",
        ])
        return self._pipe(POWERSHELL, ps, timeout)

    def change_windows_bus(self, code: str, payload: dict) -> tuple[int | None, str]:
        """Trust-guarded mutation against Windows `agent-bus`."""
        if not self.check_trust():
            return None, f"{self.name} is not a trusted device"
        self.touch()
        return self.run_windows_bus_python(code, payload, timeout=trusted.BUS_TIMEOUT_S)

    def device_of(self, scope: str | None = None) -> tuple[str, bool]:
        """Return `(device_id, cross_device)` for Windows (`scope='windows'`) or WSL (`scope='wsl'`) `agent-bus`.

        Never falls back to the Windows `bus.db` identity when querying WSL (`scope == 'wsl'` or default
        on a WSL-configured host): Windows and WSL have separate `bus.db` stores.
        """
        want_wsl = scope == "wsl" or (scope != "windows" and bool(self.wsl) and self.wsl_agents)
        if want_wsl:
            if not (self.wsl and self.wsl_running):
                return "local", False
            code, out = self.run(trusted.FIND_BUS + "bus remote status", timeout=trusted.BUS_TIMEOUT_S)
            if code == 0:
                try:
                    data = json.loads(out)
                    return str(data.get("device_id") or "local"), data.get("cross_device") is True
                except (ValueError, AttributeError):
                    pass
            return "local", False
        ps = "\n".join([
            "$ErrorActionPreference = 'SilentlyContinue'",
            "$busDir = if ($env:AGENT_BUS_DIR) { $env:AGENT_BUS_DIR } else { \"$HOME\\.agent-bus\" }",
            "$cfgPath = Join-Path $busDir 'config.json'",
            "if (Test-Path -LiteralPath $cfgPath) { Get-Content -LiteralPath $cfgPath -Raw -Encoding UTF8 }",
            END_LINE,
            "",
        ])
        code, out = self._pipe(POWERSHELL, ps, trusted.BUS_TIMEOUT_S)
        if code == 0 and out.strip():
            try:
                cfg = json.loads(out)
                settings = cfg.get("settings") if isinstance(cfg, dict) else {}
                if isinstance(settings, dict):
                    raw_dev = settings.get("device_id")
                    dev = raw_dev.strip() if isinstance(raw_dev, str) and raw_dev.strip() else "local"
                    return dev, settings.get("cross_device") is True
            except (ValueError, AttributeError):
                pass
        return "local", False

    def collect(self, models, screens, now, *, require_fresh_wsl=False, update_caches=True, include_nodes=False):
        bus_on = bus.is_enabled()
        t0_mono = time.monotonic()
        code, out = self._pipe(POWERSHELL, collect_script(self.wsl, models, include_bus=bus_on), 30.0)
        parsed = remote.parse_output(out) if code == 0 else None
        if not parsed or not parsed["complete"]:
            return (None, [], {}, code, out) if include_nodes else (None, {}, code, out)
        found = dict(parsed["models"])
        wsl_is_running = parsed["wsl"] == "running"
        if update_caches:
            self.wsl_running = wsl_is_running
        fresh_linux = None
        wsl_fresh = False
        wsl_code, wsl_text = 0, ""
        if wsl_is_running:
            wsl_query_ts = float(now) + (time.monotonic() - t0_mono)
            wsl_script = (
                remote.collect_script(models, screens, include_bus=bus_on)
                if self.wsl_agents else remote.panes_only_script(screens)
            )
            wsl_code, wsl_text = self.run(wsl_script, _wsl_verified=True)
            linux = remote.parse_output(wsl_text) if wsl_code == 0 else None
            if linux and linux["complete"]:
                fresh_linux = linux
                if update_caches:
                    self.linux, self.linux_ts, self.wsl_tmux_ts = linux, now, wsl_query_ts
                if self.wsl_agents:
                    found = {**found, **linux["models"]}
                wsl_fresh = True
            elif require_fresh_wsl:
                return (None, [], {}, wsl_code, wsl_text) if include_nodes else (None, {}, wsl_code, wsl_text)
        if update_caches and (not wsl_is_running or now - self.linux_ts > LINUX_KEEP_S):
            self.linux = None
            self.wsl_tmux_ts = 0.0
        if require_fresh_wsl:
            active_linux = fresh_linux if wsl_fresh else None
        elif update_caches:
            active_linux = self.linux
        else:
            active_linux = fresh_linux if wsl_fresh else (
                self.linux if (wsl_is_running and now - self.linux_ts <= LINUX_KEEP_S) else None
            )
        with self.lock:
            prev_cpu_ms = dict(self.cpu_ms)
            prev_rows = dict(self.rows)
        cpu, used = {}, {}
        for pid, w in parsed["win"].items():
            used[pid] = (now, w["ms"])
            ts, ms = prev_cpu_ms.get(pid, (now, w["ms"]))
            if now > ts:  # max: a child process that ended takes its time with it
                cpu[pid] = round(max(0.0, w["ms"] - ms) / (now - ts) / 10, 1)
        if update_caches:
            with self.lock:
                self.cpu_ms = used
        rows = build_rows(parsed, active_linux, now, cpu, prev_rows=prev_rows, include_linux_rows=self.wsl_agents)
        found = {**parsed.get("models", {}), **found}
        win_nodes = [{**n, "scope": "windows"} for n in parsed["bus"]] if bus_on else []
        linux_nodes = (
            [{**n, "scope": "wsl"} for n in ((active_linux or {}).get("bus") or [])]
            if (bus_on and self.wsl_agents) else []
        )
        combined_nodes = win_nodes + linux_nodes
        if update_caches:
            with self.lock:
                self._set_tmux_topology_locked(active_linux, self.wsl_tmux_ts)
                if bus_on:
                    self.has_bus = bool(
                        parsed["has_bus"]
                        or (self.wsl_agents and active_linux and active_linux.get("has_bus"))
                        or combined_nodes
                    )
                    if parsed.get("bus_device"):
                        self.bus_device = parsed["bus_device"]
                    self.wsl_bus_device = ((active_linux or {}).get("bus_device") or None) if self.wsl_agents else None
                    self.nodes = combined_nodes
                else:
                    self.has_bus = False
                    self.nodes = []
        return (rows, combined_nodes, found, 0, out) if include_nodes else (rows, found, 0, out)

    def look(self, screens=(), *, require_fresh_wsl=True):
        """Fresh look across native Windows sessions/bus and WSL tmux sessions/bus.
        Returns a single self-consistent `(rows, nodes)` snapshot directly from `collect()` without
        racing concurrent background `scan()` updates to `self.nodes` or `self.linux`."""
        self.touch()
        now = time.time()
        try:
            snap = self.collect(
                (), screens, now,
                require_fresh_wsl=require_fresh_wsl,
                update_caches=False,
                include_nodes=True,
            )
            rows, nodes, _, code, _ = snap
        except TypeError:
            # Compatibility if a unit test monkeypatched `h.collect` with the older 4-tuple signature.
            rows, _, code, _ = self.collect((), screens, now, require_fresh_wsl=require_fresh_wsl)
            with self.lock:
                nodes = list(self.nodes)
        if rows is None or code != 0:
            return None
        with self.lock:
            old_rows = dict(self.rows)
        for key, r in rows.items():
            old = old_rows.get(key)
            if r.get("screen_state"):
                same = (old and old.get("screen_state") and old["state"] == r["state"]
                        and old.get("agent_session") == r.get("agent_session")
                        and old.get("question") == r.get("question"))
                r["since"] = old["since"] if same else now
            elif old and r.get("synthetic_since"):
                if (old.get("agent"), old.get("agent_session"), old.get("state")) == (
                    r.get("agent"), r.get("agent_session"), r.get("state")
                ):
                    r["since"] = old["since"]
        return rows, nodes

    def peek(self, pane):
        return super().peek(pane) if pane else [NO_PANE]


def valid_wsl(value):
    return value is None or (isinstance(value, str) and remote.NAME_RE.fullmatch(value) is not None)
