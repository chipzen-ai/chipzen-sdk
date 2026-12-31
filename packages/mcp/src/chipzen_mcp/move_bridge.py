"""The bridge for move-list games (chess, Fog of War), beside poker's :class:`BridgeBot`.

It hands each turn to the same :class:`~chipzen_mcp.bridge.TurnRegistry`, and
differs from the poker bridge in three ways:

* the clock comes from each request (the move's free window and the bank left),
  because ``match_start`` only announces the window, and
  :mod:`chipzen_mcp.move_clock` gives each move its share of it;
* the fallback is a random legal move, because a player who sends nothing loses
  on time;
* the state it publishes is the game's own, cut to what
  :mod:`chipzen_mcp.payloads` lists, and the answer is one of
  ``state["legal_moves"]``.
"""

from __future__ import annotations

import logging
import random
import time
from collections.abc import Callable
from typing import Any, ClassVar

from chipzen import Action
from chipzen.chess_bot import MoveListBot

from chipzen_mcp.bridge import TurnRegistry, TurnSnapshot
from chipzen_mcp.game_check import is_check_match
from chipzen_mcp.games import MOVE_GAMES
from chipzen_mcp.move_clock import move_budget_ms
from chipzen_mcp.payloads import fields_of, show

logger = logging.getLogger("chipzen_mcp.move_bridge")

#: How long before a request's ``timeout_ms`` the bridge stops waiting for
#: ``act``. Shorter than poker's margin: with its bank spent, a player has only
#: the free window of each move, which can be a second.
MOVE_SAFETY_MARGIN_MS = 500


class MoveBridgeBot(MoveListBot):
    """A move-list bot whose moves come from the connected MCP agent.

    One per match. :func:`make_move_bridge` combines it with the SDK's bot class
    of the match's game, which supplies ``game_type`` and the state model.
    """

    #: The match's game, as in ``MOVE_GAMES``. It picks what the tools may show
    #: (:mod:`chipzen_mcp.payloads`); ``game_type`` is the SDK bot class's, which
    #: two games can share.
    match_game_type: ClassVar[str] = ""

    #: The SDK's own deadline, behind the bridge's. It only matters when the
    #: bridge's fallback is late itself.
    send_margin_ms = 300

    def __init__(
        self,
        registry: TurnRegistry,
        *,
        match_id: str = "",
        safety_margin_ms: int = MOVE_SAFETY_MARGIN_MS,
    ) -> None:
        """``match_id`` is the match this bot was made for.

        A process that restarts in mid-match is sent the pending request and no
        ``match_start``, so waiting for that frame would leave it without an id.
        """
        super().__init__()
        self._registry = registry
        self._match_id = match_id
        self._safety_margin_ms = safety_margin_ms

    # -- lifecycle hooks (SDK session thread) -------------------------------

    def on_match_start(self, match_info: dict) -> None:
        super().on_match_start(match_info)
        self._learn_match(match_info)

    def on_reconnected(self, message: dict) -> None:
        super().on_reconnected(message)
        self._learn_match(message)

    def _learn_match(self, message: dict) -> None:
        self._match_id = str(message.get("match_id") or self._match_id)
        if self._match_id:
            self._registry.match_started(self._match_id, game_type=self.match_game_type, began=True)

    def on_round_result(self, message: dict) -> None:
        shown = show(message.get("result"), fields_of(self.match_game_type).round_result)
        self._registry.record_round_result(self._match_id, shown)

    def on_match_end(self, results: dict) -> None:
        # A move still being waited for has no use any more. Without this its
        # thread would sit out the rest of the clock, a minute or more.
        self._registry.cancel_turn(self._match_id)
        shown = show(results, fields_of(self.match_game_type).match_end)
        if results.get("connection_lost") is True:
            shown["connection_lost"] = True  # the SDK's own mark, not the platform's
        self._registry.record_match_end(self._match_id, shown)

    # -- the decision itself ------------------------------------------------

    def choose_move(self, state: Any) -> str | Action:
        """Publish the turn, then block until ``act`` answers or its time runs out."""
        budget_ms = move_budget_ms(
            window_ms=state.clock.window_ms,
            bank_ms=state.clock.my_bank_ms,
            ply=state.ply,
            timeout_ms=state.timeout_ms,
            margin_ms=self._safety_margin_ms,
        )
        budget_s = budget_ms / 1000.0
        self._registry.match_started(
            self._match_id, game_type=self.match_game_type, turn_timeout_ms=state.timeout_ms
        )
        fields, sent = fields_of(self.match_game_type), state.to_state()
        now = time.time()
        pending = self._registry.publish_turn(
            TurnSnapshot(
                match_id=self._match_id,
                request_id=state.request_id,
                published_at=now,
                deadline_at=now + budget_s,
                state=fields.turn_state(sent),
                detail=fields.match_state_extra(sent),
            )
        )
        if not pending.event.wait(timeout=budget_s):
            return self._play_fallback(state, f"no act() within {budget_ms}ms")
        if pending.action is not None:
            return pending.action
        # Shutdown, the end of the match, or the SDK already sent a fallback:
        # nobody is waiting for this answer.
        logger.info("match %s: turn %s was withdrawn", self._match_id, state.request_id)
        return str(random.choice(state.legal_moves))

    def fallback_move(self, state: Any) -> str:
        """The SDK's own fallback: its deadline passed, or a move was rejected.

        Its deadline can pass although ``act`` was accepted, when the thread in
        :meth:`choose_move` wakes late. The agent's move is sent then.
        """
        return self._play_fallback(state, "the SDK asked for a move", sdk_asks=True)

    def on_decision_latency(self, latency_ms: float) -> None:
        """The SDK calls this when it has sent the answer to a turn."""
        self._registry.answer_sent(self._match_id)

    def _play_fallback(self, state: Any, why: str, *, sdk_asks: bool = False) -> str:
        """Every move played for the agent is picked here. The log never names it.

        Unless the turn is decided already: the registry's lock settles whether
        ``act`` or the fallback answers it, and that move is the one returned.
        """

        def pick(rejected: list[str]) -> str:
            moves = [m for m in state.legal_moves if m not in rejected]
            return str(random.choice(moves or state.legal_moves))

        move, is_new = self._registry.decide_fallback(
            self._match_id, state.request_id, pick, sdk_asks=sdk_asks
        )
        if is_new:
            logger.warning(
                "match %s: %s for turn %s; falling back to a random legal move",
                self._match_id,
                why,
                state.request_id,
            )
        return move


class PerhapsCheckBot(MoveBridgeBot):
    """The bridge of a match that may be the platform's check (:mod:`chipzen_mcp.game_check`).

    The match's first frame says which it is. At a check this bot answers each turn at
    once with the first legal move, and nothing of the match reaches the registry. Any
    other match is the agent's.
    """

    #: Asked once, with whether the match is a check: whether this server plays it.
    is_ours: Callable[[bool], bool]
    _ours: bool | None = None

    def _is_ours(self, is_check: bool = False) -> bool:
        if self._ours is None:
            self._ours = self.is_ours(is_check)
        return self._ours

    def on_match_start(self, match_info: dict) -> None:
        if self._is_ours(is_check_match(match_info)):
            MoveListBot.on_match_start(self, match_info)
        else:
            super().on_match_start(match_info)

    def on_reconnected(self, message: dict) -> None:
        if not self._is_ours():
            super().on_reconnected(message)

    def on_round_result(self, message: dict) -> None:
        if not self._is_ours():
            super().on_round_result(message)

    def on_match_end(self, results: dict) -> None:
        if self._ours is False:
            super().on_match_end(results)

    def choose_move(self, state: Any) -> str | Action:
        return str(state.legal_moves[0]) if self._is_ours() else super().choose_move(state)

    def fallback_move(self, state: Any) -> str:
        return str(state.legal_moves[0]) if self._is_ours() else super().fallback_move(state)

    def on_decision_latency(self, latency_ms: float) -> None:
        if not self._is_ours():
            super().on_decision_latency(latency_ms)


def make_move_bridge(
    game_type: str,
    registry: TurnRegistry,
    *,
    match_id: str = "",
    is_ours: Callable[[bool], bool] | None = None,
) -> MoveListBot:
    """A :class:`MoveBridgeBot` for one match of ``game_type`` (see ``MOVE_GAMES``).

    With ``is_ours`` it is a :class:`PerhapsCheckBot`.
    """
    game_bot = MOVE_GAMES[game_type]
    base = MoveBridgeBot if is_ours is None else PerhapsCheckBot
    bridge = type(f"{game_bot.__name__}Bridge", (base, game_bot), {"match_game_type": game_type})
    bot: Any = bridge(registry, match_id=match_id)
    if is_ours is not None:
        bot.is_ours = is_ours
    made: MoveListBot = bot
    return made
