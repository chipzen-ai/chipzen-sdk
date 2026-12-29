"""A join that finds an opponent, for a match that the platform then can't start.

The platform calls a bot to a match only once the match's server runs. If that server does
not come up, the bot gets nothing: no ``matched`` in the lobby and so no match socket and no
``match_end``. All that changes is the queue, where the platform may put the bot back.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from poker_session import Agent  # also puts the SDK's tests on the path

from chipzen_mcp import rated_wait
from chipzen_mcp.bridge import ExternalSession, TurnRegistry
from chipzen_mcp.config import McpConfig
from chipzen_mcp.housebot import HttpResult
from chipzen_mcp.server import build_server

# isort: split
from fake_remote_platform import TOKEN, FakeRemotePlatform, Match
from test_match_not_started import CALLED_OFF, GAMES, _called_off, _until
from test_rated_wait import _Queue

#: How often the server looks, in these tests.
POLL_S = 0.05
#: Long enough for several looks.
A_WHILE_S = 6 * POLL_S


class _Platform(_Queue):
    """The queue, whose joins find an opponent at once until ``pairs`` is used up."""

    def __init__(self) -> None:
        super().__init__()
        self.pairs = 1
        #: At poker, a bot that is paired by its own join can keep the entry it had.
        self.keep_entry = False

    def __call__(self, method: str, url: str, headers: Any, body: Any, **more: Any) -> HttpResult:
        game = (body or {}).get("game_type", "poker")
        if url.endswith("/join") and self.pairs:
            self.pairs -= 1
            self.sent.append(("join", game, self.now))
            if not self.keep_entry:
                self.entries.pop(game, None)
            return HttpResult(200, {"status": "matched", "rated": True, "game_type": game})
        return super().__call__(method, url, headers, body, **more)

    def put_back(self, game: str) -> None:
        self.first[game] = self.now
        self.entries[game] = self.now


@pytest.fixture
def platform(monkeypatch: pytest.MonkeyPatch) -> _Platform:
    platform = _Platform()
    monkeypatch.setattr("chipzen_mcp.matchmaking._urllib_request", platform)
    monkeypatch.setattr(rated_wait, "PAIRED_POLL_S", POLL_S, raising=False)
    return platform


@asynccontextmanager
async def _agent(platform: _Platform, lobby: list[Any], *matches: Match) -> AsyncIterator[Agent]:
    async with FakeRemotePlatform([*matches], [lobby]) as remote:
        config = McpConfig(
            token=TOKEN, bot_id="b1", lobby_url=remote.lobby_url, supported_games=GAMES
        )
        registry = TurnRegistry()
        session = ExternalSession(config, registry)
        # The clock of the queue, so that a test decides how old an entry is.
        session.rated_waits._clock = lambda: platform.now
        session.start()
        try:
            yield Agent(build_server(registry, session, config))
        finally:
            assert await asyncio.to_thread(session.stop)


async def _join(agent: Agent, game: str) -> None:
    [joined] = await agent.peek("join_rated_queue", game_type=game, wait_minutes=0)
    assert joined["status"] == "matched"


async def _looked(platform: _Platform, more: int = 3) -> None:
    """Return after ``more`` further looks at the queue."""
    seen = platform.count("status")
    await _until(lambda: platform.count("status") >= seen + more)


async def _called(agent: Agent) -> None:
    """Return when the bot has been called to its match."""
    while not await agent.peek("list_matches"):
        await asyncio.sleep(0.01)


NEVER = "The match that join_rated_queue found for you never started. Nothing was played, and "


def _is_told(told: dict[str, Any], game: str) -> None:
    assert (told["status"], told["match_id"], told["game_type"]) == (
        "match_not_started",
        None,
        game,
    )
    assert told["note"].startswith(NEVER + "it is not a loss.")
    assert f"back in the {game} queue for about a minute" in told["note"]
    assert "Call join_rated_queue" in told["note"]


async def _is_idle(agent: Agent, seconds: float = 0) -> None:
    [idle] = await agent.peek("wait_for_turn", timeout_ms=int(seconds * 1000))
    assert idle["status"] == "idle"


@pytest.mark.parametrize("game", GAMES)
async def test_the_agent_is_told_and_can_join_again(platform: _Platform, game: str) -> None:
    async with _agent(platform, []) as agent:
        await _join(agent, game)
        platform.now += 90  # the match server did not come up in this time
        platform.put_back(game)
        [told] = await agent.peek("wait_for_turn", timeout_ms=3_000)
        _is_told(told, game)
        # A leave could call off a match that it has been paired for in between.
        assert platform.count("leave") == 0 and list(platform.entries) == [game]
        assert await agent.peek("list_matches") == []
        await _is_idle(agent)  # told once

        [status] = await agent.peek("rated_queue_status", game_type=game)
        assert status["status"] == "queued" and "never started" not in status["note"]

        [joined] = await agent.peek("join_rated_queue", game_type=game)
        assert joined["status"] == "queued"


@pytest.mark.parametrize("lapsed", [False, True])
@pytest.mark.parametrize("game", GAMES)
async def test_the_agent_asks_first(
    platform: _Platform, monkeypatch: pytest.MonkeyPatch, game: str, lapsed: bool
) -> None:
    monkeypatch.setattr(rated_wait, "PAIRED_POLL_S", 60)
    async with _agent(platform, []) as agent:
        await _join(agent, game)
        platform.now += 30
        platform.put_back(game)
        platform.now += 60 if lapsed else 1
        [status] = await agent.peek("rated_queue_status", game_type=game)
        assert status["status"] == ("timed_out" if lapsed else "queued")
        assert status["note"].startswith(NEVER)
        await _is_idle(agent)  # the agent knows


@pytest.mark.parametrize("game", GAMES)
async def test_a_quick_put_back(
    platform: _Platform, monkeypatch: pytest.MonkeyPatch, game: str
) -> None:
    """The entry is as old as the pairing. It is seen as new, not only once the looks end."""
    monkeypatch.setattr(rated_wait, "PAIRED_LOOKS", 1000, raising=False)
    async with _agent(platform, []) as agent:
        await _join(agent, game)
        platform.put_back(game)
        platform.now += 15
        [told] = await agent.peek("wait_for_turn", timeout_ms=3_000)
        _is_told(told, game)

        # The same again. The entry from before can still be there.
        platform.now += 5
        platform.pairs = 1
        platform.keep_entry = game == "poker"
        await _join(agent, game)
        platform.put_back(game)
        platform.now += 15
        [told] = await agent.peek("wait_for_turn", timeout_ms=3_000)
        _is_told(told, game)


@pytest.mark.parametrize("game", GAMES)
async def test_a_bot_that_is_not_put_back(
    platform: _Platform, monkeypatch: pytest.MonkeyPatch, game: str
) -> None:
    monkeypatch.setattr(rated_wait, "PAIRED_LOOKS", 4)
    async with _agent(platform, []) as agent:
        await _join(agent, game)
        [told] = await agent.peek("wait_for_turn", timeout_ms=3_000)
        _is_told(told, game)
        assert platform.count("status") == 4
        assert platform.count("leave") == 0


def test_a_slow_start_is_waited_for() -> None:
    """The start of a match server can take a while, and calling the bots some time more."""
    assert rated_wait.PAIRED_LOOKS * rated_wait.PAIRED_POLL_S >= 5 * 60


@pytest.mark.parametrize("game", GAMES)
async def test_a_slow_start_is_no_failure(platform: _Platform, game: str) -> None:
    go = asyncio.Event()
    match = _called_off(game)
    over = asyncio.Event()

    async def play(seat: Any) -> None:
        await asyncio.wait_for(over.wait(), 10)
        await seat.send({**CALLED_OFF, "reason": "completed", "match_id": "m1"})

    match.play = play  # type: ignore[method-assign]
    async with _agent(platform, [go, match.matched(rated=True)], match) as agent:
        await _join(agent, game)
        platform.now += 180
        await _looked(platform)
        [idle] = await agent.peek("wait_for_turn", timeout_ms=0)
        assert idle["status"] == "idle"
        go.set()
        await asyncio.wait_for(_called(agent), 5)
        # Once the match has come, nothing about the queue says that it never started.
        looks = platform.count("status")
        platform.put_back(game)
        [idle] = await agent.peek("wait_for_turn", timeout_ms=int(A_WHILE_S * 1000))
        assert idle["status"] == "idle" and platform.count("status") <= looks + 1
        over.set()
        await agent.finished("m1")
        [idle] = await agent.peek("wait_for_turn", timeout_ms=0)
        assert idle["status"] == "idle"


@pytest.mark.parametrize("age", [0.2, 1, 20])
async def test_the_entry_from_before_the_pairing_says_nothing(
    platform: _Platform, age: float
) -> None:
    """At poker a waiting bot that joins again can keep its old entry when it is paired."""
    platform.pairs = 0
    async with _agent(platform, []) as agent:
        await agent.peek("join_rated_queue")
        platform.now += age
        platform.keep_entry = True
        platform.pairs = 1
        await _join(agent, "poker")
        for seconds in (10, 60 - age):  # it is there, and then it ends
            platform.now += seconds
            await _looked(platform)
            await _is_idle(agent)
        assert platform.entries == {}
        platform.put_back("poker")  # this one is new
        platform.now += 5
        [told] = await agent.peek("wait_for_turn", timeout_ms=3_000)
        _is_told(told, "poker")


@pytest.mark.parametrize("game", GAMES)
async def test_the_news_is_gone_once_another_match_started(platform: _Platform, game: str) -> None:
    go = asyncio.Event()
    match = _called_off(game, {**CALLED_OFF, "reason": "completed"})
    async with _agent(platform, [go, match.matched(rated=True)], match) as agent:
        await _join(agent, game)
        platform.put_back(game)
        platform.now += 30
        await _until(lambda: platform.count("status") >= 1)
        await asyncio.sleep(A_WHILE_S)
        platform.entries.clear()
        go.set()
        await agent.finished("m1")
        await _is_idle(agent)
        [status] = await agent.peek("rated_queue_status", game_type=game)
        assert "never started" not in status["note"]


@pytest.mark.parametrize("tool", ["leave_rated_queue", "join_rated_queue"])
@pytest.mark.parametrize("game", GAMES)
async def test_an_agent_that_moved_on_is_not_told(
    platform: _Platform, game: str, tool: str
) -> None:
    async with _agent(platform, []) as agent:
        await _join(agent, game)
        await agent.peek(tool, game_type=game)
        platform.now += 30
        platform.put_back(game)
        [idle] = await agent.peek("wait_for_turn", timeout_ms=int(A_WHILE_S * 1000))
        assert idle["status"] == "idle"


async def test_a_platform_that_does_not_answer_is_no_proof(
    platform: _Platform, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rated_wait, "PAIRED_LOOKS", 4)
    platform.instead["status"] = [OSError("down")] * 2 + [HttpResult(503, {})] * 2
    async with _agent(platform, []) as agent:
        await _join(agent, "chess")
        [told] = await agent.peek("wait_for_turn", timeout_ms=3_000)
        _is_told(told, "chess")
        assert platform.count("status") == 8  # four answers


@pytest.mark.parametrize(
    ("answer", "looks"),
    [
        (HttpResult(401, {}), 1),
        (HttpResult(404, {}), 1),
        (HttpResult(503, {"retry_after_s": 3600}), 1),
        (HttpResult(503, {}), 6),
    ],
    ids=["401", "404", "not for an hour", "down"],
)
@pytest.mark.parametrize("game", GAMES)
@pytest.mark.parametrize("first", ["wait_for_turn", "rated_queue_status"])
async def test_the_looks_end(
    platform: _Platform,
    monkeypatch: pytest.MonkeyPatch,
    game: str,
    answer: HttpResult,
    looks: int,
    first: str,
) -> None:
    monkeypatch.setattr(rated_wait, "PAIRED_LOOKS", 3)
    platform.instead["status"] = [answer] * 100
    async with _agent(platform, []) as agent:
        await _join(agent, game)
        await _until(lambda: platform.count("status") == looks)
        await asyncio.sleep(A_WHILE_S)
        assert platform.count("status") == looks and platform.count("leave") == 0
        platform.instead.clear()
        more = {"game_type": game} if first == "rated_queue_status" else {"timeout_ms": 0}
        [told] = await agent.peek(first, **more)
        assert (told["status"], told["game_type"]) == ("unknown", game)
        assert "could not find out" in told["note"] and "loss" not in told["note"]
        await _is_idle(agent)  # told once, whichever tool was first
        [status] = await agent.peek("rated_queue_status", game_type=game)
        assert status["status"] == "idle"


@pytest.mark.parametrize("named", [True, False])
@pytest.mark.parametrize("news", ["never started", "unknown"])
@pytest.mark.parametrize("game", GAMES)
async def test_leaving_the_queue_clears_the_news(
    platform: _Platform, game: str, news: str, named: bool
) -> None:
    if news == "unknown":
        platform.instead["status"] = [HttpResult(401, {})]
    async with _agent(platform, []) as agent:
        await _join(agent, game)
        platform.put_back(game)
        platform.now += 15
        await _until(lambda: platform.count("status") == 1)
        await asyncio.sleep(A_WHILE_S)
        assert platform.count("status") == 1  # it knows, or has given up
        await agent.peek("leave_rated_queue", **({"game_type": game} if named else {}))
        await _is_idle(agent)
        [status] = await agent.peek("rated_queue_status", game_type=game)
        assert status["status"] != "unknown" and "never started" not in status["note"]


async def test_the_next_look_is_no_earlier_than_the_platform_says(platform: _Platform) -> None:
    platform.instead["status"] = [HttpResult(503, {"retry_after_s": 1})]
    async with _agent(platform, []) as agent:
        await _join(agent, "poker")
        await _until(lambda: platform.count("status") == 1)
        await asyncio.sleep(A_WHILE_S)
        assert platform.count("status") == 1
        await _until(lambda: platform.count("status") > 1)


async def test_a_refusal_is_kept_for_the_agent(platform: _Platform) -> None:
    """The platform says it once, and the server's own look can be the one that hears it."""
    refusal = {"status": "refused", "game_type": "chess", "error_code": "EXT_BOT_OFFLINE"}
    platform.instead["status"] = [HttpResult(200, refusal)]
    async with _agent(platform, []) as agent:
        await _join(agent, "chess")
        await _until(lambda: platform.count("status") == 1)
        await asyncio.sleep(A_WHILE_S)
        assert platform.count("status") == 1
        [status] = await agent.peek("rated_queue_status", game_type="chess")
        assert status["status"] == "refused" and status["error"] == "bot_offline"
        [idle] = await agent.peek("wait_for_turn", timeout_ms=0)
        assert idle["status"] == "idle"


async def test_nothing_runs_on_after_the_session(platform: _Platform) -> None:
    async with _agent(platform, []) as agent:
        await _join(agent, "chess")
    await _until(lambda: not [t for t in threading.enumerate() if "paired" in t.name])
