"""The command line each agent session started with, so that a resume repeats its options.

The hook saves it at SessionStart or the first prompt (it walks up to the agent process). The
daemon also saves it each 30 s for running Claude sessions (Claude's ~/.claude/sessions/<pid>.json)
and for Codex tabs (the tab's job; Codex can run its hooks in its app-server, not under the tab). A
resume keeps the options (model, effort, permission mode, ...) and drops the ones that belong
to one start only: the prompt, resume/continue, the session ID, a new worktree.
"""
import ctypes
import fcntl
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from agent_hover import states

COMMANDS = states.HOME / "commands.json"  # session ID -> {"agent", "argv", "pid", "ts"}
KEEP_DAYS = 60

# Claude Code options (claude --help) that take a value; the variadic ones (<x...>) take every
# word up to the next option; [x] takes the next word unless it is an option.
CLAUDE_VALUE = {"--agent", "--agents", "--append-system-prompt", "--append-system-prompt-file", "--autocompact",
                "--debug-file", "--effort", "--environment", "--fallback-model", "--input-format", "--json-schema",
                "--max-budget-usd", "--model", "--output-format", "--permission-mode", "--permission-prompts",
                "--plugin-dir", "--plugin-url", "--remote-control-session-name-prefix", "--session-id",
                "--setting-sources", "--settings", "--system-prompt", "--system-prompt-file",
                "--system-prompt-snapshot", "-n", "--name"}
CLAUDE_MANY = {"--add-dir", "--allowedTools", "--allowed-tools", "--betas", "--disallowedTools",
               "--disallowed-tools", "--file", "--mcp-config", "--tools"}
CLAUDE_OPTIONAL = {"-d", "--debug", "--cloud", "--from-pr", "--prompt-suggestions", "--remote-control", "-r",
                   "--resume", "--teleport", "-w", "--worktree"}
CLAUDE_DROP = {"-r", "--resume", "-c", "--continue", "--session-id", "--fork-session", "-p", "--print", "-n",
               "--name", "-w", "--worktree", "--tmux", "--bg", "--background", "--cloud", "--desktop",
               "--teleport", "--from-pr", "--environment", "--file", "-h", "--help", "-v", "--version"}
# Codex (codex --help, codex resume --help: the same options).
CODEX_VALUE = {"-c", "--config", "--enable", "--disable", "--remote", "--remote-auth-token-env", "-m", "--model",
               "--local-provider", "-p", "--profile", "-s", "--sandbox", "-C", "--cd", "--add-dir", "-a",
               "--ask-for-approval"}
CODEX_MANY = {"-i", "--image"}
CODEX_OPTIONAL = set()
CODEX_DROP = {"-C", "--cd", "--worktree", "-i", "--image", "--last", "--all", "--include-non-interactive", "-h",
              "--help", "-V", "--version"}
# agy (agy --help).
AGY_VALUE = {"--add-dir", "--agent", "--conversation", "--effort", "--hub-port", "--input-format", "--json-schema",
             "--log-file", "--mode", "--model", "--output-format", "--print-timeout", "--project",
             "--prompt-interactive", "--resume", "--settings", "-i", "-r"}
AGY_MANY = set()
AGY_OPTIONAL = set()
AGY_DROP = {"-c", "--continue", "-r", "--resume", "--conversation", "-i", "--prompt-interactive", "-p", "--print",
            "--prompt", "--print-timeout", "--input-format", "--output-format", "--json-schema",
            "--disable-slash-commands", "--new-project", "--hub", "--hub-port", "-h", "--help", "-v", "--version"}
TABLES = {"claude": (CLAUDE_VALUE, CLAUDE_MANY, CLAUDE_OPTIONAL, CLAUDE_DROP),
          "codex": (CODEX_VALUE, CODEX_MANY, CODEX_OPTIONAL, CODEX_DROP),
          "agy": (AGY_VALUE, AGY_MANY, AGY_OPTIONAL, AGY_DROP)}


def process_argv(pid):
    """The argument list a running process started with (exact, not split from ps), or None."""
    try:
        pid = int(pid)
        if Path("/proc").is_dir():
            raw = Path(f"/proc/{pid}/cmdline").read_bytes()
            return [a.decode("utf-8", "replace") for a in raw.split(b"\0")[:-1]] or None
        if sys.platform != "darwin":
            return None
        libc = ctypes.CDLL(None, use_errno=True)
        argmax, size = ctypes.c_int(0), ctypes.c_size_t(ctypes.sizeof(ctypes.c_int))
        if libc.sysctl((ctypes.c_int * 2)(1, 8), 2, ctypes.byref(argmax), ctypes.byref(size), None, 0) != 0:
            return None  # CTL_KERN, KERN_ARGMAX
        buf, size = ctypes.create_string_buffer(argmax.value), ctypes.c_size_t(argmax.value)
        if libc.sysctl((ctypes.c_int * 3)(1, 49, pid), 3, buf, ctypes.byref(size), None, 0) != 0:
            return None  # KERN_PROCARGS2: argc, the program path, NUL padding, then argv
        raw = buf.raw[:size.value]
        argc = int.from_bytes(raw[:4], sys.byteorder)
        rest = raw[4:].partition(b"\0")[2].lstrip(b"\0")
        return [a.decode("utf-8", "replace") for a in rest.split(b"\0")[:argc]] or None
    except (OSError, ValueError, TypeError, AttributeError):
        return None


NOT_A_SESSION = {"app-server", "exec", "e", "mcp", "mcp-server", "login", "logout", "cloud", "apply", "sandbox",
                 "completion", "features", "doctor", "update", "plugin", "config", "setup-token", "install"}
AGY_NOT_A_SESSION = NOT_A_SESSION | {"plugins", "acp", "agent", "agents", "agentview", "changelog",
                                     "conversations", "help", "mic-serve", "models", "remote-control",
                                     "server", "usage", "agentapi"}


def option_groups(agent, words):
    """[(option name or None, [words])]: each option with its values, and each other word (the
    prompt, a subcommand, a session ID) alone with None. Words after "--" are the prompt."""
    value, many, optional, _ = TABLES.get(agent, (set(), set(), set(), set()))
    out, k = [], 0
    while k < len(words):
        word = words[k]
        k += 1
        if word == "--":
            out += [(None, [w]) for w in words[k:]]
            break
        if not word.startswith("-") or word == "-":
            out.append((None, [word]))
            continue
        if not word.startswith("--") and len(word) > 2 and word[:2] in value:
            name, attached = word[:2], True  # -mgpt-5, -cmodel_reasoning_effort=low (before the "=" split)
        else:
            name, attached = (word.split("=", 1)[0], True) if "=" in word else (word, False)
        group = [word]
        if not attached:
            if name in value and k < len(words):
                group.append(words[k])
                k += 1
            elif name in many:
                while k < len(words) and not words[k].startswith("-"):
                    group.append(words[k])
                    k += 1
            elif name in optional and k < len(words) and not words[k].startswith("-"):
                group.append(words[k])
                k += 1
        out.append((name, group))
    return out


def agent_index(agent, argv):
    """Index of the agent program in argv ("claude ...", "node /x/bin/codex ..."), or None. None
    too for a command that is no interactive session ("codex app-server", "claude mcp ...")."""
    for i, word in enumerate((argv or [])[:3]):
        if Path(word).name == agent:
            rest = argv[i + 1:]
            before_dd = rest[:rest.index("--")] if "--" in rest else rest
            groups = option_groups(agent, before_dd)
            first = next((g[0] for name, g in groups if name is None), None)
            excluded = AGY_NOT_A_SESSION if agent == "agy" else NOT_A_SESSION
            printed = (agent == "claude" and any(name in ("-p", "--print") for name, _ in groups)) or (
                agent == "agy" and any(name in ("-p", "--print", "--prompt", "--hub") for name, _ in groups))
            return None if first in excluded or printed else i
    return None


MODEL_OPTIONS = {"claude": {"--model"}, "codex": {"-m", "--model"}, "agy": {"--model"}}
MODEL_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@\[\]-]{0,79}")
EFFORT_RE = re.compile(r"[a-z]{1,20}")  # Codex reasoning effort: minimal, low, medium, high, xhigh, ...
EFFORT_KEY = "model_reasoning_effort"


def option_value(group):
    """The value of one option group: "--model x", "--model=x", "-mx", "-c key=v" -> x / key=v."""
    if len(group) > 1:
        return group[-1]
    word = group[0]
    if word.startswith("--"):
        return word.split("=", 1)[1] if "=" in word else ""
    return word[2:].removeprefix("=")


# Claude Code model aliases -> the model families they can run (opusplan: Opus to plan, else Sonnet).
CLAUDE_ALIASES = {"opus": {"opus"}, "sonnet": {"sonnet"}, "haiku": {"haiku"}, "fable": {"fable"},
                  "opusplan": {"opus", "sonnet"}}


def same_model(agent, saved, used):
    """True if the saved --model value already names the model the session used last: the same
    ID, the same with a suffix such as [1m] (Claude's 1M context), or a Claude alias of its
    family (opus for claude-opus-5-5). Codex model names must match exactly."""
    base = re.sub(r"\[[^\]]*\]$", "", saved) if agent == "claude" else saved
    if used == base:
        return True
    families = CLAUDE_ALIASES.get(base, set()) if agent == "claude" else set()
    return any(f"-{family}-" in f"-{used}-" for family in families)


def resume_args(agent, argv, model=None, effort=None):
    """The options of an agent's command line that a resume repeats, in their order. model: the
    model the session used last (its transcript); it replaces the --model / -m value when they
    differ (a /model change inside the session). effort (Codex): the reasoning effort of its last
    turn; it replaces the value of a -c / --config model_reasoning_effort=... option. An option
    that was not on the command line is not added."""
    i = agent_index(agent, argv)
    if i is None or agent not in TABLES:
        return []
    drop = TABLES[agent][3]
    use = model if model and MODEL_NAME_RE.fullmatch(model) else None
    use_effort = effort if agent == "codex" and effort and EFFORT_RE.fullmatch(effort) else None
    out = []
    for name, group in option_groups(agent, argv[i + 1:]):
        if not name or name in drop:
            continue
        if use and name in MODEL_OPTIONS.get(agent, ()):
            if not same_model(agent, option_value(group), use):
                group = [name, use]
        elif use_effort and name in ("-c", "--config"):
            key, eq, saved = option_value(group).partition("=")
            if key.strip() == EFFORT_KEY and eq and saved.strip().strip("'\"") != use_effort:
                quote = '"' if saved.strip()[:1] in ("'", '"') else ""
                group = [name, f"{EFFORT_KEY}={quote}{use_effort}{quote}"]
        out += group
    return out


def load():
    try:
        data = json.loads(COMMANDS.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save(data):
    states.ensure_dir(COMMANDS.parent)
    tmp = COMMANDS.with_suffix(f".tmp{os.getpid()}")
    tmp.write_text(json.dumps(data))
    os.replace(tmp, COMMANDS)


def remember(found, now=None):
    """Save {session ID: (agent, pid)}: the command line of each pid, when it is new for that
    session (a later resume with other options replaces it). Hooks and the daemon both write:
    the read and the write are done under one file lock."""
    now = time.time() if now is None else now
    states.ensure_dir(COMMANDS.parent)
    with open(COMMANDS.with_suffix(".lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        _remember(found, now)


def _remember(found, now):
    data, changed = load(), False
    for sid, (agent, pid) in found.items():
        if not states.UUID_RE.fullmatch(str(sid)) or data.get(sid, {}).get("pid") == pid:
            continue
        argv = process_argv(pid)
        if agent_index(agent, argv) is None:
            continue
        data[sid] = {"agent": agent, "argv": argv, "pid": pid, "ts": now}
        changed = True
    old = [sid for sid, v in data.items() if not isinstance(v, dict) or now - v.get("ts", 0) > KEEP_DAYS * 86400]
    for sid in old:
        del data[sid]
    if changed or old:
        save(data)


def parent_pids(pid, depth=6):
    """pid, its parent, and so on (one ps call)."""
    try:
        out = subprocess.run(["ps", "-A", "-o", "pid=,ppid="], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return [pid]
    parent = {}
    for line in out.split("\n"):
        parts = line.split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            parent[int(parts[0])] = int(parts[1])
    chain = [pid]
    while len(chain) < depth and parent.get(chain[-1], 0) > 1:
        chain.append(parent[chain[-1]])
    return chain


def remember_from_hook(agent, session_id, pid):
    """The hook's SessionStart: save the command line of the agent process above the hook."""
    for p in parent_pids(pid):
        if agent_index(agent, process_argv(p)) is not None:
            remember({session_id: (agent, p)})
            return


def resume_words(agent, session_id, model=None, effort=None):
    """The resume command for a session as a word list, with its saved options (and the model and
    Codex effort it used last in place of the saved ones, see resume_args)."""
    saved = load().get(session_id) or {}
    opts = resume_args(agent, saved.get("argv"), model, effort) if saved.get("agent") == agent else []
    if agent == "claude":
        return ["claude", *opts, "--resume", session_id]
    if agent == "agy":
        return ["agy", *opts, "--resume", session_id]
    return ["codex", "resume", *opts, session_id]
