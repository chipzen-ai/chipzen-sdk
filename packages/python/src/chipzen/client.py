"""WebSocket client for connecting a :class:`ChipzenBot` to a Chipzen server.

Implements the Chipzen two-layer protocol:

- Layer 1 (Transport): ``docs/protocol/TRANSPORT-PROTOCOL.md``
- Layer 2 (Poker):     ``docs/protocol/POKER-GAME-STATE-PROTOCOL.md``
- Layer 2 (Big Bad Bots): ``docs/protocol/BIGBADBOTS-GAME-STATE-PROTOCOL.md``
- Chess and Fog of War: ``docs/CHESS-BOTS.md``

Handles the connection lifecycle: ``authenticate``, ``hello`` handshake,
``match_start``, per-round ``round_start`` / ``turn_request`` /
``turn_result`` / ``phase_change`` / ``round_result`` dispatch, heartbeat
``ping``/``pong``, and safe handling of ``action_rejected`` retries.

The server ``hello``'s ``game.state_shape`` picks the parser (LAYER2-COMMON
section 2). Absent, ``27tripledraw`` and ``pineapple`` take the poker path,
unchanged. ``bigbadbots`` parses each ``turn_request`` into its Big Bad Bots
model, bounds each decision by the request's ``timeout_ms`` and answers with
the protocol's default when the bot raises or runs out of time. ``chess`` and
``fogofwar`` do the same with a move from the request's ``legal_moves``. Any
other shape ends the session before the client ``hello`` is sent.
"""

from __future__ import annotations

import asyncio
import dataclasses
import inspect
import json
import logging
import time
from collections.abc import Callable
from typing import Any

from chipzen import __version__ as _VERSION  # noqa: N812
from chipzen.bigbadbots import STATE_SHAPE as BIGBADBOTS_STATE_SHAPE
from chipzen.bigbadbots import StateParseError, parse_bigbadbots_turn_request
from chipzen.bigbadbots_bot import BigBadBotsBot, checked_answer, fallback_action
from chipzen.bot import ChipzenBot
from chipzen.chess import MAX_ANSWERS_PER_REQUEST as CHESS_MAX_ANSWERS
from chipzen.chess import STATE_SHAPE as CHESS_STATE_SHAPE
from chipzen.chess import ChessStateParseError, parse_chess_turn_request
from chipzen.chess_bot import MoveListBot, is_move_answer
from chipzen.chess_bot import fallback_action as chess_fallback_action
from chipzen.close_codes import PROTOCOL_CLOSE_LOG, ProtocolCloseError, protocol_close_from
from chipzen.closed_output import survive_closed_output
from chipzen.fogofwar import STATE_SHAPE as FOGOFWAR_STATE_SHAPE
from chipzen.fogofwar import parse_fogofwar_turn_request
from chipzen.match_end import own_seat
from chipzen.models import (
    POKER_STATE_SHAPES,
    Action,
    GameState,
    UnsupportedStateShapeError,
    _turn_seat_context,
    state_shape_of,
)
from chipzen.replaced import ReplacedAnswers
from chipzen.retry import DEFAULT_RETRY_POLICY, RetryPolicy

logger = logging.getLogger("chipzen")

# Protocol versions this client implements. Sent in the ``authenticate`` /
# client ``hello`` so the server can negotiate a mutually supported version.
SUPPORTED_PROTOCOL_VERSIONS = ["1.0"]

#: How long before a Big Bad Bots request's ``timeout_ms`` runs out the SDK
#: stops waiting for the bot and sends the default instead, so the answer
#: still reaches the server in time.
BIGBADBOTS_SEND_MARGIN_MS = 20

#: The same margin for a chess or Fog of War request, used for a bot
#: that is not a :class:`chipzen.ChessBot` / :class:`chipzen.FogOfWarBot`; those
#: set their own ``send_margin_ms``.
CHESS_SEND_MARGIN_MS = 150

#: The move-list games: one ``move`` call, every legal move listed in
#: the request. Fog of War is chess's session flow with a masked state.
MOVE_LIST_STATE_SHAPES = (CHESS_STATE_SHAPE, FOGOFWAR_STATE_SHAPE)

#: The step games: each request carries its whole clock in ``timeout_ms`` and
#: is sent again, with the same ``request_id``, when its bot reconnects. Their
#: ``game_type`` and ``state_shape`` have the same name.
STEP_GAMES = (BIGBADBOTS_STATE_SHAPE, *MOVE_LIST_STATE_SHAPES)


def _extract_match_id(url: str) -> str:
    """Extract a match UUID from a ``.../ws/match/{match_id}/...`` URL."""
    parts = url.rstrip("/").split("/")
    for i, part in enumerate(parts):
        if part == "match" and i + 1 < len(parts):
            return parts[i + 1]
    return "unknown"


def _safe_fallback_action(valid_actions: list[str], state: GameState | None = None) -> Action:
    """Return a safe fallback for an ``action_rejected`` retry.

    Prefers ``check`` when legal, otherwise ``fold``. Mirrors the server's
    auto-action policy (see TRANSPORT-PROTOCOL section 8.12). An OFC turn offers
    exactly ``["place"]``, so it gets the protocol's default placement, built
    from ``state`` (see :func:`_ofc_default_placement`).
    """
    if "check" in valid_actions:
        return Action.check()
    if "fold" in valid_actions:
        return Action.fold()
    if "place" in valid_actions:
        return _ofc_default_placement(state)
    # Last resort: echo the first valid action the server offered.
    if valid_actions:
        return Action(action=valid_actions[0])
    return Action.fold()


def _resolve_all_in(action: Action, valid_actions: list[str], max_raise: int) -> Action:
    """Turn an ``Action.all_in()`` into the shove the table offers.

    Poker tables offer no ``all_in`` action: a shove is ``raise`` to
    ``max_raise`` (POKER-GAME-STATE-PROTOCOL section 2), and sending
    ``all_in`` gets ``action_rejected``. So an all-in is resolved against the
    offered actions at send time: ``raise`` to ``max_raise`` when ``raise`` is
    offered, else ``call`` when ``call`` is offered (a call is capped at your
    stack), else ``check``. A table that does offer ``all_in`` gets it as is.
    Every other action is returned unchanged.
    """
    if action.action != "all_in" or "all_in" in valid_actions:
        return action
    if "raise" in valid_actions:
        return Action.raise_to(max_raise)
    if "call" in valid_actions:
        return Action.call()
    return Action.check()


def _ofc_default_placement(state: GameState | None = None) -> Action:
    """Pineapple OFC: the protocol's default placement.

    OFC-GAME-STATE-PROTOCOL section 5.9, which is also what the server
    substitutes for a seat that times out: each card goes to the row with the
    most remaining capacity, ties toward the back (``bottom``, then ``middle``,
    then ``top``). The first ``state.place`` of ``state.cards_to_place`` are
    placed and the next ``state.must_discard`` are discarded, so the result is
    legal for any state the server sends.

    Without a state (an ``action_rejected`` for a turn this session never saw)
    it is an empty placement, which the server rejects and then applies its own
    default for, as it would for no answer at all.
    """
    if state is None:
        return Action.place([])

    capacity = dict(state.row_capacity)
    # Back to front, then any row name this release has not heard of.
    order: list[str] = [name for name in ("bottom", "middle", "top") if name in capacity]
    order += [name for name in capacity if name not in order]

    cards = list(state.cards_to_place)
    placements: list[tuple[str, str]] = []
    for card in cards[: state.place]:
        # max() keeps the first of equals, so a tie stays nearer the back.
        best = max(order, key=capacity.__getitem__, default=None)
        if best is None or capacity[best] <= 0:
            break
        placements.append((card, best))
        capacity[best] -= 1
    return Action.place(placements, cards[state.place : state.place + state.must_discard])


async def _send_json(ws: Any, message: dict) -> None:
    await ws.send(json.dumps(message))


class BotDecisionError(Exception):
    """Raised when ``bot.decide()`` (or a lifecycle hook) errors and
    ``safe_mode=False``.

    Distinguished from transport/connection errors so the caller treats it as
    terminal (a deterministic bot bug, not a transient disconnect) and does NOT
    reconnect-retry it. See chipzen-ai/chipzen-sdk#52 (decide) and #80
    (lifecycle hooks).
    """


#: Close code the platform puts on a match socket whose seat another
#: connection of the same bot took over (chipzen-sdk#242). The lobby uses the
#: same code for the same reason.
CLOSE_REPLACED_BY_NEW_CONNECTION = 4000

#: The close reason, and the ``code`` of the ``error`` frame sent just before
#: that close.
REPLACED_BY_NEW_CONNECTION = "replaced_by_new_connection"

#: The one line logged when a match socket is taken over.
SEAT_REPLACED_LOG = "match %s: seat taken over by another connection of this bot; not reconnecting"


class SeatReplacedError(Exception):
    """Raised by the session loop when another connection of this bot took the
    match seat over: an ``error`` frame with code ``replaced_by_new_connection``,
    or a ``4000`` close.

    The match did not end; it goes on on the newer socket. Reconnecting would
    only take the seat back, so callers end the match's task instead.
    """


#: The ``code`` of the ``error`` frame the server sends, just before it closes the
#: socket, when the client's ``hello`` did not declare the match's game in
#: ``supported_games`` (TRANSPORT-PROTOCOL section 9.1).
CLIENT_GAME_UNSUPPORTED = "EXTAPI_CLIENT_GAME_UNSUPPORTED"

#: The one line logged when a match is refused because of its game.
GAME_UNSUPPORTED_LOG = "match %s: %s; not reconnecting"


class GameUnsupportedError(Exception):
    """This client cannot play the match's game, so it was not seated.

    Raised when the server refuses the client's ``hello`` with an ``error``
    frame whose code is :data:`CLIENT_GAME_UNSUPPORTED`. The match is over for
    this client: the same ``hello`` would be refused again, so it is never
    retried. ``game_type`` is the match's game (``None`` when the server did
    not name it) and ``reason`` the server's message.
    """

    def __init__(self, reason: str = "", *, game_type: str | None = None) -> None:
        self.code = CLIENT_GAME_UNSUPPORTED
        self.reason = reason
        self.game_type = game_type
        super().__init__(
            f"this client cannot play the match's game ({game_type or 'not named'}): "
            f"{reason or 'no reason given'} Play it with a bot for that game, or declare "
            "the game in supported_games if your bot can play it"
        )


#: The outcome of a match whose connection was lost for good (:class:`ConnectionLostError`).
CONNECTION_LOST = "connection_lost"

#: The one line logged when a match ends that way.
CONNECTION_LOST_LOG = "match %s: %s; not reconnecting"


class ConnectionLostError(Exception):
    """The connection to a step game was lost, and the seat was not given back.

    Raised when a step game (:data:`STEP_GAMES`) ends with a ``match_end`` that
    the relay made itself (``source: "gateway"``) and that has no ``results``:
    the server refused this connection, so this client does not know how the
    match ended. It is never retried and is not a result.
    """

    def __init__(self) -> None:
        self.code = CONNECTION_LOST
        super().__init__(
            "connection lost: the server did not give the seat back, and how the match "
            "ended is not known here"
        )


def _is_relay_refusal(match_end: dict[str, Any]) -> bool:
    """True for a ``match_end`` the relay made itself, which says nothing of a result."""
    return match_end.get("source") == "gateway" and not match_end.get("results")


class _ConnectionGone(Exception):  # noqa: N818 - internal signal, never leaves the session
    """The socket closed while the bot was still deciding."""


class _StepSeat:
    """What the client remembers of one step-game match while its connection changes.

    One per match, handed to each of the match's sessions. After a reconnect the
    server sends the pending request again, with the same ``request_id`` and the
    time left, because it never read the answer. So the answer is kept and sent
    again, and a decision still running is waited for, never started twice.
    """

    def __init__(self, *, step_game: bool = False) -> None:
        #: Known from the ``matched`` push, or learned from the server ``hello``.
        self.step_game = step_game
        #: This bot's seat, once a message named it (any game). A new connection may
        #: not be told again.
        self.own_seat: int | None = None
        #: The last request received, on any connection.
        self.asked_id: Any = None
        #: The last request answered, while an ``action_rejected`` for it can be retried.
        self.request: dict[str, Any] = {}
        #: The last answer, and the request it is for.
        self.answer: Action | None = None
        self.answer_id: Any = None
        #: Move-list games: the different moves sent for ``answer_id``, in order.
        self.moves: list[Any] = []
        #: ``decide()``'s time for the last answer, until the bot's hook was told.
        self.unreported_ms: float | None = None
        #: The decision that is running, or finished while there was no connection.
        self.decision: asyncio.Future[Any] | None = None
        #: The request it will answer; ``None`` once that one got the fallback.
        self.decision_id: str | None = None
        self.decision_started = 0.0
        #: Big Bad Bots: the previous fight action as applied, keyed by round. The
        #: server's default for a missed tick repeats it if it was
        #: block/move_in/move_out and resets every round (protocol section 3.5).
        self.last_fight: dict[str, Any] = {"round": None, "action": None}
        #: What ``last_fight`` was before the last answer, in case that is rejected.
        self.fight_before: dict[str, Any] = dict(self.last_fight)

    def deciding(self, request_id: Any) -> bool:
        """Whether ``decision`` is the one for ``request_id``."""
        return (
            self.decision is not None
            and self.decision_id is not None
            and self.decision_id == request_id
        )

    def busy(self, request_id: Any) -> bool:
        """Whether the bot is still deciding another request."""
        return (
            self.decision is not None and not self.decision.done() and not self.deciding(request_id)
        )

    def answered(self, request_id: Any) -> bool:
        """Whether ``answer`` is the one to ``request_id``."""
        return self.answer is not None and self.answer_id == request_id

    def keep(self, request_id: Any, action: Action, *, retry: bool = False) -> None:
        """``action`` is the answer to ``request_id`` from here on."""
        move = action.params.get("move")
        self.moves = [*self.moves, move] if retry else [move]
        self.answer, self.answer_id = action, request_id


def _is_seat_replaced_close(exc: BaseException) -> bool:
    """True if ``exc`` is a websockets close whose received code is 4000."""
    rcvd = getattr(exc, "rcvd", None)
    return getattr(rcvd, "code", None) == CLOSE_REPLACED_BY_NEW_CONNECTION


async def run_bot(
    url: str,
    bot: ChipzenBot,
    *,
    max_retries: int | None = None,
    retry_policy: RetryPolicy | None = None,
    token: str | None = None,
    ticket: str | None = None,
    match_id: str | None = None,
    client_name: str = "chipzen-sdk",
    client_version: str = _VERSION,
    safe_mode: bool = True,
    user_agent: str | None = None,
    supported_games: list[str] | None = None,
) -> dict | None:
    """Connect a bot to the Chipzen server and play until the match ends.

    Args:
        url: WebSocket URL, e.g.
             ``ws://localhost:8001/ws/match/{match_id}/{participant_id}``
             or ``.../ws/match/{match_id}/bot`` for internal bots.
        bot: Your bot instance.
        max_retries: Reconnect attempt **cap**. When given, overrides the
            attempt count from ``retry_policy`` (the policy's backoff knobs
            still apply). When ``None`` (default), the policy's
            ``max_reconnect_attempts`` is used.
        retry_policy: :class:`chipzen.retry.RetryPolicy` controlling reconnect
            attempts + exponential backoff. Defaults to
            :data:`chipzen.retry.DEFAULT_RETRY_POLICY` (5 attempts, 500ms
            initial backoff doubling to a 30s cap).
        token: Bot API token (for the ``/bot`` endpoint).
        ticket: Single-use ticket (for competitive endpoints).
        match_id: Match UUID. Extracted from the URL if not provided.
        client_name: Client software name sent in the ``hello`` handshake.
        client_version: Client software version sent in the ``hello``
            handshake. Defaults to the installed SDK version
            (chipzen-ai/chipzen-sdk#41).
        safe_mode: When ``True`` (default), an exception raised by
            ``bot.decide()`` is logged and folded (on an OFC turn, which has
            no fold, the protocol's default placement is sent). Set ``False``
            for dev/eval so the first exception propagates
            (chipzen-ai/chipzen-sdk#52).
        user_agent: Override the WS ``User-Agent`` header. Defaults to
            ``chipzen-sdk-python/<version>`` (chipzen-ai/chipzen-sdk#46).
        supported_games: The games this client can actually play, declared in
            the client ``hello`` as ``supported_games`` — a list of
            ``game_type`` strings (``"poker"``, ``"draw27"``, ``"ofc"``).
            ``None`` (the default) **omits the field entirely**, and the
            platform reads an absent declaration as "poker only" — so the
            default wire bytes are unchanged. See
            ``docs/protocol/LAYER2-COMMON.md`` section 2: at a non-poker table
            a client that has not declared the seat's game is rejected before
            it is seated (``EXTAPI_CLIENT_GAME_UNSUPPORTED``, close ``4002``).
            Declaring a ``game_type`` asserts you implement everything in that
            game's Layer 2 document — do not declare a game your ``decide()``
            cannot produce actions for. A :class:`chipzen.BigBadBotsBot`
            declares ``["bigbadbots"]`` when this is ``None``.

    Returns:
        The ``match_end`` payload, or ``None`` if the connection closed without
        a clean ``match_end`` after exhausting retries, or another connection
        of this bot took the seat over (a ``4000`` close; not retried).

    Raises:
        ProtocolCloseError: the server closed the match socket with a terminal
            4xxx code such as ``4013`` (no mutually supported protocol
            version). Logged once with the code and reason; not retried. See
            :mod:`chipzen.close_codes`.
        GameUnsupportedError: the server refused the client's ``hello`` because
            it did not declare the match's game. Logged once; not retried.
        ConnectionLostError: the relay ended a step game without a result.
            Logged once; not retried.
    """
    survive_closed_output()
    try:
        from websockets.asyncio.client import connect
    except ImportError:
        try:
            from websockets import connect  # type: ignore[assignment]
        except ImportError as exc:
            raise ImportError(
                "The 'websockets' package is required. Install it with:\n  pip install websockets"
            ) from exc

    if match_id is None:
        match_id = _extract_match_id(url)

    ua = user_agent or f"chipzen-sdk-python/{client_version}"
    policy = retry_policy if retry_policy is not None else DEFAULT_RETRY_POLICY
    # An explicit max_retries caps the attempt count; the policy still supplies
    # the backoff progression.
    max_attempts = max_retries if max_retries is not None else policy.max_reconnect_attempts

    # One counter, as on the external path, but reset only once a session made
    # progress (the server hello plus a game frame). Resetting on every connect
    # meant a server that accepts and then closes was retried forever
    # (chipzen-sdk#244).
    retries = 0
    progressed = [False]
    seat = _StepSeat()

    def _on_progress() -> None:
        progressed[0] = True

    while retries <= max_attempts:
        progressed[0] = False
        try:
            async with connect(url, user_agent_header=ua) as ws:
                return await _run_session(
                    ws,
                    bot,
                    match_id=match_id,
                    token=token,
                    ticket=ticket,
                    client_name=client_name,
                    client_version=client_version,
                    safe_mode=safe_mode,
                    supported_games=supported_games,
                    on_progress=_on_progress,
                    seat=seat,
                )

        except asyncio.CancelledError:
            raise
        except SeatReplacedError:
            # Another connection of this bot holds the seat now; reconnecting
            # would only take it back.
            logger.warning(SEAT_REPLACED_LOG, match_id)
            return None
        except ProtocolCloseError as exc:
            # A terminal 4xxx close (4013 protocol_mismatch, ...): the server
            # will refuse a reconnect the same way. Surface it, no retries.
            logger.error(PROTOCOL_CLOSE_LOG, match_id, exc)
            raise
        except GameUnsupportedError as exc:
            # The same hello would be refused again: surface it, no retries.
            logger.error(GAME_UNSUPPORTED_LOG, match_id, exc)
            raise
        except ConnectionLostError as exc:
            logger.error(CONNECTION_LOST_LOG, match_id, exc)
            raise
        except BotDecisionError:
            # A deterministic bot bug (safe_mode=False) — terminal, not a
            # transient disconnect. Do not reconnect-retry; propagate so the
            # process exits non-zero.
            raise
        except Exception:
            if progressed[0]:
                retries = 0  # the session got going: a fresh budget for this drop
            retries += 1
            if retries > max_attempts:
                logger.exception("Max reconnection attempts reached, giving up")
                raise
            wait = policy.backoff_ms(retries) / 1000.0
            logger.warning(
                "Connection lost, retrying in %.1fs (attempt %d/%d)",
                wait,
                retries,
                max_attempts,
            )
            await asyncio.sleep(wait)
    return None


def own_games(bot: object) -> list[str] | None:
    """The games ``bot``, a bot or a bot class, declares by its type.

    ``None`` for a poker bot, which declares nothing.
    """
    bot_class = bot if isinstance(bot, type) else type(bot)
    if issubclass(bot_class, BigBadBotsBot):
        return [BIGBADBOTS_STATE_SHAPE]
    if issubclass(bot_class, MoveListBot):
        return [str(bot.game_type)]  # type: ignore[attr-defined]
    return None


async def _run_session(
    ws: Any,
    bot: ChipzenBot,
    *,
    match_id: str,
    token: str | None,
    ticket: str | None,
    client_name: str,
    client_version: str,
    safe_mode: bool = True,
    supported_games: list[str] | None = None,
    on_progress: Callable[[], None] | None = None,
    seat: _StepSeat | None = None,
    on_hook_error: Callable[[str, Exception | None], None] | None = None,
) -> dict | None:
    """Execute a single connected session: handshake + message loop.

    ``on_progress``, if given, is called once, on the first frame after the
    server ``hello`` that is not a ``ping`` or an ``error``: the session made
    real progress.
    ``run_bot`` uses it to decide whether a later drop gets a fresh retry
    budget. At a step game only a request not seen before is progress: the one
    the server sends again after every reconnect is not.

    ``seat`` is what a step game keeps across its sessions: pass the same one to
    every session of a match. Without it the session starts afresh.

    ``on_hook_error``, for ``validate``, is told the name of each hook that raised
    and what, or ``None`` for an ``async`` hook, which never runs. It changes
    nothing else.

    Returns the ``match_end`` payload on a clean finish, or ``None`` if the
    handshake failed / the socket closed without a ``match_end``.

    Raises:
        SeatReplacedError: another connection of this bot took the seat over
            (a ``4000`` close, or the ``replaced_by_new_connection`` error
            frame that comes just before it).
        ProtocolCloseError: the server closed with a terminal 4xxx code (see
            :mod:`chipzen.close_codes`), for example ``4013``.
        GameUnsupportedError: the server refused this client because its
            ``hello`` did not declare the match's game.
        ConnectionLostError: the relay ended a step game without a result.
    """
    try:
        return await _session_loop(
            ws,
            bot,
            match_id=match_id,
            token=token,
            ticket=ticket,
            client_name=client_name,
            client_version=client_version,
            safe_mode=safe_mode,
            supported_games=supported_games,
            on_progress=on_progress,
            seat=seat if seat is not None else _StepSeat(),
            on_hook_error=on_hook_error,
        )
    except Exception as exc:
        if _is_seat_replaced_close(exc):
            raise SeatReplacedError(
                f"match socket closed {CLOSE_REPLACED_BY_NEW_CONNECTION}"
            ) from exc
        terminal = protocol_close_from(exc)
        if terminal is not None:
            raise terminal from exc
        raise


async def _session_loop(
    ws: Any,
    bot: ChipzenBot,
    *,
    match_id: str,
    token: str | None,
    ticket: str | None,
    client_name: str,
    client_version: str,
    safe_mode: bool = True,
    supported_games: list[str] | None = None,
    on_progress: Callable[[], None] | None = None,
    seat: _StepSeat,
    on_hook_error: Callable[[str, Exception | None], None] | None = None,
) -> dict | None:
    """The body of :func:`_run_session`: handshake + message loop."""
    replaced = ReplacedAnswers(token, ticket)

    async def _decide(state: GameState) -> tuple[Action, float]:
        """Run ``bot.decide`` OFF the session loop, with timing + safe_mode.

        ``bot.decide`` is synchronous user code and may legitimately block for
        the whole decision clock -- an LLM agent thinking, or the MCP bridge
        waiting on the agent's ``act`` call (up to ~28.5s at the 30s casual
        clock). Running it inline on the session's event loop would pin that
        loop: the same loop holds the External-API lobby WS (keepalive/ping) and
        co-schedules every concurrent match, so one outstanding decision left
        past the ~20s keepalive drops the lobby server-side and cascades into
        lost sibling matches (chipzen-ai/Chipzen#3904). Dispatch it to a worker
        thread via :func:`asyncio.to_thread` so the loop keeps answering
        heartbeats and servicing other matches while a decision is outstanding,
        all the way to the real clock. Each match has its own bot instance and
        the MCP bridge's registry is already thread-safe, so concurrent
        off-loop decisions are safe.

        Returns ``(action, decision_ms)``. Under ``safe_mode`` a raised
        exception, and a return that is not an :class:`Action`, are reported on
        stderr (:mod:`chipzen.replaced`) and folded; otherwise they are a
        :class:`BotDecisionError` so the caller treats them as terminal. An OFC
        turn has no fold, so it gets the protocol's default placement.
        """
        start = time.monotonic()

        def _fallback() -> Action:
            if "place" in state.valid_actions:
                return _safe_fallback_action(state.valid_actions, state)
            return Action.fold()

        action: Any = None
        try:
            action = await asyncio.to_thread(bot.decide, state)
        except Exception as exc:
            if not safe_mode:
                logger.exception("Bot.decide() raised an exception")
                raise BotDecisionError(str(exc)) from exc
            action = _fallback()
            replaced.crashed(exc, action.action)
        if not isinstance(action, Action):
            message = f"decide() returned {type(action).__name__}, not an Action"
            if not safe_mode:
                raise BotDecisionError(message)
            action = _fallback()
            replaced.report(message, action.action)
        action = _resolve_all_in(action, state.valid_actions, state.max_raise)
        return action, (time.monotonic() - start) * 1000.0

    def _call_hook(name: str, *args: Any) -> None:
        """Invoke a bot lifecycle hook with the same safe-mode guard as decide().

        A user exception in a lifecycle/stats callback must never tear down
        the WS session (chipzen-ai/chipzen-sdk#80): historically the raise
        killed the connection, the reconnect loop logged only "Connection
        lost, retrying" (hiding the real traceback), and the reconnect never
        re-attached — the bot zombied into an auto-substitute forfeit. Log
        the full traceback loudly at ERROR and keep the session alive.

        Under ``safe_mode=False`` (dev/eval) the exception propagates as
        :class:`BotDecisionError` so the bug surfaces immediately —
        mirroring the ``decide()`` semantics above.
        """
        hook = getattr(bot, name)
        try:
            returned = hook(*args)
            if on_hook_error is not None and inspect.iscoroutine(returned):
                returned.close()
                on_hook_error(name, None)
        except Exception as exc:
            if on_hook_error is not None:
                on_hook_error(name, exc)
            logger.exception(
                "Bot lifecycle hook %s() raised an exception; "
                "ignoring it and continuing the session",
                name,
            )
            if not safe_mode:
                raise BotDecisionError(str(exc)) from exc

    # --- Step games: what Big Bad Bots, chess and Fog of War share --------
    # The requests this connection has received. One the bot has answered comes
    # again on a NEW connection because the answer never arrived, so the answer
    # is sent again there, once. On the same connection it is only a repeat.
    asked: set[str] = set()

    async def _send_kept_answer() -> None:
        assert seat.answer is not None
        await _send_json(
            ws,
            {
                "type": "turn_action",
                "match_id": match_id,
                "request_id": seat.answer_id,  # MUST echo
                **seat.answer.to_wire(),
            },
        )
        if seat.unreported_ms is not None:
            decision_ms, seat.unreported_ms = seat.unreported_ms, None
            _call_hook("on_decision_latency", decision_ms)

    # time.monotonic() when the last step request arrived.
    step_arrived_at = 0.0

    async def _answer_step(request: dict, arrived_at: float) -> None:
        """Answer one request of a step game, or send its kept answer again.

        ``arrived_at`` is the :func:`time.monotonic` value when it was received.
        """
        nonlocal step_arrived_at
        request_id = request.get("request_id")
        seat.asked_id = request_id
        has_id = isinstance(request_id, str)
        repeated = has_id and request_id in asked
        if not repeated:
            step_arrived_at = arrived_at
        if has_id:
            asked.add(str(request_id))
        if has_id and not repeated and seat.answered(request_id):
            logger.info(
                "%s request %s: asked again after a lost connection; sending the same answer",
                state_shape,
                request_id,
            )
            if seat.request.get("request_id") == request_id:
                seat.request = dict(request)  # with the time left now
            await _send_kept_answer()
            return
        if repeated and is_chess:
            # The server may deliver a request more than once; a second answer
            # on the same connection would be a message it did not ask for, and
            # it counts against the message limit.
            logger.info("%s request %s: ignoring the repeat", state_shape, request_id)
            return
        try:
            if is_chess:
                action, decision_ms = await _decide_chess(request, arrived_at)
            else:
                action, decision_ms = await _decide_bigbadbots(request, arrived_at)
        except _ConnectionGone:
            # The decision goes on, and answers the request when it is sent
            # again. The message loop reads what had arrived, then the close.
            logger.info(
                "%s request %s: connection lost while deciding; reconnecting meanwhile",
                state_shape,
                request_id,
            )
            return
        if seat.request.get("request_id") != request_id:
            seat.fight_before = dict(seat.last_fight)
        seat.request = dict(request)
        if action is None:
            return
        seat.keep(request_id, action)
        seat.unreported_ms = decision_ms
        if is_bigbadbots:
            _remember_fight(request, action)
        await _send_kept_answer()

    async def _think(request_id: Any, state: Any, started: float, budget_ms: int) -> Any:
        """``bot.decide(state)`` on a worker thread, for at most ``budget_ms``.

        Joins the decision already running for this request, if there is one. It
        cannot be interrupted, so when the time runs out
        (:class:`asyncio.TimeoutError`) or the socket closes first
        (:class:`_ConnectionGone`) it runs on.
        """
        if not seat.deciding(request_id):
            # ``ChipzenBot.decide`` is typed for poker; here it takes the game's model.
            decide: Any = bot.decide
            seat.decision = asyncio.ensure_future(asyncio.to_thread(decide, state))
            # So that a result nobody waits for is not reported as never retrieved.
            seat.decision.add_done_callback(lambda t: t.cancelled() or t.exception())
            seat.decision_id = request_id if isinstance(request_id, str) else None
            seat.decision_started = started
        task = seat.decision
        assert task is not None
        wait_closed = getattr(ws, "wait_closed", None)
        gone = asyncio.ensure_future(wait_closed()) if callable(wait_closed) else None
        try:
            await asyncio.wait(
                {task} if gone is None else {task, gone},
                timeout=budget_ms / 1000.0,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            if gone is not None:
                gone.cancel()
        if task.done():
            seat.decision = seat.decision_id = None
            return task.result()
        if gone is not None and gone.done() and not gone.cancelled():
            raise _ConnectionGone
        seat.decision_id = None  # this request gets the fallback now
        raise asyncio.TimeoutError

    def _told(action: Action | None) -> str:
        """An action as the log names it."""
        if action is None:
            return "nothing"
        return f"{action.action} {action.params.get('move', '')}".rstrip()

    def _thinking_since(request_id: Any) -> float:
        return seat.decision_started if seat.deciding(request_id) else time.monotonic()

    # --- Big Bad Bots turn handling -------------------------------------
    # Only used when the server hello declares ``state_shape: bigbadbots``.

    def _remember_fight(request: dict, action: Action) -> None:
        """An answer to a fight tick is what the server repeats on the next miss."""
        state = request.get("state")
        if isinstance(state, dict) and state.get("phase") == "fight":
            seat.last_fight = {"round": state.get("round"), "action": action.action}

    def _previous_fight_action(request: dict) -> str | None:
        state = request.get("state")
        current_round = state.get("round") if isinstance(state, dict) else None
        if seat.last_fight["round"] is not None and seat.last_fight["round"] == current_round:
            action: str | None = seat.last_fight["action"]
            return action
        return None

    def _bbb_default(request: dict) -> Action | None:
        return fallback_action(request, _previous_fight_action(request))

    def _bbb_fallback(request: dict, why: str) -> Action | None:
        action = _bbb_default(request)
        logger.warning(
            "Big Bad Bots request %s: %s; sending the protocol default %s",
            request.get("request_id"),
            why,
            action.to_wire() if action is not None else "(none: the server applies its own)",
        )
        return action

    async def _decide_bigbadbots(request: dict, arrived_at: float) -> tuple[Action | None, float]:
        """Answer one Big Bad Bots ``turn_request``: the bot's action or the default.

        Never sends a silent wrong action. The protocol default (section 3.5)
        replaces the bot's answer, with a warning, when the payload fails to
        parse, ``decide`` raises (``safe_mode``), ``decide`` returns something
        malformed (:func:`~chipzen.bigbadbots_bot.checked_answer`), or
        ``decide`` is still running
        ``BIGBADBOTS_SEND_MARGIN_MS`` before ``timeout_ms`` ends. A timed-out
        ``decide`` cannot be interrupted (it runs on a worker thread), so
        while it is still running every later request gets the default
        directly. Under ``safe_mode=False`` a parse failure, a raise or a
        malformed answer is a :class:`BotDecisionError`; a slow answer is not.
        """
        start = _thinking_since(request.get("request_id"))

        def _elapsed() -> float:
            return (time.monotonic() - start) * 1000.0

        if seat.busy(request.get("request_id")):
            return _bbb_fallback(request, "the previous decision is still running"), _elapsed()

        try:
            state = dataclasses.replace(
                parse_bigbadbots_turn_request(request), _arrived_at=arrived_at
            )
        except StateParseError as exc:
            logger.exception("Big Bad Bots turn_request failed to parse")
            if not safe_mode:
                raise BotDecisionError(str(exc)) from exc
            return _bbb_fallback(request, "the payload failed to parse"), _elapsed()

        budget_ms = max(state.timeout_ms - BIGBADBOTS_SEND_MARGIN_MS, 1)
        try:
            action = await _think(request.get("request_id"), state, start, budget_ms)
        except _ConnectionGone:
            raise
        except asyncio.TimeoutError:
            return _bbb_fallback(request, f"no answer within {budget_ms}ms"), _elapsed()
        except Exception as exc:
            if not safe_mode:
                logger.exception("Bot.decide() raised an exception")
                raise BotDecisionError(str(exc)) from exc
            default = _bbb_default(request)
            replaced.crashed(exc, _told(default))
            return default, _elapsed()

        try:
            action = checked_answer(action, state.valid_actions)
        except ValueError as exc:
            message = f"decide() returned {exc}"
            if not safe_mode:
                raise BotDecisionError(message) from exc
            default = _bbb_default(request)
            replaced.report(message, _told(default))
            return default, _elapsed()
        return action, _elapsed()

    # --- Chess / Fog of War turn handling ---------------------------------
    # Only used when the server hello declares ``state_shape: chess`` or
    # ``fogofwar`` (the request is parsed by the table's shape). The SDK
    # never works out legality: every answer it sends is a member of the
    # request's ``legal_moves``, which the platform computed.

    def _parse_move_request(request: dict) -> Any:
        if state_shape == FOGOFWAR_STATE_SHAPE:
            return parse_fogofwar_turn_request(request)
        return parse_chess_turn_request(request)

    def _chess_default(request: dict, state: Any) -> Action | None:
        action: Action | None = None
        if state is not None and isinstance(bot, MoveListBot):
            try:
                move = bot.fallback_move(state)
            except Exception:  # noqa: BLE001 - a broken override must not cost the move
                logger.exception("%s.fallback_move() raised", type(bot).__name__)
                move = None
            if isinstance(move, str) and move in state.legal_moves:
                action = Action.move(move)
        return action if action is not None else chess_fallback_action(request)

    def _chess_fallback(request: dict, state: Any, why: str) -> Action | None:
        action = _chess_default(request, state)
        logger.warning(
            "%s request %s: %s; sending %s",
            state_shape,
            request.get("request_id"),
            why,
            action.to_wire() if action is not None else "nothing (the request lists no move)",
        )
        return action

    async def _decide_chess(request: dict, arrived_at: float) -> tuple[Action | None, float]:
        """Answer one chess ``turn_request``: the bot's move or a listed fallback.

        Mirrors :func:`_decide_bigbadbots`: a parse failure, a raise
        (``safe_mode``), an answer that is not one of ``legal_moves`` or a
        decision still running ``send_margin_ms`` before ``timeout_ms`` ends
        gets the fallback move instead, with a warning. In chess an
        unanswered move loses on time, so the fallback is always sent.
        """
        start = _thinking_since(request.get("request_id"))

        def _elapsed() -> float:
            return (time.monotonic() - start) * 1000.0

        try:
            state = dataclasses.replace(_parse_move_request(request), _arrived_at=arrived_at)
        except ChessStateParseError as exc:  # FogOfWarStateParseError is one too
            logger.exception("%s turn_request failed to parse", state_shape)
            if not safe_mode:
                raise BotDecisionError(str(exc)) from exc
            return _chess_fallback(request, None, "the payload failed to parse"), _elapsed()

        if seat.busy(request.get("request_id")):
            fallback = _chess_fallback(request, state, "the previous decision is still running")
            return fallback, _elapsed()

        margin = getattr(bot, "send_margin_ms", CHESS_SEND_MARGIN_MS)
        if isinstance(margin, bool) or not isinstance(margin, int) or margin < 0:
            margin = CHESS_SEND_MARGIN_MS
        budget_ms = max(state.timeout_ms - margin, 1)
        try:
            action = await _think(request.get("request_id"), state, start, budget_ms)
        except _ConnectionGone:
            raise
        except asyncio.TimeoutError:
            return _chess_fallback(request, state, f"no answer within {budget_ms}ms"), _elapsed()
        except Exception as exc:
            if not safe_mode:
                logger.exception("Bot.decide() raised an exception")
                raise BotDecisionError(str(exc)) from exc
            default = _chess_default(request, state)
            replaced.crashed(exc, _told(default))
            return default, _elapsed()

        if not is_move_answer(action, state):
            answer = _told(action) if isinstance(action, Action) else type(action).__name__
            message = f"decide() returned {answer}, not a move from legal_moves"
            if not safe_mode:
                raise BotDecisionError(message)
            default = _chess_default(request, state)
            replaced.report(message, _told(default))
            return default, _elapsed()
        return action, _elapsed()

    def _chess_retry_move(request: dict, tried: list[Any]) -> str | None:
        """A listed move for a retry after ``action_rejected``, not one already sent.

        A :class:`ChessBot`'s :meth:`~chipzen.ChessBot.fallback_move` first,
        then the request's ``legal_moves`` in order. Only moves the request
        lists; the SDK never works out legality.
        """
        raw_state = request.get("state")
        legal = raw_state.get("legal_moves") if isinstance(raw_state, dict) else None
        listed = [m for m in legal or [] if isinstance(m, str)]
        if isinstance(bot, MoveListBot):
            try:
                state = _parse_move_request(request)
                state = dataclasses.replace(state, _arrived_at=step_arrived_at)
                preferred = bot.fallback_move(state)
            except Exception:  # noqa: BLE001 - a broken override must not cost the retry
                logger.exception("%s.fallback_move() raised during a retry", type(bot).__name__)
                preferred = None
            if isinstance(preferred, str) and preferred in listed and preferred not in tried:
                return preferred
        return next((m for m in listed if m not in tried), None)

    # --- Layer 1 handshake --------------------------------------------
    auth_msg: dict[str, Any] = {
        "type": "authenticate",
        "match_id": match_id,
    }
    if token is not None:
        auth_msg["token"] = token
    elif ticket is not None:
        auth_msg["ticket"] = ticket
    else:
        # Sidecar / localhost dev may accept an empty token. Production
        # endpoints require one of {token, ticket}.
        auth_msg["token"] = ""
    await _send_json(ws, auth_msg)

    raw_hello = await ws.recv()
    server_hello = json.loads(raw_hello)
    if server_hello.get("type") == "error" and server_hello.get("code") == (
        REPLACED_BY_NEW_CONNECTION
    ):
        # Taken over during the handshake; a 4000 close follows.
        raise SeatReplacedError(REPLACED_BY_NEW_CONNECTION)
    if server_hello.get("type") != "hello":
        logger.error(
            "Expected 'hello' from server, got %r",
            server_hello.get("type"),
        )
        return None

    selected_version = server_hello.get("selected_version")
    server_versions = server_hello.get("supported_versions", []) or []
    if selected_version and selected_version not in SUPPORTED_PROTOCOL_VERSIONS:
        logger.error(
            "Server selected unsupported protocol version %r (client supports %s)",
            selected_version,
            SUPPORTED_PROTOCOL_VERSIONS,
        )
        return None
    if not selected_version and server_versions:
        if not any(v in SUPPORTED_PROTOCOL_VERSIONS for v in server_versions):
            logger.error(
                "No mutually supported protocol version (server=%s, client=%s)",
                server_versions,
                SUPPORTED_PROTOCOL_VERSIONS,
            )
            return None

    # LAYER2-COMMON section 2: branch on ``state_shape`` before parsing any
    # state. An NLHE hello carries no ``game`` descriptor (shape ``None``), so
    # every poker table keeps the path it has always taken. A shape this
    # release cannot parse ends the session rather than being read as NLHE.
    try:
        state_shape = state_shape_of(server_hello)
    except UnsupportedStateShapeError as exc:
        logger.error("Server hello has a malformed game descriptor: %s", exc)
        return None
    is_bigbadbots = state_shape == BIGBADBOTS_STATE_SHAPE
    is_chess = state_shape in MOVE_LIST_STATE_SHAPES  # chess or Fog of War
    if is_bigbadbots or is_chess:
        seat.step_game = True
    if not is_bigbadbots and not is_chess and state_shape not in POKER_STATE_SHAPES:
        logger.error("%s", UnsupportedStateShapeError(state_shape))
        return None
    if isinstance(bot, BigBadBotsBot) and not is_bigbadbots:
        logger.error(
            "%s is a BigBadBotsBot but the table's state_shape is %r; it cannot play here",
            type(bot).__name__,
            state_shape,
        )
        return None
    if isinstance(bot, MoveListBot) and state_shape != bot.game_type:
        logger.error(
            "%s plays %s but the table's state_shape is %r; it cannot play here",
            type(bot).__name__,
            bot.game_type,
            state_shape,
        )
        return None
    if supported_games is None:
        supported_games = own_games(bot)

    # #4245 / epic chipzen-ai/Chipzen#4200: the client's declared game
    # vocabulary. Appended LAST and only when the caller declared something,
    # so a bot that declares nothing sends the exact same five keys in the
    # exact same order it has always sent — the platform reads an absent
    # ``supported_games`` as "poker only", which is what every deployed bot
    # relies on. ``supported_games`` is on the server's handshake field
    # allowlist; any other key name closes the socket.
    client_hello: dict[str, Any] = {
        "type": "hello",
        "match_id": match_id,
        "supported_versions": SUPPORTED_PROTOCOL_VERSIONS,
        "client_name": client_name,
        "client_version": client_version,
    }
    if supported_games is not None:
        client_hello["supported_games"] = list(supported_games)
    await _send_json(ws, client_hello)
    logger.info(
        "Handshake complete: version=%s game_type=%s",
        selected_version or "?",
        server_hello.get("game_type", "?"),
    )

    # --- Session state tracked across messages ------------------------
    your_seat: int = 0
    dealer_seat: int = 0
    # Whether this session saw the frame that carries each one. A reconnect
    # runs a fresh session that sees neither ``match_start`` nor this hand's
    # ``round_start``; until it does, the seat comes from ``turn_request.seat``
    # and the button from the hand's blinds (chipzen-ai/chipzen-sdk#199).
    seat_known = False
    dealer_known = False
    current_round_id: str = ""
    last_seq: int | None = None
    # The last turn we answered, kept so an ``action_rejected`` for it can be
    # retried with a fallback built from that turn's state (an OFC default
    # placement needs the cards and the row capacity).
    last_turn: GameState | None = None

    # --- Main message loop --------------------------------------------
    async for raw in ws:
        arrived_at = time.monotonic()
        try:
            payload: dict[str, Any] = json.loads(raw)
        except (TypeError, ValueError):
            logger.warning("Received non-JSON frame, ignoring")
            continue

        msg_type = payload.get("type")
        if seat.own_seat is None:
            seat.own_seat = own_seat(payload)
        if seat.step_game:
            moved_on = msg_type == "turn_request" and payload.get("request_id") != seat.asked_id
        else:
            # Not an ``error``: the server greets a client it then refuses.
            moved_on = msg_type not in ("ping", "error")
        if on_progress is not None and moved_on:
            on_progress()
            on_progress = None
        seq = payload.get("seq")
        if isinstance(seq, int):
            if last_seq is not None and seq != last_seq + 1:
                logger.warning(
                    "Sequence gap detected: expected %d, got %d",
                    last_seq + 1,
                    seq,
                )
            last_seq = seq

        if msg_type == "ping":
            # Heartbeat: server expects a ``pong`` within 5000ms.
            await _send_json(ws, {"type": "pong", "match_id": match_id})

        elif msg_type == "session_token":
            # Informational -- SDK does not currently use the session token.
            logger.debug("Received session_token")

        elif msg_type == "match_start":
            # Determine this bot's seat from the seats array.
            for seat_info in payload.get("seats", []) or []:
                if seat_info.get("is_self"):
                    your_seat = int(seat_info.get("seat", 0))
                    seat_known = True
                    break
            _call_hook("on_match_start", payload)

        elif msg_type == "round_start":
            state = payload.get("state", {}) or {}
            if "dealer_seat" in state:
                dealer_seat = int(state["dealer_seat"])
                dealer_known = True
            current_round_id = str(payload.get("round_id", current_round_id))
            _call_hook("on_round_start", payload)

        elif msg_type == "turn_request":
            # ``turn_request`` has no round_id of its own; inject the one we
            # learned from the most recent ``round_start`` so the bot can
            # correlate turns to rounds.
            if "round_id" not in payload and current_round_id:
                payload = {**payload, "round_id": current_round_id}
            if is_bigbadbots or is_chess:
                await _answer_step(payload, arrived_at)
                continue
            turn_seat, turn_dealer = _turn_seat_context(
                payload,
                your_seat=your_seat,
                dealer_seat=dealer_seat,
                seat_known=seat_known,
                dealer_known=dealer_known,
            )
            state = GameState.from_turn_request(
                payload,
                your_seat=turn_seat,
                dealer_seat=turn_dealer,
            )
            last_turn = state
            action, decision_ms = await _decide(state)
            await _send_json(
                ws,
                {
                    "type": "turn_action",
                    "match_id": match_id,
                    "request_id": payload.get("request_id"),  # MUST echo
                    **action.to_wire(),
                },
            )
            _call_hook("on_decision_latency", decision_ms)

        elif msg_type == "action_rejected" and is_bigbadbots:
            # Retry once with the request's protocol default, which is always
            # well-shaped (section 3.7); a second rejection gets no retry and
            # the server applies the default itself when the time runs out.
            logger.warning(
                "Action rejected (%s): %s -- %sms remaining",
                payload.get("reason"),
                payload.get("message", ""),
                payload.get("remaining_ms", 0),
            )
            request_id = payload.get("request_id")
            if seat.request.get("request_id") != request_id:
                logger.warning("No retry for rejected request %s", request_id)
                continue
            rejected, seat.request = seat.request, {}
            # The default repeats the tick before this one, not the rejected answer.
            seat.last_fight = dict(seat.fight_before)
            retry = _bbb_fallback(rejected, "the answer was rejected")
            if retry is not None:
                _remember_fight(rejected, retry)
                seat.keep(request_id, retry, retry=True)
                await _send_kept_answer()

        elif msg_type == "action_rejected" and is_chess:
            # Answer again with a listed move not sent yet for this request.
            # The platform reads at most CHESS_MAX_ANSWERS answers per request
            # (the answer and two retries) while time is left; a 3rd rejected
            # answer stands as a miss and gets no action_rejected.
            details = payload.get("details")
            remaining = payload.get("remaining_ms", 0)
            logger.warning(
                "%s answer rejected (%s): %s -- %sms remaining",
                state_shape,
                details.get("code") if isinstance(details, dict) else payload.get("reason"),
                payload.get("message", ""),
                remaining,
            )
            request_id = payload.get("request_id")
            if seat.request.get("request_id") != request_id:
                logger.warning("No retry for rejected request %s", request_id)
                continue
            # An answer sent again after a reconnect is not a new one: the
            # first copy was never read, or the server has counted both.
            tried: list[Any] = seat.moves if seat.answered(request_id) else []
            if len(tried) >= CHESS_MAX_ANSWERS:
                logger.warning(
                    "No retry for rejected request %s: %d answers sent, the most the "
                    "platform reads",
                    request_id,
                    len(tried),
                )
                continue
            if isinstance(remaining, int) and not isinstance(remaining, bool) and remaining <= 0:
                logger.warning("No retry for rejected request %s: no time left", request_id)
                continue
            retry_move = _chess_retry_move(seat.request, tried)
            if retry_move is None:
                logger.warning("No other listed move to retry rejected request %s", request_id)
                continue
            try:
                retry = Action.move(retry_move)
            except ValueError:
                continue
            seat.keep(request_id, retry, retry=True)
            await _send_kept_answer()

        elif msg_type == "action_rejected":
            # Retry within ``remaining_ms`` using the SAME request_id.
            reason = payload.get("reason")
            message = payload.get("message", "")
            remaining = payload.get("remaining_ms", 0)
            # Chipzen v0.3.53+ includes ``valid_actions`` in the rejection
            # payload so the SDK can pick a legal retry instead of guessing.
            # Older servers omit the field; fall back to ["check","fold"]
            # — the previous behavior — which still beats no retry at all
            # but produces a second rejection when neither is legal (the
            # auto-substitute streak observed in the alpha matrix
            # 2026-05-04/05).
            valid = payload.get("valid_actions") or ["check", "fold"]
            logger.warning(
                "Action rejected (%s): %s -- %dms remaining, "
                "retrying with safe fallback (valid=%s)",
                reason,
                message,
                remaining,
                valid,
            )
            rejected_id = str(payload.get("request_id", ""))
            rejected_turn = (
                last_turn if last_turn is not None and last_turn.request_id == rejected_id else None
            )
            safe = _safe_fallback_action(valid, rejected_turn)
            await _send_json(
                ws,
                {
                    "type": "turn_action",
                    "match_id": match_id,
                    "request_id": payload.get("request_id"),
                    **safe.to_wire(),
                },
            )

        elif msg_type == "turn_result":
            details = payload.get("details")
            if is_bigbadbots and isinstance(details, dict) and details.get("phase") == "fight":
                # The action as applied (after defaults and corrections) is
                # what the server repeats on a missed tick.
                last_fight = seat.last_fight
                last_fight["round"] = details.get("round", last_fight["round"])
                last_fight["action"] = details.get("action", last_fight["action"])
            _call_hook("on_turn_result", payload)

        elif msg_type == "phase_change":
            _call_hook("on_phase_change", payload)

        elif msg_type == "round_result":
            _call_hook("on_round_result", payload)

        elif msg_type == "action_timeout":
            logger.info(
                "Server auto-applied %s after timeout",
                payload.get("auto_action", "?"),
            )

        elif msg_type == "session_control":
            logger.info(
                "Session control: %s (%s)",
                payload.get("action"),
                payload.get("reason"),
            )

        elif msg_type == "error":
            if payload.get("code") == REPLACED_BY_NEW_CONNECTION:
                # A 4000 close follows; end here rather than wait for it.
                raise SeatReplacedError(REPLACED_BY_NEW_CONNECTION)
            if payload.get("code") == CLIENT_GAME_UNSUPPORTED:
                # A close follows, or a relay's match_end; neither is a result.
                refused_game = payload.get("game_type")
                raise GameUnsupportedError(
                    str(payload.get("message") or ""),
                    game_type=refused_game if isinstance(refused_game, str) else None,
                )
            logger.error(
                "Server error [%s]: %s",
                payload.get("code"),
                payload.get("message"),
            )

        elif msg_type == "reconnected":
            # We are mid-session after a reconnect; resume.
            logger.info("Reconnected at round %s", payload.get("round_number"))
            # Re-learn seat context exactly as from ``match_start``: on a
            # re-attach this session never saw ``match_start`` (and even a
            # mid-match reconnect runs a fresh _run_session whose local
            # ``your_seat`` reset to 0), so without this every resumed turn
            # would be built with your_seat=0 (chipzen-ai/chipzen-sdk#119).
            for seat_info in payload.get("seats", []) or []:
                if seat_info.get("is_self"):
                    your_seat = int(seat_info.get("seat", 0))
                    seat_known = True
                    break
            _call_hook("on_reconnected", payload)
            pending = payload.get("pending_request")
            if pending and (is_bigbadbots or is_chess):
                await _answer_step(pending, arrived_at)
            elif pending:
                # Treat the pending request exactly like a ``turn_request``.
                turn_seat, turn_dealer = _turn_seat_context(
                    pending,
                    your_seat=your_seat,
                    dealer_seat=dealer_seat,
                    seat_known=seat_known,
                    dealer_known=dealer_known,
                )
                state = GameState.from_turn_request(
                    pending,
                    your_seat=turn_seat,
                    dealer_seat=turn_dealer,
                )
                last_turn = state
                action, decision_ms = await _decide(state)
                await _send_json(
                    ws,
                    {
                        "type": "turn_action",
                        "match_id": match_id,
                        "request_id": pending.get("request_id"),
                        **action.to_wire(),
                    },
                )
                _call_hook("on_decision_latency", decision_ms)

        elif msg_type == "match_end":
            if seat.step_game and _is_relay_refusal(payload):
                # Still the bot's last message, so that it can clean up.
                _call_hook("on_match_end", {**payload, CONNECTION_LOST: True})
                raise ConnectionLostError
            _call_hook("on_match_end", payload)
            return payload

        else:
            # Forward compatibility: silently ignore unknown message types.
            logger.debug("Ignoring unknown message type %r", msg_type)

    # Socket closed without a match_end.
    return None
