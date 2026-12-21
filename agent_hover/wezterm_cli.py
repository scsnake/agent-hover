"""WezTerm CLI helpers (`wezterm cli --no-auto-start`) and persistent remote-tab tags.

Stage 1 uses this module to match, focus-track, raise, and spawn remote tmux (`ssh`) sessions in
WezTerm while iTerm2 manages local agent tabs. Stage 3 reuses these primitives for local WezTerm
agent tabs.

Performance note: always pass `WEZTERM_UNIX_SOCKET` pointing to the live `gui-sock-<pid>` socket
in `<real_home>/.local/share/wezterm/`. Without `WEZTERM_UNIX_SOCKET`, `wezterm cli` loads
`wezterm.lua` and enumerates CoreText fallback fonts (~220 ms per call on macOS); with it set,
each CLI call takes ~6 ms, and checking whether WezTerm is running takes ~0.02 ms (no subprocess).
"""
from __future__ import annotations

import asyncio
import dataclasses
import errno
import json
import os
import re
import shutil
import subprocess
import time
import urllib.parse
from pathlib import Path

from agent_hover import states

BUNDLE_ID = "com.github.wez.wezterm"
GUI_SOCK_RE = re.compile(r"gui-sock-(\d+)$")
WZ_SID_RE = re.compile(r"wz-(\d+)-(\d+)")
TTY_SHORT_RE = re.compile(r"(?:ttys?\d+|pts/\d+)")
WINDOWS_DRIVE_URI_RE = re.compile(r"^/([A-Za-z]:/.*)$")
SHELL_NAMES = {"zsh", "bash", "fish", "sh", "dash", "-zsh", "-bash", "-fish", "-sh", "tcsh", "csh", "ksh", "nu", "login"}

_BIN_CANDIDATES = (
    "/opt/homebrew/bin/wezterm",
    "/usr/local/bin/wezterm",
    "/Applications/WezTerm.app/Contents/MacOS/wezterm",
)


@dataclasses.dataclass(frozen=True)
class WezPane:
    sid: str
    gui_pid: int
    pane_id: int
    window_id: int
    tab_id: int
    workspace: str
    tty: str
    cwd: str
    title: str
    is_active: bool


def real_home(env=None) -> Path:
    """User's real home directory, bypassing AGY_PROFILE_REAL_HOME overrides."""
    e = os.environ if env is None else env
    real = e.get("AGY_PROFILE_REAL_HOME")
    return Path(real) if real and Path(real).is_dir() else Path.home()


def wezterm_bin() -> str | None:
    """Locate the `wezterm` CLI binary across PATH and standard macOS install paths."""
    found = shutil.which("wezterm")
    if found:
        return found
    for cand in _BIN_CANDIDATES:
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def pid_alive(pid: int) -> bool:
    """True when a local process with `pid` currently exists."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError as e:
        return e.errno == errno.EPERM


def make_sid(gui_pid: int, pane_id: int) -> str:
    return f"wz-{int(gui_pid)}-{int(pane_id)}"


def parse_sid(sid: str) -> tuple[int, int] | None:
    m = WZ_SID_RE.fullmatch(str(sid or ""))
    return (int(m.group(1)), int(m.group(2))) if m else None


def socket_for_sid(sid: str, home: Path | None = None) -> tuple[Path, int] | None:
    """Return `(socket_path, gui_pid)` strictly for the WezTerm GUI PID encoded in `sid`, or None.

    Prevents commands targeting `wz-<old_pid>-<pane>` from hitting a restarted WezTerm instance.
    """
    parsed = parse_sid(sid)
    if parsed is None:
        return None
    gui_pid, _ = parsed
    if not pid_alive(gui_pid):
        return None
    sock = (Path(home) if home is not None else real_home()) / ".local" / "share" / "wezterm" / f"gui-sock-{gui_pid}"
    return (sock, gui_pid) if sock.exists() else None


def gui_socket_and_pid(home: Path | None = None) -> tuple[Path | None, int | None]:
    """Return `(socket_path, gui_pid)` for a live local `wezterm-gui` instance, or `(None, None)`.

    Zero subprocesses: inspects `<real_home>/.local/share/wezterm/default-org.wezfurlong.wezterm`
    first, falling back to the newest live `gui-sock-<pid>` in that folder.
    """
    sock_dir = (Path(home) if home is not None else real_home()) / ".local" / "share" / "wezterm"
    if not sock_dir.is_dir():
        return None, None
    default_link = sock_dir / "default-org.wezfurlong.wezterm"
    try:
        target_raw = os.readlink(default_link)
        target = Path(target_raw) if os.path.isabs(target_raw) else (sock_dir / target_raw)
        m = GUI_SOCK_RE.search(target.name)
        if m and target.exists():
            pid = int(m.group(1))
            if pid_alive(pid):
                return target, pid
    except OSError:
        pass
    candidates: list[tuple[float, Path, int]] = []
    try:
        for entry in sock_dir.iterdir():
            m = GUI_SOCK_RE.fullmatch(entry.name)
            if not m:
                continue
            pid = int(m.group(1))
            if not pid_alive(pid):
                continue
            try:
                mtime = entry.stat().st_mtime
            except OSError:
                continue
            candidates.append((mtime, entry, pid))
    except OSError:
        return None, None
    if not candidates:
        return None, None
    _, best_sock, best_pid = max(candidates, key=lambda item: item[0])
    return best_sock, best_pid


def decode_cwd(raw: str | None) -> str:
    """Convert WezTerm's RFC 8089 `file://` cwd URI into a clean local path."""
    if not isinstance(raw, str) or not raw:
        return ""
    if not raw.startswith("file://"):
        return raw
    parsed = urllib.parse.urlparse(raw)
    path = urllib.parse.unquote(parsed.path or "")
    m = WINDOWS_DRIVE_URI_RE.match(path)
    if m:
        path = m.group(1)
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")
    return path


async def run_cli(
    *args: str,
    stdin_bytes: bytes | None = None,
    timeout: float = 3.0,
    sock_info: tuple[Path | None, int | None] | None = None,
    require_socket: bool = False,
) -> tuple[int | None, str]:
    """Run `wezterm cli --no-auto-start <args>` bound directly to the live GUI socket.

    When `require_socket=True`, `sock_info` must contain a valid live socket (never falls back to
    discovering another default WezTerm GUI instance).
    """
    exe = wezterm_bin()
    if not exe:
        return None, ""
    if require_socket:
        sock, gui_pid = sock_info if sock_info is not None else (None, None)
        if sock is None or gui_pid is None or not pid_alive(gui_pid):
            return None, ""
    else:
        sock, _ = sock_info if sock_info is not None else gui_socket_and_pid()
    if sock is None:
        return None, ""
    env = {**os.environ, "HOME": str(real_home()), "WEZTERM_UNIX_SOCKET": str(sock)}
    try:
        proc = await asyncio.create_subprocess_exec(
            exe, "cli", "--no-auto-start", *args,
            stdin=asyncio.subprocess.PIPE if stdin_bytes is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
    except OSError:
        return None, ""
    try:
        out_b, _ = await asyncio.wait_for(proc.communicate(stdin_bytes), timeout=timeout)
    except TimeoutError:
        try:
            proc.kill()
            await proc.wait()
        except OSError:
            pass
        return None, ""
    return proc.returncode, out_b.decode("utf-8", "replace")


def parse_list_panes(raw_json: str, gui_pid: int) -> list[WezPane]:
    """Parse `wezterm cli list --format json` output into `WezPane` objects."""
    try:
        items = json.loads(raw_json)
    except (ValueError, TypeError):
        return []
    if not isinstance(items, list):
        return []
    panes: list[WezPane] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        pane_id = item.get("pane_id")
        win_id = item.get("window_id")
        tab_id = item.get("tab_id")
        if not all(isinstance(v, int) and not isinstance(v, bool) for v in (pane_id, win_id, tab_id)):
            continue
        tty = item.get("tty_name") if isinstance(item.get("tty_name"), str) else ""
        tab_title = item.get("tab_title") if isinstance(item.get("tab_title"), str) else ""
        pane_title = item.get("title") if isinstance(item.get("title"), str) else ""
        workspace = item.get("workspace") if isinstance(item.get("workspace"), str) and item.get("workspace") else "default"
        panes.append(WezPane(
            sid=make_sid(gui_pid, pane_id),
            gui_pid=gui_pid,
            pane_id=pane_id,
            window_id=win_id,
            tab_id=tab_id,
            workspace=workspace,
            tty=tty,
            cwd=decode_cwd(item.get("cwd")),
            title=tab_title or pane_title,
            is_active=bool(item.get("is_active")),
        ))
    return panes


def parse_focused_client(raw_json: str, gui_pid: int) -> tuple[str | None, str]:
    """Extract `(focused_sid, active_workspace)` from `wezterm cli list-clients --format json`."""
    try:
        items = json.loads(raw_json)
    except (ValueError, TypeError):
        return None, "default"
    if not isinstance(items, list) or not items:
        return None, "default"
    clients = [c for c in items if isinstance(c, dict)]
    if not clients:
        return None, "default"

    def sort_key(c: dict) -> tuple[int, int, int]:
        exact = 0 if c.get("pid") == gui_pid else 1
        idle = c.get("idle_time") if isinstance(c.get("idle_time"), dict) else {}
        secs = idle.get("secs") if isinstance(idle.get("secs"), int) else 10**9
        nanos = idle.get("nanos") if isinstance(idle.get("nanos"), int) else 10**9
        return (exact, secs, nanos)

    picked = min(clients, key=sort_key)
    ws = picked.get("workspace") if isinstance(picked.get("workspace"), str) and picked.get("workspace") else "default"
    fpid = picked.get("focused_pane_id")
    if isinstance(fpid, int) and not isinstance(fpid, bool):
        return make_sid(gui_pid, fpid), ws
    return None, ws


async def snapshot(
    sock_info: tuple[Path | None, int | None] | None = None,
) -> tuple[list[WezPane], str | None, str, int | None]:
    """Return `(panes, focused_sid, active_workspace, gui_pid)` for the live WezTerm GUI.

    Returns `([], None, "default", None)` without spawning subprocesses when WezTerm is not running.
    """
    sock, gui_pid = sock_info if sock_info is not None else gui_socket_and_pid()
    if sock is None or gui_pid is None:
        return [], None, "default", None
    (c_list, out_list), (c_cli, out_cli) = await asyncio.gather(
        run_cli("list", "--format", "json", sock_info=(sock, gui_pid)),
        run_cli("list-clients", "--format", "json", sock_info=(sock, gui_pid)),
    )
    if c_list != 0:
        return [], None, "default", None
    panes = parse_list_panes(out_list, gui_pid)
    focused_sid, active_ws = parse_focused_client(out_cli, gui_pid) if c_cli == 0 else (None, "default")
    return panes, focused_sid, active_ws, gui_pid


def is_frontmost() -> bool:
    """True when WezTerm (`com.github.wez.wezterm`) is the frontmost macOS GUI application."""
    try:
        front = subprocess.run(["lsappinfo", "front"], check=False, capture_output=True, text=True, timeout=2).stdout.strip()
        if not front or front == "NULL":
            return False
        info = subprocess.run(["lsappinfo", "info", "-only", "bundleid", front],
                              check=False, capture_output=True, text=True, timeout=2).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return f'bundleID="{BUNDLE_ID}"' in info


def activate_app() -> bool:
    """Bring WezTerm to the foreground on macOS (`open -b com.github.wez.wezterm`)."""
    try:
        r = subprocess.run(["open", "-b", BUNDLE_ID], check=False, stdin=subprocess.DEVNULL,
                           capture_output=True, timeout=3)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


async def activate_pane(
    pane_id: int,
    sock_info: tuple[Path | None, int | None] | None = None,
    require_socket: bool = False,
) -> bool:
    """Focus `pane_id` inside WezTerm and bring WezTerm to the front."""
    code, _ = await run_cli("activate-pane", "--pane-id", str(int(pane_id)),
                            sock_info=sock_info, require_socket=require_socket)
    if code != 0:
        return False
    return await asyncio.to_thread(activate_app)


async def send_text(
    pane_id: int,
    text: str,
    paste: bool = False,
    sock_info: tuple[Path | None, int | None] | None = None,
    require_socket: bool = False,
) -> bool:
    """Send text to `pane_id` via stdin (defaults to `--no-paste` so newlines/Ctrl keys execute)."""
    cmd = ["send-text", "--pane-id", str(int(pane_id))]
    if not paste:
        cmd.append("--no-paste")
    code, _ = await run_cli(*cmd, stdin_bytes=text.encode("utf-8"),
                            sock_info=sock_info, require_socket=require_socket)
    return code == 0


async def spawn_tab(
    window_id: int | None = None,
    workspace: str | None = None,
    cwd: str | None = None,
    launch_if_closed: bool = True,
    sock_info: tuple[Path | None, int | None] | None = None,
) -> tuple[str, int] | None:
    """Open a new shell tab (or window) in WezTerm and return `(wz_sid, pane_id)`, or None."""
    sock, gui_pid = sock_info if sock_info is not None else gui_socket_and_pid()
    if sock is not None and (gui_pid is None or not pid_alive(gui_pid)):
        sock, gui_pid = None, None
    launched_fresh = False
    if (sock is None or gui_pid is None) and sock_info is None and launch_if_closed and await asyncio.to_thread(activate_app):
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            await asyncio.sleep(0.15)
            sock, gui_pid = gui_socket_and_pid()
            if sock is not None and gui_pid is not None:
                launched_fresh = True
                break
    if sock is None or gui_pid is None:
        return None
    if launched_fresh:
        # A freshly launched WezTerm opens one blank shell pane automatically: reuse it if empty.
        panes, _, active_ws, _ = await snapshot(sock_info=(sock, gui_pid))
        visible = [p for p in panes if p.workspace == active_ws]
        if len(visible) == 1:
            job = await asyncio.to_thread(tty_foreground_job, visible[0].tty)
            if job and job in SHELL_NAMES:
                return visible[0].sid, visible[0].pane_id
        window_id = visible[0].window_id if visible else None

    if window_id is None:
        panes, focused_sid, active_ws, _ = await snapshot(sock_info=(sock, gui_pid))
        focused = next((p for p in panes if p.sid == focused_sid and p.workspace == active_ws), None)
        first_vis = focused or next((p for p in panes if p.workspace == active_ws), None)
        if first_vis is not None:
            window_id = first_vis.window_id
        elif not workspace:
            workspace = active_ws

    cmd = ["spawn"]
    if window_id is not None:
        cmd += ["--window-id", str(int(window_id))]
    else:
        cmd.append("--new-window")
        if workspace:
            cmd += ["--workspace", workspace]
    if cwd:
        cmd += ["--cwd", cwd]
    code, out = await run_cli(*cmd, sock_info=(sock, gui_pid))
    if code != 0:
        return None
    token = out.strip().splitlines()[-1].strip() if out.strip() else ""
    if not token.isdigit():
        return None
    pane_id = int(token)
    return make_sid(gui_pid, pane_id), pane_id


def tty_foreground_process(tty: str | None) -> tuple[int | None, str]:
    """`(pid, basename)` of the foreground job (`+` in ps stat) on `tty`, or `(None, '')`."""
    if not isinstance(tty, str) or not tty:
        return None, ""
    short = tty.removeprefix("/dev/")
    if not TTY_SHORT_RE.fullmatch(short):
        return None, ""
    try:
        out = subprocess.run(["ps", "-t", short, "-o", "pid=,stat=,comm="],
                             check=False, capture_output=True, text=True, timeout=2).stdout
    except (OSError, subprocess.SubprocessError):
        return None, ""
    fg: list[tuple[int, str]] = []
    leaders: list[tuple[int, str]] = []
    for line in out.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) != 3 or not parts[0].isdigit():
            continue
        pid_s, stat, comm = parts
        if "Z" in stat:
            continue
        item = (int(pid_s), Path(comm.split()[0]).name)
        if "+" in stat:
            fg.append(item)
        if "s" in stat:
            leaders.append(item)
    if fg:
        non_shell = next((it for it in fg if it[1] not in SHELL_NAMES), None)
        return non_shell or fg[-1]
    return leaders[-1] if leaders else (None, "")


def tty_foreground_job(tty: str | None) -> str:
    """Basename of the foreground job (`+` in ps stat) on `tty` (e.g. 'ssh', '-zsh'), or ''."""
    return tty_foreground_process(tty)[1]


# ---- Persistent remote-tab tags (`~/.agent-hover/remote-tabs.json`) -------------------------

def remote_tabs_file() -> Path:
    return states.HOME / "remote-tabs.json"


def load_remote_tabs() -> dict[str, str]:
    """Load `{wz_sid: 'host:tmux_session'}` persisted for WezTerm remote attach tabs."""
    try:
        data = json.loads(remote_tabs_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items()
            if isinstance(k, str) and WZ_SID_RE.fullmatch(k) and isinstance(v, str) and v}


def save_remote_tabs(remote_tabs: dict[str, str]) -> None:
    """Persist only `wz-*` entries from `remote_tabs` atomically to `remote-tabs.json`."""
    wz_only = {k: v for k, v in (remote_tabs or {}).items()
               if isinstance(k, str) and WZ_SID_RE.fullmatch(k) and isinstance(v, str) and v}
    path = remote_tabs_file()
    states.ensure_dir(path.parent)
    tmp = path.with_suffix(f".tmp{os.getpid()}")
    tmp.write_text(json.dumps(wz_only, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def prune_remote_tabs(remote_tabs: dict[str, str], live_wz_sids: set[str] | None = None) -> bool:
    """Drop stale `wz-*` entries: any not in a non-empty `live_wz_sids`, or whose `gui_pid` exited."""
    stale: list[str] = []
    for k in list(remote_tabs):
        parsed = parse_sid(k)
        if parsed is None:
            continue
        old_gui_pid, _ = parsed
        if live_wz_sids:
            if k not in live_wz_sids:
                stale.append(k)
        elif not pid_alive(old_gui_pid):
            stale.append(k)
    if not stale:
        return False
    for k in stale:
        remote_tabs.pop(k, None)
    save_remote_tabs(remote_tabs)
    return True
