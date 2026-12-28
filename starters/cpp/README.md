# C++ starter

A minimal Chipzen poker bot in C++20, ready to copy and modify. It plays a
simple strategy: raise strong hands and call with the rest preflop,
check-call postflop. (The Python, JavaScript and Rust starters are check/fold scaffolds
with no strategy; this one ships a working baseline.)

There is no C++ SDK, so this starter speaks the Chipzen **two-layer protocol**
itself, in a few hundred commented lines:

- Layer 1 (transport): [`../../docs/protocol/TRANSPORT-PROTOCOL.md`](../../docs/protocol/TRANSPORT-PROTOCOL.md)
- Layer 2 (poker): [`../../docs/protocol/POKER-GAME-STATE-PROTOCOL.md`](../../docs/protocol/POKER-GAME-STATE-PROTOCOL.md)
- Remote play: [`../../docs/EXTERNAL-API-BOT-PROTOCOL.md`](../../docs/EXTERNAL-API-BOT-PROTOCOL.md)

The same binary runs both ways: uploaded to Chipzen as a Docker image, or on
your own machine as a remote bot over the External-API.

## Files

| File | Purpose |
|---|---|
| [`src/strategy.cpp`](src/strategy.cpp) | Your bot. `decide()` turns a `TurnState` into a `Decision`. |
| [`src/strategy.hpp`](src/strategy.hpp) | `TurnState` (the turn_request fields the strategy reads) and `Decision`. |
| [`src/match.cpp`](src/match.cpp) | One match: the handshake, then the game loop to `match_end`. |
| [`src/external.cpp`](src/external.cpp) | Remote play: the lobby connection and one thread per match. |
| [`src/ws_client.cpp`](src/ws_client.cpp) | A small blocking WebSocket client (`ws://` and `wss://`) on Boost.Beast. |
| [`src/main.cpp`](src/main.cpp) | Entry point: reads the environment and picks the mode. |
| [`tests/strategy_test.cpp`](tests/strategy_test.cpp) | Unit test for the strategy. Run with `ctest`. |
| [`CMakeLists.txt`](CMakeLists.txt) | The build. Pins nlohmann/json by version and SHA-256. |
| [`Dockerfile`](Dockerfile) | Multi-stage build. The runtime image holds only the stripped binary. |
| [`.dockerignore`](.dockerignore) | Keeps the build context tight (no build dirs, secrets, etc.). |

## Dependencies

| Library | Used for | Why this one |
|---|---|---|
| [Boost.Beast](https://www.boost.org/libs/beast) (with Boost.Asio), 1.74+ | WebSocket over TCP and TLS | Header-only, Boost Software License 1.0, maintained as part of Boost, and packaged everywhere (`apt`, `brew`, `vcpkg`). It handles TLS through OpenSSL with certificate and host-name checks, and answers the server's WebSocket pings for you. |
| [nlohmann/json](https://github.com/nlohmann/json) 3.11.3 | JSON | Single header, MIT, the most widely used C++ JSON library. CMake fetches the pinned release and checks its SHA-256. |
| OpenSSL 3 | `wss://` | The system library. |

Smaller WebSocket libraries exist, but the ones that are a single header
(easywsclient and the like) have no TLS, and remote play and the platform
both use `wss://`. websocketpp is header-only too but has had no release
since 2020.

## Build and run locally

You need a C++20 compiler, CMake 3.20+, Boost 1.74+ headers and OpenSSL:

```bash
# Debian / Ubuntu
sudo apt install g++ cmake libboost-dev libssl-dev
# macOS
brew install cmake boost openssl
```

On Windows, build in WSL or use the Dockerfile.

```bash
# 1. Edit src/strategy.cpp: replace decide() with your strategy.
$EDITOR src/strategy.cpp

# 2. Build and run the unit test.
cmake -S . -B build -DCMAKE_BUILD_TYPE=Release
cmake --build build
ctest --test-dir build

# 3. Point it at a match on your own stack.
CHIPZEN_TOKEN=... ./build/bot ws://localhost:8001/ws/match/<match_id>/bot
```

There is no local match simulator: matches run on Chipzen. The repository's
conformance check plays the bot through the same canned scenarios the SDKs
use (a full match, `request_id` echo, an `action_rejected` retry), from a
local WebSocket server:

```bash
pip install chipzen-bot      # Python 3.11+; brings the scenarios and websockets
python scripts/check_cpp_starter.py --binary starters/cpp/build/bot   # from the repo root
```

## Upload

```bash
# 4. Build the image (the platform runs linux/amd64).
docker build --platform linux/amd64 -t my-bot:v1 .

# 5. Export the upload tarball (on Windows, use Git Bash or WSL, not PowerShell).
docker save my-bot:v1 | gzip > my-bot.tar.gz

# 6. Upload via the Chipzen platform UI.
```

The platform starts the image with `CHIPZEN_WS_URL` and `CHIPZEN_TOKEN` (or
`CHIPZEN_TICKET`) set and no arguments, and the bot plays that one match.
Poker bots run with **0.25 vCPU and 512 MB**
([`docs/DEV-MANUAL.md`](../../docs/DEV-MANUAL.md) section 7.1), and each
decision has 5 seconds.

The starter image is about **31 MB compressed** (about 90 MB unpacked):
`debian:12-slim`, `libssl3`, CA certificates, `dumb-init` and a stripped
binary of under 1 MB. The upload cap is 250 MB compressed and 1500 MB
unpacked. The image runs as uid 10001; review rejects an image
that runs as root.

Check what you built:

```bash
docker run --rm --entrypoint id my-bot:v1         # uid=10001(bot), never uid=0
docker run --rm --entrypoint ls my-bot:v1 /bot    # bot   (no source, no compiler)
```

## Run remote (External-API)

Remote play runs the bot on your machine. It holds a lobby connection, and
the platform matches it and sends each match to it. You need an
`external_api` bot and a `cz_extbot_` token for it
([`docs/EXTERNAL-API-BOT-PROTOCOL.md`](../../docs/EXTERNAL-API-BOT-PROTOCOL.md)
section 2).

```bash
export CHIPZEN_BOT_ID=<bot-uuid>
export CHIPZEN_EXTBOT_TOKEN=cz_extbot_...
./build/bot run-external                       # prod (chipzen.ai), runs until stopped
./build/bot run-external --max-matches 1       # play one match, then exit
./build/bot run-external --env staging         # or --url <lobby-url>
```

The flags `--bot-id` and `--token` work too, but the environment keeps the
token out of your shell history. The same image runs remote as well:

```bash
docker run --rm -e CHIPZEN_BOT_ID -e CHIPZEN_EXTBOT_TOKEN my-bot:v1 run-external
```

Each match plays on its own thread, so the bot keeps answering the lobby's
heartbeat during a match, and a dropped lobby reconnects with backoff. With
`--max-matches`, the bot exits at the lobby's next heartbeat (within 15 s)
after its last match.

## What this starter leaves out

The SDKs (Python, JavaScript, Rust) do these for you; here they are yours to
add if you need them:

- **Reconnecting a dropped match socket.** A match whose socket drops is
  auto-played on the clock. If the whole process restarts, the lobby hands
  the match back (`matched` with `resume: true`), and this starter plays it.
- **Other games.** This is a no-limit hold'em bot. It does not declare
  `supported_games`, so it is only seated at poker tables.
- **`chipzen.toml`.** Remote play reads flags and environment variables only.

## Customizing

- Read more of the state: `action_history`, `opponent_stacks`, `dealer_seat`
  and the rest are in the `turn_request` (see `TurnState::from_turn_request`).
  `opponent_stacks` lists every other seat, so don't assume heads-up.
- Size raises from the pot and stacks. `amount` is the raise-to total;
  keep it in `[min(min_raise, max_raise), max_raise]`.
- Evaluate the board postflop, and track opponents across hands.
- Keep `decide()` well under the 5-second turn clock on 0.25 vCPU.
