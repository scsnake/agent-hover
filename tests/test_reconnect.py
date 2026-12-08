"""run_watched: cancel a run() that hangs on a dead iTerm2 link, and report LOST."""
import asyncio
import signal
import types

from agent_hover import daemon


class Conn:
    def __init__(self):
        self.websocket = types.SimpleNamespace(closed=False)


def test_hang_on_closed_link_is_lost(monkeypatch):
    monkeypatch.setattr(daemon, "WATCH_S", 0.01)
    cancelled = []

    async def fake_run(conn, args):
        loop = asyncio.get_running_loop()
        loop.add_signal_handler(signal.SIGTERM, lambda: None)
        try:
            conn.websocket.closed = True  # iTerm2 quit ...
            await asyncio.Event().wait()  # ... and the pending API call never returns
        finally:
            cancelled.append(True)

    monkeypatch.setattr(daemon, "run", fake_run)
    assert asyncio.run(daemon.run_watched(Conn(), None)) == daemon.LOST
    assert cancelled == [True]  # its finally ran: the remote threads stop


def test_error_on_closed_link_is_lost(monkeypatch):
    monkeypatch.setattr(daemon, "WATCH_S", 0.01)
    monkeypatch.setattr(daemon, "log", lambda *a, **k: None)

    async def fake_run(conn, args):
        conn.websocket = None
        raise ConnectionError("gone")

    monkeypatch.setattr(daemon, "run", fake_run)
    assert asyncio.run(daemon.run_watched(Conn(), None)) == daemon.LOST


def test_normal_stop_returns_result(monkeypatch):
    monkeypatch.setattr(daemon, "WATCH_S", 0.01)

    async def fake_run(conn, args):
        await asyncio.sleep(0.03)
        return "done"

    monkeypatch.setattr(daemon, "run", fake_run)
    assert asyncio.run(daemon.run_watched(Conn(), None)) == "done"


def test_error_on_closed_link_drops_signal_handlers(monkeypatch):
    """The iterm2 library never closes this loop: a handler left on it swallows SIGTERM while
    the daemon waits to connect again."""
    monkeypatch.setattr(daemon, "WATCH_S", 0.01)
    monkeypatch.setattr(daemon, "log", lambda *a, **k: None)

    async def fake_run(conn, args):
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, lambda: None)
        conn.websocket = None
        raise ConnectionError("gone")

    async def main():
        result = await daemon.run_watched(Conn(), None)
        return result, signal.getsignal(signal.SIGTERM)

    monkeypatch.setattr(daemon, "run", fake_run)
    result, handler = asyncio.run(main())
    assert result == daemon.LOST
    assert handler == signal.SIG_DFL


class Stop(Exception):
    pass


def watch(monkeypatch, seen):
    """Run watch_login on a list of pgrep results; returns the calls it made."""
    calls = []
    monkeypatch.setattr(daemon, "log", lambda kind, **k: calls.append(kind))
    results = iter(seen)

    def pids():
        try:
            return next(results)
        except StopIteration:
            raise Stop from None  # the watch is still waiting

    def exit_(code):
        calls.append(("exit", code))
        raise Stop

    try:
        daemon.watch_login({100}, pids=pids, sleep=lambda s: None,
                           kill=lambda pid, sig: calls.append(("kill", sig)), exit_=exit_)
    except Stop:
        pass
    return calls


def test_login_watch_ends_daemon_after_logout(monkeypatch):
    calls = watch(monkeypatch, [{100}, {100}, {200}])  # a new loginwindow: the old session ended
    assert calls == ["login_session_ended", ("kill", signal.SIGTERM), "login_session_exit", ("exit", 0)]


def test_login_watch_ends_daemon_at_login_screen(monkeypatch):
    calls = watch(monkeypatch, [set()])  # no loginwindow of this user
    assert ("kill", signal.SIGTERM) in calls


def test_login_watch_waits_on_same_session_and_pgrep_errors(monkeypatch):
    calls = watch(monkeypatch, [{100}, None, {100, 300}, None])
    assert calls == []
