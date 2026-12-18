import json
import os
import sys

from agent_hover import commands, search

SID = "c0b348df-bf25-4841-9495-522a07ba6561"
CX = "01a18016-a27f-73f1-b2a3-3e350ad2c36c"


def test_claude_options_kept_session_ones_dropped():
    argv = ["claude", "--allow-dangerously-skip-permissions", "--model", "claude-opus-5-5", "--effort", "high",
            "--resume", "1669b56a-55ee-466e-97f2-f3f42bad2da3", "--add-dir", "/a", "/b b", "-n", "x",
            "--permission-mode=plan", "-w", "--debug", "api", "--settings", '{"a": 1}', "fix the loader"]
    assert commands.resume_args("claude", argv) == [
        "--allow-dangerously-skip-permissions", "--model", "claude-opus-5-5", "--effort", "high",
        "--add-dir", "/a", "/b b", "--permission-mode=plan", "--debug", "api", "--settings", '{"a": 1}']
    assert commands.resume_args("claude", ["claude", "-c", "--", "--model", "x"]) == []
    assert commands.resume_args("claude", ["node", "/x/claude", "--chrome", "hello"]) == ["--chrome"]


def test_codex_options():
    argv = ["/opt/homebrew/bin/codex", "-m", "gpt-5.6-luna", "resume", CX, "-s", "read-only", "-C", "/w",
            "-c", 'model_reasoning_effort="high"', "--dangerously-bypass-approvals-and-sandbox", "-i", "a.png",
            "b.png", "-mgpt-6", "go on"]
    assert commands.resume_args("codex", argv) == [
        "-m", "gpt-5.6-luna", "-s", "read-only", "-c", 'model_reasoning_effort="high"',
        "--dangerously-bypass-approvals-and-sandbox", "-mgpt-6"]


def test_not_a_session():
    assert commands.agent_index("codex", ["codex", "app-server", "--listen", "unix://"]) is None
    assert commands.agent_index("codex", ["codex", "-m", "x", "exec", "hi"]) is None
    assert commands.agent_index("claude", ["claude", "-p", "hi"]) is None
    assert commands.agent_index("claude", ["python", "x.py", "y", "claude"]) is None
    assert commands.agent_index("codex", ["node", "/x/bin/codex", "resume"]) == 1
    assert commands.agent_index("codex", ["codex", "-p", "work"]) == 0  # Codex -p: a profile
    # Option values are no subcommand ("plugin" is one).
    assert commands.agent_index("claude", ["claude", "--add-dir", "a", "plugin", "--debug", "plugin"]) == 0
    assert commands.agent_index("claude", ["claude", "--debug", "plugin"]) == 0
    assert commands.agent_index("claude", ["claude", "--model", "m", "plugin", "list"]) is None


def test_remember_and_resume(monkeypatch, tmp_path):
    monkeypatch.setattr(commands, "COMMANDS", tmp_path / "commands.json")
    argvs = {10: ["claude", "--model", "m", "--effort", "high", "hi"], 11: ["zsh"],
             12: ["codex", "-s", "read-only"], 13: ["claude", "--effort", "low"]}
    monkeypatch.setattr(commands, "process_argv", lambda pid: argvs.get(pid))
    assert search.resume_command("claude", SID, "") == f"claude --resume {SID}"  # nothing saved
    commands.remember({SID: ("claude", 10), CX: ("codex", 12), "not-a-uuid": ("claude", 10)}, now=1000.0)
    commands.remember({"6d44ce41-6712-4ff3-8cb0-c682a7a20711": ("claude", 11)}, now=1000.0)  # not claude
    assert set(commands.load()) == {SID, CX}
    assert search.resume_command("claude", SID, "/p q") == f"cd '/p q' && claude --model m --effort high --resume {SID}"
    assert search.resume_command("codex", CX, "") == f"codex resume -s read-only {CX}"
    commands.remember({SID: ("claude", 13)}, now=2000.0)  # resumed later with other options
    assert search.resume_command("claude", SID, "") == f"claude --effort low --resume {SID}"
    commands.remember({}, now=2000.0 + commands.KEEP_DAYS * 86400 + 1)  # old entries go
    assert commands.load() == {}


def test_process_argv_and_parents():
    argv = commands.process_argv(os.getpid())
    assert argv and "python" in os.path.basename(argv[0]).lower() or argv[0] == sys.executable
    assert commands.parent_pids(os.getpid())[:2] == [os.getpid(), os.getppid()]


def test_remember_together_keeps_both(monkeypatch, tmp_path):
    import threading
    import time as t
    monkeypatch.setattr(commands, "COMMANDS", tmp_path / "commands.json")
    monkeypatch.setattr(commands, "process_argv", lambda pid: ["claude", "--effort", str(pid)])
    real_load = commands.load

    def slow_load():
        data = real_load()
        t.sleep(0.05)  # both would read the same old file without the lock
        return data

    monkeypatch.setattr(commands, "load", slow_load)
    sids = [SID, "6d44ce41-6712-4ff3-8cb0-c682a7a20711"]
    threads = [threading.Thread(target=commands.remember, args=({s: ("claude", 10 + i)},)) for i, s in enumerate(sids)]
    [th.start() for th in threads]
    [th.join() for th in threads]
    assert set(real_load()) == set(sids)


def test_resume_uses_the_last_model_in_place_of_the_saved_one():
    used = "claude-fable-5-2"
    argv = ["claude", "--model", "claude-opus-5-5", "--effort", "high"]
    assert commands.resume_args("claude", argv, used) == ["--model", used, "--effort", "high"]
    assert commands.resume_args("claude", ["claude", "--model=claude-opus-5-5"], used) == ["--model", used]
    assert commands.resume_args("claude", argv) == argv[1:]  # no transcript model: as saved
    # The same model: the saved value stays (the 1M-context suffix, an alias).
    assert commands.resume_args("claude", ["claude", "--model", "claude-opus-5-5[1m]"], "claude-opus-5-5") == [
        "--model", "claude-opus-5-5[1m]"]
    assert commands.resume_args("claude", ["claude", "--model", "opus"], "claude-opus-5-5") == ["--model", "opus"]
    assert commands.resume_args("claude", ["claude", "--model", "opus"], used) == ["--model", used]
    # No model option at start: none is added.
    assert commands.resume_args("claude", ["claude", "--effort", "low"], used) == ["--effort", "low"]
    # A strange value from a transcript is not used.
    assert commands.resume_args("claude", argv, "<synthetic>") == argv[1:]
    assert commands.resume_args("claude", argv, "x; rm -rf ~") == argv[1:]


def test_codex_resume_uses_the_last_model():
    for argv in (["codex", "-m", "gpt-a", "-s", "read-only"], ["codex", "-mgpt-a", "-s", "read-only"],
                 ["codex", "--model=gpt-a", "-s", "read-only"]):
        name = "--model" if argv[1].startswith("--") else "-m"
        assert commands.resume_args("codex", argv, "gpt-b") == [name, "gpt-b", "-s", "read-only"]
    assert commands.resume_args("codex", ["codex", "-m", "gpt-b"], "gpt-b") == ["-m", "gpt-b"]
    # No alias rule for Codex: a model whose name contains the saved one is another model.
    assert commands.resume_args("codex", ["codex", "-m", "fugu"], "fugu-ultra") == ["-m", "fugu-ultra"]


def test_claude_aliases_only_known_ones():
    # A known alias of the same family stays; opusplan runs Opus and Sonnet.
    assert commands.resume_args("claude", ["claude", "--model", "opusplan"], "claude-sonnet-5-5") == [
        "--model", "opusplan"]
    assert commands.resume_args("claude", ["claude", "--model", "opusplan"], "claude-fable-5-2") == [
        "--model", "claude-fable-5-2"]


def test_agy_options_kept_session_ones_dropped_and_resume_words(monkeypatch, tmp_path):
    monkeypatch.setattr(commands, "COMMANDS", tmp_path / "commands.json")
    argv = ["agy", "--dangerously-skip-permissions", "--model", "gemini-4-neon", "--effort", "high",
            "--mode", "auto", "--add-dir", "/extra", "-r", SID, "-i", "initial prompt", "--new-project"]
    assert commands.resume_args("agy", argv) == [
        "--dangerously-skip-permissions", "--model", "gemini-4-neon", "--effort", "high",
        "--mode", "auto", "--add-dir", "/extra"]
    assert commands.agent_index("agy", ["agy", "-p", "hi"]) is None
    assert commands.agent_index("agy", ["agy", "--hub"]) is None
    assert commands.agent_index("agy", ["agy", "agentapi", "send-message", SID, "hi"]) is None
    assert commands.agent_index("agy", ["agy", "--resume", SID]) == 0
    monkeypatch.setattr(commands, "process_argv", lambda pid: argv)
    commands.remember({SID: ("agy", 99)}, now=1000.0)
    assert commands.resume_words("agy", SID) == [
        "agy", "--dangerously-skip-permissions", "--model", "gemini-4-neon", "--effort", "high",
        "--mode", "auto", "--add-dir", "/extra", "--resume", SID]


def test_agy_exclusions_do_not_reject_claude_or_codex_prompts():
    assert commands.agent_index("claude", ["claude", "--model", "opus", "--", "changelog"]) == 0
    assert commands.agent_index("claude", ["claude", "changelog"]) == 0
    assert commands.agent_index("codex", ["codex", "help"]) == 0
    assert commands.agent_index("agy", ["agy", "changelog"]) is None
    assert commands.agent_index("agy", ["agy", "--model", "gemini-4-neon", "--", "changelog"]) == 0
    # Not a known alias: only an exact match keeps it.
    assert commands.resume_args("claude", ["claude", "--model", "claude"], "claude-opus-5-5") == [
        "--model", "claude-opus-5-5"]


def test_last_model_from_transcripts(monkeypatch, tmp_path):
    claude_dir, codex_dir = tmp_path / "claude" / "-w-app", tmp_path / "codex" / "2026" / "11" / "29"
    claude_dir.mkdir(parents=True)
    codex_dir.mkdir(parents=True)
    monkeypatch.setattr(search, "CLAUDE_PROJECTS", tmp_path / "claude")
    monkeypatch.setattr(search, "CODEX_SESSIONS", tmp_path / "codex")

    def line(**r):
        return json.dumps(r) + "\n"
    (claude_dir / f"{SID}.jsonl").write_text(
        line(type="assistant", message={"model": "claude-opus-5-5"})
        + line(type="user", message={"content": "pad " * 300})
        + line(type="assistant", message={"model": "claude-fable-5-2"})
        + line(type="assistant", isSidechain=True, message={"model": "claude-haiku-5-5"})  # a subagent
        + line(type="assistant", message={"model": "<synthetic>"})  # an error message
        + line(type="summary", summary="x"))
    assert search.last_model("claude", SID) == "claude-fable-5-2"
    assert search.last_model("claude", SID, chunk=64) == "claude-fable-5-2"  # lines cut by chunk edges
    (codex_dir / f"rollout-2026-11-29T10-00-00-{CX}.jsonl").write_text(
        line(type="session_meta", payload={"model_provider": "openai"})
        + line(type="turn_context", payload={"model": "gpt-a", "effort": "high"})
        + line(type="turn_context", payload={"model": "gpt-b", "effort": "high"})
        + line(type="response_item", payload={"type": "message"}))
    assert search.last_model("codex", CX, chunk=50) == "gpt-b"
    assert search.last_settings("codex", CX, chunk=50) == ("gpt-b", "high")
    assert search.last_settings("claude", SID) == ("claude-fable-5-2", None)  # Claude: no effort in it
    assert search.last_model("claude", "6d44ce41-6712-4ff3-8cb0-c682a7a20711") is None  # no transcript


def test_resume_command_takes_the_model_from_the_transcript(monkeypatch, tmp_path):
    monkeypatch.setattr(commands, "COMMANDS", tmp_path / "commands.json")
    monkeypatch.setattr(commands, "process_argv", lambda pid: ["claude", "--model", "claude-opus-5-5", "--effort", "high"])
    commands.remember({SID: ("claude", 10)}, now=1000.0)
    monkeypatch.setattr(search, "last_settings", lambda agent, sid: ("claude-fable-5-2", None))
    assert search.resume_command("claude", SID, "") == f"claude --model claude-fable-5-2 --effort high --resume {SID}"
    assert search.resume_command("claude", SID, "", model=False) == f"claude --model claude-opus-5-5 --effort high --resume {SID}"



def test_codex_resume_uses_the_last_effort():
    for opt, saved, want in (["-c", "model_reasoning_effort=low", "model_reasoning_effort=high"],
                             ["--config", 'model_reasoning_effort="low"', 'model_reasoning_effort="high"'],
                             ["-c", "model_reasoning_effort='low'", 'model_reasoning_effort="high"']):
        argv = ["codex", "-m", "gpt-a", opt, saved, "-c", "other=1"]
        assert commands.resume_args("codex", argv, "gpt-a", "high") == ["-m", "gpt-a", opt, want, "-c", "other=1"]
    # The attached forms, and the same effort (no change).
    assert commands.resume_args("codex", ["codex", "-cmodel_reasoning_effort=low"], None, "high") == [
        "-c", "model_reasoning_effort=high"]
    assert commands.resume_args("codex", ["codex", "--config=model_reasoning_effort=low"], None, "high") == [
        "--config", "model_reasoning_effort=high"]
    same = ["codex", "-c", "model_reasoning_effort=high"]
    assert commands.resume_args("codex", same, None, "high") == same[1:]
    # No effort option at start: none is added. A strange value is not used. Claude: not touched.
    assert commands.resume_args("codex", ["codex", "-m", "gpt-a"], None, "high") == ["-m", "gpt-a"]
    assert commands.resume_args("codex", ["codex", "-c", "model_reasoning_effort=low"], None, "x;y") == [
        "-c", "model_reasoning_effort=low"]
    assert commands.resume_args("claude", ["claude", "--effort", "low"], None, "high") == ["--effort", "low"]


def test_codex_resume_command_takes_model_and_effort(monkeypatch, tmp_path):
    monkeypatch.setattr(commands, "COMMANDS", tmp_path / "commands.json")
    monkeypatch.setattr(commands, "process_argv",
                        lambda pid: ["codex", "-m", "gpt-a", "-c", "model_reasoning_effort=low"])
    commands.remember({CX: ("codex", 12)}, now=1000.0)
    monkeypatch.setattr(search, "last_settings", lambda agent, sid: ("gpt-b", "xhigh"))
    assert search.resume_command("codex", CX, "") == f"codex resume -m gpt-b -c model_reasoning_effort=xhigh {CX}"
