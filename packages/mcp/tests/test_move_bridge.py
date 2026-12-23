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
    assert reply == {"accepted": True, "action": move, "request_id": turn["request_id"]}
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
    for action in ("e2e5", "check", "all_in"):
        assert act_impl(registry, "m1", action)["error"] == "illegal_move"
    assert act_impl(registry, "m1", "e2e4", request_id="another")["error"] == "stale_turn"
    assert act_impl(registry, "m1", "e2e4")["accepted"] is True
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
    assert act_impl(registry, "m1", "e2e4")["accepted"] is True
    assert registry.cancel_turn("m1", turn.state.request_id) is False
    assert turn.join() == "e2e4"
