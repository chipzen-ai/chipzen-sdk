"""Tests for the chipzen SDK bot validation."""

import os
import sys
import textwrap

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import pytest

from chipzen import validate
from chipzen.validate import (
    BLOCKED_MODULES,
    validate_bot,
)


@pytest.fixture
def tmp_bot(tmp_path, make_image_ready):
    """Create a minimal valid bot in a temp directory."""
    code = textwrap.dedent("""\
        from chipzen import Bot, GameState, Action

        class MyBot(Bot):
            def decide(self, state: GameState) -> Action:
                if "check" in state.valid_actions:
                    return Action.check()
                return Action.fold()
    """)
    (tmp_path / "main.py").write_text(code)
    return make_image_ready(tmp_path)


@pytest.fixture
def bot_with_requirements(tmp_bot):
    """A valid bot with a requirements.txt."""
    (tmp_bot / "requirements.txt").write_text("numpy>=1.20\n")
    return tmp_bot


class TestValidBot:
    def test_valid_bot_passes_all_checks(self, tmp_bot):
        results = validate_bot(tmp_bot)
        severities = [sev for sev, _, _ in results]
        assert "fail" not in severities
        check_names = [name for _, name, _ in results]
        assert "file_structure" in check_names
        assert "syntax" in check_names
        assert "imports" in check_names
        assert "bot_class" in check_names
        assert "decide_method" in check_names
        assert "smoke_test" in check_names
        assert "timeout" in check_names
        assert "dockerfile" in check_names
        assert "entry_main" in check_names

    def test_valid_bot_with_bot_py(self, tmp_path, make_image_ready):
        code = textwrap.dedent("""\
            from chipzen import Bot, GameState, Action

            class TestBot(Bot):
                def decide(self, state: GameState) -> Action:
                    return Action.call()
        """)
        (tmp_path / "bot.py").write_text(code)
        results = validate_bot(make_image_ready(tmp_path, "bot.py"))
        severities = [sev for sev, _, _ in results]
        assert "fail" not in severities


class TestFileStructure:
    def test_missing_entry_point(self, tmp_path):
        (tmp_path / "something.py").write_text("x = 1")
        results = validate_bot(tmp_path)
        fails = [(name, msg) for sev, name, msg in results if sev == "fail"]
        assert any(name == "file_structure" for name, _ in fails)

    def test_custom_entry_point(self, tmp_path, make_image_ready):
        code = textwrap.dedent("""\
            from chipzen import Bot, GameState, Action

            class CustomBot(Bot):
                def decide(self, state: GameState) -> Action:
                    return Action.fold()
        """)
        (tmp_path / "custom.py").write_text(code)
        make_image_ready(tmp_path, "custom.py")
        results = validate_bot(tmp_path, entry_point="custom.py")
        severities = [sev for sev, _, _ in results]
        assert "fail" not in severities


class TestSyntaxCheck:
    def test_syntax_error_fails(self, tmp_path):
        (tmp_path / "main.py").write_text("def broken(:\n  pass")
        results = validate_bot(tmp_path)
        fails = [(name, msg) for sev, name, msg in results if sev == "fail"]
        assert any(name == "syntax" for name, _ in fails)


class TestImportCheck:
    def test_blocked_import_fails(self, tmp_path):
        code = textwrap.dedent("""\
            import subprocess
            from chipzen import Bot, GameState, Action

            class MyBot(Bot):
                def decide(self, state: GameState) -> Action:
                    return Action.fold()
        """)
        (tmp_path / "main.py").write_text(code)
        results = validate_bot(tmp_path)
        import_results = [(sev, msg) for sev, name, msg in results if name == "imports"]
        assert any(sev == "fail" for sev, _ in import_results)

    def test_warn_import_warns(self, tmp_path):
        code = textwrap.dedent("""\
            import socket
            from chipzen import Bot, GameState, Action

            class MyBot(Bot):
                def decide(self, state: GameState) -> Action:
                    return Action.fold()
        """)
        (tmp_path / "main.py").write_text(code)
        results = validate_bot(tmp_path)
        import_results = [(sev, msg) for sev, name, msg in results if name == "imports"]
        assert any(sev == "warn" for sev, _ in import_results)

    def test_os_is_not_worth_a_warning(self, tmp_bot):
        # Every starter imports os to read CHIPZEN_WS_URL.
        code = (tmp_bot / "main.py").read_text()
        (tmp_bot / "main.py").write_text("import os\n" + code)
        results = validate_bot(tmp_bot)
        assert [sev for sev, name, _ in results if name == "imports"] == ["pass"]

    def test_clean_imports_pass(self, tmp_bot):
        results = validate_bot(tmp_bot)
        import_results = [(sev, msg) for sev, name, msg in results if name == "imports"]
        assert all(sev == "pass" for sev, _ in import_results)


class TestBotClassCheck:
    def test_no_bot_class_fails(self, tmp_path):
        code = textwrap.dedent("""\
            class NotABot:
                def decide(self, state):
                    pass
        """)
        (tmp_path / "main.py").write_text(code)
        results = validate_bot(tmp_path)
        fails = [(name, msg) for sev, name, msg in results if sev == "fail"]
        assert any(name == "bot_class" for name, _ in fails)


class TestDecideMethodCheck:
    def test_missing_decide_fails(self, tmp_path):
        code = textwrap.dedent("""\
            from chipzen import Bot, GameState, Action

            class MyBot(Bot):
                def on_hand_start(self, hand_number, hole_cards):
                    pass
        """)
        (tmp_path / "main.py").write_text(code)
        results = validate_bot(tmp_path)
        fails = [(name, msg) for sev, name, msg in results if sev == "fail"]
        assert any(name == "decide_method" for name, _ in fails)


class TestRequirementsCheck:
    def test_allowed_packages_pass(self, bot_with_requirements):
        results = validate_bot(bot_with_requirements)
        req_results = [(sev, msg) for sev, name, msg in results if name == "requirements"]
        assert all(sev == "pass" for sev, _ in req_results)

    def test_any_package_passes(self, tmp_bot):
        # The platform runs the uploaded image and installs nothing, so no
        # package list applies. This used to fail everything but numpy and scipy.
        (tmp_bot / "requirements.txt").write_text("chess==1.11.2\npandas>=1.0\n")
        results = validate_bot(tmp_bot)
        [(sev, msg)] = [(sev, msg) for sev, name, msg in results if name == "requirements"]
        assert sev == "pass"
        assert "chess==1.11.2, pandas>=1.0" in msg

    def test_comments_and_blanks_ignored(self, tmp_bot):
        (tmp_bot / "requirements.txt").write_text("# a comment\n\nnumpy\n")
        results = validate_bot(tmp_bot)
        req_results = [(sev, msg) for sev, name, msg in results if name == "requirements"]
        assert all(sev == "pass" for sev, _ in req_results)


class TestSmokeTest:
    def test_bot_that_returns_wrong_type_fails(self, tmp_path):
        code = textwrap.dedent("""\
            from chipzen import Bot, GameState, Action

            class BadBot(Bot):
                def decide(self, state: GameState):
                    return "fold"  # wrong type!
        """)
        (tmp_path / "main.py").write_text(code)
        results = validate_bot(tmp_path)
        smoke_results = [(sev, msg) for sev, name, msg in results if name == "smoke_test"]
        assert any(sev == "fail" for sev, _ in smoke_results)

    @pytest.mark.parametrize("street", ["preflop", "flop", "turn", "river"])
    @pytest.mark.parametrize("check_connectivity", [False, True])
    def test_a_crash_on_any_street_fails(
        self, tmp_path, make_image_ready, street, check_connectivity
    ):
        (tmp_path / "main.py").write_text(_street_bot(street, "state.hole_cards[7]"))
        results = validate_bot(make_image_ready(tmp_path), check_connectivity=check_connectivity)
        fails = [(name, msg) for sev, name, msg in results if sev == "fail"]
        assert fails == [
            ("smoke_test", f"decide() raised IndexError: list index out of range ({street})")
        ]

    def test_every_street_is_a_playable_state(self, tmp_path, make_image_ready):
        """The board, the prices and the offered actions fit the street."""
        code = textwrap.dedent("""\
            from chipzen import Action, Bot

            CARDS = {"preflop": 0, "flop": 3, "turn": 4, "river": 5}

            class MyBot(Bot):
                def decide(self, state):
                    assert len(state.board) == CARDS[state.phase]
                    assert len(state.hole_cards) == 2
                    assert ("check" in state.valid_actions) == (state.to_call == 0)
                    in_front = state.your_stack + sum(
                        a["amount"] for a in state.action_history if a["seat"] == 1
                    )  # max_raise counts what you put in on this street
                    assert 0 < state.min_raise <= state.max_raise <= in_front
                    if "check" in state.valid_actions:
                        return Action.check()
                    return Action.call()
        """)
        (tmp_path / "main.py").write_text(code)
        results = validate_bot(make_image_ready(tmp_path), check_connectivity=True)
        assert [r for r in results if r[0] != "pass"] == []
        [message] = [msg for _, name, msg in results if name == "smoke_test"]
        assert message == (
            "decide() returned call (preflop), check (flop), call (turn), check (river), "
            "call (three players)"
        )

    def test_a_crash_with_three_players_fails(self, tmp_path, make_image_ready):
        (tmp_path / "main.py").write_text(
            "from chipzen import Action, Bot\n\nclass MyBot(Bot):\n"
            "    def decide(self, state):\n"
            "        [opponent] = state.opponent_stacks\n        return Action.fold()\n"
        )
        results = validate_bot(make_image_ready(tmp_path))
        [message] = [msg for severity, _, msg in results if severity == "fail"]
        assert message.startswith("decide() raised ValueError")
        assert message.endswith("(three players)")

    def test_all_in_is_an_action(self, tmp_path, make_image_ready):
        (tmp_path / "main.py").write_text(
            "from chipzen import Action, Bot\n\nclass MyBot(Bot):\n"
            "    def decide(self, state):\n        return Action.all_in()\n"
        )
        results = validate_bot(make_image_ready(tmp_path))
        assert [r for r in results if r[0] == "fail"] == []


def _street_bot(street, statement):
    return textwrap.dedent(f"""\
        import time
        from chipzen import Action, Bot

        class MyBot(Bot):
            def decide(self, state):
                if state.phase == "{street}" and len(state.opponent_stacks) == 1:
                    {statement}
                return Action.check() if "check" in state.valid_actions else Action.fold()
    """)


class TestSizeCheck:
    def test_small_directory_passes(self, tmp_bot):
        results = validate_bot(tmp_bot)
        size_results = [(sev, msg) for sev, name, msg in results if name == "size"]
        assert all(sev == "pass" for sev, _ in size_results)

    def test_oversized_directory_fails(self, tmp_bot):
        results = validate_bot(tmp_bot, max_upload_bytes=10)  # 10 bytes
        size_results = [(sev, msg) for sev, name, msg in results if name == "size"]
        assert any(sev == "fail" for sev, _ in size_results)


class TestZipValidation:
    def test_valid_zip(self, tmp_bot, tmp_path):
        import zipfile

        zip_path = tmp_path / "bot.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.write(tmp_bot / "main.py", "main.py")
            zf.write(tmp_bot / "Dockerfile", "Dockerfile")
        results = validate_bot(zip_path)
        severities = [sev for sev, _, _ in results]
        assert "fail" not in severities


class TestTimeoutCheck:
    def test_fast_bot_passes(self, tmp_bot):
        results = validate_bot(tmp_bot, timeout_warn_ms=5000)
        timeout_results = [(sev, msg) for sev, name, msg in results if name == "timeout"]
        assert all(sev == "pass" for sev, _ in timeout_results)

    @pytest.mark.parametrize("street", ["preflop", "flop", "turn"])
    def test_the_limit_is_the_platforms_and_every_street_is_timed(
        self, tmp_path, make_image_ready, monkeypatch, street
    ):
        assert validate.PLATFORM_TIMEOUT_MS == 5000
        (tmp_path / "main.py").write_text(_street_bot(street, "time.sleep(0.3)"))
        make_image_ready(tmp_path)

        def timeout_result():
            return [(sev, msg) for sev, name, msg in validate_bot(tmp_path) if name == "timeout"]

        [(severity, message)] = timeout_result()
        assert severity == "warn"
        assert f"ms ({street}); the platform limit is 5000ms" in message
        monkeypatch.setattr(validate, "PLATFORM_TIMEOUT_MS", 200)
        [(severity, message)] = timeout_result()
        assert severity == "fail" and f"ms ({street})" in message


def test_a_passing_connectivity_run_is_quiet(tmp_bot, caplog):
    """The rejections are the harness's own; a good bot's builder should not see them."""
    results = validate_bot(tmp_bot, check_connectivity=True)
    assert [r for r in results if r[0] != "pass"] == []
    assert caplog.records == []
