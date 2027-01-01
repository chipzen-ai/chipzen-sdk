#!/usr/bin/env python3
"""Check: the Python, MCP and Rust packages work as a user installs them.

The other jobs test the source tree, where the command, the library and the files
beside them are always there. This script builds each package as the release
workflow does, installs it in an empty folder outside the repo, and uses it:

* ``chipzen-bot``: ``chipzen-sdk init`` with every template, ``validate``, then
  ``run-external`` plays a match with the created bot, and with one that raises;
* ``chipzen-mcp``, beside the ``chipzen-bot`` just built: an MCP client starts it
  over stdio, without a token and with one, and plays poker and chess. Once with
  the newest libraries and once with the oldest ones it allows;
* the two Rust crates: the packaged command creates a project, whose tests and
  match run on the packaged library.

The other side of each match is ``packages/python/tests/fake_remote_platform.py``,
on a local port. Nothing here reaches a Chipzen environment. The JavaScript package
has the same check in ``scripts/check_js_packed_cli.mjs``.

Needs Python 3.11+ with ``pip install build``, and for ``rust`` a stable cargo. Usage::

    python scripts/check_installed_packages.py                 # all three
    python scripts/check_installed_packages.py python mcp
    python scripts/check_installed_packages.py python --python python3.10

``--python`` installs and uses the packages with another Python. ``mcp`` needs 3.11+
there too.

Exit status: 0 when every check passes, 1 otherwise.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parent.parent
PACKAGES = ("python", "mcp", "rust")
MATCH_TIMEOUT_S = 60

# Raises to 400, which the SDK never does by itself: its own answers are check and fold.
# It gets the amount from a file and a package beside it, and imports one of them late.
RAISING_BOT = {
    "raising.py": """\
from strategy import AMOUNT

from chipzen import Action, Bot


class MyBot(Bot):
    def decide(self, state):
        from engine.eval import double

        return Action.raise_to(double(AMOUNT))
""",
    "strategy.py": "AMOUNT = 200\n",
    "engine/__init__.py": "",
    "engine/eval.py": "def double(amount):\n    return 2 * amount\n",
}

SEATS = [
    {"seat": 0, "participant_id": "p-0", "is_self": True},
    {"seat": 1, "is_self": False},
]


# -- the outer half: build and install, with only the standard library ---------


def run(command: list[Any], cwd: Path, **env: str) -> None:
    print("$", *command, flush=True)
    clean = {
        k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "VIRTUAL_ENV")
    }
    subprocess.run(
        [str(part) for part in command], cwd=cwd, env={**clean, **env}, check=True
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument(
        "packages", nargs="*", help=f"any of {', '.join(PACKAGES)} (default: all)"
    )
    parser.add_argument(
        "--python", default=sys.executable, help="the Python to install into"
    )
    parser.add_argument("--in", dest="work", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    packages = args.packages or list(PACKAGES)
    if unknown := set(packages) - set(PACKAGES):
        parser.error(f"unknown package: {', '.join(sorted(unknown))}")
    if args.work:  # started below, by the Python that has the packages installed
        return asyncio.run(use(packages, args.work))

    with tempfile.TemporaryDirectory(prefix="chipzen-installed-") as tmp:
        work = Path(tmp).resolve()
        try:
            install_python(packages, work, args.python)
            if "rust" in packages:
                install_rust(work)
            python = work / "venv" / "bin" / "python"
            run([python, Path(__file__).resolve(), *packages, "--in", work], work)
        except subprocess.CalledProcessError as exc:
            print(f"FAIL: exit code {exc.returncode} from {exc.cmd[0]}")
            return 1
    return 0


def install_python(packages: list[str], work: Path, interpreter: str) -> None:
    """The wheels, in a new environment. The stand-in platform needs ``chipzen-bot`` too."""
    for package in ["python", "mcp"] if "mcp" in packages else ["python"]:
        build = [sys.executable, "-m", "build", "--outdir", work / "dist"]
        run([*build, REPO / "packages" / package], work)
    run([interpreter, "-m", "venv", "venv"], work)
    pip = [work / "venv" / "bin" / "python", "-m", "pip", "install", "--quiet"]
    # Together, so that chipzen-mcp gets this chipzen-bot and not a published one. A
    # chipzen-mcp that needs a newer chipzen-bot than the one in this repo fails here.
    run([*pip, *sorted((work / "dist").glob("*.whl"))], work)
    if "mcp" in packages:  # and once with the oldest versions it says it works with
        pyproject = (REPO / "packages" / "mcp" / "pyproject.toml").read_text("utf-8")
        oldest = re.findall(r'^ *"(chipzen-bot|mcp)>=([\d.]+)', pyproject, re.MULTILINE)
        assert len(oldest) == 2, f"minimum versions not found: {oldest}"
        run([interpreter, "-m", "venv", "oldest"], work)
        pip[0] = work / "oldest" / "bin" / "python"
        (wheel,) = (work / "dist").glob("chipzen_mcp-*.whl")
        pins = [f"{name}=={version}" for name, version in oldest]
        run([*pip, "--find-links", work / "dist", wheel, *pins], work)


def install_rust(work: Path) -> None:
    """The unpacked crates and the command built from them, outside the workspace."""
    target = {"CARGO_TARGET_DIR": str(work / "target")}
    manifest = REPO / "packages" / "rust" / "Cargo.toml"
    package = [
        "cargo",
        "package",
        "--workspace",
        "--allow-dirty",
        "--no-verify",
        "--quiet",
    ]
    run([*package, "--manifest-path", manifest], work, **target)
    rust = work / "rust"
    for crate in (work / "target" / "package").glob("*.crate"):
        with tarfile.open(crate) as archive:
            archive.extractall(rust, filter="data")
    (library,) = rust.glob("chipzen-bot-*")
    (command,) = rust.glob("chipzen-sdk-*")
    # In place of the registry, for every project below this folder.
    (rust / ".cargo").mkdir()
    (rust / ".cargo" / "config.toml").write_text(
        f"[patch.crates-io]\nchipzen-bot = {{ path = {json.dumps(str(library))} }}\n"
    )
    run(["cargo", "build", "--quiet"], command, **target)


# -- the inner half: use what was installed ------------------------------------


async def use(packages: list[str], work: Path) -> int:
    import chipzen

    installed = Path(chipzen.__file__).resolve()
    assert installed.is_relative_to(work), (
        f"chipzen is not the installed package: {installed}"
    )
    sys.path.append(str(REPO / "packages" / "python" / "tests"))  # fake_remote_platform

    checks = {"python": check_python, "mcp": check_mcp, "rust": check_rust}
    failed = False
    for package in PACKAGES:
        if package in packages:
            print(f"-- {package}", flush=True)
            try:
                await checks[package](work)
            except (AssertionError, TimeoutError) as exc:
                failed = True
                print(f"FAIL {package}: {str(exc) or type(exc).__name__}", flush=True)
    return int(failed)


async def command(args: list[Any], cwd: Path, timeout: int = 600, **env: str) -> str:
    """Run an installed command, and return its output. A failure shows it.

    The default ``timeout`` is long enough for a cargo build.
    """
    shown = " ".join(str(arg).rpartition("/")[2] for arg in args)
    with tempfile.TemporaryFile() as log:
        process = await asyncio.create_subprocess_exec(
            *(str(arg) for arg in args),
            cwd=cwd,
            env={**os.environ, **env},
            stdin=asyncio.subprocess.DEVNULL,
            stdout=log,
            stderr=log,
        )
        try:
            ended = f"exit code {await asyncio.wait_for(process.wait(), timeout)}"
        except asyncio.TimeoutError:  # not yet the built-in one on 3.10
            ended = f"still running after {timeout} s"
            process.kill()
            await process.wait()
        log.seek(0)
        output = log.read().decode(errors="replace")
    assert ended == "exit code 0", f"{shown}: {ended}\n{output}"
    print("ok  ", shown, flush=True)
    return output


def poker_match() -> Any:
    from fake_remote_platform import ScriptedMatch

    turn = {
        "type": "turn_request",
        "seat": 0,
        "timeout_ms": 5000,
        "valid_actions": ["check", "raise", "fold"],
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
        },
    }
    end = {
        "type": "match_end",
        "reason": "complete",
        "results": [{"seat": 0, "rank": 1}],
    }
    frames = [
        {"type": "match_start", "seats": SEATS, "turn_timeout_ms": 5000},
        *({**turn, "request_id": f"req_{n}"} for n in (1, 2, 3)),
        end,
    ]
    return ScriptedMatch("poker-1", "poker", frames)


def step_match(game: str) -> Any:
    """Recorded requests of ``game``, from the fixtures in the package, as one match."""
    from importlib.resources import files

    from chipzen.bigbadbots_validate import GAME_CONFIG
    from fake_remote_platform import ScriptedMatch

    folder = files("chipzen") / "fixtures" / game
    if game == "bigbadbots":  # one request for each of its four calls
        calls = ["choose_body", "bid", "fit", "act"]
        pairs = [
            json.loads((folder / f"{c}.json").read_text("utf-8"))["pairs"][0]
            for c in calls
        ]
        start = {"type": "match_start", "game_config": GAME_CONFIG}
    else:
        fixture = json.loads((folder / "move.json").read_text("utf-8"))
        pairs, start = fixture["pairs"][:3], fixture["match_start"]
    end = {
        "type": "match_end",
        "reason": "complete",
        "results": [{"seat": 0, "rank": 1}],
    }
    start = {**start, "seats": SEATS, "turn_timeout_ms": 1000}
    match = ScriptedMatch(
        "step-1", "poker", [start, *(p["request"] for p in pairs), end]
    )
    match.game_type = game
    block = {"game_type": game, "variant": game, "state_shape": game}
    match.matched_extra = {"game_type": game, "game": block}
    match.hello_extra = {"game": block}
    return match


def legal(request: dict[str, Any], answer: dict[str, Any]) -> bool:
    from chipzen.bigbadbots_validate import check_turn_action

    if request["state"]["phase"] in ("choose_body", "bid", "fit", "act"):
        return check_turn_action(request, json.dumps(answer)).verdict == "ok"
    if "legal_moves" in request["state"]:  # chess and Fog of War
        move = answer["params"].get("move")
        return answer["action"] == "move" and move in request["state"]["legal_moves"]
    return answer["action"] in request["valid_actions"]


async def play(
    args: list[Any], cwd: Path, match: Any, toml: Path, bot_id: bool = True
) -> None:
    """``args`` plays ``match`` as a remote bot, and every answer is the bot's own."""
    from fake_remote_platform import TOKEN, FakeRemotePlatform

    async with FakeRemotePlatform([match]) as platform:
        settings = f'[external_api]\nurl = "{platform.lobby_url}"\ntoken = "{TOKEN}"\n'
        toml.write_text(settings + ('bot_id = "b1"\n' if bot_id else ""))
        output = await command(
            [*args, "--max-matches", "1"], cwd, timeout=MATCH_TIMEOUT_S
        )
    assert not platform.problems, f"{platform.problems}\n{output}"
    requests = [frame for frame in match._frames if frame["type"] == "turn_request"]
    played = f"{len(match.answers)} of {len(requests)} requests answered"
    assert len(match.answers) == len(requests), f"{played}\n{output}"
    wrong = [a for q, a in zip(requests, match.answers, strict=True) if not legal(q, a)]
    assert not wrong, f"not legal: {wrong}\n{output}"
    assert "answer was replaced" not in output, (
        f"the SDK answered for the bot\n{output}"
    )


async def check_python(work: Path) -> None:
    from importlib.metadata import distribution

    from chipzen.scaffold import TEMPLATES

    sdk = work / "venv" / "bin" / "chipzen-sdk"
    package = distribution("chipzen-bot")
    for name in ("chipzen-sdk", "chipzen"):
        output = await command([sdk.with_name(name), "--version"], work)
        assert output == f"chipzen-bot {package.version}\n", output
    licence = package.read_text("licenses/LICENSE")
    assert licence == (REPO / "LICENSE").read_text("utf-8"), "the wheel has no LICENSE"
    for template in TEMPLATES:
        name = f"{template}-bot"
        await command([sdk, "init", name, "--template", template], work)
        if template == "chess-uci":
            continue  # it needs a chess engine; the chess-pack job has one
        await command([sdk, "validate", ".", "--no-color"], work / name)
        is_poker = template in ("poker", "python")
        match = poker_match() if is_poker else step_match(template)
        await play(
            [sdk, "run-external", "bot.py"],
            work / name,
            match,
            work / name / "chipzen.toml",
        )

    # The bot's own answers arrive, also when it is started from another folder.
    for name, text in RAISING_BOT.items():
        path = work / "raising" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    match = poker_match()
    args = [sdk, "run-external", "raising/raising.py"]
    await play(args, work, match, work / "chipzen.toml")
    assert [a["action"] for a in match.answers] == ["raise"] * 3, match.answers


async def check_mcp(work: Path) -> None:
    from importlib.metadata import distribution

    licence = distribution("chipzen-mcp").read_text("licenses/LICENSE")
    assert licence == (REPO / "LICENSE").read_text("utf-8"), "the wheel has no LICENSE"
    for venv in ("venv", "oldest"):
        try:
            await check_mcp_server(work, work / venv / "bin" / "chipzen-mcp")
        except AssertionError as exc:
            raise AssertionError(f"in {venv}: {exc}") from None


async def check_mcp_server(work: Path, server: Path) -> None:
    from fake_remote_platform import CHESS_MOVES, TOKEN, ChessMatch, FakeRemotePlatform

    # Without this option of the SDK, the server never shows a waiting challenge.
    code = "import chipzen, inspect; print(inspect.signature(chipzen.run_external_bot))"
    options = await command([server.with_name("python"), "-c", code], work)
    assert "on_challenge" in options, f"chipzen-bot is too old: {options}"

    async with mcp_client(work, server) as call:
        status = await call("get_status")
        assert status["configured"] is False, status
        assert (await call("wait_for_turn"))["error"] == "not_configured"
    print("ok   chipzen-mcp without a token", flush=True)

    poker, chess = poker_match(), ChessMatch("chess-1", 0)
    async with FakeRemotePlatform([poker, chess]) as platform:
        env = {
            "CHIPZEN_EXTBOT_TOKEN": TOKEN,
            "CHIPZEN_BOT_ID": "b1",
            "CHIPZEN_LOBBY_URL": platform.lobby_url,
            "CHIPZEN_SUPPORTED_GAMES": "poker,chess",
        }
        async with mcp_client(work, server, **env) as call:
            while not (poker.over.is_set() and chess.over.is_set()):
                turn = await call("wait_for_turn", timeout_ms=1000)
                if "request_id" not in turn:
                    status = await call("get_status")
                    assert not status["session_error"], status
                    continue
                ids = {key: turn[key] for key in ("match_id", "request_id")}
                if turn["match_id"] == chess.match_id:
                    move = CHESS_MOVES[turn["state"]["ply"]]
                    reply = await call("act", action=move, **ids)
                else:
                    reply = await call("act", action="raise", amount=400, **ids)
                assert reply.get("accepted"), reply
    assert not platform.problems, platform.problems
    assert [a["action"] for a in poker.answers] == ["raise"] * 3, poker.answers
    print("ok   chipzen-mcp played poker and chess", flush=True)


@contextlib.asynccontextmanager
async def mcp_client(work: Path, command: Path, **env: str) -> Any:
    """Start the installed server over stdio; yields a function that calls a tool."""
    from importlib.metadata import version

    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    server = StdioServerParameters(command=str(command), env=env)
    failure: Exception | None = None
    log = (work / "chipzen-mcp.log").open("w+")
    async with (
        stdio_client(server, errlog=log) as streams,
        ClientSession(*streams) as session,
    ):

        async def call(tool: str, **args: Any) -> dict[str, Any]:
            result = await session.call_tool(tool, args)
            text = result.content[0].text  # type: ignore[union-attr]
            assert not result.isError, f"{tool}: {text}"
            reply: dict[str, Any] = json.loads(text)
            return reply

        try:
            async with asyncio.timeout(MATCH_TIMEOUT_S):
                info = (await session.initialize()).serverInfo
                assert info.version == version("chipzen-mcp"), info
                yield call
        except Exception as exc:
            failure = exc  # raised here, the task groups would wrap it
    with log:
        if failure is not None:
            log.seek(0)
            raise AssertionError(
                f"{str(failure) or type(failure).__name__}\n{log.read()}"
            )


async def check_rust(work: Path) -> None:
    rust, target = work / "rust", work / "target"
    license = (REPO / "LICENSE").read_bytes()
    for crate in rust.glob("chipzen-*"):
        file = crate / "LICENSE"
        assert file.is_file() and file.read_bytes() == license, f"no LICENSE in {crate}"
    sdk = target / "debug" / "chipzen-sdk"
    env = {"CARGO_TARGET_DIR": str(target)}
    await command([sdk, "init", "my_bot"], rust)
    project = rust / "my_bot"
    # The version `init` pins must be the one packaged here. If not, cargo ignores the
    # patch and takes a published one.
    tree = await command(
        ["cargo", "tree", "--package", "chipzen-bot", "--depth", "0"], project
    )
    used = [line for line in tree.splitlines() if line.startswith("chipzen-bot v")]
    assert used and str(rust) in used[0], (
        f"the new project does not use this crate:\n{tree}"
    )
    await command(["cargo", "test", "--quiet"], project, **env)
    await command([sdk, "validate", ".", "--no-color"], project, **env)
    # Its check is also the SDK's own answer, so the bot that plays the match raises.
    source = project / "src" / "main.rs"
    code = source.read_text()
    assert "Action::Check\n" in code, (
        "the new project's bot no longer checks: change this test"
    )
    source.write_text(code.replace("Action::Check\n", "Action::Draw(vec![])\n"))
    try:
        await command(["cargo", "test", "--quiet"], project, **env)
    except AssertionError as exc:
        assert "decide() returned draw, not one of" in str(exc), exc
    else:
        raise AssertionError("cargo test passes a bot whose action is not on offer")
    source.write_text(code.replace("Action::Check\n", "Action::Raise(400)\n"))
    await command(["cargo", "build", "--quiet"], project, **env)
    match = poker_match()
    args = [target / "debug" / "bot", "run-external"]
    # The url is enough: no bot_id.
    await play(args, project, match, project / "chipzen.toml", bot_id=False)
    assert [a["action"] for a in match.answers] == ["raise"] * 3, match.answers


if __name__ == "__main__":
    sys.exit(main())
