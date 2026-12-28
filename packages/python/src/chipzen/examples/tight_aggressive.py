"""Tight-aggressive bot -- plays few hands, bets when it does.

A simplified TAG strategy. It rates its own cards as strong, good or weak
(see ``rate_hand``), then:

- Bets or raises a strong or good hand when nobody has raised on this street
- Raises a strong hand again when somebody has, or calls if it cannot raise
- Calls a raise with a good hand if the pot odds are decent, else folds
- Folds a weak hand to any price, checks it when free, and now and then bluffs

It ignores position, straights and flushes: good first things to add.
"""

from __future__ import annotations

import random

from chipzen.bot import ChipzenBot
from chipzen.models import Action, Card, GameState

WEAK, GOOD, STRONG = 0, 1, 2


def rate_hand(hole_cards: list[Card], board: list[Card]) -> int:
    """Rate the two hole cards, together with the board once there is one."""
    if len(hole_cards) != 2:
        return WEAK
    first, second = (card.rank for card in hole_cards)
    pocket_pair = first == second

    if not board:
        if (pocket_pair and first in "TJQKA") or {first, second} == {"A", "K"}:
            return STRONG
        both_high = first in "TJQKA" and second in "TJQKA"
        return GOOD if pocket_pair or both_high or "A" in (first, second) else WEAK

    # Only pairs that use a hole card count: everybody has the board's own pair.
    on_board = [card.rank for card in board]
    if pocket_pair:
        return STRONG if first in on_board else GOOD
    matches = on_board.count(first) + on_board.count(second)
    if matches >= 2:  # two pair, three of a kind or better
        return STRONG
    return GOOD if matches == 1 else WEAK


class TightAggressiveBot(ChipzenBot):
    """Plays good cards and bets them, folds the rest."""

    def decide(self, state: GameState) -> Action:
        hand = rate_hand(state.hole_cards, state.board)
        # A bet after the flop is a "raise" too; the blinds are not.
        raised = any(
            entry.get("action") == "raise" and entry.get("phase") == state.phase
            for entry in state.action_history
        )

        # Strong hands always raise, good ones only when nobody else has
        if "raise" in state.valid_actions:
            bluff = "check" in state.valid_actions and random.random() < 0.1
            if hand == STRONG or (not raised and (hand == GOOD or bluff)):
                # Half the pot on top of the minimum. A short stack goes all-in.
                size = state.min_raise + state.pot // 2
                return Action.raise_to(min(size, state.max_raise))

        if "check" in state.valid_actions:
            return Action.check()

        # Facing a price: strong hands pay it, good ones with decent pot odds
        if "call" in state.valid_actions:
            pot_odds = state.to_call / max(1, state.pot + state.to_call)
            if hand == STRONG or (hand == GOOD and pot_odds < 0.3):
                return Action.call()

        # Never send an action the server did not offer
        return Action.fold() if "fold" in state.valid_actions else Action.call()
