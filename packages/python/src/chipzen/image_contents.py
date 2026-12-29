"""What a bot's image may lack, read from its folder: files and Python packages.

``validate`` imports the bot on the builder's own computer, where every file
sits next to ``bot.py`` and every package they ever installed is importable.
The image holds only what the ``Dockerfile`` puts there. The three checks here
compare the two, for every game:

* ``image_files``: the local modules the bot imports (and whether they are
  compiled, when the Dockerfile compiles with Cython).
* ``image_packages``: the installed packages the bot imports.
* ``image_data``: the data files the bot opened while the checks ran.

Nothing is built: the Dockerfile is read as text, and this module does not
follow everything it can do (a RUN that moves files, a base image that brings
them). So a finding is always a warning. The package check, which starts the
image, decides.
"""

from __future__ import annotations

import ast
import contextlib
import copy
import importlib.metadata
import importlib.util
import os
import posixpath
import re
import sys
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

from chipzen.dockerfile import Result, copy_operands, dockerfile_instructions

# ---------------------------------------------------------------------------
# The bot's imports
# ---------------------------------------------------------------------------


def _what_runs(node: ast.AST) -> Iterable[ast.AST]:
    """The parts of ``node``, without what ``if TYPE_CHECKING:`` or ``if __name__ ...:`` guards."""
    if isinstance(node, ast.If) and re.search("TYPE_CHECKING|__name__", ast.unparse(node.test)):
        return node.orelse
    return ast.iter_child_nodes(node)


def _imports(node: ast.AST, package: list[str]) -> Iterator[tuple[str, list[str]]]:
    """Every import under ``node``, as (module, names). ``package`` is the one it is in."""
    if isinstance(node, ast.Import):
        yield from ((alias.name, []) for alias in node.names)
    elif isinstance(node, ast.ImportFrom):
        above = package[: len(package) - (node.level - 1)] if node.level else []
        module = ".".join([*above, *filter(None, [node.module])])
        if module:
            yield module, [alias.name for alias in node.names]
    else:
        for child in _what_runs(node):
            yield from _imports(child, package)


def _local_files(bot_dir: Path, module: str, names: list[str]) -> list[Path]:
    """The bot folder's files that the import loads, or [] if it is not local."""
    files: list[Path] = []
    folder = bot_dir
    for part in module.split("."):
        if (folder / part / "__init__.py").is_file():
            files.append(folder / part / "__init__.py")
        elif (folder / f"{part}.py").is_file():
            return [*files, folder / f"{part}.py"]
        elif not (folder / part).is_dir():
            return files
        folder = folder / part
    candidates = [c for n in names for c in (folder / f"{n}.py", folder / n / "__init__.py")]
    return files + [candidate for candidate in candidates if candidate.is_file()]


def _usage(bot_dir: Path, entry: str, tree: ast.Module) -> tuple[set[str], set[str]]:
    """What the bot loads, from its entry point on: local files, and other top-level modules."""
    files, modules = {entry}, set()
    queue = [(entry, tree)]
    while queue:
        name, parsed = queue.pop()
        for module, names in _imports(parsed, name.split("/")[:-1]):
            found = _local_files(bot_dir, module, names)
            top = module.split(".")[0]
            # A folder with no Python file of ours in it is not a module we can judge.
            if not found and not (bot_dir / top).is_dir():
                modules.add(top)
            for path in found:
                rel = path.relative_to(bot_dir).as_posix()
                if rel not in files:
                    files.add(rel)
                    # Importing the file reports any error in it.
                    with contextlib.suppress(SyntaxError, ValueError, OSError):
                        queue.append((rel, ast.parse(path.read_text(encoding="utf-8"))))
    return files, modules


# ---------------------------------------------------------------------------
# The Dockerfile: what each stage holds
# ---------------------------------------------------------------------------


@dataclass
class _Stage:
    """What one build stage holds of the bot folder, and the packages it installs."""

    name: str = ""
    workdir: str = "/"
    #: Path in the image -> the file of the bot folder it comes from.
    files: dict[str, str] = field(default_factory=dict)
    variables: dict[str, str] = field(default_factory=dict)
    #: Normalised names the stage asks pip for -> whether extras were asked for.
    packages: dict[str, bool] = field(default_factory=dict)
    #: The requirements files it installs, relative to the bot folder.
    requirements: list[str] = field(default_factory=list)


class _Build:
    """The Dockerfile's steps, followed stage by stage."""

    def __init__(self, bot_dir: Path) -> None:
        self.bot_dir = bot_dir
        self.stages: list[_Stage] = []
        self.local: set[str] = set()
        for folder, folders, names in os.walk(bot_dir):
            if "pyvenv.cfg" in names or Path(folder).name in (".git", "__pycache__"):
                folders.clear()
            else:
                self.local |= {Path(folder, n).relative_to(bot_dir).as_posix() for n in names}
        self.ignored = left_out(ignore_lines(bot_dir), self.local)
        text = (bot_dir / "Dockerfile").read_text("utf-8")
        for keyword, arguments in dockerfile_instructions(text):
            if keyword == "FROM":
                words = [w for w in arguments.split() if not w.startswith("--")]
                stage = copy.deepcopy(self.stage(words[0] if words else "")) or _Stage()
                stage.name = words[2].lower() if len(words) > 2 else ""
                self.stages.append(stage)
            elif self.stages:
                self.follow(self.stages[-1], keyword, arguments)

    def stage(self, name: str) -> _Stage | None:
        if name.isdigit():
            return dict(enumerate(self.stages)).get(int(name))
        return next((s for s in reversed(self.stages) if s.name == name.lower() != ""), None)

    def follow(self, stage: _Stage, keyword: str, arguments: str) -> None:
        if keyword == "RUN":
            for command in re.split(r"&&|\|\||;|\||\n", arguments):
                words = [w.strip("\"'[],()") for w in command.split()]
                self.run(stage, [w for w in words if w])
            return
        known = stage.variables
        arguments = re.sub(
            r"\$(?:(\w+)|\{(\w+)\})", lambda m: known.get(m[1] or m[2], m[0]), arguments
        )
        if keyword in ("COPY", "ADD"):
            self.copy(stage, arguments)
        elif keyword == "WORKDIR":
            stage.workdir = posixpath.join(stage.workdir, re.sub("[\"']", "", arguments))
        elif keyword in ("ENV", "ARG"):
            if keyword == "ENV" and re.match(r"\w+\s", arguments):  # ENV name value
                arguments = "=".join(arguments.split(None, 1))
            for name, value in re.findall(r"(\w+)=(\"[^\"]*\"|'[^']*'|\S*)", arguments):
                known[name] = value.strip("\"'")

    def copy(self, stage: _Stage, arguments: str) -> None:
        flags, operands = copy_operands(arguments)
        present = {rel: rel for rel in self.local - self.ignored}
        *sources, target = operands or [""]
        origin = next((f.partition("=")[2] for f in flags if f.startswith("--from")), None)
        if origin is not None:
            other = self.stage(origin) or _Stage()
            present = {path.strip("/"): rel for path, rel in other.files.items()}
            # A builder's packages (Cython, a compiler) stay behind unless a folder is copied over.
            if any(re.search(r"^/usr/|venv|(^|/)\.*[^./*]*/?$", source) for source in sources):
                stage.packages |= other.packages
                stage.requirements += other.requirements
        parents = any(flag.startswith("--parents") for flag in flags)
        to = posixpath.join(stage.workdir, target)
        for source in sources:
            # Only with --parents is `**` more than `*`.
            pieces = _pieces(source if parents else source.replace("**", "*"))
            found = present
            if source.endswith(".so") and not any(_glob(pieces, p.split("/")) for p in present):
                # Compiled in a way this module does not follow.
                found = {_compiled(p): rel for p, rel in present.items() if p.endswith(".py")}
            for path, rel in found.items():
                parts = path.split("/")
                reach = _glob(pieces, parts)
                if not reach:
                    continue
                rest = path if parents else "/".join(parts[max(reach) :])
                stage.files[_clean(posixpath.join(to, rest or parts[-1]))] = rel
                # `COPY bot.py /app` makes the file /app, unless that is a folder by then.
                if not rest and len(sources) == 1 and not target.endswith(("/", ".")):
                    stage.files[_clean(to)] = rel

    def run(self, stage: _Stage, words: list[str]) -> None:
        names = [posixpath.basename(word) for word in words]
        if "cythonize" in names:
            for word in words[names.index("cythonize") + 1 :]:
                pieces = _pieces(posixpath.join(stage.workdir, word))
                for path in [p for p in stage.files if p.endswith(".py")]:
                    if len(_pieces(path)) in _glob(pieces, _pieces(path)):
                        stage.files[_compiled(path)] = stage.files[path]
        elif "install" in words and {"pip", "pip3"} & set(names):
            arguments = iter(words[words.index("install") + 1 :])
            for word in arguments:
                if word in ("-r", "--requirement"):
                    self.read_requirements(stage, next(arguments, ""))
                elif word.startswith(("--requirement=", "-r")):
                    self.read_requirements(stage, re.sub("^(--requirement=|-r)", "", word))
                elif word in _PIP_VALUE_OPTIONS:
                    next(arguments, None)
                elif not word.startswith(("-", "2>", ">")):
                    _add_package(stage, word)

    def read_requirements(self, stage: _Stage, name: str) -> None:
        # The path is the image's; the file is the bot folder's, by name.
        rel = _clean(name) if _clean(name) in self.local else posixpath.basename(name)
        if rel not in self.local or rel in stage.requirements:
            return
        stage.requirements.append(rel)
        for raw in (self.bot_dir / rel).read_text("utf-8", "replace").splitlines():
            line = re.sub(r"(^|\s)#.*", "", raw).strip()
            nested = re.match(r"(?:-r|--requirement)[\s=]*(\S+)", line)
            if nested:
                folder = posixpath.dirname(rel)
                self.read_requirements(stage, posixpath.join(folder, nested.group(1)))
            elif not line.startswith("-"):
                _add_package(stage, line)


def _compiled(path: str) -> str:
    return path.removesuffix(".py") + ".cpython-3-linux-gnu.so"


def _clean(path: str) -> str:
    return posixpath.normpath(re.sub("/+", "/", path))


def _pieces(path: str) -> list[str]:
    return [piece for piece in _clean(path).split("/") if piece not in ("", ".")]


def _glob(pattern: list[str], parts: list[str]) -> set[int]:
    """How many leading ``parts`` of a path the pattern can take up. Empty: no match."""
    reach = {0}
    for piece in pattern:
        if piece == "**":
            reach = set(range(min(reach, default=len(parts) + 1), len(parts) + 1))
        else:
            piece = piece.replace("[^", "[!")
            reach = {i + 1 for i in reach if i < len(parts) and fnmatchcase(parts[i], piece)}
    return reach


def ignore_lines(bot_dir: Path) -> list[str]:
    """The lines of the ``.dockerignore`` that Docker uses for this folder."""
    # Docker prefers the ignore file named after the Dockerfile.
    paths = [bot_dir / "Dockerfile.dockerignore", bot_dir / ".dockerignore"]
    path = next((p for p in paths if p.is_file()), None)
    return path.read_text(encoding="utf-8", errors="replace").splitlines() if path else []


def left_out(lines: Iterable[str], local: set[str]) -> set[str]:
    """Which of these paths in the bot folder the ``.dockerignore`` lines leave out."""
    ignored: set[str] = set()
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        # `**.json` is `**/*.json`, and `data**` is `data*` with all that is in it.
        pattern = re.sub(r"\*\*(?=[^/])", "**/*", line.lstrip("!").strip())
        pieces = _pieces(re.sub(r"(?<=[^/])\*\*", "*", pattern))
        matching = {rel for rel in local if pieces and _glob(pieces, rel.split("/"))}
        ignored = ignored - matching if line.startswith("!") else ignored | matching
    return ignored


# ---------------------------------------------------------------------------
# Packages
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


def _normal(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _add_package(stage: _Stage, requirement: str) -> None:
    match = re.match(r"([A-Za-z0-9][\w.-]*)\s*(\[)?", requirement)
    if match:
        name = _normal(match.group(1))
        stage.packages[name] = stage.packages.get(name, False) or bool(match.group(2))


def _with_dependencies(packages: dict[str, bool]) -> set[str]:
    """Every package pip will install, as far as this computer knows their dependencies."""
    have: set[str] = set()
    queue = list(packages.items())
    while queue:
        name, extras = queue.pop()
        if name in have:
            continue
        have.add(name)
        if name == _SDK_PACKAGE:
            have |= _SDK_BRINGS
            continue
        requires: list[str] = []
        with contextlib.suppress(importlib.metadata.PackageNotFoundError):
            requires = importlib.metadata.requires(name) or []
        for requirement in requires:
            match = re.match(r"[A-Za-z0-9][\w.-]*", requirement)
            if match and (extras or "extra ==" not in requirement):
                queue.append((_normal(match.group()), "[" in requirement.split(";")[0]))
    return have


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


def _check_packages(modules: set[str], stage: _Stage) -> Result:
    have = _with_dependencies(stage.packages)
    missing: dict[str, str] = {}
    for module in sorted(modules - sys.stdlib_module_names):
        packages = [_SDK_PACKAGE] if module == "chipzen" else _packages_with_module(module)
        if have & {_normal(name) for name in (module, *packages)}:
            continue
        # If this computer cannot import it either, running the bot says so.
        with contextlib.suppress(ImportError, ValueError):
            if packages or importlib.util.find_spec(module) is not None:
                missing[module] = packages[0] if packages else module
    if not missing:
        message = "The Dockerfile installs every package the bot imports"
        return "pass", "image_packages", message
    where = stage.requirements[0] if stage.requirements else "a requirements.txt it installs"
    fix = f"add {_some(list(missing.values()))} to {where}"
    return _warning("image_packages", list(missing), "ModuleNotFoundError", fix)


# ---------------------------------------------------------------------------
# The checks
# ---------------------------------------------------------------------------


def _some(names: list[str]) -> str:
    more = f" and {len(names) - 3} more" if len(names) > 3 else ""
    return ", ".join(names[:3]) + more


def _warning(check: str, missing: list[str], error: str, fix: str) -> Result:
    message = (
        f"The image may not have {_some(missing)}, and the bot would stop with {error}. This may "
        f"be a false alarm: validate only read the Dockerfile. Likely fix: {fix}. To be sure, "
        "start the image (needs Docker): chipzen-sdk validate . --package-check"
    )
    return "warn", check, message


def _copy_fix(build: _Build, missing: list[str], where: str) -> str:
    ignored = [rel for rel in missing if rel in build.ignored]
    if ignored:
        return f"take {_some(ignored)} out of the .dockerignore"
    tops = list(dict.fromkeys(rel.split("/")[0] for rel in missing))
    others = ", and the same for the others" if len(tops) > 1 else ""
    return f"`COPY {tops[0]} ./{tops[0]}` in the Dockerfile{where}{others}"


def check_image_contents(bot_dir: Path, entry_point: Path, tree: ast.Module) -> list[Result]:
    """The ``image_files`` and ``image_packages`` checks. [] with no usable Dockerfile."""
    build = _Build(bot_dir) if (bot_dir / "Dockerfile").is_file() else None
    if build is None or not build.stages:
        return []
    entry = entry_point.relative_to(bot_dir).as_posix()
    files, modules = _usage(bot_dir, entry, tree)
    image = build.stages[-1]
    # The path of each module in the image, without its .py or .cpython-*.so.
    present = {re.sub(r"\.[^/]*$", "", p) for p in image.files if p.endswith((".py", ".so"))}
    # Where the bot looks for modules: beside the entry point, and in Python's own folders.
    folders = {posixpath.dirname(p) for p in present if posixpath.basename(p) == entry_point.stem}
    folders |= {posixpath.dirname(p) for p, rel in image.files.items() if rel == entry}
    folders |= {m[0] for p in present if (m := re.match(".*/(site|dist)-packages", p))}
    folders |= set(image.variables.get("PYTHONPATH", "").split(":"))

    def arrives(rel: str) -> bool:
        seen = posixpath.relpath(rel, posixpath.dirname(entry) or ".").removesuffix(".py")
        return any(_clean(posixpath.join(folder, seen)) in present for folder in folders)

    # Python imports a folder's other files without an empty __init__.py.
    missing = [
        rel
        for rel in sorted(files, key=lambda rel: (rel != entry, rel))
        if not arrives(rel)
        and (not rel.endswith("__init__.py") or (bot_dir / rel).read_bytes().strip())
    ]
    if missing:
        copied = {rel for stage in build.stages for rel in stage.files.values()}
        compiled = {rel for s in build.stages for p, rel in s.files.items() if p.endswith(".so")}
        source_only = [rel for rel in missing if compiled and rel in copied - compiled]
        fix = _copy_fix(build, missing, "" if entry in missing else f", beside {entry}")
        if source_only:
            fix = f"compile {_some(source_only)} with cythonize as well"
        elif compiled and not build.ignored & set(missing):
            fix += ", and compile it with cythonize as well"
        result = _warning("image_files", missing, "ModuleNotFoundError", fix)
    else:
        result = (
            "pass",
            "image_files",
            "Every local file the bot imports is copied into the image",
        )
    return [result, _check_packages(modules, image)]


#: Files ``validate`` reads itself, or that belong on the builder's computer only.
_NOT_DATA = (
    *("Dockerfile", "*.dockerignore", "chipzen.toml", ".env", ".env.*", "requirements*.txt"),
    *("*.py", "*.pyc", "*.so", "*.pyd"),
)


def check_image_data(bot_dir: Path, opened: set[str]) -> list[Result]:
    """The ``image_data`` check: files in ``opened`` that the image may lack.

    Only a problem is reported: a bot that opens nothing gets no line.
    """
    build = _Build(bot_dir.resolve()) if (bot_dir / "Dockerfile").is_file() else None
    if build is None or not build.stages:
        return []
    image = build.stages[-1]
    paths = {Path(name).resolve() for name in opened}
    rels = {
        p.relative_to(build.bot_dir).as_posix() for p in paths if p.is_relative_to(build.bot_dir)
    }
    missing = [
        rel
        for rel in sorted(rels & build.local - set(image.requirements) - set(image.files.values()))
        if not any(fnmatchcase(posixpath.basename(rel), pattern) for pattern in _NOT_DATA)
        and not any(path.endswith(f"/{rel}") for path in image.files)
    ]
    if not missing:
        return []
    fix = _copy_fix(build, missing, "'s last stage")
    return [_warning("image_data", missing, "FileNotFoundError", fix)]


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
