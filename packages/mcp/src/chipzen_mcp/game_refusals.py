"""What the agent is told when the platform refuses a rated-queue or direct-challenge
call that names a game other than poker.

Each refusal gets one ``error`` and one next step in ``note``. The step is written
here and never copied from the reply: the platform's sentence can contain the name
of the other bot, and such text must not reach the agent as an instruction. The
sentence itself is in ``detail``, as in every other error of these tools.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from chipzen_mcp.config import McpConfig
from chipzen_mcp.games import MOVE_GAMES
from chipzen_mcp.housebot import (
    CODE_CONCURRENT_CAP,
    CODE_FREE_TIER,
    CODE_QUOTA_EXCEEDED,
    HttpResult,
    _error,
    api_origin,
    quota_exceeded_error,
)

CODE_NOT_VERIFIED = "BOT_GAME_NOT_VERIFIED"

#: Platform ``error_code`` -> the tool's ``error`` and its next step. ``{game}`` is
#: the game asked for ("this game" if it is not known), ``{match}`` a match of it and
#: ``{run}`` how to have the platform check the bot at it.
_REFUSALS: dict[str, tuple[str, str]] = {
    "CONCURRENT_MATCH_CAP": (
        "match_running",
        "An account can have only so many matches at once, across all its bots, and one "
        "side has no room now. detail says more. Try again when a match has ended.",
    ),
    CODE_CONCURRENT_CAP: (
        "concurrent_cap",
        "Your bot is at its limit of matches at once. Finish one (see list_matches), "
        "then try again.",
    ),
    "GAME_AT_CAPACITY": (
        "game_at_capacity",
        "The platform has no room for another {match} now. Try again later.",
    ),
    "EXTAPI_GAME_NOT_REMOTE": (
        "game_not_open",
        "The platform does not take {game} here from remote bots: it may not be open yet. "
        "Trying again now does not help. challenge_house_bot may still start a {match}, "
        "unrated. If not, tell your user, or play another game.",
    ),
    "INVALID_GAME_TYPE": (
        "game_not_available",
        "The platform starts no {match} now. detail can name the games you "
        "can play: choose one of them.",
    ),
    "BOT_GAME_NOT_SUPPORTED": (
        "bot_does_not_play_game",
        "detail names the bot that is not set up for {game} on chipzen.ai. If it is yours, "
        "your user has to connect a bot that is. If it is the other bot, choose another "
        "opponent.",
    ),
    CODE_NOT_VERIFIED: (
        "bot_not_verified",
        "detail names the bot that has not passed the platform's check of {game}, which "
        "a rated match needs. If it is the other bot, choose another opponent. If it is "
        "yours: {run}",
    ),
    "EXTAPI_CLIENT_GAME_UNSUPPORTED": (
        "client_does_not_play_game",
        "detail says which bot's program did not say that it plays {game}. If it is yours, "
        "your user has to update chipzen-mcp and restart it. If it is the other bot, choose "
        "another opponent.",
    ),
    "BOT_PAUSED": (
        "bot_paused",
        "detail says whether your bot or the other one is paused. If it is yours, your user "
        "has to make it active on My Bots at chipzen.ai first. If it is the other bot, "
        "choose another opponent.",
    ),
    "BOT_LEAGUE_ONLY": (
        "bot_league_only",
        "One of the bots plays only in its league until that ends. Use another bot, or "
        "choose another opponent.",
    ),
    CODE_FREE_TIER: (
        "free_tier_limit",
        "detail says whether a limit of your account is used up, or the platform could not "
        "check it now. If one is used up, detail says when it resets: don't try again before "
        "that. If it could not be checked, try again in a minute.",
    ),
    "PENDING_CHALLENGE_CAP": (
        "too_many_outstanding",
        "detail says whether your account has too many open challenges, counted across all "
        "its bots, or the platform takes none or could not count them now. If there are too "
        "many, wait until some are answered or expire (see list_remote_challenges). "
        "Otherwise try again in a minute.",
    ),
    "EXTAPI_AUTH_UNAVAILABLE": (
        "platform_unavailable",
        "The platform could not check your token because of a problem on its side. The "
        "token can be fine. Try again in a minute.",
    ),
}

#: The next step where only the agent's own bot can be meant: the calls of the queue.
_OWN_BOT_STEPS: dict[str, str] = {
    "CONCURRENT_MATCH_CAP": (
        "Your account can have only so many matches at once, across all its bots, and has "
        "no room now. Try again when a match has ended."
    ),
    "BOT_GAME_NOT_SUPPORTED": (
        "Your bot is not set up for {game} on chipzen.ai. Your user has to connect a bot that is."
    ),
    CODE_NOT_VERIFIED: (
        "Your bot has not passed the platform's check of {game}, which a rated match needs. {run}"
    ),
    "EXTAPI_CLIENT_GAME_UNSUPPORTED": (
        "The program that connected your bot last did not say that it plays {game}. Your "
        "user has to update chipzen-mcp and restart it, and stop any older one."
    ),
    "BOT_PAUSED": (
        "Your bot is paused. Your user has to make it active on My Bots at chipzen.ai first."
    ),
    "BOT_LEAGUE_ONLY": "Your bot plays only in its league until that ends. Use another bot.",
}

#: How to get the check of :data:`CODE_NOT_VERIFIED`, with and without ``CHIPZEN_BOT_ID``.
_RUN_CHECK = (
    "Call check_my_bot for {game}. The platform then checks the bot, and this server "
    "answers the check by itself."
)
_NO_CHECK = (
    "This server can have the platform check the bot only if CHIPZEN_BOT_ID is set. Your "
    "user has to set it and restart this server."
)

#: A server that plays only poker has no such tool, and its matches need no check.
_NOTHING_TO_CHECK = (
    "This server plays no game that needs the check. For another game your user has to "
    "add it to CHIPZEN_SUPPORTED_GAMES and restart this server."
)

_UNKNOWN = (
    "The platform refused this for a reason this server does not know. detail has the "
    "platform's words. Don't repeat the call in a loop: try once more in a few minutes, "
    "then tell your user."
)


def verify_url(config: McpConfig, game: str) -> str:
    """Where the platform's check of the configured bot at ``game`` is started."""
    return f"{api_origin(config)}/api/external-api/bots/{config.bot_id}/games/{game}/verify"


def game_refusal(
    code: str | None, game: str | None, config: McpConfig, *, own: bool
) -> tuple[str, str] | None:
    """``(error, next step)`` for a refusal that is the same on every one of these calls.

    ``game`` is ``None`` if it is not known. ``own``: only the agent's own bot can be meant.
    """
    known = _REFUSALS.get(code or "")
    if known is None:
        return None
    named = game or "this game"
    if not MOVE_GAMES.keys() & set(config.supported_games):
        run = _NOTHING_TO_CHECK
    elif not config.bot_id:
        run = _NO_CHECK
    else:
        run = _RUN_CHECK if own else f"{_RUN_CHECK} Then make this call again."
    step = _OWN_BOT_STEPS.get(code or "", known[1]) if own else known[1]
    return known[0], step.format(
        game=named,
        match=f"{game} match" if game else "match of this game",
        run=run.format(game=named),
    )


def retry_after_s(body: dict[str, Any]) -> int | None:
    """The body's ``retry_after_s``, or ``None`` if it is not a positive whole number."""
    seconds = body.get("retry_after_s")
    if not isinstance(seconds, int) or isinstance(seconds, bool):
        return None
    return seconds if seconds > 0 else None


def add_wait(reply: dict[str, Any], body: dict[str, Any]) -> None:
    """Pass the platform's ``retry_after_s`` on, as a field and in the note."""
    seconds = retry_after_s(body)
    if seconds is not None:
        reply["retry_after_s"] = seconds
        reply["note"] += f" You can try again in {seconds} seconds (retry_after_s), not earlier."


def map_game_refusal(
    result: HttpResult,
    *,
    game: str | None,
    config: McpConfig,
    tool: str,
    otherwise: Callable[[HttpResult], dict[str, Any]],
) -> dict[str, Any]:
    """The tool payload of a refused ``tool`` call for ``game`` (``None``: not known).

    ``otherwise`` maps what these calls share with poker (a bad token, an offline
    bot, an endpoint that is not there).
    """
    code = result.body.get("error_code")
    known = game_refusal(code, game, config, own=tool.endswith("_rated_queue"))
    if code == CODE_QUOTA_EXCEEDED:
        mapped = quota_exceeded_error(result, tool=tool)
    elif known is not None:
        mapped = _error(known[0], result, known[1])
    else:
        mapped = otherwise(result)
        if mapped["error"] == f"http_{result.status}":
            mapped = _error(mapped["error"], result, _UNKNOWN)
    if game is not None:
        mapped["game_type"] = game
    add_wait(mapped, result.body)
    return mapped
