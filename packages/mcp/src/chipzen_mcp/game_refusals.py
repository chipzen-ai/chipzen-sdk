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
#: the game asked for and ``{verify}`` the address of the platform's check of it.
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
        "The platform has no room for another {game} match now. Try again later.",
    ),
    "EXTAPI_GAME_NOT_REMOTE": (
        "game_not_open",
        "The platform does not take {game} here from remote bots. Trying again does not "
        "help. Ask challenge_house_bot for a {game} match against a Chipzen bot, or play "
        "another game.",
    ),
    "INVALID_GAME_TYPE": (
        "game_not_available",
        "The platform does not start {game} matches now. detail can name the games you "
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
        "detail names the bot that has not passed the platform's {game} check, which a "
        "rated match needs. If it is yours: keep this session connected and have your user "
        "send POST {verify} with the bot's token as the Bearer token. That plays a short "
        'check with your bot. When it answers "verified", try again. If it is the other '
        "bot, choose another opponent.",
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
        "A limit of your account is used up. detail says which one and when it resets. "
        "Don't try again before that.",
    ),
    "PENDING_CHALLENGE_CAP": (
        "too_many_outstanding",
        "Your account has too many open challenges, counted across all its bots. Wait until "
        "some are answered or expire (see list_remote_challenges), then try again.",
    ),
    "EXTAPI_AUTH_UNAVAILABLE": (
        "platform_unavailable",
        "The platform could not check your token because of a problem on its side. The "
        "token can be fine. Try again in a minute.",
    ),
}

_UNKNOWN = (
    "The platform refused this for a reason this server does not know. detail has the "
    "platform's words. Don't repeat the call in a loop: try once more in a few minutes, "
    "then tell your user."
)


def game_refusal(code: str | None, game: str, config: McpConfig) -> tuple[str, str] | None:
    """``(error, next step)`` for a refusal that is the same on every one of these calls."""
    known = _REFUSALS.get(code or "")
    if known is None:
        return None
    bot = config.bot_id or "<your bot id>"
    verify = f"{api_origin(config)}/api/external-api/bots/{bot}/games/{game}/verify"
    return known[0], known[1].format(game=game, verify=verify)


def retry_after_s(body: dict[str, Any]) -> int | None:
    """The body's ``retry_after_s``, or ``None`` if it is not a positive whole number."""
    seconds = body.get("retry_after_s")
    if not isinstance(seconds, int) or isinstance(seconds, bool):
        return None
    return seconds if seconds > 0 else None


def map_game_refusal(
    result: HttpResult,
    *,
    game: str,
    config: McpConfig,
    tool: str,
    otherwise: Callable[[HttpResult], dict[str, Any]],
) -> dict[str, Any]:
    """The tool payload of a refused ``tool`` call for ``game``.

    ``otherwise`` maps what these calls share with poker (a bad token, an offline
    bot, an endpoint that is not there).
    """
    code = result.body.get("error_code")
    known = game_refusal(code, game, config)
    if code == CODE_QUOTA_EXCEEDED:
        mapped = quota_exceeded_error(result, tool=tool)
    elif known is not None:
        mapped = _error(known[0], result, known[1])
    else:
        mapped = otherwise(result)
        if mapped["error"] == f"http_{result.status}":
            mapped = _error(mapped["error"], result, _UNKNOWN)
    mapped["game_type"] = game
    seconds = retry_after_s(result.body)
    if seconds is not None:
        mapped["retry_after_s"] = seconds
        mapped["note"] += f" You can try again in {seconds} seconds (retry_after_s), not earlier."
    return mapped
