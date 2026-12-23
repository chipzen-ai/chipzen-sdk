"""The Python starter Dockerfiles: what stops the build, and what reaches the image.

The install step runs here for real, in a shell with stand-ins for ``pip`` and
``find``, so the test is of what the step does and not of how it is written.
"""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from chipzen.scaffold import scaffold_bot
from chipzen.validate import validate_bot

REPO_ROOT = Path(__file__).resolve().parents[3]
STARTERS = sorted(
    p.parent for p in (REPO_ROOT / "packages" / "python" / "starters").rglob("Dockerfile")
)
IMAGES = [*STARTERS, REPO_ROOT / "examples" / "reference-bot"]
SH = shutil.which("sh")


def _ids(folder: Path) -> str:
    return folder.relative_to(REPO_ROOT).as_posix()


def _run_steps(folder: Path) -> list[str]:
    text = (folder / "Dockerfile").read_text(encoding="utf-8")
    text = re.sub(r"^\s*#.*\n", "", text, flags=re.M)
    joined = re.sub(r"\\\n", " ", text)
    return re.findall(r"^RUN (.*)$", joined, flags=re.M)


def _install_step(folder: Path) -> str:
    [step] = [
        s
        for s in _run_steps(folder)
        if re.match(r"pip install (-r requirements\.txt|chipzen-bot)", s)
    ]
    return step


def _exit_code(step: str, *, pip: int, cleanup: int) -> int:
    # Functions stand in for the commands; rm is one too, so nothing is deleted.
    script = (
        f"pip() {{ return {pip}; }}\n"
        f"find() {{ return {cleanup}; }}\n"
        f"rm() {{ return {cleanup}; }}\n{step}\n"
    )
    return subprocess.run([SH, "-c", script], check=False).returncode


def test_there_are_starters():
    assert len(STARTERS) >= 7


@pytest.mark.skipif(SH is None, reason="needs a POSIX shell")
@pytest.mark.parametrize("folder", IMAGES, ids=_ids)
def test_a_failed_install_stops_the_build(folder):
    step = _install_step(folder)
    assert _exit_code(step, pip=1, cleanup=0) != 0
    assert _exit_code(step, pip=1, cleanup=1) != 0


@pytest.mark.skipif(SH is None, reason="needs a POSIX shell")
@pytest.mark.parametrize("folder", IMAGES, ids=_ids)
def test_a_failed_clean_up_does_not(folder):
    step = _install_step(folder)
    assert _exit_code(step, pip=0, cleanup=1) == 0
    assert _exit_code(step, pip=0, cleanup=0) == 0


@pytest.mark.parametrize("template", ["python", "chess", "fogofwar"])
def test_a_second_module_reaches_the_image(template, tmp_path):
    bot = scaffold_bot("two_files", parent_dir=tmp_path, template=template)
    (bot / "helper.py").write_text("VALUE = 1\n", encoding="utf-8")
    entry = bot / "bot.py"
    source = entry.read_text(encoding="utf-8")
    entry.write_text(
        source.replace("from chipzen", "import helper  # noqa: F401\nfrom chipzen", 1),
        encoding="utf-8",
    )
    results = validate_bot(bot)
    assert [r for r in results if r[0] == "fail"] == []
