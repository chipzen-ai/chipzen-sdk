"""``chipzen-sdk chess-pack``: package a UCI chess engine for upload, in one command.

It writes a bot folder from the ``chess-uci`` template with the engine in it,
builds the image with the template's Dockerfile, runs the engine inside that
image on ``validate``'s recorded chess requests, plays ``validate``'s package
check, and saves the image as a ``.tar.gz``.

The engine is only ever run inside the image, never on this computer: that is
what makes the command work from Windows and macOS, and what finds a shared
library the image does not have.
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import gzip
import json
import os
import re
import shutil
import subprocess
import sys
import uuid
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from chipzen import chess_validate, package_check
from chipzen.dockerfile import check_image_start
from chipzen.image_contents import check_image_contents
from chipzen.scaffold import TEMPLATES, starter_root
from chipzen.validate import (
    DEFAULT_MAX_UPLOAD_BYTES,
    Severity,
    _check_imports,
    _check_requirements,
    _print_results,
)

TEMPLATE = "chess-uci"

#: The platform's limit on the unpacked image (docs/DEV-MANUAL.md section 7.2).
MAX_UNPACKED_BYTES = 1500 * 1024 * 1024

#: Lists the files the command wrote, so ``--force`` replaces those and no others.
MANIFEST = ".chess-pack.json"

ENGINE_FILE = "engine/engine"

Result = tuple[Severity, str, str]

_MB = 1024 * 1024
#: A Windows path that ends in the image's engine folder: Git Bash made it out of
#: ``/bot/engine/...`` before this program started.
_REWRITTEN_PATH = re.compile(r"[A-Za-z]:[\\/].*[\\/]bot[\\/]engine(?:[\\/]|$)")
_CLOCK_LINE = "    clock_times = False\n"
_OPTIONS_LINE = re.compile(r"^(    uci_options = )(\{[^\r\n]*\})", re.MULTILINE)


class PackError(Exception):
    """Something the builder has to fix. The text is shown as it is."""


# --- The engine file ---------------------------------------------------------


def check_engine_file(engine: Path) -> None:
    """Refuse a file that cannot run as a Linux x86-64 program.

    A script with a ``#!`` line is allowed: the bridge starts it like any program.

    Raises:
        PackError: what the file is instead.
    """
    if engine.is_dir():
        raise PackError(
            f"{engine} is a folder. Give the engine file itself, and add a folder it needs "
            "with --with."
        )
    if not engine.is_file():
        raise PackError(f"There is no engine file at {engine}.")
    with engine.open("rb") as file:
        head = file.read(256)
    wanted = "A chess seat runs Linux on x86-64, so it needs a build for that."
    if not head:
        raise PackError(f"{engine} is empty.")
    if head.startswith(b"#!"):
        if head.split(b"\n", 1)[0].endswith(b"\r"):
            raise PackError(
                f"{engine} is a script with Windows line endings, which Linux cannot start. "
                "Save it with LF line endings."
            )
        return
    if head.startswith(b"MZ"):
        raise PackError(f"{engine} is a Windows program (.exe). {wanted}")
    if head[:4] in (
        b"\xcf\xfa\xed\xfe",
        b"\xce\xfa\xed\xfe",
        b"\xca\xfe\xba\xbe",
        b"\xca\xfe\xba\xbf",
    ):
        raise PackError(f"{engine} is a macOS program. {wanted}")
    if not head.startswith(b"\x7fELF") or len(head) < 20:
        raise PackError(f"{engine} is not a Linux program. {wanted}")
    # The ELF header: byte 4 is the word size, 5 the byte order, 7 the system,
    # then e_type and e_machine as 16-bit numbers at 16 and 18.
    order = "little" if head[5] == 1 else "big"
    kind = int.from_bytes(head[16:18], order)  # type: ignore[arg-type]
    machine = int.from_bytes(head[18:20], order)  # type: ignore[arg-type]
    if machine == 183:
        raise PackError(f"{engine} is built for arm64. {wanted}")
    if head[4] != 2 or machine != 62:
        raise PackError(f"{engine} is built for another processor, not x86-64. {wanted}")
    if head[7] not in (0, 3):
        raise PackError(f"{engine} is built for another system, not Linux. {wanted}")
    if kind not in (2, 3):
        raise PackError(f"{engine} is not a finished program (an object file or a core dump?).")


# --- What the builder asked for ----------------------------------------------


def default_name(engine: Path) -> str:
    """The package's name when none is given: the engine file's, made safe."""
    name = re.sub(r"\.(py|sh)$", "", engine.name)
    return re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("._-") or "engine"


def check_name(name: str) -> str:
    """``name``, if it can name a file on every system."""
    if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9_-])?", name):
        raise PackError(
            f"--name {name!r} cannot be used: take letters, digits, '.', '-' and '_', "
            "starting with a letter or a digit."
        )
    return name


def parse_options(items: Sequence[str]) -> dict[str, str]:
    """``Name=Value`` items as UCI options. Only the first ``=`` separates."""
    options: dict[str, str] = {}
    for item in items:
        name, equals, value = item.partition("=")
        name = name.strip()
        if not equals or not name:
            raise PackError(f"--option {item!r} must look like Name=Value, for example Hash=128.")
        if not (name + value).isprintable():
            raise PackError(f"--option {item!r} must be a single line of plain text.")
        if _REWRITTEN_PATH.search(value):
            raise PackError(
                f"--option {name}: your terminal changed the path to {value!r}, which the image "
                "does not have. Git Bash does this to a path that starts with /. Run it in "
                "PowerShell, or put MSYS_NO_PATHCONV=1 in front of it."
            )
        options[name] = value
    return options


def with_options(bot_py: str, options: dict[str, str]) -> str:
    """The template's ``bot.py`` with ``options`` added to its ``uci_options``."""
    if not options:
        return bot_py
    match = _OPTIONS_LINE.search(bot_py)
    if match is None:  # a test holds the template to this
        raise PackError("The chess-uci template has no uci_options line. Reinstall chipzen-bot.")
    merged: dict[str, Any] = ast.literal_eval(match[2])
    for name, value in options.items():
        # UCI option names ignore case: hash=128 replaces the template's Hash.
        for known in [key for key in merged if key.lower() == name.lower()]:
            del merged[known]
        merged[name] = value
    return bot_py[: match.start(2)] + repr(merged) + bot_py[match.end(2) :]


def with_clock_times(bot_py: str) -> str:
    """The template's ``bot.py``, sending the engine the clocks."""
    before, line, after = bot_py.partition(_CLOCK_LINE)
    if not line:  # a test holds the template to this
        raise PackError("The chess-uci template has no clock_times line. Reinstall chipzen-bot.")
    return before + line.replace("False", "True") + after


def extra_files(items: Sequence[Path]) -> dict[str, Path]:
    """Where each ``--with`` file goes in the bot folder. A folder keeps its name."""
    found: dict[str, Path] = {}
    # Compared without case: Windows and macOS would write both to one file.
    taken = {name.lower() for name in (*TEMPLATES[TEMPLATE].files, ENGINE_FILE)}

    def add(target: str, source: Path) -> None:
        if target.lower() in taken:
            raise PackError(f"--with: two files would be {target} in the package. Rename one.")
        if not source.is_file():
            raise PackError(f"--with: {source} is not a file that can be copied.")
        taken.add(target.lower())
        found[target] = source

    for item in items:
        # The full path, so that "." has a name; not resolved, so a link keeps its own.
        path = Path(os.path.abspath(item))
        if not path.exists():
            raise PackError(f"--with: there is no file or folder at {item}.")
        if not path.name:
            raise PackError(f"--with: {item} is a whole drive.")
        if path.is_file():
            add(f"engine/{path.name}", path)
            continue
        for folder, folders, files in os.walk(path, onerror=_raise):
            for name in folders:
                if (Path(folder) / name).is_symlink():
                    raise PackError(f"--with: {Path(folder) / name} is a link to a folder.")
            for name in sorted(files):
                source = Path(folder) / name
                add(f"engine/{path.name}/{source.relative_to(path).as_posix()}", source)
    return found


def _raise(problem: OSError) -> None:
    raise problem


# --- The bot folder ----------------------------------------------------------


def _written_before(bot_dir: Path) -> list[str] | None:
    """The files an earlier run wrote to ``bot_dir``; None if it did not make it."""
    try:
        files = json.loads((bot_dir / MANIFEST).read_text(encoding="utf-8"))["files"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not isinstance(files, list) or not all(isinstance(name, str) for name in files):
        return None
    root = bot_dir.resolve()
    for name in files:  # never follow an edited list, or a link, out of the folder
        parts = PurePosixPath(name).parts
        if ".." in parts or not (bot_dir / name).parent.resolve().is_relative_to(root):
            return None
    return files


def _write_manifest(bot_dir: Path, files: Sequence[str]) -> None:
    text = json.dumps({"made_by": "chipzen-sdk chess-pack", "files": sorted(files)}, indent=2)
    (bot_dir / MANIFEST).write_text(text + "\n", encoding="utf-8")


def write_folder(
    bot_dir: Path,
    engine: Path,
    extras: dict[str, Path],
    options: dict[str, str],
    *,
    clock_times: bool = False,
    force: bool,
) -> None:
    """Write the bot folder: the template, the engine, the extra files, the settings."""
    for source in (engine, *extras.values()):
        if source.resolve().is_relative_to(bot_dir.resolve()):
            raise PackError(
                f"{source} is inside {bot_dir}, the folder this command writes. Move it out, or "
                "choose another --name."
            )

    old: list[str] = []
    existed = os.path.lexists(bot_dir)
    if existed:
        if not force:
            raise PackError(
                f"{bot_dir} exists already. Use --force to replace what chess-pack wrote there "
                "(your changes to those files are lost), or choose another --name."
            )
        written = _written_before(bot_dir)
        if written is None:
            raise PackError(
                f"{bot_dir} was not made by chess-pack, so --force does not touch it. Move it "
                "away, or choose another --name."
            )
        old = written

    root = starter_root(TEMPLATE)
    contents = {
        name: root.joinpath(*name.split("/")).read_bytes() for name in TEMPLATES[TEMPLATE].files
    }
    bot_py = with_options(contents["bot.py"].decode("utf-8"), options)
    if clock_times:
        bot_py = with_clock_times(bot_py)
    contents["bot.py"] = bot_py.encode("utf-8")
    copies = {ENGINE_FILE: engine, **extras}
    new = [*contents, *copies]
    for name in new:
        if name not in old and os.path.lexists(bot_dir / name):
            raise PackError(
                f"{bot_dir / name} is not a file chess-pack wrote, so --force does not replace "
                "it. Move it away first."
            )

    try:
        bot_dir.mkdir(parents=True, exist_ok=existed)
        # Both lists until the end, so --force still works after an interrupted run.
        _write_manifest(bot_dir, list({*old, *new}))
        for name in old:
            (bot_dir / name).unlink(missing_ok=True)
        folders = {folder for name in old for folder in PurePosixPath(name).parents}
        for folder in sorted(folders, reverse=True):
            if folder.parts:
                with contextlib.suppress(OSError):  # it holds files of the builder's
                    (bot_dir / folder).rmdir()
        for name in new:
            target = bot_dir / name
            target.parent.mkdir(parents=True, exist_ok=True)
            if name in copies:
                shutil.copyfile(copies[name], target)
            else:
                target.write_bytes(contents[name])
        # For running it here, on Linux. The Dockerfile sets the mode in the image.
        (bot_dir / ENGINE_FILE).chmod(0o755)
        _write_manifest(bot_dir, new)
    except BaseException:
        if not existed:
            shutil.rmtree(bot_dir, ignore_errors=True)
        raise


def check_folder(bot_dir: Path) -> list[Result]:
    """``validate``'s checks that read the folder, without the ones that run the engine."""
    entry_point = bot_dir / "bot.py"
    tree = ast.parse(entry_point.read_text(encoding="utf-8"))
    return [
        *_check_imports(tree, entry_point.name),
        *_check_requirements(bot_dir / "requirements.txt"),
        *check_image_start(bot_dir, entry_point, tree, "chess"),
        *check_image_contents(bot_dir, entry_point, tree),
    ]


# --- Inside the image --------------------------------------------------------

#: Runs in the bot's container, on its stdin. It carries this SDK's own
#: ``chess_validate``: the image may hold an older release (or a cached one).
_PROBE = """\
import importlib, json, os, sys, types
import chipzen

checks = types.ModuleType("chess_pack_checks")
checks.__file__ = os.path.join(os.path.dirname(chipzen.__file__), "chess_validate.py")
exec(compile(SOURCE, "chess_validate.py", "exec"), checks.__dict__)

bot = getattr(importlib.import_module(MODULE), CLASS)()
if bot.start_engine():
    answer = {"results": checks.run_uci_engine_checks(bot, None)}
else:
    why, code = checks.why_engine_failed(bot.engine_command())
    answer = {"why": why, "code": code}
print("\\n" + MARK + json.dumps(answer), flush=True)
"""
_MARK = "chess-pack-answer:"


def check_engine_in_image(
    docker: Sequence[str],
    image: str,
    arch: str,
    *,
    module: str = "bot",
    class_name: str = "MyEngine",
) -> list[Result]:
    """Run ``validate``'s engine checks in the image, with the platform's limits.

    ``module`` and ``class_name`` say where the image's bridge bot is.
    """
    data = json.loads((package_check.DATA_DIR / "recordings.json").read_text(encoding="utf-8"))
    chess = data["games"]["chess"]
    limits = ["--memory", chess["memory"], "--memory-swap", chess["memory"]]
    if arch == "amd64":  # elsewhere the image is emulated, which is slow enough
        limits += ["--cpus", chess["cpus"]]
    source = Path(chess_validate.__file__).read_text(encoding="utf-8")
    program = (
        f"SOURCE = {source!a}\nMARK = {_MARK!a}\n"
        f"MODULE = {module!a}\nCLASS = {class_name!a}\n{_PROBE}"
    )
    container = f"chess-pack-{uuid.uuid4().hex[:10]}"
    command = [
        *(*docker, "run", "--rm", "-i", "--name", container, "--network", "none"),
        *(*data["bot_args"], *limits, "--entrypoint", "python", image, "-"),
    ]
    try:
        # stderr stays on the terminal: the bridge's warnings are worth reading.
        done = subprocess.run(command, input=program.encode("ascii"), stdout=subprocess.PIPE)
    finally:
        package_check._quiet([*docker, "rm", "-f", container])

    emulated = "" if arch == "amd64" else " This computer emulates x86-64, which can be the cause."
    _, marked, answer = done.stdout.decode("utf-8", "replace").rpartition(_MARK)
    if not marked:
        if done.returncode == 125:
            raise PackError("Docker could not start the image; its message is above.")
        reason = f"exit code {done.returncode}"
        if done.returncode == 137:
            reason += f", so it may have used more than the {chess['memory']} of memory of a seat"
        raise PackError(f"The engine check stopped in the image ({reason}).{emulated}")
    report = json.loads(answer)
    if "results" in report:
        return [(severity, name, message) for severity, name, message in report["results"]]
    message = chess_validate.explain_engine_failure(report["why"], report["code"], in_image=True)
    return [("fail", "chess_engine", message + emulated)]


# --- The upload file ---------------------------------------------------------


def save_image(docker: Sequence[str], image: str, target: Path) -> int:
    """``docker save | gzip`` to ``target``, without a shell. Returns the unpacked size.

    ``target`` appears only when it is complete.
    """
    partial = target.with_name(f".{target.name}.{uuid.uuid4().hex[:8]}.part")
    unpacked = 0
    try:
        with partial.open("xb") as raw, gzip.GzipFile("", "wb", 6, raw, mtime=0) as packed:
            with _piped([*docker, "save", image]) as process:
                assert process.stdout is not None
                while chunk := process.stdout.read(_MB):
                    unpacked += len(chunk)
                    packed.write(chunk)
        if process.returncode != 0 or not unpacked:
            raise PackError("docker save failed; its message is above.")
        os.replace(partial, target)
    finally:
        partial.unlink(missing_ok=True)

    # With Docker's containerd store the saved layers are compressed already (and
    # so is the size "image inspect" gives), so add up the layers' own sizes too.
    history = [*docker, "history", "--human=false", "--format", "{{.Size}}", image]
    done = subprocess.run(history, capture_output=True, text=True)
    return max(unpacked, sum(int(size) for size in done.stdout.split() if size.isdigit()))


@contextlib.contextmanager
def _piped(command: list[str]) -> Iterator[subprocess.Popen[bytes]]:
    """A process to read from, killed if the reader fails."""
    process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
    try:
        yield process
        process.wait()
    finally:
        if process.stdout is not None:
            process.stdout.close()
        if process.poll() is None:
            process.kill()
            process.wait()


def size_warnings(compressed: int, unpacked: int) -> list[str]:
    """One line per upload limit the package is over."""
    return [
        f"WARNING: the package is {size / _MB:.0f} MB {kind}; the platform refuses more than "
        f"{limit // _MB} MB. Use a smaller network or book, or strip the engine."
        for kind, size, limit in (
            ("compressed", compressed, DEFAULT_MAX_UPLOAD_BYTES),
            ("unpacked", unpacked, MAX_UNPACKED_BYTES),
        )
        if size > limit
    ]


# --- The command -------------------------------------------------------------


@dataclass
class Request:
    """What to package, and how."""

    engine: Path
    name: str | None = None
    extras: Sequence[Path] = ()
    options: Sequence[str] = ()
    clock_times: bool = False
    out: Path = field(default_factory=Path)
    build: bool = True
    force: bool = False


def _stop_on_failure(results: list[Result], bot_dir: Path) -> None:
    _print_results(results)
    if any(severity == "fail" for severity, _, _ in results):
        raise PackError(
            f"The package failed its checks, so no upload file was written. {bot_dir} is kept; "
            "after a fix, run the command again with --force."
        )


def chess_pack(request: Request, *, docker: Sequence[str] = ("docker",)) -> Path:
    """Package the engine. Returns the upload file, or the folder without ``build``.

    Raises:
        PackError: with what to do about it.
    """
    # Everything that can be refused is refused before anything is written.
    check_engine_file(request.engine)
    name = check_name(default_name(request.engine) if request.name is None else request.name)
    options = parse_options(request.options)
    extras = extra_files(request.extras)
    out = request.out
    if out.name.lower().endswith((".gz", ".tar", ".tgz")) or (out.exists() and not out.is_dir()):
        raise PackError(f"--out {out} must be a folder. The file's name comes from --name.")
    bot_dir, archive = out / f"{name}-bot", out / f"{name}.tar.gz"
    arch: str | None = None
    if request.build:
        if os.path.lexists(archive) and not (request.force and archive.is_file()):
            raise PackError(
                f"{archive} exists already. Use --force to replace it, or choose another --name."
            )
        if archive.resolve() in {path.resolve() for path in (request.engine, *extras.values())}:
            raise PackError(f"{archive} is one of the files to package. Choose another --name.")
        arch = package_check._docker_arch(docker)
        if not arch:
            raise PackError(
                (
                    "Docker is not installed. The upload is a Docker image, so install Docker "
                    "(https://docs.docker.com/get-docker/)"
                    if arch is None
                    else "Docker is not running, or not set to Linux containers. Start it"
                )
                + " and run the command again. With --no-build you get the bot folder only."
            )

    write_folder(
        bot_dir,
        request.engine,
        extras,
        options,
        clock_times=request.clock_times,
        force=request.force,
    )
    print(f"Wrote {bot_dir}")
    if extras:
        print("In the image the --with files are in /bot/engine/: use that path in an --option.")
    _stop_on_failure(check_folder(bot_dir), bot_dir)
    if arch is None:
        print("Not done (--no-build): the image is not built and the engine was not run.")
        print(f"{bot_dir / 'README.md'} has the steps to check and package the folder yourself.")
        return bot_dir

    image = f"{_image_name(name)}:pack-{uuid.uuid4().hex[:8]}"
    print("Building the image (docker build), a few minutes the first time...", flush=True)
    build = [*docker, "build", "--platform", "linux/amd64", "-t", image, str(bot_dir.resolve())]
    try:
        if subprocess.run(build, stdin=subprocess.DEVNULL).returncode != 0:
            raise PackError(
                f"docker build failed; its output is above. {bot_dir} is kept; run the command "
                "again with --force."
            )
        wait = "a few minutes" if request.clock_times else "about 2 minutes"
        print(f"Running your engine in the image, {wait}...", flush=True)
        _stop_on_failure(check_engine_in_image(docker, image, arch), bot_dir)
        outcome = package_check.package_check(bot_dir, "chess", wanted=True, docker=docker)
        severity: Severity = "warn" if outcome.status == "skip" else outcome.status
        skipped = "not checked: " if outcome.status == "skip" else ""
        _stop_on_failure([(severity, "package", skipped + outcome.message)], bot_dir)
        print(f"Writing {archive}...", flush=True)
        unpacked = save_image(docker, image, archive)
    finally:
        package_check._quiet([*docker, "rmi", "-f", image])

    compressed = archive.stat().st_size
    warnings = size_warnings(compressed, unpacked)
    print(f"Wrote {archive} ({compressed / _MB:.0f} MB compressed, {unpacked / _MB:.0f} unpacked)")
    print("\n".join(warnings) if warnings else "Ready: upload it through the Chipzen web UI.")
    return archive


def _image_name(name: str) -> str:
    """``name`` as Docker wants it: lower case, single separators."""
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:100].strip("-") or "engine"


def chess_pack_cli(args: list[str] | None = None) -> None:
    """CLI entry point for the chess-pack command."""
    parser = argparse.ArgumentParser(
        prog="chipzen-sdk chess-pack",
        description=(
            "Package your UCI chess engine for upload: writes a bot folder (NAME-bot) from the "
            "chess-uci template, builds the image, runs the engine in it, and writes "
            "NAME.tar.gz. Needs Docker."
        ),
        epilog=(
            "example: chipzen-sdk chess-pack ./my-engine --with net.nnue "
            "--option EvalFile=/bot/engine/net.nnue"
        ),
    )
    parser.add_argument("engine", type=Path, help="Your engine: a Linux x86-64 program")
    parser.add_argument("--name", help="Name of the package (default: the engine file's name)")
    parser.add_argument(
        "--with",
        dest="extras",
        metavar="PATH",
        type=Path,
        action="append",
        default=[],
        help=(
            "A file or folder the engine needs (a network, an opening book). It goes to "
            "/bot/engine/ in the image. Repeatable."
        ),
    )
    parser.add_argument(
        "--option",
        dest="options",
        metavar="NAME=VALUE",
        action="append",
        default=[],
        help="A UCI option to set at start-up, for example Hash=128. Repeatable.",
    )
    parser.add_argument(
        "--clock-times",
        action="store_true",
        help=(
            "Send the engine the clocks (go wtime ... btime ...) in place of go movetime. For an "
            "engine that reads only the clock"
        ),
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=Path(),
        help="The folder to write to (default: the current one)",
    )
    parser.add_argument(
        "--no-build",
        dest="build",
        action="store_false",
        help="Stop when the bot folder is ready. Does not need Docker, and does not run the engine",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help=(
            "Replace the files an earlier chess-pack wrote, your changes to them included. "
            "Other files stay"
        ),
    )
    request = Request(**vars(parser.parse_args(args)))
    try:
        chess_pack(request)
    except (PackError, OSError) as problem:
        sys.stdout.flush()
        print(f"Error: {problem}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("Stopped.", file=sys.stderr)
        sys.exit(130)
    print("Before you upload, check that your engine's licence allows it.")


__all__ = ["PackError", "Request", "chess_pack", "chess_pack_cli"]
