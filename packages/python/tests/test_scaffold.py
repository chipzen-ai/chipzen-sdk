"""Tests for ``chipzen-sdk init``: it writes the canonical Python starter (issue #260)."""

import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from pathlib import Path

import pytest

from chipzen import scaffold
from chipzen.scaffold import STARTER_FILES, init_cli, scaffold_bot, starter_root
from chipzen.validate import validate_bot

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib

PACKAGE_DIR = Path(__file__).resolve().parent.parent
STARTER_DIR = PACKAGE_DIR / "starters" / "python"
_CACHE_NAMES = {"__pycache__"}


def _starter_files() -> set[str]:
    return {
        p.name
        for p in STARTER_DIR.iterdir()
        if p.name not in _CACHE_NAMES and not p.name.endswith((".pyc", ".so"))
    }


class TestNoDrift:
    """``init`` writes the starter byte for byte, so the two cannot drift again."""

    def test_starter_folder_holds_exactly_the_scaffolded_files(self):
        assert _starter_files() == set(STARTER_FILES), (
            "packages/python/starters/python and chipzen.scaffold.STARTER_FILES disagree: "
            "add the new file to STARTER_FILES and to the wheel's force-include in "
            "pyproject.toml, or remove it from the starter"
        )

    def test_wheel_force_include_ships_every_starter_file(self):
        pyproject = tomllib.loads((PACKAGE_DIR / "pyproject.toml").read_text("utf-8"))
        mapping = pyproject["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]
        expected = {
            f"starters/{spec.source}/{name}": f"chipzen/{spec.packaged}/{name}"
            for spec in scaffold.TEMPLATES.values()
            for name in spec.files
        }
        assert mapping == expected
        assert scaffold.TEMPLATES["python"].packaged == scaffold.PACKAGED_STARTER
        assert scaffold.TEMPLATES["python"].files == STARTER_FILES

    def test_init_output_is_byte_identical_to_the_starter(self, tmp_path):
        bot_dir = scaffold_bot("drift_bot", parent_dir=tmp_path)
        written = {p.name for p in bot_dir.iterdir()}
        assert written == set(STARTER_FILES)
        for name in STARTER_FILES:
            assert (bot_dir / name).read_bytes() == (STARTER_DIR / name).read_bytes(), name

    def test_no_starter_lets_an_old_upload_into_the_image(self, tmp_path):
        folders = [
            scaffold_bot(template, parent_dir=tmp_path, template=template)
            for template in scaffold.TEMPLATES
        ]
        # And the starters that `init` does not write.
        folders += [p.parent for p in (PACKAGE_DIR / "starters").rglob("Dockerfile")]
        folders.append(PACKAGE_DIR.parents[1] / "starters" / "cpp")
        for folder in folders:
            lines = (folder / ".dockerignore").read_text("utf-8").splitlines()
            for line in [".git/", ".venv/", "*.tar", "*.tar.gz", "*.tgz", "*.zip"]:
                assert line in lines, f"{folder}: {line}"

    def test_source_checkout_reads_the_starter_folder(self):
        # This suite runs against src/ (an editable install has no package
        # data), so init must be reading the real starter folder.
        assert Path(str(starter_root())).resolve() == STARTER_DIR.resolve()


class TestScaffoldedProject:
    def test_has_entry_point_main_and_dockerfile(self, tmp_path):
        bot_dir = scaffold_bot("layout_bot", parent_dir=tmp_path)
        bot_py = (bot_dir / "bot.py").read_text("utf-8")
        assert "class MyBot(Bot)" in bot_py
        assert "\ndef main() -> None:" in bot_py
        dockerfile = (bot_dir / "Dockerfile").read_text("utf-8")
        assert 'ENTRYPOINT ["python", "-c", "from bot import main; main()"]' in dockerfile
        assert not (bot_dir / "main.py").exists(), "the pre-#260 layout is gone"

    def test_init_then_validate_passes(self, tmp_path):
        bot_dir = scaffold_bot("valid_bot", parent_dir=tmp_path)
        results = validate_bot(bot_dir)
        failures = [(name, msg) for sev, name, msg in results if sev == "fail"]
        assert failures == []
        names = {name for _, name, _ in results}
        assert {"dockerfile", "entry_main", "smoke_test"} <= names

    def test_init_then_validate_with_connectivity_passes(self, tmp_path):
        bot_dir = scaffold_bot("wire_bot", parent_dir=tmp_path)
        results = validate_bot(bot_dir, check_connectivity=True)
        failures = [(name, msg) for sev, name, msg in results if sev == "fail"]
        assert failures == []
        assert "connectivity_full_match" in {name for _, name, _ in results}

    def test_readme_has_none_of_the_stale_claims(self, tmp_path):
        readme = (scaffold_bot("readme_bot", parent_dir=tmp_path) / "README.md").read_text()
        lowered = readme.lower()
        assert ".zip" not in lowered and "zip and upload" not in lowered
        assert "built-in opponents" not in lowered
        assert "500ms decision timeout" not in lowered
        assert "docker save" in readme
        assert "5 seconds" in readme

    def test_gitignore_keeps_the_token_out(self, tmp_path):
        gitignore = (scaffold_bot("git_bot", parent_dir=tmp_path) / ".gitignore").read_text()
        assert "chipzen.toml" in gitignore
        assert "__pycache__" in gitignore


class TestScaffoldBehaviour:
    def test_existing_directory_raises(self, tmp_path):
        (tmp_path / "existing").mkdir()
        with pytest.raises(FileExistsError):
            scaffold_bot("existing", parent_dir=tmp_path)

    def test_default_parent_is_cwd(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        bot_dir = scaffold_bot("cwd_bot")
        assert bot_dir.parent == tmp_path

    def test_missing_starter_fails_cleanly_and_writes_nothing(self, tmp_path, monkeypatch):
        monkeypatch.setattr(scaffold, "PACKAGED_STARTER", "_no_such_starter")
        monkeypatch.setattr(scaffold, "SOURCE_STARTER", tmp_path / "no-starter")
        with pytest.raises(FileNotFoundError, match="Reinstall"):
            scaffold_bot("broken_bot", parent_dir=tmp_path)
        assert not (tmp_path / "broken_bot").exists()

    def test_packaged_starter_is_preferred(self, tmp_path, monkeypatch):
        # A wheel install has chipzen/_starters/python; init must read that one.
        fake_pkg = tmp_path / "pkg"
        packaged = fake_pkg / "_starters" / "python"
        packaged.mkdir(parents=True)
        for name in STARTER_FILES:
            (packaged / name).write_text(f"packaged {name}\n")

        monkeypatch.setattr(scaffold.resources, "files", lambda _package: fake_pkg)
        bot_dir = scaffold_bot("wheel_bot", parent_dir=tmp_path / "out")
        assert (bot_dir / "bot.py").read_text() == "packaged bot.py\n"


class TestBigBadBotsTemplate:
    """``--template bigbadbots`` writes the Rusher starter."""

    FOLDER = PACKAGE_DIR / "starters" / "bigbadbots" / "rusher"

    def test_is_the_starter_byte_for_byte(self, tmp_path):
        spec = scaffold.TEMPLATES["bigbadbots"]
        on_disk = {
            p.relative_to(self.FOLDER).as_posix()
            for p in self.FOLDER.rglob("*")
            if p.is_file() and "__pycache__" not in p.parts
        }
        assert on_disk == set(spec.files)
        bot_dir = scaffold_bot("bbb", parent_dir=tmp_path, template="bigbadbots")
        assert {p.name for p in bot_dir.iterdir()} == set(spec.files)
        for name in spec.files:
            assert (bot_dir / name).read_bytes() == (self.FOLDER / name).read_bytes(), name

    def test_init_then_validate_passes_without_a_warning(self, tmp_path):
        bot_dir = scaffold_bot("bbb", parent_dir=tmp_path, template="bigbadbots")
        results = validate_bot(bot_dir)
        assert [r for r in results if r[0] != "pass"] == []
        assert {"bigbadbots_act", "bigbadbots_dockerfile"} <= {name for _, name, _ in results}

    def test_the_image_starts_through_the_log_cap_wrapper(self, tmp_path):
        bot_dir = scaffold_bot("bbb", parent_dir=tmp_path, template="bigbadbots")
        lines = (bot_dir / "Dockerfile").read_text("utf-8").splitlines()
        assert [line for line in lines if line.startswith("ENTRYPOINT")] == [
            'ENTRYPOINT ["python", "-I", "-S", "-u", "/opt/chipzen/log_cap.py", "--"]'
        ]
        assert "COPY log_cap.py /opt/chipzen/log_cap.py" in lines
        reference = PACKAGE_DIR.parent / "common" / "log_cap.py"
        assert (bot_dir / "log_cap.py").read_bytes() == reference.read_bytes()

    def test_the_readme_has_no_link_out_of_the_folder(self, tmp_path):
        bot_dir = scaffold_bot("bbb", parent_dir=tmp_path, template="bigbadbots")
        assert "](../" not in (bot_dir / "README.md").read_text("utf-8")

    def test_the_token_stays_out_of_git(self, tmp_path):
        bot_dir = scaffold_bot("bbb", parent_dir=tmp_path, template="bigbadbots")
        assert "chipzen.toml" in (bot_dir / ".gitignore").read_text("utf-8")

    def test_the_closing_text_is_true_for_the_game(self, tmp_path, capsys):
        init_cli(["bbb", "--dir", str(tmp_path), "--template", "bigbadbots"])
        out = capsys.readouterr().out
        assert "act()" in out and "decide()" not in out
        assert "Remote play is not open for Big Bad Bots yet" in out
        assert "run-external" not in out and "chipzen.toml" not in out
        readme = " ".join((tmp_path / "bbb" / "README.md").read_text("utf-8").split())
        assert "Remote play is not open for Big Bad Bots yet" in readme


def test_the_readmes_minimal_bot_passes_validate_in_the_starter(tmp_path):
    """Pasted over bot.py it starts in the image: it has the main() that calls."""
    readme = (Path(__file__).parents[1] / "README.md").read_text(encoding="utf-8")
    code = readme.split("## Minimal bot")[1].split("```python\n")[1].split("```")[0]
    bot_dir = scaffold_bot("minimal", parent_dir=tmp_path)
    (bot_dir / "bot.py").write_text(code, encoding="utf-8")
    results = validate_bot(bot_dir, check_connectivity=True)
    assert [r for r in results if r[0] != "pass"] == []


class TestInitCli:
    def test_creates_project_and_prints_next_steps(self, tmp_path, capsys):
        init_cli(["cli_bot", "--dir", str(tmp_path)])
        out = capsys.readouterr().out
        assert (tmp_path / "cli_bot" / "Dockerfile").is_file()
        assert "chipzen-sdk validate ." in out
        assert "docker build --platform linux/amd64 -t my-bot:v1 ." in out
        assert "python3 -m venv .venv" in out
        assert "source .venv/bin/activate" in out and ".venv\\Scripts\\activate" in out
        assert out.index("PowerShell") < out.index("docker save my-bot:v1 | gzip")
        # The remote route, with where the token goes.
        assert "chipzen-sdk run-external bot.py" in out
        assert "chipzen.toml" in out and "[external_api]" in out
        assert "CHIPZEN_UCI_ENGINE" not in out

    @pytest.mark.parametrize("guide", ["docs/QUICKSTART.md", "packages/python/QUICKSTART.md"])
    def test_the_quickstarts_have_the_same_commands_in_the_same_order(
        self, tmp_path, capsys, guide
    ):
        def commands(lines):
            return [line.split("  #")[0].strip() for line in lines if not line.startswith("#")]

        text = (Path(__file__).parents[3] / guide).read_text(encoding="utf-8")
        blocks = re.findall(r"^```bash\n(.*?)^```", text, re.M | re.S)
        in_guide = commands("\n".join(blocks).splitlines())
        assert "chipzen-sdk init my-bot --template poker" in in_guide

        init_cli(["my-bot", "--dir", str(tmp_path)])
        steps, upload = capsys.readouterr().out.split("Next steps:")[1].split("Then upload it")
        steps = commands(line.strip() for line in steps.splitlines() if line.strip())
        upload = upload.split("Or run it on this computer")[0].splitlines()[1:]
        upload = commands(line.strip() for line in upload if line.strip())
        assert steps == ["cd my-bot", "chipzen-sdk validate ."]
        assert [line.split()[:2] for line in upload] == [["docker", "build"], ["docker", "save"]]
        # The Python page stops before the build and points to the other one for it.
        expected = steps if guide.startswith("packages") else steps + upload
        assert [line for line in in_guide if line in expected] == expected
        # And no other name for the folder, the image or the archive.
        names = r"(?:init|cd|-t|save) (\S+)|([\w-]+)\.tar\.gz"
        found = {a or b for a, b in re.findall(names, "\n".join(in_guide))}
        assert found <= {"my-bot", "my-bot:v1"}

    @pytest.mark.parametrize(
        "template, game",
        [("chess", "chess"), ("chess-uci", "chess"), ("fogofwar", "Fog of War")],
    )
    def test_a_game_without_remote_play_says_so(self, tmp_path, capsys, template, game):
        init_cli(["my_bot", "--dir", str(tmp_path), "--template", template])
        out = capsys.readouterr().out
        assert f"Remote play is not open for {game} yet" in out
        assert "Upload my-bot.tar.gz through the Chipzen web UI" in out
        assert "run-external" not in out and "chipzen.toml" not in out
        readme = " ".join((tmp_path / "my_bot" / "README.md").read_text("utf-8").split())
        assert f"Remote play is not open for {game} yet" in readme

    @pytest.mark.parametrize("args", [["--template", "poker"], ["--template", "python"]])
    def test_every_name_of_the_poker_template_writes_the_same(self, tmp_path, capsys, args):
        written = []
        for parent, extra in ((tmp_path / "default", []), (tmp_path / "named", args)):
            init_cli(["my_bot", "--dir", str(parent), *extra])
            out, err = capsys.readouterr()
            assert err == ""
            files = {p.name: p.read_bytes() for p in (parent / "my_bot").iterdir()}
            written.append((files, out.replace(str(parent), "")))
        assert set(written[0][0]) == set(STARTER_FILES)
        assert written[0] == written[1]
        library = scaffold_bot("my_bot", parent_dir=tmp_path / "library", template=args[1])
        assert {p.name: p.read_bytes() for p in library.iterdir()} == written[0][0]

    def test_help_and_errors_name_the_template_poker(self, tmp_path, capsys):
        with pytest.raises(SystemExit):
            init_cli(["--help"])
        help_text = capsys.readouterr().out
        with pytest.raises(SystemExit) as exc_info:
            init_cli(["my_bot", "--dir", str(tmp_path), "--template", "go"])
        assert exc_info.value.code == 2
        with pytest.raises(ValueError, match="expected one of: poker, chess") as error:
            scaffold_bot("my_bot", parent_dir=tmp_path, template="go")
        refusal = capsys.readouterr().err
        for text in (help_text, refusal, str(error.value)):
            assert "poker" in text and "bigbadbots" in text
            assert not re.search(r"\bpython\b", text)

    def test_poker_does_not_say_that_remote_play_is_closed(self, tmp_path, capsys):
        init_cli(["my_bot", "--dir", str(tmp_path)])
        assert "not open" not in capsys.readouterr().out
        assert "not open" not in (tmp_path / "my_bot" / "README.md").read_text("utf-8")

    def test_existing_directory_exits_1(self, tmp_path, capsys):
        (tmp_path / "taken").mkdir()
        with pytest.raises(SystemExit) as exc_info:
            init_cli(["taken", "--dir", str(tmp_path)])
        assert exc_info.value.code == 1
        assert "already exists" in capsys.readouterr().err
