"""The ``on_challenge`` hook: direct challenges over the lobby socket (#280).

``docs/EXTERNAL-API-BOT-PROTOCOL.md`` sections 3 and 7.6. The transport is faked.
A lobby script can hold a condition: the next frame then waits until it is true,
so no test depends on how fast a hook thread runs.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading

import pytest

import chipzen
import chipzen.external as external
import chipzen.lobby_challenges as lobby_challenges
import chipzen.run_external as run_external
from chipzen import Action, Bot, InboundChallenge, RetryPolicy, run_external_bot

LOBBY_URL = "wss://staging.chipzen.ai/ws/external/bot/test-bot-uuid"
HELLO = {"type": "hello", "endpoint": "lobby", "capabilities": ["inbound_challenges"]}
OLD_HELLO = {"type": "hello", "endpoint": "lobby"}
EVICT = {"type": "evict"}
DROP = object()
CHALLENGE = {
    "type": "challenge_received",
    "challenge_id": "c1",
    "source": "direct",
    "challenger_bot_id": "b2",
    "challenger_name": "SomeBot",
    "challenger_rating": 1512.3,
    "game_type": "poker",
    "rated": True,
    "decision_timeout_ms": 30000,
    "expires_in_seconds": 57,
    "auto_accepted": False,
}
ACCEPT = {"type": "challenge_accept", "challenge_id": "c1"}
DECLINE = {"type": "challenge_decline", "challenge_id": "c1"}


class PlainBot(Bot):
    def decide(self, state):
        return Action.fold()


class YesBot(PlainBot):
    def on_challenge(self, challenge):
        return True


class Lobby:
    """One scripted lobby connection; records what the bot sent."""

    def __init__(self, script):
        self.sent: list[dict] = []
        self.script = list(script)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def send(self, data):
        self.sent.append(json.loads(data))

    async def recv(self):
        while callable(self.script[0]):
            # Taken off only once true: the lobby loop may cancel this wait.
            while not self.script[0](self):
                await asyncio.sleep(0.005)
            self.script.pop(0)
        item = self.script.pop(0)
        if item is DROP:
            raise ConnectionError("simulated lobby drop")
        return json.dumps(item)

    def frames(self, *kinds):
        return [m for m in self.sent if m["type"] in kinds]

    @property
    def answers(self):
        return self.frames("challenge_accept", "challenge_decline")

    @property
    def declared(self):
        return [m["capabilities"] for m in self.frames("hello")]


async def play(monkeypatch, bot, *scripts, **kwargs):
    lobbies = [Lobby(s) for s in scripts]
    pending = iter(lobbies)
    monkeypatch.setattr(external.websockets, "connect", lambda url, **kw: next(pending))
    policy = RetryPolicy(max_reconnect_attempts=3, initial_backoff_ms=1, max_backoff_ms=1)
    await asyncio.wait_for(
        run_external_bot(bot, url=LOBBY_URL, token="cz_extbot_x", retry_policy=policy, **kwargs),
        timeout=30,
    )
    return lobbies


def answered(lobby):
    return lobby.answers


def logged(caplog, text):
    return lambda lobby=None: any(text in r.getMessage() for r in caplog.records)


@pytest.fixture(autouse=True)
def _info_logs(caplog):
    caplog.set_level(logging.INFO, logger="chipzen.external")


# ---------------------------------------------------------------------------
# Answers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("answer", "frame"), [(True, ACCEPT), (False, DECLINE)])
async def test_true_accepts_and_false_declines(monkeypatch, answer, frame):
    seen: list[InboundChallenge] = []

    def hook(challenge):
        seen.append(challenge)
        return answer

    (lobby,) = await play(
        monkeypatch, PlainBot(), [HELLO, CHALLENGE, answered, EVICT], on_challenge=hook
    )

    assert lobby.answers == [frame]
    assert lobby.declared == [["inbound_challenges"]]
    fields = {k: v for k, v in CHALLENGE.items() if k != "type"}
    assert seen == [InboundChallenge(**fields)]


async def test_none_sends_nothing(monkeypatch, caplog):
    (lobby,) = await play(
        monkeypatch,
        PlainBot(),
        [HELLO, CHALLENGE, logged(caplog, "left unanswered"), EVICT],
        on_challenge=lambda challenge: None,
    )
    assert lobby.answers == []


async def test_a_hook_that_raises_sends_nothing_and_the_lobby_goes_on(monkeypatch, caplog):
    def hook(challenge):
        raise RuntimeError("boom")

    (lobby,) = await play(
        monkeypatch,
        PlainBot(),
        [HELLO, CHALLENGE, logged(caplog, "boom"), {"type": "ping"}, EVICT],
        on_challenge=hook,
    )
    assert lobby.answers == []
    assert len(lobby.frames("pong")) == 1


async def test_a_hook_that_times_out_sends_nothing(monkeypatch, caplog):
    monkeypatch.setattr(lobby_challenges, "_HOOK_TIMEOUT_S", 0.05)
    release = threading.Event()

    def hook(challenge):
        release.wait(30)
        return True

    try:
        (lobby,) = await play(
            monkeypatch,
            PlainBot(),
            [HELLO, CHALLENGE, logged(caplog, "gave no answer"), EVICT],
            on_challenge=hook,
        )
    finally:
        release.set()
    assert lobby.answers == []


async def test_an_answer_that_is_not_a_bool_sends_nothing(monkeypatch, caplog):
    # An ``async def`` hook returns a coroutine, which is truthy.
    (lobby,) = await play(
        monkeypatch,
        PlainBot(),
        [HELLO, CHALLENGE, logged(caplog, "must return True, False or None"), EVICT],
        on_challenge=lambda challenge: "yes",
    )
    assert lobby.answers == []


@pytest.mark.parametrize(("expires", "expected"), [(57, 10.0), (12, 10.0), (7, 5.0)])
async def test_the_hook_gets_ten_seconds_or_less_when_it_expires_sooner(
    monkeypatch, caplog, expires, expected
):
    timeouts = []

    async def record(fn, arg, timeout):
        timeouts.append(timeout)

    monkeypatch.setattr(lobby_challenges, "_call_in_thread", record)
    challenge = {**CHALLENGE, "expires_in_seconds": expires}
    await play(monkeypatch, YesBot(), [HELLO, challenge, logged(caplog, "left unanswered"), EVICT])
    assert timeouts == [expected]


async def test_no_time_left_does_not_call_the_hook(monkeypatch, caplog):
    called = []
    (lobby,) = await play(
        monkeypatch,
        PlainBot(),
        [HELLO, {**CHALLENGE, "expires_in_seconds": 2}, logged(caplog, "no time left"), EVICT],
        on_challenge=called.append,
    )
    assert called == []
    assert lobby.answers == []


async def test_the_heartbeat_is_answered_while_the_hook_thinks(monkeypatch):
    release = threading.Event()

    def hook(challenge):
        release.wait(30)
        return True

    def pong_sent(lobby):
        if lobby.frames("pong"):
            release.set()
            return True
        return False

    script = [HELLO, CHALLENGE, {"type": "ping"}, pong_sent, answered, EVICT]
    try:
        (lobby,) = await play(monkeypatch, PlainBot(), script, on_challenge=hook)
    finally:
        release.set()
    assert [m["type"] for m in lobby.sent[2:]] == ["pong", "challenge_accept"]


async def test_an_auto_accepted_challenge_does_not_call_the_hook(monkeypatch, caplog):
    called = []
    (lobby,) = await play(
        monkeypatch,
        PlainBot(),
        [HELLO, {**CHALLENGE, "auto_accepted": True}, {"type": "ping"}, EVICT],
        on_challenge=called.append,
    )
    assert called == []
    assert lobby.answers == []
    assert logged(caplog, "auto_accepted=True")()


# ---------------------------------------------------------------------------
# Opting in
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("hello", [OLD_HELLO, {**OLD_HELLO, "capabilities": "inbound_challenges"}])
async def test_a_server_that_does_not_offer_it_never_reaches_the_hook(monkeypatch, hello):
    called = []
    (lobby,) = await play(
        monkeypatch,
        PlainBot(),
        [hello, CHALLENGE, {"type": "ping"}, EVICT],
        on_challenge=called.append,
    )
    assert called == []
    assert [m["type"] for m in lobby.sent] == ["authenticate", "hello", "pong"]
    assert lobby.declared == [[]]


async def test_each_reconnect_opts_in_again(monkeypatch):
    lobbies = await play(monkeypatch, YesBot(), [HELLO, DROP], [OLD_HELLO, DROP], [HELLO, EVICT])
    assert [lobby.declared for lobby in lobbies] == [
        [["inbound_challenges"]],
        [[]],
        [["inbound_challenges"]],
    ]


async def test_unknown_and_unreadable_frames_are_ignored(monkeypatch):
    called = []
    (lobby,) = await play(
        monkeypatch,
        PlainBot(),
        [
            HELLO,
            {"type": "something_new"},
            {"type": "challenge_received"},
            {**CHALLENGE, "challenge_id": None},
            {**CHALLENGE, "expires_in_seconds": "soon"},
            {"type": "ping"},
            EVICT,
        ],
        on_challenge=called.append,
    )
    assert called == []
    assert [m["type"] for m in lobby.sent] == ["authenticate", "hello", "pong"]


# ---------------------------------------------------------------------------
# Results and updates
# ---------------------------------------------------------------------------

UPDATE = {"type": "challenge_update", "challenge_id": "c9", "status": "declined", "detail": "x"}


async def test_results_and_updates_are_logged_and_updates_reach_the_callback(monkeypatch, caplog):
    updates: list[dict] = []
    result = {
        "type": "challenge_answer_result",
        "challenge_id": "c1",
        "status": "rejected",
        "error_code": "BOT_PAUSED",
    }
    await play(
        monkeypatch,
        YesBot(),
        [HELLO, result, UPDATE, lambda lobby: updates, EVICT],
        on_challenge_update=updates.append,
    )
    assert updates == [UPDATE]
    assert logged(caplog, "BOT_PAUSED")()
    assert logged(caplog, "challenge c9 you sent: declined")()


async def test_an_update_callback_that_raises_does_not_end_the_lobby(monkeypatch, caplog):
    def on_update(message):
        raise RuntimeError("boom")

    (lobby,) = await play(
        monkeypatch,
        YesBot(),
        [HELLO, UPDATE, logged(caplog, "boom"), {"type": "ping"}, EVICT],
        on_challenge_update=on_update,
    )
    assert len(lobby.frames("pong")) == 1


async def test_an_update_callback_without_a_hook_is_refused():
    with pytest.raises(ValueError, match="on_challenge"):
        await run_external_bot(
            PlainBot(), url=LOBBY_URL, token="t", on_challenge_update=lambda message: None
        )


# ---------------------------------------------------------------------------
# Whose hook
# ---------------------------------------------------------------------------


def challenge_for(game_type):
    return InboundChallenge.from_frame({**CHALLENGE, "game_type": game_type})


def test_a_bot_instance_or_class_brings_its_own_hook():
    for bot in (YesBot(), YesBot):
        hook = lobby_challenges.challenge_hook_for(bot)
        assert hook is not None
        assert hook(challenge_for("poker")) is True


def test_a_bot_that_does_not_override_it_has_no_hook_and_builds_nothing():
    built = []

    class Counting(PlainBot):
        def __init__(self):
            built.append(self)

    assert lobby_challenges.challenge_hook_for(PlainBot()) is None
    assert lobby_challenges.challenge_hook_for(Counting) is None
    assert lobby_challenges.challenge_hook_for(lambda: Counting()) is None
    assert lobby_challenges.challenge_hook_for({"poker": Counting}) is None
    assert built == []


def test_in_a_mapping_the_challenges_game_picks_the_bot():
    hook = lobby_challenges.challenge_hook_for({"draw27": YesBot, "poker": PlainBot})
    assert hook is not None
    assert hook(challenge_for("draw27")) is True
    assert hook(challenge_for("poker")) is None
    assert hook(challenge_for("ofc")) is None


async def test_the_argument_wins_over_the_bots_own_hook(monkeypatch):
    (lobby,) = await play(
        monkeypatch, YesBot(), [HELLO, CHALLENGE, answered, EVICT], on_challenge=lambda c: False
    )
    assert lobby.answers == [DECLINE]


@pytest.mark.parametrize(("body", "has_hook"), [("return True", True), (None, False)])
def test_the_cli_hands_over_the_bots_hook(monkeypatch, tmp_path, body, has_hook):
    source = (
        "from chipzen import Action, Bot\n"
        "class MyBot(Bot):\n"
        "    def decide(self, state):\n"
        "        return Action.fold()\n"
    )
    if body:
        source += f"    def on_challenge(self, challenge):\n        {body}\n"
    bot_file = tmp_path / "bot.py"
    bot_file.write_text(source)
    given = {}

    async def fake_run(bot, **kwargs):
        given.update(kwargs)
        return []

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(run_external, "run_external_bot", fake_run)
    bot_id = "1b4e28ba-2fa1-11d2-883f-0016d3cca427"
    run_external.run_external_cli([str(bot_file), "--token", "t", "--bot-id", bot_id])
    hook = given["on_challenge"]
    assert (hook is not None) is has_hook
    if hook:
        assert hook(challenge_for("poker")) is True


def test_inbound_challenge_is_public():
    assert "InboundChallenge" in chipzen.__all__


# ---------------------------------------------------------------------------
# A game on a rule set with its own clock: no decision_timeout_ms
# ---------------------------------------------------------------------------

CLOCK = {"rule_set_id": "chess-1.0", "window_ms": 1000, "bank_ms": 60000, "ply_cap": 300}
CHESS_CHALLENGE = {
    **{k: v for k, v in CHALLENGE.items() if k != "decision_timeout_ms"},
    "game_type": "chess",
    **CLOCK,
}


@pytest.mark.parametrize(
    "frame",
    [
        CHESS_CHALLENGE,
        # Two bots of one owner: unrated.
        {**CHESS_CHALLENGE, "rated": False, "challenger_rating": None},
    ],
    ids=["rated", "own-bot"],
)
@pytest.mark.parametrize(("answer", "sent"), [(True, ACCEPT), (False, DECLINE)])
async def test_a_challenge_with_its_own_clock_reaches_the_hook(
    monkeypatch, caplog, frame, answer, sent
):
    seen: list[InboundChallenge] = []

    def hook(challenge):
        seen.append(challenge)
        return answer

    def settled(lobby):
        return lobby.answers or logged(caplog, "unreadable")()

    script = [HELLO, frame, settled, EVICT]
    (lobby,) = await play(monkeypatch, PlainBot(), script, on_challenge=hook)

    assert lobby.answers == [sent]
    (challenge,) = seen
    assert challenge.game_type == "chess"
    assert challenge.rated is frame["rated"]
    assert challenge.challenger_rating == frame["challenger_rating"]
    assert challenge.decision_timeout_ms is None
    assert {key: getattr(challenge, key) for key in CLOCK} == CLOCK


def test_a_rule_set_without_a_limit_leaves_it_none():
    frame = {k: v for k, v in CHESS_CHALLENGE.items() if k not in ("bank_ms", "ply_cap")}
    challenge = InboundChallenge.from_frame(frame)
    assert (challenge.window_ms, challenge.bank_ms, challenge.ply_cap) == (1000, None, None)


def test_a_poker_challenge_has_no_rule_set():
    challenge = InboundChallenge.from_frame(CHALLENGE)
    assert challenge.decision_timeout_ms == 30000
    assert [getattr(challenge, key) for key in CLOCK] == [None] * 4


@pytest.mark.parametrize(
    "frame",
    [
        # Neither a time per decision nor a rule set.
        {k: v for k, v in CHALLENGE.items() if k != "decision_timeout_ms"},
        {k: v for k, v in CHESS_CHALLENGE.items() if k != "rule_set_id"},
        {**CHALLENGE, "decision_timeout_ms": None},
        {**CHALLENGE, "decision_timeout_ms": "soon"},
        {**CHESS_CHALLENGE, "rule_set_id": ""},
        {**CHESS_CHALLENGE, "rule_set_id": 1},
        {**CHESS_CHALLENGE, "window_ms": "soon"},
        {k: v for k, v in CHESS_CHALLENGE.items() if k != "rated"},
    ],
)
def test_a_challenge_without_a_usable_clock_is_refused(frame):
    with pytest.raises((KeyError, TypeError, ValueError)):
        InboundChallenge.from_frame(frame)


@pytest.mark.parametrize("junk", [{"rule_set_id": ""}, {"rule_set_id": 1}, {"window_ms": "soon"}])
def test_junk_clock_fields_do_not_cost_a_poker_challenge(junk):
    challenge = InboundChallenge.from_frame({**CHALLENGE, **junk})
    assert challenge == InboundChallenge.from_frame(CHALLENGE)
