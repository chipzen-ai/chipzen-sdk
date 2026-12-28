"""A sample poker bot that claims to play its cards never folds two aces.

Every Python file in the folders below is searched for poker bots, so a new
sample is covered as soon as it is there. Bots for the other games are not
poker bots and are left out.
"""

import importlib.util
import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import pytest

from chipzen.bigbadbots_bot import BigBadBotsBot
from chipzen.bot import ChipzenBot
from chipzen.chess_bot import ChessBot
from chipzen.fogofwar_bot import FogOfWarBot
from chipzen.models import GameState

REPO = Path(__file__).parents[3]
SAMPLE_DIRS = ("packages/python/src/chipzen/examples", "packages/python/starters", "examples")

#: Samples that do not claim to look at their cards, and why. Add a bot here
#: only if its own text says the same.
EXEMPT = {
    # The empty starter: checks or folds until you write decide().
    "packages/python/starters/python/bot.py": "MyBot",
    # Picks a random legal action, as its name says.
    "packages/python/src/chipzen/examples/random_bot.py": "RandomBot",
}
#: The protocol example has a decide() function in place of a bot class. It
#: goes by the price alone and says so.
EXEMPT_FUNCTIONS = {"examples/external-api-bot/strategy.py"}


def _sample_bots():
    """Every poker bot class in the sample folders, as ``(path, class)``."""
    found = []
    for path in sorted(p for d in SAMPLE_DIRS for p in (REPO / d).rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        if "def decide" not in source:
            continue
        name = path.relative_to(REPO).as_posix()
        if "\ndef decide" in source:
            found.append((name, None))
            continue
        spec = importlib.util.spec_from_file_location(f"_sample_{len(found)}", path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        found += [
            (name, cls)
            for cls in vars(module).values()
            if isinstance(cls, type)
            and cls.__module__ == module.__name__
            and issubclass(cls, ChipzenBot)
            and not issubclass(cls, (BigBadBotsBot, ChessBot, FogOfWarBot))
        ]
    return found


SAMPLES = _sample_bots()
PLAY_THEIR_CARDS = [
    pytest.param(cls, id=f"{Path(name).parent.name}-{cls.__name__}")
    for name, cls in SAMPLES
    if cls is not None and EXEMPT.get(name) != cls.__name__
]


def _posted(seat, action, amount, phase="preflop"):
    return {"seat": seat, "action": action, "amount": amount, "phase": phase, "is_timeout": False}


def _state(hole, *, valid=("fold", "call", "raise"), opponents=1, history=(), **fields):
    """A state at 5/10 blinds, parsed from the message the server sends."""
    blinds = [_posted(0, "post_small_blind", 5), _posted(1, "post_big_blind", 10)]
    state = {
        "hand_number": 1,
        "phase": "preflop",
        "board": [],
        "your_hole_cards": list(hole),
        "opponent_stacks": [1000] * opponents,
        "action_history": blinds + list(history),
        **fields,
    }
    return GameState.from_turn_request(
        {"type": "turn_request", "valid_actions": list(valid), "state": state}
    )


SITUATIONS = {
    "heads-up small blind": dict(
        pot=15, to_call=5, your_stack=995, min_raise=20, max_raise=1000, dealer_seat=0
    ),
    "heads-up big blind facing a raise": dict(
        pot=40, to_call=20, your_stack=990, min_raise=50, max_raise=1000, your_seat=1,
        history=[_posted(0, "raise", 30)],
    ),
    "heads-up big blind facing an all-in": dict(
        pot=1010, to_call=990, your_stack=990, min_raise=1990, max_raise=1000, your_seat=1,
        history=[_posted(0, "raise", 1000)], valid=("fold", "call"),
    ),
    "heads-up small blind with a short stack": dict(
        pot=15, to_call=5, your_stack=7, min_raise=20, max_raise=12, dealer_seat=0
    ),
    "six seats, first to act": dict(
        pot=15, to_call=10, your_stack=1000, min_raise=20, max_raise=1000, your_seat=3,
        opponents=5,
    ),
    "six seats, facing a raise": dict(
        pot=45, to_call=30, your_stack=1000, min_raise=50, max_raise=1000, your_seat=4,
        opponents=5, history=[_posted(3, "raise", 30)],
    ),
    "six seats, facing an all-in": dict(
        pot=1015, to_call=1000, your_stack=1000, min_raise=1990, max_raise=1000, your_seat=4,
        opponents=5, history=[_posted(3, "raise", 1000)], valid=("fold", "call"),
    ),
}  # fmt: skip


@pytest.mark.parametrize("situation", SITUATIONS)
@pytest.mark.parametrize("bot_class", PLAY_THEIR_CARDS)
def test_two_aces_are_never_folded_before_the_flop(bot_class, situation):
    state = _state(("Ah", "As"), **SITUATIONS[situation])
    # Many times, because a sample may use random numbers.
    for _ in range(100):
        action = bot_class().decide(state)
        assert action.action in state.valid_actions
        assert action.action != "fold", f"{bot_class.__name__} folds two aces: {situation}"
        if action.action == "raise":
            lowest = min(state.min_raise, state.max_raise)
            assert lowest <= action.amount <= state.max_raise


def test_the_search_finds_the_samples():
    assert {cls.__name__ for _, cls in SAMPLES if cls} >= {"TightAggressiveBot", "ReferenceBot"}


def test_every_exemption_is_still_needed():
    found = {(name, cls.__name__) for name, cls in SAMPLES if cls}
    assert set(EXEMPT.items()) <= found
    assert {name for name, cls in SAMPLES if cls is None} == EXEMPT_FUNCTIONS
