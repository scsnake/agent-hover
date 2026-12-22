"""The iTerm2 backend, on iTerm2's Python API. The only module that imports iterm2."""
from __future__ import annotations

import asyncio
import plistlib
import subprocess
from pathlib import Path

import iterm2

from agent_hover import wezterm_cli
from agent_hover.backends.base import FocusState, PaneInfo

TAG_VAR = "user.remoteTmux"  # on a local tab that the daemon opened for a remote tmux session
VARIABLES = {"job_pid": "jobPid", "job_name": "jobName", "process_title": "processTitle",
             "command_line": "commandLine", "title": "autoName", "cwd": "path", "tty": "tty"}


class ITerm2Backend:
    """See base.TerminalBackend. only_windows: manage only these windows (tests); empty = all."""

    name = "iterm2"

    def __init__(self, app, only_windows=()):
        self.app = app
        self.only_windows = only_windows
        # iTerm2's objects behind the IDs given out since the last refresh: a new tab, or one that
        # closed meanwhile, is not in the app's own list.
        self._sessions, self._windows = {}, {}

    @classmethod
    async def connect(cls, conn, only_windows=()):
        return cls(await iterm2.async_get_app(conn), only_windows)

    def _hold(self, session):
        self._sessions[session.session_id] = session
        return session.session_id

    def _session(self, sid):
        session = self._sessions.get(sid) or self.app.get_session_by_id(sid)
        if session is None:
            raise LookupError(f"no iTerm2 session {sid}")
        return session

    def _window(self, window_id):
        window = self._windows.get(window_id) or next(
            (w for w in self.app.terminal_windows if w.window_id == window_id), None)
        if window is None:
            raise LookupError(f"no iTerm2 window {window_id}")
        return window

    def _managed(self):
        return [w for w in self.app.terminal_windows if not self.only_windows or w.window_id in self.only_windows]

    # --- the layout

    async def refresh(self):
        await self.app.async_refresh()
        self._sessions.clear()
        self._windows.clear()

    async def refresh_focus(self):
        await self.app.async_refresh_focus()
        win = self.app.current_terminal_window
        tab = win.current_tab if win else None
        sid = tab.current_session.session_id if tab and tab.current_session else None
        return FocusState(sid, bool(self.app.app_active))

    def window_ids(self):
        return [w.window_id for w in self._managed()]

    def tab_counts(self):
        return {w.window_id: len(w.tabs) for w in self._managed()}

    def panes(self):
        """Uses all_sessions, so a tab with a maximized or floating pane counts as split."""
        out = []
        for w in self._managed():
            current = w.current_tab
            for i, t in enumerate(w.tabs):
                sessions = t.all_sessions
                selected = current is not None and current.tab_id == t.tab_id
                out += [PaneInfo(self._hold(s), w.window_id, t.tab_id, i, k, len(sessions), selected)
                        for k, s in enumerate(sessions)]
        return out

    def session_ids(self, managed=True, minimized=True):
        return [self._hold(s) for w in (self._managed() if managed else self.app.terminal_windows)
                for t in w.tabs for s in (t.all_sessions if minimized else t.sessions)]

    def buried(self):
        return [self._hold(s) for s in getattr(self.app, "buried_sessions", None) or []]

    async def alone(self, sid):
        """iTerm2 updates its tabs in place on a layout change, also while the daemon waits."""
        _, t = self._find_tab(sid)
        return t is not None and len(t.all_sessions) == 1 and t.current_session is not None

    def exists(self, sid):
        return self.app.get_session_by_id(sid) is not None

    # --- one session

    async def get(self, sid, field):
        return await self._session(sid).async_get_variable(VARIABLES[field])

    async def screen(self, sid):
        screen = await self._session(sid).async_get_screen_contents()
        return [screen.line(i).string.rstrip() for i in range(screen.number_of_lines)]

    async def send_text(self, sid, text, broadcast=True):
        await self._session(sid).async_send_text(text, **({} if broadcast else {"suppress_broadcast": True}))

    async def activate(self, sid):
        await self._session(sid).async_activate(select_tab=True, order_window_front=True)
        await self.app.async_activate(raise_all_windows=False, ignoring_other_apps=True)

    async def close(self, sid):
        # A buried session closes where it is (tested on iTerm2 2026-11-03): no unbury, so it never shows.
        await self._session(sid).async_close(force=True)

    async def get_tag(self, sid):
        return await self._session(sid).async_get_variable(TAG_VAR) or ""

    async def set_tag(self, sid, tag):
        await self._session(sid).async_set_variable(TAG_VAR, tag)

    # --- new tabs

    def front_window(self):
        window = self.app.current_terminal_window
        if window is None:
            return None
        self._windows[window.window_id] = window
        return window.window_id

    async def create_tab(self, window_id):
        return self._hold((await self._window(window_id).async_create_tab()).current_session)

    async def create_window(self):
        window = await iterm2.Window.async_create(self.app.connection)
        self._windows[window.window_id] = window
        return window.window_id, self._hold(window.current_tab.current_session)

    # --- parking

    async def bury(self, sid):
        await self._session(sid).async_set_buried(True)

    def _find_tab(self, sid):
        for w in self.app.terminal_windows:
            for t in w.tabs:
                if any(s.session_id == sid for s in t.all_sessions):
                    return w, t
        return None, None

    async def unbury(self, sid, info, keep_selection=True):
        """Unbury, then move the tab back to its old window and place.

        iTerm2 puts an unburied session in a new tab of the front window. Afterwards, every
        window gets back the tab it had selected, and the window that had the keyboard gets it
        back (the move to another window can take it)."""
        app = self.app
        session = next((s for s in app.buried_sessions if s.session_id == sid), None)
        if session is None:
            return False
        selected = {w.window_id: w.current_tab.tab_id for w in app.terminal_windows if w.current_tab}
        await app.async_refresh_focus()
        key_window = app.current_terminal_window.window_id if app.current_terminal_window else None
        was_active = app.app_active
        await session.async_set_buried(False)
        for _ in range(20):
            await asyncio.sleep(0.05)
            await self.refresh()
            win, tab = self._find_tab(sid)
            if tab:
                break
        else:
            return True
        home = app.get_window_by_id(info.get("window", "")) or win
        tabs = [t for t in home.tabs if t.tab_id != tab.tab_id]
        tabs.insert(min(info.get("index", len(tabs)), len(tabs)), tab)
        if [t.tab_id for t in tabs] != [t.tab_id for t in home.tabs]:
            await home.async_set_tabs(tabs)
            await self.refresh()
        for w in app.terminal_windows if keep_selection else []:
            old = app.get_tab_by_id(selected.get(w.window_id, ""))
            if (old and w.current_tab and w.current_tab.tab_id != old.tab_id
                    and old.tab_id in [t.tab_id for t in w.tabs]):
                await old.async_activate(order_window_front=False)
        if keep_selection and was_active and key_window:
            await app.async_refresh_focus()
            now_key = app.current_terminal_window
            if now_key is None or now_key.window_id != key_window:
                back = app.get_window_by_id(key_window)
                if back:
                    await back.async_activate()
        return True


# --- the connection

def connection_closed(conn):
    ws = conn.websocket
    return ws is None or ws.closed


def iterm2_running():
    """True when the local iTerm2 application process is currently running.

    macOS `pgrep` hides ancestor processes unless `-a` is passed (matters when `./run.sh start`
    is launched from inside an iTerm2 tab).
    """
    try:
        return subprocess.run(["pgrep", "-a", "-x", "iTerm2"], capture_output=True, timeout=2).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def iterm2_api_enabled(home=None):
    """True when iTerm2's Python API (`EnableAPIServer`) is enabled and its Unix socket exists."""
    base = Path(home) if home is not None else wezterm_cli.real_home()
    pref = base / "Library" / "Preferences" / "com.googlecode.iterm2.plist"
    try:
        data = plistlib.loads(pref.read_bytes())
    except (OSError, plistlib.InvalidFileException, ValueError):
        return True  # unreadable prefs: let a single connect attempt check
    if not isinstance(data, dict) or not data.get("EnableAPIServer"):
        return False
    sock = base / "Library" / "Application Support" / "iTerm2" / "private" / "socket"
    return sock.exists()


def iterm2_connectable():
    return iterm2_running() and iterm2_api_enabled()


def run_until_complete(coro, retry=False):
    """Connect, run coro(connection), and return its result. retry: wait until iTerm2 runs."""
    return iterm2.run_until_complete(coro, retry=retry)


def run_once(coro, runner=None):
    """One connection attempt, with no retry: the result of coro(connection), or an exception."""
    conn = iterm2.Connection()
    try:
        return (runner or (lambda c: conn.run_until_complete(c, retry=False)))(coro)
    finally:
        if getattr(conn, "loop", None) is not None and not conn.loop.is_closed():
            try:
                conn.loop.close()
            except Exception:  # noqa: BLE001
                pass
