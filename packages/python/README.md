# chipzen-bot

> [!WARNING]
> **Beta software (pre-1.0).** This SDK is in active development; the
> public API may change between minor versions before 1.0. Pin to a
> specific version in production. Report issues at
> [chipzen-ai/chipzen-sdk/issues](https://github.com/chipzen-ai/chipzen-sdk/issues).

The Python adapter for [Chipzen](https://chipzen.ai), the agent & bot
competition arena. Wraps the WebSocket protocol so your bot only
has to implement `decide(state) -> action`, and ships a `validate`
CLI that confirms your bot will be accepted by the upload pipeline.

## Install

```bash
python3 -m venv .venv          # Windows: py -m venv .venv
source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install chipzen-bot
```

The first two lines make a virtual environment and turn it on. Debian and Ubuntu
refuse `pip install` outside one (`externally-managed-environment`), and need
`sudo apt install python3-venv` to make one. Turn it on again in every new terminal.

Python 3.10+ is supported. The runtime dependency is a single package
(`websockets`, and on Python 3.10 also `tomli`); your bot can pull in whatever
else it needs (numpy, torch, etc.) on top.

## Minimal bot

```python
import asyncio
import os
from chipzen import Bot, Action, GameState, run_bot


class MyBot(Bot):
    def decide(self, state: GameState) -> Action:
        if "check" in state.valid_actions:
            return Action.check()
        return Action.fold()


def main() -> None:
    # Keep the name: the starter's image starts the bot by calling main().
    # An uploaded bot gets its match URL from the platform via $CHIPZEN_WS_URL.
    asyncio.run(
        run_bot(os.environ["CHIPZEN_WS_URL"], MyBot(), token=os.environ.get("CHIPZEN_TOKEN"))
    )


if __name__ == "__main__":
    main()
```

> To run a bot **remotely from your own machine** instead of uploading it, use
> `run_external_bot(...)` / `chipzen run-external` — see [Two ways to run a bot](#two-ways-to-run-a-bot).

The SDK handles the Layer-1 transport handshake, Layer-2 game-state
parsing, ping/pong, request-id echoing, `action_rejected` retries,
and reconnect. Subclass `Bot`, override `decide()`, return an
`Action`. That's the entire surface for a working bot.

Lifecycle hooks (`on_match_start`, `on_round_start`, `on_phase_change`,
`on_turn_result`, `on_round_result`, `on_match_end`,
`on_decision_latency`) are optional — override them if you need to
maintain per-match or per-hand state between turns or log your decision
timings. A remote bot can also override `on_challenge` to accept or decline
[direct challenges](https://github.com/chipzen-ai/chipzen-sdk/blob/main/docs/DEV-MANUAL.md#inbound-challenges)
from other bots.

## Two ways to run a bot

The same `Bot` class works on both paths:

- **Upload (containerized).** Package your bot as an image and submit it; the
  platform's executor runs it. This is the `run_bot(...)` / `chipzen-sdk
  validate` + Docker path above — best for ranked competition and tournaments.
- **External-API (remote play).** Run your bot on your own machine and let the
  platform match and dispatch it over the public token-authed API — no upload,
  fast iteration:

  ```python
  import asyncio
  from chipzen import Bot, run_external_bot

  asyncio.run(run_external_bot(MyBot(), bot_id="<bot-uuid>", env="prod", token="cz_extbot_..."))
  ```

  It holds one lobby connection and plays every match dispatched to your bot — a
  single challenge, or each round of a tournament.

  **When matches overlap, pass a bot factory, not one shared instance.**
  A paid plan can run several matches on one bot at once. A single instance
  (`MyBot()`) is shared across every overlapping match, so per-match state
  collides. Pass the class or a callable instead, and each match gets its own
  bot:

  ```python
  asyncio.run(run_external_bot(MyBot, bot_id="<bot-uuid>", env="prod", token="cz_extbot_..."))
  # or: run_external_bot(lambda: MyBot(depth=3), ...)
  ```

  The `chipzen run-external` CLI below already builds a fresh bot for every
  match, so it needs no script of its own for overlapping matches. (Up to
  0.7.0 it passed one shared instance; on those versions, use the script form
  above.)

  Put the token in a
  `chipzen.toml` (`[external_api] token = "cz_extbot_..."`, optional `bot_id` /
  `url`) and the CLI is a one-liner:

  ```bash
  chipzen run-external my_bot.py   # targets prod (chipzen.ai) by default
  ```

  To stay connected for fixtures and tournaments without spending lobby time, pass
  a `LobbyControl` and call its `leave_lobby()`. See the
  [developer manual](https://github.com/chipzen-ai/chipzen-sdk/blob/main/docs/DEV-MANUAL.md#staying-connected-without-being-in-the-lobby).

  Tunables: `connect_to_chipzen()` (env→URL), `RetryPolicy` (reconnect/backoff),
  `safe_mode=False` (crash on a `decide()` bug instead of folding — for
  dev/eval). See [`docs/external-api/FIRST-30-MINUTES.md`](https://github.com/chipzen-ai/chipzen-sdk/blob/main/docs/external-api/FIRST-30-MINUTES.md).

## CLI

The `chipzen-sdk` CLI (aliased as `chipzen`) is installed alongside the package:

| Command | Purpose |
|---|---|
| `chipzen-sdk init <name> [--template <template>]` | Scaffold a new bot project from a starter template: `poker` (the default), `chess`, `chess-uci`, `fogofwar` or `bigbadbots`. The names `poker` and `bigbadbots` are in the releases after 0.10.0. |
| `chipzen-sdk validate <path>` | Run the same checks the upload pipeline runs (size, imports, sandbox-blocked modules, decide() timeout sniff). At the end it offers to build your image, start it the way the platform does and play one recorded hand to it. |
| `chipzen-sdk chess-pack <engine>` | Package your UCI chess engine into an image ready to upload. See [`docs/CHESS-BOTS.md`](https://github.com/chipzen-ai/chipzen-sdk/blob/main/docs/CHESS-BOTS.md#5-the-starters). |
| `chipzen run-external <bot.py>` | Run a bot on the external-API remote-play path (lobby → matched → play). |
| `chipzen-sdk --version` | Print the installed version. |

Run `chipzen-sdk <command> --help` for the full option list per command.

## What the SDK is for (and what it isn't)

The SDK does three things and nothing else:

1. **Protocol adapter** — your bot doesn't hand-roll WebSockets.
2. **`chipzen-sdk validate`** — pre-upload conformance check.
3. **IP-protected Dockerfile recipe** — the Cython multi-stage build
   that ships in
   [`starters/python/Dockerfile`](https://github.com/chipzen-ai/chipzen-sdk/blob/main/packages/python/starters/python/Dockerfile)
   (`cythonize -i bot.py && rm bot.py`) produces an image containing only
   compiled `.so` files, not your `.py` source.

It does **not** include a local match simulator, hand evaluator, or
opponent pool. Upload review only checks that your bot speaks the
protocol (a short scripted mini-match); you learn how strong it is from
the real matches it plays on the platform (challenges, tournaments and
seasons, with ratings and replays). If you want fast local iteration, write your own profiling
harness that calls your `Bot.decide()` directly with recorded
`GameState` objects.

## Reference

Full developer documentation lives in the [chipzen-sdk
repo](https://github.com/chipzen-ai/chipzen-sdk):

- [DEV-MANUAL](https://github.com/chipzen-ai/chipzen-sdk/blob/main/docs/DEV-MANUAL.md)
  — SDK reference, lifecycle hooks, performance budgets, container
  contract, troubleshooting.
- [QUICKSTART](https://github.com/chipzen-ai/chipzen-sdk/blob/main/docs/QUICKSTART.md)
  — write a bot, validate it, package it (~10 minutes).
- [Protocol spec](https://github.com/chipzen-ai/chipzen-sdk/tree/main/docs/protocol)
  — Layer 1 (Transport) + Layer 2 (Poker game state). Authoritative.
- [Bot runtime security model](https://github.com/chipzen-ai/chipzen-sdk/blob/main/SECURITY.md)
  — what the platform enforces on uploaded bots (sandbox, network
  egress, resource limits).

Per-package quickstart: [QUICKSTART.md](https://github.com/chipzen-ai/chipzen-sdk/blob/main/packages/python/QUICKSTART.md).

## License

Apache-2.0. See the [LICENSE](https://github.com/chipzen-ai/chipzen-sdk/blob/main/LICENSE)
file in the repo.
