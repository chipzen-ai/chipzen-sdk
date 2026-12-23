"""The move-list games this bridge can play beside poker.

A move-list game asks one thing each turn: pick one of ``state.legal_moves``.
:class:`chipzen_mcp.move_bridge.MoveBridgeBot` plays every one of them the same
way, so adding a game is one row here: its ``game_type`` and the SDK's bot
class for it (a :class:`chipzen.chess_bot.MoveListBot`, whose state model has
``request_id``, ``timeout_ms``, ``ply``, ``clock``, ``legal_moves`` and
``to_state()``).
"""

from __future__ import annotations

from typing import Any

from chipzen import ChessBot

# ``type[Any]`` because mypy refuses an abstract class for a ``type[MoveListBot]``.
MOVE_GAMES: dict[str, type[Any]] = {"chess": ChessBot}
