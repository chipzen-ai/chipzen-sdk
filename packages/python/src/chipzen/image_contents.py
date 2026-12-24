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

Nothing is built: the Dockerfile is read as text. Where it does something this
module cannot follow (a base image that is not ``python``, conda, a URL
requirement, a RUN that may make files), a finding is a warning, not a failure.
"""

from __future__ import annotations

import ast
import contextlib
import importlib.metadata
import importlib.util
import os
import posixpath
import re
import shlex
import sys
from collections.abc import Iterator
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

from chipzen.dockerfile import (
    Result,
    _started_module,
    copy_operands,
    dockerfile_instructions,
    start_command,
)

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
            for command in re.split(r"&&|\|\||;|\||\n", arguments):
                words = [w.strip("\"'[],()") for w in command.split()]
                yield [w for w in words if w]


def _rest_of_path(source: str, rel: str) -> str | None:
    """What a COPY source (a file, a folder or a pattern) leaves of ``rel``.

    Its path in the folder that is copied, "" for the file itself, None if the
    source does not take it in.
    """
    source = posixpath.normpath(source.strip("/") or ".")
    if source == ".":
        return rel
    patterns, parts = source.split("/"), rel.split("/")
    if len(patterns) > len(parts) or not all(
        fnmatchcase(part, pattern) for part, pattern in zip(parts, patterns)
    ):
        return None
    return "/".join(parts[len(patterns) :])


def _places(chain: list[_Stage], rel: str) -> list[str | None]:
    """Where the stages of ``chain`` copy ``rel`` from the bot folder, [] if nowhere.

    None is a place that cannot be told. A path that starts with "?" is in the
    base image's own folder: the Dockerfile sets no WORKDIR before it.
    """
    places: list[str | None] = []
    for keyword, arguments, workdir in _steps(chain):
        if keyword == "RUN" and re.search(r"--mount=\S*type=bind", arguments):
            places.append(None)
        if keyword not in ("COPY", "ADD"):
            continue
        flags, operands = copy_operands(arguments)
        if not operands or any(flag.startswith("--from") for flag in flags):
            continue
        *sources, target = operands
        to = _in_folder(workdir, target)
        parents = any(flag.startswith("--parents") for flag in flags)
        for source in sources:
            rest = "" if "$" in source else _rest_of_path(source, rel)
            if rest is None:
                continue
            if "$" in source or (parents and "/./" in source):
                places.append(None)
                continue
            if parents:
                rest = rel
            places.append(_clean(posixpath.join(to, rest or posixpath.basename(rel))))
            # `COPY bot.py /app` makes the file /app, unless that is a folder by then.
            if not rest and len(sources) == 1 and not target.endswith(("/", ".")):
                places.append(_clean(to))
    return places


def _steps(chain: list[_Stage]) -> Iterator[tuple[str, str, str]]:
    """Each step of the final image's stages, in order, with the WORKDIR it runs in."""
    workdir = "?"
    for stage in reversed(chain):
        for keyword, arguments in stage.steps:
            if keyword == "WORKDIR":
                workdir = _in_folder(workdir, re.sub("[\"']", "", arguments))
            yield keyword, arguments, workdir


def _in_folder(workdir: str, path: str) -> str:
    # `$APP_HOME/x` is nearly always a full path.
    return path if path.startswith("$") else posixpath.join(workdir, path)


def _clean(path: str) -> str:
    return posixpath.normpath(re.sub("/+", "/", path))


def _beside_entry(chain: list[_Stage], rel: str, entry: str) -> bool | None:
    """Whether ``chain`` copies ``rel`` to where the bot looks for it. None: cannot be told."""
    places, entries = _places(chain, rel), _places(chain, entry)
    seen = posixpath.relpath(rel, posixpath.dirname(entry) or ".")
    wanted = [_clean(posixpath.join(posixpath.dirname(e), seen)) for e in entries if e]
    if not entries:  # a build stage hands it over: to the folder of that COPY
        for keyword, arguments, workdir in _steps(chain):
            flags, operands = copy_operands(arguments) if keyword == "COPY" else ([], [])
            if operands and any(flag.startswith("--from") for flag in flags):
                to = _in_folder(workdir, operands[-1])
                wanted += [_clean(posixpath.join(d, seen)) for d in (to, posixpath.dirname(to))]
    # Python finds modules in its own folders too.
    installed = re.compile(r".*/lib/python[\d.]+/(?:(?:site|dist)-packages/)?" + re.escape(seen))
    if any(p in wanted or installed.fullmatch(p) for p in places if p):
        return True
    known = [p for p in (*places, *wanted) if p and "$" not in p and "/lib/python" not in p]
    if not entries or len(known) < len(places) + len(wanted) or len({p[0] for p in known}) > 1:
        return None
    return False


#: Commands that make no file a bot could import or read.
_HARMLESS = frozenset(
    "apt apt-get apk mkdir chmod chown chgrp useradd adduser usermod groupadd addgroup rm rmdir "
    "echo printf true false test [ exit set cd export ls cythonize nuitka nuitka3 venv".split()
)


def _is_harmless(bot_dir: Path, words: list[str]) -> bool:
    """Whether one shell command surely makes none of the bot's files."""
    while words and (words[0] in ("{", "}", "!") or re.match(r"\w+=", words[0])):
        words = words[1:]
    if len(words) > 2 and re.fullmatch(r"(?:.*/)?python[\d.]*", words[0]) and words[1] == "-m":
        words = words[2:]
    elif words[:2] == ["uv", "pip"]:
        words = words[1:]
    if not words:
        return True
    name = posixpath.basename(words[0])
    if re.fullmatch(r"pip[\d.]*", name):
        # Installing a folder can install the bot's own modules.
        installs = _Installs()
        if "install" in words:
            _read_pip_install(bot_dir, words[words.index("install") + 1 :], installs, set())
        return not installs.opaque
    if name == "find":
        runs = [words[i + 1 : i + 2] for i, w in enumerate(words) if re.match("-(exec|ok)", w)]
        return all(run and run[0] in _HARMLESS for run in runs) and "-fprint" not in " ".join(words)
    return name in _HARMLESS


def _run_is_harmless(bot_dir: Path, arguments: str) -> bool:
    """Whether every command of a RUN surely makes none of the bot's files."""
    while arguments.startswith("--"):
        arguments = arguments.partition(" ")[2].lstrip()
    if "`" in arguments:
        return False
    for line in arguments.splitlines():
        lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        lexer.commenters = ""
        words: list[str] = []
        try:
            for token in lexer:
                if not token or token.strip("();<>|&"):
                    words.append(token)
                elif ">" in token:
                    # `pip install a>=1` without quotes writes a file named "=1".
                    if not re.match(r"/dev/|/etc/|=|\d$", next(lexer, "")):
                        return False
                elif "<" in token:
                    next(lexer, None)
                elif _is_harmless(bot_dir, words):
                    words = []
                else:
                    return False
        except ValueError:  # a quote that does not end on this line
            return False
        if not _is_harmless(bot_dir, words):
            return False
    return True


def _may_make(bot_dir: Path, stages: list[_Stage], stage: _Stage, rel: str) -> str | None:
    """The step that may put ``rel`` in the stage in another way than from the bot folder."""
    name = posixpath.basename(rel)
    for keyword, arguments in stage.steps:
        step = " ".join(f"{keyword} {arguments}".split())
        step = f"`{step[:57]}...`" if len(step) > 60 else f"`{step}`"
        if keyword == "RUN" and not _run_is_harmless(bot_dir, arguments):
            return step
        if keyword not in ("COPY", "ADD"):
            continue
        flags, operands = copy_operands(arguments)
        heredocs = [s.lstrip("<-") for s in operands[:-1] if s.startswith("<<")]
        if heredocs and name in (*heredocs, posixpath.basename(operands[-1])):
            return step
        # ADD downloads, and unpacks archives.
        if keyword == "ADD" and re.search(r"://|\bgit@|\.(?:tar|tgz|tbz2?|txz)\b", arguments):
            return step
        # Another image, whose files are not known here.
        origin = next((f.partition("=")[2].lower() for f in flags if f.startswith("--from")), "")
        if (
            origin
            and not origin.isdigit()
            and origin not in [s.name for s in stages]
            and not re.match(r"/(?:usr|s?bin|lib|etc)\b", operands[-1])
            and any(
                _is_folder(s) or fnmatchcase(name, posixpath.basename(s)) for s in operands[:-1]
            )
        ):
            return step
    return None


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


def _missing_from_image(
    bot_dir: Path, stages: list[_Stage], rel: str, entry: str = "", other_folders: bool = False
) -> tuple[str, str] | None:
    """Why ``rel`` will not be in the final image, or None if it will be.

    ``(reason, doubt)``: ``doubt`` is why it may be there all the same, "" if it
    surely is not. With ``entry``, ``rel`` must also land at its place beside that
    file, unless the bot may import from ``other_folders``.
    """
    chain = _final_chain(stages)
    taken, packages = _taken_from_builders(chain)
    doubt = ""
    if not re.fullmatch(r"(?:docker\.io/)?(?:library/)?[a-z][^/]*", chain[-1].base):
        doubt = f"the base image {chain[-1].base} may bring it"
    for stage in stages if taken or packages else chain:
        step = _may_make(bot_dir, stages, stage, rel)
        doubt = f"{step} may put it there" if step else doubt
    if _dockerignored(bot_dir, rel):
        return "the .dockerignore leaves it out", doubt
    misplaced = (
        f"the Dockerfile copies it, but not to {rel} beside {entry} "
        "(COPY of a folder copies what is in it, not the folder)"
    )
    reason = "the Dockerfile does not copy it"

    def wrong_place(found: bool | None) -> tuple[str, str]:
        if found is None:
            unclear = f"its text does not tell whether that is {rel} beside {entry}"
            return "the Dockerfile copies it", doubt or unclear
        other = "the bot may import from other folders too" if other_folders else ""
        return misplaced, doubt or other

    if _places(chain, rel):
        beside = _beside_entry(chain, rel, entry) if entry else True
        if beside:
            return None
        reason, doubt = wrong_place(beside)
    name = rel.rsplit("/", 1)[-1]
    for i, stage in enumerate(stages):
        own_chain = _final_chain(stages[: i + 1])
        if stage in chain or not _places(own_chain, rel):
            continue
        # One folder, or its *.so files, taken over: the files keep their places in it.
        one = len(taken) == 1 and (_is_folder(taken[0]) or taken[0].endswith((".so", ".py")))
        if entry and one and not _places(chain, entry) and _places(own_chain, entry):
            beside = _beside_entry(own_chain, rel, entry)
            if not beside:
                reason, doubt = wrong_place(beside)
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
    return reason, doubt


def _imports_from_other_folders(bot_dir: Path, stages: list[_Stage], usage: _Usage) -> bool:
    """Whether the Dockerfile or the bot's code may change where Python looks for modules."""
    command = start_command(bot_dir)
    if command is None or _started_module(command) is None:
        return True  # a script of the bot's own, which can set PYTHONPATH
    if any("PYTHONPATH" in a or "sys.path" in a for s in stages for _, a in s.steps):
        return True
    changes = re.compile(r"\bsys\.path\b|\bpath\.(?:insert|append|extend)\(|addsitedir|__path__")
    return any(changes.search(ast.unparse(tree)) for tree in usage.trees.values())


def _doubtful(what: str, rel: str, reason: str, doubt: str) -> str:
    return (
        f"{what}, and validate could not follow whether {rel} will be in the image where the bot "
        f"looks for it: {reason}, but {doubt}. Check that the built image has it."
    )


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
        path_like = (
            "/" in requirement
            or requirement.startswith(".")
            or requirement.endswith((".whl", ".gz", ".zip"))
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
        elif word in ("-e", "--editable"):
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

    missing = _missing_from_image(bot_dir, stages, entry)
    if missing:
        reason, doubt = missing
        message = f"{entry} will not be in the image: {reason}. Fix its COPY."
        if doubt:
            message = _doubtful(f"The bot starts from {entry}", entry, reason, doubt)
        results.append(("warn" if doubt else "fail", "image_files", message))
    other_folders = _imports_from_other_folders(bot_dir, stages, usage)
    lost = {
        rel: missing
        for rel in sorted(usage.files)
        if (missing := _missing_from_image(bot_dir, stages, rel, entry, other_folders))
    }
    for rel, (reason, doubt) in lost.items():
        importer, optional = usage.files[rel]
        module = rel.removesuffix(".py").removesuffix("/__init__").replace("/", ".")
        folder = rel.removesuffix("__init__.py")
        if folder != rel and any(f.startswith(folder) and f not in lost for f in usage.files):
            # Python imports the folder's other files without it.
            if rel in usage.trees and not usage.trees[rel].body:
                continue
            doubt = doubt or f"the other files in {folder} work without it if none of them needs it"
        message = (
            f"{importer} imports {module}, but {rel} will not be in the image: {reason}. "
            f"The bot would stop with ModuleNotFoundError: No module named '{module}'. "
            "Copy the file next to where the Dockerfile copies "
            f"{entry}, and compile it there too if the Dockerfile runs cythonize."
        )
        if doubt:
            message = _doubtful(f"{importer} imports {module}", rel, reason, doubt)
        results.append(("warn" if optional or doubt else "fail", "image_files", message))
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
        missing = _missing_from_image(bot_dir, stages, rel)
        if missing:
            reason, doubt = missing
            message = (
                f"The bot opens {rel}, but it will not be in the image: {reason}. The bot "
                f"would get FileNotFoundError. Add a line to the Dockerfile's last stage: "
                f"COPY {rel} /bot/{rel}"
            )
            if doubt:
                message = _doubtful(f"The bot opens {rel}", rel, reason, doubt)
            results.append(("warn" if doubt else "fail", "image_data", message))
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
