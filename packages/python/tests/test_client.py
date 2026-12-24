"""Tests for the two-layer WebSocket client flow (mock server)."""

import json
import logging
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import pytest

from chipzen.bot import ChipzenBot
from chipzen.client import (
    SUPPORTED_PROTOCOL_VERSIONS,
    BotDecisionError,
    _extract_match_id,
    _resolve_all_in,
    _run_session,
    _safe_fallback_action,
)
from chipzen.models import Action, Card, GameState
from chipzen.replaced import REPLACED


class RecordingBot(ChipzenBot):
    """A bot that records all lifecycle calls for testing."""

    def __init__(self) -> None:
        self.events: list[str] = []
        self.states: list[GameState] = []
        self.match_info: dict | None = None
        self.round_results: list[dict] = []
        self.match_end_results: dict | None = None
        self.hand_results: list[dict] = []
        self.phase_changes: list[dict] = []
        self.turn_results: list[dict] = []
        self.reconnected_message: dict | None = None

    def decide(self, state: GameState) -> Action:
        self.events.append("decide")
        self.states.append(state)
        if "check" in state.valid_actions:
            return Action.check()
        if "call" in state.valid_actions:
            return Action.call()
        return Action.fold()

    def on_match_start(self, match_info: dict) -> None:
        self.events.append("match_start")
        self.match_info = match_info

    def on_round_start(self, message: dict) -> None:
        self.events.append("round_start")
        # Call super for backward-compat fan-out to on_hand_start
        super().on_round_start(message)

    def on_hand_start(self, hand_number: int, hole_cards: list[Card]) -> None:
        self.events.append("hand_start")

    def on_round_result(self, message: dict) -> None:
        self.events.append("round_result")
        self.round_results.append(message)
        super().on_round_result(message)

    def on_hand_result(self, result: dict) -> None:
        self.events.append("hand_result")
        self.hand_results.append(result)

    def on_phase_change(self, message: dict) -> None:
        self.events.append("phase_change")
        self.phase_changes.append(message)

    def on_turn_result(self, message: dict) -> None:
        self.events.append("turn_result")
        self.turn_results.append(message)

    def on_match_end(self, results: dict) -> None:
        self.events.append("match_end")
        self.match_end_results = results

    def on_reconnected(self, message: dict) -> None:
        self.events.append("reconnected")
        self.reconnected_message = message


class MockWebSocket:
    """A mock WebSocket that replays a scripted sequence of messages.

    Supports the ``async for`` iteration pattern used by the client, the
    ``send``/``recv`` coroutines used during handshake, and records every
    message the client sends.
    """

    def __init__(self, messages: list[dict]):
        self._messages = [json.dumps(m) for m in messages]
        self._index = 0
        self.sent: list[str] = []

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._index >= len(self._messages):
            raise StopAsyncIteration
        msg = self._messages[self._index]
        self._index += 1
        return msg

    async def recv(self) -> str:
        if self._index >= len(self._messages):
            raise StopAsyncIteration
        msg = self._messages[self._index]
        self._index += 1
        return msg

    async def send(self, data: str) -> None:
        self.sent.append(data)


MATCH_ID = "m_test_abc123"


def _server_hello() -> dict:
    return {
        "type": "hello",
        "match_id": MATCH_ID,
        "seq": 1,
        "server_ts": "2026-04-13T14:30:05.123Z",
        "supported_versions": ["1.0"],
        "selected_version": "1.0",
        "game_type": "nlhe_6max",
        "capabilities": [],
    }


def _match_start() -> dict:
    return {
        "type": "match_start",
        "match_id": MATCH_ID,
        "seq": 2,
        "server_ts": "2026-04-13T14:30:06.000Z",
        "seats": [
            {"seat": 0, "participant_id": "p0", "display_name": "You", "is_self": True},
            {"seat": 1, "participant_id": "p1", "display_name": "Opp", "is_self": False},
        ],
        "game_config": {
            "variant": "nlhe",
            "starting_stack": 1000,
            "small_blind": 5,
            "big_blind": 10,
            "ante": 0,
            "total_hands": 0,
        },
        "turn_timeout_ms": 5000,
    }


def _round_start(hand_number: int = 1, seq: int = 3) -> dict:
    return {
        "type": "round_start",
        "match_id": MATCH_ID,
        "seq": seq,
        "server_ts": "2026-04-13T14:30:07.000Z",
        "round_id": "r_123",
        "round_number": hand_number,
        "state": {
            "hand_number": hand_number,
            "dealer_seat": 0,
            "your_hole_cards": ["Ah", "Kd"],
            "stacks": [995, 990],
            "deck_commitment": "",
        },
    }


def _turn_request(seq: int = 4, request_id: str = "req_1") -> dict:
    return {
        "type": "turn_request",
        "match_id": MATCH_ID,
        "seq": seq,
        "server_ts": "2026-04-13T14:30:07.500Z",
        "seat": 0,
        "request_id": request_id,
        "timeout_ms": 5000,
        "valid_actions": ["fold", "call", "raise"],
        "state": {
            "hand_number": 1,
            "phase": "preflop",
            "board": [],
            "your_hole_cards": ["Ah", "Kd"],
            "pot": 15,
            "your_stack": 995,
            "opponent_stacks": [990],
            "to_call": 5,
            "min_raise": 20,
            "max_raise": 995,
            "action_history": [],
        },
    }


def _turn_result(seq: int = 5) -> dict:
    return {
        "type": "turn_result",
        "match_id": MATCH_ID,
        "seq": seq,
        "server_ts": "2026-04-13T14:30:08.000Z",
        "is_timeout": False,
        "details": {"seat": 0, "action": "call", "amount": 5},
    }


def _phase_change(seq: int = 6) -> dict:
    return {
        "type": "phase_change",
        "match_id": MATCH_ID,
        "seq": seq,
        "server_ts": "2026-04-13T14:30:09.000Z",
        "state": {"phase": "flop", "board": ["Ts", "7h", "2c"]},
    }


def _round_result(seq: int = 7) -> dict:
    return {
        "type": "round_result",
        "match_id": MATCH_ID,
        "seq": seq,
        "server_ts": "2026-04-13T14:30:12.000Z",
        "round_id": "r_123",
        "round_number": 1,
        "result": {
            "hand_number": 1,
            "winner_seats": [0],
            "pot": 40,
            "payouts": [{"seat": 0, "amount": 40}],
            "showdown": [],
            "action_history": [],
            "stacks": [1020, 980],
            "deck_commitment": "",
            "deck_reveal": None,
        },
    }


def _match_end(seq: int = 8) -> dict:
    return {
        "type": "match_end",
        "match_id": MATCH_ID,
        "seq": seq,
        "server_ts": "2026-04-13T14:35:00.000Z",
        "reason": "complete",
        "results": [
            {"seat": 0, "participant_id": "p0", "rank": 1, "score": 1020},
            {"seat": 1, "participant_id": "p1", "rank": 2, "score": 980},
        ],
    }


def _reconnected(seq: int = 2, pending: dict | None = None) -> dict:
    return {
        "type": "reconnected",
        "match_id": MATCH_ID,
        "seq": seq,
        "server_ts": "2026-04-13T14:30:15.000Z",
        "round_number": 3,
        "match_state": "in_progress",
        "seats": [
            {"seat": 0, "participant_id": "p1", "display_name": "Opp", "is_self": False},
            {"seat": 1, "participant_id": "p0", "display_name": "You", "is_self": True},
        ],
        "game_config": {
            "variant": "nlhe",
            "starting_stack": 1000,
            "small_blind": 5,
            "big_blind": 10,
        },
        "state": {},
        "pending_request": pending,
    }


@pytest.mark.asyncio
async def test_reconnected_relearns_seat_and_fires_hook():
    """chipzen-ai/chipzen-sdk#119: a session that (re)attaches to an in-flight
    match sees ``reconnected`` instead of ``match_start`` -- it must still learn
    ``your_seat`` from the seats array and surface match context via the
    ``on_reconnected`` hook, and the replayed pending turn must be built with
    the re-learned seat (not the your_seat=0 default)."""
    pending = _turn_request(seq=0, request_id="req_resume")
    messages = [
        _server_hello(),
        _reconnected(pending=pending),
        _match_end(seq=3),
    ]
    mock_ws = MockWebSocket(messages)
    bot = RecordingBot()

    await _run_session(
        mock_ws,
        bot,
        match_id=MATCH_ID,
        token="test_token",
        ticket=None,
        client_name="chipzen-sdk-test",
        client_version="0.2.0",
    )

    # The hook fired with the full reconnected message, BEFORE the pending
    # turn was decided -- so a bot can (re)learn match identity in time.
    assert bot.events == ["reconnected", "decide", "match_end"]
    assert bot.reconnected_message is not None
    assert bot.reconnected_message["match_id"] == MATCH_ID

    # your_seat was re-learned from reconnected.seats (is_self at seat 1).
    assert len(bot.states) == 1
    assert bot.states[0].your_seat == 1

    # The pending request was answered like a fresh turn_request.
    sent = [json.loads(s) for s in mock_ws.sent]
    assert sent[-1]["type"] == "turn_action"
    assert sent[-1]["request_id"] == "req_resume"


@pytest.mark.asyncio
async def test_full_match_lifecycle():
    """Exercise the full handshake + round lifecycle end-to-end."""
    # Handshake messages are consumed via ``recv()``; game-loop messages
    # via the async iterator. Because our mock advances a shared index,
    # we queue them in order.
    messages = [
        _server_hello(),
        _match_start(),
        _round_start(),
        _turn_request(),
        _turn_result(),
        _phase_change(),
        _round_result(),
        _match_end(),
    ]
    mock_ws = MockWebSocket(messages)
    bot = RecordingBot()

    await _run_session(
        mock_ws,
        bot,
        match_id=MATCH_ID,
        token="test_token",
        ticket=None,
        client_name="chipzen-sdk-test",
        client_version="0.2.0",
    )

    # Bot saw the expected lifecycle events, in order.
    assert bot.events == [
        "match_start",
        "round_start",
        "hand_start",  # fired by default on_round_start
        "decide",
        "turn_result",
        "phase_change",
        "round_result",
        "hand_result",  # fired by default on_round_result
        "match_end",
    ]

    # The client sent: authenticate, client hello, turn_action.
    sent = [json.loads(s) for s in mock_ws.sent]
    assert sent[0]["type"] == "authenticate"
    assert sent[0]["token"] == "test_token"
    assert sent[0]["match_id"] == MATCH_ID

    assert sent[1]["type"] == "hello"
    assert sent[1]["supported_versions"] == SUPPORTED_PROTOCOL_VERSIONS
    assert sent[1]["client_name"] == "chipzen-sdk-test"

    assert sent[2]["type"] == "turn_action"
    assert sent[2]["match_id"] == MATCH_ID
    assert sent[2]["request_id"] == "req_1"  # echoed
    assert sent[2]["action"] == "call"
    assert sent[2]["params"] == {}

    # GameState was populated from the nested ``state`` object.
    assert len(bot.states) == 1
    state = bot.states[0]
    assert state.phase == "preflop"
    assert state.pot == 15
    assert state.to_call == 5
    assert state.min_raise == 20
    assert state.max_raise == 995
    assert state.valid_actions == ["fold", "call", "raise"]
    assert state.your_seat == 0
    assert state.dealer_seat == 0
    assert state.request_id == "req_1"
    assert state.round_id == "r_123"
    assert [str(c) for c in state.hole_cards] == ["Ah", "Kd"]


@pytest.mark.asyncio
async def test_ping_is_answered_with_pong():
    """Every ``ping`` must elicit a ``pong`` so the server keeps the link open."""
    messages = [
        _server_hello(),
        {
            "type": "ping",
            "match_id": MATCH_ID,
            "seq": 2,
            "server_ts": "2026-04-13T14:31:00.000Z",
        },
        _match_end(seq=3),
    ]
    mock_ws = MockWebSocket(messages)
    bot = RecordingBot()

    await _run_session(
        mock_ws,
        bot,
        match_id=MATCH_ID,
        token="",
        ticket=None,
        client_name="chipzen-sdk-test",
        client_version="0.2.0",
    )

    sent = [json.loads(s) for s in mock_ws.sent]
    types = [s["type"] for s in sent]
    assert "pong" in types
    pong = next(s for s in sent if s["type"] == "pong")
    assert pong["match_id"] == MATCH_ID


@pytest.mark.asyncio
async def test_action_rejected_triggers_safe_retry():
    """When the server rejects an action the client retries with a safe fallback."""
    messages = [
        _server_hello(),
        _match_start(),
        _round_start(),
        _turn_request(request_id="req_retry"),
        {
            "type": "action_rejected",
            "match_id": MATCH_ID,
            "seq": 5,
            "server_ts": "2026-04-13T14:30:08.100Z",
            "request_id": "req_retry",
            "reason": "invalid_action",
            "message": "Bad action",
            "remaining_ms": 4000,
        },
        _match_end(seq=6),
    ]
    mock_ws = MockWebSocket(messages)
    bot = RecordingBot()

    await _run_session(
        mock_ws,
        bot,
        match_id=MATCH_ID,
        token="",
        ticket=None,
        client_name="chipzen-sdk-test",
        client_version="0.2.0",
    )

    sent = [json.loads(s) for s in mock_ws.sent]
    turn_actions = [s for s in sent if s["type"] == "turn_action"]
    # First the bot's chosen action, then the safe retry.
    assert len(turn_actions) == 2
    assert turn_actions[0]["request_id"] == "req_retry"
    assert turn_actions[1]["request_id"] == "req_retry"  # same id echoed
    # Retry is check or fold.
    assert turn_actions[1]["action"] in {"check", "fold"}


@pytest.mark.asyncio
async def test_action_rejected_uses_valid_actions_from_payload():
    """When the server includes ``valid_actions`` in the rejection payload
    the client retries with a legal action instead of the blind ``check``
    fallback. Chipzen v0.3.53+ includes this field; pre-v0.3.53 servers
    omit it and the client falls back to the legacy behavior (covered by
    the previous test).

    The bug this guards against: when the bot's first action is rejected
    in a state where neither ``check`` nor ``fold`` is legal (e.g.
    ``valid_actions=["call","raise","all_in"]``), the legacy blind retry
    sent ``check`` again and the server rejected a second time, counting
    as an auto-substitute. Repeated 15× in a match, that triggered
    ``BOT_UNRESPONSIVE_AUTO_SUBSTITUTE_LIMIT`` and killed the match.
    """
    messages = [
        _server_hello(),
        _match_start(),
        _round_start(),
        _turn_request(request_id="req_retry"),
        {
            "type": "action_rejected",
            "match_id": MATCH_ID,
            "seq": 5,
            "server_ts": "2026-05-05T09:30:00.000Z",
            "request_id": "req_retry",
            "reason": "invalid_action",
            "message": "Action 'check' not legal",
            "remaining_ms": 4000,
            "valid_actions": ["call", "raise", "all_in"],
        },
        _match_end(seq=6),
    ]
    mock_ws = MockWebSocket(messages)
    bot = RecordingBot()

    await _run_session(
        mock_ws,
        bot,
        match_id=MATCH_ID,
        token="",
        ticket=None,
        client_name="chipzen-sdk-test",
        client_version="0.2.0",
    )

    sent = [json.loads(s) for s in mock_ws.sent]
    turn_actions = [s for s in sent if s["type"] == "turn_action"]
    assert len(turn_actions) == 2
    # Retry must come from the rejection's ``valid_actions``, not the
    # hardcoded ``["check","fold"]`` (neither of which is legal here).
    assert turn_actions[1]["action"] in {"call", "raise", "all_in"}


async def _decide_once(decide, token: str = "", safe_mode: bool = True) -> list[dict]:
    """Ask a bot with this ``decide`` one question; returns the answers it sent."""

    class OneAnswerBot(ChipzenBot):
        def decide(self, state: GameState) -> Action:
            return decide(state)

    messages = [
        _server_hello(),
        _match_start(),
        _round_start(),
        _turn_request(request_id="req_crash"),
        _match_end(seq=5),
    ]
    mock_ws = MockWebSocket(messages)
    await _run_session(
        mock_ws,
        OneAnswerBot(),
        match_id=MATCH_ID,
        token=token,
        ticket=None,
        client_name="chipzen-sdk-test",
        client_version="0.2.0",
        safe_mode=safe_mode,
    )
    sent = [json.loads(s) for s in mock_ws.sent]
    return [s for s in sent if s["type"] == "turn_action"]


@pytest.mark.asyncio
async def test_bot_exception_falls_back_to_fold(capsys):
    """If ``decide`` raises, the client submits a ``fold`` and says so on stderr."""

    def crash(state):
        raise RuntimeError("Strategy error\nwith cz_extbot_secret")

    (answer,) = await _decide_once(crash, token="cz_extbot_secret")
    assert answer["action"] == "fold"
    assert answer["request_id"] == "req_crash"
    (line,) = capsys.readouterr().err.splitlines()
    assert line == (
        f"{REPLACED}decide() crashed: RuntimeError: Strategy error with [hidden]. "
        "Sent fold instead."
    )


@pytest.mark.asyncio
async def test_an_answer_that_is_not_an_action_is_folded(capsys):
    """It used to end the connection, and with it the match."""
    (answer,) = await _decide_once(lambda state: None)
    assert answer["action"] == "fold"
    (line,) = capsys.readouterr().err.splitlines()
    assert line == f"{REPLACED}decide() returned NoneType, not an Action. Sent fold instead."
    with pytest.raises(BotDecisionError):
        await _decide_once(lambda state: None, safe_mode=False)


class CrashingHookBot(RecordingBot):
    """A bot whose ``on_round_result`` raises — the chipzen-ai/chipzen-sdk#80
    failure shape (NovaCaine read a nonexistent ``result["winner"]`` key)."""

    def on_round_result(self, message: dict) -> None:
        self.events.append("round_result")
        raise KeyError("winner")


@pytest.mark.asyncio
async def test_hook_exception_keeps_session_alive(caplog):
    """A raising lifecycle hook must not tear down the WS session (#80).

    The session survives the raise, the NEXT ``turn_request`` is still
    answered, the match completes cleanly, and the full traceback is logged
    at ERROR (not swallowed into a bare "Connection lost, retrying").
    """
    messages = [
        _server_hello(),
        _match_start(),
        _round_start(),
        _turn_request(),
        _round_result(seq=5),  # hook raises here
        _round_start(hand_number=2, seq=6),
        _turn_request(seq=7, request_id="req_2"),
        _match_end(seq=8),
    ]
    mock_ws = MockWebSocket(messages)
    bot = CrashingHookBot()

    with caplog.at_level(logging.ERROR, logger="chipzen"):
        result = await _run_session(
            mock_ws,
            bot,
            match_id=MATCH_ID,
            token="",
            ticket=None,
            client_name="chipzen-sdk-test",
            client_version="0.2.0",
        )

    # Session survived to a clean match_end (payload returned, hook fired).
    assert result is not None
    assert result["type"] == "match_end"
    assert "match_end" in bot.events

    # The next decide() after the raising hook was still asked and answered.
    sent = [json.loads(s) for s in mock_ws.sent]
    turn_actions = [s for s in sent if s["type"] == "turn_action"]
    assert len(turn_actions) == 2
    assert turn_actions[1]["request_id"] == "req_2"

    # The traceback was logged loudly: an ERROR record naming the hook,
    # carrying exc_info, with the real exception visible in the output.
    records = [
        r
        for r in caplog.records
        if r.levelno == logging.ERROR and "on_round_result" in r.getMessage()
    ]
    assert records, "expected an ERROR log naming the raising hook"
    assert records[0].exc_info is not None
    assert "KeyError" in caplog.text
    assert "winner" in caplog.text


@pytest.mark.asyncio
async def test_hook_exception_propagates_when_safe_mode_off():
    """Under ``safe_mode=False`` a hook exception is terminal (#80) —
    same semantics as ``decide()`` (chipzen-ai/chipzen-sdk#52)."""
    messages = [
        _server_hello(),
        _match_start(),
        _round_start(),
        _turn_request(),
        _round_result(seq=5),  # hook raises here
        _match_end(seq=6),
    ]
    mock_ws = MockWebSocket(messages)
    bot = CrashingHookBot()

    with pytest.raises(BotDecisionError):
        await _run_session(
            mock_ws,
            bot,
            match_id=MATCH_ID,
            token="",
            ticket=None,
            client_name="chipzen-sdk-test",
            client_version="0.2.0",
            safe_mode=False,
        )


@pytest.mark.asyncio
async def test_ticket_is_used_when_token_missing():
    """Competitive endpoints authenticate with ``ticket`` instead of ``token``."""
    messages = [_server_hello(), _match_end(seq=2)]
    mock_ws = MockWebSocket(messages)

    bot = RecordingBot()

    await _run_session(
        mock_ws,
        bot,
        match_id=MATCH_ID,
        token=None,
        ticket="tk_abc",
        client_name="chipzen-sdk-test",
        client_version="0.2.0",
    )

    sent = [json.loads(s) for s in mock_ws.sent]
    auth = sent[0]
    assert auth["type"] == "authenticate"
    assert auth["ticket"] == "tk_abc"
    assert "token" not in auth


@pytest.mark.asyncio
async def test_unknown_message_type_is_ignored():
    """Forward-compat: unknown message types must not raise."""
    messages = [
        _server_hello(),
        {
            "type": "future_feature_xyz",
            "match_id": MATCH_ID,
            "seq": 2,
            "server_ts": "2026-04-13T14:31:00.000Z",
            "data": {"anything": "here"},
        },
        _match_end(seq=3),
    ]
    mock_ws = MockWebSocket(messages)
    bot = RecordingBot()

    # Should not raise.
    await _run_session(
        mock_ws,
        bot,
        match_id=MATCH_ID,
        token="",
        ticket=None,
        client_name="chipzen-sdk-test",
        client_version="0.2.0",
    )

    assert bot.match_end_results is not None


@pytest.mark.asyncio
async def test_handshake_aborts_when_server_does_not_send_hello():
    """If the server's first frame is not ``hello`` the session exits cleanly."""
    messages = [
        {
            "type": "error",
            "match_id": MATCH_ID,
            "seq": 1,
            "server_ts": "2026-04-13T14:30:05.000Z",
            "code": "auth_failed",
            "message": "Bad token",
        },
    ]
    mock_ws = MockWebSocket(messages)
    bot = RecordingBot()

    await _run_session(
        mock_ws,
        bot,
        match_id=MATCH_ID,
        token="bad",
        ticket=None,
        client_name="chipzen-sdk-test",
        client_version="0.2.0",
    )

    # Only the authenticate frame should have been sent.
    sent = [json.loads(s) for s in mock_ws.sent]
    assert len(sent) == 1
    assert sent[0]["type"] == "authenticate"
    assert bot.match_end_results is None


def test_extract_match_id_handles_well_formed_urls():
    assert _extract_match_id("ws://localhost:8001/ws/match/abc-123/bot") == "abc-123"
    assert _extract_match_id("wss://api.chipzen.ai/ws/match/uuid-xyz/participant-1") == "uuid-xyz"


def test_extract_match_id_returns_unknown_for_bad_urls():
    assert _extract_match_id("ws://localhost/other/path") == "unknown"


def test_safe_fallback_prefers_check_over_fold():
    assert _safe_fallback_action(["check", "fold", "call"]).action == "check"
    assert _safe_fallback_action(["fold"]).action == "fold"
    assert _safe_fallback_action([]).action == "fold"


# --- Action.all_in() resolves to the shove the table offers (#313) ---------


def test_resolve_all_in_raises_to_max_raise_when_raise_is_offered():
    action = _resolve_all_in(Action.all_in(), ["fold", "call", "raise"], 995)
    assert action == Action.raise_to(995)
    assert action.to_wire() == {"action": "raise", "params": {"amount": 995}}


def test_resolve_all_in_calls_when_raise_is_not_offered():
    # Facing a bet bigger than the stack: no raise, the call is the shove.
    assert _resolve_all_in(Action.all_in(), ["fold", "call"], 0) == Action.call()


def test_resolve_all_in_checks_when_neither_raise_nor_call_is_offered():
    assert _resolve_all_in(Action.all_in(), ["check"], 0) == Action.check()


def test_resolve_all_in_keeps_an_offered_all_in():
    action = _resolve_all_in(Action.all_in(), ["fold", "call", "all_in"], 500)
    assert action == Action.all_in()


def test_resolve_all_in_leaves_other_actions_alone():
    for action in (Action.fold(), Action.check(), Action.call(), Action.raise_to(40)):
        assert _resolve_all_in(action, ["fold", "check", "call", "raise"], 995) is action


@pytest.mark.asyncio
async def test_all_in_is_sent_as_a_raise_to_max_raise():
    """A bot that returns ``Action.all_in()`` sends ``raise`` to ``max_raise``.

    Poker tables never offer ``all_in``; sending it was rejected and the
    retry checked or folded instead of shoving (chipzen-ai/chipzen-sdk#313).
    """

    class ShoveBot(ChipzenBot):
        def decide(self, state: GameState) -> Action:
            return Action.all_in()

    mock_ws = MockWebSocket(
        [_server_hello(), _match_start(), _round_start(), _turn_request(), _match_end(seq=5)]
    )
    await _run_session(
        mock_ws,
        ShoveBot(),
        match_id=MATCH_ID,
        token="",
        ticket=None,
        client_name="chipzen-sdk-test",
        client_version="0.2.0",
    )

    sent = [json.loads(s) for s in mock_ws.sent]
    turn_actions = [s for s in sent if s["type"] == "turn_action"]
    assert len(turn_actions) == 1
    assert turn_actions[0]["action"] == "raise"
    assert turn_actions[0]["params"] == {"amount": 995}


@pytest.mark.asyncio
async def test_all_in_without_a_raise_is_sent_as_a_call():
    class ShoveBot(ChipzenBot):
        def decide(self, state: GameState) -> Action:
            return Action.all_in()

    turn = _turn_request()
    turn["valid_actions"] = ["fold", "call"]
    turn["state"] = {**turn["state"], "to_call": 995, "max_raise": 0}
    mock_ws = MockWebSocket(
        [_server_hello(), _match_start(), _round_start(), turn, _match_end(seq=5)]
    )
    await _run_session(
        mock_ws,
        ShoveBot(),
        match_id=MATCH_ID,
        token="",
        ticket=None,
        client_name="chipzen-sdk-test",
        client_version="0.2.0",
    )

    sent = [json.loads(s) for s in mock_ws.sent]
    turn_actions = [s for s in sent if s["type"] == "turn_action"]
    assert [(t["action"], t["params"]) for t in turn_actions] == [("call", {})]
