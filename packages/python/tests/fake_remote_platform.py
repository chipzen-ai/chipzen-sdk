"""A local fake of the remote-play lobby and match gateway, for tests.

It speaks the wire protocol over real sockets and nothing else: it has no game
rules. A match replays recorded frames, or a recorded game (chess in
``data/recorded_chess_game.json``, Fog of War in
``data/recorded_fog_game.json``), and the fake only checks that the client
answers as the protocol says:

* the lobby: ``authenticate``, server ``hello``, client ``hello``, a ``ping``
  that must get its ``pong``, then the frames of a script (``matched`` pushes);
* the gateway: the token in the ``Sec-WebSocket-Protocol`` header, the
  ``authenticate`` / ``hello`` handshake with the server's field allowlist, the
  ``supported_games`` check, then the match;
* every frame the client sends during a match: at most 10 messages in any
  second, where the first answer to each request and a ``pong`` are not
  counted, and nothing the server did not ask for;
* a chess match whose connection is lost (``ChessMatch(cuts=...)``): the next
  connection gets the pending request again, with the time left, or is refused.

What the client did wrong is collected in :attr:`FakeRemotePlatform.problems`.
"""

from __future__ import annotations

import asyncio
import copy
import json
import time
from collections import deque
from pathlib import Path
from typing import Any

from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

from chipzen.external import BOT_TOKEN_SUBPROTOCOL

TOKEN = "cz_extbot_test"
MESSAGES_PER_SECOND = 10

#: Every key the server accepts in a handshake frame; any other closes the socket.
HANDSHAKE_FIELDS = {
    "type",
    "match_id",
    "ticket",
    "token",
    "supported_versions",
    "client_name",
    "client_version",
    "supported_games",
}


def _recorded(name: str) -> dict[str, Any]:
    path = Path(__file__).parent / "data" / name
    game: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return game


def _public_game_config(game: str) -> dict[str, Any]:
    path = Path(__file__).parents[1] / "src" / "chipzen" / "fixtures" / game / "move.json"
    config: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))["match_start"][
        "game_config"
    ]
    return config


_GAME = _recorded("recorded_chess_game.json")
#: The recorded game: one ``{"fen", "legal_moves", "move"}`` per ply.
CHESS_PLIES: list[dict[str, str]] = _GAME["plies"]
CHESS_MOVES: list[str] = [ply["move"] for ply in CHESS_PLIES]

#: The public ``chess-1.0`` ``match_start.game_config``.
CHESS_GAME_CONFIG = _public_game_config("chess")

#: The additive ``game`` block of a chess ``hello`` and ``matched``.
CHESS_DESCRIPTOR = {
    "game_type": "chess",
    "variant": "chess",
    "actions": ["move"],
    "phases": ["move"],
    "state_shape": "chess",
}

#: The recorded Fog of War game, one entry per ply: what the seat to move is
#: shown (``legal_moves``, ``visible``, ``pieces``, ``castling``), its ``move``,
#: and ``fen``, the whole position, which :class:`FogMatch` never sends.
FOG_PLIES: list[dict[str, str]] = _recorded("recorded_fog_game.json")["plies"]
FOG_MOVES: list[str] = [ply["move"] for ply in FOG_PLIES]
#: The public ``fogofwar-1.0`` ``match_start.game_config``.
FOG_GAME_CONFIG = _public_game_config("fogofwar")
#: The ``game`` block of a Fog of War ``hello`` and ``matched``.
FOG_DESCRIPTOR = {
    "game_type": "fogofwar",
    "variant": "fogofwar",
    "actions": ["move"],
    "phases": ["move"],
    "state_shape": "fogofwar",
}


class ConnectionCut(Exception):  # noqa: N818 - the script, not a mistake
    """The script cut this connection; the match goes on without it."""


class Match:
    """What every fake match shares: its ids, its game and what the client sent."""

    game_type = "poker"
    #: Extra keys of this match's ``matched`` push. Poker's push names no game.
    matched_extra: dict[str, Any] = {}
    #: Extra keys of the server ``hello``.
    hello_extra: dict[str, Any] = {}

    def __init__(self, match_id: str) -> None:
        self.match_id = match_id
        self.connects = 0
        self.client_hello: dict[str, Any] = {}
        #: Every text frame the client sent on the match socket, as sent.
        self.sent: list[str] = []
        #: Every frame the client was sent on the match socket, one list per connection.
        self.told: list[list[dict[str, Any]]] = []
        self.answers: list[dict[str, Any]] = []
        self.over = asyncio.Event()
        #: The connections after this many are refused, as a seat that is not given back.
        self.refuse_after: int | None = None

    def matched(self, **extra: Any) -> dict[str, Any]:
        return {
            "type": "matched",
            "match_id": self.match_id,
            "participant_id": f"p-{self.match_id}",
            "gateway_ws_url": f"/ws/external/match/{self.match_id}/p-{self.match_id}",
            "rated": False,
            **self.matched_extra,
            **extra,
        }

    async def play(self, seat: _Seat) -> None:
        raise NotImplementedError


class ScriptedMatch(Match):
    """Replays frames, waiting for one answer after each ``turn_request``."""

    def __init__(self, match_id: str, game_type: str, frames: list[dict[str, Any]]) -> None:
        super().__init__(match_id)
        self.game_type = game_type
        self._frames = frames
        if game_type != "poker":
            block = {
                "game_type": game_type,
                "variant": game_type,
                "state_shape": {"draw27": "27tripledraw", "ofc": "pineapple"}[game_type],
            }
            self.matched_extra = {
                "game_type": game_type,
                "game": block,
                "decision_timeout_ms": 30000,
            }
            self.hello_extra = {"game": block}

    async def play(self, seat: _Seat) -> None:
        for frame in self._frames:
            frame = {**frame, "match_id": self.match_id}
            if frame["type"] == "turn_request":
                await seat.ask(frame)
            else:
                await seat.send(frame)


class ChessMatch(Match):
    """The recorded chess game, with the client on ``bot_seat`` (seat 0 is White).

    ``reject_at``: at these plies the client's first answer is rejected, and
    the next one is taken. ``repeat_at``: at these plies the same request is
    delivered twice, and once more after it was answered. ``ping_at``: a
    ``ping`` goes out just before the request.

    ``cuts``: what happens to the connection at a ply, one entry for each time
    the request is sent there (or would be). The next connection is asked again,
    and an answer is taken once the entries have run out.

    * ``"before"``: lost before the request goes out (the opponent is thinking);
    * ``"thinking"``: lost while the bot decides;
    * ``"1012"``: the same, with a close frame;
    * ``"unread"``: the answer is sent, and lost with the connection;
    * ``"half-open"``: nothing passes any more, and nobody is told;
    * ``"rejected"``: the answer is read and rejected, and the rejection is lost;
    * ``"retry-unread"``: rejected, and the next answer is lost.
    """

    game_type = "chess"
    #: The recorded game, and what the client is told about it.
    plies = CHESS_PLIES
    moves = CHESS_MOVES
    game_config = CHESS_GAME_CONFIG
    descriptor = CHESS_DESCRIPTOR

    def __init__(
        self,
        match_id: str,
        bot_seat: int,
        *,
        reject_at: tuple[int, ...] = (),
        repeat_at: tuple[int, ...] = (),
        ping_at: tuple[int, ...] = (),
        cuts: dict[int, list[str]] | None = None,
        refuse_after: int | None = None,
    ) -> None:
        super().__init__(match_id)
        self.bot_seat = bot_seat
        self._reject_at = reject_at
        self._repeat_at = repeat_at
        self._ping_at = ping_at
        self._cuts = {ply: list(kinds) for ply, kinds in (cuts or {}).items()}
        self.refuse_after = refuse_after
        #: Answers that were lost with their connection, and the rejected ones.
        self.lost: list[dict[str, Any]] = []
        self.rejected: list[dict[str, Any]] = []
        #: The ``timeout_ms`` of every request as sent, by ply.
        self.asked: dict[int, list[int]] = {}
        # Where the match is, whatever connection the client has.
        self._started = False
        self._ply = 0
        self._banks = [self.game_config["rule_set"]["bank_ms"]] * 2
        self._asked_at: float | None = None
        rules = self.game_config["rule_set"]
        self.matched_extra = {
            "game_type": self.game_type,
            "game": self.descriptor,
            "rule_set_id": self.game_config["rule_set_id"],
            "window_ms": rules["window_ms"],
            "bank_ms": rules["bank_ms"],
            "ply_cap": rules["ply_cap"],
        }
        self.hello_extra = {"game": self.descriptor}

    def _request(self, ply: int, banks: list[int]) -> dict[str, Any]:
        window = self.game_config["rule_set"]["window_ms"]
        seat = ply % 2
        return {
            "type": "turn_request",
            "seat": seat,
            "request_id": f"req_{self.match_id}_{ply}",
            "timeout_ms": window + banks[seat],
            "valid_actions": ["move"],
            "state": {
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
                "side": "white" if seat == 0 else "black",
                "variant": "standard",
                "ply": ply,
                "start_fen": self.plies[0]["fen"],
                "moves": self.moves[:ply],
                "fen": self.plies[ply]["fen"],
                "legal_moves": self.plies[ply]["legal_moves"].split(),
                "clock": {
                    "window_ms": window,
                    "my_bank_ms": banks[seat],
                    "opp_bank_ms": banks[1 - seat],
                },
            },
        }

    async def play(self, seat: _Seat) -> None:
        rules = self.game_config["rule_set"]
        seats = [
            {"seat": s, "participant_id": f"p-{s}", "display_name": f"seat {s}"} for s in (0, 1)
        ]
        if not self._started:  # a new connection is not told again
            self._started = True
            await seat.send(
                {
                    "type": "match_start",
                    "seats": [{**s, "is_self": s["seat"] == self.bot_seat} for s in seats],
                    "game_config": {**self.game_config, "seed_commitment": "0" * 64},
                    "turn_timeout_ms": 1000,
                    "your_seat": self.bot_seat,
                }
            )
        while self._ply < len(self.moves):
            ply, expected = self._ply, self.moves[self._ply]
            if ply % 2 != self.bot_seat:
                self._ply += 1
                continue  # the recorded opponent's move; the client is sent nothing
            if ply in self._ping_at:
                await seat.ping()
            cuts = self._cuts.get(ply)
            cut = cuts.pop(0) if cuts else None
            if cut == "before":
                await seat.cut()
            request = self._request(ply, self._banks)
            if self._asked_at is None:
                self._asked_at = time.monotonic()
            before_ms = int((time.monotonic() - self._asked_at) * 1000)
            request["timeout_ms"] -= before_ms
            self.asked.setdefault(ply, []).append(request["timeout_ms"])
            if cut is not None:
                await seat.ask_and_cut(request, cut, self)
            answer, used_ms = await seat.ask(
                request, reject_first=ply in self._reject_at, repeat=ply in self._repeat_at
            )
            self._banks[self.bot_seat] -= max(0, before_ms + used_ms - rules["window_ms"])
            self._asked_at = None
            self._ply += 1
            if answer.get("action") != "move" or answer.get("params") != {"move": expected}:
                seat.problem(f"ply {ply}: expected {expected}, got {answer}")
            if ply in self._repeat_at:
                await seat.send(request)
        winner = (len(self.moves) - 1) % 2
        await seat.send(
            {
                "type": "match_end",
                "reason": "complete",
                "results": [
                    {
                        **{k: s[k] for k in ("seat", "participant_id")},
                        "rank": 1 if s["seat"] == winner else 2,
                        "score": int(s["seat"] == winner),
                        "bot_errors": [],
                    }
                    for s in seats
                ],
            }
        )


class FogMatch(ChessMatch):
    """The recorded Fog of War game: :class:`ChessMatch`, each request masked as recorded."""

    game_type = "fogofwar"
    plies = FOG_PLIES
    moves = FOG_MOVES
    game_config = FOG_GAME_CONFIG
    descriptor = FOG_DESCRIPTOR

    def _request(self, ply: int, banks: list[int]) -> dict[str, Any]:
        request = super()._request(ply, banks)
        state, shown = request["state"], self.plies[ply]
        del state["fen"], state["moves"]
        state["variant"] = "fog"
        state["my_moves"] = self.moves[ply % 2 : ply : 2]
        state["visible"] = shown["visible"].split()
        state["pieces"] = {piece[1:]: piece[0] for piece in shown["pieces"].split()}
        state["castling"] = shown["castling"]
        return request


class _Seat:
    """The server's side of one match socket."""

    def __init__(self, ws: Any, match: Match, problems: list[str]) -> None:
        self._ws = ws
        self._match = match
        self._problems = problems
        self._seq = 0
        self._counted: deque[float] = deque()
        self._pongs_due = 0

    def problem(self, text: str) -> None:
        self._problems.append(f"{self._match.match_id}: {text}")

    async def send(self, frame: dict[str, Any]) -> None:
        self._seq += 1
        envelope = {
            "type": frame["type"],
            "match_id": self._match.match_id,
            "seq": self._seq,
            "server_ts": "2026-01-01T00:00:00.000Z",
        }
        self._match.told[-1].append(copy.deepcopy({**frame, **envelope}))
        await self._ws.send(json.dumps({**frame, **envelope}))

    async def ping(self) -> None:
        self._pongs_due += 1
        await self.send({"type": "ping"})

    def _count(self, frame: dict[str, Any]) -> None:
        now = time.monotonic()
        self._counted.append(now)
        while self._counted and now - self._counted[0] > 1.0:
            self._counted.popleft()
        if len(self._counted) > MESSAGES_PER_SECOND:
            self.problem(f"over {MESSAGES_PER_SECOND} messages in a second: {frame}")

    async def _next(self) -> dict[str, Any]:
        raw = await self._ws.recv()
        self._match.sent.append(raw)
        if len(raw) > 4096:
            self.problem(f"a frame of {len(raw)} bytes")
        frame: dict[str, Any] = json.loads(raw)
        return frame

    def _pong(self, frame: dict[str, Any]) -> bool:
        if frame.get("type") != "pong":
            return False
        self._pongs_due -= 1
        if self._pongs_due < 0:
            self.problem("a pong nobody asked for")
        return True

    async def cut(self) -> None:
        self._ws.transport.abort()
        raise ConnectionCut

    async def ask_and_cut(self, request: dict[str, Any], cut: str, match: ChessMatch) -> None:
        """Send ``request`` and lose the connection as ``cut`` says (see ``ChessMatch``)."""
        await self.send(request)
        if cut == "thinking":
            await asyncio.sleep(0.1)  # the request has arrived, and the bot is at it
        elif cut == "1012":
            await asyncio.sleep(0.1)
            await self._ws.close(1012)
            raise ConnectionCut
        elif cut == "unread":
            match.lost.append(await self._next())
        elif cut == "half-open":
            self._ws.transport.pause_reading()  # so no pong either
            connects, give_up = match.connects, time.monotonic() + 10
            while match.connects == connects and time.monotonic() < give_up:
                await asyncio.sleep(0.01)
        elif cut in ("rejected", "retry-unread"):
            match.rejected.append(await self._next())
            if cut == "retry-unread":
                await self._reject(request, 0)
                match.lost.append(await self._next())
        await self.cut()

    async def _reject(self, request: dict[str, Any], used_ms: int) -> None:
        await self.send(
            {
                "type": "action_rejected",
                "request_id": request["request_id"],
                "reason": "answer rejected: not_in_legal_set",
                "message": "answer rejected: not_in_legal_set",
                "details": {"code": "not_in_legal_set"},
                "submitted_action": "move",
                "remaining_ms": request["timeout_ms"] - used_ms,
                "valid_actions": request["valid_actions"],
            }
        )

    async def ask(
        self, request: dict[str, Any], *, reject_first: bool = False, repeat: bool = False
    ) -> tuple[dict[str, Any], int]:
        """Send ``request`` and return ``(the answer taken, ms used)``."""
        await self.send(request)
        if repeat:
            await self.send(request)
        started = time.monotonic()
        first = True
        while True:
            frame = await self._next()
            if self._pong(frame):
                continue
            used_ms = int((time.monotonic() - started) * 1000)
            if (
                frame.get("type") != "turn_action"
                or frame.get("request_id") != request["request_id"]
                or frame.get("match_id") != self._match.match_id
            ):
                self._count(frame)
                self.problem(f"not an answer to {request['request_id']}: {frame}")
                continue
            self._match.answers.append(frame)
            if first and reject_first:
                first = False
                await self._reject(request, used_ms)
                continue
            if not first:
                self._count(frame)  # only the first answer to a request is free
            return frame, used_ms

    async def drain(self) -> None:
        """Read what is left until the client hangs up; only a ``pong`` may be."""
        try:
            while True:
                frame = await self._next()
                if not self._pong(frame):
                    self.problem(f"sent after its last request: {frame}")
        except ConnectionClosed:
            pass
        if self._pongs_due:
            self.problem(f"{self._pongs_due} pings got no pong")


class FakeRemotePlatform:
    """The lobby and the gateway on one local port.

    ``lobby_scripts`` is one script per lobby connection. A step is a frame to
    send, an :class:`asyncio.Event` or a number of seconds to wait for, or
    ``"close"`` to drop the lobby. After its script a lobby stays open.
    """

    def __init__(
        self,
        matches: list[Match],
        lobby_scripts: list[list[Any]] | None = None,
        *,
        relay_refusal: bool = True,
    ) -> None:
        self.matches = {match.match_id: match for match in matches}
        if lobby_scripts is None:  # one after the other
            lobby_scripts = [[step for m in matches for step in (m.matched(), m.over)]]
        self._lobby_scripts = lobby_scripts
        #: Whether a refused client gets the relay's ``match_end`` and 1000
        #: after the ``error`` frame, or the match server's own 4002 close.
        self._relay_refusal = relay_refusal
        self.lobby_connects = 0
        self.lobby_hellos: list[dict[str, Any]] = []
        self.problems: list[str] = []
        self._server: Any = None

    async def __aenter__(self) -> FakeRemotePlatform:
        def select(_connection: Any, offered: Any) -> str | None:
            return BOT_TOKEN_SUBPROTOCOL if BOT_TOKEN_SUBPROTOCOL in offered else None

        self._server = serve(self._handle, "127.0.0.1", 0, select_subprotocol=select)
        server = await self._server.__aenter__()
        self.port = server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self._server.__aexit__(*exc)

    @property
    def lobby_url(self) -> str:
        return f"ws://127.0.0.1:{self.port}/ws/external/bot/b1"

    async def _handle(self, ws: Any) -> None:
        path = ws.request.path
        try:
            if path.startswith("/ws/external/match/"):
                await self._gateway(ws, self.matches[path.split("/")[4]])
            else:
                await self._lobby(ws)
        except ConnectionClosed:
            pass

    async def _lobby(self, ws: Any) -> None:
        index = self.lobby_connects
        self.lobby_connects += 1
        if json.loads(await ws.recv()) != {"type": "authenticate", "token": TOKEN}:
            self.problems.append("lobby: bad authenticate")
        await ws.send(json.dumps({"type": "hello", "endpoint": "lobby"}))
        self.lobby_hellos.append(json.loads(await ws.recv()))
        await ws.send(json.dumps({"type": "ping"}))
        if json.loads(await ws.recv()) != {"type": "pong"}:
            self.problems.append("lobby: no pong")
        script = self._lobby_scripts[index] if index < len(self._lobby_scripts) else []
        for step in script:
            if step == "close":
                await ws.close(1011)
                return
            if isinstance(step, asyncio.Event):
                # Or until the client hangs up, so a failing test ends.
                waits = [asyncio.ensure_future(w) for w in (step.wait(), ws.wait_closed())]
                await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
                for wait in waits:
                    wait.cancel()
            elif isinstance(step, (int, float)):
                await asyncio.sleep(step)
            else:
                await ws.send(json.dumps(step))
        await ws.wait_closed()

    async def _gateway(self, ws: Any, match: Match) -> None:
        match.connects += 1
        over = True
        try:
            offered = ws.request.headers.get("Sec-WebSocket-Protocol", "")
            if [part.strip() for part in offered.split(",")] != [BOT_TOKEN_SUBPROTOCOL, TOKEN]:
                self.problems.append(f"{match.match_id}: bad token header {offered!r}")
            raw_auth = await ws.recv()
            hello = {
                "type": "hello",
                "match_id": match.match_id,
                "seq": 1,
                "server_ts": "2026-01-01T00:00:00.000Z",
                "supported_versions": ["1.0"],
                "selected_version": "1.0",
                "server_name": "fake",
                "game_type": match.game_type,
                "capabilities": ["reconnect"],
                **match.hello_extra,
            }
            match.told.append([copy.deepcopy(hello)])
            await ws.send(json.dumps(hello))
            raw_hello = await ws.recv()
            match.sent += [raw_auth, raw_hello]
            auth, match.client_hello = json.loads(raw_auth), json.loads(raw_hello)
            if auth.get("type") != "authenticate" or match.client_hello.get("type") != "hello":
                self.problems.append(f"{match.match_id}: bad handshake")
            if extra := (auth.keys() | match.client_hello.keys()) - HANDSHAKE_FIELDS:
                self.problems.append(f"{match.match_id}: unknown handshake fields {extra}")
            declared = match.client_hello.get("supported_games")
            if match.game_type != "poker" and match.game_type not in (declared or []):
                message = f"This match is `{match.game_type}`, which your client did not declare."
                game = {"game_type": match.game_type}
                await self._refuse(ws, match, "EXTAPI_CLIENT_GAME_UNSUPPORTED", message, **game)
                return
            if match.refuse_after is not None and match.connects > match.refuse_after:
                await self._refuse(ws, match, "duplicate_participant", "the seat is taken")
                return
            seat = _Seat(ws, match, self.problems)
            await match.play(seat)
            await seat.drain()
        except ConnectionCut:
            over = False
        finally:
            if over:
                match.over.set()

    async def _refuse(self, ws: Any, match: Match, code: str, message: str, **extra: Any) -> None:
        envelope = {"match_id": match.match_id, "seq": 1, "server_ts": "2026-01-01T00:00:00.000Z"}
        error = {
            "type": "error",
            "code": code,
            "message": message,
            **extra,
            **envelope,
        }
        await ws.send(json.dumps(error))
        if self._relay_refusal:
            end = {"type": "match_end", "reason": "match_end", "source": "gateway"}
            await ws.send(json.dumps({**end, **envelope, "seq": 2}))
            await ws.close(1000, "match_end")
        else:
            await ws.close(4002, "game_unsupported_by_client")
