"""A stand-in for the ``docker`` command, for the package check's tests.

Containers are plain processes: a ``...-server`` container runs the program it
gets on stdin, a ``...-bot`` container runs the bot that FAKE_BOT names. Every
command line is appended to FAKE_DOCKER_LOG as JSON.

Real containers have a network of their own, so the server's port 8765 is always
free. Here the server takes any free port and keeps it, and the bot of
``--network container:<server>`` looks it up. No test picks a port beforehand:
between choosing and using it, another process could take it.

Environment:
    FAKE_DOCKER      ``stopped``, ``windows``, ``no-build`` or ``no-server``
    FAKE_USER        the image's USER (default 10001)
    FAKE_ENGINE      for ``run --entrypoint python``: the command (JSON) of the
                     engine that the image's bot starts, or ``killed``
    FAKE_SAVE        ``docker save``: the bytes to write, or ``broken``
    FAKE_SIZES       ``docker history``: the layers' sizes (default "1000 0")
    FAKE_BOT         ``good``, ``crash``, ``late``, ``illegal``, ``silent``,
                     ``docker-error``, or a folder with a Python bot.py to run
    FAKE_SAYS        what the ``good`` bot prints before its first answer
    FAKE_SAYS_THREE  the same, only when it is asked with more than one opponent
    FAKE_AGENT       the ``good`` bot's User-Agent header
"""

import base64
import contextlib
import json
import os
import runpy
import signal
import socket
import sys
import tempfile
import time
import types


def answer(request):
    state, action = request["state"], request["valid_actions"][0]
    if "legal_moves" in state:
        params = {"move": state["legal_moves"][-1]}
    elif action == "choose_body":
        params = {"body": state["offer"][0]["id"]}
    elif action == "bid":
        params = {"amount": 0}
    elif action == "fit":
        params = {"fit": {}}
    else:
        params = {}
    return {"action": action, "params": params}


def play(mode, port):
    """A tiny WebSocket client: the least a bot must do."""
    sock = socket.create_connection(("127.0.0.1", port))
    stream = sock.makefile("rb")
    key = base64.b64encode(b"0123456789abcdef").decode()
    sock.sendall(
        f"GET /ws HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
        f"Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: {key}\r\n"
        f"User-Agent: {os.environ.get('FAKE_AGENT', 'fake')}\r\n\r\n".encode()
    )
    while stream.readline().strip():
        pass

    def send(message):
        data = json.dumps(message).encode()
        # The mask is all zeros, so the data goes out as it is.
        sock.sendall(b"\x81" + bytes([0x80 | 126]) + len(data).to_bytes(2, "big") + bytes(4) + data)

    says = os.environ.get("FAKE_SAYS", "")
    send({"type": "authenticate"})
    while head := stream.read(2):
        size = head[1]
        if size >= 126:
            size = int.from_bytes(stream.read(2 if size == 126 else 8), "big")
        data = stream.read(size)
        if head[0] & 0x0F != 1:
            return
        message = json.loads(data)
        if message["type"] == "hello":
            games = ["poker", "chess", "fogofwar", "bigbadbots"]
            send({"type": "hello", "supported_games": games})
        elif message["type"] == "turn_request":
            if len(message["state"].get("opponent_stacks", [])) > 1:
                says = says or os.environ.get("FAKE_SAYS_THREE", "")
            if says:
                print(says, file=sys.stderr, flush=True)
                says = ""
            if mode == "late":
                time.sleep(60)
            reply = {"action": "dance"} if mode == "illegal" else answer(message)
            send({"type": "turn_action", "request_id": message["request_id"], **reply})


def run_server(name):
    """The program on stdin, on a port that the system picks when it binds."""
    create_server = socket.create_server

    def listen(address, **options):
        listener = create_server(address, **options)
        with open(port_file(name), "w", encoding="utf-8") as file:
            file.write(str(listener.getsockname()[1]))
        return listener

    socket.create_server = listen
    os.environ["PKGCHECK_PORT"] = "0"
    exec(compile(sys.stdin.read(), "server.py", "exec"), {"__name__": "server"})


def run_bot(env, network):
    mode = os.environ.get("FAKE_BOT", "good")
    if mode == "docker-error":
        print("docker: no such runtime")
        return 125
    if mode == "crash":
        print("FileNotFoundError: ranges.json")
        return 1
    if mode == "silent":
        time.sleep(60)
    with open(port_file(network.removeprefix("container:")), encoding="utf-8") as file:
        port = file.read()
    if os.path.isdir(mode):
        for name, value in env.items():
            os.environ[name] = value.replace("8765", port)
        sys.path.insert(0, mode)
        runpy.run_path(os.path.join(mode, "bot.py"), run_name="bot")["main"]()
    else:
        play(mode, int(port))
    return 0


def run_probe():
    """The program on stdin, next to a ``bot`` module with a bridge to FAKE_ENGINE."""
    from chipzen.chess_uci import UciBridgeBot

    if os.environ["FAKE_ENGINE"] == "killed":
        return 137
    command = json.loads(os.environ["FAKE_ENGINE"])
    settings = {"engine_path": command[0], "engine_args": command[1:], "startup_timeout_ms": 5000}
    module = types.ModuleType("bot")
    module.MyEngine = type("MyEngine", (UciBridgeBot,), settings)
    sys.modules["bot"] = module
    exec(compile(sys.stdin.read(), "probe.py", "exec"), {"__name__": "__main__"})
    return 0


def pid_file(name):
    return os.path.join(tempfile.gettempdir(), f"fake-docker-{name}.pid")


def port_file(name):
    return os.path.join(tempfile.gettempdir(), f"fake-docker-{name}.port")


def remove(names):
    """``docker rm -f``: ends the bot's process if it still runs."""
    for name in names:
        with contextlib.suppress(OSError):
            os.remove(port_file(name))
        try:
            with open(pid_file(name), encoding="utf-8") as file:
                os.kill(int(file.read()), signal.SIGTERM)
            os.remove(pid_file(name))
        except (OSError, ValueError):
            pass


def main(args):
    if log := os.environ.get("FAKE_DOCKER_LOG"):
        with open(log, "a", encoding="utf-8") as file:
            file.write(json.dumps(args) + "\n")
    mode = os.environ.get("FAKE_DOCKER", "")
    if args[0] == "version":
        if mode == "stopped":
            print("Cannot connect to the Docker daemon", file=sys.stderr)
            return 1
        print("windows/amd64" if mode == "windows" else "linux/amd64")
    elif args[0] == "build":
        return 1 if mode == "no-build" else 0
    elif args[:2] == ["image", "inspect"]:
        print(os.environ.get("FAKE_USER", "10001"))
    elif args[0] == "history":
        print(os.environ.get("FAKE_SIZES", "1000 0").replace(" ", "\n"))
    elif args[0] == "save":
        data = os.environ.get("FAKE_SAVE", "an image")
        sys.stdout.write(data)
        return 1 if data == "broken" else 0
    elif args[0] == "run" and "--entrypoint" in args:
        return run_probe()
    elif args[0] == "run" and args[args.index("--name") + 1].endswith("-server"):
        if mode == "no-server":
            return 125
        run_server(args[args.index("--name") + 1])
    elif args[:2] == ["rm", "-f"]:
        remove(args[2:])
    elif args[0] == "run":
        name = pid_file(args[args.index("--name") + 1])
        with open(name, "w", encoding="utf-8") as file:
            file.write(str(os.getpid()))
        env = [args[i + 1] for i, arg in enumerate(args) if arg == "--env"]
        try:
            network = args[args.index("--network") + 1]
            return run_bot(dict(item.split("=", 1) for item in env), network)
        finally:
            os.remove(name)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
