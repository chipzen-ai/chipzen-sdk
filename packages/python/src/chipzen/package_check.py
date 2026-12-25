"""The package check: the last step of ``chipzen-sdk validate``.

It builds the bot's Docker image, starts it the way the platform's upload review
does (its own entrypoint, the same environment variables, memory and sandbox, no
network) and plays one recorded hand to it. In poker it then starts it once more, for
a question at a table of three players: a real match never changes its table.

THE LIMIT: recorded messages only. No dealing, no rules, no opponent, no result or
score, and no way to chain hands into a match. The messages and the program that
sends them are in ``fixtures/package_check``; ``server.py`` there says what may
never be added. This module only starts containers and prints what happened.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any, Literal

DATA_DIR = Path(__file__).parent / "fixtures" / "package_check"

QUESTION = (
    "Also test the finished package? It builds your Docker image and starts your bot, "
    "about 1 minute the first time, less after that. [Y/n] "
)
ON_FLAG, OFF_FLAG = "--package-check", "--no-package-check"

#: How much of the bot's own output a failure shows.
LOG_LINES, LOG_WIDTH = 15, 200

#: How the line starts that the SDK writes when it answers in place of the bot
#: (``chipzen.replaced.REPLACED``). Such an answer is legal, so only this line tells.
REPLACED = "chipzen-sdk: your bot's answer was replaced: "
#: What the SDK up to 0.10.0 logs instead, for a crash only, before the traceback.
OLD_CRASH = "Bot.decide() raised an exception"
#: The same from the JavaScript and Rust SDKs, whose starters our CI plays with this check.
OTHER_CRASH = re.compile(r"chipzen-sdk: bot decide\(\) threw |^thread '.*' (\(\d+\) )?panicked at ")


@dataclass(frozen=True)
class Outcome:
    """What the step did: ``message`` is a skip's reason, or the check's report."""

    status: Literal["pass", "fail", "skip"]
    message: str


class _CouldNotRunError(Exception):
    """Docker, not the bot, stopped the check."""


def someone_there() -> bool:
    """Whether a person can answer a question here."""
    return not os.environ.get("CI") and sys.stdin.isatty() and sys.stdout.isatty()


def package_check(
    bot_dir: Path,
    game: str,
    *,
    wanted: bool | None = None,
    ask: Callable[[str], str] | None = None,
    docker: Sequence[str] = ("docker",),
    engine_check: Callable[[Sequence[str], str, str], Outcome] | None = None,
) -> Outcome:
    """Offer the check, and run it unless something says not to.

    ``wanted`` is what the flags say (``None``: neither was given). ``ask`` puts
    the question to the person; ``None`` when nobody is there to answer.
    ``engine_check`` runs a chess engine in the image, given docker, the image and
    docker's processor: a bridge bot whose engine is dead answers the recorded
    hand well, with the SDK's fallback moves.
    """
    if wanted is False:
        return Outcome("skip", f"{OFF_FLAG} was given")
    if wanted is None and ask is None:
        return Outcome("skip", f"nobody here to ask; {ON_FLAG} runs it")
    arch = _docker_arch(docker)
    if arch is None:
        return Outcome("skip", "it needs Docker, which is not installed")
    if arch == "":
        return Outcome("skip", "Docker is not running, or not set to Linux containers")
    if wanted is None and ask is not None:
        try:
            answer = ask(QUESTION).strip().lower()
        except EOFError:
            print()
            return Outcome("skip", f"nobody here to ask; {ON_FLAG} runs it")
        if answer not in ("", "y", "yes"):
            return Outcome("skip", f"you chose to skip it; {ON_FLAG} runs it")
    try:
        return _run(bot_dir, game, list(docker), arch, engine_check)
    except _CouldNotRunError as problem:
        return Outcome("skip", str(problem))


def _docker_arch(docker: Sequence[str]) -> str | None:
    """The processor Docker runs on, ``""`` when it does not run, ``None`` without Docker."""
    command = [*docker, "version", "--format", "{{.Server.Os}}/{{.Server.Arch}}"]
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=30)
    except subprocess.TimeoutExpired:
        return ""
    except OSError:
        return None
    system, _, arch = done.stdout.strip().partition("/")
    return arch if done.returncode == 0 and system == "linux" else ""


def _run(
    bot_dir: Path,
    game: str,
    docker: list[str],
    arch: str,
    engine_check: Callable[[Sequence[str], str, str], Outcome] | None = None,
) -> Outcome:
    data = json.loads((DATA_DIR / "recordings.json").read_text(encoding="utf-8"))
    recording = data["games"][game]
    name = f"pkgcheck-{uuid.uuid4().hex[:10]}"
    image = f"{name}:bot"

    print("Building the package (docker build)...", flush=True)
    build = [*docker, "build", "--platform", "linux/amd64", "-t", image, str(bot_dir.resolve())]
    if subprocess.run(build, stdin=subprocess.DEVNULL).returncode != 0:
        return Outcome("fail", "docker build failed; its output is above")
    try:
        root = _root_problem(docker, image)
        if root is not None:
            return Outcome("fail", root)
        engine = ""
        if engine_check is not None:
            print("Running your engine in the image, about 2 minutes...", flush=True)
            checked = engine_check(docker, image, arch)
            if checked.status != "pass":
                return checked
            engine = f"{checked.message}. Then "
        print("Starting your bot...", flush=True)
        outcome = _play_recording(data, recording, recording["steps"], docker, arch, image, name)
        if outcome.status == "pass" and "steps_three_players" in recording:
            print("Starting it again, at a table of three players...", flush=True)
            steps = recording["steps_three_players"]
            again = _play_recording(data, recording, steps, docker, arch, image, f"{name}-3")
            message = f"at a table of three players, {again.message}"
            if again.status == "pass":
                message = f"{outcome.message}; {message}"
            outcome = Outcome(again.status, message)
    finally:
        _quiet([*docker, "rmi", "-f", image])
    return Outcome("pass", engine + outcome.message) if outcome.status == "pass" else outcome


def _play_recording(
    data: dict[str, Any],
    recording: dict[str, Any],
    steps: list[dict[str, Any]],
    docker: list[str],
    arch: str,
    image: str,
    name: str,
) -> Outcome:
    """Start the package and play ``steps``, one recorded hand, to it."""
    server_name, bot_name = f"{name}-server", f"{name}-bot"
    limits = ["--memory", recording["memory"], "--memory-swap", recording["memory"]]
    if arch == "amd64":  # elsewhere the package is emulated, which is slow enough
        limits += ["--cpus", recording["cpus"]]
    run = [*docker, "run", "--rm", "--name"]
    server_command = [
        *(*run, server_name, "-i", "--network", "none"),
        *(data["server_image"], "python", "-u", "-"),
    ]
    bot_command = [
        *(*run, bot_name, "--network", f"container:{server_name}"),
        *(*data["bot_args"], *limits, image),
    ]
    program = (DATA_DIR / "server.py").read_text(encoding="utf-8")
    # A JSON string is also a Python string literal.
    program += f"\nmain(json.loads({json.dumps(json.dumps({'steps': steps}))}))\n"
    try:
        with tempfile.TemporaryFile() as log:
            stop = [*docker, "rm", "-f", bot_name]
            verdict, exit_code = _play(server_command, program, bot_command, stop, log)
            log.seek(0)
            output = log.read().decode("utf-8", "replace").strip()
    finally:
        _quiet([*docker, "rm", "-f", bot_name, server_name])

    if exit_code == 125:  # docker's own code for "docker run itself failed"
        raise _CouldNotRunError(f"Docker could not start the bot's container: {output[-300:]}")
    replaced = _replaced_answer(output)
    if replaced is None and verdict is not None and verdict["ok"]:
        return Outcome("pass", verdict["message"])
    message = verdict["message"] if verdict is not None else "the bot stopped before it was done"
    if replaced is not None:
        message = replaced.rstrip(".")  # whatever else went wrong comes after it
    elif exit_code is not None:
        message += f"; it exited with code {exit_code}"
        if exit_code == 137:
            message += f" (it may have used more than its {recording['memory']} of memory)"
    if arch != "amd64":
        message += ". This computer emulates the platform's processor, which is slower"
    if output:
        tail = "\n".join(f"      {line[:LOG_WIDTH]}" for line in output.splitlines()[-LOG_LINES:])
        message += f". The bot's last output:\n{tail}"
    return Outcome("fail", message)


def _replaced_answer(output: str) -> str | None:
    """What to say when the bot's output shows that the SDK answered in its place."""
    lines = output.splitlines()
    for line in lines:
        _, found, reason = line.partition(REPLACED)
        if found:
            return f"the SDK had to answer in place of your bot: {reason.strip()}"
        if OTHER_CRASH.search(line):
            return f"the SDK had to answer in place of your bot: {line.strip()}"
    for number, line in enumerate(lines):
        if OLD_CRASH in line:
            # The traceback follows; its last line, the first one not indented, names the error.
            after = (text for text in lines[number + 2 :] if text and not text.startswith(" "))
            error = next(after, "see its output")
            return (
                f"the SDK had to answer in place of your bot: decide() crashed: {error}. "
                "It sent fold, or the game's default answer, instead."
            )
    return None


def _root_problem(docker: list[str], image: str) -> str | None:
    command = [*docker, "image", "inspect", "--format", "{{.Config.User}}", image]
    done = subprocess.run(command, capture_output=True, text=True)
    if done.returncode != 0:
        raise _CouldNotRunError(f"Docker could not read the package: {done.stderr.strip()[-300:]}")
    if done.stdout.strip().split(":")[0] in ("", "root", "0"):
        return (
            "the package runs as root, which the platform refuses. Add a user and a USER line "
            "before the ENTRYPOINT, as the starter's Dockerfile does"
        )
    return None


def _play(
    server_command: list[str],
    program: str,
    bot_command: list[str],
    stop_bot: list[str],
    log: IO[bytes],
) -> tuple[dict[str, Any] | None, int | None]:
    """Run both containers. Returns the server's verdict and the bot's exit code, if any."""
    server = subprocess.Popen(
        server_command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8"
    )
    bot = None
    try:
        assert server.stdin is not None and server.stdout is not None
        try:
            server.stdin.write(program)
            server.stdin.close()
        except OSError:
            pass  # it ended already; the missing "ready" says so
        if server.stdout.readline().strip() != "ready":
            raise _CouldNotRunError("Docker could not start the local message server (see above)")
        bot = subprocess.Popen(
            bot_command, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT
        )
        while server.poll() is None and bot.poll() is None:
            time.sleep(0.05)
        _wait(server, 2)  # a bot that stopped: the server notices, if they were connected
        server.kill()
        last_line = server.stdout.read().strip()
        verdict = json.loads(last_line) if last_line else None
        if verdict is None or verdict.get("gone"):
            _wait(bot, 2)  # for the last output of a bot that is crashing
        exit_code = bot.poll()
        if exit_code is None:
            # docker hands over the last of the bot's output when the container ends.
            _quiet(stop_bot)
            _wait(bot, 10)
        return verdict, exit_code
    finally:
        for process in (server, bot):
            if process is not None:
                process.kill()
                process.wait()


def _wait(process: subprocess.Popen[Any], seconds: float) -> None:
    try:
        process.wait(timeout=seconds)
    except subprocess.TimeoutExpired:
        pass


def _quiet(command: list[str]) -> None:
    subprocess.run(command, capture_output=True)
