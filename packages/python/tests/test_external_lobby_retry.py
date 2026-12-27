"""The lobby after a refusal or an outage: what is tried again, and what ends the bot.

The first part tests the rules (:mod:`chipzen.lobby_retry`) as a counter, the
second runs ``run_external_bot`` against a scripted lobby with a fake clock,
the third the whole command in its own process against a real local lobby.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest
from websockets.exceptions import ConnectionClosedError, InvalidStatus
from websockets.frames import Close
from websockets.sync.server import serve

import chipzen.external as external
import chipzen.lobby_retry as lobby_retry
from chipzen import Action, Bot, RetryPolicy, run_external_bot
from chipzen.lobby_retry import Cause, LobbyClose, LobbyRetry

LOBBY_URL = "ws://test/ws/external/bot/b"
HELLO = {"type": "hello", "endpoint": "lobby"}
EVICT = {"type": "evict", "reason": "replaced_by_new_connection"}
REFUSED = Close(4001, "Invalid token")
WRONG_BOT_ID = Close(4001, "Invalid bot_id: use the bot's id, a UUID, not its name")
UNAVAILABLE = Close(1013, "Try again later")
REPLACED = Close(4000, "Replaced by new connection")


class _FoldBot(Bot):
    def decide(self, state):
        return Action.fold()


# ---------------------------------------------------------------------------
# The rules
# ---------------------------------------------------------------------------


@pytest.fixture
def no_jitter(monkeypatch):
    monkeypatch.setattr(lobby_retry, "_jitter", lambda: 1.0)


def _waits(retry: LobbyRetry, cause: Cause, tries: int) -> list[float | None]:
    return [retry.next_wait(cause) for _ in range(tries)]


def test_after_a_session_the_waits_grow_to_a_minute_and_never_end(no_jitter):
    retry = LobbyRetry(RetryPolicy())
    retry.session_ended(3600)
    waits = _waits(retry, Cause.DROPPED, 2000)
    assert waits[:8] == [0.5, 1, 2, 4, 8, 20, 40, 60]
    assert set(waits[8:]) == {60}


def test_a_refused_token_after_a_session_is_tried_slowly_from_the_first(no_jitter):
    retry = LobbyRetry(RetryPolicy())
    retry.session_ended(3600)
    assert _waits(retry, Cause.TOKEN, 5) == [20, 40, 60, 60, 60]


def test_a_token_refused_from_the_start_keeps_its_limit_and_pace(no_jitter):
    retry = LobbyRetry(RetryPolicy())
    assert _waits(retry, Cause.TOKEN, 6) == [0.5, 1, 2, 4, 8, None]


def test_the_connection_limit_is_waited_out_within_the_first_tries(monkeypatch):
    # 10 connections a minute for an address: five tries must span a minute.
    monkeypatch.setattr(lobby_retry, "_jitter", lambda: 0.75)
    waits = _waits(LobbyRetry(RetryPolicy()), Cause.BLOCKED, 6)
    assert waits[-1] is None
    assert sum(waits[:-1]) > 60


def test_a_platform_that_is_not_available_does_not_count_toward_the_limit(no_jitter):
    retry = LobbyRetry(RetryPolicy(max_reconnect_attempts=2))
    assert None not in _waits(retry, Cause.UNAVAILABLE, 50)
    # The limit of a refused token is still whole.
    assert _waits(retry, Cause.TOKEN, 3)[2] is None


def test_a_short_session_does_not_reset_the_waits(no_jitter):
    # A lobby that lets the bot in and drops it at once is not tried in a loop.
    retry = LobbyRetry(RetryPolicy())
    waits = []
    for _ in range(9):
        retry.session_ended(1.0)
        waits.append(retry.next_wait(Cause.DROPPED))
    assert waits == [0.5, 1, 2, 4, 8, 20, 40, 60, 60]
    retry.session_ended(lobby_retry.STABLE_SESSION_S)
    assert retry.next_wait(Cause.DROPPED) == 0.5


def test_zero_attempts_turns_reconnecting_off():
    retry = LobbyRetry(RetryPolicy(max_reconnect_attempts=0))
    retry.session_ended(3600)
    assert retry.next_wait(Cause.UNAVAILABLE) is None


def test_a_slower_policy_of_the_caller_is_kept(no_jitter):
    policy = RetryPolicy(max_reconnect_attempts=1, initial_backoff_ms=90_000, max_backoff_ms=90_000)
    retry = LobbyRetry(policy)
    retry.session_ended(3600)
    assert _waits(retry, Cause.DROPPED, 4) == [90, 90, 90, 90]


def test_waits_are_spread_and_never_longer_than_said():
    waits = []
    for _ in range(200):
        retry = LobbyRetry(RetryPolicy())
        retry.session_ended(3600)
        waits.append(_waits(retry, Cause.TOKEN, 3)[2])
    assert 45 <= min(waits) and max(waits) <= 60
    assert max(waits) - min(waits) > 5


@pytest.mark.parametrize(
    ("code", "cause", "text", "final"),
    [
        (4001, Cause.TOKEN, "invalid or revoked token?", False),
        (1013, Cause.UNAVAILABLE, "the platform is not available", False),
        (1012, Cause.UNAVAILABLE, "the platform is not available", False),
        (1008, Cause.BLOCKED, "too many connection attempts", False),
        (4002, Cause.DROPPED, "the token was revoked", True),
        (4013, Cause.DROPPED, "code 4013: why", True),
        (1011, Cause.DROPPED, "code 1011: why", False),
        (None, Cause.DROPPED, "the connection was lost", False),
    ],
)
def test_each_close_code_has_its_own_reason(code, cause, text, final):
    close = LobbyClose(code=code, reason="why")
    assert close.cause() is cause
    assert text in close.text()
    assert ("token" in close.text()) == (code in (4001, 4002))
    assert close.final is final


def test_a_wrong_bot_id_is_final_and_not_blamed_on_the_token():
    close = LobbyClose(code=4001, reason=WRONG_BOT_ID.reason)
    assert close.final
    assert "does not hold a valid bot id" in close.text()
    assert "token" not in close.text()
    assert not LobbyClose(code=1011, reason=WRONG_BOT_ID.reason).final


@pytest.mark.parametrize(
    ("status", "cause"),
    [
        (403, Cause.BLOCKED),
        (429, Cause.BLOCKED),
        (503, Cause.UNAVAILABLE),
        (404, Cause.DROPPED),
    ],
)
def test_an_http_answer_has_a_cause(status, cause):
    assert lobby_retry.cause_of_error(InvalidStatus(SimpleNamespace(status_code=status))) is cause
    assert lobby_retry.cause_of_error(OSError("no route")) is Cause.DROPPED


# ---------------------------------------------------------------------------
# run_external_bot, on a fake clock
# ---------------------------------------------------------------------------


class _Lobby:
    """One script per connect; a script is frames, then a close or an error."""

    def __init__(self, monkeypatch, scripts, *, session_s: float = 3600.0) -> None:
        self.now = 0.0
        self.connects: list[float] = []
        self._scripts = iter(scripts)
        self._session_s = session_s

        async def sleep(delay):
            self.now += delay

        monkeypatch.setattr(external.websockets, "connect", self._connect)
        monkeypatch.setattr(external.asyncio, "sleep", sleep)
        monkeypatch.setattr(lobby_retry, "_now", lambda: self.now)

    def _connect(self, _url, **_kwargs):
        self.connects.append(self.now)
        script = next(self._scripts)
        if isinstance(script, BaseException):
            raise script
        return _Socket(self, list(script))


class _Socket:
    def __init__(self, lobby: _Lobby, script: list) -> None:
        self._lobby = lobby
        self._script = script
        self._closed: BaseException | None = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def send(self, _data):
        if self._closed:
            raise self._closed

    async def recv(self):
        item = self._script.pop(0) if self._script else Close(1006, "")
        if item == {"type": "ping", "then": "closed"}:
            self._closed = ConnectionClosedError(REPLACED, None)
            return json.dumps({"type": "ping"})
        if isinstance(item, Close):
            if item not in (REFUSED, UNAVAILABLE):
                self._lobby.now += self._lobby._session_s
            raise ConnectionClosedError(item, None)
        return json.dumps(item)


async def _run(**kwargs):
    return await asyncio.wait_for(
        run_external_bot(_FoldBot(), url=LOBBY_URL, token="cz_extbot_x", **kwargs), 10
    )


@pytest.mark.parametrize("answer", [REFUSED, UNAVAILABLE, OSError("connection refused")])
async def test_the_bot_is_back_after_a_minute_and_more_of_refusals(monkeypatch, answer):
    # An outage of an hour: far past the 16 s that used to end the bot.
    lobby = _Lobby(monkeypatch, [], session_s=0)
    outage_s = 3600

    def scripts():
        yield [HELLO, Close(1001, "going away")]
        while lobby.now < outage_s:
            yield answer if isinstance(answer, OSError) else [answer]
        yield [HELLO, EVICT]

    lobby._scripts = scripts()
    assert await _run() == []
    assert outage_s <= lobby.connects[-1] <= outage_s + 60
    # Slowly: under two tries a minute on average, and never a burst.
    assert len(lobby.connects) < 100


async def test_a_token_refused_from_the_start_ends_with_the_old_message(monkeypatch, caplog):
    lobby = _Lobby(monkeypatch, [[REFUSED]] * 6)
    with pytest.raises(ConnectionRefusedError, match="6 times in a row: is the token valid"):
        await _run()
    assert len(lobby.connects) == 6
    assert lobby.now < 16
    assert "invalid or revoked token?" in caplog.text


async def test_a_wrong_bot_id_ends_the_bot_at_the_first_refusal(monkeypatch, caplog):
    lobby = _Lobby(monkeypatch, [[WRONG_BOT_ID]])
    with pytest.raises(ConnectionRefusedError, match="valid bot id.*Copy the id") as exc:
        await _run()
    assert len(lobby.connects) == 1
    assert "token" not in str(exc.value) + caplog.text


async def test_a_token_refused_once_and_then_accepted_plays_on(monkeypatch):
    lobby = _Lobby(monkeypatch, [[REFUSED], [HELLO, EVICT]])
    assert await _run() == []
    assert len(lobby.connects) == 2


async def test_1013_from_the_start_is_not_blamed_on_the_token(monkeypatch, caplog):
    _Lobby(monkeypatch, [[UNAVAILABLE]] * 20 + [[HELLO, EVICT]])
    assert await _run() == []
    assert "the platform is not available right now" in caplog.text
    assert "token" not in caplog.text


async def test_a_token_revoked_while_connected_ends_with_an_error_at_once(monkeypatch):
    lobby = _Lobby(monkeypatch, [[HELLO, Close(4002, "Token revoked")]])
    with pytest.raises(ConnectionRefusedError, match="revoked"):
        await _run()
    assert len(lobby.connects) == 1


@pytest.mark.parametrize(
    "script",
    [
        [HELLO, EVICT],
        [HELLO, REPLACED],  # the evict frame got lost
        [HELLO, {"type": "ping", "then": "closed"}, EVICT],  # closed before our pong
    ],
)
async def test_a_replaced_bot_ends_cleanly_and_does_not_come_back(monkeypatch, script):
    # No error either: a supervisor would restart it, and throw the other one out.
    lobby = _Lobby(monkeypatch, [script])
    assert await _run() == []
    assert len(lobby.connects) == 1


async def test_a_missed_heartbeat_is_not_a_replacement(monkeypatch):
    lobby = _Lobby(monkeypatch, [[HELLO, Close(4000, "Heartbeat failed")], [HELLO, EVICT]])
    await _run()
    assert len(lobby.connects) == 2


async def test_reconnecting_turned_off_ends_with_an_error(monkeypatch):
    _Lobby(monkeypatch, [[HELLO, Close(1001, "")]])
    with pytest.raises(ConnectionError, match="max_reconnect_attempts=0"):
        await _run(retry_policy=RetryPolicy(max_reconnect_attempts=0))


async def test_the_wait_ends_when_the_session_is_over():
    stop = asyncio.Event()
    asyncio.get_running_loop().call_later(0.01, stop.set)
    await asyncio.wait_for(external._wait_unless_stopped(60, stop), 5)


# ---------------------------------------------------------------------------
# The process
# ---------------------------------------------------------------------------

_BOT_FILE = """
from chipzen import Action, Bot

class MyBot(Bot):
    def decide(self, state):
        return Action.fold()
"""


@pytest.mark.parametrize(("ending", "exit_code"), [("revoked", 1), ("evicted", 0)])
def test_the_exit_code_of_the_command(tmp_path, ending, exit_code):
    def lobby(ws):
        ws.recv()
        ws.send(json.dumps(HELLO))
        if ending == "evicted":
            ws.send(json.dumps(EVICT))
            ws.recv()
        else:
            ws.close(4002, "Token revoked")

    (tmp_path / "bot.py").write_text(_BOT_FILE, encoding="utf-8")
    with serve(lobby, "127.0.0.1", 0) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        port = server.socket.getsockname()[1]
        (tmp_path / "chipzen.toml").write_text(
            f'[external_api]\nurl = "ws://127.0.0.1:{port}/ws/external/bot/b"\n'
            'token = "cz_extbot_x"\n',
            encoding="utf-8",
        )
        done = subprocess.run(
            [sys.executable, "-m", "chipzen", "run-external", "bot.py"],
            cwd=tmp_path,
            env={**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)},
            capture_output=True,
            text=True,
            timeout=60,
        )
        server.shutdown()
    assert done.returncode == exit_code, done.stderr
