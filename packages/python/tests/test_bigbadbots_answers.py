"""What the client does with an answer that does not have the shape of one.

The platform does not ask again after a malformed Big Bad Bots answer, so the
SDK sends the protocol's default for the call instead. A well-shaped answer that
is not legal goes out as it is: the platform corrects it.
"""

from __future__ import annotations

import enum
import math

import pytest

from chipzen import Action, BigBadBotsBot
from chipzen.client import BotDecisionError
from tests.test_bigbadbots_bot import (
    ScriptedFighter,
    _bbb_session,
    _fight,
    _play,
    _raise,
    _request,
)

DEFAULTS = {
    "choose_body": {"body": "warden"},  # the first on the offer
    "bid": {"amount": 0},
    "fit": {"fit": {}},
}


class Answers(BigBadBotsBot):
    """Gives the same answer to every call, once it has blocked for one tick."""

    def __init__(self, make) -> None:
        self.make = make
        self.ticks = 0

    def choose_body(self, state):
        return self.make()

    bid = fit = choose_body

    def act(self, state):
        self.ticks += 1
        return Action.act("block") if self.ticks == 1 else self.make()


def _changed(action: Action, **params) -> Action:
    action.params.update(params)
    return action


def _params(call: str, params) -> object:
    return lambda: Action(action=call, params=params)


class _OwnWire(Action):
    def to_wire(self) -> dict:
        return {"action": "punch_high", "params": {}, "speed": 2}


class _BrokenWire(Action):
    def to_wire(self) -> dict:
        raise RuntimeError("bug")


class _Move(str, enum.Enum):
    THROW = "throw"


MALFORMED = {
    "act None": ("act", lambda: None),
    "act a string": ("act", lambda: "block"),
    "act a dict": ("act", lambda: {"action": "block"}),
    "act a poker action": ("act", Action.fold),
    "act another call": ("act", lambda: Action.bid(5)),
    "act unknown, by the factory": ("act", lambda: Action.act("jump")),
    "act unknown, by hand": ("act", lambda: Action(action="jump")),
    "act a number for a name": ("act", lambda: Action(action=5)),
    "act a list for a name": ("act", lambda: Action(action=["block"])),
    "act extra params": ("act", _params("punch_high", {"power": 2})),
    "act params changed later": ("act", lambda: _changed(Action.act("punch_high"), power=2)),
    "act params a string": ("act", _params("punch_high", "abc")),
    "act params a list": ("act", _params("punch_high", [1])),
    "act to_wire raises": ("act", lambda: _BrokenWire(action="punch_high")),
    "bid None": ("bid", lambda: None),
    "bid a bare number": ("bid", lambda: 5),
    "bid a fight action": ("bid", lambda: Action.act("block")),
    "bid 12.0 by the factory": ("bid", lambda: Action.bid(12.0)),
    "bid '5' by the factory": ("bid", lambda: Action.bid("5")),
    "bid no params": ("bid", lambda: Action(action="bid")),
    "bid amount in the wrong field": ("bid", lambda: Action(action="bid", amount=5)),
    "bid extra params": ("bid", _params("bid", {"amount": 5, "lot": 1})),
    "bid 12.0": ("bid", _params("bid", {"amount": 12.0})),
    "bid '5'": ("bid", _params("bid", {"amount": "5"})),
    "bid true": ("bid", _params("bid", {"amount": True})),
    "bid null": ("bid", _params("bid", {"amount": None})),
    "bid NaN": ("bid", _params("bid", {"amount": math.nan})),
    "bid infinity": ("bid", _params("bid", {"amount": math.inf})),
    "bid past 64 bits": ("bid", lambda: Action.bid(2**63)),
    "bid of 5000 digits": ("bid", lambda: Action.bid(10**5000)),
    "bid changed later": ("bid", lambda: _changed(Action.bid(5), amount=5.5)),
    "bid not JSON": ("bid", _params("bid", {"amount": object()})),
    "choose_body None": ("choose_body", lambda: None),
    "choose_body no params": ("choose_body", lambda: Action(action="choose_body")),
    "choose_body null": ("choose_body", _params("choose_body", {"body": None})),
    "choose_body a number": ("choose_body", _params("choose_body", {"body": 3})),
    "choose_body extra params": (
        "choose_body",
        _params("choose_body", {"body": "golem", "colour": "red"}),
    ),
    "choose_body too long": ("choose_body", lambda: Action.choose_body("g" * 65)),
    "fit None": ("fit", lambda: None),
    "fit odd key, by the factory": ("fit", lambda: Action.fit({"arms": "capacitor"})),
    "fit no params": ("fit", lambda: Action(action="fit")),
    "fit without the inner object": ("fit", _params("fit", {"0": "capacitor"})),
    "fit null": ("fit", _params("fit", {"fit": None})),
    "fit a list": ("fit", _params("fit", {"fit": ["capacitor"]})),
    "fit a nested value": ("fit", _params("fit", {"fit": {"0": {"id": "capacitor"}}})),
    "fit a tuple key": ("fit", _params("fit", {"fit": {(0, 1): "capacitor"}})),
    "fit 65 entries": ("fit", lambda: Action.fit({i: "a" for i in range(65)})),
    "fit past the message limit": ("fit", lambda: Action.fit({i: "a" * 64 for i in range(60)})),
}

#: Well-shaped, or read by today's server, and what goes out.
KEPT = {
    "act by hand": ("act", lambda: Action(action="punch_high"), {}),
    "act an amount nobody reads": ("act", lambda: Action(action="punch_high", amount=3), {}),
    "act an extra field, left out": ("act", lambda: _OwnWire(action="punch_high"), {}),
    "act a string enum": ("act", lambda: Action.act(_Move.THROW), {}),
    "bid too high": ("bid", lambda: Action.bid(10**9), {"amount": 10**9}),
    "bid below zero": ("bid", lambda: Action.bid(-5), {"amount": -5}),
    "bid the largest": ("bid", lambda: Action.bid(2**63 - 1), {"amount": 2**63 - 1}),
    "choose_body not on the offer": (
        "choose_body",
        lambda: Action.choose_body("nobody"),
        {"body": "nobody"},
    ),
    "choose_body None by the factory": (
        "choose_body",
        lambda: Action.choose_body(None),
        {"body": "None"},
    ),
    "fit a slot that does not exist": (
        "fit",
        lambda: Action.fit({0: "capacitor", 42: "capacitor"}),
        {"fit": {"0": "capacitor", "42": "capacitor"}},
    ),
    "fit number keys, by hand": (
        "fit",
        _params("fit", {"fit": {0: "capacitor"}}),
        {"fit": {"0": "capacitor"}},
    ),
    "fit one odd part": (
        "fit",
        lambda: Action.fit({0: "capacitor", 1: None}),
        {"fit": {"0": "capacitor", "1": "None"}},
    ),
    **{
        f"fit a good part beside {part}": (
            "fit",
            _params("fit", {"fit": {"0": "capacitor", "1": part}}),
            {"fit": {"0": "capacitor", "1": part}},
        )
        for part in (None, True, 7, 1.5)
    },
    "fit close to the message limit": (
        "fit",
        lambda: Action.fit({i: "a" * 64 for i in range(50)}),
        {"fit": {str(i): "a" * 64 for i in range(50)}},
    ),
    "fit a leading zero": (
        "fit",
        _params("fit", {"fit": {"00": "capacitor"}}),
        {"fit": {"00": "capacitor"}},
    ),
}


def _turns(call: str) -> list[dict]:
    return [_fight(tick=21), _fight(tick=22)] if call == "act" else [_request(call)]


@pytest.mark.parametrize("name", MALFORMED)
async def test_a_malformed_answer_is_replaced_by_the_default(name, capsys):
    call, make = MALFORMED[name]
    ws, end = await _play(Answers(make), _bbb_session(*_turns(call)))
    assert end is not None
    answer = ws.of_type("turn_action")[-1]
    if call == "act":  # the block of the tick before, not idle
        assert (answer["action"], answer["params"]) == ("block", {})
    else:
        assert (answer["action"], answer["params"]) == (call, DEFAULTS[call])
    assert "your bot's answer was replaced: decide() " in capsys.readouterr().err


@pytest.mark.parametrize("name", KEPT)
async def test_an_answer_the_platform_reads_goes_out_as_it_is(name, capsys):
    call, make, params = KEPT[name]
    ws, _ = await _play(Answers(make), _bbb_session(*_turns(call)))
    answer = ws.of_type("turn_action")[-1]
    assert answer["params"] == params
    assert "speed" not in answer
    assert answer["action"] == (make().action if call == "act" else call)
    assert "was replaced" not in capsys.readouterr().err


@pytest.mark.parametrize("name", ["bid 12.0", "bid NaN", "act extra params", "act to_wire raises"])
async def test_a_malformed_answer_is_terminal_without_safe_mode(name):
    call, make = MALFORMED[name]
    with pytest.raises(BotDecisionError, match="returned"):
        await _play(Answers(make), _bbb_session(*_turns(call)), safe_mode=False)


async def test_a_to_wire_that_raises_is_named_in_the_log(capsys):
    call, make = MALFORMED["act to_wire raises"]
    await _play(Answers(make), _bbb_session(*_turns(call)))
    assert "to_wire() raised RuntimeError: bug" in capsys.readouterr().err


async def test_an_action_the_bot_changes_after_it_answered_stays_as_it_was():
    """The kept answer is the SDK's own copy."""
    from chipzen.client import _StepSeat

    action = Action.fit({0: "capacitor"})
    seat = _StepSeat()
    session = _bbb_session(_request("fit"))
    first, _ = await _play(Answers(lambda: action), session[:-1], seat=seat)
    action.params["fit"]["0"] = 5
    second, _ = await _play(Answers(_raise), [session[0], *session[3:]], seat=seat)
    assert second.of_type("turn_action") == first.of_type("turn_action")
    assert first.of_type("turn_action")[0]["params"] == {"fit": {"0": "capacitor"}}


# ---------------------------------------------------------------------------
# action_rejected: the default comes from the tick before
# ---------------------------------------------------------------------------


def _rejected(tick: int) -> dict:
    return {"type": "action_rejected", "request_id": f"req_r1_t{tick}", "remaining_ms": 900}


def _plan(**moves: str) -> ScriptedFighter:
    """Plays ``t21="block"`` at tick 21, and raises where there is no move."""

    def act(state):
        move = moves.get(f"t{state.tick}")
        return Action.act(move) if move else _raise(state)

    return ScriptedFighter(act)


async def _answers(bot, *turns: dict, **kwargs) -> list[str]:
    ws, _ = await _play(bot, _bbb_session(*turns), **kwargs)
    return [a["action"] for a in ws.of_type("turn_action")]


async def test_the_default_after_a_rejection_repeats_the_tick_before():
    bot = _plan(t21="block", t22="punch_high")
    turns = [_fight(21), _fight(22), _rejected(22), _fight(23)]
    # Tick 23 gets the default too: it repeats the block sent after the rejection.
    assert await _answers(bot, *turns) == ["block", "punch_high", "block", "block"]


async def test_a_rejected_step_is_not_repeated():
    bot = _plan(t21="punch_high", t22="move_in")
    turns = [_fight(21), _fight(22), _rejected(22), _fight(23)]
    assert await _answers(bot, *turns) == ["punch_high", "move_in", "idle", "idle"]


async def test_the_tick_before_is_the_action_as_applied():
    applied = {"type": "turn_result", "details": {"phase": "fight", "round": 1, "action": "idle"}}
    bot = _plan(t21="block", t22="punch_high")
    turns = [_fight(21), applied, _fight(22), _rejected(22)]
    assert await _answers(bot, *turns) == ["block", "punch_high", "idle"]


async def test_a_rejection_does_not_repeat_the_round_before():
    bot = _plan(t21="block", t22="punch_high")
    request = _fight(22, round_number=2)
    rejection = {**_rejected(22), "request_id": request["request_id"]}
    assert await _answers(bot, _fight(21), request, rejection) == ["block", "punch_high", "idle"]


async def test_a_rejection_after_a_new_connection_repeats_the_tick_before():
    from chipzen.client import _StepSeat

    seat = _StepSeat()
    bot = _plan(t21="block", t22="punch_high")
    session = _bbb_session(_fight(21), _fight(22))
    await _play(bot, session[:-1], seat=seat)
    ws, _ = await _play(bot, [session[0], _fight(22), _rejected(22), session[-1]], seat=seat)
    assert [a["action"] for a in ws.of_type("turn_action")] == ["punch_high", "block"]
    assert bot.act_calls == 2
