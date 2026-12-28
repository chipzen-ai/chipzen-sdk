"""The move-list games this bridge can play beside poker.

A move-list game asks one thing each turn: pick one of ``state.legal_moves``.
:class:`chipzen_mcp.move_bridge.MoveBridgeBot` plays every one of them the same
way, so adding a game is one row here: its ``game_type`` and the SDK's bot
class for it (a :class:`chipzen.chess_bot.MoveListBot`, whose state model has
``request_id``, ``timeout_ms``, ``ply``, ``clock``, ``legal_moves`` and
``to_state()``). It also needs its row in
:data:`chipzen_mcp.payloads.GAME_FIELDS`: without one the tools show nothing of
the game.
"""

from __future__ import annotations

from typing import Any

from chipzen import ChessBot, FogOfWarBot

# ``type[Any]`` because mypy refuses an abstract class for a ``type[MoveListBot]``.
MOVE_GAMES: dict[str, type[Any]] = {"chess": ChessBot, "fogofwar": FogOfWarBot}

#: Said wherever a match of one of these games is on its way.
OWN_CLOCK_NOTE = (
    "This game has its own clock: each turn's remaining_ms is the time you have for that move."
)


def clock_note(game: str) -> str:
    """:data:`OWN_CLOCK_NOTE` to follow a sentence, or nothing for a game without one."""
    return f" {OWN_CLOCK_NOTE}" if game in MOVE_GAMES else ""


def rated_word(rated: object) -> str:
    """How to name a match: "rated" only if the platform said so."""
    return "a rated" if rated is True else "an unrated"


#: The start of what the agent is told of a match that its bot was never called to.
NEVER_CAME_NOTE = (
    "The match that join_rated_queue found for you never started. Nothing was played, and it "
    "is not a loss."
)


def not_started_note(queues_left: list[str]) -> str:
    """What the agent is told of a match that was called off before it started.

    ``queues_left``: the rated queues the bot is not in any more because of it.
    """
    note = (
        "This match never started, because the other side did not join it. Nothing was "
        "played, and it is not a loss."
    )
    if queues_left:
        note += (
            f" Your bot is not in the {' or '.join(queues_left)} queue any more. Call "
            "join_rated_queue to wait for another opponent."
        )
    return note
