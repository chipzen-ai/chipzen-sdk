"""What the tools and the process log may show of a move-list game.

:data:`TOOL_OUTPUT` and ``payloads.GAME_FIELDS`` are the list. A tool, a field
in a tool's reply or a field on the wire that is on neither fails here.
"""

from __future__ import annotations

import ast
import asyncio
import io
import json
import logging
import sys
import time
import urllib.error
from collections.abc import Iterator, Mapping
from contextvars import copy_context
from pathlib import Path
from typing import Any

import chipzen
import pytest
from chipzen import ChessBot, replaced
from poker_session import Agent  # also puts the SDK's tests on the path

from chipzen_mcp.bridge import (
    POKER,
    ExternalSession,
    SdkLogTap,
    TurnRegistry,
    match_game,
)
from chipzen_mcp.config import McpConfig
from chipzen_mcp.games import MOVE_GAMES
from chipzen_mcp.log_guard import PARTIAL_LINES, WHOLE_LINES, LogGuard
from chipzen_mcp.payloads import FRAME_KEYS, GAME_FIELDS, GameFields, fields_of, show
from chipzen_mcp.server import TOOL_ANNOTATIONS, _configure_logging, build_server

# isort: split
from fake_remote_platform import (
    CHESS_DESCRIPTOR,
    CHESS_MOVES,
    TOKEN,
    ChessMatch,
    FakeRemotePlatform,
    Match,
)

SDK = Path(chipzen.__file__).parent
SECRET = "xSECRETx"

# ---------------------------------------------------------------------------
# The list, tool by tool. ``<name>.*`` stands for that part of the game's row.
# ---------------------------------------------------------------------------

#: One turn, around its state. Computed by the bridge: ``remaining_ms``.
TURN = {"match_id", "request_id", "remaining_ms", "note", "state.<turn>"}
#: One match at a glance. All of it is the bridge's own bookkeeping.
MATCH = {
    "match_id",
    "game_type",
    "rated",
    "hand_number",
    "connection",
    "reconnect_attempt",
    "turn_timeout_ms",
    "my_turn",
    "finished",
}
RESULT = {"match_id", "last_round_result.<round_result>", "match_end.<match_end>"}

#: The tools that answer from the match itself.
TOOL_OUTPUT: dict[str, set[str]] = {
    "wait_for_turn": TURN | {"status"},
    "get_match_state": MATCH
    | {f"turn.{name}" for name in TURN}
    | {"turn", "turn.state.<match_state>"}
    | RESULT,
    "act": {
        "accepted",
        "error",
        "note",
        "action",  # the agent's own move
        "sent",
        "sent_move",  # the agent's own move, or the bridge's
        "request_id",
        "pending_request_id",
    },
    "play_move": {
        "accepted",
        "error",
        "note",
        "action",
        "sent",
        "sent_move",
        "request_id",
        "pending_request_id",
        *(f"next.{name}" for name in TURN | {"status"}),
    },
    "list_matches": MATCH,
    "get_last_result": RESULT | {"status", "note", "moves_played", "fallback_moves"},
    "get_status": {
        "active_matches",
        "pending_turns",
        "finished_matches",
        "bot_id",
        "env",
        "session_running",
        "session_error",
        "concurrent_match_cap",
        "lobby_state",
        "lobby_detail",
        "lobby_state_since",
        "lobby_connected",
    },
}
#: The tools that answer from the platform's HTTP API, which carries no frame.
HTTP_TOOLS = {
    "challenge_house_bot": {},
    "check_my_bot": {"game_type": "chess"},
    "join_rated_queue": {},
    "rated_queue_status": {},
    "leave_rated_queue": {},
    "list_lobby_opponents": {},
    "challenge_remote": {"opponent": "b2"},
    "list_remote_challenges": {},
    "accept_remote_challenge": {"challenge_id": "c1"},
    "decline_remote_challenge": {"challenge_id": "c1"},
}


def _names(value: Any, at: str = "") -> Iterator[str]:
    """The path of every value in ``value``, lists walked through."""
    if isinstance(value, Mapping):
        for key, child in value.items():
            yield from _names(child, f"{at}.{key}" if at else str(key))
    elif isinstance(value, list):
        for item in value:
            yield from _names(item, at)
    else:
        yield at


def _not_listed(names: Iterator[str], listed: set[str]) -> set[str]:
    """The ``names`` that ``listed`` does not cover; ``x.*`` is any one key of ``x``."""
    return {
        name
        for name in names
        if name not in listed and f"{name.rpartition('.')[0]}.*" not in listed
    }


def _allowed(tool: str, row: GameFields) -> set[str]:
    parts = {
        "<turn>": row.turn | set(row.computed),
        "<match_state>": row.match_state,
        "<round_result>": row.round_result,
        "<match_end>": row.match_end | {"connection_lost"},
    }
    allowed = set()
    for name in TOOL_OUTPUT[tool]:
        head, _, part = name.rpartition(".")
        if part in parts:
            # ``match_end`` itself is listed for its ``null``.
            allowed |= {head, *(f"{head}.{field}" for field in parts[part])}
        else:
            allowed.add(name)
    return allowed


# ---------------------------------------------------------------------------
# The list covers the tools and the wire
# ---------------------------------------------------------------------------


def test_every_tool_is_on_the_list() -> None:
    assert set(TOOL_ANNOTATIONS) == TOOL_OUTPUT.keys() | HTTP_TOOLS.keys()


def test_every_game_has_a_row() -> None:
    assert MOVE_GAMES.keys() <= GAME_FIELDS.keys()


#: The parts of a request around its ``state``. The bridge reads the first two.
REQUEST_KEYS = {"request_id", "timeout_ms", "seat", "valid_actions"}


def _unlisted(game: str, frame: Mapping[str, Any]) -> set[str]:
    """The fields of a frame from the platform that nobody has listed."""
    row = GAME_FIELDS[game]
    kind = frame["type"]
    body = {k: v for k, v in frame.items() if k not in FRAME_KEYS}
    if kind == "turn_request":
        body = {k: v for k, v in body.items() if k not in REQUEST_KEYS}
        listed = {f"state.{name}" for name in row.turn | row.match_state | row.withheld}
    elif kind == "round_result":
        body = {k: v for k, v in body.items() if k not in ("round_id", "round_number")}
        listed = {f"result.{name}" for name in row.round_result | row.withheld}
    elif kind == "match_end":
        listed = set(row.match_end | row.withheld)
    else:  # no tool shows a rejection; its texts are kept out of the log too
        listed = {
            "request_id",
            "reason",
            "message",
            "details.code",
            "submitted_action",
            "remaining_ms",
            "valid_actions",
        }
    return _not_listed(_names(body), listed)


def _recorded_frames(game: str) -> list[dict[str, Any]]:
    """Every request of the SDK's fixture, which is recorded from the platform."""
    fixture = json.loads((SDK / "fixtures" / game / "move.json").read_text(encoding="utf-8"))
    return [{"type": "turn_request", **pair["request"]} for pair in fixture["pairs"]]


#: ``match_end`` as TRANSPORT-PROTOCOL section 8.9 describes it for these games.
MATCH_ENDS: list[dict[str, Any]] = [
    {
        "type": "match_end",
        "reason": "complete",
        "results": [
            {
                "seat": 0,
                "participant_id": "p-0",
                "rank": 1,
                "score": 1,
                "bot_errors": [
                    {
                        "reason": "bot_decision_timeout",
                        "kind": "timeout",
                        "code": "late",
                        "step": 1,
                        "phase": "move",
                        "ply": 0,
                        "deadline_ms": 61_000,
                        "message": "late",
                    }
                ],
            }
        ],
    },
    {"type": "match_end", "reason": "error", "error_code": "server_error", "error_message": "m"},
    {"type": "match_end", "reason": "match_end", "source": "gateway"},
]
REJECTED = {
    "type": "action_rejected",
    "request_id": "r",
    "reason": "answer rejected: bad_param",
    "message": "answer rejected: bad_param",
    "details": {"code": "bad_param"},
    "submitted_action": "move",
    "remaining_ms": 1,
    "valid_actions": ["move"],
}


@pytest.mark.parametrize("game", sorted(MOVE_GAMES))
def test_every_field_on_the_wire_is_listed(game: str) -> None:
    for frame in [*_recorded_frames(game), *MATCH_ENDS, REJECTED]:
        assert _unlisted(game, frame) == set()


@pytest.mark.parametrize(
    ("frame", "found"),
    [
        ({**REJECTED, "hint": 1}, "hint"),
        ({**MATCH_ENDS[0], "seed": 1}, "seed"),
        ({"type": "match_end", "results": [{"seat": 0, "seed": 1}]}, "results.seed"),
        ({"type": "round_result", "round_id": "r", "result": {"seed": 1}}, "result.seed"),
        ({"type": "turn_request", "state": {"clock": {"seed": 1}}}, "state.clock.seed"),
        ({"type": "turn_request", "state": {"side": "white"}, "seed": 1}, "seed"),
    ],
)
def test_a_new_field_on_the_wire_is_found(frame: dict[str, Any], found: str) -> None:
    assert _unlisted("chess", frame) == {found}


@pytest.mark.parametrize("hidden", ["fen", "moves", "seed", "clock.opp_plan"])
def test_a_hidden_field_on_the_fog_of_war_wire_is_found(hidden: str) -> None:
    [request, *_] = _recorded_frames("fogofwar")
    *inside, key = hidden.split(".")
    leaked = json.loads(json.dumps(request))
    (leaked["state"][inside[0]] if inside else leaked["state"])[key] = 1
    assert _unlisted("fogofwar", leaked) == {f"state.{hidden}"}


def test_show_copies_only_what_is_listed() -> None:
    sent = {
        "a": 1,
        "b": {"x": 1, "y": {"z": 2}},
        "list": [{"x": 1, "y": 2}, 3],
        "moves": ["m", {"secret": 1}],
        "map": {"a1": "R", "a2": {"secret": 1}},
        "whole": {"secret": 1},
    }
    names = frozenset({"a", "b.x", "list.x", "moves", "map.*", "whole", "not_sent"})
    assert show(sent, names) == {
        "a": 1,
        "b": {"x": 1},
        "list": [{"x": 1}],
        "moves": ["m"],
        "map": {"a1": "R"},
    }
    assert show(sent, frozenset()) == show(None, names) == {}


# ---------------------------------------------------------------------------
# A whole match, through every tool, with the log it writes
# ---------------------------------------------------------------------------


@pytest.fixture
def process_log(monkeypatch: pytest.MonkeyPatch) -> Iterator[io.StringIO]:
    """stderr, with the logging that ``main()`` sets up."""
    root = logging.getLogger()
    level = root.level
    stderr = io.StringIO()
    monkeypatch.setattr(sys, "stderr", stderr)
    monkeypatch.setattr(root, "handlers", [])
    _configure_logging()
    yield stderr
    root.setLevel(level)
    monkeypatch.setattr(replaced, "write_line", replaced._to_stderr)


async def _walk(match: Match, monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    """Play ``match``, calling every tool at every turn; the replies by tool."""

    def offline(*_: Any, **__: Any) -> Any:
        raise urllib.error.URLError("offline")

    monkeypatch.setattr("urllib.request.urlopen", offline)
    replies: dict[str, list[Any]] = {name: [] for name in TOOL_ANNOTATIONS}
    async with FakeRemotePlatform([match]) as platform:
        config = McpConfig(
            token=TOKEN,
            bot_id="b1",
            lobby_url=platform.lobby_url,
            supported_games=(POKER, match.game_type),
        )
        registry = TurnRegistry()
        session = ExternalSession(config, registry)
        agent = Agent(build_server(registry, session, config))

        async def call(tool: str, **args: Any) -> list[Any]:
            got = await agent.peek(tool, **args)
            replies[tool] += got
            return got

        mid = match.match_id
        session.start()
        try:
            give_up = time.monotonic() + 30
            while not match.over.is_set():
                assert time.monotonic() < give_up, "the match did not finish"
                [turn] = await call("wait_for_turn", timeout_ms=100)
                if turn["status"] == "idle":
                    continue
                ids = {"match_id": mid, "request_id": turn["request_id"]}
                await call("get_status")
                await call("list_matches")
                [seen] = await call("get_match_state", match_id=mid)
                await call("get_last_result")
                await call("act", **ids, action="no move")
                await call("act", match_id=mid, request_id="old", action="e2e4")
                await call("play_move", match_id=mid, request_id="old", move="e2e4")
                legal = turn["state"].get("legal_moves")
                if legal and seen["turn"]:
                    await call("act", **ids, action=match.wanted(turn["state"], legal))
                await asyncio.sleep(0.02)
            await agent.finished(mid)
            await call("list_matches")
            await call("get_match_state", match_id=mid)
            await call("get_last_result", match_id=mid)
            for tool, args in HTTP_TOOLS.items():
                await call(tool, **args)
        finally:
            assert await asyncio.to_thread(session.stop)
    assert all(replies.values()), "a tool was not called"
    return replies


class _Chess(ChessMatch):
    def wanted(self, state: dict[str, Any], _legal: list[str]) -> str:
        return CHESS_MOVES[state["ply"]]


async def test_chess_shows_its_row_and_nothing_else(monkeypatch: pytest.MonkeyPatch) -> None:
    match = _Chess("m1", 1, reject_at=(3,))
    replies = await _walk(match, monkeypatch)
    row = GAME_FIELDS["chess"]
    for tool in TOOL_OUTPUT:
        assert set(_names(replies[tool])) <= _allowed(tool, row), tool
    turns = [r for r in replies["wait_for_turn"] if r["status"] == "your_turn"]
    assert set(_names([t["state"] for t in turns])) == row.turn | {"last_move"}
    seen = [r["turn"]["state"] for r in replies["get_match_state"] if r["turn"]]
    assert set(_names(seen)) == row.turn | row.match_state | {"last_move"}
    assert all(s["last_move"] == s["moves"][-1] for s in seen)
    assert replies["get_match_state"][-1]["match_end"]["results"][0]["bot_errors"] == []


#: What the fog hides, under the names other games and logs use for it.
HIDDEN = {"fen", "moves", "last_move", "opponent_moves", "board_fen", "seed", "rng_seed"}


class _Fog(Match):
    """One seat of a recorded Fog of War game: the platform's own masked requests.

    With ``leaky``, a platform that forgot the mask: every kind of frame also
    carries the hidden position, wherever an object has room for it, and the
    frames whose text the SDK logs quote it. One request is unparsable, one is
    answered too late and one loses its connection.
    """

    game_type = "fogofwar"

    def __init__(self, side: str, *, leaky: bool = False) -> None:
        super().__init__(f"m-fog-{side}")
        game = {**CHESS_DESCRIPTOR, **dict.fromkeys(("game_type", "variant"), "fogofwar")}
        game["state_shape"] = "fogofwar"
        self.matched_extra = {"game_type": "fogofwar", "game": game}
        self.hello_extra = {"game": game}
        self.requests = [
            frame
            for frame in _recorded_frames("fogofwar")
            if frame["state"]["side"] == side and frame["state"]["ply"] < 6
        ][:4]
        self.leaky = leaky

    def wanted(self, state: dict[str, Any], legal: list[str]) -> str:
        late = self.leaky and state["ply"] == self.requests[1]["state"]["ply"]
        return "no move" if late else legal[-1]

    def _leak(self, value: Any) -> Any:
        """``value`` with the hidden fields added to every object in it."""
        if isinstance(value, dict):
            pieces = value.get("pieces")
            leaked = {key: self._leak(child) for key, child in value.items()}
            if pieces is not None:
                leaked["pieces"] = pieces  # its keys are squares; the SDK refuses any other
            return {**leaked, **dict.fromkeys(HIDDEN, SECRET)}
        return [self._leak(v) for v in value] if isinstance(value, list) else value

    async def play(self, seat: Any) -> None:
        async def send(frame: dict[str, Any]) -> None:
            await seat.send(self._leak(frame) if self.leaky else frame)

        requests = [
            {**request, "match_id": self.match_id, "request_id": f"r{n}"}
            for n, request in enumerate(self.requests)
        ]
        first, late, *_, last = requests
        if self.connects == 1:
            await send({"type": "match_start", "seats": [], "game_config": {}})
            await seat.ask(self._leak(first) if self.leaky else first)
            rejected = {**REJECTED, "request_id": "r0", "remaining_ms": 60_000}
            if self.leaky:
                rejected |= {"reason": SECRET, "message": SECRET, "details": {"code": SECRET}}
            await send(rejected)
            await seat._next()
            if self.leaky:
                late = self._leak({**late, "timeout_ms": 1_500})
                bad = {**first["state"], "pieces": {"a1": SECRET}}
                await seat.ask({**first, "request_id": "unparsable", "state": bad})
            await seat.ask(late)
            for request in requests[2:-1]:
                await seat.ask(self._leak(request) if self.leaky else request)
            if self.leaky:
                await send({"type": "error", "code": "boom", "message": SECRET})
                await send({"type": "session_control", "action": SECRET, "reason": SECRET})
                await send(last)
                await asyncio.sleep(0.1)  # it has arrived, and the agent is at it
                await seat.cut()
        await seat.ask(self._leak(last) if self.leaky else last)
        await send({"type": "round_result", "round_id": "r", "result": {"winner": 0}})
        await send(MATCH_ENDS[0])


@pytest.mark.parametrize("side", ["white", "black"])
@pytest.mark.parametrize("leaky", [False, True], ids=["as recorded", "leaky platform"])
async def test_fog_of_war_shows_the_players_view_and_nothing_hidden(
    side: str,
    leaky: bool,
    monkeypatch: pytest.MonkeyPatch,
    process_log: io.StringIO,
) -> None:
    match = _Fog(side, leaky=leaky)
    replies = await _walk(match, monkeypatch)
    log = process_log.getvalue()
    row = GAME_FIELDS["fogofwar"]
    for tool in TOOL_OUTPUT:
        shown = set(_names(replies[tool]))
        assert {part for name in shown for part in name.split(".")}.isdisjoint(HIDDEN), tool
        assert _not_listed(iter(shown), _allowed(tool, row)) == set(), tool
    assert SECRET not in json.dumps(replies)
    assert SECRET not in log

    # What it does show is the view, as it was sent.
    sent = {f"r{n}": request["state"] for n, request in enumerate(match.requests)}
    turns = [r for r in replies["wait_for_turn"] if r["status"] == "your_turn"]
    assert {t["request_id"] for t in turns} == sent.keys()
    view = {"side", "ply", "visible", "pieces", "castling", "legal_moves", "clock"}
    for turn in turns:
        assert turn["state"] == {key: sent[turn["request_id"]][key] for key in view}
    seen = [r["turn"] for r in replies["get_match_state"] if r["turn"]]
    assert seen
    for turn in seen:
        keys = view | {"start_fen", "my_moves"}
        assert turn["state"] == {key: sent[turn["request_id"]][key] for key in keys}
    if leaky:  # the lines that could have quoted it were written, without it
        assert match.connects == 2
        assert "answer rejected ((withheld)): (withheld) -- 60000ms remaining" in log
        assert "turn_request failed to parse [FogOfWarStateParseError]" in log
        assert "falling back to a random legal move" in log
        assert "Server error [boom]: (withheld)" in log
        assert "fogofwar match: a line was withheld (client.py:" in log  # session_control's
    # The log names no move and no position either.
    assert match.requests[0]["state"]["start_fen"] not in log
    assert not any(m in log for state in sent.values() for m in state["legal_moves"])


def test_before_the_first_move_there_is_no_last_move() -> None:
    [first, *_] = _recorded_frames("chess")
    assert first["state"]["moves"] == []
    assert fields_of("chess").turn_state(first["state"])["last_move"] is None


class _SecretMatch(Match):
    """A made-up game on chess's wire shape, with a secret wherever one fits.

    The secret is in fields the SDK's model has, in fields it does not know, and
    in every kind of frame the platform can send during a match.
    """

    game_type = "madeup"

    def __init__(self) -> None:
        super().__init__("m-madeup")
        game = {**CHESS_DESCRIPTOR, "game_type": "madeup"}
        self.matched_extra = {"game_type": "madeup", "game": game}
        self.hello_extra = {"game": game}

    def wanted(self, _state: dict[str, Any], legal: list[str]) -> str:
        return legal[0]

    def _request(self, ply: int, **state: Any) -> dict[str, Any]:
        request = ChessMatch(self.match_id, 0)._request(ply, [60_000] * 2)
        request["state"] |= {
            "fen": SECRET,
            "start_fen": SECRET,
            "moves": [SECRET],
            "opponent_piece": SECRET,
            **state,
        }
        request["state"]["clock"]["opp_plan"] = SECRET
        return {**request, "hint": SECRET}

    async def play(self, seat: Any) -> None:
        secret = {"secret": SECRET, "nested": [{"secret": SECRET}]}
        await seat.send({"type": "match_start", "seats": [], "game_config": secret})
        await seat.send({"type": "round_start", "round_id": "r1", "state": secret})
        # Answered by the agent, then rejected, so that the SDK answers again.
        request = self._request(0)
        await seat.ask(request)
        await seat.send(
            {
                "type": "action_rejected",
                "request_id": request["request_id"],
                "reason": SECRET,
                "message": SECRET,
                "details": {"code": SECRET, **secret},
                "submitted_action": SECRET,
                "remaining_ms": 60_000,
                "valid_actions": ["move"],
            }
        )
        await seat._next()
        # One the SDK cannot parse, and whose error quotes it.
        await seat.ask({**self._request(2, side=SECRET), "request_id": "unparsable"})
        # One nobody answers in time.
        await seat.ask({**self._request(4), "request_id": "late", "timeout_ms": 600})
        await seat.send({"type": "turn_result", "details": secret, **secret})
        await seat.send({"type": "phase_change", "state": secret})
        await seat.send({"type": "error", "code": "boom", "message": SECRET})
        await seat.send({"type": "session_control", "action": SECRET, "reason": SECRET})
        await seat.send({"type": "round_result", "round_id": "r1", "result": secret})
        await seat.send(
            {
                "type": "match_end",
                "reason": "complete",
                "results": [{"seat": 0, "score": 1, "board": SECRET, **secret}],
                **secret,
            }
        )


class _Forgetful(ChessBot):
    """The made-up game's bot class. It is chess's, so its ``game_type`` is too."""


#: Shows enough to play by, and one field of the result.
_MADE_UP_ROW = GameFields(
    turn=frozenset({"side", "legal_moves", "clock.my_bank_ms"}), match_end=frozenset({"reason"})
)


@pytest.mark.parametrize("row", [None, _MADE_UP_ROW], ids=["no row", "a row"])
async def test_a_secret_reaches_no_tool_and_no_log(
    row: GameFields | None,
    monkeypatch: pytest.MonkeyPatch,
    process_log: io.StringIO,
) -> None:
    monkeypatch.setitem(MOVE_GAMES, "madeup", _Forgetful)
    if row is not None:
        monkeypatch.setitem(GAME_FIELDS, "madeup", row)
    match = _SecretMatch()
    if row is None:  # the agent sees no move to play, so the bridge answers
        request = match._request
        match._request = lambda ply, **s: {**request(ply, **s), "timeout_ms": 1_000}  # type: ignore[method-assign]
    replies = await _walk(match, monkeypatch)
    log = process_log.getvalue()

    assert SECRET not in json.dumps(replies)
    assert SECRET not in log
    for tool in TOOL_OUTPUT:
        assert set(_names(replies[tool])) <= _allowed(tool, row or GameFields()), tool
    states = [r["state"] for r in replies["wait_for_turn"] if r["status"] == "your_turn"]
    assert states
    if row is None:
        assert all(state == {} for state in states)
        assert replies["get_match_state"][-1]["match_end"] == {}
    else:
        assert set(_names(states)) == row.turn
        assert replies["get_match_state"][-1]["match_end"] == {"reason": "complete"}
    # The log still says what happened, and names no move.
    assert "falling back to a random legal move" in log
    assert "answer rejected ((withheld)): (withheld) -- 60000ms remaining" in log
    assert "turn_request failed to parse [ChessStateParseError]" in log
    assert "Server error [boom]: (withheld)" in log
    assert "a line was withheld (client.py:" in log  # session_control's
    assert "Traceback" not in log
    assert not any(move in log for move in match._request(0)["state"]["legal_moves"])


# ---------------------------------------------------------------------------
# The log guard
# ---------------------------------------------------------------------------


def _written(record: logging.LogRecord) -> str:
    assert LogGuard().filter(record)
    return logging.Formatter("%(message)s").format(record)


def _record(template: str, *args: Any, name: str = "chipzen", error: bool = False) -> Any:
    exc_info = None
    if error:
        try:
            raise ValueError(SECRET)
        except ValueError:
            exc_info = sys.exc_info()
    return logging.LogRecord(name, logging.INFO, "client.py", 7, template, args, exc_info)


def test_a_line_nobody_listed_is_withheld() -> None:
    token = match_game.set("chess")
    try:
        assert _written(_record("new line: %s", SECRET)) == (
            "chess match: a line was withheld (client.py:7)"
        )
        own = _record("%s went wrong", "it", name="chipzen_mcp.bridge", error=True)
        assert _written(own) == "it went wrong [ValueError]"
    finally:
        match_game.reset(token)


def test_an_answer_the_sdk_replaced_is_logged_without_the_state(
    process_log: io.StringIO,
) -> None:
    """The SDK prints this line itself, so it has to be led past the guard."""
    token = match_game.set("chess")
    try:
        replaced.ReplacedAnswers().crashed(ValueError(SECRET), f"move {SECRET}")
    finally:
        match_game.reset(token)
    log = process_log.getvalue()
    assert SECRET not in log
    assert "Bot.decide() raised an exception [ValueError]" in log
    assert f"{replaced.REPLACED}(withheld). Sent (withheld) instead." in log


def test_a_poker_answer_the_sdk_replaced_is_logged_in_full(process_log: io.StringIO) -> None:
    replaced.ReplacedAnswers().report("decide() returned None, not an Action", "fold")
    assert f"{replaced.REPLACED}decide() returned None, not an Action. Sent fold instead.\n" in (
        process_log.getvalue()
    )


def test_poker_lines_are_untouched() -> None:
    line = _written(_record("Action rejected (%s)", SECRET, error=True))
    assert line.startswith(f"Action rejected ({SECRET})\nTraceback")


async def test_each_matchs_bot_says_which_game_its_lines_are_about() -> None:
    config = McpConfig(token=TOKEN, bot_id="b1", supported_games=(POKER, "chess"))
    bots = ExternalSession(config, TurnRegistry())._bots()

    def made(*games: str) -> str:
        for game in games:
            bots[game]()
        return match_game.get()

    assert copy_context().run(made, "chess") == "chess"
    assert copy_context().run(made, "chess", POKER) == POKER


def test_the_listed_lines_are_the_sdks() -> None:
    """A reworded line would be withheld; this says so when it happens."""
    known = {
        node.value
        for name in ("client.py", "external.py", "close_codes.py", "replaced.py")
        for node in ast.walk(ast.parse((SDK / name).read_text(encoding="utf-8")))
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    }
    assert (WHOLE_LINES | PARTIAL_LINES.keys()) <= known
    assert set(SdkLogTap.REQUIRED_TEMPLATES) <= WHOLE_LINES
