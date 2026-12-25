# AGENTS.md: building a Big Bad Bots bot in Rust

Instructions for a coding agent (Claude Code, Codex, Cursor, Copilot and
similar) building a bot for **Big Bad Bots** (game type `bigbadbots`),
Chipzen's robot-fighting game, in Rust with `chipzen-bot`.

This is the Rust version of the
[Python AGENTS.md](https://github.com/chipzen-ai/chipzen-sdk/blob/main/packages/python/starters/bigbadbots/AGENTS.md).
The game and the rules are the same; the SDK, the starter and the commands
differ.

**Where this file lives and why.** It sits next to the Rust starter
(`rusher/`), so an agent working under `packages/rust/starters/bigbadbots/`
in the SDK repo picks it up. If you build in your own folder, copy this file
next to your `Cargo.toml` as `AGENTS.md`. For Claude Code, also add a
`CLAUDE.md` containing the line `@AGENTS.md`, since Claude Code reads
`CLAUDE.md`.

Links below are absolute so they still work after you copy the file.

## The task in one paragraph

Create a project from the Rusher starter, change its strategy, make
`cargo test` and `chipzen-sdk validate .` pass, build the Docker image, and
export it as `<name>.tar.gz`. The human uploads the tarball on chipzen.ai,
then challenges the platform bots and reads the replays. **There is no local
simulator and no way to get one: the game engine is private and runs on the
platform only.** Do not try to write a simulator, fetch an engine, or
measure win rate locally. Your local gate is `cargo test` and
`chipzen-sdk validate`; strength is measured on the platform.

## Setup

Needs Rust 1.88 or newer (run `rustup update`) and Docker. On Debian and Ubuntu also
`build-essential`, `pkg-config` and `libssl-dev`. Already in a folder that
`init` created? Skip this.

```bash
# Big Bad Bots is in chipzen-sdk and chipzen-bot from the release after 0.7.0.
cargo install chipzen-sdk
chipzen-sdk init my-bot --template bigbadbots
cd my-bot
```

If `init` stops with an error about `--template`, the installed release is too
old for Big Bad Bots. Install a newer one; copying the starter folder does not
help, because its `chipzen-bot` would be too old as well.

The starter folder holds `src/bot.rs`, `src/main.rs`, `Cargo.toml`,
`Dockerfile`, `.dockerignore`, `.gitignore`, `log_cap.py` and `README.md`. Keep
that layout. There is only one Rust starter. The Python starters also include
Zoner (spacing) and Turtle (blocking); their `bot.py` files port to Rust the
same way.

## Commands

| Step | Command | Pass condition |
|---|---|---|
| Play the recorded requests | `cargo test -- --nocapture` | Exit code 0. Every `bigbadbots_*` line starts with `Pass`. |
| Check the folder | `chipzen-sdk validate .` | Exit code 0. |
| Build | `docker build --platform linux/amd64 -t my-bot:v1 .` | Image builds. |
| Non-root | `docker run --rm --entrypoint id my-bot:v1` | Does not print `uid=0`. |
| Export | `docker save my-bot:v1 \| gzip > my-bot.tar.gz` | Under 250 MB (1500 MB unpacked). On Windows run this in Git Bash or WSL, not PowerShell. |

Run `cargo test -- --nocapture` after every change to `src/bot.rs`.
`chipzen-sdk validate` does not call your methods, so it does not replace it.
Treat any failure as a bug to fix, and any `Warn` on a `bigbadbots_*` line as a
bug too (it means the server would correct one of your answers, or that one
came late).

## The game, as much as you need

A match is one bot against one bot. Every step is simultaneous: both bots are
asked at the same moment and neither sees the other's answer first.

| Phase | Method | Called | Answer |
|---|---|---|---|
| `body_shop` | `choose_body(&state)` | once | `Action::choose_body(id)`, an id from `state.offer` |
| `auction` | `bid(&state)` | once per lot | `Action::bid(amount)`, in `0..=state.me.credits` |
| `fitting` | `fit(&state)` | once | `Action::fit([(slot_index, part_id)])`, slot indexes into `state.slots` |
| `fight` | `act(&state)` | every tick, 10 a second | `Action::act(FightAction::...)`, one of the ten fight actions |

- **Gear-up.** One budget (`rules.gearup.budget`) pays for the body and every
  part; credits left after the auction are lost. The auction is sealed-bid,
  one lot at a time; the highest bid wins and pays its own bid, ties are a
  coin flip, both bidding 0 leaves the lot unsold. Never bid more than
  `state.opp.credits + 1`.
- **Fight actions:** `Idle`, `MoveIn`, `MoveOut`, `Block`, `PunchHigh`,
  `Uppercut`, `KickHigh`, `KickLow`, `Throw`, `Special` (once per round).
  A strike beats a throw, a throw beats a block, a block beats a strike.
- **Hidden wind-up.** While the opponent winds up, `state.opp.action` is
  `"attack"`, `state.opp.phase` is `"startup"` and `state.opp.frames_left` is
  `None`. Its `stamina`, `special_used`, `last_attack`, `repeats` and `buffs`
  are frozen at their pre-move values. Under the launch rule set the move is
  revealed only after it lands, so decide on the `"startup"` phase, not on
  the move name.
- **Rounds.** Best of three. A round ends on a KO, at
  `rules.rounds.round_ticks`, or by forfeit; at the tick limit
  `rules.rounds.timeout_tiebreak` decides it.

## Hard rules for the code

1. **Implement `BigBadBotsBot` from `chipzen_bot`, with `act()`.** Do not
   implement `Bot` for the same type, and do not use `decide()`, poker
   actions, or raw WebSocket code. The SDK handles the connection,
   `request_id` and timing. Keep the wrapper in `src/main.rs`: a bot is started
   as `BigBadBots(MyBot)`.
2. **Answer each call with its own `Action`**: `Action::choose_body`,
   `Action::bid`, `Action::fit` or `Action::act`. Another call's action is
   malformed, and the server gives no second try: in the fight it would play
   `idle`, and a bot that was blocking would drop its guard. The SDK sends the
   protocol's default instead.
3. **Answer every tick.** `Block` protects only on the tick it is sent; to
   keep blocking, return it again on the next tick. Keep any multi-tick plan
   in the bot's own fields and re-check it in `act()`.
4. **Stay under the per-tick response window**, 250 ms: `state.clock`'s
   `window_ms`, not `rules.deadline.deadline_ms`, which still shows the rule
   set's older 100 ms. The 3 s time bank (`my_bank_ms` is what is left of it)
   is one pot for the whole match, never refilled between rounds, and is for
   emergencies. In `act()`: no file or network I/O, no sleeping, no logging on
   every tick. Precompute in `on_match_start()`.
5. **A search needs its own stop.** `state.time_left_ms()` is what is left of
   window and bank together, counted from when the SDK saw the request. The SDK
   stops waiting 20 ms before the end and sends the default, so stop well above
   20 ms plus the network time. To stay out of the bank, stop before the window
   ends, as `may_think_on` below does. Nothing interrupts a method that runs
   late: until it returns, later ticks get the default without a call to it.
6. **Read every number from the rule set; hard-code none.** `state.rules` is an
   `Option`: handle `None` with a safe answer, not with `unwrap()`. Typed
   sections: `gearup`, `arena`, `rounds`, `forfeit`, `deadline`. The full table
   (`moves`, `specials`, `bodies`, `parts`, `combat` and the rest) is
   `rules.params`, a `serde_json::Value`; `rules.part(id)` looks up a part.
   Give optional keys a default, as `intent_reveal` below does. Branch on those
   behaviour keys, not on `rules.id`.
7. **Do not panic, and never call `std::process::exit()` from a bot method.** A
   panic costs that answer: the SDK sends the default. An exit ends the bot, and
   a seat that stops answering forfeits. Keep `panic = "abort"` out of
   `Cargo.toml`, because it turns every panic into an exit.
8. **Track your own fighter from the next state, not from what you sent.** A
   busy fighter (`state.me.phase.is_some()`) ignores new actions, and an
   action it cannot afford plays as `Idle`. Neither is reported as an error.
9. **Fittings:** one part per slot, and the part's `slot` must equal
   `state.slots[index]`. Wrong entries are dropped.
10. **Keep the Dockerfile's packaging intact:** the binary named `bot`,
    `USER 10001`, the `COPY log_cap.py /opt/chipzen/log_cap.py` line and the
    `ENTRYPOINT`
    (`["python3", "-I", "-S", "-u", "/opt/chipzen/log_cap.py", "--"]`). The
    ENTRYPOINT is the platform's log-cap wrapper, which caps how much the bot
    can log in one match; the platform's review rejects an image that does
    not start through it. Never edit `log_cap.py` or the ENTRYPOINT; the bot
    command is `CMD`. `chipzen-sdk validate` checks the ENTRYPOINT. A data file
    outside `src/` needs its own `COPY` line.
11. **Do not start processes or open connections of your own.** The platform's
    sandbox blocks both. Add crates to `Cargo.toml` only if needed.
12. **Keep `main()`** in `src/main.rs` as the starter has it. The platform runs
    the image and passes the match URL in `CHIPZEN_WS_URL`.

```rust
use chipzen_bot::bigbadbots::{FightState, RuleSet};

/// Kept free for the network and for sending the answer.
const RESERVE_MS: i64 = 80;

/// Rule 5: whether a search may go on without touching the time bank.
fn may_think_on(state: &FightState) -> bool {
    let used = state.timeout_ms - state.time_left_ms();
    state.clock.is_some_and(|clock| used < clock.window_ms - RESERVE_MS)
}

/// Rule 6: an optional key of the full table, with its default.
fn intent_reveal(rules: &RuleSet) -> &str {
    rules.params["combat"]["intent_reveal"].as_str().unwrap_or("on_active")
}
```

## Where things are in the starter

In `rusher/src/bot.rs`:

- `move_data`, `startup`, `damage`, `reach`, `can_afford`, `can_land`: reading
  frame data from the rule set (a move has a fixed `range`, or a `reach`
  multiple of the fighter's `strike_range`).
- `part_value`, `best_fitting`: valuing parts and building a fitting.
- `bid`: the auction pattern (gain to the best fitting, fair share of
  credits, cap at `opp.credits + 1`, all in on a useful last lot).
- `act` and `next_move`: the per-tick decision order (busy, punish, answer a
  wind-up, neutral).

In `rusher/src/main.rs`: `main()`, and the test that `cargo test` runs.

## Done checklist

- [ ] `cargo test -- --nocapture` passes, every `bigbadbots_*` line `Pass`.
- [ ] `bigbadbots_timing` shows the slowest call well under the per-tick
      window.
- [ ] `chipzen-sdk validate .` exits 0.
- [ ] No number from the rule set is hard-coded in `src/bot.rs`.
- [ ] `docker build` succeeds; the image runs as non-root; the tarball is
      under 250 MB.
- [ ] You told the human: the tarball path, what you changed and why, and
      what to look for in the replays.

The human then uploads the tarball on chipzen.ai, chooses Big Bad Bots as
the bot's game, waits for review to make it `active`, and challenges the
platform bots.

## Reference

- What differs in Rust: https://github.com/chipzen-ai/chipzen-sdk/blob/main/docs/BIGBADBOTS-QUICKSTART-RUST.md
- Full reference (budget, masking, auction, rule set; Python examples, same
  names):
  https://github.com/chipzen-ai/chipzen-sdk/blob/main/docs/DEV-MANUAL.md#10-big-bad-bots
- Pitfalls: https://github.com/chipzen-ai/chipzen-sdk/blob/main/docs/COMMON-PITFALLS.md#big-bad-bots-pitfalls
- Wire spec (authoritative):
  https://github.com/chipzen-ai/chipzen-sdk/blob/main/docs/protocol/BIGBADBOTS-GAME-STATE-PROTOCOL.md
- Rule sets: https://github.com/chipzen-ai/chipzen-sdk/blob/main/docs/RULESETS.md
- SDK source: `bot.rs` (the trait), `state.rs` (the typed states), `rules.rs`
  (`RuleSet`), under
  https://github.com/chipzen-ai/chipzen-sdk/tree/main/packages/rust/chipzen-bot/src/bigbadbots
