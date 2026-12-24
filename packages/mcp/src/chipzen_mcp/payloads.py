"""What the tools may show of a move-list game: one row per game.

A game can hold information its player must not see, so nothing the platform
sends is shown unless this table lists it. The bridge drops everything else
before the registry stores it, which covers every tool that reads the registry.
A game with no row shows nothing. Poker has its own bridge and is not covered.

**To add a game**, add its row to :data:`GAME_FIELDS`. A name is a path:
``clock.my_bank_ms`` is that key inside ``clock``, a list is walked through
(``results.rank`` is the ``rank`` of every entry), and ``*`` stands for any key
(``pieces.*``). An object is only shown through the names inside it, so a new
field in one stays hidden too.

``tests/test_payloads.py`` fails for a field on the wire that its row neither
shows nor withholds, and for anything a tool returns that is not listed.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

#: Keys of every frame, on no tool: the bridge files frames by match itself.
FRAME_KEYS = frozenset({"type", "match_id", "seq", "server_ts"})

_NOTHING = object()


def show(value: Any, names: frozenset[str]) -> dict[str, Any]:
    """A copy of the object ``value`` with only what ``names`` lists."""
    picked = _pick(value, names, listed=False)
    return picked if isinstance(picked, dict) else {}


def _pick(value: Any, names: frozenset[str], *, listed: bool) -> Any:
    if isinstance(value, Mapping):
        picked = {}
        for key, child in value.items():
            inside = frozenset(
                name[len(start) :]
                for start in (f"{key}.", "*.")
                for name in names
                if name.startswith(start)
            )
            shown = _pick(child, inside, listed=key in names or "*" in names)
            if shown is not _NOTHING:
                picked[key] = shown
        return picked if names else _NOTHING
    if isinstance(value, (list, tuple)):
        items = [_pick(item, names, listed=listed) for item in value]
        return [i for i in items if i is not _NOTHING] if listed or names else _NOTHING
    return value if listed else _NOTHING


@dataclass(frozen=True)
class GameFields:
    """The fields of one game that the tools may show. The default is none."""

    #: Of ``turn_request.state``, in every tool that shows a turn.
    turn: frozenset[str] = frozenset()
    #: Of ``turn_request.state``, only in ``get_match_state``.
    match_state: frozenset[str] = frozenset()
    #: Not on the wire: computed here, for every tool that shows a turn. The
    #: function gets the whole state, so it must not reveal what is withheld.
    computed: Mapping[str, Callable[[Mapping[str, Any]], Any]] = field(default_factory=dict)
    #: Of ``round_result.result``.
    round_result: frozenset[str] = frozenset()
    #: Of ``match_end``.
    match_end: frozenset[str] = frozenset()
    #: On the wire and on no tool, on purpose. Has no effect here: it tells the
    #: test that somebody looked at the field.
    withheld: frozenset[str] = frozenset()

    def turn_state(self, state: Mapping[str, Any]) -> dict[str, Any]:
        """The ``state`` of a turn."""
        return {
            **show(state, self.turn),
            **{name: compute(state) for name, compute in self.computed.items()},
        }

    def match_state_extra(self, state: Mapping[str, Any]) -> dict[str, Any]:
        """What ``get_match_state`` adds to :meth:`turn_state`."""
        return show(state, self.match_state)


def _last_move(state: Mapping[str, Any]) -> str | None:
    moves = state["moves"]
    return moves[-1] if moves else None


#: ``turn_request.state`` keys every game carries for poker's sake
#: (LAYER2-COMMON); a move-list game always sends them empty.
_POKER_KEYS = frozenset(
    {
        "board",
        "your_hole_cards",
        "pot",
        "to_call",
        "min_raise",
        "max_raise",
        "your_stack",
        "opponent_stacks",
    }
)

#: ``match_end`` of a move-list game (TRANSPORT-PROTOCOL section 8.9).
_MATCH_END = frozenset(
    {
        "reason",
        "source",
        "error_code",
        "error_message",
        "results.seat",
        "results.participant_id",
        "results.rank",
        "results.score",
        *(
            f"results.bot_errors.{key}"
            for key in ("reason", "kind", "code", "step", "phase", "ply", "deadline_ms", "message")
        ),
    }
)

_CLOCK = frozenset({"clock.window_ms", "clock.my_bank_ms", "clock.opp_bank_ms"})

#: One row per game of :data:`chipzen_mcp.games.MOVE_GAMES`.
GAME_FIELDS: dict[str, GameFields] = {
    "chess": GameFields(
        turn=_CLOCK | {"side", "ply", "fen", "legal_moves"},
        match_state=frozenset({"start_fen", "moves"}),
        computed={"last_move": _last_move},
        match_end=_MATCH_END,
        withheld=_POKER_KEYS | {"phase", "call", "variant"},
    ),
    # The player's own view. The platform sends no ``fen``, ``moves`` or seed at
    # this game, and none may be listed here: they are what the fog hides. That
    # is also why there is no ``last_move``.
    "fogofwar": GameFields(
        turn=_CLOCK | {"side", "ply", "visible", "pieces.*", "castling", "legal_moves"},
        match_state=frozenset({"start_fen", "my_moves"}),
        match_end=_MATCH_END,
        withheld=_POKER_KEYS | {"phase", "call", "variant"},
    ),
}


def fields_of(game_type: str) -> GameFields:
    """The row of ``game_type``; a game without one shows nothing."""
    return GAME_FIELDS.get(game_type, GameFields())
