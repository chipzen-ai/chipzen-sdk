"""How much of a bot folder can get into the image: for ``validate``'s ``size`` check.

Counted is every file that ``.dockerignore`` lets through, except ``.git``,
``.venv`` and archives in the bot folder itself. An archive there is nearly always
the finished upload; one in a subfolder counts. A bot that needs one of these in
its image says so, and then it counts: a ``COPY`` or ``ADD`` line of the Dockerfile
names it (``COPY tables.zip ./``, not just ``COPY . .``), or a ``!`` line of
``.dockerignore`` takes it back in.

The JavaScript and Rust SDKs have the same rule (``folder_size.ts`` and
``folder_size.rs``), and ``packages/common/folder_size_cases.json`` tests all three.
"""

from __future__ import annotations

import os
import posixpath
from pathlib import Path

from chipzen.dockerfile import copy_operands, dockerfile_instructions
from chipzen.image_contents import ignore_lines, left_out

# Both are written as lines of a .dockerignore. The archives are files in the bot
# folder itself.
_FOLDERS = ["**/.git", "**/.venv"]
_ARCHIVES = ["*.tar", "*.tar.gz", "*.tgz", "*.zip"]


def _named_in_dockerfile(bot_dir: Path) -> list[str]:
    """The folders and archives above that a COPY or ADD names, as ``!`` lines."""
    try:
        text = (bot_dir / "Dockerfile").read_text("utf-8", "replace")
    except OSError:
        return []
    sources: set[str] = set()
    for keyword, arguments in dockerfile_instructions(text):
        if keyword in ("COPY", "ADD"):
            flags, operands = copy_operands(arguments)
            if not any(flag.startswith("--from") for flag in flags):
                sources |= {posixpath.normpath(f"/{s}").lstrip("/") for s in operands[:-1]}
    return [f"!{source}" for source in sorted(left_out(_FOLDERS + _ARCHIVES, sources))]


def folder_size(bot_dir: Path) -> tuple[int, list[str]]:
    """The bytes that count, and the archives that do not."""
    after = _named_in_dockerfile(bot_dir) + ignore_lines(bot_dir)
    lines = _FOLDERS + after
    # With a `!` line, a folder that is left out can still hold a file that is not.
    look_everywhere = any(line.strip().startswith("!") for line in after)
    total = 0
    archives: set[str] = set()
    # os.walk does not follow symbolic links, and neither does Docker.
    for folder, folders, names in os.walk(bot_dir):
        base = Path(folder).relative_to(bot_dir)
        if not look_everywhere:
            paths = {(base / name).as_posix(): name for name in folders}
            ignored = left_out(lines, set(paths))
            folders[:] = [name for path, name in paths.items() if path not in ignored]
        files = {(base / n).as_posix() for n in names if not Path(folder, n).is_symlink()}
        at_top = base == Path(".")
        ignored = left_out(_FOLDERS + _ARCHIVES + after if at_top else lines, files)
        total += sum((bot_dir / path).stat().st_size for path in files - ignored)
        archives |= ignored - left_out(lines, ignored)
    return total, sorted(archives)


def archives_note(archives: list[str]) -> str:
    """What the result says about the archives that do not count."""
    if not archives:
        return ""
    more = f" and {len(archives) - 3} more" if len(archives) > 3 else ""
    names = ", ".join(archives[:3])
    return f". Not counted: {names}{more} (if your image needs it, name it in a COPY line)"
