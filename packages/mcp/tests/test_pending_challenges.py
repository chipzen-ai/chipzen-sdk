"""Direct challenges pushed to the session, in ``get_status`` (chipzen-sdk#281)."""

import json
import threading
import time
from types import SimpleNamespace

import chipzen
import pytest
from websockets.sync.server import serve

from chipzen_mcp.bridge import ExternalSession, PendingChallenges, TurnRegistry
from chipzen_mcp.config import McpConfig
from chipzen_mcp.matchmaking import HttpResult
from chipzen_mcp.server import answer_remote_challenge_impl, get_status_impl

CONFIG = McpConfig(token="cz_extbot_x", bot_id="b-1", env="staging")
FRAME = {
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


def _challenge(challenge_id: str = "c1", expires_in_seconds: float = 57.0) -> SimpleNamespace:
    fields = {**FRAME, "challenge_id": challenge_id, "expires_in_seconds": expires_in_seconds}
    return SimpleNamespace(**fields)


def _waiting(session: ExternalSession | None) -> list[dict]:
    return get_status_impl(TurnRegistry(), session, CONFIG)["pending_challenges"]


def _wait_until(predicate, timeout_s: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while not predicate():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.01)
    return True


def test_a_challenge_counts_down_and_leaves_when_it_expires() -> None:
    now = 100.0
    waiting = PendingChallenges(clock=lambda: now)
    assert waiting.on_challenge(_challenge()) is None  # the agent answers, not the SDK
    waiting.on_challenge(_challenge("c2", expires_in_seconds=20))
    now = 110.0
    assert [(c["challenge_id"], c["expires_in_seconds"]) for c in waiting.snapshot()] == [
        ("c2", 10.0),
        ("c1", 47.0),
    ]
    now = 120.0
    assert [c["challenge_id"] for c in waiting.snapshot()] == ["c1"]
    now = 157.0
    assert waiting.snapshot() == []


@pytest.mark.parametrize(
    ("status", "body", "left"),
    [
        (200, {"status": "accepted"}, ["c2"]),
        (200, {"status": "declined"}, ["c2"]),
        (409, {"error_code": "EXTAPI_CHALLENGE_NOT_PENDING"}, ["c2"]),
        (409, {"error_code": "EXTAPI_CHALLENGE_OPPONENT_OFFLINE"}, ["c2"]),
        (400, {"error_code": "EXTAPI_CHALLENGE_NOT_FOUND"}, ["c2"]),
        # Still open: the agent can try again.
        (409, {"error_code": "CONCURRENT_MATCH_CAP"}, ["c1", "c2"]),
        (503, {}, ["c1", "c2"]),
    ],
)
@pytest.mark.parametrize("action", ["accept", "decline"])
def test_an_answered_challenge_leaves(action: str, status: int, body: dict, left: list) -> None:
    session = ExternalSession(CONFIG, TurnRegistry())
    session.pending_challenges.on_challenge(_challenge("c1"))
    session.pending_challenges.on_challenge(_challenge("c2", expires_in_seconds=58))
    answer_remote_challenge_impl(
        CONFIG, session, " c1 ", action=action, request=lambda *a, **k: HttpResult(status, body)
    )
    assert [c["challenge_id"] for c in _waiting(session)] == left


def test_empty_without_a_session() -> None:
    assert _waiting(None) == []


def test_an_older_sdk_is_not_given_the_hook(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict] = []

    def older(bot, *, bot_id, env, url, token, client_name, supported_games):
        calls.append({"bot_id": bot_id})

    monkeypatch.setattr(chipzen, "run_external_bot", older)
    session = ExternalSession(CONFIG, TurnRegistry())
    session._session_coro()  # a TypeError if it passes an option this SDK lacks
    assert calls == [{"bot_id": "b-1"}]
    assert _waiting(session) == []


@pytest.mark.parametrize("offered", [True, False])
def test_through_the_real_sdk_and_a_socket(offered: bool) -> None:
    """The lobby pushes a challenge; the client gives no answer of its own."""
    received: list[dict] = []
    done = threading.Event()

    def lobby(ws) -> None:
        received.append(json.loads(ws.recv()))
        capabilities = ["inbound_challenges"] if offered else []
        ws.send(json.dumps({"type": "hello", "endpoint": "lobby", "capabilities": capabilities}))
        received.append(json.loads(ws.recv()))
        ws.send(json.dumps(FRAME))
        ws.send(json.dumps({"type": "ping"}))
        received.append(json.loads(ws.recv()))
        done.wait(10)
        ws.send(json.dumps({"type": "evict"}))

    with serve(lobby, "127.0.0.1", 0) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        port = server.socket.getsockname()[1]
        config = McpConfig(
            token="cz_extbot_x",
            bot_id="b-1",
            env="local",
            lobby_url=f"ws://127.0.0.1:{port}/ws/external/bot/b-1",
        )
        session = ExternalSession(config, TurnRegistry())
        session.start()
        try:
            assert _wait_until(lambda: len(received) == 3)
            if offered:
                assert _wait_until(lambda: _waiting(session))
                (challenge,) = _waiting(session)
                assert 40 < challenge.pop("expires_in_seconds") <= 57
                assert challenge == {
                    "challenge_id": "c1",
                    "challenger_name": "SomeBot",
                    "challenger_rating": 1512.3,
                    "game_type": "poker",
                }
            else:
                assert _waiting(session) == []
        finally:
            done.set()
            session.stop()
    assert [m["type"] for m in received] == ["authenticate", "hello", "pong"]
    assert received[1]["capabilities"] == (["inbound_challenges"] if offered else [])
