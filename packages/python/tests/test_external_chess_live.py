"""``run_external_bot`` playing a whole chess game over real local sockets.

The server side is ``fake_remote_platform``: it speaks the lobby and match
protocol, replays one recorded game, and reports anything the client sends
that the protocol does not allow. Also here, because they need the same fake:
picking the bot by the ``matched`` push's ``game_type``, and the refusal of a
client that did not declare the match's game.
"""

from __future__ import annotations

import asyncio
import logging
import textwrap

import pytest
from fake_remote_platform import (
    CHESS_MOVES,
    CHESS_PLIES,
    TOKEN,
    ChessMatch,
    FakeRemotePlatform,
    ScriptedMatch,
)

from chipzen import Action, Bot, ChessBot, GameUnsupportedError, RetryPolicy, run_bot
from chipzen.client import CLIENT_GAME_UNSUPPORTED
from chipzen.conformance import _draw27_script, _full_match_script
from chipzen.external import run_external_bot
from chipzen.run_external import run_external_cli

FAST_RETRY = RetryPolicy(max_reconnect_attempts=3, initial_backoff_ms=10, max_backoff_ms=10)


class _BookBot(ChessBot):
    """Plays the recorded game, and keeps what it was shown."""

    def __init__(self) -> None:
        self.states: list = []
        self.ended: list[dict] = []

    def choose_move(self, state):
        self.states.append(state)
        assert state.fen == CHESS_PLIES[state.ply]["fen"]
        return CHESS_MOVES[state.ply]

    def on_match_end(self, results):
        self.ended.append(results)


class _PokerBot(Bot):
    def decide(self, state):
        if "draw" in state.valid_actions:
            return Action.stand_pat()
        return Action.check() if "check" in state.valid_actions else Action.fold()


async def _run(platform: FakeRemotePlatform, bot, **kwargs) -> list[dict]:
    kwargs.setdefault("retry_policy", FAST_RETRY)
    return await asyncio.wait_for(
        run_external_bot(bot, url=platform.lobby_url, token=TOKEN, **kwargs), timeout=30
    )


def _plies_of(seat: int) -> list[int]:
    return [ply for ply in range(len(CHESS_MOVES)) if ply % 2 == seat]


# ---------------------------------------------------------------------------
# A whole game
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("seat", [0, 1], ids=["white", "black"])
async def test_plays_a_whole_chess_game(seat, caplog):
    caplog.set_level(logging.INFO)
    match = ChessMatch("m1", seat, ping_at=(8, 9, 20, 21))
    bot = _BookBot()
    async with FakeRemotePlatform([match]) as platform:
        results = await _run(platform, bot, max_matches=1)

    assert platform.problems == []
    assert match.connects == 1
    assert match.client_hello["supported_games"] == ["chess"]
    # One answer per request, each with its request's id, in order.
    assert [a["request_id"] for a in match.answers] == [f"req_m1_{p}" for p in _plies_of(seat)]
    assert [a["params"]["move"] for a in match.answers] == CHESS_MOVES[seat::2]
    # What the bot saw.
    assert {s.side for s in bot.states} == {"white" if seat == 0 else "black"}
    assert bot.states[-1].moves == CHESS_MOVES[: _plies_of(seat)[-1]]
    assert bot.states[0].game_config.rule_set_id == "chess-1.0"
    assert bot.states[0].game_config.ply_cap == 300
    # The result is the match server's, and White won the recorded game.
    [result] = results
    assert result["match_id"] == "m1"
    assert result["end"] == bot.ended[0]
    assert {r["seat"]: r["rank"] for r in result["end"]["results"]} == {0: 1, 1: 2}
    assert "match m1: game chess, rule set chess-1.0" in caplog.messages
    assert [r.getMessage() for r in caplog.records if r.levelno > logging.INFO] == []


async def test_a_rejected_answer_is_answered_again_with_another_listed_move():
    """The rejected move and the retry are the only two frames for that request."""

    class OffBook(_BookBot):
        def choose_move(self, state):
            book = super().choose_move(state)
            if state.ply == 6:
                return next(move for move in state.legal_moves if move != book)
            return book

        def fallback_move(self, state):
            return CHESS_MOVES[state.ply]

    match = ChessMatch("m1", 0, reject_at=(6,))
    async with FakeRemotePlatform([match]) as platform:
        await _run(platform, OffBook(), max_matches=1)

    assert platform.problems == []
    sent = [a["params"]["move"] for a in match.answers if a["request_id"] == "req_m1_6"]
    assert len(sent) == 2 and sent[0] != sent[1] == CHESS_MOVES[6]
    assert len(match.answers) == len(_plies_of(0)) + 1


async def test_a_repeated_request_is_answered_once():
    """The same ``request_id`` again, before and after the answer, gets nothing more."""
    match = ChessMatch("m1", 0, repeat_at=(0, 10, 32))
    bot = _BookBot()
    async with FakeRemotePlatform([match]) as platform:
        await _run(platform, bot, max_matches=1)

    assert platform.problems == []
    assert [a["request_id"] for a in match.answers] == [f"req_m1_{p}" for p in _plies_of(0)]
    assert [s.ply for s in bot.states] == _plies_of(0)  # nor is the bot asked twice


async def test_run_external_command_plays_a_chess_bot_file(tmp_path, monkeypatch):
    """``chipzen run-external bot.py`` needs nothing extra for a chess bot."""
    (tmp_path / "bot.py").write_text(
        textwrap.dedent(
            f"""
            from chipzen import ChessBot

            MOVES = {CHESS_MOVES!r}

            class BookBot(ChessBot):
                def choose_move(self, state):
                    return MOVES[state.ply]
            """
        ),
        encoding="utf-8",
    )
    match = ChessMatch("m1", 1)
    async with FakeRemotePlatform([match]) as platform:
        (tmp_path / "chipzen.toml").write_text(
            f'[external_api]\nurl = "{platform.lobby_url}"\ntoken = "{TOKEN}"\n', encoding="utf-8"
        )
        monkeypatch.chdir(tmp_path)
        argv = ["bot.py", "--max-matches", "1", "--no-safe-mode"]
        await asyncio.wait_for(asyncio.to_thread(run_external_cli, argv), timeout=30)

    assert platform.problems == []
    assert [a["params"]["move"] for a in match.answers] == CHESS_MOVES[1::2]


# ---------------------------------------------------------------------------
# One connection, a bot per game
# ---------------------------------------------------------------------------


async def test_a_mapping_picks_the_bot_by_the_matched_game():
    """Poker's push names no game. Each match gets a fresh bot of its game's class."""
    made: list[Bot] = []

    def recording(cls):
        def make():
            made.append(cls())
            return made[-1]

        return make

    matches = [
        ChessMatch("chess-1", 0),
        ScriptedMatch("poker-1", "poker", _full_match_script()[1:]),
        ScriptedMatch("draw-1", "draw27", _draw27_script()[1:]),
        ChessMatch("chess-2", 1),
    ]
    bots = {"poker": recording(_PokerBot), "draw27": _PokerBot, "chess": recording(_BookBot)}
    async with FakeRemotePlatform(matches) as platform:
        results = await _run(platform, bots, max_matches=4)

    assert platform.problems == []
    assert [r["match_id"] for r in results[:1]] == ["chess-1"]
    assert all(r["end"] is not None for r in results) and len(results) == 4
    assert [type(b) for b in made] == [_BookBot, _PokerBot, _BookBot]
    assert made[0] is not made[2]
    # Each match declares its own game; poker's hello stays as it always was.
    declared = {m.match_id: m.client_hello.get("supported_games") for m in matches}
    assert declared == {
        "chess-1": ["chess"],
        "poker-1": None,
        "draw-1": ["draw27"],
        "chess-2": ["chess"],
    }


async def test_an_explicit_declaration_wins_over_the_mapping():
    match = ScriptedMatch("draw-1", "draw27", _draw27_script()[1:])
    async with FakeRemotePlatform([match]) as platform:
        await _run(
            platform, {"draw27": _PokerBot}, supported_games=["poker", "draw27"], max_matches=1
        )
    assert platform.problems == []
    assert match.client_hello["supported_games"] == ["poker", "draw27"]


async def test_a_game_without_a_bot_is_refused_and_the_session_goes_on(caplog):
    """No socket is opened for it, one line says why, and the next match plays."""
    chess, poker = ChessMatch("m1", 0), ScriptedMatch("m2", "poker", _full_match_script()[1:])
    # The repeats come in the same instant as the first: each match is refused once.
    repeats = [chess.matched(resume=True) for _ in range(20)]
    script = [chess.matched(), *repeats, 0.1, chess.matched(), poker.matched()]
    async with FakeRemotePlatform([chess, poker], [script]) as platform:
        results = await _run(platform, {"poker": _PokerBot}, max_matches=2)

    assert chess.connects == 0 and poker.connects == 1
    assert results[0] == {
        "match_id": "m1",
        "end": None,
        "error_code": CLIENT_GAME_UNSUPPORTED,
        "error_message": results[0]["error_message"],
    }
    assert results[1]["match_id"] is not None and results[1]["end"]["reason"] is not None
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    assert "match m1" in errors[0] and "chess" in errors[0] and "poker" in errors[0]


@pytest.mark.parametrize(
    ("bots", "error"),
    [({}, ValueError), ({"": _PokerBot}, TypeError), ({"chess": object()}, TypeError)],
)
async def test_a_bad_mapping_is_refused_before_connecting(bots, error):
    with pytest.raises(error):
        await run_external_bot(bots, url="ws://127.0.0.1:1/ws/external/bot/b1", token=TOKEN)


# ---------------------------------------------------------------------------
# The server refuses a client that did not declare the game
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("relay_refusal", [True, False], ids=["relayed", "closed-4002"])
async def test_an_undeclared_game_is_terminal(caplog, relay_refusal):
    """One socket, one clear line, no reconnect, also after a new lobby connection."""
    chess = ChessMatch("m1", 0)
    poker = ScriptedMatch("m2", "poker", _full_match_script()[1:])
    scripts = [
        [chess.matched(), chess.over, 0.2, "close"],
        [chess.matched(resume=True), 0.2, poker.matched()],
    ]
    platform = FakeRemotePlatform([chess, poker], scripts, relay_refusal=relay_refusal)
    async with platform:
        results = await _run(platform, _PokerBot, max_matches=2)

    assert chess.connects == 1
    assert platform.lobby_connects == 2
    assert [r["end"] is None for r in results] == [True, False]
    assert results[0]["match_id"] == "m1"
    assert results[0]["error_code"] == "EXTAPI_CLIENT_GAME_UNSUPPORTED"
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    assert errors[0].startswith("match m1: this client cannot play the match's game (chess)")
    assert "your client did not declare" in errors[0]
    assert errors[0].endswith("not reconnecting")


async def test_run_bot_does_not_retry_an_undeclared_game():
    chess = ChessMatch("m1", 0)
    async with FakeRemotePlatform([chess], relay_refusal=False) as platform:
        url = f"ws://127.0.0.1:{platform.port}/ws/external/match/m1/p-m1"
        with pytest.raises(GameUnsupportedError) as caught:
            await asyncio.wait_for(run_bot(url, _PokerBot(), retry_policy=FAST_RETRY), timeout=10)
    assert chess.connects == 1
    assert caught.value.game_type == "chess"
    assert caught.value.code == CLIENT_GAME_UNSUPPORTED
