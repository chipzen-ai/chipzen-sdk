"""Waiting in the rated queue for longer than one queue entry lasts.

The platform drops a queue entry after about a minute (``queue_ttl_seconds``), and
joining again renews it. :class:`RatedWaits` does that for the agent, in one thread per
game, until the longest wait the agent asked for is over.

The platform puts a renewed entry behind the bots that joined in the meantime. So an
entry is renewed only shortly before it ends, and only after a look at the queue: a bot
that was just paired is not in the queue any more, and joining then could bring it a
second match.

All calls about one game's queue are made one after the other, under that game's lock.
The session's own thread only sets a flag, so it never waits for a request.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import Any

from chipzen_mcp.bridge import POKER
from chipzen_mcp.config import McpConfig
from chipzen_mcp.games import clock_note
from chipzen_mcp.matchmaking import (
    HttpRequest,
    request_join_rated_queue,
    request_leave_rated_queue,
    request_rated_queue_status,
)

logger = logging.getLogger("chipzen_mcp.rated_wait")

#: The longest wait, in minutes, at a game other than poker if the agent names none.
DEFAULT_WAIT_MINUTES = 10
MAX_WAIT_MINUTES = 60

#: Used when the platform does not say how long an entry lasts.
DEFAULT_ENTRY_S = 60.0
#: How long before its end an entry is renewed. It covers a slow request.
RENEW_MARGIN_S = 10.0
#: How often to look at a bot that has left the queue without a match yet, and how long
#: to wait for that match before joining again.
PAIRED_POLL_S = 15.0
PAIRED_MAX_S = 120.0
#: After a failed request: the first pause, and how many failures in a row end the wait.
RETRY_S = 15.0
MAX_FAILURES = 3

_PASSING = ("network", "bot_offline", "platform_unavailable")


def wait_minutes_for(game: str, asked: int | None) -> int:
    """The longest wait to use: at most ``MAX_WAIT_MINUTES``, and 0 for one entry only."""
    if asked is None:
        return 0 if game == POKER else DEFAULT_WAIT_MINUTES
    return max(0, min(int(asked), MAX_WAIT_MINUTES))


class _Wait:
    """One game's wait. ``over`` is set by whoever ends it."""

    def __init__(self, game: str, minutes: int, now: float, request: HttpRequest | None) -> None:
        self.game = game
        self.minutes = minutes
        self.request = request
        self.started = now
        self.deadline = now + minutes * 60
        self.joined = now
        self.entry_s = DEFAULT_ENTRY_S
        self.paired_since: float | None = None
        self.failures = 0
        self.over = threading.Event()
        #: Whether the wait's thread has to take the bot out of the queue at the end.
        self.leave = True

    @property
    def sent_game(self) -> str | None:
        """``game_type`` as it is sent: poker is not named."""
        return None if self.game == POKER else self.game

    def end(self, *, leave: bool) -> None:
        self.leave = leave
        self.over.set()


class RatedWaits:
    """The waits of one session. Every method is safe to call from any thread."""

    def __init__(self, config: McpConfig, clock: Callable[[], float] = time.monotonic) -> None:
        self._config = config
        self._clock = clock
        self._lock = threading.Lock()
        self._game_locks: dict[str, threading.Lock] = {}
        self._waits: dict[str, _Wait] = {}
        self._threads: list[threading.Thread] = []
        #: How a wait ended, until ``status`` has told it once.
        self._ended: dict[str, dict[str, Any]] = {}
        self._closed = False

    # -- the tools ----------------------------------------------------------

    def join(
        self, game: str, asked_minutes: int | None, request: HttpRequest | None = None
    ) -> dict[str, Any]:
        """Join ``game``'s queue, and keep the bot in it. Replaces a wait for that game."""
        minutes = wait_minutes_for(game, asked_minutes)
        with self._game_lock(game):
            wait = _Wait(game, minutes, self._clock(), request)
            with self._lock:
                old = self._waits.pop(game, None)
                if old is not None:
                    old.end(leave=False)
                self._ended.pop(game, None)
                if minutes and not self._closed:
                    # Before the request, so that a match which starts meanwhile ends it.
                    self._waits[game] = wait
            result = request_join_rated_queue(
                self._config, game_type=wait.sent_game, request=request
            )
            with self._lock:
                if self._waits.get(game) is not wait:
                    return result  # no wait was asked for, or the session is over
                if result["status"] != "queued":
                    self._drop(wait)
                    return result
                self._learn_entry(wait, result)
                thread = threading.Thread(
                    target=self._keep, args=(wait,), name=f"chipzen-mcp-queue-{game}", daemon=True
                )
                self._threads = [t for t in self._threads if t.is_alive()] + [thread]
                thread.start()
                if wait.over.is_set():
                    result["note"] = (
                        "A match started while you were joining, so this server takes you out "
                        "of the queue again. Call wait_for_turn now."
                    )
                    return result
        return {
            **result,
            "wait_minutes": minutes,
            "note": (
                f"You are waiting in the {game} queue. This server keeps you in it for up to "
                f"{minutes} minutes, so don't join again. The match comes to this session when "
                f"an opponent is found: call wait_for_turn.{clock_note(game)} "
                "rated_queue_status says how long you have waited, and leave_rated_queue ends "
                "the wait."
            ),
        }

    def status(self, game: str | None, request: HttpRequest | None = None) -> dict[str, Any] | None:
        """The state of the wait for ``game``; ``None`` if this server keeps none.

        Without ``game`` it is the only wait there is, else poker's.
        """
        with self._lock:
            known = list(dict.fromkeys((*self._waits, *self._ended)))
        game = game or (known[0] if len(known) == 1 else POKER)
        with self._game_lock(game):
            with self._lock:
                ended = self._ended.pop(game, None)
                wait = self._waits.get(game)
            if ended is not None:
                return ended
            if wait is None or wait.over.is_set():
                return None
            result = request_rated_queue_status(
                self._config, game_type=wait.sent_game, request=request
            )
            state = result["status"]
            if state == "refused":
                self._finish(wait, leave=False)
                return result
            if state == "timed_out" and self._is_about(wait, result):
                # The entry ended just before it was renewed. The agent's wait goes on.
                joined = wait.joined
                self._renew(wait)
                with self._lock:
                    ended = self._ended.pop(game, None)
                if ended is not None:
                    return ended
                state = "idle" if wait.joined == joined else "queued"
                result = {**result, "status": state}
                result.pop("message", None)
        waited: dict[str, Any] = {
            "waited_seconds": int(self._clock() - wait.started),
            "wait_minutes": wait.minutes,
        }
        if state == "queued" and self._is_about(wait, result):
            waited["note"] = (
                f"Still waiting in the {game} queue. waited_seconds is your whole wait so far, "
                f"and it ends after {wait.minutes} minutes (wait_minutes). This server renews "
                "your place, so don't join again. Call wait_for_turn: the match comes there. "
                "leave_rated_queue ends the wait."
            )
        elif state == "idle":
            waited["note"] = (
                "You are not in the queue at this moment: an opponent may have been found. "
                "Call wait_for_turn. If no match comes, this server joins again by itself."
            )
        return {**result, **waited}

    def leave(self, game: str | None, request: HttpRequest | None = None) -> dict[str, Any] | None:
        """End the wait for ``game`` (or every wait) and take the bot out of the queue.

        ``None`` if this server keeps no such wait.
        """
        with self._lock:
            games = [g for g in ([game] if game else [*self._waits]) if g in self._waits]
            for name in [game] if game else [*self._ended]:
                self._ended.pop(name, None)
        result: dict[str, Any] | None = None
        for name in games:
            with self._game_lock(name):
                with self._lock:
                    wait = self._waits.pop(name, None)
                    if wait is not None:
                        wait.end(leave=False)
                left = request_leave_rated_queue(self._config, game_type=name, request=request)
                if result is None or left["status"] != "not_queued":
                    result = left
        return result

    # -- the session --------------------------------------------------------

    def match_started(self, game: str, rated: bool | None) -> None:
        """A match of ``game`` starts. Ends the waits that it makes pointless.

        A game with its own clock is played one match at a time, whatever the match is.
        At poker only a rated match can be the one that was waited for.
        """
        with self._lock:
            for wait in [*self._waits.values()]:
                same = wait.game == POKER if game == POKER else wait.game != POKER
                if same and (game != POKER or rated is True):
                    wait.end(leave=True)

    def reopen(self) -> None:
        with self._lock:
            self._closed = False

    def close(self, timeout: float = 0.0) -> None:
        """End every wait, and give their threads ``timeout`` seconds to leave the queues."""
        with self._lock:
            self._closed = True
            for wait in self._waits.values():
                wait.end(leave=True)
            threads = list(self._threads)
        until = time.monotonic() + timeout
        for thread in threads:
            thread.join(max(0.0, until - time.monotonic()))

    # -- one wait's thread ----------------------------------------------------

    def _keep(self, wait: _Wait) -> None:
        pause = self._until_renewal(wait)
        try:
            while True:
                left = wait.deadline - self._clock()
                wait.over.wait(max(0.0, min(pause, left)))
                with self._game_lock(wait.game):
                    if wait.over.is_set():
                        if wait.leave:
                            self._leave(wait)
                        return
                    if self._clock() >= wait.deadline:
                        self._time_is_up(wait)
                        return
                    pause = self._look(wait)
        except Exception:
            logger.exception("the wait in the %s queue broke off", wait.game)
        finally:
            with self._lock:
                self._drop(wait)

    def _look(self, wait: _Wait) -> float:
        """Renew the entry if it is due; seconds until the next look."""
        result = request_rated_queue_status(
            self._config, game_type=wait.sent_game, request=wait.request
        )
        state = result["status"]
        if state == "error":
            return self._failed(wait, result)
        if state == "refused":
            self._finish(wait, leave=False, ended=result)
            return 0.0
        if state == "idle":
            now = self._clock()
            wait.paired_since = now if wait.paired_since is None else wait.paired_since
            if now - wait.paired_since < PAIRED_MAX_S:
                return PAIRED_POLL_S
        elif state == "queued":
            wait.paired_since = None
            left = self._until_renewal(wait)
            waiting = result.get("waiting_seconds")
            if self._is_about(wait, result) and isinstance(waiting, int):
                left = self._entry_lasts(wait) - waiting
            if left > 0:
                return max(1.0, left)
        return self._renew(wait)

    def _renew(self, wait: _Wait) -> float:
        if wait.over.is_set():
            return 0.0
        result = request_join_rated_queue(
            self._config, game_type=wait.sent_game, request=wait.request
        )
        if result["status"] == "error":
            return self._failed(wait, result)
        wait.failures = 0
        if result["status"] == "matched":
            wait.paired_since = self._clock()
            return PAIRED_POLL_S
        wait.paired_since = None
        self._learn_entry(wait, result)
        return self._until_renewal(wait)

    def _failed(self, wait: _Wait, result: dict[str, Any]) -> float:
        """After a refused or failed request: when to try again, or the end of the wait."""
        error = str(result["error"])
        if error == "game_at_capacity":
            return max(RETRY_S, float(result.get("retry_after_s") or DEFAULT_ENTRY_S))
        if error in _PASSING or error.startswith("http_5"):
            wait.failures += 1
            if wait.failures < MAX_FAILURES:
                return RETRY_S * wait.failures
        note = f"This server has stopped waiting in the {wait.game} queue for you. {result['note']}"
        self._finish(wait, leave=True, ended={**result, "note": note})
        return 0.0

    def _time_is_up(self, wait: _Wait) -> None:
        left = self._leave(wait)
        wait.end(leave=False)
        if left.get("status") == "not_queued":
            return  # it may have been paired: the platform's own answer says more
        with self._lock:
            if self._waits.get(wait.game) is wait:
                self._ended[wait.game] = {
                    "status": "timed_out",
                    "game_type": wait.game,
                    "waited_seconds": int(self._clock() - wait.started),
                    "wait_minutes": wait.minutes,
                    "note": (
                        f"No match came in {wait.minutes} minutes, the longest wait you asked "
                        "for, and you are out of the queue. Call join_rated_queue to wait on."
                    ),
                }

    # -- helpers ----------------------------------------------------------------

    def _game_lock(self, game: str) -> threading.Lock:
        with self._lock:
            return self._game_locks.setdefault(game, threading.Lock())

    def _leave(self, wait: _Wait) -> dict[str, Any]:
        result = request_leave_rated_queue(self._config, game_type=wait.game, request=wait.request)
        if result["status"] == "error":
            # The entry then ends by itself within a minute.
            logger.warning("could not leave the %s queue: %s", wait.game, result["error"])
        return result

    def _finish(self, wait: _Wait, *, leave: bool, ended: dict[str, Any] | None = None) -> None:
        """End ``wait``, and keep ``ended`` for the next ``status``."""
        with self._lock:
            if wait.over.is_set():
                return
            wait.end(leave=leave)
            if ended is not None:
                self._ended[wait.game] = ended

    def _drop(self, wait: _Wait) -> None:
        """Forget ``wait``, unless another one took its place. Caller holds the lock."""
        if self._waits.get(wait.game) is wait:
            del self._waits[wait.game]

    def _learn_entry(self, wait: _Wait, joined: dict[str, Any]) -> None:
        wait.joined = self._clock()
        seconds = joined.get("queue_ttl_seconds")
        if isinstance(seconds, (int, float)) and not isinstance(seconds, bool) and seconds > 0:
            wait.entry_s = float(seconds)

    def _until_renewal(self, wait: _Wait) -> float:
        return max(0.0, wait.joined + self._entry_lasts(wait) - self._clock())

    @staticmethod
    def _entry_lasts(wait: _Wait) -> float:
        """How old an entry may get. One shorter than the margin is renewed halfway."""
        return max(wait.entry_s - RENEW_MARGIN_S, wait.entry_s / 2)

    @staticmethod
    def _is_about(wait: _Wait, status: dict[str, Any]) -> bool:
        """Whether a ``status`` reply is about this queue: the platform reports only one."""
        return bool(status.get("game_type", POKER) == wait.game)
