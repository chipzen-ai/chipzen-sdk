"""One poker session, played through the real MCP tools against the fake platform.

The agent below makes a fixed list of tool calls in two matches: one it plays
itself, and one it never answers, so that the bridge falls back. What the client
sent and what the tools replied is compared with
``data/poker_session_0_3_4.json``, which is this module's output with
``chipzen-mcp`` 0.3.4 and ``chipzen-bot`` 0.8.1 installed from PyPI::

    python tests/poker_session.py > tests/data/poker_session_0_3_4.json
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import chipzen
from mcp.server.fastmcp import FastMCP

from chipzen_mcp.bridge import ExternalSession, TurnRegistry
from chipzen_mcp.config import McpConfig
from chipzen_mcp.server import build_server

# The SDK's fake lobby and match gateway. Appended, so that nothing in this
# package's tests is shadowed.
sys.path.append(str(Path(__file__).resolve().parents[2] / "python" / "tests"))
from fake_remote_platform import (  # noqa: E402
    TOKEN,
    FakeRemotePlatform,
    ScriptedMatch,
)

_TABLE = [{"seat": 0, "participant_id": "p-0", "is_self": True}, {"seat": 1, "is_self": False}]


def _turn(request_id: str, valid_actions: list[str], **state: Any) -> dict[str, Any]:
    return {
        "type": "turn_request",
        "seat": 0,
        "request_id": request_id,
        "timeout_ms": 30000,
        "valid_actions": valid_actions,
        "state": {
            "hand_number": 1,
            "phase": "preflop",
            "board": [],
            "your_hole_cards": ["Ah", "Kd"],
            "pot": 150,
            "your_stack": 9900,
            "opponent_stacks": [9950],
            "to_call": 0,
            "min_raise": 200,
            "max_raise": 9900,
            "action_history": [{"seat": 1, "action": "call", "amount": 50}],
            **state,
        },
    }


def _match(clock_ms: int, turns: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {"type": "match_start", "seats": _TABLE, "turn_timeout_ms": clock_ms},
        {"type": "round_start", "round_id": "r1", "state": {"hand_number": 1, "dealer_seat": 1}},
        *turns,
        {
            "type": "round_result",
            "round_id": "r1",
            "result": {"hand_number": 1, "winner_seats": [0], "pot": 300, "payouts": [300, 0]},
        },
        {
            "type": "match_end",
            "reason": "complete",
            "results": [{"seat": 0, "rank": 1, "score": 10150}, {"seat": 1, "rank": 2}],
        },
    ]


PLAYED = _match(
    30_000,
    [
        _turn("req_1", ["check", "raise", "fold"]),
        _turn("req_2", ["check", "raise"], phase="flop", board=["2s", "7d", "Tc"]),
        _turn("req_3", ["call", "raise", "fold"], phase="turn", board=["2s", "7d", "Tc", "Kh"]),
    ],
)
#: The clock leaves the bridge 100 ms before it falls back.
UNANSWERED = _match(
    1_600, [_turn("req_1", ["check", "raise"]), _turn("req_2", ["call", "fold"], to_call=100)]
)


class Agent:
    """Calls the tools as an MCP client does, and keeps every reply."""

    def __init__(self, server: FastMCP) -> None:
        self._server = server
        self.replies: list[str] = []

    async def peek(self, tool: str, **args: Any) -> list[Any]:
        result: Any = await self._server.call_tool(tool, args)
        content = result[0] if isinstance(result, tuple) else result
        return [json.loads(block.text) for block in content]

    async def call(self, tool: str, **args: Any) -> Any:
        reply = await self.peek(tool, **args)
        self.replies.append(f"{tool}{json.dumps(args)} -> {json.dumps(_steady(reply))}")
        return reply[0] if reply else None

    async def finished(self, match_id: str) -> None:
        for _ in range(1000):
            if any(m["match_id"] == match_id and m["finished"] for m in await self._matches()):
                return
            await asyncio.sleep(0.01)
        raise AssertionError(f"{match_id} did not finish")

    async def _matches(self) -> list[Any]:
        return await self.peek("list_matches")


def _steady(value: Any) -> Any:
    """``value`` without the clock readings, which differ on every run."""
    if isinstance(value, dict):
        return {
            k: "<time>" if k in ("remaining_ms", "lobby_state_since") else _steady(v)
            for k, v in value.items()
        }
    return [_steady(v) for v in value] if isinstance(value, list) else value


async def play(supported_games: tuple[str, ...] | None = None) -> dict[str, Any]:
    """Play the session; ``supported_games=None`` is the default configuration."""
    played = ScriptedMatch("m1", "poker", PLAYED)
    unanswered = ScriptedMatch("m2", "poker", UNANSWERED)
    go_on = asyncio.Event()
    script = [played.matched(), go_on, unanswered.matched(rated=True)]
    async with FakeRemotePlatform([played, unanswered], [script]) as platform:
        extra: dict[str, Any] = (
            {} if supported_games is None else {"supported_games": supported_games}
        )
        config = McpConfig(token=TOKEN, bot_id="b1", lobby_url=platform.lobby_url, **extra)
        registry = TurnRegistry()
        session = ExternalSession(config, registry)
        agent = Agent(build_server(registry, session, config))
        session.start()
        try:
            await agent.call("wait_for_turn")
            await agent.call("get_status")
            await agent.call("get_match_state", match_id="m1")
            await agent.call("list_matches")
            await agent.call("act", match_id="m1", action="e2e4")
            await agent.call("act", match_id="m1", action="raise", request_id="req_1")
            await agent.call("act", match_id="m1", action="check", request_id="req_0")
            await agent.call("act", match_id="m1", action="check", request_id="req_1")
            await agent.call("wait_for_turn")
            await agent.call("act", match_id="m1", action="raise", amount=400, request_id="req_2")
            await agent.call("wait_for_turn")
            await agent.call("act", match_id="m1", action="all_in", request_id="req_3")
            await agent.finished("m1")
            await agent.call("act", match_id="m1", action="fold")
            await agent.call("wait_for_turn", timeout_ms=0)
            await agent.call("list_matches")
            await agent.call("get_last_result")
            await agent.call("get_match_state", match_id="m1")
            await agent.call("get_last_result", match_id="m1")
            await agent.call("get_last_result", match_id="m1")
            go_on.set()
            await agent.finished("m2")
            await agent.call("list_matches")
            await agent.call("get_last_result", match_id="m2")
        finally:
            assert await asyncio.to_thread(session.stop)
    assert platform.problems == []
    version = f'"client_version": "{chipzen.__version__}"'
    return {
        "frames": {
            match.match_id: [f.replace(version, '"client_version": "<sdk>"') for f in match.sent]
            for match in (played, unanswered)
        },
        "replies": agent.replies,
    }


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", newline="\n")  # type: ignore[union-attr]
    print(json.dumps(asyncio.run(play()), indent=1, ensure_ascii=False))
