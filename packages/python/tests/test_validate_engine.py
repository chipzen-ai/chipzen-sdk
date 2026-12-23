"""``validate`` on a UCI bridge bot runs the engine, or says that it did not.

It used to look for ``/bot/engine/engine`` (the path inside the image) on the
builder's computer, find nothing, answer every request with the SDK's fallback
move and report that all checks passed.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest

import chipzen
from chipzen.validate import validate_bot

STARTER = Path(__file__).parents[1] / "starters" / "chess" / "uci-bridge"
FIXTURES = Path(chipzen.__file__).parent / "fixtures" / "chess" / "move.json"

#: A UCI "engine" that knows the recorded requests: it answers the last legal
#: move (the fallback is the first), or whatever ``ANSWER`` says.
ENGINE = """\
#!{python}
import json, sys

ANSWER = {answer!r}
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
        print("bestmove", ANSWER or best, flush=True)
    elif line == "quit":
        break
"""

runs_scripts = pytest.mark.skipif(
    sys.platform == "win32", reason="Windows cannot run a script named `engine` directly"
)


@pytest.fixture
def bot(tmp_path, monkeypatch) -> Path:
    monkeypatch.delenv("CHIPZEN_UCI_ENGINE", raising=False)
    folder = tmp_path / "bot"
    shutil.copytree(STARTER, folder, ignore=shutil.ignore_patterns("__pycache__"))
    return folder


def _write_engine(path: Path, answer: str = "") -> None:
    path.write_text(
        ENGINE.format(python=sys.executable, answer=answer, fixtures=str(FIXTURES)), "utf-8"
    )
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


def test_an_engine_that_cannot_run_here_fails_with_the_way_out(bot):
    (bot / "engine" / "engine").write_bytes(b"\x7fELF not really")
    (bot / "engine" / "engine").chmod(0o755)
    results = _by_name(bot)
    severity, message = results["chess_engine"]
    assert severity == "fail"
    assert "no move was tested" in message and "CHIPZEN_UCI_ENGINE" in message
    assert "chess_move" not in results


def test_a_bridge_bot_with_its_own_path_and_no_engine_fails(bot):
    text = (bot / "bot.py").read_text("utf-8")
    (bot / "bot.py").write_text(
        text.replace('engine_path = "/bot/engine/engine"', 'engine_path = "/nowhere/fish"'),
        "utf-8",
    )
    assert _by_name(bot)["chess_engine"][0] == "fail"
