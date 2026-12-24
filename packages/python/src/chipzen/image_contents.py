"""What a bot's image will hold, read from its folder: files and Python packages.

``validate`` imports the bot on the builder's own computer, where every file
sits next to ``bot.py`` and every package they ever installed is importable.
The image holds only what the ``Dockerfile`` puts there. The three checks here
compare the two, for every game:

* ``image_files``: each local module the bot imports is copied into the image,
  to its place beside the entry point (and compiled, when the Dockerfile
  compiles with Cython).
* ``image_packages``: each installed package the bot imports is one the
  Dockerfile installs.
* ``image_data``: each data file the bot opened while the checks ran is copied.

Nothing is built: the Dockerfile is read as text. Missing files are a failure
only if every step is a plain one that this module understands. After any other
step (a RUN that may make files, an unknown base image) they are a warning.
"""

from __future__ import annotations

import ast
import contextlib
import copy
import importlib.metadata
import importlib.util
import json
import os
import posixpath
import re
import shlex
import sys
import textwrap
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

from chipzen.dockerfile import Result, copy_operands, dockerfile_instructions, start_command

# ---------------------------------------------------------------------------
# The bot's imports
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Import:
    module: str
    names: tuple[str, ...]
    #: It may never run, or the bot catches the ImportError: the bot may do without it.
    optional: bool


#: What is inside may never run. A ``with`` can be ``contextlib.suppress(ImportError)``.
_MAY_NOT_RUN = (
    *(ast.If, ast.For, ast.While, ast.With, ast.ExceptHandler, ast.Match, ast.Lambda),
    *(ast.FunctionDef, ast.AsyncFunctionDef),
)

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
            yield from _imports(statement, package, True)
    elif isinstance(node, ast.Try) and _catches_import_error(node):
        for statement in node.body:
            yield from _imports(statement, package, True)
        for other in (*node.handlers, *node.orelse, *node.finalbody):
            yield from _imports(other, package, optional)
    else:
        for child in ast.iter_child_nodes(node):
            yield from _imports(child, package, optional or isinstance(node, _MAY_NOT_RUN))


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
    init = files[-1].read_text("utf-8", "replace") if files else ""
    for name in found.names:
        if re.search(rf"\b(def |class |as )?{re.escape(name)}(?(1)\b|\s*=)", init):
            continue  # the package's own name, not a file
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


def _commands(stage: _Stage) -> Iterator[list[str]]:
    """Each shell command of the stage's RUN steps, as words."""
    for keyword, arguments in stage.steps:
        if keyword == "RUN":
            for command in re.split(r"&&|\|\||;|\||\n", arguments):
                words = [w.strip("\"'[],()") for w in command.split()]
                yield [w for w in words if w]


# ---------------------------------------------------------------------------
# What each stage holds
# ---------------------------------------------------------------------------


@dataclass
class _Image:
    """The bot folder's files in one build stage."""

    #: Path in the image -> the file of the bot folder it comes from.
    files: dict[str, str] = field(default_factory=dict)
    #: "" as long as the Dockerfile sets none.
    workdir: str = ""
    variables: dict[str, str] = field(default_factory=dict)
    #: The stage's name.
    name: str = ""
    #: Why the image may hold more than ``files``, "" if every step is understood.
    doubt: str = ""
    #: The image the first stage starts from, and the stages whose packages are here.
    base: str = ""
    stages: list[_Stage] = field(default_factory=list)

    def modules(self) -> set[str]:
        """The path of each Python module, without the ``.py`` or ``.cpython-*.so``."""
        found = (p.rpartition("/") for p in self.files if p.endswith((".py", ".so")))
        return {folder + slash + name.split(".")[0] for folder, slash, name in found}

    def other_code(self, sources: Iterable[str]) -> str:
        """Why the image's code may differ from the bot folder's ``sources``, or ""."""
        names = {posixpath.basename(path) for path in self.files} - {"__init__.py"}
        for rel in sorted(sources):
            if posixpath.basename(rel) in names and rel not in self.files.values():
                return f"the image has another {rel}, which may not need it"
        return ""


@dataclass
class _Build:
    #: The stages so far.
    images: list[_Image]
    #: Every file in the bot folder, and those the .dockerignore leaves out.
    local: set[str]
    ignored: set[str]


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


def _clean(path: str) -> str:
    return posixpath.normpath(re.sub("/+", "/", path))


def _pieces(path: str) -> list[str]:
    return [piece for piece in _clean(path).split("/") if piece not in ("", ".")]


def _local_tree(bot_dir: Path) -> set[str]:
    found = set()
    for folder, folders, names in os.walk(bot_dir):
        if "pyvenv.cfg" in names or Path(folder).name in (".git", "__pycache__"):
            folders.clear()
        else:
            found |= {Path(folder, name).relative_to(bot_dir).as_posix() for name in names}
    return found


def _dockerignored(bot_dir: Path, local: set[str]) -> set[str]:
    # Docker prefers the ignore file named after the Dockerfile.
    paths = [bot_dir / "Dockerfile.dockerignore", bot_dir / ".dockerignore"]
    path = next((p for p in paths if p.is_file()), None)
    ignored: set[str] = set()
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines() if path else ():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        # `**.json` is `**/*.json`, and `data**` is `data*` with all that is in it.
        pattern = re.sub(r"\*\*(?=[^/])", "**/*", line.lstrip("!").strip())
        pieces = _pieces(re.sub(r"(?<=[^/])\*\*", "*", pattern))
        matching = {rel for rel in local if pieces and _glob(pieces, rel.split("/"))}
        ignored = ignored - matching if line.startswith("!") else ignored | matching
    return ignored


def _build(bot_dir: Path, stages: list[_Stage]) -> _Build:
    """Follow the Dockerfile's steps, stage by stage."""
    local = _local_tree(bot_dir)
    build = _Build([], local, _dockerignored(bot_dir, local))
    for stage in stages:
        parent = _stage(build, stage.base)
        image = _Image(base=stage.base.removeprefix("docker.io/").removeprefix("library/"))
        if parent is not None:
            image = copy.deepcopy(parent)
        elif not re.match("python([:@]|$)", image.base):
            image.doubt = f"the base image {stage.base} may bring it"
        image.name = stage.name
        image.stages.append(stage)
        for keyword, arguments in stage.steps:
            if not _follow(bot_dir, build, image, keyword, arguments):
                step = textwrap.shorten(f"{keyword} {arguments}", 60, placeholder="...")
                image.doubt = f"validate cannot tell what `{step}` puts there"
        build.images.append(image)
    return build


def _stage(build: _Build, name: str) -> _Image | None:
    if name.isdigit():
        return dict(enumerate(build.images)).get(int(name))
    return next((i for i in reversed(build.images) if i.name == name.lower() != ""), None)


def _follow(bot_dir: Path, build: _Build, image: _Image, keyword: str, arguments: str) -> bool:
    """Apply one step to ``image``. False if it may do more than what was applied."""
    if keyword == "RUN":
        return _follow_run(bot_dir, image, arguments)
    known = image.variables
    arguments = re.sub(r"\$(?:(\w+)|\{(\w+)\})", lambda m: known.get(m[1] or m[2], m[0]), arguments)
    if keyword in ("COPY", "ADD"):
        return _follow_copy(build, image, keyword, arguments)
    if keyword == "WORKDIR":
        path = re.sub("[\"']", "", arguments)
        plain = "$" not in path and bool(image.workdir or path.startswith("/"))
        image.workdir = posixpath.join(image.workdir, path)
        return plain
    if keyword in ("ENV", "ARG"):
        if keyword == "ENV" and re.match(r"\w+\s", arguments):  # ENV name value
            arguments = "=".join(arguments.split(None, 1))
        for name, value in re.findall(r"(\w+)=(\"[^\"]*\"|'[^']*'|\S*)", arguments):
            if keyword == "ENV" or name not in known:
                known[name] = value.strip("\"'")
        return True
    return keyword != "SHELL"


def _follow_copy(build: _Build, image: _Image, keyword: str, arguments: str) -> bool:
    flags, operands = copy_operands(arguments)
    if len(operands) < 2:
        return False
    *sources, target = operands
    origin = next((f.partition("=")[2] for f in flags if f.startswith("--from")), None)
    parents = any(flag.startswith("--parents") for flag in flags)
    plain = (
        "$" not in "".join(operands)
        and bool(image.workdir or target.startswith("/"))
        and all(re.match("--(from|chown|chmod|link)", flag) for flag in flags)
        # ADD unpacks archives.
        and not (keyword == "ADD" and re.search(r"\.(tar|t[bgx]z|[gx]z|bz2)", arguments))
    )
    present = {rel: rel for rel in build.local}
    if origin is not None:
        stage = _stage(build, origin)
        if stage is None:
            return False
        image.doubt = image.doubt or stage.doubt
        present = {path.strip("/"): rel for path, rel in stage.files.items()}
        # A builder's packages (Cython, a compiler) stay behind unless a folder is copied over.
        if any(re.search(r"^/usr/|venv|(^|/)\.*[^./*]*/?$", source) for source in sources):
            image.stages += stage.stages
    to = posixpath.join(image.workdir, target)
    for source in sources:
        pieces = _pieces(source)
        if not parents:  # only there `**` is more than `*`
            pieces = [piece.replace("**", "*") for piece in pieces]
        taken = {path: _glob(pieces, path.split("/")) for path in present}
        # Not in the folder: a heredoc, a URL, another build context, a file a step makes.
        if not any(taken.values()) and not (origin and re.match("/(usr|opt|root|etc)/", source)):
            plain = False
        for path, reach in taken.items():
            if not reach or (origin is None and path in build.ignored):
                continue
            rest = path if parents else "/".join(path.split("/")[max(reach) :])
            places = [_clean(posixpath.join(to, rest or Path(path).name))]
            # `COPY bot.py /app` makes the file /app, unless that is a folder by then.
            if not rest and len(sources) == 1 and not target.endswith(("/", ".")):
                places.append(_clean(to))
            image.files |= dict.fromkeys(places, present[path])
            # Python finds modules in its own folders too, and a .pth file there adds folders.
            plain = plain and not re.search(r"/lib\d*/python|-packages/", places[0])
    return plain


#: Commands that make no file a bot could import or read.
_HARMLESS = re.compile(
    r"(/\S*bin/)?(apt|apt-get|apk|mkdir|chmod|chown|chgrp|useradd|adduser|usermod|groupadd|addgroup"
    r"|rm|rmdir|echo|printf|true|false|test|\[|exit|set|cd|export|ls"
    r"|find(?!.* (-fprint|-(exec|ok)\w* (?!rm |chmod |chown )))"
    r"|python[\d.]* (--version$|-V$|-m (venv|compileall|py_compile)\b"
    r"|-c (\s*((import|from)\s[\w.,* ]+|print\([^()]*\)\s*)(;|$))+$))( |$)",
)
_PIP = re.compile(r"(uv |(/\S*bin/)?python[\d.]* -m )?(/\S*bin/)?pip[\d.]*( |$)")


def _shell_commands(arguments: str) -> list[list[str]] | None:
    """The commands of a RUN, as words. None if they cannot be read, or write to a file."""
    while arguments.startswith("--"):
        arguments = arguments.partition(" ")[2].lstrip()
    if arguments.startswith("["):
        with contextlib.suppress(json.JSONDecodeError):
            return [[str(word) for word in json.loads(arguments)]]
    if "`" in arguments or "$(" in arguments:
        return None
    commands: list[list[str]] = []
    for line in arguments.splitlines():
        commands.append([])
        lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        lexer.commenters = ""
        for token in lexer:
            if not token or token.strip("();<>|&"):
                commands[-1].append(token)
            elif ">" in token:
                # `pip install a>=1` without quotes writes a file named "=1".
                if not re.match(r"/dev/|/etc/|=|\d$", next(lexer, "")):
                    return None
            elif "<" in token:
                next(lexer, None)
            else:
                commands.append([])
    return commands


def _follow_run(bot_dir: Path, image: _Image, arguments: str) -> bool:
    try:
        commands = _shell_commands(arguments)
    except ValueError:  # a quote that does not end on its line
        return False
    for words in commands or ():
        while words and (words[0] in ("{", "}", "!") or re.match(r"\w+=", words[0])):
            words = words[1:]
        command = " ".join(words)
        if _PIP.match(command):
            # Installing a folder can install the bot's own modules.
            installs = _Installs()
            if "install" in words:
                _read_pip_install(bot_dir, words[words.index("install") + 1 :], installs, set())
            plain = not installs.opaque
        elif re.match(r"(/\S*bin/)?cythonize ", command):
            plain = "cd" not in arguments.split() and _cythonize(image, words[1:])
        else:
            plain = not words or _HARMLESS.match(command) is not None
        if not plain:
            return False
    return commands is not None


def _cythonize(image: _Image, words: list[str]) -> bool:
    """Put the compiled modules beside their source. False if the command is not a plain one."""
    if not {"-i", "--inplace"} & set(words):
        return False
    for word in words:
        if word in ("-i", "--inplace", "-3", "-f", "-q", "-k"):
            continue
        pattern = _clean(posixpath.join(image.workdir, word)).split("/")
        same_depth = [p for p in image.files if p.count("/") == len(pattern) - 1]
        found = [p for p in same_depth if p.endswith(".py") and _glob(pattern, p.split("/"))]
        if not found or not re.fullmatch(r"(?!-)([^$*?{[]|\*(?!\*))+\.py", word):
            return False
        for path in found:
            image.files[path[:-3] + ".cpython-3-linux-gnu.so"] = image.files[path]
    return True


_PLAIN_START = re.compile(
    r"(python -I -S -u /opt/chipzen/log_cap\.py -- )?(/\S*bin/)?python[\d.]* (-[uBOsq]+ )*"
    r"(-c [\"']?(from (\w+) import main; *|import (\w+); *\6\.)main\(\)[\"']?"
    r"|-m \w+|[\w./-]+\.py)( [^;&|]*)?"
)
_OTHER_FOLDERS = re.compile(
    r"\bsys\.(path|meta_path|modules)|from sys import|\bpath\.(insert|append|extend)\("
    r"|addsitedir|__path__|chdir"
)


def _start_doubt(bot_dir: Path) -> str:
    """What may happen before the bot starts, "" if the Dockerfile plainly starts Python."""
    if _PLAIN_START.fullmatch(start_command(bot_dir) or ""):
        return ""
    return "validate cannot tell what the start command does before the bot starts"


def _reason(build: _Build, rel: str, place: str) -> str:
    """Why the final image does not have ``rel`` at its ``place``."""
    if rel in build.ignored:
        return "the .dockerignore leaves it out"
    if rel in build.images[-1].files.values():
        return f"the Dockerfile copies it to another place, not to {place}"
    for image in build.images:
        if rel in image.files.values():
            compiled = {o for p, o in image.files.items() if p.endswith(".so")}
            if rel.endswith(".py") and compiled and rel not in compiled:
                return "the Dockerfile copies it and does not compile it (cythonize names others)"
            return "the Dockerfile copies it into a build stage, not into the final image"
    return "the Dockerfile does not copy it"


def _result(name: str, what: str, rel: str, reason: str, stops: str, doubt: str) -> Result:
    if doubt:
        message = (
            f"{what}, and validate could not follow whether {rel} will be in the image where the "
            f"bot looks for it: {reason}. This is not certain: {doubt}. Check that the built image "
            "has it."
        )
        return "warn", name, message
    return "fail", name, f"{what}, but {rel} will not be in the image: {reason}. {stops}"


# ---------------------------------------------------------------------------
# The Dockerfile: which packages it installs
# ---------------------------------------------------------------------------

#: What every image with the SDK can import. ``tomli`` is not one of them:
#: only an image with Python 3.10 gets it.
_SDK_PACKAGE = "chipzen-bot"
_SDK_BRINGS = {_SDK_PACKAGE, "websockets"}

#: pip options that take a value as the next word.
_PIP_VALUE_OPTIONS = frozenset(
    "-c --constraint -i --index-url --extra-index-url "
    "--platform --python-version --implementation --abi --only-binary --no-binary "
    "--timeout --retries --progress-bar --trusted-host --cache-dir --upgrade-strategy".split()
)

#: pip options that install from, or to, a folder.
_PIP_FOLDER_OPTIONS = frozenset("-e --editable -f --find-links -t --target --prefix --root".split())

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
        # A folder, an archive or `name @ url` can bring modules with any name.
        path_like = "/" in requirement or requirement.endswith((".", ".whl", ".gz", ".zip"))
        self.opaque = self.opaque or path_like or match is None
        if match and (not path_like or "@" in requirement):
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


def _installs(bot_dir: Path, image: _Image) -> _Installs:
    installs = _Installs(opaque=not image.base.startswith("python:"))
    seen: set[Path] = set()
    for stage in image.stages:
        for words in _commands(stage):
            names = {w.rsplit("/", 1)[-1] for w in words}
            if names & _OPAQUE_INSTALLERS or any(w.startswith(("python3-", "py3-")) for w in words):
                installs.opaque = True
            if {"uv", "sync"} <= names:
                installs.opaque = True
            if "install" not in words or not names & {"pip", "pip3"}:
                continue
            _read_pip_install(bot_dir, words[words.index("install") + 1 :], installs, seen)
    return installs


def _read_pip_install(
    bot_dir: Path, words: list[str], installs: _Installs, seen: set[Path]
) -> None:
    """Add what ``pip install`` followed by ``words`` installs."""
    arguments = iter(words)
    for word in arguments:
        if word in ("-r", "--requirement"):
            _add_requirements_file(bot_dir, next(arguments, ""), installs, seen)
        elif word.startswith(("--requirement=", "-r")):
            name = word.removeprefix("--requirement=").removeprefix("-r")
            _add_requirements_file(bot_dir, name, installs, seen)
        elif word.split("=")[0] in _PIP_FOLDER_OPTIONS:
            installs.opaque = True
        elif word in _PIP_VALUE_OPTIONS:
            next(arguments, None)
        elif not word.startswith(("-", "2>", ">")):
            installs.add(word)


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
        message = (
            f"{importer} imports {module}. This computer has it ({named}), but the Dockerfile "
            f"does not install it, so the bot would stop with ModuleNotFoundError: No module "
            f"named '{module}'. Add {packages[0]} to {where}"
            + ("." if installs.files else " and install that file in the Dockerfile.")
        )
        if installs.opaque or unknown:
            sure = f" ({', '.join(unknown)} may bring it)" if unknown else ""
            message += f" Ignore this if your image gets it another way{sure}."
        elif optional:
            message += " Ignore this if the bot runs without it."
        doubtful = installs.opaque or unknown or optional
        problems.append(("warn" if doubtful else "fail", "image_packages", message))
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
    build = _build(bot_dir, stages)
    image = build.images[-1]
    modules = image.modules()
    doubt = image.doubt or _start_doubt(bot_dir) or image.other_code(usage.trees)
    if any("PYTHONPATH" in a for stage in stages for _, a in stage.steps) or any(
        _OTHER_FOLDERS.search(ast.unparse(module)) for module in usage.trees.values()
    ):
        doubt = doubt or "the bot may import from other folders too"
    results: list[Result] = []

    folders = {posixpath.dirname(m) for m in modules if posixpath.basename(m) == entry_point.stem}
    folders |= {posixpath.dirname(p) for p, o in image.files.items() if o == entry}
    if not folders:
        reason = _reason(build, entry, entry)
        stops = "Fix the .dockerignore." if entry in build.ignored else "Fix its COPY."
        what = f"The bot starts from {entry}"
        results.append(_result("image_files", what, entry, reason, stops, doubt))

    def arrives(rel: str) -> bool:
        seen = posixpath.relpath(rel, posixpath.dirname(entry) or ".").removesuffix(".py")
        installed = re.compile(r".*/lib/python[\d.]+/(site|dist)-packages/" + re.escape(seen))
        beside = {_clean(posixpath.join(folder, seen)) for folder in folders}
        return bool(beside & modules) or any(map(installed.fullmatch, modules))

    lost = [rel for rel in sorted(usage.files) if not arrives(rel)]
    installs = _installs(bot_dir, image)
    for rel in lost:
        importer, optional = usage.files[rel]
        module = rel.removesuffix(".py").removesuffix("/__init__").replace("/", ".")
        folder = rel.removesuffix("__init__.py")
        siblings = folder != rel and any(
            f.startswith(folder) and f not in lost for f in usage.files
        )
        if siblings and rel in usage.trees and not usage.trees[rel].body:
            continue  # Python imports the folder's other files without it
        why = doubt or _package_named(rel, installs)
        if siblings or optional or (importer.endswith("__init__.py") and importer in lost):
            why = why or "the bot may run without it"
        elif rel not in build.local:
            why = why or "it is behind a link"
        reason = _reason(build, rel, f"{rel} beside {entry}")
        if rel in build.ignored:
            fix = "Take it out of the .dockerignore."
        elif "/" in rel:
            top = rel.split("/")[0]
            fix = f"Copy the folder as a folder, beside {entry}: COPY {top} ./{top}"
        else:
            fix = f"Copy the file next to where the Dockerfile copies {entry}"
            fix += ", and compile it there too if the Dockerfile runs cythonize."
        stops = f"The bot would stop with ModuleNotFoundError: No module named '{module}'. {fix}"
        what = f"{importer} imports {module}"
        results.append(_result("image_files", what, rel, reason, stops, why))
    if not results:
        results.append(
            ("pass", "image_files", "Every local file the bot imports is copied into the image")
        )
    return results + _package_results(usage, installs)


def _package_named(rel: str, installs: _Installs) -> str:
    """Why the import of the bot folder's ``rel`` may find something else in the image, or ""."""
    top = rel.split("/")[0].removesuffix(".py")
    have, unknown = _with_dependencies(installs)
    names = {_normal(name) for name in (top, *_packages_with_module(top))}
    if top in sys.stdlib_module_names or names & have or unknown:
        return f"Python or an installed package may have a module named {top}"
    return ""


#: Files ``validate`` reads itself, or that belong on the builder's computer only.
_NOT_DATA = ("Dockerfile", ".dockerignore", "chipzen.toml", ".env", ".env.*", "requirements*.txt")

#: The bot looks whether the file is there, or goes on without it.
_CAN_DO_WITHOUT = re.compile(
    r"exists\(|is_?file\(|is_?dir\(|access\(|glob|listdir|scandir|iterdir|suppress|chdir"
    r"|\bexcept\b(?! (KeyboardInterrupt|ImportError|ModuleNotFoundError)\b)"
)


def check_image_data(bot_dir: Path, opened: set[str]) -> list[Result]:
    """The ``image_data`` check: files in ``opened`` that the image will lack.

    Only problems are reported: a bot that opens nothing gets no line.
    """
    stages = _stages(bot_dir) if (bot_dir / "Dockerfile").is_file() else []
    root = bot_dir.resolve()
    paths = {Path(name).resolve() for name in opened}
    rels = {
        path.relative_to(root).as_posix()
        for path in paths
        if path.is_relative_to(root)
        and path.is_file()
        and path.suffix not in (".py", ".pyc", ".so", ".pyd")
        and not any(fnmatchcase(path.name, pattern) for pattern in _NOT_DATA)
    }
    if not stages or not rels:
        return []
    build = _build(root, stages)
    image = build.images[-1]
    rels -= set(_installs(root, image).files)
    code = [rel for rel in build.local if rel.endswith(".py") and Path(rel).name != "log_cap.py"]
    doubt = image.doubt or _start_doubt(bot_dir) or image.other_code(code)
    if any(_CAN_DO_WITHOUT.search((root / rel).read_text("utf-8", "replace")) for rel in code):
        doubt = doubt or "the bot may run without it"
    results: list[Result] = []
    for rel in sorted(rels):
        if any(o == rel or f"/{p}".endswith(f"/{rel}") for p, o in image.files.items()):
            continue
        fix = f"Add a line to the Dockerfile's last stage: COPY {rel} /bot/{rel}"
        fix = "Take it out of the .dockerignore." if rel in build.ignored else fix
        stops = f"The bot would get FileNotFoundError. {fix}"
        why = doubt or ("" if rel in build.local else "it is behind a link or in a .venv")
        reason = _reason(build, rel, rel)
        results.append(_result("image_data", f"The bot opens {rel}", rel, reason, stops, why))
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
