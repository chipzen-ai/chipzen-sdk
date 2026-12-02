#!/usr/bin/env python3
"""Check: the C++ starter passes the SDK's conformance scenarios over a real WebSocket.

The Python, JavaScript and Rust starters run their SDK's conformance harness
in-process. The C++ starter (``starters/cpp``) has no SDK: it speaks the wire
protocol itself. So this script serves the SAME four scenarios
(``chipzen.conformance``: a full match, ``request_id`` echo over three turns,
an ``action_rejected`` retry, a retry storm) from a local WebSocket server,
plays them against the real binary or the built image, and judges the answers
with the same rules. On top of that it checks:

* every bot frame against its Layer 1 schema (``docs/protocol/TRANSPORT-PROTOCOL.md``
  section 9: no unknown fields, exactly one of ``token`` / ``ticket``, at most
  4096 bytes, the match's ``match_id``);
* the bot exits 0 after ``match_end`` (an image runs with the platform's
  poker limits, 0.25 vCPU and 512 MB);
* remote play: a mock External-API lobby and match gateway
  (``docs/EXTERNAL-API-BOT-PROTOCOL.md``): lobby ``authenticate``, ``pong``, a
  ``User-Agent`` on both handshakes, the token in ``Sec-WebSocket-Protocol``,
  a full match, and a clean exit after ``--max-matches 1``.

Nothing here reaches a Chipzen environment: the server is local and the bot
is pointed at it.

Needs Python 3.11+ and the Python SDK (``pip install -e packages/python``),
which brings ``websockets``.

Usage::

    python scripts/check_cpp_starter.py --binary starters/cpp/build/bot
    python scripts/check_cpp_starter.py --image chipzen-cpp-starter:ci
    # Docker Desktop (no host networking): reach the host by name instead
    python scripts/check_cpp_starter.py --image chipzen-cpp-starter:ci \
        --docker-host host.docker.internal

Exit status: 0 when every check passes, 1 otherwise.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass, field

from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import ConnectionClosed

from chipzen import conformance as cf

MATCH_ID = cf.MATCH_ID
REPLY_TIMEOUT_S = 5.0  # the platform's turn and handshake budget
RUN_TIMEOUT_S = 30.0
MAX_FRAME_BYTES = 4096

BOT_ID = "00000000-0000-4000-8000-0000000c0de5"
PARTICIPANT_ID = "p_conformance"
EXTBOT_TOKEN = "cz_extbot_" + "C" * 32
TOKEN_SUBPROTOCOL = "chipzen-bot-token"

# TRANSPORT-PROTOCOL.md section 9: bot messages use additionalProperties: false.
ALLOWED_FIELDS = {
    "authenticate": {"type", "match_id", "ticket", "token", "supported_versions"},
    "hello": {
        "type",
        "match_id",
        "supported_versions",
        "client_name",
        "client_version",
        "supported_games",
    },
    "turn_action": {"type", "match_id", "request_id", "action", "params"},
    "pong": {"type", "match_id"},
}
REQUIRED_FIELDS = {
    "authenticate": {"type", "match_id"},
    "hello": {"type", "match_id", "supported_versions"},
    "turn_action": {"type", "match_id", "request_id", "action"},
    "pong": {"type", "match_id"},
}


@dataclass
class Exchange:
    """What the bot sent on one match socket, and anything that went wrong."""

    received: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# The mock server side
# ---------------------------------------------------------------------------


async def play_script(ws: ServerConnection, script: list[dict], ex: Exchange) -> None:
    """Serve one match script, waiting for the bot's reply where one is due."""
    sent_all = False
    try:
        ex.received.append(await asyncio.wait_for(ws.recv(), REPLY_TIMEOUT_S))  # authenticate
        for msg in script:
            await ws.send(json.dumps(msg))
            if msg["type"] in ("hello", "turn_request", "action_rejected"):
                ex.received.append(await asyncio.wait_for(ws.recv(), REPLY_TIMEOUT_S))
        sent_all = True
        # After match_end: keep anything else the bot sends, until it closes.
        async with asyncio.timeout(REPLY_TIMEOUT_S):
            async for extra in ws:
                ex.received.append(extra)
    except TimeoutError:
        ex.problems.append(f"no reply within {REPLY_TIMEOUT_S}s (after {len(ex.received)} frames)")
    except ConnectionClosed as exc:
        if not sent_all:
            ex.problems.append(f"bot closed the socket before match_end: {exc}")


# ---------------------------------------------------------------------------
# Judging
# ---------------------------------------------------------------------------


def check_frames(ex: Exchange, credential: str) -> None:
    """Schema-check every frame and the handshake order."""
    parsed: list[dict] = []
    for raw in ex.received:
        if len(raw.encode()) > MAX_FRAME_BYTES:
            ex.problems.append(f"frame over {MAX_FRAME_BYTES} bytes: {raw[:80]}...")
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            ex.problems.append(f"frame is not JSON: {raw[:80]!r}")
            continue
        kind = msg.get("type")
        if kind not in ALLOWED_FIELDS:
            ex.problems.append(f"unexpected frame type {kind!r}")
            continue
        extra = set(msg) - ALLOWED_FIELDS[kind]
        missing = REQUIRED_FIELDS[kind] - set(msg)
        if extra:
            ex.problems.append(f"{kind} has fields the server rejects: {sorted(extra)}")
        if missing:
            ex.problems.append(f"{kind} is missing {sorted(missing)}")
        if msg.get("match_id") != MATCH_ID:
            ex.problems.append(f"{kind} carries match_id {msg.get('match_id')!r}, not {MATCH_ID!r}")
        parsed.append(msg)

    if len(parsed) < 2:
        ex.problems.append("the bot did not complete the handshake")
        return
    auth, hello = parsed[0], parsed[1]
    if auth.get("type") != "authenticate":
        ex.problems.append(f"first frame is {auth.get('type')!r}, must be authenticate")
    elif ("token" in auth) == ("ticket" in auth):
        ex.problems.append("authenticate must carry exactly one of token / ticket")
    elif auth.get(credential.split("=")[0]) != credential.split("=")[1]:
        ex.problems.append(f"authenticate did not carry the credential it was given ({credential})")
    if hello.get("type") != "hello" or "1.0" not in (hello.get("supported_versions") or []):
        ex.problems.append("second frame must be a hello listing supported_versions ['1.0']")


def judge(name: str, ex: Exchange) -> list[str]:
    """The SDK harness's pass rules for each scenario (chipzen/conformance.py)."""
    actions = cf._extract_turn_actions(ex.received)
    problems = list(ex.problems)
    if name == "connectivity_full_match":
        if not actions:
            problems.append("never sent a turn_action")
        else:
            ok, detail = cf._classify_turn_action(json.dumps(actions[0]))
            if not ok:
                problems.append(detail)
    elif name == "multi_turn_request_id_echo":
        if len(actions) < 3:
            problems.append(f"expected 3 turn_actions, saw {len(actions)}")
        for i, request_id in enumerate(["req_1", "req_2", "req_3"][: len(actions)]):
            ok, detail = cf._classify_turn_action(json.dumps(actions[i]), request_id)
            if not ok:
                problems.append(f"turn {i + 1}: {detail}")
    elif name == "action_rejected_recovery":
        if len(actions) < 2:
            problems.append(f"expected 2 turn_actions (initial + retry), saw {len(actions)}")
        else:
            retry = actions[1]
            if retry.get("request_id") != "req_1":
                problems.append(f"retry used request_id {retry.get('request_id')!r}, not 'req_1'")
            if retry.get("action") not in {"check", "fold"}:
                problems.append(f"retry sent {retry.get('action')!r}; expected check or fold")
    elif name == "retry_storm_bounded":
        if len(actions) != 4:
            problems.append(f"expected 4 turn_actions (1 + 3 retries), saw {len(actions)}")
    return problems


# ---------------------------------------------------------------------------
# Running the bot
# ---------------------------------------------------------------------------


@dataclass
class Target:
    binary: str | None
    image: str | None
    docker_host: str | None

    @property
    def bind_host(self) -> str:
        # A container without host networking reaches the server over the
        # Docker bridge, so it must listen beyond loopback.
        return "0.0.0.0" if self.docker_host else "127.0.0.1"  # noqa: S104

    @property
    def url_host(self) -> str:
        return self.docker_host or "127.0.0.1"

    def command(self, args: list[str], env: dict[str, str]) -> list[str]:
        if self.binary:
            return [self.binary, *args]
        # The platform's limits for a poker bot (docs/DEV-MANUAL.md section 7.1).
        cmd = ["docker", "run", "--rm", "--platform", "linux/amd64"]
        cmd += ["--cpus", "0.25", "--memory", "512m"]
        if not self.docker_host:
            cmd += ["--network", "host"]
        for key, value in env.items():
            cmd += ["-e", f"{key}={value}"]
        return [*cmd, str(self.image), *args]


async def run_bot(target: Target, args: list[str], env: dict[str, str]) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        *target.command(args, env),
        env={**os.environ, **env},
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), RUN_TIMEOUT_S)
    except TimeoutError:
        proc.kill()
        out, _ = await proc.communicate()
        return -1, out.decode(errors="replace")
    return proc.returncode or 0, out.decode(errors="replace")


async def run_scenario(target: Target, name: str, script_fn: Callable[[], list[dict]]) -> list[str]:
    ex = Exchange()
    finished = asyncio.Event()

    async def handler(ws: ServerConnection) -> None:
        await play_script(ws, script_fn(), ex)
        finished.set()

    async with serve(handler, target.bind_host, 0) as server:
        port = server.sockets[0].getsockname()[1]
        url = f"ws://{target.url_host}:{port}/ws/match/{MATCH_ID}/bot"
        code, output = await run_bot(target, [url], {"CHIPZEN_TOKEN": "conformance"})
    check_frames(ex, "token=conformance")
    problems = judge(name, ex)
    if not finished.is_set():
        problems.append("the bot never connected")
    if code != 0:
        problems.append(f"bot exited with {code}")
    if problems:
        problems.append("bot output:\n" + output)
    return problems


async def run_remote(target: Target) -> list[str]:
    """Mock lobby + gateway: one matched, one full match, then a clean exit."""
    ex = Exchange()
    problems: list[str] = []
    pongs = 0

    def select_subprotocol(_conn: ServerConnection, offered: list[str]) -> str | None:
        return TOKEN_SUBPROTOCOL if TOKEN_SUBPROTOCOL in offered else None

    async def lobby(ws: ServerConnection) -> None:
        nonlocal pongs
        try:
            auth = json.loads(await asyncio.wait_for(ws.recv(), REPLY_TIMEOUT_S))
            if auth != {"type": "authenticate", "token": EXTBOT_TOKEN}:
                problems.append(f"lobby authenticate was {auth}")
            await ws.send(
                json.dumps(
                    {
                        "type": "hello",
                        "match_id": BOT_ID,
                        "seq": 1,
                        "server_ts": "2026-04-13T14:30:05.123Z",
                        "supported_versions": ["1.0"],
                        "selected_version": "1.0",
                        "server_name": "chipzen",
                        "endpoint": "lobby",
                    }
                )
            )
            await ws.send(json.dumps({"type": "lobby_state", "note": "an unknown frame to ignore"}))
            await ws.send(
                json.dumps(
                    {
                        "type": "matched",
                        "match_id": MATCH_ID,
                        "participant_id": PARTICIPANT_ID,
                        "gateway_ws_url": f"/ws/external/match/{MATCH_ID}/{PARTICIPANT_ID}",
                        "rated": False,
                    }
                )
            )

            async def heartbeat() -> None:
                while True:
                    await asyncio.sleep(0.3)
                    await ws.send(json.dumps({"type": "ping"}))

            beat = asyncio.create_task(heartbeat())
            try:
                async with asyncio.timeout(RUN_TIMEOUT_S):
                    async for raw in ws:
                        msg = json.loads(raw)
                        if msg.get("type") == "pong":
                            pongs += 1
                        elif msg.get("type") != "hello":
                            problems.append(f"unexpected lobby frame {msg}")
            finally:
                beat.cancel()
        except (TimeoutError, ConnectionClosed) as exc:
            problems.append(f"lobby: {type(exc).__name__}: {exc}")

    async def gateway(ws: ServerConnection) -> None:
        offered = ws.request.headers.get("Sec-WebSocket-Protocol", "")
        if [p.strip() for p in offered.split(",")] != [TOKEN_SUBPROTOCOL, EXTBOT_TOKEN]:
            problems.append(f"gateway Sec-WebSocket-Protocol was {offered!r}")
        await play_script(ws, cf._full_match_script(), ex)

    async def handler(ws: ServerConnection) -> None:
        if not ws.request.headers.get("User-Agent"):
            problems.append(f"no User-Agent on {ws.request.path}")
        if ws.request.path == f"/ws/external/bot/{BOT_ID}":
            await lobby(ws)
        elif ws.request.path == f"/ws/external/match/{MATCH_ID}/{PARTICIPANT_ID}":
            await gateway(ws)
        else:
            problems.append(f"dialed an unexpected path {ws.request.path}")

    async with serve(handler, target.bind_host, 0, select_subprotocol=select_subprotocol) as server:
        port = server.sockets[0].getsockname()[1]
        lobby_url = f"ws://{target.url_host}:{port}/ws/external/bot/{BOT_ID}"
        args = ["run-external", "--url", lobby_url, "--max-matches", "1"]
        # The token and bot id go in through the environment, as the README advises.
        env = {"CHIPZEN_EXTBOT_TOKEN": EXTBOT_TOKEN, "CHIPZEN_BOT_ID": BOT_ID}
        code, output = await run_bot(target, args, env)

    check_frames(ex, f"token={EXTBOT_TOKEN}")
    problems += judge("connectivity_full_match", ex)
    if pongs == 0:
        problems.append("the bot never answered a lobby ping")
    if code != 0:
        problems.append(f"bot exited with {code}")
    if problems:
        problems.append("bot output:\n" + output)
    return problems


SCENARIOS: list[tuple[str, Callable[[], list[dict]]]] = [
    ("connectivity_full_match", cf._full_match_script),
    ("multi_turn_request_id_echo", cf._multi_turn_script),
    ("action_rejected_recovery", cf._action_rejected_script),
    ("retry_storm_bounded", cf._retry_storm_script),
]


async def main_async(target: Target) -> int:
    failed = 0
    names = [name for name, _ in cf.SCENARIOS]
    if names != [name for name, _ in SCENARIOS]:
        # The SDK added or renamed a scenario: add it here too.
        ours = [name for name, _ in SCENARIOS]
        print(f"FAIL: the SDK's scenarios are {names}; this script runs {ours}")
        return 1
    runs = [(name, run_scenario(target, name, fn)) for name, fn in SCENARIOS]
    runs.append(("external_api_remote_match", run_remote(target)))
    for name, coro in runs:
        problems = await coro
        print(f"{'FAIL' if problems else 'pass'}  {name}")
        for problem in problems:
            print("      " + problem.replace("\n", "\n      "))
        failed += bool(problems)
    return 1 if failed else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--binary", help="path to the built bot executable")
    group.add_argument("--image", help="tag of the built bot image")
    parser.add_argument("--docker-host", help="host name a container uses to reach this machine")
    args = parser.parse_args()
    return asyncio.run(main_async(Target(args.binary, args.image, args.docker_host)))


if __name__ == "__main__":
    sys.exit(main())
