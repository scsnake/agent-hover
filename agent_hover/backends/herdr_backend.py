"""Local Herdr terminal backend (`HerdrBackend`) and hybrid host-terminal wrapper (`HybridBackend`).

`HerdrBackend` talks directly to local Herdr Unix sockets (`session.snapshot`, `pane.process_info`,
`pane.read`, `pane.send_text`, `agent.focus` / `pane.focus`, `pane.close`, `events.subscribe`),
mapping Herdr's `completion_seq` to `agent-hover`'s unseen `done` state and `agent_session` to
exact local transcript/quota/`agent-bus` records. `bury` and `unbury` are safe no-ops because
Herdr manages workspaces and tabs in its own sidebar.

`HybridBackend` composes `ITerm2Backend` or `WezTermBackend` with `HerdrBackend`:
- skips listing any host tab whose foreground process is the `herdr` TUI client so the host tab
  never duplicates the panes inside Herdr;
- forwards panel clicks (`activate`) on `hd-*` panes to both Herdr (`agent.focus` / `pane.focus`)
  and the host iTerm2/WezTerm tab displaying the `herdr` client;
- translates focus on a host `herdr` client tab into `FocusState(herdr_focused_sid, True)` so
  viewing a pane inside Herdr clears its blue "New" dot automatically.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import re
import shlex
import subprocess
import time
from pathlib import Path
from typing import Any

from agent_hover import agents, herdr_cli, states, wezterm_cli
from agent_hover.backends.base import FocusState, PaneInfo

HERDR_CLIENT_NAMES = frozenset({"herdr", "herdr.exe"})
ITERM2_BUNDLES = frozenset({"com.googlecode.iterm2", "com.googlecode.iterm2.private"})
KNOWN_TERMINAL_BUNDLES = frozenset({
    "com.googlecode.iterm2",
    "com.googlecode.iterm2.private",
    "com.github.wez.wezterm",
    "com.mitchellh.ghostty",
    "com.apple.Terminal",
    "org.alacritty",
    "net.kovidgoyal.kitty",
})
_TERMINAL_PROCS: tuple[tuple[str, str], ...] = (
    ("iTerm2", "com.googlecode.iterm2"),
    ("wezterm-gui", "com.github.wez.wezterm"),
    ("ghostty", "com.mitchellh.ghostty"),
    ("Terminal", "com.apple.Terminal"),
    ("alacritty", "org.alacritty"),
    ("kitty", "net.kovidgoyal.kitty"),
)
METADATA_RENEW_S = 30.0
MAX_TRANSIENT_SOCK_FAILURES = 2
MAX_STANDALONE_LOSS_FAILURES = 3
BLOCKER_SCREEN_COOLDOWN_S = 3.0
_BLOCKER_LINES = 12


def _screen_question(lines: list[str] | tuple[str, ...]) -> str | None:
    """Extract compact question preview from the bottom non-empty lines of a blocked Herdr pane."""
    non_empty = [ln.rstrip() for ln in (lines or ()) if isinstance(ln, str) and ln.strip()]
    if not non_empty:
        return None
    text = "\n".join(re.sub(r" {3,}", "  ", ln) for ln in non_empty[-_BLOCKER_LINES:])[-1500:].strip()
    return text or None


class HerdrError(RuntimeError):
    """Local Herdr server refused a request, timed out, or is not running."""


_HERDR_NON_CLIENT_SUBCMDS = frozenset({
    "server", "status", "update", "completion", "channel", "config",
    "machine", "api", "workspace", "worktree", "tab", "notification",
    "agent", "pane", "integration",
})
_HERDR_ONE_SHOT_FLAGS = frozenset({"--version", "-v", "--help", "-h", "--skill", "--default-config"})
_HERDR_VALUE_FLAGS = frozenset({"--session", "--remote", "--machine", "--remote-keybindings"})
_ENV_VALUE_FLAGS = frozenset({"-u", "--unset", "-C", "--chdir", "-S", "--split-string"})
_HD_SSH_PASSTHROUGH_FLAGS = frozenset({
    "-t", "-tt", "-T", "-x", "-X", "-A", "-a", "-v", "-q", "-4", "-6", "-C", "--allow-nested",
})
_HD_SSH_SESSION_RE = re.compile(r"^[A-Za-z0-9._:@=-]+$")


def _split_cmdline(cmdline: str | None) -> list[str]:
    if not isinstance(cmdline, str) or not cmdline.strip():
        return []
    try:
        return shlex.split(cmdline)
    except ValueError:
        return cmdline.split()


def _unwrap_cmd_words(cmdline: str | None, *, allow_shell: bool = False) -> tuple[str, list[str]] | None:
    """Strip leading env assignments, `env`/`nohup`/`command`/`exec`, and optional shell interpreter."""
    words = _split_cmdline(cmdline)
    idx = 0
    n = len(words)
    while idx < n:
        tok = words[idx]
        if "=" in tok and not tok.startswith("-"):
            idx += 1
            continue
        base = tok.rsplit("/", 1)[-1]
        low = base.lower()
        if low == "env":
            idx += 1
            while idx < n:
                etok = words[idx]
                if etok == "--":
                    idx += 1
                    break
                if etok in _ENV_VALUE_FLAGS:
                    idx += 2
                    continue
                if etok.startswith("-") or "=" in etok:
                    idx += 1
                    continue
                break
            continue
        if low == "nohup":
            idx += 1
            continue
        if low == "command":
            idx += 1
            while idx < n and words[idx].startswith("-") and words[idx] not in ("-v", "-V"):
                if words[idx] == "--":
                    idx += 1
                    break
                idx += 1
            continue
        if low == "exec":
            idx += 1
            while idx < n and words[idx].startswith("-"):
                if words[idx] == "--":
                    idx += 1
                    break
                if words[idx] == "-a":
                    idx += 2
                    continue
                idx += 1
            continue
        if allow_shell and base.lstrip("-") in wezterm_cli.SHELL_NAMES:
            if idx + 1 < n and not words[idx + 1].startswith("-"):
                idx += 1
                continue
        return low, words[idx + 1:]
    return None


def _herdr_argv_tail(cmdline: str | None) -> list[str] | None:
    """Return arguments after the `herdr` executable in `cmdline`, or None if `cmdline` is not `herdr`."""
    unwrapped = _unwrap_cmd_words(cmdline, allow_shell=False)
    if unwrapped is None:
        return None
    base, tail = unwrapped
    if base in HERDR_CLIENT_NAMES or base.startswith("herdr-"):
        return tail
    return None


def _hd_ssh_argv_tail(cmdline: str | None) -> list[str] | None:
    """Return arguments after the `hd-ssh` wrapper script in `cmdline`, or None if not `hd-ssh`."""
    unwrapped = _unwrap_cmd_words(cmdline, allow_shell=True)
    if unwrapped is None:
        return None
    base, tail = unwrapped
    if base in ("hd-ssh", "hd-ssh.sh"):
        return tail
    return None


def _is_hd_ssh_invocation(cmdline: str | None) -> bool:
    """True when `cmdline` is any `hd-ssh` wrapper invocation (Herdr, `--shell`, or `--cmd`)."""
    return _hd_ssh_argv_tail(cmdline) is not None


def _remote_target_matches(
    rem_target: str,
    rem_session: str,
    target: str | None,
    session: str | None,
) -> bool:
    if session is not None:
        want_sess = (session.strip() or "default")
        if rem_session != want_sess:
            return False
    if target is None:
        return True
    want_raw = target.strip()
    got_raw = rem_target.strip()
    want_user, want_at, want_host = want_raw.rpartition("@")
    got_user, got_at, got_host = got_raw.rpartition("@")
    if want_host.lower() != got_host.lower():
        return False
    if want_at and got_at:
        return want_user == got_user
    if want_at and not got_at:
        return want_user == (os.environ.get("USER") or "")
    if got_at and not want_at:
        local_user = os.environ.get("USER") or ""
        return bool(local_user) and got_user == local_user
    return True


def is_remote_herdr_client_cmdline(
    cmdline: str | None,
    target: str | None = None,
    session: str | None = None,
) -> bool:
    """True when `cmdline` is an interactive `herdr --remote <target> [--session <name>]` client."""
    tail = _herdr_argv_tail(cmdline)
    if not tail:
        return False
    rem_target: str | None = None
    rem_session = "default"
    i = 0
    while i < len(tail):
        tok = tail[i]
        low = tok.lower()
        if low in ("--machine",) or low.startswith("--machine=") or low in _HERDR_ONE_SHOT_FLAGS:
            return False
        if low == "--remote" and i + 1 < len(tail):
            rem_target = tail[i + 1].strip()
            i += 2
            continue
        if tok.startswith("--remote="):
            rem_target = tok.split("=", 1)[1].strip()
            i += 1
            continue
        if low == "--session" and i + 1 < len(tail):
            rem_session = tail[i + 1].strip() or "default"
            i += 2
            continue
        if low.startswith("--session="):
            rem_session = tok.split("=", 1)[1].strip() or "default"
            i += 1
            continue
        if low in _HERDR_VALUE_FLAGS and i + 1 < len(tail):
            i += 2
            continue
        if not tok.startswith("-") and low in _HERDR_NON_CLIENT_SUBCMDS:
            return False
        i += 1
    if not rem_target:
        return False
    return _remote_target_matches(rem_target, rem_session, target, session)


def is_hd_ssh_client_cmdline(
    cmdline: str | None,
    target: str | None = None,
    session: str | None = None,
) -> bool:
    """True when `cmdline` is an `hd-ssh <target> [session]` wrapper in Herdr attach mode."""
    tail = _hd_ssh_argv_tail(cmdline)
    if not tail:
        return False
    i = 0
    n = len(tail)
    while i < n and tail[i].startswith("-"):
        tok = tail[i]
        if tok in ("-h", "--help"):
            return False
        if tok in _HD_SSH_PASSTHROUGH_FLAGS:
            i += 1
            continue
        if tok == "--remote-keybindings":
            if i + 1 >= n:
                return False
            i += 2
            continue
        if tok.startswith("--remote-keybindings="):
            i += 1
            continue
        return False
    if i >= n:
        return False
    rem_target = tail[i].strip()
    if not rem_target:
        return False
    rest = tail[i + 1:]
    if not rest:
        rem_session = "default"
    elif rest[0] in ("--shell", "--no-herdr", "--no-tmux", "--cmd"):
        return False
    elif rest[0] == "--session":
        if len(rest) != 2:
            return False
        sess_arg = rest[1].strip()
        if sess_arg.startswith("-"):
            return False
        rem_session = sess_arg or "default"
    elif len(rest) == 1 and not rest[0].startswith("-") and _HD_SSH_SESSION_RE.fullmatch(rest[0]):
        rem_session = rest[0]
    else:
        return False
    return _remote_target_matches(rem_target, rem_session, target, session)


def _herdr_client_session_name(job_name: str | None, cmdline: str | None = None) -> str | None:
    """Return local Herdr session name (`'default'` or `<name>`) when `(job_name, cmdline)` is a local
    Herdr TUI client, or `None` when it is not (e.g. `herdr server`, `herdr --remote`, `herdr api`)."""
    base = (job_name or "").strip().rsplit("/", 1)[-1].lower()
    is_herdr_name = base in HERDR_CLIENT_NAMES or base.startswith("herdr-")
    tail = _herdr_argv_tail(cmdline)
    if not is_herdr_name and tail is None:
        if cmdline and wezterm_cli.command_job_name(cmdline).lower() in HERDR_CLIENT_NAMES:
            is_herdr_name = True
        else:
            return None
    if tail is None:
        return "default" if is_herdr_name else None
    sess_name = "default"
    pos: list[str] = []
    i = 0
    while i < len(tail):
        tok = tail[i]
        low = tok.lower()
        if low in ("--remote", "--machine") or low.startswith(("--remote=", "--machine=")):
            return None
        if low in _HERDR_ONE_SHOT_FLAGS:
            return None
        if low == "--session" and i + 1 < len(tail):
            sess_name = tail[i + 1].strip() or "default"
            i += 2
            continue
        if low.startswith("--session="):
            sess_name = tok.split("=", 1)[1].strip() or "default"
            i += 1
            continue
        if low in _HERDR_VALUE_FLAGS:
            i += 2
            continue
        if low.startswith("--remote-keybindings="):
            i += 1
            continue
        if tok.startswith("-"):
            i += 1
            continue
        pos.append(tok)
        i += 1
    if not pos:
        return sess_name
    if len(pos) >= 2 and pos[0].lower() == "session" and pos[1].lower() == "attach":
        return (pos[2].strip() if len(pos) >= 3 and pos[2].strip() else sess_name)
    return None


def _is_herdr_client_job(job_name: str | None, cmdline: str | None = None) -> bool:
    return _herdr_client_session_name(job_name, cmdline) is not None


def _pick_foreground_process(proc_info: dict[str, Any]) -> tuple[int | None, str, str, str]:
    """Extract `(job_pid, job_name, process_title, command_line)` from Herdr `PaneProcessInfo`."""
    fg_list = [p for p in (proc_info.get("foreground_processes") or ()) if isinstance(p, dict)]
    valid: list[tuple[int, str, str]] = []
    for p in fg_list:
        pid = p.get("pid")
        if not (isinstance(pid, int) and not isinstance(pid, bool) and pid > 0):
            continue
        name = str(p.get("name") or "").strip()
        argv = p.get("argv")
        cmdline = str(p.get("cmdline") or "").strip()
        if not cmdline and isinstance(argv, list) and argv:
            cmdline = " ".join(str(x) for x in argv if isinstance(x, str))
        if not name and cmdline:
            name = Path(cmdline.split()[0]).name
        valid.append((pid, name, cmdline or name))

    for pid, name, cmd in valid:
        if agents.detect_agent(name, cmd):
            job_name = wezterm_cli.command_job_name(cmd) or name
            return pid, job_name, name, cmd

    non_shells = [it for it in valid if it[1].lstrip("-") not in wezterm_cli.SHELL_NAMES]
    if non_shells:
        pid, name, cmd = non_shells[0]
        job_name = wezterm_cli.command_job_name(cmd) or name
        return pid, job_name, name, cmd

    if valid:
        pid, name, cmd = valid[-1]
        return pid, (wezterm_cli.command_job_name(cmd) or name), name, cmd

    spid = proc_info.get("shell_pid")
    if isinstance(spid, int) and not isinstance(spid, bool) and spid > 0:
        return spid, "zsh", "zsh", "zsh"
    return None, "", "", ""


class HerdrBackend:
    """`TerminalBackend` implementation backed by local Herdr Unix socket(s)."""

    name = "herdr"

    def __init__(
        self,
        sockets: list[Path] | None = None,
        *,
        home: Path | None = None,
        subscribe: bool = True,
        disconnect_on_loss: bool = False,
    ):
        self._explicit_sockets = [Path(s) for s in sockets] if sockets is not None else None
        self._home = home
        self._subscribe_enabled = subscribe
        self._disconnect_on_loss = disconnect_on_loss
        self._panes: dict[str, herdr_cli.HerdrPaneSnap] = {}
        self._focused_sid: str | None = None
        self._focused_by_server: dict[str, str | None] = {}
        self._server_by_session: dict[str, str] = {}
        self._panes_by_socket: dict[str, list[herdr_cli.HerdrPaneSnap]] = {}
        self._focused_by_socket: dict[str, tuple[str, str | None]] = {}
        self._sock_failures: dict[str, int] = {}
        self._consecutive_loss: int = 0
        self._last_refresh_mono: float = 0.0
        self._proc_cache: dict[str, dict[str, Any]] = {}
        self._tags: dict[str, str] = {}
        self._completion_seen: dict[str, int] = {}
        self._metadata_cache: dict[str, tuple[tuple[tuple[str, str | None], ...], float]] = {}
        self._blocker_q_ts: dict[str, float] = {}
        self._streams: dict[str, herdr_cli.EventStream] = {}

    @classmethod
    async def connect(cls, only_windows=(), *, sockets: list[Path] | None = None, home: Path | None = None):
        _ = only_windows
        socks = sockets if sockets is not None else herdr_cli.discover_sockets(home=home, use_cli_fallback=True)
        if not socks:
            raise HerdrError("Herdr server is not running")
        term = cls(sockets=sockets, home=home, disconnect_on_loss=True)
        await term.refresh()
        if term._consecutive_loss > 0:
            await term.close_streams()
            raise HerdrError("Herdr server socket unavailable")
        await term.refresh_focus()
        return term

    async def close_streams(self) -> None:
        streams = list(self._streams.values())
        self._streams.clear()
        for st in streams:
            await st.close()

    def consume_dirty_events(self, *, min_interval_s: float = 0.0) -> bool:
        """Return True and clear dirty flags if any subscribed Herdr socket pushed events."""
        if min_interval_s > 0 and (time.monotonic() - self._last_refresh_mono) < min_interval_s:
            return False
        fired = False
        for st in self._streams.values():
            if st.dirty.is_set():
                st.dirty.clear()
                fired = True
        return fired

    def server_id_for_session_name(self, sess_name: str | None) -> str | None:
        if not sess_name:
            return None
        return self._server_by_session.get(sess_name)

    def focused_sid_for_server(self, srv_id: str | None) -> str | None:
        if srv_id and srv_id in self._focused_by_server:
            return self._focused_by_server[srv_id]
        return None

    def _active_sockets(self) -> list[Path]:
        if self._explicit_sockets is not None:
            return [s for s in self._explicit_sockets if herdr_cli.is_owned_socket(s)]
        return herdr_cli.discover_sockets(home=self._home, use_cli_fallback=False)

    def _ensure_streams(self, socks: list[Path]) -> None:
        if not self._subscribe_enabled:
            return
        want = {os.path.realpath(str(s)): s for s in socks}
        for key in list(self._streams):
            if key not in want:
                st = self._streams.pop(key)
                asyncio.create_task(st.close())
        for key, spath in want.items():
            if key not in self._streams:
                st = herdr_cli.EventStream(spath)
                st.start()
                self._streams[key] = st

    def _pane(self, sid: str) -> herdr_cli.HerdrPaneSnap:
        p = self._panes.get(sid)
        if p is None:
            raise LookupError(f"no Herdr pane {sid}")
        return p

    @staticmethod
    def _socket_session_name(sock: Path) -> str:
        parts = sock.parts
        if len(parts) >= 3 and parts[-3] == "sessions" and parts[-1] == "herdr.sock":
            return parts[-2]
        return "default"

    async def refresh(self) -> None:
        self._last_refresh_mono = time.monotonic()
        socks = self._active_sockets()
        self._ensure_streams(socks)
        self._proc_cache.clear()
        active_real = {os.path.realpath(str(s)): s for s in socks}
        for dead_sock in [k for k in self._panes_by_socket if k not in active_real]:
            self._panes_by_socket.pop(dead_sock, None)
            self._focused_by_socket.pop(dead_sock, None)
            self._sock_failures.pop(dead_sock, None)
        if not socks:
            self._panes = {}
            self._focused_sid = None
            self._focused_by_server = {}
            self._server_by_session = {}
            if self._disconnect_on_loss:
                self._consecutive_loss += 1
                if self._consecutive_loss >= MAX_STANDALONE_LOSS_FAILURES:
                    raise HerdrError("Herdr server stopped")
            return
        req_started_ts = time.time()
        extra = [a for a in agents.AGENTS if a not in ("claude", "codex", "agy")]
        results = await asyncio.gather(
            *(herdr_cli.socket_rpc(s, "session.snapshot", {}, timeout=0.8) for s in socks),
            return_exceptions=True,
        )
        merged: dict[str, herdr_cli.HerdrPaneSnap] = {}
        fresh_sids: set[str] = set()
        focused: str | None = None
        focused_by_srv: dict[str, str | None] = {}
        srv_by_sess: dict[str, str] = {}
        any_ok = False
        for sock, res in zip(socks, results):
            skey = os.path.realpath(str(sock))
            srv_id = states.herdr_server_id(sock) or ""
            sess_label = self._socket_session_name(sock)
            snap = res.get("snapshot") if isinstance(res, dict) else None
            is_fresh = False
            if isinstance(snap, dict):
                proto = snap.get("protocol")
                if isinstance(proto, int) and not isinstance(proto, bool) and proto < herdr_cli.MIN_PROTOCOL:
                    self._panes_by_socket.pop(skey, None)
                    self._focused_by_socket.pop(skey, None)
                    continue
                any_ok = True
                is_fresh = True
                self._sock_failures[skey] = 0
                panes, f_sid = herdr_cli.parse_snapshot(snap, sock, extra_agents=extra)
                self._panes_by_socket[skey] = panes
                self._focused_by_socket[skey] = (srv_id, f_sid)
            else:
                fails = self._sock_failures.get(skey, 0) + 1
                self._sock_failures[skey] = fails
                if fails <= MAX_TRANSIENT_SOCK_FAILURES and skey in self._panes_by_socket:
                    panes = self._panes_by_socket[skey]
                    srv_id, f_sid = self._focused_by_socket.get(skey, (srv_id, None))
                else:
                    self._panes_by_socket.pop(skey, None)
                    self._focused_by_socket.pop(skey, None)
                    continue
            if srv_id:
                srv_by_sess[sess_label] = srv_id
                focused_by_srv[srv_id] = f_sid
            for p in panes:
                merged[p.sid] = p
                if is_fresh:
                    fresh_sids.add(p.sid)
            if focused is None and f_sid is not None:
                focused = f_sid
        if any_ok:
            self._consecutive_loss = 0
        elif self._disconnect_on_loss:
            self._consecutive_loss += 1
            if self._consecutive_loss >= MAX_STANDALONE_LOSS_FAILURES:
                raise HerdrError("Herdr server unreachable")
        self._panes = merged
        self._focused_sid = focused
        self._focused_by_server = focused_by_srv
        self._server_by_session = srv_by_sess
        live_sids = set(merged)
        for dead in [k for k in self._completion_seen if k not in live_sids]:
            self._completion_seen.pop(dead, None)
        for dead in [k for k in self._metadata_cache if k not in live_sids]:
            self._metadata_cache.pop(dead, None)
        for dead in [k for k in self._blocker_q_ts if k not in live_sids]:
            self._blocker_q_ts.pop(dead, None)
        self._sync_states(only_sids=fresh_sids, req_started_ts=req_started_ts)
        await self._populate_waiting_questions(fresh_sids)

    async def _populate_waiting_questions(self, only_sids: set[str] | None = None) -> None:
        """Read pane screen text for local Herdr `herdr_sync` WAITING panes (refreshed after cooldown)."""
        now_m = time.monotonic()
        targets: list[tuple[str, dict[str, Any]]] = []
        for sid in (self._panes if only_sids is None else (s for s in only_sids if s in self._panes)):
            rec = states.read_state(sid)
            if not isinstance(rec, dict) or rec.get("state") != states.WAITING:
                self._blocker_q_ts.pop(sid, None)
                continue
            if rec.get("event") != "herdr_sync":
                continue
            last_try = self._blocker_q_ts.get(sid)
            if last_try is not None and (now_m - last_try) < BLOCKER_SCREEN_COOLDOWN_S:
                continue
            self._blocker_q_ts[sid] = now_m
            targets.append((sid, rec))
        if not targets:
            return
        screens = await asyncio.gather(*(self.screen(sid) for sid, _ in targets), return_exceptions=True)
        for (sid, rec), scr in zip(targets, screens):
            if isinstance(scr, BaseException) or not isinstance(scr, list):
                continue
            question = _screen_question(scr)
            if not question:
                continue
            latest = states.read_state(sid)
            if (
                isinstance(latest, dict)
                and latest.get("ts") == rec.get("ts")
                and latest.get("event") == "herdr_sync"
                and latest.get("state") == states.WAITING
                and latest.get("question") != question
            ):
                states.write_state(sid, {**latest, "question": question})

    def _sync_states(
        self,
        now: float | None = None,
        *,
        only_sids: set[str] | None = None,
        req_started_ts: float | None = None,
    ) -> None:
        """Reconcile Herdr's structured `agent`, `agent_status`, `agent_session`, and `completion_seq`
        into `states` files without overwriting fresher hook-captured `waiting` prompts."""
        ts = time.time() if now is None else float(now)
        snap_start = ts if req_started_ts is None else float(req_started_ts)
        for sid, p in self._panes.items():
            if only_sids is not None and sid not in only_sids:
                continue
            prev = states.read_state(sid)
            prev_seq = self._completion_seen.get(sid)
            if p.completion_seq is not None:
                self._completion_seen[sid] = p.completion_seq
            seq_bumped = (
                p.completion_seq is not None
                and prev_seq is not None
                and p.completion_seq > prev_seq
            )
            if not p.agent:
                # Agent exited inside this Herdr pane: retire any seeded/herdr record cleanly.
                if isinstance(prev, dict) and prev.get("state") != states.ENDED and prev.get("event") in ("seed", "herdr_sync"):
                    states.write_state(sid, {**prev, "state": states.ENDED, "event": "herdr_end", "detail": "", "ts": ts})
                continue

            mapped_state = herdr_cli.map_agent_status(p.agent_status)
            if seq_bumped and mapped_state in (states.IDLE, states.DONE, None):
                mapped_state = states.DONE

            prev_ev = prev.get("event") if isinstance(prev, dict) else None
            prev_herdr_owned = prev_ev in (None, "seed", "herdr_sync", "herdr_end")
            prev_ts_val = prev.get("ts") if isinstance(prev, dict) and isinstance(prev.get("ts"), (int, float)) else 0.0
            prev_hook_newer = (not prev_herdr_owned) and prev_ts_val >= snap_start
            session_replaced = (
                isinstance(prev, dict)
                and bool(p.agent_session_id)
                and bool(prev.get("agent_session"))
                and p.agent_session_id != prev.get("agent_session")
                and not prev_hook_newer
            )
            if prev is None or prev.get("agent") != p.agent or prev.get("state") == states.ENDED or session_replaced:
                init_state = mapped_state or states.IDLE
                rec: dict[str, Any] = {
                    "iterm": sid,
                    "agent": p.agent,
                    "state": init_state,
                    "detail": "blocked" if init_state == states.WAITING else "",
                    "event": "herdr_sync",
                    "ts": ts,
                    "agent_session": p.agent_session_id,
                    "cwd": p.cwd or (prev or {}).get("cwd") or "",
                }
                if p.agent_session_path:
                    rec["transcript"] = p.agent_session_path
                states.write_state(sid, rec)
                continue

            updated = dict(prev)
            changed = False
            if p.agent_session_id and not updated.get("agent_session"):
                updated["agent_session"] = p.agent_session_id
                changed = True
            if p.agent_session_path and not updated.get("transcript"):
                updated["transcript"] = p.agent_session_path
                changed = True
            if p.cwd and updated.get("cwd") != p.cwd:
                updated["cwd"] = p.cwd
                changed = True

            # Preserve authoritative hook states (e.g. Claude PermissionRequest with question text),
            # while treating Herdr's real-time PTY/OSC detection as authoritative for Codex panes
            # (where `codex app-server` hooks frequently drop or mis-route) and propagating
            # completion_seq bumps, unhooked TUI blockers, and herdr_sync transitions.
            herdr_owned = updated.get("event") in (None, "seed", "herdr_sync")
            herdr_authoritative = herdr_owned or p.agent == "codex"
            codex_limit_wait = (
                p.agent == "codex"
                and updated.get("event") == "codex_turn_end"
                and updated.get("state") == states.WAITING
            )
            prev_ts = updated.get("ts") if isinstance(updated.get("ts"), (int, float)) else 0.0
            hook_fresh = not herdr_owned and (ts - prev_ts) < 3.0
            active_now = (
                mapped_state == states.WORKING
                or (hook_fresh and updated.get("state") == states.WORKING and p.agent != "codex")
            )
            if (
                seq_bumped
                and not active_now
                and mapped_state != states.WAITING
                and updated.get("state") != states.WAITING
            ):
                updated.update(state=states.DONE, detail="", event="herdr_sync", ts=ts)
                updated.pop("question", None)
                updated.pop("resets_at", None)
                updated.pop("reset_notified", None)
                changed = True
            elif mapped_state == states.WAITING and updated.get("state") != states.WAITING and not hook_fresh:
                updated.update(state=states.WAITING, detail="blocked", event="herdr_sync", ts=ts)
                updated.pop("question", None)
                changed = True
            elif herdr_authoritative and mapped_state and mapped_state != updated.get("state"):
                # Do not downgrade an unseen DONE back to IDLE, do not clear a Codex rollout
                # usage-limit/error wait until Herdr observes a new WORKING turn, and do not
                # clobber a fresh hook WAITING prompt with a conflicting snapshot.
                keep_done = updated.get("state") == states.DONE and mapped_state == states.IDLE
                keep_limit_wait = codex_limit_wait and (mapped_state != states.WORKING or hook_fresh or prev_hook_newer)
                keep_fresh_hook_wait = (
                    (not codex_limit_wait)
                    and (hook_fresh or prev_hook_newer)
                    and updated.get("state") == states.WAITING
                )
                if keep_fresh_hook_wait and seq_bumped and prev_seq is not None:
                    self._completion_seen[sid] = prev_seq
                if not (keep_done or keep_limit_wait or keep_fresh_hook_wait):
                    updated.update(
                        state=mapped_state,
                        detail="blocked" if mapped_state == states.WAITING else "",
                        event="herdr_sync",
                        ts=ts,
                    )
                    if mapped_state != states.WAITING:
                        updated.pop("question", None)
                        updated.pop("resets_at", None)
                        updated.pop("reset_notified", None)
                    changed = True
            if changed:
                states.write_state(sid, updated)

    async def sync_bus_metadata(
        self,
        bus_info: dict[str, dict[str, Any]],
        *,
        enabled: bool = True,
        now_mono: float | None = None,
    ) -> None:
        """Optionally mirror `@node`, team name, and open task count onto local Herdr panes."""
        if not self._panes:
            return
        now_m = time.monotonic() if now_mono is None else float(now_mono)
        pending: list[tuple[str, tuple[tuple[str, str | None], ...], Any]] = []
        for sid, p in self._panes.items():
            entry = bus_info.get(sid) if enabled else None
            tokens = herdr_cli.build_bus_metadata_tokens(entry)
            sig = tuple(sorted(tokens.items()))
            has_any = any(v is not None for v in tokens.values())
            prev_cached = self._metadata_cache.get(sid)
            if prev_cached is not None and prev_cached[0] == sig:
                if not has_any or (now_m - prev_cached[1]) < METADATA_RENEW_S:
                    continue
            if prev_cached is None and not has_any:
                continue
            pending.append((sid, sig, herdr_cli.report_pane_bus_metadata(p.sock_path, p.pane_id, entry)))
        if not pending:
            return
        results = await asyncio.gather(*(item[2] for item in pending), return_exceptions=True)
        for (sid, sig, _), res in zip(pending, results):
            if res is True:
                self._metadata_cache[sid] = (sig, now_m)

    async def refresh_focus(self) -> FocusState:
        front_bid = await asyncio.to_thread(wezterm_cli.frontmost_bundle_id)
        term_front = front_bid in KNOWN_TERMINAL_BUNDLES
        return FocusState(self._focused_sid, term_front)

    def window_ids(self) -> list[str]:
        return list(dict.fromkeys(f"{p.server_id}:{p.workspace_id}" for p in self._panes.values()))

    def tab_counts(self) -> dict[str, int]:
        tabs: dict[str, set[str]] = {}
        for p in self._panes.values():
            tabs.setdefault(f"{p.server_id}:{p.workspace_id}", set()).add(p.tab_id)
        return {w: len(t) for w, t in tabs.items()}

    def panes(self) -> list[PaneInfo]:
        grouped: dict[str, dict[str, list[herdr_cli.HerdrPaneSnap]]] = {}
        for p in self._panes.values():
            wkey = f"{p.server_id}:{p.workspace_id}"
            grouped.setdefault(wkey, {}).setdefault(p.tab_id, []).append(p)
        out: list[PaneInfo] = []
        for wkey, tabs in grouped.items():
            for t_idx, (tid, plist) in enumerate(tabs.items()):
                selected = any(x.tab_active or x.focused for x in plist)
                for p_idx, p in enumerate(plist):
                    out.append(PaneInfo(
                        sid=p.sid,
                        window_id=wkey,
                        tab_id=tid,
                        tab_index=t_idx,
                        pane_index=p_idx,
                        pane_count=len(plist),
                        selected=selected,
                    ))
        return out

    def session_ids(self, managed: bool = True, minimized: bool = True) -> list[str]:
        _ = (managed, minimized)
        return list(self._panes)

    def buried(self) -> list[str]:
        return []

    async def alone(self, sid: str) -> bool:
        await self.refresh()
        p = self._panes.get(sid)
        if p is None:
            return False
        return sum(1 for x in self._panes.values() if x.server_id == p.server_id and x.tab_id == p.tab_id) == 1

    def exists(self, sid: str) -> bool:
        return sid in self._panes

    async def _process_info(self, p: herdr_cli.HerdrPaneSnap) -> dict[str, Any]:
        cached = self._proc_cache.get(p.sid)
        if cached is not None:
            return cached
        res = await herdr_cli.socket_rpc(p.sock_path, "pane.process_info", {"pane_id": p.pane_id}, timeout=0.6)
        info = res.get("process_info") if isinstance(res, dict) and isinstance(res.get("process_info"), dict) else {}
        self._proc_cache[p.sid] = info
        return info

    async def get(self, sid: str, field: str) -> Any:
        p = self._pane(sid)
        if field == "title":
            return p.title or p.workspace_label or None
        if field == "cwd":
            return p.cwd or None
        info = await self._process_info(p)
        if field == "tty":
            tty = info.get("tty")
            return tty if isinstance(tty, str) and tty else None
        job_pid, job_name, proc_title, cmdline = _pick_foreground_process(info)
        if job_pid is None and p.agent:
            return {"job_pid": None, "job_name": p.agent, "process_title": p.agent, "command_line": p.agent}[field]
        if job_pid is None:
            return None
        return {
            "job_pid": job_pid,
            "job_name": job_name,
            "process_title": proc_title,
            "command_line": cmdline,
        }[field]

    async def screen(self, sid: str) -> list[str]:
        p = self._pane(sid)
        res = await herdr_cli.socket_rpc(
            p.sock_path,
            "pane.read",
            {"pane_id": p.pane_id, "source": "recent", "lines": 60, "format": "text", "strip_ansi": True},
            timeout=1.0,
        )
        read_obj = res.get("read") if isinstance(res, dict) else None
        text = read_obj.get("text") if isinstance(read_obj, dict) else ""
        if not isinstance(text, str):
            return []
        return [ln.rstrip() for ln in text.removesuffix("\n").split("\n")]

    async def send_text(self, sid: str, text: str, broadcast: bool = True) -> None:
        _ = broadcast
        p = self._pane(sid)
        res = await herdr_cli.socket_rpc(
            p.sock_path, "pane.send_text", {"pane_id": p.pane_id, "text": text}, timeout=1.5,
        )
        if res is None:
            raise HerdrError(f"Herdr send_text failed for {sid}")

    async def focus_in_herdr(self, sid: str) -> herdr_cli.HerdrPaneSnap:
        """Focus `sid` inside its local Herdr server (`agent.focus`, falling back to workspace/tab/pane focus)."""
        p = self._pane(sid)
        focused_ok = False
        if p.agent:
            res = await herdr_cli.socket_rpc(p.sock_path, "agent.focus", {"target": p.pane_id}, timeout=1.0)
            focused_ok = res is not None
        if not focused_ok:
            await herdr_cli.socket_rpc(p.sock_path, "workspace.focus", {"workspace_id": p.workspace_id}, timeout=0.8)
            await herdr_cli.socket_rpc(p.sock_path, "tab.focus", {"tab_id": p.tab_id}, timeout=0.8)
            res = await herdr_cli.socket_rpc(p.sock_path, "pane.focus", {"pane_id": p.pane_id}, timeout=0.8)
            if res is None:
                raise HerdrError(f"Herdr focus failed for {sid}")
        self._focused_sid = sid
        return p

    async def activate(self, sid: str) -> None:
        await self.focus_in_herdr(sid)
        # In standalone mode, bring an ALREADY-RUNNING host terminal app forward (never launch a closed app).
        front = await asyncio.to_thread(wezterm_cli.frontmost_bundle_id)
        if front in KNOWN_TERMINAL_BUNDLES:
            return
        bundle = await asyncio.to_thread(_find_running_herdr_host_bundle)
        if bundle == wezterm_cli.BUNDLE_ID:
            await asyncio.to_thread(wezterm_cli.activate_app)
        elif bundle:
            await asyncio.to_thread(lambda: subprocess_open_app(bundle))

    async def close(self, sid: str) -> None:
        p = self._pane(sid)
        res = await herdr_cli.socket_rpc(p.sock_path, "pane.close", {"pane_id": p.pane_id}, timeout=1.5)
        if res is None:
            raise HerdrError(f"Herdr close failed for {sid}")
        self._panes.pop(sid, None)

    async def get_tag(self, sid: str) -> str:
        self._pane(sid)
        return self._tags.get(sid, "")

    async def set_tag(self, sid: str, tag: str) -> None:
        self._pane(sid)
        if tag:
            self._tags[sid] = tag
        else:
            self._tags.pop(sid, None)

    def front_window(self) -> str | None:
        if self._focused_sid and self._focused_sid in self._panes:
            p = self._panes[self._focused_sid]
            return f"{p.server_id}:{p.workspace_id}"
        first = next(iter(self._panes.values()), None)
        return f"{first.server_id}:{first.workspace_id}" if first is not None else None

    async def create_tab(self, window_id: str) -> str:
        srv_id, _, ws_id = str(window_id or "").partition(":")
        target = next((p for p in self._panes.values() if p.server_id == srv_id), None) or next(
            iter(self._panes.values()), None,
        )
        sock = target.sock_path if target is not None else (next(iter(self._active_sockets()), None))
        if sock is None:
            raise HerdrError("Herdr server is not running")
        eff_srv = states.herdr_server_id(sock) or srv_id
        params: dict[str, Any] = {"focus": True}
        if ws_id:
            params["workspace_id"] = ws_id
        res = await herdr_cli.socket_rpc(sock, "tab.create", params, timeout=2.0)
        root_pane = (res or {}).get("root_pane") if isinstance(res, dict) else None
        pane_id = root_pane.get("pane_id") if isinstance(root_pane, dict) else None
        sid = states.make_herdr_sid(eff_srv, pane_id) if isinstance(pane_id, str) else None
        if not sid:
            raise HerdrError("Herdr tab.create returned no pane_id")
        await self.refresh()
        return sid

    async def create_window(self) -> tuple[str, str]:
        sock = next(iter(self._active_sockets()), None)
        if sock is None:
            raise HerdrError("Herdr server is not running")
        srv_id = states.herdr_server_id(sock)
        res = await herdr_cli.socket_rpc(sock, "workspace.create", {"focus": True}, timeout=2.0)
        ws = (res or {}).get("workspace") if isinstance(res, dict) else None
        rp = (res or {}).get("root_pane") if isinstance(res, dict) else None
        ws_id = ws.get("workspace_id") if isinstance(ws, dict) else None
        pane_id = rp.get("pane_id") if isinstance(rp, dict) else None
        sid = states.make_herdr_sid(srv_id, pane_id) if (srv_id and isinstance(pane_id, str)) else None
        if not ws_id or not sid:
            raise HerdrError("Herdr workspace.create returned no workspace_id/pane_id")
        await self.refresh()
        return f"{srv_id}:{ws_id}", sid

    async def bury(self, sid: str) -> None:
        _ = sid  # Herdr manages workspaces/tabs in its own sidebar; parking is a no-op.

    async def unbury(self, sid: str, info: dict, keep_selection: bool = True) -> bool:
        _ = (sid, info, keep_selection)
        return False


def _tty_local_herdr_session(tty: str | None) -> str | None:
    """Inspect `ps` on `tty` and return the local Herdr session name (`'default'` or `<name>`) if attached."""
    if not tty:
        return None
    short = tty.removeprefix("/dev/")
    try:
        r = subprocess.run(["ps", "-t", short, "-o", "comm=,args="], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=2)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    for line in r.stdout.splitlines():
        parts = line.strip().split(None, 1)
        if not parts:
            continue
        sess = _herdr_client_session_name(parts[0], parts[1] if len(parts) > 1 else parts[0])
        if sess is not None:
            return sess
    return None


def _find_running_herdr_host_bundle() -> str | None:
    """Walk parent processes of any running local `herdr` client to identify its running terminal app."""
    try:
        r = subprocess.run(["ps", "-axo", "pid=,ppid=,comm=,args="], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    table: dict[int, tuple[int, str, str]] = {}
    client_pids: list[int] = []
    for line in r.stdout.splitlines():
        parts = line.strip().split(None, 3)
        if len(parts) < 3 or not parts[0].isdigit() or not parts[1].isdigit():
            continue
        pid, ppid, comm = int(parts[0]), int(parts[1]), parts[2]
        args = parts[3] if len(parts) > 3 else comm
        table[pid] = (ppid, comm, args)
        if _herdr_client_session_name(comm, args) is not None:
            client_pids.append(pid)
    for cpid in client_pids:
        cur = cpid
        for _ in range(16):
            row = table.get(cur)
            if row is None:
                break
            ppid, comm, _ = row
            base = comm.rsplit("/", 1)[-1].lower()
            for proc_name, bundle in _TERMINAL_PROCS:
                if base == proc_name.lower() or base.startswith("itermserver"):
                    return bundle
            if ppid <= 1 or ppid == cur:
                break
            cur = ppid
    running_comms = {row[1].rsplit("/", 1)[-1].lower() for row in table.values()}
    for proc_name, bundle in _TERMINAL_PROCS:
        if proc_name.lower() in running_comms:
            return bundle
    return None


def subprocess_open_app(bundle_id: str) -> bool:
    try:
        r = subprocess.run(
            ["open", "-b", bundle_id],
            check=False, stdin=subprocess.DEVNULL, capture_output=True, timeout=3,
        )
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


class HybridBackend:
    """Compose primary GUI terminal (`ITerm2Backend` or `WezTermBackend`) with `HerdrBackend`.

    Deduplicates host tabs running the `herdr` client, delegates `hd-*` session IDs to `herdr`,
    and forwards focus and activation between the host terminal tab and the active Herdr pane.
    """

    def __init__(self, primary, herdr: HerdrBackend):
        self.primary = primary
        self.herdr = herdr
        self.name = getattr(primary, "name", "iterm2")
        self._host_client_servers: dict[str, str | None] = {}

    @staticmethod
    def is_herdr_sid(sid: str | None) -> bool:
        return bool(isinstance(sid, str) and states.HERDR_ID_RE.fullmatch(sid))

    def is_host_client_sid(self, sid: str | None) -> bool:
        return bool(sid and sid in self._host_client_servers)

    async def close_streams(self) -> None:
        await self.herdr.close_streams()

    def consume_dirty_events(self, *, min_interval_s: float = 0.0) -> bool:
        return self.herdr.consume_dirty_events(min_interval_s=min_interval_s)

    async def _detect_host_client_tabs(self) -> dict[str, str | None]:
        if not self.herdr.session_ids():
            return {}
        found: dict[str, str | None] = {}
        for sid in self.primary.session_ids(managed=False, minimized=False):
            try:
                jname = await self.primary.get(sid, "job_name")
                cmdline = None
                if not jname or jname.lstrip("-") in wezterm_cli.SHELL_NAMES or "herdr" in str(jname).lower():
                    with contextlib.suppress(Exception):
                        cmdline = await self.primary.get(sid, "command_line")
                sess_name = _herdr_client_session_name(jname, cmdline)
                if sess_name is not None:
                    found[sid] = self.herdr.server_id_for_session_name(sess_name)
            except Exception:  # noqa: BLE001
                continue
        return found

    async def refresh(self) -> None:
        await asyncio.gather(self.primary.refresh(), self.herdr.refresh())
        self._host_client_servers = await self._detect_host_client_tabs()

    async def refresh_focus(self) -> FocusState:
        pf = await self.primary.refresh_focus()
        if pf.sid and pf.sid in self._host_client_servers:
            srv_id = self._host_client_servers[pf.sid]
            f_sid = self.herdr.focused_sid_for_server(srv_id)
            if f_sid:
                return FocusState(f_sid, pf.app_active)
        return pf

    def window_ids(self) -> list[str]:
        return self.primary.window_ids() + self.herdr.window_ids()

    def tab_counts(self) -> dict[str, int]:
        return {**self.primary.tab_counts(), **self.herdr.tab_counts()}

    def panes(self) -> list[PaneInfo]:
        prim = [p for p in self.primary.panes() if p.sid not in self._host_client_servers]
        return prim + self.herdr.panes()

    def session_ids(self, managed: bool = True, minimized: bool = True) -> list[str]:
        prim = [
            s for s in self.primary.session_ids(managed=managed, minimized=minimized)
            if s not in self._host_client_servers
        ]
        return prim + self.herdr.session_ids(managed=managed, minimized=minimized)

    def buried(self) -> list[str]:
        return self.primary.buried()

    async def alone(self, sid: str) -> bool:
        if self.is_herdr_sid(sid):
            return await self.herdr.alone(sid)
        return await self.primary.alone(sid)

    def exists(self, sid: str) -> bool:
        if self.is_herdr_sid(sid):
            return self.herdr.exists(sid)
        return sid not in self._host_client_servers and self.primary.exists(sid)

    async def get(self, sid: str, field: str) -> Any:
        if self.is_herdr_sid(sid):
            return await self.herdr.get(sid, field)
        return await self.primary.get(sid, field)

    async def screen(self, sid: str) -> list[str]:
        if self.is_herdr_sid(sid):
            return await self.herdr.screen(sid)
        return await self.primary.screen(sid)

    async def send_text(self, sid: str, text: str, broadcast: bool = True) -> None:
        if self.is_herdr_sid(sid):
            await self.herdr.send_text(sid, text, broadcast=broadcast)
            return
        await self.primary.send_text(sid, text, broadcast=broadcast)

    async def activate(self, sid: str) -> None:
        if self.is_herdr_sid(sid):
            p = await self.herdr.focus_in_herdr(sid)
            want_srv = p.server_id
            host_sid = next(
                (h for h, srv in self._host_client_servers.items() if srv == want_srv and self.primary.exists(h)),
                None,
            )
            if host_sid is not None:
                await self.primary.activate(host_sid)
                return
            # Check WezTerm too if primary is iTerm2 and the user attached Herdr inside WezTerm.
            sock, gui_pid = wezterm_cli.gui_socket_and_pid()
            if sock is not None and gui_pid is not None and self.name != "wezterm":
                wz_panes, _, _, _ = await wezterm_cli.snapshot(sock_info=(sock, gui_pid))
                for wp in wz_panes:
                    sess_name = await asyncio.to_thread(_tty_local_herdr_session, wp.tty)
                    if sess_name is not None and self.herdr.server_id_for_session_name(sess_name) == want_srv:
                        await wezterm_cli.activate_pane(wp.pane_id, sock_info=(sock, gui_pid), require_socket=True)
                        return
            return
        await self.primary.activate(sid)

    async def close(self, sid: str) -> None:
        if self.is_herdr_sid(sid):
            await self.herdr.close(sid)
            return
        await self.primary.close(sid)

    async def get_tag(self, sid: str) -> str:
        if self.is_herdr_sid(sid):
            return await self.herdr.get_tag(sid)
        return await self.primary.get_tag(sid)

    async def set_tag(self, sid: str, tag: str) -> None:
        if self.is_herdr_sid(sid):
            await self.herdr.set_tag(sid, tag)
            return
        await self.primary.set_tag(sid, tag)

    def front_window(self) -> str | None:
        return self.primary.front_window() or self.herdr.front_window()

    async def create_tab(self, window_id: str) -> str:
        if ":" in str(window_id or "") and any(
            f"{p.server_id}:{p.workspace_id}" == window_id for p in self.herdr._panes.values()
        ):
            return await self.herdr.create_tab(window_id)
        return await self.primary.create_tab(window_id)

    async def create_window(self) -> tuple[str, str]:
        return await self.primary.create_window()

    async def bury(self, sid: str) -> None:
        if self.is_herdr_sid(sid):
            return
        await self.primary.bury(sid)

    async def unbury(self, sid: str, info: dict, keep_selection: bool = True) -> bool:
        if self.is_herdr_sid(sid):
            return False
        return await self.primary.unbury(sid, info, keep_selection=keep_selection)

    async def sync_bus_metadata(self, bus_info: dict[str, dict[str, Any]], *, enabled: bool = True) -> None:
        await self.herdr.sync_bus_metadata(bus_info, enabled=enabled)
