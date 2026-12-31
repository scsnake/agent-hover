# agent-hover

[繁體中文說明](README.zh-TW.md)

Keep only a few AI coding agent tabs visible in **iTerm2**. The other agent tabs hide and keep running, and they come back when they need you. A small floating panel shows all agents at a glance. For Claude Code, Codex and the Antigravity CLI (`agy`) on macOS.

![Top: the panel with all agent tabs, a red flame on a busy agent that is not working, old tabs folded into one line, and that agent's CPU and memory on the left. Bottom: search with a Closed section](docs/panel.png)

- **Keep the tab bar short.** The tool keeps at most N agent tabs visible. It hides the others as iTerm2 **buried sessions**. They keep running.
- **Get the tab back when it matters.** When an agent waits for you or finishes, its tab comes back to its old place, but never while you type.
- **See every agent at a glance.** A small pill in the top-right corner shows the most recently active agent. Hover it to see all agent tabs: working, waiting for you, done, idle. A click brings that tab and iTerm2 to the front.

> **Status: v0.2.0.** Used daily on macOS with iTerm2 (local tabs plus optional **Herdr `0.9.5` TUI** workspaces inside iTerm2 for local and remote Linux/WSL/Windows hosts, and optional `agent-bus` integration). Tested on macOS 15.8, iTerm2 3.7.3, Herdr 0.9.5, Claude Code 2.1, Codex CLI, and `agy`. The floating panel and tab manager run on macOS with iTerm2.

## Features

| Feature | How |
|---|---|
| Agent status | Claude Code, Codex and Antigravity CLI (`agy`) hooks write each tab's state: **working**, **waiting** (permission, question, plan), **done**, **idle** |
| N active tabs | A daemon buries idle and long-working tabs, and unburies a tab when its agent waits or is done. It never changes tab titles |
| Floating panel | Hover the pill to see all agent tabs, in the order of the iTerm2 tab bars (window by window), so the list matches your memory of the tabs. A hidden tab is listed at the place it comes back to. Remote rows come last. Click a row to raise that tab |
| Question preview | A waiting agent has an orange `?`. Hover its row to see the question: the command to approve, the choices, or the plan |
| Peek | Hover any other row to see the last lines of that tab's screen, without switching to it |
| CPU and memory | Hover the agent mark at the right end of a row: the frame shows the agent, model, CPU and memory (instead of the screen) of the agent and the commands it runs. A red flame marks an agent that is not working but uses much CPU (stuck, or a command still running) |
| Quota | The same frame shows, one line each in the style of the [coralline](https://github.com/Nanako0129/coralline) status line: the model, the effort, the context window use (gauge, %, tokens in and out), and the usage limits 5h and 7d (gauge, %, time to reset and reset time), with "as of ..." when the data is older than 10 min. No request is sent: Codex writes its limits to its session file after each turn; Claude Code and agy send them to their status-line command, so the install puts a small wrapper (`quota_tee.py`) in front of that command. It saves the limits and runs the same command. With no status line set, Claude and agy show no quota (Claude: unless the coralline status line keeps its limit store). More than one account of Claude or agy (for example another `CLAUDE_CONFIG_DIR` or `HOME`): set `AGENT_HOVER_ACCOUNT=<label>` for each extra account, and `AGENT_HOVER_HOME=~/.agent-hover` when `HOME` changes. Each row then shows its own account's limits |
| Subagents | While a Claude Code, Codex or agy session has subagents running, its tab counts as **working**, also after the main agent ended its turn, so the tab does not hide. The row shows "2 subagents", and the frame on the agent mark shows how many run and how many are done, with the type, task and run time of up to 3 running subagents. The frame stays open when you move the cursor to it within 0.4 s. Hover a subagent line to open a second frame with that subagent's model, last tool and last message (agy: the model only). Hover the ⑂ line, or stay on the agent mark for 1.5 s, to see all running subagents and the last 3 that ended. This reads only the files the agents write. For Codex it reads what its SubagentStart and SubagentStop hooks saved in `~/.agent-hover/subagents/`. For agy it reads the `subagents` list of agy's status-line input, which `quota_tee.py` saves; it needs agy 1.5.x and the status-line wrapper. Local tabs only |
| "New" dot | A blue dot marks a done tab that you have not looked at yet |
| Pin | Hover a row and click the pin icon at its end (or right-click → **Pin**). A pinned tab is never hidden. It keeps its place in the list. Pins stay after an iTerm2 crash or upgrade restore |
| Hide now | Hover a row and click the eye-slash icon (or right-click → **Hide now**). The tab is hidden at once, also the tab you use. It comes back when its state changes (it waits for you, or ends its turn), or when you click its row. Hiding a pinned tab unpins it. After an iTerm2 restore, a hidden tab is hidden again. Not in dry run |
| Close idle tabs | Hover any local done, idle, or ended row and click the **×** icon (or right-click → **Close tab…**) to close that tab after a confirmation dialog (Return cancels). Click the **×** icon beside the magnifier (or right-click the pill → **Close idle tabs…**) to pick multiple local done/idle tabs to close at once; pinned and focused tabs start unchecked, and any tab that starts working meanwhile stays open |
| Search | Click the magnifier. Filter by tab name and agent folder, and optionally by chat text. Agents closed in the last 7 days show under **Closed**; a click opens a new tab in that folder with the resume command typed (press Enter to run it) |
| Reopen after a restart | After a reboot, a logout or an iTerm2 quit, the agents stop. The daemon saves the open Claude Code, Codex and agy sessions, so at its next start the pill shows **↻ N** and the list starts with **Reopen N agents**. A click lists them, each with a checkbox. **Reopen** opens a tab per session in its folder and runs its resume command (with its options). The tabs of one old window go to one window, and a plain shell tab that iTerm2 restored in the same folder is used first (never the tab you use). Pins and hides come back. Sessions that ended in the last 60 s before the restart count as open. **Discard** forgets the list (the sessions stay in the search). The **×** at the end of the line only hides it: `./run.sh reopen` still lists the sessions, for 3 days. If `agent-bus` is installed, `bus recover --apply` runs after reopen (older `agent-bus` without daemon discovery, or `daemon.reopen_agy_bus_capture: true`, also passes `-i` to capture the wake token) |
| Edge bar | Drag the pill against the right edge of the screen, push a little past it and hold for a moment (a blue border appears), then release. It becomes a thin bar in the color of the most urgent state. Hover it to see the panel; drag it away from the edge to undock |
| Model | Hover a row to see the agent and its model (also a custom provider, for example Codex with a local model) |
| Safe typing | An automatic unbury waits until you stop typing for 3 s, so your keys never go to the wrong agent |
| Remote hosts | Agents in tmux panes or [Herdr](https://herdr.dev) (`0.9.5` TUI) workspaces on other machines (Linux, WSL, or Windows over SSH) show in the same panel, with a server mark. Read-only, except on a [trusted device](#trusted-devices). See [Remote hosts](#remote-hosts-tmux-over-ssh) |
| Local & remote Herdr (`0.9.5` TUI in iTerm2, optional) | Recommended setup: run one iTerm2 tab for local `herdr` and one iTerm2 tab per remote host (`hd-ssh <host>` or `herdr --remote <host>`). `agent-hover` talks directly to Herdr's Unix socket (`session.snapshot` and `events.subscribe`), hides duplicate host `herdr` client tabs, maps `completion_seq` to the blue "New" dot, and on click focuses the Herdr pane while reusing the matching iTerm2 `hd-ssh` / `herdr client` tab (never typing into a reconnect-sleeping wrapper). Disable with `"herdr": false` in `config.json`. (`herdr-app` / `herdr-core` `hc` uses a separate server and is not targeted.) |
| Agent teams (`agent-bus`, optional) | Optional integration with [agent-bus](https://github.com/scsnake/agent-bus) (enabled by default; disable with `"bus": false` or `{"enabled": false, "herdr_metadata": false}` in `config.json`). When `~/.agent-bus/bus.db` is present (read-only; ignored when absent), teamed tabs are grouped in a thin frame with the lead at the top and tree connectors (`├─` / `└─`) for workers, kept out of the stale fold while any teammate is active, mirrored onto local Herdr pane metadata (`pane.report_metadata`), and matched on remote tmux and Herdr hosts too. Custom team names appear on team hover, right-clicking local rows adds team actions (make lead, join team, rename, name team, move worker, switch role, end group, remove), dragging a local row to another row joins that row's team, and optional [cross-device](https://github.com/scsnake/agent-bus/blob/main/CROSS_DEVICE.md) remote sessions appear in a read-only **Remote** section. For `agent-bus` setup and details, see [agent-bus](https://github.com/scsnake/agent-bus) |
| Settings | `~/.agent-hover/config.json`: font size, panel width, N, idle time |

## Requirements

- macOS (tested on 15.8) and **iTerm2 3.7 or later**, with its Python API on (**Settings → General → Magic → Enable Python API**).
- [uv](https://docs.astral.sh/uv/) (Python package manager).
- Xcode Command Line Tools (`xcode-select --install`). The panel is one Swift file, and `./run.sh panel` compiles it on your Mac the first time. So there is no unsigned app to download.
- Claude Code and/or Codex CLI.

`./run.sh doctor` checks all of this and prints a fix for each problem.

## Install

1. Get the code:
   ```sh
   git clone https://github.com/scsnake/agent-hover.git
   cd agent-hover
   ```
2. See what the install would change. This writes nothing:
   ```sh
   ./install.sh
   ```
3. Add the hooks and the status-line wrapper. This first backs up `~/.claude/settings.json`, `~/.codex/config.toml` and (if agy is installed) `~/.gemini/config/hooks.json` and `~/.gemini/antigravity-cli/settings.json`:
   ```sh
   ./install.sh --apply
   ```
4. Codex only: start `codex`, type `/hooks`, and trust the new hooks. Codex skips hooks that are not trusted. After an update that adds a Codex hook (for example SubagentStart and SubagentStop), run step 3 again and trust the new hooks.
5. Start the daemon in **dry run** first. It only logs what it would do:
   ```sh
   ./run.sh start
   ./run.sh log
   ```
6. When the decisions look right, start the daemon for real, together with the panel:
   ```sh
   ./run.sh stop
   ./run.sh            # same as ./run.sh up
   ```
7. Optional: start both at login, and whenever iTerm2 runs:
   ```sh
   ./run.sh autostart on
   ```
   macOS may ask once to let it control iTerm2. Allow it. `./run.sh autostart off` removes it.

Start the daemon from a plain shell tab, not from inside an agent session.

## Use

| Action | Result |
|---|---|
| Hover the pill | The list opens |
| Move the mouse away | The list closes after 0.4 s |
| Click a row, or the pill | That tab comes back (if buried), is selected, and iTerm2 comes to the front |
| Hover a waiting row | A frame beside the list shows the agent's question |
| Hover any other row | After 0.35 s, a frame shows the last lines of that tab's screen (Peek) |
| Hover a row | Pin icon: **Pin** / **Unpin**. Eye-slash icon: **Hide now** (local visible tabs) |
| Right-click a row | **Pin** / **Unpin**, **Hide now** |
| Click the magnifier | Search mode: type to filter. Turn on **chat** to search the chat text. **Enter** raises the first tab; **Esc** ends the search |
| Drag a local row, or a row of a [trusted device](#trusted-devices), to another row (`agent-bus`) | That session joins the other row's team as a worker. If the other session has no team, it becomes the lead first. A label at the cursor shows the result before you release. Release outside a target to cancel. A dialog asks first when the dragged session is itself a lead, because its own team ends |
| Drag the pill | Move the panel. Drop it at the right screen edge to get the edge bar |

The panel shows only on the first desktop Space. It is hidden on other Spaces and on full-screen apps.

The same search works in a terminal: `./run.sh search [--chat] [--closed] WORD`.

## Rules: when a tab is hidden or comes back

The daemon checks once per second.

- **Comes back:** the agent **waits** for you, or is **done** and you did not look at it yet (in the first 20 min after it is done). Also when its agent ends.
- **Hidden:** a **done** (seen) or **idle** tab after 20 min. A **working** tab is hidden only by the N limit below (set `daemon.working_park_s` to also hide it that many seconds after you leave it). Time the Mac sleeps (lid closed) does not count as idle time, here and for the fold of stale tabs (`panel.fold_idle_h`, `panel.fold_waiting_h`). The "ago" times in the list are clock times.
- **Too many tabs:** when more than N (5) agent tabs are visible, the tab with the oldest activity goes first, in any state. Activity is the later of "you left the tab" and "its state changed". So when you switch between two tabs, an older tab goes, not one of the two. A tab with activity in the last 5 min never goes for this limit: when you use more than N tabs at a time, all of them stay, and only older tabs go. A done tab that you did not look at keeps its place for 20 min. After that, it can go too, and it does not come back by itself. The list still marks it as new. Tabs with no agent do not count.
- **Never hidden:** the tab you use, the selected tab of each window, waiting tabs, pinned tabs, the last tab of a window, tabs with split panes. **Hide now** overrides the first two.
- **No surprises while you type:** an automatic unbury waits until no key was pressed for 3 s. Afterwards, the window you typed in gets the keyboard back.

Agent tabs that started before the install are found by their job name (`claude`, `codex`) within 5 s, also hidden (buried) tabs. After a reopen, a session goes back to its own old tab (iTerm2 keeps the tab ID after a logout) when that tab is a plain shell.

Other tabs (shells, SSH, other programs) are never touched.

## Settings

Copy `config.example.json` to `~/.agent-hover/config.json` and change what you need:

```json
{
  "terminal": "iterm2",
  "herdr":  {"enabled": true},
  "bus":    {"enabled": true, "herdr_metadata": true},
  "panel":  {"font_size": 12, "list_width": 440, "hover_ms": 120,
             "hotkey": "ctrl+opt+space", "fold_idle_h": 12, "fold_waiting_h": 24, "closed_days": 7,
             "dock_px": 4, "dock_delay_ms": 500, "magnet_px": 24},
  "daemon": {"n_active": 5, "cap_grace_min": 5, "idle_min": 20, "working_park_s": 0,
             "cpu_hot_pct": 50, "cpu_hot_min": 2, "notify_limit_reset": true, "reopen": true},
  "agents": {"extra": []},
  "remote": {"terminal": "auto", "trusted": false, "hosts": []},
  "update_check": false
}
```

- `panel` changes apply within 1 s. `daemon` changes apply after `./run.sh stop` and `./run.sh start --apply`.
- A command-line flag overrides the file, for example `./run.sh start --apply --n 8`.
- `panel.hover_ms`: the cursor must rest on the pill or bar this long (in ms) before the list opens, so a cursor that only passes over it does not open it. Default 120. `0` opens at once.
- `panel.hotkey`: opens the list in search mode from any app, also on another desktop Space. Press it again to close. Modifiers: `ctrl`, `opt`, `cmd`, `shift`; keys: letters, digits, `space`, `return`, `tab`, `f1`–`f12` and some punctuation. `"off"` turns it off. If it does not work, another app likely uses the same keys (for example Alfred or Raycast on `opt+space`).
- `panel.fold_idle_h`: tabs that are done or idle for more than this many hours fold into one line at the end of the list. Rest the cursor on the line, or click it, to show them. A click in the first 0.5 s after the hover opened them is ignored, so a hover and a click do not open and close them at once. Folded tabs do not count in the pill. Pinned tabs, new (unseen) tabs and search results never fold. `0` turns it off.
- `panel.fold_waiting_h`: a question left unanswered for more than this many hours also folds (an abandoned session), and no longer colors the edge bar or counts in the pill. Default 24. `0`: waiting tabs never fold.
- Close the folded tabs: hover the fold line and click the close icon at its end (or right-click it → **Close all stale tabs…**). A dialog lists the tabs first; Return cancels. The agents in those tabs stop. Claude Code and Codex sessions can be resumed later from the search. Hidden tabs close where they are, without showing. A tab whose agent started work again after the list was shown is not closed. Remote rows are not closed.
- `panel.closed_days`: the search also lists agents closed in the last N days (only real sessions, not `claude -p` or `codex exec` runs). Click one: a new tab runs `cd <folder>` and types `claude --resume <id>` (or `codex resume <id>`) without Enter. The command repeats the options the session started with (for example `--model`, `--effort`, `--permission-mode`, `--dangerously-skip-permissions`, Codex `-m`, `-s`, `-c`). It drops the prompt, `--continue`/`--resume`, the session ID, `--name` and `--worktree`. If you changed the model inside the session (`/model`), the `--model` (Codex `-m`) value is the model the session used last, from its transcript. For Codex, a `-c model_reasoning_effort=...` value is also the effort of its last turn. The reopen after a restart uses the same command, but runs it. The daemon saves each command line in `~/.agent-hover/commands.json` (kept 60 days). Sessions that ended before the daemon saw them get the plain command. `0` turns it off.
- `panel.dock_px`, `panel.dock_delay_ms`: how sticky the screen edge is. A dragged panel docks only when you push it at least `dock_px` past the right edge and hold for `dock_delay_ms` (the blue border then shows). A small pull back undocks it.
- `panel.magnet_px`: a dragged panel within this distance of a screen edge snaps flush to it (also right after you pull it out of the bar). Hold ⌥ (Option) while you drag for no snap. `0` turns it off.
- `daemon.cap_grace_min`: a tab with activity in the last N minutes is not hidden by the `n_active` limit. So more than `n_active` tabs can be visible while you use them all. Default `5`. `0` makes `n_active` a hard limit.
- `daemon.working_park_s`: hide a working tab this many seconds after you leave it. Default `0`: a working tab is hidden only when more than `n_active` agent tabs are visible.
- `daemon.cpu_hot_pct`, `daemon.cpu_hot_min`: the red flame shows when an agent that is not working uses at least this % CPU for this many minutes. `cpu_hot_pct: 0` turns it off.
- `daemon.notify_limit_reset`: when a Codex tab waits on a usage limit, hover its agent mark to see when the limit resets. At the reset time, a macOS notification says the agent can continue (Codex does not go on by itself), and the agent mark blinks the first time you open the list after it (for 30 s, or until you click the panel). `false` turns the notification off. The first notification may ask you to allow notifications for Script Editor.
- `daemon.reopen`: `false` turns off the reopen offer after a restart. The daemon still saves the open sessions in `~/.agent-hover/sessions.json` (the offer is in `reopen.json`, kept 3 days).
- `update_check`: `true` checks once a day for a newer version. The pill then shows **↑ update**, and `./run.sh doctor` says so. Run `./run.sh update` to get it. Off by default.
- Logs in `~/.agent-hover/log/` move to `<name>.1` at 5 MB; one old file is kept.
- `agents.extra`: more job names to find (for example `qwen`). Such an agent also needs hooks that call `agent_hover/hook.py <name>` with Claude-style events.
- `herdr`: `{"enabled": true}` (or `false` to disable local Herdr socket discovery).
- `bus`: `{"enabled": true, "herdr_metadata": true}` (or `false` to disable all `agent-bus` integration; set `herdr_metadata: false` to keep panel teams without writing metadata to local Herdr panes).
- Agent marks: `~/.agent-hover/agents.json`, for example `{"codex": {"mark": "◇", "color": "#10A37F"}}`.
- `remote.hosts`: see [Remote hosts](#remote-hosts-tmux-over-ssh). Empty by default: nothing connects.

## Remote hosts (tmux over SSH)

Agents that run in tmux on another machine (for example a GPU server) can show in the panel next to your local tabs. Nothing is installed on that machine: no files, no hooks, no background process, no settings change.

**Set up:**

1. Make sure that `ssh <host>` works with a key, without a password prompt.
2. Add the host to `~/.agent-hover/config.json`:

   ```json
   "remote": {"hosts": [
     {"name": "gpu-box", "connect": ["ssh", "gpu-box"]}
   ]}
   ```

3. Test it: `./run.sh remote check gpu-box`. It lists the agent panes it finds.
4. Restart the daemon: `./run.sh stop && ./run.sh start --apply`.

**Host settings:**

| Key | Meaning |
|---|---|
| `name` | Needed. The name in the panel |
| `type` | `"tmux"` (default) or `"herdr"`. A `"herdr"` host polls `herdr --machine <label> api snapshot`, reads panes via `herdr --machine <label> pane read`, and focuses/attaches via `herdr --remote <target>` (works on Linux, WSL, and Windows without tmux) |
| `machine` | Optional for `"type": "herdr"` (defaults to `name`): the saved `herdr machine` label or ID |
| `connect` | Needed for `"tmux"` / Windows hosts (optional for `"type": "herdr"`). The command that runs a shell command on the host: the command is added as its last argument. Any transport works: `["ssh", "-p", "2222", "me@10.0.0.5"]`, `["ssh", "-J", "jump", "gpu-box"]` |
| `attach` | The command typed into a new local tab when you click a row. `{pane}`, `{session}`, `{window}` and `{host}` are filled in. Default for an ssh `connect`: `ssh -t gpu-box 'tmux attach -t {pane} \; select-window -t {pane} \; select-pane -t {pane}'` |
| `interval_s` | Seconds between scans. Default 5 |
| `share_connection` | `false`: do not share one ssh connection (see below). Default `true` |
| `enabled` | `false`: skip this host |
| `os`, `wsl` | Only for a Windows PC: see [A Windows PC](#a-windows-pc) |

**What runs on the host:** every `interval_s` seconds, the daemon runs one read-only shell script through `connect`. `./run.sh remote script` prints it. It only reads:

- Host and tmux server identity: `hostname`, login user name (`id -un`), `WSL_DISTRO_NAME` when set, a SHA-256 (or `cksum`) digest of `/etc/machine-id`, and the tmux socket path.
- `tmux list-panes`: the panes, their windows and titles.
- `ps`: which panes run `claude`, `codex` or `agy`, and their CPU and memory. Only the first two words of each command line are sent.
- `~/.claude/sessions/*.json`: Claude Code's own status file of each running session (busy, idle or waiting; folder; tmux pane).
- The last 64 KB of each running Codex session file (`~/.codex/sessions`), and once a minute the model line of each agent's transcript.
- `tmux capture-pane -p`: the last 30 non-empty screen lines of each Codex and agy pane. Codex writes nothing to its files while it waits for an approval. When the pane title is "Action Required", or the bottom lines show an approval, question, trust or update prompt, the row shows **waiting** with that prompt as the question.
- An agy row gets its whole state from the screen: a permission, question or trust dialog is **waiting**, the "esc to cancel" footer or a spinner is **working**, else **idle**. agy's terminal title is always "agi", so the row shows agy's conversation title (from its summary database), else the first line of the first prompt. The prompt texts come from [herdr](https://github.com/herdrdev/herdr)'s Codex and Antigravity detection rules (Apache-2.0).

Hover Peek runs `tmux capture-pane -p`. Only a click changes something. If a local tab is already attached to that tmux session, it selects the row's tmux window and pane there (`tmux select-window`, `select-pane`). Else it opens a local tab that runs `attach`. A tab you attached yourself is found by its ssh connection: the daemon runs `tmux list-clients` and reads each client's `SSH_CONNECTION` (Linux hosts), then compares it with the local ssh ports (`lsof`). A tab whose ssh goes through a ControlMaster uses the master's connection. When several tabs share one connection, the tab whose ssh started at the same time as the remote ssh session is used. The daemon log (`./run.sh log`) records the script at start, and each peek and select command.

**One shared connection:** to an ssh `connect`, the daemon adds `BatchMode=yes` (no password prompt), `ConnectTimeout=5`, `Compression=yes` and a shared connection (`ControlMaster=auto`, `ControlPersist=120`, control socket in `~/.agent-hover/`). It adds each option only when your command does not set it. The first scan logs in once; each later scan reuses that connection (about 0.1 s instead of 1–2 s). This is a feature of the OpenSSH client and needs no change on the server. Windows OpenSSH does not support it: use `"share_connection": false` there.

**Limits compared with local tabs (hooks):**

- A state change shows after up to `interval_s` seconds, not at once.
- Claude: busy, idle and waiting come from Claude's status file. Claude does not write "done": an agent that goes from working to idle while the daemon watches shows as **done** until you look at it. A turn shorter than one scan can be missed. A usage-limit or sign-in stop shows as idle, and the row has no question text (Peek shows the screen).
- Codex: working, done, error, interrupted and the usage limit (with its reset time) come from the end of its session file. A Codex approval wait may show as working (not verified).
- Only agents in tmux panes show (on a Windows PC, also Claude outside tmux). A Codex session file is found through `/proc` (Linux) or `lsof`.
- Remote rows are not hidden or moved: there is no local tab to bury.

### Herdr remote hosts (`"type": "herdr"`)

When a remote machine (Linux, WSL, or Windows) runs [Herdr](https://herdr.dev) (`0.9.5` TUI), add it with `"type": "herdr"` so `agent-hover` polls `herdr --machine <label> api snapshot` directly—no tmux and no WSL/PowerShell bridge needed on Windows:

```json
"remote": {
  "terminal": "iterm2",
  "trusted": "tailscale",
  "hosts": [
    {"name": "gpu-box", "type": "herdr", "machine": "gpu-box", "device": "gpu-box"},
    {"name": "office-win", "type": "herdr", "machine": "office-win", "os": "windows", "device": "office-win"}
  ]
}
```

- **iTerm2 workflow (one tab per host):** keep one iTerm2 tab for local `herdr` and one tab per remote host running `hd-ssh <host>` (an auto-reconnecting wrapper around `herdr --remote <host>`) or `herdr --remote <host>`.
- **Click-to-focus:** clicking a remote Herdr row focuses the remote pane via `herdr --machine <label> pane focus` and raises the existing iTerm2 tab for that host (ranking connected `herdr client` tabs above wrapper tabs and reconnect-sleeping tabs, and opening a new tab only when none exists).
- **No tmux dependency:** Herdr runs its own independent session server on each machine, so a new Linux, WSL, or Windows host needs only Herdr installed for both multiplexing and `agent-hover` visibility.

### Trusted devices

By default, the panel only reads a remote host. On a trusted device, its rows also have these actions:

- **Teams (`agent-bus`):** drag the row, or right-click it: join, move, make a lead, rename, name or end a team, leave. This works between this Mac and the device, and between two trusted devices.
- **Close on HOST…:** closes the tmux pane of an idle session, and its agent stops. A dialog asks first.

Set `"trusted"` for one host, or in `"remote"` for all hosts. The value of a host has priority.

| `"trusted"` | The host is trusted |
|---|---|
| `false` (default) | Never |
| `true` | Always |
| `"tailscale"` | While its ssh address is a device of your own tailnet. Not through a jump host or a proxy command, and not a device that another tailnet shares with you |

```json
"remote": {
  "trusted": "tailscale",
  "hosts": [
    {"name": "gpu-box", "connect": ["ssh", "gpu-box"]},
    {"name": "lab", "connect": ["ssh", "lab"], "trusted": false}
  ]
}
```

`./run.sh remote check gpu-box` shows if the host is trusted. Restart the daemon after a change.

- **WARNING:** any program that runs as you on this Mac can write a panel request, also an agent. On a trusted device, such a request can change teams and close idle sessions. It cannot run other commands.
- A tailnet device that is not in `remote.hosts` is never trusted and never contacted.
- Trust goes one way: this Mac acts on the host. The host gets no new access to this Mac.
- The daemon checks the trust again before each change, also between the steps of a drop. It reads the host again and refuses the action when another session runs in that pane now.
- The last check runs on the host, in the same script as the change: a bus name must still be the session that the panel showed, and a pane must still be the pane of that agent. A lead on another device is checked on its own device, just before the join: on this Mac or on a trusted host. For a lead on a host that is not trusted, agent-bus checks only that the name is a live lead.
- `"tailscale"` checks the name in your ssh config, not the address that ssh connects to. A wrong `/etc/hosts` or DNS entry can send that name to another machine. Only the ssh host key check then stops the connection, so do not turn off `StrictHostKeyChecking` for these hosts.
- A team on one host needs no cross-device mode, and no agent-bus on this Mac. A team between two trusted hosts also needs no agent-bus on this Mac. A team across two devices needs the cross-device mode of agent-bus (`bus remote init`) on both, each with its own device name. A new lead can take up to 90 seconds to reach the other device. The notice line shows the wait.
- Close does not check for subagents or background tasks on the host. It refuses a Codex or agy session when its screen cannot be read, or when the host cannot tell which conversation the process has open.
- An agy session on the host must run `/bus` once itself before the panel can add it to a team.
- A Windows PC cannot be a trusted device yet, also not its WSL.

### A Windows PC

The Claude Code sessions of a Windows PC can show too, in tmux inside WSL or not. Nothing is installed on the PC. Codex and agy show only when they run in WSL itself, in tmux.

1. Make sure that `ssh <PC>` works with a key (Windows OpenSSH server).
2. Add the PC with `"os": "windows"`. Leave out `wsl` if you do not use tmux in WSL:

   ```json
   {"name": "office", "os": "windows", "connect": ["ssh", "office"], "wsl": "Ubuntu-24.04"}
   ```

3. Test it: `./run.sh remote check office`. Then restart the daemon.

Every `interval_s` seconds (default 10 here), the daemon runs one read-only PowerShell script on the PC. `./run.sh remote script office` prints it. It reads Claude's status files and the process list, and sends only the Claude rows. If the WSL system runs, the script for Linux hosts then runs in it. If you also add that WSL system as its own Linux host entry (for example over its own SSH port), set `"wsl_agents": false` on the Windows entry so it reads only WSL's tmux panes for Windows sessions without duplicating WSL's own agents or `agent-bus` nodes. The scan never starts WSL, because Windows programs in a WSL that was started over ssh have no desktop.

**Preview and click need tmux.** WSL cannot see which Windows program runs in a tmux pane, so the shell in the pane must name it. Save this in WSL as `~/.local/bin/win-pwsh`, and make it executable:

```sh
#!/bin/sh
server=${TMUX%,*}; server=${server##*,}
export WSL_INTEROP=/run/WSL/1_interop
exec "/mnt/c/Program Files/PowerShell/7/pwsh.exe" -NoLogo -NoExit -Command "\$env:AGENT_HOVER_PANE='tmux-$server-${TMUX_PANE#%}'"
```

Then add `bind W new-window '~/.local/bin/win-pwsh'` to `~/.tmux.conf`, and start `claude` in that window. The `WSL_INTEROP` line keeps Windows programs alive when the terminal window closes. To keep WSL itself running, set `instanceIdleTimeout=-1` under `[general]` in `%USERPROFILE%\.wslconfig`.

## Commands

| Command | Does |
|---|---|
| `./run.sh` or `./run.sh up` | Start the daemon (`--apply`) and the panel |
| `./run.sh down` | Stop the panel and the daemon (it unburies its tabs first). Also pauses autostart until the next `up` |
| `./run.sh doctor` | Check the setup and print a fix for each problem |
| `./run.sh update` | Get the new version (`git pull --ff-only`, `uv sync`) and restart the daemon and the panel if they run |
| `./run.sh autostart on` / `off` / `status` | Start at login and whenever iTerm2 runs (a LaunchAgent); `off` removes it |
| `./run.sh start [--apply]` | Start the daemon only. Dry run without `--apply` |
| `./run.sh stop` | Stop the daemon only. It unburies every tab it buried first |
| `./run.sh status` | Mode, buried count, last log lines |
| `./run.sh restore` | Unbury every tab it buried (also after a crash) |
| `./run.sh log` | Follow the decision log |
| `./run.sh panel` / `panel-stop` | Start / stop the panel |
| `./run.sh search [--chat] [--closed] WORD` | Find agent tabs by name, folder, chat text; `--closed` adds recently closed agents with their resume command |
| `./run.sh reopen [--all\|--discard]` | Agents open before a restart: list them, reopen all, or forget them |
| `./run.sh remote script` / `remote check NAME` | Print the read-only script for remote hosts / run one scan on a host, list its agent panes and show if it is trusted |

## What it changes, and how to undo it

- **Hooks:** tagged entries in `~/.claude/settings.json`, a marked block in `~/.codex/config.toml`, and an `agent-hover` entry in `~/.gemini/config/hooks.json` (made if agy is installed and the file is missing; restore removes it again). Nothing else in these files changes. The install backs up the files first, to `~/.agent-hover/backup/<time>/`.
- **agy:** Antigravity reads `~/.gemini/config/hooks.json` in the agy CLI, the Antigravity IDE and the app. In the IDE and the app the hook finds no iTerm2 tab and does nothing. It always answers `allow` to PreToolUse, so agy's own permission rules still decide.
- **Data:** `~/.agent-hover/` holds state files, logs, pins and backups. Only your user can read it.
- **Autostart (only if you turn it on):** `~/Library/LaunchAgents/local.agent-hover.plist`.
- **iTerm2:** it buries and unburies agent tabs, and moves an unburied tab back to its old place. iTerm2's own Claude Code integration is not changed.

To undo:

```sh
./uninstall.sh                        # dry run: shows what it removes
./uninstall.sh --apply                # remove autostart, stop, unbury all, remove only these hooks
./uninstall.sh --restore-backup       # dry run: put back the exact files from before the install
./uninstall.sh --restore-backup --apply
```

**Warning:** read this before you use `--force` with `--restore-backup`. If a file changed after the install, the restore refuses, to protect later changes. `--force` restores anyway, and those changes are lost.

## Privacy

Everything stays on your Mac. There are no network calls, except:

- the update check if you turn it on (`"update_check": true`): once a day, `git ls-remote` asks GitHub for the newest commit ID. It only shows a mark; it never downloads or installs.
- the remote hosts that you add (`"remote"`): the read-only scan through your own `connect` command (see [Remote hosts](#remote-hosts-tmux-over-ssh)). Its result stays in memory and in `~/.agent-hover/panel.json`. On a [trusted device](#trusted-devices), also the team and close actions that you start.

- The hooks store each agent's state, its folder, and the text of a pending question.
- The chat search and the model name in the hover frame read the agents' own transcript files (`~/.claude/projects`, `~/.codex/sessions`), only when you search or for the open tabs.
- The chat search keeps a copy of the message text (no tool output) in `~/.agent-hover/chatcache/`, so a search takes well under 0.1 s. Entries of deleted transcripts are removed at the next chat search. You can delete the folder at any time; the next search builds it again.
- For an agent tab with no hook event yet, the daemon reads Claude Code's own process file (`~/.claude/sessions/<pid>.json`) for its session ID, folder and state. It also reads the process list (`ps`) for CPU and memory.
- A Claude Code tab waits on one tool call. A `PermissionRequest` starts the wait. Only that call's `PreToolUse` or `PostToolUse` ends it, or `UserPromptSubmit`, `Stop`, `Interrupt` or `SessionEnd`. The tool events of a parallel call or a subagent do not end it (logged with `kept_waiting` in `events.jsonl`).
- Safety net: every 2 s, the daemon compares each working or waiting Claude tab with Claude's own process file. Claude writes `waiting` there while a prompt or dialog shows, and `busy`, `shell` (a command runs) or `idle` when it closes. A status that is 1.5 s old and differs from the tab state wins (logged as `claude_status`). This ends a wait that sent no hook event (Esc, a deny with no text, a long approved command) and finds a prompt that the hooks missed.
- A Claude Code event with no iTerm2 tab (another terminal, ssh, a background job) changes nothing, but it is logged as `unrouted` in `events.jsonl`, with its session and folder. `claude -p` runs are not logged.
- Claude Code reports its own usage limits through hooks: a turn stopped by a usage limit or an account problem (`StopFailure`), or a limit that reset while the Mac slept (`quota_auto_resume_stale`), shows as **waiting** with Claude's message.
- For a working Codex tab, the daemon reads the end of its session file (`~/.codex/sessions`) every 5 s. Codex sends no hook when a turn ends with an error, so this is how a usage-limit stop shows as **waiting** (Codex then asks whether to switch to a smaller model). A Codex tab with no hook event yet is matched to its session file through the files its process has open (`lsof`).
- Newer Codex versions run their hooks in the `codex app-server` daemon, not under the `codex` in the tab. The daemon keeps the environment of the tab that started it, so `$ITERM_SESSION_ID` names the wrong tab. The hook sees that its parent is `codex app-server`. It then finds the tab through the session ID (the open Codex tab whose record names it), or else through the folder: the open Codex tab with the same folder, a tab with no session yet first. Two new Codex tabs in the same folder: the event is skipped (no guess) and logged as `unrouted` in `events.jsonl`.
- The app-server ends its sessions when it restarts, for example after a Codex update, but the `codex` in the tab goes on. So a `SessionEnd` from the app-server does not end the tab: the tab keeps its state and session. The daemon marks the tab ended when no agent runs in it any more.
- Peek reads the hovered tab's screen through iTerm2, and keeps the last lines in `~/.agent-hover/peek.json`.
- The daemon saves the time you last used each agent tab and when its state began in `~/.agent-hover/activity.json`, every 10 s and at its stop. A restart within 10 min reads them, so the tabs keep their real last activity: the extra tabs are hidden at once, not after 5 or 20 min. After a longer stop, the start time counts as the last activity, as before.
- After a logout (also one forced by a WindowServer crash), the daemon and the panel can live on outside the new login session. There they cannot reach iTerm2. The daemon watches its loginwindow every 5 s: when that login session ends, it stops (logged as `login_session_ended`). With autostart on, the supervisor also ends a daemon or panel that started before the current loginwindow, then starts new ones.
- For the subagent frame, the daemon reads the end of each subagent's log and keeps its last tool call and last message in `~/.agent-hover/panel.json`, while the tab is open.

## How it works

```
Claude Code / Codex hooks ──► ~/.agent-hover/state/<tab>.json
                                        │
                     daemon (iTerm2 Python API, 1 s tick)
                       │ rules: bury / unbury        │ writes panel.json
                       ▼                             ▼
                 iTerm2 tabs                 floating panel (Swift)
                                             clicks ──► requests/ ──► daemon
```

| File | Role |
|---|---|
| `agent_hover/hook.py` | The hook. Standard library only, always exits 0, prints nothing |
| `agent_hover/states.py` | Hook event → state; state files; question text |
| `agent_hover/rules.py` | When to bury and unbury (pure logic) |
| `agent_hover/marks.py` | Pins and hides, kept by tab and agent session ID (`pins.json`, `hidden.json`) |
| `agent_hover/reopen.py` | Open sessions saved for a reopen after a restart (`sessions.json`, `reopen.json`) |
| `agent_hover/sleeps.py` | Time the Mac slept (lid closed), left out of idle times (`sleeps.json`) |
| `agent_hover/daemon.py` | The iTerm2 daemon |
| `agent_hover/backends/` | Terminal backend interface (`base.py`), iTerm2 (`iterm2_backend.py`), local & remote Herdr `0.9.5` (`herdr_backend.py`, `herdr_cli.py`, `herdr_remote.py`), and WezTerm (`wezterm_backend.py`) |
| `agent_hover/bus.py` | Optional `agent-bus` reader, team grouping and right-click bus actions (no-op when `agent-bus` is absent) |
| `agent_hover/search.py` | Search by name, folder, chat text; model from the transcript |
| `agent_hover/config_edit.py` | Install, uninstall and restore of the hook entries |
| `panel/AgentHoverPanel.swift` | The floating panel |

Tests: `uv run pytest`. The end-to-end test `tests/e2e_sandbox.py` opens a test window with fake agent tabs. **Stop your daemon first** (`./run.sh stop`).

## Limits

- macOS and iTerm2 only. Only iTerm2 can hide a tab and keep it running.
- A subagent that crashed never says that it ended: its tab can show working for up to 15 minutes after its last write. A subagent that writes nothing for 15 minutes does not count as running.
- Subagents are not shown for remote rows. agy does not always refresh its status line when a subagent ends, so after 15 s a "running" agy subagent counts only while agy's summary database lists a running subagent. The start and end times of agy subagents are when the daemon first saw them. Codex subagents come from its SubagentStart and SubagentStop hooks, so only spawned subagents show, not internal ones such as a review thread. Subagents that started before you added these hooks do not show.
- Claude Code, Codex and agy only, out of the box.
- agy has no hook event for a permission prompt. Every 2 s the daemon reads each working agy tab's conversation database (`~/.gemini/antigravity-cli/conversations/<id>.db`, read-only): a step marked waiting shows the row as **waiting**, with the command as the question. This uses agy's internal format, which may change. `agy -p` runs (for example a review that another agent starts in its tab) are ignored.
- Remote agents show from tmux or Herdr (`"type": "herdr"`) hosts listed in `remote.hosts`. Their state is polled, so it is less exact than with local hooks (see [Remote hosts](#remote-hosts-tmux-over-ssh)).
- Split-pane tabs are listed, but not hidden or moved.
- The panel and the daemon use iTerm2 and macOS behavior that may change in later versions. For example, the Space check uses a private macOS call; if it fails, the panel simply shows on every Space.

## Related projects

Many tools show agent status. As far as we found (October 2026), none hides and restores iTerm2 tabs. Pick the one that fits how you work:

| Tool | UI | Agents | Hides tabs | Notes |
|---|---|---|---|---|
| **This tool** | Floating panel + iTerm2 tab management | Claude Code, Codex | **Yes** (N visible, buried sessions) | Never changes tab titles; waits while you type |
| [iTerm2 3.7 built-in](https://iterm2.com/claude-code-integration.html) | Session Status in iTerm2 | Claude Code | No | Native; status dot, detail line, click to jump. This tool works next to it |
| [Megadesk](https://github.com/saugon/megadesk) | Floating panel + menu bar | Claude Code, Codex | No | Focus per tab or pane in iTerm2 and Ghostty; hotkeys; PR/CI tracking |
| [cc-status-bar](https://github.com/usedhonda/cc-status-bar) | Menu bar | Claude Code, Codex | No | Can focus the waiting terminal for you; hotkey to the most urgent session |
| [CodeIsland](https://github.com/wxtsky/CodeIsland), [Notchi](https://github.com/sk-ruban/notchi) | MacBook notch | Many | No | Approve or answer from the notch |
| [cmux](https://github.com/manaflow-ai/cmux) | Its own terminal (Ghostty-based) | Any | — | Vertical tabs, notification rings. For people who want a new terminal |

Ideas for the agent events came from [agent-board](https://github.com/WenyuChiou/agent-board), a shared progress board for many agents.

Optional multi-agent team support integrates with [agent-bus](https://github.com/scsnake/agent-bus) ([cross-device guide](https://github.com/scsnake/agent-bus/blob/main/CROSS_DEVICE.md)), a separate companion repo. `agent-hover` does not require `agent-bus`; see the `agent-bus` repo for its own setup and commands.

## License

MIT. See [LICENSE](LICENSE).
