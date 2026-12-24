"""The soft deadline of a move: a table, and the limits it must keep."""

from __future__ import annotations

import pytest

from chipzen_mcp.move_bridge import MOVE_SAFETY_MARGIN_MS, MoveBridgeBot
from chipzen_mcp.move_clock import estimated_moves_left, move_budget_ms

WINDOW, BANK, MARGIN = 1_000, 60_000, MOVE_SAFETY_MARGIN_MS


def _budget(ply: int, bank_ms: int, *, spent_ms: int = 0, window_ms: int = WINDOW) -> int:
    return move_budget_ms(
        window_ms=window_ms,
        bank_ms=bank_ms,
        ply=ply,
        timeout_ms=window_ms + bank_ms - spent_ms,
        margin_ms=MARGIN,
    )


@pytest.mark.parametrize(
    ("ply", "left"),
    [(0, 40), (1, 40), (2, 39), (3, 39), (64, 8), (78, 1), (80, 0), (81, 0), (299, 0)],
)
def test_estimated_moves_left(ply: int, left: int) -> None:
    assert estimated_moves_left(ply) == left


@pytest.mark.parametrize(
    ("ply", "bank_ms", "spent_ms", "budget_ms"),
    [
        (0, 60_000, 0, 2_500),  # 1000 + 60000 / 40
        (1, 60_000, 0, 2_500),  # Black's first move
        (40, 30_000, 0, 2_500),  # 1000 + 30000 / 20
        (62, 9_000, 0, 2_000),  # 1000 + 9000 / 9
        (64, 8_000, 0, 2_000),  # 1000 + 8000 / 8
        (200, 8_000, 0, 2_000),  # never over fewer than 8 moves
        (298, 800, 0, 1_100),  # 1000 + 800 / 8, and 1300 is the limit
        (298, 400, 0, 900),  # the limit: 1400 - 500
        (0, 100, 0, 600),  # the limit: 1100 - 500
        (0, 0, 0, 500),  # an empty bank: the window less the margin
        (0, 60_000, 1_000, 1_500),  # sent again after a lost connection
        (0, 60_000, 20_000, 500),  # its share is spent: the window less the margin
        (0, 0, 400, 100),  # 600 ms left of the window
        (0, 0, 700, 0),  # less than the margin left: at once
    ],
)
def test_the_soft_deadline(ply: int, bank_ms: int, spent_ms: int, budget_ms: int) -> None:
    assert _budget(ply, bank_ms, spent_ms=spent_ms) == budget_ms


@pytest.mark.parametrize("window_ms", [200, 500, 1_000, 5_000])
def test_the_fallback_always_leaves_in_time(window_ms: int) -> None:
    for ply in (0, 1, 30, 64, 79, 80, 299):
        for bank_ms in (0, 1, 499, 500, 5_000, 60_000):
            for spent_ms in (0, 1, 499, window_ms, window_ms + bank_ms):
                left_ms = window_ms + bank_ms - spent_ms
                budget = _budget(ply, bank_ms, spent_ms=spent_ms, window_ms=window_ms)
                assert 0 <= budget <= max(0, left_ms - MARGIN)
                if left_ms > MARGIN:
                    assert budget < left_ms - MoveBridgeBot.send_margin_ms  # before the SDK's
                if spent_ms == 0:
                    assert budget >= window_ms - MARGIN


@pytest.mark.parametrize("transit_ms", [0, 200, 450])
def test_an_agent_that_never_answers_does_not_lose_on_time(transit_ms: int) -> None:
    """The longest game there is, 300 plies, with every move at its deadline."""
    bank = BANK
    for ply in range(0, 300, 2):
        used = _budget(ply, bank) + transit_ms
        assert used < WINDOW + bank
        bank -= max(0, used - WINDOW)
        assert bank >= 0
