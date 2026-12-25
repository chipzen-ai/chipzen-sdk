#!/usr/bin/env python3
"""Check: a starter's image starts and plays, the way an upload would.

Building an image does not prove that the bot in it starts: a binary built on a
newer Debian than the one it runs on can build without a word and then not start. So
this runs the SDK's package check (``validate --package-check``) on the starter
folder, whatever its language: it builds the image, starts the bot with the image's
own start command and plays it a recording of its game.

Needs Docker and the Python SDK (``pip install -e packages/python``).

Usage::

    python scripts/check_starter_image_plays.py packages/rust/starters/rust
    python scripts/check_starter_image_plays.py <folder> --game chess
    python scripts/check_starter_image_plays.py <folder> --game chess --test-engine

``--test-engine`` is for the UCI bridge, which ships without an engine: it plays a copy
of the folder with a tiny UCI program (``chess_pack_engine.c``, needs gcc and Linux
x86-64), and that program itself must answer every request in the image.

Stricter than ``--package-check``: any answer the SDK or the bridge gave in the bot's
place fails, also one that was only late. A starter has no reason for one.

Exit status: 0 when the bot played, 1 otherwise. A check that could not run fails too.
"""

from __future__ import annotations

import argparse
import functools
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from check_chess_pack import SOURCE, recorded_answers

from chipzen import package_check as sdk_check
from chipzen.package_check import Outcome, package_check
from chipzen.validate import _engine_in_image

#: The SDK's and the UCI bridge's log lines when the bot itself gave no usable answer.
NOT_THE_BOT = re.compile(
    r"(Big Bad Bots|chess|fogofwar) request .*; sending (?!the same answer)"
    r"|playing the fallback move"
)
_replaced_answer = sdk_check._replaced_answer


def replaced_answer(output: str) -> str | None:
    """The package check's own test for a replaced answer, and the lines above."""
    if (known := _replaced_answer(output)) is not None:
        return known
    line = next((line for line in output.splitlines() if NOT_THE_BOT.search(line)), None)
    return None if line is None else f"not the bot's own answer: {line.strip()}"


def every_answer(outcome: Outcome) -> Outcome:
    """The engine check's outcome, but a warning about missed answers fails."""
    if outcome.status == "pass" and "The engine answered every request" not in outcome.message:
        return Outcome("fail", outcome.message)
    return outcome


def play_with_test_engine(starter: Path, game: str) -> Outcome:
    with tempfile.TemporaryDirectory() as temporary:
        bot_dir = Path(temporary) / "bot"
        shutil.copytree(starter, bot_dir)
        (bot_dir / "engine" / "table.txt").write_text(recorded_answers(), encoding="utf-8")
        table = '-DTABLE="/bot/engine/table.txt"'
        engine = bot_dir / "engine" / "engine"
        subprocess.run(["gcc", "-O1", table, "-o", str(engine), str(SOURCE)], check=True)
        in_image = functools.partial(_engine_in_image, "bot", "MyEngine")
        return package_check(
            bot_dir, game, wanted=True, engine_check=lambda *args: every_answer(in_image(*args))
        )


def main() -> int:
    parser = argparse.ArgumentParser(description="Start a starter's image and play it.")
    parser.add_argument("starter", type=Path)
    parser.add_argument("--game", default="nlhe")
    parser.add_argument("--test-engine", action="store_true")
    parsed = parser.parse_args()
    sdk_check._replaced_answer = replaced_answer
    if parsed.test_engine:
        outcome = play_with_test_engine(parsed.starter, parsed.game)
    else:
        outcome = package_check(parsed.starter, parsed.game, wanted=True)
    print(f"[{outcome.status}] {outcome.message}")
    return 0 if outcome.status == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
