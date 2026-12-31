"""Waiting in the rated queue for longer than one entry lasts."""

from __future__ import annotations

import asyncio
import http.client
import io
import threading
import time
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from poker_session import Agent  # also puts the SDK's tests on the path

from chipzen_mcp import rated_wait, server
from chipzen_mcp.bridge import ExternalSession, TurnRegistry
from chipzen_mcp.config import McpConfig
from chipzen_mcp.housebot import HttpResult
from chipzen_mcp.rated_wait import RatedWaits, wait_minutes_for
from chipzen_mcp.server import (
    ToolCall,
    build_server,
    join_rated_queue_impl,
    leave_rated_queue_impl,
    rated_queue_status_impl,
)
from chipzen_mcp.stdio_guard import run_guarded_stdio

# isort: split
from fake_remote_platform import TOKEN, ChessMatch, FakeRemotePlatform

CONFIG = McpConfig(token=TOKEN, bot_id="b1", supported_games=("poker", "chess", "fogofwar"))


class _Queue:
    """The platform's queue, on a clock that the test moves."""

    def __init__(self) -> None:
        self.now = 0.0
        self.ttl = 60
        self.entries: dict[str, float] = {}
        #: The first join of each entry. Outside poker ``waiting_seconds`` counts from it.
        self.first: dict[str, float] = {}
        #: Whether a renewed entry keeps its place. Never at poker, and at no game on an
        #: older platform.
        self.keeps_place = True
        self.sent: list[tuple[str, str, float]] = []
        #: Answers that replace the queue's own, by request, until used up.
        self.instead: dict[str, list[Any]] = {}
        self.on_join: Callable[[], None] | None = None

    def count(self, what: str, game: str | None = None) -> int:
        return sum(w == what and game in (None, g) for w, g, _ in self.sent)

    def __call__(
        self, _method: str, url: str, _headers: Any, body: Any, *, timeout_s: float = 0
    ) -> HttpResult:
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
            if game == "poker" or not self.keeps_place or game not in self.entries:
                self.first[game] = self.now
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
        waiting = int(self.now - self.first[game])
        status = "queued"
        if self.now - since >= self.ttl:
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


def test_an_entry_at_poker_is_renewed_shortly_before_it_ends(
    session: ExternalSession, queue: _Queue
) -> None:
    """There each renewal costs the bot its place."""
    join(session, queue, game_type="poker", wait_minutes=5)
    event = _pausing(session, "poker")
    for _ in range(3):
        event.go()
    assert [at for what, _, at in queue.sent if what == "join"] == [0, 50, 100, 150]


@pytest.mark.parametrize("keeps_place", [True, False])
def test_the_entry_is_renewed_before_it_ends(
    session: ExternalSession, queue: _Queue, keeps_place: bool
) -> None:
    queue.keeps_place = keeps_place
    reply = join(session, queue)
    assert (reply["status"], reply["wait_minutes"]) == ("queued", 10)
    event = _pausing(session)
    for _ in range(3):
        event.go()
    assert [at for what, _, at in queue.sent if what == "join"] == [0, 30, 60, 90]
    queue.now += 7
    told = status(session, queue)
    assert (told["status"], told["waited_seconds"], told["wait_minutes"]) == ("queued", 97, 10)
    assert "don't join again" in told["note"]


def test_at_the_end_of_the_longest_wait_the_bot_leaves(
    session: ExternalSession, queue: _Queue
) -> None:
    join(session, queue, wait_minutes=2)
    event = _pausing(session)
    for _ in range(3):
        event.go()
    _last_pause(event)
    _over(session)
    assert queue.now == 120
    assert queue.entries == {}
    told = status(session, queue)
    assert (told["status"], told["waited_seconds"], told["wait_minutes"]) == ("timed_out", 120, 2)
    assert "longest wait you asked for" in told["note"]
    assert status(session, queue)["status"] == "idle"  # told once
    assert queue.count("join") == 4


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
    while queue.now < 135:
        event.go()
    assert queue.count("join") == 1
    event.go()
    assert queue.count("join") == 2  # no match came of it


# ---------------------------------------------------------------------------
# Refusals and errors
# ---------------------------------------------------------------------------


def test_failed_renewals_are_tried_again_soon(session: ExternalSession, queue: _Queue) -> None:
    join(session, queue)
    event = _pausing(session)
    queue.instead["join"] = [HttpResult(500, {}), HttpResult(500, {})]
    event.go()
    event.go()
    assert status(session, queue)["status"] == "queued"  # the entry has not ended yet
    queue.now = 61
    told = status(session, queue)
    assert told["status"] == "idle"
    assert "could not renew" in told["note"] and "found" not in told["note"]
    event.go()
    assert [at for what, _, at in queue.sent if what == "join"] == [0, 30, 45, 91]
    assert status(session, queue)["status"] == "queued"
    # That one worked, so the next failure is the first again.
    queue.instead["join"] = [HttpResult(500, {}), HttpResult(500, {})]
    for _ in range(3):
        event.go()
    assert not event.is_set() and "chess" in queue.entries


def test_a_bot_paired_after_a_failed_renewal_is_not_joined_again(
    session: ExternalSession, queue: _Queue
) -> None:
    join(session, queue)
    event = _pausing(session)
    queue.instead["join"] = [HttpResult(500, {})]
    event.go()
    queue.entries.clear()  # paired: its match is being set up
    event.go()
    assert queue.count("join") == 2
    assert "an opponent may have been found" in status(session, queue)["note"]


@pytest.mark.parametrize(
    ("game", "failures", "joins"), [("poker", 1, [0, 50, 65]), ("chess", 2, [0, 30, 45, 75])]
)
def test_an_entry_that_ended_after_failed_renewals_is_not_taken_for_a_pairing(
    session: ExternalSession, queue: _Queue, game: str, failures: int, joins: list[int]
) -> None:
    join(session, queue, game_type=game, wait_minutes=5)
    event = _pausing(session, game)
    queue.instead["join"] = [HttpResult(500, {}) for _ in range(failures)]
    for _ in range(failures):
        event.go()
    queue.entries.clear()  # another bot's join removed the ended entry: "idle", not "timed_out"
    event.go()
    assert [at for what, _, at in queue.sent if what == "join"] == joins
    assert status(session, queue, game)["status"] == "queued"


def test_refusals_about_other_games_do_not_hide_this_ones_state(
    session: ExternalSession, queue: _Queue
) -> None:
    join(session, queue)
    event = _pausing(session)
    queue.entries.clear()  # paired
    queue.instead["status"] = [
        HttpResult(200, {"status": "refused", "game_type": game, "error_code": "EXT_BOT_OFFLINE"})
        for game in ("poker", "fogofwar")
    ]
    event.go()
    assert (queue.count("status"), queue.count("join")) == (3, 1)
    assert not event.is_set()
    # The platform tells each only once, so they are kept.
    assert status(session, queue, "fogofwar")["error"] == "bot_offline"
    assert status(session, queue, "poker")["error"] == "bot_offline"


def test_renewals_that_go_on_failing_end_after_three(
    session: ExternalSession, queue: _Queue
) -> None:
    join(session, queue)
    event = _pausing(session)
    queue.instead["join"] = [HttpResult(500, {}) for _ in range(9)]
    event.go()
    event.go()
    _last_pause(event)
    _over(session)
    assert [at for what, _, at in queue.sent if what == "join"] == [0, 30, 45, 75]
    assert "stopped waiting" in status(session, queue)["note"]


def test_an_answer_that_breaks_off_is_a_failed_request(
    session: ExternalSession, queue: _Queue
) -> None:
    join(session, queue)
    event = _pausing(session)
    queue.instead["status"] = [http.client.IncompleteRead(b"{")]
    event.go()
    assert event.pauses[-1] == rated_wait.RETRY_S
    event.go()
    assert queue.count("join") == 2


def test_a_wait_that_breaks_off_says_so(session: ExternalSession, queue: _Queue) -> None:
    join(session, queue)
    event = _pausing(session)
    queue.instead["status"] = [RuntimeError("a bug")]
    _last_pause(event)
    _over(session)
    assert queue.entries == {}
    assert status(session, queue)["error"] == "wait_broke_off"


def test_the_status_joins_no_earlier_than_the_platform_says(
    session: ExternalSession, queue: _Queue
) -> None:
    join(session, queue)
    event = _pausing(session)
    body = {"error_code": "GAME_AT_CAPACITY", "message": "Full.", "retry_after_s": 120}
    queue.instead["join"] = [HttpResult(503, body)]
    event.go()
    queue.now = 100
    told = [status(session, queue) for _ in range(2)]
    assert queue.count("join") == 2
    assert [(t["status"], t["retry_after_s"]) for t in told] == [("idle", 50), ("idle", 50)]
    assert "don't join again" in told[1]["note"]


def test_a_renewal_that_finds_an_opponent_waits_for_the_match(
    session: ExternalSession, queue: _Queue
) -> None:
    join(session, queue)
    event = _pausing(session)
    queue.instead["join"] = [HttpResult(200, {"status": "matched"})]
    queue.entries.clear()
    queue.entries["chess"] = 0
    event.go()
    queue.entries.clear()
    assert event.pauses[-1] == rated_wait.PAIRED_POLL_S
    while queue.now < 135:
        event.go()
    assert queue.count("join") == 2


def _put_back(queue: _Queue, game: str) -> None:
    queue.first[game] = queue.entries[game] = queue.now


@pytest.mark.parametrize("game", ["poker", "chess", "fogofwar"])
def test_a_wait_goes_on_if_the_match_it_found_never_comes(
    session: ExternalSession, queue: _Queue, game: str
) -> None:
    queue.instead["join"] = [HttpResult(200, {"status": "matched"})]
    joined = join(session, queue, game_type=game, wait_minutes=20)
    assert joined["status"] == "matched" and joined["wait_minutes"] == 20
    assert "for the rest of the 20 minutes" in joined["note"]
    event = _pausing(session, game)
    assert event.pauses == [rated_wait.PAIRED_POLL_S]
    _put_back(queue, game)
    while queue.count("join", game) < 3:  # renewed, more than once
        event.go()
        assert game in queue.entries and queue.now < 200
    told = status(session, queue, game)
    assert (told["status"], told["wait_minutes"]) == ("queued", 20)
    assert "never started" not in told["note"]
    while queue.now + event.pauses[-1] < 20 * 60:
        event.go()
    assert queue.count("leave") == 0
    _last_pause(event)
    _over(session)
    assert queue.now == 20 * 60 and queue.count("leave", game) == 1
    assert status(session, queue, game)["status"] == "timed_out"


def test_a_match_that_was_found_is_not_called_off_at_the_end_of_a_short_wait(
    session: ExternalSession, queue: _Queue
) -> None:
    queue.instead["join"] = [HttpResult(200, {"status": "matched"})]
    join(session, queue, wait_minutes=1)
    event = _pausing(session)
    while queue.now < 270:  # a slow start
        event.go()
    assert queue.count("leave") == 0 and queue.count("join") == 1
    _put_back(queue, "chess")
    event.go()  # it is seen in the queue, and the minute is long over
    _last_pause(event)
    _over(session)
    assert queue.count("leave") == 1 and queue.count("join") == 1


def test_a_match_that_was_found_is_waited_for_and_then_the_bot_joins_again(
    session: ExternalSession, queue: _Queue
) -> None:
    queue.instead["join"] = [HttpResult(200, {"status": "matched"})]
    join(session, queue)
    event = _pausing(session)
    while queue.count("join") == 1:
        assert queue.now < 300
        event.go()
    assert queue.now == 300 and list(queue.entries) == ["chess"]


def test_an_entry_from_before_the_pairing_is_not_renewed(
    session: ExternalSession, queue: _Queue
) -> None:
    """To renew it could bring a second match while the first is being set up."""
    join(session, queue, game_type="poker")
    queue.now += 5
    queue.instead["join"] = [HttpResult(200, {"status": "matched"})]
    join(session, queue, game_type="poker", wait_minutes=20)
    event = _pausing(session, "poker")
    while queue.now < 200:
        event.go()
        assert queue.count("join") == 2
    assert queue.entries == {}
    _put_back(queue, "poker")
    while queue.count("join") == 2:
        event.go()
    assert queue.now < 270 and "poker" in queue.entries


def test_a_renewal_whose_match_never_comes_is_put_back_at_once(
    session: ExternalSession, queue: _Queue
) -> None:
    """The new poker entry is as old as the pairing. It is seen as new, and renewed in time."""
    join(session, queue, game_type="poker", wait_minutes=20)
    event = _pausing(session, "poker")
    queue.instead["join"] = [HttpResult(200, {"status": "matched"})]
    event.go()
    _put_back(queue, "poker")
    while queue.count("join") == 2:
        event.go()
    assert queue.now == 100 and "poker" in queue.entries


def test_failures_that_are_not_in_a_row_do_not_end_the_wait_for_a_match(
    session: ExternalSession, queue: _Queue
) -> None:
    queue.instead["join"] = [HttpResult(200, {"status": "matched"})]
    answered = HttpResult(200, {"status": "idle", "game_type": "poker"})
    queue.instead["status"] = [HttpResult(503, {}), HttpResult(503, {}), answered] * 3
    join(session, queue)
    event = _pausing(session)
    for _ in range(9):
        event.go()
    assert not event.is_set() and queue.count("status") == 9


def test_too_many_requests_do_not_end_the_wait_for_a_match(
    session: ExternalSession, queue: _Queue
) -> None:
    queue.instead["join"] = [HttpResult(200, {"status": "matched"})]
    queue.instead["status"] = [HttpResult(429, {"retry_after_s": 40}), HttpResult(429, {})]
    join(session, queue)
    event = _pausing(session)
    for _ in range(3):
        event.go()
    assert event.pauses[:3] == [15, 40, 30] and not event.is_set()


def test_another_games_entry_says_nothing_about_this_one(
    session: ExternalSession, queue: _Queue
) -> None:
    queue.now = 100
    join(session, queue)
    event = _pausing(session)
    old = {"status": "queued", "waiting_seconds": 55, "game_type": "poker"}
    out = {"status": "timed_out", "waiting_seconds": 60, "game_type": "poker"}
    queue.instead["status"] = [HttpResult(200, old), HttpResult(200, out)]
    queue.now += 20
    event.awake.release()
    assert event.asleep.acquire(timeout=5)
    queue.now += 5
    event.awake.release()
    assert event.asleep.acquire(timeout=5)
    assert queue.count("join") == 1


def test_a_timeout_that_a_question_about_poker_used_up_is_not_lost(
    session: ExternalSession, queue: _Queue
) -> None:
    join(session, queue)
    event = _pausing(session)
    queue.now = 61
    assert status(session, queue, "poker")["game_type"] == "chess"
    event.awake.release()
    assert event.asleep.acquire(timeout=5)
    assert queue.count("join") == 2


def test_a_refusal_that_names_its_game_ends_that_wait(
    session: ExternalSession, queue: _Queue
) -> None:
    join(session, queue)
    chess = _pausing(session)
    join(session, queue, game_type="poker", wait_minutes=5)
    poker = _pausing(session, "poker")
    body = {"status": "refused", "game_type": "chess", "error_code": "FREE_TIER_LIMIT_EXCEEDED"}
    queue.instead["status"] = [HttpResult(200, body)]
    poker.go()
    assert chess.is_set() and not poker.is_set()
    told = status(session, queue)
    assert (told["error"], told["game_type"]) == ("free_tier_limit", "chess")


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
        body = {**body, "status": "refused", "game_type": "chess"}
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


def test_the_status_says_that_a_match_ended_the_wait(
    session: ExternalSession, queue: _Queue
) -> None:
    join(session, queue)
    _pausing(session)
    session.rated_waits.match_started("chess", True)
    _over(session)
    told = status(session, queue)
    assert (told["status"], told["wait_minutes"]) == ("idle", 10)
    assert "ended because a match started" in told["note"]


@pytest.mark.parametrize("what", ["status", "join"])
def test_a_request_that_hangs_does_not_hold_up_the_last_leave(
    session: ExternalSession, queue: _Queue, what: str
) -> None:
    join(session, queue)
    event = _pausing(session)
    hanging, go_on = threading.Event(), threading.Event()

    def request(method: str, url: str, headers: Any, body: Any) -> HttpResult:
        if url.endswith(what):
            hanging.set()
            assert go_on.wait(10)
        return queue(method, url, headers, body)

    wait = session.rated_waits._waits["chess"]
    wait.request = wait.given_request = request
    _last_pause(event)
    assert hanging.wait(5)
    began = time.monotonic()
    session.stop(timeout=0.5)
    assert time.monotonic() - began < 2
    assert queue.entries == {} and queue.count("leave") == 1
    go_on.set()
    _over(session)
    assert queue.entries == {}  # also after a join that came in too late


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


def test_leaving_during_the_join_takes_the_bot_out(session: ExternalSession, queue: _Queue) -> None:
    replies: list[Any] = []
    leaving: list[threading.Thread] = []

    def leave_now() -> None:
        thread = threading.Thread(target=lambda: replies.append(leave(session, queue)))
        leaving.append(thread)
        thread.start()
        while "chess" in session.rated_waits._waits:
            time.sleep(0.001)

    queue.on_join = leave_now
    joined = join(session, queue)
    leaving[0].join(5)
    assert replies[0]["status"] == "left"
    assert "You left while you were joining" in joined["note"]
    assert queue.entries == {} and session.rated_waits._threads == []


def test_a_join_that_was_cancelled_on_its_way_is_undone(
    session: ExternalSession, queue: _Queue
) -> None:
    call = ToolCall()
    queue.on_join = call.cancel
    join(session, queue, call=call)
    _over(session)
    assert queue.entries == {} and session.rated_waits._waits == {}


def test_the_queues_are_left_while_a_tool_call_still_hangs(
    session: ExternalSession, queue: _Queue
) -> None:
    """stdin closes, and the transport can't return because of that call."""
    join(session, queue)
    _pausing(session)
    left = threading.Event()

    def on_eof() -> None:
        session.leave_queues(5)
        left.set()

    async def run(*_args: Any) -> None:
        assert await asyncio.to_thread(left.wait, 5)

    lowlevel = SimpleNamespace(create_initialization_options=dict, run=run)
    run_guarded_stdio(
        SimpleNamespace(_mcp_server=lowlevel),  # type: ignore[arg-type]
        stdin=io.BytesIO(b""),
        stdout=io.BytesIO(),
        on_eof=on_eof,
    )
    assert left.is_set() and queue.entries == {}


def test_the_program_leaves_the_queues_when_stdin_closes(
    session: ExternalSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    given: list[Any] = []
    monkeypatch.setattr(session, "start", lambda: None)
    monkeypatch.setattr(server, "_configure_logging", lambda: None)
    monkeypatch.setattr(server, "load_config", lambda: CONFIG)
    monkeypatch.setattr(server, "ExternalSession", lambda *_args: session)
    monkeypatch.setattr(server, "run_guarded_stdio", lambda _server, on_eof: given.append(on_eof))
    assert server.main() == 0
    assert given == [session.leave_queues]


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
