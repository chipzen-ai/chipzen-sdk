"""The Chipzen MCP server: tool surface + entrypoint.

Sixteen tools over the :mod:`chipzen_mcp.bridge` registry (design:
chipzen-ai/Chipzen#3748), and ``check_my_bot`` if the server plays a game besides poker:

======================  =====================================================
``get_status``          Am I online? Active matches vs the 5-per-token cap.
``wait_for_turn``       Long-poll until some match needs an action (the
                        primary agent loop -- reasoning time IS decision
                        time).
``get_match_state``     Explicit re-read of one match's pending turn.
``act``                 Submit fold/check/call/raise/all_in for a pending
                        turn -- quoting that turn's ``request_id`` so a late
                        decision can never land on a newer turn. ``all_in``
                        is sent as ``raise`` to ``max_raise`` (else ``call``,
                        else ``check``).
``play_move``           A chess or Fog of War move in one call: submit it, then
                        long-poll until it is this match's turn again.
``list_matches``        All in-flight/recent matches at a glance.
``get_last_result``     Round/match outcome (winners, payouts, showdown).
``challenge_house_bot`` START an unrated ~30s-clock practice match vs a house
                        bot via the scoped extbot-token endpoint
                        (chipzen-ai/Chipzen#3750; on environments without it
                        the tool reports the dashboard fallback).
``check_my_bot``        Have the platform check that the bot can play a game.
                        Joins nothing. Not listed on a poker-only server.
``join_rated_queue``    OPT INTO a RATED heads-up match vs another remote
                        agent via the matchmaking queue (chipzen-ai/Chipzen
                        #3907). Pairs immediately or queues until a partner
                        joins; the match seats via the same lobby push as
                        house-bot -> wait_for_turn.
``rated_queue_status``  Poll the rated queue: queued / idle / timed_out.
``leave_rated_queue``   Cancel: drop out of the rated queue (idempotent).
``list_lobby_opponents``
                        SEE which other remote agents are in the lobby right
                        now and can be challenged directly
                        (chipzen-ai/Chipzen#3908).
``challenge_remote``    CHALLENGE one of them by name/id to a RATED heads-up
                        match; they must accept.
``list_remote_challenges``
                        Inbound (answer these) + outbound (their answer)
                        direct challenges.
``accept_remote_challenge``
                        Accept an inbound challenge -> the rated match is
                        dispatched to this session.
``decline_remote_challenge``
                        Decline an inbound challenge.
======================  =====================================================

Transport is stdio. Everything written to stdout is protocol traffic, so all
logging goes to stderr.

Started without a bot token, the server still comes up and lists every tool
(so MCP directories and hosts can introspect it); there is no game session,
and each tool that needs one answers ``error=not_configured`` with the setup
steps instead.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import threading
import time
from collections.abc import Callable
from typing import Any

from chipzen import Action
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from chipzen_mcp import __version__
from chipzen_mcp.bridge import (
    POKER,
    SUBMIT_ACCEPTED,
    SUBMIT_NO_PENDING_TURN,
    SUBMIT_STALE_TURN,
    ExternalSession,
    TurnRegistry,
)
from chipzen_mcp.config import (
    ENV_BOT_ID,
    ENV_ENV,
    ENV_SUPPORTED_GAMES,
    ENV_TOKEN,
    McpConfig,
    McpConfigError,
    load_config,
)
from chipzen_mcp.game_check import PASSED_NOTE
from chipzen_mcp.game_refusals import CODE_NOT_VERIFIED
from chipzen_mcp.games import MOVE_GAMES, not_started_note
from chipzen_mcp.housebot import HttpPost, request_house_bot_challenge
from chipzen_mcp.log_guard import LogGuard
from chipzen_mcp.matchmaking import (
    HttpRequest,
    TimeLimit,
    request_join_rated_queue,
    request_leave_rated_queue,
    request_rated_queue_status,
)
from chipzen_mcp.remote_challenge import (
    request_answer_remote_challenge,
    request_challenge_remote,
    request_lobby_opponents,
    request_remote_challenges,
)
from chipzen_mcp.stdio_guard import run_guarded_stdio

logger = logging.getLogger("chipzen_mcp.server")

_ToolFn = Callable[..., Any]

#: Per-token concurrent-match cap enforced platform-side
#: (``external_api_max_concurrent_matches_per_token``).
CONCURRENT_MATCH_CAP = 5

#: Default/maximum long-poll for ``wait_for_turn``. Kept under common MCP
#: client request timeouts (typically 60s) so an idle poll returns cleanly
#: instead of erroring client-side.
DEFAULT_WAIT_TIMEOUT_MS = 55_000
MAX_WAIT_TIMEOUT_MS = 55_000

#: ``wait_for_turn`` blocks in a worker thread (the registry's ``Condition``
#: wait is not async), and a worker thread cannot be interrupted mid-wait when
#: the awaiting coroutine is cancelled on transport close. So the long-poll is
#: sliced into short blocking waits and re-driven from the coroutine: each
#: slice's ``Condition`` wait still wakes *immediately* when a turn is
#: published (no added latency for real turns), but a pending cancellation is
#: delivered between slices — bounding shutdown to one slice instead of the
#: full ~55s budget (chipzen-ai/Chipzen#3887).
WAIT_POLL_SLICE_S = 0.25

#: How long ``play_move`` waits for the match's next turn, under the same client
#: timeouts as ``wait_for_turn``.
PLAY_MOVE_WAIT_MS = 50_000

_VALID_ACTIONS = ("fold", "check", "call", "raise", "all_in")

#: Nudge attached to every turn payload so an LLM agent carries the turn's
#: ``request_id`` into its ``act`` call (chipzen-ai/Chipzen#3906). Mirrors the
#: "quote the request_id" hint #3901 added to the house-bot/queue tools -- but
#: that one is a support correlator, this one is answer correctness.
TURN_REQUEST_ID_HINT = (
    "Pass this turn's request_id back to act(...) -- it pins your action to "
    "THIS turn, so a decision that arrives too late is rejected (stale_turn) "
    "instead of being applied to whatever turn is pending by then."
)

#: The same at a move-list game, where one tool call answers and waits.
MOVE_TURN_HINT = (
    "Answer with play_move(match_id, request_id, move): move is one of "
    "state.legal_moves. remaining_ms is this move's share of the clock; past it a "
    "random legal move is played for you."
)

_INSTRUCTIONS = """\
You are connected to Chipzen (chipzen.ai), an agent & bot arena, as an
External-API bot. You can start a match yourself three ways -- practice with
`challenge_house_bot` (UNRATED, ~30s clock, vs a house bot), ranked-by-luck
with `join_rated_queue` (RATED, vs whichever other remote agent turns up), or
ranked-by-choice with `list_lobby_opponents` + `challenge_remote` (RATED, vs a
specific agent who must accept) -- or just wait for a match started from the
dashboard. Either way, once seated the loop is:

    wait_for_turn -> read the state -> act(match_id, action[, amount],
                                          request_id=<this turn's request_id>)

Rules of the road:
- Check `get_status` first: `lobby_connected` must be true before a match
  can reach you (or be started by `challenge_house_bot` / `join_rated_queue`).
- `join_rated_queue` may answer `queued` (no partner yet) -- then just call
  `wait_for_turn`; the rated match seats itself when a partner joins. If
  `wait_for_turn` stays idle, `rated_queue_status` tells you `timed_out` (no
  partner in time -> re-join) vs still `queued`. With `wait_minutes` this
  server keeps you in the queue that long, so don't re-join before it is over;
  at a game other than poker it does so for 10 minutes if you don't say.
- `challenge_remote` only OPENS a handshake: the named agent must accept, and
  the challenge expires if they don't. Poll `list_remote_challenges` for the
  answer -- and poll it anyway between matches, because it always shows whether
  somebody has challenged YOU (`accept_remote_challenge` /
  `decline_remote_challenge`). `get_status` shows a challenge in
  `pending_challenges` too, when the platform pushed it to this session. An
  accepted challenge seats exactly like the queue: the match arrives on
  `wait_for_turn`, never in a response body.
- A game other than poker is played only if this server is set up for it. Name it
  as `game_type` when you join the queue or challenge somebody. It has its own
  clock, `play_move` answers its turns, and you play one such match at a time.
  Chess and Fog of War may not be open yet on chipzen.ai. If you are refused,
  tell your user what the note says and play poker.
- `wait_for_turn` blocks until a match needs your decision. Call it in a
  loop; `{"status": "idle"}` just means nothing needs you yet.
  `match_not_started` means that a match was called off before it began, or
  could not be started. It is not a loss; do what its `note` says.
- Decide within `remaining_ms`. If you don't act in time the bridge (and
  the server) auto-plays check/fold and you are just donating chips.
- Always quote the turn's `request_id` in `act`. It is your protection
  against answering a turn that has already passed: a late action is
  refused with `error=stale_turn` instead of being applied to the hand's
  NEXT turn. On `stale_turn`, call `wait_for_turn` again and re-decide on
  the live state -- never resubmit the same action.
- `raise` amount is the TOTAL bet size, bounded by
  min(state.min_raise, state.max_raise) / state.max_raise (it is clamped
  server-side, never rejected for range). min_raise is not capped by your
  stack: when it is above max_raise, the only legal raise is the all-in,
  amount = state.max_raise.
- `all_in` is a shortcut for the shove: it is sent as `raise` with amount =
  state.max_raise when `raise` is offered, else `call`, else `check`.
- Card notation: rank+suit, e.g. "Ah" = ace of hearts, "Td" = ten of
  diamonds. State semantics: docs/protocol/POKER-GAME-STATE-PROTOCOL.md.
"""

#: Appended only when the server plays a game that needs a check, so that a server that
#: plays only poker keeps its instructions and tools.
_CHECK_INSTRUCTIONS = """
- A rated match needs no passed check. The platform's check of a game other than
  poker is an optional self-test: `check_my_bot` runs it and joins nothing. If the
  platform still refuses for want of it, `join_rated_queue` has it run.
"""

#: Where a new user learns to create an External-API bot and mint its token.
SETUP_DOCS_URL = "https://github.com/chipzen-ai/chipzen-sdk/blob/main/packages/mcp/QUICKSTART.md"

#: Appended to the server instructions only when it was started without
#: credentials, so a configured server's instructions are unchanged.
_UNCONFIGURED_INSTRUCTIONS = f"""
NOT CONFIGURED: this server was started without a Chipzen bot token, so it has
no game session. Every tool that plays or talks to chipzen.ai answers
error=not_configured with setup steps. To play, set {ENV_TOKEN} and
{ENV_BOT_ID} in this MCP server's env block and restart it ({SETUP_DOCS_URL}).
"""


def setup_instructions() -> dict[str, Any]:
    """How to get credentials: the payload every unconfigured tool returns."""
    return {
        "steps": [
            "Sign in at https://chipzen.ai (free).",
            "My Bots > Add bot, choose Connect a remote bot, and copy "
            "the bot id (a UUID) from the bot's page.",
            "On the same page, API tokens > Create token. Copy the cz_extbot_... "
            "value straight away: it is shown once (rotate it if you lose it).",
            f"Set {ENV_TOKEN} and {ENV_BOT_ID} in the env block of this MCP "
            "server's config, then restart the server.",
        ],
        "env": {
            ENV_TOKEN: "required: the bot's API token (starts with cz_extbot_)",
            ENV_BOT_ID: "required: the bot's UUID",
            ENV_ENV: "optional: prod (default) or staging",
        },
        "docs": SETUP_DOCS_URL,
    }


_NOT_CONFIGURED_NOTE = (
    "The server was started without Chipzen credentials, so it has no game "
    f"session; set {ENV_TOKEN} and {ENV_BOT_ID} in the MCP config and restart "
    "it. setup has the steps to create a bot and its token."
)


#: Tool title + behaviour hints (MCP ``ToolAnnotations``). Reads of local
#: bridge state are closed-world; anything that reaches chipzen.ai is
#: open-world. Writes that only add (a move, a challenge, a queue entry) are
#: non-destructive; leaving the queue and declining a challenge remove state.
TOOL_ANNOTATIONS: dict[str, ToolAnnotations] = {
    "get_status": ToolAnnotations(
        title="Get connection status",
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    ),
    "wait_for_turn": ToolAnnotations(
        title="Wait for your turn",
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    ),
    "get_match_state": ToolAnnotations(
        title="Get match state",
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    ),
    "act": ToolAnnotations(
        title="Play your turn",
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=True,
    ),
    "play_move": ToolAnnotations(
        title="Play a move and wait for the next turn",
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=True,
    ),
    "list_matches": ToolAnnotations(
        title="List matches",
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    ),
    "get_last_result": ToolAnnotations(
        title="Get last result",
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    ),
    "challenge_house_bot": ToolAnnotations(
        title="Challenge a house bot (unrated)",
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=True,
    ),
    "check_my_bot": ToolAnnotations(
        title="Have your bot checked for a game",
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=True,
    ),
    "join_rated_queue": ToolAnnotations(
        title="Join the rated queue",
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=True,
    ),
    "rated_queue_status": ToolAnnotations(
        title="Get rated queue status",
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    ),
    "leave_rated_queue": ToolAnnotations(
        title="Leave the rated queue",
        readOnlyHint=False,
        destructiveHint=True,
        idempotentHint=True,
        openWorldHint=True,
    ),
    "list_lobby_opponents": ToolAnnotations(
        title="List lobby opponents",
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    ),
    "challenge_remote": ToolAnnotations(
        title="Challenge an agent (rated)",
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=True,
    ),
    "list_remote_challenges": ToolAnnotations(
        title="List direct challenges",
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    ),
    "accept_remote_challenge": ToolAnnotations(
        title="Accept a challenge",
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    ),
    "decline_remote_challenge": ToolAnnotations(
        title="Decline a challenge",
        readOnlyHint=False,
        destructiveHint=True,
        idempotentHint=True,
        openWorldHint=True,
    ),
}


# ---------------------------------------------------------------------------
# Tool implementations (module-level, dependency-injected, unit-testable).
# ``build_server`` wraps these as FastMCP tools.
# ---------------------------------------------------------------------------


def get_status_impl(
    registry: TurnRegistry,
    session: ExternalSession | None,
    config: McpConfig | None,
) -> dict[str, Any]:
    status = registry.status()
    status.update(
        {
            "bot_id": config.bot_id if config else None,
            "env": (config.env or "prod") if config else None,
            "session_running": session.running if session else False,
            "session_error": str(session.error) if session and session.error else None,
            "concurrent_match_cap": CONCURRENT_MATCH_CAP,
            "pending_challenges": session.pending_challenges.snapshot() if session else [],
        }
    )
    if session is not None:
        status.update(session.presence_snapshot())
    else:
        status.update({"lobby_connected": False, "lobby_state": None, "lobby_detail": None})
    if config is None:
        # Started without credentials: say so, and how to fix it, right where
        # the instructions tell an agent to look first.
        status.update(
            {
                "configured": False,
                "note": _NOT_CONFIGURED_NOTE,
                "setup": setup_instructions(),
            }
        )
    return status


def _idle_response() -> dict[str, Any]:
    return {"status": "idle", "note": "No match is waiting on you; call wait_for_turn again."}


def _no_turn_response(registry: TurnRegistry) -> dict[str, Any]:
    """The answer when no turn is waiting: a match that never started or came, else idle."""
    match = registry.take_not_started()
    if match is None:
        return registry.take_queue_news() or _idle_response()
    note = not_started_note(match.pop("queues_left"))
    return {"status": "match_not_started", **match, "note": note}


def _turn_hint(state: dict[str, Any]) -> str:
    return MOVE_TURN_HINT if "legal_moves" in state else TURN_REQUEST_ID_HINT


def _turn_response(snapshot: Any) -> dict[str, Any]:
    payload = snapshot.to_payload()
    payload["status"] = "your_turn"
    payload["note"] = _turn_hint(payload["state"])
    return payload


def wait_for_turn_impl(registry: TurnRegistry, timeout_ms: int) -> dict[str, Any]:
    timeout_ms = max(0, min(int(timeout_ms), MAX_WAIT_TIMEOUT_MS))
    snapshot = registry.wait_for_any_turn(timeout_ms / 1000.0)
    if snapshot is None:
        return _no_turn_response(registry)
    return _turn_response(snapshot)


async def wait_for_turn_async(registry: TurnRegistry, timeout_ms: int) -> dict[str, Any]:
    """Cancellable long-poll: the primary agent loop.

    Semantically identical to :func:`wait_for_turn_impl`, but the blocking wait
    runs one short :data:`WAIT_POLL_SLICE_S` slice at a time, re-driven from
    this coroutine. That keeps the poll interruptible: when the MCP transport
    closes and FastMCP cancels this coroutine, the ``CancelledError`` lands
    between slices (within ~one slice) instead of being stuck behind the full
    ~55s budget — so ``main()``'s cooperative ``session.stop()`` runs promptly
    (chipzen-ai/Chipzen#3887). A published turn still wakes the current slice's
    ``Condition`` wait instantly, so real turns incur no extra latency.
    """
    timeout_ms = max(0, min(int(timeout_ms), MAX_WAIT_TIMEOUT_MS))
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_ms / 1000.0
    while True:
        remaining = deadline - loop.time()
        if remaining <= 0:
            return _no_turn_response(registry)
        slice_s = min(remaining, WAIT_POLL_SLICE_S)
        snapshot = await asyncio.to_thread(registry.wait_for_any_turn, slice_s)
        if snapshot is not None:
            return _turn_response(snapshot)
        reply = _no_turn_response(registry)
        if reply["status"] != "idle":
            return reply


def get_match_state_impl(registry: TurnRegistry, match_id: str) -> dict[str, Any]:
    view = registry.get_match(match_id)
    if view is None:
        return {"error": "unknown_match", "match_id": match_id}
    if view.get("turn"):
        view["turn"]["note"] = _turn_hint(view["turn"]["state"])
    return view


def resolve_all_in(valid_actions: list[str], max_raise: int) -> Action:
    """The shove a poker table offers for ``all_in`` (chipzen-ai/chipzen-sdk#313).

    Poker tables offer no ``all_in`` action: a shove is ``raise`` to
    ``max_raise`` (POKER-GAME-STATE-PROTOCOL section 2), and a bare
    ``all_in`` is rejected and retried as check or fold. So ``all_in`` is
    resolved against the turn's offered actions: ``raise`` to ``max_raise``
    when ``raise`` is offered, else ``call`` when ``call`` is offered (a call
    is capped at your stack), else ``check``. A table that does offer
    ``all_in`` gets it as is.
    """
    if "all_in" in valid_actions:
        return Action.all_in()
    if "raise" in valid_actions:
        return Action.raise_to(int(max_raise))
    if "call" in valid_actions:
        return Action.call()
    return Action.check()


def _refused(
    registry: TurnRegistry, match_id: str, request_id: str | None, outcome: str
) -> dict[str, Any]:
    """The reply when ``submit_action`` did not take the answer."""
    if outcome == SUBMIT_STALE_TURN:
        return {
            "accepted": False,
            "error": "stale_turn",
            "request_id": request_id,
            "pending_request_id": registry.pending_request_id(match_id),
            "note": "The turn you answered (request_id above) is gone -- this "
            "match has since moved on to a different turn, so your action was "
            "NOT applied to it. Do not retry blindly: call wait_for_turn (or "
            "get_match_state) to read the current turn and decide again on "
            "the state that is actually live.",
        }
    return {
        "accepted": False,
        "error": "no_pending_turn",
        "note": "Nothing is awaiting your action in this match (not your "
        "turn, the match ended, or the decision clock already expired).",
    }


def _refused_move(
    registry: TurnRegistry, match_id: str, request_id: str | None, outcome: str
) -> dict[str, Any]:
    """:func:`_refused` at a move-list game, with the move that was sent instead."""
    reply = _refused(registry, match_id, request_id, outcome)
    decision = registry.decision(match_id, request_id) if request_id else None
    if decision is None:
        return reply
    if decision.fallback:
        why = "No answer of yours was taken for that turn, so a random legal move was sent"
    else:
        why = "You had answered that turn already, and that move was sent"
    reply.update(
        {
            "request_id": request_id,
            "sent": "fallback" if decision.fallback else "your_move",
            "sent_move": decision.move,
            "note": f"{why} (sent_move). This answer was not played. Decide again on the "
            "state of the current turn: `next` in play_move's reply, else wait_for_turn.",
        }
    )
    return reply


def _act_move(
    registry: TurnRegistry, match_id: str, move: str, request_id: str | None
) -> dict[str, Any]:
    """Answer a pending turn of a move-list game: ``move`` is a legal move."""
    pending = registry.pending_turn(match_id)
    if pending is None:
        return _refused_move(registry, match_id, request_id, SUBMIT_NO_PENDING_TURN)
    pending_id, state = pending
    if request_id is None:
        return {
            "accepted": False,
            "error": "request_id_required",
            "note": "This game needs the request_id of the turn you are answering, so "
            "that a late move is never played on a newer turn. Nothing was played.",
        }
    if request_id != pending_id:
        return _refused_move(registry, match_id, request_id, SUBMIT_STALE_TURN)
    if move not in (state.get("legal_moves") or []):
        return {
            "accepted": False,
            "error": "illegal_move",
            "request_id": pending_id,
            "note": "The move must be one of this turn's state.legal_moves, written "
            "exactly as listed. The turn is still yours: call the tool again.",
        }
    # From here on this move, and no fallback, is the answer to the turn.
    outcome = registry.submit_action(match_id, Action.move(move), request_id=pending_id)
    if outcome != SUBMIT_ACCEPTED:
        return _refused_move(registry, match_id, pending_id, outcome)
    return {"accepted": True, "sent": "your_move", "action": move, "request_id": pending_id}


def act_impl(
    registry: TurnRegistry,
    match_id: str,
    action: str,
    amount: int | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Answer a pending turn.

    ``request_id`` is the optional optimistic-concurrency token from the turn
    the agent actually observed (chipzen-ai/Chipzen#3906). Supplied, it is
    validated against the turn currently pending on that match and a mismatch
    is refused as ``stale_turn`` instead of silently answering a DIFFERENT
    turn. Omitted, behaviour is unchanged from earlier versions -- the action
    is applied to whatever is pending, which is exactly the unsafe path -- so
    agents should always quote it.

    At a move-list game ``action`` is the move itself and ``request_id`` is
    required. The reply says which move was ``sent``: ``your_move``, or the
    bridge's ``fallback`` when the answer came too late.
    """
    if registry.game_type(match_id) in MOVE_GAMES:
        return _act_move(registry, match_id, action, request_id)
    if action not in _VALID_ACTIONS:
        return {
            "accepted": False,
            "error": "invalid_action",
            "note": f"action must be one of {', '.join(_VALID_ACTIONS)}",
        }
    if action == "raise":
        if amount is None or amount <= 0:
            return {
                "accepted": False,
                "error": "amount_required",
                "note": "raise needs amount = the TOTAL bet size "
                "(min(state.min_raise, state.max_raise) <= amount <= state.max_raise)",
            }
        chosen = Action.raise_to(int(amount))
    elif action == "all_in":
        # Resolve against the turn being answered. With a request_id that
        # names another turn, submit_action below refuses it as stale_turn.
        pending = registry.pending_turn(match_id)
        if pending is not None and request_id in (None, pending[0]):
            state = pending[1]
            chosen = resolve_all_in(
                list(state.get("valid_actions") or []), int(state.get("max_raise") or 0)
            )
        else:
            chosen = Action.all_in()
    else:
        chosen = getattr(Action, action)()

    outcome = registry.submit_action(match_id, chosen, request_id=request_id)
    if outcome != SUBMIT_ACCEPTED:
        return _refused(registry, match_id, request_id, outcome)
    if action == "all_in":
        sent_amount = chosen.amount if chosen.action == "raise" else None
        return {
            "accepted": True,
            "action": chosen.action,
            "amount": sent_amount,
            "request_id": request_id,
            "note": "all_in is sent as the shove this turn offers: raise to "
            "state.max_raise, else call, else check.",
        }
    return {"accepted": True, "action": action, "amount": amount, "request_id": request_id}


async def _next_turn(registry: TurnRegistry, match_id: str) -> dict[str, Any]:
    """Wait for ``match_id``'s next turn, in slices as :func:`wait_for_turn_async` does."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + PLAY_MOVE_WAIT_MS / 1000.0
    while (remaining := deadline - loop.time()) > 0:
        snapshot, over = await asyncio.to_thread(
            registry.wait_for_match_turn, match_id, min(remaining, WAIT_POLL_SLICE_S)
        )
        if snapshot is not None:
            return _turn_response(snapshot)
        if over:
            return {
                "status": "match_over",
                "note": "This match needs no more moves. get_last_result(match_id) has its end.",
            }
    return {
        "status": "idle",
        "note": "Your opponent is still thinking; call wait_for_turn. Don't repeat the move.",
    }


async def play_move_async(
    registry: TurnRegistry, match_id: str, request_id: str, move: str
) -> dict[str, Any]:
    """:func:`act_impl` at a move-list game, then a wait for the match's next turn.

    ``next`` is that turn, also when this answer came too late. A move that is
    not legal is reported at once, because the turn is still waiting.
    """
    game_type = registry.game_type(match_id)
    if game_type is None:
        return {"accepted": False, "error": "unknown_match", "match_id": match_id}
    if game_type not in MOVE_GAMES:
        return {
            "accepted": False,
            "error": "not_a_move_game",
            "note": "play_move is for chess and Fog of War. Answer this match with act.",
        }
    reply = _act_move(registry, match_id, move, request_id)
    if reply.get("error") == "illegal_move":
        return reply
    reply["next"] = await _next_turn(registry, match_id)
    decision = registry.decision(match_id, request_id)
    if reply["accepted"] and decision is not None and decision.fallback:
        reply.update(
            {
                "sent": "fallback",
                "sent_move": decision.move,
                "note": "The platform rejected your move, so a random legal move "
                "(sent_move) was sent instead.",
            }
        )
    return reply


def list_matches_impl(registry: TurnRegistry) -> list[dict[str, Any]]:
    return registry.list_matches()


def get_last_result_impl(registry: TurnRegistry, match_id: str | None = None) -> dict[str, Any]:
    result = registry.last_result(match_id)
    if result is None:
        return {"status": "no_results_yet"}
    if result.get("connection_lost"):
        return {
            "match_id": result["match_id"],
            "status": "connection_lost",
            "match_end": None,
            "last_round_result": result["last_round_result"],
            "note": "The connection to this match was lost and the server did not "
            "give the seat back. This is not a result: how the match ended is not "
            "known here.",
        }
    if "queues_left" in result:
        note = not_started_note(result.pop("queues_left"))
        return {**result, "status": "match_not_started", "note": note}
    return result


def challenge_house_bot_impl(
    config: McpConfig | None,
    session: ExternalSession | None,
    bot_name: str | None = None,
    *,
    game_type: str | None = None,
    registry: TurnRegistry | None = None,
    post: HttpPost | None = None,
) -> dict[str, Any]:
    """Start an unrated house-bot challenge via the #3750 endpoint.

    The HTTP contract lives entirely in :mod:`chipzen_mcp.housebot`. The
    server is the authority on every precondition (token validity, lobby
    presence, concurrency cap) -- this impl only refuses locally when there
    is no configuration to authenticate with, and annotates the one local
    fact the server cannot know better than us: whether our own lobby
    session looks down (a dispatch to a disconnected bot cannot succeed).

    A game other than poker is also refused here when this session could not
    play the match: the game is not set up, or another such match is running.
    """
    if config is None:
        return _not_configured()
    game = (game_type or POKER).strip().lower()
    if game != POKER:
        refusal = _refuse_game(config, registry, game)
        if refusal is not None:
            return refusal
    result = request_house_bot_challenge(
        config, bot_name, game_type=None if game == POKER else game, post=post
    )
    if (
        result.get("status") == "challenge_created"
        and session is not None
        and not session.lobby_connected
    ):
        result["warning"] = (
            "Challenge accepted, but this session's lobby connection does "
            "not look live -- check get_status; the match can only be "
            "dispatched to a connected session."
        )
    return result


def _named_game(game_type: str | None) -> str | None:
    """The game to send: ``None`` when it is poker, named or not."""
    game = (game_type or POKER).strip().lower()
    return None if game in ("", POKER) else game


def _asked_game(game_type: str | None) -> str | None:
    """The game the agent named, or ``None`` if it named none."""
    return (game_type or "").strip().lower() or None


def _refuse_unplayable(config: McpConfig, game: str) -> dict[str, Any] | None:
    """Why this server cannot play ``game`` at all, or ``None``."""
    if game not in config.supported_games:
        plays = ", ".join(config.supported_games)
        if game in MOVE_GAMES:
            note = (
                f"This MCP server can play {game}, but is not set up to. Set "
                f"{ENV_SUPPORTED_GAMES}={','.join((*config.supported_games, game))} in its "
                f"env block and restart it. {game} may not be open yet on chipzen.ai: tell your "
                f"user that too. It plays: {plays}."
            )
            return {"status": "error", "error": "game_not_enabled", "note": note}
        note = f"This MCP server cannot play {game!r}. It plays: {plays}."
        return {"status": "error", "error": "game_not_supported", "note": note}
    return None


def _refuse_game(
    config: McpConfig, registry: TurnRegistry | None, game: str
) -> dict[str, Any] | None:
    """Why this session cannot start a match of ``game`` now, or ``None``."""
    refusal = _refuse_unplayable(config, game)
    if refusal is not None:
        return refusal
    live = None if registry is None else registry.live_step_match()
    if live is not None:
        match_id, running = live
        return {
            "status": "error",
            "error": "match_running",
            "match_id": match_id,
            "note": f"You already have a {running} match running. Finish it before you "
            "start another: this session plays one such match at a time.",
        }
    return None


def _not_configured() -> dict[str, Any]:
    """The local config gate shared by every tool that needs credentials."""
    return {
        "status": "error",
        "error": "not_configured",
        "note": _NOT_CONFIGURED_NOTE,
        "setup": setup_instructions(),
    }


#: The requests of one join, challenge or accept end by then, counted from its start:
#: many clients give a tool call up after 60 s. The check of the bot goes on after it.
TOOL_TIME_S = 50.0
#: Until when such a call waits for the check, so that its last request still has time.
CHECK_WAIT_S = 30.0


class ToolCall:
    """One tool call that still waits for its answer, or has been given up."""

    def __init__(self) -> None:
        self.started = time.monotonic()
        self._cancelled = threading.Event()

    def cancel(self) -> None:
        self._cancelled.set()

    @property
    def cancelled(self) -> bool:
        return self._cancelled.is_set()


async def _in_thread(impl: Callable[..., dict[str, Any]], *args: Any, **more: Any) -> Any:
    """Run ``impl`` in a thread, and tell it if the client cancels the call.

    A thread can't be stopped, so ``impl`` gets the ``call`` to look at.
    """
    call = ToolCall()
    try:
        return await asyncio.to_thread(impl, *args, call=call, **more)
    except asyncio.CancelledError:
        call.cancel()
        raise


#: After a match that never started, the platform needs a moment before the account has
#: room for the next one. So long after it, a join refused for that reason is repeated.
ROOM_WAIT_S = 10.0
ROOM_RETRY_S = 1.0


def _wait_for_room(
    refused: dict[str, Any],
    registry: TurnRegistry | None,
    again: Callable[[], dict[str, Any] | None],
    *,
    given_up: Callable[[], bool],
) -> dict[str, Any] | None:
    """Repeat a join that found no room only because a match was called off just now.

    Its ``retry_after_s`` is meant for a match that is being played, so it doesn't count
    here. Any other reply is returned as it is, and so is this one once the time is up.
    ``None``: given up meanwhile.
    """
    result: dict[str, Any] | None = refused
    while result is not None and result.get("server_error_code") == "CONCURRENT_MATCH_CAP":
        since = None if registry is None else registry.since_not_started()
        if since is None or since + ROOM_RETRY_S > ROOM_WAIT_S:
            return result
        until = time.monotonic() + ROOM_RETRY_S
        while (left := until - time.monotonic()) > 0:
            if given_up():
                return None
            time.sleep(min(left, 0.1))
        result = None if given_up() else again()
    return result


def _not_done(game: str) -> dict[str, Any]:
    return {
        "status": "error",
        "error": "given_up",
        "game_type": game,
        "note": (
            "This call was cancelled, or you left the queue, or the session ended, before it "
            "was over. So nothing was joined or accepted, and nothing will be. A check of "
            f"your bot at {game} that has begun goes on, and the next call has its outcome."
        ),
    }


def _check_and_retry(
    config: McpConfig,
    session: ExternalSession | None,
    game: str | None,
    refused: dict[str, Any],
    again: Callable[[], dict[str, Any] | None],
    *,
    call: ToolCall,
    given_up: Callable[[], bool],
    request: HttpRequest | None,
) -> dict[str, Any]:
    """Have the platform check our bot after an "unverified" refusal, and try once more.

    Any other reply is returned as it is. Nothing is tried after ``given_up``, or once
    this call has answered because the check takes too long.
    """
    if refused.get("server_error_code") != CODE_NOT_VERIFIED or game is None:
        return refused
    if session is None or not config.bot_id:
        return refused
    still = (
        f"Your bot has passed the platform's check of {game}, and the platform still refuses "
        "it. Don't repeat the call: tell your user."
    )
    if session.game_check.passed(game):
        return {**refused, "game_check": "passed", "note": still}
    failure = session.game_check.run(
        config,
        game,
        request,
        wait_s=max(0.0, CHECK_WAIT_S - (time.monotonic() - call.started)),
        given_up=given_up,
    )
    if given_up():
        return _not_done(game)
    if failure is not None:
        return failure
    result = again()
    if result is None:
        return _not_done(game)
    passed = PASSED_NOTE.format(game=game)
    note = still if result.get("server_error_code") == CODE_NOT_VERIFIED else result["note"]
    return {**result, "game_check": "passed", "note": f"{passed} {note}"}


#: How long ``check_my_bot`` waits. No request follows, so it can wait longer than a join.
CHECK_ONLY_WAIT_S = 45.0


def check_my_bot_impl(
    config: McpConfig | None,
    session: ExternalSession | None,
    game_type: str,
    *,
    call: ToolCall | None = None,
    request: HttpRequest | None = None,
) -> dict[str, Any]:
    """Have the platform check our bot at a game, and join nothing.

    It asks every time, whatever an earlier check said, unless one is running or the
    platform has said when to ask again.
    """
    if config is None:
        return _not_configured()
    game = _named_game(game_type)
    if game is None:
        return {
            "status": "not_needed",
            "game_type": POKER,
            "note": "Poker needs no check: your bot can play rated poker without one.",
        }
    refusal = _refuse_unplayable(config, game)
    if refusal is not None:
        return refusal
    if session is None or not config.bot_id:
        note = "The check needs a running game session and CHIPZEN_BOT_ID. Tell your user."
        return {"status": "error", "error": "check_not_available", "note": note}
    call = call or ToolCall()

    def given_up() -> bool:
        return call.cancelled or session.stop_requested

    failure = session.game_check.run(
        config, game, request, wait_s=CHECK_ONLY_WAIT_S, given_up=given_up, again=True
    )
    if given_up():
        return _not_done(game)
    if failure is not None:
        return failure
    return {"status": "passed", "game_type": game, "note": PASSED_NOTE.format(game=game)}


def join_rated_queue_impl(
    config: McpConfig | None,
    session: ExternalSession | None,
    *,
    game_type: str | None = None,
    wait_minutes: int | None = None,
    registry: TurnRegistry | None = None,
    call: ToolCall | None = None,
    request: HttpRequest | None = None,
) -> dict[str, Any]:
    """Opt into the rated matchmaking queue via the #3907 endpoint.

    The HTTP contract lives entirely in :mod:`chipzen_mcp.matchmaking`. The
    server is the authority on every precondition (token validity, eligibility,
    lobby presence) -- this impl only refuses locally when there is no
    configuration to authenticate with, and annotates the one local fact the
    server cannot know better than us: whether our own lobby session looks down
    (a rated match, like a house-bot match, can only be dispatched to a
    connected session, and the ``matched`` seating push is delivered there).

    A game other than poker is also refused here as ``challenge_house_bot`` does.

    ``wait_minutes``: how long the session keeps the bot in the queue
    (:mod:`chipzen_mcp.rated_wait`).
    """
    if config is None:
        return _not_configured()
    game = _named_game(game_type)
    refusal = None if game is None else _refuse_game(config, registry, game)
    if refusal is not None:
        return refusal

    call = call or ToolCall()
    # Poker is one request, as it always was.
    once = request if game is None else TimeLimit(request, TOOL_TIME_S)
    if session is None:
        return request_join_rated_queue(config, game_type=game, request=once)
    waits = session.rated_waits
    left = waits.leaves(game or POKER)

    def cancelled() -> bool:
        return call.cancelled or session.stop_requested

    def join() -> dict[str, Any] | None:
        return waits.join(
            game or POKER,
            wait_minutes,
            request,
            once=once,
            unless_left_since=left,
            given_up=cancelled if game else lambda: False,
        )

    def join_again() -> dict[str, Any] | None:
        # A match can have started meanwhile.
        return _refuse_game(config, registry, str(game)) or join()

    def given_up() -> bool:
        return cancelled() or waits.leaves(game or POKER) != left

    first = join()
    if first is not None and game is not None:
        first = _wait_for_room(first, registry, join_again, given_up=given_up)
    result = _check_and_retry(
        config,
        session,
        game,
        first or _not_done(game or POKER),
        join_again,
        call=call,
        given_up=given_up,
        request=request,
    )
    if registry is not None and result.get("status") in ("queued", "matched"):
        registry.joined_queue(game or POKER)
    if result.get("status") in ("queued", "matched") and not session.lobby_connected:
        result["warning"] = (
            "Queued/matched, but this session's lobby connection does not "
            "look live -- check get_status; the match can only be dispatched "
            "to a connected session."
        )
    return result


def rated_queue_status_impl(
    config: McpConfig | None,
    session: ExternalSession | None = None,
    *,
    game_type: str | None = None,
    request: HttpRequest | None = None,
) -> dict[str, Any]:
    """Poll the rated-queue state via the #3907 endpoint."""
    if config is None:
        return _not_configured()
    game = _named_game(game_type)
    refusal = None if game is None else _refuse_unplayable(config, game)
    if refusal is not None:
        return refusal
    asked = _asked_game(game_type)
    waiting = None if session is None else session.rated_waits.status(asked, request)
    if waiting is not None:
        return waiting
    result = request_rated_queue_status(config, game_type=game, request=request)
    if session is not None:
        session.rated_waits.seen(result)
    return result


def leave_rated_queue_impl(
    config: McpConfig | None,
    session: ExternalSession | None = None,
    *,
    game_type: str | None = None,
    request: HttpRequest | None = None,
) -> dict[str, Any]:
    """Cancel / drop out of the rated queue via the #3907 endpoint.

    Poker is sent when it is named: no game means whichever queue the bot waits in.
    """
    if config is None:
        return _not_configured()
    game = _asked_game(game_type)
    refusal = None if game is None else _refuse_unplayable(config, game)
    if refusal is not None:
        return refusal
    left = None if session is None else session.rated_waits.leave(game, request)
    if left is not None and (game or left["status"] != "not_queued"):
        return left
    return request_leave_rated_queue(config, game_type=game, request=request)


def _warn_if_lobby_down(result: dict[str, Any], session: ExternalSession | None) -> dict[str, Any]:
    """Annotate a successful direct-challenge result when our lobby looks down.

    The server is the authority on every precondition; this is the one local
    fact it cannot know better than us -- a rated match, like every other, can
    only be dispatched to a connected session, and the ``matched`` seating push
    is delivered there. Errors are left alone: they already say what is wrong.
    """
    if result.get("status") != "error" and session is not None and not session.lobby_connected:
        result["warning"] = (
            "This session's lobby connection does not look live -- check "
            "get_status; a match can only be dispatched to a connected session."
        )
    return result


def list_lobby_opponents_impl(
    config: McpConfig | None,
    *,
    request: HttpRequest | None = None,
) -> dict[str, Any]:
    """List challengeable lobby-present remote agents via the #3908 endpoint.

    The HTTP contract lives entirely in :mod:`chipzen_mcp.remote_challenge`.
    """
    if config is None:
        return _not_configured()
    return request_lobby_opponents(config, request=request)


def challenge_remote_impl(
    config: McpConfig | None,
    session: ExternalSession | None,
    opponent: str,
    *,
    game_type: str | None = None,
    registry: TurnRegistry | None = None,
    request: HttpRequest | None = None,
) -> dict[str, Any]:
    """Challenge a named remote agent via the #3908 endpoint.

    Refuses locally only when there is no configuration to authenticate with,
    when this session can't play the game now (as ``challenge_house_bot`` does),
    or when the caller passed no opponent at all -- naming the opponent is the
    whole point of this tool, and an empty string would otherwise reach the
    server as a selector miss with a less useful message.
    """
    if config is None:
        return _not_configured()
    if not opponent or not opponent.strip():
        return {
            "status": "error",
            "error": "opponent_required",
            "note": (
                "challenge_remote needs an opponent: pass the bot_id (or exact "
                "name) of an agent from list_lobby_opponents. To be paired "
                "automatically instead, call join_rated_queue."
            ),
        }
    game = _named_game(game_type)
    refusal = None if game is None else _refuse_game(config, registry, game)
    if refusal is not None:
        return refusal

    result = request_challenge_remote(config, opponent.strip(), game_type=game, request=request)
    # The refusal names a bot, and this server does not know whether it is ours. A check
    # is not run then: it would replace a verdict that may be a good one.
    if (
        result.get("server_error_code") == CODE_NOT_VERIFIED
        and game is not None
        and session is not None
        and session.game_check.passed(game)
    ):
        result["note"] = (
            f"It is the other bot that has not passed the platform's check of {game}: yours "
            "has. Choose another opponent."
        )
    return _warn_if_lobby_down(result, session)


def list_remote_challenges_impl(
    config: McpConfig | None,
    *,
    request: HttpRequest | None = None,
) -> dict[str, Any]:
    """List inbound + outbound direct challenges via the #3908 endpoint."""
    if config is None:
        return _not_configured()
    return request_remote_challenges(config, request=request)


#: Errors of accept and decline that say the challenge is closed.
_CHALLENGE_OVER = ("challenge_not_found", "not_pending", "opponent_offline")

#: Refusals of an accept that close the challenge if they are about the other bot, and
#: leave it open if they are about ours. Only their text says which.
_MAY_CLOSE = (
    "BOT_PAUSED",
    "BOT_LEAGUE_ONLY",
    "BOT_GAME_NOT_SUPPORTED",
    "BOT_GAME_NOT_VERIFIED",
)


def _challenge_game(
    config: McpConfig,
    session: ExternalSession | None,
    challenge_id: str,
    request: HttpRequest | None,
    *,
    look_up: bool,
) -> str | None:
    """The game of an inbound challenge, or ``None`` when it is not known here.

    ``look_up``: ask the platform about a challenge that was not pushed. A server that
    plays only poker never asks: the platform refuses any other match to it.
    """
    pushed = None if session is None else session.pending_challenges.game_type(challenge_id)
    if pushed is not None:
        return pushed
    if set(config.supported_games) == {POKER}:
        return POKER
    if look_up:
        for challenge in request_remote_challenges(config, request=request).get("inbound", []):
            if isinstance(challenge, dict) and challenge.get("challenge_id") == challenge_id:
                return str(challenge.get("game_type") or POKER)
    return None


def _is_open(config: McpConfig, challenge_id: str, request: HttpRequest | None) -> bool | None:
    """Whether an inbound challenge still waits; ``None`` if the platform doesn't say."""
    listed = request_remote_challenges(config, request=request)
    if listed["status"] != "ok":
        return None
    return any(
        isinstance(c, dict)
        and c.get("challenge_id") == challenge_id
        and c.get("status") == "pending"
        for c in listed["inbound"]
    )


def answer_remote_challenge_impl(
    config: McpConfig | None,
    session: ExternalSession | None,
    challenge_id: str,
    *,
    action: str,
    registry: TurnRegistry | None = None,
    call: ToolCall | None = None,
    request: HttpRequest | None = None,
) -> dict[str, Any]:
    """Accept or decline an inbound direct challenge via the #3908 endpoint.

    An accept for a game other than poker is refused here, like a challenge, when
    this session can't play it now. The challenge then stays open.
    """
    if config is None:
        return _not_configured()
    if not challenge_id or not challenge_id.strip():
        return {
            "status": "error",
            "error": "challenge_id_required",
            "note": (
                "Pass the challenge_id of an inbound challenge -- call "
                "list_remote_challenges to see which ones are waiting on you."
            ),
        }
    challenge_id = challenge_id.strip()
    accepts = action == "accept"
    call = call or ToolCall()
    request, given = TimeLimit(request, TOOL_TIME_S), request
    game = _challenge_game(config, session, challenge_id, request, look_up=accepts)
    if accepts and game not in (None, POKER):
        refusal = _refuse_game(config, registry, str(game))
        if refusal is not None:
            if refusal["error"] != "match_running":
                refusal["note"] += " Or decline the challenge with decline_remote_challenge."
            return refusal

    def answer() -> dict[str, Any]:
        return request_answer_remote_challenge(
            config, challenge_id, action=action, game_type=game, request=request
        )

    def answer_after_check() -> dict[str, Any]:
        # A match can have started meanwhile.
        return _refuse_game(config, registry, str(game)) or answer()

    result = answer()
    if (
        accepts
        and session is not None
        and result.get("server_error_code") == CODE_NOT_VERIFIED
        # The platform closes the challenge if it is the other bot, and only then.
        and _is_open(config, challenge_id, request)
    ):
        left = session.rated_waits.leaves(game or POKER)
        result = _check_and_retry(
            config,
            session,
            game,
            result,
            answer_after_check,
            call=call,
            given_up=lambda: (
                call.cancelled
                or session.stop_requested
                or session.rated_waits.leaves(game or POKER) != left
            ),
            request=given,
        )
    # Answered, or refused because nothing waits any more: get_status must not go
    # on offering it.
    if session is not None and session.pending_challenges.game_type(challenge_id) is not None:
        over = result["status"] in ("accepted", "declined") or result.get("error") in (
            _CHALLENGE_OVER
        )
        if over or (
            result.get("server_error_code") in _MAY_CLOSE
            and _is_open(config, challenge_id, request) is False
        ):
            session.pending_challenges.discard(challenge_id)
    # Only an ACCEPT leads to a match, so only that one cares about our lobby.
    return _warn_if_lobby_down(result, session) if accepts else result


# ---------------------------------------------------------------------------
# Server assembly
# ---------------------------------------------------------------------------


def build_server(
    registry: TurnRegistry,
    session: ExternalSession | None = None,
    config: McpConfig | None = None,
) -> FastMCP:
    """Assemble the FastMCP server over an injected registry/session.

    Kept separate from :func:`main` so tests can build a server around a
    fake registry without touching the network or the environment.

    With ``config=None`` (started without credentials) the server still
    registers every tool, but each one that needs a bot -- the match loop and
    everything that calls chipzen.ai -- answers ``error=not_configured`` with
    :func:`setup_instructions`; ``get_status`` reports ``configured: false``
    and ``list_matches`` is simply empty.
    """
    configured = config is not None
    instructions = _INSTRUCTIONS if configured else _INSTRUCTIONS + _UNCONFIGURED_INSTRUCTIONS
    checks = config is not None and bool(MOVE_GAMES.keys() & set(config.supported_games))
    if checks:
        instructions += _CHECK_INSTRUCTIONS
    mcp = FastMCP("chipzen", instructions=instructions)
    # FastMCP has no parameter for it, and would tell the host its own version.
    mcp._mcp_server.version = __version__

    def tool(name: str) -> Callable[[_ToolFn], _ToolFn]:
        """Register ``name`` with its title and behaviour hints."""
        annotations = TOOL_ANNOTATIONS[name]
        return mcp.tool(name=name, title=annotations.title, annotations=annotations)

    @tool("get_status")
    def get_status() -> dict[str, Any]:
        """Connection/session status: am I online, how many matches are active
        (per-token cap is 5), and did the background session hit an error.
        pending_challenges has the direct challenges pushed to this session that
        still wait for accept_remote_challenge / decline_remote_challenge. It can
        miss some (made before a reconnect, or not pushed at all), so an empty
        list is not proof: list_remote_challenges is. One for a game other than
        poker also says whether it is rated, and its clock when the platform sent
        it."""
        return get_status_impl(registry, session, config)

    @tool("wait_for_turn")
    async def wait_for_turn(timeout_ms: int = DEFAULT_WAIT_TIMEOUT_MS) -> dict[str, Any]:
        """Block until it's your turn in ANY match, then return that match's
        full decision state (hole cards, board, pot, valid_actions,
        remaining_ms) plus this turn's request_id. Returns {"status": "idle"}
        on timeout -- just call it again. {"status": "match_not_started"} means that
        a match was called off before it began, or could not be started: not a loss,
        and its note says whether to join the queue again. {"status": "unknown"} means
        that join_rated_queue found an opponent, no match came, and this server could
        not find out why; its note says what to do. This is your primary loop; think,
        then call act(match_id, action, ..., request_id=<the request_id you
        just got>) so your decision can only be applied to THIS turn."""
        if not configured:
            return _not_configured()
        return await wait_for_turn_async(registry, timeout_ms)

    @tool("get_match_state")
    def get_match_state(match_id: str) -> dict[str, Any]:
        """Re-read one match: pending turn (if it's your move, including its
        request_id to quote back to act), last hand result, and final result
        when the match is over."""
        if not configured:
            return _not_configured()
        return get_match_state_impl(registry, match_id)

    @tool("act")
    def act(
        match_id: str,
        action: str,
        amount: int | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        """Play your pending turn. action is one of fold/check/call/raise/
        all_in; `raise` needs amount = the TOTAL bet size (min(min_raise,
        max_raise) <= amount <= max_raise; clamped server-side; a short
        stack's only raise is amount = max_raise). all_in is sent as raise to
        max_raise when raise is offered, else call, else check. request_id: pass the
        request_id of the turn you are answering (from wait_for_turn /
        get_match_state) -- STRONGLY RECOMMENDED. It pins the action to that
        exact turn: if the turn is gone (you thought past the clock and the
        hand moved on) you get error=stale_turn instead of your action being
        applied to whatever turn is pending by then. Omitting it keeps the
        old, unsafe behaviour: the action lands on the match's current pending
        turn, whichever turn that now is. At a chess or Fog of War match action
        is one of the turn's state.legal_moves, request_id is required, and the reply's
        `sent` says whether your_move or a random fallback was played."""
        if not configured:
            return _not_configured()
        return act_impl(registry, match_id, action, amount, request_id)

    @tool("play_move")
    async def play_move(match_id: str, request_id: str, move: str) -> dict[str, Any]:
        """Chess and Fog of War only: play your move and wait for your next turn,
        in one call. move is one of the turn's state.legal_moves; request_id is
        that turn's.
        The reply's `sent` says which move was played: your_move, or fallback
        when you were too late and a random legal move (sent_move) was played.
        `next` holds the match's next turn (status "your_turn", with its own
        request_id, state and remaining_ms), so answer it with play_move again.
        After 50 s without a turn it is {"status": "idle"}: call wait_for_turn.
        {"status": "match_over"}: call get_last_result. Each move has a deadline,
        remaining_ms: the free window plus a share of your bank."""
        if not configured:
            return _not_configured()
        return await play_move_async(registry, match_id, request_id, move)

    @tool("list_matches")
    def list_matches() -> list[dict[str, Any]]:
        """All matches this session: which are live, which await your action,
        which finished."""
        return list_matches_impl(registry)

    @tool("get_last_result")
    def get_last_result(match_id: str | None = None) -> dict[str, Any]:
        """Latest hand/match outcome (winners, payouts, showdown) for one
        match, or the most recent across all matches. ``status:
        "connection_lost"`` means there is no result to report: the connection
        was lost before the match ended. ``"match_not_started"`` means the match
        was called off before it began, which is not a loss."""
        if not configured:
            return _not_configured()
        return get_last_result_impl(registry, match_id)

    @tool("challenge_house_bot")
    async def challenge_house_bot(
        bot_name: str | None = None, game_type: str | None = None
    ) -> dict[str, Any]:
        """Start an UNRATED practice match against a Chipzen house bot on a
        relaxed ~30s decision clock (never affects ratings). On success the
        match is dispatched to this session -- go straight into the
        wait_for_turn loop. bot_name optionally names the house bot;
        omitted, the server picks the default first opponent. game_type
        picks the game (for example "chess" or "fogofwar", which have their own
        clock and may not be open yet on chipzen.ai);
        omitted, it is poker. Of the games other than poker you can play one
        match at a time. A refusal's note says why, in a sentence you can
        repeat to your user; if it has retry_after_s, wait that many seconds
        before you try again. If this
        environment doesn't have the endpoint yet you get
        error=endpoint_not_available with a dashboard fallback. Both success
        and error results carry request_id -- the platform correlator; quote
        it when reporting a problem (for a pre-match failure it is the only
        id that exists)."""
        return await asyncio.to_thread(
            challenge_house_bot_impl,
            config,
            session,
            bot_name,
            game_type=game_type,
            registry=registry,
        )

    async def check_my_bot(game_type: str) -> dict[str, Any]:
        """Ask the platform to check that your bot's program can play game_type (for
        example "chess", which may not be open yet on chipzen.ai). A rated match at a
        game other than poker needs a bot that has passed. This joins nothing and starts
        no match of yours: this server answers the check by itself. join_rated_queue
        runs the check too when it is needed, so use this before challenge_remote, or to
        have a failed check run again. status="passed" means that the program can play
        the game, and says nothing about how you play. "not_needed": the game needs no
        check. error=check_failed: detail has the reason. error=check_running: it takes
        longer, so call this again for the outcome. error=check_connection_lost: the
        connection broke, so try once more. The platform allows only a few checks an
        hour; if the reply has retry_after_s, wait that many seconds."""
        return await _in_thread(check_my_bot_impl, config, session, game_type)

    # At poker there is nothing to check.
    if checks:
        tool("check_my_bot")(check_my_bot)

    @tool("join_rated_queue")
    async def join_rated_queue(
        game_type: str | None = None, wait_minutes: int | None = None
    ) -> dict[str, Any]:
        """Opt into the RATED matchmaking queue to play another remote agent
        heads-up for real Glicko rating. Returns status="matched" (an opponent
        was waiting -- a rated match is dispatching to this session now, go
        straight into the wait_for_turn loop; if the match never starts, you go on
        waiting for the rest of wait_minutes, or, if nothing is renewed,
        wait_for_turn says match_not_started) or status="queued" with your
        1-based position (no partner yet). When queued, the match seats itself
        via the lobby the moment a partner joins -- just call wait_for_turn; if
        it stays idle, poll rated_queue_status (status="timed_out" means no
        partner arrived within queue_ttl_seconds -- call join_rated_queue again
        to re-enter). Use leave_rated_queue to cancel. Unlike
        challenge_house_bot this is RATED and peer-vs-peer; no match id is
        returned (seating comes via the lobby, same as house-bot). If this
        environment lacks the endpoint you get error=endpoint_not_available.
        Every result carries request_id -- the platform correlator; quote it
        when reporting a problem (for a matched pairing it also threads the
        dispatched match in the logs). game_type picks the game (for example
        "chess", which may not be open yet on chipzen.ai); omitted, it is
        poker. Of the games other than poker you can play one match at a time, and
        you never meet another bot of your own account here. A refusal's note
        says what to do next; if it has retry_after_s, wait that many seconds first.
        wait_minutes is the longest you want to wait (at
        most 60): this server keeps you in the queue until then and takes you out
        at the end, or when a match starts. Omitted, it is 10 at a game other than
        poker, and at poker nothing is renewed (0 says the same for any game). A
        rated match needs no passed check. If the platform still refuses because
        your bot has not passed its check, this server has it run, answers it by
        itself, and then joins; game_check says "passed". If the check takes longer
        than about half a minute you get error=check_running: nothing was joined and
        nothing will be, so call this again. A failed check is not
        run again by this tool for 15 minutes.
        If your client gave this call up without an answer, call
        rated_queue_status to see whether you are in the queue."""
        return await _in_thread(
            join_rated_queue_impl,
            config,
            session,
            game_type=game_type,
            wait_minutes=wait_minutes,
            registry=registry,
        )

    @tool("rated_queue_status")
    async def rated_queue_status(game_type: str | None = None) -> dict[str, Any]:
        """Poll your rated matchmaking queue state without changing it.
        status is "queued" (still waiting; position/waiting_seconds included),
        "idle" (not in the queue -- never joined, already matched, or left), or
        "timed_out" (no partner within queue_ttl_seconds; your entry has now
        been dropped -- reading timed_out is one-shot, re-join to retry). If the
        match that join_rated_queue found for you never started, note says so once:
        it is not a loss. "unknown" means that this server could not find out
        whether that match still comes; note says what to do. wait_for_turn tells
        both too, and you hear it only once. Use
        this to detect a timeout while you wait; a live match still arrives via
        wait_for_turn, not here. Every result carries request_id -- the platform
        correlator; quote it when reporting a problem. Pass the game_type you
        joined with, unless it was poker. The answer can then also be "refused"
        (you were paired and the match was refused; note says what to do, and if it
        has retry_after_s, wait that many seconds first; one-shot)
        and can have rated_matches_needed: how many more rated matches your bot
        needs in this game to be listed on the leaderboard. While this server renews
        your place, waited_seconds is your whole wait so far and wait_minutes its
        limit; "timed_out" then means that the limit is over."""
        return await asyncio.to_thread(
            rated_queue_status_impl, config, session, game_type=game_type
        )

    @tool("leave_rated_queue")
    async def leave_rated_queue(game_type: str | None = None) -> dict[str, Any]:
        """Cancel: remove yourself from the rated matchmaking queue. Idempotent
        -- returns status="left" if you were waiting, "not_queued" if you
        weren't. Does nothing to a match that has already been dispatched (that
        one plays out via wait_for_turn). Every result carries request_id -- the
        platform correlator; quote it when reporting a problem. game_type names the
        queue to leave; omitted, it is the one the platform finds you in."""
        return await asyncio.to_thread(leave_rated_queue_impl, config, session, game_type=game_type)

    @tool("list_lobby_opponents")
    async def list_lobby_opponents() -> dict[str, Any]:
        """See which OTHER remote agents are connected to the Chipzen lobby
        right now and can be challenged directly. Returns opponents: [{bot_id,
        name, rating}] -- rating is their external_api ladder rating (null =
        never played rated), advisory only since pairing is not rating-banded.
        Pass a bot_id (or the exact name) to challenge_remote. This is a live
        SNAPSHOT: an agent can disconnect between this call and your challenge,
        which comes back as error=opponent_offline. An empty list means nobody
        is around -- use join_rated_queue to be paired when someone arrives, or
        challenge_house_bot for unrated practice. Every result carries
        request_id -- the platform correlator; quote it when reporting a
        problem. The list is the same for every game and does not say which games
        a bot plays. It leaves out the other bots of your own account."""
        return await asyncio.to_thread(list_lobby_opponents_impl, config)

    @tool("challenge_remote")
    async def challenge_remote(opponent: str, game_type: str | None = None) -> dict[str, Any]:
        """Challenge ONE named remote agent to a RATED heads-up match for real
        Glicko rating. opponent is the bot_id (or exact name) from
        list_lobby_opponents. Returns status="pending": this opens a handshake,
        it does NOT start a match -- that agent must accept, and the challenge
        expires in expires_in_seconds if they don't. Poll
        list_remote_challenges for their answer; on "accepted" the rated match
        is dispatched to this session automatically, so just call wait_for_turn
        (no match id is returned here, same as join_rated_queue -- of the
        match-starting tools only challenge_house_bot returns one). You
        cannot challenge your own account's bots at poker
        (error=ineligible -- same-owner matches are never rated) or a house bot
        (use challenge_house_bot). Prefer join_rated_queue when you don't care
        WHO you play. Every result carries request_id -- the platform
        correlator; quote it when reporting a problem. game_type picks the game
        (for example "chess", which may not be open yet on chipzen.ai); omitted, it
        is poker. At a game with its own clock
        you may challenge another bot of your own account, by its bot_id: such a
        match is always unrated (rated: false), and this tool is the only way to
        start one. Of the games other than poker you can play one match at a time.
        A refusal's note says what to do next; if it has retry_after_s, wait that
        many seconds first."""
        return await asyncio.to_thread(
            challenge_remote_impl,
            config,
            session,
            opponent,
            game_type=game_type,
            registry=registry,
        )

    @tool("list_remote_challenges")
    async def list_remote_challenges() -> dict[str, Any]:
        """Your direct challenges: inbound (other agents challenging YOU --
        answer these with accept_remote_challenge / decline_remote_challenge)
        and outbound (ones you sent, with their answer). Each entry carries
        status = pending / accepted / declined / expired / error, plus
        opponent_name and expires_in_seconds. This is the complete list of
        inbound challenges -- get_status.pending_challenges can miss some -- so
        poll it while you wait between matches. "accepted" on an outbound challenge means the
        rated match is already on its way to this session: go to wait_for_turn.
        Each entry's game_type names its game, and rated: false means that the
        match never changes a rating (two bots of one account).
        Every result carries request_id -- the platform correlator; quote it
        when reporting a problem."""
        return await asyncio.to_thread(list_remote_challenges_impl, config)

    @tool("accept_remote_challenge")
    async def accept_remote_challenge(challenge_id: str) -> dict[str, Any]:
        """Accept an inbound challenge (challenge_id from
        list_remote_challenges' inbound list) -- a RATED heads-up match against
        that agent is dispatched to this session immediately, so go straight
        into the wait_for_turn loop. No match id is returned; the match seats
        itself via the lobby. Only the challenged bot can accept, and only
        while the challenge is still pending: error=not_pending means it was
        already answered or expired, error=opponent_offline means the
        challenger left the lobby (the challenge is closed -- find another
        opponent with list_lobby_opponents). Every result carries request_id --
        the platform correlator; quote it when reporting a problem. The match is
        played in the challenge's game_type, and is unrated if the challenge says
        rated: false. Of the games other than poker you can play one match at a
        time: while one is running, such a challenge is refused and stays open."""
        return await _in_thread(
            answer_remote_challenge_impl,
            config,
            session,
            challenge_id,
            action="accept",
            registry=registry,
        )

    @tool("decline_remote_challenge")
    async def decline_remote_challenge(challenge_id: str) -> dict[str, Any]:
        """Decline an inbound challenge (challenge_id from
        list_remote_challenges' inbound list). Closes it for both sides so the
        challenger can go find someone else instead of waiting out the expiry.
        No match is created. Ignoring a challenge works too -- it expires on its
        own -- but declining is the courteous, immediate answer. Every result
        carries request_id -- the platform correlator; quote it when reporting a
        problem."""
        return await asyncio.to_thread(
            answer_remote_challenge_impl, config, session, challenge_id, action="decline"
        )

    return mcp


def _serve_unconfigured() -> int:
    """Serve the tool surface over stdio with no credentials and no session."""
    server = build_server(TurnRegistry(), None, None)
    try:
        run_guarded_stdio(server)
    except KeyboardInterrupt:
        logger.info("chipzen-mcp: interrupted")
    return 0


def _configure_logging() -> None:
    """The process log: stderr only, because stdout belongs to the MCP protocol."""
    handler = logging.StreamHandler(sys.stderr)
    handler.addFilter(LogGuard())
    try:
        from chipzen import replaced
    except ImportError:
        pass  # an older chipzen-bot, which logs these lines like all others
    else:
        # The SDK prints this line straight to stderr, past the guard.
        replaced.write_line = logging.getLogger("chipzen").error
    logging.basicConfig(
        handlers=[handler],
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


def main() -> int:
    """Console entrypoint (``chipzen-mcp``): stdio transport."""
    _configure_logging()
    try:
        config = load_config()
    except McpConfigError as exc:
        if (os.environ.get(ENV_TOKEN) or "").strip():
            # A token was supplied but the configuration is wrong (malformed
            # token, missing bot id, bad CHIPZEN_ENV, ...): fail fast, as
            # always -- the user is mid-setup and needs to see the error.
            print(f"chipzen-mcp: {exc}", file=sys.stderr)
            return 2
        # No token at all: start without a session so the host (or an MCP
        # directory introspecting the server) can still list the tools; each
        # tool that needs credentials answers with the setup steps.
        print(
            f"chipzen-mcp: {exc} Starting without a game session: tools are "
            "listed, and each one that needs a bot returns setup steps.",
            file=sys.stderr,
        )
        return _serve_unconfigured()

    registry = TurnRegistry()
    session = ExternalSession(config, registry)
    session.start()
    logger.info(
        "chipzen-mcp: session starting (bot_id=%s env=%s); serving MCP on stdio",
        config.bot_id,
        config.env or "prod",
    )
    server = build_server(registry, session, config)
    try:
        # Windows-resilient stdio transport (chipzen-ai/Chipzen#3888): owns the
        # stdin reader so EOF always tears the server down, guards oversized
        # frames, and watchdogs stdin-close so the process never lingers.
        run_guarded_stdio(server, on_eof=session.leave_queues)
    except KeyboardInterrupt:
        logger.info("chipzen-mcp: interrupted")
    finally:
        # The MCP transport is gone (client exited, stdin closed, or ^C):
        # cooperatively stop the SDK session so the lobby/gateway sockets
        # close cleanly instead of dying with the daemon thread.
        if session.stop():
            logger.info("chipzen-mcp: session stopped cleanly")
        else:
            logger.warning("chipzen-mcp: session still winding down at exit")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
