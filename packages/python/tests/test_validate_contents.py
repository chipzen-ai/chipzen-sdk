"""``validate`` compares what the bot uses with what its image will hold, for every game.

Each trap here passed every check and then died in the container: no ``main()``,
a second file or a data file the Dockerfile does not copy, a package that is on
the builder's computer but not in ``requirements.txt``. Each one starts from a
starter and is broken the way a builder would break it. What the Dockerfile's
text says about files and packages is only ever a warning; the starters
themselves must pass without one.
"""

from __future__ import annotations

import ast
import re
import shutil
import sys
from pathlib import Path

import pytest

from chipzen.image_contents import check_image_contents, check_image_data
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


def _warning(folder: Path) -> tuple[str, str]:
    """The one image check that warns, and its message. None may fail."""
    results = [r for r in validate_bot(folder) if r[0] != "pass"]
    [(severity, name, message)] = results
    assert severity == "warn" and name.startswith("image_")
    assert "This may be a false alarm" in message
    assert message.endswith("(needs Docker): chipzen-sdk validate . --package-check")
    return name, message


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


def test_a_second_file_the_dockerfile_does_not_copy_warns(bot):
    _copy_line(bot, "bot.py")
    (bot / "trial_helper.py").write_text("def strength(x):\n    return 1\n")
    _add_import(bot, "from trial_helper import strength")
    name, message = _warning(bot)
    assert name == "image_files"
    assert "The image may not have trial_helper.py" in message
    assert "ModuleNotFoundError" in message and "COPY trial_helper.py ./trial_helper.py" in message
    assert "compile it with cythonize as well" in message


@pytest.mark.parametrize("sources", ["*.py", "bot.py trial_helper.py"])
def test_a_second_file_that_is_copied_and_compiled_passes(bot, sources):
    (bot / "trial_helper.py").write_text("def strength(x):\n    return 1\n")
    _add_import(bot, "from trial_helper import strength")
    _copy_line(bot, sources)
    assert _fails(bot) == []


def test_a_second_file_copied_but_not_compiled_warns(bot):
    (bot / "trial_helper.py").write_text("X = 1\n")
    _add_import(bot, "import trial_helper")
    _copy_line(bot, "bot.py")
    _edit(bot / "Dockerfile", "COPY bot.py ./", "COPY *.py ./")
    name, message = _warning(bot)
    assert name == "image_files" and "compile trial_helper.py with cythonize" in message


def test_a_file_only_the_second_file_imports_is_followed(bot):
    _copy_line(bot, "bot.py trial_helper.py")
    (bot / "trial_helper.py").write_text("import trial_tables\n")
    (bot / "trial_tables.py").write_text("X = 1\n")
    _add_import(bot, "import trial_helper")
    _, message = _warning(bot)
    assert "may not have trial_tables.py, and" in message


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


def test_an_installed_package_missing_from_requirements_warns(bot, installed_package):
    _add_import(bot, f"import {installed_package}")
    name, message = _warning(bot)
    assert name == "image_packages"
    assert "The image may not have trialnumbers, and" in message
    assert "add trial-numbers to requirements.txt" in message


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


def test_an_image_without_the_sdk_warns(bot):
    (bot / "requirements.txt").write_text("websockets\n")
    name, message = _warning(bot)
    assert name == "image_packages" and "add chipzen-bot" in message


# ---------------------------------------------------------------------------
# Data files
# ---------------------------------------------------------------------------

_READ_RANGES = (
    "from pathlib import Path\nRANGES = (Path(__file__).parent / 'ranges.json').read_text()"
)


def test_a_data_file_the_dockerfile_does_not_copy_warns(bot):
    (bot / "ranges.json").write_text("{}")
    _add_import(bot, _READ_RANGES)
    name, message = _warning(bot)
    assert name == "image_data"
    assert "The image may not have ranges.json" in message and "FileNotFoundError" in message
    assert "`COPY ranges.json ./ranges.json` in the Dockerfile's last stage" in message


def test_a_data_file_copied_only_into_the_builder_warns(bot):
    (bot / "ranges.json").write_text("{}")
    _add_import(bot, _READ_RANGES)
    _edit(bot / "Dockerfile", "RUN cythonize", "COPY ranges.json .\nRUN cythonize")
    name, message = _warning(bot)
    assert name == "image_data" and "in the Dockerfile's last stage" in message


def test_the_line_the_message_gives_fixes_it(bot):
    (bot / "ranges.json").write_text("{}")
    _add_import(bot, _READ_RANGES)
    _edit(bot / "Dockerfile", "\nUSER 10001", "\nCOPY ranges.json ./ranges.json\nUSER 10001")
    assert _found(bot, "image_data") == []


def test_a_dockerignored_file_is_not_in_the_image(bot):
    (bot / "ranges.json").write_text("{}")
    _add_import(bot, _READ_RANGES)
    _edit(bot / "Dockerfile", "\nUSER 10001", "\nCOPY ranges.json ./ranges.json\nUSER 10001")
    with (bot / ".dockerignore").open("a") as f:
        f.write("\n**/*.json\n")
    assert "take ranges.json out of the .dockerignore" in _warning(bot)[1]
    with (bot / ".dockerignore").open("a") as f:
        f.write("!ranges.json\n")
    assert _found(bot, "image_data") == []


def test_a_file_the_bot_writes_is_not_data(bot):
    _add_import(
        bot, "from pathlib import Path\n(Path(__file__).parent / 'log.txt').write_text('x')"
    )
    assert _found(bot, "image_data") == []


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
        # Docker copies what is in pack/, not the folder.
        (
            'FROM python:3.12\nRUN pip install chipzen-bot\nCOPY ["bot.py", "pack/", "/bot/"]\n',
            False,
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
    if ok:
        assert _found(tmp_path, "image_files")[0][0] == "pass"
    else:
        name, message = _warning(tmp_path)
        assert name == "image_files"
        assert "pack/odds.py, pack/tables.py" in message and "COPY pack ./pack" in message


def _severities(folder: Path, dockerfile: str) -> set[str]:
    """The ``image_files`` results of a bot that imports helper.py and pack/odds.py."""
    shutil.copy(STARTERS_DIR / "python" / "bot.py", folder / "bot.py")
    _add_import(folder, "import helper\nfrom pack.odds import X")
    (folder / "pack").mkdir()
    (folder / "pack" / "__init__.py").write_text("")
    (folder / "pack" / "odds.py").write_text("X = 1\n")
    (folder / "helper.py").write_text("X = 1\n")
    (folder / "Dockerfile").write_text(dockerfile + _START)
    return {severity for severity, _ in _found(folder, "image_files")}


_ONE_STAGE = "FROM python:3.12\nRUN pip install chipzen-bot\nWORKDIR /bot\n"
_PACK = "COPY pack ./pack\n"
_BUILDER = "FROM python:3.12 AS b\nWORKDIR /build\n"
_LAST = "FROM python:3.12\nRUN pip install chipzen-bot\nWORKDIR /bot\n"


@pytest.mark.parametrize(
    "steps",
    [
        "COPY bot.py helper.py pack ./\n",
        "COPY * ./\n",
        _PACK + "COPY bot.py ./\nCOPY helper.py /elsewhere/\n",
        _PACK + "COPY bot.py .\nWORKDIR lib\nCOPY helper.py .\n",
        _PACK + "COPY bot.py ./\nRUN mkdir -p lib && chmod 755 lib\n",
        _PACK + "COPY bot.py ./\nRUN <<EOF\napt-get update\nuseradd bot\nEOF\n",
    ],
)
def test_a_module_that_is_not_copied_beside_the_bot_warns(tmp_path, steps):
    assert _severities(tmp_path, _ONE_STAGE + steps) == {"warn"}


def test_a_module_misplaced_in_the_build_stage_warns(tmp_path):
    builder = _BUILDER + "COPY bot.py helper.py pack ./\nRUN cythonize -i *.py\n"
    dockerfile = builder + _LAST + "COPY --from=b /build/*.so /bot/\n"
    assert _severities(tmp_path, dockerfile) == {"warn"}
    assert "`COPY pack ./pack` in the Dockerfile, beside bot.py" in _warning(tmp_path)[1]


@pytest.mark.parametrize(
    "dockerfile",
    [
        _ONE_STAGE + "COPY . .\n",
        _ONE_STAGE + "COPY . /bot\n",
        _ONE_STAGE + "COPY . /bot/\nRUN python -c 'import bot'\n",
        _ONE_STAGE + _PACK + "COPY *.py ./\n",
        _ONE_STAGE + "COPY pack/ pack/\nCOPY bot.py helper.py /bot/\n",
        _ONE_STAGE + "COPY pack/. /bot/pack\nCOPY bot.py /bot\nCOPY helper.py /bot\n",
        _ONE_STAGE + _PACK + 'COPY "bot.py" "helper.py" ./\n',
        _ONE_STAGE + _PACK + 'COPY --chown=1:1 ["bot.py", \'helper.py\', "./"]\n'.replace("'", '"'),
        _ONE_STAGE + "COPY --parents bot.py helper.py pack/*.py ./\n",
        # An empty __init__.py is not needed.
        _ONE_STAGE + "COPY bot.py helper.py ./\nCOPY pack/odds.py pack/\n",
        # Several WORKDIRs, one with a variable, and none.
        _ONE_STAGE + "WORKDIR /srv\nWORKDIR app\nCOPY pack pack\nCOPY *.py /srv/app/\n",
        _ONE_STAGE + "ENV APP=/app\nWORKDIR $APP\nCOPY pack pack\nCOPY *.py $APP/\n",
        "FROM python:3.12\nRUN pip install chipzen-bot\n" + _PACK + "COPY *.py ./\n",
        # Other folders Python looks in.
        _ONE_STAGE + _PACK + "ENV PYTHONPATH=/lib\nCOPY bot.py ./\nCOPY helper.py /lib/\n",
        _ONE_STAGE + "COPY bot.py helper.py ./\n"
        "COPY pack /usr/local/lib/python3.12/site-packages/pack\n",
        # Build stages.
        _BUILDER + "COPY . .\n" + _LAST + "COPY --from=b /build /bot\n",
        _BUILDER + "COPY . .\n" + _LAST + "COPY --from=b /build/bot.py /build/helper.py ./\n"
        "COPY --from=b /build/pack ./pack\n",
        _BUILDER
        + "COPY bot.py /a/\nCOPY helper.py /b/\n"
        + _LAST
        + _PACK
        + "COPY --from=b /a/bot.py /b/helper.py /bot/\n",
        _BUILDER
        + "COPY bot.py .\nRUN cythonize -i bot.py\n"
        + _LAST
        + _PACK
        + "COPY --from=b /build/*.so /bot/\nCOPY helper.py ./\n",
    ],
)
def test_modules_that_arrive_beside_the_bot_pass(tmp_path, dockerfile):
    assert _severities(tmp_path, dockerfile) == {"pass"}


@pytest.mark.parametrize(
    "dockerfile",
    [
        # Working or not, `validate` does not follow these.
        _ONE_STAGE + _PACK + "COPY bot.py ./\nCOPY <<EOF helper.py\nX = 1\nfrom a import b\nEOF\n",
        _ONE_STAGE + _PACK + "COPY bot.py gen.py ./\nRUN python gen.py > helper.py\n",
        _ONE_STAGE + _PACK + "COPY bot.py ./\nRUN git clone https://example.com/a .\n",
        _ONE_STAGE
        + _PACK
        + "COPY bot.py ./\nCOPY helper.py setup.py /src/\nRUN pip install /src\n",
        _ONE_STAGE + _PACK + "COPY bot.py ./\nADD https://example.com/helper.py ./\n",
        _ONE_STAGE + _PACK + "COPY bot.py ./\nCOPY --from=example/tools /lib/helper.py ./\n",
        _ONE_STAGE + _PACK + "ARG TO\nCOPY bot.py ./\nCOPY helper.py $TO/\n",
        _ONE_STAGE + _PACK + "ARG FILE\nCOPY bot.py ./\nCOPY $FILE ./\n",
        # No WORKDIR for one file, a full path for the other.
        "FROM python:3.12\nRUN pip install chipzen-bot\nCOPY pack /bot/pack\n"
        "COPY bot.py /bot/\nCOPY helper.py ./\n",
        # A base image that may hold the file.
        "FROM example/base\nWORKDIR /bot\nCOPY pack ./pack\nCOPY bot.py ./\n",
        # A build stage that makes it.
        _BUILDER
        + "RUN python -c 'print(1)' > helper.py\n"
        + _LAST
        + _PACK
        + "COPY bot.py ./\nCOPY --from=b /build/helper.py ./\n",
    ],
)
def test_other_doubtful_dockerfiles_only_warn(tmp_path, dockerfile):
    assert _severities(tmp_path, dockerfile) == {"warn"}


def test_a_data_file_the_build_makes_only_warns(bot):
    (bot / "ranges.json").write_text("{}")
    _add_import(bot, _READ_RANGES)
    _edit(bot / "Dockerfile", "\nUSER 10001", "\nRUN python gen.py > ranges.json\nUSER 10001")
    assert _fails(bot) == []
    assert _found(bot, "image_data")[0][0] == "warn"


# ---------------------------------------------------------------------------
# Small bots, one per way to get a file into the image (or not)
# ---------------------------------------------------------------------------

_BOT = "import helper\n\ndef main():\n    pass\n"
_PLAIN = "FROM python:3.12\nWORKDIR /bot\nRUN pip install chipzen-bot\n"
_B = "FROM python:3.12 AS b\nWORKDIR /build\nCOPY . .\n"
_CYTHON = _B + "RUN pip install cython && cythonize -i {} \n" + _PLAIN
_SO = "COPY --from=b /build/*.so ./\n"
_ALONE = _PLAIN + "COPY bot.py ./\n"
_PACK_BOT = "from pack.odds import X\n\ndef main():\n    pass\n"
_CMD = 'CMD ["python", "-c", "from bot import main; main()"]\n'

#: (Dockerfile, bot code, other files, expected ``image_files`` result)
SMALL_BOTS = {
    # Broken.
    "not copied": (_ALONE, _BOT, {}, "warn"),
    "elsewhere": (_ALONE + "COPY helper.py /elsewhere/\n", _BOT, {}, "warn"),
    "flattened": (_PLAIN + "COPY bot.py pack ./\n", _PACK_BOT, {}, "warn"),
    "ignored": (_PLAIN + "COPY . .\n", _BOT, {".dockerignore": "helper.py\n"}, "warn"),
    "left in the builder": (_B + _PLAIN + "COPY --from=b /build/bot.py ./\n", _BOT, {}, "warn"),
    "not compiled": (_CYTHON.format("bot.py") + _SO, _BOT, {}, "warn"),
    "flattened by a variable": (_PLAIN + "ARG D=pack\nCOPY bot.py $D ./\n", _PACK_BOT, {}, "warn"),
    **{
        f"still missing: {command}": (_ALONE + f"RUN {command}\n", _BOT, {}, "warn")
        for command in (
            'python -c "import chipzen"',
            'python -c "import chipzen; print(chipzen.__version__)"',
            "python --version",
            "python -m compileall .",
            "python -m py_compile bot.py",
            '["python", "--version"]',
        )
    },
    # The start command may do more.
    "entry script": (_ALONE + 'ENTRYPOINT ["/bot/entry.sh"]\n' + _CMD, _BOT, {}, "warn"),
    "sourced file": (
        _ALONE + 'CMD . ./env.sh && python -c "from bot import main; main()"\n',
        _BOT,
        {},
        "warn",
    ),
    "shell form": (_ALONE + "CMD python -u bot.py\n", _BOT, {}, "warn"),
    # A RUN that may make the file.
    "cp in JSON": (_ALONE + 'RUN [ "cp", "/x/helper.py", "/bot/" ]\n', _BOT, {}, "warn"),
    "substitution": (_ALONE + 'RUN echo "$(cp /x/helper.py /bot/)"\n', _BOT, {}, "warn"),
    "nuitka folder": (
        _B
        + "RUN python -m nuitka --module bot.py --output-dir=/out\n"
        + _PLAIN
        + "COPY --from=b /out/*.so ./\n",
        _BOT,
        {},
        "warn",
    ),
    "cythonize folder": (
        _B + "RUN cythonize -b bot.py helper.py\n" + _PLAIN + "COPY --from=b /build/build/ ./\n",
        _BOT,
        {},
        "warn",
    ),
    "cythonize full paths": (
        _CYTHON.format("/build/bot.py /build/helper.py") + _SO,
        _BOT,
        {},
        "pass",
    ),
    "cythonize a folder's files": (
        _CYTHON.format("src/*.py") + "COPY --from=b /build/src/*.so ./\n",
        _BOT,
        {"src/bot.py": _BOT, "src/helper.py": ""},
        "pass",
    ),
    "cythonize **": (_CYTHON.format("'**/*.py'") + _SO, _BOT, {}, "pass"),
    "cythonize braces": (_CYTHON.format("'{bot,helper}.py'") + _SO, _BOT, {}, "pass"),
    # Build stages.
    "three stages": (
        _B
        + "FROM python:3.12 AS c\nCOPY --from=b /build/bot.py /build/helper.py /out/\n"
        + _PLAIN
        + "COPY --from=c /out/ ./\n",
        _BOT,
        {},
        "pass",
    ),
    "three stages, moved by a RUN": (
        _B + "FROM b AS c\nRUN mkdir /out && mv *.py /out\n" + _PLAIN + "COPY --from=c /out/ ./\n",
        _BOT,
        {},
        "warn",
    ),
    "a pattern for folders": (
        _B + _PLAIN + "COPY --from=b /build/*/*.py ./\n",
        _BOT,
        {"x/bot.py": _BOT, "y/helper.py": ""},
        "pass",
    ),
    "copy from without paths": (_ALONE + "COPY --from=b\n", _BOT, {}, "warn"),
    # Renames and overlays.
    "renamed": (_ALONE + "COPY helper_prod.py helper.py\n", _BOT, {"helper_prod.py": ""}, "pass"),
    "overlay": (_ALONE + "COPY docker/ ./\n", _BOT, {"docker/helper.py": ""}, "pass"),
    "renamed folder": (
        _ALONE + "COPY prod pack\n",
        _PACK_BOT,
        {"prod/__init__.py": "", "prod/odds.py": "X = 1\n"},
        "pass",
    ),
    "another bot.py": (_PLAIN + "COPY bot_prod.py bot.py\n", _BOT, {"bot_prod.py": ""}, "warn"),
    "src copied": (
        _PLAIN + "COPY src/ .\n",
        _BOT,
        {"src/bot.py": _BOT, "src/helper.py": ""},
        "pass",
    ),
    "parents with **": (_PLAIN + "COPY --parents **/*.py ./\n", _BOT, {}, "pass"),
    # Other folders to import from.
    "pth file": (
        _ALONE + "COPY helper.py /lib2/\nCOPY my.pth /usr/local/lib/python3.12/site-packages/\n",
        _BOT,
        {"my.pth": "/lib2\n"},
        "warn",
    ),
    "another Python": (_ALONE + "COPY helper.py /usr/lib/python3/\n", _BOT, {}, "warn"),
    "chdir": (_ALONE + "COPY helper.py /lib2/\n", "import os\nos.chdir('.')\n" + _BOT, {}, "warn"),
    "own base image": (_ALONE.replace("python:3.12", "mybot-base"), _BOT, {}, "warn"),
    # Imports that may never run.
    "under if": (_ALONE, _BOT.replace("import", "if not main:\n    import", 1), {}, "warn"),
    "in a function": (_ALONE, "def f():\n    import helper\n\ndef main():\n    pass\n", {}, "warn"),
    "suppressed": (
        _ALONE,
        "import contextlib\nwith contextlib.suppress(ImportError):\n    " + _BOT,
        {},
        "warn",
    ),
    # Another module of that name.
    "like a module of Python": (
        _ALONE,
        _BOT.replace("helper", "graphlib"),
        {"graphlib.py": ""},
        "warn",
    ),
    "like a package": (
        _ALONE,
        _BOT.replace("helper", "websockets"),
        {"websockets/__init__.py": "V = 1\n"},
        "warn",
    ),
    **{
        f"requirement: {line}": (
            _ALONE + "COPY requirements.txt .\nRUN pip install -r requirements.txt\n",
            _BOT,
            {"requirements.txt": line + "\n"},
            "warn",
        )
        for line in (
            "helperlib @ file:///src/helperlib",
            "git+https://example.com/helperlib.git",
            "helperlib @ git+https://example.com/helperlib.git",
        )
    },
    "wheels folder": (_ALONE + "RUN pip install -f /wheels chipzen-bot\n", _BOT, {}, "warn"),
    # Ignore files.
    "Dockerfile.dockerignore": (
        _PLAIN + "COPY . .\n",
        _BOT,
        {".dockerignore": "helper.py\n", "Dockerfile.dockerignore": "*.md\n"},
        "pass",
    ),
    "ignored by a class": (
        _PLAIN + "COPY . .\n",
        _BOT,
        {".dockerignore": "[bh]*.py\n!bot.py\n!helper.py\n"},
        "pass",
    ),
    "class that ignores": (_PLAIN + "COPY . .\n", _BOT, {".dockerignore": "[gh]*.py\n"}, "warn"),
    "slow pattern": (
        _PLAIN + "COPY . .\n",
        _BOT.replace("helper", "a" * 60),
        {".dockerignore": "a*" * 12 + "b\n", "a" * 60 + ".py": ""},
        "pass",
    ),
    "a name of the package": (
        _PLAIN + "COPY bot.py .\nCOPY pack/__init__.py pack/\n",
        "from pack import odds\n",
        {"pack/__init__.py": "odds = 1\n"},
        "warn",
    ),
    # Ordinary variables.
    "APP_HOME": (
        "FROM python:3.12\nENV APP_HOME=/bot\nWORKDIR $APP_HOME\nRUN pip install chipzen-bot\n"
        "COPY bot.py ${APP_HOME}/\nCOPY helper.py /bot\n",
        _BOT,
        {},
        "pass",
    ),
    "ARG folder": (_ALONE + "ARG D=pack\nCOPY $D ./${D}\n", _PACK_BOT, {}, "pass"),
    # Other working bots.
    "uv": (
        "FROM python:3.12\nCOPY --from=ghcr.io/astral-sh/uv:latest /uv /bin/\nWORKDIR /app\n"
        "COPY . /app\nRUN uv pip install --system chipzen-bot\n",
        _BOT,
        {},
        "pass",
    ),
    "virtual environment": (
        "FROM python:3.12 AS b\nRUN python -m venv /opt/venv && /opt/venv/bin/pip install "
        "chipzen-bot\nFROM python:3.12\nWORKDIR /app\nCOPY --from=b /opt/venv /opt/venv\n"
        "ENV PATH=/opt/venv/bin:$PATH\nCOPY . .\n",
        _BOT,
        {},
        "pass",
    ),
    "stage on a stage": (
        "FROM python:3.12 AS base\nWORKDIR /bot\nRUN pip install chipzen-bot\nCOPY helper.py .\n"
        "FROM base AS x\nCOPY bot.py .\nFROM x\n",
        _BOT,
        {},
        "pass",
    ),
    "stage by number": (_B + _PLAIN + "COPY --from=0 /build/ ./\n", _BOT, {}, "pass"),
    "setup.py": (
        _B + "RUN python setup.py build_ext --inplace\n" + _PLAIN + _SO,
        _BOT,
        {"setup.py": ""},
        "pass",
    ),
    "cd and cythonize": (
        _B
        + "RUN cd src && cythonize -i bot.py helper.py\n"
        + _PLAIN
        + "COPY --from=b /build/src/*.so ./\n",
        _BOT,
        {"src/bot.py": _BOT, "src/helper.py": ""},
        "pass",
    ),
    "compiled package": (
        _CYTHON.format("bot.py pack/*.py")
        + "COPY --from=b /build/bot*.so ./\nCOPY --from=b /build/pack ./pack\n",
        _PACK_BOT,
        {},
        "pass",
    ),
    "ignore all but": (_PLAIN + "COPY . .\n", _BOT, {".dockerignore": "*\n!*.py\n"}, "pass"),
    "archive": (_ALONE + "ADD h.tar.gz ./\n", _BOT, {"h.tar.gz": ""}, "warn"),
    "context above": (_PLAIN + "COPY mybot/ ./\n", _BOT, {}, "warn"),
    "a module that writes it": (_ALONE + "RUN python -m gen\n", _BOT, {}, "warn"),
}


def _small_bot(folder: Path, dockerfile: str, code: str, files: dict[str, str]) -> None:
    start = "" if "CMD" in dockerfile else _CMD
    package = {"pack/__init__.py": "", "pack/odds.py": "X = 1\n", "helper.py": ""}
    for name, text in {
        **package,
        **files,
        "bot.py": code,
        "Dockerfile": dockerfile + start,
    }.items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(text, "utf-8")


def _image_checks(folder: Path) -> list[tuple[str, str, str]]:
    entry = folder / "bot.py"
    opened = {str(path) for path in folder.rglob("*") if path.is_file()}
    return [
        *check_image_contents(folder, entry, ast.parse(entry.read_text("utf-8"))),
        *check_image_data(folder, opened),
    ]


@pytest.mark.parametrize("name", SMALL_BOTS)
def test_small_bots(tmp_path, name):
    dockerfile, code, files, expected = SMALL_BOTS[name]
    _small_bot(tmp_path, dockerfile, code, files)
    results = _image_checks(tmp_path)
    assert [sev for sev, check, _ in results if check == "image_files"] == [expected], results


def test_no_small_bot_is_refused(tmp_path):
    for number, (dockerfile, code, files, _) in enumerate(SMALL_BOTS.values()):
        _small_bot(tmp_path / str(number), dockerfile, code, files)
        assert "fail" not in {severity for severity, _, _ in _image_checks(tmp_path / str(number))}


@pytest.mark.parametrize(
    ("name", "advice"),
    [
        (
            "not copied",
            "Likely fix: `COPY helper.py ./helper.py` in the Dockerfile, beside bot.py.",
        ),
        ("flattened", "Likely fix: `COPY pack ./pack` in the Dockerfile, beside bot.py."),
        ("ignored", "Likely fix: take helper.py out of the .dockerignore."),
        ("not compiled", "Likely fix: compile helper.py with cythonize as well."),
    ],
)
def test_the_advice_fits_the_reason(tmp_path, name, advice):
    _small_bot(tmp_path, *SMALL_BOTS[name][:3])
    assert advice in _image_checks(tmp_path)[0][2]


def test_many_missing_files_are_one_warning(tmp_path):
    names = [f"part{n}" for n in range(1, 9)]
    code = f"import {', '.join(names)}\n\ndef main():\n    pass\n"
    _small_bot(tmp_path, _ALONE, code, {f"{name}.py": "" for name in names})
    [message] = [m for _, check, m in _image_checks(tmp_path) if check == "image_files"]
    assert "may not have part1.py, part2.py, part3.py and 5 more, and" in message
    assert len(message) < 450


@pytest.mark.parametrize(
    ("steps", "code", "expected"),
    [
        ("", "", ["warn"]),
        ("COPY prod.json r.json\n", "", []),
        ("COPY data/ ./\n", "", []),
        ("RUN python -c 'import json'\n", "", ["warn"]),
        ("RUN make data\n", "", ["warn"]),
        ("", "import os\nos.path.exists('r.json')\n", ["warn"]),
    ],
)
def test_small_bots_with_a_data_file(tmp_path, steps, code, expected):
    files = {"r.json": "{}", "prod.json": "{}", "data/r.json": "{}"}
    _small_bot(tmp_path, _ALONE + steps, code + _BOT, files)
    results = check_image_data(tmp_path, {str(tmp_path / "r.json")})
    assert [severity for severity, _, _ in results] == expected


def test_two_bots_with_the_same_helper_name_do_not_mix(tmp_path):
    """The first bot's helper module must not answer the second bot's import."""
    for name, value in (("one", "1"), ("two", "'two'")):
        folder = tmp_path / name
        shutil.copytree(STARTERS_DIR / "python", folder)
        _copy_line(folder, "*.py")
        (folder / "trial_helper.py").write_text(f"X = {value}\n")
        _add_import(folder, f"import trial_helper\nassert trial_helper.X == {value}")
        assert _fails(folder) == []
