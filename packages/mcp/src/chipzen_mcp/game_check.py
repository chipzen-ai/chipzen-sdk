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

import threading
import time
import urllib.error
from collections.abc import Callable, Mapping
from typing import Any

from chipzen_mcp.config import McpConfig
from chipzen_mcp.game_refusals import map_game_refusal, verify_url
from chipzen_mcp.housebot import HttpResult, _error, response_request_id

#: The ``participant_id`` this bot has in the platform's check match.
CHECK_SEAT = "smoke-hero"

#: How long the request may take. The platform answers after 75 s at the latest, and its
#: answer has the reason, so this is longer.
CHECK_TIMEOUT_S = 90.0

#: Joined to a reply that followed a passed check. It speaks of the program only.
PASSED_NOTE = (
    "Your bot had not passed the platform's {game} check, so this server ran it and "
    "answered it by itself. It passed. It only shows that the program can play {game}."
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
        "again in an hour.",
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


class GameCheck:
    """The checks one session has asked for. Safe to use from any thread."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._busy = threading.Lock()
        self._lock = threading.Lock()
        #: The game of the check that can still be running, and until when.
        self._running: tuple[str, float] | None = None
        self._passed: set[str] = set()

    def may_be_running(self, game: str) -> bool:
        with self._lock:
            return (
                self._running is not None
                and self._running[0] == game
                and self._clock() < self._running[1]
            )

    def passed(self, game: str) -> bool:
        """Whether a check run by this session has passed."""
        with self._lock:
            return game in self._passed

    def run(self, config: McpConfig, game: str, request: Any = None) -> dict[str, Any] | None:
        """Have the platform check the bot at ``game``, once: ``None`` if it passed.

        Otherwise the tool's error. Blocks until the platform has its verdict.
        """
        if not self._busy.acquire(blocking=False):
            return {
                "status": "error",
                "error": "check_running",
                "game_type": game,
                "note": "The platform is checking your bot already. Try again in a minute.",
            }
        try:
            # Only a verdict ends this early. After any other answer the match of the
            # check could still arrive.
            with self._lock:
                self._running = (game, self._clock() + CHECK_TIMEOUT_S)
            failure = _ask(config, game, request)
            with self._lock:
                if failure is None:
                    self._passed.add(game)
                if failure is None or failure["error"] == "check_failed":
                    self._running = None
            return failure
        finally:
            self._busy.release()


def _ask(config: McpConfig, game: str, request: Any) -> dict[str, Any] | None:
    # matchmaking imports the bridge, which imports this module.
    from chipzen_mcp.matchmaking import _headers, _network_error, _urllib_request

    url = verify_url(config, game)
    try:
        if request is None:
            result = _urllib_request("POST", url, _headers(config), {}, timeout_s=CHECK_TIMEOUT_S)
        else:
            result = request("POST", url, _headers(config), {})
    except (OSError, urllib.error.URLError) as exc:
        failed = _network_error(url, exc)
        failed["game_type"] = game
        failed["note"] += f". The platform's {game} check has no answer yet. Try once more."
        return failed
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
                "what it got. Don't try again: tell your user to update chipzen-mcp and "
                "chipzen-bot and restart this server."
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
