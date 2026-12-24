"""``play_move``: one call answers a chess turn and waits for the next one."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import pytest
from test_move_bridge import LOGGER, _online, _taken

from chipzen_mcp import server
from chipzen_mcp.bridge import TurnRegistry
from chipzen_mcp.server import play_move_async

# isort: split
from fake_remote_platform import CHESS_MOVES, ChessMatch, ScriptedMatch
from poker_session import PLAYED, Agent


def _ids(turn: dict[str, Any]) -> dict[str, str]:
    return {k: turn[k] for k in ("match_id", "request_id")}


async def _first_turn(agent: Agent) -> dict[str, Any]:
    [turn] = await agent.peek("wait_for_turn", timeout_ms=10_000)
    assert turn["status"] == "your_turn"
    return turn


@pytest.mark.parametrize("seat", [0, 1], ids=["white", "black"])
async def test_a_whole_game_with_one_call_a_move(seat: int) -> None:
    match = ChessMatch("m1", seat)
    calls = 0
    async with _online([match]) as (platform, agent):
        turn = await _first_turn(agent)
        assert "play_move" in turn["note"]
        while turn["status"] == "your_turn":
            move = CHESS_MOVES[turn["state"]["ply"]]
            [reply] = await agent.peek("play_move", **_ids(turn), move=move)
            calls += 1
            assert (reply["accepted"], reply["sent"], reply["action"]) == (True, "your_move", move)
            turn = reply["next"]
    assert turn["status"] == "match_over"
    assert platform.problems == []
    assert _taken(match) == CHESS_MOVES[seat::2]
    assert calls == len(CHESS_MOVES[seat::2])


async def test_an_agent_that_never_answers_plays_on_with_an_empty_bank(
    caplog: pytest.LogCaptureFixture,
) -> None:
    match = ChessMatch("m1", 0)
    match._banks = [0, 0]
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        async with _online([match]) as (_, agent):
            await agent.finished("m1")
    # The bridge was in time by itself every time; the SDK never had to ask.
    lines = [r.getMessage() for r in caplog.records if r.name == LOGGER]
    assert len(lines) == len(match.answers) and all("no act() within 500ms" in x for x in lines)
    assert len(match.answers) == len(CHESS_MOVES[0::2])
    assert match._banks == [0, 0]  # no answer took longer than the window


async def test_the_bank_is_shared_out_and_not_given_to_one_move() -> None:
    match = ChessMatch("m1", 0)
    async with _online([match]) as (_, agent):
        first = await _first_turn(agent)
        started = time.monotonic()
        [reply] = await agent.peek("play_move", **_ids(first), move="e2e5")
        assert reply["error"] == "illegal_move" and "next" not in reply
        while not match.answers:
            await asyncio.sleep(0.01)
        assert time.monotonic() - started < 5
    assert match._banks[0] > 57_000


async def test_a_late_answer_is_not_played_and_still_gets_the_next_turn() -> None:
    match = ChessMatch("m1", 0)
    match._banks = [0, 0]
    async with _online([match]) as (_, agent):
        first = await _first_turn(agent)
        while not match.answers:
            await asyncio.sleep(0.01)
        [reply] = await agent.peek("play_move", **_ids(first), move=CHESS_MOVES[0])
        sent = _taken(match)[0]
    assert (reply["accepted"], reply["sent"], reply["sent_move"]) == (False, "fallback", sent)
    assert reply["next"]["status"] == "your_turn"
    assert reply["next"]["state"]["ply"] == 2


async def test_a_move_the_platform_rejects_is_reported_with_the_next_turn() -> None:
    match = ChessMatch("m1", 0, reject_at=(0,))
    async with _online([match]) as (_, agent):
        first = await _first_turn(agent)
        [reply] = await agent.peek("play_move", **_ids(first), move=CHESS_MOVES[0])
    assert (reply["sent"], reply["sent_move"]) == ("fallback", _taken(match)[1])
    assert reply["next"]["state"]["ply"] == 2


@pytest.mark.parametrize("cut", ["before", "thinking", "1012"])
async def test_the_connection_is_lost_during_the_wait(cut: str) -> None:
    match = ChessMatch("m1", 0, cuts={2: [cut]})
    async with _online([match]) as (_, agent):
        first = await _first_turn(agent)
        [reply] = await agent.peek("play_move", **_ids(first), move=CHESS_MOVES[0])
        assert reply["next"]["state"]["ply"] == 2
        [reply] = await agent.peek("play_move", **_ids(reply["next"]), move=CHESS_MOVES[2])
        assert reply["next"]["state"]["ply"] == 4
    assert match.connects == 2
    assert _taken(match)[:2] == [CHESS_MOVES[0], CHESS_MOVES[2]]


async def test_a_seat_that_is_not_given_back_ends_the_wait() -> None:
    match = ChessMatch("m1", 0, cuts={2: ["before"]}, refuse_after=1)
    async with _online([match]) as (_, agent):
        first = await _first_turn(agent)
        [reply] = await agent.peek("play_move", **_ids(first), move=CHESS_MOVES[0])
        [result] = await agent.peek("get_last_result", match_id="m1")
    assert (result["moves_played"], result["fallback_moves"]) == (1, 0)
    assert reply["accepted"] is True
    assert reply["next"]["status"] == "match_over"
    assert result["status"] == "connection_lost"


class _SlowOpponent(ChessMatch):
    """The opponent thinks for a second before the client's second move."""

    async def play(self, seat: Any) -> None:
        send = seat.ask

        async def ask(request: dict[str, Any], **kw: Any) -> Any:
            if request["state"]["ply"] == 2:
                await asyncio.sleep(1.0)
                self._asked_at = time.monotonic()
            return await send(request, **kw)

        seat.ask = ask
        await super().play(seat)


async def test_the_wait_ends_before_the_client_gives_up(monkeypatch: pytest.MonkeyPatch) -> None:
    assert server.PLAY_MOVE_WAIT_MS == 50_000
    monkeypatch.setattr(server, "PLAY_MOVE_WAIT_MS", 300)
    match = _SlowOpponent("m1", 0)
    async with _online([match]) as (_, agent):
        first = await _first_turn(agent)
        [reply] = await agent.peek("play_move", **_ids(first), move=CHESS_MOVES[0])
        assert reply["accepted"] is True and reply["next"]["status"] == "idle"
        [turn] = await agent.peek("wait_for_turn", timeout_ms=10_000)
        assert turn["state"]["ply"] == 2


async def test_a_client_that_goes_away_during_the_wait_has_still_moved() -> None:
    match = _SlowOpponent("m1", 0)
    async with _online([match]) as (_, agent):
        first = await _first_turn(agent)
        call = asyncio.create_task(agent.peek("play_move", **_ids(first), move=CHESS_MOVES[0]))
        while not match.answers:
            await asyncio.sleep(0.01)
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(call, timeout=1)
    assert _taken(match)[0] == CHESS_MOVES[0]


async def test_play_move_waits_for_its_own_match_only() -> None:
    chess = _SlowOpponent("m-chess", 0)
    poker = ScriptedMatch("m-poker", "poker", PLAYED)
    async with _online([poker, chess]) as (_, agent):
        while {m["match_id"] for m in await agent.peek("list_matches") if m["my_turn"]} != {
            "m-poker",
            "m-chess",
        }:
            await asyncio.sleep(0.01)
        [view] = await agent.peek("get_match_state", match_id="m-chess")
        [reply] = await agent.peek("play_move", **_ids(view["turn"]), move=CHESS_MOVES[0])
        assert reply["next"]["match_id"] == "m-chess"
        [refused] = await agent.peek("play_move", match_id="m-poker", request_id="x", move="check")
        [pending] = await agent.peek("get_match_state", match_id="m-poker")
    assert refused["error"] == "not_a_move_game"
    assert pending["my_turn"] is True


async def test_an_unknown_match_is_refused_at_once() -> None:
    reply = await play_move_async(TurnRegistry(), "nope", "r1", "e2e4")
    assert (reply["accepted"], reply["error"]) == (False, "unknown_match")


@pytest.mark.parametrize("delay_s", [0.0, 0.8], ids=["fast", "slow"])
async def test_the_fallback_count_is_the_harness_own_count(delay_s: float) -> None:
    """Every fifth answer comes late, or every one does; the platform's side is counted too."""
    match = ChessMatch("m1", 0)
    match._banks = [0, 0]
    chosen: dict[str, str] = {}
    async with _online([match]) as (_, agent):
        turn = await _first_turn(agent)
        while turn["status"] == "your_turn":
            await asyncio.sleep(0.7 if turn["state"]["ply"] % 10 == 4 else delay_s)
            move = CHESS_MOVES[turn["state"]["ply"]]
            [reply] = await agent.peek("play_move", **_ids(turn), move=move)
            if reply["accepted"]:
                chosen[turn["request_id"]] = move
            turn = reply["next"]
        [result] = await agent.peek("get_last_result", match_id="m1")
    answered = {a["request_id"]: a["params"]["move"] for a in match.answers}
    assert all(answered[request_id] == move for request_id, move in chosen.items())
    assert result["moves_played"] == len(answered) == len(CHESS_MOVES[0::2])
    assert result["fallback_moves"] == len(answered) - len(chosen)
    assert result["fallback_moves"] >= (3 if delay_s == 0 else 17)


async def test_a_fallback_the_sdk_asked_for_is_counted_once() -> None:
    """The platform rejects two answers; those turns end with a random move."""
    match = ChessMatch("m1", 0, reject_at=(0, 4))
    async with _online([match]) as (_, agent):
        turn = await _first_turn(agent)
        while turn["status"] == "your_turn":
            move = CHESS_MOVES[turn["state"]["ply"]]
            [reply] = await agent.peek("play_move", **_ids(turn), move=move)
            turn = reply["next"]
        [result] = await agent.peek("get_last_result", match_id="m1")
    assert (result["moves_played"], result["fallback_moves"]) == (len(CHESS_MOVES[0::2]), 2)


async def test_a_seat_closed_without_a_result_ends_the_wait() -> None:
    registry = TurnRegistry()
    assert registry.take_step_match("m1", "chess") is None
    waiting = asyncio.create_task(asyncio.to_thread(registry.wait_for_match_turn, "m1", 10.0))
    await asyncio.sleep(0.1)
    assert not waiting.done()
    registry.close_seat("m1")
    assert await asyncio.wait_for(waiting, 2) == (None, True)
