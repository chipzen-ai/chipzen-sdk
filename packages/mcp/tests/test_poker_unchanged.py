"""Poker frames and tool replies are byte for byte those of chipzen-mcp 0.3.4.

One addition since: ``pending_challenges`` in the ``get_status`` reply (#281).
"""

from __future__ import annotations

import json
from pathlib import Path

import poker_session

RECORDED = json.loads(
    (Path(__file__).parent / "data" / "poker_session_0_3_4.json").read_text(encoding="utf-8")
)
CAP = '"concurrent_match_cap": 5, '
REPLIES = [r.replace(CAP, CAP + '"pending_challenges": [], ') for r in RECORDED["replies"]]


async def test_the_default_configuration_is_unchanged() -> None:
    session = await poker_session.play()
    assert session["frames"] == RECORDED["frames"]
    assert session["replies"] == REPLIES


async def test_declaring_chess_only_adds_it_to_the_declaration() -> None:
    session = await poker_session.play(supported_games=("poker", "chess"))
    declared = '"supported_games": ["poker", "chess"]'
    assert session["frames"] == {
        match_id: [f.replace('"supported_games": ["poker"]', declared) for f in frames]
        for match_id, frames in RECORDED["frames"].items()
    }
    assert session["replies"] == REPLIES
