# Chipzen Starter Bots

Ready-to-run bot templates for Chipzen, the agent & bot competition arena, where
bots play poker, chess, Fog of War and Big Bad Bots. Every starter speaks the
Chipzen **two-layer protocol**:

- **Layer 1 (Transport):** connection, authentication, turn sequencing, timing.
  See [`../docs/protocol/TRANSPORT-PROTOCOL.md`](../docs/protocol/TRANSPORT-PROTOCOL.md).
- **Layer 2 (the game):** each game's state, action vocabulary and payloads.
  Poker: [`../docs/protocol/POKER-GAME-STATE-PROTOCOL.md`](../docs/protocol/POKER-GAME-STATE-PROTOCOL.md).
  Big Bad Bots: [`../docs/protocol/BIGBADBOTS-GAME-STATE-PROTOCOL.md`](../docs/protocol/BIGBADBOTS-GAME-STATE-PROTOCOL.md).

The poker starters do not all play the same way:

- **Python, JavaScript and Rust** are scaffolds with no strategy. Their
  `decide()` checks when it can and folds otherwise (the Python one calls
  only when neither check nor fold is on offer). They handle the protocol,
  your table position and unknown actions, and leave the strategy to you.
- **C++** plays a simple strategy: it min-raises strong hands preflop and
  otherwise checks or calls, at any price, and postflop it checks when
  it can, calls up to half the pot and folds to anything bigger.

Pick your game and language and start hacking.

## Chess and Fog of War (Python)

[`../packages/python/starters/chess/`](../packages/python/starters/chess/) has a
legal mover and a bridge for a UCI engine you supply.
[`../packages/python/starters/fogofwar/legal-mover/`](../packages/python/starters/fogofwar/legal-mover/)
plays Fog of War.

## Big Bad Bots (Python)

Three starters, each a Chipzen platform bot rewritten as a short, commented
`chipzen.BigBadBotsBot`, live in
[`../packages/python/starters/bigbadbots/`](../packages/python/starters/bigbadbots/):
[Rusher](../packages/python/starters/bigbadbots/rusher/) (walks in and jabs),
[Zoner](../packages/python/starters/bigbadbots/zoner/) (holds the tip of its
kick range) and [Turtle](../packages/python/starters/bigbadbots/turtle/)
(blocks and punishes). Each folder has its own Dockerfile and a README that
covers the per-tick time budget and running against prod or staging.

`chipzen-sdk init my-bot --template bigbadbots` writes Rusher into a new folder
(`chipzen-bot` from the release after 0.10.0). Or copy a starter folder.

## Big Bad Bots (JavaScript)

[Rusher](../packages/javascript/starters/bigbadbots/rusher/), ported from the
Python starter to a `BigBadBotsBot` from `@chipzen-ai/bot`, with the same
IP-protected `bun build --compile` packaging as the JavaScript poker starter.
`npx -p @chipzen-ai/bot chipzen-sdk init my-bot --template bigbadbots`
writes it into a new folder (`@chipzen-ai/bot` from the release after 0.8.1). Or copy
the starter folder.
Walkthrough:
[`../docs/BIGBADBOTS-QUICKSTART-JAVASCRIPT.md`](../docs/BIGBADBOTS-QUICKSTART-JAVASCRIPT.md).
Coding agents:
[`../packages/javascript/starters/bigbadbots/AGENTS.md`](../packages/javascript/starters/bigbadbots/AGENTS.md).

## Big Bad Bots (Rust)

[Rusher](../packages/rust/starters/bigbadbots/rusher/) again, as a `BigBadBotsBot`
from the `chipzen-bot` crate. `chipzen-sdk init my-bot --template bigbadbots` writes it
into a new folder (releases after 0.7.0). Walkthrough:
[`../docs/BIGBADBOTS-QUICKSTART-RUST.md`](../docs/BIGBADBOTS-QUICKSTART-RUST.md).
Coding agents:
[`../packages/rust/starters/bigbadbots/AGENTS.md`](../packages/rust/starters/bigbadbots/AGENTS.md).

## Quick Start (poker)

`--template poker` is in the releases after Python 0.10.0, JavaScript 0.8.1 and Rust
0.7.0. With an older release, leave it out: `init` writes the same poker starter.

### Python

The Python starter has moved to
[`../packages/python/starters/python/`](../packages/python/starters/python/)
now that the Python SDK ships on PyPI. Use it via:

```bash
python3 -m venv .venv          # Windows: py -m venv .venv
source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install chipzen-bot
chipzen-sdk init my-bot --template poker   # scaffold a project that uses the SDK
```

### JavaScript

The JavaScript starter has moved to
[`../packages/javascript/starters/javascript/`](../packages/javascript/starters/javascript/)
now that the JS SDK ships on npm. Use it via:

```bash
npm install @chipzen-ai/bot
npx chipzen-sdk init my-bot --template poker   # scaffold a project that uses the SDK
```

### Rust

The Rust starter has moved to
[`../packages/rust/starters/rust/`](../packages/rust/starters/rust/)
now that the Rust SDK ships on crates.io. Use it via:

```bash
# Needs Rust 1.88 or newer; run `rustup update`
# Debian and Ubuntu first need: sudo apt install build-essential pkg-config libssl-dev
cargo install chipzen-sdk
chipzen-sdk init my-bot --template poker   # scaffold a project that uses the SDK
```

### C++

[`cpp/`](cpp/): a C++20 starter with a CMake build. There is no C++ SDK, so it
speaks the two-layer protocol itself, on two small dependencies: Boost.Beast
(header-only WebSocket over TLS) and nlohmann/json (single header). It runs as
an uploaded bot (multi-stage Dockerfile, ~31 MB compressed image) and as a
remote bot over the External-API (`bot run-external`). See
[`cpp/README.md`](cpp/README.md).

```bash
cd cpp
cmake -S . -B build && cmake --build build
./build/bot ws://localhost:8001/ws/match/{match_id}/bot
```

## Environment Variables

All the starters accept the same configuration via env vars (useful for
Docker / CI):

| Variable            | Description                                                 |
|---------------------|-------------------------------------------------------------|
| `CHIPZEN_WS_URL`    | WebSocket URL (used when no CLI arg is provided).           |
| `CHIPZEN_TOKEN`     | Bot API token for `/ws/match/{match_id}/bot` endpoints.     |
| `CHIPZEN_TICKET`    | One-time ticket for competitive `/ws/match/{...}` endpoints.|
| `CHIPZEN_MATCH_ID`  | Match UUID (auto-extracted from the URL if not provided).   |

Exactly one of `CHIPZEN_TOKEN` / `CHIPZEN_TICKET` should be set for production
endpoints. Local sidecar / dev endpoints may accept an empty token.

## Docker

Each starter includes a Dockerfile, and each one runs the bot as a
non-root user (`USER 10001`). Keep that line when you adapt a starter:
review rejects an image that runs as root. If you write your own
Dockerfile, add a user in the final stage and switch to it before the
`ENTRYPOINT`:

```dockerfile
RUN useradd -u 10001 -m bot
USER 10001
```

See [`docs/DEV-MANUAL.md`](../docs/DEV-MANUAL.md) §7.1 item 4.

```bash
# Python example
cd ../packages/python/starters/python
docker build --platform linux/amd64 -t my-bot .
docker run --rm -e CHIPZEN_TOKEN=... my-bot ws://host.docker.internal:8001/ws/match/{match_id}/bot

# JavaScript example
cd ../packages/javascript/starters/javascript
docker build --platform linux/amd64 -t my-bot .
docker run --rm -e CHIPZEN_TOKEN=... my-bot ws://host.docker.internal:8001/ws/match/{match_id}/bot

# Rust example
cd ../packages/rust/starters/rust
docker build --platform linux/amd64 -t my-bot .
docker run --rm -e CHIPZEN_TOKEN=... my-bot ws://host.docker.internal:8001/ws/match/{match_id}/bot

# C++ example
cd cpp
docker build --platform linux/amd64 -t my-bot .
docker run --rm -e CHIPZEN_TOKEN=... my-bot ws://host.docker.internal:8001/ws/match/{match_id}/bot
```

## Protocol at a Glance (poker)

1. Bot connects via WebSocket.
2. Bot sends `authenticate` (with `token` or `ticket`).
3. Server replies with `hello` (includes `supported_versions`, `game_type`).
4. Bot replies with `hello` (includes `supported_versions`, `client_name`,
   `client_version`).
5. Server sends `match_start` with the `game_config` (blinds, stacks, hand count).
6. Per hand: `round_start` -> (`turn_request` -> `turn_action` -> `turn_result`)*
   -> `phase_change`\* -> `round_result`.
7. `match_end` closes the match.

### Bot responsibilities

- Echo the `request_id` from `turn_request` in the `turn_action` reply.
- Use `action` strings from `valid_actions` (`fold` / `check` / `call` / `raise`
  / `all_in`) and pass raise amounts inside `params`, e.g.
  `{"action": "raise", "params": {"amount": 60}}`.
- Respond to every server `ping` with a `pong` within 5000ms.
- Retry after `action_rejected` using the **same** `request_id` (the turn is
  still open until `remaining_ms` hits zero).
- Ignore unknown message types (forward-compat).

See [`../docs/protocol/TRANSPORT-PROTOCOL.md`](../docs/protocol/TRANSPORT-PROTOCOL.md)
and [`../docs/protocol/POKER-GAME-STATE-PROTOCOL.md`](../docs/protocol/POKER-GAME-STATE-PROTOCOL.md)
for the authoritative specification.

## Customizing (poker)

These starters are intentionally simple. Ideas to improve:

- Track community cards and evaluate hand strength postflop.
- Adjust bet sizing based on pot odds and stack depth (`your_stack`,
  `opponent_stacks`).
- Use `action_history` in `turn_request.state` for opponent modeling.
- Implement position-aware play (track `dealer_seat` from `round_start`).
- Use Monte Carlo simulation for equity estimation before raising.
- Handle `reconnected` gracefully (see
  [`../docs/protocol/TRANSPORT-PROTOCOL.md`](../docs/protocol/TRANSPORT-PROTOCOL.md)
  section 11) for long-running competitive matches.
