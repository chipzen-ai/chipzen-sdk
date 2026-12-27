"""When to try the lobby again, and when to stop.

``run_external_bot`` holds one lobby connection for as long as the bot runs. An
outage of the platform must not end the bot: it comes back when the lobby does.
The rules, in one place:

* **Once the lobby has let this process in, it keeps trying**, with no limit.
  The first tries follow the :class:`~chipzen.retry.RetryPolicy`. When its
  ``max_reconnect_attempts`` are used up, the waits grow from 20 to 60 seconds.
* **Before that, the policy's limit holds**: a token the lobby refuses from the
  start, or a wrong URL, ends with an error. A platform that says it is not
  available (close 1013 or an HTTP 5xx) does not count toward the limit.
* **Some answers go to the long waits at once.** A refused token (4001) after a
  session that worked can still be a fault of the platform, but trying fast does
  not help. An HTTP 403 can be the limit of connections per minute, which every
  bot behind one address shares and which a fast retry only runs into again.
* **Some closes are final** (:attr:`LobbyClose.final`): no new try.
* ``max_reconnect_attempts=0`` turns reconnecting off, always.

Every wait is shortened at random by up to a quarter, so that bots that lost
the lobby at the same moment do not all come back at the same moment.
"""

from __future__ import annotations

import enum
import random
import time
from dataclasses import dataclass

from chipzen.close_codes import TERMINAL_CLOSE_CODES
from chipzen.connect import BOT_ID_HINT
from chipzen.retry import RetryPolicy

#: The long waits, in milliseconds: the first one, and the longest.
SLOW_BACKOFF_MS = 20_000
MAX_SLOW_BACKOFF_MS = 60_000

#: A session shorter than this does not reset the waits. Without it, a lobby
#: that lets a bot in and drops it at once would be tried twice a second.
STABLE_SESSION_S = 30.0

CLOSE_POLICY_VIOLATION = 1008
CLOSE_SERVICE_RESTART = 1012
CLOSE_TRY_AGAIN_LATER = 1013
CLOSE_REPLACED = 4000
CLOSE_AUTH_FAILED = 4001
CLOSE_TOKEN_REVOKED = 4002

#: Why a lobby attempt failed when the server closed it with 4001 before its
#: ``hello``.
LOBBY_REFUSED = "the server closed it before its hello: invalid or revoked token?"


def _now() -> float:
    return time.monotonic()


class Cause(enum.Enum):
    """What ended a try, as far as the next wait is concerned."""

    DROPPED = "dropped"  # a network fault, or anything not listed below
    TOKEN = "token"  # the lobby refused the token (4001)
    BLOCKED = "blocked"  # HTTP 403 or 429, or 1008: maybe too many connections
    UNAVAILABLE = "unavailable"  # the platform said so: 1012, 1013, HTTP 5xx


@dataclass
class LobbyClose:
    """How one lobby connection went: whether it was let in, and its close."""

    code: int | None = None
    reason: str = ""
    established_at: float | None = None

    @property
    def established(self) -> bool:
        return self.established_at is not None

    def mark_established(self) -> None:
        if self.established_at is None:
            self.established_at = _now()

    def lasted(self) -> float:
        """Seconds since the lobby let us in."""
        return 0.0 if self.established_at is None else _now() - self.established_at

    def read(self, exc: BaseException) -> None:
        """Take the close frame the server sent, if ``exc`` carries one."""
        rcvd = getattr(exc, "rcvd", None)
        code = getattr(rcvd, "code", None)
        if isinstance(code, int):
            self.code = code
            self.reason = str(getattr(rcvd, "reason", "") or "")

    @property
    def replaced(self) -> bool:
        """Another connection of this bot took over. 4000 is a missed heartbeat too."""
        return self.code == CLOSE_REPLACED and self.reason.lower().startswith("replaced")

    @property
    def invalid_bot_id(self) -> bool:
        """The URL holds something that is not a bot id. 4001 is a refused token too."""
        return self.code == CLOSE_AUTH_FAILED and self.reason.lower().startswith("invalid bot_id")

    @property
    def final(self) -> bool:
        return self.invalid_bot_id or is_final(self.code)

    def cause(self) -> Cause:
        if self.code == CLOSE_AUTH_FAILED:
            return Cause.TOKEN
        if self.code == CLOSE_POLICY_VIOLATION:
            return Cause.BLOCKED
        if self.code in (CLOSE_SERVICE_RESTART, CLOSE_TRY_AGAIN_LATER):
            return Cause.UNAVAILABLE
        return Cause.DROPPED

    def text(self) -> str:
        """The reason in words, for the log line of a try that failed."""
        if self.invalid_bot_id:
            return f"the lobby address does not hold a valid bot id, close code 4001. {BOT_ID_HINT}"
        if self.code == CLOSE_AUTH_FAILED:
            return LOBBY_REFUSED
        if self.code in (CLOSE_SERVICE_RESTART, CLOSE_TRY_AGAIN_LATER):
            return f"the platform is not available right now, close code {self.code}"
        if self.code == CLOSE_POLICY_VIOLATION:
            return "too many connection attempts from this address, close code 1008"
        if self.code == CLOSE_TOKEN_REVOKED:
            return "the token was revoked, or the bot or its account is disabled, close code 4002"
        if self.code is None:
            return "the connection was lost before the server's hello"
        detail = f": {self.reason}" if self.reason else ""
        return f"the server closed it with code {self.code}{detail}"


def is_final(code: int | None) -> bool:
    """True for a close after which a new try would get the same answer.

    4002 is sent only when the server has read that the token is revoked, so
    unlike 4001 it is never a fault of the platform.
    """
    return code == CLOSE_TOKEN_REVOKED or code in TERMINAL_CLOSE_CODES


def cause_of_error(exc: BaseException) -> Cause:
    """The cause of a connect that raised: the HTTP status, if there was one."""
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if isinstance(status, int):
        if status in (403, 429):
            return Cause.BLOCKED
        if status >= 500:
            return Cause.UNAVAILABLE
    return Cause.DROPPED


def _jitter() -> float:
    """The part of a wait that is really waited."""
    return random.uniform(0.75, 1.0)


class LobbyRetry:
    """The rules above, as a counter. One per ``run_external_bot`` call."""

    def __init__(self, policy: RetryPolicy) -> None:
        self._policy = policy
        #: The lobby has let this process in at least once.
        self.connected = False
        #: Tries that failed since the last stable session.
        self.failures = 0
        #: Those that count toward the policy's limit.
        self.counted = 0
        self._slow = 0

    def session_ended(self, lasted_s: float) -> None:
        """A connection the lobby had let in is over."""
        self.connected = True
        self.counted = 0
        if lasted_s >= STABLE_SESSION_S:
            self.failures = self._slow = 0

    def limited(self, cause: Cause) -> bool:
        """Whether a try that ended with ``cause`` counts toward the limit."""
        return not self.connected and cause is not Cause.UNAVAILABLE

    def next_wait(self, cause: Cause) -> float | None:
        """Seconds to wait before the next try; ``None`` means give up."""
        limit = self._policy.max_reconnect_attempts
        self.failures += 1
        if self.limited(cause):
            self.counted += 1
        if limit == 0 or self.counted > limit:
            return None
        wait_ms = self._policy.backoff_ms(min(self.failures, limit))
        if (
            self.failures > limit
            or cause is Cause.BLOCKED
            or (cause is Cause.TOKEN and self.connected)
        ):
            if not self.limited(cause):
                self._slow += 1  # a limited try stays at the first long wait
            slow_ms = SLOW_BACKOFF_MS * 2 ** min(max(self._slow - 1, 0), 4)
            wait_ms = max(wait_ms, min(slow_ms, MAX_SLOW_BACKOFF_MS))
        return wait_ms * _jitter() / 1000.0
