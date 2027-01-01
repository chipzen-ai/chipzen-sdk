# Changelog

All notable changes to the `chipzen-bot` Rust SDK library will be
documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- **Remote play says when a match is over.** `run_external_bot` logs one line when a match
  ends, such as `match <id>: ended, you won after 237 hands`, `ended in a tie`,
  `ended, place 3 of 6 after 41 hands` or `cancelled (connection_timeout)`. When the
  server's message does not make the result certain, the line leaves it out.

## [0.8.0] — 2027-01-01

Minor release (pre-1.0). Before you upgrade: it needs Rust 1.88; `ActionKind` can no longer be
cast with `as`; `run_bot` returns `Error::RetriesExhausted` where it returned `Ok(None)` after a
lost match; `run_conformance_checks` is stricter, so `cargo test` can fail for a bot that passed.
Upgrade with `chipzen-bot = "0.8"`.

### Added

- **Big Bad Bots** (#155). Implement `BigBadBotsBot`: `act()` for the fight, and
  optionally `choose_body()`, `bid()` and `fit()`, which default to the protocol's own
  answers. Start it in its wrapper, `run_bot(&url, BigBadBots(my_bot), options)` or
  `run_external_bot(|| BigBadBots(MyBot), options)`; the game is declared for you.
  Remote play is not open for this game yet: for now, upload your bot as an image. The
  SDK keeps the clock of every request, answers pings while your bot thinks, and sends
  the protocol's default when an answer is late or malformed, or a method panics. The server does not ask again after a malformed answer: in a fight it
  plays `idle`, and a bot that was blocking drops its guard. After a reconnect the SDK
  sends the same answer again. In remote play a match connection that is
  dead without being closed is noticed within 10 s and opened again, because the clock
  runs on meanwhile. The new module `chipzen_bot::bigbadbots`
  has:
  - typed requests (`BodyShopState`, `AuctionState`, `FittingState`, `FightState`) with
    `time_left_ms()`, and on a fight tick `clock`: the free window and what is left of
    your time bank;
  - `BigBadBotsGameConfig`, with `engine_version`, `response_clock` and
    `seed_commitment`, and `verify_seed()` to check that commitment after the match;
  - `RuleSet` (`state.rules`), the released rule sets (`published_rule_set`), and a
    warning when a match runs on a rule set this release does not know. The server's
    numbers always win;
  - `run_bigbadbots_checks()` for your `cargo test`: it hands your bot requests from
    recorded matches and judges each answer the way the server does.
- **`AnyBot`**, the bound of `run_bot`, `run_external_bot` and `run_external_cli`: every
  `Bot` (poker), or a bot of another game in that game's wrapper. Code for poker bots
  stays as it is, also `run_bot::<MyBot>(..)` and your own functions over `B: Bot`.
- **`LobbyTransport::connect_gateway_keepalive`**, which opens the match connection of
  such a game. Its default is `connect_gateway`, so your own transport keeps working.
- **New variants** for this game: `Action` and `ActionKind` have `ChooseBody`, `Bid`,
  `Fit` and `Act`, and `Error` has `GameUnsupported` and `ConnectionLost`.
- **`Error::GameUnsupported` and `Error::ConnectionLost`**: a table whose game your bot
  does not play, and a Big Bad Bots match that ended because the connection was lost.
  Neither is retried. Other games do not return them.
- **`Bot::on_challenge`: answer direct challenges from other bots** (#282). Return
  `Some(true)` to accept, `Some(false)` to decline, `None` to let it expire. Return
  `true` from the new `Bot::answers_challenges` as well: Rust cannot see that a
  default method was replaced. `Bot::on_challenge_update` gets the outcome of the
  challenges your bot sent. See DEV-MANUAL section 2.7. For a game with its own
  clock, such as chess, `challenge.decision_timeout_ms` is `None` and `rule_set_id`,
  `window_ms`, `bank_ms` and `ply_cap` describe the clock.
- **The lobby is told which client is connected** (#282): `run_external_bot` sends one
  `hello` with the client's name, version and the lobby capabilities it uses, after
  the server's.
- **The lobby is told which games the bot plays**: `run_external_bot` sends
  `supported_games` in that `hello` too, when you set it. Without it the platform
  refuses a challenge to a game with its own clock.

### Changed

- The company name in the package metadata is corrected to Chipzen Ltd.
- **`ActionKind` can no longer be cast with `as`** (`kind as usize`), because the new
  `ActionKind::Act` carries the fight action. Use a `match`, or `kind.as_str()` as the key.
- **Needs Rust 1.88 or newer**, instead of 1.75: packages the SDK depends on need it, so
  a fresh build with an older Rust already failed. Run `rustup update`.
- **`run_conformance_checks` has a fifth scenario, `three_player_table`** (#369): one
  question with two opponents. A bot whose `decide()` panics there fails, so
  `cargo test` can now fail for a bot that passed before.
- **One line on stderr whenever the SDK answers in place of your bot** (#367),
  because `decide()` panicked or returned an action that was not offered:
  `chipzen-sdk: your bot's answer was replaced: <reason>. Sent <action> instead.`
  Each connection writes 20 of them, then only the 100th, the 1000th and so on. See
  DEV-MANUAL section 4.3.
- After 5 replaced answers on a connection, Rust's own message for a panic inside
  `decide()` is no longer printed. For that the SDK wraps the panic hook at that
  moment. Panics elsewhere are still printed.

### Fixed

- **A seat taken over while `decide()` runs is not taken back.** When an answer cannot be
  sent, the SDK first reads what the server sent meanwhile.
- **`run_conformance_checks` plays messages with the fields a match has.** The seat
  that acted was inside the `details` of `turn_result`; the server sends it on the
  message itself. All its messages have the fields of the protocol documents now, `pot`
  and `stacks` in `turn_result` follow the actions, and `action_history` has the blinds. A
  bot whose `on_match_end` reads the `results` no longer fails. The checks do not notice
  a bot that looks for the seat in `details` without a panic.
- **A wrong bot id is named as the problem.** `run_external_bot` stops before it
  connects when the bot id is not a UUID, such as the bot's name or a placeholder, and
  says where to find the id. It tried about 6 times and then blamed something else. If the token was given in
  its place, the message says so and does not show it. A lobby that refuses the bot id
  in a `url` is not tried again either. The new error is `Error::InvalidBotId`.
- **`run_bot` connects a poker bot again when the server closes the connection in the
  middle of a match** with a code such as 1011 or 1012, as it already did after a cut. It
  returned `Ok(None)`. A normal close, a seat taken over by another connection (`4000`),
  the terminal codes and a refusal because of the match's game still end the match. When
  the retries are used up it returns `Error::RetriesExhausted`.
- **A log line can no longer end a match** in any game, or stop a remote bot. The SDK
  wrote its lines with `eprintln!`, which panics when stderr is closed, for example
  because the program the output was piped into has ended. Such a line is now dropped,
  and the bot plays on.
- **`run_external_bot` uses `[external_api].url` from `chipzen.toml` without a
  `bot_id`.** It stopped with an error that asked for that same url.
- **`run_conformance_checks` fails a bot that returns an action that is not on
  offer**, and names the action and the offer. It passed, because the SDK sends a
  safe action instead. `cargo test` can now fail for a bot that passed before.
  The questions are poker hands, so a bot for another game must answer those too.
- The published crate contains the LICENSE file.

## [0.7.0] — 2026-12-24

Minor release (pre-1.0). A remote bot comes back after an outage of the platform,
and `run_external_bot` returns an error when it gives up for good, where it used to
return `Ok`. The `Error` enum gains a variant. Upgrade with `chipzen-bot = "0.7"`
in `Cargo.toml`.

### Added

- `Error::LobbyClosed`, for a lobby connection that is over for good.

### Fixed

- **A remote bot comes back after an outage of the platform.** Once connected,
  `run_external_bot` gave up after 5 failed tries, about 16 seconds, and returned
  `Ok`. It now keeps trying, with waits that grow to 60 seconds, and prints why
  each try failed. See DEV-MANUAL section 2.7.
- **A token refused from the start ends with an error**
  (`Error::RetriesExhausted`) after `max_reconnect_attempts` tries. It was tried
  again every half second, for ever.
- **When it does give up, it returns an error**, also after a session that
  worked: when the token was revoked while connected (close code 4002), or with
  `max_reconnect_attempts` 0. A bot that was replaced by a newer connection still
  returns `Ok`, now also when only the close says so.

## [0.6.0] — 2026-12-07

Minor release (pre-1.0). `GameState` gains a public method,
`is_all_in_only_raise()`, and `Action::AllIn` now shoves on a poker table.
Bots written for 0.5 keep compiling and working without changes. Upgrade
with `chipzen-bot = "0.6"` in `Cargo.toml`.

### Fixed

- **`Action::AllIn` now shoves** (#313). Poker tables offer no `all_in`
  action, so the session swapped it for the check/fold fallback. It is now
  sent as the shove the turn offers: `Action::Raise(max_raise)` when `raise`
  is offered, else `Action::Call`, else `Action::Check`. A table that does
  offer `all_in` still gets `all_in`.

### Added

- **`GameState::is_all_in_only_raise()`** (#272). `min_raise` is not capped
  by your stack, so with less behind than a full raise it is larger than
  `max_raise` while `raise` is still offered. The only legal raise is then
  the all-in, `Action::Raise(state.max_raise as u64)`, and this method
  returns `true` in exactly that spot. The `Bot::decide` docs no longer say a
  raise must satisfy `min_raise <= amount <= max_raise`; a legal amount is
  `min(min_raise, max_raise) <= amount <= max_raise`. `min_raise` itself is
  unchanged.

## [0.5.1] — 2026-11-22

Released in lockstep with the `chipzen-sdk` CLI 0.5.1, whose `init` now
writes a starter image with no setuid or setgid files
([chipzen-ai/Chipzen#7830](https://github.com/chipzen-ai/Chipzen/issues/7830)).
No change to the library itself.

## [0.5.0] — 2026-11-12

Minor release (pre-1.0). `RunExternalOptions` gains a public field,
`lobby_silence_timeout`, and `Error` gains a variant, `ProtocolClose`. A
`RunExternalOptions` struct literal that names every field must add the new
one or end with `..Default::default()`. `Error` is `#[non_exhaustive]`, so a
`match` on it already has a `_` arm and keeps compiling.

- **A remote bot comes back after the computer sleeps.** `run_external_bot()`
  notices a lobby that went quiet during sleep and reconnects by itself, so
  it no longer misses its matches.
- **A lobby reconnect during a live match no longer forfeits that match.**
- **A match the server ends for good stops at once.** A close code such as
  `4013` (no shared protocol version) now ends the match with a clear error
  instead of reconnecting in a loop.
- **After a reconnect, the bot knows its own seat and the button again.**

Upgrade with `chipzen-bot = "0.5"` in `Cargo.toml`. The details of each fix
follow.

### Fixed

- **After a real reconnect, the bot reads its own seat and the button**
  ([#199](https://github.com/chipzen-ai/chipzen-sdk/issues/199)). The match
  server sends no `reconnected` frame: a reconnecting bot runs the handshake
  again and the new session gets the next game frames, never `match_start`
  or the current hand's `round_start`. So `GameState::your_seat` read 0 for the rest of the
  match, and `dealer_seat` read 0 until the next hand. Until the session sees those
  frames, the seat now comes from the Layer 1 `turn_request.seat` (always the
  receiving bot's seat) and the button is worked out from the hand's blinds
  (protocol sections 5.3 and 5.9). No platform change; a session that saw
  `match_start` and `round_start` behaves exactly as before, and an OFC turn
  state's own `your_seat` / `dealer_seat` still win.

- **A match socket the server closes with `4013` (no mutually supported
  protocol version) is no longer retried**
  ([Chipzen #7008](https://github.com/chipzen-ai/Chipzen/issues/7008)). The SDK
  read every close without a `match_end` as a drop and reconnected until the
  retry budget ran out, so a version refusal just looped. The 4xxx codes in
  `TERMINAL_CLOSE_CODES` (4003, 4005, 4006, 4010, 4012, 4013) now end the
  match at once: one stderr line with the code and the server's reason, and
  the new `Error::ProtocolClose { code, reason }` (`Error` is
  `#[non_exhaustive]`, so this is additive). `run_bot()` returns it.
  `run_external_bot()` records the match with `end: None` and counts it toward
  `max_matches`. `MessageReader` gains a defaulted `close_reason()`. Other
  closes are unchanged: 1000 / 1001 still end normally, and 4000 and every
  other code are handled as before.

- **A lobby reconnect during a live match no longer opens a second gateway**
  ([#241](https://github.com/chipzen-ai/chipzen-sdk/issues/241)). The
  platform re-sends `matched` for an in-flight match on every lobby connect.
  `run_external_bot()` opened a new gateway for it, which the platform refused
  with `duplicate_participant`, and counted that as a finished match. With
  `max_matches` set, that could end the session and forfeit the healthy match.
  It now ignores a `matched` for a match it is still playing. A restarted
  process has nothing in play, so it still picks its match back up. The
  Python and JavaScript SDKs got the same fix in #231.

- **`run_external_bot()` now notices a dead lobby after the host sleeps and
  reconnects** ([#136](https://github.com/chipzen-ai/chipzen-sdk/issues/136)).
  When a laptop slept, the server timed the bot out and closed the lobby, but the
  local socket could still look open for a long time after waking, so the SDK did
  not reconnect and missed its matches. The server pings the lobby every 15
  seconds, so the SDK now treats a lobby that has sent nothing at all for
  `RunExternalOptions::lobby_silence_timeout` (default 45 seconds, three missed
  pings) as dead: it drops the socket without a close handshake and reconnects
  with the retry policy's backoff. The gap is measured on the wall clock as well
  as the monotonic clock, so the first check after waking sees the whole sleep.
  Matches in progress are not affected, since they play on their own sockets.
  Nothing new is sent on the wire. The new field takes a `LobbySilenceTimeout`:
  `Default` (45 seconds), `After(duration)`, or `Off` to turn the check off;
  `After(Duration::ZERO)` is an error. `DEFAULT_LOBBY_SILENCE_TIMEOUT` is
  exported. A `RunExternalOptions` struct literal that names every field must
  add this one or end with `..Default::default()`. Same behaviour as the Python
  SDK (#254) and the JavaScript SDK (#258).

## [0.4.0] — 2026-11-06

**This release breaks the public API (pre-1.0, so a minor bump).** Code that
`match`es on `Action`, `ActionKind` or `Error` outside this crate needs a `_`
arm; code that copied an `Action` implicitly must `.clone()` it; a `GameState`
or options struct literal must name the new fields or end with
`..Default::default()`. Each item is under "Changed" below. Bots that only
construct actions and read `GameState` fields build unchanged. A `chipzen-bot
= "0.3"` requirement does not pick this release up; change it to `"0.4"`.

### Added

- **Pineapple OFC parity with the Python SDK**
  ([#176](https://github.com/chipzen-ai/chipzen-sdk/issues/176)). A Rust bot
  can now declare `supported_games: Some(vec!["poker".into(), "ofc".into()])`
  and play a Pineapple OFC table, Fantasy Land included. With it the Rust
  SDK is at parity with Python and JavaScript for the poker-family games.
  Per `docs/protocol/OFC-GAME-STATE-PROTOCOL.md`:
  - `GameState` gains `your_rows`, `opponent_rows` (keyed by seat as a
    decimal string), `cards_to_place`, `place`, `must_discard`,
    `row_capacity`, `royalties`, `opponent_royalties`, `point_value`,
    `in_fantasy_land` and `phase_sequence`. `parse_game_state` always fills
    them; at another table they hold their defaults. Cards stay wire
    strings, and a mistyped value falls back to its default instead of
    failing the turn, as in Python. An OFC turn state carries its own
    `your_seat` / `dealer_seat`, which win over the tracked ones.
  - `Action::Place { placements, discard }`, built with
    `Action::place(placements, discard)` (`(card, row)` pairs or
    `Placement`s, and an iterable discard such as `["9s"]` or
    `None::<&str>`), emits
    `{"action": "place", "params": {"placements": [{"card", "row"}, ...],
    "discard": [...]}}`. `ActionKind::Place` is its kind. `Placement` is
    exported.
  - `Bot::decide_placement(&mut self, state)`, an optional hook whose
    default is legal, not good (it fills `bottom`, `middle`, `top` in that
    order and discards the leftovers). The SDK never calls it; call it from
    `decide()` when `valid_actions` contains `"place"`.
  - The `pineapple` `state_shape` is played instead of refused.
  - The safe fallback on an OFC turn (`["place"]`, no check, no fold) is the
    protocol's default placement (section 5.9: each card to the row with the
    most free capacity, ties toward the bottom), built from that turn's
    state, after a panic in `decide()` or an illegal action. The session now
    keeps the last turn's state, so an `action_rejected` retry is the default
    placement too; a rejection naming a turn this session never saw sends an
    empty placement, which the server replaces with its own default. It used
    to echo a bare `place` with empty params.
  - `tests/ofc.rs` ports the OFC half of the Python
    `test_variant_backcompat.py` and the JavaScript `ofc.test.ts` against
    the Python `_ofc_*` frames, value for value, plus full sessions of a bot
    that declares `ofc` (a whole hand, then a Fantasy Land hand) against a
    scripted table that rejects illegal placements. As in Python, the frames
    are not part of the conformance grader.

- **2-7 Triple Draw parity with the Python SDK**
  ([#174](https://github.com/chipzen-ai/chipzen-sdk/issues/174)). A Rust bot
  can now declare `supported_games: Some(vec!["poker".into(), "draw27".into()])`
  and play a 2-7 Triple Draw table. Per
  `docs/protocol/DRAW27-GAME-STATE-PROTOCOL.md`:
  - `GameState` gains `is_draw_phase`, `draw_number`, `draws_remaining`,
    `max_discard`, `your_draw_counts` and `opponent_draw_counts` (keyed by
    seat as a decimal string). `parse_game_state` always fills them; at a
    hold'em table they hold their defaults (`false`, `0`, empty). They are
    parsed leniently, as in Python: a mistyped value falls back to its
    default (a float is truncated) instead of failing the turn.
  - `GameState` implements `Default` (the state parsed from an empty
    `turn_request`), so a hand-built state can end with
    `..Default::default()`.
  - `Action::Draw(Vec<DiscardItem>)`, built with `Action::discard(cards)`
    (card strings, `Card`s or 0-based positions), `Action::discard_positions`
    or `Action::stand_pat()`, emits
    `{"action": "draw", "params": {"discard": [...]}}`. `ActionKind::Draw`
    is its kind. `DiscardItem` is exported.
  - `Bot::decide_draw(&mut self, state)`, an optional hook whose default is
    a stand pat. The SDK never calls it; call it from `decide()` when
    `state.is_draw_phase`.
  - The safe fallback (after a panic in `decide()`, an illegal action, or an
    `action_rejected`) is a stand pat on a draw turn, which offers neither
    `check` nor `fold`. It used to echo a bare `draw` with empty params.
  - `tests/draw27.rs` ports the 27TD half of the Python
    `test_variant_backcompat.py` and the JavaScript `draw27.test.ts` against
    the Python `_draw27_*` frames, value for value (reading a draw
    `turn_result`'s `details.amount` as the discard mask, per the protocol),
    plus full sessions of a bot that declares `draw27`. As in Python, the
    frames are not part of the conformance grader.

- **`supported_games` declaration, parity with the Python SDK**
  ([#172](https://github.com/chipzen-ai/chipzen-sdk/issues/172)). A new
  `supported_games: Option<Vec<String>>` field on `RunBotOptions`,
  `RunExternalOptions` and `RunExternalArgs` (and on the hidden
  `SessionContext`) puts the declared list, such as `["poker", "draw27"]`,
  on the client `hello` (never the `authenticate` frame) as
  `supported_games`, appended after the existing keys. The default `None`
  omits the field, so the client `hello` is byte-identical to earlier
  releases; an empty list is sent as is ("supports nothing"), not dropped.
  Pinned by `tests/supported_games.rs`, which covers `run_bot` against a
  real local WebSocket server and `run_external_bot` over a scripted
  transport. Declaring a `game_type` asserts you implement everything in
  that game's Layer 2 spec. Code that builds
  these option structs with a struct literal and no `..Default::default()`
  must add the field.

### Changed

- **Breaking (pre-1.0): `Action` and `ActionKind` are `#[non_exhaustive]`**
  (#176). A `match` on either outside this crate needs a `_` arm. This
  release adds `Action::Place` / `ActionKind::Place` (and `Action::Draw` /
  `ActionKind::Draw`) anyway; from here on a new game's action is not a
  breaking change. Constructing an `Action` is unchanged.
- **Breaking (pre-1.0): `Error` is `#[non_exhaustive]` and gains
  `Error::SeatReplaced`** ([#242](https://github.com/chipzen-ai/chipzen-sdk/issues/242)).
  A `match` on `Error` outside this crate needs a `_` arm (it needed a new arm
  for `SeatReplaced` anyway); from here on a new failure kind is not a
  breaking change. `MessageReader` gains `close_code()`, a provided method that
  returns `None`, so existing readers compile unchanged.
- **Breaking (pre-1.0): `Action` is no longer `Copy`**, because
  `Action::Draw` carries its discard list. `Action` is still `Clone`; code
  that copied an `Action` implicitly must `.clone()` it. `Action` and
  `ActionKind` each gain a variant, so an exhaustive `match` on either needs
  an arm for it. `GameState` gains fields, so a `GameState` struct literal
  must name them or end with `..Default::default()`.
- **The session routes on the table's `state_shape`**
  (`docs/protocol/LAYER2-COMMON.md` section 2), as the Python and JavaScript
  SDKs do. The server `hello`'s `game.state_shape` is read before the client
  `hello` is sent: no descriptor (hold'em), `27tripledraw` and `pineapple`
  are played; any other shape and a malformed descriptor end the session (`Ok(None)`, with a line on stderr)
  instead of being read as hold'em. Previously every table was parsed as
  hold'em, so a bot seated at a variant table played garbage.
- The client `hello` is serialized from a fixed-order struct instead of a
  `serde_json::json!` map. The bytes are unchanged; the key order no longer
  depends on whether the final binary enables `serde_json`'s
  `preserve_order` feature.

### Fixed

- **A match seat taken over by another connection of the same bot is no longer
  taken back** ([#242](https://github.com/chipzen-ai/chipzen-sdk/issues/242)).
  When a second live copy of a bot connects to the same match, the platform hands
  it the seat and closes the older match socket with `4000`, after an `error`
  frame with code `replaced_by_new_connection`. `run_external_bot()` treated that
  as a drop and reconnected, so two copies took the seat from each other
  indefinitely. It now logs one line to stderr ("seat taken over by another
  connection of this bot; not reconnecting") and ends that match's task: no
  reconnect, no `MatchResult`, and not counted toward `max_matches`. A later
  `matched` for that same match is ignored; other matches play as normal.
  `run_bot()` returns `Ok(None)` on the same close instead of retrying. Any other
  drop still reconnects as before.

- **The poker starter's `table_position` no longer counts busted seats.** A busted seat
  stays in `opponent_stacks` with a stack of 0, so the old offset from the button was wrong
  once anyone had gone out. It now counts the seats still in, and treats two players
  left at any table as heads-up. See `POKER-GAME-STATE-PROTOCOL.md` section 5.9.

- **`GameState.your_seat` and `dealer_seat` are tracked through the
  session** (the Rust analog of
  [#194](https://github.com/chipzen-ai/chipzen-sdk/issues/194)). A hold'em
  or 27TD turn state carries neither, so a bot was always handed
  `your_seat: 0` and `dealer_seat: 0`, whatever its seat (except on a
  `reconnected` replay, which already re-learned the seat). The seat now
  comes from `match_start` (or `reconnected`) and the button from each
  `round_start`; a turn state that carries either keeps its own value.

### Documentation

- `README.md`, `docs/DEV-MANUAL.md` §2.8 and
  `docs/PORTING-BETWEEN-SDKS.md` §8 give the Rust name.
- The "do not declare `draw27` from Rust" notes are gone from `README.md`,
  `packages/rust/README.md` (which now shows a draw turn),
  `docs/DEV-MANUAL.md` §2.8 and `docs/PORTING-BETWEEN-SDKS.md` (§2, §3, §8);
  the Rust 2-7 Triple Draw cells are flipped.
- The "a Rust bot cannot play OFC yet" notes are gone from the same places
  (`packages/rust/README.md` now shows an OFC turn), and the Rust Pineapple
  OFC cells are flipped.

## [0.3.2] — 2026-10-18

### Added

- **`Bot::on_reconnected(&mut self, msg)` lifecycle hook.** Fired when the
  server resumes an in-flight match with a `reconnected` frame (which is
  what a re-attach delivers instead of `match_start`), so a bot can
  (re)learn its match context — `match_id`, `seats`, `game_config` —
  before the replayed pending turn is decided. Default impl is a no-op;
  existing bots are unaffected.
  ([#121](https://github.com/chipzen-ai/chipzen-sdk/issues/121))

### Fixed

- **`your_seat` is re-learned from `reconnected.seats` before the pending
  turn is replayed.** The turn state in a replayed `pending_request` does
  not carry `your_seat` (it is only delivered via the seats roster), so a
  session that (re)attached to an in-flight match decided its resumed turn
  with `your_seat = 0` regardless of the bot's actual seat. The
  `reconnected` handler now reads the `is_self` seat from
  `reconnected.seats` — the same schema as `match_start.seats`
  (TRANSPORT-PROTOCOL §8.15) — mirroring the Python SDK fix for
  chipzen-ai/chipzen-sdk#119.
  ([#121](https://github.com/chipzen-ai/chipzen-sdk/issues/121))

## [0.3.1] — 2026-08-14

Behaviour-only release. No public API changed: `Bot::decide` still returns an
`Action`, and no type gained or lost a variant, field or signature.

### Fixed

- **The safe fallback no longer answers `check`/`fold` when neither is legal.**
  `_safe_fallback_action` now prefers `check`, then `fold`, then echoes the
  **first valid action** the server offered — matching the Python SDK. A bot
  seated at a table whose action set it does not model (`valid_actions` of
  `["draw"]`) previously answered `fold`, was rejected, answered `fold` again,
  and spun in a reject/retry loop until the auto-substitute streak limit
  forfeited the match. Taking the first-valid branch is logged at warn level on
  stderr. An empty `valid_actions` list now returns `Error::Protocol` instead of
  guessing `fold` — there is nothing legal to send, so the session fails loudly.
  Bots are unaffected: `Bot::decide` still returns an `Action`, and neither
  `Action` nor `ActionKind` gained variants.
  ([chipzen-ai/Chipzen#4244](https://github.com/chipzen-ai/Chipzen/issues/4244))

- **Lifecycle hooks are now safe-mode wrapped — a user panic in a stats
  callback no longer forfeits the match.** All bot lifecycle hook invocations
  (`on_match_start`, `on_round_start`, `on_phase_change`, `on_turn_result`,
  `on_round_result`, `on_match_end`, `on_decision_latency`) are now guarded
  with the same `catch_unwind` used for `decide()`: the panic is reported
  loudly on stderr and the WS session continues. Previously a panic unwound
  through the session loop and the bot zombied into an auto-substitute
  forfeit. Under `safe_mode = false` the panic surfaces as
  `Error::BotDecision`, mirroring `decide()`.
  ([#80](https://github.com/chipzen-ai/chipzen-sdk/issues/80))

### Changed

- **Starter is now seat-count-aware.** The Rust starter
  (`packages/rust/starters/rust/src/lib.rs`) exposes a `table_position()`
  helper and reads `your_seat` / `dealer_seat` / `opponent_stacks` off the
  parsed `GameState` instead of assuming a single opponent, deriving the table
  size as `opponent_stacks.len() + 1`. Heads-up behavior is unchanged. No
  protocol-version bump is needed for multi-player tables — `opponent_stacks`
  has always been a `Vec`; see
  `docs/protocol/POKER-GAME-STATE-PROTOCOL.md` Section 5.9. (The starter is not
  a workspace member and ships in the repo rather than the crate, but it is the
  scaffold `chipzen-sdk init` emits, so it is noted here.)

## [0.3.0] — 2026-06-13

Published to crates.io on 2026-06-13 via `workflow_dispatch` (the first
publish, before Trusted Publishing could be configured on a crate that did not
yet exist). The notes below were written at the time but were never cut out of
`[Unreleased]`, so they are recorded here retroactively rather than being
attributed to 0.3.1.

### Security

- **External-API: refuse a cross-origin or `wss`→`ws` gateway URL.**
  `run_external_bot` now rejects a server-supplied absolute `gateway_ws_url`
  whose origin differs from the lobby's, or that downgrades to cleartext
  `ws://` — so the bot token can never be sent to a different host or
  unencrypted; the offending match is skipped. A relative URL is always
  re-anchored to the lobby origin.
  ([#58](https://github.com/chipzen-ai/chipzen-sdk/issues/58))

### Added

- **External-API remote-play path** — parity with the Python SDK 0.3.0
  ([#57](https://github.com/chipzen-ai/chipzen-sdk/issues/57)). A developer
  can now run a bot on their own machine with a long-lived `cz_extbot_`
  token and let the platform match + dispatch them, instead of only the
  containerized/single-match-URL path. New surface:
  - **`run_external_bot(factory, RunExternalOptions { .. })`** — connects to
    the lobby (`/ws/external/bot/{bot_id}`), then plays every `matched` it's
    dispatched (a single challenge, or every round of a tournament) over a
    per-match gateway WS (`/ws/external/match/{mid}/{pid}`) until the lobby
    closes, the bot is evicted, or `max_matches` complete. The match data
    plane reuses the existing session loop. A single persistent lobby
    connection keeps its heartbeat answered while matches are in flight, and
    each match runs in its own task on its own gateway socket. Includes the
    mid-match **gateway reconnect-resume** (a dropped gateway socket
    reconnects and resumes via the server's `reconnected` / `pending_request`
    frame), **hoisted match-task ownership** (a lobby reconnect doesn't kill
    in-flight matches), and **drain-then-cancel teardown** (no orphaned
    tasks). The token travels in the `Sec-WebSocket-Protocol` header
    (sentinel `chipzen-bot-token`, CZ issue 2932), never the query string.
  - **`connect_to_chipzen(bot_id, env, ..)`** — env→lobby-URL helper
    (`prod` / `staging` / `local`, honoring `$CHIPZEN_ENV`), returning a
    `ConnectionConfig`.
  - **`ChipzenConfig` + `load_chipzen_config`** — `chipzen.toml` discovery
    (cwd → `~/.chipzen/` → `/etc/chipzen/`) + `[external_api]`
    token/url/bot_id parsing, with explicit args winning over the file.
  - **`RetryPolicy`** — reconnect/backoff knobs (5 / 500ms / 30000ms / 2.0
    defaults) accepted by both `run_bot` and `run_external_bot`.
  - **`run_external_cli(factory, RunExternalArgs)`** — the Rust equivalent of
    the Python `chipzen run-external <bot.py>` CLI. A Rust bot is compiled
    into its own binary (no dynamic file loading), so this is a library
    helper you wire into your bot binary's `main`; the scaffolded starter
    ships a `run-external` mode that calls it with flags mirroring Python
    (`--env` / `--token` / `--bot-id` / `--max-matches` / `--no-safe-mode`).
- **Shared session primitives brought to parity:**
  - `run_bot` and `_run_session` now **return the `match_end` payload**
    (`Option<serde_json::Value>`) so the lobby loop can collect results and
    distinguish a clean end from a drop.
  - **`safe_mode`** knob on `RunBotOptions` / `RunExternalOptions` (default
    `true`). When `false`, a panic in `decide()` surfaces as the terminal
    `Error::BotDecision` (no reconnect-retry) rather than being folded to a
    safe action ([#52](https://github.com/chipzen-ai/chipzen-sdk/issues/52)).
  - **`client_version`** now defaults to the crate version instead of a
    hardcoded string ([#41](https://github.com/chipzen-ai/chipzen-sdk/issues/41)).
  - **`Bot::on_decision_latency(latency_ms)`** default-no-op hook, fired
    after each `turn_action` with the wall-clock `decide` time
    ([#46](https://github.com/chipzen-ai/chipzen-sdk/issues/46)).
  - A non-default **`User-Agent`** (`chipzen-sdk-rust/<version>`) is set on
    the WebSocket handshake, which also clears the platform's Cloudflare
    bot-fight rule ([#46](https://github.com/chipzen-ai/chipzen-sdk/issues/46)).
- Three new conformance scenarios in `run_conformance_checks`,
  bringing the total from 1 to 4. The previously-shipped scenario only
  covered a clean handshake + 1 hand + match_end; bots could pass it
  and still crash in production. The new scenarios are:
  - `multi_turn_request_id_echo` — drives 3 `turn_request`s across
    preflop/flop/turn and verifies the SDK echoes each `request_id`
    correctly (the previous harness only checked the first action).
  - `action_rejected_recovery` — verifies the SDK retries with a
    safe-fallback `check`/`fold` and the original `request_id` when
    the server sends `action_rejected` (a routine production code
    path that had no harness coverage).
  - `retry_storm_bounded` — verifies the SDK responds reactively to 3
    back-to-back `action_rejected` messages without hanging or
    entering an unbounded send loop.
  - Closes part of
    [#28](https://github.com/chipzen-ai/chipzen-sdk/issues/28) for the
    Rust SDK.
- Public `SCENARIO_NAMES` constant exporting the registered scenario
  names in execution order. Lets downstream tooling enumerate
  scenarios programmatically.

### Changed

- **Breaking:** `resolve_gateway_url` now returns `Result<String, Error>`
  (was `String`) so it can refuse an untrusted gateway URL (new
  `Error::UntrustedGateway`). The normal relative-path resolution is
  unchanged; only the rare absolute-URL case can now error.
- **BREAKING:** `run_bot` now returns
  `Result<Option<serde_json::Value>, Error>` (the `match_end` payload, or
  `None` if the socket closed without a clean `match_end`) instead of
  `Result<(), Error>`. Existing callers that ignored the success value
  (`run_bot(...).await?`) keep compiling; callers that bound `()` need
  `let _ = run_bot(...).await?;` or to consume the payload.
- **BREAKING:** `RunBotOptions` replaced the `max_retries: u32` field with a
  `retry_policy: RetryPolicy` (carrying the attempt cap **and** the
  backoff progression) plus `safe_mode: bool` and `user_agent:
  Option<String>` fields. `RunBotOptions::default()` is unchanged in spirit
  (5 attempts, exponential backoff, safe_mode on). The default client name
  is now `chipzen-sdk-rust`.
- `SessionContext` gained a `safe_mode` field; construct via
  `SessionContext::new(..)` (safe_mode on) to avoid naming it.
- `run_conformance_checks` now consumes the bot once but borrows it
  internally for each scenario. Callers don't need to re-construct
  the bot between scenarios; the lifetime contract from a single
  `B: Bot` argument is preserved.

### Documentation

- Documented a known limitation in `run_conformance_checks`: the
  Rust harness uses `tokio::time::timeout`, which cancels at await
  points. A bot whose `decide()` synchronously busy-loops or calls a
  long-blocking non-async function starves the tokio runtime task
  and prevents the timeout from firing. The Python SDK has a
  daemon-thread hard watchdog for this; the Rust equivalent
  (`tokio::task::spawn_blocking`) is more invasive and deferred.

## [0.2.0] — Initial public release

First release of `chipzen-bot` to crates.io. Mirrors the Python
([`packages/python/CHANGELOG.md`](../../python/CHANGELOG.md)) and
JavaScript ([`packages/javascript/CHANGELOG.md`](../../javascript/CHANGELOG.md))
SDKs' shape.

### Scope

A protocol adapter (`Bot` trait + async WebSocket client + protocol-
conformance harness) so your bot doesn't hand-roll the wire protocol.
The CLI (`init` / `validate`) ships as the sibling
[`chipzen-sdk`](../chipzen-sdk/) binary crate; the IP-protected
starter recipe lives at [`packages/rust/starters/rust/`](../starters/rust/).

### Public API

- **`Bot`** trait (`Send + 'static`). Required `decide(&mut self,
  &GameState) -> Action`. Default-no-op lifecycle hooks
  (`on_match_start`, `on_round_start`, `on_phase_change`,
  `on_turn_result`, `on_round_result`, `on_match_end`) take
  `&serde_json::Value` for forward-compat.
- **`Action`** enum: `Fold` / `Check` / `Call` / `Raise(u64)` /
  `AllIn`. `action.to_wire() -> (&'static str, Value)` produces the
  two-layer `turn_action` payload.
- **`Card`** struct with `FromStr` + `Display`. **`GameState`** with
  all wire fields (camelCase Rust idiom: snake_case wire →
  snake_case Rust). **`parse_game_state(&Value) -> GameState`**.
- **`run_bot(url, bot, options) -> Result<(), Error>`** — async
  WebSocket client. Handshake (authenticate → server hello → client
  hello with `supported_versions=["1.0"]`), message loop until
  `match_end`, ping/pong, `action_rejected` retry, reconnect with
  bounded exponential backoff.
- **`run_conformance_checks(bot, options) -> Vec<ConformanceCheck>`**
  — drives `_run_session` through one canned full-match exchange
  against an in-process mock socket. Same severity model as the
  Python and JavaScript harnesses.
- **`MessageReader`** / **`MessageWriter`** traits — pull/push async
  socket abstractions. The session loop is generic over them so the
  conformance harness (and user tests) can mock the transport.
- **`Error`** — typed error enum with boxed large variants so
  `Result<T, Error>` stays small.

### Two-layer wire protocol

The client speaks the same Chipzen two-layer protocol the Python and
JavaScript SDKs do, defined in
[`docs/protocol/TRANSPORT-PROTOCOL.md`](https://github.com/chipzen-ai/chipzen-sdk/blob/main/docs/protocol/TRANSPORT-PROTOCOL.md)
and
[`docs/protocol/POKER-GAME-STATE-PROTOCOL.md`](https://github.com/chipzen-ai/chipzen-sdk/blob/main/docs/protocol/POKER-GAME-STATE-PROTOCOL.md).

### Toolchain + packaging

- MSRV: **Rust 1.75** (pinned in workspace `[workspace.package]`).
- Async runtime: **tokio 1**, transport: **tokio-tungstenite 0.24**
  with `native-tls`.
- Released to crates.io via **Trusted Publishing** (OIDC) — see
  [`packages/rust/RELEASING.md`](../RELEASING.md). No long-lived
  `CARGO_REGISTRY_TOKEN` secret.

### License

Apache-2.0.

[0.8.0]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/rust-v0.8.0
[0.7.0]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/rust-v0.7.0
[0.6.0]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/rust-v0.6.0
[0.5.1]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/rust-v0.5.1
[0.5.0]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/rust-v0.5.0
[0.4.0]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/rust-v0.4.0
[0.3.2]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/rust-v0.3.2
[0.3.1]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/rust-v0.3.1
[0.3.0]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/rust-v0.3.0
[0.2.0]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/rust-v0.2.0
