"""Leaving and entering the lobby without disconnecting: :class:`LobbyControl`.

A connected remote bot is ``IN_LOBBY`` (open to ad-hoc play, and using the
account's daily lobby allowance) or ``CONNECTED`` (seated for its fixtures and
tournaments only). See "Lobby state" in ``docs/EXTERNAL-API-BOT-PROTOCOL.md``
section 3.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from collections.abc import Callable
from typing import Any

import websockets

logger = logging.getLogger("chipzen.external")

#: The lobby capability behind the ``enter_lobby`` / ``leave_lobby`` /
#: ``lobby_state`` frames.
LOBBY_STATE = "lobby_state"

#: The ``reason`` the SDK itself reports when a connection starts, which it
#: always does in the lobby. The server sends no frame for that.
REASON_CONNECTED = "connected"

LobbyStateCallback = Callable[[str, str], None]


class LobbyControl:
    """Lets your code take a running bot out of the lobby and back in.

    Make one, pass it to one :func:`chipzen.run_external_bot` call, and use it
    from anywhere: ``decide()``, a hook, or another thread::

        lobby = LobbyControl()

        def on_lobby_state(state, reason):
            if reason == "connected":  # every connection starts in the lobby
                lobby.leave_lobby()

        await run_external_bot(
            MyBot, token=..., bot_id=..., lobby=lobby, on_lobby_state=on_lobby_state
        )

    Both methods return at once. The answer is the ``on_lobby_state`` call. While
    the bot is not connected, or on a server that does not offer lobby states,
    they do nothing (the log says so once). The server handles at most one
    request per second and drops the others without an answer.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._session: tuple[asyncio.AbstractEventLoop, Any] | None = None
        self._idle_reason = "the bot is not connected to the lobby"
        self._logged: set[str] = set()
        self._sends: set[asyncio.Task[None]] = set()

    def enter_lobby(self) -> None:
        """Ask to be ``IN_LOBBY``: open to ad-hoc play, using the lobby allowance."""
        self._request("enter_lobby")

    def leave_lobby(self) -> None:
        """Ask to be ``CONNECTED``: seated for fixtures and tournaments only.

        A match being played is not touched. A reconnect starts in the lobby again.
        """
        self._request("leave_lobby")

    # -- used by the lobby session, on its event loop -----------------------

    def _attach(self, ws: Any, *, offered: bool) -> None:
        with self._lock:
            if offered:
                self._session = (asyncio.get_running_loop(), ws)
            else:
                self._session = None
                self._idle_reason = "this server does not offer lobby states"

    def _detach(self) -> None:
        with self._lock:
            self._session = None
            self._idle_reason = "the bot is not connected to the lobby"

    # -- used by the caller, on any thread ----------------------------------

    def _request(self, kind: str) -> None:
        with self._lock:
            session = self._session
            why = self._idle_reason
            first = why not in self._logged
            if session is None:
                self._logged.add(why)
        if session is None:
            if first:
                logger.warning("lobby: %s does nothing: %s", kind, why)
            return
        loop, ws = session
        try:
            loop.call_soon_threadsafe(self._start_send, ws, kind)
        except RuntimeError:  # the loop closed: the session is over
            logger.debug("lobby: %s not sent, the session has ended", kind)

    def _start_send(self, ws: Any, kind: str) -> None:
        task = asyncio.ensure_future(self._send(ws, kind))
        self._sends.add(task)  # the loop itself keeps only a weak reference
        task.add_done_callback(self._sends.discard)

    async def _send(self, ws: Any, kind: str) -> None:
        try:
            await ws.send(json.dumps({"type": kind}))
        except (websockets.ConnectionClosed, ConnectionError):
            logger.debug("lobby: socket closed before %s could be sent", kind)


def report_state(callback: LobbyStateCallback | None, state: str, reason: str) -> None:
    """Log a lobby state and hand it to the caller's ``on_lobby_state``."""
    logger.info("lobby: state %s (%s)", state, reason)
    if callback is None:
        return
    try:
        callback(state, reason)
    except Exception as exc:  # noqa: BLE001 - a callback bug must not end the lobby
        logger.warning("lobby: on_lobby_state raised %r", exc)
