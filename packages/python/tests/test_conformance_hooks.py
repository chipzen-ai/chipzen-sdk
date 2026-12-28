"""``validate --check-connectivity`` warns about a hook that raises an error."""

import functools

import pytest

from chipzen import Action, Bot
from chipzen.conformance import SCENARIOS, run_conformance_checks


class Caller(Bot):
    def decide(self, state):
        return Action.call() if "call" in state.valid_actions else Action.check()


def _warnings(bot):
    """The messages of the ``hooks`` warnings; the scenarios themselves must pass."""
    results = run_conformance_checks(bot)
    assert [r.name for r in results[: len(SCENARIOS)]] == [name for name, _ in SCENARIOS]
    assert all(r.severity == "pass" for r in results[: len(SCENARIOS)])
    extra = results[len(SCENARIOS) :]
    assert all((r.severity, r.name) == ("warn", "hooks") for r in extra)
    return [r.message for r in extra]


def _unwrapped(hook):
    return lambda *args: hook(*args)


def _wrapped(hook):
    return functools.wraps(hook)(_unwrapped(hook))


@pytest.mark.parametrize("decorator", [lambda hook: hook, _wrapped, _unwrapped])
def test_a_bot_that_needs_the_seat_in_the_details_gets_one_warning(decorator):
    class SeatFromDetails(Caller):
        @decorator
        def on_turn_result(self, message):
            message["details"]["seat"]

    [message] = _warnings(SeatFromDetails())
    assert message.startswith("on_turn_result() raised KeyError: 'seat'. In a match")
    assert message.endswith("Who acted is message['seat'], not in the details")


@pytest.mark.parametrize(
    "hook",
    [
        "on_match_start",
        "on_round_start",
        "on_turn_result",
        "on_phase_change",
        "on_round_result",
        "on_decision_latency",
        "on_match_end",
    ],
)
def test_an_error_in_any_hook_is_named(hook):
    def broken(self, message):
        raise RuntimeError("one\n two.")

    [message] = _warnings(type("Broken", (Caller,), {hook: broken})())
    assert message.startswith(f"{hook}() raised RuntimeError: one two. In a match")
    assert ("message['seat']" in message) == (hook == "on_turn_result")


def test_an_error_without_a_text_and_two_different_errors():
    class Broken(Caller):
        def on_round_start(self):
            pass

        def on_match_end(self, message):
            raise ValueError

    arguments, empty = _warnings(Broken())
    assert arguments.startswith("on_round_start() raised TypeError: ")
    assert empty.startswith("on_match_end() raised ValueError. In a match")


def test_an_error_only_after_the_bots_own_action_is_found():
    class OwnActions(Caller):
        def on_match_start(self, message):
            self.seat = message["your_seat"]

        def on_turn_result(self, message):
            if message["seat"] == self.seat:
                message["details"]["own"]
            else:
                message["details"]["opponents"]

    assert [m.split(". ")[0] for m in _warnings(OwnActions())] == [
        "on_turn_result() raised KeyError: 'own'",
        "on_turn_result() raised KeyError: 'opponents'",
    ]


def test_an_async_hook_never_runs():
    class Async(Caller):
        async def on_turn_result(self, message):
            pass

    [message] = _warnings(Async())
    assert message == (
        "on_turn_result() is async, so it never runs: the SDK calls hooks without await. "
        "Remove async"
    )


def test_at_most_three_different_errors_of_one_hook_are_shown():
    class Varying(Caller):
        calls = 0

        def on_turn_result(self, message):
            self.calls += 1
            raise RuntimeError(f"call {self.calls}")

    assert [m.split(". ")[0][-6:] for m in _warnings(Varying())] == ["call 1", "call 2", "call 3"]


class AverageLatency(Caller):
    def on_match_start(self, message):
        self.latencies = []

    def on_decision_latency(self, ms):
        self.latencies.append(ms)

    def on_match_end(self, message):
        self.average = sum(self.latencies) / len(self.latencies)


class LastPot(Caller):
    def on_match_start(self, message):
        self.last_state = None

    def decide(self, state):
        self.last_state = state
        return super().decide(state)

    def on_match_end(self, message):
        self.pot = self.last_state.pot


class StackDepth(Caller):
    def on_match_start(self, message):
        config = message["game_config"]
        self.style = {100: "deep", 50: "middle"}[config["starting_stack"] // config["big_blind"]]


class PotOdds(Caller):
    def on_turn_result(self, message):
        details = message["details"]
        self.depth = (
            min(details["stacks"]) / details["pot"],
            details["pot"] / min(details["stacks"]),
        )


class CrashesInDecide(Caller):
    def decide(self, state):
        raise RuntimeError("boom")


@pytest.mark.parametrize(
    "bot", [Caller, AverageLatency, LastPot, StackDepth, PotOdds, CrashesInDecide]
)
def test_a_bot_whose_hooks_work_in_a_match_gets_no_warning(bot):
    assert _warnings(bot()) == []
