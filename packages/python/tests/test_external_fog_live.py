"""``run_external_bot`` playing a whole Fog of War game over real local sockets.

The server side is ``fake_remote_platform`` with a recorded game that ends by
king capture (``data/recorded_fog_game.json``), and it cuts the connection in
the middle of a turn. Two things are checked for each colour: the game carries
on as a chess game does, and nothing the fog hides reaches the bot, on the wire
or through any of its hooks. What the fog hides is worked out here from the
recorded whole position, not read from the recorded masks, and planted leaks
show that the check would see one.
"""

from __future__ import annotations

import asyncio
import copy
import time
from collections.abc import Callable, Iterable, Mapping
from typing import Any

import pytest
from fake_remote_platform import (
    FOG_DESCRIPTOR,
    FOG_GAME_CONFIG,
    FOG_MOVES,
    FOG_PLIES,
    TOKEN,
    FakeRemotePlatform,
    FogMatch,
    _Seat,
)

from chipzen import FogOfWarBot, RetryPolicy
from chipzen.external import run_external_bot

FAST_RETRY = RetryPolicy(max_reconnect_attempts=3, initial_backoff_ms=10, max_backoff_ms=10)
SQUARES = [file + rank for rank in "12345678" for file in "abcdefgh"]
COLOURS = pytest.mark.parametrize("seat", [0, 1], ids=["white", "black"])

#: By seat: the ply cut while the bot thinks, and the one cut with its answer unread.
THINKING, UNREAD = {0: 8, 1: 9}, {0: 16, 1: 17}

ENVELOPE = {"type", "match_id", "seq", "server_ts"}
#: What each connection's frames may carry besides the envelope. A ``turn_request``'s
#: ``state`` and the ``match_start`` are compared value by value as well.
FRAME_FIELDS = {
    "hello": {
        "supported_versions",
        "selected_version",
        "server_name",
        "game_type",
        "capabilities",
        "game",
    },
    "match_start": {"seats", "game_config", "turn_timeout_ms", "your_seat"},
    "turn_request": {"seat", "request_id", "timeout_ms", "valid_actions", "state"},
    "match_end": {"reason", "results"},
}
HOOKS = [name for name in dir(FogOfWarBot) if name.startswith("on_")]


# ---------------------------------------------------------------------------
# What a seat may know, from the rules in docs/CHESS-BOTS.md section 8
# ---------------------------------------------------------------------------


def _board(fen: str) -> dict[str, str]:
    board = {}
    for rank, row in zip("87654321", fen.split()[0].split("/"), strict=True):
        files = iter("abcdefgh")
        for char in row:
            if char.isdigit():
                for _ in range(int(char)):
                    next(files)
            else:
                board[next(files) + rank] = char
    return board


def _masked(ply: int) -> dict[str, Any]:
    """The state, but for its clock, that the seat to move at ``ply`` may be shown.

    It sees the squares its pieces stand on and can move to. (No request of this
    game offers an en passant capture, which would show one more square.)
    """
    white = ply % 2 == 0
    fen, legal = FOG_PLIES[ply]["fen"], FOG_PLIES[ply]["legal_moves"].split()
    board = _board(fen)
    seen = {sq for sq, piece in board.items() if piece.isupper() == white}
    seen |= {move[2:4] for move in legal}
    return {
        "phase": "move",
        "board": [],
        "your_hole_cards": [],
        "pot": 0,
        "to_call": 0,
        "min_raise": 0,
        "max_raise": 0,
        "your_stack": 0,
        "opponent_stacks": [0],
        "call": "move",
        "side": "white" if white else "black",
        "variant": "fog",
        "ply": ply,
        "start_fen": FOG_PLIES[0]["fen"],
        "legal_moves": legal,
        "my_moves": FOG_MOVES[ply % 2 : ply : 2],
        "visible": [sq for sq in SQUARES if sq in seen],
        "pieces": {sq: piece for sq, piece in board.items() if sq in seen},
        "castling": "".join(c for c in fen.split()[2] if c.isupper() == white and c != "-") or "-",
    }


def _differ(got: Mapping[str, Any], expected: Mapping[str, Any], where: str) -> list[str]:
    """One line for every key that is extra, missing or of another value."""
    none = object()
    keys = {**expected, **got}
    return [f"{where}: {k}" for k in keys if got.get(k, none) != expected.get(k, none)]


def _names(got: Iterable[str], expected: Iterable[str], where: str) -> list[str]:
    return _differ(dict.fromkeys(got), dict.fromkeys(expected), where)


def _state_leaks(state: dict[str, Any], where: str) -> list[str]:
    where = f"{where} ply {state['ply']}"
    seen = {key: value for key, value in state.items() if key != "clock"}
    clock = _names(state["clock"], ("window_ms", "my_bank_ms", "opp_bank_ms"), f"{where} clock")
    return _differ(seen, _masked(state["ply"]), where) + clock


def _frame_leaks(frame: dict[str, Any], seat: int, where: str) -> list[str]:
    kind = frame["type"]
    if kind not in FRAME_FIELDS:
        return [f"{where}: {kind}"]
    at = f"{where} ply {frame['state']['ply']}" if kind == "turn_request" else where
    leaks = _names(frame, ENVELOPE | FRAME_FIELDS[kind], at)
    if kind == "match_start":
        # The commitment is public. The seed is not, and neither is anything else new.
        config = {**FOG_GAME_CONFIG, "seed_commitment": "0" * 64}
        leaks += _differ(frame["game_config"], config, f"{where} game_config")
        seats = [
            {
                "seat": s,
                "participant_id": f"p-{s}",
                "display_name": f"seat {s}",
                "is_self": s == seat,
            }
            for s in (0, 1)
        ]
        leaks += _differ({"seats": frame["seats"]}, {"seats": seats}, where)
    elif kind == "turn_request":
        assert frame["state"]["ply"] % 2 == frame["seat"] == seat
        leaks += _differ({"valid_actions": frame["valid_actions"]}, {"valid_actions": ["move"]}, at)
        leaks += _state_leaks(frame["state"], where)
    elif kind == "match_end":
        won, lost = (
            {"seat": s, "participant_id": f"p-{s}", "rank": s + 1, "score": 1 - s, "bot_errors": []}
            for s in (0, 1)
        )
        end = {"reason": "complete", "results": [won, lost]}
        leaks += _differ({key: frame[key] for key in end}, end, where)
    return leaks


def _wire_leaks(match: FogMatch) -> list[str]:
    """What the client was sent on the match socket, on any connection, that it may not see."""
    return [
        leak
        for number, frames in enumerate(match.told, 1)
        for frame in frames
        for leak in _frame_leaks(frame, match.bot_seat, f"connection {number}")
    ]


def _bot_leaks(bot: _FogBot) -> list[str]:
    """What the bot was handed, by any method, that it may not see."""
    leaks = []
    for method, payload in bot.shown:
        if method in ("choose_move", "fallback_move"):
            leaks += _state_leaks(payload, "bot")
        elif method != "on_decision_latency":
            leaks += _frame_leaks(payload, bot.match.bot_seat, "bot")
    return leaks


# ---------------------------------------------------------------------------
# The bot and the match
# ---------------------------------------------------------------------------


class _FogBot(FogOfWarBot):
    """Plays the recorded game and keeps everything it is handed, by any method.

    Where the match is cut while it thinks, it goes on until the request was sent again.
    """

    def __init__(self, match: FogMatch) -> None:
        self.match = match
        self.cuts = {ply: tuple(kinds) for ply, kinds in match._cuts.items()}
        self.shown: list[tuple[str, Any]] = []

    def choose_move(self, state):
        self.shown.append(("choose_move", copy.deepcopy(state.to_state())))
        assert not hasattr(state, "fen") and not hasattr(state, "moves")
        assert state.game_config.rule_set_id == "fogofwar-1.0"
        if "thinking" in self.cuts.get(state.ply, ()):
            give_up = time.monotonic() + 10
            while len(self.match.asked[state.ply]) < 2:
                assert time.monotonic() < give_up, "the client did not come back"
                time.sleep(0.005)
        return FOG_MOVES[state.ply]

    def fallback_move(self, state):
        self.shown.append(("fallback_move", state.to_state()))
        return super().fallback_move(state)


def _kept(name: str):
    hook = getattr(FogOfWarBot, name)

    def keep(self, payload):
        self.shown.append((name, copy.deepcopy(payload)))
        return hook(self, payload)

    return keep


for _name in HOOKS:
    if _name != "on_hand_start":  # poker's, and the only one with two arguments
        setattr(_FogBot, _name, _kept(_name))


async def _play(match: FogMatch) -> tuple[_FogBot, list[dict]]:
    bot = _FogBot(match)
    async with FakeRemotePlatform([match]) as platform:
        run = run_external_bot(
            bot, url=platform.lobby_url, token=TOKEN, max_matches=1, retry_policy=FAST_RETRY
        )
        results = await asyncio.wait_for(run, timeout=30)
    assert platform.problems == []
    return bot, results


# ---------------------------------------------------------------------------
# The recording
# ---------------------------------------------------------------------------


def test_the_recording_is_a_real_game_that_ends_by_king_capture():
    for ply, (now, then) in enumerate(zip(FOG_PLIES, FOG_PLIES[1:], strict=False)):
        before, after = _board(now["fen"]), _board(then["fen"])
        move = now["move"]
        assert move in now["legal_moves"].split()
        assert after[move[2:4]] == before[move[:2]] and move[:2] not in after, ply
        assert now["fen"].split()[1] == "wb"[ply % 2]
    last = FOG_PLIES[-1]
    assert last["move"] in last["legal_moves"].split()
    assert _board(last["fen"])[last["move"][2:4]] == "k"
    # And the fog hides something at every request.
    for ply, shown in enumerate(FOG_PLIES):
        assert len(_masked(ply)["pieces"]) < len(_board(shown["fen"]))


# ---------------------------------------------------------------------------
# A whole game
# ---------------------------------------------------------------------------


@COLOURS
async def test_a_whole_fog_game_with_cuts_in_mid_turn(seat):
    thinking, unread = THINKING[seat], UNREAD[seat]
    match = FogMatch("m1", seat, cuts={thinking: ["thinking"], unread: ["unread"]})
    bot, results = await _play(match)
    plies = list(range(seat, len(FOG_MOVES), 2))

    assert match.connects == 3
    assert match.client_hello["supported_games"] == ["fogofwar"]
    # Every move was decided once and taken once, by the bot and never the fallback.
    assert [a["request_id"] for a in match.answers] == [f"req_m1_{ply}" for ply in plies]
    assert [a["params"] for a in match.answers] == [{"move": FOG_MOVES[ply]} for ply in plies]
    assert [method for method, _ in bot.shown] == [
        "on_match_start",
        *["choose_move", "on_decision_latency"] * len(plies),
        "on_match_end",
    ]
    assert [s["ply"] for method, s in bot.shown if method == "choose_move"] == plies
    # White took the king.
    [result] = results
    assert result["match_id"] == "m1"
    assert {r["seat"]: r["rank"] for r in result["end"]["results"]} == {0: 1, 1: 2}

    # Each new connection opens with the request that was pending, and only the
    # time left (and the send's own number) is not as it was.
    for number, ply in enumerate((thinking, unread)):
        before, after = match.told[number], match.told[number + 1]
        assert [frame["type"] for frame in after[:2]] == ["hello", "turn_request"]
        assert after[0] == match.told[0][0] and after[0]["game"] == FOG_DESCRIPTOR
        first, again = before[-1], after[1]
        assert first["request_id"] == again["request_id"] == f"req_m1_{ply}"
        assert again["timeout_ms"] < first["timeout_ms"]
        assert set(_differ(again, first, "again")) <= {"again: timeout_ms", "again: seq"}
    # The answer that was lost is the one sent again.
    [taken] = [a for a in match.answers if a["request_id"] == f"req_m1_{unread}"]
    assert match.lost == [taken]

    assert _wire_leaks(match) == []
    assert _bot_leaks(bot) == []
    # The lobby's push names the match and its rules, and nothing of the game.
    rules = {key: FOG_GAME_CONFIG["rule_set"][key] for key in ("window_ms", "bank_ms", "ply_cap")}
    assert match.matched() == {
        "type": "matched",
        "match_id": "m1",
        "participant_id": "p-m1",
        "gateway_ws_url": "/ws/external/match/m1/p-m1",
        "rated": False,
        "game_type": "fogofwar",
        "game": FOG_DESCRIPTOR,
        "rule_set_id": "fogofwar-1.0",
        **rules,
    }


# ---------------------------------------------------------------------------
# The checks above see a leak
# ---------------------------------------------------------------------------


def _hidden_piece(ply: int) -> tuple[str, str]:
    seen = _masked(ply)["visible"]
    return next((sq, p) for sq, p in _board(FOG_PLIES[ply]["fen"]).items() if sq not in seen)


def _show_piece(request: dict[str, Any], ply: int) -> None:
    square, piece = _hidden_piece(ply)
    request["state"]["pieces"][square] = piece


#: Leaks into a request: the key the checks name, and how it is planted.
#: The first five are keys the SDK does not know, so it drops them.
LEAKS: list[tuple[str, Callable[[dict[str, Any], int], None]]] = [
    ("fen", lambda r, ply: r["state"].update(fen=FOG_PLIES[ply]["fen"])),
    ("moves", lambda r, ply: r["state"].update(moves=FOG_MOVES[:ply])),
    ("seed", lambda r, ply: r["state"].update(seed=7)),
    ("seed", lambda r, ply: r.update(seed=7)),
    ("valid_actions", lambda r, ply: r["valid_actions"].append(FOG_PLIES[ply]["fen"])),
    ("my_moves", lambda r, ply: r["state"].update(my_moves=FOG_MOVES[:ply])),
    ("pieces", _show_piece),
    ("visible", lambda r, ply: r["state"]["visible"].append(_hidden_piece(ply)[0])),
    ("castling", lambda r, ply: r["state"].update(castling="KQkq")),
]
DROPPED = 5


class _LeakyMatch(FogMatch):
    """Plants one of ``LEAKS`` at each own ply from the third, from send number ``since`` on."""

    def __init__(self, seat: int, since: int) -> None:
        super().__init__("m1", seat)
        self.planted = {4 + seat + 2 * n: leak for n, (_, leak) in enumerate(LEAKS)}
        self._since = since

    def _request(self, ply, banks):
        request = super()._request(ply, banks)
        if ply in self.planted and len(self.asked.get(ply, [])) >= self._since:
            self.planted[ply](request, ply)
        return request


@COLOURS
async def test_a_leak_is_seen(monkeypatch, seat):
    """On the wire always, and by the bot unless the SDK drops it."""
    monkeypatch.setattr(FogMatch, "game_config", {**FOG_GAME_CONFIG, "seed": 7})
    match = _LeakyMatch(seat, since=0)
    bot, _ = await _play(match)
    leaks = [f"ply {ply}: {key}" for ply, (key, _) in zip(match.planted, LEAKS, strict=True)]
    start = "game_config: seed"
    assert _wire_leaks(match) == [f"connection 1 {leak}" for leak in (start, *leaks)]
    assert _bot_leaks(bot) == [f"bot {leak}" for leak in (start, *leaks[DROPPED:])]


@COLOURS
async def test_a_leak_at_the_end_is_seen(monkeypatch, seat):
    send = _Seat.send

    async def leaky(self, frame):
        if frame["type"] == "match_end":
            frame["results"][0]["bot_errors"].append({"message": FOG_PLIES[-1]["fen"]})
        await send(self, frame)

    monkeypatch.setattr(_Seat, "send", leaky)
    match = FogMatch("m1", seat)
    bot, _ = await _play(match)
    assert _wire_leaks(match) == ["connection 1: results"]
    assert _bot_leaks(bot) == ["bot: results"]


@COLOURS
async def test_a_leak_only_in_the_request_sent_again_is_seen(seat):
    match = _LeakyMatch(seat, since=1)
    match._cuts = {ply: ["unread"] for ply in match.planted}
    bot, _ = await _play(match)
    assert _wire_leaks(match) == [
        f"connection {number} ply {ply}: {key}"
        for number, (ply, (key, _)) in enumerate(zip(match.planted, LEAKS, strict=True), 2)
    ]
    assert _bot_leaks(bot) == []  # it has decided, and is not asked again
