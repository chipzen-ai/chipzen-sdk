"""Scaffold a new bot project from the Python starter.

``chipzen-sdk init <name>`` writes a copy of the canonical starter at
``packages/python/starters/python/`` in the SDK repo: ``bot.py`` with its
``main()`` entry point, the IP-protected ``Dockerfile``, ``.dockerignore``,
``requirements.txt``, ``README.md`` and ``.gitignore``.

The files are not duplicated in this module. The wheel carries the starter
folder as package data (``chipzen/_starters/python``, mapped in
``pyproject.toml``), and a source checkout reads the starter folder itself,
so ``init`` and the starter cannot drift apart again (issue #260: the old
inline templates wrote a ``main.py`` with no ``main()`` and no Dockerfile).

``--template`` picks the starter: ``poker`` (the one above, the default),
``chess`` (the legal-move chess starter), ``chess-uci`` (the UCI bridge),
``fogofwar`` (the legal-move Fog of War starter) or ``bigbadbots`` (the Big Bad
Bots Rusher starter). ``python`` is the older name of ``poker``.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from importlib.abc import Traversable

#: Every file of the Python starter, in the order ``init`` writes them. A
#: test pins this list against the starter folder and against the wheel's
#: package-data mapping in ``pyproject.toml``, so a file added to one is not
#: silently left out of the other.
STARTER_FILES = (
    "bot.py",
    "requirements.txt",
    "Dockerfile",
    ".dockerignore",
    "README.md",
    ".gitignore",
)

#: Where the wheel puts the starter, relative to the ``chipzen`` package.
PACKAGED_STARTER = "_starters/python"

#: The starter folder in a source checkout (``src/chipzen/scaffold.py`` ->
#: ``packages/python/starters/python``). An editable install has no package
#: data, so it reads the files from here.
SOURCE_STARTER = Path(__file__).resolve().parent.parent.parent / "starters" / "python"

#: The chess starters. Same scheme as the Python
#: starter: the wheel carries each as package data, a source checkout reads
#: the folder itself, and a test pins each list against its folder and the
#: wheel mapping.
CHESS_STARTER_FILES = (
    "bot.py",
    "requirements.txt",
    "Dockerfile",
    ".dockerignore",
    "README.md",
    ".gitignore",
)
CHESS_UCI_STARTER_FILES = (*CHESS_STARTER_FILES, "engine/README.md")

#: The Fog of War starter. Same files as the chess one.
FOGOFWAR_STARTER_FILES = CHESS_STARTER_FILES

#: The Big Bad Bots Rusher starter. ``log_cap.py`` is the platform's log-cap
#: wrapper, which its Dockerfile makes the image's ENTRYPOINT.
BIGBADBOTS_STARTER_FILES = (*CHESS_STARTER_FILES, "log_cap.py")


@dataclass(frozen=True)
class Template:
    """One starter ``init`` can write."""

    #: The folder under ``packages/python/starters`` in a source checkout.
    source: str
    #: Where the wheel puts it, relative to the ``chipzen`` package.
    packaged: str
    #: Every file, relative to the folder, in the order ``init`` writes them.
    files: tuple[str, ...]
    #: What to do first, for the "Next steps" hint.
    edit_hint: str
    #: The game's name when the platform does not take remote bots for it yet
    #: (``remote_play`` in ``GET /api/public/games``). ``init`` works offline, so
    #: it is written here; the starter's README says the same.
    no_remote_play: str | None = None


_POKER = Template("python", PACKAGED_STARTER, STARTER_FILES, "Edit decide() in bot.py.")

TEMPLATES: dict[str, Template] = {
    "poker": _POKER,
    "python": _POKER,
    "chess": Template(
        "chess/legal-mover",
        "_starters/chess-legal-mover",
        CHESS_STARTER_FILES,
        "Edit choose_move() in bot.py.",
        no_remote_play="chess",
    ),
    "chess-uci": Template(
        "chess/uci-bridge",
        "_starters/chess-uci-bridge",
        CHESS_UCI_STARTER_FILES,
        "Put your engine, built for Linux x86-64, in engine/ as engine/engine. Its settings are "
        "in bot.py.",
        no_remote_play="chess",
    ),
    "fogofwar": Template(
        "fogofwar/legal-mover",
        "_starters/fogofwar-legal-mover",
        FOGOFWAR_STARTER_FILES,
        "Edit choose_move() in bot.py.",
        no_remote_play="Fog of War",
    ),
    "bigbadbots": Template(
        "bigbadbots/rusher",
        "_starters/bigbadbots-rusher",
        BIGBADBOTS_STARTER_FILES,
        "Edit bot.py: the constants at the top, then act(). Leave log_cap.py as it is.",
        no_remote_play="Big Bad Bots",
    ),
}

#: The template ``init`` writes when none is named.
DEFAULT_TEMPLATE = "poker"

#: Older names that still work, with the name that help and messages show.
_OLD_NAMES = {"python": "poker"}
_SHOWN_NAMES = tuple(name for name in TEMPLATES if name not in _OLD_NAMES)


def starter_root(template: str = DEFAULT_TEMPLATE) -> Traversable:
    """The folder ``init`` copies: the packaged starter, else the source tree's.

    Raises:
        FileNotFoundError: Neither is present (a broken install).
        KeyError: ``template`` is not one of :data:`TEMPLATES`.
    """
    spec = TEMPLATES[template]
    packaged = resources.files("chipzen").joinpath(spec.packaged)
    if packaged.joinpath("bot.py").is_file():
        return packaged
    source = SOURCE_STARTER.parent / spec.source
    if (source / "bot.py").is_file():
        return source
    raise FileNotFoundError(
        "The Python starter is missing from this chipzen-bot install. "
        "Reinstall it with `pip install --force-reinstall chipzen-bot`."
    )


def scaffold_bot(
    name: str,
    *,
    parent_dir: Path | None = None,
    template: str = DEFAULT_TEMPLATE,
) -> Path:
    """Create a new bot project directory holding a copy of a starter.

    Args:
        name: Name of the bot project (used as directory name).
        parent_dir: Where to create the directory (default: cwd).
        template: Which starter: ``"poker"`` (the default), ``"chess"``,
            ``"chess-uci"``, ``"fogofwar"`` or ``"bigbadbots"``. ``"python"``, the
            older name of ``"poker"``, still works.

    Returns:
        Path to the created directory.

    Raises:
        FileExistsError: If the directory already exists.
        FileNotFoundError: If the starter is missing from the install.
        ValueError: ``template`` is not one of :data:`TEMPLATES`.
    """
    if template not in TEMPLATES:
        raise ValueError(
            f"unknown template {template!r}; expected one of: {', '.join(_SHOWN_NAMES)}"
        )
    if parent_dir is None:
        parent_dir = Path.cwd()

    bot_dir = parent_dir / name

    if bot_dir.exists():
        raise FileExistsError(f"Directory already exists: {bot_dir}")

    root = starter_root(template)
    # Read everything before creating the folder, so a broken install leaves
    # nothing half-written behind.
    contents = {
        filename: root.joinpath(*filename.split("/")).read_bytes()
        for filename in TEMPLATES[template].files
    }

    bot_dir.mkdir(parents=True)
    for filename, data in contents.items():
        # Bytes, not text: the copy is exact, line endings included.
        target = bot_dir.joinpath(*filename.split("/"))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    return bot_dir


def init_cli(args: list[str] | None = None) -> None:
    """CLI entry point for the init command."""
    import argparse

    parser = argparse.ArgumentParser(
        prog="chipzen-sdk init",
        description="Scaffold a new Chipzen bot project from a starter",
    )
    parser.add_argument(
        "name",
        help="Name for the bot project directory",
    )
    parser.add_argument(
        "--dir",
        default=None,
        help="Parent directory to create the project in (default: current directory)",
    )
    parser.add_argument(
        "--template",
        type=lambda name: _OLD_NAMES.get(name, name),
        choices=_SHOWN_NAMES,
        default=DEFAULT_TEMPLATE,
        help=(
            "Which starter to write: poker (the default), chess (picks a "
            "legal move), chess-uci (a bridge to your UCI engine), fogofwar (a Fog of War "
            "bot that picks a legal move) or bigbadbots (Rusher, a Big Bad Bots bot)."
        ),
    )

    parsed = parser.parse_args(args)

    parent = Path(parsed.dir) if parsed.dir else None

    try:
        bot_dir = scaffold_bot(parsed.name, parent_dir=parent, template=parsed.template)
    except (FileExistsError, FileNotFoundError) as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

    print(f"Created bot project: {bot_dir}")
    print()
    print("Next steps:")
    print("  # In a new terminal, first turn on the virtual environment you installed")
    print("  # chipzen-bot in, from the folder that holds .venv:")
    print("  #   source .venv/bin/activate      (Windows: .venv\\Scripts\\activate)")
    print("  # None yet? Make one, turn it on, then pip install chipzen-bot:")
    print("  #   python3 -m venv .venv          (Windows: py -m venv .venv)")
    print(f"  cd {parsed.name}")
    hint = TEMPLATES[parsed.template].edit_hint
    print(f"  # {hint}")
    print("  # Keep main() at the bottom of bot.py: the image calls it.")
    print("  chipzen-sdk validate .")
    print()
    print("Then upload it, and the platform runs it:")
    print("  docker build --platform linux/amd64 -t my-bot:v1 .")
    print("  # On Windows, run the next line in Git Bash or WSL: PowerShell corrupts the archive.")
    print("  docker save my-bot:v1 | gzip > my-bot.tar.gz")
    print("  # Upload my-bot.tar.gz through the Chipzen web UI. See README.md.")
    print()
    closed_for = TEMPLATES[parsed.template].no_remote_play
    if closed_for is not None:
        print(f"Remote play is not open for {closed_for} yet: a bot that runs on your own")
        print("computer gets no matches. Upload the image to play.")
        return
    print("Or run it on this computer as a remote bot, without Docker:")
    print("  # Create a remote bot and its token in the Chipzen web UI, and put both in a")
    print("  # chipzen.toml file here:")
    print("  #   [external_api]")
    print('  #   bot_id = "<bot-uuid>"')
    print('  #   token = "cz_extbot_..."')
    print("  chipzen-sdk run-external bot.py")
