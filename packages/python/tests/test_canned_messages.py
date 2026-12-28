"""The canned messages of ``validate`` have the fields of the protocol documents.

A bot that reads a field where only ``validate`` has it passes and then misplays
in a match. So every canned message is held to the example of its type in
``docs/protocol``: the same keys, no more and no fewer.
"""

import json
import re
from pathlib import Path

import pytest

from chipzen import conformance as cf

DOCS = Path(__file__).resolve().parents[3] / "docs" / "protocol"
#: message type -> the field the game's own document describes
PAYLOADS = {
    "match_start": "game_config",
    "round_start": "state",
    "turn_request": "state",
    "turn_result": "details",
    "phase_change": "state",
    "round_result": "result",
}
SCRIPTS = {
    "POKER": [
        cf._full_match_script,
        cf._multi_turn_script,
        cf._action_rejected_script,
        cf._retry_storm_script,
    ],
    "DRAW27": [cf._draw27_script],
    "OFC": [cf._ofc_script],
}
CANNED = [
    pytest.param(game, message, id=f"{script.__name__}-{message['seq']}-{message['type']}")
    for game, scripts in SCRIPTS.items()
    for script in scripts
    for message in script()
]


def _example(document: str, heading: str) -> dict | None:
    """The first JSON example under the first heading that has ``heading`` in it."""
    text = (DOCS / document).read_text(encoding="utf-8")
    sections = re.split(r"^###? ", text, flags=re.M)
    section = next(s for s in sections if heading in s.split("\n")[0])
    found = re.search(r"^```json\n(.*?)^```$", section, flags=re.M | re.S)
    return json.loads(found[1]) if found else None


@pytest.mark.parametrize(("game", "message"), CANNED)
def test_the_message_has_the_fields_of_the_transport_protocol(game, message):
    example = _example("TRANSPORT-PROTOCOL.md", f" `{message['type']}`")
    assert message.keys() == example.keys()


@pytest.mark.parametrize(
    ("game", "message"), [param for param in CANNED if param.values[1]["type"] in PAYLOADS]
)
def test_the_payload_has_the_fields_of_the_games_protocol(game, message):
    field = PAYLOADS[message["type"]]
    heading = f"(`{message['type']}.{field}`)"
    # Where a game's document has no example of its own, the shape is poker's.
    example = _example(f"{game}-GAME-STATE-PROTOCOL.md", heading) or _example(
        "POKER-GAME-STATE-PROTOCOL.md", heading
    )
    assert message[field].keys() == example.keys()


@pytest.mark.parametrize(("game", "message"), CANNED)
def test_who_acted_is_on_the_message_and_not_in_its_details(game, message):
    if message["type"] == "turn_result":
        assert isinstance(message["seat"], int)
        assert "seat" not in message["details"]


def test_the_result_of_the_match_has_the_fields_of_the_transport_protocol():
    example = _example("TRANSPORT-PROTOCOL.md", " `match_end`")
    for script, own_seat in ((cf._full_match_script, 0), (cf._ofc_script, 1)):
        results = script()[-1]["results"]
        opponent, own = example["results"]
        assert results[own_seat].keys() == own.keys()
        assert results[1 - own_seat].keys() == opponent.keys()
