"""CLI entry point for the chipzen-sdk package.

Usage:
    chipzen-sdk init         my_bot
    chipzen-sdk validate     ./my_bot/
    chipzen-sdk chess-pack   ./my-engine
    chipzen-sdk run-external ./my_bot.py    (also: chipzen run-external ...)
    chipzen-sdk --version
"""

from __future__ import annotations

import sys

from chipzen import __version__

COMMANDS = {
    "init": "Scaffold a new bot project with starter files",
    "validate": "Check if a bot will pass the platform upload and build process",
    "chess-pack": "Package your UCI chess engine into an image ready to upload",
    "run-external": "Run a bot on the external-API remote-play path (lobby -> matched -> play)",
}


def _print_help() -> None:
    """Print top-level help with all available commands."""
    print(f"Chipzen Poker Bot SDK (chipzen-bot {__version__})")
    print()
    print("Usage: chipzen-sdk <command> [options]")
    print()
    print("Commands:")
    for cmd, desc in COMMANDS.items():
        print(f"  {cmd:<14} {desc}")
    print()
    print("Run 'chipzen-sdk <command> --help' for details on a specific command.")
    print("Run 'chipzen-sdk --version' for the installed version.")


def main() -> None:
    if len(sys.argv) < 2 or sys.argv[1] in ("--help", "-h"):
        _print_help()
        sys.exit(0 if len(sys.argv) >= 2 else 1)

    if sys.argv[1] == "--version":
        print(f"chipzen-bot {__version__}")
        return

    command = sys.argv[1]
    remaining = sys.argv[2:]

    if command == "validate":
        from chipzen.validate import validate_cli

        validate_cli(remaining)
    elif command == "init":
        from chipzen.scaffold import init_cli

        init_cli(remaining)
    elif command == "chess-pack":
        from chipzen.chess_pack import chess_pack_cli

        chess_pack_cli(remaining)
    elif command == "run-external":
        from chipzen.run_external import run_external_cli

        run_external_cli(remaining)
    else:
        print(f"Unknown command: {command}")
        print()
        _print_help()
        sys.exit(1)


if __name__ == "__main__":
    main()
