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
import ctypes
import dataclasses
import errno
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

from agent_hover import states

_ORIG_SUBPROCESS_RUN = subprocess.run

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
    except (TimeoutError, asyncio.TimeoutError):
        return None, ""
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except OSError:
                pass
            try:
                await proc.wait()
            except OSError:
                pass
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


try:
    if sys.platform != "darwin":
        raise OSError("not darwin")
    _CF = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    _LS = ctypes.CDLL("/System/Library/Frameworks/CoreServices.framework/CoreServices")
    _CF.CFRelease.argtypes = [ctypes.c_void_p]
    _CF.CFRelease.restype = None
    _CF.CFGetTypeID.argtypes = [ctypes.c_void_p]
    _CF.CFGetTypeID.restype = ctypes.c_ulong
    _CF.CFStringGetTypeID.argtypes = []
    _CF.CFStringGetTypeID.restype = ctypes.c_ulong
    _CF.CFStringGetCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
    _CF.CFStringGetCString.restype = ctypes.c_bool
    _LS._LSCopyFrontApplication.argtypes = [ctypes.c_int]
    _LS._LSCopyFrontApplication.restype = ctypes.c_void_p
    _LS._LSCopyApplicationInformationItem.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p]
    _LS._LSCopyApplicationInformationItem.restype = ctypes.c_void_p
    _K_CF_BUNDLE_ID_KEY = ctypes.c_void_p.in_dll(_CF, "kCFBundleIdentifierKey")
    _CF_STRING_TYPE_ID = _CF.CFStringGetTypeID()
except (OSError, AttributeError, ValueError):
    _CF = _LS = _K_CF_BUNDLE_ID_KEY = None
    _CF_STRING_TYPE_ID = 0

_frontmost_cache: tuple[float, str] = (-1.0, "")


def clear_frontmost_cache() -> None:
    global _frontmost_cache
    _frontmost_cache = (-1.0, "")


def _core_services_front_bundle_id() -> str | None:
    """Zero-subprocess macOS LaunchServices lookup of the frontmost GUI app's bundle ID."""
    if _LS is None or _CF is None or _K_CF_BUNDLE_ID_KEY is None:
        return None
    asn = _LS._LSCopyFrontApplication(-2)
    if not asn:
        return ""
    val = None
    try:
        val = _LS._LSCopyApplicationInformationItem(-2, asn, _K_CF_BUNDLE_ID_KEY)
        if not val or _CF.CFGetTypeID(val) != _CF_STRING_TYPE_ID:
            return ""
        buf = ctypes.create_string_buffer(512)
        if _CF.CFStringGetCString(val, buf, len(buf), 0x08000100):  # kCFStringEncodingUTF8
            return buf.value.decode("utf-8", "replace")
        return ""
    finally:
        if val:
            _CF.CFRelease(val)
        _CF.CFRelease(asn)


def _lsappinfo_front_bundle_id() -> str:
    try:
        front = subprocess.run(["lsappinfo", "front"], check=False, capture_output=True, text=True, timeout=2).stdout.strip()
        if not front or front == "NULL":
            return ""
        info = subprocess.run(["lsappinfo", "info", "-only", "bundleid", front],
                              check=False, capture_output=True, text=True, timeout=2).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    m = re.search(r'bundleID="([^"]*)"', info)
    return m.group(1) if m else ""


def frontmost_bundle_id(cache_ttl: float = 0.5) -> str:
    """Bundle ID of the frontmost macOS GUI application (0 subprocesses via CoreServices, cached briefly)."""
    global _frontmost_cache
    if subprocess.run is not _ORIG_SUBPROCESS_RUN:
        return _lsappinfo_front_bundle_id()
    now = time.monotonic()
    cached_ts, cached_id = _frontmost_cache
    if cache_ttl > 0 and cached_ts >= 0 and (now - cached_ts) < cache_ttl:
        return cached_id
    bid = _core_services_front_bundle_id()
    if bid is None:
        bid = _lsappinfo_front_bundle_id()
    _frontmost_cache = (now, bid)
    return bid


def is_frontmost() -> bool:
    """True when WezTerm (`com.github.wez.wezterm`) is the frontmost macOS GUI application."""
    return frontmost_bundle_id() == BUNDLE_ID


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


_SHELL_OPT_WITH_ARG = {"-o", "+o", "--rcfile", "--init-file"}
_ENV_OPT_WITH_ARG = {"-u", "-C", "-P", "-S", "--unset", "--chdir"}
_TRANSPORT_BINS = {"ssh", "mosh-client", "mosh", "et", "autossh"}


def command_job_name(args: str | None) -> str:
    """Basename of the job represented by a `ps` `args`/`command` string.

    Distinguishes an interactive shell (`-zsh`, `zsh`, `zsh -l`, `bash --login -i`) from a shell
    executing a script file (`/bin/zsh /Users/.../.local/bin/wez-ssh gpubox`) or `-c` command,
    returning the script's basename (never a plain shell name in `SHELL_NAMES`).
    """
    raw = (args or "").strip()
    if not raw:
        return ""
    try:
        words = shlex.split(raw)
    except ValueError:
        words = raw.split()
    if not words:
        return ""
    idx = 0
    first_name = Path(words[0]).name
    if first_name == "env":
        idx = 1
        while idx < len(words):
            tok = words[idx]
            if tok == "--":
                idx += 1
                break
            if tok in _ENV_OPT_WITH_ARG:
                idx += 2
                continue
            if tok.startswith("-") or "=" in tok:
                idx += 1
                continue
            break
        if idx >= len(words):
            return "env"
        first_name = Path(words[idx]).name

    bare_shell = first_name.lstrip("-")
    if first_name not in SHELL_NAMES and bare_shell not in SHELL_NAMES:
        return first_name

    i = idx + 1
    while i < len(words):
        tok = words[i]
        if tok == "--":
            if i + 1 < len(words):
                script_name = Path(words[i + 1]).name
                return f"script:{script_name}" if script_name in SHELL_NAMES else script_name
            break
        if tok in _SHELL_OPT_WITH_ARG:
            i += 2
            continue
        if tok.startswith(("-", "+")):
            if tok.startswith("-") and not tok.startswith("--") and "c" in tok[1:]:
                return f"{bare_shell}:-c"
            if tok == "--command" or tok.startswith("--command="):
                return f"{bare_shell}:-c"
            i += 1
            continue
        script_name = Path(tok).name
        return f"script:{script_name}" if script_name in SHELL_NAMES else script_name
    return first_name


def tty_foreground_process(tty: str | None) -> tuple[int | None, str]:
    """`(pid, basename)` of the foreground job (`+` in ps stat) on `tty`, or `(None, '')`."""
    if not isinstance(tty, str) or not tty:
        return None, ""
    short = tty.removeprefix("/dev/")
    if not TTY_SHORT_RE.fullmatch(short):
        return None, ""
    try:
        out = subprocess.run(["ps", "-t", short, "-o", "pid=,ppid=,stat=,args="],
                             check=False, capture_output=True, text=True, timeout=2).stdout
    except (OSError, subprocess.SubprocessError):
        return None, ""
    fg: list[tuple[int, int, str]] = []
    leaders: list[tuple[int, int, str]] = []
    for line in out.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        parts4 = stripped.split(None, 3)
        if len(parts4) >= 3 and parts4[0].isdigit():
            if len(parts4) == 4 and parts4[1].isdigit():
                pid, ppid, stat, cmd_args = int(parts4[0]), int(parts4[1]), parts4[2], parts4[3]
            else:
                parts3 = stripped.split(None, 2)
                if len(parts3) != 3:
                    continue
                pid, ppid, stat, cmd_args = int(parts3[0]), 0, parts3[1], parts3[2]
        else:
            continue
        if "Z" in stat:
            continue
        job_name = command_job_name(cmd_args)
        if not job_name:
            continue
        item = (pid, ppid, job_name)
        if "+" in stat:
            fg.append(item)
        if "s" in stat:
            leaders.append(item)
    if fg:
        non_shells = [it for it in fg if it[2] not in SHELL_NAMES]
        if non_shells:
            transport = next((it for it in non_shells if it[2] in _TRANSPORT_BINS), None)
            if transport is not None:
                return transport[0], transport[2]
            fg_pids = {it[0] for it in non_shells}
            outer = next((it for it in non_shells if it[1] not in fg_pids), non_shells[0])
            return outer[0], outer[2]
        return fg[-1][0], fg[-1][2]
    return (leaders[-1][0], leaders[-1][2]) if leaders else (None, "")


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
