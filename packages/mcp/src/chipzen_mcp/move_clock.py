"""How long the bridge waits for the agent's move at a move-list game.

A chess player has a free window for each move and one bank for the whole game.
Waiting for the agent until both are spent would give the bank to the first slow
answer, so every move gets the window and a share of the bank. When that soft
deadline passes, the bridge plays its fallback.

The formula, with every time in ms::

    own_moves_made       = ply // 2
    estimated_moves_left = max(0, 40 - own_moves_made)
    soft_deadline        = window + bank_left // max(8, estimated_moves_left)

``ply`` is the request's: the moves both sides have played so far. The deadline
counts from the moment the request arrives, and is at least the window less the
margin. Whatever these say, the bridge stops waiting the margin before
``timeout_ms`` ends, so that its fallback still arrives in time.

It uses only what each request says, so anyone who knows a player's answer times
can work out every deadline of the game.
"""

from __future__ import annotations

#: The own moves a game is planned for.
PLANNED_MOVES = 40

#: The bank is never shared over fewer moves than this, however long the game gets.
MIN_MOVES_LEFT = 8


def estimated_moves_left(ply: int) -> int:
    """How many more moves this player is expected to make, this one included."""
    return max(0, PLANNED_MOVES - ply // 2)


def move_budget_ms(
    *, window_ms: int, bank_ms: int, ply: int, timeout_ms: int, margin_ms: int
) -> int:
    """How long to wait for the agent's move, from the moment the request arrives.

    ``timeout_ms`` is all the time this request has left. It is less than window
    and bank together when the request is sent again after a lost connection; the
    time already spent then counts against the soft deadline.
    """
    soft = window_ms + bank_ms // max(MIN_MOVES_LEFT, estimated_moves_left(ply))
    spent = max(0, window_ms + bank_ms - timeout_ms)
    budget = max(soft - spent, window_ms - margin_ms)
    return max(0, min(budget, timeout_ms - margin_ms))
