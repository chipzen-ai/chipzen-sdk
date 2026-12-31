"""A match that is called off before it started, because the other side never joined it."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

import pytest
from poker_session import PLAYED, Agent  # also puts the SDK's tests on the path

from chipzen_mcp.bridge import ExternalSession, TurnRegistry
from chipzen_mcp.config import McpConfig
from chipzen_mcp.housebot import HttpResult
from chipzen_mcp.server import build_server

# isort: split
from fake_remote_platform import (
    TOKEN,
    ChessMatch,
    FakeRemotePlatform,
    FogMatch,
    Match,
    ScriptedMatch,
)
from test_rated_wait import _Queue

GAMES = ("poker", "chess", "fogofwar")
#: What the server sends the bot that was there (TRANSPORT-PROTOCOL section 5.2).
CALLED_OFF = {"type": "match_end", "reason": "cancelled", "error_code": "connection_timeout"}


def _called_off(game: str, end: dict[str, Any] = CALLED_OFF, match_id: str = "m1") -> Match:
    matches: dict[str, Callable[[], Match]] = {
        "poker": lambda: ScriptedMatch(match_id, "poker", []),
        "chess": lambda: ChessMatch(match_id, 0),
        "fogofwar": lambda: FogMatch(match_id, 0),
    }
    match = matches[game]()

    async def play(seat: Any) -> None:
        await seat.send({**end, "match_id": match_id})

    match.play = play  # type: ignore[method-assign]
    return match


@pytest.fixture
def queue(monkeypatch: pytest.MonkeyPatch) -> _Queue:
    queue = _Queue()
    monkeypatch.setattr("chipzen_mcp.matchmaking._urllib_request", queue)
    return queue


@asynccontextmanager
async def _agent(match: Match, go: asyncio.Event) -> AsyncIterator[Agent]:
    """An agent whose bot is called to ``match``, a rated one, once ``go`` is set."""
    async with FakeRemotePlatform([match], [[go, match.matched(rated=True)]]) as platform:
        config = McpConfig(
            token=TOKEN, bot_id="b1", lobby_url=platform.lobby_url, supported_games=GAMES
        )
        registry = TurnRegistry()
        session = ExternalSession(config, registry)
        session.start()
        try:
            yield Agent(build_server(registry, session, config))
        finally:
            assert await asyncio.to_thread(session.stop)


async def _until(done: Callable[[], bool]) -> None:
    until = time.monotonic() + 5
    while not done():
        assert time.monotonic() < until
        await asyncio.sleep(0.01)


def _says_join_again(note: str, game: str) -> bool:
    return f"not in the {game} queue any more. Call join_rated_queue" in note


@pytest.mark.parametrize("error_code", ["connection_timeout", "protocol_mismatch"])
@pytest.mark.parametrize("game", GAMES)
async def test_the_agent_is_told_and_can_join_again(
    queue: _Queue, game: str, error_code: str
) -> None:
    go = asyncio.Event()
    match = _called_off(game, {**CALLED_OFF, "error_code": error_code})
    async with _agent(match, go) as agent:
        [joined] = await agent.peek("join_rated_queue", game_type=game, wait_minutes=5)
        assert joined["status"] == "queued"
        go.set()
        [told] = await agent.peek("wait_for_turn", timeout_ms=10_000)
        assert {k: told[k] for k in ("status", "match_id", "game_type")} == {
            "status": "match_not_started",
            "match_id": "m1",
            "game_type": game,
        }
        assert "not a loss" in told["note"] and _says_join_again(told["note"], game)
        assert "error" not in told
        [again] = await agent.peek("wait_for_turn", timeout_ms=0)
        assert again["status"] == "idle"  # told once

        [status] = await agent.peek("rated_queue_status", game_type=game)
        assert status["status"] == "idle" and _says_join_again(status["note"], game)
        [seen] = await agent.peek("list_matches")
        assert (seen["match_id"], seen["finished"], seen["not_started"]) == ("m1", True, True)
        [result] = await agent.peek("get_last_result", match_id="m1")
        assert result["status"] == "match_not_started"
        assert result["match_end"]["reason"] == "cancelled"
        assert _says_join_again(result["note"], game)

        # The wait has not gone on by itself.
        await _until(lambda: queue.count("leave", game) == 1)
        assert queue.entries == {} and queue.count("join") == 1
        [joined] = await agent.peek("join_rated_queue", game_type=game, wait_minutes=5)
        assert joined["status"] == "queued" and list(queue.entries) == [game]


@pytest.mark.parametrize("game", GAMES)
async def test_a_join_that_was_matched_at_once(queue: _Queue, game: str) -> None:
    """No wait runs then. Outside poker the platform could put the bot back in the queue."""
    go = asyncio.Event()
    queue.instead["join"] = [HttpResult(200, {"status": "matched", "game_type": game})]
    async with _agent(_called_off(game), go) as agent:
        [joined] = await agent.peek("join_rated_queue", game_type=game)
        assert joined["status"] == "matched" and queue.count("leave") == 0
        go.set()
        [told] = await agent.peek("wait_for_turn", timeout_ms=10_000)
        assert told["status"] == "match_not_started" and _says_join_again(told["note"], game)
        if game != "poker":
            await _until(lambda: queue.count("leave", game) == 1)
    assert queue.count("leave") == (0 if game == "poker" else 1)


@pytest.mark.parametrize("game", GAMES)
async def test_a_match_that_did_not_come_from_the_queue(queue: _Queue, game: str) -> None:
    go = asyncio.Event()
    go.set()
    async with _agent(_called_off(game), go) as agent:
        [told] = await agent.peek("wait_for_turn", timeout_ms=10_000)
        assert told["status"] == "match_not_started" and "not a loss" in told["note"]
        assert "queue" not in told["note"]
    assert queue.sent == []


#: The platform's own refusal. Its two minutes are meant for a match that is being played.
NO_ROOM = HttpResult(
    429, {"error_code": "CONCURRENT_MATCH_CAP", "message": "Busy.", "retry_after_s": 120}
)


@pytest.mark.parametrize("game", ["chess", "fogofwar"])
async def test_joining_again_at_once_waits_until_the_platform_has_room(
    queue: _Queue, monkeypatch: pytest.MonkeyPatch, game: str
) -> None:
    monkeypatch.setattr("chipzen_mcp.server.ROOM_RETRY_S", 0.05)
    go = asyncio.Event()
    async with _agent(_called_off(game), go) as agent:
        go.set()
        await agent.peek("wait_for_turn", timeout_ms=10_000)
        queue.instead["join"] = [NO_ROOM, NO_ROOM]
        [joined] = await agent.peek("join_rated_queue", game_type=game)
        assert joined["status"] == "queued" and queue.count("join", game) == 3


async def test_a_platform_without_room_for_longer_is_passed_on(
    queue: _Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("chipzen_mcp.server.ROOM_RETRY_S", 0.1)
    monkeypatch.setattr("chipzen_mcp.server.ROOM_WAIT_S", 2.0)
    go = asyncio.Event()
    async with _agent(_called_off("chess"), go) as agent:
        go.set()
        await agent.peek("wait_for_turn", timeout_ms=10_000)
        queue.instead["join"] = [NO_ROOM] * 30
        [refused] = await agent.peek("join_rated_queue", game_type="chess")
        assert (refused["error"], refused["retry_after_s"]) == ("match_running", 120)
        tries = queue.count("join")
        assert 2 <= tries <= 21
        # The time is up, so the next join is told at once.
        [refused] = await agent.peek("join_rated_queue", game_type="chess")
        assert refused["error"] == "match_running" and queue.count("join") == tries + 1


async def test_no_room_without_such_a_match_is_told_at_once(queue: _Queue) -> None:
    async with _agent(_called_off("chess"), asyncio.Event()) as agent:
        queue.instead["join"] = [NO_ROOM]
        [refused] = await agent.peek("join_rated_queue", game_type="chess")
        assert refused["error"] == "match_running" and queue.count("join") == 1


async def test_leaving_while_it_waits_for_room_ends_the_join(
    queue: _Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("chipzen_mcp.server.ROOM_RETRY_S", 0.4)
    go = asyncio.Event()
    async with _agent(_called_off("chess"), go) as agent:
        go.set()
        await agent.peek("wait_for_turn", timeout_ms=10_000)
        queue.instead["join"] = [NO_ROOM]
        joining = asyncio.create_task(agent.peek("join_rated_queue", game_type="chess"))
        await _until(lambda: queue.count("join") == 1)
        await agent.peek("leave_rated_queue", game_type="chess")
        [ended] = await joining
        assert ended["error"] == "given_up"
        assert queue.count("join") == 1 and queue.entries == {}


async def test_an_agent_that_has_joined_again_is_not_told_to(queue: _Queue) -> None:
    go = asyncio.Event()
    async with _agent(_called_off("chess"), go) as agent:
        await agent.peek("join_rated_queue", game_type="chess")
        go.set()
        await agent.finished("m1")
        await agent.peek("join_rated_queue", game_type="chess")
        [idle] = await agent.peek("wait_for_turn", timeout_ms=0)
        assert idle["status"] == "idle"
        [result] = await agent.peek("get_last_result")
        assert result["status"] == "match_not_started" and "queue" not in result["note"]
        assert list(queue.entries) == ["chess"]


SERVER_ERROR = {"type": "match_end", "reason": "error", "error_code": "server_error"}


@pytest.mark.parametrize(
    ("before", "end"),
    [(PLAYED[:1], CALLED_OFF), ([], SERVER_ERROR), (PLAYED[:1], PLAYED[-1])],
    ids=["cancelled after its start", "broke off", "played"],
)
@pytest.mark.parametrize("game", GAMES)
async def test_any_other_end_reads_as_before(
    queue: _Queue, game: str, before: list[dict[str, Any]], end: dict[str, Any]
) -> None:
    go = asyncio.Event()
    match = _called_off(game)

    async def play(seat: Any) -> None:
        for frame in (*before, end):
            await seat.send({**frame, "match_id": "m1"})

    match.play = play  # type: ignore[method-assign]
    async with _agent(match, go) as agent:
        await agent.peek("join_rated_queue", game_type=game, wait_minutes=5)
        go.set()
        await agent.finished("m1")
        [idle] = await agent.peek("wait_for_turn", timeout_ms=0)
        assert idle["status"] == "idle"
        [status] = await agent.peek("rated_queue_status", game_type=game)
        assert "ended because a match started" in status["note"]
        [seen] = await agent.peek("list_matches")
        assert "not_started" not in seen
        [result] = await agent.peek("get_last_result", match_id="m1")
        assert set(result) == {"match_id", "match_end", "last_round_result"}
        assert result["match_end"]["reason"] == end["reason"]
