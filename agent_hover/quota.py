"""Usage limits (quota) of each agent for the panel's hover frame. Read only from what the
agents already give; no request is sent, so a read costs no tokens and no quota.

  Claude: ~/.agent-hover/quota/claude.json (quota_tee.py in front of the status-line command),
          else the limit store of the coralline status line (~/.claude/coralline/limit-5h.d).
  Codex:  the last "rate_limits" record in the session file (written after each turn).
  agy:    ~/.agent-hover/quota/agy.json (quota_tee.py in front of agy's status-line command).

Each reader returns {"windows": [{"label": "5h", "used": percent, "resets_at": time or None}],
"ts": time of the data} or None. The data is as old as the agent's last turn or status line.
Claude and agy readers take an account label (AGENT_HOVER_ACCOUNT, see quota_tee.py): None is
the default account; another label reads <agent>@<label>.json only.
"""
import json
import re
import time
from pathlib import Path

from agent_hover import quota_tee, states

QUOTA_DIR = states.HOME / "quota"
STATUS_DIR = states.HOME / "status"  # <agent>-<session>.json: model, effort, context (quota_tee.py)
STATUS_KEEP_S = 7 * 86400
CORALLINE = states.real_home() / ".claude" / "coralline"


def _load(agent, account=None):
    if account is not None and not quota_tee.ACCOUNT_RE.fullmatch(str(account)):
        return None
    try:
        data = json.loads((QUOTA_DIR / f"{quota_tee.quota_name(agent, account)}.json").read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _label(minutes):
    if not isinstance(minutes, (int, float)) or minutes <= 0:
        return "?"
    if minutes % 1440 == 0:
        return f"{int(minutes // 1440)}d"
    return f"{int(minutes // 60)}h" if minutes % 60 == 0 else f"{int(minutes)}m"


def _coralline(span):
    """(used, resets_at, mtime) from the coralline store: one folder named <resets_at>_<used>."""
    best = None
    for p in (CORALLINE / f"limit-{span}.d").glob("*_*"):
        m = re.fullmatch(r"(\d{9,11})_(\d+(?:\.\d+)?)", p.name)
        if m:
            try:
                found = (float(m.group(2)), float(m.group(1)), p.stat().st_mtime)
            except OSError:
                continue
            best = found if best is None or found[2] > best[2] else best
    return best


def claude_quota(now=None, account=None):
    """A window that has reset already is left out (its use is no longer known), so an old
    claude.json (wrapper removed) does not hide the coralline store. The coralline store has no
    account, so only the default account falls back to it."""
    now = time.time() if now is None else now
    data = _load("claude", account)
    if data and isinstance(data.get("windows"), dict):
        labels = {"five_hour": "5h", "seven_day": "7d"}
        windows = [{"label": labels[k], "used": w["used"], "resets_at": w.get("resets_at")}
                   for k, w in data["windows"].items() if k in labels and isinstance(w, dict)
                   and isinstance(w.get("used"), (int, float)) and (w.get("resets_at") or now + 1) > now]
        if windows:
            return {"windows": windows, "ts": data.get("ts")}
    if account:
        return None
    found = [(label, _coralline(span)) for label, span in (("5h", "5h"), ("7d", "7d"))]
    found = [(label, c) for label, c in found if c and c[1] > now]
    windows = [{"label": label, "used": c[0], "resets_at": c[1]} for label, c in found if c]
    return {"windows": windows, "ts": max(c[2] for _, c in found if c)} if windows else None


def codex_quota(text, mtime=None):
    """From the end of a Codex session file: the last rate_limits record with windows."""
    for line in reversed((text or "").splitlines()):
        if '"rate_limits"' not in line:
            continue
        try:
            rec = json.loads(line)
            limits = (rec.get("payload") or {}).get("rate_limits") or {}
        except (ValueError, AttributeError):
            continue
        windows = [{"label": _label(w.get("window_minutes")), "used": float(w["used_percent"]),
                    "resets_at": w.get("resets_at") if isinstance(w.get("resets_at"), (int, float)) else None}
                   for w in (limits.get("primary"), limits.get("secondary"))
                   if isinstance(w, dict) and isinstance(w.get("used_percent"), (int, float))]
        if windows:
            return {"windows": windows, "ts": mtime}
    return None


def codex_quota_file(path, tail_bytes=262144):
    try:
        mtime = Path(path).stat().st_mtime
    except (OSError, TypeError):
        return None
    return codex_quota(states._file_part(path, tail_bytes, tail=True), mtime)


def _bucket_prefix(key):
    if key.endswith("-5h"):
        return key[:-3]
    if key.endswith("-weekly"):
        return key[:-7]
    return ""


def _valid_agy_bucket(b):
    return isinstance(b, dict) and isinstance(b.get("remaining"), (int, float)) and not isinstance(b.get("remaining"), bool)


def _window_from_bucket(label, b):
    return {
        "label": label,
        "used": round((1 - b["remaining"]) * 1000) / 10,
        "resets_at": b.get("resets_at"),
    }


def _windows_for_quota_bucket(buckets, qb):
    prefix = _bucket_prefix(qb)
    if prefix:
        parts = prefix.split("-")
        own_prefix = f"{parts[0]}-{parts[1]}-" if len(parts) >= 2 else ""
        windows = []
        for span, label in (("5h", "5h"), ("weekly", "7d")):
            b = buckets.get(f"{prefix}-{span}")
            if _valid_agy_bucket(b):
                windows.append(_window_from_bucket(label, b))
            elif own_prefix:
                # Dedicated model bucket (e.g. gemini-argon-wtu-weekly): check for a sibling
                # with a different middle token (e.g. gemini-argon-5h) without matching family-5h.
                alts = [bv for bk, bv in buckets.items()
                        if bk.startswith(own_prefix) and bk.endswith(f"-{span}") and _valid_agy_bucket(bv)]
                if alts:
                    windows.append(_window_from_bucket(label, min(alts, key=lambda x: x["remaining"])))
        return windows
    b = buckets.get(qb)
    if _valid_agy_bucket(b):
        label = (qb.rsplit("-", 1)[-1] or qb)[:12]
        return [_window_from_bucket(label, b)]
    return []


def _bucket_is_disabled(disabled, qb):
    if not disabled:
        return False
    if qb in disabled:
        return True
    prefix = _bucket_prefix(qb)
    return bool(prefix and (f"{prefix}-5h" in disabled or f"{prefix}-weekly" in disabled))


def agy_quota(model=None, account=None, model_id=None, quota_bucket=None):
    """The 5 h and weekly windows that apply to a model (the row's, else the status line's).
    Prefers agy 1.6.5+'s model.quota_bucket when present (resolving sibling 5h/weekly windows
    from the same bucket prefix); an explicit empty string means agy 1.6.5+ reported no
    governing bucket (custom model or no match). Otherwise falls back to matching model names
    against dedicated buckets (gemini-argon-...-weekly) or family buckets (gemini/3p)."""
    data = _load("agy", account)
    if not data or not isinstance(data.get("buckets"), dict):
        return None
    buckets = data["buckets"]
    disabled = {str(k) for k in (data.get("disabled") or ()) if isinstance(k, str)}
    if quota_bucket is None and not model and not model_id and "quota_bucket" in data:
        quota_bucket = data.get("quota_bucket")
    forced_family = None
    if isinstance(quota_bucket, str):
        qb = quota_bucket.strip()
        if not qb:
            return None
        windows = _windows_for_quota_bucket(buckets, qb)
        if windows:
            return {"windows": windows, "ts": data.get("ts")}
        if _bucket_is_disabled(disabled, qb):
            return None
        # If a named bucket disappeared from agy.json, keep any fallback inside its own family.
        if qb.startswith("gemini-"):
            forced_family = "gemini"
        elif qb.startswith("3p-"):
            forced_family = "3p"
    if model or model_id:
        names = [str(x).lower() for x in (model, model_id) if x]
    else:
        names = [str(x).lower() for x in (data.get("model"), data.get("display_name")) if x]
    if not names:
        return None
    family = forced_family or ("gemini" if any(n.startswith(("gemini", "orchestrator")) for n in names) else "3p")
    words = {w for n in names for w in re.split(r"[^a-z0-9.]+", n) if w}
    mine = []
    for key, b in buckets.items():
        if key.startswith(family + "-") and _valid_agy_bucket(b):
            mine.append((key, key[len(family) + 1:].split("-")[0], b))
    own = [x for x in mine if x[1] not in ("5h", "weekly") and x[1] in words]
    use = own or [x for x in mine if x[1] in ("5h", "weekly")]
    windows = []
    for span, label in (("5h", "5h"), ("weekly", "7d")):
        fits = [b for key, _, b in use if key.endswith("-" + span)]
        if fits:
            b = min(fits, key=lambda b: b["remaining"])
            windows.append(_window_from_bucket(label, b))
    return {"windows": windows, "ts": data.get("ts")} if windows else None


def session_status(agent, session):
    """{model, effort, ctx, tok_in, tok_out, ts} of one Claude or agy session, from its last
    status-line input, or None."""
    if not session or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{7,63}", str(session)):
        return None
    try:
        data = json.loads((STATUS_DIR / f"{agent}-{session}.json").read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def codex_status(text, mtime=None):
    """{model, effort, ctx, tok_in, tok_out, ts} of a Codex session from the end of its file:
    the last turn_context (model, effort) and token_count (context window use)."""
    out = {"model": None, "effort": None, "ctx": None, "tok_in": None, "tok_out": None, "ts": mtime}
    for line in reversed((text or "").splitlines()):
        if out["model"] is None and '"turn_context"' in line:
            try:
                p = json.loads(line).get("payload") or {}
            except (ValueError, AttributeError):
                continue
            out["model"], out["effort"] = p.get("model"), p.get("effort")
        elif out["ctx"] is None and '"token_count"' in line and '"info":{' in line.replace(" ", ""):
            try:
                info = (json.loads(line).get("payload") or {}).get("info") or {}
            except (ValueError, AttributeError):
                continue
            last, total = info.get("last_token_usage") or {}, info.get("total_token_usage") or {}
            window = info.get("model_context_window")
            if isinstance(window, (int, float)) and window > 0 and isinstance(last.get("total_tokens"), (int, float)):
                out["ctx"] = round(last["total_tokens"] * 1000 / window) / 10
            out["tok_in"], out["tok_out"] = total.get("input_tokens"), total.get("output_tokens")
        if out["model"] is not None and out["ctx"] is not None:
            break
    return out if out["model"] or out["ctx"] is not None else None


def codex_status_file(path, tail_bytes=262144):
    try:
        mtime = Path(path).stat().st_mtime
    except (OSError, TypeError):
        return None
    return codex_status(states._file_part(path, tail_bytes, tail=True), mtime)


def prune_status(now):
    """Delete status files not written for STATUS_KEEP_S (one file per session)."""
    for p in STATUS_DIR.glob("*.json") if STATUS_DIR.is_dir() else []:
        try:
            if now - p.stat().st_mtime > STATUS_KEEP_S:
                p.unlink(missing_ok=True)
        except OSError:
            continue
