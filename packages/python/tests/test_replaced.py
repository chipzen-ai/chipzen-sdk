"""The line the SDK writes when it answers in place of the bot."""

from __future__ import annotations

import logging
import sys

from chipzen.replaced import LINE, MAX_TRACEBACKS, REPLACED, ReplacedAnswers, hide_secrets


def test_the_whole_line_starts_with_the_fixed_text():
    assert LINE.startswith(REPLACED + "%s")


def _lines(capsys) -> list[str]:
    return capsys.readouterr().err.splitlines()


def test_a_bot_that_crashes_for_ever_does_not_fill_the_log(capsys, caplog):
    replaced = ReplacedAnswers()
    with caplog.at_level(logging.ERROR, logger="chipzen"):
        for _ in range(12_345):
            replaced.crashed(ValueError("boom"), "fold")
    lines = _lines(capsys)
    assert len(lines) == 20 + 3  # then the 100th, the 1000th and the 10000th
    assert all(line.startswith(REPLACED) for line in lines)
    assert lines[19].endswith("That is 20 times now; the next line comes at 100.")
    assert lines[20].endswith("That is 100 times now; the next line comes at 1000.")
    assert len(caplog.records) == MAX_TRACEBACKS


def test_the_reason_is_one_short_line(capsys):
    ReplacedAnswers().crashed(ValueError("a\nb\r\n  c" + "x" * 5000), "fold")
    (line,) = _lines(capsys)
    assert "ValueError: a b c" in line
    assert len(line) < 450


def test_the_token_and_the_environment_are_hidden(capsys, monkeypatch):
    monkeypatch.setenv("MY_API_KEY", "sk-0123456789")
    monkeypatch.setenv("MY_PEM", "-----BEGIN KEY-----\nAAAABBBBCCCC\n-----END KEY-----")
    message = "cz_extbot_abcdef sk-0123456789 -----BEGIN KEY-----\nAAAABBBBCCCC"
    ReplacedAnswers("cz_extbot_abcdef", None).crashed(ValueError(message), "fold")
    (line,) = _lines(capsys)
    assert "ValueError: [hidden] [hidden] [hidden] [hidden]. Sent" in line


def test_folders_and_short_values_stay():
    environ = {"HOME": "/home/builder", "MODE": "fast"}
    text = "/home/builder/ranges.json fast"
    assert hide_secrets(text, environ=environ) == text


def test_a_broken_exception_or_stderr_does_not_cost_the_answer(capsys, monkeypatch):
    class BrokenError(Exception):
        def __str__(self):
            raise RuntimeError

    replaced = ReplacedAnswers()
    replaced.crashed(BrokenError(), "fold")
    assert f"{REPLACED}decide() crashed: BrokenError. Sent fold instead." in _lines(capsys)
    monkeypatch.setattr(sys, "stderr", None)
    replaced.report("x", "fold")
