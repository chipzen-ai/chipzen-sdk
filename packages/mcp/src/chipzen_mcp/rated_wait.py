"""Waiting in the rated queue for longer than one queue entry lasts.

The platform drops a queue entry after about a minute (``queue_ttl_seconds``), and
joining again renews it. :class:`RatedWaits` does that for the agent, in one thread per
game, until the longest wait the agent asked for is over.

At a game with its own clock a renewed entry keeps its place, also while the game is
full. It is renewed halfway, so that a failed request can be repeated once before the place
is lost. At poker the platform puts a renewed entry behind the bots that joined in the
meantime, so it is renewed only shortly before it ends. Either way only after a look at
the queue: a bot that was just paired is not in the queue any more, and joining then could
bring it a second match.

All calls about one game's queue are made one after the other, under that game's lock.
The session's own thread only sets a flag, so it never waits for a request. The end of
the session doesn't wait for a request that hangs either: it sends its leaves at once.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections.abc import Callable
from typing import Any

from chipzen_mcp.bridge import POKER, QueueNews
from chipzen_mcp.config import McpConfig
from chipzen_mcp.games import NEVER_CAME_NOTE, clock_note, not_started_note
from chipzen_mcp.matchmaking import (
    HttpRequest,
    limited,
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
#: How long before its end an entry at poker is renewed. It covers a slow request.
RENEW_MARGIN_S = 10.0
#: How often to look at a bot that has left the queue without a match yet, and how long
#: to wait for that match before joining again.
PAIRED_POLL_S = 15.0
PAIRED_MAX_S = 120.0
#: After a join that was answered ``matched``: how many looks in a row, that far apart,
#: without a match before it is given up. Longer than the slowest start of a match server.
#: Looks are counted, not seconds, so that a computer that slept is asked again first.
#: At most twice as many are made, answered or not.
PAIRED_LOOKS = 20
#: After a failed request: the first pause, and how many failures in a row end the wait.
RETRY_S = 15.0
MAX_FAILURES = 3

#: The limit of one request of a wait. A tool call can have to wait for two of them.
REQUEST_TIMEOUT_S = 10.0
#: The limit of a leave when the session ends.
LAST_LEAVE_TIMEOUT_S = 3.0

#: The platform keeps one refusal per game and tells one with each ``status``. How many
#: about other games are read at once to get to this one's state.
MAX_OTHER_REFUSALS = 5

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
        self.given_request = request
        self.request = limited(request, REQUEST_TIMEOUT_S)
        self.started = now
        self.deadline = now + minutes * 60
        self.joined = now
        #: Whether the last join worked, and its entry is not known to have ended. Only
        #: then can a bot that is in no queue have been paired.
        self.entered = True
        #: Whether a join is on its way.
        self.joining = False
        #: No join before this time, and why: the last failure.
        self.not_before = now
        self.last_error: dict[str, Any] = {}
        self.entry_s = DEFAULT_ENTRY_S
        self.paired_since: float | None = None
        #: The join was answered ``matched``, and its match can still come.
        self.found = False
        #: When the last join was sent, and the latest time at which the bot can have
        #: entered the queue before that, as far as this session knows. Used at poker.
        self.join_sent = now
        self.entered_before = -math.inf
        #: The end of the wait that was asked for. ``deadline`` can be later while ``found``.
        self.asked_end = self.deadline
        self.failures = 0
        self.over = threading.Event()
        self.thread: threading.Thread | None = None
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
        #: The last join of each game that no match has followed yet.
        self._joined: dict[str, _Wait] = {}
        #: The match that followed the last join of each game.
        self._called: dict[str, str] = {}
        #: The joins that were answered ``matched`` and whose match has not come yet.
        #: Only those that no wait goes on for.
        self._paired: dict[str, _Wait] = {}
        #: What the agent has to know of each game's last such join.
        self._news: dict[str, QueueNews] = {}
        #: Told the news too, so that the agent hears it without asking about the queue.
        #: Called with the lock held.
        self.on_never_came: Callable[[QueueNews], None] = lambda _news: None
        #: The latest time at which the bot is known to have entered the poker queue.
        self._poker_entered = -math.inf
        self._closed = False
        #: How often each game's queue was left, and (``None``) all of them.
        self._leaves: dict[str | None, int] = {}
        #: The threads that send the leaves of a closed session.
        self._leavers: list[threading.Thread] = []

    # -- the tools ----------------------------------------------------------

    def leaves(self, game: str) -> tuple[int, int]:
        """Changes when ``game``'s queue is left, or the session ends."""
        with self._lock:
            return self._leaves.get(game, 0), self._leaves.get(None, 0)

    def join(
        self,
        game: str,
        asked_minutes: int | None,
        request: HttpRequest | None = None,
        *,
        once: HttpRequest | None = None,
        unless_left_since: tuple[int, int] | None = None,
        given_up: Callable[[], bool] = lambda: False,
    ) -> dict[str, Any] | None:
        """Join ``game``'s queue, and keep the bot in it. Replaces a wait for that game.

        ``once``: the transport of this join, and not of its renewals.
        ``unless_left_since``: what :meth:`leaves` said when the agent asked. ``None`` is
        returned, and nothing sent, if it has changed since. ``given_up``: whether
        nobody waits for the answer any more. The bot then leaves again.
        """
        minutes = wait_minutes_for(game, asked_minutes)
        with self._game_lock(game):
            wait = _Wait(game, minutes, self._clock(), request)
            with self._lock:
                now_left = self._leaves.get(game, 0), self._leaves.get(None, 0)
                if unless_left_since not in (None, now_left) or given_up():
                    return None
                old = self._waits.pop(game, None)
                if old is not None:
                    old.end(leave=False)
                self._ended.pop(game, None)
                self._joined[game] = wait
                if game in self._paired or (old is not None and old.paired_since is not None):
                    # It can have been put back just now, and nobody has looked yet.
                    self._poker_entered = max(self._poker_entered, wait.started)
                self._unpair(game)
                self._forget_news(game)
                wait.entered_before = self._poker_entered
                tracked = not self._closed and (minutes > 0 or game != POKER)
                if tracked:
                    # Before the request, so that a match which starts meanwhile, or a
                    # leave, ends it.
                    self._waits[game] = wait
                    wait.joining = True
            result = request_join_rated_queue(
                self._config, game_type=wait.sent_game, request=once or request
            )
            self._note_joined(wait, result["status"])
            with self._lock:
                wait.joining = False
                if result["status"] == "error" and self._joined.get(game) is wait:
                    del self._joined[game]
                found = result["status"] == "matched" and self._joined.get(game) is wait
                if found:
                    wait.found, wait.paired_since = True, self._clock()
                if not tracked:
                    if found and not self._closed:
                        self._follow(wait)
                    return result
                if self._waits.get(game) is not wait:
                    if result["status"] == "queued":
                        result["note"] = (
                            "You left while you were joining, so this server takes you out "
                            "of the queue again."
                        )
                    return result
                in_queue = result["status"] == "queued"
                if in_queue or result["status"] == "matched":
                    if given_up():
                        wait.end(leave=True)
                        in_queue = True  # a match that is being set up is called off too
                goes_on = found and minutes > 0 and not wait.over.is_set()
                if goes_on:
                    result["wait_minutes"] = minutes
                    result["note"] += (
                        " If that match never starts, this server keeps you in the queue for "
                        f"the rest of the {minutes} minutes, so don't join again."
                    )
                    wait.deadline += PAIRED_LOOKS * PAIRED_POLL_S
                    self._start(wait, self._keep, f"queue-{game}")
                    return result
                if not in_queue or not (minutes or wait.over.is_set()):
                    self._drop(wait)
                    if result["status"] == "matched" and wait.over.is_set():
                        self._leave_soon(wait)
                    elif found:
                        self._follow(wait)
                    return result
                self._learn_entry(wait, result)
                self._start(wait, self._keep, f"queue-{game}")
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
            news = [name for name, item in self._news.items() if not item.told]
            known = list(dict.fromkeys((*self._waits, *self._ended, *self._paired, *news)))
        game = game or (known[0] if len(known) == 1 else POKER)
        with self._game_lock(game):
            with self._lock:
                ended = self._ended.pop(game, None)
                wait = self._waits.get(game)
                paired = self._paired.get(game)
                item = self._news.get(game)
            if ended is not None:
                return ended
            if item is not None and item.reply["status"] == "unknown" and item.take():
                return item.reply
            if paired is not None or (item is not None and not item.told):
                asked_at = self._clock()
                sent = None if game == POKER else game
                result = request_rated_queue_status(self._config, game_type=sent, request=request)
                self.seen(result)
                if paired is not None:
                    self._settle_pairing(paired, result, asked_at)
                return self._with_news(game, result)
            if wait is None or wait.over.is_set():
                return None
            asked_at = self._clock()
            result = request_rated_queue_status(
                self._config, game_type=wait.sent_game, request=request
            )
            result = self._without_old_entry(wait, result, asked_at)
            state = result["status"]
            self.seen(result)
            self._note_lapse(wait, state)
            if state == "refused":
                with self._lock:
                    if wait.over.is_set():  # it was about this queue
                        self._ended.pop(game, None)
                return result
            if state == "timed_out" and self._is_about(wait, result):
                # The entry ended before it was renewed. The agent's wait goes on.
                if self._clock() >= wait.not_before:
                    self._renew(wait)
                    with self._lock:
                        ended = self._ended.pop(game, None)
                    if ended is not None:
                        return ended
                state = "queued" if wait.entered else "idle"
                result = {**result, "status": state}
                result.pop("message", None)
        waited = self._waited(wait)
        if state == "queued" and self._is_about(wait, result):
            waited["note"] = (
                f"Still waiting in the {game} queue. waited_seconds is your whole wait so far, "
                f"and it ends after {wait.minutes} minutes (wait_minutes). This server renews "
                "your place, so don't join again. Call wait_for_turn: the match comes there. "
                "leave_rated_queue ends the wait."
            )
        elif state == "idle" and not wait.entered:
            seconds = max(1, math.ceil(wait.not_before - self._clock()))
            waited["retry_after_s"] = seconds
            waited["note"] = (
                f"You are not in the {game} queue at this moment, because this server could "
                f"not renew your entry. {wait.last_error.get('note', '')} It tries again in "
                f"about {seconds} seconds by itself, so don't join again."
            )
        elif state == "idle":
            waited["note"] = (
                "You are not in the queue at this moment: an opponent may have been found. "
                "Call wait_for_turn. If no match comes, this server joins again by itself."
            )
        return {**result, **waited}

    def seen(self, status: dict[str, Any]) -> None:
        """Learn from any ``status`` reply: the platform tells some of it only once."""
        state = status["status"]
        with self._lock:
            game = str(status.get("game_type", POKER))
            wait = self._waits.get(game)
            waiting = status.get("waiting_seconds")
            if game == POKER and state == "queued" and isinstance(waiting, int):
                self._poker_entered = max(self._poker_entered, self._clock() - waiting)
            if state == "refused":  # there will be no match, and the reply says why
                self._unpair(game)
        if wait is None:
            return
        if state == "timed_out":
            wait.entered = False
        elif state == "refused":
            self._finish(wait, leave=False, ended=status)

    def leave(self, game: str | None, request: HttpRequest | None = None) -> dict[str, Any] | None:
        """End the wait for ``game`` (or every wait) and take the bot out of the queue.

        ``None`` if this server keeps no such wait.
        """
        with self._lock:
            self._leaves[game] = self._leaves.get(game, 0) + 1
            for name in [game] if game else [*self._joined]:
                self._joined.pop(name, None)
            for name in [game] if game else [*self._paired]:
                self._unpair(name)
            games = [g for g in ([game] if game else [*self._waits]) if g in self._waits]
            for name in games:  # all at once, so that none is renewed any more
                self._waits.pop(name).end(leave=False)
            for name in [game] if game else [*self._ended]:
                self._ended.pop(name, None)
            for name in [game] if game else [*self._news]:
                self._forget_news(name)
        result: dict[str, Any] | None = None
        for name in games:
            with self._game_lock(name):
                left = request_leave_rated_queue(
                    self._config, game_type=name, request=limited(request, REQUEST_TIMEOUT_S)
                )
                if result is None or left["status"] != "not_queued":
                    result = left
        return result

    # -- the session --------------------------------------------------------

    def match_started(self, game: str, rated: bool | None, match_id: str = "") -> None:
        """The bot is called to a match of ``game``. Ends the waits that it makes pointless.

        A game with its own clock is played one match at a time, whatever the match is.
        At poker only a rated match can be the one that was waited for.
        """
        with self._lock:
            for wait in [*self._waits.values()]:
                same = wait.game == POKER if game == POKER else wait.game != POKER
                if same and (game != POKER or rated is True) and not wait.over.is_set():
                    wait.end(leave=True)
                    self._ended[wait.game] = {
                        "status": "idle",
                        **self._waited(wait),
                        "note": (
                            f"Your wait in the {wait.game} queue ended because a match started. "
                            "Call wait_for_turn."
                        ),
                    }
            if game != POKER or rated is not False:
                for name in [n for n in self._paired if (n == POKER) is (game == POKER)]:
                    self._unpair(name)
                for name in [n for n in self._news if (n == POKER) is (game == POKER)]:
                    self._forget_news(name)
            if game == POKER and rated is not True:
                return
            for name in [n for n in self._joined if (n == POKER) is (game == POKER)]:
                joined = self._joined.pop(name)
                self._called[name] = match_id
                if name != POKER and self._waits.get(name) is not joined:
                    # No thread leaves for it. Without a leave the bot could be waiting
                    # again, unseen, after a match that never starts.
                    self._leave_soon(joined)

    def match_not_started(self, match_id: str) -> list[str]:
        """The match ``match_id`` was called off before it started.

        The waits that it ended stay ended. Returns their games, without those that the
        agent has joined again since.
        """
        with self._lock:
            games = [g for g, called in self._called.items() if called == match_id]
            for game in games:
                del self._called[game]
            games = [g for g in games if g not in self._joined]
            for game in games:
                self._ended[game] = {
                    "status": "idle",
                    "game_type": game,
                    **self._ended.get(game, {}),
                    "note": not_started_note(games),
                }
            return games

    def reopen(self) -> None:
        with self._lock:
            self._closed = False

    def close(self, timeout: float = 0.0) -> None:
        """End every wait and leave its queue; wait ``timeout`` seconds for that.

        The leaves are sent at once and side by side, not under the games' locks: a
        request that hangs holds them. If that request is a join, the platform can get
        it after the leave. The wait's thread then leaves once more, if there is time.
        """
        with self._lock:
            self._closed = True
            self._leaves[None] = self._leaves.get(None, 0) + 1
            for name in [*self._paired]:
                self._unpair(name)
            for wait in self._waits.values():
                if wait.over.is_set():
                    continue  # its thread leaves
                wait.end(leave=wait.joining)
                leaver = threading.Thread(
                    target=self._last_leave, args=(wait,), name="chipzen-mcp-leave", daemon=True
                )
                self._leavers.append(leaver)
                leaver.start()
            threads = [*self._leavers]
            threads += [w.thread for w in self._waits.values() if w.leave and w.thread]
        until = time.monotonic() + timeout
        for thread in threads:
            thread.join(max(0.0, until - time.monotonic()))

    def _last_leave(self, wait: _Wait) -> None:
        self._leave(wait, limited(wait.given_request, LAST_LEAVE_TIMEOUT_S))

    # -- one wait's thread ----------------------------------------------------

    def _keep(self, wait: _Wait) -> None:
        pause = PAIRED_POLL_S if wait.found else self._until_renewal(wait)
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
            note = (
                f"This server has stopped waiting in the {wait.game} queue for you, because of "
                "an error of its own. Its log has the details. Call join_rated_queue to wait on."
            )
            self._finish(
                wait,
                leave=False,
                ended={"status": "error", "error": "wait_broke_off", "note": note},
            )
            self._leave(wait)
        finally:
            with self._lock:
                self._drop(wait)

    def _look(self, wait: _Wait) -> float:
        """Renew the entry if it is due; seconds until the next look."""
        for _ in range(1 + MAX_OTHER_REFUSALS):
            asked_at = self._clock()
            result = request_rated_queue_status(
                self._config, game_type=wait.sent_game, request=wait.request
            )
            result = self._without_old_entry(wait, result, asked_at)
            state = result["status"]
            now = self._clock()
            if state == "error":
                return self._failed(wait, result)
            if wait.found:
                wait.failures = 0
            self.seen(result)
            if wait.over.is_set():
                return 0.0
            about = self._is_about(wait, result)
            if state != "refused":
                break
            with self._lock:  # told only once, so it is kept for a question about that game
                self._ended.setdefault(str(result.get("game_type", POKER)), result)
        self._note_lapse(wait, state)
        if wait.entered and (state == "idle" or (wait.found and not about)):
            wait.paired_since = now if wait.paired_since is None else wait.paired_since
            limit = PAIRED_LOOKS * PAIRED_POLL_S if wait.found else PAIRED_MAX_S
            if now - wait.paired_since < limit:
                return PAIRED_POLL_S
        elif state == "queued" or (state == "timed_out" and not about):
            wait.paired_since = None
            left = self._until_renewal(wait) if wait.entered else 0.0
            waiting = result.get("waiting_seconds")
            # Elsewhere it counts from the first join, not from the last.
            if wait.game == POKER and state == "queued" and about and isinstance(waiting, int):
                left = self._entry_lasts(wait) - waiting
            if left > 0:
                self._not_coming(wait)
                return max(1.0, left)
        self._not_coming(wait)
        if now >= wait.deadline:
            return 0.0
        if now < wait.not_before:
            return wait.not_before - now
        return self._renew(wait)

    def _renew(self, wait: _Wait) -> float:
        if wait.over.is_set():
            return 0.0
        self._not_coming(wait)
        wait.joining = True
        wait.join_sent, wait.entered_before = self._clock(), self._poker_entered
        result = request_join_rated_queue(
            self._config, game_type=wait.sent_game, request=wait.request
        )
        wait.joining = False
        self._note_joined(wait, result["status"])
        if result["status"] == "error":
            passing = self._is_passing(str(result["error"]))
            alive = self._clock() < wait.joined + wait.entry_s
            wait.entered = wait.entered and passing and alive
            return self._failed(wait, result)
        wait.entered = True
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
        asked = float(result.get("retry_after_s") or 0)
        pause = 0.0
        if error == "game_at_capacity":
            pause = max(RETRY_S, asked or DEFAULT_ENTRY_S)
        elif self._is_passing(error) or (wait.found and error == "http_429"):
            wait.failures += 1
            if wait.failures < MAX_FAILURES:
                pause = max(RETRY_S * wait.failures, asked)
        if pause:
            wait.last_error = result
            wait.not_before = self._clock() + pause
            return pause
        note = f"This server has stopped waiting in the {wait.game} queue for you. {result['note']}"
        # A leave could call off the match that was found.
        self._finish(wait, leave=not wait.found, ended={**result, "note": note})
        return 0.0

    def _time_is_up(self, wait: _Wait) -> None:
        left = self._leave(wait)
        minutes = f"No match came in {wait.minutes} minutes, the longest wait you asked for"
        state, rest = "timed_out", ", and you are out of the queue."
        if left["status"] == "error":
            rest = (
                ". This server could not take you out of the queue: your entry ends by itself "
                "within a minute."
            )
        elif left["status"] == "not_queued" and wait.entered:
            state = "idle"
            rest = (
                ". You may have been paired just before that. The platform calls such a match "
                "off unless it has started: a started one comes to wait_for_turn."
            )
        self._finish(
            wait,
            leave=False,
            ended={
                "status": state,
                "game_type": wait.game,
                **self._waited(wait),
                "note": f"{minutes}{rest} Call join_rated_queue to wait on.",
            },
        )

    # -- a join that was answered ``matched`` ------------------------------------
    #
    # The platform calls the bot to a match only once its server runs. If it can't start one
    # it says nothing, and may put the bot back in the queue. A wait of some minutes then
    # goes on (:meth:`_look`). For any other join a thread looks, and the agent is told.

    def _follow(self, wait: _Wait) -> None:
        """Look in a thread whether ``wait``'s match can still come. Caller holds the lock."""
        self._paired[wait.game] = wait
        self._start(wait, self._look_for_match, f"paired-{wait.game}")

    def _unpair(self, game: str) -> None:
        """Stop looking for the match of ``game``'s last join. Caller holds the lock."""
        wait = self._paired.pop(game, None)
        if wait is not None:
            wait.end(leave=False)

    def _look_for_match(self, wait: _Wait) -> None:
        answered, pause = 0, PAIRED_POLL_S
        why = ""
        try:
            for _ in range(2 * PAIRED_LOOKS):
                if wait.over.wait(pause):
                    return
                with self._game_lock(wait.game):
                    if wait.over.is_set():
                        return
                    asked_at = self._clock()
                    result = request_rated_queue_status(
                        self._config, game_type=wait.sent_game, request=wait.request
                    )
                    self.seen(result)
                    if result["status"] == "refused":  # told only once, so it is kept
                        with self._lock:
                            self._ended.setdefault(str(result.get("game_type", POKER)), result)
                    if result["status"] == "error":
                        why = str(result["note"])
                        asked = float(result.get("retry_after_s") or 0)
                        error = str(result["error"])
                        if not (asked or self._is_passing(error) or error == "http_429"):
                            break
                        if asked > PAIRED_LOOKS * PAIRED_POLL_S:
                            break
                        pause = max(PAIRED_POLL_S, asked)
                        continue
                    pause = PAIRED_POLL_S
                    answered += 1
                    self._settle_pairing(wait, result, asked_at, last=answered >= PAIRED_LOOKS)
        except Exception:
            logger.exception("could not follow the match of the %s queue", wait.game)
            why = "This server had an error of its own, and its log has the details."
        self._lost_track(wait, why)

    def _lost_track(self, wait: _Wait, why: str) -> None:
        """Stop looking without knowing whether ``wait``'s match can still come."""
        with self._lock:
            if self._paired.get(wait.game) is not wait:
                return
            self._unpair(wait.game)
            note = (
                "join_rated_queue found you an opponent, but no match has come to this "
                "session, and this server could not find out whether it still comes. "
                f"{why} Call wait_for_turn once more. If it stays idle, call "
                "rated_queue_status again."
            )
            self._tell({"status": "unknown", "game_type": wait.game, "note": note})

    def _settle_pairing(
        self, wait: _Wait, status: dict[str, Any], asked_at: float, *, last: bool = False
    ) -> None:
        """Note that ``wait``'s match never started, if ``status`` shows it.

        It does if the bot has been put back in the queue since. ``last``: no match is
        expected any more, whatever it says. The bot is not taken out of the queue: it can
        have been paired again just now, and a leave could call that match off.
        """
        state = self._without_old_entry(wait, status, asked_at)["status"]
        if state == "error":
            return
        back = state in ("queued", "timed_out") and self._is_about(wait, status)
        if not back and not last:
            return
        with self._lock:
            if self._paired.get(wait.game) is not wait:
                return  # its match has come, or the agent joined again or left
            self._unpair(wait.game)
            note = (
                f"{NEVER_CAME_NOTE} The platform may have put your bot back in the {wait.game} "
                "queue for about a minute, so another match can still come. Call "
                "join_rated_queue to wait for another opponent."
            )
            self._tell(
                {
                    "status": "match_not_started",
                    "match_id": None,
                    "game_type": wait.game,
                    "note": note,
                }
            )

    def _tell(self, reply: dict[str, Any]) -> None:
        """Have the agent told, by the first tool that can. Caller holds the lock."""
        self._news[reply["game_type"]] = news = QueueNews(reply)
        self.on_never_came(news)

    def _forget_news(self, game: str) -> None:
        """The agent need not be told any more. Caller holds the lock."""
        news = self._news.pop(game, None)
        if news is not None:
            news.take()

    def _with_news(self, game: str, status: dict[str, Any]) -> dict[str, Any]:
        """``status`` as the agent gets it, with the news that ``game``'s match never started."""
        with self._lock:
            news = self._news.get(game)
        if status["status"] == "error" or news is None or not news.take():
            return status
        return {**status, "note": f"{NEVER_CAME_NOTE} {status['note']}"}

    def _not_coming(self, wait: _Wait) -> None:
        """The match that ``wait``'s join found is not expected any more."""
        if wait.found:
            wait.found, wait.deadline = False, wait.asked_end

    def _note_joined(self, wait: _Wait, joined: str) -> None:
        if wait.game == POKER and joined == "queued":
            self._poker_entered = self._clock()

    def _without_old_entry(
        self, wait: _Wait, status: dict[str, Any], asked_at: float
    ) -> dict[str, Any]:
        """``status``, but ``idle`` if all it shows is an entry from before the pairing.

        At poker a bot that joins while it waits can keep its old entry when it is paired.
        ``waiting_seconds`` tells when an entry was made, in whole seconds rounded down.
        """
        if wait.game != POKER or wait.paired_since is None or not self._is_about(wait, status):
            return status
        state, waiting = status["status"], status.get("waiting_seconds")
        if state in ("queued", "timed_out") and isinstance(waiting, int):
            earliest, latest = asked_at - waiting - 1, self._clock() - waiting
            old = latest < wait.join_sent or earliest <= wait.entered_before
        else:
            old = False
        if state in ("idle", "timed_out"):  # it is gone now: the next one is new
            wait.join_sent = wait.entered_before = -math.inf
        if not old:
            return status
        return {**status, "status": "idle", "position": None, "waiting_seconds": None}

    # -- helpers ----------------------------------------------------------------

    def _start(self, wait: _Wait, run: Callable[[_Wait], None], name: str) -> None:
        """Run ``wait``'s thread. Caller holds the lock."""
        thread = threading.Thread(target=run, args=(wait,), name=f"chipzen-mcp-{name}", daemon=True)
        self._threads = [t for t in self._threads if t.is_alive()] + [thread]
        wait.thread = thread
        thread.start()

    def _leave_soon(self, wait: _Wait) -> None:
        """Leave ``wait``'s queue in a thread, unless it was joined again. Caller holds the lock."""

        def run() -> None:
            with self._game_lock(wait.game):
                with self._lock:
                    again = wait.game in self._joined
                if not again:
                    self._leave(wait)

        thread = threading.Thread(target=run, name="chipzen-mcp-leave", daemon=True)
        self._threads = [t for t in self._threads if t.is_alive()] + [thread]
        thread.start()

    def _game_lock(self, game: str) -> threading.Lock:
        with self._lock:
            return self._game_locks.setdefault(game, threading.Lock())

    def _waited(self, wait: _Wait) -> dict[str, Any]:
        return {
            "waited_seconds": int(self._clock() - wait.started),
            "wait_minutes": wait.minutes,
        }

    def _leave(self, wait: _Wait, request: HttpRequest | None = None) -> dict[str, Any]:
        result = request_leave_rated_queue(
            self._config, game_type=wait.game, request=request or wait.request
        )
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

    def _note_lapse(self, wait: _Wait, state: str) -> None:
        """A bot in no queue was not paired if its entry had time to end unrenewed."""
        ended = self._clock() >= wait.joined + wait.entry_s
        if state == "idle" and wait.failures and wait.paired_since is None and ended:
            wait.entered = False

    def _until_renewal(self, wait: _Wait) -> float:
        return max(0.0, wait.joined + self._entry_lasts(wait) - self._clock())

    @staticmethod
    def _entry_lasts(wait: _Wait) -> float:
        """How old an entry may get. One at poker shorter than the margin: half its time."""
        if wait.game != POKER:
            return wait.entry_s / 2
        return max(wait.entry_s - RENEW_MARGIN_S, wait.entry_s / 2)

    @staticmethod
    def _is_passing(error: str) -> bool:
        return error in _PASSING or error.startswith("http_5")

    @staticmethod
    def _is_about(wait: _Wait, status: dict[str, Any]) -> bool:
        """Whether a ``status`` reply is about this queue: the platform reports only one."""
        return bool(status.get("game_type", POKER) == wait.game)
