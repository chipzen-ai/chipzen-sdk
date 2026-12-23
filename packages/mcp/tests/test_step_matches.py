"""``challenge_house_bot`` with a game, and one step match at a time."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from typing import Any

import pytest
from poker_session import PLAYED, Agent  # also puts the SDK's tests on the path

from chipzen_mcp.bridge import MATCH_CONN_ABANDONED, ExternalSession, TurnRegistry
from chipzen_mcp.config import McpConfig
from chipzen_mcp.housebot import HttpResult, request_house_bot_challenge
from chipzen_mcp.server import build_server, challenge_house_bot_impl

# isort: split
from fake_remote_platform import (
    CHESS_MOVES,
    TOKEN,
    ChessMatch,
    FakeRemotePlatform,
    Match,
    ScriptedMatch,
)

CONFIG = McpConfig(token=TOKEN, bot_id="b1", supported_games=("poker", "chess"))


class _Post:
    """The endpoint: records each request body and gives one canned answer."""

    def __init__(self, status: int = 200, **body: Any) -> None:
        self.answer = HttpResult(status=status, body={"match_id": "m1", **body})
        self.bodies: list[dict[str, Any]] = []

    def __call__(self, _url: str, _headers: dict[str, str], body: dict[str, Any]) -> HttpResult:
        self.bodies.append(body)
        return self.answer


# ---------------------------------------------------------------------------
# The request and its refusals
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("game_type", [None, "", "poker", " Poker "])
def test_no_game_or_poker_is_the_request_of_today(game_type: str | None) -> None:
    post, before = _Post(), _Post()
    reply = challenge_house_bot_impl(CONFIG, None, "boss", game_type=game_type, post=post)
    assert post.bodies == [{"bot_id": "b1", "opponent": "boss"}]
    assert reply == request_house_bot_challenge(CONFIG, "boss", post=before)
    assert "game_type" not in reply


def test_a_game_is_sent_and_named_in_the_reply() -> None:
    post = _Post(opponent="Rook", decision_timeout_ms=None)
    reply = challenge_house_bot_impl(CONFIG, None, game_type="Chess", post=post)
    assert post.bodies == [{"bot_id": "b1", "game_type": "chess"}]
    assert (reply["status"], reply["game_type"]) == ("challenge_created", "chess")
    assert reply["match_id"] == "m1"
    assert "remaining_ms" in reply["note"]


@pytest.mark.parametrize(
    ("status", "code", "error", "wait"),
    [
        (429, "CONCURRENT_MATCH_CAP", "match_running", 120),
        (429, "TOKEN_AT_CONCURRENT_MATCH_CAP", "concurrent_cap", 120),
        (503, "GAME_AT_CAPACITY", "game_at_capacity", 5),
        (400, "EXTAPI_GAME_NOT_REMOTE", "game_not_open", None),
        (400, "INVALID_GAME_TYPE", "game_not_available", None),
        (400, "BOT_GAME_NOT_SUPPORTED", "bot_does_not_play_game", None),
        (409, "BOT_PAUSED", "bot_paused", None),
    ],
)
def test_the_platforms_refusals(status: int, code: str, error: str, wait: int | None) -> None:
    sentence = "Too many matches are running right now."
    extra = {} if wait is None else {"retry_after_s": wait}
    post = _Post(status, error_code=code, message=sentence, request_id="r1", **extra)
    reply = challenge_house_bot_impl(CONFIG, None, game_type="chess", post=post)
    assert (reply["status"], reply["error"], reply["server_error_code"]) == ("error", error, code)
    assert reply["detail"] == sentence
    assert error == "concurrent_cap" or reply["note"].startswith(sentence)
    assert reply.get("retry_after_s") == wait
    assert (f"in {wait} seconds" in reply["note"]) is (wait is not None)
    assert reply["request_id"] == "r1"


@pytest.mark.parametrize("wait", [0, -1, True, "120", None])
def test_a_wait_that_is_not_a_number_of_seconds_is_left_out(wait: Any) -> None:
    post = _Post(503, error_code="GAME_AT_CAPACITY", message="Busy.", retry_after_s=wait)
    assert "retry_after_s" not in challenge_house_bot_impl(
        CONFIG, None, game_type="chess", post=post
    )


def test_a_game_this_server_is_not_set_up_for() -> None:
    config, post = McpConfig(token=TOKEN, bot_id="b1"), _Post()
    chess = challenge_house_bot_impl(config, None, game_type="chess", post=post)
    assert chess["error"] == "game_not_enabled"
    assert "CHIPZEN_SUPPORTED_GAMES=poker,chess" in chess["note"]
    other = challenge_house_bot_impl(config, None, game_type="go", post=post)
    assert other["error"] == "game_not_supported"
    assert "It plays: poker." in other["note"]
    assert post.bodies == []


# ---------------------------------------------------------------------------
# One at a time
# ---------------------------------------------------------------------------


def test_a_second_step_match_is_refused_with_a_sentence() -> None:
    registry, post = TurnRegistry(), _Post()

    def challenge(game: str | None) -> dict[str, Any]:
        return challenge_house_bot_impl(CONFIG, None, game_type=game, registry=registry, post=post)

    registry.match_started("m-poker")
    assert challenge("chess")["status"] == "challenge_created"  # poker is not one
    assert registry.take_step_match("m1", "chess") is None
    refused = challenge("chess")
    assert (refused["error"], refused["match_id"]) == ("match_running", "m1")
    assert refused["note"].startswith("You already have a chess match running. Finish it")
    assert challenge(None)["status"] == "challenge_created"
    assert len(post.bodies) == 2


@pytest.mark.parametrize(
    "end",
    [
        lambda r: r.record_match_end("m1", {"reason": "complete"}),
        lambda r: r.set_match_connection("m1", MATCH_CONN_ABANDONED),
        lambda r: r.close_seat("m1"),
    ],
    ids=["ended", "abandoned", "seat closed"],
)
def test_the_next_one_can_start_when_it_is_over(end: Callable[[TurnRegistry], None]) -> None:
    registry = TurnRegistry()
    assert registry.take_step_match("m1", "chess") is None
    assert registry.take_step_match("m2", "chess") == "m1"
    assert registry.get_match("m2") is None
    end(registry)
    assert registry.live_step_match() is None
    assert registry.take_step_match("m2", "chess") is None
    assert registry.live_step_match() == ("m2", "chess")


class _TakenOver(Match):
    """A chess match whose seat another connection takes, so it has no end here."""

    game_type = "chess"

    def __init__(self, match_id: str) -> None:
        super().__init__(match_id)
        like = ChessMatch(match_id, 0)
        self.matched_extra, self.hello_extra = like.matched_extra, like.hello_extra

    async def play(self, seat: Any) -> None:
        await seat.send({"type": "error", "code": "replaced_by_new_connection", "message": ""})


async def _play(matches: list[Match], script: list[Any], last: str) -> tuple[Any, ...]:
    """Play every turn that is shown until ``last`` is over."""
    async with FakeRemotePlatform(matches, [script]) as platform:
        config = McpConfig(
            token=TOKEN,
            bot_id="b1",
            lobby_url=platform.lobby_url,
            supported_games=("poker", "chess"),
        )
        registry = TurnRegistry()
        session = ExternalSession(config, registry)
        agent = Agent(build_server(registry, session, config))
        session.start()

        async def play() -> None:
            while True:
                [turn] = await agent.peek("wait_for_turn", timeout_ms=100)
                if turn["status"] == "idle":
                    if any(
                        m["match_id"] == last and m["finished"]
                        for m in await agent.peek("list_matches")
                    ):
                        return
                    continue
                state = turn["state"]
                action = CHESS_MOVES[state["ply"]] if "ply" in state else "check"
                ids = {k: turn[k] for k in ("match_id", "request_id")}
                await agent.peek("act", **ids, action=action)

        try:
            await asyncio.wait_for(play(), timeout=30)
            [status] = await agent.peek("get_status")
            seen = await agent.peek("list_matches")
        finally:
            assert await asyncio.to_thread(session.stop)
    assert platform.problems == []
    return status, {m["match_id"]: m for m in seen}


async def test_a_step_match_that_arrives_during_another_is_not_taken(
    caplog: pytest.LogCaptureFixture,
) -> None:
    first, second = ChessMatch("m1", 0), ChessMatch("m2", 0)
    poker = ScriptedMatch("m3", "poker", PLAYED[:4] + PLAYED[5:])
    script = [first.matched(), second.matched(), poker.matched(), first.over, poker.over]
    with caplog.at_level(logging.WARNING, logger="chipzen_mcp.bridge"):
        status, seen = await _play([first, second, poker], script, last="m1")
    assert len(first.answers) == len(CHESS_MOVES[0::2])
    assert second.connects == 0
    assert "m2" not in seen
    assert status["lobby_connected"] is True
    assert len(poker.answers) == 2
    [line] = [r.getMessage() for r in caplog.records if r.name == "chipzen_mcp.bridge"]
    assert "match m2: not taken, because match m1" in line


async def test_the_same_match_is_taken_when_it_is_offered_again_later() -> None:
    first, second = ChessMatch("m1", 0), ChessMatch("m2", 0)
    script = [first.matched(), second.matched(), first.over, 0.2, second.matched()]
    _, seen = await _play([first, second], script, last="m2")
    assert second.connects == 1
    assert len(second.answers) == len(CHESS_MOVES[0::2])
    assert seen["m2"]["finished"]


async def test_a_match_that_ends_without_a_result_does_not_block_the_next() -> None:
    lost, after = _TakenOver("m1"), ChessMatch("m2", 0)
    script = [lost.matched(), lost.over, 0.2, after.matched()]
    _, seen = await _play([lost, after], script, last="m2")
    assert (lost.connects, after.connects) == (1, 1)
    assert not seen["m1"]["finished"]


async def test_the_tool_passes_the_game_and_the_running_match() -> None:
    registry = TurnRegistry()
    registry.take_step_match("m1", "chess")
    server = build_server(registry, None, CONFIG)
    content: Any = await server.call_tool("challenge_house_bot", {"game_type": "chess"})
    block = (content[0] if isinstance(content, tuple) else content)[0]
    assert json.loads(block.text)["error"] == "match_running"
