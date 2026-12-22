"""What the daemon needs from a terminal app. One backend per terminal (iterm2_backend.py,
wezterm_backend.py).

A tab or pane is named by its session ID, a plain string ("sid"): the daemon never holds an object
of the terminal's library. The daemon decides what to bury and when; a backend only does it.
"""
from __future__ import annotations

import dataclasses
from typing import Any, Protocol

# Fields for TerminalBackend.get. They are read one by one, on demand: each can cost a request.
FIELDS = ("job_pid", "job_name", "process_title", "command_line", "title", "cwd", "tty")


@dataclasses.dataclass(frozen=True)
class PaneInfo:
    """One pane of a visible tab, as of the last refresh()."""
    sid: str
    window_id: str
    tab_id: str
    tab_index: int  # place of the tab in its window
    pane_index: int  # place of the pane in its tab
    pane_count: int  # panes in its tab, also minimized and floating ones: more than 1 is a split tab
    selected: bool  # its tab is the selected tab of its window


@dataclasses.dataclass(frozen=True)
class FocusState:
    sid: str | None  # the current pane of the current window
    app_active: bool  # the terminal is the frontmost app


class TerminalBackend(Protocol):
    name: str

    # --- the layout, as of the last refresh() (no request)
    async def refresh(self) -> None: ...
    async def refresh_focus(self) -> FocusState: ...

    def window_ids(self) -> list[str]:
        """The managed windows, in the terminal's order."""

    def tab_counts(self) -> dict[str, int]:
        """Visible tabs of each managed window, agent tabs or not."""

    def panes(self) -> list[PaneInfo]:
        """The panes of the managed windows, in tab bar order."""

    def session_ids(self, managed: bool = True, minimized: bool = True) -> list[str]:
        """The visible panes. managed=False: of all windows. minimized=False: not the minimized
        and floating panes."""

    def buried(self) -> list[str]:
        """The hidden (buried) sessions, also the ones the person buried."""

    async def alone(self, sid: str) -> bool:
        """Now, not as of the last refresh(): the session is the current and only pane of a visible
        tab. Ask right before typing into a tab: the person can split it at any time."""

    def exists(self, sid: str) -> bool:
        """The session is open, visible or buried."""

    # --- one session. An unknown or closed session raises an exception.
    async def get(self, sid: str, field: str) -> Any:
        """One of FIELDS, or None when the terminal does not know it."""

    async def screen(self, sid: str) -> list[str]:
        """The lines on the screen of a session, visible or buried."""

    async def send_text(self, sid: str, text: str, broadcast: bool = True) -> None:
        """Type text. broadcast=False: only here, also when the person broadcasts input."""

    async def activate(self, sid: str) -> None:
        """Select the tab, and bring its window and the terminal to the front."""

    async def close(self, sid: str) -> None:
        """Close the session with no question."""

    async def get_tag(self, sid: str) -> str:
        """The "host:tmux session" of a tab for a remote session, or ""."""

    async def set_tag(self, sid: str, tag: str) -> None: ...

    # --- new tabs
    def front_window(self) -> str | None: ...

    async def create_tab(self, window_id: str) -> str:
        """A new shell tab: its session ID."""

    async def create_window(self) -> tuple[str, str]:
        """A new window with a shell: (window ID, session ID)."""

    # --- parking
    async def bury(self, sid: str) -> None: ...

    async def unbury(self, sid: str, info: dict, keep_selection: bool = True) -> bool:
        """Show a buried session at its old window and place (info: "window", "index"). False when
        it is not buried. keep_selection: each window keeps its selected tab and its focus."""
