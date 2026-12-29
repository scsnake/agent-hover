"""The WezTerm backend, on `wezterm cli` (wezterm_cli.py). The daemon does not use it yet.

WezTerm has no hidden tabs, but only the windows of the active workspace are on the screen: a
buried tab is a tab in a window of the workspace PARKED. Limits of `wezterm cli`:
- A moved tab goes to the right end of its window: the old place is not restored.
- It names the focused pane, but not the selected tab of the other windows. See _selected_tab.
- A move gives the tab a new tab ID. The pane ID stays, so the session ID does too.
"""
from __future__ import annotations

import asyncio
import dataclasses
import subprocess

from agent_hover import wezterm_cli
from agent_hover.agents import detect_agent
from agent_hover.backends.base import FocusState, PaneInfo

PARKED = "agent-hover-parked"


class WezTermError(RuntimeError):
    """WezTerm refused a command, gave no answer in time, or is gone."""


@dataclasses.dataclass(frozen=True)
class Process:
    pid: int
    ppid: int
    stat: str
    args: str

    @property
    def name(self):
        """From argv[0]: "claude", "-zsh". macOS cuts ps's comm at 16 characters."""
        return self.args.split()[0].rsplit("/", 1)[-1] if self.args.strip() else ""


def processes_by_tty():
    """"ttys018" -> its processes, zombies left out (one `ps` call, about 50 ms)."""
    try:
        r = subprocess.run(["ps", "-axo", "pid=,ppid=,stat=,tty=,args="], capture_output=True,
                           encoding="utf-8", errors="replace", timeout=5)
    except (OSError, subprocess.SubprocessError) as e:
        raise WezTermError(f"ps failed: {e!r}") from e
    out = {}
    for line in r.stdout.splitlines():
        parts = line.split(None, 4)
        if len(parts) == 5 and parts[0].isdigit() and parts[1].isdigit() and "Z" not in parts[2]:
            out.setdefault(parts[3], []).append(Process(int(parts[0]), int(parts[1]), parts[2], parts[4]))
    if not out:  # else every agent would look gone
        raise WezTermError("ps gave no processes")
    return out


def foreground_job(procs):
    """The Process that a tab "runs", from the processes on its TTY, or None.

    An agent goes first when it is in the foreground, or when a foreground job runs below it (it
    opened an editor): the outermost one, so a tool command or a nested agent does not hide it. An
    agent in the background, or stopped with Ctrl-Z, does not count: the shell has the tab."""
    by_pid = {p.pid: p for p in procs}
    front = [p for p in procs if "+" in p.stat]
    if not front:
        return next((p for p in reversed(procs) if "s" in p.stat), None)

    def chain(p):  # p and its parents on this TTY
        out = []
        while p is not None and p not in out:
            out.append(p)
            p = by_pid.get(p.ppid)
        return out

    agents = {q.pid: q for p in front for q in chain(p) if detect_agent(q.name, q.args)}
    if agents:
        return min(agents.values(), key=lambda p: len(chain(p)))
    return next((p for p in front if p.name not in wezterm_cli.SHELL_NAMES), front[-1])


class WezTermBackend:
    """See base.TerminalBackend. Bound to one WezTerm process: its pid is part of each session ID,
    so an ID from before a WezTerm restart is unknown, never another pane."""

    name = "wezterm"

    def __init__(self, sock, gui_pid, only_windows=()):
        self.sock_info = (sock, gui_pid)
        self.only_windows = only_windows
        self._panes = {}  # sid -> WezPane, by window, then in tab bar order
        self._focused, self._workspace = None, "default"
        self._last_focused = {}  # window -> the pane last seen with the focus there
        self._processes = None  # processes_by_tty(), read at most once per refresh()

    @classmethod
    async def connect(cls, only_windows=()):
        sock, gui_pid = wezterm_cli.gui_socket_and_pid()
        if sock is None:
            raise WezTermError("WezTerm is not running")
        term = cls(sock, gui_pid, only_windows)
        await term.refresh()
        await term.refresh_focus()
        return term

    async def _cli(self, *args):
        code, out = await wezterm_cli.run_cli(*args, sock_info=self.sock_info, require_socket=True)
        if code != 0:
            raise WezTermError(f"wezterm cli {args[0]} failed ({code})")
        return out

    def _pane(self, sid):
        pane = self._panes.get(sid)
        if pane is None:
            raise LookupError(f"no WezTerm pane {sid}")
        return pane

    def _visible(self, managed=False):
        return [p for p in self._panes.values() if p.workspace != PARKED
                and not (managed and self.only_windows and str(p.window_id) not in self.only_windows)]

    # --- the layout

    async def _load_panes(self):
        out = await self._cli("list", "--format", "json")
        panes = wezterm_cli.parse_list_panes(out, self.sock_info[1])
        if not panes and out.strip() != "[]":  # else every tab would look closed
            raise WezTermError("wezterm cli list: unreadable answer")
        # WezTerm lists the windows in no fixed order, but the tabs of each in tab bar order.
        self._panes = {p.sid: p for p in sorted(panes, key=lambda p: p.window_id)}

    async def _load_focus(self):
        out = await self._cli("list-clients", "--format", "json")
        self._focused, self._workspace = wezterm_cli.parse_focused_client(out, self.sock_info[1])
        pane = self._panes.get(self._focused)
        if pane is not None:
            self._last_focused[pane.window_id] = pane.sid

    async def refresh(self):
        await self._load_panes()
        self._processes = None

    async def refresh_focus(self):
        await self._load_focus()
        return FocusState(self._focused, await asyncio.to_thread(wezterm_cli.is_frontmost))

    def window_ids(self):
        return list(dict.fromkeys(str(p.window_id) for p in self._visible(managed=True)))

    def tab_counts(self):
        tabs = {}
        for p in self._visible(managed=True):
            tabs.setdefault(str(p.window_id), set()).add(p.tab_id)
        return {w: len(t) for w, t in tabs.items()}

    def _selected_tab(self, window_id):
        """The tab with the pane that last had the focus in this window, or None when not known:
        no focus seen there yet, that pane is gone, or a new tab came."""
        pane = self._panes.get(self._last_focused.get(window_id))
        return pane.tab_id if pane is not None and pane.window_id == window_id else None

    def panes(self):
        """When the selected tab of a window is not known, all its tabs count as selected: better
        to park none of them than to hide the one on the screen."""
        windows = {}
        for p in self._visible(managed=True):
            windows.setdefault(p.window_id, {}).setdefault(p.tab_id, []).append(p)
        return [PaneInfo(p.sid, str(w), str(t), i, k, len(panes), self._selected_tab(w) in (t, None))
                for w, tabs in windows.items() for i, (t, panes) in enumerate(tabs.items())
                for k, p in enumerate(panes)]

    def session_ids(self, managed=True, minimized=True):
        return [p.sid for p in self._visible(managed)]

    def buried(self):
        return [p.sid for p in self._panes.values() if p.workspace == PARKED]

    async def alone(self, sid):
        try:
            await self._load_panes()
        except WezTermError:
            return False  # not known: do not type there
        pane = self._panes.get(sid)
        return (pane is not None and pane.workspace != PARKED
                and sum(p.tab_id == pane.tab_id for p in self._panes.values()) == 1)

    def exists(self, sid):
        return sid in self._panes

    # --- one session

    async def get(self, sid, field):
        pane = self._pane(sid)
        if field in ("title", "cwd", "tty"):
            return getattr(pane, field) or None
        if self._processes is None:
            self._processes = await asyncio.to_thread(processes_by_tty)
        job = foreground_job(self._processes.get(pane.tty.removeprefix("/dev/"), []))
        if job is None:
            return None
        job_name = wezterm_cli.command_job_name(job.args) or job.name
        return {"job_pid": job.pid, "job_name": job_name, "process_title": job.name, "command_line": job.args}[field]

    async def screen(self, sid):
        out = await self._cli("get-text", "--pane-id", str(self._pane(sid).pane_id))
        return [line.rstrip() for line in out.removesuffix("\n").split("\n")]

    async def send_text(self, sid, text, broadcast=True):
        """WezTerm cannot broadcast input, so broadcast changes nothing."""
        if not await wezterm_cli.send_text(self._pane(sid).pane_id, text, sock_info=self.sock_info, require_socket=True):
            raise WezTermError(f"no text sent to {sid}")

    async def activate(self, sid):
        if not await wezterm_cli.activate_pane(self._pane(sid).pane_id, sock_info=self.sock_info, require_socket=True):
            raise WezTermError(f"{sid} not activated")

    async def close(self, sid):
        await self._cli("kill-pane", "--pane-id", str(self._pane(sid).pane_id))

    async def get_tag(self, sid):
        return wezterm_cli.load_remote_tabs().get(self._pane(sid).sid, "")

    async def set_tag(self, sid, tag):
        wezterm_cli.save_remote_tabs({**wezterm_cli.load_remote_tabs(), self._pane(sid).sid: tag})  # "": removed

    # --- new tabs

    def front_window(self):
        visible = self._visible()
        focused = next((p for p in visible if p.sid == self._focused), None)
        pane = focused or next((p for p in visible if p.workspace == self._workspace), None)
        return str(pane.window_id) if pane is not None else None

    def _new_window(self):
        """Options for a new window that the person sees."""
        return "--new-window", "--workspace", self._workspace if self._workspace != PARKED else "default"

    async def _spawn(self, *where):
        out = (await self._cli("spawn", *where)).strip()
        if not out.isdigit():
            raise WezTermError("wezterm cli spawn: no pane ID")
        await self._load_panes()
        pane = self._pane(wezterm_cli.make_sid(self.sock_info[1], int(out)))
        self._last_focused.pop(pane.window_id, None)  # WezTerm may have selected the new tab
        return pane

    async def create_tab(self, window_id):
        return (await self._spawn("--window-id", window_id)).sid

    async def create_window(self):
        pane = await self._spawn(*self._new_window())
        return str(pane.window_id), pane.sid

    # --- parking

    async def _move(self, sid, windows, new_window):
        """Move the pane to the first of these windows that takes it, else to a new window."""
        move = ("move-pane-to-new-tab", "--pane-id", str(self._pane(sid).pane_id))
        for window_id in windows:
            try:
                await self._cli(*move, "--window-id", str(window_id))
                break
            except WezTermError:  # the window closed meanwhile
                continue
        else:
            await self._cli(*move, *new_window)
        await self._load_panes()

    async def bury(self, sid):
        if self._pane(sid).workspace == PARKED:
            return
        parked = dict.fromkeys(p.window_id for p in self._panes.values() if p.workspace == PARKED)
        await self._move(sid, parked, ("--new-window", "--workspace", PARKED))

    async def unbury(self, sid, info, keep_selection=True):
        """The tab goes to the end of its old window, else of the front window ("index" is not used)."""
        await self._load_panes()
        await self._load_focus()
        if sid not in self.buried():
            return False
        before, home = self._focused, str(info.get("window", ""))
        windows = [w for w in (home, self.front_window()) if w in {str(p.window_id) for p in self._visible()}]
        await self._move(sid, dict.fromkeys(windows), self._new_window())
        if keep_selection:
            await self._load_focus()
            if self._focused == sid and before != sid and before in self._panes:
                # Tested 2026-12-22: this does not bring WezTerm in front of another app.
                await self._cli("activate-pane", "--pane-id", str(self._pane(before).pane_id))
                await self._load_focus()
        return True
