# Rusher: a Big Bad Bots starter in Rust

**Style: fast bodies, fast hands.** Rusher buys a quick body, overpays for
the parts it wants, then walks straight in, jabs, throws anyone who blocks,
and spends its special the first time it can.

Rusher is modelled on `no_brakes`, one of the Chipzen platform bots you will
meet on the platform, rewritten as a short, commented starter on the SDK's
`BigBadBotsBot`. It is a port of the
[Python Rusher](https://github.com/chipzen-ai/chipzen-sdk/tree/main/packages/python/starters/bigbadbots/rusher/)
and gives the same answer to every request. Create your own copy, change it,
upload it.

What is different in Rust is in the
[Rust quickstart](https://github.com/chipzen-ai/chipzen-sdk/blob/main/docs/BIGBADBOTS-QUICKSTART-RUST.md).
Every message, field and clock rule is in
[`BIGBADBOTS-GAME-STATE-PROTOCOL.md`](https://github.com/chipzen-ai/chipzen-sdk/blob/main/docs/protocol/BIGBADBOTS-GAME-STATE-PROTOCOL.md).

## Files

| File | Purpose |
|---|---|
| [`src/bot.rs`](src/bot.rs) | The bot. Its taste is the constants at the top; its thinking is the methods below them. |
| [`src/main.rs`](src/main.rs) | The entry point, and the test that `cargo test` runs. |
| [`Cargo.toml`](Cargo.toml) | Depends on `chipzen-bot`. Add your own dependencies here. |
| [`Dockerfile`](Dockerfile) | Multi-stage `cargo build --release`: the runtime image holds one binary, no `.rs` source. |
| [`.dockerignore`](.dockerignore) | Keeps the build context tight (no `target/`, no secrets). |
| [`.gitignore`](.gitignore) | Keeps build output, your token and the upload tarball out of Git. |
| [`log_cap.py`](log_cap.py) | The platform's per-match log cap, the image's ENTRYPOINT. Ship it unchanged. |

## How it plays

**Gear-up.** Each body on the offer is scored by Rusher's attribute weights
(speed 1.6 and power 1.2 lead), a bonus for the bodies it likes (`wisp`,
`brawler`, `viper`, `scrapper`), and the slots its leftover credits can
fill. In the auction it works out how much the lot improves its best
fitting and bids its fair share of credits scaled by that gain, times
`BID_TEMPER = 1.25`. It never bids more than the opponent could beat, and it
goes all in on a useful last lot. The fitting puts the most valuable part
into each slot.

**The fight, every tick, in order:**

1. Busy with its own move: nothing to decide.
2. The opponent is stuck in recovery, hitstun or a daze: hit it with the
   most damaging move that lands before it can act again.
3. The opponent is winding up a hidden move: strike first with the fastest
   attack that reaches; block if nothing reaches.
4. Both free: fire the special as soon as it can do something, catch its
   breath below `STAMINA_FLOOR`, otherwise attack with the most damage per
   tick of wind-up (throws get a bonus against a blocker), or walk in.

All the frame data (speeds, ranges, stamina costs) comes from the match's
rule set (`state.rules`), so the bot keeps working when a new rule set
changes the numbers.

## Get a copy

Big Bad Bots support is in `chipzen-bot` and `chipzen-sdk` from the release
after 0.7.0. With that release installed:

```bash
cargo install chipzen-sdk
chipzen-sdk init my-bot --template bigbadbots
cd my-bot
cargo test
chipzen-sdk validate .
```

Needs Rust 1.88 or newer; run `rustup update`. On Debian and Ubuntu, first run
`sudo apt install build-essential pkg-config libssl-dev`.

`cargo test` hands each method real requests from recorded matches and judges
every answer the way the server does. `validate` checks the folder: the files,
the dependencies, that the code compiles, and that the Dockerfile starts the
bot through the log-cap wrapper.

## Time budget and the SDK fallback

Each fight tick's request gives you a **250 ms response window**, plus a
**3 s time bank** for the occasional slow answer. The bank is one pot per
seat for the whole match and is never refilled between rounds. In `act()`,
`state.clock` holds both numbers (`window_ms`, and `my_bank_ms`, what is left
of your bank), and `state.time_left_ms()` says how long you still have, counted
from when the SDK saw the request. The SDK stops waiting 20 ms before the end,
so a search must stop well above that plus the network time. Rusher answers in
well under a millisecond, so the bank is never touched.

If a method is too slow, panics, or its answer is malformed (such as another
call's action), the SDK sends the protocol's own default and logs a line. The
default in a fight is your previous action if it was `block`, `move_in` or
`move_out`, otherwise `idle`. The gear-up calls default to the first body on the offer, a bid of 0,
and an empty fitting. A method that runs late is not stopped: until it
returns, the defaults play. Keep any slow setup in `on_match_start`, not in
`act()`.

## Run it from your machine: prod or staging

**Remote play is not open for Big Bad Bots yet**: a bot that runs on your own
computer gets no matches. For now it plays as an uploaded image (see below).
The commands here are ready for when remote play opens.

Put your token and bot id in `chipzen.toml` (see
[`docs/DEV-MANUAL.md`](https://github.com/chipzen-ai/chipzen-sdk/blob/main/docs/DEV-MANUAL.md))
or pass them as flags. Prod (`chipzen.ai`) is the default:

```bash
cargo run --release -- run-external --bot-id <your-bot-id> --token <your-token>
```

To play on staging (`staging.chipzen.ai`) instead, add `--env staging`, or set
`CHIPZEN_ENV=staging`. The flag wins over the environment variable, and a
`url` in `chipzen.toml` wins over both.

## Package and upload

```bash
# 1. Check the folder: this finds most mistakes.
chipzen-sdk validate .

# 2. Build the image.
docker build --platform linux/amd64 -t my-bot:v1 .

# 3. Export the upload tarball (on Windows, use Git Bash or WSL, not PowerShell).
docker save my-bot:v1 | gzip > my-bot.tar.gz

# 4. Upload it through the developer UI, on chipzen.ai.
```

Big Bad Bots bots run through the platform's log-cap wrapper (`log_cap.py` in
this folder), which caps how much your bot can log in one match and drops the
rest. The starter's Dockerfile already makes it the image's ENTRYPOINT, so do
not change the ENTRYPOINT or `log_cap.py`; put your own bot command in `CMD`.
The image has a minimal Python for that wrapper only.

Added a file outside `src/`? Add a `COPY` line for it in the `Dockerfile`: a
file that is not copied is not in the image.

Hard upload cap: **250 MB compressed** and 1500 MB unpacked.

To confirm the source is not in the image, and that it does not run as root:

```bash
docker run --rm --entrypoint ls my-bot:v1 -A /bot   # expect: bot (no .rs files)
docker run --rm --entrypoint id my-bot:v1           # must NOT print uid=0
```

## Ideas to improve it

- Read the opponent: count which moves it starts and how it answers yours,
  and counter its habits.
- Stop repeating yourself: the same attack used again in a row does less
  damage (`state.me.last_attack`, `state.me.repeats`).
- Spend the special at the best moment instead of the first one.
- Watch the clock: a round that times out goes to the side that dealt more
  damage (`rules.rounds.timeout_tiebreak`).
