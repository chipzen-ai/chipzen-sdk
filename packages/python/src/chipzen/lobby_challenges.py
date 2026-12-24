"""Answering direct challenges on the lobby socket: the ``on_challenge`` hook.

Another remote bot can challenge yours by name. A lobby session that opted in to
the ``inbound_challenges`` capability is sent a ``challenge_received`` frame and
may answer it on the same socket (``docs/EXTERNAL-API-BOT-PROTOCOL.md`` sections
3 and 7.6). :func:`chipzen.run_external_bot` opts in only when the bot has an
``on_challenge`` hook AND the server's lobby ``hello`` offers the capability.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

import websockets

from chipzen.bot import ChipzenBot

logger = logging.getLogger("chipzen.external")

#: The lobby capability that lets the server push challenges to this client.
INBOUND_CHALLENGES = "inbound_challenges"

#: The longest a hook may take, in seconds. A challenge that expires sooner gets
#: less: its answer must reach the server ``_ANSWER_MARGIN_S`` before the end.
_HOOK_TIMEOUT_S = 10.0
_ANSWER_MARGIN_S = 2.0

#: The game of a challenge that names none, as for a ``matched`` push.
_DEFAULT_GAME_TYPE = "poker"


@dataclass(frozen=True)
class InboundChallenge:
    """A direct challenge another remote bot sent to yours.

    Attributes:
        challenge_id: The platform's id for the challenge.
        source: ``"direct"``. Other values may be added later.
        challenger_bot_id: The challenger's bot id.
        challenger_name: The challenger's name.
        challenger_rating: The challenger's rating for this game, or ``None``
            until it has played a rated match.
        game_type: The game the match will be played under.
        rated: Whether the match will be rated. ``False`` for a challenge from
            another bot of your own account.
        decision_timeout_ms: The time per decision in the match. ``None`` for a
            game played on a rule set with its own clock (chess, for example):
            the fields from ``rule_set_id`` on describe that clock.
        expires_in_seconds: Seconds left to answer when the challenge arrived.
        auto_accepted: The platform already accepted it for the bot's owner.
            Always ``False`` in the hook, which such a challenge never reaches.
        rule_set_id: The rule set of the match, for a game with its own clock.
            ``None`` for every other game, and so are the three below.
        window_ms: The free time for each move, in ms. ``None`` when the rule set
            has no such limit, as for the two below.
        bank_ms: Each player's reserve time for the whole match, in ms.
        ply_cap: The most moves, both players counted, before the match is ended.
    """

    challenge_id: str
    source: str
    challenger_bot_id: str
    challenger_name: str
    challenger_rating: float | None
    game_type: str
    rated: bool
    decision_timeout_ms: int | None
    expires_in_seconds: float
    auto_accepted: bool
    rule_set_id: str | None = None
    window_ms: int | None = None
    bank_ms: int | None = None
    ply_cap: int | None = None

    @classmethod
    def from_frame(cls, frame: Mapping[str, Any]) -> InboundChallenge:
        """Parse a ``challenge_received`` frame.

        Raises:
            KeyError, TypeError, ValueError: If a field is missing or unusable.
        """
        challenge_id = frame["challenge_id"]
        if not isinstance(challenge_id, str) or not challenge_id:
            raise ValueError(f"challenge_id must be a non-empty string, got {challenge_id!r}")
        rating = frame.get("challenger_rating")
        rule_set_id = frame.get("rule_set_id")
        if rule_set_id is not None and (not isinstance(rule_set_id, str) or not rule_set_id):
            raise ValueError(f"rule_set_id must be a non-empty string, got {rule_set_id!r}")

        def limit(key: str) -> int | None:
            value = frame.get(key)
            return None if value is None else int(value)

        return cls(
            challenge_id=challenge_id,
            source=str(frame["source"]),
            challenger_bot_id=str(frame["challenger_bot_id"]),
            challenger_name=str(frame["challenger_name"]),
            challenger_rating=None if rating is None else float(rating),
            game_type=str(frame.get("game_type") or _DEFAULT_GAME_TYPE),
            rated=bool(frame["rated"]),
            # Only a rule set, which brings its own clock, may stand in for it.
            decision_timeout_ms=(
                int(frame["decision_timeout_ms"])
                if rule_set_id is None
                else limit("decision_timeout_ms")
            ),
            expires_in_seconds=float(frame["expires_in_seconds"]),
            auto_accepted=bool(frame.get("auto_accepted", False)),
            rule_set_id=rule_set_id,
            window_ms=limit("window_ms"),
            bank_ms=limit("bank_ms"),
            ply_cap=limit("ply_cap"),
        )


ChallengeHook = Callable[[InboundChallenge], "bool | None"]


def own_challenge_hook(bot: object) -> ChallengeHook | None:
    """The bot's own ``on_challenge``, or ``None`` when it does not override it.

    ``bot`` is anything ``run_external_bot`` takes for one game. For a class, one
    extra instance is built to hold the hook. What a factory function builds is
    not known without calling it, so it has none.
    """
    if isinstance(bot, type) and issubclass(bot, ChipzenBot):
        return None if bot.on_challenge is ChipzenBot.on_challenge else bot().on_challenge
    if isinstance(bot, ChipzenBot):
        hook = bot.on_challenge
        default = getattr(hook, "__func__", None) is ChipzenBot.on_challenge
        return None if default else hook
    return None


def challenge_hook_for(bot: object) -> ChallengeHook | None:
    """The hook for ``run_external_bot``'s ``bot`` argument, a mapping included.

    With a ``{game_type: bot}`` mapping, the challenge's game picks the bot. A
    challenge for a game whose bot has no hook is left unanswered.
    """
    if not isinstance(bot, Mapping):
        return own_challenge_hook(bot)
    hooks = {game: hook for game, b in bot.items() if (hook := own_challenge_hook(b))}
    if not hooks:
        return None

    def by_game(challenge: InboundChallenge) -> bool | None:
        hook = hooks.get(challenge.game_type)
        return None if hook is None else hook(challenge)

    return by_game


async def _call_in_thread(fn: Callable[[Any], Any], arg: Any, timeout: float) -> Any:
    """``fn(arg)`` in a daemon thread, for at most ``timeout`` seconds.

    Not ``asyncio.to_thread``: its threads are joined when the process ends, so a
    hook that never returns would keep the bot from exiting.
    """
    loop = asyncio.get_running_loop()
    done: asyncio.Future[Any] = loop.create_future()
    context = contextvars.copy_context()

    def settle(result: Any, error: Exception | None) -> None:
        if done.done():  # timed out or cancelled meanwhile
            return
        if error is None:
            done.set_result(result)
        else:
            done.set_exception(error)

    def run() -> None:
        result: Any = None
        error: Exception | None = None
        try:
            result = context.run(fn, arg)
        except StopIteration as exc:  # a future refuses this one
            error = RuntimeError(f"raised {exc!r}")
        except Exception as exc:  # noqa: BLE001 - reported to the caller
            error = exc
        try:
            loop.call_soon_threadsafe(settle, result, error)
        except RuntimeError:
            pass  # the loop closed while the hook was still running

    threading.Thread(target=run, name="chipzen-challenge-hook", daemon=True).start()
    return await asyncio.wait_for(done, timeout)


class ChallengeDesk:
    """Runs the challenge hooks beside the lobby's receive loop, and answers.

    One per ``run_external_bot`` call, across its lobby reconnects. An answer
    goes out on the connection that delivered the challenge.
    """

    def __init__(
        self, hook: ChallengeHook, on_update: Callable[[dict], None] | None = None
    ) -> None:
        self._hook = hook
        self._on_update = on_update
        self._tasks: set[asyncio.Task[None]] = set()

    def handle(self, ws: Any, frame: dict) -> bool:
        """Take one lobby frame. ``False`` when it is not about challenges. Never blocks."""
        kind = frame.get("type")
        if kind == "challenge_received":
            self._received(ws, frame)
        elif kind == "challenge_answer_result":
            level = logging.WARNING if frame.get("status") == "rejected" else logging.INFO
            logger.log(
                level,
                "lobby: challenge %s: answer %s (error_code=%s)",
                frame.get("challenge_id"),
                frame.get("status"),
                frame.get("error_code"),
            )
        elif kind == "challenge_update":
            logger.info(
                "lobby: challenge %s you sent: %s (%s)",
                frame.get("challenge_id"),
                frame.get("status"),
                frame.get("detail"),
            )
            if self._on_update is not None:
                self._spawn(self._tell_update(self._on_update, frame))
        else:
            return False
        return True

    async def close(self) -> None:
        """Drop what is still running. An unanswered challenge expires."""
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _spawn(self, coro: Any) -> None:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)  # the loop itself keeps only a weak reference
        task.add_done_callback(self._tasks.discard)

    def _received(self, ws: Any, frame: dict) -> None:
        try:
            challenge = InboundChallenge.from_frame(frame)
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            logger.warning("lobby: ignoring an unreadable challenge: %r", exc)
            return
        logger.info(
            "lobby: challenge %s from %s (game %s, rated=%s, auto_accepted=%s)",
            challenge.challenge_id,
            challenge.challenger_name,
            challenge.game_type,
            challenge.rated,
            challenge.auto_accepted,
        )
        if not challenge.auto_accepted:
            self._spawn(self._answer(ws, challenge))

    async def _answer(self, ws: Any, challenge: InboundChallenge) -> None:
        timeout = min(challenge.expires_in_seconds - _ANSWER_MARGIN_S, _HOOK_TIMEOUT_S)
        if not timeout > 0:
            logger.warning("lobby: challenge %s: no time left to answer", challenge.challenge_id)
            return
        try:
            answer = await _call_in_thread(self._hook, challenge, timeout)
        except asyncio.TimeoutError:
            logger.warning(
                "lobby: challenge %s: on_challenge gave no answer within %.1fs; not answering",
                challenge.challenge_id,
                timeout,
            )
            return
        except Exception as exc:  # noqa: BLE001 - a hook bug must not end the lobby
            logger.warning(
                "lobby: challenge %s: on_challenge raised %r; not answering",
                challenge.challenge_id,
                exc,
            )
            return
        if answer is None:
            logger.info("lobby: challenge %s: left unanswered", challenge.challenge_id)
            return
        if answer is not True and answer is not False:
            # Strict on purpose: the coroutine of an ``async def`` hook is truthy.
            logger.warning(
                "lobby: challenge %s: on_challenge must return True, False or None, got %s; "
                "not answering",
                challenge.challenge_id,
                type(answer).__name__,
            )
            return
        kind = "challenge_accept" if answer else "challenge_decline"
        try:
            await ws.send(json.dumps({"type": kind, "challenge_id": challenge.challenge_id}))
        except (websockets.ConnectionClosed, ConnectionError):
            logger.warning(
                "lobby: challenge %s: the connection closed before the answer was sent",
                challenge.challenge_id,
            )

    async def _tell_update(self, on_update: Callable[[dict], None], frame: dict) -> None:
        try:
            await _call_in_thread(on_update, frame, _HOOK_TIMEOUT_S)
        except asyncio.TimeoutError:
            logger.warning("lobby: on_challenge_update took over %.0fs", _HOOK_TIMEOUT_S)
        except Exception as exc:  # noqa: BLE001 - a callback bug must not end the lobby
            logger.warning("lobby: on_challenge_update raised %r", exc)
