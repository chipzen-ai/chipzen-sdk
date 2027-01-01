"""Tests for the MCP tool surface."""

import asyncio
import json
import time

import pytest
from chipzen import Action

from chipzen_mcp import __version__
from chipzen_mcp.bridge import BridgeBot, ExternalSession, TurnRegistry, TurnSnapshot
from chipzen_mcp.config import McpConfig
from chipzen_mcp.housebot import HttpResult
from chipzen_mcp.server import (
    act_impl,
    answer_remote_challenge_impl,
    build_server,
    challenge_house_bot_impl,
    challenge_remote_impl,
    get_last_result_impl,
    get_match_state_impl,
    get_status_impl,
    join_rated_queue_impl,
    leave_rated_queue_impl,
    list_lobby_opponents_impl,
    list_matches_impl,
    list_remote_challenges_impl,
    rated_queue_status_impl,
    resolve_all_in,
    wait_for_turn_impl,
)

MATCH = "m-1"

EXPECTED_TOOLS = {
    "get_status",
    "wait_for_turn",
    "get_match_state",
    "act",
    "play_move",
    "list_matches",
    "get_last_result",
    "challenge_house_bot",
    "join_rated_queue",
    "rated_queue_status",
    "leave_rated_queue",
    "list_lobby_opponents",
    "challenge_remote",
    "list_remote_challenges",
    "accept_remote_challenge",
    "decline_remote_challenge",
}


def _publish(registry: TurnRegistry, match_id: str = MATCH, request_id: str = "req-1") -> None:
    now = time.time()
    registry.publish_turn(
        TurnSnapshot(
            match_id=match_id,
            request_id=request_id,
            published_at=now,
            deadline_at=now + 30.0,
            state={"hand_number": 1, "valid_actions": ["check", "raise"], "min_raise": 10},
        )
    )


def _seated_bot(registry: TurnRegistry) -> BridgeBot:
    bot = BridgeBot(registry)
    bot.on_match_start({"match_id": MATCH})
    return bot


async def test_build_server_registers_every_tool() -> None:
    server = build_server(TurnRegistry())
    tools = {tool.name for tool in await server.list_tools()}
    assert tools == EXPECTED_TOOLS


def test_server_tells_the_host_its_own_version() -> None:
    options = build_server(TurnRegistry())._mcp_server.create_initialization_options()
    assert options.server_name == "chipzen"
    assert options.server_version == __version__


def test_get_status_reports_config_and_counts() -> None:
    registry = TurnRegistry()
    _publish(registry)
    config = McpConfig(token="cz_extbot_x", bot_id="b-1", env="staging")
    status = get_status_impl(registry, None, config)
    assert status["bot_id"] == "b-1"
    assert status["env"] == "staging"
    assert status["session_running"] is False
    assert status["active_matches"] == 1
    assert status["pending_turns"] == 1
    assert status["concurrent_match_cap"] == 5
    assert status["lobby_connected"] is False  # no session -> not connected


def test_get_status_surfaces_lobby_presence() -> None:
    registry = TurnRegistry()
    config = McpConfig(token="cz_extbot_x", bot_id="b-1", env="staging")
    session = ExternalSession(config, registry)
    status = get_status_impl(registry, session, config)
    assert status["lobby_connected"] is False
    assert status["lobby_state"] == "starting"
    assert "lobby_detail" in status


def test_wait_for_turn_idle_and_your_turn() -> None:
    registry = TurnRegistry()
    idle = wait_for_turn_impl(registry, timeout_ms=10)
    assert idle["status"] == "idle"

    _publish(registry)
    turn = wait_for_turn_impl(registry, timeout_ms=0)
    assert turn["status"] == "your_turn"
    assert turn["match_id"] == MATCH
    assert turn["remaining_ms"] > 0
    assert turn["state"]["valid_actions"] == ["check", "raise"]
    # chipzen-ai/Chipzen#3906: the turn carries its id AND the nudge to quote
    # it back to act, so an LLM agent actually uses the guard.
    assert turn["request_id"] == "req-1"
    assert "request_id" in turn["note"] and "stale_turn" in turn["note"]


def test_get_match_state_turn_carries_the_request_id_hint() -> None:
    registry = TurnRegistry()
    _publish(registry)
    view = get_match_state_impl(registry, MATCH)
    assert view["turn"]["request_id"] == "req-1"
    assert "request_id" in view["turn"]["note"]


def test_get_match_state_unknown_match() -> None:
    assert get_match_state_impl(TurnRegistry(), "nope")["error"] == "unknown_match"


class TestAct:
    def test_check_roundtrip(self) -> None:
        registry = TurnRegistry()
        _publish(registry)
        result = act_impl(registry, MATCH, "check")
        assert result["accepted"] is True

    def test_raise_requires_amount(self) -> None:
        registry = TurnRegistry()
        _publish(registry)
        result = act_impl(registry, MATCH, "raise")
        assert result["accepted"] is False and result["error"] == "amount_required"

    def test_raise_with_amount(self) -> None:
        registry = TurnRegistry()
        _publish(registry)
        result = act_impl(registry, MATCH, "raise", amount=60)
        assert result["accepted"] is True and result["amount"] == 60

    def test_invalid_action_string(self) -> None:
        result = act_impl(TurnRegistry(), MATCH, "bluff")
        assert result["accepted"] is False and result["error"] == "invalid_action"

    def test_no_pending_turn(self) -> None:
        result = act_impl(TurnRegistry(), MATCH, "fold")
        assert result["accepted"] is False and result["error"] == "no_pending_turn"

    @pytest.mark.parametrize("action", ["fold", "check", "call", "all_in"])
    def test_all_parameterless_actions_construct(self, action: str) -> None:
        registry = TurnRegistry()
        _publish(registry)
        assert act_impl(registry, MATCH, action)["accepted"] is True


class TestActAllIn:
    """chipzen-ai/chipzen-sdk#313: ``all_in`` is sent as the shove the turn offers."""

    @staticmethod
    def _publish_turn(registry: TurnRegistry, state: dict, request_id: str = "req-1"):
        now = time.time()
        return registry.publish_turn(
            TurnSnapshot(
                match_id=MATCH,
                request_id=request_id,
                published_at=now,
                deadline_at=now + 30.0,
                state=state,
            )
        )

    def test_all_in_is_a_raise_to_max_raise_when_raise_is_offered(self) -> None:
        registry = TurnRegistry()
        pending = self._publish_turn(
            registry, {"valid_actions": ["fold", "call", "raise"], "max_raise": 995}
        )
        result = act_impl(registry, MATCH, "all_in", request_id="req-1")
        assert result["accepted"] is True
        assert (result["action"], result["amount"]) == ("raise", 995)
        assert "max_raise" in result["note"]
        assert pending.action is not None
        assert pending.action.to_wire() == {"action": "raise", "params": {"amount": 995}}

    def test_all_in_is_a_call_without_a_raise(self) -> None:
        registry = TurnRegistry()
        pending = self._publish_turn(registry, {"valid_actions": ["fold", "call"], "max_raise": 0})
        result = act_impl(registry, MATCH, "all_in")
        assert (result["action"], result["amount"]) == ("call", None)
        assert pending.action is not None and pending.action.action == "call"

    def test_all_in_is_a_check_without_raise_or_call(self) -> None:
        registry = TurnRegistry()
        pending = self._publish_turn(registry, {"valid_actions": ["check"], "max_raise": 0})
        assert act_impl(registry, MATCH, "all_in")["action"] == "check"
        assert pending.action is not None and pending.action.action == "check"

    def test_all_in_for_a_stale_turn_is_refused(self) -> None:
        registry = TurnRegistry()
        self._publish_turn(registry, {"valid_actions": ["fold", "call", "raise"]}, "B")
        result = act_impl(registry, MATCH, "all_in", request_id="A")
        assert result["accepted"] is False and result["error"] == "stale_turn"
        assert registry.pending_request_id(MATCH) == "B"

    def test_resolve_all_in(self) -> None:
        assert resolve_all_in(["fold", "call", "raise"], 500) == Action.raise_to(500)
        assert resolve_all_in(["fold", "call"], 0) == Action.call()
        assert resolve_all_in(["check"], 0) == Action.check()
        assert resolve_all_in(["fold", "call", "all_in"], 500) == Action.all_in()


class TestActRequestId:
    """chipzen-ai/Chipzen#3906: the optional per-turn optimistic-concurrency token."""

    def test_matching_request_id_accepted_and_echoed(self) -> None:
        registry = TurnRegistry()
        _publish(registry, request_id="A")
        result = act_impl(registry, MATCH, "check", request_id="A")
        assert result["accepted"] is True and result["request_id"] == "A"

    def test_stale_request_id_is_refused_with_actionable_note(self) -> None:
        # The issue's repro, through the tool surface: turn A observed, bridge
        # fell back, turn B published, the agent's late act for A arrives.
        registry = TurnRegistry()
        _publish(registry, request_id="A")
        registry.clear_pending(MATCH)
        _publish(registry, request_id="B")

        result = act_impl(registry, MATCH, "raise", amount=60, request_id="A")
        assert result["accepted"] is False
        assert result["error"] == "stale_turn"
        assert result["request_id"] == "A"
        assert result["pending_request_id"] == "B"
        assert "wait_for_turn" in result["note"]
        # Turn B was NOT answered by the stale act -- it is still pending.
        assert registry.pending_request_id(MATCH) == "B"
        # ...and answering B properly still works.
        assert act_impl(registry, MATCH, "check", request_id="B")["accepted"] is True

    def test_omitted_request_id_is_backward_compatible(self) -> None:
        # Agents built against 0.1.x call act without request_id; that must keep
        # working (documented as the old, unsafe behaviour).
        registry = TurnRegistry()
        _publish(registry, request_id="A")
        assert act_impl(registry, MATCH, "check")["accepted"] is True

    def test_stale_id_with_nothing_pending_reports_no_pending_turn(self) -> None:
        registry = TurnRegistry()
        _publish(registry, request_id="A")
        registry.clear_pending(MATCH)
        result = act_impl(registry, MATCH, "check", request_id="A")
        assert result["accepted"] is False and result["error"] == "no_pending_turn"


async def test_act_tool_schema_exposes_request_id() -> None:
    """An LLM agent can only quote the token if the tool schema advertises it."""
    server = build_server(TurnRegistry())
    act_tool = next(tool for tool in await server.list_tools() if tool.name == "act")
    assert "request_id" in act_tool.inputSchema["properties"]
    # Optional: only match_id/action are required.
    assert set(act_tool.inputSchema.get("required", [])) == {"match_id", "action"}
    assert "request_id" in (act_tool.description or "")


async def test_act_tool_rejects_a_stale_turn_end_to_end() -> None:
    registry = TurnRegistry()
    server = build_server(registry, None, McpConfig(token="cz_extbot_x", bot_id="b-1"))
    _publish(registry, request_id="A")
    registry.clear_pending(MATCH)
    _publish(registry, request_id="B")
    result = await server.call_tool("act", {"match_id": MATCH, "action": "fold", "request_id": "A"})
    assert "stale_turn" in str(result)
    assert registry.pending_request_id(MATCH) == "B"  # B untouched


def test_list_matches_and_last_result() -> None:
    registry = TurnRegistry()
    assert list_matches_impl(registry) == []
    assert get_last_result_impl(registry)["status"] == "no_results_yet"

    _publish(registry)
    registry.record_match_end(MATCH, {"reason": "completed"})
    matches = list_matches_impl(registry)
    assert len(matches) == 1 and matches[0]["finished"] is True
    assert get_last_result_impl(registry, MATCH)["match_end"] == {"reason": "completed"}


def test_get_last_result_reports_a_lost_connection_not_a_result() -> None:
    registry = TurnRegistry()
    _publish(registry)
    registry.set_match_connection(MATCH, "reconnecting", attempt=2)
    masked = {"type": "match_end", "reason": "match_end", "source": "gateway"}
    _seated_bot(registry).on_match_end({**masked, "connection_lost": True})

    [summary] = list_matches_impl(registry)
    assert summary["finished"] is True and summary["my_turn"] is False
    assert summary["connection"] == "abandoned" and summary["reconnect_attempt"] is None
    for match_id in (None, MATCH):  # the second read collects it
        out = get_last_result_impl(registry, match_id)
        assert out["match_id"] == MATCH
        assert out["status"] == "connection_lost"
        assert out["match_end"] is None
        assert "not a result" in out["note"]
    assert get_last_result_impl(registry, MATCH) == {"status": "no_results_yet"}


def test_get_last_result_keeps_a_match_end_without_results() -> None:
    """Without the SDK's mark (every poker match), it is the match end it always was."""
    registry = TurnRegistry()
    masked = {"type": "match_end", "reason": "match_end", "source": "gateway"}
    _seated_bot(registry).on_match_end(masked)
    assert get_last_result_impl(registry, MATCH) == {
        "match_id": MATCH,
        "match_end": masked,
        "last_round_result": None,
    }


def test_get_last_result_no_arg_is_most_recent() -> None:
    # chipzen-ai/Chipzen#3884: the tool's "most recent across all matches"
    # path returns the newest result by recency, not by match insertion order.
    registry = TurnRegistry()
    registry.match_started("A")
    registry.match_started("B")
    registry.record_round_result("B", {"which": "B-older"})
    registry.record_round_result("A", {"which": "A-newest"})
    out = get_last_result_impl(registry, None)
    assert out["match_id"] == "A"
    assert out["last_round_result"]["which"] == "A-newest"


def test_get_last_result_unknown_match_id_is_no_results_yet() -> None:
    # chipzen-ai/Chipzen#3884 (repro B): a typo'd match_id must report
    # no_results_yet, never fall back to a different match's outcome.
    registry = TurnRegistry()
    registry.match_started("real-match")
    registry.record_round_result("real-match", {"which": "real"})
    out = get_last_result_impl(registry, "TYPO-does-not-exist")
    assert out == {"status": "no_results_yet"}


class TestChallengeHouseBotWiring:
    """The endpoint contract itself is covered in test_housebot.py; this is
    the tool-level wiring (config gate, lobby-liveness annotation)."""

    CONFIG = McpConfig(token="cz_extbot_x", bot_id="b-1", env="staging")

    def test_requires_configuration(self) -> None:
        result = challenge_house_bot_impl(None, None, "boss-1")
        assert result["status"] == "error" and result["error"] == "not_configured"

    def test_success_passes_through(self) -> None:
        def post(url: str, headers: dict, body: dict) -> HttpResult:
            return HttpResult(status=201, body={"match_id": "m-7", "decision_timeout_ms": 30000})

        result = challenge_house_bot_impl(self.CONFIG, None, "boss-1", post=post)
        assert result["status"] == "challenge_created"
        assert result["match_id"] == "m-7"
        assert "warning" not in result  # no session to second-guess

    def test_success_warns_when_lobby_looks_down(self) -> None:
        async def never_runs() -> None:  # session constructed but not started
            raise AssertionError("not reached")

        session = ExternalSession(self.CONFIG, TurnRegistry(), runner=never_runs)

        def post(url: str, headers: dict, body: dict) -> HttpResult:
            return HttpResult(status=201, body={"match_id": "m-7"})

        result = challenge_house_bot_impl(self.CONFIG, session, post=post)
        assert result["status"] == "challenge_created"
        assert "lobby" in result["warning"]

    def test_error_passes_through_unannotated(self) -> None:
        def post(url: str, headers: dict, body: dict) -> HttpResult:
            return HttpResult(status=404, body={})

        result = challenge_house_bot_impl(self.CONFIG, None, post=post)
        assert result["error"] == "endpoint_not_available"
        assert "warning" not in result


async def test_challenge_house_bot_tool_runs_off_loop() -> None:
    """The registered tool must not block the server loop (urllib is sync)."""
    server = build_server(TurnRegistry(), None, None)
    result = await asyncio.wait_for(
        server.call_tool("challenge_house_bot", {"bot_name": "boss-1"}), timeout=5.0
    )
    # No config injected -> the impl's config gate answers, proving the
    # async wrapper + to_thread path works end-to-end through FastMCP.
    assert "not_configured" in str(result)


class TestRatedQueueWiring:
    """The endpoint contract itself is covered in test_matchmaking.py; this is
    the tool-level wiring (config gate, lobby-liveness annotation)."""

    CONFIG = McpConfig(token="cz_extbot_x", bot_id="b-1", env="staging")

    def test_join_requires_configuration(self) -> None:
        result = join_rated_queue_impl(None, None)
        assert result["status"] == "error" and result["error"] == "not_configured"

    def test_status_requires_configuration(self) -> None:
        result = rated_queue_status_impl(None)
        assert result["status"] == "error" and result["error"] == "not_configured"

    def test_leave_requires_configuration(self) -> None:
        result = leave_rated_queue_impl(None)
        assert result["status"] == "error" and result["error"] == "not_configured"

    def test_join_queued_passes_through(self) -> None:
        def request(method: str, url: str, headers: dict, body: dict | None) -> HttpResult:
            return HttpResult(
                status=200,
                body={"status": "queued", "position": 2, "queue_ttl_seconds": 60, "rated": True},
            )

        result = join_rated_queue_impl(self.CONFIG, None, request=request)
        assert result["status"] == "queued"
        assert result["position"] == 2
        assert "warning" not in result  # no session to second-guess

    def test_join_matched_warns_when_lobby_looks_down(self) -> None:
        async def never_runs() -> None:  # session constructed but not started
            raise AssertionError("not reached")

        session = ExternalSession(self.CONFIG, TurnRegistry(), runner=never_runs)

        def request(method: str, url: str, headers: dict, body: dict | None) -> HttpResult:
            return HttpResult(status=200, body={"status": "matched", "rated": True})

        result = join_rated_queue_impl(self.CONFIG, session, request=request)
        assert result["status"] == "matched"
        assert "lobby" in result["warning"]

    def test_join_error_passes_through_unannotated(self) -> None:
        def request(method: str, url: str, headers: dict, body: dict | None) -> HttpResult:
            return HttpResult(status=404, body={})

        result = join_rated_queue_impl(self.CONFIG, None, request=request)
        assert result["error"] == "endpoint_not_available"
        assert "warning" not in result


async def test_rated_queue_tools_run_off_loop() -> None:
    """The registered rated-queue tools must not block the server loop."""
    server = build_server(TurnRegistry(), None, None)
    for tool in ("join_rated_queue", "rated_queue_status", "leave_rated_queue"):
        result = await asyncio.wait_for(server.call_tool(tool, {}), timeout=5.0)
        # No config injected -> the impl's config gate answers, proving the
        # async wrapper + to_thread path works end-to-end through FastMCP.
        assert "not_configured" in str(result)


class TestRemoteChallengeWiring:
    """The endpoint contract itself is covered in test_remote_challenge.py; this
    is the tool-level wiring (config gate, argument gate, lobby annotation)."""

    CONFIG = McpConfig(token="cz_extbot_x", bot_id="b-1", env="staging")

    def test_every_tool_requires_configuration(self) -> None:
        assert list_lobby_opponents_impl(None)["error"] == "not_configured"
        assert challenge_remote_impl(None, None, "rival")["error"] == "not_configured"
        assert list_remote_challenges_impl(None)["error"] == "not_configured"
        assert (
            answer_remote_challenge_impl(None, None, "c-1", action="accept")["error"]
            == "not_configured"
        )

    def test_challenge_requires_an_opponent(self) -> None:
        """A blank opponent is refused locally, with the discovery tool named."""

        def request(method: str, url: str, headers: dict, body: dict | None) -> HttpResult:
            raise AssertionError("must not reach the network")

        result = challenge_remote_impl(self.CONFIG, None, "   ", request=request)
        assert result["error"] == "opponent_required"
        assert "list_lobby_opponents" in result["note"]

    def test_answer_requires_a_challenge_id(self) -> None:
        def request(method: str, url: str, headers: dict, body: dict | None) -> HttpResult:
            raise AssertionError("must not reach the network")

        result = answer_remote_challenge_impl(
            self.CONFIG, None, "", action="accept", request=request
        )
        assert result["error"] == "challenge_id_required"

    def test_opponent_is_trimmed_before_sending(self) -> None:
        seen: dict = {}

        def request(method: str, url: str, headers: dict, body: dict | None) -> HttpResult:
            seen["body"] = body
            return HttpResult(status=200, body={"challenge_id": "c-1", "status": "pending"})

        challenge_remote_impl(self.CONFIG, None, "  Rival  ", request=request)
        assert seen["body"]["opponent"] == "Rival"

    def test_pending_challenge_warns_when_lobby_looks_down(self) -> None:
        async def never_runs() -> None:  # session constructed but not started
            raise AssertionError("not reached")

        session = ExternalSession(self.CONFIG, TurnRegistry(), runner=never_runs)

        def request(method: str, url: str, headers: dict, body: dict | None) -> HttpResult:
            return HttpResult(status=200, body={"challenge_id": "c-1", "status": "pending"})

        result = challenge_remote_impl(self.CONFIG, session, "rival", request=request)
        assert result["status"] == "pending"
        assert "lobby" in result["warning"]

    def test_error_passes_through_unannotated(self) -> None:
        async def never_runs() -> None:
            raise AssertionError("not reached")

        session = ExternalSession(self.CONFIG, TurnRegistry(), runner=never_runs)

        def request(method: str, url: str, headers: dict, body: dict | None) -> HttpResult:
            return HttpResult(status=404, body={})

        result = challenge_remote_impl(self.CONFIG, session, "rival", request=request)
        assert result["error"] == "endpoint_not_available"
        assert "warning" not in result

    def test_decline_is_never_lobby_annotated(self) -> None:
        """Declining starts no match, so our own lobby state is irrelevant."""

        async def never_runs() -> None:
            raise AssertionError("not reached")

        session = ExternalSession(self.CONFIG, TurnRegistry(), runner=never_runs)

        def request(method: str, url: str, headers: dict, body: dict | None) -> HttpResult:
            return HttpResult(status=200, body={"challenge_id": "c-1", "status": "declined"})

        result = answer_remote_challenge_impl(
            self.CONFIG, session, "c-1", action="decline", request=request
        )
        assert result["status"] == "declined"
        assert "warning" not in result

    def test_accept_is_lobby_annotated(self) -> None:
        async def never_runs() -> None:
            raise AssertionError("not reached")

        session = ExternalSession(self.CONFIG, TurnRegistry(), runner=never_runs)

        def request(method: str, url: str, headers: dict, body: dict | None) -> HttpResult:
            return HttpResult(status=200, body={"challenge_id": "c-1", "status": "accepted"})

        result = answer_remote_challenge_impl(
            self.CONFIG, session, "c-1", action="accept", request=request
        )
        assert result["status"] == "accepted"
        assert "lobby" in result["warning"]


async def test_remote_challenge_tools_run_off_loop() -> None:
    """The registered direct-challenge tools must not block the server loop."""
    server = build_server(TurnRegistry(), None, None)
    calls = {
        "list_lobby_opponents": {},
        "challenge_remote": {"opponent": "rival"},
        "list_remote_challenges": {},
        "accept_remote_challenge": {"challenge_id": "c-1"},
        "decline_remote_challenge": {"challenge_id": "c-1"},
    }
    for tool, args in calls.items():
        result = await asyncio.wait_for(server.call_tool(tool, args), timeout=5.0)
        # No config injected -> the impl's config gate answers, proving the
        # async wrapper + to_thread path works end-to-end through FastMCP.
        assert "not_configured" in str(result)


# ---------------------------------------------------------------------------
# Started without credentials (no token): every tool is listed, and each one
# that needs a bot answers not_configured with the setup steps.
# ---------------------------------------------------------------------------

#: Tools that still answer from local state when unconfigured.
UNGATED_TOOLS = {"get_status", "list_matches"}

#: Minimal valid arguments for every tool.
TOOL_ARGS: dict[str, dict] = {
    "get_status": {},
    "wait_for_turn": {"timeout_ms": 50},
    "get_match_state": {"match_id": MATCH},
    "act": {"match_id": MATCH, "action": "fold"},
    "play_move": {"match_id": MATCH, "request_id": "req-1", "move": "e2e4"},
    "list_matches": {},
    "get_last_result": {},
    "challenge_house_bot": {},
    "join_rated_queue": {},
    "rated_queue_status": {},
    "leave_rated_queue": {},
    "list_lobby_opponents": {},
    "challenge_remote": {"opponent": "rival"},
    "list_remote_challenges": {},
    "accept_remote_challenge": {"challenge_id": "c-1"},
    "decline_remote_challenge": {"challenge_id": "c-1"},
}


def _payload(result: object) -> object:
    """The JSON value a tool returned, from ``FastMCP.call_tool``'s result."""
    if isinstance(result, tuple):  # (content, structured) on current mcp
        structured = result[1]
        # list-returning tools are wrapped as {"result": [...]}.
        return structured["result"] if set(structured) == {"result"} else structured
    blocks = list(result)  # type: ignore[call-overload]
    if not blocks:
        return []
    return json.loads(blocks[0].text) if len(blocks) == 1 else [json.loads(b.text) for b in blocks]


def _assert_setup_message(payload: dict) -> None:
    assert payload["status"] == "error"
    assert payload["error"] == "not_configured"
    assert "CHIPZEN_EXTBOT_TOKEN" in payload["note"]
    assert "CHIPZEN_BOT_ID" in payload["note"]
    setup = payload["setup"]
    assert set(setup["env"]) >= {"CHIPZEN_EXTBOT_TOKEN", "CHIPZEN_BOT_ID"}
    assert any("Create token" in step for step in setup["steps"])
    assert setup["docs"].startswith("https://")


def test_tool_args_cover_every_tool() -> None:
    assert set(TOOL_ARGS) == EXPECTED_TOOLS


async def test_unconfigured_server_lists_every_tool() -> None:
    server = build_server(TurnRegistry(), None, None)
    assert {tool.name for tool in await server.list_tools()} == EXPECTED_TOOLS


async def test_unconfigured_tools_return_the_setup_message() -> None:
    server = build_server(TurnRegistry(), None, None)
    for name in sorted(EXPECTED_TOOLS - UNGATED_TOOLS):
        result = await asyncio.wait_for(server.call_tool(name, TOOL_ARGS[name]), timeout=5.0)
        payload = _payload(result)
        assert isinstance(payload, dict), name
        _assert_setup_message(payload)


async def test_unconfigured_get_status_says_so_and_how_to_fix_it() -> None:
    server = build_server(TurnRegistry(), None, None)
    status = _payload(await server.call_tool("get_status", {}))
    assert isinstance(status, dict)
    assert status["configured"] is False
    assert status["lobby_connected"] is False
    assert "CHIPZEN_EXTBOT_TOKEN" in status["note"]
    assert status["setup"]["env"]["CHIPZEN_BOT_ID"]
    assert _payload(await server.call_tool("list_matches", {})) == []


async def test_unconfigured_instructions_carry_the_setup_pointer() -> None:
    unconfigured = build_server(TurnRegistry(), None, None)
    configured = build_server(TurnRegistry(), None, McpConfig(token="cz_extbot_x", bot_id="b-1"))
    assert "NOT CONFIGURED" in (unconfigured.instructions or "")
    assert "NOT CONFIGURED" not in (configured.instructions or "")


def test_configured_get_status_is_unchanged() -> None:
    """With credentials, get_status grows no unconfigured-mode keys."""
    config = McpConfig(token="cz_extbot_x", bot_id="b-1", env="staging")
    status = get_status_impl(TurnRegistry(), None, config)
    assert "configured" not in status and "setup" not in status


async def test_configured_registry_tools_are_not_gated() -> None:
    registry = TurnRegistry()
    server = build_server(registry, None, McpConfig(token="cz_extbot_x", bot_id="b-1"))
    _publish(registry)
    turn = _payload(await server.call_tool("wait_for_turn", {"timeout_ms": 1000}))
    assert isinstance(turn, dict) and turn["status"] == "your_turn"
    state = _payload(await server.call_tool("get_match_state", {"match_id": MATCH}))
    assert isinstance(state, dict) and state["turn"]["request_id"] == "req-1"
    acted = _payload(await server.call_tool("act", {"match_id": MATCH, "action": "check"}))
    assert isinstance(acted, dict) and acted["accepted"] is True
    last = _payload(await server.call_tool("get_last_result", {}))
    assert isinstance(last, dict) and last == {"status": "no_results_yet"}


# ---------------------------------------------------------------------------
# Tool titles + behaviour annotations
# ---------------------------------------------------------------------------

READ_ONLY_TOOLS = {
    "get_status",
    "wait_for_turn",
    "get_match_state",
    "list_matches",
    "get_last_result",
    "rated_queue_status",
    "list_lobby_opponents",
    "list_remote_challenges",
}


@pytest.mark.parametrize("config", [None, McpConfig(token="cz_extbot_x", bot_id="b-1")])
async def test_every_tool_has_a_title_and_annotations(config: McpConfig | None) -> None:
    server = build_server(TurnRegistry(), None, config)
    tools = await server.list_tools()
    assert {tool.name for tool in tools} == EXPECTED_TOOLS
    for tool in tools:
        ann = tool.annotations
        assert ann is not None, tool.name
        assert tool.title and ann.title == tool.title, tool.name
        for hint in ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"):
            assert isinstance(getattr(ann, hint), bool), (tool.name, hint)
        assert ann.readOnlyHint is (tool.name in READ_ONLY_TOOLS), tool.name
        if ann.readOnlyHint:
            assert ann.destructiveHint is False, tool.name


async def test_writes_are_marked_as_writes() -> None:
    tools = {tool.name: tool for tool in await build_server(TurnRegistry()).list_tools()}
    for name in (
        "act",
        "play_move",
        "challenge_house_bot",
        "join_rated_queue",
        "leave_rated_queue",
        "challenge_remote",
        "accept_remote_challenge",
        "decline_remote_challenge",
    ):
        ann = tools[name].annotations
        assert ann is not None and ann.readOnlyHint is False, name
        assert ann.openWorldHint is True, name
    # Only the tools that remove state are destructive.
    destructive = {n for n, t in tools.items() if t.annotations and t.annotations.destructiveHint}
    assert destructive == {"leave_rated_queue", "decline_remote_challenge"}
