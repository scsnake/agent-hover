import json
import os
import subprocess
import sys
import time
from pathlib import Path

from agent_hover import quota

TEE = Path(__file__).resolve().parent.parent / "agent_hover" / "quota_tee.py"


def run_tee(tmp_path, agent, payload, *command, account=None):
    env = {k: v for k, v in os.environ.items() if k != "AGENT_HOVER_ACCOUNT"}
    env.update({"AGENT_HOVER_HOME": str(tmp_path)}, **({"AGENT_HOVER_ACCOUNT": account} if account is not None else {}))
    args = [sys.executable, "-I", str(TEE), agent] + (["--", *command] if command else [])
    return subprocess.run(args, input=json.dumps(payload).encode(), capture_output=True, env=env)


def test_tee_saves_claude_limits_and_runs_the_command(tmp_path, monkeypatch):
    reset5, reset7 = int(time.time()) + 3600, int(time.time()) + 86400
    payload = {"model": {"id": "claude-opus-5-5"},
               "rate_limits": {"five_hour": {"used_percentage": 16, "resets_at": reset5},
                               "seven_day": {"used_percentage": 35.5, "resets_at": reset7}}}
    r = run_tee(tmp_path, "claude", payload, "sh", "-c", "cat | wc -c")
    assert r.returncode == 0 and int(r.stdout) == len(json.dumps(payload))  # same input, its output only
    monkeypatch.setattr(quota, "QUOTA_DIR", tmp_path / "quota")
    q = quota.claude_quota()
    assert q["windows"] == [{"label": "5h", "used": 16.0, "resets_at": reset5},
                            {"label": "7d", "used": 35.5, "resets_at": reset7}]


def test_tee_never_fails_the_status_line(tmp_path):
    env = {**os.environ, "AGENT_HOVER_HOME": str(tmp_path)}
    r = subprocess.run([sys.executable, "-I", str(TEE), "claude", "--", "echo", "bar"], input=b"not json",
                       capture_output=True, env=env)
    assert r.returncode == 0 and r.stdout == b"bar\n" and not (tmp_path / "quota").exists()


def test_agy_buckets_per_model(tmp_path, monkeypatch):
    payload = {"model": {"id": "gemini-3.8-flash-high", "display_name": "Gemini 3.8 Flash (High)"}, "quota": {
        "gemini-5h": {"remaining_fraction": 0.75, "reset_in_seconds": 600},
        "gemini-weekly": {"remaining_fraction": 0.5, "reset_in_seconds": 86400},
        "gemini-argon-wtu-weekly": {"remaining_fraction": 0.1, "reset_in_seconds": 7200},
        "3p-5h": {"remaining_fraction": 1.0, "reset_in_seconds": 0}}}
    assert run_tee(tmp_path, "agy", payload).returncode == 0
    monkeypatch.setattr(quota, "QUOTA_DIR", tmp_path / "quota")
    flash = quota.agy_quota()
    assert [(w["label"], w["used"]) for w in flash["windows"]] == [("5h", 25.0), ("7d", 50.0)]
    argon = quota.agy_quota("Gemini 4 Argon (High)")  # its own bucket only
    assert [(w["label"], w["used"]) for w in argon["windows"]] == [("7d", 90.0)]
    assert [(w["label"], w["used"]) for w in quota.agy_quota("gemini-4-argon-high")["windows"]] == [("7d", 90.0)]
    # Orchestrator uses Gemini quota whether passed as hook display label or agy 1.6.4 model ID.
    assert [(w["label"], w["used"]) for w in quota.agy_quota("Orchestrator (Neon)")["windows"]] == [("5h", 25.0), ("7d", 50.0)]
    assert [(w["label"], w["used"]) for w in quota.agy_quota("gemini-pro-orchestrator-neon")["windows"]] == [("5h", 25.0), ("7d", 50.0)]
    assert [(w["label"], w["used"]) for w in quota.agy_quota("claude-opus")["windows"]] == [("5h", 0.0)]
    assert [(w["label"], w["used"]) for w in quota.agy_quota("Claude Opus 5.5 (High)")["windows"]] == [("5h", 0.0)]


def test_agy_1_6_4_model_id_and_display_name(tmp_path, monkeypatch):
    from agent_hover import daemon
    sid = "458b21a3-3f6f-4e0d-ad44-ccab8caef0c6"
    payload = {
        "session_id": sid,
        "model": {"id": "custom-internal-id", "display_name": "Gemini Argon (High)", "effort": "high"},
        "quota": {
            "gemini-5h": {"remaining_fraction": 0.75, "reset_in_seconds": 600},
            "gemini-argon-wtu-weekly": {"remaining_fraction": 0.2, "reset_in_seconds": 7200},
            "3p-5h": {"remaining_fraction": 1.0, "reset_in_seconds": 0},
        },
    }
    assert run_tee(tmp_path, "agy", payload).returncode == 0
    monkeypatch.setattr(quota, "QUOTA_DIR", tmp_path / "quota")
    monkeypatch.setattr(quota, "STATUS_DIR", tmp_path / "status")
    st = quota.session_status("agy", sid)
    assert st["model"] == "Gemini Argon (High)" and st["model_id"] == "custom-internal-id"
    # Fallback without model arg uses both saved id and display_name.
    assert [(w["label"], w["used"]) for w in quota.agy_quota()["windows"]] == [("7d", 80.0)]
    # row_quotas falls back to status model/model_id when daemon models cache has no entry yet.
    recs = {"T1": {"agent": "agy", "agent_session": sid}}
    q = daemon.row_quotas(["T1"], recs, {"T1": st}, {}, None)
    assert [(w["label"], w["used"]) for w in q["T1"]["windows"]] == [("7d", 80.0)]
    # Matching row_model == st["model_id"] still pairs with st["model"] (display_name).
    q_by_id = daemon.row_quotas(["T1"], recs, {"T1": st}, {"T1": (1.0, "custom-internal-id")}, None)
    assert [(w["label"], w["used"]) for w in q_by_id["T1"]["windows"]] == [("7d", 80.0)]
    # A newer row_model differing from stale status uses row_model alone.
    q_new = daemon.row_quotas(["T1"], recs, {"T1": st}, {"T1": (1.0, "Claude Opus 5.5 (High)")}, None)
    assert [(w["label"], w["used"]) for w in q_new["T1"]["windows"]] == [("5h", 0.0)]


def test_codex_windows_from_session_tail():
    rec = {"type": "event_msg", "payload": {"type": "token_count", "rate_limits": {
        "primary": {"used_percent": 16.0, "window_minutes": 300, "resets_at": 1793513405},
        "secondary": {"used_percent": 34.0, "window_minutes": 10080, "resets_at": 1793777299}}}}
    q = quota.codex_quota("cut line\n" + json.dumps(rec) + "\n{}", mtime=5.0)
    assert q == {"windows": [{"label": "5h", "used": 16.0, "resets_at": 1793513405},
                             {"label": "7d", "used": 34.0, "resets_at": 1793777299}], "ts": 5.0}
    assert quota.codex_quota("{}") is None


def test_claude_from_coralline_store(tmp_path, monkeypatch):
    monkeypatch.setattr(quota, "QUOTA_DIR", tmp_path / "none")
    monkeypatch.setattr(quota, "CORALLINE", tmp_path)
    (tmp_path / "limit-5h.d" / "1793506800_016.000").mkdir(parents=True)
    (tmp_path / "limit-7d.d" / "1793703600_035.000").mkdir(parents=True)
    q = quota.claude_quota(now=0)
    assert [(w["label"], w["used"], w["resets_at"]) for w in q["windows"]] == [
        ("5h", 16.0, 1793506800.0), ("7d", 35.0, 1793703600.0)]


def test_tee_saves_session_status(tmp_path, monkeypatch):
    sid = "d80d1af4-96fd-42bc-9aca-bf1de4130e11"
    payload = {"session_id": sid, "model": {"id": "claude-opus-5-5", "display_name": "Opus 5.5"},
               "effort": {"level": "high"},
               "context_window": {"used_percentage": 31, "total_input_tokens": 310700, "total_output_tokens": 330}}
    assert run_tee(tmp_path, "claude", payload).returncode == 0
    monkeypatch.setattr(quota, "STATUS_DIR", tmp_path / "status")
    st = quota.session_status("claude", sid)
    assert (st["model"], st["effort"], st["ctx"], st["tok_in"], st["tok_out"]) == ("Opus 5.5", "high", 31.0, 310700.0, 330.0)
    assert quota.session_status("claude", "../../etc/passwd") is None
    bad = run_tee(tmp_path, "claude", {**payload, "session_id": "../x"})
    assert bad.returncode == 0 and sorted(p.name for p in (tmp_path / "status").iterdir()) == [f"claude-{sid}.json"]


def test_tee_saves_agy_subagents(tmp_path, monkeypatch):
    sid = "458b21a3-3f6f-4e0d-ad44-ccab8caef0c6"
    sub = {"name": "self", "role": "Prime Number Lister", "model": "Gemini 4 Hydrogen (High)", "status": "running"}
    payload = {"session_id": sid, "conversation_id": sid, "agent_state": "idle",
               "model": {"id": "Gemini 4 Hydrogen (High)", "display_name": "Gemini 4 Hydrogen (High)", "effort": "high"},
               "subagents": [sub, {"name": "self", "role": "r" * 1000, "status": None}, "junk"]}
    assert run_tee(tmp_path, "agy", payload).returncode == 0
    monkeypatch.setattr(quota, "STATUS_DIR", tmp_path / "status")
    subs = quota.session_status("agy", sid)["subagents"]
    assert subs[0] == sub and len(subs) == 2
    assert subs[1] == {"name": "self", "role": "r" * 300, "model": "", "status": ""}
    assert run_tee(tmp_path, "agy", {**payload, "subagents": [sub] * 50}).returncode == 0
    assert len(quota.session_status("agy", sid)["subagents"]) == 20
    assert run_tee(tmp_path, "agy", {k: v for k, v in payload.items() if k != "subagents"}).returncode == 0
    assert quota.session_status("agy", sid)["subagents"] is None
    assert run_tee(tmp_path, "claude", {**payload, "session_id": "d80d1af4-96fd-42bc-9aca-bf1de4130e11"}).returncode == 0
    assert "subagents" not in quota.session_status("claude", "d80d1af4-96fd-42bc-9aca-bf1de4130e11")


def test_codex_status_from_session_tail():
    ctx = {"type": "turn_context", "payload": {"model": "gpt-5.6-sol", "effort": "high"}}
    tok = {"type": "event_msg", "payload": {"type": "token_count", "info": {
        "total_token_usage": {"input_tokens": 1655140, "output_tokens": 18652},
        "last_token_usage": {"total_tokens": 124146}, "model_context_window": 258400}}}
    st = quota.codex_status("\n".join(json.dumps(x) for x in (ctx, tok)), mtime=7.0)
    assert (st["model"], st["effort"], st["ctx"], st["tok_in"], st["tok_out"], st["ts"]) == (
        "gpt-5.6-sol", "high", 48.0, 1655140, 18652, 7.0)


def test_idle_claude_session_does_not_replace_newer_limits(tmp_path, monkeypatch):
    now = time.time()
    monkeypatch.setattr(quota, "QUOTA_DIR", tmp_path / "quota")

    def send(used5, reset5, used7=10, reset7=None):
        payload = {"rate_limits": {"five_hour": {"used_percentage": used5, "resets_at": reset5},
                                   "seven_day": {"used_percentage": used7, "resets_at": reset7 or now + 86400}}}
        assert run_tee(tmp_path, "claude", payload).returncode == 0
        return {w["label"]: w["used"] for w in quota.claude_quota()["windows"]}

    assert send(20, now + 3000)["5h"] == 20
    assert send(12, now + 3000)["5h"] == 20       # an idle session, same window, older reading
    assert send(30, now + 3000)["5h"] == 30       # use grows
    assert send(50, now - 100)["5h"] == 30        # a window that has reset already
    assert send(5, now + 3000 + 18000)["5h"] == 5  # a new window
    assert send(40, now + 3000)["5h"] == 5        # an old window from an idle session


def test_reset_claude_windows_fall_back_to_coralline(tmp_path, monkeypatch):
    T = 1793500000
    monkeypatch.setattr(quota, "QUOTA_DIR", tmp_path / "quota")
    monkeypatch.setattr(quota, "CORALLINE", tmp_path / "coralline")
    (tmp_path / "quota").mkdir()
    (tmp_path / "quota" / "claude.json").write_text(json.dumps({"windows": {
        "five_hour": {"used": 80, "resets_at": T + 100}, "seven_day": {"used": 40, "resets_at": T + 900}}, "ts": T}))
    assert [w["label"] for w in quota.claude_quota(now=T + 500)["windows"]] == ["7d"]  # 5h has reset
    (tmp_path / "coralline" / "limit-5h.d" / f"{T + 2000}_012.000").mkdir(parents=True)
    q = quota.claude_quota(now=T + 1000)  # both windows of claude.json have reset
    assert [(w["label"], w["used"]) for w in q["windows"]] == [("5h", 12.0)]
    assert quota.claude_quota(now=T + 3000) is None


def test_tee_ignores_true_false_numbers(tmp_path, monkeypatch):
    payload = {"rate_limits": {"five_hour": {"used_percentage": True, "resets_at": 1793506800},
                               "seven_day": {"used_percentage": 35, "resets_at": False}}}
    assert run_tee(tmp_path, "claude", payload).returncode == 0
    monkeypatch.setattr(quota, "QUOTA_DIR", tmp_path / "quota")
    assert quota.claude_quota(now=0)["windows"] == [{"label": "7d", "used": 35.0, "resets_at": None}]


def agy_payload(sid, weekly_left):
    return {"session_id": sid, "model": {"id": "gemini-3.8-flash-high"}, "quota": {
        "gemini-5h": {"remaining_fraction": 1.0, "reset_in_seconds": 600},
        "gemini-weekly": {"remaining_fraction": weekly_left, "reset_in_seconds": 86400}}}


def test_agy_accounts_keep_their_own_limits(tmp_path, monkeypatch):
    main, other = "458b21a3-3f6f-4e0d-ad44-ccab8caef0c6", "b7eb87ee-8095-4037-8ecd-48ea2ca692ea"
    assert run_tee(tmp_path, "agy", agy_payload(main, 0.2)).returncode == 0
    assert run_tee(tmp_path, "agy", agy_payload(other, 0.9), account="second").returncode == 0
    assert sorted(p.name for p in (tmp_path / "quota").iterdir()) == ["agy.json", "agy@second.json"]
    monkeypatch.setattr(quota, "QUOTA_DIR", tmp_path / "quota")
    monkeypatch.setattr(quota, "STATUS_DIR", tmp_path / "status")
    assert quota.session_status("agy", main)["account"] is None
    assert quota.session_status("agy", other)["account"] == "second"
    week = lambda q: [w["used"] for w in q["windows"] if w["label"] == "7d"]
    assert week(quota.agy_quota()) == [80.0]
    assert week(quota.agy_quota(account="second")) == [10.0]
    assert quota.agy_quota(account="third") is None
    assert quota.agy_quota(account="../agy") is None  # a label never leaves the quota folder


def test_claude_account_has_no_coralline_fallback(tmp_path, monkeypatch):
    reset = int(time.time()) + 3600
    payload = {"rate_limits": {"five_hour": {"used_percentage": 40, "resets_at": reset}}}
    assert run_tee(tmp_path, "claude", payload, account="work").returncode == 0
    assert sorted(p.name for p in (tmp_path / "quota").iterdir()) == [".claude@work.lock", "claude@work.json"]
    monkeypatch.setattr(quota, "QUOTA_DIR", tmp_path / "quota")
    monkeypatch.setattr(quota, "CORALLINE", tmp_path / "coralline")
    (tmp_path / "coralline" / "limit-5h.d" / f"{reset}_016.000").mkdir(parents=True)
    assert [w["used"] for w in quota.claude_quota(account="work")["windows"]] == [40.0]
    assert [w["used"] for w in quota.claude_quota()["windows"]] == [16.0]  # default: coralline
    assert quota.claude_quota(account="other") is None


def test_bad_account_label_is_the_default_account(tmp_path):
    assert run_tee(tmp_path, "agy", agy_payload("458b21a3-3f6f-4e0d-ad44-ccab8caef0c6", 0.5),
                   account="../x").returncode == 0
    assert sorted(p.name for p in (tmp_path / "quota").iterdir()) == ["agy.json"]


def test_daemon_rows_use_their_own_account(tmp_path, monkeypatch):
    from agent_hover import daemon
    a, b = "458b21a3-3f6f-4e0d-ad44-ccab8caef0c6", "b7eb87ee-8095-4037-8ecd-48ea2ca692ea"
    assert run_tee(tmp_path, "agy", agy_payload(a, 0.2)).returncode == 0
    assert run_tee(tmp_path, "agy", agy_payload(b, 0.9), account="second").returncode == 0
    monkeypatch.setattr(quota, "QUOTA_DIR", tmp_path / "quota")
    monkeypatch.setattr(quota, "STATUS_DIR", tmp_path / "status")
    recs = {"T1": {"agent": "agy", "agent_session": a}, "T2": {"agent": "agy", "agent_session": b},
            "T3": {"agent": "codex"}}
    statuses = {sid: quota.session_status("agy", r["agent_session"]) for sid, r in recs.items() if r["agent"] == "agy"}
    codex_q = {"windows": [], "ts": 1}
    q = daemon.row_quotas(list(recs), recs, statuses, {}, codex_q)
    week = lambda sid: [w["used"] for w in q[sid]["windows"] if w["label"] == "7d"]
    assert week("T1") == [80.0] and week("T2") == [10.0] and q["T3"] is codex_q


def test_tee_saves_agy_tool_confirmation_pending(tmp_path, monkeypatch):
    sid = "458b21a3-3f6f-4e0d-ad44-ccab8caef0c6"
    base = {"session_id": sid, "conversation_id": sid, "model": {"id": "Gemini 4 Hydrogen (High)"}}
    monkeypatch.setattr(quota, "STATUS_DIR", tmp_path / "status")
    assert run_tee(tmp_path, "agy", {**base, "tool_confirmation_pending": True}).returncode == 0
    assert quota.session_status("agy", sid).get("tool_confirmation_pending") is True
    # False, omitted, or non-bool values omit the key.
    for extra in ({"tool_confirmation_pending": False}, {}, {"tool_confirmation_pending": "yes"}):
        assert run_tee(tmp_path, "agy", {**base, **extra}).returncode == 0
        assert "tool_confirmation_pending" not in quota.session_status("agy", sid)
    # Claude payloads never write tool_confirmation_pending.
    csid = "d80d1af4-96fd-42bc-9aca-bf1de4130e11"
    assert run_tee(tmp_path, "claude", {"session_id": csid, "tool_confirmation_pending": True}).returncode == 0
    assert "tool_confirmation_pending" not in quota.session_status("claude", csid)


def test_tee_saves_agy_transcript_task_count_and_agent_state(tmp_path, monkeypatch):
    sid = "458b21a3-3f6f-4e0d-ad44-ccab8caef0c6"
    tpath = f"/Users/u/.gemini/antigravity-cli/brain/{sid}/.system_generated/logs/transcript.jsonl"
    base = {"session_id": sid, "conversation_id": sid, "model": {"id": "Gemini 4 Neon (High)"}}
    monkeypatch.setattr(quota, "STATUS_DIR", tmp_path / "status")

    assert run_tee(tmp_path, "agy", {
        **base, "transcript_path": tpath, "task_count": 2, "agent_state": "tool_use",
    }).returncode == 0
    st = quota.session_status("agy", sid)
    assert st["transcript_path"] == tpath
    assert st["task_count"] == 2
    assert st["agent_state"] == "tool_use"

    # Zero, negative, bool, or non-int task_count and blank strings are omitted.
    for bad_tc in (0, -1, True, False, "2", None):
        assert run_tee(tmp_path, "agy", {
            **base, "transcript_path": "   ", "task_count": bad_tc, "agent_state": "",
        }).returncode == 0
        st = quota.session_status("agy", sid)
        assert "task_count" not in st
        assert "transcript_path" not in st
        assert "agent_state" not in st

    # Claude payloads never write agy-specific fields.
    csid = "d80d1af4-96fd-42bc-9aca-bf1de4130e11"
    assert run_tee(tmp_path, "claude", {
        "session_id": csid, "transcript_path": tpath, "task_count": 3, "agent_state": "working",
    }).returncode == 0
    cst = quota.session_status("claude", csid)
    assert "transcript_path" not in cst and "task_count" not in cst and "agent_state" not in cst


def test_agy_1_6_5_quota_bucket_resolution(tmp_path, monkeypatch):
    from agent_hover import daemon
    sid = "458b21a3-3f6f-4e0d-ad44-ccab8caef0c6"
    payload = {
        "session_id": sid,
        "version": "1.6.5",
        "model": {
            "id": "gemini-pro-orchestrator",
            "display_name": "Orchestrator (Claude)",
            "quota_bucket": "3p-weekly",
        },
        "quota": {
            "gemini-5h": {"remaining_fraction": 0.75, "reset_in_seconds": 600},
            "gemini-weekly": {"remaining_fraction": 0.5, "reset_in_seconds": 86400},
            "3p-5h": {"remaining_fraction": 0.9, "reset_in_seconds": 1200},
            "3p-weekly": {"remaining_fraction": 0.6, "reset_in_seconds": 72000},
            "3p-disabled-5h": {"remaining_fraction": 0.1, "reset_in_seconds": 100, "disabled": True},
            "gemini-argon-wtu-weekly": {"remaining_fraction": 0.2, "reset_in_seconds": 7200},
            "gemini-daily": {"remaining_fraction": 0.3, "reset_in_seconds": 3600},
        },
    }
    assert run_tee(tmp_path, "agy", payload).returncode == 0
    monkeypatch.setattr(quota, "QUOTA_DIR", tmp_path / "quota")
    monkeypatch.setattr(quota, "STATUS_DIR", tmp_path / "status")
    st = quota.session_status("agy", sid)
    assert st["quota_bucket"] == "3p-weekly"
    saved_q = json.loads((tmp_path / "quota" / "agy.json").read_text())
    assert "3p-disabled-5h" not in saved_q["buckets"]
    # Orchestrator with 3p planner resolves 3p sibling windows via model.quota_bucket, not gemini.
    assert [(w["label"], w["used"]) for w in quota.agy_quota()["windows"]] == [("5h", 10.0), ("7d", 40.0)]
    recs = {"T1": {"agent": "agy", "agent_session": sid}}
    q = daemon.row_quotas(["T1"], recs, {"T1": st}, {"T1": (1.0, "Orchestrator (Claude)")}, None)
    assert [(w["label"], w["used"]) for w in q["T1"]["windows"]] == [("5h", 10.0), ("7d", 40.0)]
    # Explicit model arg ignores another tab's saved quota_bucket in agy.json.
    assert [(w["label"], w["used"]) for w in quota.agy_quota("Gemini Neon (High)")["windows"]] == [
        ("5h", 25.0), ("7d", 50.0)
    ]
    # Newer row_model differing from stale status does not use stale quota_bucket.
    q_switched = daemon.row_quotas(["T1"], recs, {"T1": st}, {"T1": (1.0, "Gemini Neon (High)")}, None)
    assert [(w["label"], w["used"]) for w in q_switched["T1"]["windows"]] == [("5h", 25.0), ("7d", 50.0)]
    # Dedicated model bucket via quota_bucket picks only that bucket group.
    q_argon = quota.agy_quota("opaque-id", quota_bucket="gemini-argon-wtu-weekly")
    assert [(w["label"], w["used"]) for w in q_argon["windows"]] == [("7d", 80.0)]
    # Non-5h/weekly bucket key renders directly with its short suffix label.
    q_daily = quota.agy_quota("opaque-id", quota_bucket="gemini-daily")
    assert [(w["label"], w["used"]) for w in q_daily["windows"]] == [("daily", 70.0)]
    # Stale/missing quota_bucket falls back to the model-name heuristic.
    q_stale = quota.agy_quota("Gemini Neon (High)", quota_bucket="removed-bucket-weekly")
    assert [(w["label"], w["used"]) for w in q_stale["windows"]] == [("5h", 25.0), ("7d", 50.0)]


def test_agy_1_6_5_omitted_quota_bucket_custom_model_vs_unloaded(tmp_path, monkeypatch):
    from agent_hover import daemon
    sid_custom = "458b21a3-3f6f-4e0d-ad44-ccab8caef0c6"
    sid_new = "b7eb87ee-8095-4037-8ecd-48ea2ca692ea"
    sid_old = "d80d1af4-96fd-42bc-9aca-bf1de4130e11"
    monkeypatch.setattr(quota, "QUOTA_DIR", tmp_path / "quota")
    monkeypatch.setattr(quota, "STATUS_DIR", tmp_path / "status")

    # agy 1.6.5+ with loaded quota + custom model omits model.quota_bucket -> no quota shown.
    custom_payload = {
        "session_id": sid_custom,
        "version": "1.6.5",
        "model": {"id": "gemini-api://my-model", "display_name": "My Custom"},
        "quota": {
            "gemini-5h": {"remaining_fraction": 0.8, "reset_in_seconds": 600},
            "3p-5h": {"remaining_fraction": 0.9, "reset_in_seconds": 600},
        },
    }
    assert run_tee(tmp_path, "agy", custom_payload).returncode == 0
    st_custom = quota.session_status("agy", sid_custom)
    assert st_custom["quota_bucket"] == ""
    assert quota.agy_quota() is None
    recs = {"T1": {"agent": "agy", "agent_session": sid_custom}}
    assert daemon.row_quotas(["T1"], recs, {"T1": st_custom}, {}, None)["T1"] is None

    # agy 1.6.5+ new tab before its own quota loads (empty quota) keeps heuristic fallback on cached agy.json.
    unloaded_payload = {
        "session_id": sid_new,
        "version": "1.6.5",
        "model": {"id": "gemini-4-neon-high", "display_name": "Gemini Neon (High)"},
        "quota": {},
    }
    assert run_tee(tmp_path, "agy", unloaded_payload).returncode == 0
    st_new = quota.session_status("agy", sid_new)
    assert "quota_bucket" not in st_new
    recs2 = {"T2": {"agent": "agy", "agent_session": sid_new}}
    q_new = daemon.row_quotas(["T2"], recs2, {"T2": st_new}, {}, None)["T2"]
    assert [(w["label"], w["used"]) for w in q_new["windows"]] == [("5h", 20.0)]

    # agy 1.6.4 omits model.quota_bucket -> falls back to heuristic.
    old_payload = {
        "session_id": sid_old,
        "version": "1.6.4",
        "model": {"id": "claude-opus-5-5-high", "display_name": "Claude Opus 5.5 (High)"},
        "quota": {"3p-5h": {"remaining_fraction": 0.9, "reset_in_seconds": 600}},
    }
    assert run_tee(tmp_path, "agy", old_payload).returncode == 0
    st_old = quota.session_status("agy", sid_old)
    assert "quota_bucket" not in st_old
    assert [(w["label"], w["used"]) for w in quota.agy_quota()["windows"]] == [("5h", 10.0)]


def test_agy_1_6_5_disabled_quota_clears_cache_and_blocks_wrong_family_fallback(tmp_path, monkeypatch):
    sid = "458b21a3-3f6f-4e0d-ad44-ccab8caef0c6"
    monkeypatch.setattr(quota, "QUOTA_DIR", tmp_path / "quota")
    monkeypatch.setattr(quota, "STATUS_DIR", tmp_path / "status")

    # 1. Start with active gemini + 3p buckets.
    active_payload = {
        "session_id": sid,
        "version": "1.6.5",
        "model": {"id": "gemini-4-neon-high", "display_name": "Gemini Neon (High)", "quota_bucket": "gemini-5h"},
        "quota": {"gemini-5h": {"remaining_fraction": 0.2, "reset_in_seconds": 600}},
    }
    assert run_tee(tmp_path, "agy", active_payload).returncode == 0
    assert [(w["label"], w["used"]) for w in quota.agy_quota()["windows"]] == [("5h", 80.0)]

    # 2. All buckets become disabled -> cached agy.json is cleared (stale 80% does not linger).
    all_disabled = {
        "session_id": sid,
        "version": "1.6.5",
        "model": {"id": "gemini-4-neon-high", "display_name": "Gemini Neon (High)"},
        "quota": {"gemini-5h": {"remaining_fraction": 0.2, "reset_in_seconds": 600, "disabled": True}},
    }
    assert run_tee(tmp_path, "agy", all_disabled).returncode == 0
    assert quota.agy_quota() is None
    st = quota.session_status("agy", sid)
    assert st["quota_bucket"] == ""
    assert quota.agy_quota("Gemini Neon (High)", quota_bucket=st["quota_bucket"]) is None

    # 3. Disabled 3p buckets while gemini is active: Orchestrator (Claude) with quota_bucket="3p-weekly"
    #    must return None instead of falling back to "orchestrator" -> gemini.
    partial_disabled = {
        "session_id": sid,
        "version": "1.6.5",
        "model": {"id": "gemini-4-neon-high", "display_name": "Gemini Neon (High)", "quota_bucket": "gemini-5h"},
        "quota": {
            "gemini-5h": {"remaining_fraction": 0.75, "reset_in_seconds": 600},
            "3p-5h": {"remaining_fraction": 0.9, "reset_in_seconds": 600, "disabled": True},
            "3p-weekly": {"remaining_fraction": 0.6, "reset_in_seconds": 3600, "disabled": True},
        },
    }
    assert run_tee(tmp_path, "agy", partial_disabled).returncode == 0
    assert quota.agy_quota("Orchestrator (Claude)", quota_bucket="3p-weekly") is None
    # Missing 3p bucket (not in disabled list) still stays inside 3p family and never shows gemini.
    assert quota.agy_quota("Orchestrator (Claude)", quota_bucket="3p-special-weekly") is None


def test_agy_1_6_5_row_quotas_timestamp_ordering_and_asymmetric_dedicated_sibling(tmp_path, monkeypatch):
    from agent_hover import daemon
    sid = "458b21a3-3f6f-4e0d-ad44-ccab8caef0c6"
    monkeypatch.setattr(quota, "QUOTA_DIR", tmp_path / "quota")
    monkeypatch.setattr(quota, "STATUS_DIR", tmp_path / "status")

    payload = {
        "session_id": sid,
        "version": "1.6.5",
        "model": {"id": "claude-opus-5-5-high", "display_name": "Claude Opus 5.5 (High)", "quota_bucket": "3p-weekly"},
        "quota": {
            "gemini-5h": {"remaining_fraction": 0.75, "reset_in_seconds": 600},
            "gemini-argon-5h": {"remaining_fraction": 0.85, "reset_in_seconds": 600},
            "gemini-argon-wtu-weekly": {"remaining_fraction": 0.2, "reset_in_seconds": 7200},
            "3p-5h": {"remaining_fraction": 0.9, "reset_in_seconds": 600},
            "3p-weekly": {"remaining_fraction": 0.6, "reset_in_seconds": 7200},
        },
    }
    assert run_tee(tmp_path, "agy", payload).returncode == 0
    st = quota.session_status("agy", sid)

    # Idle /model switch: status (Claude, ts=200) is newer than hook record (Gemini, ts=100) -> use status.
    st_newer = {**st, "ts": 200.0}
    recs_old = {"T1": {"agent": "agy", "agent_session": sid, "ts": 100.0}}
    q_idle = daemon.row_quotas(["T1"], recs_old, {"T1": st_newer}, {"T1": (150.0, "Gemini Neon (High)")}, None)
    assert [(w["label"], w["used"]) for w in q_idle["T1"]["windows"]] == [("5h", 10.0), ("7d", 40.0)]

    # Idle /model switch to custom model (quota_bucket=""): newer status returns None instead of old model's quota.
    st_custom = {**st, "model": "My Custom", "model_id": "gemini-api://custom", "quota_bucket": "", "ts": 200.0}
    q_custom = daemon.row_quotas(["T1"], recs_old, {"T1": st_custom}, {"T1": (150.0, "Gemini Neon (High)")}, None)
    assert q_custom["T1"] is None

    # Hook ran after switch (rec ts=300 >= status ts=200): hook's row_model wins over stale status.
    recs_new = {"T1": {"agent": "agy", "agent_session": sid, "ts": 300.0}}
    q_hook = daemon.row_quotas(["T1"], recs_new, {"T1": st_newer}, {"T1": (300.0, "Gemini Neon (High)")}, None)
    assert [(w["label"], w["used"]) for w in q_hook["T1"]["windows"]] == [("5h", 25.0)]

    # Asymmetric dedicated sibling: gemini-argon-wtu-weekly also finds gemini-argon-5h without matching gemini-5h.
    q_asym = quota.agy_quota("opaque-id", quota_bucket="gemini-argon-wtu-weekly")
    assert [(w["label"], w["used"]) for w in q_asym["windows"]] == [("5h", 15.0), ("7d", 80.0)]

