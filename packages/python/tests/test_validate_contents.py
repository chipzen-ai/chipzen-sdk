"""``validate`` compares what the bot uses with what its image will hold, for every game.

Each trap here passed every check and then died in the container: no ``main()``,
a second file or a data file the Dockerfile does not copy, a package that is on
the builder's computer but not in ``requirements.txt``. Each one starts from a
starter, is broken the way a builder would break it, and must fail; the starters
themselves must pass.
"""

from __future__ import annotations

import re
import shutil
import sys
from pathlib import Path

import pytest

from chipzen.validate import validate_bot

REPO = Path(__file__).parents[3]
STARTERS_DIR = REPO / "packages" / "python" / "starters"

#: One starter per game.
GAMES = {
    "poker": "python",
    "chess": "chess/legal-mover",
    "fogofwar": "fogofwar/legal-mover",
    "bigbadbots": "bigbadbots/rusher",
}

#: Every Python bot folder in the repo that needs nothing added to be uploaded.
READY = [
    STARTERS_DIR / "python",
    STARTERS_DIR / "chess" / "legal-mover",
    STARTERS_DIR / "fogofwar" / "legal-mover",
    STARTERS_DIR / "bigbadbots" / "rusher",
    STARTERS_DIR / "bigbadbots" / "zoner",
    STARTERS_DIR / "bigbadbots" / "turtle",
    REPO / "examples" / "reference-bot",
]


@pytest.fixture(params=GAMES)
def bot(request, tmp_path) -> Path:
    """A copy of one game's starter, for the test to break."""
    folder = tmp_path / "bot"
    shutil.copytree(
        STARTERS_DIR / GAMES[request.param], folder, ignore=shutil.ignore_patterns("__pycache__")
    )
    return folder


def _edit(path: Path, old: str, new: str) -> None:
    text = path.read_text("utf-8")
    assert old in text, f"{old!r} not in {path}"
    path.write_text(text.replace(old, new, 1), "utf-8")


def _add_import(bot: Path, line: str) -> None:
    _edit(bot / "bot.py", "import sys\n", f"import sys\n{line}\n")


def _copy_line(bot: Path, sources: str) -> None:
    """Replace the starter's COPY of the bot's source, and compile the same files."""
    text = (bot / "Dockerfile").read_text("utf-8")
    text = re.sub(r"(?m)^COPY (bot|\*)\.py \S+$", f"COPY {sources} ./", text, count=1)
    text = re.sub(
        r"(?m)^RUN cythonize .*$", f"RUN cythonize -i {sources} && rm {sources}", text, count=1
    )
    assert f"COPY {sources} ./" in text and f"cythonize -i {sources} " in text
    (bot / "Dockerfile").write_text(text, "utf-8")


def _found(folder: Path, name: str) -> list[tuple[str, str]]:
    return [(sev, msg) for sev, check, msg in validate_bot(folder) if check == name]


def _fails(folder: Path) -> list[tuple[str, str]]:
    return [(check, msg) for sev, check, msg in validate_bot(folder) if sev == "fail"]


@pytest.mark.parametrize("folder", READY, ids=lambda p: p.relative_to(REPO).as_posix())
def test_every_starter_passes_with_no_warning(folder):
    results = validate_bot(folder)
    assert [r for r in results if r[0] != "pass"] == []
    names = {name for _, name, _ in results}
    assert {"dockerfile", "entry_main", "image_files", "image_packages"} <= names


# ---------------------------------------------------------------------------
# main()
# ---------------------------------------------------------------------------


def test_a_bot_without_main_fails(bot):
    text = (bot / "bot.py").read_text("utf-8")
    (bot / "bot.py").write_text(text[: text.index("\ndef main(")], "utf-8")
    [(severity, message)] = _found(bot, "entry_main")
    assert severity == "fail"
    assert "bot.py has no top-level main()" in message


def test_a_folder_without_a_dockerfile_fails(bot):
    (bot / "Dockerfile").unlink()
    assert _found(bot, "dockerfile")[0][0] == "fail"


def test_a_big_bad_bots_script_command_is_read_behind_the_wrapper(tmp_path):
    folder = tmp_path / "bot"
    shutil.copytree(STARTERS_DIR / "bigbadbots" / "rusher", folder)
    _edit(
        folder / "Dockerfile",
        'CMD ["python", "-u", "-c", "from bot import main; main()"]',
        'CMD ["python", "-u", "/bot/bot.py"]',
    )
    assert _found(folder, "dockerfile")[0][0] == "pass"
    assert _found(folder, "entry_main")[0][0] == "pass"


# ---------------------------------------------------------------------------
# A second file
# ---------------------------------------------------------------------------


def test_a_second_file_the_dockerfile_does_not_copy_fails(bot):
    _copy_line(bot, "bot.py")
    (bot / "trial_helper.py").write_text("def strength(x):\n    return 1\n")
    _add_import(bot, "from trial_helper import strength")
    [(name, message)] = _fails(bot)
    assert name == "image_files"
    assert "bot.py imports trial_helper, but trial_helper.py will not be in the image" in message
    assert "No module named 'trial_helper'" in message


@pytest.mark.parametrize("sources", ["*.py", "bot.py trial_helper.py"])
def test_a_second_file_that_is_copied_and_compiled_passes(bot, sources):
    (bot / "trial_helper.py").write_text("def strength(x):\n    return 1\n")
    _add_import(bot, "from trial_helper import strength")
    _copy_line(bot, sources)
    assert _fails(bot) == []


def test_a_second_file_copied_but_not_compiled_fails(bot):
    (bot / "trial_helper.py").write_text("X = 1\n")
    _add_import(bot, "import trial_helper")
    _copy_line(bot, "bot.py")
    _edit(bot / "Dockerfile", "COPY bot.py ./", "COPY *.py ./")
    [(name, message)] = _fails(bot)
    assert name == "image_files" and "does not compile it" in message


def test_a_file_only_the_second_file_imports_is_followed(bot):
    _copy_line(bot, "bot.py trial_helper.py")
    (bot / "trial_helper.py").write_text("import trial_tables\n")
    (bot / "trial_tables.py").write_text("X = 1\n")
    _add_import(bot, "import trial_helper")
    [(_, message)] = _fails(bot)
    assert "trial_helper.py imports trial_tables, but trial_tables.py" in message


# ---------------------------------------------------------------------------
# Packages
# ---------------------------------------------------------------------------


@pytest.fixture
def installed_package(tmp_path, monkeypatch) -> str:
    """A package installed on this computer, with the metadata a current wheel has."""
    site = tmp_path / "site"
    (site / "trialnumbers").mkdir(parents=True)
    (site / "trialnumbers" / "__init__.py").write_text("X = 1\n")
    info = site / "trial_numbers-1.0.dist-info"
    info.mkdir()
    (info / "METADATA").write_text("Metadata-Version: 2.1\nName: trial-numbers\nVersion: 1.0\n")
    (info / "RECORD").write_text("trialnumbers/__init__.py,,\n")
    monkeypatch.syspath_prepend(str(site))
    yield "trialnumbers"
    sys.modules.pop("trialnumbers", None)


def test_an_installed_package_missing_from_requirements_fails(bot, installed_package):
    _add_import(bot, f"import {installed_package}")
    [(name, message)] = _fails(bot)
    assert name == "image_packages"
    assert "No module named 'trialnumbers'" in message
    assert "Add trial-numbers to requirements.txt" in message


@pytest.mark.parametrize("line", ["trial-numbers==1.0", "Trial_Numbers>=1 ; python_version>'3'"])
def test_a_listed_package_passes(bot, installed_package, line):
    _add_import(bot, f"import {installed_package}")
    with (bot / "requirements.txt").open("a") as f:
        f.write(line + "\n")
    assert _fails(bot) == []


def test_a_package_the_dockerfile_installs_by_name_passes(bot, installed_package):
    _add_import(bot, f"import {installed_package}")
    copy = "COPY requirements.txt ."
    _edit(bot / "Dockerfile", copy, f"RUN pip install trial-numbers\n{copy}")
    assert _fails(bot) == []


def test_an_optional_package_only_warns(bot, installed_package):
    _add_import(bot, f"try:\n    import {installed_package}\nexcept ImportError:\n    pass")
    assert _fails(bot) == []
    assert _found(bot, "image_packages")[0][0] == "warn"


@pytest.mark.parametrize(
    ("old", "new"),
    [
        # A base image that may bring the package itself.
        ("FROM python:3.12-slim@", "FROM example/ml-python:3.12@"),
        # A requirement not installed here, whose own dependencies are unknown.
        ("COPY requirements.txt .", "RUN pip install not-installed-here\nCOPY requirements.txt ."),
    ],
)
def test_a_package_that_may_come_another_way_only_warns(bot, installed_package, old, new):
    _add_import(bot, f"import {installed_package}")
    text = (bot / "Dockerfile").read_text("utf-8")
    (bot / "Dockerfile").write_text(text.replace(old, new), "utf-8")
    assert _fails(bot) == []
    assert _found(bot, "image_packages")[0][0] == "warn"


def test_type_checking_imports_do_not_count(bot, installed_package):
    _add_import(
        bot,
        "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n"
        f"    import {installed_package}\n    import no_such_module",
    )
    assert _fails(bot) == []
    assert _found(bot, "image_packages")[0][0] == "pass"


def test_an_image_without_the_sdk_fails(bot):
    (bot / "requirements.txt").write_text("websockets\n")
    [(name, message)] = _fails(bot)
    assert name == "image_packages" and "Add chipzen-bot" in message


# ---------------------------------------------------------------------------
# Data files
# ---------------------------------------------------------------------------

_READ_RANGES = (
    "from pathlib import Path\nRANGES = (Path(__file__).parent / 'ranges.json').read_text()"
)


def test_a_data_file_the_dockerfile_does_not_copy_fails(bot):
    (bot / "ranges.json").write_text("{}")
    _add_import(bot, _READ_RANGES)
    [(name, message)] = _fails(bot)
    assert name == "image_data"
    assert "The bot opens ranges.json" in message
    assert "COPY ranges.json /bot/ranges.json" in message


def test_a_data_file_copied_only_into_the_builder_fails(bot):
    (bot / "ranges.json").write_text("{}")
    _add_import(bot, _READ_RANGES)
    _edit(bot / "Dockerfile", "RUN cythonize", "COPY ranges.json .\nRUN cythonize")
    [(name, message)] = _fails(bot)
    assert name == "image_data" and "not into the final image" in message


def test_the_line_the_message_gives_fixes_it(bot):
    (bot / "ranges.json").write_text("{}")
    _add_import(bot, _READ_RANGES)
    _edit(bot / "Dockerfile", "\nUSER 10001", "\nCOPY ranges.json /bot/ranges.json\nUSER 10001")
    assert _fails(bot) == []


def test_a_dockerignored_file_is_not_in_the_image(bot):
    (bot / "ranges.json").write_text("{}")
    _add_import(bot, _READ_RANGES)
    _edit(bot / "Dockerfile", "\nUSER 10001", "\nCOPY ranges.json /bot/ranges.json\nUSER 10001")
    with (bot / ".dockerignore").open("a") as f:
        f.write("\n**/*.json\n")
    assert ".dockerignore leaves it out" in _fails(bot)[0][1]
    with (bot / ".dockerignore").open("a") as f:
        f.write("!ranges.json\n")
    assert _fails(bot) == []


def test_a_file_the_bot_writes_is_not_data(bot):
    _add_import(
        bot, "from pathlib import Path\n(Path(__file__).parent / 'log.txt').write_text('x')"
    )
    assert _fails(bot) == []


# ---------------------------------------------------------------------------
# Other Dockerfile shapes
# ---------------------------------------------------------------------------

_START = 'ENTRYPOINT ["python", "-c", "from bot import main; main()"]\n'


@pytest.mark.parametrize(
    ("dockerfile", "ok"),
    [
        # One stage, whole folder.
        ("FROM python:3.12\nRUN pip install chipzen-bot\nCOPY . /bot\n", True),
        ("FROM python:3.12\nRUN pip install chipzen-bot\nCOPY bot.py /bot/\n", False),
        (
            'FROM python:3.12\nRUN pip install chipzen-bot\nCOPY ["bot.py", "pack/", "/bot/"]\n',
            True,
        ),
        # The final stage built on an earlier one.
        (
            "FROM python:3.12 AS base\nRUN pip install chipzen-bot\nCOPY . /bot\nFROM base\n",
            True,
        ),
        # A builder whose folder is taken over whole.
        (
            "FROM python:3.12 AS b\nCOPY . /src\nFROM python:3.12\n"
            "RUN python -m pip install --no-cache-dir -i https://pypi.org/simple chipzen-bot\n"
            "COPY --from=b /src /bot\n",
            True,
        ),
        # A builder that only hands over its installed packages.
        (
            "FROM python:3.12 AS b\nCOPY . /src\nRUN pip install chipzen-bot\nFROM python:3.12\n"
            "COPY --from=b /usr/local/lib/python3.12/site-packages /usr/local/lib/python3.12/\n"
            "COPY bot.py /bot/\n",
            False,
        ),
    ],
)
def test_a_package_folder_under_other_dockerfiles(tmp_path, dockerfile, ok):
    shutil.copy(STARTERS_DIR / "python" / "bot.py", tmp_path / "bot.py")
    _add_import(tmp_path, "from pack.odds import chance")
    (tmp_path / "pack").mkdir()
    (tmp_path / "pack" / "__init__.py").write_text("")
    (tmp_path / "pack" / "odds.py").write_text("from . import tables\n\ndef chance():\n    pass\n")
    (tmp_path / "pack" / "tables.py").write_text("X = 1\n")
    (tmp_path / "Dockerfile").write_text(dockerfile + _START)
    fails = _fails(tmp_path)
    if ok:
        assert fails == []
    else:
        assert {name for name, _ in fails} == {"image_files"}
        text = " ".join(message for _, message in fails)
        assert "pack/__init__.py" in text and "pack/odds.py" in text and "pack/tables.py" in text


def test_two_bots_with_the_same_helper_name_do_not_mix(tmp_path):
    """The first bot's helper module must not answer the second bot's import."""
    for name, value in (("one", "1"), ("two", "'two'")):
        folder = tmp_path / name
        shutil.copytree(STARTERS_DIR / "python", folder)
        _copy_line(folder, "*.py")
        (folder / "trial_helper.py").write_text(f"X = {value}\n")
        _add_import(folder, f"import trial_helper\nassert trial_helper.X == {value}")
        assert _fails(folder) == []
