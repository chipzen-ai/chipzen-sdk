"""The one line a remote match logs when it ends (``chipzen.match_end``).

``packages/common/match_end_cases.json`` holds the messages and their lines; the
JavaScript and Rust tests read it too. The matches here run over real sockets.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any

import pytest
from fake_remote_platform import TOKEN, ChessMatch, FakeRemotePlatform, Match

import chipzen.external as external
from chipzen import Action, Bot, RetryPolicy, run_external_bot
from chipzen.match_end import MatchEndLog, match_end_text, own_seat

SHARED = json.loads(
    (Path(__file__).parents[2] / "common" / "match_end_cases.json").read_text("utf-8")
)
CASES = {case["name"]: case for case in SHARED["cases"]}
SHAPES = {"draw27": "27tripledraw", "ofc": "pineapple"}
#: Real messages of every game, plus some that a broken server could send.
PLAYED = [
    *(name for name in CASES if name.partition(":")[0] in ("poker", "draw27", "ofc")),
    *(name for name in CASES if name.partition(":")[0] in ("chess", "fogofwar", "bigbadbots")),
    "cancelled",
    "server error",
    "no results",
    "nothing in it",
    "results is a list of junk",
    "results is a text",
    "finishing_order is an object",
    "total_hands_played is a huge number",
    "terminal_status is an object",
    "reason is a list of junk",
    "control characters in a code",
]


@pytest.fixture(autouse=True)
def _quick_lobby(monkeypatch):
    """The lobby notices at once that the last match is over."""
    monkeypatch.setattr(external, "_LOBBY_RECV_TIMEOUT_S", 0.02)


@pytest.mark.parametrize("name", CASES)
def test_every_shared_case_has_its_line(name):
    case = CASES[name]
    assert match_end_text(case["end"], case["seat"], case["game_type"]) == case["text"]


@pytest.mark.parametrize("case", SHARED["seats"], ids=lambda case: json.dumps(case["message"]))
def test_the_seat_a_message_names(case):
    assert own_seat(case["message"]) == case["seat"]


class _Bot(Bot):
    def decide(self, state):
        return Action.fold()


class _EndMatch(Match):
    """``match_start`` (lost with its connection if ``cut``), then ``end``."""

    def __init__(
        self,
        match_id: str,
        end: dict[str, Any],
        *,
        game_type: str | None = None,
        seat: int | None = 1,
        cut: bool = False,
        wait: asyncio.Event | None = None,
    ) -> None:
        super().__init__(match_id)
        self._end, self._seat, self._cut, self._wait = end, seat, cut, wait
        if game_type is not None:
            self.game_type = game_type
            self.matched_extra = {"game_type": game_type}
            shape = SHAPES.get(game_type, game_type)
            game = {"game_type": game_type, "variant": game_type, "state_shape": shape}
            self.hello_extra = {"game": game}

    async def play(self, seat) -> None:
        if self.connects == 1:
            seats = [{"seat": s, "is_self": s == self._seat} for s in range(6)]
            await seat.send({"type": "match_start", "seats": seats})
            if self._cut:
                await asyncio.sleep(0.1)
                await seat.cut()
        if self._wait is not None:
            await self._wait.wait()
        await seat.send({**self._end, "type": "match_end"})


async def _run(matches, scripts=None, **kwargs) -> list[dict]:
    async with FakeRemotePlatform(matches, scripts) as platform:
        kwargs.setdefault("max_matches", len(matches))
        results = await asyncio.wait_for(
            run_external_bot(
                _Bot,
                url=platform.lobby_url,
                token=TOKEN,
                supported_games=["poker", "draw27", "ofc", "chess", "fogofwar", "bigbadbots"],
                retry_policy=RetryPolicy(max_reconnect_attempts=3, initial_backoff_ms=10),
                **kwargs,
            ),
            timeout=20,
        )
    assert platform.problems == []
    return results


def _ends(caplog) -> list[str]:
    """The lines about the end of a match."""
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == "chipzen.external"
        and record.levelno == logging.INFO
        and record.getMessage()
        .partition(": ")[2]
        .startswith(("ended", "cancelled", "connection closed"))
        and record.getMessage().startswith("match ")
    ]


@pytest.mark.parametrize("name", PLAYED)
async def test_a_match_logs_its_end_and_returns_the_same_result(name, caplog):
    caplog.set_level(logging.INFO)
    case = CASES[name]
    match = _EndMatch("m1", case["end"], game_type=case["game_type"], seat=case["seat"])
    [result] = await _run([match])
    assert _ends(caplog) == [f"match m1: {case['text']}"]
    assert result == {"match_id": "m1", "end": match.told[0][-1]}


async def test_a_whole_chess_game(caplog):
    caplog.set_level(logging.INFO)

    class Book(_Bot):
        def decide(self, state):
            return Action.move(ChessMatch.moves[state.ply])

    async with FakeRemotePlatform([ChessMatch("m1", 1, cuts={9: ["before"]})]) as platform:
        run = run_external_bot(
            Book,
            url=platform.lobby_url,
            token=TOKEN,
            supported_games=["chess"],
            max_matches=1,
            retry_policy=RetryPolicy(max_reconnect_attempts=3, initial_backoff_ms=10),
        )
        await asyncio.wait_for(run, timeout=30)
    assert _ends(caplog) == ["match m1: ended, you lost"]


@pytest.mark.parametrize("name", ["poker: won", "chess: lost", "bigbadbots: won"])
async def test_one_line_after_a_reconnect_that_does_not_name_the_seat(name, caplog):
    caplog.set_level(logging.INFO)
    case = CASES[name]
    match = _EndMatch("m1", case["end"], game_type=case["game_type"], cut=True)
    await _run([match])
    assert match.connects == 2
    assert _ends(caplog) == [f"match m1: {case['text']}"]


async def test_a_match_offered_again_after_its_end_gets_no_second_line(caplog):
    caplog.set_level(logging.INFO)
    match = _EndMatch("m1", CASES["poker: won"]["end"])
    script = [match.matched(), match.over, 0.2, match.matched()]
    results = await _run([match], [script], max_matches=2)
    assert match.connects == 2 and len(results) == 2
    assert _ends(caplog) == ["match m1: ended, you won after 237 hands"]


async def test_the_end_still_comes_after_the_relay_closed_without_a_result(caplog):
    caplog.set_level(logging.INFO)
    relay, won = CASES["the relay's own message"]["end"], CASES["poker: won"]["end"]

    class Twice(_EndMatch):
        async def play(self, seat) -> None:
            await seat.send({"type": "match_start", "seats": [{"seat": 1, "is_self": True}]})
            await seat.send({**(relay if self.connects == 1 else won), "type": "match_end"})

    match = Twice("m1", won)
    await _run([match], [[match.matched(), match.over, 0.2, match.matched()]], max_matches=2)
    assert _ends(caplog) == [
        "match m1: connection closed by the server, result not known",
        "match m1: ended, you won after 237 hands",
    ]


async def test_two_matches_side_by_side(caplog):
    caplog.set_level(logging.INFO)
    second = _EndMatch("m2", CASES["poker: lost"]["end"])
    # m1 starts first and ends last, and has another seat.
    first = _EndMatch("m1", CASES["poker: lost"]["end"], seat=0, wait=second.over)
    await _run([first, second], [[first.matched(), second.matched()]])
    assert _ends(caplog) == [
        "match m2: ended, you lost after 48 hands",
        "match m1: ended, you won after 48 hands",
    ]


async def test_a_log_that_fails_changes_nothing(monkeypatch):
    told = []

    class Broken(logging.Filter):
        def filter(self, record):
            if record.name == "chipzen.external" and "ended, you" in record.getMessage():
                told.append(record.getMessage())
                raise RuntimeError("no log today")
            return True

    logger = logging.getLogger("chipzen.external")
    monkeypatch.setattr(logger, "level", logging.INFO)
    broken = Broken()
    logger.addFilter(broken)
    try:
        matches = [_EndMatch(m, CASES["poker: won"]["end"]) for m in ("m1", "m2")]
        results = await _run(matches)
    finally:
        logger.removeFilter(broken)
    assert len(told) == 2
    assert [result["match_id"] for result in results] == ["m1", "m2"]


def test_no_message_raises(caplog):
    caplog.set_level(logging.INFO)

    class Hostile(dict):
        def get(self, *_):
            raise RuntimeError("no")

    ends = MatchEndLog()
    for number, end in enumerate([None, 3, "x", [], Hostile()]):
        ends.tell(f"m{number}", end, 1)
    ends.tell("a\nb" + "x" * 500, {}, 1)
    assert caplog.messages[:5] == [f"match m{number}: ended" for number in range(5)]
    assert caplog.messages[5] == "match a?b" + "x" * 77 + "...: ended"
