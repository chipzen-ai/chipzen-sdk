"""``scripts/check_starter_image_plays.py`` fails when something answered for the bot."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

from chipzen.package_check import Outcome

SCRIPTS = Path(__file__).resolve().parents[3] / "scripts"


@pytest.fixture
def check(monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    yield importlib.import_module("check_starter_image_plays")
    sys.modules.pop("check_starter_image_plays", None)


@pytest.mark.parametrize(
    "line",
    [
        "Big Bad Bots request r1: no answer within 230 ms; sending the protocol default idle",
        "chess request r1: decide() returned None; sending e2e4",
        "fogofwar request r1: no answer within 900 ms; sending e2e4",
        "the UCI engine is still starting; playing the fallback move",
        "chipzen-sdk: your bot's answer was replaced: decide() crashed: ValueError: bug",
    ],
)
def test_an_answer_that_is_not_the_bots_is_found(check, line):
    assert check.replaced_answer(f"INFO ready\n2026-01-01 WARNING chipzen: {line}\n")


def test_ordinary_output_is_not(check):
    again = "chess request r1: asked again after a lost connection; sending the same answer"
    assert check.replaced_answer(f"INFO connected\nWARNING chipzen: {again}\n") is None


def test_an_engine_that_missed_requests_fails(check):
    good = Outcome("pass", "in the image: The engine answered every request (/bot/engine/engine)")
    warned = Outcome("pass", "in the image: The engine gave no answer to 3 of 42 requests")
    assert check.every_answer(good) is good
    assert check.every_answer(warned).status == "fail"
