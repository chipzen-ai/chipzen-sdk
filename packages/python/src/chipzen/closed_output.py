"""Keep a bot playing when nobody reads its output any more.

``python bot.py 2>&1 | head`` closes the pipe after ten lines. Every later
``print`` to it raises ``BrokenPipeError``. In ``decide()`` that is a crash like
any other, so the SDK answered in the bot's place for the rest of the match.
``logging`` never had the problem: it keeps such an error to itself.
"""

from __future__ import annotations

import functools
import io
import sys
from collections.abc import Callable
from typing import Any


def survive_closed_output() -> None:
    """From now on text that can't be written to stdout or stderr is lost, without an error.

    That includes a full disk behind ``> bot.log``. The methods change on the
    stream itself, so a ``print`` through a reference the bot took earlier is
    covered too; bytes written to ``sys.stdout.buffer`` are not. A stream that
    isn't the process's own output, such as a notebook's or a test runner's, is
    left alone.
    """
    for stream in (sys.stdout, sys.stderr, sys.__stdout__, sys.__stderr__):
        if not isinstance(stream, io.TextIOWrapper) or "write" in vars(stream):
            continue
        try:
            if stream.fileno() not in (1, 2):
                continue
        except (OSError, ValueError):  # closed, or not a file
            continue
        for name in ("write", "writelines", "flush"):
            setattr(stream, name, _without_error(getattr(stream, name)))


def _without_error(method: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(method)
    def call(*args: Any) -> Any:
        try:
            return method(*args)
        except OSError:
            return len(args[0]) if method.__name__ == "write" else None

    return call
