"""The bots in ``chipzen.examples`` do what their text says."""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import pytest
from test_sample_bots_play_their_cards import SITUATIONS, _posted, _state

from chipzen.examples.random_bot import RandomBot
from chipzen.examples.tight_aggressive import GOOD, STRONG, WEAK, TightAggressiveBot, rate_hand
from chipzen.models import Card


@pytest.mark.parametrize(
    "hole,board,rating",
    [
        ("Th Td", "", STRONG),
        ("Ah Kd", "", STRONG),
        ("9h 9d", "", GOOD),
        ("Ah 2d", "", GOOD),
        ("Jh Td", "", GOOD),
        ("Kh 9d", "", WEAK),
        ("7h 2d", "", WEAK),
        ("7h 2d", "7s 2c Kd", STRONG),  # two pair
        ("7h 7d", "7s 2c Kd", STRONG),  # three of a kind
        ("9h 9d", "7s 2c Kd", GOOD),
        ("Ah Kd", "7s 2c Kc", GOOD),  # one pair
        ("Ah Kd", "7s 2c 9c", WEAK),
        ("Ah Kd", "7s 7c 9c", WEAK),  # the pair is the board's
    ],
)
def test_tight_aggressive_rates_its_cards(hole, board, rating):
    cards = [[Card.from_str(c) for c in text.split()] for text in (hole, board)]
    assert rate_hand(*cards) == rating


def _tag(hole, situation="heads-up small blind", **changes):
    return TightAggressiveBot().decide(_state(hole, **{**SITUATIONS[situation], **changes}))


def test_tight_aggressive_opens_good_hands_and_folds_weak_ones():
    assert _tag(("9h", "9d")).action == "raise"
    assert _tag(("7h", "2d")).action == "fold"


def test_tight_aggressive_calls_a_raise_with_a_good_hand_only_at_a_decent_price():
    raise_ = "heads-up big blind facing a raise"
    assert _tag(("9h", "9d"), raise_, pot=60).action == "call"
    assert _tag(("9h", "9d"), "heads-up big blind facing an all-in").action == "fold"
    assert _tag(("7h", "2d"), raise_, pot=60).action == "fold"


FLOP = dict(
    phase="flop", board=["7s", "2c", "Kd"], pot=60, your_stack=970, min_raise=10, max_raise=970
)


def test_tight_aggressive_copes_with_a_sparse_state():
    assert _tag(("7h", "2d"), valid=("fold", "call"), pot=0, to_call=0).action == "fold"
    assert _tag(("9h", "9d"), valid=("fold", "call"), pot=0, to_call=0).action == "call"
    assert _tag(("7h", "2d"), valid=("call",)).action == "call"
    assert _tag((), valid=("fold", "check")).action == "check"


def test_tight_aggressive_bets_its_hand_after_the_flop():
    # The raise before the flop must not count as one on this street.
    free = dict(FLOP, to_call=0, valid=("check", "raise"), history=[_posted(1, "raise", 30)])
    action = _tag(("Ah", "Kh"), **free)
    assert (action.action, action.amount) == ("raise", 40)
    weak = [_tag(("Ah", "Qh"), **free).action for _ in range(500)]
    assert weak.count("check") > weak.count("raise") > 0  # it bluffs now and then


def test_tight_aggressive_pays_a_big_bet_only_with_a_strong_hand():
    facing = dict(
        FLOP, pot=120, to_call=60, min_raise=120, history=[_posted(1, "raise", 60, "flop")]
    )
    assert _tag(("7h", "7d"), **facing).action == "raise"
    assert _tag(("7h", "7d"), **facing, valid=("fold", "call")).action == "call"
    assert _tag(("Ah", "Kh"), **facing).action == "fold"
    assert _tag(("Ah", "Qh"), **facing).action == "fold"


def test_random_bot_goes_all_in_when_that_is_the_only_raise():
    state = _state(("7h", "2d"), **SITUATIONS["heads-up small blind with a short stack"])
    raises = [a.amount for a in (RandomBot().decide(state) for _ in range(200)) if a.amount]
    assert set(raises) == {state.max_raise}
