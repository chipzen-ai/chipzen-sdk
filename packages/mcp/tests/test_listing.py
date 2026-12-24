"""Registry / directory metadata stays consistent with the package.

``server.json`` is what the release workflow's ``registry-publish`` job hands
to ``mcp-publisher``; a version that disagrees with ``pyproject.toml`` makes
that job wait on a PyPI release that does not exist.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from chipzen_mcp.bridge import TurnRegistry
from chipzen_mcp.config import McpConfig
from chipzen_mcp.server import build_server

PACKAGE_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = PACKAGE_DIR.parents[1]

#: Registry entry name, also the PyPI ownership marker in the README.
REGISTRY_NAME = "io.github.chipzen-ai/chipzen-mcp"


def _pyproject_version() -> str:
    # tomllib is 3.11+ and CI also runs 3.10, so read the one field directly.
    text = (PACKAGE_DIR / "pyproject.toml").read_text(encoding="utf-8")
    match = re.search(r'^version\s*=\s*"([^"]+)"', text, flags=re.MULTILINE)
    assert match, "no version in pyproject.toml"
    return match.group(1)


def _server_json() -> dict:
    return json.loads((PACKAGE_DIR / "server.json").read_text(encoding="utf-8"))


def test_server_json_version_matches_the_package_version() -> None:
    server = _server_json()
    version = _pyproject_version()
    assert server["version"] == version
    pypi = [p for p in server["packages"] if p["registryType"] == "pypi"]
    assert len(pypi) == 1
    assert pypi[0]["identifier"] == "chipzen-mcp"
    assert pypi[0]["version"] == version


def test_server_json_identity_matches_the_readme_marker() -> None:
    server = _server_json()
    assert server["name"] == REGISTRY_NAME
    readme = (PACKAGE_DIR / "README.md").read_text(encoding="utf-8")
    assert f"mcp-name: {REGISTRY_NAME}" in readme
    # The registry caps the description at 100 characters.
    assert 0 < len(server["description"]) <= 100


def test_server_json_declares_the_credentials_as_env_vars() -> None:
    (pypi,) = (p for p in _server_json()["packages"] if p["registryType"] == "pypi")
    env = {var["name"]: var for var in pypi["environmentVariables"]}
    assert env["CHIPZEN_EXTBOT_TOKEN"]["isSecret"] is True
    assert env["CHIPZEN_EXTBOT_TOKEN"]["isRequired"] is True
    assert env["CHIPZEN_BOT_ID"]["isRequired"] is True
    assert pypi["transport"] == {"type": "stdio"}


def test_glama_json_names_the_maintainers() -> None:
    glama = json.loads((REPO_ROOT / "glama.json").read_text(encoding="utf-8"))
    assert glama["$schema"] == "https://glama.ai/mcp/schemas/server.json"
    assert glama["maintainers"] == ["Dave-London"]


def _prose(name: str) -> str:
    """A document without its line breaks and emphasis."""
    text = (PACKAGE_DIR / name).read_text(encoding="utf-8")
    return " ".join(text.replace("**", "").split())


def _server(*games: str) -> str:
    config = McpConfig(token="cz_extbot_x", bot_id="b1", supported_games=games)
    return build_server(TurnRegistry(), None, config).instructions or ""


#: What the owner of an agent has to know before a chess game.
CHESS_CLOCK = "The clock is about 1 second a move, plus 60 seconds in reserve for the whole game."


def test_the_chess_clock_is_one_sentence_wherever_chess_is_explained() -> None:
    for text in (_prose("README.md"), _prose("QUICKSTART.md"), _server("poker", "chess")):
        assert CHESS_CLOCK in " ".join(text.split())
        for told in ("fallback_moves", "no resign", "about 2 seconds", "play_move"):
            assert told in text


def test_a_poker_agents_instructions_do_not_mention_chess() -> None:
    assert "chess" not in _server("poker").lower()
    assert _server("poker", "chess").startswith(_server("poker"))


async def test_the_readme_lists_every_tool() -> None:
    config = McpConfig(token="cz_extbot_x", bot_id="b1", supported_games=("poker", "chess"))
    poker = {tool.name for tool in await build_server(TurnRegistry()).list_tools()}
    names = {tool.name for tool in await build_server(TurnRegistry(), None, config).list_tools()}
    readme = (PACKAGE_DIR / "README.md").read_text(encoding="utf-8")
    assert set(re.findall(r"^\| `(\w+)` \| (?:read|write) \|", readme, flags=re.MULTILINE)) == names
    assert names - poker == {"check_my_bot"} and len(poker) == 16
    prose = _prose("README.md")
    assert (prose.count("sixteen"), prose.count("seventeen")) == (2, 1)


def test_the_readme_names_the_sdk_version_that_is_installed() -> None:
    pyproject = (PACKAGE_DIR / "pyproject.toml").read_text(encoding="utf-8")
    floor = re.search(r'^    "chipzen-bot>=([\d.]+)"', pyproject, flags=re.MULTILINE)
    assert floor
    assert f"(https://pypi.org/project/chipzen-bot/) >= {floor.group(1)}." in _prose("README.md")
