"""The Big Bad Bots response clock: ``state.clock`` and ``state.time_left_ms()``."""

import asyncio
import copy
import dataclasses
import logging
import re
import time
import types
from pathlib import Path

import pytest
from test_bigbadbots_bot import (
    _bbb_session,
    _descriptor,
    _fight,
    _game_config,
    _match_end,
    _match_start,
    _play,
    _request,
    _sent_actions,
    _server_hello,
)
from test_bigbadbots_starters import RULE_SET

import chipzen.bigbadbots
from chipzen.bigbadbots import (
    BigBadBotsGameConfig,
    FightClock,
    ResponseClock,
    StateParseError,
    parse_bigbadbots_turn_request,
)
from chipzen.bigbadbots_bot import BigBadBotsBot
from chipzen.bigbadbots_validate import run_bigbadbots_checks
from chipzen.models import Action

MANUAL = Path(__file__).parents[3] / "docs" / "DEV-MANUAL.md"
D20 = {"deadline_ms": 250, "time_bank_ms": 3000, "bank_scope": "match"}
CALLS = ("choose_body", "bid", "fit", "act")


class Recorder(BigBadBotsBot):
    """Keeps each state, and the time left when it was called."""

    def __init__(self) -> None:
        self.states: list = []
        self.left: list[int] = []

    def decide(self, state):
        action = super().decide(state)
        if state.phase != "fight":
            self.states.append(state)
            self.left.append(state.time_left_ms())
        return action

    def act(self, state):
        self.states.append(state)
        self.left.append(state.time_left_ms())
        return Action.act("block")


class NoSuper(Recorder):
    def on_match_start(self, match_info):
        pass


class FakeTime:
    """Stands in for the ``time`` module of ``chipzen.bigbadbots``."""

    def __init__(self, monkeypatch) -> None:
        self.now = 1000.0
        monkeypatch.setattr(
            chipzen.bigbadbots, "time", types.SimpleNamespace(monotonic=lambda: self.now)
        )


def _config(rule_set_id: str = "bigbadbots-1.2", **changes) -> dict:
    return {**_game_config(), "rule_set_id": rule_set_id, **changes}


def _learned(config: dict, bot: Recorder | None = None) -> Recorder:
    bot = bot or Recorder()
    bot.on_match_start({"game_config": config})
    return bot


def _clock(bot: Recorder, timeout_ms: int) -> FightClock | None:
    bot.decide(parse_bigbadbots_turn_request(_fight(timeout_ms=timeout_ms)))
    return bot.states[-1].clock


# ---------------------------------------------------------------------------
# game_config.response_clock
# ---------------------------------------------------------------------------


def test_the_response_clock_is_parsed():
    config = BigBadBotsGameConfig.from_dict(_config(response_clock=D20))
    assert config.response_clock == ResponseClock(250, 3000, "match")
    assert config.response_clock.to_dict() == D20
    assert config.to_dict()["response_clock"] == D20


def test_no_response_clock_is_none():
    raw = _config()
    del raw["response_clock"]
    config = BigBadBotsGameConfig.from_dict(raw)
    assert config.response_clock is None
    assert config.to_dict() == raw
    assert BigBadBotsGameConfig.from_dict({**raw, "response_clock": None}).response_clock is None


MALFORMED = [
    250,
    [],
    {},
    {**D20, "deadline_ms": "250"},
    {**D20, "deadline_ms": 250.5},
    {**D20, "time_bank_ms": True},
    {**D20, "bank_scope": 1},
    {**D20, "deadline_ms": 0},
    {**D20, "deadline_ms": -250},
    {**D20, "time_bank_ms": -1},
]


@pytest.mark.parametrize("clock", MALFORMED)
def test_a_malformed_response_clock_fails_the_parser_but_not_the_match(clock, caplog):
    raw = _config(response_clock=clock)
    with pytest.raises(StateParseError, match="response_clock"):
        BigBadBotsGameConfig.from_dict(raw)

    with caplog.at_level(logging.WARNING, logger="chipzen"):
        bot = _learned(raw)
    assert "response_clock could not be read" in caplog.text
    assert bot.game_config.response_clock is None
    assert bot.rules.id == "bigbadbots-1.2"
    assert _clock(bot, 3100) == FightClock(window_ms=100, my_bank_ms=3000)


def test_another_problem_next_to_a_malformed_clock_is_still_reported():
    raw = _config(response_clock=7)
    del raw["rule_set"]
    with pytest.raises(StateParseError, match="rule_set"):
        _learned(raw)


# ---------------------------------------------------------------------------
# state.clock
# ---------------------------------------------------------------------------


def test_the_platforms_window_gives_the_bank_not_the_rule_sets():
    bot = _learned(_config(response_clock=D20))
    assert bot.rules.deadline.deadline_ms == 100
    assert _clock(bot, 3250) == FightClock(window_ms=250, my_bank_ms=3000)


def test_without_a_response_clock_the_rule_sets_window_is_used():
    raw = _config()
    del raw["response_clock"]
    assert _clock(_learned(raw), 1600) == FightClock(window_ms=100, my_bank_ms=1500)


@pytest.mark.parametrize(("timeout_ms", "bank"), [(251, 1), (250, 0), (249, 0), (1, 0)])
def test_the_last_of_the_bank(timeout_ms, bank):
    clock = _clock(_learned(_config(response_clock=D20)), timeout_ms)
    assert clock == FightClock(window_ms=250, my_bank_ms=bank)


def test_the_clock_does_not_need_a_readable_rule_set():
    raw = copy.deepcopy(_config(response_clock=D20))
    del raw["rule_set"]["arena"]
    bot = _learned(raw)
    assert bot.rules is None
    assert _clock(bot, 300) == FightClock(window_ms=250, my_bank_ms=50)


def test_nothing_known_is_none():
    assert _clock(Recorder(), 3250) is None
    assert _clock(_learned(_config(), NoSuper()), 3250) is None


def _keeps(**attributes) -> Recorder:
    """A bot that skips ``super()`` and keeps ``attributes`` of its own."""

    class Own(Recorder):
        def on_match_start(self, match_info):
            for name, value in attributes.items():
                setattr(self, name, value)

    return Own()


RAW = _config(response_clock=D20)


@pytest.mark.parametrize(
    "attributes",
    [
        {"game_config": RAW},
        {"rules": RAW["rule_set"]},
        {"game_config": RAW, "rules": RAW["rule_set"]},
        {"game_config": "bigbadbots-1.2", "rules": 7},
        {"game_config": BigBadBotsGameConfig("bigbadbots", "x", 2, {}, response_clock=D20)},
        {
            "game_config": BigBadBotsGameConfig(
                "bigbadbots", "x", 2, {}, response_clock=ResponseClock("250", 0, "match")
            )
        },
    ],
)
async def test_what_a_bot_keeps_of_its_own_never_costs_a_tick(attributes):
    bot = _keeps(**attributes)
    ws, _ = await _play(bot, _bbb_session(_fight()), safe_mode=False)
    assert _sent_actions(ws) == ["block"]
    assert bot.states[0].clock is None


async def test_the_names_the_sdk_uses_are_free_for_a_bot():
    class Named(Recorder):
        _fight_clock = 3
        _read_game_config = "mine"

    bot = Named()
    ws, _ = await _play(bot, _bbb_session(_fight()), safe_mode=False)
    assert _sent_actions(ws) == ["block"]
    assert bot.states[0].clock.window_ms == 250


async def test_a_match_fills_in_the_clock_in_the_fight_only():
    bot = Recorder()
    await _play(bot, _bbb_session(*(_request(call) for call in CALLS)))
    assert [s.clock is None for s in bot.states] == [True, True, True, False]
    fight = bot.states[-1]
    assert fight.clock.window_ms == 250
    assert fight.clock.my_bank_ms == fight.timeout_ms - 250


def test_the_clock_and_the_arrival_are_not_part_of_equality_or_the_wire_state():
    request = _fight()
    plain = parse_bigbadbots_turn_request(request)
    filled = dataclasses.replace(plain, clock=FightClock(250, 3000), _arrived_at=1.0)
    assert filled == plain
    assert filled.to_state() == request["state"]
    assert "clock" not in repr(filled) and "arrived" not in repr(filled)


# ---------------------------------------------------------------------------
# state.time_left_ms()
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("call", CALLS)
def test_time_left_counts_down_and_never_goes_below_zero(call, monkeypatch):
    clock = FakeTime(monkeypatch)
    state = parse_bigbadbots_turn_request(_request(call, timeout_ms=1000))
    assert state.time_left_ms() == 1000
    clock.now += 0.25
    assert state.time_left_ms() == 750
    assert dataclasses.replace(state, seat=0).time_left_ms() == 750
    clock.now += 0.7495
    assert state.time_left_ms() == 0
    clock.now += 60
    assert state.time_left_ms() == 0


async def test_time_left_counts_from_the_arrival_not_from_the_call():
    class SlowHook(Recorder):
        def on_reconnected(self, message):
            time.sleep(0.05)
            super().on_reconnected(message)

    bot = SlowHook()
    reconnected = {
        "type": "reconnected",
        "game_config": _game_config(),
        "pending_request": _fight(timeout_ms=1000),
    }
    await _play(bot, [_server_hello(_descriptor()), reconnected, _match_end()])
    assert 0 < bot.left[0] <= 950


async def test_a_request_sent_again_counts_from_its_new_arrival():
    """The client was restarted: it has no kept answer, and the bot is asked again."""
    bot, request = Recorder(), _fight(timeout_ms=400)
    await _play(bot, _bbb_session(request)[:-1])
    await asyncio.sleep(0.15)
    reconnected = {
        "type": "reconnected",
        "game_config": _game_config(),
        "pending_request": request,
    }
    await _play(bot, [_server_hello(_descriptor()), reconnected, _match_end()])
    assert [state.request_id for state in bot.states] == [request["request_id"]] * 2
    assert 250 < bot.left[1] <= 400


# ---------------------------------------------------------------------------
# The example in DEV-MANUAL section 10.3
# ---------------------------------------------------------------------------


def _with_moves() -> dict:
    """The published example's rule set, with a table of moves."""
    raw = copy.deepcopy(_config(response_clock=D20))
    raw["rule_set"]["moves"] = RULE_SET["moves"]
    return raw


def _planner() -> type[BigBadBotsBot]:
    blocks = re.findall(r"```python\n(.*?)```", MANUAL.read_text("utf-8"), re.DOTALL)
    (code,) = [block for block in blocks if "class Planner(" in block]
    names: dict = {}
    exec(code, names)  # noqa: S102 - the manual's own example
    return names["Planner"]


async def test_the_manuals_example_plays_and_passes_validate():
    start = _match_start()
    start["game_config"] = _with_moves()
    bot = _planner()()
    near = _fight(timeout_ms=3250, distance=1.2)
    far = _fight(tick=22, timeout_ms=3250, distance=9.0)
    frames = [_server_hello(_descriptor()), start, near, far, _match_end()]
    ws, _ = await _play(bot, frames, safe_mode=False)
    assert bot.attacks[0][0] == "uppercut"  # the hardest hit of the table
    assert _sent_actions(ws)[0] in {name for name, _ in bot.attacks}
    assert _sent_actions(ws)[1] == "block"
    assert {r[0] for r in run_bigbadbots_checks(_planner()())} == {"pass"}


def test_the_manuals_example_stops_inside_the_window(monkeypatch):
    clock = FakeTime(monkeypatch)
    bot = _planner()()
    bot.on_match_start({"game_config": _with_moves()})
    bot.attacks = bot.attacks * 100
    tried = []

    def score(state, move):
        tried.append(move)
        clock.now += 0.02
        return 1.0

    bot.score = score
    bot.decide(parse_bigbadbots_turn_request(_fight(timeout_ms=3250)))
    assert len(tried) == 7  # 7 x 20 ms: the first check past 125 of the 250 ms
