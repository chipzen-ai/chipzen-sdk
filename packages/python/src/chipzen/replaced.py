"""The line the SDK writes when it answers in place of the bot.

A bot whose ``decide()`` crashes, or returns something that is not an answer, is
kept in the match: the SDK sends a safe action. From outside that looks like a
bot that only checks and folds, so each time one line goes to stderr. It starts
with :data:`REPLACED` in the Python, JavaScript and Rust SDKs alike, and the
package check of ``chipzen-sdk validate`` fails a bot that wrote it.
"""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import Callable, Iterable, Mapping

logger = logging.getLogger("chipzen")

#: How the line starts. The package check of all three SDKs looks for this text.
REPLACED = "chipzen-sdk: your bot's answer was replaced: "
#: The whole line: the reason, what was sent, and how often it happened by now.
LINE = "chipzen-sdk: your bot's answer was replaced: %s. Sent %s instead.%s"

#: So that a bot that crashes on every decision does not fill its log: how many
#: tracebacks and how many lines one connection writes. After that, only the
#: 100th line, the 1000th and so on.
MAX_TRACEBACKS, MAX_LINES = 5, 20

#: The longest reason, in characters.
MAX_REASON = 300

#: Values shorter than this are not hidden: they would also match ordinary words.
_SECRET_LENGTH = 8
#: Folders, which belong in a message such as "No such file".
_NOT_SECRET = frozenset({"HOME", "PWD", "OLDPWD"})


def hide_secrets(
    text: str, secrets: Iterable[str | None] = (), environ: Mapping[str, str] | None = None
) -> str:
    """``text`` without ``secrets`` and without the values of the environment."""
    variables = os.environ if environ is None else environ
    values = [value for name, value in variables.items() if name not in _NOT_SECRET]
    values += [secret for secret in secrets if secret]
    # A value of several lines (a key file) may appear with other line ends.
    parts = {part.strip() for value in values for part in value.splitlines()}
    for part in sorted(parts, key=len, reverse=True):
        if len(part) >= _SECRET_LENGTH:
            text = text.replace(part, "[hidden]")
    return text


def _to_stderr(template: str, *args: object) -> None:
    # Not through logging: a bot's own logging setup must not hide the line.
    print(template % args, file=sys.stderr, flush=True)


#: Writes the line. A program that filters its log, such as the MCP server, puts its
#: own function here: the reason and the answer can quote a private game state.
write_line: Callable[..., None] = _to_stderr


class ReplacedAnswers:
    """Reports the answers the SDK replaced, on one connection."""

    def __init__(self, *secrets: str | None) -> None:
        self._secrets = secrets
        self._count = 0

    def crashed(self, exc: BaseException, sent: str) -> None:
        """``decide()`` raised ``exc``; the SDK sends ``sent``."""
        if self._count < MAX_TRACEBACKS:
            logger.error("Bot.decide() raised an exception", exc_info=exc)
        try:
            detail = str(exc)
        except Exception:  # noqa: BLE001 - the bot's own exception class may be broken too
            detail = ""
        reason = f"decide() crashed: {type(exc).__name__}"
        self.report(f"{reason}: {detail}" if detail else reason, sent)

    def report(self, reason: str, sent: str) -> None:
        """Write the line, unless this connection has written enough of them."""
        self._count += 1
        count = str(self._count)
        if self._count > MAX_LINES and count.rstrip("0") != "1":
            return
        reason = " ".join(hide_secrets(reason, self._secrets).split())
        if len(reason) > MAX_REASON:
            reason = reason[:MAX_REASON] + "..."
        often = ""
        if self._count >= MAX_LINES:
            next_line = 100 if self._count == MAX_LINES else self._count * 10
            often = f" That is {count} times now; the next line comes at {next_line}."
        try:
            write_line(LINE, reason, sent, often)
        except (OSError, ValueError):
            pass  # no usable stderr: the answer still has to go out


__all__ = ["LINE", "REPLACED", "ReplacedAnswers", "hide_secrets"]
