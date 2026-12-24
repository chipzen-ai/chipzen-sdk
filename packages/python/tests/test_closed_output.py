"""A bot whose output nobody reads any more plays on, with its own answers.

``python bot.py 2>&1 | head``: each bot is a process of its own whose stdout and
stderr are a pipe that is closed already.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import websockets

SRC = Path(__file__).resolve().parents[1] / "src"
TURNS = 20

BOT = """
import asyncio, logging, sys
from chipzen import Action, Bot, run_external_bot
from chipzen.client import run_bot

url, how = sys.argv[1:]

class Loud(Bot):
    def decide(self, state):
        if how == "print":
            print("thinking", flush=True)
            print("thinking", file=sys.stderr)
        else:
            logging.warning("thinking")
        return Action.call()

logging.basicConfig(level=logging.INFO)
if "/lobby" in url:
    asyncio.run(run_external_bot(Loud(), url=url, token="t", max_matches=1))
else:
    asyncio.run(run_bot(url, Loud(), token="t"))
"""


async def _play(path: str, how: str) -> tuple[int | None, list[str]]:
    """The bot's exit code and its answers in one poker match."""
    answers: list[str] = []

    async def server(ws, *_) -> None:
        async def send(**frame) -> None:
            await ws.send(json.dumps({"match_id": "m1", **frame}))

        async def ask() -> None:
            await send(
                type="turn_request",
                request_id=f"req_{len(answers)}",
                valid_actions=["fold", "check", "call"],
                state={"hand_number": 1, "phase": "preflop"},
            )

        requested = ws.request.path if hasattr(ws, "request") else ws.path
        async for raw in ws:
            frame = json.loads(raw)
            if "/lobby" in requested:
                if frame["type"] == "authenticate":
                    await send(type="hello", endpoint="lobby")
                    await send(
                        type="matched",
                        participant_id="p1",
                        gateway_ws_url="/ws/external/match/m1/p1",
                    )
            elif frame["type"] == "authenticate":
                await send(type="hello", selected_version="1.0", game_type="nlhe")
            elif frame["type"] == "hello":
                await ask()
            elif frame["type"] == "turn_action":
                answers.append(frame["action"])
                if len(answers) < TURNS:
                    await ask()
                else:
                    await send(type="match_end", reason="complete", results=[])

    async with websockets.serve(server, "127.0.0.1", 0) as running:
        port = running.sockets[0].getsockname()[1]
        read, write = os.pipe()
        os.close(read)
        env = {**os.environ, "PYTHONPATH": str(SRC)}
        url = f"ws://127.0.0.1:{port}{path}"
        bot = subprocess.Popen(
            [sys.executable, "-c", BOT, url, how],
            stdin=subprocess.DEVNULL,
            stdout=write,
            stderr=write,
            env=env,
        )
        os.close(write)
        try:
            code = await asyncio.wait_for(asyncio.to_thread(bot.wait), 30)
        finally:
            bot.kill()
    return code, answers


@pytest.mark.parametrize("how", ["print", "logging"])
@pytest.mark.parametrize("path", ["/ws/match/m1/bot", "/ws/external/bot/b1/lobby"])
async def test_a_bot_with_closed_output_plays_its_own_match(path, how):
    code, answers = await _play(path, how)
    assert answers == ["call"] * TURNS  # "check" would be the SDK's answer
    assert code == 0
