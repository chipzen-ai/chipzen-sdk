"""External-API remote-play entry point: ``run_external_bot``.

Where :func:`chipzen.client.run_bot` connects a bot to a *known* match URL
(the containerized/upload path — the platform's executor hands the container
its ``/ws/match/{match_id}/{participant_id}`` URL), this module implements the
**external-API remote-play** path: a developer runs their bot on their own
machine, authenticates with a long-lived ``cz_extbot_`` token, and the platform
matches and dispatches them exactly like any other competitor.

The flow (documented in ``docs/EXTERNAL-API-BOT-PROTOCOL.md``)::

    lobby WS  /ws/external/bot/{bot_id}      (token in authenticate frame)
        -> server "hello"; the SDK answers with one optional client "hello"
           (client_name, client_version, capabilities, supported_games)
        -> "matched" notify (carries match_id + gateway_ws_url)
        -> per-match gateway WS  /ws/external/match/{mid}/{pid}
                                  (token in Sec-WebSocket-Protocol header)
        -> two-layer bot handshake + game loop to match_end

The **match data plane is identical** to the containerized path, so the game
loop here reuses :func:`chipzen.client._run_session` verbatim — the only
external-API-specific code is the lobby connection and the per-match gateway
handshake. A developer writes ONE :class:`chipzen.Bot` subclass and it works on
both paths.

The lobby is held open for the bot's whole session and each ``matched`` plays
in its own task, so the 15-second lobby heartbeat is answered even while a
multi-minute match is in flight. This is what lets a single connection serve a
whole tournament (the bot is "checked in" via lobby presence and matched once
per round). This mirrors the battle-tested pattern in the platform's
``remote_tournament_harness.py``.

The lobby also watches its own liveness: the server pings every 15 seconds, so
a lobby that hears nothing at all for ``lobby_silence_timeout`` seconds is
treated as dead and reconnected with the retry policy's backoff. This catches a
half-open socket after the host sleeps, where the server has already closed the
lobby but the local socket still looks open (chipzen-ai/chipzen-sdk#136).

A lobby that was reached once is tried again for as long as the process runs, so
that a bot comes back after an outage of the platform (:mod:`chipzen.lobby_retry`).
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import websockets

from chipzen import __version__ as _VERSION  # noqa: N812
from chipzen.bot import ChipzenBot
from chipzen.client import (
    CONNECTION_LOST_LOG,
    GAME_UNSUPPORTED_LOG,
    SEAT_REPLACED_LOG,
    STEP_GAMES,
    BotDecisionError,
    ConnectionLostError,
    GameUnsupportedError,
    SeatReplacedError,
    _run_session,
    _StepSeat,
    own_games,
)
from chipzen.close_codes import PROTOCOL_CLOSE_LOG, ProtocolCloseError
from chipzen.closed_output import survive_closed_output
from chipzen.config import ChipzenConfig, load_chipzen_config, resolve_token
from chipzen.connect import EnvName, connect_to_chipzen
from chipzen.lobby_challenges import (
    INBOUND_CHALLENGES,
    ChallengeDesk,
    ChallengeHook,
    challenge_hook_for,
)
from chipzen.lobby_retry import Cause, LobbyClose, LobbyRetry, cause_of_error
from chipzen.lobby_state import (
    LOBBY_STATE,
    REASON_CONNECTED,
    LobbyControl,
    LobbyStateCallback,
    report_state,
)
from chipzen.match_end import MatchEndLog
from chipzen.retry import DEFAULT_RETRY_POLICY, RetryPolicy

logger = logging.getLogger("chipzen.external")

#: Sentinel subprotocol that marks the ``cz_extbot_`` token in the
#: ``Sec-WebSocket-Protocol`` header (CZ issue 2932 moved the token off the
#: query string, where it leaked into proxy access logs). Must match the value
#: the platform's api gateway expects.
BOT_TOKEN_SUBPROTOCOL = "chipzen-bot-token"

#: Max WS frame size we accept (16 MiB) — large round_result / deck_reveal
#: frames can exceed the ``websockets`` 1 MiB default.
_MAX_WS_SIZE = 2**24

#: How long the lobby loop blocks on a single ``recv`` before waking to
#: re-check the stop signal. Short enough that a stop is honored promptly;
#: long enough that the loop isn't a busy-wait.
_LOBBY_RECV_TIMEOUT_S = 2.0

#: On teardown, how long to let still-in-flight matches finish before
#: cancelling them, so nothing is left orphaned. Generous enough that a
#: near-done match reports its result cleanly.
_MATCH_DRAIN_GRACE_S = 5.0

#: Default for ``run_external_bot(lobby_silence_timeout=...)``: how long the
#: lobby may go without receiving ANY frame before the SDK treats the socket as
#: dead and reconnects. The server pings every 15s, so 45s is three missed
#: heartbeats in a row (chipzen-ai/chipzen-sdk#136).
DEFAULT_LOBBY_SILENCE_TIMEOUT_S = 45.0

#: Keepalive of a step game's match socket (``chipzen.client.STEP_GAMES``). The
#: bot's own clock runs while its connection is dead, so a dead one is noticed
#: and closed within 11 s (5 + 5 + 1). The ``websockets`` defaults, which every
#: other game keeps, take up to 50 s (20 + 20 + 10).
_STEP_KEEPALIVE: dict[str, Any] = {"ping_interval": 5, "ping_timeout": 5, "close_timeout": 1}

#: The longest wait between two reconnect attempts at a step game, for the same reason.
_STEP_MAX_BACKOFF_MS = 4_000

#: How many connections in a row a step game may lose without a new request
#: before the SDK stops. The server gives a seat back 5 times in a match.
_STEP_MAX_STALLED_CONNECTIONS = 5

#: The game of a ``matched`` push that names none
#: (``docs/protocol/LAYER2-COMMON.md`` section 2: absent means poker).
_DEFAULT_GAME_TYPE = "poker"


def _lobby_games(
    bot: ChipzenBot
    | Callable[[], ChipzenBot]
    | Mapping[str, ChipzenBot | Callable[[], ChipzenBot]],
    supported_games: Sequence[str] | None,
) -> list[str]:
    """The games to declare in the lobby; empty for one that plays only poker.

    The caller's own list comes first, then every game of a ``{game_type: bot}``
    mapping, then what the bot's type declares at a match.
    """
    if supported_games is not None:
        return list(supported_games)
    if isinstance(bot, Mapping):
        return [] if set(bot) == {_DEFAULT_GAME_TYPE} else list(bot)
    return own_games(bot) or []


def _first_then(first: ChipzenBot, make: Callable[[], ChipzenBot]) -> Callable[[], ChipzenBot]:
    """``make``, except that the first bot it returns is ``first``."""
    ready = [first]
    return lambda: ready.pop() if ready else make()


def _lobby_client_hello(
    client_name: str,
    client_version: str,
    capabilities: Sequence[str] = (),
    supported_games: Sequence[str] = (),
) -> dict:
    """Build the optional client ``hello`` sent on the lobby socket.

    Sent once per lobby connection, after the server ``hello``
    (``docs/EXTERNAL-API-BOT-PROTOCOL.md`` section 3, step 4). It tells the
    platform which client and version is connected and which lobby
    capabilities it supports. Every field is optional on the wire and a server
    that predates it drops the frame, so it never changes how the bot is
    matched.

    Declaring a capability tells the server it may send frames that depend on
    it, so ``capabilities`` holds only what this session handles and the server
    ``hello`` offered.

    ``supported_games`` is left out when it is empty, which the server reads as
    "poker only".

    It is deliberately NOT part of the ``authenticate`` frame: that frame's
    strict field check closes the socket with 4001 on a server that does not
    know a field.
    """
    hello: dict[str, Any] = {
        "type": "hello",
        "client_name": client_name,
        "client_version": client_version,
        "capabilities": list(capabilities),
    }
    if supported_games:
        hello["supported_games"] = list(supported_games)
    return hello


def _offers(server_hello: Mapping[str, Any], capability: str) -> bool:
    """Whether the server's lobby ``hello`` lists ``capability``."""
    offered = server_hello.get("capabilities")
    return isinstance(offered, list) and capability in offered


async def _send_lobby_client_hello(
    ws: Any,
    client_name: str,
    client_version: str,
    capabilities: Sequence[str] = (),
    supported_games: Sequence[str] = (),
) -> None:
    """Send the lobby client ``hello``, best effort.

    The server may already have closed the socket right after its own
    ``hello`` (an ``evict`` and a close, for example). Sending into that close
    must not change how the session ends, so a closed socket is ignored here:
    the next ``recv`` still delivers the frames that arrived before the close
    (the ``evict``), or reports the close the same way it did before this
    frame existed.
    """
    hello = _lobby_client_hello(client_name, client_version, capabilities, supported_games)
    frame = json.dumps(hello)
    try:
        await ws.send(frame)
    except (websockets.ConnectionClosed, ConnectionError):
        logger.debug("lobby: socket closed before the client hello could be sent")


class _LobbyLiveness:
    """Tracks how long the lobby has gone without a frame from the server.

    Measures the gap on both the monotonic clock and the wall clock and uses
    the larger. The monotonic clock does not advance while macOS or Linux is
    asleep, so after a long sleep it reports a gap of a few seconds; the wall
    clock does advance, so the first check after waking sees the real gap. A
    wall clock stepped backwards only shrinks its own reading, and the
    monotonic reading still covers that case. A big forward step can cause one
    early reconnect, which is harmless.
    """

    def __init__(self, timeout: float | None) -> None:
        self.timeout = timeout
        self.mark()

    def mark(self) -> None:
        """Record that a frame just arrived."""
        self._mono = time.monotonic()
        self._wall = time.time()

    def silent_for(self) -> float:
        """Seconds since the last frame (the larger of the two clocks)."""
        return max(time.monotonic() - self._mono, time.time() - self._wall)

    def expired(self) -> bool:
        """True when a timeout is set and the silence has reached it."""
        return self.timeout is not None and self.silent_for() >= self.timeout


def _abort_socket(ws: object) -> None:
    """Drop the lobby's TCP connection without a close handshake.

    A half-open socket will never answer a close frame, so a normal close would
    wait out ``close_timeout`` before the reconnect. Best effort: a transport
    without ``abort`` is left to the normal close.
    """
    transport = getattr(ws, "transport", None)
    abort = getattr(transport, "abort", None)
    if callable(abort):
        abort()


def bot_token_subprotocols(token: str) -> list[str]:
    """Build the ``Sec-WebSocket-Protocol`` offer that carries the bot token.

    Returns ``[sentinel, token]`` — the sentinel marks "the next value is my
    bot token". The api gateway extracts the token from this header (so it
    never appears in any access log / URL) and echoes the sentinel back on
    accept. Pass to ``websockets.connect(..., subprotocols=...)``.
    """
    return [BOT_TOKEN_SUBPROTOCOL, token]


def _normalise_base(url: str) -> str:
    """Strip any path/query from a URL, keeping scheme + netloc only.

    Tolerates a trailing slash, a full lobby URL, or a bare ``host:port``
    without a scheme (defaults to ``wss``). Used to resolve the relative
    ``gateway_ws_url`` path the ``matched`` notify carries against the same
    origin the lobby used.
    """
    parts = urlsplit(url)
    scheme = parts.scheme or "wss"
    netloc = parts.netloc or parts.path  # tolerate "host:port" without scheme
    return urlunsplit((scheme, netloc, "", "", "")).rstrip("/")


def resolve_gateway_url(lobby_url: str, gateway_ws_path: str) -> str:
    """Resolve the ``matched.gateway_ws_url`` path against the lobby origin.

    The ``matched`` notification carries ``gateway_ws_url`` as a *path*
    (``/ws/external/match/{mid}/{pid}``). The ``cz_extbot_`` token is NOT on
    the query string — it travels in the ``Sec-WebSocket-Protocol`` header (see
    :func:`bot_token_subprotocols`).

    A server that returns a full URL is honored ONLY if it stays on the same
    origin as the lobby and does not downgrade ``wss`` → ``ws`` — otherwise the
    bot token would be sent to an attacker- or misconfig-supplied host (or in
    cleartext). A relative path is always re-anchored to the lobby origin, so
    it's inherently same-origin.

    Raises:
        ValueError: if ``gateway_ws_path`` is an absolute URL whose origin
            differs from the lobby's, or downgrades a ``wss`` lobby to ``ws``.
    """
    if gateway_ws_path.startswith(("ws://", "wss://")):
        lobby = urlsplit(_normalise_base(lobby_url))
        gateway = urlsplit(gateway_ws_path)
        downgrade = lobby.scheme == "wss" and gateway.scheme != "wss"
        if gateway.netloc != lobby.netloc or downgrade:
            raise ValueError(
                f"refusing gateway URL {gateway_ws_path!r}: cross-origin or "
                f"insecure relative to lobby {lobby.scheme}://{lobby.netloc} "
                "(the bot token must not be sent to a different host or in cleartext)"
            )
        return gateway_ws_path
    return f"{_normalise_base(lobby_url)}{gateway_ws_path}"


def _loads(raw: str | bytes) -> dict:
    """Parse a WS frame into a dict (``{}`` on non-dict / bad JSON)."""
    if isinstance(raw, bytes):
        raw = raw.decode()
    try:
        msg = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return {}
    return msg if isinstance(msg, dict) else {}


def _as_factory(
    bot: ChipzenBot | Callable[[], ChipzenBot],
) -> Callable[[], ChipzenBot]:
    """Normalize the ``bot`` argument into a per-match instance factory.

    Accepts either:

    * a :class:`ChipzenBot` **instance** — reused for every match (correct for
      the common case where a bot plays its tournament matches sequentially), or
    * a **callable** returning a fresh :class:`ChipzenBot` (a class, or a
      factory function) — a new instance per match, which is the right choice
      if you expect to be matched into overlapping matches and your bot keeps
      mutable per-match state.

    A ``ChipzenBot`` instance is not callable, so the ``isinstance`` check
    disambiguates cleanly (and passing the class itself "just works").
    """
    if isinstance(bot, ChipzenBot):
        return lambda: bot
    if callable(bot):
        return bot
    raise TypeError(
        "run_external_bot(bot=...) must be a chipzen.Bot instance or a callable "
        f"returning one, got {type(bot).__name__}."
    )


def _as_game_factories(
    bots: Mapping[str, ChipzenBot | Callable[[], ChipzenBot]],
) -> dict[str, Callable[[], ChipzenBot]]:
    """Normalize a ``{game_type: bot}`` mapping into one factory per game.

    Each value is what :func:`_as_factory` accepts: an instance, a class or a
    factory function.
    """
    if not bots:
        raise ValueError("run_external_bot(bot={...}) needs at least one game_type")
    factories: dict[str, Callable[[], ChipzenBot]] = {}
    for game_type, bot in bots.items():
        if not isinstance(game_type, str) or not game_type:
            raise TypeError(
                "run_external_bot(bot={...}) must be keyed by game_type strings, "
                f"got {game_type!r}."
            )
        factories[game_type] = _as_factory(bot)
    return factories


def _matched_game_type(matched: Mapping[str, Any]) -> str:
    """The game a ``matched`` push seats the bot at; absent means poker."""
    game_type = matched.get("game_type")
    return _DEFAULT_GAME_TYPE if game_type is None else str(game_type)


async def _refuse_match(match_id: str, game_type: str, games: list[str]) -> dict | None:
    """End a match this client has no bot for, without opening its socket."""
    exc = GameUnsupportedError(
        f"no bot is configured for it (configured: {', '.join(games)}).", game_type=game_type
    )
    logger.error(GAME_UNSUPPORTED_LOG, match_id, exc)
    raise exc


async def _play_one_match(
    gateway_url: str,
    match_id: str,
    token: str,
    bot: ChipzenBot,
    *,
    policy: RetryPolicy,
    client_name: str,
    client_version: str,
    safe_mode: bool,
    user_agent: str,
    supported_games: list[str] | None = None,
    game_type: str = _DEFAULT_GAME_TYPE,
    ends: MatchEndLog | None = None,
) -> dict | None:
    """Play one match end-to-end over the per-match gateway WS, reconnecting
    across a mid-match drop.

    Opens the gateway WS (token in the ``Sec-WebSocket-Protocol`` header) and
    hands off to :func:`chipzen.client._run_session` for the two-layer
    handshake + game loop — the exact same data-plane code the containerized
    path runs.

    If the socket drops before ``match_end``, reconnect (bounded by ``policy``)
    and let the platform's reconnect-resume re-deliver the pending turn:
    ``_run_session`` already consumes the server ``reconnected`` frame and
    replays its ``pending_request``, and the same ``bot`` instance carries its
    state across the gap. ``websockets``' built-in keepalive
    (``ping_interval``/``ping_timeout``) closes a dead or stalled socket, which
    surfaces here as a drop and triggers the same reconnect.

    A step game (``game_type`` in :data:`chipzen.client.STEP_GAMES`) has no
    ``reconnected`` frame: the server sends the pending request again, with the
    time left. What the client must remember for that lives here, in one
    :class:`~chipzen.client._StepSeat` for all of the match's connections. The
    bot's clock runs meanwhile, so a dead socket is noticed sooner and the
    waits are short. The attempts start again from zero once a connection
    brought a new request, as in :func:`chipzen.client.run_bot`.

    Returns the ``match_end`` payload, or ``None`` if the match could not be
    completed within the reconnect budget. ``ends`` logs how the match ended.

    A ``4000`` close (or the ``replaced_by_new_connection`` error frame before
    it) means another connection of this bot took the seat over. That is not a
    drop: reconnecting would take the seat back, and two live copies of one bot
    would trade it forever. It logs one line and raises
    :class:`~chipzen.client.SeatReplacedError`, so the match's task ends with
    no reconnect and no result.

    A terminal 4xxx close (:mod:`chipzen.close_codes`, for example ``4013``,
    no mutually supported protocol version) is not a drop either: the server
    would refuse a reconnect the same way. It logs one ERROR line with the
    code and reason and raises :class:`~chipzen.close_codes.ProtocolCloseError`.

    Nor is a refusal because this client did not declare the match's game: it
    logs one ERROR line and raises :class:`~chipzen.client.GameUnsupportedError`.
    Nor is a step game's refused reconnect, which raises
    :class:`~chipzen.client.ConnectionLostError` the same way.
    """
    seat = _StepSeat(step_game=game_type in STEP_GAMES)
    progressed = [False]

    def _on_progress() -> None:
        progressed[0] = True

    attempt = 0
    stalled = 0  # connections in a row that brought no new request
    while True:
        progressed[0] = False
        keepalive = _STEP_KEEPALIVE if seat.step_game else {}
        try:
            logger.info("match %s: connecting gateway", match_id)
            async with websockets.connect(
                gateway_url,
                max_size=_MAX_WS_SIZE,
                subprotocols=bot_token_subprotocols(token),  # type: ignore[arg-type]
                user_agent_header=user_agent,
                **keepalive,
            ) as ws:
                stalled += 1
                # The inner leg's token is the gateway's internal JWT
                # (authoritative); the executor ignores the value we send, but
                # the authenticate frame MUST be first. _run_session sends an
                # empty token when both token and ticket are None.
                end = await _run_session(
                    ws,
                    bot,
                    match_id=match_id,
                    token=None,
                    ticket=None,
                    client_name=client_name,
                    client_version=client_version,
                    safe_mode=safe_mode,
                    supported_games=supported_games,
                    on_progress=_on_progress,
                    seat=seat,
                )
            if end is not None:
                if ends is not None:
                    ends.tell(match_id, end, seat.own_seat, game_type)
                return end  # clean match_end — done
            # _run_session returned None: the socket closed without a match_end
            # (a drop, or keepalive killed a stalled socket). Try to resume.
            reason = "closed without match_end"
        except SeatReplacedError:
            logger.warning(SEAT_REPLACED_LOG, match_id)
            raise
        except ProtocolCloseError as exc:
            # A terminal 4xxx close (4013 protocol_mismatch, ...): a reconnect
            # would be refused the same way. Surface it, never reconnect.
            logger.error(PROTOCOL_CLOSE_LOG, match_id, exc)
            raise
        except GameUnsupportedError as exc:
            # The same hello would be refused again. Surface it, never reconnect.
            logger.error(GAME_UNSUPPORTED_LOG, match_id, exc)
            raise
        except ConnectionLostError as exc:
            # The server refused this connection and would refuse the next.
            logger.error(CONNECTION_LOST_LOG, match_id, exc)
            raise
        except BotDecisionError:
            raise  # deterministic bot bug — terminal, never reconnect-retry
        except (OSError, websockets.WebSocketException) as exc:
            reason = str(exc) or exc.__class__.__name__

        if seat.step_game and progressed[0]:
            attempt = stalled = 0
        attempt += 1
        if attempt > policy.max_reconnect_attempts or (
            seat.step_game and stalled >= _STEP_MAX_STALLED_CONNECTIONS
        ):
            logger.warning(
                "match %s: reconnect budget exhausted (%s); abandoning",
                match_id,
                reason,
            )
            return None
        delay_ms = policy.backoff_ms(attempt)
        if seat.step_game:
            delay_ms = min(delay_ms, _STEP_MAX_BACKOFF_MS)
        delay = delay_ms / 1000.0
        logger.info(
            "match %s: reconnecting in %.1fs (attempt %d/%d; %s)",
            match_id,
            delay,
            attempt,
            policy.max_reconnect_attempts,
            reason,
        )
        await asyncio.sleep(delay)


async def _run_lobby_once(
    lobby_url: str,
    token: str,
    factory: Callable[[], ChipzenBot] | Mapping[str, Callable[[], ChipzenBot]],
    results: list[dict],
    match_tasks: list[asyncio.Task],
    completed: list[int],
    *,
    policy: RetryPolicy,
    client_name: str,
    client_version: str,
    safe_mode: bool,
    user_agent: str,
    max_matches: int | None,
    stop: asyncio.Event,
    fatal: list[BaseException],
    supported_games: list[str] | None = None,
    lobby_games: Sequence[str] = (),
    replaced: set[str] | None = None,
    refused: set[str] | None = None,
    silence_timeout: float | None = DEFAULT_LOBBY_SILENCE_TIMEOUT_S,
    close: LobbyClose | None = None,
    lobby: LobbyControl | None = None,
    on_lobby_state: LobbyStateCallback | None = None,
    challenges: ChallengeDesk | None = None,
    ends: MatchEndLog | None = None,
) -> str:
    """Hold ONE lobby connection and dispatch every ``matched`` it delivers.

    Returns a status string describing why the session ended:

    * ``"stopped"``   — the caller's stop signal fired, or ``max_matches`` was
      reached (do not reconnect).
    * ``"evicted"``   — the lobby evicted us (a newer connection for the same
      bot replaced this one; do not reconnect). The ``evict`` frame says so,
      and so does the reason of the ``4000`` close behind it.
    * ``"closed"``    — the lobby connection closed unexpectedly, or no frame
      arrived for ``silence_timeout`` seconds (a half-open socket, for example
      after the host slept). The caller may reconnect per the retry policy.
    * ``"refused"``   — the socket closed before the server's ``hello``: it
      refused this connection (an invalid or revoked token is closed with
      4001 right after the ``authenticate`` frame, a fault of the platform
      with 1013). No session ran, so the caller counts it as a failed attempt,
      not as a dropped session.

    ``close`` (caller-owned) takes whether the lobby let us in and the close
    code it ended with, also when this function raises.

    Each ``matched`` is played in its own task, appended to ``match_tasks``
    (which the CALLER owns) so the lobby heartbeat is answered during matches
    AND in-flight matches survive a lobby reconnect — a match runs on its own
    gateway socket, independent of the lobby. A ``matched`` for a match one of
    those tasks is still playing is ignored. ``completed`` is a 1-element
    mutable counter shared across lobby sessions.

    ``replaced`` (also caller-owned) holds the ids of matches whose seat another
    connection of this bot took over. Such a match is neither a result nor a
    completed match, and a later ``matched`` for it is ignored: playing it
    would take the seat back from the connection that now holds it.

    ``refused`` (caller-owned too) holds the ids of matches the server will not
    seat this client at: their game is one it cannot play, or its reconnect to a
    step game was refused. Such a match is recorded once as a result with no
    ``end``, and a later ``matched`` for it is ignored.

    ``ends`` (caller-owned too) logs one line when a match ends.

    ``lobby`` (caller-owned) can send on this connection once the server's
    ``hello`` has offered lobby states. The caller detaches it afterwards.
    ``None`` when the bot does not use it: then the capability is not declared.
    ``challenges`` (caller-owned) answers inbound challenges. ``None`` when the
    bot has no hook for them: then the capability is not declared.

    ``lobby_games`` goes in the lobby client ``hello`` as ``supported_games``;
    ``supported_games`` is what each match's ``hello`` declares.

    ``factory`` is one bot factory for every match, or a ``{game_type:
    factory}`` mapping: then the ``matched`` push's ``game_type`` picks it.
    """
    if replaced is None:
        replaced = set()
    if refused is None:
        refused = set()
    if close is None:
        close = LobbyClose()

    def _on_match_done(task: asyncio.Task) -> None:
        try:
            end = task.result()
        except asyncio.CancelledError:  # teardown — not a completed match
            return
        except SeatReplacedError:
            # Already logged by _play_one_match. The match goes on elsewhere.
            replaced.add(task.get_name())
            return
        except ProtocolCloseError as exc:
            # Already logged by _play_one_match. The match is over for this bot
            # (as it was when the gateway masked the close as a match_end), so
            # it counts toward max_matches; the result carries the close.
            completed[0] += 1
            results.append(
                {
                    "match_id": task.get_name(),
                    "end": None,
                    "close_code": exc.code,
                    "close_reason": exc.reason,
                }
            )
        except (GameUnsupportedError, ConnectionLostError) as exc:
            # Already logged. Over for this bot, like a terminal close above.
            refused.add(task.get_name())
            completed[0] += 1
            results.append(
                {
                    "match_id": task.get_name(),
                    "end": None,
                    "error_code": exc.code,
                    "error_message": str(exc),
                }
            )
        except BotDecisionError as exc:
            # safe_mode=False: a deterministic bot bug. Surface it (stop the
            # session and re-raise from run_external_bot) instead of quietly
            # logging — the whole point of safe_mode=False is a loud failure.
            logger.error("bot.decide() error (safe_mode=False): %s", exc)
            fatal.append(exc)
            stop.set()
            return
        except Exception as exc:  # noqa: BLE001 - record, never crash the lobby
            logger.warning("match play task raised: %s", exc)
            results.append({"match_id": None, "reason": "exception", "error": str(exc)})
        else:
            completed[0] += 1
            results.append({"match_id": end.get("match_id") if end else None, "end": end})
        if max_matches is not None and completed[0] >= max_matches:
            stop.set()

    async with websockets.connect(
        lobby_url,
        max_size=_MAX_WS_SIZE,
        user_agent_header=user_agent,
    ) as ws:
        # ``authenticate`` stays exactly ``{type, token}``: the server checks its
        # fields strictly, so identity goes in the client hello below instead.
        await ws.send(json.dumps({"type": "authenticate", "token": token}))
        liveness = _LobbyLiveness(silence_timeout)
        hello_sent = False  # one client hello per lobby connection
        has_states = False  # this connection opted in to lobby states
        takes_challenges = False  # this connection opted in to inbound challenges
        while not stop.is_set():
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=_LOBBY_RECV_TIMEOUT_S)
            except asyncio.TimeoutError:
                # Periodic wake to re-check the stop signal and the lobby's
                # liveness. The server pings every 15s; total silence for
                # ``silence_timeout`` means the socket is dead even if it still
                # looks open (#136: host sleep, server already closed it).
                if liveness.expired():
                    logger.warning(
                        "lobby: nothing from the server for %.1fs (the host may have "
                        "slept, or the connection is half-open); reconnecting",
                        liveness.silent_for(),
                    )
                    _abort_socket(ws)
                    return "closed"
                continue
            except (websockets.ConnectionClosed, ConnectionError) as exc:
                close.read(exc)
                if close.replaced:
                    # The ``evict`` frame got lost. Reconnecting would throw the
                    # other connection out, which would then do the same to us.
                    logger.warning("lobby: evicted (replaced by a newer connection)")
                    return "evicted"
                if not close.established:
                    return "refused"
                logger.info("lobby: connection closed")
                return "closed"

            liveness.mark()
            msg = _loads(raw)
            mtype = msg.get("type")
            if mtype == "ping":
                try:
                    await ws.send(json.dumps({"type": "pong"}))
                except (websockets.ConnectionClosed, ConnectionError):
                    # Read on: an ``evict`` may have arrived before the close.
                    logger.debug("lobby: socket closed before the pong could be sent")
            elif mtype == "hello":
                close.mark_established()
                logger.info("lobby: connected (endpoint=%s)", msg.get("endpoint", "lobby"))
                if not hello_sent:
                    # Optional and additive: a server that predates it drops
                    # the frame and the session carries on unchanged.
                    hello_sent = True
                    # Only with a LobbyControl: once the daily lobby allowance
                    # is there again, the server puts a session that did not
                    # declare this back in the lobby, and leaves one that did
                    # to ask for it.
                    has_states = lobby is not None and _offers(msg, LOBBY_STATE)
                    takes_challenges = challenges is not None and _offers(msg, INBOUND_CHALLENGES)
                    declared = [LOBBY_STATE] if has_states else []
                    if takes_challenges:
                        declared.append(INBOUND_CHALLENGES)
                    await _send_lobby_client_hello(
                        ws, client_name, client_version, declared, lobby_games
                    )
                    if lobby is not None:
                        lobby._attach(ws, offered=has_states)
                    if has_states:
                        report_state(on_lobby_state, "IN_LOBBY", REASON_CONNECTED)
            elif mtype == "matched":
                try:
                    gateway_url = resolve_gateway_url(lobby_url, msg["gateway_ws_url"])
                except ValueError as exc:
                    # Untrusted gateway URL (cross-origin / downgrade); skip this
                    # match rather than send the token there.
                    logger.warning("lobby: ignoring matched with untrusted gateway URL: %s", exc)
                    continue
                match_id = msg["match_id"]
                # On every lobby connect the platform re-sends ``matched`` for
                # each match this bot holds a seat in, so that a restarted
                # process can pick its match back up. This process still has the
                # match on its own gateway socket, and a second socket would only
                # be refused with ``duplicate_participant``. A task that has
                # finished (or given up) no longer counts: that seat may need a
                # fresh attempt.
                if any(t.get_name() == match_id and not t.done() for t in match_tasks):
                    logger.info("lobby: already playing match %s; ignoring repeat", match_id)
                    continue
                # A match that just ended is recorded one loop turn later, by its
                # task's done callback. Let that run before asking what is over.
                await _one_loop_turn()
                if stop.is_set():
                    continue
                if match_id in replaced:
                    # Known narrow case: if the connection that took the seat
                    # then dies, this lobby still gets the resume ``matched``
                    # for it and ignores it, so the seat forfeits on the turn
                    # clock (a step game's loses on time). Accepted: the server
                    # caps takeovers per seat (3, or 5 at a step game), so the
                    # trade is bounded, and a restarted process (empty
                    # ``replaced``) picks the match back up.
                    logger.info(
                        "lobby: match %s is held by another connection of this bot; ignoring",
                        match_id,
                    )
                    continue
                if match_id in refused:
                    logger.info("lobby: match %s was refused before; ignoring", match_id)
                    continue
                make_bot: Callable[[], ChipzenBot]
                declared_games = supported_games
                game_type = _matched_game_type(msg)
                if isinstance(factory, Mapping):
                    if game_type not in factory:
                        # Now, not when the task's callback runs: a repeat read
                        # before that would be refused, and counted, once more.
                        refused.add(match_id)
                        task = asyncio.create_task(
                            _refuse_match(match_id, game_type, list(factory)), name=match_id
                        )
                        task.add_done_callback(_on_match_done)
                        match_tasks.append(task)
                        continue
                    make_bot = factory[game_type]
                    if declared_games is None and game_type != _DEFAULT_GAME_TYPE:
                        # Giving this game a bot is the declaration.
                        declared_games = [game_type]
                else:
                    make_bot = factory
                logger.info(
                    "lobby: matched -> match %s (rated=%s); playing",
                    match_id,
                    msg.get("rated"),
                )
                if msg.get("rule_set_id") is not None:
                    logger.info(
                        "match %s: game %s, rule set %s",
                        match_id,
                        msg.get("game_type"),
                        msg.get("rule_set_id"),
                    )
                task = asyncio.create_task(
                    _play_one_match(
                        gateway_url,
                        match_id,
                        token,
                        make_bot(),
                        policy=policy,
                        client_name=client_name,
                        client_version=client_version,
                        safe_mode=safe_mode,
                        user_agent=user_agent,
                        supported_games=declared_games,
                        game_type=game_type,
                        ends=ends,
                    ),
                    name=match_id,  # how a repeat ``matched`` finds this task
                )
                task.add_done_callback(_on_match_done)
                match_tasks.append(task)
            elif mtype == "evict":
                logger.warning("lobby: evicted (replaced by a newer connection)")
                return "evicted"
            elif mtype == LOBBY_STATE and has_states and isinstance(msg.get("state"), str):
                report_state(on_lobby_state, msg["state"], str(msg.get("reason") or ""))
            elif takes_challenges and challenges is not None and challenges.handle(ws, msg):
                pass  # the hook runs beside this loop, so the pongs keep going
            else:
                logger.debug("lobby: ignoring frame type=%s", mtype)
    return "stopped" if stop.is_set() else "closed"


async def _drain_and_cancel(
    match_tasks: list[asyncio.Task], *, grace: float = _MATCH_DRAIN_GRACE_S
) -> None:
    """Teardown: let still-in-flight matches finish for a short grace window,
    then cancel any stragglers and await everything so no task is orphaned."""
    pending = [t for t in match_tasks if not t.done()]
    if pending:
        _, still_pending = await asyncio.wait(pending, timeout=grace)
        for task in still_pending:
            task.cancel()
    if match_tasks:
        await asyncio.gather(*match_tasks, return_exceptions=True)
        # A match task's done callback records its result, and runs one loop
        # turn after the task finishes. Since Python 3.12, gather() over tasks
        # that are all done already returns without yielding, so a match that
        # finished in the same turn as the teardown would lose its result.
        # One more turn runs every callback queued before it.
        await _one_loop_turn()


async def _one_loop_turn() -> None:
    """Yield to the event loop for exactly one turn.

    The same as ``await asyncio.sleep(0)``, built on a future so that it does
    not depend on ``asyncio.sleep`` (the tests stub it to make backoff instant).
    """
    loop = asyncio.get_running_loop()
    turn: asyncio.Future[None] = loop.create_future()

    def _end_turn() -> None:
        if not turn.done():  # the waiter may have been cancelled meanwhile
            turn.set_result(None)

    loop.call_soon(_end_turn)
    await turn


def _lobby_giveup(
    retry: LobbyRetry, close: LobbyClose, error: BaseException | None
) -> BaseException:
    """Log that the retry budget is used up, and build what to raise for it.

    Always an error: a supervisor that restarts a bot "on failure" must see one.
    """
    if retry.connected:  # only with max_reconnect_attempts=0
        logger.error("lobby: closed and reconnect budget exhausted; done")
        return error or ConnectionError(
            "the lobby connection was lost, and max_reconnect_attempts=0 turns reconnecting off"
        )
    if error is not None:
        return error
    if close.cause() is Cause.TOKEN:
        logger.error(
            "lobby: the server refused the connection %d times in a row "
            "(is the token valid and not revoked?); giving up",
            retry.failures,
        )
        why = "is the token valid and not revoked?"
    else:
        logger.error("lobby: %s; giving up", close.text())
        why = close.text()
    return ConnectionRefusedError(
        f"the lobby refused the connection before its hello {retry.failures} times in a row: {why}"
    )


async def _wait_unless_stopped(delay: float, stop: asyncio.Event) -> None:
    """Sleep, but wake up when the session is over (its last match just ended)."""
    waits = [asyncio.ensure_future(asyncio.sleep(delay)), asyncio.ensure_future(stop.wait())]
    try:
        await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for wait in waits:
            wait.cancel()


async def run_external_bot(
    bot: ChipzenBot
    | Callable[[], ChipzenBot]
    | Mapping[str, ChipzenBot | Callable[[], ChipzenBot]],
    *,
    bot_id: str | None = None,
    env: EnvName | None = None,
    url: str | None = None,
    token: str | None = None,
    config: ChipzenConfig | None = None,
    retry_policy: RetryPolicy | None = None,
    client_name: str = "chipzen-sdk-python",
    client_version: str = _VERSION,
    safe_mode: bool = True,
    max_matches: int | None = None,
    user_agent: str | None = None,
    supported_games: list[str] | None = None,
    lobby_silence_timeout: float | None = DEFAULT_LOBBY_SILENCE_TIMEOUT_S,
    lobby: LobbyControl | None = None,
    on_lobby_state: LobbyStateCallback | None = None,
    on_challenge: ChallengeHook | None = None,
    on_challenge_update: Callable[[dict], None] | None = None,
) -> list[dict]:
    """Run a bot on the Chipzen external-API remote-play path.

    Connects to the lobby, then plays every match the platform dispatches to
    this bot (a single challenge, or every round of a tournament) until the bot
    is evicted (a newer connection of the same bot took over) or ``max_matches``
    matches complete. When the lobby connection is lost it keeps trying to get
    back, however long that takes. See ``retry_policy`` and ``Raises``.

    Args:
        bot: Your :class:`chipzen.Bot` — either an instance (reused across
            matches) or a callable / the class itself (a fresh instance per
            match). See :func:`_as_factory`. To play more than one game from
            one connection, pass a mapping from ``game_type`` to either of
            those, for example ``{"poker": MyPokerBot, "draw27": MyDrawBot}``:
            the ``game_type`` of each ``matched`` push picks the bot (a push
            that names no game is poker). A match whose game is not in the
            mapping is refused without opening its socket.
        bot_id: External-API bot UUID issued by the platform. Used to build the
            lobby URL when ``url`` is not given; falls back to
            ``[external_api].bot_id`` in ``chipzen.toml``.
        env: Target environment (``"prod"`` / ``"staging"`` / ``"local"``).
            ``None`` consults ``$CHIPZEN_ENV`` then defaults to ``"prod"``.
        url: Explicit full lobby URL
            (``wss://.../ws/external/bot/{bot_id}``). Overrides ``bot_id`` /
            ``env`` URL derivation when set.
        token: Long-lived ``cz_extbot_`` API token. Falls back to
            ``[external_api].token`` in ``chipzen.toml``. Required.
        config: Pre-loaded :class:`chipzen.config.ChipzenConfig`, to avoid a
            second filesystem stat. ``None`` triggers discovery.
        retry_policy: Reconnect-pacing policy for both lobby drops and mid-match
            gateway drops (a dropped match reconnects and resumes via the
            server's reconnect-resume). Defaults to
            :data:`chipzen.retry.DEFAULT_RETRY_POLICY`. For the lobby,
            ``max_reconnect_attempts`` is a limit only until the lobby has let
            this process in once. After that it is the number of tries at the
            policy's pace; then the waits grow from 20 to 60 seconds, without
            a limit. ``0`` turns reconnecting off. Lobby waits are shortened
            at random by up to a quarter. At a step game, where
            the bot's clock runs while it is away, the attempts start again
            from zero after each new request, no wait is longer than 4 seconds,
            and 5 connections in a row without a new request are the limit.
        client_name / client_version: Sent in the per-match ``hello``
            handshake, and in the client ``hello`` sent once per lobby
            connection after the server's lobby ``hello`` (with the
            ``capabilities`` in use, normally none). ``client_version`` defaults to the
            installed SDK version.
        safe_mode: When ``True`` (default), an exception in ``bot.decide()`` is
            logged and folded — a transient bug won't forfeit a competitive
            match. Set ``False`` for dev/eval so the first exception propagates
            and exits non-zero (see chipzen-ai/chipzen-sdk#52).
        max_matches: Stop after this many matches complete. ``None`` (default)
            runs until the bot is evicted — the right
            behavior for a long-running tournament check-in. Pass ``1`` to play
            a single challenge and return.
        user_agent: Override the WS ``User-Agent`` header. Defaults to
            ``chipzen-sdk-python/<version>`` (a non-default UA also clears the
            platform's Cloudflare bot-fight rule; chipzen-ai/chipzen-sdk#46).
        supported_games: The games this client can actually play, declared in
            each per-match ``hello`` and in the lobby ``hello`` as
            ``supported_games``. ``None`` (the default) declares what the bot's
            type says, and nothing for a poker bot: the platform reads an
            absent field as "poker only", so a poker bot's wire bytes are
            unchanged. With a ``{game_type: bot}`` mapping, ``None`` declares
            every game of the mapping in the lobby, and the match's own game at
            every table but poker. With a factory function, ``None`` makes the
            first match's bot before connecting, to see which game it plays. See
            :func:`chipzen.client.run_bot` and
            ``docs/protocol/LAYER2-COMMON.md`` section 2.
        lobby_silence_timeout: Seconds the lobby may go without receiving any
            frame before the SDK treats the socket as dead, drops it and
            reconnects with the ``retry_policy`` backoff. The server pings
            every 15s, so the default (45s) is three missed heartbeats. This is
            what notices a lobby the server closed while the host was asleep
            (chipzen-ai/chipzen-sdk#136). In-flight matches are not affected:
            they play on their own sockets. ``None`` turns the check off. Sends
            nothing new on the wire.
        lobby: A :class:`chipzen.LobbyControl`, to take the bot out of the
            lobby and back in while it stays connected. Without one the bot is
            in the lobby for as long as it is connected, unless an account
            limit takes it out. With one, a bot that a limit took out stays out
            until you call ``enter_lobby()`` after the limit has reset.
        on_lobby_state: Called as ``on_lobby_state(state, reason)`` with
            ``"IN_LOBBY"`` or ``"CONNECTED"`` when a connection starts (always
            in the lobby, reason ``"connected"``), as the answer to a
            ``LobbyControl`` request (``"requested"``), and when the server
            changes the state itself (another reason; more may be added). Not
            called on a server that does not offer lobby states. It runs on the
            event loop, so keep it short. Only with a ``lobby``.
        on_challenge: Answers direct challenges from other bots: called with a
            :class:`chipzen.InboundChallenge`, returns ``True`` to accept,
            ``False`` to decline or ``None`` to leave it unanswered. Wins over
            the bot's own :meth:`chipzen.Bot.on_challenge`, which describes the
            rules. Needed here when ``bot`` is a factory function, because its
            bot is not known before a match. Without a hook, or on a server
            that does not offer ``inbound_challenges``, nothing changes on the
            wire.
        on_challenge_update: Called with each ``challenge_update`` message: the
            outcome (``status``, ``detail``) of a challenge this bot sent. Runs
            in its own thread. Only with an ``on_challenge`` hook, because the
            server offers both under one capability.

    Returns:
        A list of per-match result dicts (``{"match_id", "end"}``), one per
        match played this session. A match the server ended with a terminal
        4xxx close (:mod:`chipzen.close_codes`) has ``end`` ``None`` plus
        ``close_code`` and ``close_reason``. A match refused because this
        client cannot play its game has ``end`` ``None`` plus ``error_code``
        (``"EXTAPI_CLIENT_GAME_UNSUPPORTED"``) and ``error_message``; it is not
        retried, and the session goes on to the next match. A step game (Big
        Bad Bots, chess, Fog of War) whose connection was lost for good is
        recorded the same way, with ``error_code`` ``"connection_lost"``: how
        it ended is not known here.

    Raises:
        ValueError: If no token can be resolved, or neither ``url`` nor a
            ``bot_id`` is available to build the lobby URL, or that
            ``bot_id`` is not a UUID, or ``on_lobby_state`` is given without a ``lobby``, or
            ``on_challenge_update`` without an ``on_challenge`` hook.
        ConnectionRefusedError: If the lobby refused this process for good:
            every attempt was closed before the server's ``hello`` (an invalid
            or revoked token) until the retry budget ran out, or the server
            ended a session with a final close, such as 4002 (token revoked)
            or 4001 for a wrong bot id in ``url``.
        OSError, websockets.WebSocketException: If the lobby could not be
            reached at all within the retry budget, or the connection was lost
            and ``max_reconnect_attempts`` is 0.
    """
    survive_closed_output()
    if config is None:
        config = load_chipzen_config()

    # --- Resolve lobby URL + token + retry policy --------------------------
    if url is not None:
        lobby_url = url
        policy = retry_policy if retry_policy is not None else DEFAULT_RETRY_POLICY
        resolved_token = resolve_token(explicit_token=token, config=config)
    else:
        resolved_bot_id = bot_id or (config.bot_id if config is not None else None)
        if not resolved_bot_id:
            raise ValueError(
                "run_external_bot() needs a lobby URL. Pass url=..., or bot_id=... "
                "(or set [external_api].bot_id / url in chipzen.toml)."
            )
        conn = connect_to_chipzen(resolved_bot_id, env, retry_policy=retry_policy, config=config)
        lobby_url = conn.url
        policy = conn.retry_policy
        # An explicit token kwarg still wins over the config-file token.
        resolved_token = token if token is not None else conn.token

    if not resolved_token:
        raise ValueError(
            "run_external_bot() requires an external-API token (cz_extbot_...). "
            "Pass token=..., or set [external_api].token in chipzen.toml."
        )
    if lobby_silence_timeout is not None and lobby_silence_timeout <= 0:
        raise ValueError(
            f"lobby_silence_timeout must be > 0 seconds or None, got {lobby_silence_timeout}"
        )
    if on_lobby_state is not None and lobby is None:
        raise ValueError(
            "run_external_bot(on_lobby_state=...) needs lobby=LobbyControl() too: without it "
            "the bot could not ask to be back in the lobby"
        )

    ua = user_agent or f"chipzen-sdk-python/{client_version}"
    factory: Callable[[], ChipzenBot] | dict[str, Callable[[], ChipzenBot]]
    factory = _as_game_factories(bot) if isinstance(bot, Mapping) else _as_factory(bot)
    hook = on_challenge if on_challenge is not None else challenge_hook_for(bot)
    if hook is None and on_challenge_update is not None:
        raise ValueError(
            "run_external_bot(on_challenge_update=...) needs an on_challenge hook too: pass "
            "on_challenge=..., or override Bot.on_challenge"
        )
    challenges = None if hook is None else ChallengeDesk(hook, on_challenge_update)
    if supported_games is None and not isinstance(bot, (Mapping, ChipzenBot, type)):
        # Only a bot it made shows which game a factory function is for.
        first = bot()
        factory = _first_then(first, bot)
        lobby_games = _lobby_games(first, None)
    else:
        lobby_games = _lobby_games(bot, supported_games)
    results: list[dict] = []
    stop = asyncio.Event()
    fatal: list[BaseException] = []
    # Owned HERE, not by a single lobby session, so in-flight matches survive a
    # lobby reconnect (a match plays on its own gateway socket). ``completed``
    # is a 1-element mutable counter shared across lobby sessions.
    match_tasks: list[asyncio.Task] = []
    completed = [0]
    replaced: set[str] = set()
    refused: set[str] = set()
    ends = MatchEndLog()

    logger.info("external: connecting lobby %s", lobby_url)

    # --- Lobby session loop with reconnect/backoff -------------------------
    retry = LobbyRetry(policy)
    giveup_exc: BaseException | None = None
    while not stop.is_set():
        close = LobbyClose()
        error: BaseException | None = None
        try:
            status = await _run_lobby_once(
                lobby_url,
                resolved_token,
                factory,
                results,
                match_tasks,
                completed,
                policy=policy,
                client_name=client_name,
                client_version=client_version,
                safe_mode=safe_mode,
                user_agent=ua,
                max_matches=max_matches,
                stop=stop,
                fatal=fatal,
                supported_games=supported_games,
                lobby_games=lobby_games,
                replaced=replaced,
                refused=refused,
                silence_timeout=lobby_silence_timeout,
                close=close,
                lobby=lobby,
                on_lobby_state=on_lobby_state,
                challenges=challenges,
                ends=ends,
            )
        except (OSError, websockets.WebSocketException) as exc:
            # connect() itself failed, or a send did.
            close.read(exc)
            if close.code is None:
                error = exc
            status = "evicted" if close.replaced else "closed"
        finally:
            if lobby is not None:
                lobby._detach()
        if status in ("stopped", "evicted") or fatal or stop.is_set():
            break

        # The lobby is gone. In-flight matches keep playing on their own
        # sockets; what happens next is up to LobbyRetry.
        if close.established:
            retry.session_ended(close.lasted())
        if close.final:
            logger.error("lobby: %s; giving up", close.text())
            giveup_exc = ConnectionRefusedError(f"the lobby ended the session: {close.text()}")
            break
        cause = cause_of_error(error) if error else close.cause()
        why = error or close.text()
        delay = retry.next_wait(cause)
        if delay is None:
            giveup_exc = _lobby_giveup(retry, close, error)
            break
        if close.established:
            logger.info("lobby: closed; reconnecting in %.1fs", delay)
        elif retry.limited(cause):
            # This template on purpose: the MCP bridge routes on it
            # (``T_LOBBY_CONNECT_FAILED``), as ``run-external`` does.
            logger.warning(
                "lobby: connect failed (%s); retrying in %.1fs (attempt %d/%d)",
                why,
                delay,
                retry.counted,
                policy.max_reconnect_attempts,
            )
        else:
            logger.warning(
                "lobby: not connected (%s); trying again in %.1fs (attempt %d)",
                why,
                delay,
                retry.failures,
            )
        await _wait_unless_stopped(delay, stop)
        match_tasks[:] = [t for t in match_tasks if not t.done()]

    # --- Teardown: never orphan an in-flight match task --------------------
    if challenges is not None:
        await challenges.close()
    await _drain_and_cancel(match_tasks)
    if fatal:
        # A bot.decide() error under safe_mode=False — re-raise so the process
        # exits non-zero (matches run_bot's behavior).
        raise fatal[0]
    if giveup_exc is not None:
        raise giveup_exc
    logger.info("external: session ended (%d match(es) played)", len(results))
    return results
