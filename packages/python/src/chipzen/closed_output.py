"""Keep a bot playing when nobody reads its output any more.

``python bot.py 2>&1 | head`` closes the pipe after ten lines. Every later
``print`` to it raises ``BrokenPipeError``. In ``decide()`` that is a crash like
any other, so the SDK answered in the bot's place for the rest of the match.
``logging`` never had the problem: it keeps such an error to itself.
"""

from __future__ import annotations

import sys
from typing import Any


class _Output:
    """``stream``, except that text which can't be written is lost without an error."""

    def __init__(self, stream: Any) -> None:
        self._stream = stream

    def write(self, text: str) -> int:
        try:
            self._stream.write(text)
        except OSError:
            pass
        return len(text)

    def flush(self) -> None:
        try:
            self._stream.flush()
        except OSError:
            pass

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


def survive_closed_output() -> None:
    """From now on a ``print`` whose text can't be written does nothing.

    Only for the process's own output. A stream that something else put in its
    place, such as a notebook or a test runner, is left alone.
    """
    if sys.stdout is not None and sys.stdout is sys.__stdout__:
        sys.stdout = _Output(sys.stdout)  # type: ignore[assignment]
    if sys.stderr is not None and sys.stderr is sys.__stderr__:
        sys.stderr = _Output(sys.stderr)  # type: ignore[assignment]
