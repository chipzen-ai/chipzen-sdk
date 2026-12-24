"""What a bot's image will hold, read from its folder: files and Python packages.

``validate`` imports the bot on the builder's own computer, where every file
sits next to ``bot.py`` and every package they ever installed is importable.
The image holds only what the ``Dockerfile`` puts there. The three checks here
compare the two, for every game:

* ``image_files``: each local module the bot imports is copied into the image
  (and compiled, when the Dockerfile compiles with Cython).
* ``image_packages``: each installed package the bot imports is one the
  Dockerfile installs.
* ``image_data``: each data file the bot opened while the checks ran is copied.

Nothing is built: the Dockerfile is read as text. Where it does something this
module cannot follow (a base image that is not ``python``, conda, a URL
requirement), a finding is a warning, not a failure.
"""

from __future__ import annotations

import ast
import contextlib
import importlib.metadata
import importlib.util
import os
import re
import sys
from collections.abc import Iterator
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

from chipzen.dockerfile import Result, copy_operands, dockerfile_instructions

# ---------------------------------------------------------------------------
# The bot's imports
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Import:
    module: str
    names: tuple[str, ...]
    #: Inside a ``try`` that catches the ImportError: the bot runs without it.
    optional: bool


_IMPORT_ERRORS = {"ImportError", "ModuleNotFoundError", "Exception", "BaseException"}


def _catches_import_error(node: ast.Try) -> bool:
    for handler in node.handlers:
        if handler.type is None:
            return True
        caught = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
        if any(isinstance(c, ast.Name) and c.id in _IMPORT_ERRORS for c in caught):
            return True
    return False


def _never_runs_in_the_image(node: ast.AST) -> bool:
    """An ``if TYPE_CHECKING:`` or ``if __name__ == "__main__":`` block."""
    if not isinstance(node, ast.If):
        return False
    names = {n.id for n in ast.walk(node.test) if isinstance(n, ast.Name)}
    attributes = {n.attr for n in ast.walk(node.test) if isinstance(n, ast.Attribute)}
    return "TYPE_CHECKING" in names | attributes or "__name__" in names


def _imports(node: ast.AST, package: str, optional: bool = False) -> Iterator[_Import]:
    """Every import under ``node``. ``package`` is the dotted package it is in."""
    if isinstance(node, ast.Import):
        for alias in node.names:
            yield _Import(alias.name, (), optional)
    elif isinstance(node, ast.ImportFrom):
        module = node.module or ""
        if node.level:
            parts = package.split(".") if package else []
            parts = parts[: len(parts) - (node.level - 1)]
            module = ".".join([*parts, module] if module else parts)
        if module:
            yield _Import(module, tuple(alias.name for alias in node.names), optional)
    elif isinstance(node, ast.If) and _never_runs_in_the_image(node):
        for statement in node.orelse:
            yield from _imports(statement, package, optional)
    elif isinstance(node, ast.Try) and _catches_import_error(node):
        for statement in node.body:
            yield from _imports(statement, package, True)
        for other in (*node.handlers, *node.orelse, *node.finalbody):
            yield from _imports(other, package, optional)
    else:
        for child in ast.iter_child_nodes(node):
            yield from _imports(child, package, optional)


def _local_files(bot_dir: Path, found: _Import) -> list[Path]:
    """The bot folder's files that ``found`` loads, or [] if it is not local."""
    files: list[Path] = []
    folder = bot_dir
    parts = found.module.split(".")
    for part in parts:
        if (folder / part / "__init__.py").is_file():
            files.append(folder / part / "__init__.py")
        elif (folder / f"{part}.py").is_file():
            return [*files, folder / f"{part}.py"]
        elif not (folder / part).is_dir():
            return files
        folder = folder / part
    for name in found.names:
        for candidate in (folder / f"{name}.py", folder / name / "__init__.py"):
            if candidate.is_file():
                files.append(candidate)
    return files


@dataclass
class _Usage:
    """What the bot's own code loads, starting from the entry point."""

    #: Local file (relative, posix) -> (the file that imports it, optional).
    files: dict[str, tuple[str, bool]] = field(default_factory=dict)
    #: Top-level module that is not local -> (the file that imports it, optional).
    modules: dict[str, tuple[str, bool]] = field(default_factory=dict)
    #: The parsed local files, the entry point included.
    trees: dict[str, ast.Module] = field(default_factory=dict)


def _note(table: dict[str, tuple[str, bool]], key: str, importer: str, optional: bool) -> None:
    if key not in table or (table[key][1] and not optional):
        table[key] = (importer, optional)


def _usage(bot_dir: Path, entry_point: Path, tree: ast.Module) -> _Usage:
    usage = _Usage()
    entry = entry_point.relative_to(bot_dir).as_posix()
    queue: list[tuple[str, ast.Module, bool]] = [(entry, tree, False)]
    while queue:
        name, module, via_optional = queue.pop()
        usage.trees[name] = module
        package = ".".join(name.split("/")[:-1])
        for found in _imports(module, package):
            optional = found.optional or via_optional
            files = _local_files(bot_dir, found)
            if not files:
                top = found.module.split(".")[0]
                # A folder with no Python file of ours in it is not a module we can judge.
                if not (bot_dir / top).is_dir():
                    _note(usage.modules, top, name, optional)
            for path in files:
                rel = path.relative_to(bot_dir).as_posix()
                if rel == entry:
                    continue
                _note(usage.files, rel, name, optional)
                if rel in usage.trees:
                    continue
                try:
                    parsed = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
                except (SyntaxError, ValueError, OSError):
                    continue  # importing it reports the error
                usage.trees[rel] = parsed
                queue.append((rel, parsed, optional))
    return usage


# ---------------------------------------------------------------------------
# The Dockerfile: which files reach the final image
# ---------------------------------------------------------------------------


@dataclass
class _Stage:
    base: str
    name: str
    steps: list[tuple[str, str]] = field(default_factory=list)


def _stages(bot_dir: Path) -> list[_Stage]:
    stages: list[_Stage] = []
    for keyword, arguments in dockerfile_instructions((bot_dir / "Dockerfile").read_text("utf-8")):
        if keyword == "FROM":
            words = [w for w in arguments.split() if not w.startswith("--")]
            name = words[2].lower() if len(words) > 2 and words[1].lower() == "as" else ""
            stages.append(_Stage(words[0] if words else "", name))
        elif stages:
            stages[-1].steps.append((keyword, arguments))
    return stages


def _final_chain(stages: list[_Stage]) -> list[_Stage]:
    """The final stage, and the earlier stages it is built FROM."""
    chain = [stages[-1]]
    earlier = stages[:-1]
    while True:
        index = next(
            (
                i
                for i in range(len(earlier) - 1, -1, -1)
                if earlier[i].name and earlier[i].name == chain[-1].base.lower()
            ),
            None,
        )
        if index is None:
            return chain
        chain.append(earlier[index])
        earlier = earlier[:index]


def _commands(stage: _Stage) -> Iterator[list[str]]:
    """Each shell command of the stage's RUN steps, as words."""
    for keyword, arguments in stage.steps:
        if keyword == "RUN":
            for command in re.split(r"&&|\|\||;|\|", arguments):
                words = [w.strip("\"'[],()") for w in command.split()]
                yield [w for w in words if w]


def _source_covers(source: str, rel: str) -> bool:
    """Whether a COPY source (a file, a folder or a pattern) takes in ``rel``."""
    if "$" in source:
        return True  # a build argument: give it the benefit of the doubt
    source = source.strip("/")
    while source.startswith("./"):
        source = source[2:]
    if source in ("", "."):
        return True
    patterns, parts = source.split("/"), rel.split("/")
    return len(patterns) <= len(parts) and all(
        fnmatchcase(part, pattern) for part, pattern in zip(parts, patterns)
    )


def _copies(stage: _Stage, rel: str) -> bool:
    """Whether the stage copies ``rel`` from the bot folder."""
    for keyword, arguments in stage.steps:
        if keyword == "RUN" and re.search(r"--mount=\S*type=bind", arguments):
            return True
        if keyword in ("COPY", "ADD"):
            flags, operands = copy_operands(arguments)
            if not any(flag.startswith("--from") for flag in flags) and any(
                _source_covers(source, rel) for source in operands[:-1]
            ):
                return True
    return False


def _taken_from_builders(chain: list[_Stage]) -> tuple[list[str], bool]:
    """What the final image takes from other stages with ``COPY --from``.

    ``(sources, packages)``: the sources that can hold the bot's own files, and
    whether some other source is a folder of installed packages.
    """
    sources: list[str] = []
    packages = False
    for stage in chain:
        for keyword, arguments in stage.steps:
            flags, operands = copy_operands(arguments) if keyword == "COPY" else ([], [])
            if any(flag.startswith("--from") for flag in flags):
                for source in operands[:-1]:
                    if source.startswith("/usr/") or "site-packages" in source or "venv" in source:
                        packages = True
                    else:
                        sources.append(source)
    return sources, packages


def _is_folder(source: str) -> bool:
    last = source.rstrip("/").rsplit("/", 1)[-1]
    return "$" in source or ("*" not in last and "." not in last.lstrip("."))


def _cython_patterns(stage: _Stage) -> list[str]:
    """The files the stage hands to ``cythonize``, [] if it does not run it."""
    patterns: list[str] = []
    for words in _commands(stage):
        for i, word in enumerate(words):
            if word.rsplit("/", 1)[-1] == "cythonize":
                patterns += [w.removeprefix("./") for w in words[i + 1 :] if w[0] != "-"]
    return patterns


def _dockerignored(bot_dir: Path, rel: str) -> bool:
    path = bot_dir / ".dockerignore"
    if not path.is_file():
        return False
    ignored = False
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        keep = line.startswith("!")
        pattern = line.lstrip("!").strip().removeprefix("./").strip("/")
        regex = ""
        for token in re.findall(r"\*\*/|\*\*|\*|\?|[^*?]+", pattern):
            wild = {"**/": "(?:.*/)?", "**": ".*", "*": "[^/]*", "?": "[^/]"}
            regex += wild.get(token) or re.escape(token)
        if pattern and re.fullmatch(regex + r"(?:/.*)?", rel):
            ignored = not keep
    return ignored


def _missing_from_image(bot_dir: Path, stages: list[_Stage], rel: str) -> str | None:
    """Why ``rel`` will not be in the final image, or None if it will be."""
    if _dockerignored(bot_dir, rel):
        return "the .dockerignore leaves it out"
    chain = _final_chain(stages)
    if any(_copies(stage, rel) for stage in chain):
        return None
    reason = "the Dockerfile does not copy it"
    taken, _ = _taken_from_builders(chain)
    name = rel.rsplit("/", 1)[-1]
    for stage in stages:
        if stage in chain or not _copies(stage, rel):
            continue
        if any(_is_folder(s) or fnmatchcase(name, s.rsplit("/", 1)[-1]) for s in taken):
            return None
        if not rel.endswith(".py") or not taken:
            reason = "the Dockerfile copies it into a build stage, not into the final image"
            continue
        patterns = _cython_patterns(stage)
        if not patterns or any("$" in p or fnmatchcase(rel, p) for p in patterns):
            return None
        reason = "the Dockerfile copies it but does not compile it (cythonize names other files)"
    return reason


# ---------------------------------------------------------------------------
# The Dockerfile: which packages it installs
# ---------------------------------------------------------------------------

#: What every image with the SDK can import. ``tomli`` is not one of them:
#: only an image with Python 3.10 gets it.
_SDK_PACKAGE = "chipzen-bot"
_SDK_BRINGS = {_SDK_PACKAGE, "websockets"}

#: pip options that take a value as the next word.
_PIP_VALUE_OPTIONS = frozenset(
    "-c --constraint -i --index-url --extra-index-url -f --find-links -t --target --prefix "
    "--root --platform --python-version --implementation --abi --only-binary --no-binary "
    "--timeout --retries --progress-bar --trusted-host --cache-dir --upgrade-strategy".split()
)

_OPAQUE_INSTALLERS = frozenset({"conda", "mamba", "micromamba", "poetry", "pipenv", "pdm", "pixi"})


def _normal(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


@dataclass
class _Installs:
    #: Normalised names the Dockerfile asks pip for -> whether extras were asked for.
    packages: dict[str, bool] = field(default_factory=dict)
    #: True when it also installs something this module cannot list.
    opaque: bool = False
    #: The requirements files it installs, relative to the bot folder.
    files: list[str] = field(default_factory=list)

    def add(self, requirement: str) -> None:
        requirement = requirement.split(";")[0].strip()
        match = re.match(r"([A-Za-z0-9][\w.-]*)\s*(\[)?", requirement)
        path_like = re.match(r"[./]|[a-z+]+://", requirement) or requirement.endswith(
            (".whl", ".gz", ".zip")
        )
        if match is None or (path_like and "@" not in requirement):
            self.opaque = True
        else:
            name = _normal(match.group(1))
            self.packages[name] = self.packages.get(name, False) or bool(match.group(2))


def _read_requirements(path: Path, installs: _Installs, seen: set[Path]) -> None:
    if path in seen or not path.is_file():
        return
    seen.add(path)
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = re.sub(r"(^|\s)#.*", "", raw).strip()
        nested = re.match(r"(?:-r|--requirement)[\s=]*(\S+)", line)
        if nested:
            _read_requirements(path.parent / nested.group(1), installs, seen)
        elif line.startswith(("-e", "--editable")):
            installs.opaque = True
        elif line and not line.startswith("-"):
            installs.add(re.split(r"\s--hash", line)[0].rstrip("\\"))


def _installs(bot_dir: Path, stages: list[_Stage]) -> _Installs:
    installs = _Installs()
    seen: set[Path] = set()
    chain = _final_chain(stages)
    base = chain[-1].base.removeprefix("docker.io/").removeprefix("library/")
    if not base.startswith("python:"):
        installs.opaque = True
    # A builder's packages (Cython, a compiler) stay behind unless a folder of
    # them is copied over.
    taken, packages = _taken_from_builders(chain)
    if packages or any(_is_folder(source) for source in taken):
        chain = stages
    for stage in chain:
        for words in _commands(stage):
            names = {w.rsplit("/", 1)[-1] for w in words}
            if names & _OPAQUE_INSTALLERS or any(w.startswith(("python3-", "py3-")) for w in words):
                installs.opaque = True
            if {"uv", "sync"} <= names:
                installs.opaque = True
            if "install" not in words or not names & {"pip", "pip3"}:
                continue
            arguments = iter(words[words.index("install") + 1 :])
            for word in arguments:
                if word in ("-r", "--requirement"):
                    _add_requirements_file(bot_dir, next(arguments, ""), installs, seen)
                elif word.startswith(("--requirement=", "-r")):
                    name = word.removeprefix("--requirement=").removeprefix("-r")
                    _add_requirements_file(bot_dir, name, installs, seen)
                elif word in ("-e", "--editable"):
                    installs.opaque = True
                elif word in _PIP_VALUE_OPTIONS:
                    next(arguments, None)
                elif not word.startswith(("-", "2>", ">")):
                    installs.add(word)
    return installs


def _add_requirements_file(bot_dir: Path, name: str, installs: _Installs, seen: set[Path]) -> None:
    # The path is the image's; the file is the bot folder's, by name.
    local = bot_dir / name if (bot_dir / name).is_file() else bot_dir / Path(name).name
    if local.is_file():
        installs.files.append(local.relative_to(bot_dir).as_posix())
        _read_requirements(local, installs, seen)
    else:
        installs.opaque = True


def _with_dependencies(installs: _Installs) -> tuple[set[str], list[str]]:
    """Every package pip will install, and those whose dependencies are unknown here."""
    have: set[str] = set()
    unknown: list[str] = []
    queue = list(installs.packages.items())
    while queue:
        name, extras = queue.pop()
        if name in have:
            continue
        have.add(name)
        if name == _SDK_PACKAGE:
            have |= _SDK_BRINGS
            continue
        try:
            requires = importlib.metadata.requires(name) or []
        except importlib.metadata.PackageNotFoundError:
            unknown.append(name)
            continue
        for requirement in requires:
            if "extra ==" in requirement and not extras:
                continue
            match = re.match(r"[A-Za-z0-9][\w.-]*", requirement)
            if match:
                queue.append((_normal(match.group()), "[" in requirement.split(";")[0]))
    return have, unknown


def _packages_with_module(module: str) -> list[str]:
    """The installed packages that provide ``module``.

    ``importlib.metadata.packages_distributions`` does this, but on Python 3.10
    it misses every wheel without a ``top_level.txt``, which is most new ones.
    """
    found = set()
    for package in importlib.metadata.distributions():
        tops = {file.parts[0].split(".")[0] for file in package.files or ()}
        if module in tops and package.metadata["Name"]:
            found.add(package.metadata["Name"])
    return sorted(found)


def _package_results(usage: _Usage, installs: _Installs) -> list[Result]:
    have, unknown = _with_dependencies(installs)
    where = installs.files[0] if installs.files else "requirements.txt"
    problems: list[Result] = []
    for module, (importer, optional) in sorted(usage.modules.items()):
        if module in sys.stdlib_module_names or module == "__future__":
            continue
        packages = [_SDK_PACKAGE] if module == "chipzen" else _packages_with_module(module)
        if _normal(module) in have or any(_normal(p) in have for p in packages):
            continue
        if not packages:
            # Not installed as a package. If it cannot be imported at all, running
            # the bot says so; if it can, it comes from somewhere on this computer.
            try:
                present = importlib.util.find_spec(module) is not None
            except (ImportError, ValueError):
                present = False
            if present:
                problems.append(
                    (
                        "warn",
                        "image_packages",
                        f"{importer} imports {module}, which this computer finds outside the bot "
                        "folder. The image will only have it if your Dockerfile puts it there.",
                    )
                )
            continue
        named = " or ".join(packages)
        if optional:
            problems.append(
                (
                    "warn",
                    "image_packages",
                    f"{importer} imports {module} if it can. This computer has it ({named}), the "
                    f"image will not: the Dockerfile does not install it. Add it to {where} if "
                    "the bot should have it.",
                )
            )
            continue
        message = (
            f"{importer} imports {module}. This computer has it ({named}), but the Dockerfile "
            f"does not install it, so the bot would stop with ModuleNotFoundError: No module "
            f"named '{module}'. Add {packages[0]} to {where}"
            + ("." if installs.files else " and install that file in the Dockerfile.")
        )
        if installs.opaque or unknown:
            sure = f" ({', '.join(unknown)} may bring it)" if unknown else ""
            message += f" Ignore this if your image gets it another way{sure}."
        problems.append(
            ("warn" if installs.opaque or unknown else "fail", "image_packages", message)
        )
    return problems or [
        ("pass", "image_packages", "The Dockerfile installs every package the bot imports")
    ]


# ---------------------------------------------------------------------------
# The checks
# ---------------------------------------------------------------------------


def check_image_contents(bot_dir: Path, entry_point: Path, tree: ast.Module) -> list[Result]:
    """The ``image_files`` and ``image_packages`` checks. [] with no usable Dockerfile."""
    stages = _stages(bot_dir) if (bot_dir / "Dockerfile").is_file() else []
    if not stages:
        return []
    usage = _usage(bot_dir, entry_point, tree)
    entry = entry_point.relative_to(bot_dir).as_posix()
    results: list[Result] = []

    reason = _missing_from_image(bot_dir, stages, entry)
    if reason:
        results.append(
            ("fail", "image_files", f"{entry} will not be in the image: {reason}. Fix its COPY.")
        )
    for rel, (importer, optional) in sorted(usage.files.items()):
        reason = _missing_from_image(bot_dir, stages, rel)
        if reason is None:
            continue
        module = rel.removesuffix(".py").removesuffix("/__init__").replace("/", ".")
        results.append(
            (
                "warn" if optional else "fail",
                "image_files",
                f"{importer} imports {module}, but {rel} will not be in the image: {reason}. "
                f"The bot would stop with ModuleNotFoundError: No module named '{module}'. "
                "Copy the file next to where the Dockerfile copies "
                f"{entry}, and compile it there too if the Dockerfile runs cythonize.",
            )
        )
    if not results:
        results.append(
            ("pass", "image_files", "Every local file the bot imports is copied into the image")
        )
    return results + _package_results(usage, _installs(bot_dir, stages))


#: Files ``validate`` reads itself, or that belong on the builder's computer only.
_NOT_DATA = ("Dockerfile", ".dockerignore", "chipzen.toml", ".env", ".env.*", "requirements*.txt")


def check_image_data(bot_dir: Path, opened: set[str]) -> list[Result]:
    """The ``image_data`` check: files in ``opened`` that the image will lack.

    Only problems are reported: a bot that opens nothing gets no line.
    """
    stages = _stages(bot_dir) if (bot_dir / "Dockerfile").is_file() else []
    if not stages:
        return []
    known = set(_installs(bot_dir, stages).files)
    root = bot_dir.resolve()
    results: list[Result] = []
    for name in sorted(opened):
        path = Path(name).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if (
            path.suffix in (".py", ".pyc", ".so", ".pyd")
            or rel in known
            or any(fnmatchcase(path.name, pattern) for pattern in _NOT_DATA)
        ):
            continue
        reason = _missing_from_image(bot_dir, stages, rel)
        if reason:
            results.append(
                (
                    "fail",
                    "image_data",
                    f"The bot opens {rel}, but it will not be in the image: {reason}. The bot "
                    f"would get FileNotFoundError. Add a line to the Dockerfile's last stage: "
                    f"COPY {rel} /bot/{rel}",
                )
            )
    return results


# ---------------------------------------------------------------------------
# Which files the bot opens while the checks run
# ---------------------------------------------------------------------------

_watching: set[str] | None = None
_hook_added = False


def _on_audit_event(event: str, args: tuple[Any, ...]) -> None:
    if event != "open" or _watching is None or len(args) < 3:
        return
    path, mode, flags = args[:3]
    if isinstance(mode, str):
        writes = bool(set(mode) & set("wax+"))
    else:
        writes = isinstance(flags, int) and bool(flags & (os.O_WRONLY | os.O_RDWR))
    if not writes and isinstance(path, (str, bytes)):
        _watching.add(os.path.abspath(os.fsdecode(path)))


@contextlib.contextmanager
def record_opened_files() -> Iterator[set[str]]:
    """Collect the path of every file opened for reading inside the ``with`` block.

    Python's audit hooks cannot be removed, so one is added on first use and
    does nothing outside the block.
    """
    global _watching, _hook_added
    if not _hook_added:
        sys.addaudithook(_on_audit_event)
        _hook_added = True
    previous, _watching = _watching, set()
    try:
        yield _watching
    finally:
        _watching = previous


__all__ = ["check_image_contents", "check_image_data", "record_opened_files"]
