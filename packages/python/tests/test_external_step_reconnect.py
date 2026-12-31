"""A step game carries on across a lost connection, over real local sockets.

The server side is ``fake_remote_platform``: it cuts a recorded chess game's
connection where the script says, sends the pending request again on the next
one, and reports anything the client sends that the protocol does not allow
(a second answer on one connection, for example).

Also here: what stays as it was for Hold'em, 2-7 Triple Draw and OFC when their
connection is lost, frame by frame and hook by hook.
"""

from __future__ import annotations

import asyncio
import threading
import time
from typing import Any

import pytest
import websockets
from fake_remote_platform import (
    CHESS_MOVES,
    TOKEN,
    ChessMatch,
    FakeRemotePlatform,
    ScriptedMatch,
)
from test_external_games_unchanged import AUTHENTICATE, DECLARED, HELLO, SCRIPTS, _AnyGameBot

from chipzen import ChessBot, ConnectionLostError, RetryPolicy, external, run_bot
from chipzen.chess_bot import REMOTE_SEND_MARGIN_MS, use_remote_send_margin
from chipzen.external import run_external_bot

FAST_RETRY = RetryPolicy(max_reconnect_attempts=5, initial_backoff_ms=10, max_backoff_ms=10)
PLY = 6  # White to move


class _Bot(ChessBot):
    """Plays the recorded game and counts how often, and how many at once, it is asked."""

    def __init__(self) -> None:
        self.plies: list[int] = []
        self.latencies: list[float] = []
        self.ended: list[dict] = []
        self.most_at_once = 0
        self._at_once = 0
        self._lock = threading.Lock()

    def choose_move(self, state):
        with self._lock:
            self.plies.append(state.ply)
            self._at_once += 1
            self.most_at_once = max(self.most_at_once, self._at_once)
        try:
            return self.pick(state)
        finally:
            with self._lock:
                self._at_once -= 1

    def pick(self, state) -> str:
        return CHESS_MOVES[state.ply]

    def on_decision_latency(self, decision_ms):
        self.latencies.append(decision_ms)

    def on_match_end(self, results):
        self.ended.append(results)


class _SlowAt(_Bot):
    """Thinks about ``PLY`` until ``enough()``, then for ``more`` seconds."""

    def __init__(self, enough, more: float = 0.0) -> None:
        super().__init__()
        self._enough, self._more = enough, more

    def pick(self, state) -> str:
        if state.ply == PLY:
            give_up = time.monotonic() + 10
            while not self._enough():
                assert time.monotonic() < give_up, "still waiting: the client did not come back"
                time.sleep(0.005)
            time.sleep(self._more)
        return super().pick(state)


async def _run(match, bot, **kwargs) -> tuple[FakeRemotePlatform, list[dict]]:
    kwargs.setdefault("retry_policy", FAST_RETRY)
    async with FakeRemotePlatform([match]) as platform:
        results = await asyncio.wait_for(
            run_external_bot(bot, url=platform.lobby_url, token=TOKEN, max_matches=1, **kwargs),
            timeout=30,
        )
    return platform, results


def _assert_whole_game(match: ChessMatch, bot: _Bot, results: list[dict]) -> None:
    """Every move of the recorded game was decided once, taken once, and won."""
    plies = list(range(match.bot_seat, len(CHESS_MOVES), 2))
    assert [a["request_id"] for a in match.answers] == [f"req_m1_{ply}" for ply in plies]
    assert [a["params"]["move"] for a in match.answers] == [CHESS_MOVES[ply] for ply in plies]
    assert bot.plies == plies
    assert bot.most_at_once == 1
    assert len(bot.latencies) == len(plies)
    assert [r["match_id"] for r in results] == ["m1"]
    assert results[0]["end"]["reason"] == "complete" and results[0]["end"]["results"]


# ---------------------------------------------------------------------------
# The answer is kept, and a decision is never made twice
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("seat", [0, 1], ids=["white", "black"])
async def test_a_whole_game_with_every_kind_of_cut(seat):
    cuts = {
        seat: ["unread"],
        seat + 4: ["before"],
        seat + 8: ["thinking", "1012"],
        seat + 12: ["1012", "before", "unread"],
    }
    match, bot = ChessMatch("m1", seat, cuts=cuts), _Bot()
    platform, results = await _run(match, bot)
    assert platform.problems == []
    assert match.connects == 8
    _assert_whole_game(match, bot, results)


async def test_an_unread_answer_is_sent_again_once_on_each_connection():
    match, bot = ChessMatch("m1", 0, cuts={PLY: ["unread", "unread"]}, repeat_at=(PLY,)), _Bot()
    platform, results = await _run(match, bot)
    assert platform.problems == []  # the repeats on the last connection got nothing
    assert match.connects == 3
    [taken] = [a for a in match.answers if a["request_id"] == f"req_m1_{PLY}"]
    assert match.lost == [taken, taken]
    _assert_whole_game(match, bot, results)


@pytest.mark.parametrize("cut", ["thinking", "1012"])
async def test_the_client_is_back_before_its_bot_has_decided(cut):
    """The decision outlives the connection and answers the request sent again."""
    match = ChessMatch("m1", 0, cuts={PLY: [cut]})
    bot = _SlowAt(lambda: PLY in match.asked and len(match.asked[PLY]) == 2, more=0.1)
    platform, results = await _run(match, bot)
    assert platform.problems == []
    assert match.connects == 2
    _assert_whole_game(match, bot, results)
    first, again = match.asked[PLY]
    assert again < first
    # The whole decision is reported, not only what was left of it on the new connection.
    assert max(bot.latencies) >= 200


async def test_a_decision_that_ends_while_away_answers_at_once():
    match = ChessMatch("m1", 0, cuts={PLY: ["thinking"]})
    bot = _SlowAt(lambda: True, more=0.2)
    policy = RetryPolicy(max_reconnect_attempts=2, initial_backoff_ms=400, max_backoff_ms=400)
    platform, results = await _run(match, bot, retry_policy=policy)
    assert platform.problems == []
    _assert_whole_game(match, bot, results)


async def test_the_decision_still_has_to_fit_in_the_time_left():
    """Out of time on the second connection: the fallback goes out, and nobody is asked twice."""
    match = ChessMatch("m1", 0, cuts={PLY: ["thinking", "unread"]})
    match._banks = [1500, 1500]
    done = threading.Event()

    class Slow(_SlowAt):
        def fallback_move(self, state):
            return CHESS_MOVES[state.ply]

    bot = Slow(done.is_set)
    bot.send_margin_ms = 1500
    asyncio.get_running_loop().call_later(3, done.set)
    started = time.monotonic()
    platform, results = await _run(match, bot)
    assert platform.problems == []
    assert match.connects == 3
    assert time.monotonic() - started < 6
    [taken] = [a for a in match.answers if a["request_id"] == f"req_m1_{PLY}"]
    assert match.lost == [taken]  # the fallback too is kept, and sent again
    assert bot.plies.count(PLY) == 1 and bot.most_at_once == 1
    assert results[0]["end"]["results"]


async def test_a_raise_while_away_still_surfaces_without_safe_mode():
    match = ChessMatch("m1", 0, cuts={PLY: ["thinking"]})

    class Broken(_SlowAt):
        def pick(self, state):
            super().pick(state)
            if state.ply == PLY:
                raise ValueError("bug")
            return CHESS_MOVES[state.ply]

    with pytest.raises(Exception, match="bug"):
        await _run(match, Broken(lambda: match.connects == 2), safe_mode=False)


# ---------------------------------------------------------------------------
# Rejections: the moves already tried are remembered
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("cuts", "sent_before", "read_before"),
    [
        (["retry-unread"], 2, 1),  # the retry is kept, not the first answer
        (["rejected"], 1, 1),  # the client cannot know: it sends the same again
        (["rejected", "retry-unread"], 3, 2),
    ],
)
async def test_a_rejected_answer_and_a_cut(cuts, sent_before, read_before):
    """No more than 3 answers to one request are read, whatever the sockets."""

    class OffBook(_Bot):
        def pick(self, state):
            book = super().pick(state)
            if state.ply != PLY:
                return book
            return next(m for m in state.legal_moves if m != book)

        def fallback_move(self, state):
            return CHESS_MOVES[state.ply]

    ends_on_book = cuts[-1] == "retry-unread"
    match = ChessMatch("m1", 0, cuts={PLY: cuts}, reject_at=() if ends_on_book else (PLY,))
    bot = OffBook()
    platform, results = await _run(match, bot)
    assert platform.problems == []
    moves = [a["params"]["move"] for a in match.rejected + match.lost]
    assert len(moves) == sent_before and len(match.rejected) == read_before
    off_book = moves[0]
    assert off_book != CHESS_MOVES[PLY]
    answers = [a["params"]["move"] for a in match.answers if a["request_id"] == f"req_m1_{PLY}"]
    if ends_on_book:
        assert moves[-1] == CHESS_MOVES[PLY]
        assert answers == [CHESS_MOVES[PLY]]  # sent again on the new connection
    else:
        assert answers == [off_book, CHESS_MOVES[PLY]]
    assert bot.plies.count(PLY) == 1
    assert results[0]["end"]["results"]


# ---------------------------------------------------------------------------
# A dead connection is noticed
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("thinking", [False, True], ids=["answered", "thinking"])
async def test_a_half_open_connection_is_replaced(monkeypatch, thinking):
    """Nothing is closed and nothing fails: only the missing pong tells the client."""
    quick = {"ping_interval": 0.2, "ping_timeout": 0.2, "close_timeout": 0.1}
    monkeypatch.setattr(external, "_STEP_KEEPALIVE", quick)
    match = ChessMatch("m1", 0, cuts={PLY: ["half-open"]})
    bot = _SlowAt(lambda: match.connects == 2) if thinking else _Bot()
    started = time.monotonic()
    platform, results = await _run(match, bot)
    assert platform.problems == []
    assert match.connects == 2
    assert time.monotonic() - started < 5
    _assert_whole_game(match, bot, results)


async def test_only_a_step_games_socket_has_the_short_keepalive(monkeypatch):
    """Every other game, and the lobby, keep the library's own defaults."""
    dialled: dict[str, dict[str, Any]] = {}
    connect = websockets.connect

    def recording(url, **kwargs):
        dialled[url.split("/ws/")[1]] = kwargs
        return connect(url, **kwargs)

    monkeypatch.setattr(external.websockets, "connect", recording)
    matches = [ChessMatch("m1", 0)]
    matches += [ScriptedMatch(g, g, SCRIPTS[g]()[1:]) for g in ("poker", "draw27", "ofc")]
    bots = {"chess": _Bot, "poker": _AnyGameBot, "draw27": _AnyGameBot, "ofc": _AnyGameBot}
    async with FakeRemotePlatform(matches) as platform:
        run = run_external_bot(bots, url=platform.lobby_url, token=TOKEN, max_matches=4)
        await asyncio.wait_for(run, timeout=30)
    assert platform.problems == []
    keepalive = {
        url: {k: v for k, v in kwargs.items() if "ping" in k or "timeout" in k}
        for url, kwargs in dialled.items()
    }
    assert keepalive == {
        "external/bot/b1": {},
        "external/match/m1/p-m1": {"ping_interval": 5, "ping_timeout": 5, "close_timeout": 1},
        "external/match/poker/p-poker": {},
        "external/match/draw27/p-draw27": {},
        "external/match/ofc/p-ofc": {},
    }


# ---------------------------------------------------------------------------
# How often it reconnects
# ---------------------------------------------------------------------------


def _record_waits(monkeypatch) -> list[float]:
    """The backoff waits of the match, which then last no time."""
    waits: list[float] = []
    sleep = asyncio.sleep

    async def instant(delay, *args):
        if threading.current_thread() is threading.main_thread() and delay in SCHEDULE:
            waits.append(delay)
            delay = 0
        await sleep(delay, *args)

    monkeypatch.setattr(external.asyncio, "sleep", instant)
    return waits


SCHEDULE = (0.501, 1.002, 2.004, 4.0, 4.008, 8.016)
#: The default policy, with waits nothing else in the test sleeps for.
DEFAULT_PACE = RetryPolicy(initial_backoff_ms=501)


async def test_more_than_five_cuts_with_progress_between(monkeypatch):
    waits = _record_waits(monkeypatch)
    cuts = {ply: ["unread"] for ply in range(0, 16, 2)}
    match, bot = ChessMatch("m1", 0, cuts=cuts), _Bot()
    platform, results = await _run(match, bot, retry_policy=DEFAULT_PACE)
    assert platform.problems == []
    assert match.connects == 9
    assert waits == [0.501] * 8  # each one starts again from the first wait
    _assert_whole_game(match, bot, results)


@pytest.mark.parametrize("attempts", [5, 50])
async def test_five_connections_without_progress_are_the_limit(monkeypatch, attempts):
    """The request sent again is not progress, however many attempts the policy allows."""
    waits = _record_waits(monkeypatch)
    match, bot = ChessMatch("m1", 0, cuts={PLY: ["unread"] * 20}), _Bot()
    policy = RetryPolicy(max_reconnect_attempts=attempts, initial_backoff_ms=501)
    platform, results = await _run(match, bot, retry_policy=policy)
    assert platform.problems == []
    assert match.connects == 1 + 5
    assert waits == [0.501, 1.002, 2.004, 4.0, 4.0]
    assert bot.plies.count(PLY) == 1
    assert [r["end"] for r in results] == [None]


async def test_a_policy_without_retries_is_respected():
    match = ChessMatch("m1", 0, cuts={PLY: ["unread"]})
    _, results = await _run(match, _Bot(), retry_policy=RetryPolicy(max_reconnect_attempts=0))
    assert match.connects == 1
    assert [r["end"] for r in results] == [None]


# ---------------------------------------------------------------------------
# The seat is not given back
# ---------------------------------------------------------------------------


async def test_a_refused_reconnect_is_a_lost_connection_not_a_result(caplog):
    lost = ChessMatch("m1", 0, cuts={PLY: ["unread"]}, refuse_after=1)
    following = ChessMatch("m2", 1)
    script = [lost.matched(), lost.over, 0.2, lost.matched(resume=True), following.matched()]
    bots: list[_Bot] = []

    def make() -> _Bot:
        bots.append(_Bot())
        return bots[-1]

    async with FakeRemotePlatform([lost, following], [script]) as platform:
        run = run_external_bot(
            make, url=platform.lobby_url, token=TOKEN, max_matches=2, retry_policy=FAST_RETRY
        )
        results = await asyncio.wait_for(run, timeout=30)

    assert platform.problems == []
    assert lost.connects == 2  # refused once, never tried again
    assert results[0] == {
        "match_id": "m1",
        "end": None,
        "error_code": "connection_lost",
        "error_message": str(ConnectionLostError()),
    }
    assert results[1]["end"]["results"]
    # The bot can still clean up, and can tell this from a result.
    [end] = bots[0].ended
    assert end["connection_lost"] is True and "results" not in end
    assert "connection_lost" not in bots[1].ended[0]
    lines = [r.getMessage() for r in caplog.records if r.name == "chipzen.external"]
    assert [line for line in lines if "connection lost" in line] == [
        f"match m1: {ConnectionLostError()}; not reconnecting"
    ]


async def test_run_bot_does_not_retry_a_refused_seat():
    match = ChessMatch("m1", 0, refuse_after=0)
    async with FakeRemotePlatform([match]) as platform:
        url = f"ws://127.0.0.1:{platform.port}/ws/external/match/m1/p-m1"
        with pytest.raises(ConnectionLostError) as caught:
            await asyncio.wait_for(run_bot(url, _Bot(), retry_policy=FAST_RETRY), timeout=10)
    assert match.connects == 1
    assert caught.value.code == "connection_lost"


# ---------------------------------------------------------------------------
# Hold'em, 2-7 Triple Draw and OFC: as in chipzen-bot 0.8.1
# ---------------------------------------------------------------------------


class _CutScript(ScriptedMatch):
    """A scripted match that loses its connection after each of the first ``cuts`` answers.

    Each new connection is served the whole script up to there again, with the
    same ``request_id``: these games answer it as they always have.
    """

    def __init__(self, game: str, cuts: int) -> None:
        super().__init__("m1", game, SCRIPTS[game]()[1:])
        self._cuts_left = cuts

    async def play(self, seat) -> None:
        for frame in self._frames:
            frame = {**frame, "match_id": self.match_id}
            if frame["type"] != "turn_request":
                await seat.send(frame)
                continue
            await seat.ask(frame)
            if self._cuts_left:
                self._cuts_left -= 1
                await seat.cut()


class _HookLog(_AnyGameBot):
    def __init__(self) -> None:
        self.calls: list[str] = []

    def decide(self, state):
        self.calls.append(f"decide {state.request_id}")
        return super().decide(state)

    def on_match_start(self, match_info):
        self.calls.append("match_start")

    def on_round_start(self, message):
        self.calls.append("round_start")

    def on_decision_latency(self, decision_ms):
        self.calls.append("latency")

    def on_match_end(self, results):
        self.calls.append(f"match_end {results.get('source')} {'connection_lost' in results}")


FIRST_ANSWER = {
    "poker": '"action": "raise", "params": {"amount": 995}}',
    "draw27": '"action": "draw", "params": {"discard": [1]}}',
    "ofc": (
        '"action": "place", "params": {"placements": [{"card": "9s", "row": "bottom"}, '
        '{"card": "Js", "row": "bottom"}], "discard": ["Ks"]}}'
    ),
}


async def _run_frozen(game: str, match, **kwargs) -> tuple[_HookLog, list[dict]]:
    bot = _HookLog()
    _, results = await _run(
        match,
        bot,
        client_name="frozen",
        client_version="1.2.3",
        supported_games=None if game == "poker" else ["poker", "draw27", "ofc"],
        **kwargs,
    )
    return bot, results


@pytest.mark.parametrize("game", sorted(SCRIPTS))
async def test_other_games_decide_again_and_keep_one_budget(game):
    """Two attempts in all, progress or not, and a fresh decision on each connection."""
    match = _CutScript(game, cuts=10)
    policy = RetryPolicy(max_reconnect_attempts=2, initial_backoff_ms=10, max_backoff_ms=10)
    bot, results = await _run_frozen(game, match, retry_policy=policy)
    hello = HELLO + ("}" if game == "poker" else DECLARED + "}")
    answer = '{"type": "turn_action", "match_id": "m1", "request_id": "req_1", '
    assert match.sent == [AUTHENTICATE, hello, answer + FIRST_ANSWER[game]] * 3
    assert bot.calls == ["match_start", "round_start", "decide req_1", "latency"] * 3
    assert results == [{"match_id": None, "end": None}]


@pytest.mark.parametrize("game", sorted(SCRIPTS))
async def test_other_games_keep_their_match_end_without_results(game):
    match = _CutScript(game, cuts=1)
    match.refuse_after = 1
    bot, results = await _run_frozen(game, match)
    assert match.connects == 2
    assert bot.calls[-1] == "match_end gateway False"
    [result] = results
    assert result["match_id"] == "m1" and result["end"]["source"] == "gateway"
    assert set(result) == {"match_id", "end"}


async def test_other_games_wait_for_their_decision_before_they_reconnect():
    class Slow(_CutScript):
        async def play(self, seat):
            if self.connects == 1:
                await seat.send({**self._frames[0], "match_id": "m1"})
                request = next(f for f in self._frames if f["type"] == "turn_request")
                await seat.send({**request, "match_id": "m1"})
                await asyncio.sleep(0.1)
                await seat.cut()
            await super().play(seat)

    decided: list[int] = []
    match = Slow("poker", cuts=0)

    class Bot(_HookLog):
        def decide(self, state):
            if not decided:
                time.sleep(0.3)
            decided.append(match.connects)
            return super().decide(state)

    await _run(match, Bot())
    assert decided[0] == 1 and match.connects == 2


# ---------------------------------------------------------------------------
# The send margin: a remote bot's answer has a longer way
# ---------------------------------------------------------------------------


async def test_a_remote_bot_keeps_more_time_for_the_way():
    bot = _Bot()
    match = ChessMatch("m1", 0)
    platform, results = await _run(match, bot)
    assert platform.problems == []
    _assert_whole_game(match, bot, results)
    assert bot.send_margin_ms == REMOTE_SEND_MARGIN_MS > ChessBot.send_margin_ms


def test_a_margin_of_its_own_stays():
    class InClass(_Bot):
        send_margin_ms = 150

    class Below(InClass):
        pass

    own = _Bot()
    own.send_margin_ms = 50
    for bot, margin in ((InClass(), 150), (Below(), 150), (own, 50)):
        use_remote_send_margin(bot)
        assert bot.send_margin_ms == margin
    assert ChessBot.send_margin_ms == 150  # an uploaded bot
