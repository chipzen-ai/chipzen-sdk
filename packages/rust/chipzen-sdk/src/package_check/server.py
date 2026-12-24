"""The message server of the package check: ``chipzen-sdk validate``'s last step.

THE LIMIT. This file plays back recorded messages, and that is all it may ever
do. It sends a fixed list of server messages for one hand, always the same ones
in the same order, whatever the bot answers. For each recorded question it checks
that the reply is well formed, is one of the actions the recorded message
offered, and came within the time limit. It deals no cards, knows no rules, plays
no opponent, reports no result or score, and cannot run a second hand. It does
not even know which game it is playing back: what a reply may hold is written in
the recording, next to the question. If a game needs more than that, the game
does not belong here.

It runs in its own container (standard library only), started by the Python,
JavaScript and Rust command lines alike. They send this file to ``python -`` with
one more line, ``main(<the game's recording>)``. The bot's container shares this
container's network, which has no way out, so ``127.0.0.1:8765`` is all the bot
can reach. The first line printed is ``ready``; the last is the verdict, as JSON.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import time
from typing import Any

#: How long the bot has to start and connect, and to finish the handshake.
CONNECT_SECONDS = 60.0
HANDSHAKE_SECONDS = 10.0
#: The longest message the platform accepts from a bot (close code 4008).
MAX_MESSAGE_BYTES = 4096
#: Messages a client may send at any time; they answer nothing.
NOT_ANSWERS = ("pong", "client_ready", "hello", "authenticate")


class CheckFailedError(Exception):
    """The bot failed the check. The text is shown to the builder.

    ``gone`` says that the bot closed the connection, so it may be crashing.
    """

    def __init__(self, text: str, *, gone: bool = False) -> None:
        super().__init__(text)
        self.gone = gone


class DisconnectedError(Exception):
    """The bot closed the connection."""


class Connection:
    """The server side of one WebSocket connection (RFC 6455), text messages only."""

    def __init__(self, sock: socket.socket) -> None:
        self._sock = sock
        self._buffer = b""
        #: What the bot calls itself, which for an SDK bot names the SDK's version.
        self.user_agent = ""

    def _read(self, count: int, deadline: float) -> bytes:
        while len(self._buffer) < count:
            self._sock.settimeout(max(deadline - time.monotonic(), 0.001))
            try:
                data = self._sock.recv(65536)
            except socket.timeout:
                raise TimeoutError from None
            except OSError:
                data = b""
            if not data:
                raise DisconnectedError
            self._buffer += data
        taken, self._buffer = self._buffer[:count], self._buffer[count:]
        return taken

    def upgrade(self, deadline: float) -> bool:
        """Answer the HTTP upgrade request. False when it is not one."""
        head = b""
        while not head.endswith(b"\r\n\r\n") and len(head) < 65536:
            head += self._read(1, deadline)
        headers = {}
        for line in head.decode("latin-1").split("\r\n")[1:]:
            name, _, value = line.partition(":")
            headers[name.strip().lower()] = value.strip()
        key = headers.get("sec-websocket-key")
        if key is None:
            return False
        self.user_agent = headers.get("user-agent", "")
        digest = hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
        self._send_raw(
            b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            b"Sec-WebSocket-Accept: " + base64.b64encode(digest) + b"\r\n\r\n"
        )
        return True

    def _send_raw(self, data: bytes) -> None:
        self._sock.settimeout(HANDSHAKE_SECONDS)
        try:
            self._sock.sendall(data)
        except OSError:
            raise DisconnectedError from None

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        size = len(payload)
        if size < 126:
            length = bytes([size])
        elif size < 65536:
            length = b"\x7e" + size.to_bytes(2, "big")
        else:
            length = b"\x7f" + size.to_bytes(8, "big")
        self._send_raw(bytes([0x80 | opcode]) + length + payload)

    def send(self, message: Any) -> None:
        self._send_frame(0x1, json.dumps(message).encode())

    def receive(self, deadline: float) -> Any:
        """The bot's next message, decoded. Pings are answered on the way."""
        text = b""
        while True:
            first, second = self._read(2, deadline)
            size = second & 0x7F
            if size >= 126:
                size = int.from_bytes(self._read(2 if size == 126 else 8, deadline), "big")
            if len(text) + size > MAX_MESSAGE_BYTES:
                raise CheckFailedError(
                    f"the bot sent a message of more than {MAX_MESSAGE_BYTES} bytes, which the "
                    "platform refuses"
                )
            mask = self._read(4, deadline) if second & 0x80 else bytes(4)
            data = bytes(byte ^ mask[i % 4] for i, byte in enumerate(self._read(size, deadline)))
            opcode = first & 0x0F
            if opcode == 0x8:
                raise DisconnectedError
            if opcode == 0x9:
                self._send_frame(0xA, data)
            elif opcode != 0xA:
                text += data
                if first & 0x80:
                    break
        try:
            return json.loads(text)
        except ValueError:
            raise CheckFailedError(
                f"the bot sent a message that is not JSON: {text[:80]!r}"
            ) from None


def problem_with(question: dict[str, Any], message: Any) -> str | None:
    """What is wrong with the bot's reply to a recorded question, or ``None``.

    ``question["send"]["valid_actions"]`` lists the actions the message offered;
    ``question["answer"]`` says what each action's params must hold: a value from
    ``one_of``, a whole number from ``min`` to ``max``, or (``{}``) an object.
    """
    request = question["send"]
    if not isinstance(message, dict) or message.get("type") != "turn_action":
        return f"it sent {json.dumps(message)[:120]} instead of a turn_action"
    if message.get("request_id") != request["request_id"]:
        return "the reply's request_id is not the question's"
    action = message.get("action")
    if action not in request["valid_actions"]:
        return f"it answered {action!r}; the message offered {', '.join(request['valid_actions'])}"
    params = message.get("params", {})
    if not isinstance(params, dict):
        return "the reply's params are not an object"
    for name, rule in question["answer"].get(action, {}).items():
        value = params.get(name)
        if "one_of" in rule:
            if value not in rule["one_of"]:
                return f"{action} {name} {value!r} is not one the message offered"
        elif "min" in rule:
            whole = isinstance(value, int) and not isinstance(value, bool)
            if not whole or not rule["min"] <= value <= rule["max"]:
                return (
                    f"{action} {name} {value!r} is not a whole number from {rule['min']} "
                    f"to {rule['max']}, the range the message offered"
                )
        elif not isinstance(value, dict):
            return f"{action} {name} {value!r} is not an object"
    return None


def play_back(connection: Connection, steps: list[dict[str, Any]]) -> str:
    """Go through the recorded steps once, in order. Returns what to report."""
    total = sum("name" in step for step in steps)
    answered, slowest = 0, 0.0
    waiting_for = "connecting"
    try:
        for step in steps:
            if "wait_for" in step:
                waiting_for = f"sending its {step['wait_for']} message"
                _wait_for(connection, step)
                continue
            if "name" in step:
                waiting_for = f"answering question {answered + 1} of {total} ({step['name']})"
            connection.send(step["send"])
            if "name" not in step:
                continue
            asked = time.monotonic()
            deadline = asked + step["send"]["timeout_ms"] / 1000
            message = connection.receive(deadline)
            while isinstance(message, dict) and message.get("type") in NOT_ANSWERS:
                message = connection.receive(deadline)
            slowest = max(slowest, time.monotonic() - asked)
            problem = problem_with(step, message)
            if problem is not None:
                raise CheckFailedError(f"illegal reply when {waiting_for}: {problem}")
            answered += 1
    except TimeoutError:
        seconds = step["send"]["timeout_ms"] / 1000 if "send" in step else HANDSHAKE_SECONDS
        raise CheckFailedError(
            f"too late: the bot was still {waiting_for} after {seconds:g} s, the time limit"
        ) from None
    except DisconnectedError:
        raise CheckFailedError(
            f"the bot closed the connection instead of {waiting_for}", gone=True
        ) from None
    what = "the recorded question" if total == 1 else f"all {total} recorded questions"
    return f"answered {what} in time (slowest {slowest * 1000:.0f} ms)"


def _wait_for(connection: Connection, step: dict[str, Any]) -> None:
    """Take one message of the handshake."""
    kind = step["wait_for"]
    message = connection.receive(time.monotonic() + HANDSHAKE_SECONDS)
    if not isinstance(message, dict) or message.get("type") != kind:
        raise CheckFailedError(f"the bot sent something else instead of its {kind} message")
    for field, wanted in step.get("must_list", {}).items():
        listed = message.get(field)
        if not isinstance(listed, list) or wanted not in listed:
            raise CheckFailedError(f"the bot's {kind} message does not list {wanted!r} in {field}")


def main(recording: dict[str, Any]) -> None:
    port = int(os.environ.get("PKGCHECK_PORT", "8765"))
    with socket.create_server(("127.0.0.1", port)) as listener:
        print("ready", flush=True)
        started = time.monotonic()
        deadline = started + CONNECT_SECONDS
        connection = None
        try:
            while True:
                listener.settimeout(max(deadline - time.monotonic(), 0.001))
                sock, _ = listener.accept()
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                connection = Connection(sock)
                try:
                    if connection.upgrade(deadline):
                        break
                except DisconnectedError:
                    pass
                sock.close()
            took = time.monotonic() - started
            report = play_back(connection, recording["steps"])
            verdict = {"ok": True, "message": f"it connected after {took:.1f} s and {report}"}
        except TimeoutError:
            text = f"the bot did not connect to CHIPZEN_WS_URL within {CONNECT_SECONDS:g} s"
            verdict = {"ok": False, "message": text}
        except CheckFailedError as failed:
            verdict = {"ok": False, "message": str(failed), "gone": failed.gone}
        verdict["user_agent"] = connection.user_agent if connection is not None else ""
        print(json.dumps(verdict), flush=True)
