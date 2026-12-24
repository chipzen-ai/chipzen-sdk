"""``validate`` on a UCI bridge bot runs the engine, or says that it did not.

It used to look for ``/bot/engine/engine`` (the path inside the image) on the
builder's computer, find nothing, answer every request with the SDK's fallback
move and report that all checks passed.
"""

from __future__ import annotations

import functools
import json
import shutil
import socket
import sys
from pathlib import Path

import pytest

import chipzen
from chipzen import chess_validate, package_check, validate
from chipzen.chess_uci import UciBridgeBot, UciEngine, UciEngineError
from chipzen.validate import validate_bot

STARTER = Path(__file__).parents[1] / "starters" / "chess" / "uci-bridge"
FIXTURES = Path(chipzen.__file__).parent / "fixtures" / "chess" / "move.json"

FAKE_DOCKER = [sys.executable, str(Path(__file__).parent / "fake_docker.py")]

#: A UCI "engine" that knows the recorded requests: it answers the last legal
#: move (the fallback is the first), or whatever ``ANSWER`` says.
ENGINE = """\
#!{python}
import json, sys

ANSWER = {answer!r}
MODE = {mode!r}
goes = 0
moves = {{}}
for pair in json.load(open({fixtures!r}, encoding="utf-8"))["pairs"]:
    state = pair["request"]["state"]
    moves[(state["start_fen"], tuple(state["moves"]))] = state["legal_moves"][-1]
best = "0000"
for line in sys.stdin:
    line = line.strip()
    if line == "uci":
        print("uciok", flush=True)
    elif line == "isready":
        print("readyok", flush=True)
    elif line.startswith("position fen "):
        fen, _, played = line[len("position fen "):].partition(" moves ")
        best = moves[(fen, tuple(played.split()))]
    elif line.startswith("go"):
        goes += 1
        if MODE == "clock" and "wtime" not in line:
            continue
        if MODE == "third" and goes % 3 or MODE == "most" and goes % 6 == 0:
            print("bestmove (none)", flush=True)
            continue
        print("bestmove", ANSWER or best, flush=True)
    elif line == "quit":
        break
"""


def engine_source(answer: str = "", mode: str = "") -> str:
    """``ENGINE``. ``clock`` answers only a ``go`` with ``wtime``.

    ``third`` answers one in three, ``most`` five in six.
    """
    return ENGINE.format(python=sys.executable, answer=answer, mode=mode, fixtures=str(FIXTURES))


runs_scripts = pytest.mark.skipif(
    sys.platform == "win32", reason="Windows cannot run a script named `engine` directly"
)


@pytest.fixture
def bot(tmp_path, monkeypatch) -> Path:
    monkeypatch.delenv("CHIPZEN_UCI_ENGINE", raising=False)
    folder = tmp_path / "bot"
    shutil.copytree(STARTER, folder, ignore=shutil.ignore_patterns("__pycache__"))
    return folder


def _write_engine(path: Path, answer: str = "", mode: str = "") -> None:
    path.write_text(engine_source(answer, mode), "utf-8")
    path.chmod(0o755)


def _by_name(folder: Path) -> dict[str, tuple[str, str]]:
    return {name: (severity, message) for severity, name, message in validate_bot(folder)}


def test_the_starter_without_an_engine_fails_and_says_where_it_goes(bot, caplog):
    results = _by_name(bot)
    severity, message = results["chess_engine"]
    assert severity == "fail"
    assert "No engine at engine/engine" in message
    # Nothing was tested, so nothing is reported as passed; and no log noise.
    assert "chess_move" not in results
    assert caplog.records == []
    # It is the only thing wrong with the starter.
    assert [name for name, (sev, _) in results.items() if sev != "pass"] == ["chess_engine"]


@runs_scripts
def test_the_engine_in_the_bot_folder_is_run(bot):
    _write_engine(bot / "engine" / "engine")
    results = _by_name(bot)
    assert [r for r in results.values() if r[0] != "pass"] == []
    severity, message = results["chess_engine"]
    assert severity == "pass" and str(bot / "engine" / "engine") in message
    assert results["chess_move"][0] == "pass"


@runs_scripts
def test_the_environment_variable_wins(bot, tmp_path, monkeypatch):
    _write_engine(tmp_path / "other")
    monkeypatch.setenv("CHIPZEN_UCI_ENGINE", str(tmp_path / "other"))
    severity, message = _by_name(bot)["chess_engine"]
    assert severity == "pass" and str(tmp_path / "other") in message


@runs_scripts
def test_an_engine_with_no_usable_move_fails(bot):
    _write_engine(bot / "engine" / "engine", answer="a1a1")
    severity, message = _by_name(bot)["chess_engine"]
    assert severity == "fail" and "gave no usable move" in message


def _clock_times(bot: Path) -> None:
    text = (bot / "bot.py").read_text("utf-8")
    assert text.count("clock_times = False") == 1
    (bot / "bot.py").write_text(text.replace("clock_times = False", "clock_times = True"), "utf-8")


@runs_scripts
def test_an_engine_that_reads_only_the_clock_fails_and_says_what_to_set(bot, caplog):
    _write_engine(bot / "engine" / "engine", mode="clock")
    severity, message = _by_name(bot)["chess_engine"]
    assert severity == "fail" and "gave no usable move on 42 of 42" in message
    assert "--clock-times" in message and "clock_times = True" in message

    _clock_times(bot)
    results = _by_name(bot)
    assert [r for r in results.values() if r[0] != "pass"] == []


@runs_scripts
def test_an_engine_that_misses_most_moves_fails(bot):
    _write_engine(bot / "engine" / "engine", mode="third")
    severity, message = _by_name(bot)["chess_engine"]
    assert severity == "fail" and "on 28 of 42" in message


@runs_scripts
def test_an_engine_that_misses_a_few_moves_is_a_warning_with_the_number(bot, capsys):
    _write_engine(bot / "engine" / "engine", mode="most")
    severity, message = _by_name(bot)["chess_engine"]
    assert severity == "warn" and "gave no usable move on 7 of 42" in message
    code, printed = _validate(capsys, bot, "--no-package-check")
    assert code == 0 and "[WARN] chess_engine" in printed and "on 7 of 42" in printed


def test_clock_times_with_an_older_sdk_in_the_image_fails(bot, monkeypatch):
    _clock_times(bot)
    _put(bot, elf())
    monkeypatch.delattr(UciBridgeBot, "clock_times")
    severity, message = _by_name(bot)["chess_engine"]
    assert severity == "fail" and "too old" in message and "requirements.txt" in message


# --- An engine that does not start here -------------------------------------------


def elf(machine: int = 62) -> bytes:
    """The start of an ELF program: enough to be recognised, not enough to run."""
    head = b"\x7fELF" + bytes([2, 1, 1, 0]) + bytes(8)
    return head + (2).to_bytes(2, "little") + machine.to_bytes(2, "little") + bytes(44)


def _put(bot: Path, content: bytes, mode: int = 0o755) -> Path:
    engine = bot / "engine" / "engine"
    engine.write_bytes(content)
    engine.chmod(mode)
    return engine


@pytest.fixture
def cannot_run(monkeypatch):
    """This computer, as one of another kind: it refuses to start any engine."""

    def _set(computer: str | None, error: type[OSError] = OSError):
        def refuse(self):
            exc = error(8, "Exec format error")
            raise UciEngineError(f"cannot start the UCI engine {self.command!r}: {exc}") from exc

        monkeypatch.setattr(chess_validate, "_other_computer", lambda: computer)
        monkeypatch.setattr(UciEngine, "start", refuse)

    return _set


@pytest.mark.parametrize("computer", ["Windows", "macOS", "Linux on aarch64"])
def test_a_linux_engine_on_another_computer_is_one_clear_warning(bot, cannot_run, computer, caplog):
    _put(bot, elf())
    cannot_run(computer)
    results = _by_name(bot)
    severity, message = results["chess_engine"]
    assert severity == "warn"
    assert "YOUR ENGINE WAS NOT TESTED" in message and f"({computer})" in message
    assert "engine/engine is a Linux program" in message
    assert "Not checked: that the engine starts" in message
    assert "--package-check" in message and "chess-pack" in message
    assert "chess_move" not in results
    assert caplog.records == []
    assert [name for name, (sev, _) in results.items() if sev != "pass"] == ["chess_engine"]


@pytest.mark.skipif(sys.platform == "linux", reason="a computer that cannot run Linux programs")
def test_it_is_so_on_a_real_one(bot):
    _put(bot, elf())
    assert _by_name(bot)["chess_engine"][0] == "warn"


@pytest.mark.parametrize(
    "content, words",
    [
        (elf(machine=183), "built for arm64"),
        (b"MZ" + bytes(60), "Windows program"),
        (b"", "is empty"),
        (b"\x7fELF not really", "not a Linux program"),
    ],
)
@pytest.mark.parametrize("computer", ["Windows", None])
def test_a_file_a_seat_cannot_run_fails_everywhere(bot, cannot_run, computer, content, words):
    _put(bot, content)
    cannot_run(computer)
    results = _by_name(bot)
    severity, message = results["chess_engine"]
    assert severity == "fail" and words in message
    assert "No move was tested" in message and "NOT TESTED" not in message
    assert "chess_move" not in results


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no executable bit")
def test_an_engine_that_is_not_executable(bot):
    _put(bot, b"#!/bin/sh\n", mode=0o644)
    severity, message = _by_name(bot)["chess_engine"]
    assert severity == "fail" and "chmod +x engine/engine" in message


@runs_scripts
@pytest.mark.parametrize(
    "script, words",
    [
        ("#!/bin/sh\necho no network file >&2\nexit 3\n", "no network file"),
        ("#!/bin/sh\nexit 3\n", "exited with code 3"),
        ("#!/bin/sh\nkill -SEGV $$\n", "stopped by signal 11"),
        ("#!/no/such/interpreter\n", "what is missing is the program that starts it"),
    ],
)
def test_an_engine_that_crashes_is_not_called_a_linux_file(bot, script, words):
    _put(bot, script.encode())
    results = _by_name(bot)
    severity, message = results["chess_engine"]
    assert severity == "fail" and words in message
    assert "does not start on this computer" in message and "NOT TESTED" not in message
    assert "chess_move" not in results


def test_a_crash_is_a_crash_on_any_computer(bot, monkeypatch):
    # A build for this computer, named by the environment, that stops at once.
    monkeypatch.setenv("CHIPZEN_UCI_ENGINE", sys.executable)
    monkeypatch.setattr(UciBridgeBot, "engine_args", ("-c", "import sys; sys.exit('no book')"))
    severity, message = _by_name(bot)["chess_engine"]
    assert severity == "fail" and "no book" in message and "NOT TESTED" not in message


def test_a_bridge_bot_with_its_own_path_and_no_engine_fails(bot):
    text = (bot / "bot.py").read_text("utf-8")
    (bot / "bot.py").write_text(
        text.replace('engine_path = "/bot/engine/engine"', 'engine_path = "/nowhere/fish"'),
        "utf-8",
    )
    severity, message = _by_name(bot)["chess_engine"]
    assert severity == "fail" and "no engine file at /nowhere/fish" in message


# --- The command line -------------------------------------------------------------


def _validate(capsys, bot: Path, *args: str) -> tuple[int, str]:
    try:
        validate.validate_cli([str(bot), "--no-color", *args])
        code = 0
    except SystemExit as stop:
        code = stop.code
    return code, capsys.readouterr().out


def test_the_last_line_does_not_read_as_if_the_engine_was_tested(bot, cannot_run, capsys):
    _put(bot, elf())
    cannot_run("Windows")
    code, printed = _validate(capsys, bot, "--no-package-check")
    assert code == 0
    last = printed.rstrip().splitlines()[-1]
    assert last.startswith("YOUR ENGINE WAS NOT TESTED")
    assert "checks passed" not in printed.lower()


@pytest.fixture
def docker(monkeypatch, tmp_path):
    """``package_check`` with the fake docker, whose image holds the given engine."""
    with socket.create_server(("127.0.0.1", 0)) as free:
        monkeypatch.setenv("PKGCHECK_PORT", str(free.getsockname()[1]))
    monkeypatch.setattr(
        validate,
        "package_check",
        functools.partial(package_check.package_check, docker=FAKE_DOCKER),
    )
    return lambda *command: monkeypatch.setenv("FAKE_ENGINE", json.dumps(command))


def test_the_package_check_runs_the_engine_in_the_image(
    bot, cannot_run, docker, tmp_path, monkeypatch, capsys
):
    _put(bot, elf())
    cannot_run("Windows")
    _write_engine(tmp_path / "in_image.py")
    docker(sys.executable, str(tmp_path / "in_image.py"))
    code, printed = _validate(capsys, bot, "--package-check")
    assert code == 0
    assert "in the image: The engine answered every request" in printed
    assert printed.rstrip().endswith("ready to upload.")


@pytest.mark.parametrize("other_build", [False, True])
def test_a_dead_engine_in_the_image_fails_the_package_check(
    bot, docker, cannot_run, tmp_path, monkeypatch, capsys, other_build
):
    # The bot itself still answers every recorded question: with the fallback.
    _put(bot, elf())
    docker(sys.executable, "-c", "import sys; sys.exit('no network file')")
    if other_build:  # a build for this computer was tested, not the image's engine
        _write_engine(tmp_path / "here.py")
        monkeypatch.setenv("CHIPZEN_UCI_ENGINE", sys.executable)
        monkeypatch.setattr(UciBridgeBot, "engine_args", (str(tmp_path / "here.py"),))
    else:
        cannot_run("Windows")
    code, printed = _validate(capsys, bot, "--package-check")
    assert code == 1
    assert "does not start in the image: no network file" in printed
    assert "ready to upload" not in printed
