"""Waiting in the rated queue for longer than one entry lasts."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from poker_session import Agent  # also puts the SDK's tests on the path

from chipzen_mcp import rated_wait
from chipzen_mcp.bridge import ExternalSession, TurnRegistry
from chipzen_mcp.config import McpConfig
from chipzen_mcp.housebot import HttpResult
from chipzen_mcp.rated_wait import RatedWaits, wait_minutes_for
from chipzen_mcp.server import (
    build_server,
    join_rated_queue_impl,
    leave_rated_queue_impl,
    rated_queue_status_impl,
)

# isort: split
from fake_remote_platform import TOKEN, ChessMatch, FakeRemotePlatform

CONFIG = McpConfig(token=TOKEN, bot_id="b1", supported_games=("poker", "chess", "fogofwar"))


class _Queue:
    """The platform's queue, on a clock that the test moves."""

    def __init__(self) -> None:
        self.now = 0.0
        self.ttl = 60
        self.entries: dict[str, float] = {}
        self.sent: list[tuple[str, str, float]] = []
        #: Answers that replace the queue's own, by request, until used up.
        self.instead: dict[str, list[Any]] = {}
        self.on_join: Callable[[], None] | None = None

    def count(self, what: str, game: str | None = None) -> int:
        return sum(w == what and game in (None, g) for w, g, _ in self.sent)

    def __call__(self, _method: str, url: str, _headers: Any, body: Any) -> HttpResult:
        what = url.rsplit("/", 1)[1]
        game = (body or {}).get("game_type", "poker")
        self.sent.append((what, game, self.now))
        if self.instead.get(what):
            answer = self.instead[what].pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
        if what == "join":
            if self.on_join is not None:
                self.on_join()
            self.entries[game] = self.now
            return HttpResult(
                200, {"status": "queued", "queue_ttl_seconds": self.ttl, "game_type": game}
            )
        if what == "leave":
            left = self.entries.pop(game, None) is not None
            return HttpResult(200, {"status": "left" if left else "not_queued"})
        if not self.entries:
            return HttpResult(200, {"status": "idle", "game_type": "poker"})
        game, since = next(iter(self.entries.items()))
        waiting = int(self.now - since)
        status = "queued"
        if waiting >= self.ttl:
            status = "timed_out"
            del self.entries[game]
        return HttpResult(200, {"status": status, "waiting_seconds": waiting, "game_type": game})


@pytest.fixture
def queue() -> _Queue:
    return _Queue()


@pytest.fixture
def session(queue: _Queue, monkeypatch: pytest.MonkeyPatch) -> Iterator[ExternalSession]:
    """A session whose waits run on the test's clock: a pause there passes at once."""
    session = ExternalSession(CONFIG, TurnRegistry())
    session.rated_waits = RatedWaits(CONFIG, lambda: queue.now)
    monkeypatch.setattr(rated_wait, "_Wait", _wait_on(queue))
    yield session
    session.rated_waits.close(5)


class _Event(threading.Event):
    """``wait`` hands over to the test: it returns when ``go`` lets this pause pass."""

    def __init__(self, queue: _Queue) -> None:
        super().__init__()
        self.queue = queue
        self.pauses: list[float] = []
        self.asleep = threading.Semaphore(0)
        self.awake = threading.Semaphore(0)

    def set(self) -> None:
        super().set()
        self.awake.release()

    def wait(self, timeout: float | None = None) -> bool:
        assert timeout is not None
        self.pauses.append(timeout)
        self.asleep.release()
        self.awake.acquire()
        return self.is_set()

    def go(self) -> float:
        """Let one pause pass; how long it was. Returns when the next one begins."""
        self.queue.now += (pause := self.pauses[-1])
        self.awake.release()
        assert self.asleep.acquire(timeout=5)
        return pause


def _wait_on(queue: _Queue) -> type:
    class Wait(rated_wait._Wait):
        def __init__(self, *args: Any) -> None:
            super().__init__(*args)
            self.over = _Event(queue)

    return Wait


def join(session: ExternalSession, queue: _Queue, **more: Any) -> dict[str, Any]:
    more = {"game_type": "chess", **more}
    return join_rated_queue_impl(CONFIG, session, request=queue, **more)


def status(session: ExternalSession, queue: _Queue, game: str | None = "chess") -> dict[str, Any]:
    return rated_queue_status_impl(CONFIG, session, game_type=game, request=queue)


def leave(session: ExternalSession, queue: _Queue, game: str | None = "chess") -> dict[str, Any]:
    return leave_rated_queue_impl(CONFIG, session, game_type=game, request=queue)


def _pausing(session: ExternalSession, game: str = "chess") -> _Event:
    """The wait's event, once its thread is in the first pause."""
    event = session.rated_waits._waits[game].over
    assert isinstance(event, _Event)
    assert event.asleep.acquire(timeout=5)
    return event


def _over(session: ExternalSession) -> None:
    """Return when no wait's thread runs any more."""
    for thread in list(session.rated_waits._threads):
        thread.join(5)
        assert not thread.is_alive()


def _last_pause(event: _Event) -> None:
    """Let the pause pass after which the wait ends."""
    event.queue.now += event.pauses[-1]
    event.awake.release()


# ---------------------------------------------------------------------------
# How long
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("game", "asked", "minutes"),
    [
        ("poker", None, 0),
        ("chess", None, 10),
        ("poker", 5, 5),
        ("chess", 0, 0),
        ("chess", -3, 0),
        ("chess", 600, 60),
    ],
)
def test_the_longest_wait(game: str, asked: int | None, minutes: int) -> None:
    assert wait_minutes_for(game, asked) == minutes


def test_poker_without_the_argument_is_the_one_request_of_today(
    session: ExternalSession, queue: _Queue
) -> None:
    reply = join(session, queue, game_type=None)
    del reply["warning"]  # nobody started this session
    assert reply == join_rated_queue_impl(CONFIG, None, request=queue)
    assert "wait_minutes" not in reply
    assert session.rated_waits._waits == {}
    assert "waited_seconds" not in status(session, queue, None)


# ---------------------------------------------------------------------------
# Renewal
# ---------------------------------------------------------------------------


def test_the_entry_is_renewed_before_it_ends(session: ExternalSession, queue: _Queue) -> None:
    reply = join(session, queue)
    assert (reply["status"], reply["wait_minutes"]) == ("queued", 10)
    event = _pausing(session)
    for _ in range(3):
        event.go()
    assert [at for what, _, at in queue.sent if what == "join"] == [0, 50, 100, 150]
    queue.now += 7
    told = status(session, queue)
    assert (told["status"], told["waited_seconds"], told["wait_minutes"]) == ("queued", 157, 10)
    assert "don't join again" in told["note"]


def test_at_the_end_of_the_longest_wait_the_bot_leaves(
    session: ExternalSession, queue: _Queue
) -> None:
    join(session, queue, wait_minutes=2)
    event = _pausing(session)
    event.go()
    event.go()
    _last_pause(event)
    _over(session)
    assert queue.now == 120
    assert queue.entries == {}
    told = status(session, queue)
    assert (told["status"], told["waited_seconds"], told["wait_minutes"]) == ("timed_out", 120, 2)
    assert "longest wait you asked for" in told["note"]
    assert status(session, queue)["status"] == "idle"  # told once
    assert queue.count("join") == 3


def test_joining_again_replaces_the_wait(session: ExternalSession, queue: _Queue) -> None:
    join(session, queue)
    first = _pausing(session)
    join(session, queue, wait_minutes=3)
    second = _pausing(session)
    assert first is not second and first.is_set()
    assert sum(t.is_alive() for t in session.rated_waits._threads) <= 2
    session.rated_waits._threads[0].join(5)
    assert not session.rated_waits._threads[0].is_alive()
    assert queue.count("leave") == 0  # the new wait's entry stays
    assert "chess" in queue.entries


def test_a_status_that_took_the_timeout_renews_the_entry(
    session: ExternalSession, queue: _Queue
) -> None:
    join(session, queue)
    _pausing(session)
    queue.now = 61
    told = status(session, queue)
    assert (told["status"], told["waited_seconds"]) == ("queued", 61)
    assert "chess" in queue.entries


def test_a_paired_bot_is_not_joined_again_at_once(session: ExternalSession, queue: _Queue) -> None:
    join(session, queue)
    event = _pausing(session)
    queue.entries.clear()  # paired: its match is being set up
    event.go()
    told = status(session, queue)
    assert told["status"] == "idle"
    assert "wait_for_turn" in told["note"]
    while queue.now < 155:
        event.go()
    assert queue.count("join") == 1
    event.go()
    assert queue.count("join") == 2  # no match came of it


# ---------------------------------------------------------------------------
# Refusals and errors
# ---------------------------------------------------------------------------


def test_failed_requests_end_the_wait_and_never_storm(
    session: ExternalSession, queue: _Queue
) -> None:
    join(session, queue)
    event = _pausing(session)
    queue.instead["status"] = [OSError("no route"), HttpResult(503, {}), OSError("no route")]
    event.go()
    pauses = [event.go()]
    _last_pause(event)
    _over(session)
    assert pauses == [rated_wait.RETRY_S]
    assert queue.count("status") == rated_wait.MAX_FAILURES
    told = status(session, queue)
    assert told["status"] == "error"
    assert "stopped waiting" in told["note"]


def test_no_room_waits_as_long_as_the_platform_says(
    session: ExternalSession, queue: _Queue
) -> None:
    join(session, queue)
    event = _pausing(session)
    body = {"error_code": "GAME_AT_CAPACITY", "message": "Full.", "retry_after_s": 120}
    queue.instead["join"] = [HttpResult(503, body)]
    event.go()
    assert event.pauses[-1] == 120
    event.go()
    assert queue.count("join") == 3
    assert "chess" in queue.entries


@pytest.mark.parametrize("where", ["join", "status"])
def test_a_refusal_ends_the_wait_and_is_told_once(
    session: ExternalSession, queue: _Queue, where: str
) -> None:
    join(session, queue)
    event = _pausing(session)
    body = {"error_code": "FREE_TIER_LIMIT_EXCEEDED", "message": "Used up."}
    if where == "status":
        body = {**body, "status": "refused", "game_type": "poker"}
        queue.entries.clear()
    queue.instead[where] = [HttpResult(200 if where == "status" else 429, body)]
    _last_pause(event)
    _over(session)
    told = status(session, queue)
    assert told["error"] == "free_tier_limit"
    assert told["detail"] == "Used up."
    assert queue.entries == {}
    assert status(session, queue)["status"] == "idle"


def test_a_refused_join_starts_no_wait(session: ExternalSession, queue: _Queue) -> None:
    queue.instead["join"] = [HttpResult(409, {"error_code": "BOT_PAUSED"})]
    assert join(session, queue)["error"] == "bot_paused"
    assert session.rated_waits._waits == {} and session.rated_waits._threads == []


# ---------------------------------------------------------------------------
# What stops it
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("game", ["chess", None])
def test_leaving_stops_the_wait(session: ExternalSession, queue: _Queue, game: str | None) -> None:
    join(session, queue)
    _pausing(session)
    assert leave(session, queue, game)["status"] == "left"
    _over(session)
    assert (queue.entries, queue.count("join"), queue.count("leave")) == ({}, 1, 1)


def test_leaving_poker_leaves_the_wait_for_chess(session: ExternalSession, queue: _Queue) -> None:
    join(session, queue)
    _pausing(session)
    leave(session, queue, "poker")
    assert "chess" in queue.entries and "chess" in session.rated_waits._waits


@pytest.mark.parametrize(
    ("waiting", "started", "rated", "stops"),
    [
        ("chess", "chess", True, True),
        ("chess", "fogofwar", False, True),
        ("chess", "poker", True, False),
        ("poker", "poker", True, True),
        ("poker", "poker", False, False),
        ("poker", "chess", True, False),
    ],
)
def test_which_match_stops_which_wait(
    session: ExternalSession, queue: _Queue, waiting: str, started: str, rated: bool, stops: bool
) -> None:
    join(session, queue, game_type=waiting, wait_minutes=5)
    event = _pausing(session, waiting)
    session.rated_waits.match_started(started, rated)
    assert event.is_set() is stops
    if stops:
        _over(session)
        assert queue.entries == {}


def test_a_match_that_starts_during_a_renewal_ends_the_wait(
    session: ExternalSession, queue: _Queue
) -> None:
    join(session, queue)
    event = _pausing(session)
    queue.on_join = lambda: session.rated_waits.match_started("chess", True)
    event.queue.now += event.pauses[-1]
    event.awake.release()
    _over(session)
    assert queue.entries == {}  # the renewed entry would bring a second match
    assert (queue.count("join"), queue.count("leave")) == (2, 1)


def test_a_match_that_starts_during_the_join_ends_the_wait(
    session: ExternalSession, queue: _Queue
) -> None:
    queue.on_join = lambda: session.rated_waits.match_started("chess", False)
    reply = join(session, queue)
    _over(session)
    assert "Call wait_for_turn now" in reply["note"]
    assert queue.entries == {} and session.rated_waits._waits == {}


def test_stopping_the_session_leaves_every_queue(session: ExternalSession, queue: _Queue) -> None:
    for game in ("chess", "poker"):
        join(session, queue, game_type=game, wait_minutes=5)
        _pausing(session, game)
    session.stop()
    assert queue.entries == {}
    _over(session)
    join(session, queue)
    assert session.rated_waits._waits == {}  # a stopped session keeps nobody waiting


async def test_the_match_of_the_queue_ends_the_wait_through_the_tools(
    queue: _Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("chipzen_mcp.matchmaking._urllib_request", queue)
    match = ChessMatch("m1", 0)
    go = asyncio.Event()
    async with FakeRemotePlatform([match], [[go, match.matched(rated=True)]]) as platform:
        config = McpConfig(
            token=TOKEN,
            bot_id="b1",
            lobby_url=platform.lobby_url,
            supported_games=("poker", "chess"),
        )
        registry = TurnRegistry()
        session = ExternalSession(config, registry)
        session.start()
        agent = Agent(build_server(registry, session, config))
        try:
            [reply] = await agent.peek("join_rated_queue", game_type="chess", wait_minutes=5)
            assert (reply["status"], reply["wait_minutes"]) == ("queued", 5)
            go.set()
            [turn] = await agent.peek("wait_for_turn", timeout_ms=10_000)
            assert turn["match_id"] == "m1"
            until = time.monotonic() + 5
            while session.rated_waits._waits and time.monotonic() < until:
                await asyncio.sleep(0.01)
            assert session.rated_waits._waits == {}
            assert queue.entries == {}
        finally:
            assert await asyncio.to_thread(session.stop)
