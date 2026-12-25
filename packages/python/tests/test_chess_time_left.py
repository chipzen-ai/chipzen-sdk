"""``state.time_left_ms()`` in chess and Fog of War, and the guide's search that uses it."""

from __future__ import annotations

import dataclasses
import re
import time
import types
from pathlib import Path

import pytest
import test_chess
import test_fogofwar

import chipzen.chess
import chipzen.client
import chipzen.fogofwar
from chipzen import ChessBot, FogOfWarBot
from chipzen.chess import parse_chess_turn_request
from chipzen.fogofwar import parse_fogofwar_turn_request

GUIDE = Path(__file__).parents[3] / "docs" / "CHESS-BOTS.md"
GAMES = pytest.mark.parametrize(
    ("game", "parse", "base"),
    [
        (test_chess, parse_chess_turn_request, ChessBot),
        (test_fogofwar, parse_fogofwar_turn_request, FogOfWarBot),
    ],
    ids=["chess", "fogofwar"],
)


@GAMES
def test_it_counts_down_and_never_goes_below_zero(game, parse, base, monkeypatch):
    now = [1000.0]
    fake = types.SimpleNamespace(monotonic=lambda: now[0])
    monkeypatch.setattr(chipzen.chess, "time", fake)
    monkeypatch.setattr(chipzen.fogofwar, "time", fake)
    state = parse(game._with_clock(game._requests()[0], 1000, 2000))
    assert state.time_left_ms() == 3000
    now[0] += 0.25
    assert state.time_left_ms() == 2750
    assert dataclasses.replace(state, seat=0).time_left_ms() == 2750
    now[0] += 60
    assert state.time_left_ms() == 0


@GAMES
def test_the_arrival_time_is_not_part_of_the_state(game, parse, base):
    request = game._requests()[0]
    state = parse(request)
    later = dataclasses.replace(state, _arrived_at=1.0)
    assert later == state
    assert later.to_state() == request["state"]
    assert "arrived" not in repr(later)


@GAMES
async def test_in_a_match_it_counts_from_the_arrival(game, parse, base, monkeypatch):
    """Also in ``fallback_move`` after a rejected answer."""
    left: list[int] = []

    def slow_parse(message):
        time.sleep(0.05)  # time between the arrival and the call
        return parse(message)

    class Bot(base):
        def choose_move(self, state):
            left.append(state.time_left_ms())
            return state.legal_moves[1]

        def fallback_move(self, state):
            left.append(state.time_left_ms())
            return state.legal_moves[0]

    monkeypatch.setattr(chipzen.client, parse.__name__, slow_parse)
    request = game._with_clock(game._requests()[0], 1000, 2000)
    await game._play(Bot(), game._session(request, game._rejection(request)))
    assert len(left) == 2
    assert 0 < left[0] <= 2950
    assert 0 < left[1] <= 2900


async def test_the_guides_search_stops_in_time_and_keeps_the_bank(caplog):
    (code,) = re.findall(r"```python\n([^`]+class TimedSearch[^`]+)```", GUIDE.read_text("utf-8"))
    names: dict = {}
    exec(code, names)  # noqa: S102 - our own guide
    scored: list[str] = []

    class Slow(names["TimedSearch"]):
        def score(self, state, move):
            scored.append(move)
            time.sleep(0.03)
            return len(scored)  # the last one scored is the best

    request = test_chess._with_clock(test_chess._requests()[0], 400, 5000)
    legal = request["state"]["legal_moves"]
    assert len(legal) * 30 > 400  # it cannot score them all in the window
    started = time.monotonic()
    ws, _ = await test_chess._play(Slow(), test_chess._session(request))
    assert time.monotonic() - started < 0.4
    assert 0 < len(scored) < len(legal)
    assert test_chess._moves_sent(ws) == [scored[-1]]
    assert "sending" not in caplog.text  # no fallback
