#!/usr/bin/env python3
"""Guard: every place that names the oldest Rust we promise names the same one.

``rust-version`` in ``packages/rust/Cargo.toml`` is the promise. The "Oldest
Rust" workflow builds with exactly that version. Usage (from anywhere)::

    python scripts/check_rust_version.py
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NAMED = re.compile(r'rust-version = "([\d.]+)"|Rust \**([\d.]*\d)\** or newer')
#: Each of these must name it at least once.
FILES = (
    "docs/BIGBADBOTS-QUICKSTART-RUST.md",
    "docs/QUICKSTART.md",
    "examples/reference-bot-rust/Cargo.toml",
    "packages/rust/README.md",
    "packages/rust/chipzen-sdk/src/cli.rs",
    "packages/rust/chipzen-sdk/src/scaffold.rs",
    "packages/rust/chipzen-sdk/src/templates/bigbadbots/README.md",
    "packages/rust/chipzen-sdk/src/templates/bigbadbots/manifest.toml",
    "packages/rust/starters/bigbadbots/AGENTS.md",
    "packages/rust/starters/bigbadbots/rusher/Cargo.toml",
    "packages/rust/starters/bigbadbots/rusher/README.md",
    "packages/rust/starters/rust/Cargo.toml",
    "packages/rust/starters/rust/README.md",
    "starters/README.md",
)


def named(path: str) -> set[str]:
    text = (ROOT / path).read_text(encoding="utf-8")
    return {toml or prose for toml, prose in NAMED.findall(text)}


def main() -> int:
    (promised,) = named("packages/rust/Cargo.toml")
    wrong = {path: found for path in FILES if (found := named(path)) != {promised}}
    for path, found in wrong.items():
        print(f"{path}: {', '.join(sorted(found)) or 'no version'}, not {promised}")
    if not wrong:
        print(f"Rust {promised} in all {len(FILES)} places")
    return 1 if wrong else 0


if __name__ == "__main__":
    sys.exit(main())
