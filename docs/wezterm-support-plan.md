# Plan: Native WezTerm Support for `agent-hover`

## 1. Goal & Staged Priority

Support WezTerm in `agent-hover` in **stages matched to actual daily usage**, starting with **hybrid mode (`gpubox` remote `tmux` sessions in WezTerm + local agent tabs in iTerm2)** before full local WezTerm tab parking:

1. **Stage 1 (Top Priority) — Remote `gpubox` (`tmux`) sessions on WezTerm while iTerm2 manages local tabs:**
   - Keep `remote.py` scanning `gpubox` (`tmux` panes, Claude/Codex/agy state, peek, `agent-bus`) into the hover panel.
   - Fix the three broken interactions when `ssh gpubox` runs inside WezTerm instead of iTerm2:
     1. **Click-to-raise (`raise_remote`):** Detect existing `ssh gpubox` (`tmux`) client TTYs across **WezTerm panes** (`tty_name` from `wezterm cli list`), switch the remote `tmux` window/pane (`host.select`), activate that WezTerm pane (`wezterm cli activate-pane`), and bring `WezTerm` to the front — instead of opening a duplicate `ssh gpubox` tab in iTerm2.
     2. **Focus & "New" (`unseen`) dot tracking (`focus_tag`):** When `WezTerm` (`com.github.wez.wezterm`) is the frontmost macOS app, resolve `focus_tag` from WezTerm's `focused_pane_id` so the active `gpubox` row highlights as `focused` in the panel and clears its blue `unseen` dot when viewed in WezTerm.
     3. **Spawn new remote attach tabs in WezTerm:** Support `"terminal": "wezterm" | "iterm2" | "auto"` on `remote` / `remote.hosts[i]` (e.g. `gpubox` -> `"wezterm"`) so clicking an unattached `gpubox` `tmux` session opens `ssh -t gpubox 'tmux attach ...'` in a new WezTerm tab/window.
2. **Stage 2 — Daemon runs even when iTerm2 is closed (WezTerm + `gpubox` standalone):**
   - Extract `agent_hover/backends/` (`base.py`, `iterm2_backend.py`) and decouple `daemon.py` from `iterm2.run_until_complete(retry=True)` so `panel.json` keeps displaying and raising `gpubox` rows in WezTerm even when iTerm2 is not running.
3. **Stage 3 — Full local agent tabs in WezTerm (`"terminal": "wezterm"`):**
   - Run local `claude`, `codex`, and `agy` tabs natively in WezTerm without local `tmux`, using workspace `"agent-hover-parked"` for bury/unbury, `wz-<gui_pid>-<pane_id>` hook routing, hover peek, reopen, and `agent-bus` slots.
4. **Stage 4 — Optional Lua / Upstream WezTerm CLI enhancements:**
   - Tab-index restoration on unbury, unfocused multi-window selected-tab reporting, and optional WezTerm tab-bar status dots.

- Keep `panel/AgentHoverPanel.swift` protocol-compatible (`panel.json`, `peek.json`, `requests/`) across all stages.

---

## 2. Requirements and Verified WezTerm Mapping

Verified against `wezterm 20261121-002403-ee6f3044` (`wezterm@nightly` on macOS).

| `agent-hover` feature | Current iTerm2 API | Proposed WezTerm equivalent |
|---|---|---|
| Per-tab env var (hooks) | `$ITERM_SESSION_ID` (`w0t0p0:<UUID>`) | `$WEZTERM_PANE` (pane ID) + `<gui_pid>` parsed from `$WEZTERM_UNIX_SOCKET` (`gui-sock-<pid>`) |
| List windows, tabs, panes | `app.async_refresh()`, `app.terminal_windows` | `wezterm cli --no-auto-start list --format json` |
| Active tab & focus | `app.async_refresh_focus()`, `app.app_active` | `wezterm cli --no-auto-start list-clients --format json` (`focused_pane_id`, `workspace`) + frontmost macOS app check (`"WezTerm"` / `com.github.wez.wezterm`) |
| `tty`, `cwd`, `title` | `session.async_get_variable(...)` | Returned in `wezterm cli list --format json`: `tty_name`, `cwd` (decode RFC 8089 `file://` URI), `tab_title or title` |
| Foreground `jobPid`, `jobName`, `processTitle`, `commandLine` | `session.async_get_variable(...)` | Derived locally from `tty_name` via one per-scan `ps -axo pid=,ppid=,stat=,tty=,comm=,args=` tree lookup (see Section 4.1) |
| **Bury (park) single-pane tab** | `session.async_set_buried(True)` | Move pane into off-workspace window (`agent-hover-parked`) via `wezterm cli move-pane-to-new-tab` |
| **Unbury tab** | `session.async_set_buried(False)` + `async_set_tabs(...)` | `wezterm cli move-pane-to-new-tab --pane-id <id> --window-id <home_win>` |
| Raise / activate tab | `session.async_activate(...)` + `app.async_activate(...)` | Unbury if parked, then `wezterm cli activate-pane --pane-id <id>`, then activate `WezTerm` (`open -b com.github.wez.wezterm`) |
| Hover screen preview (peek) | `session.async_get_screen_contents()` | `wezterm cli get-text --pane-id <id>` (tail last `PEEK_LINES`) |
| Send reply / keys | `session.async_send_text(...)` | `wezterm cli send-text --pane-id <id> --no-paste` (pipe text via `stdin`, default `--no-paste`; see Section 4.1) |
| Open new tab / window | `window.async_create_tab()` / `Window.async_create()` | `wezterm cli spawn --window-id <win_id> --cwd <cwd>` (or `--new-window --workspace <active_ws>` if no visible window) |
| Close tab | `session.async_close(force=True)` | `wezterm cli kill-pane --pane-id <id>` |
| Remote `tmux` tab tag (`user.remoteTmux`) | `session.async_set_variable("user.remoteTmux", ...)` | Daemon-local map (`~/.agent-hover/remote-tabs.json`) + `tty_name` match via `attached_tab()` |

---

## 3. Parking (Bury / Unbury) Design Without `tmux`

WezTerm has no per-tab "buried" flag, but it supports named **workspaces**. Only windows in the client's active workspace (from `list-clients`, typically `"default"`) appear on screen.

1. Reserve a parking workspace named `"agent-hover-parked"`. Treat any pane with `workspace == "agent-hover-parked"` as buried (`buried_now`), and track the user's active workspace dynamically from `list-clients` (`active_workspace`, defaulting to `"default"` if no client is attached).
2. **Bury a single-pane tab (`pane_id`):**
   - Skip split tabs (`len(panes_in_tab) > 1`) and the last visible tab of a window (`visible_tab_counts[window_id] <= 1`, counting only non-parked windows), matching current iTerm2 rules.
   - Save `{window: window_id, workspace: home_workspace, index: tab_index, ts, reason}` in `buried.json` first.
   - Check if any window exists in workspace `"agent-hover-parked"`:
     - If yes: run `wezterm cli move-pane-to-new-tab --pane-id <id> --window-id <parked_win_id>`.
     - If no: run `wezterm cli move-pane-to-new-tab --pane-id <id> --new-window --workspace agent-hover-parked`.
   - If the user moves a parked pane back to a visible workspace by hand, `sid not in buried_now` triggers `daemon.py`'s existing `manual_unbury` pin until state change.
3. **Unbury a parked pane (`pane_id`):**
   - Wait for `wait_keyboard_quiet()` (same 3 s typing guard as iTerm2).
   - Target `target_ws = saved_workspace` (if still active) else `active_workspace`.
   - Pick the saved `home_win_id` if it still exists in `target_ws`; otherwise pick the focused `target_ws` window, or run `wezterm cli move-pane-to-new-tab --pane-id <id> --new-window --workspace <target_ws>`.
   - When `home_win_id` exists, run `wezterm cli move-pane-to-new-tab --pane-id <id> --window-id <home_win_id>`.
   - When unburying in the background (`keep_selection=True`), restore `home_win_id`'s previously selected pane and the user's `focused_pane_id` via `wezterm cli activate-pane --pane-id <prev_id>` — **only if** Phase 0 confirms `activate-pane` does not steal macOS app focus when `WezTerm` is unfocused (`app_active == False`).
4. **Per-window `selected` tab tracking (critical rule invariant):**
   - In `wezterm cli list --format json`, `"is_active": true` means *active pane within its tab*, **not** active tab within its window (every single-pane tab reports `is_active: true`). Mapping `is_active` directly to `Tab.selected` (`rules.py`) would mark every tab `selected=True` and prevent all buries.
   - Instead, track `last_selected_tab[window_id]` from `list-clients` `focused_pane_id` whenever focus is observed in `window_id` (falling back to the window's first/only tab if never focused yet), and set `Tab.selected` only for that tab per visible window.
5. **Restore on shutdown (`--restore` / `SIGTERM`):**
   - Move every pane in `"agent-hover-parked"` recorded in `buried.json` back to its saved window/workspace (newest bury first).
6. **Tab index restoration (optional Phase 2.5):**
   - `wezterm cli move-pane-to-new-tab` appends the tab at the right end of the window.
   - V1 accepts right-end placement (simpler, zero Lua config needed).
   - V2 can emit a WezTerm user var (`OSC 1337 SetUserVar`) handled by a 10-line `wezterm.on("user-var-changed", ...)` callback in `wezterm.lua` calling `act.MoveTab(index)`.

---

## 4. Architecture & File-by-File Changes

### 4.1 Add a Terminal Backend Layer (`agent_hover/backends/`)

Create a thin async protocol so `daemon.py` does not import `iterm2` directly:

- `agent_hover/backends/base.py`:
  - Dataclasses: `PaneInfo(sid, window_id, tab_id, tab_index, pane_index, pane_count, workspace, tty, cwd, title, is_buried, is_selected, job_pid, job_name, process_title, command_line)`, `FocusState(sid, window_id, app_active)`.
  - Protocol `TerminalBackend`: `connect()`, `snapshot(need_jobs=False) -> (list[PaneInfo], FocusState)`, `bury(sid, info)`, `unbury(sid, info, keep_selection=True)`, `activate(sid)`, `get_screen(sid, lines)`, `send_text(sid, text, paste=False)`, `create_tab(window_id, cwd) -> sid`, `close(sid)`, `get_tag(sid)`, `set_tag(sid, tag)`.
- `agent_hover/backends/iterm2_backend.py`:
  - Move existing `iterm2` calls from `daemon.py` here with zero behavior change.
- `agent_hover/backends/wezterm_backend.py`:
  - Resolve `wezterm` executable across `shutil.which("wezterm")`, `/opt/homebrew/bin/wezterm`, `/usr/local/bin/wezterm`, and `/Applications/WezTerm.app/Contents/MacOS/wezterm` (LaunchAgent `PATH` may omit Homebrew).
  - **Socket, `HOME`, and 75x latency optimization:** Always resolve `<real_home>/.local/share/wezterm/default-org.wezfurlong.wezterm` (`gui-sock-<pid>`) and pass **both** `HOME=_real_home()` (respecting `AGY_PROFILE_REAL_HOME`) and explicit `WEZTERM_UNIX_SOCKET` to `wezterm cli`.
    - *Why `WEZTERM_UNIX_SOCKET` is mandatory:* Benchmarked on macOS with `wezterm 20261121`: without `WEZTERM_UNIX_SOCKET`, `wezterm cli` evaluates `wezterm.lua` and CoreText fallback fonts (~220 ms per call, ~448 ms for `list` + `list-clients`); **with `WEZTERM_UNIX_SOCKET` set, each call takes ~6 ms**, and checking liveness (`os.readlink` + `os.kill(pid, 0)`) takes ~0.02 ms with zero subprocesses when WezTerm is closed.
  - Implement `TerminalBackend` using `asyncio.create_subprocess_exec(wezterm_bin, "cli", "--no-auto-start", ...)`.
  - Cache one `list --format json` + `list-clients --format json` call per daemon tick:
    - Decode `cwd` from RFC 8089 `file://` URL (`Path.from_uri` on Python 3.13+ or `urlparse` + `unquote`, stripping trailing `/` except root `/`), so `Path(cwd).is_dir()`, `os.path.realpath`, and `plain_shells` path equality work.
    - Set `title = item["tab_title"] or item["title"]` (Claude/Codex OSC titles populate `title`; explicit tab renames populate `tab_title`).
  - **`send_text` raw mode (`--no-paste` by default):** Pipe `text.encode("utf-8")` on `stdin` to `wezterm cli send-text --pane-id <id> --no-paste` (never pass user/prompt text in CLI `argv`). `--no-paste` is required because zsh and `agy` enable bracketed paste mode: without `--no-paste`, `\n`, `\r`, `\x1b` (Vim mode in `_send_agy_prompt`), and `\x03` (`reopen.CANCEL_LINE`) are pasted literally instead of executed.
  - **`create_tab(window_id, cwd)`:** If `window_id` exists in the active workspace, run `wezterm cli spawn --window-id <window_id> --cwd <cwd>`; otherwise run `wezterm cli spawn --new-window --workspace <active_ws> --cwd <cwd>`. Parse the new `<pane_id>` printed on stdout and return `wz-<gui_pid>-<pane_id>`.
  - Detect whether `WezTerm` is the frontmost macOS app via `lsappinfo info -only bundleid $(lsappinfo front)` matching `"com.github.wez.wezterm"` (or `NSWorkspace` via ctypes/ObjC, no AppleScript permission prompt). Note: on macOS, the process name for `pgrep -x` is `wezterm-gui`, while the app bundle name is `WezTerm` (`com.github.wez.wezterm`).
  - Activate `WezTerm` via `open -b com.github.wez.wezterm`.
  - **TTY foreground/agent process lookup:** `agents.process_table()` only reads `pid, ppid, pcpu, rss` (no `tty` or `args`). Add a TTY process helper (`ps -axo pid=,ppid=,stat=,tty=,comm=,args=`, run only on `seed_ts` / `usage_ts` scans and on-demand for `plain_shells`, `_agy_session_matches`, `raise_remote`) that maps each `tty_name` (`/dev/ttys018` -> `ttys018`) to:
    1. the shallowest live agent process in that TTY's tree matching `agents.detect_agent(comm, args)` (so child tool commands do not shadow the agent), or
    2. when no agent runs on that TTY, the foreground (`+` in `stat`) process / top shell (`job_name` for `plain_shells` and `raise_remote`).

### 4.2 Session ID Format & `states.py`

**Critical difference from iTerm2:** iTerm2 generates globally unique UUIDs per session. WezTerm restarts pane IDs from `0` on every fresh GUI launch.

- Encode WezTerm tab IDs as `wz-<gui_pid>-<pane_id>`.
- **Zero-subprocess `<gui_pid>` lookup in hooks (`states.py` must stay stdlib-only and fast):**
  - Inside every WezTerm pane, WezTerm exports `$WEZTERM_PANE` (e.g. `"0"`) and `$WEZTERM_UNIX_SOCKET` (e.g. `"/Users/<user>/.local/share/wezterm/gui-sock-65289"`).
  - Extract `<gui_pid>` via regex `gui-sock-(\d+)$` on `$WEZTERM_UNIX_SOCKET` (fallback: `os.readlink` on `<real_home>/.local/share/wezterm/default-org.wezfurlong.wezterm`). This uses zero subprocesses and still works if a hook process was reparented to PID 1.
- **Separate `UUID_RE` (agent sessions) from `TAB_ID_RE` (terminal tabs):**
  - **Do not** replace `UUID_RE` globally — `UUID_RE` validates Claude/Codex/agy session and conversation UUIDs across `states.py`, `agents.py`, `reopen.py`, `commands.py`, and `remote.py`.
  - Add `WEZTERM_ID_RE = re.compile(r"wz-\d+-\d+")` and `TAB_ID_RE = re.compile(rf"(?:{UUID_RE.pattern}|{WEZTERM_ID_RE.pattern})")`.
  - Update **both** terminal-tab filters in `states.py` from `UUID_RE` to `TAB_ID_RE`:
    1. `states.tab_for_session()` (`states.py:400`, `path.stem` check — keeps `UUID_RE` on line 408 for `agent_session`), so backgrounded Claude jobs route to `wz-*` tabs.
    2. `states._panel_tab()` (`states.py:438`, `r.get("session")` check), which backs **both** `states.codex_tab()` and `states.agy_tab()`. Without updating `_panel_tab()`, `codex app-server` hooks and shared `agy server` (1.6.0+) hooks silently drop all `wz-*` rows in `panel.json`.
- Because `<gui_pid>` changes whenever WezTerm restarts, old `wz-<old_pid>-*` state files never collide with new panes `0, 1, 2...`, and `reopen.py` / `marks.py` (`Marks.sync` by `agent_session`) migrate pins, hides, and reopen offers cleanly.

### 4.3 Hooks (`agent_hover/hook.py`)

- Replace `states.iterm_session_uuid()` with `states.terminal_session_id()`.
- Skip `set_iterm_status()` (`it2` CLI) when ` not states.UUID_RE.fullmatch(uuid)` (i.e. `wz-*` IDs).
- With `states._panel_tab()` updated to `TAB_ID_RE` (Section 4.2), Codex `app-server` (`states.codex_tab`) and shared `agy server` (`states.agy_tab`) route to WezTerm rows automatically.

### 4.4 Daemon & Config (`agent_hover/daemon.py`, `config.json`)

- Add `"terminal": "auto" | "iterm2" | "wezterm"` in `~/.agent-hover/config.json` (default `"auto"`: prefer running backend, or configure `"wezterm"` explicitly).
- Replace `iterm2.run_until_complete(...)` reconnect loop with a backend-agnostic reconnect loop:
  - For WezTerm, detect `wezterm-gui` presence and reconnect automatically when WezTerm restarts.
- Keep `rules.py`, `marks.py`, `activity.py`, `subagents.py`, `quota.py`, `remote.py`, and `search.py` mostly unchanged (they operate on opaque `sid` strings).

### 4.5 Reopen, `run.sh`, and `agent-bus`

- `agent_hover/reopen.py`:
  - Save and reopen WezTerm sessions via `backend.create_tab(window_id, cwd)` + `backend.send_text(..., paste=False)`.
- `run.sh`:
  - `supervise`: check `pgrep -x iTerm2` or `pgrep -x wezterm-gui` (on macOS the WezTerm GUI process name is `wezterm-gui`, not `WezTerm`), respecting configured `"terminal"`.
  - `doctor`: validate the active/configured backend (`wezterm` CLI + `/Applications/WezTerm.app` when using WezTerm, without failing on iTerm2 Python API being off).
  - `--restore`: dispatch buried entries by ID format (`wz-*` -> WezTerm backend, `<UUID>` -> iTerm2 backend) so parked tabs always restore even if `"terminal"` config changed.
- `agent_hover/bus.py` and `agent-bus` (`agent_bus/delivery.py`):
  - Add `bus.term_slot_for(sid)` and use it in **both** `bus.match_rows()` (`bus.py:327`) and `bus.validate_register()` (`bus.py:647`): emit `wezterm:<gui_pid>:<pane_id>` for `wz-<gui_pid>-<pane_id>` and `iterm:<sid>` for UUIDs.
  - In `agent-bus` (`delivery.py:detect_term_slot`), add a `$WEZTERM_PANE` branch that extracts `<gui_pid>` from `$WEZTERM_UNIX_SOCKET` (`gui-sock-<pid>`) and returns `wezterm:<gui_pid>:<pane>` (falling back to `wezterm:<pane>` when no GUI socket PID is present), preventing stale nodes from a previous WezTerm run from false-matching pane `0` after a restart.
- `panel/AgentHoverPanel.swift`:
  - No protocol changes required. Update comments/tooltips that mention "iTerm2" to say "terminal".

---

## 5. Risks, Edge Cases, and Verification Checks

1. **Workspace hiding & focus-steal behavior on macOS:** Verify in Phase 0 that:
   - `wezterm cli move-pane-to-new-tab --new-window --workspace agent-hover-parked` does not switch the client's active workspace away from `"default"` or flash a window on screen.
   - `wezterm cli activate-pane --pane-id <prev_id>` (used to restore tab selection after a background unbury) does **not** bring `WezTerm` in front of another frontmost macOS app (e.g. Safari/Xcode) when `app_active == False`. If `activate-pane` raises the OS window, skip `activate-pane` while `app_active == False` or restore tab selection only when `WezTerm` is active.
   - *Fallback if macOS flashes or shows the parked window:* keep one minimized parking window (or use `window:gui_window():hide()` via a tiny `wezterm.lua` hook).
2. **`is_active` semantics in `wezterm cli list`:** Confirm with 2+ tabs in one window that `is_active` is per-tab (`PaneInformation.is_active`), and verify `last_selected_tab[window_id]` tracking (Section 3.4) protects the selected tab of each window without blocking buries on unselected tabs.
3. **CLI polling cost:** Measure `wezterm cli --no-auto-start list --format json` and `list-clients --format json` wall-clock latency with 15 open panes.
   - Expected: `< 15 ms` per tick (1 s interval). Poll `list` + `list-clients` once per tick; run `ps` TTY tree resolution only on `SEED_SCAN_S` / `USAGE_SCAN_S` (every 5 s) and on-demand actions.
4. **Shell CWD accuracy:** Add `source /opt/homebrew/etc/profile.d/wezterm.sh` to `~/.zshrc` so WezTerm receives OSC 7 `cwd` updates for `wezterm cli list` (and decode the `file://` URI in `wezterm_backend.py`).
5. **Tab/pane close while buried:** `wezterm cli kill-pane --pane-id <id>` closes a pane in `"agent-hover-parked"` directly without unburying it.
6. **Two terminals open at once:** In V1, `agent-hover` binds to one configured backend (`"terminal": "wezterm"` or `"iterm2"`). Dual-backend aggregation can be added later because `sid` namespaces (`<UUID>` vs `wz-<pid>-<pane>`) never collide.

---

## 6. Staged Implementation Plan

### Stage 1 — `gpubox` Remote `tmux` Sessions on WezTerm (iTerm2 Keeps Local Tabs)

**Scope:** Minimal, zero-risk addition (~100 LOC) that makes the existing 14+ `gpubox` rows in the hover panel work natively with WezTerm today, without touching local iTerm2 bury/unbury rules.

1. **Add `agent_hover/wezterm_cli.py` (reused later by `wezterm_backend.py`):**
   - Resolve `wezterm` binary (`/opt/homebrew/bin/wezterm`, `/Applications/WezTerm.app/Contents/MacOS/wezterm`, `PATH`) and run with `HOME=_real_home()` (`AGY_PROFILE_REAL_HOME`).
   - `list_panes_and_focus() -> (panes, focused_pane_id, gui_pid)`: calls `wezterm cli --no-auto-start list --format json` and `list-clients --format json` when `wezterm-gui` is running (returns empty immediately when `wezterm-gui` is not running).
   - `frontmost_bundle_id()` via `lsappinfo info -only bundleid $(lsappinfo front)` -> checks `"com.github.wez.wezterm"`.
   - `activate_pane(pane_id)` -> `wezterm cli --no-auto-start activate-pane --pane-id <id>` + `open -b com.github.wez.wezterm`.
   - `spawn_tab(window_id=None, cwd=None)` -> `wezterm cli --no-auto-start spawn ...` returning new `pane_id`.
   - `send_text(pane_id, text)` -> `wezterm cli --no-auto-start send-text --pane-id <id> --no-paste` via `stdin`.
2. **Update remote TTY matching, `focus_tag`, and `raise_remote` in `daemon.py`:**
   - Config: allow `"terminal": "wezterm" | "iterm2" | "auto"` in `config.json` under `"remote"` or per entry in `"remote.hosts"` (default `"auto"`).
   - `attached_tab()`: gather `{target_ref: tty}` across **both** iTerm2 sessions and WezTerm panes (`tty_name`), so an open `ssh gpubox` pane in WezTerm matches `remote.local_ssh_ends()` + `remote.match_tab()` directly.
   - Persist WezTerm remote tags (`wz-<gui_pid>-<pane_id> -> "gpubox:<tmux_session>"`) in `~/.agent-hover/remote-tabs.json` (cleaned against live `wz-*` IDs).
   - `focus_tag`: when `WezTerm` is frontmost (`app_active` on WezTerm), look up the focused WezTerm pane's tag in `remote-tabs.json` (auto-populating via `attached_tab` if untagged on an active SSH TTY) so `remote_panel_rows()` marks the active `gpubox` tmux pane `focused: True` and updates `last_focus` (clearing the blue `unseen` dot).
   - `raise_remote()`:
     - If matched tab is a WezTerm pane: if its TTY runs a plain shell (`zsh`/`bash`), re-send `attach_command + "\n"`; otherwise call `host.select(row["pane"])`; then `wezterm_cli.activate_pane(pane_id)`.
     - If no tab is attached yet and target terminal is WezTerm (`host.terminal == "wezterm"`, or `"auto"` when WezTerm is frontmost / configured): spawn a new tab in the focused WezTerm window (or `--new-window` if none), tag it in `remote-tabs.json`, send `attach_command + "\n"`, and activate WezTerm.
3. **Verify Stage 1 live with `gpubox`:**
   - Confirm all `gpubox` rows appear in panel, hover peek shows `tmux capture-pane`, viewing a pane in WezTerm marks it focused and clears `unseen`, clicking another `gpubox` row switches `tmux` window/pane inside WezTerm and brings WezTerm to the front, and clicking an unattached `tmux` session opens a new WezTerm tab.

### Stage 2 — Backend Refactor & Standalone Daemon Loop (Works Without iTerm2 Running)

> **Status 2026-12-22:** Step 1 is done. `daemon.py` has no `iterm2` calls; it passes session IDs to a `TerminalBackend`.
> The protocol in `base.py` differs from the sketch in Section 4.1: job details are read one by one with `get(sid, field)`,
> because each iTerm2 variable costs a request.
>
> Phase 0 check on `wezterm 20261121-002403-ee6f3044`: `spawn` into `agent-hover-parked`, `move-pane-to-new-tab` in both
> directions, `activate-pane` and `get-text` on a parked pane work. The pane keeps its ID, the active workspace and the
> focused pane do not change, and `activate-pane` does not take the focus from iTerm2.

1. Extract `agent_hover/backends/base.py` and `iterm2_backend.py` from `daemon.py` (verify zero regressions on existing `pytest` suite).
2. Replace `iterm2.run_until_complete(..., retry=True)` outer block with an async daemon loop that runs `remote` host watchers + `panel.json` updates + `requests/` handling even when iTerm2 is quit, connecting/reconnecting to iTerm2 (or WezTerm) in the background when present.
3. Update `run.sh supervise` (`pgrep -x iTerm2 || pgrep -x wezterm-gui`) and `run.sh doctor`.

### Stage 3 — Full Local Agent Tabs in WezTerm (`wezterm_backend.py`, Hooks, Parking, `agent-bus`)

> **Status 2026-12-22:** Steps 1 and 2 are done. The daemon does not use `wezterm_backend.py` yet: there is no `"terminal"`
> setting for local tabs, and the hooks (step 3) do not know `wz-*` IDs. iTerm2 stays the local terminal.
>
> Differences from Sections 3 and 4.1:
> - A window whose selected tab is not known counts all its tabs as selected, so none of them parks. Section 3.4 used the
>   first tab, which could hide the tab on the screen.
> - A pane that moves gets a new tab ID, so the selected tab is remembered by pane.
> - An agent counts as the tab's job only in the foreground, or as a parent of the foreground job.
> - Unbury uses the old window, then the front window. The old workspace is not saved.
>
> Not tested: two WezTerm windows on the screen, and `activate-pane` on a tab in another workspace.

1. **Live CLI smoke test (30 min):** Verify `move-pane-to-new-tab --new-window --workspace agent-hover-parked`, `is_active` across multi-tab windows, `activate-pane` focus behavior when another app is frontmost, and CLI latency.
2. **Implement `wezterm_backend.py`:** `snapshot` (`REAL_HOME` socket, `file://` `cwd` decode, `last_selected_tab[window_id]`, TTY `ps` tree lookup), `bury`, `unbury`, `activate`, `get_screen`, `send_text` (`--no-paste`), `create_tab`, `close`.
3. **Hooks, Reopen, and `agent-bus`:**
   - `states.py` (`terminal_session_id()`, `TAB_ID_RE` in `tab_for_session` and `_panel_tab`), `hook.py`, `reopen.py`, `bus.py` (`term_slot_for`), and `agent-bus` (`delivery.py:detect_term_slot` `$WEZTERM_PANE` + `$WEZTERM_UNIX_SOCKET`).
   - Configurable `"terminal": "iterm2" | "wezterm" | "auto"` for local tab management.

### Stage 4 — Optional Lua Bridge & Upstream WezTerm CLI Enhancements

1. Optional tiny `wezterm.lua` helper (`update-status` / `format-tab-title`) for exact tab-index restoration on unbury (`act.MoveTab(index)`), unfocused multi-window active-tab reporting, and tab-bar status dots.
2. Upstream `wezterm/wezterm` CLI PRs (Section 8) to eliminate Lua helpers over time.

---

## 7. Cross-Platform Note: Windows WezTerm Compatibility

`wezterm.exe cli` on Windows speaks the **same mux RPC protocol** over Windows `AF_UNIX` sockets (`%USERPROFILE%\.local\share\wezterm\gui-sock-<pid>`, exposed via `WEZTERM_UNIX_SOCKET` and `WEZTERM_PANE`). All tab, pane, and workspace CLI commands in this plan (`list`, `list-clients`, `spawn`, `move-pane-to-new-tab --workspace`, `activate-pane`, `activate-tab`, `get-text`, `send-text --no-paste`, `kill-pane`) work on Windows WezTerm.

If `agent-hover` is ever ported to Windows, five platform differences apply:

1. **`tty_name` is `null`/empty on Windows ConPTY:** Native PowerShell/CMD panes have no `/dev/ttys*` device. Process seeding, CPU/memory usage, and SSH matching cannot join on `tty_name`; they must walk child processes of `wezterm-gui.exe` (or match by `$WEZTERM_PANE` in process environments / hook state files).
2. **WSL2 boundary:** Inside WSL2 panes, `WEZTERM_PANE` only crosses from Windows into Linux if `WSLENV` includes `WEZTERM_PANE`, and WSL processes must invoke `wezterm.exe cli` (Linux `wezterm cli` inside WSL2 cannot connect directly to a Windows host `AF_UNIX` socket).
3. **Win32 `SetForegroundWindow` focus lock:** `wezterm.exe cli activate-pane` switches the active tab inside WezTerm, but Windows blocks background daemons from stealing foreground OS window focus (flashing the taskbar button instead). A native Windows panel process handling the user's click must call `SetForegroundWindow` on the `wezterm-gui.exe` `HWND`.
4. **Windows `file://` `cwd` URIs:** WezTerm reports `"file:///C:/Users/..."`; decode with Python 3.13+ `Path.from_uri()` (not raw `urlparse().path`, which leaves a leading `"/C:/..."`).
5. **macOS-only `agent-hover` components outside the terminal backend:** `panel/AgentHoverPanel.swift` (AppKit), `CoreGraphics` `keyboard_idle_s()`, `fcntl.flock`, `ps`/`lsof`/`sysctl` (`commands.py`), `pmset` (`sleeps.py`), and `run.sh` (`launchctl`) would each need Windows counterparts.

---

## 8. Nightly Coverage & Suggested Upstream `wezterm/wezterm` Feature Requests

### 8.1 Does `wezterm@nightly` Already Have What We Need?

**Yes — 100% of Stages 1, 2, and 3 work out-of-the-box on `wezterm@nightly` (`20261121-002403-ee6f3044`), with zero upstream blocking.**

Crucially, `wezterm@nightly` is required over the old `20240203` stable tag because `tty_name` in `wezterm cli list --format json` landed *after* `20240203`:

| Capability | Stable `20240203` | Nightly `20261121` (installed) | Needed in |
|---|---|---|---|
| `tty_name` (`/dev/ttys*`) in `wezterm cli list --format json` | Missing | **Present** | Stage 1 (`ssh gpubox` match) & Stage 3 (`ps` tree) |
| `is_active`, `is_zoomed`, `cwd`, `tab_title` in `cli list` JSON | Partial | **Present** | Stage 1 & Stage 3 |
| `focused_pane_id`, `workspace`, `pid` in `cli list-clients` JSON | Partial | **Present** | Stage 1 (`focus_tag`) & Stage 3 (focus) |
| `move-pane-to-new-tab --new-window --workspace <ws>` | Present | **Present** | Stage 3 (bury/unbury) |
| `activate-pane`, `spawn`, `send-text --no-paste`, `get-text`, `kill-pane` | Present | **Present** | Stage 1 & Stage 3 |
| `tab_is_active` & `tab_index` in `cli list` JSON | Missing | Missing | Stage 4 polish only |
| `wezterm cli move-tab` / `--index` on `move-pane-to-new-tab` | Missing | Missing | Stage 4 polish only |
| `user_vars` in `cli list` JSON | Missing | Missing | Stage 4 polish only |

### 8.2 Upstream `wezterm/wezterm` Status & Suggested Feature Requests / PRs

- **Repository status (`github.com/wezterm/wezterm`):** Active commits on `main` with automated nightly builds, while formal tagged releases lag (`Next Release 2026-?` milestone). Because the issue backlog is large, standalone feature-request issues often sit unreviewed, whereas **small, additive Rust PRs to `wezterm/src/cli/` and `mux/`** have a strong chance of merging.
- **Suggested upstream feature requests / PR specs (Stage 4 nice-to-haves):**

  1. **FR-1: Expose `tab_index` and `tab_is_active` in `wezterm cli list --format json`**
     - *Problem:* `CliListResult` (`is_active`) currently reports whether a pane is active *within its tab* (`PaneInformation.is_active`), so every single-pane tab reports `"is_active": true`. `list-clients` only reports the single globally `focused_pane_id`, leaving no CLI way to query which tab is currently selected in an unfocused secondary window (`TabInformation.is_active`), or the tab's 0-based `tab_index`.
     - *Proposal:* Add two additive fields to `CliListResult` in `mux` / `wezterm/src/cli/list.rs` (~15 lines of Rust, fully backward-compatible):
       ```json
       "tab_index": 2,
       "tab_is_active": true
       ```
  2. **FR-2: Add `wezterm cli move-tab` (and optional `--index` on `move-pane-to-new-tab`)**
     - *Problem:* `wezterm.action.MoveTab(index)` and `MoveTabRelative(offset)` exist only as GUI key actions in Lua; `wezterm cli` cannot reorder tabs or restore a moved pane to its previous tab-bar position.
     - *Proposal:* Add `wezterm cli move-tab [--tab-id <TAB_ID> | --pane-id <PANE_ID>] --index <INDEX>` (and optional `--index <INDEX>` on `wezterm cli move-pane-to-new-tab`) backed by a small mux codec PDU reordering `MuxWindow`'s tab list.
  3. **FR-3: Include `user_vars` in `wezterm cli list --format json`**
     - *Problem:* Programs and shells emit `OSC 1337 SetUserVar` metadata stored in `pane.copy_user_vars()` (accessible in Lua via `pane:get_user_vars()`), but `wezterm cli list --format json` omits `user_vars`.
     - *Proposal:* Serialize `user_vars: BTreeMap<String, String>` on each pane object in `wezterm cli list --format json` (or behind `--include-user-vars` if payload size is a concern).
  4. **FR-4: Add `--no-raise-window` to `wezterm cli activate-pane` / `activate-tab`**
     - *Problem:* External window/tab managers restoring a window's previously active tab in the background want to switch the selected mux tab without raising the OS GUI window or stealing OS focus from another application.
     - *Proposal:* Add `--no-raise-window` to `activate-pane` and `activate-tab` so only mux tab/pane selection updates without triggering GUI window focus/raise.

- **Not worth upstreaming:** Windowless iTerm2-style buried pools (conflicts with WezTerm's `Workspace -> Window -> Tab -> Pane` mux model; workspace parking suffices) and native crash scrollback restoration (handled by WezTerm's `resurrect.wezterm` plugin ecosystem).
