"""The Rusher starters answer alike in Python and Rust.

``packages/common/rusher_answers.json`` holds a game config and Rusher's answer
to each request. The requests are the conformance fixtures, named by call and
index, with the ``state`` fields in ``set`` replaced (``me`` is merged). The Rust
test ``rusher_answers_as_the_python_starter_does`` reads the same file.

Changed how Rusher plays? Change it in every language, then write the file again::

    python packages/python/tests/test_rusher_answers.py
"""

import json
from pathlib import Path

from test_bigbadbots_starters import GAME_CONFIG, RULE_SET, _bot

from chipzen.bigbadbots import parse_bigbadbots_turn_request
from chipzen.bigbadbots_rules import published_rule_set
from chipzen.bigbadbots_validate import CALLS, load_fixtures

ANSWERS = Path(__file__).parents[2] / "common" / "rusher_answers.json"

#: A fighter that is busy only idles, so every tick is also asked with both sides
#: free, far apart and close.
_FREE = {"action": None, "phase": None, "frames_left": 0}
_TICKS = [{}, *({"me": _FREE, "opp": _FREE, "distance": d} for d in (4.0, 1.5))]


def _answers(game_config: dict) -> list[dict]:
    bot = _bot("rusher")
    bot.on_match_start({"game_config": game_config})
    answers = []
    for call in CALLS:
        for index, fixture in enumerate(load_fixtures(call)):
            for changes in _TICKS if call == "act" else [{}]:
                state = dict(fixture["request"]["state"])
                for key, value in changes.items():
                    state[key] = {**state[key], **value} if isinstance(value, dict) else value
                request = {**fixture["request"], "state": state}
                action = bot.decide(parse_bigbadbots_turn_request(request))
                answer = {"action": action.action, "params": action.params}
                answers.append({"call": call, "index": index, "set": changes, **answer})
    return answers


def _write() -> None:
    published = published_rule_set(GAME_CONFIG["rule_set_id"])
    rule_set = json.loads(json.dumps({**RULE_SET, **published.sections}, default=dict))
    game_config = {**GAME_CONFIG, "rule_set": rule_set}
    lines = ",\n".join(json.dumps(answer) for answer in _answers(game_config))
    ANSWERS.write_text(
        f'{{"game_config": {json.dumps(game_config)},\n"answers": [\n{lines}\n]}}\n',
        encoding="utf-8",
    )


def test_rusher_gives_the_recorded_answers():
    recorded = json.loads(ANSWERS.read_text(encoding="utf-8"))
    answers = _answers(recorded["game_config"])
    assert answers == recorded["answers"]
    assert len({answer["action"] for answer in answers if answer["call"] == "act"}) >= 5


if __name__ == "__main__":
    _write()
