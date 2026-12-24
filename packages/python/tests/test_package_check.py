"""The package check, the last step of ``chipzen-sdk validate``.

No Docker here: ``fake_docker.py`` takes its place, and runs the real message
server and real bots as plain processes.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import shlex
import socket
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from chipzen import package_check as pc
from chipzen import validate
from chipzen.bigbadbots_validate import load_fixtures as bigbadbots_fixtures
from chipzen.chess_validate import load_fixtures as chess_fixtures
from chipzen.conformance import _turn_request
from chipzen.replaced import REPLACED

PACKAGE = Path(__file__).parents[1]
STARTERS = PACKAGE / "starters"
FAKE = [sys.executable, str(Path(__file__).parent / "fake_docker.py")]
RECORDINGS = json.loads((pc.DATA_DIR / "recordings.json").read_text(encoding="utf-8"))
GAMES = RECORDINGS["games"]
#: Every list of messages that one start of the bot gets.
HANDS = [(game, key) for game in GAMES for key in GAMES[game] if key.startswith("steps")]

_spec = importlib.util.spec_from_file_location("package_server", pc.DATA_DIR / "server.py")
server = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(server)


@pytest.fixture
def docker(monkeypatch, tmp_path):
    """The fake docker's settings; ``docker.commands()`` lists what was run."""
    with socket.create_server(("127.0.0.1", 0)) as free:
        monkeypatch.setenv("PKGCHECK_PORT", str(free.getsockname()[1]))
    log = tmp_path / "docker.log"
    monkeypatch.setenv("FAKE_DOCKER_LOG", str(log))

    class Docker:
        def set(self, **settings):
            for name, value in settings.items():
                monkeypatch.setenv(name, str(value))

        def commands(self):
            return [json.loads(line) for line in log.read_text().splitlines()]

    return Docker()


def _check(game="nlhe", **options):
    return pc.package_check(STARTERS / "python", game, docker=FAKE, **options)


# --- Whether it runs ---------------------------------------------------------


@pytest.mark.parametrize("answer", ["", "y", " YES "])
def test_yes_is_the_default(docker, answer):
    questions = []
    outcome = _check(ask=lambda question: questions.append(question) or answer)
    assert outcome.status == "pass", outcome
    assert questions == [pc.QUESTION]


def test_no_skips_it(docker):
    outcome = _check(ask=lambda _: "n")
    assert outcome.status == "skip"
    assert "--package-check" in outcome.message
    assert [command[0] for command in docker.commands()] == ["version"]


def test_no_terminal_skips_it_and_names_the_flag():
    outcome = _check(ask=None)
    assert outcome == pc.Outcome("skip", "nobody here to ask; --package-check runs it")


def test_end_of_input_at_the_question_skips_it(docker):
    def ask(_):
        raise EOFError

    assert _check(ask=ask).status == "skip"


def test_the_flags_do_not_ask(docker):
    def ask(_):
        pytest.fail("asked")

    assert _check(wanted=True, ask=ask).status == "pass"
    assert _check(wanted=True, ask=None).status == "pass"
    assert _check(wanted=False, ask=ask).status == "skip"


def test_no_docker_is_a_skip():
    outcome = pc.package_check(STARTERS, "nlhe", wanted=True, docker=["no-such-docker-command"])
    assert outcome == pc.Outcome("skip", "it needs Docker, which is not installed")


@pytest.mark.parametrize("mode", ["stopped", "windows"])
def test_docker_not_running_is_a_skip(docker, mode):
    docker.set(FAKE_DOCKER=mode)
    outcome = _check(ask=lambda _: pytest.fail("asked"))
    assert outcome.status == "skip"
    assert "Docker is not running" in outcome.message


def test_ci_has_nobody_to_ask(monkeypatch):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
    monkeypatch.delenv("CI", raising=False)
    assert pc.someone_there()
    monkeypatch.setenv("CI", "true")
    assert not pc.someone_there()


# --- What it finds -----------------------------------------------------------


@pytest.mark.parametrize("game", GAMES)
def test_a_good_bot_passes_every_game(docker, game):
    outcome = _check(game, wanted=True)
    assert outcome.status == "pass", outcome
    assert "recorded questions in time" in outcome.message


@pytest.mark.parametrize(
    "starter, game",
    [
        ("python", "nlhe"),
        ("chess/legal-mover", "chess"),
        ("fogofwar/legal-mover", "fogofwar"),
        ("bigbadbots/rusher", "bigbadbots"),
        ("bigbadbots/turtle", "bigbadbots"),
        ("bigbadbots/zoner", "bigbadbots"),
    ],
)
def test_the_starters_pass(docker, starter, game):
    docker.set(FAKE_BOT=STARTERS / starter)
    outcome = _check(game, wanted=True)
    assert outcome.status == "pass", outcome


@pytest.mark.parametrize(
    "settings, reason",
    [
        # Also what a file that was not copied looks like: the bot dies of it.
        ({"FAKE_BOT": "crash"}, "stopped before it was done; it exited with code 1"),
        ({"FAKE_BOT": "crash"}, "FileNotFoundError: ranges.json"),
        ({"FAKE_BOT": "late"}, "too late: the bot was still answering question 1 of 4 (preflop)"),
        ({"FAKE_BOT": "illegal"}, "it answered 'dance'; the message offered fold, call, raise"),
        ({"FAKE_DOCKER": "no-build"}, "docker build failed"),
        ({"FAKE_USER": "root"}, "runs as root"),
        ({"FAKE_USER": "0:0"}, "runs as root"),
    ],
)
def test_a_bad_package_fails_with_the_reason(docker, settings, reason):
    docker.set(**settings)
    outcome = _check(wanted=True)
    assert outcome.status == "fail"
    assert reason in outcome.message


def _bot_with(tmp_path, starter, method, body):
    """A starter whose ``method`` does ``body`` first."""
    source = (STARTERS / starter / "bot.py").read_text(encoding="utf-8")
    start = source.index(f"    def {method}(")
    end = source.index(":\n", source.index(")", start)) + 2
    (tmp_path / "bot.py").write_text(f"{source[:end]}        {body}\n{source[end:]}", "utf-8")
    return tmp_path


@pytest.mark.parametrize(
    "starter, game, method, sent",
    [
        ("python", "nlhe", "decide", "Sent fold instead"),
        ("chess/legal-mover", "chess", "choose_move", "Sent move "),
        ("fogofwar/legal-mover", "fogofwar", "choose_move", "Sent move "),
        ("bigbadbots/rusher", "bigbadbots", "act", "Sent idle instead"),
    ],
)
def test_a_crash_in_every_decision_fails(docker, tmp_path, starter, game, method, sent):
    docker.set(FAKE_BOT=_bot_with(tmp_path, starter, method, "open('ranges.json')"))
    outcome = _check(game, wanted=True)
    assert outcome.status == "fail"
    assert "the SDK had to answer in place of your bot: decide() crashed: FileNotFound" in (
        outcome.message
    )
    assert sent in outcome.message
    assert "The bot's last output:" in outcome.message


def test_an_answer_that_is_not_an_action_fails(docker, tmp_path):
    docker.set(FAKE_BOT=_bot_with(tmp_path, "python", "decide", "return None"))
    outcome = _check(wanted=True)
    assert outcome.status == "fail"
    assert "decide() returned NoneType, not an Action" in outcome.message


def test_a_crash_that_an_older_sdk_logged_fails(docker):
    says = (
        "Bot.decide() raised an exception\nTraceback (most recent call last):\n"
        '  File "bot.py", line 22, in decide\n    hand[9]\n    ~~~~^^^\n'
        "IndexError: list index out of range"
    )
    docker.set(FAKE_SAYS=says)
    outcome = _check(wanted=True)
    assert outcome.status == "fail"
    assert "decide() crashed: IndexError: list index out of range. It sent" in outcome.message


@pytest.mark.parametrize(
    "says",
    [
        "chipzen-sdk: bot decide() threw TypeError: x is not a function",
        "thread 'main' panicked at src/main.rs:12:9:",
        "thread 'tokio-runtime-worker' (7) panicked at src/main.rs:12:9:",
    ],
)
def test_a_crash_that_an_older_sdk_of_another_language_logged_fails(docker, says):
    docker.set(FAKE_SAYS=says)
    outcome = _check(wanted=True)
    assert outcome.status == "fail"
    assert f"the SDK had to answer in place of your bot: {says}" in outcome.message


def test_a_crash_only_with_three_players_fails(docker, tmp_path):
    body = "[opponent] = state.opponent_stacks"
    docker.set(FAKE_BOT=_bot_with(tmp_path, "python", "decide", body))
    outcome = _check(wanted=True)
    assert outcome.status == "fail"
    assert outcome.message.startswith(
        "at a table of three players, the SDK had to answer in place of your bot: "
        "decide() crashed: ValueError: too many values to unpack"
    )


def test_a_crash_only_with_two_players_fails(docker, tmp_path):
    body = "state.opponent_stacks[1]"
    docker.set(FAKE_BOT=_bot_with(tmp_path, "python", "decide", body))
    outcome = _check(wanted=True)
    assert outcome.status == "fail"
    assert outcome.message.startswith("the SDK had to answer in place of your bot")


def test_poker_reports_both_tables(docker):
    message = _check(wanted=True).message
    assert "answered all 4 recorded questions in time" in message
    assert "; at a table of three players, it connected after" in message
    assert "answered the recorded question in time" in message


def test_other_output_does_not_fail(docker):
    docker.set(FAKE_SAYS="Traceback (most recent call last):\nKeyError: 'a thing I handled'")
    assert _check(wanted=True).status == "pass"


@pytest.mark.parametrize("settings", [{"FAKE_DOCKER": "no-server"}, {"FAKE_BOT": "docker-error"}])
def test_a_docker_problem_is_not_the_bots_fault(docker, settings):
    docker.set(**settings)
    assert _check(wanted=True).status == "skip"


def test_the_container_starts_like_on_the_platform(docker):
    _check(wanted=True)
    commands = docker.commands()
    (build,) = [c for c in commands if c[0] == "build"]
    relay, bot, *again = [c for c in commands if c[0] == "run"]
    # Poker starts it a second time, the same way, in containers of its own.
    names = [c[c.index("--name") + 1] for c in (relay, bot, *again)]
    assert len(set(names)) == 4
    assert [[arg.replace("-3-", "-") for arg in c] for c in again] == [relay, bot]
    image = build[build.index("-t") + 1]
    assert image.startswith("pkgcheck-")
    assert bot[-1] == image  # nothing after the image: its own entrypoint
    assert relay[relay.index("--network") + 1] == "none"
    assert bot[bot.index("--network") + 1] == "container:" + relay[relay.index("--name") + 1]
    env = [bot[i + 1] for i, arg in enumerate(bot) if arg == "--env"]
    assert env == [
        "CHIPZEN_WS_URL=ws://127.0.0.1:8765/ws/match/smoke/smoke-hero",
        "CHIPZEN_TOKEN=",
    ]
    assert bot[bot.index("--memory") + 1] == "512m"
    assert bot[bot.index("--cpus") + 1] == "0.25"
    assert "--read-only" in bot
    # Everything it made is removed.
    assert commands[-2][:2] == ["rm", "-f"] and commands[-1] == ["rmi", "-f", image]


# --- The limit: recorded messages only ----------------------------------------


def _imports(path):
    names = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            names.add(node.module)
    return names


def test_it_imports_no_game_logic():
    allowed = {"__future__", "base64", "hashlib", "json", "os", "socket", "time", "typing"}
    assert _imports(pc.DATA_DIR / "server.py") <= allowed
    assert not [name for name in _imports(Path(pc.__file__)) if name.startswith("chipzen")]


def test_it_looks_for_the_line_the_sdk_writes():
    assert pc.REPLACED == REPLACED
    root = PACKAGE.parent
    for name in (
        "javascript/src/replaced.ts",
        "javascript/src/package_check.ts",
        "rust/chipzen-bot/src/replaced.rs",
        "rust/chipzen-sdk/src/package_check.rs",
    ):
        assert f'"{REPLACED}"' in (root / name).read_text(encoding="utf-8"), name


class _Replies:
    """A connection whose bot takes the ``pick``-th offered action each time."""

    def __init__(self, steps, pick):
        self.steps, self.pick, self.sent = steps, pick, []

    def send(self, message):
        self.sent.append(message)

    def receive(self, deadline):
        if not self.sent:
            return {"type": "authenticate"}
        last = self.sent[-1]
        if last["type"] == "hello":
            return {"type": "hello", "supported_games": [last["game_type"]]}
        action = last["valid_actions"][self.pick % len(last["valid_actions"])]
        (step,) = [s for s in self.steps if s.get("send") is last]
        params = {
            name: rule["one_of"][self.pick % len(rule["one_of"])]
            if "one_of" in rule
            else rule.get("max", {})
            for name, rule in step["answer"].get(action, {}).items()
        }
        reply = {"type": "turn_action", "action": action, "params": params}
        return {**reply, "request_id": last["request_id"]}


@pytest.mark.parametrize("game, key", HANDS)
def test_it_sends_the_same_messages_whatever_the_bot_answers(game, key):
    steps = GAMES[game][key]
    recorded = [step["send"] for step in steps if "send" in step]
    for pick in range(3):
        connection = _Replies(steps, pick)
        server.play_back(connection, steps)
        assert connection.sent == recorded


@pytest.mark.parametrize("game, key", HANDS)
def test_a_recording_is_one_hand_with_no_result(game, key):
    kinds = [step["send"]["type"] for step in GAMES[game][key] if "send" in step]
    assert kinds.count("match_start") == 1
    assert kinds.count("round_start") <= 1
    allowed = {"hello", "match_start", "round_start", "phase_change", "turn_request"}
    if key == "steps_three_players":
        allowed.add("turn_result")  # what the player before you did
    assert set(kinds) <= allowed


def _questions(game, key="steps"):
    return [step for step in GAMES[game][key] if "name" in step]


def test_the_folder_checks_ask_the_same_three_player_question():
    [question] = _questions("nlhe", "steps_three_players")
    asked = _turn_request(street=question["name"])
    recorded = question["send"]
    assert len(recorded["state"]["opponent_stacks"]) == 2
    for field in ("seat", "valid_actions", "state"):
        assert asked[field] == recorded[field]


def test_the_step_game_questions_are_the_recorded_requests():
    recorded = [pair["request"] for pair in bigbadbots_fixtures()]
    recorded += [p["request"] for g in ("chess", "fogofwar") for p in chess_fixtures(g)["pairs"]]
    recorded = [{**request, "seq": 0} for request in recorded]
    for game in ("chess", "fogofwar", "bigbadbots"):
        for question in _questions(game):
            assert {**question["send"], "seq": 0} in recorded


def test_the_answer_rules_are_what_each_message_offered():
    for question in _questions("nlhe") + _questions("nlhe", "steps_three_players"):
        state = question["send"]["state"]
        amount = {"min": state["min_raise"], "max": state["max_raise"]}
        assert question["answer"] == {"raise": {"amount": amount}}
    for question in _questions("chess") + _questions("fogofwar"):
        legal = question["send"]["state"]["legal_moves"]
        assert question["answer"] == {"move": {"move": {"one_of": legal}}}
    for question in _questions("bigbadbots"):
        state = question["send"]["state"]
        assert (
            question["answer"]
            == {
                "choose_body": lambda: {
                    "choose_body": {"body": {"one_of": [body["id"] for body in state["offer"]]}}
                },
                "bid": lambda: {"bid": {"amount": {"min": 0, "max": state["me"]["credits"]}}},
                "fit": lambda: {"fit": {"fit": {}}},
                "act": lambda: {},
            }[question["name"].split()[0]]()
        )


# --- Judging one reply ---------------------------------------------------------

_ASKED = {
    "send": {"request_id": "r1", "valid_actions": ["fold", "raise", "move", "fit"]},
    "answer": {
        "raise": {"amount": {"min": 20, "max": 100}},
        "move": {"move": {"one_of": ["e2e4"]}},
        "fit": {"fit": {}},
    },
}


@pytest.mark.parametrize(
    "reply, problem",
    [
        ({"action": "fold"}, None),
        ({"action": "raise", "params": {"amount": 20}}, None),
        ({"action": "move", "params": {"move": "e2e4"}}, None),
        ({"action": "fit", "params": {"fit": {"0": "x"}}}, None),
        ({"action": "raise", "params": {"amount": 19}}, "from 20 to 100"),
        ({"action": "raise", "params": {"amount": 50.5}}, "from 20 to 100"),
        ({"action": "raise", "params": {"amount": True}}, "from 20 to 100"),
        ({"action": "raise"}, "from 20 to 100"),
        ({"action": "move", "params": {"move": "e2e5"}}, "not one the message offered"),
        ({"action": "fit", "params": {"fit": 1}}, "not an object"),
        ({"action": "fold", "params": []}, "params are not an object"),
        ({"action": "check"}, "the message offered fold"),
        ({"action": "fold", "request_id": "r0"}, "request_id"),
        ({"action": "fold", "type": "hello"}, "instead of a turn_action"),
    ],
)
def test_problem_with_a_reply(reply, problem):
    message = {"type": "turn_action", "request_id": "r1", **reply}
    found = server.problem_with(_ASKED, message)
    assert (found is None) if problem is None else (problem in found)


def test_the_connection_takes_pings_and_split_messages():
    ours, theirs = socket.socketpair()
    with ours, theirs:
        mask = b"\x01\x02\x03\x04"

        def frame(first, data):
            masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
            return bytes([first, 0x80 | len(data)]) + mask + masked

        theirs.sendall(frame(0x01, b'{"a"') + frame(0x89, b"hi") + frame(0x80, b": 1}"))
        connection = server.Connection(ours)
        soon = server.time.monotonic() + 5
        assert connection.receive(soon) == {"a": 1}
        assert theirs.recv(100) == b"\x8a\x02hi"
        theirs.sendall(b"\x81\xfe\x10\x01")
        with pytest.raises(server.CheckFailedError, match="4096 bytes"):
            connection.receive(soon)


def test_a_bot_that_does_not_name_the_game_fails():
    steps = GAMES["chess"]["steps"]
    connection = _Replies(steps, 0)
    connection.receive = lambda _: {"type": "hello" if connection.sent else "authenticate"}
    with pytest.raises(server.CheckFailedError, match="does not list 'chess' in supported_games"):
        server.play_back(connection, steps)


# --- The command line ------------------------------------------------------------


def _validate(capsys, *args, folder=STARTERS / "python"):
    try:
        validate.validate_cli([str(folder), "--no-color", *args])
        code = 0
    except SystemExit as stop:
        code = stop.code
    return code, capsys.readouterr().out.rstrip().splitlines()


@pytest.fixture
def outcome_of_check(monkeypatch):
    """Replace the check: it returns the given outcome and notes how it was called."""
    calls = []

    def _set(status, message):
        def check(bot_dir, game, **options):
            calls.append((game, options))
            return pc.Outcome(status, message)

        monkeypatch.setattr(validate, "package_check", check)
        return calls

    return _set


def test_ready_to_upload_only_after_a_passed_package(capsys, outcome_of_check):
    outcome_of_check("pass", "fine")
    code, lines = _validate(capsys, "--package-check")
    assert code == 0
    assert lines[-1].endswith("Your bot is ready to upload.")

    outcome_of_check("skip", "Docker is not running")
    code, lines = _validate(capsys)
    assert code == 0
    assert lines[-1] == (
        "The checks on your folder passed. Not checked: the finished package "
        "(Docker is not running)."
    )

    outcome_of_check("fail", "too late")
    code, lines = _validate(capsys)
    assert code == 1
    assert "  [FAIL] package: too late" in lines
    assert "ready to upload" not in "\n".join(lines)


def test_a_check_asked_for_that_cannot_run_is_a_failure(capsys, monkeypatch, tmp_path):
    monkeypatch.setenv("DOCKER_HOST", "tcp://127.0.0.1:1")  # installed or not, it does not run
    code, lines = _validate(capsys, "--package-check")
    assert code == 1
    assert "the package check you asked for could not run: " in lines[-1]
    assert "Docker" in lines[-1]
    assert lines[-1].endswith("The finished package was not checked.")
    # The same when it was only offered: a skip.
    monkeypatch.setattr(validate, "someone_there", lambda: True)
    code, lines = _validate(capsys)
    assert code == 0
    assert "Not checked: the finished package" in lines[-1]


def test_a_zip_has_no_package_to_check(capsys, tmp_path):
    folder = STARTERS / "python"
    with zipfile.ZipFile(tmp_path / "bot.zip", "w") as archive:
        for file in folder.iterdir():
            if file.is_file():
                archive.write(file, file.name)
    code, lines = _validate(capsys, "--package-check", folder=tmp_path / "bot.zip")
    assert code == 1
    assert "could not run: it needs the bot's folder, not a .zip." in lines[-1]
    assert _validate(capsys, folder=tmp_path / "bot.zip")[0] == 0


def test_without_a_terminal_it_does_not_ask(capsys, monkeypatch):
    monkeypatch.setattr(validate, "someone_there", lambda: False)
    monkeypatch.setattr("builtins.input", lambda _: pytest.fail("asked"))
    code, lines = _validate(capsys)
    assert code == 0
    assert "--package-check runs it" in lines[-1]


def test_the_command_line_passes_the_flags_and_the_game(capsys, monkeypatch, outcome_of_check):
    monkeypatch.setattr(validate, "someone_there", lambda: True)
    calls = outcome_of_check("skip", "")
    _validate(capsys)
    _validate(capsys, "--package-check", folder=STARTERS / "chess" / "legal-mover")
    _validate(capsys, "--no-package-check", folder=STARTERS / "bigbadbots" / "rusher")
    assert [(game, options["wanted"]) for game, options in calls] == [
        ("nlhe", None),
        ("chess", True),
        ("bigbadbots", False),
    ]
    assert all(options["ask"] is input for _, options in calls)


def test_a_failed_folder_is_not_built(capsys, tmp_path, outcome_of_check):
    calls = outcome_of_check("pass", "")
    code, lines = _validate(capsys, "--package-check", folder=tmp_path)
    assert code == 1
    assert calls == []
    assert lines[-1].endswith("Not checked: the finished package.")


@pytest.mark.skipif(sys.platform == "win32", reason="needs a pseudo-terminal")
@pytest.mark.parametrize(
    "typed, last_words", [(b"\n", "ready to upload."), (b"n\n", "you chose to skip it")]
)
def test_a_person_at_a_real_terminal(docker, tmp_path, monkeypatch, typed, last_words):
    import pty

    shim = tmp_path / "docker"
    shim.write_text(f'#!/bin/sh\nexec {shlex.join(FAKE)} "$@"\n')
    shim.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("PYTHONPATH", str(PACKAGE / "src"))
    monkeypatch.delenv("CI", raising=False)
    ours, theirs = pty.openpty()
    command = [sys.executable, "-m", "chipzen", "validate", str(STARTERS / "python"), "--no-color"]
    with subprocess.Popen(command, stdin=theirs, stdout=theirs, stderr=theirs) as process:
        os.close(theirs)
        os.write(ours, typed)  # it waits in the terminal until the question is asked
        shown = b""
        try:
            while data := os.read(ours, 4096):
                shown += data
        except OSError:
            pass  # how Linux says that the other side of a terminal was closed
    os.close(ours)
    text = shown.decode()
    assert process.returncode == 0, text
    assert pc.QUESTION in text
    assert last_words in text.rstrip().splitlines()[-1]
