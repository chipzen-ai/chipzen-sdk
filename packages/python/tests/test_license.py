"""The sdist takes the repo's LICENSE, and the released wheel is built from the sdist.

``scripts/check_installed_packages.py`` checks the installed package itself.
"""

from pathlib import Path

from chipzen.config import tomllib

PACKAGE_DIR = Path(__file__).resolve().parent.parent
REPO = PACKAGE_DIR.parent.parent


def test_sdist_ships_the_licence_of_the_repo():
    pyproject = tomllib.loads((PACKAGE_DIR / "pyproject.toml").read_text("utf-8"))
    sdist = pyproject["tool"]["hatch"]["build"]["targets"]["sdist"]
    (source,) = (src for src, target in sdist["force-include"].items() if target == "LICENSE")
    assert (PACKAGE_DIR / source).resolve() == REPO / "LICENSE"
    assert (REPO / "LICENSE").is_file()


def test_release_builds_the_wheel_from_the_sdist():
    """With ``--wheel``, build makes it from the folder, which has no licence."""
    workflow = (REPO / ".github" / "workflows" / "release-python.yml").read_text("utf-8")
    (build,) = (line for line in workflow.splitlines() if "run: python -m build" in line)
    assert "--wheel" not in build
