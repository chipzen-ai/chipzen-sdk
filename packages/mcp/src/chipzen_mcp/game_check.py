"""The platform's check that a bot can play a game, run and answered by this server.

A rated match at a game other than poker needs a bot that has passed the platform's
check of that game. ``POST /api/external-api/bots/{bot_id}/games/{game}/verify`` starts
it: the platform sends the bot a short match, and answers the request when that is over.

The check asks whether the program can answer the game's requests in time. It says
nothing about how well anybody plays. So this server answers it by itself, and the
agent never sees a turn of it.

How the check's match is told from a real one, all of which must hold:

* this server has asked for a check of that game and it can still be running;
* the match is unrated;
* its ``match_start`` puts this bot on the seat :data:`CHECK_SEAT`. The seats of real
  matches have ids that the platform makes for each match, never this one.

A match that is not told apart this way is played by the agent, like every other.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections.abc import Callable, Mapping
from typing import Any

from chipzen_mcp.config import McpConfig
from chipzen_mcp.game_refusals import map_game_refusal, verify_url
from chipzen_mcp.housebot import NETWORK_ERRORS, HttpResult, _error, response_request_id

logger = logging.getLogger("chipzen_mcp.game_check")

#: The ``participant_id`` this bot has in the platform's check match.
CHECK_SEAT = "smoke-hero"

#: How long the request may take. The platform answers after 75 s at the latest, and its
#: answer has the reason, so this is longer.
CHECK_TIMEOUT_S = 90.0

#: How long a verdict is kept. The platform allows only a few checks an hour.
VERDICT_KEPT_S = 15 * 60.0

#: How long an outcome is kept for a call when the one that asked had to answer before.
OUTCOME_KEPT_S = 120.0

#: The platform can report a broken connection before this side has noticed it.
LOST_CONNECTION_GRACE_S = 2.0

#: The platform's answer when the bot's connection broke during the check. Nothing was
#: recorded, and an earlier pass stands.
CONNECTION_LOST_CODE = "EXTAPI_VERIFY_CONNECTION_LOST"

#: Joined to a reply that followed a passed check. It speaks of the program only.
PASSED_NOTE = (
    "This server had the platform check that your bot's program can play {game}, and "
    "answered the check by itself. It passed. That says nothing about how you play."
)

#: Platform ``error_code`` -> the tool's ``error`` and its next step.
_FAILURES: dict[str, tuple[str, str]] = {
    "EXTAPI_VERIFY_NO_CLIENT": (
        "check_not_finished",
        "The platform's {game} check did not finish in time, and nothing was recorded. See "
        "in get_status that lobby_connected is true, then try once more.",
    ),
    "EXTAPI_DISPATCH_FAILED": (
        "check_not_finished",
        "The platform's {game} check broke off on its side, and nothing was recorded. Try "
        "once more in a few minutes, then tell your user.",
    ),
    "EXTAPI_VERIFY_RATE_LIMITED": (
        "check_limit",
        "The platform runs only a few checks of a bot each hour, and they are used up. Try "
        "again later: in an hour at the latest there is room for one.",
    ),
    "EXTAPI_GAME_NOT_DECLARED": (
        "bot_does_not_play_game",
        "Your bot is not set up for {game} on chipzen.ai. Your user has to connect a bot that is.",
    ),
    "EXTAPI_BOT_NOT_FOUND": (
        "unauthorized",
        "CHIPZEN_BOT_ID is not the bot of CHIPZEN_EXTBOT_TOKEN. Your user has to correct "
        "one of them.",
    ),
    "EXT_BOT_OFFLINE": (
        "bot_offline",
        "The platform's {game} check needs your bot in the lobby. Wait until get_status "
        "says lobby_connected: true, then try again.",
    ),
}


def is_check_match(match_start: Mapping[str, Any]) -> bool:
    """Whether a ``match_start`` is that of the platform's check."""
    seats = match_start.get("seats")
    return any(
        isinstance(seat, Mapping)
        and seat.get("is_self") is True
        and seat.get("participant_id") == CHECK_SEAT
        for seat in (seats if isinstance(seats, list) else [])
    )


def _nobody() -> bool:
    return False


class _Run:
    """One check, in its own thread."""

    def __init__(self, game: str) -> None:
        self.game = game
        self.done = threading.Event()
        self.failure: dict[str, Any] | None = None
        #: Whether a tool call has had the outcome.
        self.told = False
        self.ended = 0.0
        #: The matches that can be this check's, and whether one lost its connection.
        self.matches: set[str] = set()
        self.lost = threading.Event()


class GameCheck:
    """The checks one session has asked for. Safe to use from any thread.

    One check runs at a time, in a thread of its own, so that a tool call can answer
    before it is over. Its outcome is then kept for the next call. Nothing but a tool
    call that still waits ever acts on it.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        #: The check that runs, or ran last.
        self._run: _Run | None = None
        #: The game of the check whose match can still come, and until when.
        self._running: tuple[str, float] | None = None
        #: The verdicts, by game: ``None`` for a pass, or the failure; and until when.
        self._verdicts: dict[str, tuple[dict[str, Any] | None, float]] = {}
        #: The games whose last check ended with a lost connection.
        self._lost: set[str] = set()
        #: The refusal of a bot whose checks are used up, and until when it holds.
        self._limit: tuple[dict[str, Any], float] | None = None

    def may_be_running(self, game: str) -> bool:
        with self._lock:
            return (
                self._running is not None
                and self._running[0] == game
                and self._clock() < self._running[1]
            )

    def passed(self, game: str) -> bool:
        """Whether a check run by this session has passed a short time ago."""
        with self._lock:
            verdict = self._verdicts.get(game)
            return verdict is not None and verdict[0] is None and self._clock() < verdict[1]

    def expect(self, match_id: str) -> None:
        """``match_id`` can be the match of the check that runs."""
        with self._lock:
            if self._run is not None:
                self._run.matches.add(match_id)

    def connection_lost(self, match_id: str) -> None:
        """This side saw the connection of ``match_id`` break."""
        with self._lock:
            if self._run is not None and match_id in self._run.matches:
                self._run.lost.set()

    def run(
        self,
        config: McpConfig,
        game: str,
        request: Any = None,
        *,
        wait_s: float = CHECK_TIMEOUT_S,
        given_up: Callable[[], bool] = _nobody,
        again: bool = False,
    ) -> dict[str, Any] | None:
        """Have the platform check the bot at ``game``: ``None`` if it passed.

        Otherwise the tool's error. Waits up to ``wait_s`` for the verdict, or until
        ``given_up``. The check then goes on, and its outcome is for the next call. A
        verdict is kept for ``VERDICT_KEPT_S``: a failed check is not run again before,
        unless ``again``. Nothing is asked before the platform's ``retry_after_s``.
        """
        with self._lock:
            run = self._run
            if run is not None and not run.done.is_set():
                if run.game != game:
                    return _still_running(run.game)
            elif (
                run is not None
                and run.game == game
                and not run.told
                and self._clock() < run.ended + OUTCOME_KEPT_S
            ):
                pass  # it ended after the call that asked for it had answered
            else:
                now = self._clock()
                failure, until = self._verdicts.get(game, (None, 0.0))
                if failure is not None and now < until and not again:
                    minutes = max(1, round((until - now) / 60))
                    return {
                        **failure,
                        "note": f"{failure['note']} This is the outcome of a check that was "
                        f"run before. This server runs no new one by itself for {minutes} "
                        "minutes. check_my_bot runs one now.",
                    }
                if self._limit is not None and now < self._limit[1]:
                    seconds = math.ceil(self._limit[1] - now)
                    return {
                        **self._limit[0],
                        "game_type": game,
                        "retry_after_s": seconds,
                        "note": "The platform runs only a few checks of a bot each hour, and "
                        f"they are used up. Try again in {seconds} seconds (retry_after_s), "
                        "not earlier.",
                    }
                # However this one ends, the platform's own record may change with it.
                self._verdicts.pop(game, None)
                run = self._run = _Run(game)
                # Only a verdict ends this early. After any other answer the match of
                # the check could still arrive.
                self._running = (game, self._clock() + CHECK_TIMEOUT_S)
                threading.Thread(
                    target=self._ask,
                    args=(run, config, request),
                    name="chipzen-mcp-game-check",
                    daemon=True,
                ).start()
        end = time.monotonic() + wait_s
        while not run.done.wait(min(0.05, max(0.0, end - time.monotonic()))):
            if given_up():
                return {**_still_running(game), "error": "given_up"}
            if time.monotonic() >= end:
                return _still_running(game)
        run.told = True
        return run.failure

    def _ask(self, run: _Run, config: McpConfig, request: Any) -> None:
        game = run.game
        try:
            failure = _ask(config, game, request)
        except Exception as exc:
            logger.exception("the check of the bot at %s broke off", game)
            failure = _no_answer(game, f"{type(exc).__name__}: {exc}.")
        # A platform without a code of its own for it reports a connection that broke as a
        # failed check.
        lost = failure is not None and failure.get("server_error_code") == CONNECTION_LOST_CODE
        broke = lost or (
            failure is not None
            and failure["error"] == "check_failed"
            and "handler exception" in str(failure.get("detail"))
            and run.lost.wait(LOST_CONNECTION_GRACE_S)
        )
        with self._lock:
            verdict = lost or failure is None or failure["error"] == "check_failed"
            if verdict:
                self._running = None
            if broke:
                assert failure is not None
                first = game not in self._lost
                self._lost.add(game)
                failure = {**failure, "error": "check_connection_lost", "note": _lost_note(first)}
                verdict = not first
            elif verdict:
                self._lost.discard(game)
            if verdict:
                self._verdicts[game] = (failure, self._clock() + VERDICT_KEPT_S)
            if failure is not None and failure["error"] == "check_limit":
                seconds = failure.get("retry_after_s")
                if seconds:
                    self._limit = (failure, self._clock() + seconds)
            run.failure = failure
            run.ended = self._clock()
        run.done.set()


def _lost_note(first: bool) -> str:
    return "The connection broke during the platform's check, so your bot did not pass it. " + (
        "Your program is not at fault. Try once more."
        if first
        else "That was the second time in a row: tell your user to look at the network."
    )


def _still_running(game: str) -> dict[str, Any]:
    return {
        "status": "error",
        "error": "check_running",
        "game_type": game,
        "note": (
            f"The platform is checking your bot at {game}, and this server answers the check. "
            "This call has not joined, challenged or accepted anything, and will not do so "
            "when the check ends. Nor will an earlier call that has already answered or was "
            "cancelled. Make your call again in about 30 seconds."
        ),
    }


def _no_answer(game: str, reason: str) -> dict[str, Any]:
    return {
        "status": "error",
        "error": "network",
        "game_type": game,
        "detail": reason,
        "note": f"The platform's {game} check gave no answer: {reason} Try once more.",
    }


def _ask(config: McpConfig, game: str, request: Any) -> dict[str, Any] | None:
    # matchmaking imports the bridge, which imports this module.
    from chipzen_mcp.matchmaking import _headers, _network_error, limited

    url = verify_url(config, game)
    try:
        result = limited(request, CHECK_TIMEOUT_S)("POST", url, _headers(config), {})
    except NETWORK_ERRORS as exc:
        return _no_answer(game, f"{_network_error(url, exc)['note']}.")
    if result.status == 200 and result.body.get("status") == "verified":
        return None
    if result.status == 200 and result.body.get("status") == "failed":
        return {
            "status": "error",
            "error": "check_failed",
            "game_type": game,
            "request_id": response_request_id(result),
            "detail": result.body.get("detail"),
            "note": (
                f"Your bot did not pass the platform's {game} check. This server answered it, "
                "so the fault is not in your play. detail has what the platform expected and "
                "what it got. Tell your user to update chipzen-mcp and chipzen-bot and "
                "restart this server."
            ),
        }
    return map_game_refusal(
        result,
        game=game,
        config=config,
        tool="join_rated_queue",
        otherwise=lambda r: _failure(r, game),
    )


def _failure(result: HttpResult, game: str) -> dict[str, Any]:
    error, note = _FAILURES.get(
        str(result.body.get("error_code")),
        (
            "check_not_available",
            "The platform did not run its {game} check. Don't repeat the call in a loop: try "
            "once more in a few minutes, then tell your user.",
        ),
    )
    return _error(error, result, note.format(game=game))
