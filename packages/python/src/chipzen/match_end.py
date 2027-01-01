"""The line a remote match logs when it ends: ``match <id>: ended, you won after 48 hands``.

The text says only what the ``match_end`` message makes certain
(``docs/protocol/TRANSPORT-PROTOCOL.md`` section 8.9). Without a usable result, or
when this bot's seat is not known, it is ``match <id>: ended``. The JavaScript and
Rust SDKs use the same words.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

logger = logging.getLogger("chipzen.external")

#: The longest text from the server that goes into the line, in characters.
MAX_TEXT = 80
#: A larger count is not believed, nor is a result with more seats than this.
_MAX_COUNT = 10**9
_MAX_SEATS = 100

#: The games in which level ranks are a tie. In another game, such as Big Bad
#: Bots, a match can also end without a result, and then the ranks are level too.
_TIE_GAMES = ("chess", "fogofwar")


def _clean(value: Any) -> str:
    """``value`` if it is a text, cut, with ``?`` for all but printable ASCII."""
    if not isinstance(value, str):
        return ""
    text = "".join(c if " " <= c <= "~" else "?" for c in value[: MAX_TEXT + 1])
    return text if len(text) <= MAX_TEXT else text[:MAX_TEXT] + "..."


def _count(value: Any) -> int | None:
    """``value`` if it is a whole number from 0 up."""
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= _MAX_COUNT:
        return None
    return value


def own_seat(message: Mapping[str, Any]) -> int | None:
    """This bot's seat, from a message that names it; ``None`` from any other.

    ``match_start`` and ``reconnected`` mark it in ``seats``. A new connection may
    get neither, but a ``turn_request`` always carries the seat of the bot it asks.
    """
    kind = message.get("type")
    if kind == "turn_request":
        return _count(message.get("seat"))
    seats = message.get("seats")
    if kind not in ("match_start", "reconnected") or not isinstance(seats, list):
        return None
    own = [s.get("seat") for s in seats if isinstance(s, dict) and s.get("is_self") is True]
    return _count(own[0]) if len(own) == 1 else None


def _by_seat(rows: Any, key: str) -> dict[int, int] | None:
    """``{seat: row[key]}``, or ``None`` if a row is unusable or a seat is there twice."""
    if not isinstance(rows, list) or not 2 <= len(rows) <= _MAX_SEATS:
        return None
    values: dict[int, int] = {}
    for row in rows:
        seat = _count(row.get("seat")) if isinstance(row, dict) else None
        value = _count(row.get(key)) if isinstance(row, dict) else None
        if seat is None or value is None or seat in values:
            return None
        values[seat] = value
    return values


def _places(end: Mapping[str, Any]) -> dict[int, int] | None:
    """Each seat's place, level seats sharing one; ``None`` if that is not certain."""
    by_order = "finishing_order" in end  # the poker games; the others send ranks
    if by_order:
        places = _by_seat(end["finishing_order"], "place")
    else:
        places = _by_seat(end.get("results"), "rank")
    if places is None:
        return None
    for place in places.values():
        if place != 1 + sum(other < place for other in places.values()):
            return None  # not a finishing order
    if not by_order:
        return places
    winner = _count(end.get("forfeit_winner_seat"))
    if len(places) == 2 and winner in places:
        return {seat: 1 if seat == winner else 2 for seat in places}
    stacks = _by_seat(end.get("results"), "final_stack")
    if stacks is None or stacks.keys() != places.keys():
        return None
    ranked = sorted(places, key=places.__getitem__)
    for ahead, seat in zip(ranked, ranked[1:]):
        if stacks[ahead] < stacks[seat]:
            return None
        if stacks[ahead] == stacks[seat] > 0:
            # Seats with the same chips are listed one after the other all the same.
            places[seat] = places[ahead]
    return places


def _result(end: Mapping[str, Any], seat: int | None, game_type: Any) -> str:
    """How the match went for ``seat``, with the word that joins it to "ended"."""
    places = _places(end)
    if places is None:
        return ""
    if all(place == 1 for place in places.values()):
        tie = "finishing_order" in end or game_type in _TIE_GAMES
        return " in a tie" if tie else " without a winner"
    if seat is None or seat not in places:
        return ""
    if len(places) > 2:
        return f", place {places[seat]} of {len(places)}"
    return ", you won" if places[seat] == 1 else ", you lost"


def _result_unknown(end: Mapping[str, Any]) -> bool:
    """True if the relay made the message itself, without a result.

    It closes this connection. The match may go on, or its real end may follow.
    """
    results = end.get("results")
    return end.get("source") == "gateway" and not (isinstance(results, list) and results)


def match_end_text(end: Mapping[str, Any], seat: int | None, game_type: Any = None) -> str:
    """What the line says after ``match <id>:``."""
    if _result_unknown(end):
        return "connection closed by the server, result not known"
    reason, status = end.get("reason"), end.get("terminal_status", "completed")
    code = _clean(end.get("error_code"))
    why = f" ({code})" if code else ""
    if reason == "cancelled":
        return f"cancelled{why}"
    if reason == "error" or status == "error":
        text = f"ended with an error{why}"
    elif status == "abandoned":
        text = "ended (abandoned)"
    else:
        text = "ended" + (_result(end, seat, game_type) if status == "completed" else "")
    hands = _count(end.get("total_hands_played"))
    if hands is not None:
        text += f" after {hands} hand{'' if hands == 1 else 's'}"
    return text


class MatchEndLog:
    """Logs the end of each match once. One per ``run_external_bot`` call."""

    def __init__(self) -> None:
        # The lobby can offer a match again that is over, and the server then
        # says once more that it ended.
        self._told: set[str] = set()

    def tell(self, match_id: str, end: Any, seat: int | None, game_type: Any = None) -> None:
        """Log that ``match_id`` ended with the message ``end``. Never raises."""
        try:
            if match_id in self._told:
                return
            try:
                if not _result_unknown(end):
                    self._told.add(match_id)
                text = match_end_text(end, seat, game_type)
            except Exception:  # noqa: BLE001 - a message nobody thought of
                text = "ended"
            logger.info("match %s: %s", _clean(str(match_id)), text)
        except Exception:  # noqa: BLE001 - the line is an extra; the match is played
            pass
