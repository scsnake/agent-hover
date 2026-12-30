"""Status-line wrapper: save the agent's quota from the status-line input, then run the real
status-line command with the same input. Usage: quota_tee.py claude|agy [-- COMMAND...]

Claude Code and agy send their usage limits to the status-line command on stdin (Claude:
"rate_limits" five_hour / seven_day; agy: "quota" per bucket). This is the only place they
give them without a request, so `./install.sh` puts this wrapper in front of the status-line
command. It writes ~/.agent-hover/quota/<agent>.json, and the session's model, effort and
context use (agy: also its subagents) to ~/.agent-hover/status/<agent>-<session>.json, and
prints only what the real command prints. Standard library only (it runs at every status-line update); it never fails the line.

Several accounts of one agent: set AGENT_HOVER_ACCOUNT=<label> in the environment of the
agent's non-default accounts (for example in the wrapper that starts it with another
CLAUDE_CONFIG_DIR or HOME). The quota then goes to quota/<agent>@<label>.json, and the
session status file names the account, so the panel shows each row its own account's limits.
"""
import fcntl
import json
import math
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

def _default_home():
    real = os.environ.get("AGY_PROFILE_REAL_HOME")
    base = Path(real) if real and Path(real).is_dir() else Path.home()
    return base / ".agent-hover"


HOME = Path(os.environ.get("AGENT_HOVER_HOME") or _default_home())
QUOTA_DIR = HOME / "quota"
STATUS_DIR = HOME / "status"
SESSION_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{7,63}")
ACCOUNT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,39}")
VERSION_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:[-+].*)?$")


def _has_quota_bucket_support(data):
    ver = data.get("version")
    if not isinstance(ver, str):
        return False
    m = VERSION_RE.match(ver.strip())
    return bool(m and tuple(int(x) for x in m.groups()) >= (1, 6, 5))


def _has_loaded_agy_quota(data):
    """True when agy sent a loaded quota dict (active or explicitly disabled buckets), not empty/unloaded."""
    quota = data.get("quota")
    if not isinstance(quota, dict):
        return False
    return any(
        isinstance(v, dict) and (v.get("disabled") is True or num(v.get("remaining_fraction")) is not None)
        for v in quota.values()
    )


def account():
    """The AGENT_HOVER_ACCOUNT label, or None (the default account; a bad label is ignored)."""
    a = os.environ.get("AGENT_HOVER_ACCOUNT", "")
    return a if ACCOUNT_RE.fullmatch(a) else None


def quota_name(agent, acct):
    return f"{agent}@{acct}" if acct else agent


def num(v):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def picked(agent, data, now):
    """The quota part of one status-line input, or None."""
    if agent == "claude":
        limits = data.get("rate_limits")
        if not isinstance(limits, dict):
            return None
        windows = {}
        for key in ("five_hour", "seven_day"):
            w = limits.get(key)
            if isinstance(w, dict) and num(w.get("used_percentage")) is not None:
                windows[key] = {"used": num(w["used_percentage"]), "resets_at": num(w.get("resets_at"))}
        return {"windows": windows, "ts": now} if windows else None
    if agent == "agy":
        quota = data.get("quota")
        if not isinstance(quota, dict):
            return None
        buckets = {}
        disabled = []
        for key, v in quota.items():
            if not isinstance(v, dict):
                continue
            k = str(key)[:80]
            if v.get("disabled") is True:
                disabled.append(k)
            elif num(v.get("remaining_fraction")) is not None:
                left = num(v.get("reset_in_seconds"))
                buckets[k] = {"remaining": num(v["remaining_fraction"]),
                              "resets_at": now + left if left is not None else None}
        if not buckets and not disabled:
            return None
        model = data.get("model") if isinstance(data.get("model"), dict) else {}
        model_id = model.get("id") or ""
        display = model.get("display_name") or ""
        name = model_id or display
        out = {"buckets": buckets, "model": str(name)[:120], "ts": now}
        if disabled:
            out["disabled"] = sorted(set(disabled))
        if display and display != name:
            out["display_name"] = str(display)[:120]
        qb = model.get("quota_bucket")
        if isinstance(qb, str) and qb.strip():
            out["quota_bucket"] = qb.strip()[:80]
        elif _has_quota_bucket_support(data) and name:
            out["quota_bucket"] = ""
        return out
    return None


SAME_WINDOW_S = 120  # two readings whose reset times differ less are the same window


def merged_claude(old, new, now):
    """Each Claude session sends the limits it saw at its last request, also an idle one (its
    status line refreshes each minute). Keep per window: a newer window replaces an older one;
    in one window the use only grows, so the higher reading wins. "seen" changes only when the
    value does, so an idle session's repeat does not make old data look new."""
    out = {}
    for key in ("five_hour", "seven_day"):
        o = (old or {}).get("windows", {}).get(key)
        n = new["windows"].get(key)
        o = o if isinstance(o, dict) and (o.get("resets_at") or now + 1) > now else None  # reset since
        if n and n.get("resets_at") is not None and n["resets_at"] <= now:
            n = None  # a reading from a window that has reset already
        if not o or (n and o.get("resets_at") is None):
            pick = {**n, "seen": now} if n else o
        elif not n:
            pick = o
        elif n.get("resets_at") is not None and n["resets_at"] > o["resets_at"] + SAME_WINDOW_S:
            pick = {**n, "seen": now}  # a new window began
        elif n.get("resets_at") is not None and n["resets_at"] < o["resets_at"] - SAME_WINDOW_S:
            pick = o  # an old window from an idle session
        else:
            pick = {**n, "seen": now} if n["used"] > o["used"] else o
        if pick:
            out[key] = pick if pick.get("seen") else {**pick, "seen": (old or {}).get("ts") or now}
    return {"windows": out, "ts": max((w.get("seen") or 0 for w in out.values()), default=now)} if out else None


MAX_SUBAGENTS = 20


def agy_subagents(data):
    """agy's "subagents" list ({name, role, model, status} each, newest last), cut short, or None."""
    subs = data.get("subagents")
    if not isinstance(subs, list):
        return None
    out = []
    for s in subs[-MAX_SUBAGENTS:]:
        if isinstance(s, dict):
            out.append({k: str(s.get(k) or "")[:limit] for k, limit in
                        (("name", 40), ("role", 300), ("model", 80), ("status", 20))})
    return out


def session_status(data, now, agent="", acct=None):
    """(session ID, {model, effort, ctx (percent), tok_in, tok_out, ts, account}) or None. For
    agy also "subagents" (agy_subagents), "tool_confirmation_pending", "transcript_path",
    "task_count" (> 0), and "agent_state"."""
    sid = data.get("session_id") or data.get("conversation_id")
    if not isinstance(sid, str) or not SESSION_RE.fullmatch(sid):
        return None
    model = data.get("model") if isinstance(data.get("model"), dict) else {}
    effort = data.get("effort") if isinstance(data.get("effort"), dict) else {}
    ctx = data.get("context_window") if isinstance(data.get("context_window"), dict) else {}
    level = effort.get("level") or model.get("effort")
    status = {"model": str(model.get("display_name") or model.get("id") or "")[:80] or None,
              "effort": str(level)[:20] if level else None, "ctx": num(ctx.get("used_percentage")),
              "tok_in": num(ctx.get("total_input_tokens")), "tok_out": num(ctx.get("total_output_tokens")), "ts": now,
              "account": acct}
    if agent == "agy":
        mid = model.get("id")
        if isinstance(mid, str) and mid.strip():
            status["model_id"] = mid.strip()[:80]
        qb = model.get("quota_bucket")
        if isinstance(qb, str) and qb.strip():
            status["quota_bucket"] = qb.strip()[:80]
        elif _has_quota_bucket_support(data) and status["model"] and _has_loaded_agy_quota(data):
            status["quota_bucket"] = ""
        status["subagents"] = agy_subagents(data)
        if data.get("tool_confirmation_pending") is True:
            status["tool_confirmation_pending"] = True
        tp = data.get("transcript_path")
        if isinstance(tp, str) and tp.strip():
            status["transcript_path"] = tp.strip()[:512]
        tc = data.get("task_count")
        if isinstance(tc, int) and not isinstance(tc, bool) and tc > 0:
            status["task_count"] = tc
        astate = data.get("agent_state")
        if isinstance(astate, str) and astate.strip():
            status["agent_state"] = astate.strip()[:32]
    return sid, status


def write(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{os.getpid()}"
    tmp.write_text(json.dumps(data))
    os.replace(tmp, path)


def save(agent, raw):
    if agent not in ("claude", "agy"):
        return
    try:
        data, now, acct = json.loads(raw), time.time(), account()
        name = quota_name(agent, acct)
        found = picked(agent, data, now)
        if found and agent == "claude":
            QUOTA_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
            with open(QUOTA_DIR / f".{name}.lock", "a") as lock:  # sessions refresh at the same time
                fcntl.flock(lock, fcntl.LOCK_EX)
                try:
                    old = json.loads((QUOTA_DIR / f"{name}.json").read_text())
                except (OSError, ValueError):
                    old = None
                found = merged_claude(old if isinstance(old, dict) else None, found, now)
                if found and found != old:
                    write(QUOTA_DIR / f"{name}.json", found)
        elif found:
            write(QUOTA_DIR / f"{name}.json", found)
        status = session_status(data, now, agent, acct)
        if status:
            write(STATUS_DIR / f"{agent}-{status[0]}.json", status[1])
    except (OSError, ValueError, TypeError, AttributeError):
        pass


COMMAND_TIMEOUT_S = 5.0


def _kill_and_reap(proc):
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass
    try:
        proc.wait(timeout=2.0)
    except (subprocess.TimeoutExpired, OSError):
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=0.5)
        except (subprocess.TimeoutExpired, OSError):
            pass


def run_downstream(command, raw, timeout=None):
    """Run downstream status-line command in its own process group with piped stdout/stderr and a hard timeout.
    Piping stdout/stderr prevents detached `setsid()` grandchildren from inheriting `quota_tee.py`'s parent pipes."""
    if timeout is None:
        raw_env_t = os.environ.get("AGENT_HOVER_QUOTA_TEE_TIMEOUT_S", "").strip()
        try:
            env_t = float(raw_env_t) if raw_env_t else COMMAND_TIMEOUT_S
            timeout = env_t if math.isfinite(env_t) and env_t > 0 else COMMAND_TIMEOUT_S
        except ValueError:
            timeout = COMMAND_TIMEOUT_S
    try:
        proc = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except OSError:
        return 0
    try:
        out, err = proc.communicate(input=raw, timeout=timeout)
    except (subprocess.TimeoutExpired, OSError):
        _kill_and_reap(proc)
        return 0
    if out:
        try:
            sys.stdout.buffer.write(out)
            sys.stdout.buffer.flush()
        except OSError:
            pass
    if err:
        try:
            sys.stderr.buffer.write(err)
            sys.stderr.buffer.flush()
        except OSError:
            pass
    return proc.returncode


def main():
    args = sys.argv[1:]
    agent = args[0] if args else ""
    command = args[args.index("--") + 1:] if "--" in args else []
    raw = sys.stdin.buffer.read()
    save(agent, raw)
    if not command:
        return 0
    return run_downstream(command, raw)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        sys.exit(0)
