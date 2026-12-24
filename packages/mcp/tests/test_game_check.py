"""The platform's check of the bot at a game: asked for and answered by this server."""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from poker_session import Agent  # also puts the SDK's tests on the path

from chipzen_mcp.bridge import ExternalSession, TurnRegistry
from chipzen_mcp.config import McpConfig
from chipzen_mcp.game_check import CHECK_SEAT, CHECK_TIMEOUT_S, GameCheck, is_check_match
from chipzen_mcp.housebot import HttpResult
from chipzen_mcp.server import (
    answer_remote_challenge_impl,
    build_server,
    challenge_remote_impl,
    join_rated_queue_impl,
)

# isort: split
from fake_remote_platform import TOKEN, FakeRemotePlatform, Match

FOG_FIXTURE = Path(__file__).resolve().parents[2] / "python/src/chipzen/fixtures/fogofwar/move.json"
CONFIG = McpConfig(token=TOKEN, bot_id="b1", supported_games=("poker", "chess", "fogofwar"))
UNVERIFIED = HttpResult(
    409, {"error_code": "BOT_GAME_NOT_VERIFIED", "message": "b1 is not verified."}
)
VERIFIED = HttpResult(200, {"status": "verified", "detail": None})
FAILED = HttpResult(200, {"status": "failed", "detail": "It sent an illegal move."})


class _Http:
    """Canned answers by the end of the path, used up in order; the last one stays."""

    def __init__(self, **answers: list[HttpResult]) -> None:
        self.answers = answers
        self.sent: list[str] = []
        self.inbound: list[dict[str, Any]] = []

    def __call__(self, method: str, url: str, _headers: Any, _body: Any) -> HttpResult:
        end = url.rsplit("/", 1)[1]
        self.sent.append(end if method == "POST" else f"GET {end}")
        if method == "GET":
            return HttpResult(200, {"inbound": self.inbound, "outbound": []})
        answers = self.answers[end]
        return answers.pop(0) if len(answers) > 1 else answers[0]


@pytest.fixture
def session() -> ExternalSession:
    return ExternalSession(CONFIG, TurnRegistry())


def join(session: ExternalSession | None, http: _Http, config: McpConfig = CONFIG) -> Any:
    return join_rated_queue_impl(config, session, game_type="chess", wait_minutes=0, request=http)


# ---------------------------------------------------------------------------
# Ask, and try once more
# ---------------------------------------------------------------------------


def test_an_unverified_bot_is_checked_and_joins_in_one_call(session: ExternalSession) -> None:
    http = _Http(join=[UNVERIFIED, HttpResult(200, {"status": "queued"})], verify=[VERIFIED])
    reply = join(session, http)
    assert http.sent == ["join", "verify", "join"]
    assert (reply["status"], reply["game_check"]) == ("queued", "passed")
    assert "says nothing about how you play" in reply["note"]
    assert "wait_for_turn" in reply["note"]


def test_a_failed_check_is_told_with_the_reason_and_not_repeated(session: ExternalSession) -> None:
    http = _Http(join=[UNVERIFIED], verify=[FAILED])
    reply = join(session, http)
    assert http.sent == ["join", "verify"]
    assert (reply["status"], reply["error"]) == ("error", "check_failed")
    assert "It sent an illegal move." in json.dumps(reply)


@pytest.mark.parametrize(
    ("status", "code", "error"),
    [
        (504, "EXTAPI_VERIFY_NO_CLIENT", "check_not_finished"),
        (502, "EXTAPI_DISPATCH_FAILED", "check_not_finished"),
        (429, "EXTAPI_VERIFY_RATE_LIMITED", "check_limit"),
        (422, "EXTAPI_GAME_NOT_DECLARED", "bot_does_not_play_game"),
        (404, "EXTAPI_BOT_NOT_FOUND", "unauthorized"),
        (409, "EXT_BOT_OFFLINE", "bot_offline"),
    ],
)
def test_a_check_that_gave_no_verdict(
    session: ExternalSession, status: int, code: str, error: str
) -> None:
    body = {"error_code": code, "message": "The reason."}
    http = _Http(join=[UNVERIFIED], verify=[HttpResult(status, body)])
    reply = join(session, http)
    assert http.sent == ["join", "verify"]
    assert reply["error"] == error
    assert "The reason." in json.dumps(reply)
    # Its match could still come, and must not reach the agent then.
    assert session.game_check.may_be_running("chess")


def test_a_check_whose_answer_never_came(session: ExternalSession) -> None:
    http = _Http(join=[UNVERIFIED])

    def broken(method: str, url: str, headers: Any, body: Any) -> HttpResult:
        if url.endswith("/verify"):
            raise TimeoutError("timed out")
        return http(method, url, headers, body)

    reply = join_rated_queue_impl(CONFIG, session, game_type="chess", request=broken)
    assert reply["status"] == "error"
    assert http.sent == ["join"]


def test_still_unverified_after_a_pass_is_not_tried_again(session: ExternalSession) -> None:
    http = _Http(join=[UNVERIFIED], verify=[VERIFIED])
    reply = join(session, http)
    assert http.sent == ["join", "verify", "join"]
    assert reply["error"] == "bot_not_verified"
    assert "Don't repeat the call" in reply["note"]


def test_no_check_without_a_session_or_a_bot_id() -> None:
    http = _Http(join=[UNVERIFIED])
    assert join(None, http)["error"] == "bot_not_verified"
    no_id = McpConfig(token=TOKEN, bot_id="", supported_games=("poker", "chess"))
    assert "CHIPZEN_BOT_ID" in join(ExternalSession(no_id, TurnRegistry()), http, no_id)["note"]
    assert http.sent == ["join", "join"]


def test_only_an_unverified_bot_is_checked(session: ExternalSession) -> None:
    http = _Http(join=[HttpResult(409, {"error_code": "BOT_PAUSED", "message": "Paused."})])
    assert join(session, http)["error"] == "bot_paused"
    assert http.sent == ["join"]


def _challenge(session: ExternalSession, http: _Http) -> dict[str, Any]:
    return challenge_remote_impl(CONFIG, session, "b2", game_type="chess", request=http)


def test_a_challenge_checks_ours_at_most_once(session: ExternalSession) -> None:
    http = _Http(remote=[UNVERIFIED], verify=[VERIFIED])
    reply = _challenge(session, http)
    assert http.sent == ["remote", "verify", "remote"]
    assert "other bot that has not passed" in reply["note"]
    http.sent.clear()
    assert "other bot that has not passed" in _challenge(session, http)["note"]
    assert http.sent == ["remote"]


def test_a_challenge_keeps_its_refusal_when_our_check_fails(session: ExternalSession) -> None:
    http = _Http(remote=[UNVERIFIED], verify=[FAILED])
    reply = _challenge(session, http)
    assert http.sent == ["remote", "verify"]
    assert (reply["error"], reply["game_check"]) == ("bot_not_verified", "check_failed")
    assert "b1 is not verified." in reply["detail"]


@pytest.mark.parametrize("open_still", [True, False])
def test_an_accept_checks_ours_only_while_the_challenge_is_open(
    session: ExternalSession, open_still: bool
) -> None:
    accepted = HttpResult(200, {"status": "accepted", "match_id": "m1"})
    http = _Http(accept=[UNVERIFIED, accepted], verify=[VERIFIED])
    entry = {"challenge_id": "c1", "status": "pending", "game_type": "chess"}
    http.inbound = [entry]

    def request(*args: Any) -> HttpResult:
        reply = http(*args)
        if http.sent[-1] == "accept" and not open_still:
            http.inbound = []
        return reply

    reply = answer_remote_challenge_impl(CONFIG, session, "c1", action="accept", request=request)
    if open_still:
        assert (reply["status"], reply["game_check"]) == ("accepted", "passed")
        assert http.sent.count("accept") == 2
    else:
        assert reply["error"] == "bot_not_verified"
        assert "verify" not in http.sent and http.sent.count("accept") == 1


# ---------------------------------------------------------------------------
# Which match is the check
# ---------------------------------------------------------------------------


def _seats(participant: Any, is_self: Any = True) -> dict[str, Any]:
    return {"seats": [{"participant_id": participant, "is_self": is_self}, {"is_self": False}]}


def test_only_our_own_seat_marks_the_check() -> None:
    assert is_check_match(_seats(CHECK_SEAT))
    assert not is_check_match(_seats(CHECK_SEAT, is_self=False))
    assert not is_check_match(_seats("p-1"))
    for odd in ({}, {"seats": None}, {"seats": [None, "x"]}):
        assert not is_check_match(odd)


def test_a_check_is_expected_only_for_its_game_and_time() -> None:
    now = [0.0]
    check = GameCheck(lambda: now[0])
    seen: list[bool] = []

    def lost(*_args: Any) -> HttpResult:
        seen.extend((check.may_be_running("chess"), check.may_be_running("fogofwar")))
        second = check.run(CONFIG, "chess", lost)
        assert second is not None and second["error"] == "check_running"
        return HttpResult(504, {"error_code": "EXTAPI_VERIFY_NO_CLIENT"})

    check.run(CONFIG, "chess", lost)
    assert seen == [True, False]
    now[0] = CHECK_TIMEOUT_S
    assert not check.may_be_running("chess")


class _Fog(Match):
    """One Fog of War request; ``check`` seats the bot as the platform's check does."""

    game_type = "fogofwar"

    def __init__(self, match_id: str, *, check: bool) -> None:
        super().__init__(match_id)
        fixture = json.loads(FOG_FIXTURE.read_text(encoding="utf-8"))
        self.request = {**fixture["pairs"][0]["request"], "type": "turn_request"}
        ours = {"seat": 0, "participant_id": CHECK_SEAT if check else "p-1", "is_self": True}
        other = {"seat": 1, "participant_id": "p-2", "is_self": False}
        self.start = {**fixture["match_start"], "seats": [ours, other]}
        game = {"game_type": "fogofwar", "variant": "fogofwar", "state_shape": "fogofwar"}
        self.matched_extra = {"game_type": "fogofwar", "game": game}
        self.hello_extra = {"game": game}
        self.answered = threading.Event()

    async def play(self, seat: Any) -> None:
        await seat.send(self.start)
        await seat.ask(self.request)
        self.answered.set()
        await seat.send({"type": "match_end", "reason": "complete", "results": [{"seat": 0}]})


@asynccontextmanager
async def _online(
    matches: list[Match], script: list[Any]
) -> AsyncIterator[tuple[FakeRemotePlatform, Agent, ExternalSession]]:
    async with FakeRemotePlatform(matches, [script]) as platform:
        config = McpConfig(
            token=TOKEN,
            bot_id="b1",
            lobby_url=platform.lobby_url,
            supported_games=("poker", "fogofwar"),
        )
        registry = TurnRegistry()
        session = ExternalSession(config, registry)
        session.start()
        try:
            yield platform, Agent(build_server(registry, session, config)), session
        finally:
            assert await asyncio.to_thread(session.stop)


async def _run_check(session: ExternalSession, during: Callable[[], None]) -> Any:
    def request(*_args: Any) -> HttpResult:
        during()
        return VERIFIED

    return await asyncio.to_thread(session.game_check.run, CONFIG, "fogofwar", request)


async def test_the_check_is_answered_here_and_the_agent_never_sees_it() -> None:
    match = _Fog("m-check", check=True)
    go = asyncio.Event()
    async with _online([match], [go, match.matched()]) as (platform, agent, session):
        loop = asyncio.get_running_loop()

        def during() -> None:
            loop.call_soon_threadsafe(go.set)
            assert match.answered.wait(10)
            assert session._registry.list_matches() == []

        assert await _run_check(session, during) is None
        [turn] = await agent.peek("wait_for_turn", timeout_ms=200)
        assert turn["status"] == "idle"
        await asyncio.wait_for(match.over.wait(), 10)
        await asyncio.sleep(0.1)
        assert await agent.peek("list_matches") == []
        assert session.game_check.passed("fogofwar")
    assert platform.problems == []
    legal = match.request["state"]["legal_moves"]
    assert [a["params"]["move"] for a in match.answers] == [legal[0]]


@pytest.mark.parametrize("rated", [True, False])
async def test_a_real_match_during_a_check_is_the_agents(rated: bool) -> None:
    match = _Fog("m-real", check=False)
    go = asyncio.Event()
    async with _online([match], [go, match.matched(rated=rated)]) as (platform, agent, session):
        loop = asyncio.get_running_loop()
        done = threading.Event()

        def during() -> None:
            loop.call_soon_threadsafe(go.set)
            assert done.wait(20)

        checking = asyncio.create_task(_run_check(session, during))
        [turn] = await agent.peek("wait_for_turn", timeout_ms=10_000)
        assert turn["match_id"] == "m-real"
        move = turn["state"]["legal_moves"][-1]
        ids = {"match_id": "m-real", "request_id": turn["request_id"]}
        [reply] = await agent.peek("act", **ids, action=move)
        assert reply["accepted"]
        await agent.finished("m-real")
        done.set()
        await checking
    assert platform.problems == []
    assert [a["params"]["move"] for a in match.answers] == [move]


async def test_a_check_seat_that_nobody_asked_for_is_not_answered_here() -> None:
    match = _Fog("m-odd", check=True)
    async with _online([match], [match.matched()]) as (_platform, agent, _session):
        [turn] = await agent.peek("wait_for_turn", timeout_ms=10_000)
        assert turn["match_id"] == "m-odd"
        await agent.peek(
            "act",
            match_id="m-odd",
            request_id=turn["request_id"],
            action=turn["state"]["legal_moves"][0],
        )
        await agent.finished("m-odd")
