# Big Bad Bots quickstart: Rust

Get from nothing to an uploaded Big Bad Bots bot, written in Rust.

**You need the release after 0.7.0** of `chipzen-bot` and `chipzen-sdk`. Release
0.7.0 and older have no Big Bad Bots support, and the commands below do not work
with them.

The game, the platform and the loop are the same in every language. This page has
only what is different in Rust. For the rest, read:

- [the Big Bad Bots quickstart](BIGBADBOTS-QUICKSTART.md): what the game is, and
  the steps on the platform;
- [`DEV-MANUAL.md` §10](DEV-MANUAL.md#10-big-bad-bots): the full chapter, with
  Python examples. Rust has the same names: `choose_body()`, `state.me.strike_range`;
- [`COMMON-PITFALLS.md`](COMMON-PITFALLS.md#big-bad-bots-pitfalls);
- [the wire spec](protocol/BIGBADBOTS-GAME-STATE-PROTOCOL.md), which is right if any
  guide disagrees with it.

**Prefer to let a coding agent build it?** Point it at
[`packages/rust/starters/bigbadbots/AGENTS.md`](../packages/rust/starters/bigbadbots/AGENTS.md).

## 1. Create your bot

You need **Rust 1.88** or newer (run `rustup update`), **Docker** and a
**Chipzen account**. On Debian and Ubuntu, first run
`sudo apt install build-essential pkg-config libssl-dev`.

```bash
cargo install chipzen-sdk
chipzen-sdk init my-bot --template bigbadbots
cd my-bot
cargo test
```

This writes the
[Rusher starter](../packages/rust/starters/bigbadbots/rusher/) into `my-bot/`. It
plays exactly like the Python Rusher. The bot is in `src/bot.rs`; `src/main.rs`
starts it and holds the test.

## 2. Read the bot

A bot is a type with the `BigBadBotsBot` trait: one method per phase, and a typed
state for each. Only `act` is required.

```rust
use chipzen_bot::bigbadbots::{AuctionState, FightAction, FightState};
use chipzen_bot::{Action, BigBadBotsBot};

struct MyFighter;

impl BigBadBotsBot for MyFighter {
    /// Every fight tick.
    fn act(&mut self, state: &FightState) -> Action {
        if state.opp.phase.as_deref() == Some("startup") {
            return Action::act(FightAction::Block); // a hidden move is coming
        }
        Action::act(match state.distance > state.me.strike_range {
            true => FightAction::MoveIn,
            false => FightAction::PunchHigh,
        })
    }

    /// Once per auction lot. Without this method the bot bids 0.
    fn bid(&mut self, state: &AuctionState) -> Action {
        Action::bid(state.me.credits.min(state.opp.credits + 1) / 4)
    }
}
```

`choose_body` and `fit` have defaults too: the first body on the offer, and each slot
filled with the first part that fits.

`src/main.rs` starts the bot in its wrapper, `BigBadBots(MyFighter)`, with `run_bot` or
`run_external_cli`. Without the wrapper it does not compile: a bare bot there is a poker
bot, the `Bot` trait.

**Read every number from `state.rules`**, never hard-code one. The sections every bot
needs are typed; `params` is the full table. `rules` is `None` only when the table could
not be read.

```rust
use chipzen_bot::bigbadbots::FightState;

fn ticks_left(state: &FightState) -> Option<i64> {
    Some(state.rules.as_ref()?.rounds.round_ticks - state.tick)
}

fn throw_startup(state: &FightState) -> Option<i64> {
    let rules = state.rules.as_ref()?;
    rules.params["moves"]["throw"]["startup"].as_i64()
}
```

## 3. Watch the clock

Each tick has a free window, 250 ms, and a time bank of 3 s for the whole match pays
for anything later. `state.clock` has both: `window_ms`, and `my_bank_ms`, what is left
of your bank.

`state.time_left_ms()` is what is left of the window and the bank together. It counts
from when the SDK saw the request, so the network's way there and back is not in it.
The SDK stops waiting for your method **20 ms before the end** and sends the protocol's
default. So stop a search well above 20 ms plus the network time. To stay out of the
bank, stop before the window ends:

```rust
use chipzen_bot::bigbadbots::FightState;

/// Kept free for the network and for sending the answer.
const RESERVE_MS: i64 = 80;

fn may_think_on(state: &FightState) -> bool {
    let used = state.timeout_ms - state.time_left_ms();
    state.clock.is_some_and(|clock| used < clock.window_ms - RESERVE_MS)
}
```

The bot runs on a thread of its own, one per match, and nothing can stop a method that
runs late. Until it returns, later ticks get the default without a call to your bot. The
default also goes out when a method panics or its answer is malformed, such as another
call's action. The server gives no second try after a malformed answer: in the fight it
would play `idle`, and a bot that was blocking would drop its guard. Every replaced
answer writes a line that starts with
`chipzen-sdk: your bot's answer was replaced:`.

## 4. Make one change and check it

Make Rusher bid less hard in the auction. In `src/bot.rs`:

```diff
-const BID_TEMPER: f64 = 1.25;
+const BID_TEMPER: f64 = 1.0;
```

Then run both checks. In Rust they are two commands:

```bash
cargo test
chipzen-sdk validate .
```

- `cargo test` hands each of your methods requests from recorded matches and judges every
  answer the way the server does. It fails on a malformed answer. Run
  `cargo test -- --nocapture` to see the warnings too, for example a bid above your
  credits, and how long your slowest answer took.
- `chipzen-sdk validate .` does not call your methods. It checks the folder: the files,
  the dependencies, that the code compiles, and that the Dockerfile starts the bot through
  the log-cap wrapper. At the end it offers to build and test the finished image.

## 5. Upload and iterate

The image, the upload and the challenges are the same as in the other languages: continue
at [step 7 of the quickstart](BIGBADBOTS-QUICKSTART.md#7-build-and-export). Your bot
command in the Dockerfile's `CMD` is the compiled binary, and the image holds no `.rs`
source.

**Remote play does not take Big Bad Bots matches yet**: a bot plays as an uploaded image.
