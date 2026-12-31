"""Point AGENT_HOVER_HOME at a temp folder before any test imports agent_hover.

The paths in agent_hover.states (state, log, buried.json) are set at import time, so a test
that forgets to patch one of them would otherwise write to the real ~/.agent-hover
(the daemon's log() did: fake "raise_request" lines for session "S" in the real log).
"""
import os
import tempfile

os.environ["AGENT_HOVER_HOME"] = tempfile.mkdtemp(prefix="agent-hover-test-")
os.environ["AGENT_HOVER_ALLOW_FILE_REQUESTS"] = "1"

import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def quiet_keyboard(monkeypatch):
    """The daemon waits while the person types; tests must not depend on the real keyboard."""
    from agent_hover import daemon
    monkeypatch.setattr(daemon, "keyboard_idle_s", lambda: 1e9)


@pytest.fixture(autouse=True)
def no_real_agent_config(monkeypatch, tmp_path_factory):
    """Install tests must never plan or write the real agy files (hooks.json, settings.json)."""
    from agent_hover import config_edit, herdr_cli, quota
    away = tmp_path_factory.mktemp("no-real-config")
    monkeypatch.setattr(config_edit, "AGY_FILE", away / "gemini-config" / "hooks.json")
    monkeypatch.setattr(config_edit, "AGY_SETTINGS", away / "agy-settings.json")
    monkeypatch.setattr(config_edit, "AGY_PROFILES_DIR", away / "agy-profiles")
    monkeypatch.setattr(quota, "CORALLINE", away / "coralline")
    monkeypatch.setattr(herdr_cli, "HERDR_CONFIG_DIR", away / "herdr-config")
    for env_key in ("HERDR_SOCKET_PATH", "HERDR_PANE_ID", "HERDR_PANE"):
        monkeypatch.delenv(env_key, raising=False)


@pytest.fixture(autouse=True)
def no_real_transcripts(monkeypatch, tmp_path_factory):
    """Transcript lookups (resume model, titles) must never read the real ~/.claude, ~/.codex,
    ~/.gemini or ~/.agent-bus: a test session ID can match a real file there."""
    from agent_hover import agents, reopen, search
    away = tmp_path_factory.mktemp("no-real-transcripts")
    monkeypatch.setattr(search, "CLAUDE_PROJECTS", away / "claude-projects")
    monkeypatch.setattr(search, "CODEX_SESSIONS", away / "codex-sessions")
    monkeypatch.setattr(agents, "AGY_BRAIN", away / "agy-brain")
    monkeypatch.setattr(agents, "AGY_PROFILES", away / "agy-profiles")
    monkeypatch.setattr(reopen, "AGY_CONVERSATIONS", away / "agy-conversations")
    monkeypatch.setattr(reopen, "BUS_DB", away / "agent-bus" / "bus.db")
