# chipzen-bot quickstart

The Python-specific path. For the broader story (Docker, upload, debugging on the platform) see the [top-level QUICKSTART](https://github.com/chipzen-ai/chipzen-sdk/blob/main/docs/QUICKSTART.md).

## 1. Install

```bash
python3 -m venv .venv          # Windows: py -m venv .venv
source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install chipzen-bot
```

The first two lines make a virtual environment and turn it on. Debian and Ubuntu
refuse `pip install` outside one (`externally-managed-environment`), and need
`sudo apt install python3-venv` to make one. Turn it on again in every new terminal.

Python 3.10+. One runtime dependency (`websockets`; on 3.10 also `tomli`).

## 2. Scaffold a bot project

```bash
chipzen-sdk init my_bot --template poker
cd my_bot
```

`--template poker` is in the releases after 0.10.0. With an older release, leave it
out: `init` writes the same poker starter.

`init` writes a copy of the Python starter
([`starters/python/`](https://github.com/chipzen-ai/chipzen-sdk/tree/main/packages/python/starters/python)):
`bot.py`, `requirements.txt`, an IP-protected `Dockerfile`, `.dockerignore`,
`.gitignore` and a `README.md` with the build and upload steps.

## 3. Implement your strategy

Open `bot.py`. The starter gives you a `MyBot(Bot)` subclass whose
`decide()` checks when it can and folds otherwise. Replace it with your
strategy, and leave `main()` at the bottom alone: the image starts the bot
by calling it. The core of the file is:

```python
from chipzen import Bot, Action, GameState


class MyBot(Bot):
    def decide(self, state: GameState) -> Action:
        # Your strategy. The SDK has already handed you a fully-parsed
        # GameState (hole cards, board, pot, valid_actions, etc.) and
        # is waiting on a single Action in return.
        if "check" in state.valid_actions:
            return Action.check()
        return Action.fold()
```

The full `GameState` and `Action` surfaces are documented in the
[DEV-MANUAL §2.3 / §2.4](https://github.com/chipzen-ai/chipzen-sdk/blob/main/docs/DEV-MANUAL.md#23-gamestate).

## 4. Validate before packaging

```bash
chipzen-sdk validate .
```

Runs the same checks the upload pipeline runs: artifact size, syntax,
imports against the platform's sandbox-blocked module list, presence
of a `Bot` subclass with a `decide()` method, a Dockerfile whose
ENTRYPOINT starts the bot, the `main()` that ENTRYPOINT calls, a
`decide()` timeout sniff, and a smoke instantiation. Exits non-zero on
any failure. At the end it offers to
test the finished package: it builds the image, starts it the way the platform
does and plays one recorded hand to it. Say yes, or pass `--package-check`; it
needs Docker.

This is the **supported go/no-go** before you build a container image.
A clean validate means "the upload pipeline will accept this on
protocol grounds" — not "your bot is good".

## 5. Package and upload

The Docker build + upload steps are the same across all SDK languages.
See the [top-level QUICKSTART](https://github.com/chipzen-ai/chipzen-sdk/blob/main/docs/QUICKSTART.md)
from step 5 onwards.

## Where to go next

- **Lifecycle hooks** (`on_match_start`, `on_round_start`,
  `on_phase_change`, `on_turn_result`, `on_round_result`,
  `on_match_end`) for per-match / per-hand state tracking — see
  [DEV-MANUAL §2.2](https://github.com/chipzen-ai/chipzen-sdk/blob/main/docs/DEV-MANUAL.md#22-bot-lifecycle-hooks).
- **Performance budgets** (per-match-type decision timeouts, queue drain
  pitfalls) — see
  [DEV-MANUAL §6](https://github.com/chipzen-ai/chipzen-sdk/blob/main/docs/DEV-MANUAL.md#6-performance).
- **Bot runtime security model** (sandbox, network egress, resource
  limits) — see
  [SECURITY.md](https://github.com/chipzen-ai/chipzen-sdk/blob/main/SECURITY.md#bot-runtime--what-the-platform-enforces-on-uploaded-bots).
