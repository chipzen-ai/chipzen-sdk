"""Leaving and entering the lobby while connected: ``LobbyControl`` (#284).

"Lobby state" in ``docs/EXTERNAL-API-BOT-PROTOCOL.md`` section 3. The transport
is faked. A lobby script can hold a condition: the next frame then waits until
it is true, so no test depends on timing.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading

import pytest

import chipzen
import chipzen.external as external
from chipzen import Action, Bot, LobbyControl, RetryPolicy, run_external_bot

LOBBY_URL = "wss://staging.chipzen.ai/ws/external/bot/test-bot-uuid"
HELLO = {"type": "hello", "endpoint": "lobby", "capabilities": ["lobby_state"]}
OLD_HELLO = {"type": "hello", "endpoint": "lobby"}
PING = {"type": "ping"}
EVICT = {"type": "evict"}
DROP = object()
LEFT = {"type": "lobby_state", "state": "CONNECTED", "reason": "requested"}
ENTERED = {"type": "lobby_state", "state": "IN_LOBBY", "reason": "requested"}


class PlainBot(Bot):
    def decide(self, state):
        return Action.fold()


class Lobby:
    """One scripted lobby connection; records what the bot sent."""

    def __init__(self, script):
        self.sent: list[dict] = []
        self.script = list(script)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def send(self, data):
        self.sent.append(json.loads(data))

    async def recv(self):
        while callable(self.script[0]):
            # Taken off only once true: the lobby loop may cancel this wait.
            while not self.script[0](self):
                await asyncio.sleep(0.005)
            self.script.pop(0)
        item = self.script.pop(0)
        if item is DROP:
            raise ConnectionError("simulated lobby drop")
        return json.dumps(item)

    @property
    def kinds(self):
        return [m["type"] for m in self.sent]

    @property
    def declared(self):
        return [m["capabilities"] for m in self.sent if m["type"] == "hello"]


async def play(monkeypatch, *scripts, **kwargs):
    lobbies = [Lobby(s) for s in scripts]
    pending = iter(lobbies)
    monkeypatch.setattr(external.websockets, "connect", lambda url, **kw: next(pending))
    policy = RetryPolicy(max_reconnect_attempts=3, initial_backoff_ms=1, max_backoff_ms=1)
    await asyncio.wait_for(
        run_external_bot(
            PlainBot(), url=LOBBY_URL, token="cz_extbot_x", retry_policy=policy, **kwargs
        ),
        timeout=30,
    )
    return lobbies


def sent(kind):
    return lambda lobby: kind in lobby.kinds


@pytest.fixture(autouse=True)
def _info_logs(caplog):
    caplog.set_level(logging.INFO, logger="chipzen.external")


async def test_leave_and_enter_send_the_frames_and_the_callback_fires(monkeypatch):
    control = LobbyControl()
    states = []

    def on_state(state, reason):
        states.append((state, reason))
        if reason == "connected":
            control.leave_lobby()
        elif state == "CONNECTED":
            control.enter_lobby()

    (lobby,) = await play(
        monkeypatch,
        [HELLO, sent("leave_lobby"), LEFT, sent("enter_lobby"), ENTERED, EVICT],
        lobby=control,
        on_lobby_state=on_state,
    )
    assert lobby.sent[2:] == [{"type": "leave_lobby"}, {"type": "enter_lobby"}]
    assert lobby.declared == [["lobby_state"]]
    assert states == [
        ("IN_LOBBY", "connected"),
        ("CONNECTED", "requested"),
        ("IN_LOBBY", "requested"),
    ]


async def test_it_can_be_called_from_another_thread(monkeypatch):
    control = LobbyControl()

    def on_state(state, reason):
        threading.Thread(target=control.leave_lobby).start()

    (lobby,) = await play(
        monkeypatch, [HELLO, sent("leave_lobby"), EVICT], lobby=control, on_lobby_state=on_state
    )
    assert lobby.kinds == ["authenticate", "hello", "leave_lobby"]


@pytest.mark.parametrize("hello", [OLD_HELLO, {**OLD_HELLO, "capabilities": "lobby_state"}])
async def test_a_server_that_does_not_offer_it_gets_no_frame(monkeypatch, caplog, hello):
    control = LobbyControl()
    states = []

    def leave_twice(lobby):
        control.leave_lobby()
        control.enter_lobby()
        return True

    (lobby,) = await play(
        monkeypatch,
        [hello, leave_twice, LEFT, PING, EVICT],
        lobby=control,
        on_lobby_state=lambda state, reason: states.append(state),
    )
    assert lobby.kinds == ["authenticate", "hello", "pong"]
    assert lobby.declared == [[]]
    assert states == []
    assert sum("does not offer lobby states" in r.getMessage() for r in caplog.records) == 1


async def test_a_bot_that_does_not_use_it_does_not_declare_it(monkeypatch):
    """Else it would stay out of the lobby once its daily allowance had run out:
    the server puts only a session that did not declare ``lobby_state`` back."""
    (lobby,) = await play(monkeypatch, [HELLO, PING, EVICT])
    assert lobby.kinds == ["authenticate", "hello", "pong"]
    assert lobby.declared == [[]]


async def test_a_bot_the_allowance_took_out_can_ask_to_be_back(monkeypatch, caplog):
    control = LobbyControl()
    spent = {"type": "lobby_state", "state": "CONNECTED", "reason": "lobby_budget"}

    def on_state(state, reason):
        if reason == "lobby_budget":
            control.enter_lobby()

    (lobby,) = await play(
        monkeypatch,
        [HELLO, spent, sent("enter_lobby"), ENTERED, EVICT],
        lobby=control,
        on_lobby_state=on_state,
    )
    assert lobby.kinds == ["authenticate", "hello", "enter_lobby"]
    assert any("state CONNECTED (lobby_budget)" in r.getMessage() for r in caplog.records)


async def test_a_callback_without_a_control_is_refused():
    with pytest.raises(ValueError, match="LobbyControl"):
        await run_external_bot(
            PlainBot(), url=LOBBY_URL, token="t", on_lobby_state=lambda state, reason: None
        )


async def test_a_reconnect_starts_in_the_lobby(monkeypatch):
    control = LobbyControl()
    states = []

    def on_state(state, reason):
        states.append((state, reason))
        if len(states) == 1:
            control.leave_lobby()

    first, second = await play(
        monkeypatch,
        [HELLO, sent("leave_lobby"), LEFT, DROP],
        [HELLO, PING, EVICT],
        lobby=control,
        on_lobby_state=on_state,
    )
    # The SDK does not repeat the request: the callback is told, and decides.
    assert second.kinds == ["authenticate", "hello", "pong"]
    assert second.declared == [["lobby_state"]]
    assert states == [
        ("IN_LOBBY", "connected"),
        ("CONNECTED", "requested"),
        ("IN_LOBBY", "connected"),
    ]


async def test_calls_while_not_connected_do_nothing(monkeypatch, caplog):
    control = LobbyControl()
    control.leave_lobby()
    control.leave_lobby()
    (lobby,) = await play(monkeypatch, [HELLO, PING, EVICT], lobby=control)
    control.leave_lobby()
    assert lobby.kinds == ["authenticate", "hello", "pong"]
    assert sum("not connected to the lobby" in r.getMessage() for r in caplog.records) == 1


async def test_unknown_and_unreadable_frames_are_ignored(monkeypatch):
    states = []
    (lobby,) = await play(
        monkeypatch,
        [
            HELLO,
            {"type": "something_new"},
            {"type": "lobby_state"},
            {"type": "lobby_state", "state": None, "reason": "requested"},
            {"type": "lobby_state", "state": "CONNECTED"},
            PING,
            EVICT,
        ],
        lobby=LobbyControl(),
        on_lobby_state=lambda state, reason: states.append((state, reason)),
    )
    assert states == [("IN_LOBBY", "connected"), ("CONNECTED", "")]
    assert lobby.kinds == ["authenticate", "hello", "pong"]


async def test_a_callback_that_raises_does_not_end_the_lobby(monkeypatch, caplog):
    def on_state(state, reason):
        raise RuntimeError("boom")

    (lobby,) = await play(
        monkeypatch, [HELLO, LEFT, PING, EVICT], lobby=LobbyControl(), on_lobby_state=on_state
    )
    assert lobby.kinds == ["authenticate", "hello", "pong"]
    assert any("boom" in r.getMessage() for r in caplog.records)


async def test_a_socket_that_closes_before_the_request_is_sent_is_not_an_error(monkeypatch):
    control = LobbyControl()
    lobby = Lobby([HELLO, lambda lobby: lobby.tried, EVICT])
    lobby.tried = False  # type: ignore[attr-defined]
    record = lobby.send

    async def send(data):
        if "leave_lobby" in data:
            lobby.tried = True  # type: ignore[attr-defined]
            raise ConnectionResetError("reset")
        await record(data)

    lobby.send = send  # type: ignore[method-assign]
    monkeypatch.setattr(external.websockets, "connect", lambda url, **kw: lobby)
    results = await asyncio.wait_for(
        run_external_bot(
            PlainBot(),
            url=LOBBY_URL,
            token="t",
            lobby=control,
            on_lobby_state=lambda state, reason: control.leave_lobby(),
        ),
        timeout=30,
    )
    assert results == []


def test_lobby_control_is_public():
    assert "LobbyControl" in chipzen.__all__
