"""Tests for ``chipzen run-external`` CLI wrapper.

Covers the External-API Issue 25 spec
(``management/ophir-track/external-api-issue-breakdown.md`` §25,
chipzen-ai/chipzen-sdk#44):

- argparse surface (--env, --token, --bot-id, --bot-class, --log-level)
- dynamic bot-module loading via importlib.util.spec_from_file_location
- Bot subclass discovery (single auto, multiple needs --bot-class)
- precedence rules (--token > config token; --env > $CHIPZEN_ENV >
  default; config url > env-derived URL)
- error surfaces (missing file, no Bot subclass, multiple subclasses,
  no bot_id when URL not set, missing required arg)
- integration: CLI runs against a stub WS server and the bot's
  ``decide`` is invoked.

Conventions match ``tests/test_config.py`` and ``tests/test_connect.py``:
the helpers ``_install_connect_stub`` / ``_bypass_config_discovery`` /
``_clear_chipzen_env`` are duplicated here so the test file stays
standalone (the SDK doesn't ship a test-helpers fixture module).
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import sys
import threading
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import pytest

from chipzen.bot import ChipzenBot
from chipzen.config import CONFIG_FILENAME, ChipzenConfig, ChipzenConfigError
from chipzen.connect import ENV_VAR_NAME
from chipzen.external import run_external_bot
from chipzen.retry import RetryPolicy
from chipzen.run_external import (
    BOT_ID_ENV_VAR,
    TOKEN_ENV_VAR,
    _build_parser,
    _find_bot_subclasses,
    _load_bot_module,
    _NextSteps,
    _per_match_factory,
    _resolve_connection,
    _select_bot_class,
    run_external_cli,
)
from chipzen.validate import validate_bot

BOT_ID = "1b4e28ba-2fa1-11d2-883f-0016d3cca427"
OTHER_BOT_ID = "9b2d7c10-5e4f-4a3b-8c6d-0123456789ab"
THIRD_BOT_ID = "3f0a4c5e-7d21-4b8a-9e63-ba9876543210"

# ---------------------------------------------------------------------------
# Helpers (copied from test_config + test_connect to keep this file
# standalone — the SDK doesn't ship a shared test-helpers fixture module.)
# ---------------------------------------------------------------------------


def _write_toml(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


def _bypass_config_discovery(monkeypatch, tmp_path) -> None:
    """Redirect cwd + home to empty dirs so default config discovery
    finds nothing."""
    empty_cwd = tmp_path / "empty_cwd"
    empty_cwd.mkdir(exist_ok=True)
    empty_home = tmp_path / "empty_home"
    empty_home.mkdir(exist_ok=True)
    monkeypatch.chdir(empty_cwd)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: empty_home))


def _clear_chipzen_env(monkeypatch) -> None:
    for name in (ENV_VAR_NAME, BOT_ID_ENV_VAR, TOKEN_ENV_VAR):
        monkeypatch.delenv(name, raising=False)


class _CapturingWS:
    """Mock lobby websocket recording everything sent. Returns an ``evict``
    frame on the first ``recv()`` so ``run_external_bot``'s lobby loop returns
    promptly (status ``"evicted"`` -> no reconnect) after the authenticate
    frame is sent."""

    def __init__(self):
        self.sent: list[str] = []

    def __aiter__(self):
        return self

    async def __anext__(self):
        raise StopAsyncIteration

    async def recv(self) -> str:
        return '{"type":"evict"}'

    async def send(self, data: str) -> None:
        self.sent.append(data)


class _CapturingConnect:
    """Stub for ``websockets.connect`` capturing the URL it's called with.

    Accepts the lobby-connect kwargs ``run_external_bot`` passes (``max_size``,
    ``user_agent_header``, and ``subprotocols`` on the gateway leg)."""

    def __init__(self):
        self.urls: list[str] = []
        self.user_agents: list[str | None] = []
        self.ws = _CapturingWS()

    def __call__(self, url, *, max_size=None, user_agent_header=None, subprotocols=None):
        self.urls.append(url)
        self.user_agents.append(user_agent_header)
        return self

    async def __aenter__(self):
        return self.ws

    async def __aexit__(self, *args):
        return False


def _install_connect_stub(monkeypatch) -> _CapturingConnect:
    stub = _CapturingConnect()
    # run_external_bot calls the top-level ``websockets.connect`` (see
    # chipzen.external), so patch that exact attribute — patching the
    # ``websockets.asyncio.client`` submodule's connect would leave the
    # top-level reference untouched and let the test hit a real network.
    import websockets

    monkeypatch.setattr(websockets, "connect", stub)
    return stub


# Body for a minimal bot file used by many tests. Defined once so the
# tests stay shorter.
_SINGLE_BOT_FILE = """\
from chipzen import Bot, GameState, Action


class MyBot(Bot):
    def decide(self, state: GameState) -> Action:
        if "check" in state.valid_actions:
            return Action.check()
        return Action.fold()
"""

_TWO_BOTS_FILE = """\
from chipzen import Bot, GameState, Action


class FirstBot(Bot):
    def decide(self, state: GameState) -> Action:
        return Action.fold()


class SecondBot(Bot):
    def decide(self, state: GameState) -> Action:
        return Action.fold()
"""

_NO_BOT_FILE = """\
# A Python file that does not define any Bot subclass.

def helper() -> int:
    return 42
"""

_BROKEN_BOT_FILE = """\
# Intentionally broken Python.
class MyBot(  # syntax error
"""

_IMPORTS_OTHER_BOT_FILE = """\
# A file that imports a Bot from elsewhere and also defines one locally.
# Discovery must pick only the locally-defined class.
from chipzen import Bot, GameState, Action
from chipzen.examples.random_bot import RandomBot  # noqa: F401


class LocalBot(Bot):
    def decide(self, state: GameState) -> Action:
        return Action.fold()
"""


# ---------------------------------------------------------------------------
# Argparse surface
# ---------------------------------------------------------------------------


class TestArgParser:
    """Tests for ``_build_parser`` — pure argparse surface."""

    def test_bot_file_is_required(self):
        parser = _build_parser()
        with pytest.raises(SystemExit):
            parser.parse_args([])

    def test_bot_file_parses_as_path(self):
        parser = _build_parser()
        parsed = parser.parse_args(["my_bot.py"])
        assert isinstance(parsed.bot_file, Path)
        assert parsed.bot_file == Path("my_bot.py")

    def test_env_defaults_to_none(self):
        """env=None is the 'caller didn't say anything' sentinel so the
        downstream resolver can distinguish from explicit env='prod'."""
        parser = _build_parser()
        parsed = parser.parse_args(["b.py"])
        assert parsed.env is None

    def test_env_accepts_three_canonical_values(self):
        parser = _build_parser()
        for env in ("prod", "staging", "local"):
            parsed = parser.parse_args(["b.py", "--env", env])
            assert parsed.env == env

    def test_env_rejects_unknown_value(self):
        parser = _build_parser()
        with pytest.raises(SystemExit):
            parser.parse_args(["b.py", "--env", "dev"])

    def test_token_defaults_none(self):
        parser = _build_parser()
        parsed = parser.parse_args(["b.py"])
        assert parsed.token is None

    def test_token_arg(self):
        parser = _build_parser()
        parsed = parser.parse_args(["b.py", "--token", "cz_extbot_xyz"])
        assert parsed.token == "cz_extbot_xyz"

    def test_bot_id_arg(self):
        parser = _build_parser()
        parsed = parser.parse_args(["b.py", "--bot-id", "abc123"])
        assert parsed.bot_id == "abc123"

    def test_bot_class_arg(self):
        parser = _build_parser()
        parsed = parser.parse_args(["b.py", "--bot-class", "TightAggressive"])
        assert parsed.bot_class == "TightAggressive"

    def test_log_level_default_info(self):
        parser = _build_parser()
        parsed = parser.parse_args(["b.py"])
        assert parsed.log_level == "INFO"

    def test_log_level_choices_enforced(self):
        parser = _build_parser()
        with pytest.raises(SystemExit):
            parser.parse_args(["b.py", "--log-level", "TRACE"])

    def test_help_lists_examples(self, capsys):
        parser = _build_parser()
        with pytest.raises(SystemExit):
            parser.parse_args(["--help"])
        captured = capsys.readouterr()
        # Examples section is the user-facing payoff of the help text.
        assert "chipzen run-external" in captured.out
        assert "CHIPZEN_ENV" in captured.out


# ---------------------------------------------------------------------------
# Bot module loading
# ---------------------------------------------------------------------------


class TestLoadBotModule:
    """Tests for ``_load_bot_module`` — dynamic file -> module import."""

    def test_loads_single_bot_file(self, tmp_path):
        bot_file = tmp_path / "single_bot.py"
        bot_file.write_text(_SINGLE_BOT_FILE)

        module = _load_bot_module(bot_file)
        assert hasattr(module, "MyBot")
        assert module.MyBot.__name__ == "MyBot"

    def test_missing_file_raises_clear_error(self, tmp_path):
        nope = tmp_path / "does_not_exist.py"
        with pytest.raises(FileNotFoundError, match="does_not_exist.py"):
            _load_bot_module(nope)

    def test_syntax_error_raises_importerror(self, tmp_path):
        bot_file = tmp_path / "broken_bot.py"
        bot_file.write_text(_BROKEN_BOT_FILE)
        with pytest.raises(ImportError, match="Failed to load"):
            _load_bot_module(bot_file)

    def test_broken_module_does_not_leak_into_sys_modules(self, tmp_path):
        """Half-loaded modules must be popped from sys.modules to avoid
        confusing the next import attempt."""
        bot_file = tmp_path / "leak_bot.py"
        bot_file.write_text(_BROKEN_BOT_FILE)
        before = set(sys.modules)
        with pytest.raises(ImportError):
            _load_bot_module(bot_file)
        after = set(sys.modules)
        leaked = [m for m in (after - before) if "leak_bot" in m]
        assert leaked == [], f"Leaked modules: {leaked}"

    def test_loaded_module_is_named_with_synthetic_prefix(self, tmp_path):
        """The synthetic module name avoids collisions with real packages."""
        bot_file = tmp_path / "named_bot.py"
        bot_file.write_text(_SINGLE_BOT_FILE)
        module = _load_bot_module(bot_file)
        assert "named_bot" in module.__name__
        # And it's registered in sys.modules so re-loading the same file
        # doesn't surprise importlib's cache.
        assert module.__name__ in sys.modules

    def test_bot_imports_what_is_beside_it(self, tmp_path, monkeypatch):
        """A helper file, a package in a subfolder and an import inside
        ``decide()`` work when the bot is started from another directory."""
        folder = tmp_path / "my-bot"
        (folder / "rx_engine").mkdir(parents=True)
        (folder / "rx_strategy.py").write_text("AMOUNT = 400\n")
        (folder / "rx_engine" / "__init__.py").write_text("")
        (folder / "rx_engine" / "evaluate.py").write_text("def double(n):\n    return 2 * n\n")
        (folder / "rx_late.py").write_text("EXTRA = 1\n")
        (folder / "helped_bot.py").write_text(
            "from rx_engine.evaluate import double\n"
            "from rx_strategy import AMOUNT\n"
            "\n"
            "from chipzen import Action, Bot\n"
            "\n"
            "\n"
            "class MyBot(Bot):\n"
            "    def decide(self, state):\n"
            "        from rx_late import EXTRA\n"
            "\n"
            "        return Action.raise_to(double(AMOUNT) + EXTRA)\n"
        )
        monkeypatch.setattr(sys, "path", list(sys.path))
        monkeypatch.chdir(tmp_path)

        module = _load_bot_module(Path("my-bot/helped_bot.py"))
        # An absolute path, so a later change of directory does not matter.
        monkeypatch.chdir(folder / "rx_engine")
        assert module.MyBot().decide(None).amount == 801

    def test_installed_module_wins_over_a_file_beside_the_bot(self, tmp_path, monkeypatch):
        """A bot named ``chess.py`` still gets python-chess, and the SDK its own imports."""
        installed, folder = tmp_path / "installed", tmp_path / "my-bot"
        for where in (installed, folder):
            where.mkdir()
        (installed / "rx_shared_name.py").write_text("WHERE = 'installed'\n")
        (folder / "rx_shared_name.py").write_text("import rx_shared_name\n")
        monkeypatch.setattr(sys, "path", [str(installed), *sys.path])

        module = _load_bot_module(folder / "rx_shared_name.py")
        assert module.rx_shared_name.WHERE == "installed"

    def test_validate_reads_its_own_bot_after_others_were_loaded(self, tmp_path, monkeypatch):
        """Both folders stay on the path, and ``validate`` still puts its own first."""
        monkeypatch.setattr(sys, "path", list(sys.path))
        for name in ("One", "Two"):
            (tmp_path / name).mkdir()
            code = _SINGLE_BOT_FILE.replace("MyBot", name)
            (tmp_path / name / "bot.py").write_text(code)
            _load_bot_module(tmp_path / name / "bot.py")

        results = validate_bot((tmp_path / "One").resolve())
        assert ("pass", "smoke_test") in [(severity, check) for severity, check, _ in results]


# ---------------------------------------------------------------------------
# Bot subclass discovery
# ---------------------------------------------------------------------------


class TestFindBotSubclasses:
    """Tests for ``_find_bot_subclasses``."""

    def test_finds_single_subclass(self, tmp_path):
        bot_file = tmp_path / "single.py"
        bot_file.write_text(_SINGLE_BOT_FILE)
        module = _load_bot_module(bot_file)
        found = _find_bot_subclasses(module)
        assert len(found) == 1
        assert found[0].__name__ == "MyBot"

    def test_finds_multiple_subclasses(self, tmp_path):
        bot_file = tmp_path / "multi.py"
        bot_file.write_text(_TWO_BOTS_FILE)
        module = _load_bot_module(bot_file)
        found = _find_bot_subclasses(module)
        names = sorted(c.__name__ for c in found)
        assert names == ["FirstBot", "SecondBot"]

    def test_returns_empty_when_no_subclass(self, tmp_path):
        bot_file = tmp_path / "noclass.py"
        bot_file.write_text(_NO_BOT_FILE)
        module = _load_bot_module(bot_file)
        assert _find_bot_subclasses(module) == []

    def test_excludes_chipzen_bot_base_class_itself(self, tmp_path):
        """The ``from chipzen import Bot`` import surfaces ``Bot`` as a
        module member, but it must NOT be returned as a candidate."""
        bot_file = tmp_path / "single.py"
        bot_file.write_text(_SINGLE_BOT_FILE)
        module = _load_bot_module(bot_file)
        found = _find_bot_subclasses(module)
        # Base class itself is never a candidate.
        assert ChipzenBot not in found

    def test_excludes_bot_subclasses_imported_from_elsewhere(self, tmp_path):
        """If the user's file imports a Bot subclass from another module,
        it must NOT be counted — only locally-defined ones matter.
        Otherwise scaffolds that ``from chipzen.examples.random_bot
        import RandomBot`` would always trigger the ambiguous-pick
        error.
        """
        bot_file = tmp_path / "imports_other.py"
        bot_file.write_text(_IMPORTS_OTHER_BOT_FILE)
        module = _load_bot_module(bot_file)
        found = _find_bot_subclasses(module)
        names = [c.__name__ for c in found]
        assert names == ["LocalBot"]


# ---------------------------------------------------------------------------
# Bot class selection
# ---------------------------------------------------------------------------


class TestSelectBotClass:
    """Tests for ``_select_bot_class`` (the picker)."""

    @staticmethod
    def _make(name: str) -> type[ChipzenBot]:
        return type(name, (ChipzenBot,), {"decide": lambda self, state: None})

    def test_single_candidate_auto_selected(self):
        only = self._make("Only")
        chosen = _select_bot_class([only], bot_class_name=None, bot_file=Path("x.py"))
        assert chosen is only

    def test_no_candidates_raises_clear_error(self):
        with pytest.raises(RuntimeError, match="No chipzen.Bot subclass found"):
            _select_bot_class([], bot_class_name=None, bot_file=Path("x.py"))

    def test_multiple_candidates_requires_bot_class_arg(self):
        a = self._make("Alpha")
        b = self._make("Beta")
        with pytest.raises(RuntimeError, match="Multiple chipzen.Bot subclasses"):
            _select_bot_class([a, b], bot_class_name=None, bot_file=Path("x.py"))

    def test_multiple_candidates_explicit_pick_works(self):
        a = self._make("Alpha")
        b = self._make("Beta")
        chosen = _select_bot_class([a, b], bot_class_name="Beta", bot_file=Path("x.py"))
        assert chosen is b

    def test_explicit_pick_unknown_name_raises(self):
        a = self._make("Alpha")
        with pytest.raises(RuntimeError, match="No Bot subclass named 'Ghost'"):
            _select_bot_class([a], bot_class_name="Ghost", bot_file=Path("x.py"))

    def test_error_messages_list_available_names(self):
        a = self._make("Alpha")
        b = self._make("Beta")
        with pytest.raises(RuntimeError, match="Alpha.*Beta|Beta.*Alpha"):
            _select_bot_class([a, b], bot_class_name=None, bot_file=Path("x.py"))


# ---------------------------------------------------------------------------
# Connection resolution
# ---------------------------------------------------------------------------


class TestResolveConnection:
    """Tests for ``_resolve_connection`` (url/token/policy picker)."""

    def test_config_url_used_when_present(self, monkeypatch):
        _clear_chipzen_env(monkeypatch)
        cfg = ChipzenConfig(
            path=Path("/x"),
            token="cz_extbot_cfg",
            url="wss://override.example/ws/external/bot/x",
        )
        url, token, _policy, returned_cfg = _resolve_connection(
            config=cfg,
            explicit_env=None,
            explicit_token=None,
            explicit_bot_id=None,
        )
        assert url == "wss://override.example/ws/external/bot/x"
        assert token == "cz_extbot_cfg"
        assert returned_cfg is cfg

    def test_explicit_token_overrides_config_token(self, monkeypatch):
        _clear_chipzen_env(monkeypatch)
        cfg = ChipzenConfig(
            path=Path("/x"),
            token="cz_extbot_cfg",
            url="wss://override.example/ws/external/bot/x",
        )
        url, token, _policy, _cfg = _resolve_connection(
            config=cfg,
            explicit_env=None,
            explicit_token="cz_extbot_arg",
            explicit_bot_id=None,
        )
        assert token == "cz_extbot_arg"

    def test_env_derived_url_when_no_config_url(self, monkeypatch):
        """Without config URL, builds wss://chipzen.ai/ws/external/bot/{bot_id}."""
        _clear_chipzen_env(monkeypatch)
        cfg = ChipzenConfig(
            path=Path("/x"),
            token="cz_extbot_cfg",
            bot_id=BOT_ID,
        )
        url, token, _policy, _cfg = _resolve_connection(
            config=cfg,
            explicit_env="staging",
            explicit_token=None,
            explicit_bot_id=None,
        )
        assert url == f"wss://staging.chipzen.ai/ws/external/bot/{BOT_ID}"
        assert token == "cz_extbot_cfg"

    def test_env_derived_default_is_prod(self, monkeypatch):
        _clear_chipzen_env(monkeypatch)
        cfg = ChipzenConfig(path=Path("/x"), bot_id=BOT_ID)
        url, _token, _policy, _cfg = _resolve_connection(
            config=cfg,
            explicit_env=None,
            explicit_token=None,
            explicit_bot_id=None,
        )
        assert url == f"wss://chipzen.ai/ws/external/bot/{BOT_ID}"

    def test_env_var_used_when_no_explicit_env(self, monkeypatch):
        monkeypatch.setenv(ENV_VAR_NAME, "local")
        cfg = ChipzenConfig(path=Path("/x"), bot_id=BOT_ID)
        url, _token, _policy, _cfg = _resolve_connection(
            config=cfg,
            explicit_env=None,
            explicit_token=None,
            explicit_bot_id=None,
        )
        assert url == f"ws://localhost:8001/ws/external/bot/{BOT_ID}"

    def test_explicit_env_overrides_env_var(self, monkeypatch):
        monkeypatch.setenv(ENV_VAR_NAME, "local")
        cfg = ChipzenConfig(path=Path("/x"), bot_id=BOT_ID)
        url, _token, _policy, _cfg = _resolve_connection(
            config=cfg,
            explicit_env="prod",
            explicit_token=None,
            explicit_bot_id=None,
        )
        assert url == f"wss://chipzen.ai/ws/external/bot/{BOT_ID}"

    def test_explicit_bot_id_overrides_config_bot_id(self, monkeypatch):
        _clear_chipzen_env(monkeypatch)
        cfg = ChipzenConfig(path=Path("/x"), bot_id=OTHER_BOT_ID)
        url, _token, _policy, _cfg = _resolve_connection(
            config=cfg,
            explicit_env="prod",
            explicit_token=None,
            explicit_bot_id=BOT_ID,
        )
        assert url == f"wss://chipzen.ai/ws/external/bot/{BOT_ID}"

    def test_no_bot_id_no_url_raises(self, monkeypatch):
        """Without a URL and without a bot_id, there's no way to build a
        lobby URL — surface a clear error."""
        _clear_chipzen_env(monkeypatch)
        cfg = ChipzenConfig(path=Path("/x"), token="cz_extbot_x")
        with pytest.raises(RuntimeError, match="No lobby URL is configured"):
            _resolve_connection(
                config=cfg,
                explicit_env="prod",
                explicit_token=None,
                explicit_bot_id=None,
            )

    def test_no_config_no_bot_id_raises(self, monkeypatch):
        _clear_chipzen_env(monkeypatch)
        with pytest.raises(RuntimeError, match="No lobby URL is configured"):
            _resolve_connection(
                config=None,
                explicit_env="prod",
                explicit_token=None,
                explicit_bot_id=None,
            )

    def test_no_config_with_explicit_bot_id_works(self, monkeypatch):
        _clear_chipzen_env(monkeypatch)
        url, token, _policy, returned_cfg = _resolve_connection(
            config=None,
            explicit_env="prod",
            explicit_token="cz_extbot_arg",
            explicit_bot_id=BOT_ID,
        )
        assert url == f"wss://chipzen.ai/ws/external/bot/{BOT_ID}"
        assert token == "cz_extbot_arg"
        # connect_to_chipzen runs discovery when config is None; since
        # we bypassed config discovery, the returned config is None too.
        assert returned_cfg is None


# ---------------------------------------------------------------------------
# Config schema extension — bot_id field
# ---------------------------------------------------------------------------


class TestConfigBotIdField:
    """Tests for the new ``bot_id`` field on ``ChipzenConfig``."""

    def test_load_parses_bot_id(self, tmp_path):
        from chipzen.config import load_chipzen_config

        cfg_path = _write_toml(
            tmp_path / CONFIG_FILENAME,
            '[external_api]\ntoken = "cz_extbot_x"\nbot_id = "abc123"\n',
        )
        cfg = load_chipzen_config([cfg_path])
        assert cfg is not None
        assert cfg.bot_id == "abc123"

    def test_bot_id_optional(self, tmp_path):
        """bot_id is optional: absence is fine, not an error."""
        from chipzen.config import load_chipzen_config

        cfg_path = _write_toml(
            tmp_path / CONFIG_FILENAME, '[external_api]\ntoken = "cz_extbot_x"\n'
        )
        cfg = load_chipzen_config([cfg_path])
        assert cfg is not None
        assert cfg.bot_id is None

    def test_bot_id_wrong_type_raises(self, tmp_path):
        from chipzen.config import load_chipzen_config

        cfg_path = _write_toml(tmp_path / CONFIG_FILENAME, "[external_api]\nbot_id = 42\n")
        with pytest.raises(ChipzenConfigError, match="bot_id must be a string"):
            load_chipzen_config([cfg_path])


# ---------------------------------------------------------------------------
# CLI integration — end-to-end
# ---------------------------------------------------------------------------


class TestRunExternalCli:
    """Integration tests for ``run_external_cli``: parse args, load bot,
    resolve connection, and call ``run_external_bot`` against the stub WS
    server."""

    def test_missing_file_exits_2(self, tmp_path, monkeypatch):
        _bypass_config_discovery(monkeypatch, tmp_path)
        with pytest.raises(SystemExit) as exc:
            run_external_cli([str(tmp_path / "does_not_exist.py")])
        assert exc.value.code == 2

    def test_no_bot_subclass_exits_2(self, tmp_path, monkeypatch):
        _bypass_config_discovery(monkeypatch, tmp_path)
        bot_file = tmp_path / "empty_bot.py"
        bot_file.write_text(_NO_BOT_FILE)
        with pytest.raises(SystemExit) as exc:
            run_external_cli([str(bot_file), "--bot-id", BOT_ID, "--token", "cz_extbot_x"])
        assert exc.value.code == 2

    def test_multiple_subclasses_without_bot_class_exits_2(self, tmp_path, monkeypatch):
        _bypass_config_discovery(monkeypatch, tmp_path)
        bot_file = tmp_path / "multi.py"
        bot_file.write_text(_TWO_BOTS_FILE)
        with pytest.raises(SystemExit) as exc:
            run_external_cli([str(bot_file), "--bot-id", BOT_ID, "--token", "cz_extbot_x"])
        assert exc.value.code == 2

    def test_no_bot_id_no_url_exits_2(self, tmp_path, monkeypatch):
        """Without any way to build a URL, the CLI must exit non-zero
        with a clear error message — not crash mid-import."""
        _bypass_config_discovery(monkeypatch, tmp_path)
        _clear_chipzen_env(monkeypatch)
        bot_file = tmp_path / "ok_bot.py"
        bot_file.write_text(_SINGLE_BOT_FILE)
        with pytest.raises(SystemExit) as exc:
            run_external_cli([str(bot_file), "--token", "cz_extbot_x"])
        assert exc.value.code == 2

    def test_runs_against_stub_server(self, tmp_path, monkeypatch):
        """End-to-end happy path: CLI loads bot, resolves URL, calls
        ``run_external_bot`` which connects to the stubbed lobby websocket
        and sends an authenticate frame."""
        _bypass_config_discovery(monkeypatch, tmp_path)
        _clear_chipzen_env(monkeypatch)
        stub = _install_connect_stub(monkeypatch)

        bot_file = tmp_path / "stub_bot.py"
        bot_file.write_text(_SINGLE_BOT_FILE)

        run_external_cli(
            [
                str(bot_file),
                "--env",
                "staging",
                "--bot-id",
                BOT_ID,
                "--token",
                "cz_extbot_test",
            ]
        )

        # URL was built from env=staging + bot-id from the CLI.
        assert stub.urls == [f"wss://staging.chipzen.ai/ws/external/bot/{BOT_ID}"]
        # Authenticate frame carries the explicit token.
        assert len(stub.ws.sent) == 1
        auth = json.loads(stub.ws.sent[0])
        assert auth["type"] == "authenticate"
        assert auth["token"] == "cz_extbot_test"

    def test_config_token_used_when_no_arg(self, tmp_path, monkeypatch):
        """Token defaults to the chipzen.toml value when no --token flag."""
        _clear_chipzen_env(monkeypatch)
        stub = _install_connect_stub(monkeypatch)

        # Place chipzen.toml in cwd.
        empty_home = tmp_path / "empty_home"
        empty_home.mkdir()
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: empty_home))
        _write_toml(
            tmp_path / CONFIG_FILENAME,
            f'[external_api]\ntoken = "cz_extbot_from_config"\nbot_id = "{BOT_ID}"\n',
        )

        bot_file = tmp_path / "config_token_bot.py"
        bot_file.write_text(_SINGLE_BOT_FILE)

        run_external_cli([str(bot_file), "--env", "prod"])

        auth = json.loads(stub.ws.sent[0])
        assert auth["token"] == "cz_extbot_from_config"
        # bot_id came from config, env from CLI.
        assert stub.urls == [f"wss://chipzen.ai/ws/external/bot/{BOT_ID}"]

    def test_config_url_overrides_env_derived(self, tmp_path, monkeypatch):
        """[external_api].url short-circuits env-derived URL building."""
        _clear_chipzen_env(monkeypatch)
        stub = _install_connect_stub(monkeypatch)

        empty_home = tmp_path / "empty_home"
        empty_home.mkdir()
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: empty_home))
        _write_toml(
            tmp_path / CONFIG_FILENAME,
            "[external_api]\n"
            'token = "cz_extbot_cfg"\n'
            'url = "wss://verbatim.example/ws/external/bot/v"\n',
        )

        bot_file = tmp_path / "verbatim_bot.py"
        bot_file.write_text(_SINGLE_BOT_FILE)

        run_external_cli([str(bot_file), "--env", "prod"])

        # env=prod was ignored because the config URL wins.
        assert stub.urls == ["wss://verbatim.example/ws/external/bot/v"]

    def test_bot_class_disambiguates_two_bots(self, tmp_path, monkeypatch):
        """--bot-class picks the right Bot subclass when there are two."""
        _bypass_config_discovery(monkeypatch, tmp_path)
        _clear_chipzen_env(monkeypatch)
        stub = _install_connect_stub(monkeypatch)

        bot_file = tmp_path / "two_bots.py"
        bot_file.write_text(_TWO_BOTS_FILE)

        # Should NOT raise: --bot-class resolves the ambiguity.
        run_external_cli(
            [
                str(bot_file),
                "--bot-id",
                BOT_ID,
                "--token",
                "cz_extbot_x",
                "--bot-class",
                "SecondBot",
            ]
        )

        # Connection still went through.
        assert len(stub.urls) == 1

    def test_syntax_error_in_bot_file_exits_2(self, tmp_path, monkeypatch):
        """A bot file with a syntax error surfaces a clean CLI error
        rather than a bare traceback at exec_module time."""
        _bypass_config_discovery(monkeypatch, tmp_path)
        _clear_chipzen_env(monkeypatch)
        bot_file = tmp_path / "broken.py"
        bot_file.write_text(_BROKEN_BOT_FILE)
        with pytest.raises(SystemExit) as exc:
            run_external_cli([str(bot_file), "--bot-id", BOT_ID, "--token", "cz_extbot_x"])
        assert exc.value.code == 2

    def test_bot_init_error_exits_2(self, tmp_path, monkeypatch):
        """An exception in the Bot's ``__init__`` exits cleanly with
        code 2 instead of propagating a bare stack trace."""
        _bypass_config_discovery(monkeypatch, tmp_path)
        _clear_chipzen_env(monkeypatch)
        bot_file = tmp_path / "init_crash.py"
        bot_file.write_text(
            "from chipzen import Bot, GameState, Action\n"
            "\n"
            "class CrashBot(Bot):\n"
            "    def __init__(self):\n"
            "        raise RuntimeError('boom during init')\n"
            "    def decide(self, state: GameState) -> Action:\n"
            "        return Action.fold()\n"
        )
        with pytest.raises(SystemExit) as exc:
            run_external_cli([str(bot_file), "--bot-id", BOT_ID, "--token", "cz_extbot_x"])
        assert exc.value.code == 2

    def test_malformed_config_exits_2(self, tmp_path, monkeypatch):
        """Malformed chipzen.toml -> clean error, exit 2."""
        empty_home = tmp_path / "empty_home"
        empty_home.mkdir()
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: empty_home))
        _write_toml(tmp_path / CONFIG_FILENAME, "= = invalid toml\n")

        bot_file = tmp_path / "ok_bot.py"
        bot_file.write_text(_SINGLE_BOT_FILE)

        with pytest.raises(SystemExit) as exc:
            run_external_cli([str(bot_file), "--token", "x", "--bot-id", BOT_ID])
        assert exc.value.code == 2


# ---------------------------------------------------------------------------
# One bot per match (chipzen-ai/chipzen-sdk#290)
# ---------------------------------------------------------------------------

# A bot that keeps per-match state. Every instance registers itself in the
# module-level ``INSTANCES`` so a test can inspect what the CLI built.
_STATEFUL_BOT_FILE = """\
from chipzen import Bot, GameState, Action

INSTANCES = []


class StatefulBot(Bot):
    def __init__(self):
        INSTANCES.append(self)
        self.match_ids = []
        self.decisions = 0

    def on_match_start(self, match_info):
        self.match_ids.append(match_info.get("match_id"))

    def decide(self, state: GameState) -> Action:
        self.decisions += 1
        return Action.fold()
"""


class _OverlapLobbyWS:
    """Lobby: replays its frames, then blocks until the loop's recv timeout."""

    def __init__(self, frames: list[dict]):
        self._frames = [json.dumps(f) for f in frames]

    async def send(self, data: str) -> None:
        pass

    async def recv(self) -> str:
        if self._frames:
            return self._frames.pop(0)
        await asyncio.Event().wait()
        raise AssertionError("unreachable")


class _OverlapGatewayWS:
    """One match's gateway. It holds back ``match_end`` until every match in
    ``state["expected"]`` has started, so the matches overlap."""

    def __init__(self, match_id: str, state: dict):
        self._match_id = match_id
        self._state = state
        self._rest = [
            {
                "type": "match_start",
                "match_id": match_id,
                "seats": [{"seat": 0, "is_self": True}, {"seat": 1, "is_self": False}],
                "turn_timeout_ms": 5000,
            },
            {
                "type": "turn_request",
                "match_id": match_id,
                "request_id": f"req_{match_id}",
                "valid_actions": ["fold", "call", "raise"],
                "state": {
                    "phase": "preflop",
                    "board": [],
                    "your_hole_cards": ["Ah", "Kd"],
                    "pot": 15,
                    "to_call": 5,
                    "min_raise": 20,
                    "max_raise": 995,
                },
            },
            {"type": "match_end", "match_id": match_id, "reason": "complete"},
        ]

    async def send(self, data: str) -> None:
        pass

    async def recv(self) -> str:
        return json.dumps({"type": "hello", "selected_version": "1.0", "game_type": "nlhe_6max"})

    def __aiter__(self):
        return self

    async def __anext__(self) -> str:
        if not self._rest:
            raise StopAsyncIteration
        frame = self._rest[0]
        if frame["type"] == "match_end":
            await self._state["all_started"].wait()
        self._rest.pop(0)
        if frame["type"] == "match_start":
            started = self._state["started"]
            started.add(self._match_id)
            if started >= self._state["expected"]:
                self._state["all_started"].set()
        return json.dumps(frame)


def _install_overlap_transport(monkeypatch, match_ids: list[str]) -> dict:
    """Patch ``websockets.connect``: the lobby dispatches every id in
    ``match_ids`` back to back, and each gateway plays one short match that
    does not end until all of them have started."""
    import websockets

    import chipzen.external as external

    state: dict = {"started": set(), "expected": set(match_ids), "gateway": []}
    lobby_frames = [{"type": "hello", "endpoint": "lobby"}] + [
        {
            "type": "matched",
            "match_id": mid,
            "participant_id": "p1",
            "gateway_ws_url": f"/ws/external/match/{mid}/p1",
            "rated": False,
        }
        for mid in match_ids
    ]

    class _Conn:
        def __init__(self, ws):
            self._ws = ws

        async def __aenter__(self):
            return self._ws

        async def __aexit__(self, *args):
            return False

    def _connect(url, *, max_size=None, user_agent_header=None, subprotocols=None):
        if "/ws/external/match/" in url:
            # Built inside the running loop, on the first gateway connect.
            state.setdefault("all_started", asyncio.Event())
            match_id = url.split("/ws/external/match/", 1)[1].split("/", 1)[0]
            state["gateway"].append(match_id)
            return _Conn(_OverlapGatewayWS(match_id, state))
        return _Conn(_OverlapLobbyWS(lobby_frames))

    monkeypatch.setattr(websockets, "connect", _connect)
    monkeypatch.setattr(external, "_LOBBY_RECV_TIMEOUT_S", 0.02)
    return state


def _capture_bot_module(monkeypatch) -> dict:
    """Record the module the CLI loads, so a test can read its ``INSTANCES``."""
    import chipzen.run_external as run_external_mod

    captured: dict = {}
    real_load = run_external_mod._load_bot_module

    def _spy(bot_file):
        captured["module"] = real_load(bot_file)
        return captured["module"]

    monkeypatch.setattr(run_external_mod, "_load_bot_module", _spy)
    return captured


class TestOneBotPerMatch:
    """The CLI builds a fresh bot for every match, so overlapping matches do
    not share one instance and its per-match state (chipzen-sdk#290)."""

    def _run(self, tmp_path, monkeypatch, match_ids: list[str]):
        _bypass_config_discovery(monkeypatch, tmp_path)
        _clear_chipzen_env(monkeypatch)
        state = _install_overlap_transport(monkeypatch, match_ids)
        captured = _capture_bot_module(monkeypatch)
        bot_file = tmp_path / "stateful_bot.py"
        bot_file.write_text(_STATEFUL_BOT_FILE)
        run_external_cli(
            [
                str(bot_file),
                "--bot-id",
                BOT_ID,
                "--token",
                "cz_extbot_x",
                "--max-matches",
                str(len(match_ids)),
            ]
        )
        return state, captured["module"].INSTANCES

    def test_two_overlapping_matches_get_two_distinct_bots(self, tmp_path, monkeypatch):
        state, instances = self._run(tmp_path, monkeypatch, ["m1", "m2"])

        # Both matches really ran, and at the same time.
        assert sorted(state["gateway"]) == ["m1", "m2"]
        assert state["started"] == {"m1", "m2"}

        assert len(instances) == 2
        assert instances[0] is not instances[1]
        # Per-match state stays with its own match: each bot saw exactly one
        # match start and one decision.
        assert sorted(bot.match_ids for bot in instances) == [["m1"], ["m2"]]
        assert [bot.decisions for bot in instances] == [1, 1]

    def test_single_match_builds_one_bot(self, tmp_path, monkeypatch):
        _state, instances = self._run(tmp_path, monkeypatch, ["m1"])
        assert len(instances) == 1
        assert instances[0].match_ids == ["m1"]
        assert instances[0].decisions == 1

    def test_factory_hands_out_the_first_instance_then_fresh_ones(self):
        class _B(ChipzenBot):
            def decide(self, state):  # pragma: no cover - never called
                raise AssertionError

        first = _B()
        factory = _per_match_factory(_B, first)
        a, b, c = factory(), factory(), factory()
        assert a is first
        assert isinstance(b, _B) and isinstance(c, _B)
        assert len({id(a), id(b), id(c)}) == 3

    def test_factory_names_the_class_when_a_later_build_fails(self):
        calls = {"n": 0}

        class _Flaky(ChipzenBot):
            def __init__(self):
                calls["n"] += 1
                if calls["n"] > 1:
                    raise ValueError("out of memory")

            def decide(self, state):  # pragma: no cover - never called
                raise AssertionError

        factory = _per_match_factory(_Flaky, _Flaky())
        factory()
        with pytest.raises(RuntimeError, match="Failed to instantiate _Flaky: out of memory"):
            factory()


# ---------------------------------------------------------------------------
# __main__ wiring
# ---------------------------------------------------------------------------


class TestMainCommandRouting:
    """Tests for ``chipzen.__main__.main`` routing ``run-external``."""

    def test_run_external_command_listed_in_help(self, capsys):
        from chipzen.__main__ import main

        original_argv = sys.argv
        try:
            sys.argv = ["chipzen", "--help"]
            with pytest.raises(SystemExit) as exc_info:
                main()
            assert exc_info.value.code == 0
            captured = capsys.readouterr()
            assert "run-external" in captured.out
        finally:
            sys.argv = original_argv

    def test_run_external_command_routes_to_run_external_cli(self, tmp_path, monkeypatch):
        """``chipzen run-external <file>`` actually dispatches to
        ``run_external_cli``."""
        _bypass_config_discovery(monkeypatch, tmp_path)
        _clear_chipzen_env(monkeypatch)
        _install_connect_stub(monkeypatch)

        bot_file = tmp_path / "routed_bot.py"
        bot_file.write_text(_SINGLE_BOT_FILE)

        from chipzen.__main__ import main

        original_argv = sys.argv
        try:
            sys.argv = [
                "chipzen",
                "run-external",
                str(bot_file),
                "--env",
                "prod",
                "--bot-id",
                BOT_ID,
                "--token",
                "cz_extbot_routed",
            ]
            main()  # should not raise
        finally:
            sys.argv = original_argv


_BIGBADBOTS_BOT_FILE = """\
from chipzen import Action, BigBadBotsBot


class MyFighter(BigBadBotsBot):
    def act(self, state):
        return Action.act("block")
"""


class TestBigBadBotsBaseUrl:
    """A Big Bad Bots bot runs through the same ``run-external`` path, so its
    server is chosen the same way: ``--env`` > ``$CHIPZEN_ENV`` > prod, with
    staging for all pre-launch testing (chipzen-sdk#139)."""

    def test_bigbadbots_bot_is_discovered_without_the_base_class(self, tmp_path):
        bot_file = tmp_path / "fighter.py"
        bot_file.write_text(_BIGBADBOTS_BOT_FILE)
        found = _find_bot_subclasses(_load_bot_module(bot_file))
        assert [cls.__name__ for cls in found] == ["MyFighter"]

    @pytest.mark.parametrize(
        ("flag", "env_var", "expected_host"),
        [
            ("staging", None, "staging.chipzen.ai"),
            (None, "staging", "staging.chipzen.ai"),
            (None, None, "chipzen.ai"),
            ("prod", "staging", "chipzen.ai"),
        ],
        ids=["flag", "env-var", "default-prod", "flag-beats-env-var"],
    )
    def test_server_is_chosen_by_flag_then_env_var_then_prod(
        self, tmp_path, monkeypatch, flag, env_var, expected_host
    ):
        _bypass_config_discovery(monkeypatch, tmp_path)
        _clear_chipzen_env(monkeypatch)
        if env_var is not None:
            monkeypatch.setenv("CHIPZEN_ENV", env_var)
        stub = _install_connect_stub(monkeypatch)
        bot_file = tmp_path / "fighter.py"
        bot_file.write_text(_BIGBADBOTS_BOT_FILE)

        args = [str(bot_file), "--bot-id", BOT_ID, "--token", "cz_extbot_bbb"]
        if flag is not None:
            args += ["--env", flag]
        run_external_cli(args)

        assert stub.urls == [f"wss://{expected_host}/ws/external/bot/{BOT_ID}"]


# ---------------------------------------------------------------------------
# $CHIPZEN_BOT_ID and $CHIPZEN_EXTBOT_TOKEN
# ---------------------------------------------------------------------------


class TestEnvironmentVariables:
    @pytest.fixture(autouse=True)
    def _variables(self, monkeypatch):
        _clear_chipzen_env(monkeypatch)
        monkeypatch.setenv(BOT_ID_ENV_VAR, BOT_ID)
        monkeypatch.setenv(TOKEN_ENV_VAR, "cz_extbot_env")

    @staticmethod
    def _resolve(config=None, token=None, bot_id=None):
        url, token, _policy, _config = _resolve_connection(
            config=config, explicit_env="prod", explicit_token=token, explicit_bot_id=bot_id
        )
        return url.rsplit("/", 1)[-1], token

    def test_used_when_nothing_else_is_set(self, monkeypatch, tmp_path):
        _bypass_config_discovery(monkeypatch, tmp_path)
        assert self._resolve() == (BOT_ID, "cz_extbot_env")

    def test_the_file_wins(self):
        config = ChipzenConfig(path=Path("/x"), token="cz_extbot_file", bot_id=OTHER_BOT_ID)
        assert self._resolve(config) == (OTHER_BOT_ID, "cz_extbot_file")

    def test_flags_win(self):
        config = ChipzenConfig(path=Path("/x"), token="cz_extbot_file", bot_id=OTHER_BOT_ID)
        assert self._resolve(config, "cz_extbot_flag", THIRD_BOT_ID) == (
            THIRD_BOT_ID,
            "cz_extbot_flag",
        )

    def test_each_fills_only_what_the_file_lacks(self):
        assert self._resolve(ChipzenConfig(path=Path("/x"), bot_id=OTHER_BOT_ID)) == (
            OTHER_BOT_ID,
            "cz_extbot_env",
        )
        with_url = ChipzenConfig(path=Path("/x"), url="wss://x.example/ws/external/bot/url-bot")
        assert self._resolve(with_url) == ("url-bot", "cz_extbot_env")

    def test_empty_counts_as_not_set(self, monkeypatch, tmp_path):
        _bypass_config_discovery(monkeypatch, tmp_path)
        monkeypatch.setenv(TOKEN_ENV_VAR, "")
        assert self._resolve() == (BOT_ID, None)
        monkeypatch.setenv(BOT_ID_ENV_VAR, "")
        with pytest.raises(RuntimeError, match=BOT_ID_ENV_VAR):
            self._resolve()


# ---------------------------------------------------------------------------
# What the command says next, against a real local lobby
# ---------------------------------------------------------------------------

SECRET = "cz_extbot_never_print_me"


@pytest.fixture
def run_against(monkeypatch, tmp_path, caplog):
    """Run the command against a local lobby; returns its log lines."""
    from websockets.sync.server import serve

    _clear_chipzen_env(monkeypatch)
    _bypass_config_discovery(monkeypatch, tmp_path)
    monkeypatch.setattr(
        "chipzen.run_external.DEFAULT_RETRY_POLICY",
        RetryPolicy(max_reconnect_attempts=2, initial_backoff_ms=1, max_backoff_ms=2),
    )
    bot_file = tmp_path / "bot.py"
    bot_file.write_text(_SINGLE_BOT_FILE)
    caplog.set_level("DEBUG", logger="chipzen")

    def run(lobby, *, process_request=None, exit_code=None) -> list[str]:
        with serve(lobby, "127.0.0.1", 0, process_request=process_request) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            port = server.socket.getsockname()[1]
            _write_toml(
                Path.cwd() / CONFIG_FILENAME,
                f'[external_api]\nurl = "ws://127.0.0.1:{port}/ws/external/bot/b"\n'
                f'token = "{SECRET}"\n',
            )
            before = list(logging.getLogger().handlers)
            if exit_code is None:
                run_external_cli([str(bot_file)])
            else:
                with pytest.raises(SystemExit) as exit_info:
                    run_external_cli([str(bot_file)])
                assert exit_info.value.code == exit_code
            assert logging.getLogger().handlers == before, "the hints outlived the command"
            server.shutdown()
            thread.join(5)
        lines = [r.getMessage() for r in caplog.records]
        assert SECRET not in "\n".join(lines)
        return lines

    return run


def test_after_connecting_it_says_how_to_get_a_first_match_once(run_against):
    sessions = []

    def lobby(ws):
        ws.recv()  # authenticate
        ws.send(json.dumps({"type": "hello", "endpoint": "lobby"}))
        sessions.append(1)
        if len(sessions) == 2:
            ws.send(json.dumps({"type": "evict"}))
            ws.recv()
        # The first session just ends, so the bot connects a second time.

    lines = run_against(lobby)
    connected = [i for i, line in enumerate(lines) if line.startswith("lobby: connected")]
    waiting = [i for i, line in enumerate(lines) if "waiting for a match" in line]
    assert len(connected) == 2 and waiting == [connected[0] + 1]
    assert "Chipzen practice bot" in lines[waiting[0]] and "unrated" in lines[waiting[0]]


def test_the_waiting_line_names_the_site_of_the_lobby():
    hints = _NextSteps("wss://chipzen.ai/ws/external/bot/b")
    assert hints._challenges == "https://chipzen.ai/challenges"
    assert "localhost" not in _NextSteps("ws://localhost:8001/ws/external/bot/b")._challenges


def test_a_refused_token_is_explained_at_the_first_refusal(run_against):
    def lobby(ws):
        ws.recv()
        ws.close(4001, "auth failed")

    lines = run_against(lobby, exit_code=1)
    failed = [i for i, line in enumerate(lines) if line.startswith("lobby: connect failed")]
    hints = [i for i, line in enumerate(lines) if "did not accept this token" in line]
    assert len(failed) == 2 and hints == [failed[0] + 1]


def test_a_token_refused_after_a_session_may_be_our_fault(run_against, monkeypatch):
    monkeypatch.setattr("chipzen.lobby_retry.SLOW_BACKOFF_MS", 1)
    sessions = []

    def lobby(ws):
        ws.recv()
        sessions.append(1)
        if len(sessions) in (2, 3):
            ws.close(4001, "auth failed")
            return
        ws.send(json.dumps({"type": "hello", "endpoint": "lobby"}))
        if len(sessions) == 4:
            ws.send(json.dumps({"type": "evict"}))
            ws.recv()

    lines = run_against(lobby)
    failed = [i for i, line in enumerate(lines) if line.startswith("lobby: not connected")]
    hints = [i for i, line in enumerate(lines) if "no longer accepts this token" in line]
    assert len(failed) == 2 and hints == [failed[0] + 1]
    assert not any("did not accept this token" in line for line in lines)


def test_a_403_says_the_token_is_not_the_problem(run_against):
    def refuse(connection, _request):
        return connection.respond(403, "Forbidden")

    lines = run_against(lambda ws: None, process_request=refuse, exit_code=1)
    failed = [i for i, line in enumerate(lines) if line.startswith("lobby: connect failed")]
    hints = [i for i, line in enumerate(lines) if "a new token will not help" in line]
    assert len(failed) == 2 and hints == [failed[0] + 1]


def test_the_hints_know_the_sdk_lines_by_their_current_text():
    source = inspect.getsource(sys.modules[run_external_bot.__module__])
    for template in (_NextSteps.CONNECTED, _NextSteps.CONNECT_FAILED, _NextSteps.NOT_CONNECTED):
        assert f'"{template}"' in source


def test_a_bot_id_the_lobby_refuses_is_not_tried_again(run_against):
    connects = []

    def lobby(ws):
        connects.append(1)
        ws.close(4001, "Invalid bot_id: use the bot's id, a UUID, not its name")

    lines = run_against(lobby, exit_code=1)
    assert len(connects) == 1
    assert "does not hold a valid bot id" in lines[-1]
    assert not any("token" in line for line in lines)


@pytest.mark.parametrize("from_flag", [True, False], ids=["flag", "file"])
@pytest.mark.parametrize(
    ("bot_id", "message"),
    [("MyBot", "`MyBot` is not a bot id."), (SECRET, "The token was given where")],
)
def test_a_wrong_bot_id_stops_the_command_before_it_connects(
    tmp_path, monkeypatch, caplog, capsys, from_flag, bot_id, message
):
    _bypass_config_discovery(monkeypatch, tmp_path)
    _clear_chipzen_env(monkeypatch)
    stub = _install_connect_stub(monkeypatch)
    bot_file = tmp_path / "bot.py"
    bot_file.write_text(_SINGLE_BOT_FILE)
    args = [str(bot_file), "--token", "cz_extbot_x"]
    if from_flag:
        args += ["--bot-id", bot_id]
    else:
        _write_toml(Path.cwd() / CONFIG_FILENAME, f'[external_api]\nbot_id = "{bot_id}"\n')
    with pytest.raises(SystemExit) as exit_info:
        run_external_cli(args)
    assert exit_info.value.code == 2
    assert stub.urls == []
    assert message in caplog.text
    printed = capsys.readouterr()
    assert SECRET not in caplog.text + printed.out + printed.err
