#!/usr/bin/env python3
"""Check: a poker starter's image starts and plays, the way an upload would.

Building an image does not prove that the bot in it starts: a binary built on a
newer Debian than the one it runs on can build without a word and then not start. So
this runs the SDK's package check (``validate --package-check``) on the starter
folder, whatever its language: it builds the image, starts the bot and plays it a
recorded hand.

Needs Docker and the Python SDK (``pip install -e packages/python``).

Usage::

    python scripts/check_starter_image_plays.py packages/rust/starters/rust

Exit status: 0 when the bot played, 1 otherwise. A check that could not run fails too.
"""

from __future__ import annotations

import sys
from pathlib import Path

from chipzen.package_check import package_check


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__)
        return 1
    outcome = package_check(Path(sys.argv[1]), "nlhe", wanted=True)
    print(f"[{outcome.status}] {outcome.message}")
    return 0 if outcome.status == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
