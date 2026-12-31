#!/usr/bin/env python3
"""Run ``chipzen-sdk chess-pack`` for real: Docker, a compiled engine, an upload file.

Usage: python scripts/check_chess_pack.py    (Linux x86-64, with gcc, Docker and the SDK)

1. A tiny UCI program (``chess_pack_engine.c``) with a data file and an option,
   from a folder with a space in its name. It must pass every check, and
   ``docker load`` must take the file.
2. The same program linked to a library that the image does not have. The
   command must fail, name the library and write no upload file.
"""

from __future__ import annotations

import re
import subprocess
import sys
import tempfile
from pathlib import Path

from chipzen.chess_validate import load_fixtures

SOURCE = Path(__file__).with_name("chess_pack_engine.c")


def run(*command: object) -> None:
    subprocess.run([str(part) for part in command], check=True)


def pack(*arguments: object) -> tuple[int, str]:
    command = [sys.executable, "-m", "chipzen", "chess-pack", *(str(part) for part in arguments)]
    done = subprocess.run(
        command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8"
    )
    print(done.stdout, flush=True)
    return done.returncode, done.stdout


def check(condition: bool, what: str) -> None:
    if not condition:
        sys.exit(f"FAILED: {what}")
    print(f"ok: {what}")


def recorded_answers() -> str:
    """The table for ``chess_pack_engine.c``: a legal move for every recorded position."""
    rows = []
    for pair in load_fixtures()["pairs"]:
        state = pair["request"]["state"]
        position = f"position fen {state['start_fen']}"
        if state["moves"]:
            position += " moves " + " ".join(state["moves"])
        rows.append(f"{position}\t{state['legal_moves'][-1]}\n")
    return "".join(rows)


def main() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        folder = Path(temporary) / "my engines"
        folder.mkdir()

        table = folder / "table.txt"
        table.write_text(recorded_answers(), encoding="utf-8")

        engine = folder / "table-engine"
        run("gcc", "-O1", "-o", engine, SOURCE)
        engine.chmod(0o644)  # as a file from Windows: no executable bit
        option = "Table=/bot/engine/table.txt"
        code, output = pack(engine, "--with", table, "--option", option, "--out", folder)
        archive = folder / "table-engine.tar.gz"
        check(code == 0, "the engine is packaged")
        check("[PASS] chess_engine" in output, "it answered every request in the image")
        check("[PASS] package" in output, "the package check passed")
        check("[WARN]" not in output and "Ready: upload it" in output, "without a warning")
        sizes = re.search(r"\((\d+) MB compressed, (\d+) unpacked\)", output)
        # The base image alone is over 100 MB, however this Docker stores it.
        check(sizes is not None and int(sizes[1]) < 100 < int(sizes[2]), "the sizes are right")
        run("docker", "load", "-i", archive)
        images = subprocess.run(
            ["docker", "images", "-q", "table-engine"], capture_output=True, text=True, check=True
        )
        check(bool(images.stdout.strip()), "docker load takes the upload file")
        run("docker", "rmi", "-f", *images.stdout.split())

        library = folder / "libelsewhere.c"
        library.write_text("int from_a_library(void) { return 0; }\n", encoding="utf-8")
        run("gcc", "-shared", "-fPIC", "-o", folder / "libelsewhere.so", library)
        broken = folder / "broken-engine"
        run(
            *("gcc", "-DNEEDS_LIBRARY", "-o", broken, SOURCE),
            *(f"-L{folder}", "-lelsewhere", f"-Wl,-rpath,{folder}"),
        )
        code, output = pack(broken, "--out", folder)
        check(code == 1, "an engine with a missing library is refused")
        check("libelsewhere.so" in output, "the message names the library")
        check(not (folder / "broken-engine.tar.gz").exists(), "no upload file is written")


if __name__ == "__main__":
    main()
