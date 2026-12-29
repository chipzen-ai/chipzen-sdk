"""The ``size`` check of ``validate``: what of the bot folder counts.

``packages/common/folder_size_cases.json`` holds the cases. The JavaScript test
``folder-size.test.ts`` and the Rust test ``folder_size.rs`` read the same file.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from chipzen.folder_size import archives_note, folder_size
from chipzen.validate import validate_bot

CASES = json.loads(
    (Path(__file__).parents[2] / "common" / "folder_size_cases.json").read_text("utf-8")
)["cases"]


@pytest.mark.parametrize("case", CASES, ids=lambda case: case["name"])
def test_what_counts(case, tmp_path):
    # The folder above holds a file too: a link that leads there must not count it.
    (tmp_path / "outside.bin").write_bytes(b"x" * 100_000)
    bot = tmp_path / "bot"
    bot.mkdir()
    expected = 0
    for key, name in (("dockerfile", "Dockerfile"), ("dockerignore", ".dockerignore")):
        if key in case:
            (bot / name).write_bytes(case[key].encode())
            expected += len(case[key].encode()) if name in case["counted"] else 0
    for number, name in enumerate(case["files"]):
        (bot / name).parent.mkdir(parents=True, exist_ok=True)
        (bot / name).write_bytes(b"x" * 2**number)
        expected += 2**number if name in case["counted"] else 0
    for name, target in case.get("links", {}).items():
        try:
            (bot / name).symlink_to(target)
        except OSError:
            pytest.skip("this computer does not allow symbolic links")

    assert folder_size(bot) == (expected, case.get("not_counted", []))


def _size_result(bot: Path) -> tuple[str, str]:
    [(severity, message)] = [(s, m) for s, name, m in validate_bot(bot) if name == "size"]
    return severity, message


def _big(path: Path) -> None:
    """300 MB, of which the disk holds nothing."""
    path.touch()
    os.truncate(path, 300 * 1024 * 1024)


def test_a_finished_upload_beside_the_bot_passes(tmp_path):
    (tmp_path / "bot.py").write_text("x = 1\n")
    _big(tmp_path / "my-bot.tar.gz")
    severity, message = _size_result(tmp_path)
    assert severity == "pass"
    assert "Not counted: my-bot.tar.gz (" in message


def test_a_big_weights_file_fails_until_dockerignore_has_it(tmp_path):
    (tmp_path / "bot.py").write_text("x = 1\n")
    _big(tmp_path / "weights.bin")
    severity, message = _size_result(tmp_path)
    assert severity == "fail"
    assert "300.0MB" in message and ".dockerignore" in message
    (tmp_path / ".dockerignore").write_text("*.bin\n")
    assert _size_result(tmp_path)[0] == "pass"


def test_the_note_names_three_archives():
    assert archives_note([]) == ""
    assert "a.zip, b.zip, c.zip and 2 more (" in archives_note([f"{c}.zip" for c in "abcde"])
