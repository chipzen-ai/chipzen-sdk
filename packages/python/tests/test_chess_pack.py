"""``chipzen-sdk chess-pack``: a UCI engine to an upload file, in one command.

No Docker here: ``fake_docker.py`` takes its place, and runs the engine check's
program and the package check as plain processes. CI does one real run
(``scripts/check_chess_pack.py``).
"""

from __future__ import annotations

import ast
import gzip
import json
import re
import socket
import sys
from pathlib import Path

import pytest
from test_validate_engine import engine_source

from chipzen import __main__, chess_pack
from chipzen.chess_pack import PackError, Request
from chipzen.scaffold import TEMPLATES, starter_root

FAKE = [sys.executable, str(Path(__file__).parent / "fake_docker.py")]
FAKE_UCI = str(Path(__file__).parent / "fake_uci_engine.py")


def elf(machine=62, bits=2, kind=2, system=0) -> bytes:
    head = b"\x7fELF" + bytes([bits, 1, 1, system]) + bytes(8)
    return head + kind.to_bytes(2, "little") + machine.to_bytes(2, "little") + bytes(44)


@pytest.fixture
def engine(tmp_path) -> Path:
    path = tmp_path / "my builds" / "My-Engine 1.0"
    path.parent.mkdir()
    path.write_bytes(elf())
    return path


@pytest.fixture
def out(tmp_path) -> Path:
    return tmp_path / "out here"


@pytest.fixture
def docker(monkeypatch, tmp_path):
    """The fake docker, with an engine that answers every request well."""
    with socket.create_server(("127.0.0.1", 0)) as free:
        monkeypatch.setenv("PKGCHECK_PORT", str(free.getsockname()[1]))
    monkeypatch.delenv("CHIPZEN_UCI_ENGINE", raising=False)
    log = tmp_path / "docker.log"
    monkeypatch.setenv("FAKE_DOCKER_LOG", str(log))
    script = tmp_path / "good_engine.py"
    script.write_text(engine_source(), "utf-8")

    class Docker:
        def engine(self, *command):
            monkeypatch.setenv("FAKE_ENGINE", json.dumps(command))

        def set(self, **settings):
            for name, value in settings.items():
                monkeypatch.setenv(name, value)

        def commands(self):
            return [json.loads(line) for line in log.read_text("utf-8").splitlines()]

    fake = Docker()
    fake.engine(sys.executable, str(script))
    return fake


def _folder(engine, out, **settings) -> Path:
    return chess_pack.chess_pack(Request(engine, out=out, build=False, **settings))


def _pack(engine, out, **settings) -> Path:
    return chess_pack.chess_pack(Request(engine, out=out, **settings), docker=FAKE)


def _options(folder: Path) -> dict:
    tree = ast.parse((folder / "bot.py").read_text("utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and node.targets[0].id == "uci_options":
            return ast.literal_eval(node.value)
    raise AssertionError("no uci_options")


def _files(folder: Path) -> set[str]:
    return {p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file()}


# --- The engine file ---------------------------------------------------------


@pytest.mark.parametrize(
    "content, message",
    [
        (b"", "is empty"),
        (b"MZ\x90\x00" + bytes(60), "Windows program"),
        (b"\xcf\xfa\xed\xfe" + bytes(60), "macOS program"),
        (b"\xca\xfe\xba\xbe" + bytes(60), "macOS program"),
        (b"just some text", "not a Linux program"),
        (b"\x7fELF", "not a Linux program"),
        (elf(machine=183), "arm64"),
        (elf(machine=3, bits=1), "another processor"),
        (elf(system=9), "another system"),
        (elf(kind=1), "not a finished program"),
        (b"#!/bin/sh\r\nexit\r\n", "Windows line endings"),
    ],
)
def test_a_file_that_cannot_run_is_refused_first(engine, out, content, message):
    engine.write_bytes(content)
    with pytest.raises(PackError, match=message):
        _folder(engine, out)
    assert not out.exists()


@pytest.mark.parametrize(
    "content", [elf(), elf(kind=3, system=3), b"#!/usr/bin/env python3\nprint()\n"]
)
def test_programs_and_scripts_are_taken(engine, out, content):
    engine.write_bytes(content)
    assert (_folder(engine, out) / "engine" / "engine").read_bytes() == content


def test_a_missing_engine_and_a_folder(tmp_path, out):
    with pytest.raises(PackError, match="no engine file"):
        _folder(tmp_path / "nothing", out)
    with pytest.raises(PackError, match="is a folder"):
        _folder(tmp_path, out)


# --- The folder --------------------------------------------------------------


def test_the_folder_is_the_template_with_the_engine(engine, out):
    folder = _folder(engine, out)
    assert folder == out / "My-Engine-1.0-bot"
    template = set(TEMPLATES["chess-uci"].files)
    assert _files(folder) == template | {"engine/engine", chess_pack.MANIFEST}
    for name in template:  # without --option even bot.py is untouched
        assert (folder / name).read_bytes() == starter_root("chess-uci").joinpath(
            *name.split("/")
        ).read_bytes()


def test_options_and_extra_files(engine, out, tmp_path):
    (tmp_path / "net.nnue").write_bytes(b"net")
    (tmp_path / "books" / "deep").mkdir(parents=True)
    (tmp_path / "books" / "deep" / "a.bin").write_bytes(b"book")
    folder = _folder(
        engine,
        out,
        extras=[tmp_path / "net.nnue", tmp_path / "books"],
        options=["hash=128", "Syzygy Path=/a=b", 'Book=C:\\it\'s "x"', "Empty="],
    )
    assert (folder / "engine" / "net.nnue").read_bytes() == b"net"
    assert (folder / "engine" / "books" / "deep" / "a.bin").read_bytes() == b"book"
    assert _options(folder) == {
        "Threads": 1,
        "hash": "128",
        "Syzygy Path": "/a=b",
        "Book": 'C:\\it\'s "x"',
        "Empty": "",
    }


def test_clock_times(engine, out):
    folder = _folder(engine, out, clock_times=True, options=["Hash=128"])
    template = starter_root("chess-uci").joinpath("bot.py").read_bytes()
    settings = (b'{"Threads": 1, "Hash": 64}', b"{'Threads': 1, 'Hash': '128'}")
    expected = template.replace(*settings).replace(b"clock_times = False", b"clock_times = True")
    assert (folder / "bot.py").read_bytes() == expected != template.replace(*settings)


def test_clock_times_on_the_command_line(engine, out):
    chess_pack.chess_pack_cli([str(engine), "--no-build", "--clock-times", "--out", str(out)])
    text = (out / "My-Engine-1.0-bot" / "bot.py").read_text("utf-8")
    assert "    clock_times = True\n" in text


@pytest.mark.parametrize(
    "value",
    [
        "C:/Program Files/Git/bot/engine/net.nnue",
        r"D:\git\bot\engine\net.nnue",
        "C:/Git/bot/engine",
    ],
)
def test_a_path_git_bash_changed(engine, out, value):
    with pytest.raises(PackError, match="MSYS_NO_PATHCONV=1"):
        _folder(engine, out, options=[f"EvalFile={value}"])


@pytest.mark.parametrize("option", ["Hash", "=5", "A=b\nquit"])
def test_a_bad_option(engine, out, option):
    with pytest.raises(PackError, match="--option"):
        _folder(engine, out, options=[option])


@pytest.mark.parametrize("name", ["", "../x", "a/b", "a\\b", ".hidden", "dot."])
def test_a_bad_name(engine, out, name):
    with pytest.raises(PackError, match="--name"):
        _folder(engine, out, name=name)


@pytest.mark.parametrize("name", ["Engine", "readme.md"])
def test_an_extra_file_cannot_take_the_place_of_another(engine, out, tmp_path, name):
    (tmp_path / name).write_bytes(b"x")
    with pytest.raises(PackError, match="two files would be"):
        _folder(engine, out, extras=[tmp_path / name])


def test_a_missing_extra_file(engine, out, tmp_path):
    with pytest.raises(PackError, match="no file or folder"):
        _folder(engine, out, extras=[tmp_path / "net.nnue"])


def test_out_is_a_folder(engine, out):
    with pytest.raises(PackError, match="must be a folder"):
        _folder(engine, out / "bot.tar.gz")


def test_the_current_folder_is_the_default_and_does_not_clash_with_the_engine(engine, monkeypatch):
    monkeypatch.chdir(engine.parent)
    with pytest.raises(SystemExit) as stopped:  # a wrong option, to see argparse's exit
        chess_pack.chess_pack_cli([engine.name, "--nope"])
    assert stopped.value.code == 2
    chess_pack.chess_pack_cli([engine.name, "--no-build"])
    assert (engine.parent / "My-Engine-1.0-bot" / "bot.py").is_file()


# --- --force -----------------------------------------------------------------


def test_an_existing_folder_needs_force(engine, out):
    folder = _folder(engine, out)
    (folder / "bot.py").write_text("mine")
    with pytest.raises(PackError, match="--force"):
        _folder(engine, out)
    assert (folder / "bot.py").read_text() == "mine"


def test_force_replaces_only_what_the_command_wrote(engine, out, tmp_path):
    (tmp_path / "nets").mkdir()
    (tmp_path / "nets" / "old.nnue").write_bytes(b"old")
    folder = _folder(engine, out, extras=[tmp_path / "nets"])
    (folder / "bot.py").write_text("mine")
    (folder / "notes.txt").write_text("keep")
    engine.write_bytes(elf(kind=3))
    _folder(engine, out, force=True)
    assert "UciBridgeBot" in (folder / "bot.py").read_text("utf-8")
    assert (folder / "engine" / "engine").read_bytes() == elf(kind=3)
    assert (folder / "notes.txt").read_text() == "keep"
    assert not (folder / "engine" / "nets").exists()  # would be shipped in the image

    (folder / "engine" / "net.nnue").write_text("by hand")
    (tmp_path / "net.nnue").write_text("new")
    with pytest.raises(PackError, match="not a file chess-pack wrote"):
        _folder(engine, out, force=True, extras=[tmp_path / "net.nnue"])
    assert (folder / "engine" / "net.nnue").read_text() == "by hand"


@pytest.mark.parametrize(
    "manifest", [None, "{}", "[]", '{"files": ["../../precious"]}', '{"files": [1]}']
)
def test_force_does_not_touch_a_folder_it_did_not_make(engine, out, tmp_path, manifest):
    folder = out / "My-Engine-1.0-bot"
    folder.mkdir(parents=True)
    (folder / "bot.py").write_text("mine")
    (tmp_path / "precious").write_text("safe")
    if manifest is not None:
        (folder / chess_pack.MANIFEST).write_text(manifest)
    with pytest.raises(PackError, match="was not made by chess-pack"):
        _folder(engine, out, force=True)
    assert (folder / "bot.py").read_text() == "mine"
    assert (tmp_path / "precious").exists()


def test_the_engine_may_not_be_the_copy_in_the_folder(engine, out):
    folder = _folder(engine, out)
    with pytest.raises(PackError, match="is inside"):
        _folder(folder / "engine" / "engine", out, name="My-Engine-1.0", force=True)
    assert (folder / "engine" / "engine").is_file()


def test_a_failed_copy_leaves_no_folder(engine, out, monkeypatch):
    def full(*_):
        raise OSError("No space left on device")

    monkeypatch.setattr(chess_pack.shutil, "copyfile", full)
    with pytest.raises(OSError):
        _folder(engine, out)
    assert not (out / "My-Engine-1.0-bot").exists()


# --- With Docker -------------------------------------------------------------


def test_the_whole_way(engine, out, docker, capfd):
    archive = _pack(engine, out)
    assert archive == out / "My-Engine-1.0.tar.gz"
    assert gzip.decompress(archive.read_bytes()) == b"an image"
    printed = capfd.readouterr().out
    assert "Ready: upload it" in printed and "WARNING" not in printed
    assert "[PASS] chess_engine" in printed and "[PASS] package" in printed

    commands = docker.commands()
    build = next(c for c in commands if c[0] == "build")
    assert build[1:3] == ["--platform", "linux/amd64"]
    assert build[-1] == str((out / "My-Engine-1.0-bot").resolve())
    image = build[build.index("-t") + 1]
    assert image.startswith("my-engine-1-0:pack-")
    probe = next(c for c in commands if "--entrypoint" in c)
    text = " ".join(probe)
    assert "--memory 2g --memory-swap 2g --cpus 1 --entrypoint python" in text
    assert "--network none" in text and "--read-only" in text and "--cap-drop ALL" in text
    assert ["rmi", "-f", image] in commands
    assert _files(out) == {archive.name} | {
        f"My-Engine-1.0-bot/{name}" for name in _files(out / "My-Engine-1.0-bot")
    }


@pytest.mark.parametrize(
    "mode, message", [("stopped", "not running"), ("windows", "Linux containers")]
)
def test_docker_is_checked_before_anything_is_written(engine, out, docker, mode, message):
    docker.set(FAKE_DOCKER=mode)
    with pytest.raises(PackError, match=message):
        _pack(engine, out)
    assert not out.exists()


def test_no_docker(engine, out):
    with pytest.raises(PackError, match="not installed"):
        chess_pack.chess_pack(Request(engine, out=out), docker=["no-such-docker-here"])
    assert not out.exists()


def test_a_failed_build(engine, out, docker):
    docker.set(FAKE_DOCKER="no-build")
    with pytest.raises(PackError, match="docker build failed"):
        _pack(engine, out)
    assert not list(out.glob("*.gz")) and (out / "My-Engine-1.0-bot").is_dir()


BROKEN = "import sys; sys.stderr.write({!r}); sys.exit({})"


@pytest.mark.parametrize(
    "command, message",
    [
        (
            ["-c", BROKEN.format("error while loading shared libraries: libfoo.so.1", 127)],
            "libfoo.so.1.*Link the engine statically",
        ),
        (["-c", BROKEN.format("", 3)], "exited with code 3"),
    ],
)
def test_an_engine_that_does_not_start_in_the_image(engine, out, docker, capfd, command, message):
    docker.engine(sys.executable, *command)
    with pytest.raises(PackError, match="failed its checks"):
        _pack(engine, out)
    printed = " ".join(capfd.readouterr().out.split())
    assert "[FAIL] chess_engine" in printed

    assert re.search(message, printed)
    assert not list(out.glob("*.gz"))


def test_an_engine_whose_loader_is_missing(engine, out, docker, capfd):
    docker.engine("/no/such/loader")
    with pytest.raises(PackError, match="failed its checks"):
        _pack(engine, out)
    assert "does not start in the image" in capfd.readouterr().out


def test_an_engine_with_no_usable_move(engine, out, docker, capfd):
    docker.engine(sys.executable, FAKE_UCI, "illegal", "a1a1")
    with pytest.raises(PackError, match="failed its checks"):
        _pack(engine, out)
    assert "gave no usable move" in capfd.readouterr().out


def test_a_container_that_is_killed(engine, out, docker):
    docker.set(FAKE_ENGINE="killed")
    with pytest.raises(PackError, match="more than the 2g of memory"):
        _pack(engine, out)


def test_a_package_that_fails_the_package_check(engine, out, docker):
    docker.set(FAKE_USER="root")
    with pytest.raises(PackError, match="failed its checks"):
        _pack(engine, out)
    assert not list(out.glob("*.gz"))


def test_a_failed_save_leaves_the_old_file_and_no_half_one(engine, out, docker):
    archive = _pack(engine, out)
    before = archive.read_bytes()
    docker.set(FAKE_SAVE="broken")
    with pytest.raises(PackError, match="docker save failed"):
        _pack(engine, out, force=True)
    assert archive.read_bytes() == before
    assert [p.name for p in out.iterdir() if p.is_file()] == [archive.name]


def test_an_existing_upload_file_needs_force(engine, out, docker):
    out.mkdir()
    archive = out / "My-Engine-1.0.tar.gz"
    archive.write_bytes(b"mine")
    with pytest.raises(PackError, match="--force"):
        _pack(engine, out)
    assert archive.read_bytes() == b"mine" and list(out.iterdir()) == [archive]
    _pack(engine, out, force=True)
    assert gzip.decompress(archive.read_bytes()) == b"an image"


def test_a_package_over_the_limits_warns(engine, out, docker, capfd, monkeypatch):
    docker.set(FAKE_SIZES=f"{1500 * 1024 * 1024} 0 {1024 * 1024}")
    monkeypatch.setattr(chess_pack, "DEFAULT_MAX_UPLOAD_BYTES", 5)
    assert _pack(engine, out).is_file()
    printed = capfd.readouterr().out
    assert "1501 MB unpacked; the platform refuses more than 1500 MB" in printed
    assert "MB compressed; the platform refuses" in printed
    assert "Ready" not in printed


# --- The command line --------------------------------------------------------


def test_the_command(engine, out, monkeypatch, capsys):
    argv = ["chipzen-sdk", "chess-pack", str(engine), "--no-build", "--name", "fish"]
    monkeypatch.setattr(sys, "argv", [*argv, "--out", str(out), "--option", "A=b=c"])
    __main__.main()
    assert _options(out / "fish-bot")["A"] == "b=c"
    printed = capsys.readouterr().out
    assert printed.count("licence") == 1
    assert "the engine was not run" in printed
    with pytest.raises(SystemExit) as stopped:
        __main__.main()
    assert stopped.value.code == 1
    assert capsys.readouterr().err.startswith("Error: ")
