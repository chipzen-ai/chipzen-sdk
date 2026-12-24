"""``docs/CHESS-BOTS.md``'s two bots work when its steps are followed exactly.

It used to say to keep the starter's ``main()``, which still made the starter's
class, so the image did not start or it played the starter.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from chipzen import scaffold
from chipzen.scaffold import TEMPLATES, scaffold_bot, starter_root
from chipzen.validate import validate_bot

GUIDE = Path(__file__).parents[3] / "docs" / "CHESS-BOTS.md"
STEP = re.compile(
    r"```python\n(?P<code>[^`]+)```\n\nIn `bot\.py`, replace the `(?P<old>\w+)` class with this "
    r"one\. Then change\s+`(?P<call>\w+)\(\)` in `main\(\)` to `(?P<new>\w+)\(\)`"
)


@pytest.mark.parametrize(
    "template, starter, example",
    [("chess", "LegalMover", "FirstMove"), ("fogofwar", "FogLegalMover", "TakeTheKing")],
)
def test_the_example_replaces_the_starters_class(tmp_path, template, starter, example):
    steps = {m["old"]: m for m in STEP.finditer(GUIDE.read_text("utf-8"))}
    assert set(steps) == {"LegalMover", "FogLegalMover"}
    step = steps[starter]
    assert (step["call"], step["new"]) == (starter, example)
    assert f"class {example}(" in step["code"]

    bot_py = scaffold_bot("bot", parent_dir=tmp_path, template=template) / "bot.py"
    source = bot_py.read_text("utf-8")
    (old,) = [
        node
        for node in ast.parse(source).body
        if isinstance(node, ast.ClassDef) and node.name == starter
    ]
    lines = source.splitlines()
    lines[old.lineno - 1 : old.end_lineno] = step["code"].splitlines()
    text = "\n".join(lines) + "\n"
    assert text.count(f"{starter}()") == 1
    text = text.replace(f"{starter}()", f"{example}()")
    assert not re.search(rf"\b{starter}\b", text)
    bot_py.write_text(text, "utf-8")

    results = validate_bot(bot_py.parent)
    assert [r for r in results if r[0] == "fail"] == []
    assert ("pass", "bot_class", f"Found bot class: {example}") in results


@pytest.mark.parametrize("template", TEMPLATES)
def test_a_new_projects_readme_has_no_link_out_of_the_project(template):
    readme = starter_root(template).joinpath("README.md").read_text("utf-8")
    targets = re.findall(r"\]\(([^)#]+)", readme)
    inside = {name.rpartition("/")[0] + "/" for name in TEMPLATES[template].files}
    for target in targets:
        known = target in TEMPLATES[template].files or target in inside
        assert target.startswith("https://") or known, target


def test_init_says_where_the_engine_goes(tmp_path, capsys):
    scaffold.init_cli(["fish", "--dir", str(tmp_path), "--template", "chess-uci"])
    printed = capsys.readouterr().out
    assert "# Put your engine, built for Linux x86-64, in engine/ as engine/engine." in printed
    assert "engine/ in bot.py" not in printed
