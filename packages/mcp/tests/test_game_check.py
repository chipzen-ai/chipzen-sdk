"""The platform's check of the bot at a game: asked for and answered by this server."""

from __future__ import annotations

import asyncio
import json
import threading
import time
import urllib.request
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from mcp import types
from mcp.shared.memory import create_connected_server_and_client_session
from poker_session import Agent  # also puts the SDK's tests on the path

from chipzen_mcp import game_check, server
from chipzen_mcp.bridge import ExternalSession, TurnRegistry
from chipzen_mcp.config import McpConfig
from chipzen_mcp.game_check import CHECK_SEAT, CHECK_TIMEOUT_S, GameCheck, is_check_match
from chipzen_mcp.housebot import HttpResult
from chipzen_mcp.server import (
    answer_remote_challenge_impl,
    build_server,
    challenge_remote_impl,
    check_my_bot_impl,
    join_rated_queue_impl,
    leave_rated_queue_impl,
)

# isort: split
from fake_remote_platform import TOKEN, FakeRemotePlatform, Match

FOG_FIXTURE = Path(__file__).resolve().parents[2] / "python/src/chipzen/fixtures/fogofwar/move.json"
CONFIG = McpConfig(token=TOKEN, bot_id="b1", supported_games=("poker", "chess", "fogofwar"))
UNVERIFIED = HttpResult(
    409, {"error_code": "BOT_GAME_NOT_VERIFIED", "message": "b1 is not verified."}
)
QUEUED = HttpResult(200, {"status": "queued"})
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


def test_a_challenge_never_runs_a_check(session: ExternalSession) -> None:
    http = _Http(remote=[UNVERIFIED], join=[UNVERIFIED, QUEUED], verify=[VERIFIED])
    reply = _challenge(session, http)
    assert http.sent == ["remote"]
    assert (reply["error"], reply["detail"]) == ("bot_not_verified", "b1 is not verified.")
    assert "Call check_my_bot for chess" in reply["note"]
    join(session, http)
    http.sent.clear()
    assert "other bot that has not passed" in _challenge(session, http)["note"]
    assert http.sent == ["remote"]


@pytest.mark.parametrize("open_still", [True, False, None])
def test_an_accept_checks_ours_only_while_the_challenge_is_open(
    session: ExternalSession, open_still: bool | None
) -> None:
    accepted = HttpResult(200, {"status": "accepted", "match_id": "m1"})
    http = _Http(accept=[UNVERIFIED, accepted], verify=[VERIFIED])
    entry = {"challenge_id": "c1", "status": "pending", "game_type": "chess"}
    http.inbound = [entry]

    def request(*args: Any) -> HttpResult:
        reply = http(*args)
        if http.sent[-1].startswith("GET") and "accept" in http.sent and open_still is None:
            return HttpResult(503, {})  # nobody can say whose bot it is
        if http.sent[-1] == "accept" and open_still is False:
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
        for game in ("chess", "fogofwar"):
            second = check.run(CONFIG, game, lost, wait_s=0)
            assert second is not None and second["error"] == "check_running"
            assert second["game_type"] == "chess"
        return HttpResult(504, {"error_code": "EXTAPI_VERIFY_NO_CLIENT"})

    check.run(CONFIG, "chess", lost)
    assert seen == [True, False]
    assert check.may_be_running("chess")  # no verdict: its match can still come
    now[0] = CHECK_TIMEOUT_S
    assert not check.may_be_running("chess")
    for verdict in (VERIFIED, FAILED):
        check.run(CONFIG, "chess", lambda *_a, answer=verdict: answer, again=True)
        assert not check.may_be_running("chess")  # it is over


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
        #: Sent before anything else.
        self.first: dict[str, Any] | None = None

    async def play(self, seat: Any) -> None:
        if self.first is not None:
            await seat.send(self.first)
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
        assert session._registry._hidden == {}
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


async def _agent_plays(agent: Agent, match_id: str) -> None:
    [turn] = await agent.peek("wait_for_turn", timeout_ms=10_000)
    assert turn["match_id"] == match_id
    move = turn["state"]["legal_moves"][0]
    await agent.peek("act", match_id=match_id, request_id=turn["request_id"], action=move)
    await agent.finished(match_id)


@pytest.mark.parametrize("odd", ["reconnected first", "rated"])
async def test_only_an_unrated_match_that_begins_as_the_check_is_the_check(odd: str) -> None:
    match = _Fog("m-real", check=odd == "rated")
    if odd != "rated":
        match.first = {"type": "reconnected", "match_id": "m-real", "seat": 0}
    go = asyncio.Event()
    push = match.matched(rated=odd == "rated")
    async with _online([match], [go, push]) as (_platform, agent, session):
        loop, done = asyncio.get_running_loop(), threading.Event()

        def during() -> None:
            loop.call_soon_threadsafe(go.set)
            assert done.wait(20)

        checking = asyncio.create_task(_run_check(session, during))
        try:
            await _agent_plays(agent, "m-real")
        finally:
            done.set()
            await checking


class _Dropped(_Fog):
    """The check's connection breaks before the bot has answered."""

    dropped = threading.Event()

    async def play(self, seat: Any) -> None:
        if self.connects == 1:
            await seat.send(self.start)
        self.dropped.set()
        await seat.ws.close(1011)


async def test_a_connection_that_breaks_is_not_the_programs_fault() -> None:
    match = _Dropped("m-check", check=True)
    go = asyncio.Event()
    async with _online([match], [go, match.matched()]) as (_platform, agent, session):
        loop = asyncio.get_running_loop()
        shown: list[Any] = []
        verifies: list[str] = []

        def request(_method: str, url: str, *_args: Any) -> HttpResult:
            verifies.append(url)
            loop.call_soon_threadsafe(go.set)
            assert match.dropped.wait(10)
            time.sleep(0.2)  # the SDK is trying to reconnect
            shown.extend(session._registry.list_matches())
            shown.append(session._registry.status()["active_matches"])
            detail = {"error": "step 3: handler exception: received 1011", "log_tail": "x"}
            return HttpResult(200, {"status": "failed", "detail": detail})

        def run() -> Any:
            return session.game_check.run(CONFIG, "fogofwar", request)

        first = await asyncio.to_thread(run)
        assert first["error"] == "check_connection_lost"
        assert "Your program is not at fault. Try once more." in first["note"]
        assert "update" not in first["note"]
        assert shown == [0]
        assert await agent.peek("list_matches") == []
        # One more try, and no third one.
        match.dropped.clear()
        go.clear()
        session.game_check.connection_lost("m-check")
        second = await asyncio.to_thread(_drop_again, session, request)
        assert second["error"] == "check_connection_lost"
        assert "second time in a row" in second["note"]
        assert "second time in a row" in (await asyncio.to_thread(run))["note"]
        assert len(verifies) == 2


def _drop_again(session: ExternalSession, request: Any) -> Any:
    def dropped(*args: Any) -> HttpResult:
        session.game_check.expect("m-2")
        session.game_check.connection_lost("m-2")
        _Dropped.dropped.set()
        return request(*args)

    return session.game_check.run(CONFIG, "fogofwar", dropped)


def test_a_broken_check_that_this_side_did_not_see_break_is_a_failure(
    session: ExternalSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(game_check, "LOST_CONNECTION_GRACE_S", 0.01)
    detail = {"error": "step 3: handler exception: bad json"}
    failed = HttpResult(200, {"status": "failed", "detail": detail})
    http = _Http(join=[UNVERIFIED], verify=[failed])
    assert join(session, http)["error"] == "check_failed"


# ---------------------------------------------------------------------------
# Nothing happens behind the agent's back
# ---------------------------------------------------------------------------


class _Slow(_Http):
    """The check has no answer until ``finish``."""

    def __init__(self, **answers: list[HttpResult]) -> None:
        super().__init__(**{"join": [UNVERIFIED, QUEUED], "verify": [VERIFIED], **answers})
        self.checking = threading.Event()
        self.finish = threading.Event()

    def __call__(self, method: str, url: str, headers: Any, body: Any) -> HttpResult:
        reply = super().__call__(method, url, headers, body)
        if url.endswith("/verify"):
            self.checking.set()
            assert self.finish.wait(10)
        return reply


def _check_is_over(session: ExternalSession) -> None:
    run = session.game_check._run
    assert run is not None and run.done.wait(5)


@pytest.mark.parametrize("why", ["leave", "leave all", "cancel", "stop"])
@pytest.mark.parametrize("tool", ["join", "accept"])
def test_a_call_that_was_given_up_does_nothing_after_the_check(
    session: ExternalSession, why: str, tool: str
) -> None:
    http = _Slow(accept=[UNVERIFIED, HttpResult(200, {"status": "accepted"})])
    http.answers["leave"] = [HttpResult(200, {"status": "not_queued"})]
    http.inbound = [{"challenge_id": "c1", "status": "pending", "game_type": "chess"}]
    call, replies = server.ToolCall(), []

    def work() -> None:
        if tool == "join":
            more: dict[str, Any] = {"game_type": "chess", "call": call, "request": http}
            replies.append(join_rated_queue_impl(CONFIG, session, **more))
        else:
            replies.append(
                answer_remote_challenge_impl(
                    CONFIG, session, "c1", action="accept", call=call, request=http
                )
            )

    thread = threading.Thread(target=work)
    thread.start()
    assert http.checking.wait(5)
    if why.startswith("leave"):
        game = "chess" if why == "leave" else None
        left = leave_rated_queue_impl(CONFIG, session, game_type=game, request=http)
        assert left["status"] == "not_queued"
    elif why == "cancel":
        call.cancel()
    else:
        session.stop()
    thread.join(5)  # it does not wait for the check
    assert not thread.is_alive()
    http.finish.set()
    _check_is_over(session)
    assert http.sent.count(tool) == 1
    assert replies[0]["error"] == "given_up"
    assert "nothing will be" in replies[0]["note"]


def test_a_leave_at_the_last_moment_still_counts(session: ExternalSession) -> None:
    http = _Http(join=[UNVERIFIED, QUEUED], verify=[VERIFIED], leave=[QUEUED])
    left = session.rated_waits.leaves("chess")
    session.rated_waits.leave("chess", http)
    http.sent.clear()
    joined = session.rated_waits.join("chess", 5, http, unless_left_since=left)
    assert joined is None and http.sent == []


async def test_a_cancelled_tool_call_does_not_join_later(monkeypatch: pytest.MonkeyPatch) -> None:
    http = _Slow()
    monkeypatch.setattr(
        "chipzen_mcp.matchmaking._urllib_request", lambda *args, timeout_s=0: http(*args)
    )
    session = ExternalSession(CONFIG, TurnRegistry())
    mcp = build_server(TurnRegistry(), session, CONFIG)
    async with create_connected_server_and_client_session(mcp._mcp_server) as client:
        calling = asyncio.create_task(client.call_tool("join_rated_queue", {"game_type": "chess"}))
        assert await asyncio.to_thread(http.checking.wait, 5)
        params = types.CancelledNotificationParams(requestId=client._request_id - 1)
        note = types.CancelledNotification(method="notifications/cancelled", params=params)
        await client.send_notification(types.ClientNotification(note))
        with pytest.raises(Exception, match="cancelled"):
            await calling
        http.finish.set()
        await asyncio.to_thread(_check_is_over, session)
        await asyncio.sleep(0.2)
    assert http.sent == ["join", "verify"]


def test_a_slow_check_goes_on_and_the_next_call_joins(
    session: ExternalSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(server, "CHECK_WAIT_S", 0.2)
    http = _Slow()
    reply = join(session, http)
    assert reply["error"] == "check_running"
    assert "will not do so when the check ends" in reply["note"]
    assert "call again" in reply["note"]
    http.finish.set()
    _check_is_over(session)
    time.sleep(0.1)
    assert http.sent == ["join", "verify"]
    assert join(session, http)["status"] == "queued"


def test_a_failure_that_came_too_late_is_told_to_the_next_call(
    session: ExternalSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(server, "CHECK_WAIT_S", 0.0)
    no_client = HttpResult(504, {"error_code": "EXTAPI_VERIFY_NO_CLIENT", "message": "None."})
    http = _Slow(join=[UNVERIFIED], verify=[no_client])
    assert join(session, http)["error"] == "check_running"
    http.finish.set()
    _check_is_over(session)
    assert join(session, http)["error"] == "check_not_finished"
    assert http.sent.count("verify") == 1
    assert join(session, http)["error"] in ("check_running", "check_not_finished")
    assert http.sent.count("verify") == 2


@pytest.mark.parametrize("tool", ["join", "accept"])
def test_every_call_answers_before_the_client_gives_up(
    session: ExternalSession, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    """Every request takes as long as it may: the time is counted, not spent."""
    now = [0.0]
    monkeypatch.setattr(server.time, "monotonic", lambda: now[0])
    http = _Http(join=[UNVERIFIED], accept=[UNVERIFIED], verify=[VERIFIED])
    http.inbound = [{"challenge_id": "c1", "status": "pending", "game_type": "chess"}]
    waits: list[float] = []

    def slow(*args: Any, timeout_s: float = 0) -> HttpResult:
        now[0] += timeout_s
        return http(*args)

    def check(*_args: Any, wait_s: float, **_more: Any) -> None:
        waits.append(wait_s)
        now[0] += wait_s

    monkeypatch.setattr("chipzen_mcp.matchmaking._urllib_request", slow)
    monkeypatch.setattr(session.game_check, "run", check)
    if tool == "join":
        join_rated_queue_impl(CONFIG, session, game_type="chess")
    else:
        answer_remote_challenge_impl(CONFIG, session, "c1", action="accept")
    assert waits and http.sent.count(tool) == 2
    assert now[0] <= server.TOOL_TIME_S < 60


def test_the_check_gets_the_time_it_needs(
    session: ExternalSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    limits: list[float] = []

    def urlopen(_request: Any, *, timeout: float) -> Any:
        limits.append(timeout)
        raise TimeoutError

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    failure = session.game_check.run(CONFIG, "chess")
    assert failure is not None and failure["error"] == "network"
    assert limits == [CHECK_TIMEOUT_S]


def test_a_match_that_started_during_the_check_is_the_only_one(session: ExternalSession) -> None:
    http, registry = _Http(join=[UNVERIFIED, QUEUED], verify=[VERIFIED]), TurnRegistry()

    def request(*args: Any) -> HttpResult:
        if args[1].endswith("/verify"):
            registry.take_step_match("m1", "fogofwar")
        return http(*args)

    reply = join_rated_queue_impl(
        CONFIG, session, game_type="chess", registry=registry, request=request
    )
    assert reply["error"] == "match_running"
    assert http.sent == ["join", "verify"]


def test_a_failed_check_is_kept_and_runs_again_only_when_asked(session: ExternalSession) -> None:
    now = [0.0]
    session.game_check = GameCheck(lambda: now[0])
    http = _Http(join=[UNVERIFIED], verify=[FAILED])
    assert join(session, http)["error"] == "check_failed"
    kept = join(session, http)
    assert kept["error"] == "check_failed" and "check_my_bot runs one now" in kept["note"]
    assert http.sent.count("verify") == 1
    assert check(session, http)["error"] == "check_failed"
    assert http.sent.count("verify") == 2
    now[0] = game_check.VERDICT_KEPT_S
    join(session, http)
    assert http.sent.count("verify") == 3


# ---------------------------------------------------------------------------
# check_my_bot
# ---------------------------------------------------------------------------


def check(session: ExternalSession | None, http: Any, game: str = "chess") -> dict[str, Any]:
    return check_my_bot_impl(CONFIG, session, game, request=http)


def test_check_my_bot_asks_every_time_and_joins_nothing(session: ExternalSession) -> None:
    http = _Http(verify=[VERIFIED])
    for _ in range(2):
        reply = check(session, http)
        assert (reply["status"], reply["game_type"]) == ("passed", "chess")
        assert "says nothing about how you play" in reply["note"]
    assert http.sent == ["verify", "verify"]
    assert session.rated_waits._waits == {}


def test_a_pass_clears_a_remembered_failure(session: ExternalSession) -> None:
    http = _Http(join=[UNVERIFIED, UNVERIFIED, QUEUED], verify=[FAILED, VERIFIED])
    assert join(session, http)["error"] == "check_failed"
    assert check(session, http)["status"] == "passed"
    http.answers["join"] = [UNVERIFIED]
    assert join(session, http)["error"] == "bot_not_verified"  # not the old failure
    assert http.sent.count("verify") == 2


def test_check_my_bot_has_the_answers_of_the_check(
    session: ExternalSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(server, "CHECK_ONLY_WAIT_S", 0.1)
    assert "illegal move" in check(session, _Http(verify=[FAILED]))["detail"]
    http = _Slow(verify=[FAILED])
    assert check(session, http)["error"] == "check_running"
    assert check(session, http)["error"] == "check_running"  # the same one
    http.finish.set()
    _check_is_over(session)
    assert check(session, http)["error"] == "check_failed"  # its outcome
    assert http.sent == ["verify"]
    check(session, http)
    assert http.sent == ["verify", "verify"]


@pytest.mark.parametrize("before", [VERIFIED, FAILED])
def test_a_check_that_lost_its_connection_clears_the_earlier_verdict(
    session: ExternalSession, before: HttpResult
) -> None:
    """The platform has stored the lost check as a failed one."""
    detail = {"error": "step 3: handler exception: received 1011"}
    lost = HttpResult(200, {"status": "failed", "detail": detail})

    class Lost(_Http):
        def __call__(self, method: str, url: str, headers: Any, body: Any) -> HttpResult:
            reply = super().__call__(method, url, headers, body)
            if reply is lost:
                session.game_check.expect("m-check")
                session.game_check.connection_lost("m-check")
            return reply

    http = Lost(join=[UNVERIFIED, QUEUED], remote=[UNVERIFIED], verify=[before, lost, VERIFIED])
    check(session, http)
    assert check(session, http)["error"] == "check_connection_lost"
    assert "Call check_my_bot for chess" in _challenge(session, http)["note"]
    assert join(session, http)["status"] == "queued"
    assert http.sent.count("verify") == 3


LOST = HttpResult(504, {"error_code": "EXTAPI_VERIFY_CONNECTION_LOST", "message": "Lost."})


def test_the_platforms_own_code_for_a_lost_connection(session: ExternalSession) -> None:
    http = _Http(join=[UNVERIFIED], verify=[LOST])
    first = join(session, http)
    assert (first["error"], first["detail"]) == ("check_connection_lost", "Lost.")
    assert "Try once more" in first["note"]
    # One more try, and no third one: each costs one of the platform's few checks an hour.
    for _ in range(2):
        again = join(session, http)
        assert again["error"] == "check_connection_lost" and "second time" in again["note"]
    assert http.sent.count("verify") == 2


def test_a_passed_check_ends_a_row_of_lost_connections(session: ExternalSession) -> None:
    http = _Http(verify=[LOST, VERIFIED, LOST])
    assert check(session, http)["error"] == "check_connection_lost"
    assert check(session, http)["status"] == "passed"
    assert "Try once more" in check(session, http)["note"]


def test_the_outcome_of_one_game_is_not_told_for_another(session: ExternalSession) -> None:
    http = _Slow(verify=[FAILED, VERIFIED])
    session.game_check.run(CONFIG, "chess", http, wait_s=0)
    http.finish.set()
    _check_is_over(session)
    assert check(session, http, "fogofwar")["status"] == "passed"


def test_an_old_outcome_that_nobody_fetched_is_not_told(session: ExternalSession) -> None:
    now = [0.0]
    session.game_check = GameCheck(lambda: now[0])
    http = _Slow(verify=[FAILED, VERIFIED])
    session.game_check.run(CONFIG, "chess", http, wait_s=0)
    http.finish.set()
    _check_is_over(session)
    now[0] = game_check.OUTCOME_KEPT_S
    assert check(session, http)["status"] == "passed"


@pytest.mark.parametrize("tool", ["check", "join"])
def test_the_platforms_hourly_limit_is_respected(session: ExternalSession, tool: str) -> None:
    now = [0.0]
    session.game_check = GameCheck(lambda: now[0])
    body = {"error_code": "EXTAPI_VERIFY_RATE_LIMITED", "message": "Used up."}
    limited = HttpResult(429, {**body, "retry_after_s": 1800})
    http = _Http(join=[UNVERIFIED], verify=[limited, VERIFIED])
    call = check if tool == "check" else join
    assert (reply := check(session, http))["error"] == "check_limit"
    assert reply["retry_after_s"] == 1800
    now[0] = 600
    reply = call(session, http)
    assert (reply["error"], reply["retry_after_s"]) == ("check_limit", 1200)
    assert "in 1200 seconds" in reply["note"]
    assert http.sent.count("verify") == 1
    now[0] = 1800
    assert check(session, http)["status"] == "passed"


@pytest.mark.parametrize("game", ["poker", " Poker "])
def test_poker_needs_no_check(session: ExternalSession, game: str) -> None:
    http = _Http()
    reply = check(session, http, game)
    assert (reply["status"], http.sent) == ("not_needed", [])
    assert reply["note"].startswith("Poker needs no check")


def test_check_my_bot_refuses_what_it_cannot_do(session: ExternalSession) -> None:
    http = _Http()
    assert check(session, http, "go")["error"] == "game_not_supported"
    assert check(None, http)["error"] == "check_not_available"
    assert check_my_bot_impl(None, None, "chess")["error"] == "not_configured"
    assert http.sent == []


async def test_check_my_bot_is_listed_only_beyond_poker() -> None:
    poker = McpConfig(token=TOKEN, bot_id="b1")
    tools: dict[str, set[str]] = {}
    said: dict[str, str] = {}
    for name, config in {"none": None, "poker": poker, "chess": CONFIG}.items():
        mcp = build_server(TurnRegistry(), None, config)
        listed = {tool.name: tool for tool in await mcp.list_tools()}
        tools[name], said[name] = set(listed), mcp.instructions or ""
    assert tools["none"] == tools["poker"] == tools["chess"] - {"check_my_bot"}
    assert (len(tools["poker"]), len(tools["chess"])) == (16, 17)
    assert "check_my_bot" not in said["poker"] + said["none"]
    assert "check_my_bot" in said["chess"]
    hints = listed["check_my_bot"].annotations
    assert listed["check_my_bot"].title and hints is not None
    assert not hints.readOnlyHint and not hints.destructiveHint and hints.openWorldHint
    refused = {"status": "refused", "error_code": "BOT_GAME_NOT_VERIFIED"}
    note = server.rated_queue_status_impl(poker, request=lambda *_a: HttpResult(200, refused))[
        "note"
    ]
    assert "check_my_bot" not in note and "CHIPZEN_SUPPORTED_GAMES" in note


async def test_check_my_bot_through_the_server(monkeypatch: pytest.MonkeyPatch) -> None:
    http = _Http(verify=[VERIFIED])
    monkeypatch.setattr(
        "chipzen_mcp.matchmaking._urllib_request", lambda *args, timeout_s=0: http(*args)
    )
    session = ExternalSession(CONFIG, TurnRegistry())
    agent = Agent(build_server(TurnRegistry(), session, CONFIG))
    [reply] = await agent.peek("check_my_bot", game_type="chess")
    assert reply["status"] == "passed"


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
