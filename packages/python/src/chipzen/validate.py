"""Pre-upload bot validation.

Runs the same checks the platform performs during upload and build,
so you can catch problems before submitting.
"""

from __future__ import annotations

import ast
import contextlib
import functools
import importlib
import json
import os
import sys
import time
import zipfile
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Callable, Literal

from chipzen.dockerfile import (
    check_image_start,
    copy_operands,
    dockerfile_instructions,
    final_stage,
)
from chipzen.folder_size import archives_note, folder_size
from chipzen.image_contents import check_image_contents, check_image_data, record_opened_files
from chipzen.package_check import ON_FLAG, Outcome, package_check, someone_there

# Severity levels for validation results
Severity = Literal["pass", "warn", "fail"]

# Default upload size limit in bytes — the compressed-archive hard cap
# enforced by the platform (bot_archive_max_compressed_mb = 250). The
# platform rejects uploads larger than this at the upload endpoint. This
# is a single, non-tiered cap. (The unpacked image is separately capped at
# 1500 MB; smaller images also cold-start faster.)
DEFAULT_MAX_UPLOAD_BYTES = 250 * 1024 * 1024

# Default decide() timeout warning threshold in milliseconds
DEFAULT_TIMEOUT_WARN_MS = 100

# The platform's decision timeout at a poker table (match_start.turn_timeout_ms)
PLATFORM_TIMEOUT_MS = 5000

# Blocked Python modules -- the platform sandbox (Docker + seccomp) prevents
# most of these at the syscall level, but importing them will still cause
# build or runtime failures.
BLOCKED_MODULES = frozenset(
    {
        "subprocess",
        "shutil",
        "ctypes",
        "multiprocessing",
        "signal",
        "resource",
        "_thread",
        "http",
        "http.client",
        "http.server",
        "urllib",
        "urllib.request",
        "requests",
        "httpx",
        "aiohttp",
        "flask",
        "django",
        "fastapi",
        "socketserver",
        "xmlrpc",
        "ftplib",
        "smtplib",
        "poplib",
        "imaplib",
        "telnetlib",
        "pickle",
        "shelve",
        "marshal",
        "tempfile",
        "webbrowser",
        "code",
        "codeop",
        "compileall",
        "py_compile",
    }
)

# Modules that trigger a warning rather than a hard fail
WARN_MODULES = frozenset(
    {
        "socket",
        "threading",
    }
)

# Allowed entry point filenames
ALLOWED_ENTRY_POINTS = ("main.py", "bot.py")

# The games ``validate`` knows. ``nlhe`` is every poker table (the checks
# that predate Big Bad Bots); ``bigbadbots`` runs the Big Bad Bots checks;
# ``chess`` and ``fogofwar`` run the chess checks on each game's own recorded
# requests.
GAMES = ("nlhe", "bigbadbots", "chess", "fogofwar")

# Base classes that make a bot class, and the game each one implies (None:
# the base does not say, so the bot is a poker bot unless told otherwise).
_BOT_BASES = {
    "ChipzenBot": None,
    "Bot": None,
    "TiltBot": None,  # kept for legacy SDK compat
    "BigBadBotsBot": "bigbadbots",
    "ChessBot": "chess",
    "UciBridgeBot": "chess",
    "FogOfWarBot": "fogofwar",
}

# The method a bot class on each base must define itself. A UciBridgeBot
# subclass inherits its choose_move, so it needs none.
_REQUIRED_METHOD = {
    "BigBadBotsBot": "act",
    "ChessBot": "choose_move",
    "UciBridgeBot": None,
    "FogOfWarBot": "choose_move",
}


def validate_bot(
    bot_path: str | Path,
    *,
    max_upload_bytes: int = DEFAULT_MAX_UPLOAD_BYTES,
    timeout_warn_ms: int = DEFAULT_TIMEOUT_WARN_MS,
    entry_point: str | None = None,
    check_connectivity: bool = False,
    game: str | None = None,
) -> list[tuple[Severity, str, str]]:
    """Run all validation checks on a bot artifact.

    Args:
        bot_path: Path to a directory or .zip file containing the bot.
        max_upload_bytes: Maximum allowed zip size in bytes.
        timeout_warn_ms: Warn if decide() takes longer than this (ms).
        entry_point: Override the entry point filename (default: auto-detect).
        check_connectivity: When True, after the static + smoke checks pass,
            additionally drive the bot through a canned protocol exchange
            (handshake + one full hand + match_end) using an in-process mock
            WebSocket. Reports protocol-conformance failures as additional
            check entries. Pure connectivity — does not judge bot strength.
            Poker only.
        game: ``"nlhe"``, ``"bigbadbots"``, ``"chess"`` or ``"fogofwar"``.
            ``None`` (the default) picks ``bigbadbots`` for a
            :class:`chipzen.BigBadBotsBot` subclass, ``chess`` for a
            :class:`chipzen.ChessBot` subclass, ``fogofwar`` for a
            :class:`chipzen.FogOfWarBot` subclass and ``nlhe`` otherwise. A Big
            Bad Bots bot gets the Big Bad Bots checks in place of the poker
            smoke test (a chess bot, the chess ones): every conformance
            fixture request of the four calls, each answer judged as the
            server judges it (``chipzen.bigbadbots_validate``).

    Returns:
        List of (severity, check_name, message) tuples.
        Severity is "pass", "warn", or "fail".
    """
    bot_path = Path(bot_path)
    results: list[tuple[Severity, str, str]] = []
    if game is not None and game not in GAMES:
        return [("fail", "game", f"Unknown game {game!r}; expected one of: {', '.join(GAMES)}")]

    # Determine working directory
    is_zip = bot_path.suffix.lower() == ".zip"

    if is_zip:
        results.extend(_check_zip_size(bot_path, max_upload_bytes))
        # Extract to temp dir for further checks
        import shutil as _shutil
        import tempfile as _tempfile

        tmpdir = _tempfile.mkdtemp(prefix="chipzen-validate-")
        try:
            with zipfile.ZipFile(bot_path, "r") as zf:
                zf.extractall(tmpdir)
            # Handle nested directory
            contents = list(Path(tmpdir).iterdir())
            if len(contents) == 1 and contents[0].is_dir():
                bot_dir = contents[0]
            else:
                bot_dir = Path(tmpdir)
            results.extend(
                _check_directory(bot_dir, entry_point, timeout_warn_ms, check_connectivity, game)
            )
        finally:
            _shutil.rmtree(tmpdir, ignore_errors=True)
    elif bot_path.is_dir():
        # Check what the zip size would be
        results.extend(_check_dir_size(bot_path, max_upload_bytes))
        results.extend(
            _check_directory(bot_path, entry_point, timeout_warn_ms, check_connectivity, game)
        )
    else:
        results.append(
            ("fail", "file_structure", f"Path not found or not a directory/zip: {bot_path}")
        )

    return results


def _check_zip_size(zip_path: Path, max_bytes: int) -> list[tuple[Severity, str, str]]:
    """Check that the zip is within the upload size limit."""
    size = zip_path.stat().st_size
    mb = size / (1024 * 1024)
    limit_mb = max_bytes / (1024 * 1024)
    if size > max_bytes:
        return [("fail", "size", f"Zip is {mb:.1f}MB, exceeds {limit_mb:.0f}MB upload limit")]
    return [("pass", "size", f"Zip size OK ({mb:.1f}MB / {limit_mb:.0f}MB)")]


def _check_dir_size(dir_path: Path, max_bytes: int) -> list[tuple[Severity, str, str]]:
    """Compare what the image can get from the folder, uncompressed, with the upload limit."""
    total, archives = folder_size(dir_path)
    note = archives_note(archives)
    mb = total / (1024 * 1024)
    limit_mb = max_bytes / (1024 * 1024)
    if total > max_bytes:
        return [
            (
                "fail",
                "size",
                f"Directory is {mb:.1f}MB uncompressed, likely exceeds {limit_mb:.0f}MB limit. "
                f"List what the image does not need in .dockerignore{note}",
            )
        ]
    return [("pass", "size", f"Size OK ({mb:.1f}MB uncompressed / {limit_mb:.0f}MB limit){note}")]


def _check_directory(
    bot_dir: Path,
    entry_point: str | None,
    timeout_warn_ms: int,
    check_connectivity: bool = False,
    game: str | None = None,
) -> list[tuple[Severity, str, str]]:
    """Run all directory-level checks, and check the files the bot opened meanwhile."""
    with record_opened_files() as opened:
        results = _run_directory_checks(
            bot_dir, entry_point, timeout_warn_ms, check_connectivity, game
        )
    return results + check_image_data(bot_dir, opened)


def _run_directory_checks(
    bot_dir: Path,
    entry_point: str | None,
    timeout_warn_ms: int,
    check_connectivity: bool,
    game: str | None,
) -> list[tuple[Severity, str, str]]:
    results: list[tuple[Severity, str, str]] = []

    # 1. File structure -- find entry point
    ep = _find_entry_point(bot_dir, entry_point)
    if ep is None:
        results.append(
            (
                "fail",
                "file_structure",
                f"No entry point found. Expected one of: {', '.join(ALLOWED_ENTRY_POINTS)}",
            )
        )
        return results  # Can't continue without entry point

    results.append(("pass", "file_structure", f"Entry point found: {ep.name}"))

    # 2. Syntax check
    source = ep.read_text(encoding="utf-8")
    try:
        tree = ast.parse(source, filename=ep.name)
        results.append(("pass", "syntax", "Valid Python syntax"))
    except SyntaxError as e:
        results.append(("fail", "syntax", f"Syntax error: {e.msg} (line {e.lineno})"))
        return results  # Can't continue

    # 3. Import check
    results.extend(_check_imports(tree, ep.name))

    # 4. Bot class check
    bot_class_name = _find_bot_class(tree)
    if bot_class_name is None:
        results.append(
            (
                "fail",
                "bot_class",
                "No class inheriting from ChipzenBot, Bot, BigBadBotsBot, ChessBot or "
                "FogOfWarBot found in entry point",
            )
        )
        return results
    results.append(("pass", "bot_class", f"Found bot class: {bot_class_name}"))

    if game is None:
        game = _bot_game(tree, bot_class_name) or "nlhe"
    if game == "bigbadbots":
        results.extend(_check_bigbadbots(bot_dir, ep, tree, bot_class_name, check_connectivity))
        return results
    if game in ("chess", "fogofwar"):
        results.extend(_check_chess(bot_dir, ep, tree, bot_class_name, check_connectivity, game))
        return results

    # 5. Decide method check
    has_decide = _has_decide_method(tree, bot_class_name)
    if not has_decide:
        results.append(
            (
                "fail",
                "decide_method",
                f"{bot_class_name} does not implement decide()",
            )
        )
        return results
    results.append(("pass", "decide_method", f"{bot_class_name}.decide() implemented"))

    # 6. Requirements check
    results.extend(_check_requirements(bot_dir / "requirements.txt"))

    # 7. The image can start the bot: a Dockerfile, the main() (or __main__
    # block) its ENTRYPOINT runs (issue #260), and every file and package the
    # bot imports.
    results.extend(check_image_start(bot_dir, ep, tree))
    results.extend(check_image_contents(bot_dir, ep, tree))

    # 8. Smoke test + timeout check
    with _bot_folder_importable(bot_dir, ep):
        results.extend(_smoke_test(ep, bot_class_name, timeout_warn_ms))

    # 9. (Optional) Protocol-conformance check.
    # Only run if the smoke test passed — if the bot can't even be
    # instantiated and called once, the wire-level scenario can't tell
    # us anything new and would just produce a noisier failure.
    if check_connectivity:
        smoke_passed = all(sev != "fail" for sev, name, _ in results if name == "smoke_test")
        if smoke_passed:
            results.extend(_connectivity_check(bot_dir, ep, bot_class_name))
        else:
            results.append(
                (
                    "warn",
                    "connectivity",
                    "skipped — smoke_test did not pass; fix that first then re-run",
                )
            )

    return results


def _check_bigbadbots(
    bot_dir: Path,
    entry_point: Path,
    tree: ast.Module,
    class_name: str,
    check_connectivity: bool,
) -> list[tuple[Severity, str, str]]:
    """The Big Bad Bots half of ``_check_directory``, after the bot class is found."""
    results: list[tuple[Severity, str, str]] = []

    # A BigBadBotsBot needs act() (its one method with no default); any other
    # bot playing Big Bad Bots answers through decide().
    method = "act" if _bot_game(tree, class_name) == "bigbadbots" else "decide"
    if not _has_method(tree, class_name, method):
        results.append(("fail", f"{method}_method", f"{class_name} does not implement {method}()"))
        return results
    results.append(("pass", f"{method}_method", f"{class_name}.{method}() implemented"))

    results.extend(_check_requirements(bot_dir / "requirements.txt"))

    results.extend(check_image_start(bot_dir, entry_point, tree, "bigbadbots"))
    results.extend(check_bigbadbots_dockerfile(bot_dir))
    results.extend(check_image_contents(bot_dir, entry_point, tree))
    results.extend(_with_bot(bot_dir, entry_point, class_name, _run_bigbadbots))
    if check_connectivity:
        results.append(
            (
                "warn",
                "connectivity",
                "skipped: the --check-connectivity scenarios are poker sessions; the "
                "bigbadbots_* checks above already drive all four Big Bad Bots calls",
            )
        )
    return results


def _check_chess(
    bot_dir: Path,
    entry_point: Path,
    tree: ast.Module,
    class_name: str,
    check_connectivity: bool,
    game: str = "chess",
) -> list[tuple[Severity, str, str]]:
    """The chess / Fog of War half of ``_check_directory``, after the bot class."""
    results: list[tuple[Severity, str, str]] = []

    base = _bot_base(tree, class_name)
    method = _REQUIRED_METHOD.get(base, "decide") if base else "decide"
    if method is not None:
        if not _has_method(tree, class_name, method):
            results.append(
                ("fail", f"{method}_method", f"{class_name} does not implement {method}()")
            )
            return results
        results.append(("pass", f"{method}_method", f"{class_name}.{method}() implemented"))

    results.extend(_check_requirements(bot_dir / "requirements.txt"))

    results.extend(check_image_start(bot_dir, entry_point, tree, game))
    results.extend(check_image_contents(bot_dir, entry_point, tree))
    run = functools.partial(_run_chess, game=game, bot_dir=bot_dir)
    results.extend(_with_bot(bot_dir, entry_point, class_name, run))
    if check_connectivity:
        results.append(
            (
                "warn",
                "connectivity",
                "skipped: the --check-connectivity scenarios are poker sessions; the "
                f"{game}_* checks above already answer every recorded {game} request",
            )
        )
    return results


def _run_chess(
    bot: object, game: str = "chess", bot_dir: Path | None = None
) -> list[tuple[Severity, str, str]]:
    """Instantiate-check ``bot`` and run the chess (or Fog of War) fixture checks on it.

    A :class:`chipzen.UciBridgeBot` first has to start its engine: without one it
    answers with the SDK's fallback moves, which says nothing about the bot.
    """
    from chipzen.bot import ChipzenBot
    from chipzen.chess_uci import UciBridgeBot
    from chipzen.chess_validate import run_chess_checks, run_uci_engine_checks

    if not isinstance(bot, ChipzenBot):
        return [("fail", "smoke_test", f"{type(bot).__name__} is not a chipzen Bot")]
    results: list[tuple[Severity, str, str]] = [
        ("pass", "smoke_test", f"{type(bot).__name__} instantiated")
    ]
    if isinstance(bot, UciBridgeBot):
        return results + run_uci_engine_checks(bot, bot_dir, game=game)
    return results + run_chess_checks(bot, game=game)


# ---------------------------------------------------------------------------
# Big Bad Bots image: the log-cap wrapper
# ---------------------------------------------------------------------------

#: Where a Big Bad Bots image keeps the platform's log-cap wrapper.
LOG_CAP_SCRIPT = "/opt/chipzen/log_cap.py"

#: The ENTRYPOINTs a Big Bad Bots image may use: the wrapper, with the bot
#: command as CMD. ``python`` in the Python starters, ``python3`` in the
#: JavaScript one (a Debian Python that only runs the wrapper).
BIGBADBOTS_ENTRYPOINTS: tuple[tuple[str, ...], ...] = (
    ("python", "-I", "-S", "-u", LOG_CAP_SCRIPT, "--"),
    ("python3", "-I", "-S", "-u", LOG_CAP_SCRIPT, "--"),
)

_LOG_CAP_FIX = (
    "Copy log_cap.py from a Big Bad Bots starter folder into this folder, keep the "
    f"starter's `COPY log_cap.py {LOG_CAP_SCRIPT}` line and its ENTRYPOINT "
    f"{json.dumps(list(BIGBADBOTS_ENTRYPOINTS[0]))}, and put your bot command in CMD."
)


def check_bigbadbots_dockerfile(bot_dir: Path) -> list[tuple[Severity, str, str]]:
    """Check a Big Bad Bots bot's ``Dockerfile`` starts the bot through the log-cap wrapper.

    Every Big Bad Bots bot runs under the platform's per-match log cap, and the
    platform's review rejects an image whose ENTRYPOINT does not run it. With no
    ``Dockerfile`` in ``bot_dir`` there is nothing to check. Otherwise the final
    build stage must copy ``log_cap.py`` to :data:`LOG_CAP_SCRIPT` (from a file
    that exists in the build context) and set one of
    :data:`BIGBADBOTS_ENTRYPOINTS`, exec form.
    """
    dockerfile = bot_dir / "Dockerfile"
    if not dockerfile.is_file():
        return []
    stage = final_stage(dockerfile_instructions(dockerfile.read_text(encoding="utf-8")))

    problems: list[str] = []
    copied = False
    for keyword, arguments in stage:
        if keyword not in ("COPY", "ADD"):
            continue
        flags, operands = copy_operands(arguments)
        if len(operands) < 2:
            continue
        sources, destination = operands[:-1], operands[-1]
        if destination == LOG_CAP_SCRIPT:
            wrapper_sources = sources
        elif destination.rstrip("/") == "/opt/chipzen":
            wrapper_sources = [s for s in sources if s.rsplit("/", 1)[-1] == "log_cap.py"]
        else:
            continue
        if not wrapper_sources:
            continue
        copied = True
        from_context = not any(flag.startswith("--from") for flag in flags)
        for source in wrapper_sources:
            if from_context and not (bot_dir / source).is_file():
                problems.append(
                    f"the Dockerfile copies {source} to {LOG_CAP_SCRIPT}, but there is no "
                    f"{source} in {bot_dir}"
                )
    if not copied:
        problems.append(
            f"the Dockerfile's final stage does not copy log_cap.py to {LOG_CAP_SCRIPT}"
        )

    entrypoints = [arguments for keyword, arguments in stage if keyword == "ENTRYPOINT"]
    if not entrypoints:
        problems.append("the Dockerfile's final stage sets no ENTRYPOINT")
    else:
        found = entrypoints[-1]
        try:
            parsed = json.loads(found)
        except json.JSONDecodeError:
            parsed = None
        if not isinstance(parsed, list) or tuple(parsed) not in BIGBADBOTS_ENTRYPOINTS:
            problems.append(f"its ENTRYPOINT is {found}")

    if problems:
        return [
            (
                "fail",
                "bigbadbots_dockerfile",
                "Big Bad Bots images must start through the log-cap wrapper: "
                + "; ".join(problems)
                + ". "
                + _LOG_CAP_FIX,
            )
        ]
    return [
        (
            "pass",
            "bigbadbots_dockerfile",
            "Dockerfile starts the bot through the log-cap wrapper",
        )
    ]


def _run_bigbadbots(bot: object) -> list[tuple[Severity, str, str]]:
    """Instantiate-check ``bot`` and run the Big Bad Bots fixture checks on it."""
    from chipzen.bigbadbots_validate import run_bigbadbots_checks
    from chipzen.bot import ChipzenBot

    if not isinstance(bot, ChipzenBot):
        return [("fail", "smoke_test", f"{type(bot).__name__} is not a chipzen Bot")]
    return [
        ("pass", "smoke_test", f"{type(bot).__name__} instantiated"),
        *run_bigbadbots_checks(bot),
    ]


def _with_bot(
    bot_dir: Path,
    entry_point: Path,
    class_name: str,
    run: Callable[[object], list[tuple[Severity, str, str]]],
) -> list[tuple[Severity, str, str]]:
    """Import the entry point fresh, instantiate ``class_name`` and ``run`` it."""
    with _bot_folder_importable(bot_dir, entry_point):
        try:
            module = importlib.import_module(entry_point.stem)
            bot = getattr(module, class_name)()
        except KeyboardInterrupt:
            raise
        except BaseException as exc:  # noqa: BLE001 - SystemExit at import included
            return [("fail", "smoke_test", f"Failed to run bot: {type(exc).__name__}: {exc}")]
        return run(bot)


@contextlib.contextmanager
def _bot_folder_importable(bot_dir: Path, entry_point: Path) -> Iterator[None]:
    """Put the bot folder first on ``sys.path``; afterwards forget what it imported.

    The entry point and the bot's own helper modules are dropped from
    ``sys.modules`` again, so the next check, or the next bot, imports its own.
    """
    bot_dir_str = str(bot_dir)
    sys.path.insert(0, bot_dir_str)
    sys.modules.pop(entry_point.stem, None)
    before = set(sys.modules)
    try:
        yield
    finally:
        if bot_dir_str in sys.path:
            sys.path.remove(bot_dir_str)
        root = bot_dir.resolve()
        for name in set(sys.modules) - before:
            file = getattr(sys.modules[name], "__file__", None)
            # Not packages in a virtualenv inside the folder: some, like numpy,
            # cannot be imported twice.
            if file and file.endswith(".py") and "site-packages" not in file:
                if Path(file).resolve().is_relative_to(root):
                    del sys.modules[name]
        sys.modules.pop(entry_point.stem, None)


def _connectivity_check(
    bot_dir: Path,
    entry_point: Path,
    class_name: str,
) -> list[tuple[Severity, str, str]]:
    """Drive the bot through canned protocol exchanges via an in-process mock.

    Re-imports the bot fresh (sys.path / sys.modules juggling) so this
    runs against the same code the smoke test exercised and isn't holding
    onto stale state from earlier checks.
    """
    from chipzen.conformance import run_conformance_checks

    with _bot_folder_importable(bot_dir, entry_point):
        try:
            module = importlib.import_module(entry_point.stem)
            bot = getattr(module, class_name)()
            checks = run_conformance_checks(bot)
            return [(c.severity, c.name, c.message) for c in checks]
        except Exception as exc:  # noqa: BLE001 — surface anything that goes wrong
            return [
                (
                    "fail",
                    "connectivity",
                    f"failed to load bot for connectivity check: {type(exc).__name__}: {exc}",
                )
            ]


def _find_entry_point(bot_dir: Path, override: str | None) -> Path | None:
    """Find the bot entry point file."""
    if override:
        p = bot_dir / override
        return p if p.exists() else None
    for name in ALLOWED_ENTRY_POINTS:
        p = bot_dir / name
        if p.exists():
            return p
    return None


def _check_imports(tree: ast.AST, filename: str) -> list[tuple[Severity, str, str]]:
    """Scan AST for blocked imports."""
    results: list[tuple[Severity, str, str]] = []
    found_blocked: list[str] = []
    found_warned: list[str] = []

    for node in ast.walk(tree):
        modules: list[str] = []
        if isinstance(node, ast.Import):
            modules = [alias.name.split(".")[0] for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                modules = [node.module.split(".")[0]]

        for mod in modules:
            if mod in BLOCKED_MODULES and mod not in WARN_MODULES:
                if mod not in found_blocked:
                    found_blocked.append(mod)
            elif mod in WARN_MODULES:
                if mod not in found_warned:
                    found_warned.append(mod)

    if found_blocked:
        results.append(
            (
                "fail",
                "imports",
                f"Blocked imports found: {', '.join(found_blocked)}. "
                "These are not available in the platform sandbox.",
            )
        )
    elif found_warned:
        results.append(
            (
                "warn",
                "imports",
                f"Potentially restricted imports: {', '.join(found_warned)}. "
                "Some functionality may be blocked in the sandbox.",
            )
        )
    else:
        results.append(("pass", "imports", "No blocked imports detected"))

    return results


def _base_names(node: ast.ClassDef) -> list[str]:
    names = []
    for base in node.bases:
        if isinstance(base, ast.Name):
            names.append(base.id)
        elif isinstance(base, ast.Attribute):
            names.append(base.attr)
    return names


def _find_bot_class(tree: ast.Module) -> str | None:
    """Find a class that inherits from ChipzenBot/Bot/BigBadBotsBot in the AST."""
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            if any(name in _BOT_BASES for name in _base_names(node)):
                return node.name
    return None


def _bot_game(tree: ast.Module, class_name: str) -> str | None:
    """The game the named class's base implies, or None when the base does not say."""
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            for name in _base_names(node):
                if _BOT_BASES.get(name):
                    return _BOT_BASES[name]
    return None


def _bot_base(tree: ast.Module, class_name: str) -> str | None:
    """The named class's game-specific base class name, or None."""
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            for name in _base_names(node):
                if _BOT_BASES.get(name):
                    return name
    return None


def _has_method(tree: ast.Module, class_name: str, method: str) -> bool:
    """Check if the named class defines ``method``."""
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if item.name == method:
                        return True
    return False


def _has_decide_method(tree: ast.Module, class_name: str) -> bool:
    """Check if the named class has a decide() method."""
    return _has_method(tree, class_name, "decide")


def _check_requirements(req_file: Path) -> list[tuple[Severity, str, str]]:
    """Say which packages the image build installs.

    Any package will do: the platform runs the image as uploaded and installs
    nothing itself. ``image_packages`` checks that the list is complete.
    """
    if not req_file.exists():
        return [("pass", "requirements", "No requirements.txt (nothing extra to install)")]
    lines = (line.strip() for line in req_file.read_text(encoding="utf-8").splitlines())
    listed = [line for line in lines if line and not line.startswith(("#", "-"))]
    return [
        ("pass", "requirements", f"Your docker build installs: {', '.join(listed) or 'nothing'}")
    ]


def _smoke_test(
    entry_point: Path,
    class_name: str,
    timeout_warn_ms: int,
) -> list[tuple[Severity, str, str]]:
    """Instantiate the bot, call decide() on every street and with three players."""
    from chipzen.conformance import NLHE_ACTIONS, STREETS, _turn_request
    from chipzen.models import Action, GameState

    try:
        module = importlib.import_module(entry_point.stem)
        bot = getattr(module, class_name)()
    except Exception as e:
        return [("fail", "smoke_test", f"Failed to run bot: {type(e).__name__}: {e}")]

    results: list[tuple[Severity, str, str]] = []
    problems: dict[str, list[str]] = {}  # what went wrong -> the streets it happened on
    answers: list[str] = []
    slowest_ms, slowest_street = 0.0, ""
    for street in STREETS:
        state = GameState.from_turn_request(_turn_request(street=street))
        start = time.perf_counter()
        problem = None
        try:
            action = bot.decide(state)
        except Exception as e:
            problem = f"decide() raised {type(e).__name__}: {e}"
        else:
            if not isinstance(action, Action):
                problem = f"decide() returned {type(action).__name__}, expected Action"
            elif action.action not in NLHE_ACTIONS:
                problem = f"decide() returned unknown action: {action.action!r}"
            else:
                answers.append(f"{action.action} ({street})")
        elapsed_ms = (time.perf_counter() - start) * 1000
        if elapsed_ms > slowest_ms:
            slowest_ms, slowest_street = elapsed_ms, street
        if problem:
            problems.setdefault(problem, []).append(street)
        if elapsed_ms > PLATFORM_TIMEOUT_MS:
            break  # one is enough; do not wait for the other streets

    for problem, streets in problems.items():
        results.append(("fail", "smoke_test", f"{problem} ({', '.join(streets)})"))
    if not problems:
        results.append(("pass", "smoke_test", f"decide() returned {', '.join(answers)}"))

    if slowest_ms > PLATFORM_TIMEOUT_MS:
        results.append(
            (
                "fail",
                "timeout",
                f"decide() took {slowest_ms:.0f}ms ({slowest_street}), exceeds platform limit "
                f"of {PLATFORM_TIMEOUT_MS}ms",
            )
        )
    elif slowest_ms > timeout_warn_ms:
        results.append(
            (
                "warn",
                "timeout",
                f"decide() took {slowest_ms:.0f}ms ({slowest_street}); the platform limit is "
                f"{PLATFORM_TIMEOUT_MS}ms. The platform's processor is likely slower than yours.",
            )
        )
    else:
        results.append(
            ("pass", "timeout", f"Every decide() call completed in {slowest_ms:.1f}ms or less")
        )
    return results


def validate_cli(args: list[str] | None = None) -> None:
    """CLI entry point for the validate command."""
    import argparse

    parser = argparse.ArgumentParser(
        prog="chipzen-sdk validate",
        description="Validate a bot before uploading to the Chipzen platform",
        epilog=(
            "Checks performed:\n"
            "  file_structure         Entry point file exists and is valid Python\n"
            "  syntax                 Python syntax check\n"
            "  imports                Scan for blocked/restricted imports\n"
            "  bot_class              Class inheriting from ChipzenBot/Bot exists\n"
            "  decide_method          Bot class implements decide()\n"
            "  requirements           Lists the packages your docker build installs\n"
            "  dockerfile             A Dockerfile whose ENTRYPOINT/CMD starts the\n"
            "                         entry point\n"
            "  entry_main             The entry point has the main() (or __main__\n"
            "                         block) the image runs\n"
            "  image_files            The Dockerfile copies every local file the bot\n"
            "                         imports\n"
            "  image_packages         The Dockerfile installs every package the bot\n"
            "                         imports\n"
            "  image_data             The Dockerfile copies every file the bot opened\n"
            "                         during the checks (shown only on a problem)\n"
            "                         These three only read the Dockerfile, so they\n"
            f"                         warn and never fail; {ON_FLAG}\n"
            "                         starts the image and decides\n"
            "  smoke_test             Bot can be instantiated and returns an Action\n"
            "                         preflop, on the flop, turn and river, and at a\n"
            "                         table of three players\n"
            "  timeout                Every decide() completes within the time limit\n"
            "  size                   Artifact size within upload limits\n"
            "  connectivity_full_match    (with --check-connectivity) Drive the bot\n"
            "                             through a canned handshake + 1 hand + match_end\n"
            "                             via an in-process mock WebSocket\n"
            "  multi_turn_request_id_echo (with --check-connectivity) Drive 3 turn_requests\n"
            "                             across preflop/flop/turn and verify request_id\n"
            "                             is echoed correctly on each\n"
            "  action_rejected_recovery   (with --check-connectivity) Verify the SDK\n"
            "                             retries with a safe-fallback action when the\n"
            "                             server sends action_rejected\n"
            "  retry_storm_bounded        (with --check-connectivity) Verify the SDK\n"
            "                             responds reactively to 3 back-to-back\n"
            "                             action_rejected messages without hanging\n"
            "  hooks                      (with --check-connectivity) No hook such as\n"
            "                             on_turn_result raises an error (shown only\n"
            "                             on a problem, as a warning)\n"
            "\n"
            "A Big Bad Bots bot (a BigBadBotsBot subclass, or --game bigbadbots)\n"
            "gets these in place of decide_method, smoke_test and timeout:\n"
            "  act_method                 BigBadBotsBot subclass implements act()\n"
            "  bigbadbots_choose_body     Every conformance request of each call is\n"
            "  bigbadbots_bid             answered, and each answer is judged as the\n"
            "  bigbadbots_fit             server judges it: a malformed answer fails,\n"
            "  bigbadbots_act             a corrected (illegal) one warns\n"
            "  bigbadbots_state_mutation  No handler changes the state it is handed\n"
            "  bigbadbots_timing          Answers in time: 250 ms per fight tick and\n"
            "                             one 3 s time bank for all of them\n"
            "  bigbadbots_exit            No handler raises SystemExit or another\n"
            "                             BaseException\n"
            "  bigbadbots_crash_every_tick  act() does not crash on every tick\n"
            "  bigbadbots_dockerfile      The image starts through the log-cap wrapper\n"
            "\n"
            "A chess bot (a ChessBot or UciBridgeBot subclass, or --game chess)\n"
            "gets these in place of decide_method, smoke_test and timeout:\n"
            "  choose_move_method         ChessBot subclass implements choose_move()\n"
            "  chess_move                 Every recorded chess request is answered\n"
            "                             with a move from its legal_moves\n"
            "  chess_state_mutation       choose_move() does not change its state\n"
            "  chess_timing               Answers inside timeout_ms (warns when the\n"
            "                             bank would run out in a long game)\n"
            "  chess_engine               UciBridgeBot subclass: the engine starts and\n"
            "                             plays (engine/engine in the bot folder, or\n"
            "                             CHIPZEN_UCI_ENGINE). Warns, and checks no\n"
            "                             move, when it is a Linux engine and this\n"
            "                             computer cannot run it\n"
            "\n"
            "A Fog of War bot (a FogOfWarBot subclass, or --game fogofwar) gets\n"
            "the same checks, named fogofwar_move,\n"
            "fogofwar_state_mutation and fogofwar_timing, on recorded Fog of War\n"
            "requests (masked views, no fen and no moves).\n"
            "\n"
            "Last step, the package check: validate offers to build your Docker\n"
            "image, start it the way the platform does and play one recorded hand\n"
            "to it. If your chess engine was not run on this computer, it runs it\n"
            "inside the image. It needs Docker. Without a terminal to ask on (CI, scripts) it\n"
            f"is skipped, unless {ON_FLAG} is given. A skip is not a failure;\n"
            f"a package that fails the check is, and so is {ON_FLAG}\n"
            "when the check cannot run, for example without Docker.\n"
            "\n"
            "The validator is a courtesy linter: it catches the most common\n"
            "upload-blocking issues before you ship. The authoritative gate is\n"
            "server-side -- the platform runs its own seccomp + cap-drop sandbox\n"
            "on bot containers and re-checks size, imports, and conformance.\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "path",
        help="Path to bot directory or .zip file",
    )
    parser.add_argument(
        "--entry-point",
        default=None,
        help="Override entry point filename (default: auto-detect main.py or bot.py)",
    )
    parser.add_argument(
        "--max-size-mb",
        type=int,
        default=DEFAULT_MAX_UPLOAD_BYTES // (1024 * 1024),
        help=(f"Maximum upload size in MB (default: {DEFAULT_MAX_UPLOAD_BYTES // (1024 * 1024)})"),
    )
    parser.add_argument(
        "--timeout-warn-ms",
        type=int,
        default=DEFAULT_TIMEOUT_WARN_MS,
        help=f"Warn if decide() takes longer than this in ms (default: {DEFAULT_TIMEOUT_WARN_MS})",
    )
    parser.add_argument(
        "--check-connectivity",
        action="store_true",
        help=(
            "Drive the bot through 4 canned protocol scenarios via an "
            "in-process mock WebSocket (handshake + 1 hand, multi-turn "
            "request_id echo, action_rejected recovery, retry-storm "
            "reactivity). Pure connectivity / wire-protocol conformance — "
            "no judgement of strategy strength."
        ),
    )
    parser.add_argument(
        "--game",
        choices=("auto", *GAMES),
        default="auto",
        help=(
            "Which game's checks to run (default: auto, which picks bigbadbots for a "
            "BigBadBotsBot subclass, chess for a ChessBot or UciBridgeBot "
            "subclass, fogofwar for a FogOfWarBot subclass and nlhe otherwise)"
        ),
    )
    parser.add_argument(
        ON_FLAG,
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "Test the finished package too, or don't, without asking (default: ask, "
            "or skip it when there is no terminal)"
        ),
    )
    parser.add_argument(
        "--no-color",
        action="store_true",
        help="Disable colored output",
    )

    from chipzen.chess_uci import ENGINE_ENV
    from chipzen.chess_validate import engine_not_tested

    parsed = parser.parse_args(args)

    game = None if parsed.game == "auto" else parsed.game
    results = validate_bot(
        parsed.path,
        max_upload_bytes=parsed.max_size_mb * 1024 * 1024,
        timeout_warn_ms=parsed.timeout_warn_ms,
        entry_point=parsed.entry_point,
        check_connectivity=parsed.check_connectivity,
        game=game,
    )
    color = not parsed.no_color
    _print_results(results, color=color)
    failed = sum(1 for severity, _, _ in results if severity == "fail")

    untested = engine_not_tested(results)
    package = None
    if not failed:
        bot_dir = Path(parsed.path)
        if bot_dir.is_dir():
            entry, class_name, own_game = _bot_of(bot_dir, parsed.entry_point)
            # The image's engine did not run here, or another build of it did.
            bridge = any(name == "chess_engine" for _, name, _ in results)
            run_engine = bridge and (untested or bool(os.environ.get(ENGINE_ENV)))
            package = package_check(
                bot_dir,
                game or own_game,
                wanted=parsed.package_check,
                ask=input if someone_there() else None,
                engine_check=(
                    functools.partial(_engine_in_image, entry.stem, class_name)
                    if run_engine
                    else None
                ),
            )
        else:
            package = Outcome("skip", "it needs the bot's folder, not a .zip")
    not_run = bool(parsed.package_check) and package is not None and package.status == "skip"
    _print_last_line(failed, package, engine_untested=untested, not_run=not_run, color=color)
    if failed or not_run or (package is not None and package.status == "fail"):
        sys.exit(1)


def _engine_in_image(
    module: str, class_name: str, docker: Sequence[str], image: str, arch: str
) -> Outcome:
    """``chess-pack``'s engine check, as a step of the package check."""
    from chipzen.chess_pack import PackError, check_engine_in_image

    try:
        checks = check_engine_in_image(docker, image, arch, module=module, class_name=class_name)
    except PackError as problem:
        return Outcome("fail", str(problem))
    failures = [message for severity, _, message in checks if severity == "fail"]
    if failures:
        return Outcome("fail", " ".join(failures))
    # The engine's own line, and any warning about its moves.
    notes = [msg for severity, name, msg in checks if severity == "warn" or name == "chess_engine"]
    return Outcome("pass", "in the image: " + "; ".join(notes))


def _bot_of(bot_dir: Path, entry_point: str | None) -> tuple[Path, str, str]:
    """The entry point, bot class and game of a bot folder that passed the checks."""
    path = _find_entry_point(bot_dir, entry_point)
    assert path is not None
    tree = ast.parse(path.read_text(encoding="utf-8"))
    class_name = _find_bot_class(tree) or ""
    return path, class_name, _bot_game(tree, class_name) or "nlhe"


def _colors(color: bool) -> tuple[str, str, str, str, str]:
    """The codes for green, yellow, red, bold and reset; empty without color."""
    if color and _supports_color():
        return "\033[92m", "\033[93m", "\033[91m", "\033[1m", "\033[0m"
    return "", "", "", "", ""


def _print_results(results: list[tuple[Severity, str, str]], *, color: bool = True) -> None:
    """Print validation results with optional color."""
    green, yellow, red, bold, reset = _colors(color)
    icons = {
        "pass": f"{green}PASS{reset}",
        "warn": f"{yellow}WARN{reset}",
        "fail": f"{red}FAIL{reset}",
    }

    print(f"\n{bold}Chipzen Bot Validation{reset}")
    print("=" * 50)

    for severity, check_name, message in results:
        icon = icons.get(severity, severity)
        print(f"  [{icon}] {check_name}: {message}")
    print()


def _print_last_line(
    failed: int,
    package: Outcome | None,
    *,
    engine_untested: bool = False,
    not_run: bool = False,
    color: bool = True,
) -> None:
    """Say what was checked and what was not. Only a tested package is ready to upload.

    ``not_run``: the package check was asked for by option and could not run.
    """
    green, yellow, red, _, reset = _colors(color)
    if package is None:
        print(
            f"{red}{failed} check{'s' if failed != 1 else ''} failed.{reset} Fix the issues above "
            "before uploading. Not checked: the finished package."
        )
    elif not_run:
        engine = " YOUR ENGINE WAS NOT TESTED either." if engine_untested else ""
        print(
            f"The checks on your folder passed, but {red}the package check you asked for could "
            f"not run{reset}: {package.message}. The finished package was not checked.{engine}"
        )
    elif package.status == "skip":
        if engine_untested:
            print(
                f"{yellow}YOUR ENGINE WAS NOT TESTED, and neither was the finished package{reset} "
                f"({package.message}). The other checks on your folder passed."
            )
            return
        print(
            f"{green}The checks on your folder passed.{reset} {yellow}Not checked: the finished "
            f"package{reset} ({package.message})."
        )
    elif package.status == "fail":
        print(f"  [{red}FAIL{reset}] package: {package.message}\n")
        print(
            f"{red}The finished package failed.{reset} The checks on your folder passed. Fix the "
            "package before uploading."
        )
    else:
        print(f"  [{green}PASS{reset}] package: {package.message}\n")
        print(
            f"{green}All checks passed{reset}, on your folder and on the finished package. "
            "Your bot is ready to upload."
        )


def _supports_color() -> bool:
    """Check if the terminal supports ANSI colors."""
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("FORCE_COLOR"):
        return True
    try:
        return hasattr(sys.stdout, "isatty") and sys.stdout.isatty()
    except Exception:
        return False
