"""The bridge for move-list games, through the MCP tools and real local sockets.

The server side is the SDK's ``fake_remote_platform``: it replays one recorded
chess game and reports whatever the client should not have sent.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from chipzen import FogOfWarBot
from chipzen.chess import parse_chess_turn_request
from poker_session import PLAYED, Agent  # also puts the SDK's tests on the path

from chipzen_mcp.bridge import ExternalSession, TurnRegistry
from chipzen_mcp.config import ENV_BOT_ID, ENV_SUPPORTED_GAMES, ENV_TOKEN, McpConfig, load_config
from chipzen_mcp.games import MOVE_GAMES
from chipzen_mcp.move_bridge import MoveBridgeBot, make_move_bridge
from chipzen_mcp.payloads import GAME_FIELDS, GameFields
from chipzen_mcp.server import act_impl, build_server

# isort: split
from fake_remote_platform import (
    CHESS_MOVES,
    CHESS_PLIES,
    TOKEN,
    ChessMatch,
    FakeRemotePlatform,
    Match,
    ScriptedMatch,
)

GAMES = ("poker", "chess")
PLY = 6  # White to move
LOGGER = "chipzen_mcp.move_bridge"
FOG_FIXTURE = Path(__file__).resolve().parents[2] / "python/src/chipzen/fixtures/fogofwar/move.json"


@asynccontextmanager
async def _online(
    matches: list[Match], games: tuple[str, ...] = GAMES
) -> AsyncIterator[tuple[FakeRemotePlatform, Agent]]:
    """An agent whose session is matched into all of ``matches`` at once."""
    async with FakeRemotePlatform(matches, [[m.matched() for m in matches]]) as platform:
        config = McpConfig(
            token=TOKEN, bot_id="b1", lobby_url=platform.lobby_url, supported_games=games
        )
        registry = TurnRegistry()
        session = ExternalSession(config, registry)
        session.start()
        try:
            yield platform, Agent(build_server(registry, session, config))
        finally:
            assert await asyncio.to_thread(session.stop)


async def _play(
    agent: Agent,
    match_ids: list[str],
    before_act: Callable[[dict[str, Any]], Any] | None = None,
) -> list[dict[str, Any]]:
    """The agent's loop until every match is over; returns the turns it was shown.

    ``before_act`` may wait, or return ``False`` to leave the turn unanswered.
    """
    turns: list[dict[str, Any]] = []
    give_up = time.monotonic() + 30
    while time.monotonic() < give_up:
        [turn] = await agent.peek("wait_for_turn", timeout_ms=100)
        if turn["status"] == "idle":
            live = await agent.peek("list_matches")
            if sum(m["finished"] for m in live) == len(match_ids):
                return turns
            continue
        if turns and (turns[-1]["match_id"], turns[-1]["request_id"]) == (
            turn["match_id"],
            turn["request_id"],
        ):
            await asyncio.sleep(0.01)
            continue  # the turn it decided to leave
        turns.append(turn)
        if before_act is not None and await before_act(turn) is False:
            continue
        state = turn["state"]
        action = CHESS_MOVES[state["ply"]] if "ply" in state else "check"
        ids = {k: turn[k] for k in ("match_id", "request_id")}
        [reply] = await agent.peek("act", **ids, action=action)
        assert reply["accepted"], reply
    raise AssertionError("the matches did not finish")


def _taken(match: ChessMatch) -> list[str]:
    return [a["params"]["move"] for a in match.answers]


@pytest.mark.parametrize("seat", [0, 1], ids=["white", "black"])
async def test_chess_and_poker_in_one_session(seat: int) -> None:
    chess = ChessMatch("m-chess", seat)
    # "check" is offered in the first two turns only; that is all this one has.
    poker = ScriptedMatch("m-poker", "poker", PLAYED[:4] + PLAYED[5:])
    async with _online([poker, chess]) as (platform, agent):
        turns = await _play(agent, ["m-poker", "m-chess"])
        summaries = {m["match_id"]: m for m in await agent.peek("list_matches")}
        [result] = await agent.peek("get_last_result", match_id="m-chess")
    assert platform.problems == []
    assert _taken(chess) == CHESS_MOVES[seat::2]
    assert [a["action"] for a in poker.answers] == ["check", "check"]
    assert chess.client_hello["supported_games"] == ["poker", "chess"]
    assert summaries["m-chess"]["game_type"] == "chess"
    assert "game_type" not in summaries["m-poker"]
    assert result["match_end"]["reason"] == "complete"
    first = next(t for t in turns if t["match_id"] == "m-chess")
    assert first["state"]["side"] == ("white", "black")[seat]
    # The request's clock is 61 s. match_start announces 1 s, the free window.
    assert 50_000 < first["remaining_ms"] <= 60_500


@pytest.mark.parametrize("cut", ["thinking", "1012", "unread"])
async def test_a_connection_lost_in_mid_turn(cut: str) -> None:
    match = ChessMatch("m1", 0, cuts={PLY: [cut]})

    async def once_back(turn: dict[str, Any]) -> None:
        while cut != "unread" and turn["state"]["ply"] == PLY and match.connects < 2:
            await asyncio.sleep(0.01)

    async with _online([match]) as (platform, agent):
        turns = await asyncio.wait_for(_play(agent, ["m1"], once_back), timeout=30)
    assert platform.problems == []
    assert match.connects == 2
    assert _taken(match) == CHESS_MOVES[0::2]
    assert [t["state"]["ply"] for t in turns] == list(range(0, len(CHESS_MOVES), 2))


async def test_a_restarted_process_files_the_turns_under_the_match() -> None:
    match = ChessMatch("m1", 0)
    match._started = True  # so this client is sent no match_start
    async with _online([match]) as (platform, agent):
        turns = await _play(agent, ["m1"])
        summaries = await agent.peek("list_matches")
    assert platform.problems == []
    assert {t["match_id"] for t in turns} == {"m1"}
    assert [m["match_id"] for m in summaries] == ["m1"]


async def test_an_unanswered_turn_gets_a_random_legal_move(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    picked_from: list[list[str]] = []

    def last(moves: list[str]) -> str:
        picked_from.append(list(moves))
        return moves[-1]

    monkeypatch.setattr("chipzen_mcp.move_bridge.random.choice", last)
    match = ChessMatch("m1", 0)
    match._banks = [0, 0]  # only the 1 s window is left

    async def leave_one(turn: dict[str, Any]) -> bool:
        return turn["state"]["ply"] != PLY

    with caplog.at_level(logging.WARNING, logger=LOGGER):
        async with _online([match]) as (platform, agent):
            turns = await _play(agent, ["m1"], leave_one)
            [late] = await agent.peek("act", match_id="m1", action="e2e4", request_id="req_m1_6")
    legal = CHESS_PLIES[PLY]["legal_moves"].split()
    assert picked_from == [legal]
    assert _taken(match)[PLY // 2] == legal[-1]
    assert len(match.answers) == len(CHESS_MOVES[0::2])  # one answer a turn
    # The fake only knows the recorded game, so the fallback is no match for it.
    assert [p.split(":")[1] for p in platform.problems] == [f" ply {PLY}"]
    assert all(t["remaining_ms"] <= 500 for t in turns)
    assert late["error"] == "no_pending_turn"
    [line] = [r.getMessage() for r in caplog.records if r.name == LOGGER]
    assert "m1" in line and "req_m1_6" in line
    assert not any(move in line for move in legal)


class _FogMatch(Match):
    """One Fog of War request, from the SDK's published fixture."""

    game_type = "fogofwar"

    def __init__(self) -> None:
        super().__init__("m-fog")
        self.fixture = json.loads(FOG_FIXTURE.read_text(encoding="utf-8"))
        game = {"game_type": "fogofwar", "variant": "fogofwar", "state_shape": "fogofwar"}
        self.matched_extra = {"game_type": "fogofwar", "game": game}
        self.hello_extra = {"game": game}

    async def play(self, seat: Any) -> None:
        await seat.send(self.fixture["match_start"])
        await seat.ask({**self.fixture["pairs"][0]["request"], "type": "turn_request"})
        await seat.send({"type": "match_end", "reason": "complete", "results": [{"seat": 0}]})


async def test_a_new_game_needs_only_its_id_bot_class_and_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(MOVE_GAMES, "fogofwar", FogOfWarBot)
    monkeypatch.setitem(GAME_FIELDS, "fogofwar", GameFields(turn=frozenset({"legal_moves"})))
    env = {ENV_TOKEN: TOKEN, ENV_BOT_ID: "b1", ENV_SUPPORTED_GAMES: "poker,fogofwar"}
    match = _FogMatch()
    async with _online([match], load_config(env).supported_games) as (platform, agent):
        [turn] = await agent.peek("wait_for_turn", timeout_ms=10_000)
        move = turn["state"]["legal_moves"][-1]
        [reply] = await agent.peek(
            "act", match_id="m-fog", action=move, request_id=turn["request_id"]
        )
        await agent.finished("m-fog")
    assert platform.problems == []
    assert reply == {
        "accepted": True,
        "sent": "your_move",
        "action": move,
        "request_id": turn["request_id"],
    }
    assert [a["params"] for a in match.answers] == [{"move": move}]


# ---------------------------------------------------------------------------
# One turn, without a platform
# ---------------------------------------------------------------------------


@pytest.fixture
def registry() -> TurnRegistry:
    return TurnRegistry()


class _Turn:
    """``decide()`` running on its own thread, as the SDK runs it."""

    def __init__(self, registry: TurnRegistry, timeout_ms: int = 61_000) -> None:
        request = {**ChessMatch("m1", 0)._request(0, [60_000] * 2), "timeout_ms": timeout_ms}
        self.state = parse_chess_turn_request(request)
        self.bot = make_move_bridge("chess", registry, match_id="m1")
        self.answers: list[Any] = []
        self.thread = threading.Thread(
            target=lambda: self.answers.append(self.bot.decide(self.state)), daemon=True
        )
        self.thread.start()

    def join(self) -> str:
        self.thread.join(timeout=5)
        assert not self.thread.is_alive()
        move: str = self.answers[0].params["move"]
        return move


def test_the_bridge_is_the_games_own_bot(registry: TurnRegistry) -> None:
    bot = make_move_bridge("chess", registry)
    assert isinstance(bot, MoveBridgeBot) and isinstance(bot, MOVE_GAMES["chess"])
    assert bot.game_type == "chess"


def test_act_refuses_a_move_that_is_not_listed_and_keeps_the_turn(registry: TurnRegistry) -> None:
    turn = _Turn(registry)
    assert registry.wait_for_any_turn(5) is not None
    ids = {"match_id": "m1", "request_id": turn.state.request_id}
    for action in ("e2e5", "check", "all_in"):
        assert act_impl(registry, **ids, action=action)["error"] == "illegal_move"
    assert act_impl(registry, "m1", "e2e4", request_id="another")["error"] == "stale_turn"
    assert act_impl(registry, "m1", "e2e4")["error"] == "request_id_required"
    assert act_impl(registry, **ids, action="e2e4")["accepted"] is True
    assert turn.join() == "e2e4"
    assert act_impl(registry, "m1", "e2e4")["error"] == "no_pending_turn"


def test_the_sdks_own_fallback_takes_the_turn_back(registry: TurnRegistry) -> None:
    turn = _Turn(registry)
    assert registry.wait_for_any_turn(5) is not None
    assert turn.bot.fallback_move(turn.state) in turn.state.legal_moves
    assert act_impl(registry, "m1", "e2e4")["error"] == "no_pending_turn"
    turn.join()


def test_the_end_of_the_match_releases_a_waiting_turn(registry: TurnRegistry) -> None:
    turn = _Turn(registry)
    assert registry.wait_for_any_turn(5) is not None
    turn.bot.on_match_end({"reason": "complete"})
    turn.join()


def test_shutdown_releases_a_waiting_turn(registry: TurnRegistry) -> None:
    turn = _Turn(registry)
    assert registry.wait_for_any_turn(5) is not None
    assert registry.close() == 1
    turn.join()


def test_a_request_with_no_time_left_is_answered_at_once(registry: TurnRegistry) -> None:
    assert _Turn(registry, timeout_ms=400).join() in CHESS_PLIES[0]["legal_moves"].split()


def test_cancel_turn_leaves_an_answered_or_newer_turn_alone(registry: TurnRegistry) -> None:
    turn = _Turn(registry)
    assert registry.wait_for_any_turn(5) is not None
    assert registry.cancel_turn("m1", "another") is False
    reply = act_impl(registry, "m1", "e2e4", request_id=turn.state.request_id)
    assert reply["accepted"] is True
    assert registry.cancel_turn("m1", turn.state.request_id) is False
    assert turn.join() == "e2e4"


# ---------------------------------------------------------------------------
# Who answers a turn: act or the fallback, never both
# ---------------------------------------------------------------------------


class _Stalled(threading.Event):
    """The bridge's thread wakes up only when ``wake`` is set, however long ago it was due."""

    def __init__(self, wake: threading.Event) -> None:
        super().__init__()
        self._wake = wake

    def wait(self, timeout: float | None = None) -> bool:
        answered = super().wait(timeout)
        self._wake.wait(10)
        return answered


def _stall(monkeypatch: pytest.MonkeyPatch, registry_class: Any = TurnRegistry) -> threading.Event:
    """Hold every bridge thread at the end of its wait until the event returned is set."""
    wake, publish = threading.Event(), registry_class.publish_turn

    def publish_turn(self: TurnRegistry, snapshot: Any) -> Any:
        pending = publish(self, snapshot)
        if not pending.event.is_set():
            pending.event = _Stalled(wake)
        return pending

    monkeypatch.setattr(registry_class, "publish_turn", publish_turn)
    return wake


@pytest.mark.parametrize("answered", [True, False], ids=["act-first", "fallback-first"])
async def test_a_stalled_bridge_thread_never_belies_the_reply(
    answered: bool, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bridge's thread oversleeps, so the SDK's own deadline sends the move."""
    wake = _stall(monkeypatch)
    match = ChessMatch("m1", 0)
    match._banks = [0, 0]
    # The recorded move is never the fallback here.
    monkeypatch.setattr("chipzen_mcp.move_bridge.random.choice", lambda moves: moves[-1])
    assert CHESS_PLIES[0]["legal_moves"].split()[-1] != CHESS_MOVES[0]
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        async with _online([match]) as (_, agent):
            [turn] = await agent.peek("wait_for_turn", timeout_ms=10_000)
            ids = {k: turn[k] for k in ("match_id", "request_id")}
            if not answered:
                await asyncio.sleep(0.75)  # past the SDK's deadline, 700 ms
            [reply] = await agent.peek("act", **ids, action=CHESS_MOVES[0])
            while not match.answers:
                await asyncio.sleep(0.01)
            wake.set()
            [again] = await agent.peek("act", **ids, action="d2d4")
    [move] = _taken(match)[:1]
    if answered:
        assert reply["accepted"] is True and move == CHESS_MOVES[0]
        assert reply["sent"] == "your_move"
        assert not [r for r in caplog.records if r.name == LOGGER and "req_m1_0" in r.getMessage()]
        assert (again["accepted"], again["sent"], again["sent_move"]) == (False, "your_move", move)
    else:
        assert (reply["accepted"], reply["sent"], reply["sent_move"]) == (False, "fallback", move)
        assert move != CHESS_MOVES[0]
        lines = [r.getMessage() for r in caplog.records if r.name == LOGGER]
        assert len([line for line in lines if "req_m1_0" in line]) == 1
        assert (again["accepted"], again["sent"]) == (False, "fallback")


def test_act_against_the_sdks_deadline_at_the_same_instant() -> None:
    """Whoever gets the lock first, the reply names the move the SDK was given."""
    for _ in range(150):
        registry = TurnRegistry()
        turn = _Turn(registry)
        assert registry.wait_for_any_turn(5) is not None
        start, given = threading.Barrier(2), []

        def sdk(turn: _Turn = turn, start: Any = start, given: list[str] = given) -> None:
            start.wait()
            given.append(turn.bot.fallback_move(turn.state))

        racer = threading.Thread(target=sdk)
        racer.start()
        turn.state.legal_moves.remove("e2e4")  # so the fallback is never the agent's move
        start.wait()
        reply = act_impl(registry, "m1", "e2e4", request_id=turn.state.request_id)
        racer.join(5)
        turn.join()
        assert reply["accepted"] is (given == ["e2e4"])
        assert reply["sent"] == ("your_move" if given == ["e2e4"] else "fallback")


def test_a_turn_that_fell_back_before_the_bridge_saw_it_is_never_offered(
    registry: TurnRegistry,
) -> None:
    first = _Turn(registry)
    assert registry.wait_for_any_turn(5) is not None
    sent = first.bot.fallback_move(first.state)
    first.join()
    # The same request again: a thread that started late, or a new bot for the match.
    late = _Turn(registry)
    assert late.join() == sent
    assert registry.wait_for_any_turn(0) is None


def test_a_bridge_that_wakes_after_the_sdk_sent_a_fallback_changes_nothing(
    registry: TurnRegistry, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    wake = _stall(monkeypatch)
    turn = _Turn(registry, timeout_ms=520)  # the bridge gives up after 20 ms
    assert registry.wait_for_any_turn(5) is not None
    time.sleep(0.1)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        sent = turn.bot.fallback_move(turn.state)
        turn.bot.on_decision_latency(220.0)
        wake.set()
        assert turn.join() == sent
    assert len([r for r in caplog.records if r.name == LOGGER]) == 1
    reply = act_impl(registry, "m1", "e2e4", request_id=turn.state.request_id)
    assert (reply["sent"], reply["sent_move"]) == ("fallback", sent)


async def test_a_rejected_answer_is_replaced_and_the_replies_say_so() -> None:
    match = ChessMatch("m1", 0, reject_at=(0,))
    async with _online([match]) as (_, agent):
        [turn] = await agent.peek("wait_for_turn", timeout_ms=10_000)
        ids = {k: turn[k] for k in ("match_id", "request_id")}
        [reply] = await agent.peek("act", **ids, action=CHESS_MOVES[0])
        while len(match.answers) < 2:
            await asyncio.sleep(0.01)
        [again] = await agent.peek("act", **ids, action=CHESS_MOVES[0])
    first, second = _taken(match)[:2]
    assert reply["accepted"] is True and first == CHESS_MOVES[0]
    assert second != first
    assert (again["accepted"], again["sent"], again["sent_move"]) == (False, "fallback", second)


def test_each_retry_after_a_rejection_is_a_move_not_sent_before(registry: TurnRegistry) -> None:
    turn = _Turn(registry)
    assert registry.wait_for_any_turn(5) is not None
    del turn.state.legal_moves[3:]
    moves = list(turn.state.legal_moves)
    act_impl(registry, "m1", moves[1], request_id=turn.state.request_id)
    turn.join()
    turn.bot.on_decision_latency(5.0)
    retries = [turn.bot.fallback_move(turn.state) for _ in range(2)]
    assert sorted([moves[1], *retries]) == moves


async def test_a_late_answer_never_lands_on_the_next_turn() -> None:
    match = ChessMatch("m1", 0)
    match._banks = [0, 0]
    async with _online([match]) as (_, agent):
        [turn] = await agent.peek("wait_for_turn", timeout_ms=10_000)
        while True:
            [newer] = await agent.peek("wait_for_turn", timeout_ms=1000)
            if newer.get("request_id") not in (None, turn["request_id"]):
                break
        ids = {k: turn[k] for k in ("match_id", "request_id")}
        move = newer["state"]["legal_moves"][0]
        [late] = await agent.peek("act", **ids, action=move)
        [bare] = await agent.peek("act", match_id="m1", action=move)
        [pending] = await agent.peek("wait_for_turn", timeout_ms=100)
    assert (late["accepted"], late["error"]) == (False, "stale_turn")
    assert (late["sent"], late["sent_move"]) == ("fallback", _taken(match)[0])
    assert late["pending_request_id"] == newer["request_id"]
    assert bare["error"] == "request_id_required"
    assert pending["request_id"] == newer["request_id"]
