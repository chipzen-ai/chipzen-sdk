"""Hold'em, 2-7 Triple Draw and Pineapple OFC through ``run_external_bot``: frozen frames.

One bot plays a scripted match of each game over real local sockets, and every
frame it sends is compared with the literal text chipzen-bot 0.8.1 sends for
the same script. Adding a game, or the ``{game_type: bot}`` mapping, must not
move a byte here.
"""

from __future__ import annotations

import asyncio

import pytest
from fake_remote_platform import TOKEN, FakeRemotePlatform, ScriptedMatch

from chipzen import Action, Bot
from chipzen.conformance import _draw27_script, _multi_turn_script, _ofc_script, _turn_request
from chipzen.external import run_external_bot


def _poker_script() -> list[dict]:
    """The script the poker frames were frozen from: its three requests are all preflop."""
    return [
        _turn_request(msg["seq"], msg["request_id"]) if msg["type"] == "turn_request" else msg
        for msg in _multi_turn_script()
    ]


SCRIPTS = {"poker": _poker_script, "draw27": _draw27_script, "ofc": _ofc_script}

AUTHENTICATE = '{"type": "authenticate", "match_id": "m1", "token": ""}'
HELLO = (
    '{"type": "hello", "match_id": "m1", "supported_versions": ["1.0"], '
    '"client_name": "frozen", "client_version": "1.2.3"'
)
DECLARED = ', "supported_games": ["poker", "draw27", "ofc"]'


def _answer(request_id: str, rest: str) -> str:
    head = '{"type": "turn_action", "match_id": "m1", "request_id": '
    return f'{head}"{request_id}", {rest}}}'


FROZEN: dict[str, list[str]] = {
    "poker": [
        AUTHENTICATE,
        HELLO + "}",
        *(_answer(f"req_{n}", '"action": "raise", "params": {"amount": 995}') for n in (1, 2, 3)),
    ],
    "draw27": [
        AUTHENTICATE,
        HELLO + DECLARED + "}",
        _answer("req_1", '"action": "draw", "params": {"discard": [1]}'),
        _answer("req_2", '"action": "raise", "params": {"amount": 200}'),
    ],
    "ofc": [
        AUTHENTICATE,
        HELLO + DECLARED + "}",
        _answer(
            "req_1",
            '"action": "place", "params": {"placements": [{"card": "9s", "row": "bottom"}, '
            '{"card": "Js", "row": "bottom"}], "discard": ["Ks"]}',
        ),
    ],
}


class _AnyGameBot(Bot):
    def decide(self, state):
        if "draw" in state.valid_actions:
            return Action.discard([1])
        if "place" in state.valid_actions:
            return self.decide_placement(state)
        if "check" in state.valid_actions:
            return Action.check()
        return Action.all_in() if "raise" in state.valid_actions else Action.call()


@pytest.mark.parametrize("game", sorted(SCRIPTS))
@pytest.mark.parametrize("as_class", [True, False], ids=["class", "instance"])
async def test_frames_are_frozen(game, as_class):
    match = ScriptedMatch("m1", game, SCRIPTS[game]()[1:])
    async with FakeRemotePlatform([match]) as platform:
        results = await asyncio.wait_for(
            run_external_bot(
                _AnyGameBot if as_class else _AnyGameBot(),
                url=platform.lobby_url,
                token=TOKEN,
                client_name="frozen",
                client_version="1.2.3",
                supported_games=None if game == "poker" else ["poker", "draw27", "ofc"],
                max_matches=1,
            ),
            timeout=30,
        )
    assert platform.problems == []
    assert match.connects == 1
    assert [r["match_id"] for r in results] == ["m1"]
    assert results[0]["end"]["type"] == "match_end"
    assert match.sent == FROZEN[game]
