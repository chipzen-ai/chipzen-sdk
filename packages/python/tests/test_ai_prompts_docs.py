"""The copy-paste prompts in ``docs/*-WITH-AI-AGENTS.md`` name only things that exist.

A coding agent follows a prompt literally, so a renamed file or option breaks it.
Other places take a prompt's text by its ``<!-- prompt: name -->`` marker.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from chipzen import __main__ as cli
from chipzen.scaffold import TEMPLATES

REPO = Path(__file__).parents[3]
PAGES = {
    "BUILDING-WITH-AI-AGENTS.md": (
        "poker-first-bot",
        "poker-remote",
        "chess-first-bot",
        "fogofwar-first-bot",
        "bigbadbots-first-bot",
    ),
    "PACKAGING-WITH-AI-AGENTS.md": ("poker-package", "chess-uci-engine"),
}
NAMES = [(page, name) for page, names in PAGES.items() for name in names]

MARKER = re.compile(r"^<!-- prompt: (\S+) -->$", re.MULTILINE)
REPO_PATH = re.compile(r"\b(?:docs|examples|packages)/[\w<>./-]+")
FIXTURE = re.compile(r"(?<![\w/])fixtures/[\w./-]+")
#: A command stands in backticks or on an indented line of its own.
COMMAND = re.compile(r"(?:`|^ +)chipzen(?:-sdk)? ([\w-]+)([^`\n]*)", re.MULTILINE)
OPTION = re.compile(r"(?<![\w-])--[a-z][a-z-]*")


def prompt(page: str, name: str) -> str:
    text = (REPO / "docs" / page).read_text("utf-8")
    found = re.findall(
        rf"^<!-- prompt: {re.escape(name)} -->\n(`{{3,}})text\n(.*?)^\1$",
        text,
        re.MULTILINE | re.DOTALL,
    )
    assert len(found) == 1, f"{page}: no fenced block right after the marker {name}"
    return found[0][1]


def options_of(command: str, monkeypatch, capsys) -> set[str]:
    monkeypatch.setattr("sys.argv", ["chipzen-sdk", command, "--help"])
    with pytest.raises(SystemExit) as stopped:
        cli.main()
    assert stopped.value.code == 0
    return set(OPTION.findall(capsys.readouterr().out))


def test_every_marker_exists_once():
    found = [
        (page.name, name)
        for page in sorted((REPO / "docs").rglob("*.md"))
        for name in MARKER.findall(page.read_text("utf-8"))
    ]
    assert sorted(found) == sorted(NAMES)


@pytest.mark.parametrize("page, name", NAMES)
def test_the_paths_exist(page, name):
    text = prompt(page, name)
    paths = {match.rstrip(".") for match in REPO_PATH.findall(text)}
    assert paths
    for path in paths:
        for language in ("python", "javascript", "rust"):
            real = path.replace("<lang>", language)
            assert (REPO / real).exists(), real
    for path in FIXTURE.findall(text):
        assert (REPO / "packages/python/src/chipzen" / path).is_file(), path


@pytest.mark.parametrize("page, name", NAMES)
def test_the_commands_and_options_exist(page, name, monkeypatch, capsys):
    text = prompt(page, name)
    commands = COMMAND.findall(text)
    assert commands
    known = {"--help"}
    for command, arguments in commands:
        assert command in cli.COMMANDS
        options = options_of(command, monkeypatch, capsys)
        assert set(OPTION.findall(arguments)) <= options, command
        known |= options

    # Options named in a sentence, such as "add --with <FILE>". Docker has its own.
    ours = re.sub(r"^ *docker .*$", "", text, flags=re.MULTILINE)
    assert set(OPTION.findall(ours)) <= known

    for template in re.findall(r"--template (\w[\w-]*)", text):
        assert template in TEMPLATES
