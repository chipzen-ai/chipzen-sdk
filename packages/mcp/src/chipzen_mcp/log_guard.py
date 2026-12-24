"""What the process log may say while a move-list game is played.

The SDK's log lines can quote a frame or a bot's answer, and an exception's
text can quote a field of the state. Those are as private as the frame itself
(:mod:`chipzen_mcp.payloads`), so at a move-list match a line is written in
full only if it is listed here. Of any other line the log says where it came
from. Poker's lines are not touched.

A line is known by its template, the text before its arguments are filled in.
If the SDK rewords one, it is withheld until it is listed again.
"""

from __future__ import annotations

import logging

from chipzen_mcp.bridge import POKER, SdkLogTap, match_game

#: Lines whose arguments are ids, counts and connection errors: written whole.
WHOLE_LINES: frozenset[str] = frozenset(
    {
        *SdkLogTap.REQUIRED_TEMPLATES,
        *SdkLogTap.OPTIONAL_TEMPLATES,
        "match %s: seat taken over by another connection of this bot; not reconnecting",
        "match %s: %s; not reconnecting",  # lost for good, refused, or closed by the server
        "lobby: already playing match %s; ignoring repeat",
        "lobby: match %s is held by another connection of this bot; ignoring",
        "lobby: match %s was refused before; ignoring",
        "lobby: nothing from the server for %.1fs (the host may have "
        "slept, or the connection is half-open); reconnecting",
        "lobby: the server refused the connection %d times in a row "
        "(is the token valid and not revoked?); giving up",
        "lobby: %s; giving up",
        "match %s: game %s, rule set %s",
        "Handshake complete: version=%s game_type=%s",
        "Sequence gap detected: expected %d, got %d",
        "Received non-JSON frame, ignoring",
        "Bot.decide() raised an exception",
        "%s turn_request failed to parse",
        "%s request %s: asked again after a lost connection; sending the same answer",
        "%s request %s: ignoring the repeat",
        "%s request %s: connection lost while deciding; reconnecting meanwhile",
        "No retry for rejected request %s",
        "No retry for rejected request %s: no time left",
        "No retry for rejected request %s: %d answers sent, the most the platform reads",
        "No other listed move to retry rejected request %s",
    }
)

#: Lines with an argument that quotes a frame or an answer: only the arguments
#: at these positions are written.
PARTIAL_LINES: dict[str, tuple[int, ...]] = {
    "%s request %s: %s; sending %s": (0, 1, 2),  # not the move
    # Not the reason, which can quote the state or the bad answer, and not the move.
    "chipzen-sdk: your bot's answer was replaced: %s. Sent %s instead.%s": (2,),
    "%s answer rejected (%s): %s -- %sms remaining": (0, 3),  # not the reason
    "Server error [%s]: %s": (0,),  # not the message
}

WITHHELD = "(withheld)"


class LogGuard(logging.Filter):
    """Applies the lists above. For the handler that writes the process log."""

    def filter(self, record: logging.LogRecord) -> bool:
        game = match_game.get()
        if game == POKER:
            return True
        template = record.msg if isinstance(record.msg, str) else ""
        if template in PARTIAL_LINES:
            shown, args = PARTIAL_LINES[template], record.args
            if isinstance(args, tuple):
                record.args = tuple(a if i in shown else WITHHELD for i, a in enumerate(args))
        elif template not in WHOLE_LINES and not record.name.startswith("chipzen_mcp."):
            record.msg = "%s match: a line was withheld (%s:%d)"
            record.args = (game, record.filename, record.lineno)
        if record.exc_info and record.exc_info[0] is not None:
            # The type only: the text and the traceback can quote the state.
            record.msg = f"{record.getMessage()} [{record.exc_info[0].__name__}]"
            record.args = ()
        record.exc_info = record.exc_text = record.stack_info = None
        return True
