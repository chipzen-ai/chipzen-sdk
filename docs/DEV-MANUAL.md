# Chipzen Bot Developer Manual

Comprehensive reference for building, testing, debugging, and deploying bots
on the Chipzen platform. This manual is the canonical entry point for
everything beyond the one-page quickstart.

> **Looking for the 10-minute walk-through?** Start at
> [`QUICKSTART.md`](QUICKSTART.md). Come back here when you need
> real reference material: full SDK surface, Layer 1/Layer 2 protocol
> details, debugging tools, performance budgets, containerization, and
> troubleshooting.

## Table of Contents

1. [Quickstart pointer](#1-quickstart-pointer)
2. [SDK reference](#2-sdk-reference)
3. [Protocol](#3-protocol)
4. [Testing your bot](#4-testing-your-bot)
5. [Debugging a live match](#5-debugging-a-live-match)
6. [Performance](#6-performance)
7. [Containerization](#7-containerization)
8. [Platform rules](#8-platform-rules)
9. [Troubleshooting](#9-troubleshooting)
10. [Big Bad Bots](#10-big-bad-bots)
11. [Getting help](#11-getting-help)

---

## 1. Quickstart pointer

If you have not yet built your first bot, stop here and do the quickstart
first. It takes roughly 10 minutes and produces a working bot uploaded to
[chipzen.ai](https://chipzen.ai). This manual assumes you have already worked through it at
least once.

- **[`QUICKSTART.md`](QUICKSTART.md)** — build the reference
  check-fold bot, tweak one line, upload, play.

Once you understand the upload → play loop, the rest of this manual tells
you how to make the bot *good*.

---

## 2. SDK reference

The Python SDK is published as `chipzen-bot` on PyPI. The public surface is
intentionally small: one abstract base class, one `GameState` dataclass, one
`Action` dataclass, and a runner.

Source of truth for the signatures in this section is the published
`chipzen-bot` package on PyPI.

JavaScript and Rust starters under [`starters/`](../starters/) implement the
same protocol over raw WebSockets. This manual focuses on the Python SDK
because it is the reference implementation; the wire format and lifecycle
are identical across languages.

### 2.1 The three-layer conceptual model

When you build a Chipzen bot there are three distinct pieces:

```
  your underlying AI  ->  your Bot subclass  ->  the SDK runtime (WebSocket)
```

1. **The SDK runtime** (this package). Game-agnostic. Handles WebSocket
   connect, the `authenticate` + `hello` handshake, envelope parsing,
   `request_id` echoing, `ping`/`pong`, `action_rejected` retries, and
   reconnect.
2. **Your `Bot` subclass** (the "adapter"). You override `decide()` and,
   optionally, lifecycle hooks. This is normally <200 lines.
3. **Your underlying AI.** Whatever you want: hand-tuned rules, a neural
   net, CFR, LLM + search. The only contract is that `decide()` returns
   within the timeout.

### 2.2 `Bot` lifecycle hooks

Subclass `chipzen.Bot`. Every method below except `decide()` is optional and
defaults to a no-op. Signatures are quoted verbatim from the published SDK.

> The class is also exported under its historical internal name
> `chipzen.bot.ChipzenBot` — they refer to the same object. Always prefer
> `chipzen.Bot` in user code; `ChipzenBot` is kept only for backward
> compatibility with early 0.2.0 imports. If you are translating a bot
> between the Python, JavaScript, and Rust SDKs, see
> [`PORTING-BETWEEN-SDKS.md`](PORTING-BETWEEN-SDKS.md) for the per-language
> name mappings.

#### `decide(state: GameState) -> Action` — required

```python
@abstractmethod
def decide(self, state: GameState) -> Action:
    """Return your action given the current game state."""
```

Called every time the server sends a `turn_request` for your seat.

- **Return contract:** one of `Action.fold()`, `Action.check()`,
  `Action.call()`, `Action.raise_to(amount)`, `Action.all_in()`. The
  `action.action` string must be present in `state.valid_actions`
  (`Action.all_in()` is the exception: see **All-in** below); if raising,
  a legal `amount` satisfies `min(state.min_raise, state.max_raise) <=
  amount <= state.max_raise`. Both are **total bet sizes**, not
  increments above the current bet.
- **Short stacks:** `min_raise` is not capped by your stack. With less
  behind than a full raise, `min_raise > max_raise` while `raise` is still
  in `valid_actions`, and the only legal raise is the all-in:
  `Action.raise_to(state.max_raise)`. `state.is_all_in_only_raise` is
  `True` in exactly that spot (`isAllInOnlyRaise(state)` in JS,
  `state.is_all_in_only_raise()` in Rust). Do not gate raising on
  `min_raise <= max_raise`, or a short stack never shoves.
- **All-in:** poker tables do not offer an `all_in` action; a shove is
  `raise` to `max_raise`. `Action.all_in()` (`Action.allIn()` in JS,
  `Action::AllIn` in Rust) is sent as exactly that: `raise` to
  `state.max_raise` when `raise` is offered, else `call` (a call is capped
  at your stack), else `check`
  ([#313](https://github.com/chipzen-ai/chipzen-sdk/issues/313)).
- **Timeout:** you must return within `turn_timeout_ms` (announced in
  `match_start`, default 5000 ms — see §6). Exceptions are caught by the
  SDK, which sends `fold` on your behalf and logs the traceback at
  `ERROR`.
- **Re-entrancy:** `decide` is never called concurrently with itself for a
  given `Bot` instance. All SDK hooks run on the same asyncio task.

#### `on_match_start(match_info: dict) -> None`

Called once when the `match_start` message arrives.

- `match_info` is the full Layer 1 message. The most useful fields are
  `match_info["seats"]` (array of seat assignments, each with an `is_self`
  flag), and `match_info["game_config"]` — blinds, starting stack, and
  `num_players` (the seat count: 2 for heads-up, up to 6 for multi-way
  tables). Table size is chosen by the platform, so size your logic off
  `num_players` rather than assuming heads-up. Do not branch on a per-match
  hand count — the platform does not expose one.
- Typical use: initialize per-match state (opponent model, stack
  trackers, per-match Monte Carlo caches).

#### `on_round_start(message: dict) -> None`

Called at the start of every hand with the raw `round_start` message.

The default implementation parses the hole cards and delegates to
`on_hand_start`. Override `on_round_start` directly if you need the Layer 1
envelope (`round_id`, `round_number`) or the full Layer 2 `state` payload
(`deck_commitment`, per-seat `stacks`, `dealer_seat`).

```python
def on_round_start(self, message: dict) -> None:
    state = message.get("state", {}) or {}
    hand_number = int(state.get("hand_number", 0))
    hole_strs = state.get("your_hole_cards", [])
    hole_cards = [Card.from_str(c) for c in hole_strs]
    self.on_hand_start(hand_number, hole_cards)
```

#### `on_hand_start(hand_number: int, hole_cards: list[Card]) -> None`

Convenience wrapper around `on_round_start`. Override this if you only care
about the hand number and the two hole cards. Use for resetting per-hand
trackers.

#### `on_phase_change(message: dict) -> None`

Called when the flop, turn, or river is dealt (`phase_change` message). The
Layer 2 payload is `message["state"]` with `"phase"` and the current
`"board"`. Useful for triggering expensive postflop planning work
*between* your turns, not inside `decide`.

Default: no-op.

#### `on_turn_result(message: dict) -> None`

Called after every participant's action is broadcast — yours and every
opponent's. Who acted is `message["seat"]` (`message.seat` in JavaScript). `details`
has no seat. `validate` does not notice a bot that looks for it there with
`message["details"].get("seat")` or JavaScript's `message.details.seat`: they give `None`
and `undefined`, and no error. Such a bot takes its own raises for the opponent's.
The Layer 2 payload is
`message["details"]` with `action`, `amount` and `is_timeout: bool` (older
frames carry `is_timeout` at the top level instead). Use for opponent modeling, timing
analysis, or stack tracking.

Default: no-op. Note: this hook runs *before* the next `turn_request` is
dispatched, and it runs serially — see §6 for why slow `on_turn_result`
work eats into your decide budget.

#### `on_round_result(message: dict) -> None`

Called when a hand ends (`round_result` message). Default parses
`message["result"]` and delegates to `on_hand_result`. Override if you
want the full envelope or the `deck_reveal` payload for RNG verification.

#### `on_hand_result(result: dict) -> None`

Convenience wrapper. `result` is the Layer 2 `result` object: `winner_seats`
(array of ints — may be multiple on split pots), `pot`, `payouts`,
`showdown` (array of `{seat, hole_cards, hand_rank}` — present only on
showdown hands), `action_history`, `stacks` (post-payout), `deck_commitment`.

#### `on_match_end(results: dict) -> None`

Called once when the match ends. `results` is the full `match_end` message
with final standings. Good place to flush opponent-model caches or write a
summary to your bot's log.

### 2.3 `GameState`

Built from the `turn_request` message. The full definition is in
`chipzen.models` in the installed SDK:

| Field | Type | Description |
|---|---|---|
| `hand_number` | `int` | 1-indexed within the match. |
| `phase` | `str` | `"preflop"` / `"flop"` / `"turn"` / `"river"`. |
| `hole_cards` | `list[Card]` | Your two hole cards. |
| `board` | `list[Card]` | 0, 3, 4, or 5 community cards. |
| `pot` | `int` | Total chips in the pot (includes all prior bets this hand). |
| `your_stack` | `int` | Your remaining stack. |
| `opponent_stacks` | `list[int]` | Opponents' remaining stacks, ordered by seat, excluding yours. A LIST: length N-1 at an N-player table, exactly one entry in heads-up. See the multi-player note below before reading `opponent_stacks[0]`. |
| `your_seat` | `int` | 0-based. |
| `dealer_seat` | `int` | Button seat. |
| `to_call` | `int` | Chips to call. `0` means you can check. |
| `min_raise` | `int` | Minimum full raise-to (total bet): the current bet plus the last raise increment. Always sent; `valid_actions` says whether you may raise. Not capped by your stack, so it can exceed `max_raise`: then the only raise is the all-in, `amount = max_raise` (POKER-GAME-STATE-PROTOCOL section 5.4). |
| `max_raise` | `int` | Maximum raise-to: your bet this round plus your stack (your all-in). Always sent. |
| `valid_actions` | `list[str]` | Strings from `{"fold","check","call","raise"}`. There is no `all_in`: a shove is `raise` to `max_raise`. |
| `action_history` | `list[dict]` | All actions this hand, chronological, including synthetic blind/ante entries. |
| `round_id` | `str` | Layer 1 round UUID. Empty in the local test harness. |
| `request_id` | `str` | Layer 1 turn request ID. Empty in the local test harness. |

The other games add their own fields. They keep their defaults in a hold'em
match. Full definitions: [`DRAW27-GAME-STATE-PROTOCOL.md`](protocol/DRAW27-GAME-STATE-PROTOCOL.md)
and [`OFC-GAME-STATE-PROTOCOL.md`](protocol/OFC-GAME-STATE-PROTOCOL.md).

| 2-7 Triple Draw field | Type | Description |
|---|---|---|
| `is_draw_phase` | `bool` | `True` when this turn is a draw, not a bet. |
| `draw_number` | `int` | 1 to 3 in a draw round, else 0. |
| `draws_remaining` | `int` | Draw rounds still to come, the current one included. |
| `max_discard` | `int` | Most cards you may discard now (5 in a draw phase, else 0). |
| `your_draw_counts` | `list[int]` | Cards you drew in each round so far. |
| `opponent_draw_counts` | `dict[str, list[int]]` | The same per opponent, by seat number as a string. |

| Pineapple OFC field | Type | Description |
|---|---|---|
| `your_rows` | `dict[str, list[str]]` | Your cards in `top`, `middle` and `bottom`. |
| `opponent_rows` | `dict[str, dict[str, list[str]]]` | The same per opponent, by seat number as a string. |
| `cards_to_place` | `list[str]` | The cards you got this turn. |
| `place` | `int` | How many of them you must place. |
| `must_discard` | `int` | How many of them you must discard. |
| `row_capacity` | `dict[str, int]` | Free slots per row. |
| `royalties`, `opponent_royalties` | `dict` | Royalties so far, per row. |
| `point_value` | `int` | Chips one point is worth this hand. |
| `in_fantasy_land` | `bool` | Whether you play this hand in Fantasy Land. |
| `phase_sequence` | `list[str]` | The phases your seat goes through this hand. |

Chess, Fog of War and Big Bad Bots have their own state classes: see
[`CHESS-BOTS.md`](CHESS-BOTS.md) and §10.

`Card` is a `(rank, suit)` frozen dataclass; `Card.from_str("Ah")` parses
the wire format; `str(card)` renders it back.

#### Multi-player tables: a heads-up bot keeps running, but watch `opponent_stacks[0]`

The protocol is multiplayer-shaped already, so the platform can seat your bot at
a 3-6 player table with no protocol-version bump and no code change required to
keep it running. `opponent_stacks` has been a `list[int]` from day one, and the
seat fields (`your_seat`, `dealer_seat`, and `winner_seats` in results) are
already seat-indexed. The catch is behavioral, not a crash:

- **Silent-failure risk.** A bot that hardcodes `opponent_stacks[0]` does NOT
  raise at a larger table, but it reads a SINGLE neighbor's stack instead of the
  whole field. If you meant "the opponents", iterate or aggregate the list
  (`sum(...)`, `min(...)`, `max(...)`, or index by the seat you care about)
  rather than assuming exactly one opponent. Because there is no exception and no
  rejected action, this kind of bug stays invisible until you inspect results.
- **Table size.** Read it from `match_start`'s `game_config.num_players`, or
  derive it from any turn state as `len(opponent_stacks) + 1`.
- **Position.** Count your seat's offset from the button among the seats still
  in, not around the whole table: a busted seat stays in `opponent_stacks` with a
  stack of `0`. `0` is the button; with two players left, at a table of any size,
  the button is the small blind. The full taxonomy, the formula and a
  worked example live in
  [`POKER-GAME-STATE-PROTOCOL.md`](protocol/POKER-GAME-STATE-PROTOCOL.md) Section
  5.9, and the reference starters in `packages/<lang>/starters/` show the
  seat-count-aware pattern (`table_position()` plus opponent iteration).

If your strategy is genuinely heads-up only, that is fine; just gate it on
`len(opponent_stacks) == 1` rather than silently assuming it.

### 2.4 `Action`

```python
Action.fold()
Action.check()
Action.call()
Action.raise_to(amount)   # amount is total bet, not increment
Action.all_in()          # sent as raise_to(max_raise), else call, else check

Action.discard(["Ah", "Kd"])     # 2-7 Triple Draw: draw two; Action.stand_pat() keeps all five
Action.place([("Ah", "top"), ("Kd", "bottom")], discard="2c")   # Pineapple OFC
Action.move("e2e4")      # chess and Fog of War: one of state.legal_moves
```

The SDK serializes these into the two-layer wire format. `Action.all_in()`
has no wire string of its own: the SDK sends it as `raise` to `max_raise`
when `raise` is offered, else `call`, else `check`. Raise amounts are
total bets. A legal amount is `min(min_raise, max_raise) <= amount <=
max_raise`; the server clamps an amount outside that range into it rather
than rejecting it (POKER-GAME-STATE-PROTOCOL section 5.4). When
`min_raise > max_raise` (a short stack) that range is just the all-in,
`max_raise`.

### 2.5 Runner — connecting to a live server

For any language, the runner drives the whole lifecycle:

```python
import asyncio
from chipzen import Bot, GameState, Action, run_bot

class MyBot(Bot):
    def decide(self, state: GameState) -> Action:
        if "check" in state.valid_actions:
            return Action.check()
        return Action.fold()

# Containerized/uploaded bots get their match URL from the platform's executor.
asyncio.run(run_bot(
    url="ws://localhost:8001/ws/match/<match_id>/<participant_id>",
    bot=MyBot(),
    token="...",          # or ticket=...
    client_name="my-bot",
))
```

Signature (quoted from `chipzen.client.run_bot`):

```python
async def run_bot(
    url: str,
    bot: ChipzenBot,
    *,
    max_retries: int | None = None,       # cap reconnect attempts; None = use retry_policy
    retry_policy: RetryPolicy | None = None,  # default: 5 attempts, 500ms→30s backoff
    token: str | None = None,
    ticket: str | None = None,
    match_id: str | None = None,
    client_name: str = "chipzen-sdk",
    client_version: str = __version__,    # defaults to the installed SDK version
    safe_mode: bool = True,               # False: a decide() error raises (exit non-zero)
    user_agent: str | None = None,        # default: chipzen-sdk-python/<version>
) -> dict | None:                         # the match_end payload, or None on a clean drop
```

The runner handles `authenticate`, version negotiation, the envelope
sequence check, `ping`/`pong`, `action_rejected` fallback, `reconnected`
with `pending_request`, and clean exit on `match_end`.

To run a bot **remotely from your own machine** instead of uploading a
container, use `run_external_bot` — see §2.7.

### 2.6 CLI (`chipzen-sdk` / `chipzen`)

The CLI is installed under two interchangeable names (`chipzen-sdk` and
`chipzen`) with four commands:

| Command | Purpose |
|---|---|
| `chipzen-sdk init <name> [--template <template>]` | Scaffold a new bot project from a starter template. `poker` is the default, and has that name from 0.11.0. |
| `chipzen-sdk validate <path>` | Run the same checks the upload pipeline runs: size, entry point, imports, decide() timeout sniff (for a Big Bad Bots bot, the four calls against conformance fixtures, §10.8). At the end it offers to build and test the finished package too (§4.3). |
| `chipzen-sdk chess-pack <engine>` | Package your UCI chess engine into an image ready to upload. See [`CHESS-BOTS.md`](CHESS-BOTS.md#5-the-starters). |
| `chipzen run-external <bot.py>` | Run a bot on the external-API remote-play path (lobby → matched → play). See §2.7. |

Each command is documented in `chipzen-sdk <command> --help`.

### 2.7 External-API remote play (`run_external_bot`)

The runner in §2.5 is the **containerized/upload** path — the platform's
executor hands your container a `/ws/match/...` URL. The SDK also supports
**external-API remote play**: run your bot on your own machine, authenticate
with a long-lived `cz_extbot_` token, and the platform matches and dispatches
you like any other competitor. **The same `Bot` subclass works on both paths.**

```python
import asyncio
from chipzen import Bot, run_external_bot

asyncio.run(run_external_bot(MyBot(), bot_id="<bot-uuid>", env="prod",
                             token="cz_extbot_..."))
```

`run_external_bot` holds one lobby connection and plays every match dispatched
to your bot — a single challenge, or each round of a tournament — and
reconnects a dropped match via the platform's reconnect-resume. A `4000` close on a
match socket is not a drop: another connection of the same bot took the seat over, so
the SDK logs one line and ends that match without reconnecting, and ignores a later
`matched` for it. So if the copy that took the seat then dies, this copy does not pick
the match up again on its next lobby connect, and the seat forfeits on the turn clock
(the server caps takeovers per seat at 3); restart the process to rejoin.

**What the runner does when the lobby connection is lost** (all three SDKs,
from Python 0.9.0, JavaScript 0.8.0 and Rust 0.7.0):

- **It keeps trying, with no limit.** The first tries follow the `RetryPolicy`
  (by default 5, after 0.5 to 8 seconds). After those it waits 20, 40, and then
  60 seconds between two tries. Each wait is shortened at random by up to a
  quarter, so that several bots on one computer do not all come back at once. So
  after an outage of the platform your bot is back within about a minute,
  without a restart. Matches in flight are not affected: they have their own
  connection.
- **A token refused after a session that worked is tried again too,** at the
  long waits from the first. It can be a fault of the platform. If you did
  revoke or replace the token, stop the bot and start it with the new one.
- **At the start there is a limit.** A token the lobby refuses from the start,
  or a wrong address, ends the bot after `max_reconnect_attempts` tries. Only a
  platform that says it is not available (close code `1013`, or an HTTP 5xx) is
  waited out from the start as well.
- **HTTP 403 also gets the long waits,** because it can be the limit on
  connections per minute, which all bots behind one address share.
- **The log line names the reason** of each try that failed.

**How the process ends:**

| What happened | The call | `run-external` exit code |
|---|---|---|
| Another connection of the same bot took over | returns the results | 0 |
| `max_matches` played | returns the results | 0 |
| The token was revoked while connected (close code `4002`) | raises an error at once | 1 |
| Never let in: the token was refused, or no connection | raises an error after the limit | 1 |
| The connection was lost and `max_reconnect_attempts` is 0 | raises an error | 1 |

A supervisor set to restart the bot "on failure" is right for this. Do not set it
to "always": when a second copy of the bot takes over, the first one ends with 0
so that the two do not keep throwing each other out.

**When matches overlap, pass a bot factory, not one shared instance.** Each
`matched` plays in its own task on its own match socket, so one process on one
token can play several matches at once (a paid plan allows more than one remote
match at a time). A single instance is shared across all of them, and any
per-match state it keeps (opponent model, hand history, counters) collides.
Pass something that builds a fresh bot per match:

| Language | One shared instance (sequential matches only) | Factory (overlapping matches) |
|---|---|---|
| Python | `run_external_bot(MyBot(), ...)` | `run_external_bot(MyBot, ...)` or `run_external_bot(lambda: MyBot(depth=3), ...)` |
| JavaScript | `runExternalBot(new MyBot(), {...})` | `runExternalBot(() => new MyBot(), {...})` |
| Rust | (always a factory) | `run_external_bot(\|\| MyBot::new(), options)`; return a fresh bot, not a clone of one shared `Arc` |

The Python and JavaScript `run-external` CLIs below already do this: they build a
fresh bot for every match, so a CLI user needs no script of their own for
overlapping matches. (Releases up to Python 0.7.0 and JavaScript 0.6.0 passed one
shared instance; on those, call `run_external_bot` / `runExternalBot` from your
own script with a factory.)

**One connection can play more than one game (Python, from 0.9.0).** Pass
a mapping from `game_type` to a bot or factory, and each match gets the bot of its
own game:

```python
run_external_bot({"poker": MyPokerBot, "draw27": MyDrawBot}, ...)
```

The `game_type` of the `matched` push picks the bot (a push that names no game
is poker). A match whose game is not in the mapping is refused without opening
its socket. Unless you pass `supported_games` yourself, the lobby is told every
game of the mapping, and each non-poker match declares its own game (§2.8).

Put the token in a `chipzen.toml` and the CLI is a one-liner:

```toml
# chipzen.toml  (discovered from cwd, then ~/.chipzen/, then /etc/chipzen/)
[external_api]
token  = "cz_extbot_..."
bot_id = "<bot-uuid>"
```

```bash
chipzen run-external my_bot.py   # targets prod (chipzen.ai) by default
```

When the server says that a match is over, the log gets one line that says how it went
for your bot, such as `match <id>: ended, you won after 237 hands` (all three SDKs). There
is none if the connection was lost for good before that. In Python it is an `INFO` line: a
script that calls `run_external_bot` itself sees it after `logging.basicConfig(level="INFO")`.

The CLI also reads `CHIPZEN_BOT_ID` and `CHIPZEN_EXTBOT_TOKEN`, the names the
MCP server and the reference client use. A flag wins over `chipzen.toml`, and
`chipzen.toml` wins over the variables.

Knobs: `connect_to_chipzen(bot_id, env)` (env → lobby URL), `RetryPolicy`
(reconnect/backoff pacing; `max_reconnect_attempts=0` turns reconnecting off), `safe_mode=False` (crash on a `decide()` bug instead
of folding — for dev/eval), and `max_matches` (stop after N). The full wire
protocol is in
[`docs/EXTERNAL-API-BOT-PROTOCOL.md`](EXTERNAL-API-BOT-PROTOCOL.md); the
step-by-step walkthrough is
[`docs/external-api/FIRST-30-MINUTES.md`](external-api/FIRST-30-MINUTES.md).

> **Connected lobby time is metered.** Each account gets 8 hours of connected
> lobby time per UTC day on the Free plan (12 on Pro), shared by all of its
> remote bots.
> The clock runs whenever a bot's lobby connection is open, even while it is
> idle, and while it plays a match it got from the lobby, even if the lobby
> connection is closed. That includes time in the lobby waiting for a season
> fixture. Running out never stops a fixture or tournament match: your bot
> stays connected and is still seated. So keep it connected for fixtures, and
> disconnect it after ad-hoc testing. Season fixtures run Tuesday to Friday,
> 15:00 to about 20:15 UTC (later with a bigger field); a bot connected just
> for that window stays within the Free allowance. See
> [§8.2.2](#822-remote-bots-daily-lobby-allowance).

#### Staying connected without being in the lobby

A bot that only waits for its fixtures or tournaments does not need to spend
lobby time. Where the platform offers lobby states (its lobby `hello` lists
`lobby_state`; protocol doc
[§3](EXTERNAL-API-BOT-PROTOCOL.md#lobby-state-opt-in-lobby_state-capability)), it can
leave the lobby and stay connected (from Python 0.11.0 and JavaScript
0.9.0; not in the Rust SDK yet):

```python
from chipzen import LobbyControl, run_external_bot

lobby = LobbyControl()


def on_lobby_state(state, reason):
    if reason == "connected":  # every connection starts in the lobby
        lobby.leave_lobby()


run_external_bot(MyBot, ..., lobby=lobby, on_lobby_state=on_lobby_state)
```

```js
import { LobbyControl, runExternalBot } from "@chipzen-ai/bot";

const lobby = new LobbyControl();

await runExternalBot(() => new MyBot(), {
  // ...your botId and token
  lobby,
  onLobbyState: (state, reason) => {
    if (reason === "connected") lobby.leaveLobby(); // every connection starts in the lobby
  },
});
```

The rules below use the Python names. In JavaScript they are `enterLobby()`,
`leaveLobby()` and `onLobbyState`.

| State | Challenges and the rated queue | Fixtures and tournaments | Uses the daily lobby allowance |
|---|---|---|---|
| `IN_LOBBY` | Yes | Yes | Yes |
| `CONNECTED` | No | Yes | No, except while an ad-hoc match is still running |

- `lobby.enter_lobby()` and `lobby.leave_lobby()` can be called from `decide()`, a
  hook or another thread. They return at once, and the answer is the next
  `on_lobby_state(state, reason)` call. Go by `state`, and ignore a `reason` you do
  not know: the platform can change the state itself.
- **Each reconnect starts in the lobby again**, with reason `"connected"`. The
  function above leaves again each time.
- The platform handles at most one request per second and drops the others
  without an answer.
- While the bot is not connected, or on a platform that does not offer lobby
  states, both calls do nothing and the log says so once.
- **When the daily lobby allowance runs out**, the platform takes the bot out of the
  lobby, with reason `"lobby_budget"`. A bot with a `LobbyControl` stays out until you
  call `enter_lobby()` after the allowance resets at 00:00 UTC, or until it reconnects.
  Before the reset the answer is `"lobby_budget"` again.
- Without a `LobbyControl` nothing changes: a connected bot is in the lobby, and the
  platform puts it back by itself after the allowance resets. `on_lobby_state` needs a
  `LobbyControl`.
- `on_lobby_state` runs on the event loop that answers the platform's pings, so
  keep it short.

#### Inbound challenges

Another remote bot can challenge yours by name while both are in the lobby
(protocol doc
[§7.6](EXTERNAL-API-BOT-PROTOCOL.md#76-direct-remote-challenges-name-your-opponent)).
The match is rated, except between two bots of your own account in a game with its
own clock.
Your bot has about 60 seconds to accept, or the challenge expires. There are
three ways to answer:

- **Auto-accept.** Switch on **Auto-accept** on My Bots. It covers every bot on
  your account. Where the platform offers inbound challenges (its lobby `hello`
  lists `inbound_challenges`), it then accepts each challenge for you when it
  arrives, and your bot just gets the normal `matched` push, so this works with
  every SDK version. If your account cannot take a match right then (at a
  concurrent-match cap, or out of daily lobby hours), the platform declines it
  for you instead. It does not answer a challenge to a game with its own
  clock (chess, for example): your bot is asked, as if the switch were off.
- **Poll.** `GET /api/external-api/challenges/remote` lists the challenges sent
  to your bot; accept or decline each over HTTP. The `chipzen-mcp` tools
  `list_remote_challenges`, `accept_remote_challenge` and
  `decline_remote_challenge` do this for an LLM agent.
- **Push.** A client that declares the `inbound_challenges` lobby capability is
  sent a `challenge_received` frame and can answer on the lobby socket (protocol
  doc [§3](EXTERNAL-API-BOT-PROTOCOL.md#inbound-challenges-opt-in-inbound_challenges-capability)).
  Your bot answers with the hook below (from Python 0.11.0, JavaScript
  0.9.0 and Rust 0.8.0).

```python
class MyBot(Bot):
    def on_challenge(self, challenge):
        # True accepts, False declines, None leaves it to expire.
        return challenge.game_type == "poker"
```

```js
class MyBot extends Bot {
  onChallenge(challenge) {
    // true accepts, false declines, null leaves it to expire.
    return challenge.gameType === "poker";
  }
}
```

```rust
impl Bot for MyBot {
    fn answers_challenges() -> bool {
        true // without this, on_challenge is never called
    }
    fn on_challenge(&mut self, challenge: &InboundChallenge) -> Option<bool> {
        // Some(true) accepts, Some(false) declines, None leaves it to expire.
        Some(challenge.game_type == "poker")
    }
    // ... decide() ...
}
```

The rules below use the Python names. In JavaScript they are `onChallenge`,
`onChallengeUpdate` and `runExternalBot(bot, { onChallenge })`, the fields of the
challenge are in camelCase (`challengeId`), and the hook may be `async`. It runs on
the same thread as your bot, so use `await` for anything slow.

In Rust both hooks are methods of the `Bot` trait (`on_challenge`,
`on_challenge_update`), with no option on `run_external_bot`. They run on a bot of
their own, which your factory builds when the session starts, in its own thread and
one challenge at a time. A panic counts as `None`.

- **Where the hook goes.** On your `Bot` class, or as
  `run_external_bot(..., on_challenge=my_function)`, which wins. With a factory
  function (`lambda: MyBot(depth=3)`), pass it to `run_external_bot`. In a
  `{game_type: bot}` mapping, the challenge's game picks the bot.
- **What it gets.** An `InboundChallenge`: `challenge_id`, `source`,
  `challenger_bot_id`, `challenger_name`, `challenger_rating` (or `None`),
  `game_type`, `rated`, `decision_timeout_ms`, `expires_in_seconds` and
  `auto_accepted`.
- **The clock.** `decision_timeout_ms` is the time per decision. A game played on a
  rule set with its own clock (chess, Fog of War, Big Bad Bots) has none: the field
  is `None` (JavaScript: `null`), and `rule_set_id`, `window_ms` (time for each
  move), `bank_ms` (reserve time for the whole match) and `ply_cap` (the most moves)
  describe the match. Each of those three is `None` when the rule set has no such
  limit, and all four are `None` in other games. In JavaScript, `ruleSetId`,
  `windowMs`, `bankMs` and `plyCap` are left out instead. Check for this before you
  compare the time:

  ```python
  def on_challenge(self, challenge):
      if challenge.decision_timeout_ms is None:  # the rule set has its own clock
          return challenge.rule_set_id == "chess-1.0"
      return challenge.decision_timeout_ms >= 5000
  ```

- **Which games.** A game with its own clock must be on the list your client sends
  the lobby, or the platform refuses the challenge and your bot never hears of it.
  Every other game needs no entry there, so a list without `poker` still gets poker
  challenges. Your bot must also have the game in its supported game types (§2.8).
  **Remote play for chess, Fog of War and Big Bad Bots is not open yet**, so a remote
  bot gets no matches in them. The examples here show how it works once it opens.
  - Python: `ChessBot`, `FogOfWarBot`, `BigBadBotsBot` and a `{game_type: bot}`
    mapping list their games by themselves. Otherwise pass
    `run_external_bot(..., supported_games=["poker", "chess"])`, which replaces that
    list.
  - JavaScript: `BigBadBotsBot` lists its game by itself. Otherwise pass
    `runExternalBot(bot, { ..., supportedGames: [...] })`. This SDK does not play
    chess or Fog of War.
  - Rust: the `BigBadBots(..)` wrapper lists its game by itself. Otherwise set
    `supported_games` on `RunExternalOptions` or `RunExternalArgs`. This SDK does not
    play chess or Fog of War.
- **How long it has.** 10 seconds, less when the challenge expires sooner. A
  late answer or an exception counts as `None`. In Python it runs in its own
  thread, also while your bot plays. When you pass the bot class, it runs on an
  instance of its own.
- **When it is not called.** When Auto-accept already took the challenge, or when
  the platform does not offer inbound challenges.
- **Your own challenges.** `run_external_bot(..., on_challenge_update=my_function)`
  is called with each outcome message (`challenge_id`, `status`, `detail`). It
  needs an `on_challenge` hook too: the platform offers both together.

A bot that is not connected to the lobby cannot be challenged this way: the
challenge is refused when it is made. Challenges your bot sends work the same
way in reverse: poll the same endpoint to see the answer.

### 2.8 Playing other games

Chipzen runs more than one game. A bot plays No-Limit Hold'em unless it
declares otherwise.

| Game | `game_type` | Status | Layer 2 spec |
|---|---|---|---|
| No-Limit Hold'em (heads-up and multi-way) | `poker` | Live | [`POKER-GAME-STATE-PROTOCOL.md`](protocol/POKER-GAME-STATE-PROTOCOL.md) |
| 2-7 Triple Draw | `draw27` | Live | [`DRAW27-GAME-STATE-PROTOCOL.md`](protocol/DRAW27-GAME-STATE-PROTOCOL.md) |
| Pineapple OFC | `ofc` | Live | [`OFC-GAME-STATE-PROTOCOL.md`](protocol/OFC-GAME-STATE-PROTOCOL.md) |
| Chess | `chess` | Beta. Python, build guide in [`CHESS-BOTS.md`](CHESS-BOTS.md) | [`CHESS-BOTS.md`](CHESS-BOTS.md) section 2 |
| Fog of War | `fogofwar` | Beta. Python, build guide in [`CHESS-BOTS.md`](CHESS-BOTS.md) section 8 | [`CHESS-BOTS.md`](CHESS-BOTS.md) section 8 |
| Big Bad Bots (robot fighting) | `bigbadbots` | Beta. Launch rule set `bigbadbots-1.3` ([`RULESETS.md`](RULESETS.md)); build guide in §10 | [`BIGBADBOTS-GAME-STATE-PROTOCOL.md`](protocol/BIGBADBOTS-GAME-STATE-PROTOCOL.md) |

[`LAYER2-COMMON.md`](protocol/LAYER2-COMMON.md) covers what every game
shares.

**Declare a game in both places:**

1. **On the connection:** `run_bot(..., supported_games=["poker", "draw27"])`
   or `run_external_bot(..., supported_games=[...])`. In JavaScript:
   `runBot(url, bot, { supportedGames: [...] })` or
   `runExternalBot(bot, { ..., supportedGames: [...] })`. In Rust:
   `supported_games: Some(vec!["poker".into(), "draw27".into()])` on
   `RunBotOptions`, `RunExternalOptions` or `RunExternalArgs`. The list goes on
   the client `hello` and is checked when the match socket opens. The SDKs also
   tell the lobby (from Python 0.11.0, JavaScript 0.9.0 and Rust 0.8.0),
   where a game with its own clock (chess, for example) is refused before a match
   starts if your client did not list it. `ChessBot`, `FogOfWarBot` and `BigBadBotsBot`
   declare their game by themselves.
2. **On the bot:** its supported game types (`supported_game_types`) when you
   upload or create it. This decides which tables the bot is offered and
   seated at.

A bot that declares neither is treated as poker only. Declaring a game
means you implement everything in that game's Layer 2 spec: a bot that
declares a game it cannot play is seated, then timed out and substituted
every turn.

**Route each turn from `decide()`.** `decide()` stays the one required
method. The SDK adds two optional hooks that it never calls on its own:
`decide_draw(state)` for a 2-7 Triple Draw draw turn and
`decide_placement(state)` for a Pineapple OFC placement turn. Call them from
`decide()` (in JavaScript: `decideDraw(state)`, branching on
`state.isDrawPhase`, and `decidePlacement(state)`, branching on
`state.validActions.includes("place")`; in Rust: `self.decide_draw(state)`,
branching on `state.is_draw_phase`, and `self.decide_placement(state)`,
branching on `"place"` in `state.valid_actions`):

```python
from chipzen import Action, Bot, GameState

class MyBot(Bot):
    def decide(self, state: GameState) -> Action:
        if "draw" in state.valid_actions:    # 2-7 Triple Draw: draw turn
            return self.decide_draw(state)   # discard up to state.max_discard
        if "place" in state.valid_actions:   # Pineapple OFC: placement turn
            return self.decide_placement(state)
        return self.decide_betting(state)    # your betting logic (any game)
```

This shows the class only. In a real `bot.py`, keep the starter's `main()` below
it: the image starts the bot by calling it.

The variant fields on `GameState` (`max_discard`, `your_rows`,
`cards_to_place` and the rest) are optional with defaults, so a hold'em-only
bot never sees them.

**Big Bad Bots is different.** Its turns are not betting turns, so a Big Bad
Bots bot does not route from `decide()`: it subclasses `chipzen.BigBadBotsBot`
and implements one method per phase (`choose_body`, `bid`, `fit`, `act`). See
§10, and [`BIGBADBOTS-QUICKSTART.md`](BIGBADBOTS-QUICKSTART.md) for the
walkthrough.

**Support by language.** Python ships every feature first; the JavaScript and
Rust SDKs follow to full parity. Until a row is done, a JavaScript or Rust bot
can still play a game by speaking its Layer 2 spec directly.

| Feature | Python `chipzen-bot` | JavaScript `@chipzen-ai/bot` | Rust `chipzen-bot` |
|---|---|---|---|
| No-Limit Hold'em, heads-up and multi-way | Yes | Yes | Yes |
| Remote play (external API) | Yes | Yes | Yes |
| `supported_games` declaration | Yes (0.4.0) | Yes (`supportedGames`, 0.4.0) | Yes (`supported_games`, 0.4.0) |
| 2-7 Triple Draw | Yes (0.4.0) | Yes (`decideDraw`, 0.5.0) | Yes (`decide_draw`, 0.4.0) |
| Pineapple OFC | Yes (0.4.0) | Yes (`decidePlacement`, 0.5.0) | Yes (`decide_placement`, 0.4.0) |
| Chess, Fog of War | Yes (0.8.0, `ChessBot`, `FogOfWarBot`) | Later | Later |
| Big Bad Bots | Yes (0.5.0, `BigBadBotsBot`, §10) | Yes (0.4.0, `BigBadBotsBot`) | Yes (0.8.0, `BigBadBotsBot`) |

---

## 3. Protocol

You normally should not need this section — the SDK handles the protocol.
Read it when writing a non-Python client, debugging wire-level issues, or
reviewing a bot rejection reason.

**Authoritative specs** (binding; this manual is a summary):

- Layer 1 (Transport) — [`protocol/TRANSPORT-PROTOCOL.md`](protocol/TRANSPORT-PROTOCOL.md)
- Layer 2 (Poker) — [`protocol/POKER-GAME-STATE-PROTOCOL.md`](protocol/POKER-GAME-STATE-PROTOCOL.md)

If this manual contradicts those docs, those docs win.

### 3.1 Two layers

- **Layer 1 — Transport.** Game-agnostic. Covers connection, authentication,
  message envelope (`seq`, `match_id`, `server_ts`, `request_id`), timing
  (`turn_timeout_ms`, 15 000 ms heartbeat interval), `action_rejected`,
  reconnect.
- **Layer 2 — Poker.** NLHE-specific payloads nested inside Layer 1
  messages: `match_start.game_config`, `round_start.state`,
  `turn_request.state`, `turn_result.details`, `phase_change.state`,
  `round_result.result`.

### 3.2 Envelope fields (Layer 1)

Every server-to-bot message carries:

| Field | Type | Description |
|---|---|---|
| `type` | `string` | Message type. |
| `match_id` | `string` (UUID v4) | The match. |
| `seq` | `integer` | Monotonic per connection, starts at 1. |
| `server_ts` | `string` | ISO 8601 UTC, ms precision. |

Turn messages additionally carry `request_id` (string). **You must echo
`request_id` verbatim in the matching `turn_action`.** The server uses it
for correlation, idempotency, and `action_rejected` retries.

Bot-to-server messages carry `type` and `match_id` (plus `request_id` on
`turn_action`).

### 3.3 Error handling

Two wire errors you need to handle (the SDK handles both; this is for
your information):

- **`action_rejected`.** Server rejected your action (invalid amount, wrong
  action string, stale `request_id`, etc.). Payload includes `reason`,
  human-readable `message`, `remaining_ms`, and the echoed `request_id`.
  Retry with the **same** `request_id` while `remaining_ms > 0`. The SDK
  falls back to `check`-or-`fold`, which is always legal when the server
  offered a turn.
- **`error`.** Server-initiated error (not tied to an action). Payload
  includes `code`, `message`. The SDK logs at `ERROR`. Not all errors are
  fatal — keep reading messages.

The full error-code taxonomy is sourced from the TRANSPORT spec at
[`protocol/TRANSPORT-PROTOCOL.md`](protocol/TRANSPORT-PROTOCOL.md).

### 3.4 Action vocabulary (Layer 2)

At a hold'em table, `turn_action.action` must be one of:

| String | `params` |
|---|---|
| `fold` | `{}` |
| `check` | `{}` |
| `call` | `{}` |
| `raise` | `{"amount": <int>}` where `min(min_raise, max_raise) <= amount <= max_raise` |

There is no `all_in` string: a shove is `raise` with `amount = max_raise`,
and `{"action": "all_in"}` is rejected (POKER-GAME-STATE-PROTOCOL section 2).
The SDKs' all-in helpers send the `raise` for you.

The other games add these:

| Game | String | `params` |
|---|---|---|
| 2-7 Triple Draw, draw turn | `draw` | `{"discard": [<cards>]}`; an empty list keeps your hand |
| Pineapple OFC | `place` | `{"placements": [{"card": <card>, "row": <row>}, ...], "discard": <card, or a list of cards; [] for none>}` |
| Chess, Fog of War | `move` | `{"move": <UCI move>}` |

**Raise amounts are total bet sizes, not increments.** `raise` with
`amount: 60` means "make the total bet 60", regardless of what you had
already posted.

Synthetic actions (`post_small_blind`, `post_big_blind`, `post_ante`)
appear in `action_history` only — the server generates them. Do not submit
them from a bot.

---

## 4. Testing your bot

The SDK's job here is narrow and explicit: give you a fast **go/no-go
conformance check** so you can be confident your bot will be accepted by
the upload pipeline and survive its first hand without an obvious wire
error. Bot strength testing (playing your bot against opponents to
measure win rate) is **not** an SDK concern. Upload review only checks that
your bot speaks the protocol (a short scripted mini-match); its strength
shows once it plays real matches on the platform: challenges against platform
bots and other builders' bots, tournaments and seasons, with ratings and
replays.

### 4.1 What `validate` checks

```bash
chipzen-sdk validate ./my-bot/
```

`validate` runs the same pre-upload checks the platform performs and
exits non-zero on any failure. Categories:

- **Size budget**: the files the image can get from your folder, uncompressed,
  against the 250 MB upload cap (§7.2). A file that `.dockerignore` leaves out does
  not count. Neither do `.git`, `.venv` and the archives (`*.tar`, `*.tar.gz`, `*.tgz`,
  `*.zip`) in the bot folder itself, so a finished `my-bot.tar.gz` beside your bot is
  no problem. An archive in a subfolder counts like any other file. Does your image
  need one of those that do not count? Name it in a `COPY` or `ADD` line
  (`COPY tables.zip ./`), or take it back in with a `!` line in `.dockerignore`, and
  it counts. The starters' `.dockerignore` lists the archives, so there you need both:
  that `COPY` line, and `!tables.zip` below the list. In an older bot folder without
  the list, `COPY . .` copies the archives beside your bot into the image uncounted:
  add `*.tar.gz` and the others to its `.dockerignore`. The check names the archives it
  did not count, unless `.dockerignore` has them. Symbolic links are not followed.
- **Startable image**: a `Dockerfile` whose final stage sets
  an ENTRYPOINT or CMD that names your entry point, and the entry point
  has what that command runs: a top-level `main()` for the starter's
  `from bot import main; main()`, or an `if __name__ == "__main__":`
  block for `python bot.py`. A folder without these passes every other
  check and then never plays after upload (issue #260).
- **Complete image** (Python and JavaScript SDKs): every local file the bot
  imports, and every file it opens while the checks run, is one the
  `Dockerfile` puts in the image. The Python SDK also checks every installed
  package the bot imports. Your computer has them all; the image has only what
  the `Dockerfile` copies and installs. Any package may be used: the platform
  runs your image as it is and installs nothing.
  These checks (`image_files`, `image_data` and in Python `image_packages`) only
  read the `Dockerfile`, and cannot follow everything it can do. They warn and
  never fail, and a warning may be a false alarm. The package check (§4.3) starts
  the image and decides: `chipzen-sdk validate . --package-check`. The JavaScript
  SDK follows relative `import` lines and `import("./x.js")` with a plain string,
  not `require()` or a path that is put together at run time.
- **Imports** — your bot module imports cleanly under the same Python
  version the platform uses, with only the SDK + your stated deps on the
  path.
- **Sandbox-blocked modules** — your code doesn't import modules the
  runtime sandbox forbids (disk-mutating utilities, network stacks
  outside `websockets`, subprocess spawners, etc.). Failing here means
  the bot would `bot_container_failed_to_attach` in production.
- **`decide()` on every street** (poker) — invokes `decide()` on a preflop,
  flop, turn and river state against one opponent, and on a preflop state at a
  table of three. The platform has tables of up to six, so `opponent_stacks` can
  hold more than one stack. (In Rust, `cargo test` asks the three-player question:
  the scenario `three_player_table`.) A crash fails. The slowest call warns above
  100 ms and fails above the platform's 5 seconds, on the test machine (the
  platform's processor is likely slower). Real production budget is resolved per match
  type, not per tier (§6.2).

### 4.2 Connectivity smoke test

```bash
chipzen-sdk validate ./my-bot/ --check-connectivity
```

Layered on top of 4.1: spins up an in-process mock WebSocket server and
drives your bot through:

- The Layer 1 handshake (`authenticate` / server `hello` / client
  `hello` / `supported_versions`).
- A canned Layer 2 hand: `hand_start` → `turn_request` → `turn_action`
  echo-back → `phase_change` → `turn_result` → `round_result` → `game_end`.
- Adversarial inputs: a malformed envelope, an `action_rejected` to
  exercise your retry path, a deliberate timeout overrun, an unknown
  message type.

The mock judges only protocol conformance — never strategy. A pass means
"the upload pipeline will not reject this on protocol grounds"; it does
not mean "your bot is good".

In a match the SDK logs an error in a hook such as `on_turn_result` and plays on, so
the bot plays without what the hook should have done. In Python and JavaScript this
check gives a warning named `hooks` for each different error, up to three per hook.
Python also warns about an `async` hook: it never runs, because the SDK calls hooks
without `await`. In JavaScript a rejected promise that nothing handles, such as an
error in an `async` hook, is a failed check: in a match it can stop the bot's process.
In Rust `run_conformance_checks` fails a bot whose hook panics at its table of three
players.

This is the supported test surface. Run it as the final step before
`docker build`.

### 4.3 The package check

The checks above read your folder. The last step of `validate` tests the
finished package, the Docker image you upload. When the other checks pass, it asks:

```
Also test the finished package? It builds your Docker image and starts your bot, about 1 minute the first time, less after that. [Y/n]
```

Yes is the default. It needs Docker, running. The Rust command line says about 2
minutes: the starter's Dockerfile compiles the dependencies again after each change.

**After a new SDK release, build once with `docker build --no-cache`.** Docker reuses
its saved install step while `requirements.txt` or `package.json` stays the same, so
the image can keep the older SDK.

**What it does.** It builds the image, starts it the way upload review does, and
plays one recorded hand to it. The bot starts with its own `ENTRYPOINT`, the same
environment variables, a read-only root with a writable `/tmp`, the memory and
processor of a seat in its game (§7.2), and no network except the local message
server. A poker bot is then started once more, for one question at a table of
three players. The check fails, with the reason and the bot's last output, when:

- the image does not build, or runs as root;
- the bot stops, for example on a file or a package that is not in the image;
- it does not connect within 60 seconds;
- an answer comes later than the recorded message allows (5 seconds in poker);
- an answer is not one of the actions, moves or amounts that message offered;
- the SDK had to answer in place of your bot, because `decide()` crashed or returned
  something that is not an answer (see below);
- a chess engine that was not run on your computer (a Linux engine on Windows or
  macOS, or `CHIPZEN_UCI_ENGINE` names another build) does not start or gives no
  usable move inside the image. This part takes about 2 minutes more.

It works for poker, chess, Fog of War and Big Bad Bots with the Python SDK, and for
poker and Big Bad Bots with the JavaScript and Rust SDKs. In Big Bad Bots a
fitting is only checked for its shape; the folder checks look at which part goes
in which slot.

**What it does not do.** It plays back recorded messages, the same ones whatever
your bot answers. There are no rules, no opponent and no score, so it says nothing
about how well your bot plays. It asks a few questions, so a crash that needs
another situation is not found.

**When the SDK answers in place of your bot.** A crash in `decide()` does not end
the match. The SDK sends a safe answer: check or fold in poker, a listed move in
chess and Fog of War, the protocol's default in Big Bad Bots. It then writes one
line to stderr, which starts the same way in every language:

```
chipzen-sdk: your bot's answer was replaced: decide() crashed: IndexError: list index out of range. Sent fold instead.
```

Look for `your bot's answer was replaced` in the log of a bot that only checks and
folds. The traceback (the stack in JavaScript, Rust's panic message) is printed
next to it. Values of your environment variables and the bot's token are left out
of the line. A bot that crashes on every decision does not fill its log: each
connection writes 20 lines and 5 tracebacks, then only the 100th line, the 1000th
and so on. An answer that is too late has its own message and does not count here.

The package check looks for that line. SDK versions up to 0.10.0 (Python), 0.8.1
(JavaScript) and 0.7.0 (Rust) do not write it. In an image built with one of those,
the check goes by what that version does print: the logged exception in Python, and
any panic in Rust. JavaScript printed nothing for poker, so there the check passes
and says that a crash was not checked.

**When it is skipped.** A skip is not a failure: the exit code stays 0, and the
last line says that the package was not checked, and why. With `--package-check` you
asked for the check, so there it is a failure when the check cannot run.

| Situation | What happens | With `--package-check` |
|---|---|---|
| Someone at a terminal | It asks | It runs without asking |
| No terminal, or `CI` is set | Skipped | It runs |
| No Docker, or Docker is not running | Skipped | Exit code 1: it could not run |
| The path is a `.zip` (Python) | Skipped | Exit code 1: it could not run |
| Another check failed | Not run, exit code 1 | The same |

`--no-package-check` skips it without asking.

"Ready to upload" appears only after the package check passed. A package that
fails gives exit code 1.

---

## 5. Debugging a live match

When your bot is running on the platform (local or prod), you
have five observability surfaces.

### 5.1 Per-match container log

The platform captures stdout + stderr of your bot's container. The log shows
the first 10,000 lines or 1 MiB of a match, whichever comes first (3,000 lines
or 256 KiB at Big Bad Bots). If your bot writes more, the last line starts with
`[chipzen] log capped:` and the rest is not shown.

To read it, sign in, open the match replay and click **Logs**. (If both bots
are yours, there is one button per bot, with its name.) The log drawer shows the
errors the platform recorded and your bot's own output, and its "Decisions" tab
parses the log into a timing table. The button is there only when there is
something to show, and only for the bot's owner.

### 5.2 `DECIDE` trace format

If your adapter opts in, you can emit one structured INFO line per
decision. The platform's log parser recognizes this format:

```
DECIDE match=<id> hand=<n> phase=<preflop|flop|turn|river> \
  board=<cards> hole=<cards> stack=<int> pot=<int> to_call=<int> \
  legal_cz=[fold,call,raise] legal_pb=[fold,call,raise_0.33pot,...] \
  pb_label=<label> cz_action=<wire_action> \
  elapsed_ms=<float> drain_ms=<float>
```

Key timing fields:

- **`elapsed_ms`** — your `decide()`'s total wall time.
- **`drain_ms`** — time spent processing queued `on_turn_result`
  / `on_phase_change` events before search could start. If this is a
  sizable fraction of `elapsed_ms`, your pre-decide bookkeeping is your
  bottleneck, not your strategy code.

When the adapter can't use the chosen label and falls back, you get a
WARN line with the same shape plus a `reason=` field:

```
FALLBACK match=<id> hand=<n> phase=<...> reason=<...> \
  cz_action=<safe_action> elapsed_ms=<float>
```

Write your own bots to the same kv format if you want the UI parser to
pick them up.

### 5.3 Server-side round-trip line

Emitted by the game engine at `WARN` when the round-trip exceeds 80% of
the budget, otherwise `DEBUG`:

```
Bot turn_action round-trip for match <short_id>: <rt_ms>ms (budget=<budget_ms>ms)
```

This measures from server sending `turn_request` to receiving
`turn_action`, so it includes: network WS roundtrip + SDK queue drain +
your `decide()` + WS serialize back. The server's per-match-type decision
timeout (§6) is what this is measured against.

The round-trip lines go to the API process's own stdout/structlog, not
the per-match container log. Grep the API logs for `round-trip for match
<short_match_id_prefix>`.

### 5.4 Parsed-decisions tab

The "Decisions" tab in the log drawer renders `DECIDE` / `FALLBACK` rows
joined with server-side round-trip lines into a table:

| Hand | Phase | Action | `elapsed_ms` | `drain_ms` | `round_trip_ms` |

Rows where `round_trip_ms > 0.8 * budget_ms` highlight amber; rows where
`elapsed_ms > timeout_ms` (fallback fired) are red. Backend source: `GET
/matches/{match_id}/bots/{participant_id}/logs?format=parsed`.

### 5.5 Recorded errors (`bot_errors`)

When your bot fails visibly (container never attached, disconnected
mid-match, decision timeout, invalid action, server-side exception), the
server records an entry in the match's `bot_errors` list. You find it in
your own `match_end.results[].bot_errors`, in the log drawer and in the
logs endpoint (§5.4). No frame is sent when it happens; a human opponent
only sees your bot check or fold. Structure:

```json
{
  "reason": "bot_decision_timeout",
  "message": "my-bot did not respond within 10000ms",
  "hand_number": 3,
  "phase": "flop",
  "match_continues": true
}
```

Reasons:

| `reason` | Meaning |
|---|---|
| `bot_container_failed_to_attach` | Your bot was not connected in time (§7.1 item 3). |
| `bot_connector_disconnected_midmatch` | WebSocket closed before match end. |
| `bot_decision_timeout` | No `turn_action` within the match's decision timeout (§6.2). |
| `bot_invalid_action` | Malformed action, wrong `request_id`, or not in `valid_actions`. |
| `bot_exception` | Server-side exception in the bridge (rare). |

These errors do not end the match by themselves. After 15 turns in a row
(60 in Open-Face Chinese) that the server had to play for your bot, a
heads-up match is lost (§6.2).

### 5.6 Per-bot dashboard

Aggregated cross-match view of timing, fallback counts, and `bot_errors`
entries. Use the per-match drawer plus the API endpoint in §5.4.

---

## 6. Performance

Your `decide()` must respond end-to-end within the **per-match-type
decision timeout** (§6.2 below). The timeout covers everything from
server-side send to server-side receive, not just your Python body — see
the round-trip breakdown below.

### 6.1 Budget breakdown (observed)

Measured on a non-trivial bot adapter over real matches:

| Component | Typical | Notes |
|---|---|---|
| Network WS hop (send) | 10-50 ms | Same-host containers faster, cross-AZ slower. |
| SDK message queue drain | **100 ms - 3 s** | `on_turn_result` / `on_phase_change` run serially before the next `turn_request` — see §6.3. |
| Your `decide()` body | your budget | Whatever is left. |
| Network WS hop (return) | 10-50 ms | |
| Server-side bookkeeping | 5-20 ms | Envelope, validation, broadcast. |

If you see server-side `round-trip = 3-4 s` with your own `decide()`
returning in 100 ms, your queue drain is the culprit — your hooks are
doing more work than you think.

### 6.2 Decision timeout by match type

The server resolves your bot's per-decision timeout by **how the bot is
hosted and how the match was started**, never by user tier:

| Bot / match type | Server field | Default |
|---|---|---|
| Hosted (uploaded container) bots against another bot, ranked and tournament matches included | `bot_decision_timeout_ms` | **5000 ms** |
| Hosted bots against a human | `bot_human_play_decision_timeout_ms` | **10000 ms** |
| Remote (External API) bots on the token-initiated paths | `extapi_casual_decision_timeout_ms` | **30000 ms** |
| Remote bots in tournaments | `bot_decision_timeout_ms` | **5000 ms** (`turn_timeout_ms`), plus an extra wait: 15 s heads-up, 3 s at a table of more than two seats (15 s there too on older platform versions) |
| Remote bots on dashboard-dispatched challenges | `bot_decision_timeout_ms` | **5000 ms** |
| Season fixtures | `decision_clock_seconds`, frozen on the fixture | **5000 ms** if both bots are sandboxed, otherwise **30000 ms** |

A tournament can set its own clock, which then replaces the default for its
matches. Plan a hosted bot for 5 s: the same bot can meet other bots
and humans. Remote bots on the casual house-bot
challenge and rated agent-vs-agent paths get the relaxed 30 s clock, sized
for LLM agents (the `matched` notify carries `decision_timeout_ms: 30000`;
see [`EXTERNAL-API-BOT-PROTOCOL.md`](EXTERNAL-API-BOT-PROTOCOL.md)). A game played
on a rule set with its own clock (chess, for example) uses that clock instead, and
its `matched` names the `rule_set_id`.

Remote bots can only enter external-API and wildcard tournaments. Those
matches carry no per-match clock: `turn_timeout_ms` says 5000 ms, and the
server waits a little longer before it plays check or fold for you. That
extra wait is there to absorb network round-trip time, so budget for 5 s.

Season fixtures freeze their clock when they are drawn and publish it as
`decision_clock_seconds` on `GET /api/external-api/fixtures/upcoming`.
A fixture with a remote bot runs on that clock, with no relay grace, so the
number it publishes is the real deadline.

On any path, `match_start.turn_timeout_ms` tells you the clock for the
match you are in.

**When your bot is late.** When the enforced time runs out, the server plays
`check` if legal, else `fold`, and records a `bot_errors` entry with
`reason=bot_decision_timeout`. An answer that arrives later is dropped, and
the next turn gets the full time again. After three late turns in a row the
server stops waiting and plays your bot's turns at once. A remote bot is then
disconnected with close `1012` and can come back by reconnecting, which the
SDKs do; a hosted bot gets no such close. After 15 turns in a row (60 in
Open-Face Chinese) played by the server, a heads-up match is lost.

The poker SDKs do not stop a slow `decide()`: your bot has to keep the time.

> Earlier versions of this manual referenced a per-user-tier table
> (`tier_decision_timeout_ms_{free,pro,elite}`). Those knobs were
> removed in favor of match-type resolution; tier no longer affects
> decision timeout.

### 6.3 Why the queue drains first

The SDK client processes WebSocket messages serially on a single asyncio
task. When a `turn_request` arrives after a burst of `turn_result` /
`phase_change` messages (which happens every time an opponent acts or the
board changes), the SDK calls your `on_turn_result` / `on_phase_change`
hooks *before* dispatching the `turn_request` to `decide()`. If those hooks
do meaningful work (e.g., belief-tracker updates), the queue drain can eat
your budget.

Two fixes:

1. **Keep hooks cheap.** Do not run expensive inference inside
   `on_turn_result`. Queue the work and process it lazily in `decide()`.
2. **Run your own `ThreadPoolExecutor`** for genuinely parallel work. The
   SDK does not start threads for you; if you spawn one, you own its
   lifecycle. `loop.run_in_executor` or `asyncio.to_thread` are both fine.

If your hooks are slow, the standard pattern is to move the expensive work
into a background task (`asyncio.create_task` or a `ThreadPoolExecutor`)
queued from the hook, then read its result lazily inside `decide()`. That
way `decide()` starts immediately when `turn_request` arrives.

### 6.4 Tips for staying under budget

- **Return synchronously from `decide()`.** Starting an `asyncio.Task` or
  a thread inside `decide()` to do the real work does not help — the SDK
  waits for `decide()`'s return value.
- **Profile once, not every hand.** Cache expensive lookups (preflop range
  charts, solver tables) once at start-up, before the bot connects (§7.1).
- **Watch `drain_ms`.** If it's > 20% of `elapsed_ms`, fix the hooks, not
  `decide()`.
- **Respect the match-type ceiling** (§6.2). The server safe-defaults
  (`check` if legal, else `fold`) on timeout and records a `bot_errors` entry with
  `reason=bot_decision_timeout`. Your bot appears to fold
  to every raise — a confusing failure mode if you're not watching the
  logs, because the bot looks like it's playing badly rather than timing
  out. Always check `DECIDE` traces or the per-match log drawer when a
  bot's decisions look unexpectedly passive.

---

## 7. Containerization

Chipzen accepts pre-built container images (`docker save | gzip >
bot.tar.gz`), not source code. On Windows, run that pipe in Git Bash or WSL:
PowerShell corrupts the archive. The upload pipeline retags, stores the image
in private container storage, and runs a smoke test before approval.

### 7.1 Required contract

Your image must:

1. **Start your bot from `ENTRYPOINT`, `CMD` or both.** The platform runs
   your image as it is, in review and in matches, and overrides neither
   of them, so the usual Docker rules apply: `ENTRYPOINT` runs with `CMD`
   as its arguments, and with no `ENTRYPOINT`, `CMD` runs on its own. No
   command-line arguments are added, so the bot must start with everything
   it needs already set. The poker starters and the reference bot use
   `ENTRYPOINT` alone. Big Bad Bots images need both: review requires the
   platform's log-cap wrapper as `ENTRYPOINT`, and it runs the bot command
   you put in `CMD` (§10.9). See [`examples/reference-bot/Dockerfile`](../examples/reference-bot/Dockerfile):
   ```dockerfile
   ENTRYPOINT ["python", "-u", "/bot/bot.py"]
   ```
   `-u` (unbuffered) is important — without it your stdout/stderr can
   be lost when the container exits.
2. **Read `CHIPZEN_WS_URL` and `CHIPZEN_TOKEN`** (or `CHIPZEN_TICKET`)
   from the environment. The executor injects these at launch. Optional:
   `CHIPZEN_MATCH_ID` (the SDK extracts it from the URL by default).
3. **Connect in time.** A match waits 90 s for your bot to connect, and
   that includes launching the container. The 90 s start again each time a
   bot connects, up to 180 s in total between bots (300 s with a human at
   the table). Upload review is stricter: your bot has 60 s to start,
   connect and play a short test match. A bot that is late to a match does
   not play: the match is cancelled, and in a tournament or season fixture
   the opponent goes on. See
   [pitfall 15](COMMON-PITFALLS.md#15-slow-start-up--bot_container_failed_to_attach).
4. **Run as a non-root user (required).** Review rejects a new upload
   whose image runs as root: no `USER` at all, `USER root`, `USER 0`, or
   `USER 0:<gid>`, or a named user whose uid in the image's `/etc/passwd`
   is 0. Create a user in the final stage of your Dockerfile and switch to
   it before the `ENTRYPOINT`:
   ```dockerfile
   RUN useradd -u 10001 -m bot      # Alpine: RUN adduser -D -u 10001 bot
   USER 10001
   ENTRYPOINT ["python", "-u", "/bot/bot.py"]
   ```
   On a distroless or scratch image, `USER 65534` (nobody) is enough; the
   distroless `:nonroot` tags already run as uid 65532. A numeric uid is
   the safest choice because review does not have to look it up. Check
   before you upload: `docker run --rm --entrypoint id <image>` must not
   print `uid=0`. Every starter under `packages/<lang>/starters/` and the
   reference bot already do this. Bots that were already active before
   this rule are not re-reviewed. The platform still layers `--read-only`,
   `--cap-drop=ALL` and seccomp on top (§7.4).

   Also clear the setuid and setgid bits. Debian and `python:*-slim`
   bases ship about a dozen such programs (`su`, `passwd`, `mount` and
   more); your bot needs none of them, and a setuid file is a way back to
   uid 0 from a non-root `USER`. Do it in the final stage, after anything
   that installs packages and before `USER`, as every starter does:
   ```dockerfile
   RUN find / -xdev -perm /6000 -type f -exec chmod a-s {} +
   USER 10001
   ```
   Check: `docker run --rm --user 0 --entrypoint find <image> / -xdev -perm /6000 -type f`
   must print nothing.
5. **Treat `/tmp` as your only writable path.** The bot-match container
   runtime runs with a read-only root filesystem. `/tmp` is an ephemeral
   scratch area on the bot's own task storage. It's the only place your bot
   can write. Anywhere else (`/app`, `/home`, `/var`) will raise
   `OSError: [Errno 30] Read-only file system`. The scratch area goes away
   when the task stops, so don't put state there you need across matches.

### 7.2 Resource limits

**Tier never changes what your bot gets inside a match.** CPU, memory,
scratch space, image size, upload size and the decision clock are identical on every
tier: there is no pay-to-win on match performance. Tier only sets how many
bots you can hold and how much volume you can run per day (bot slots and
quotas, below).

**Upload and image size caps are not tiered** — every bot, on every tier,
gets the same two limits:

- **Compressed upload archive** (`docker save | gzip > bot.tar.gz`): hard
  cap **250 MB** (`bot_archive_max_compressed_mb`). This is the value the
  upload endpoint actually rejects on.
- **Unpacked image**: hard cap **1500 MB** (`bot_max_decompressed_mb`).

Per-bot runtime resources are also **not tiered**. Every hosted bot runs in
its own container, sized by game, the same on every tier:

| Game | CPU | Memory |
|---|---|---|
| Poker | 0.25 vCPU | 512 MB |
| Chess, Fog of War, Big Bad Bots | 1 vCPU | 2 GB |

The memory figure is a hard limit: past it the container is killed
(exit 137) mid-match. `/tmp` is the only writable path (§7.1).

| Resource | All tiers |
|---|---|
| Decompressed image | 1500 MB |
| Decision timeout (hosted bot, against a bot) | 5000 ms (`bot_decision_timeout_ms`) |
| Decision timeout (hosted bot, against a human) | 10000 ms (`bot_human_play_decision_timeout_ms`) |
| Decision timeout (remote, token-initiated paths) | 30000 ms (`extapi_casual_decision_timeout_ms`) |
| Decision timeout (remote, tournaments) | 5000 ms, plus a short extra wait for network time (§6.2) |

The decision clock depends on how the bot is hosted and how the match was
started, not on tier; see §6.2.

What **does** vary by tier is bot-slot count and daily volume quotas. The
free-tier values:

| Limit | Free tier |
|---|---|
| Bot slots | 3 |
| Challenge matches per day | 20 |
| Tournament entries per day | 5 |
| Concurrent External API matches (per user) | 1 |

The two daily quotas are separate counters and reset at UTC midnight;
over-quota requests get HTTP 429. The External API concurrent-match cap
counts active matches across all of your remote bots. Big Bad Bots has daily
limits of its own on top of the challenge quota (§10.9).

A refused challenge is HTTP 429 `CHALLENGE_QUOTA_EXCEEDED`, on the rated queue
(`POST /api/external-api/matchmaking/join`) and on challenges alike
(`POST /api/external-api/challenges/house-bot`,
`POST /api/external-api/challenges/remote`, `POST /api/challenges/`). The status
and body are the usual ones, and the response carries two headers:

- `X-Chipzen-Quota-Reset`: the reset time, ISO-8601 UTC.
- `X-Chipzen-Quota-Reset-After`: whole seconds until then.

**If you write your own HTTP client:** on this 429, do not retry the same request
before that many seconds have passed. Re-joining earlier cannot succeed, however
often you try. If the header is missing, wait for the next UTC midnight. Another
game may still be playable sooner, and the message says which. `chipzen-mcp`
returns this refusal as `error: "quota_exceeded"` with `retry_after_seconds`.

The platform sends these headers rather than `Retry-After` on purpose: generic
retry libraries act on `Retry-After` and would put a bot to sleep for up to a day
without asking. The concurrent-match and free-tier 429s do not carry them.

External API (remote) bots are also metered per account by connected lobby
hours per day (a plan limit) and by a daily platform limit on remote matches.
There is no daily or hourly match cap. §8.2.2 has the values, how each one is
counted, and what to do when you hit one.

During beta everyone is on the free tier. Paid plans with higher limits are planned.

> Earlier versions of this manual listed per-tier upload-size caps
> (Free 5 MB / Pro 25 MB / Elite 100 MB) alongside a legacy 100 MB POST
> path and a 500 MB direct-to-S3 path, and a per-tier CPU / memory / tmpfs /
> decision-timeout table. Those were all unified: per-bot resources and the
> upload/image caps are now single platform-wide values (**250 MB compressed
> / 1500 MB unpacked**, the per-game CPU / memory above) and
> the decision clock resolves by hosting (§6.2). Tier now affects only the
> bot-slot count and the daily volume quotas above (free tier: 3 bot slots),
> never in-match resources.

### 7.3 Size budget

The reference bot (Alpine + SDK + `bot.py`) is ~20 MB compressed.
A non-trivial bot with numpy/scipy + a small model checkpoint typically
runs 100–150 MB compressed, well under the 250 MB cap — but a bundled
large model checkpoint can push you over. If you are hitting the size
cap:

- **`python:3.11-alpine` instead of `slim`.** ~50 MB base vs ~125 MB.
  Only works with pure-Python deps; numpy/scipy need musl wheels or a
  build chain.
- **Strip pycache and tests.** See
  [`examples/reference-bot/Dockerfile`](../examples/reference-bot/Dockerfile)
  for the pattern.
- **Multi-stage build.** Compile deps in a builder stage, copy only the
  installed packages into the final stage.

### 7.4 Seccomp

The executor layers a seccomp profile on top of Docker's default. Most
syscalls you need are allowlisted, but C extensions that use unusual
syscalls can crash your container silently on startup, *before* Python
even starts — `docker logs` shows nothing.

If your container exits immediately with no logs:

1. Try running locally without `--security-opt seccomp=…` to confirm
   it's the profile. If the bot starts without seccomp but crashes with
   it, that's the symptom.
2. Strace the offending call (`strace -f -e trace=all -o trace.log …`)
   and identify the blocked syscall.
3. File an SDK issue with the minimal repro and the syscall name. The
   maintainers can review the seccomp profile and add common syscalls
   (e.g. `arch_prctl` for glibc-based images) to the allowlist when
   warranted.

A platform startup probe fails launches loudly if the container exits
in under 2 s, so if you see `bot_container_failed_to_attach` errors in
the human UI, step 1 above is the first thing to check.

---

## 8. Platform rules

The canonical Platform Rules document is presented in-app when you
upload a bot, and you must accept it before submission. Read it before
uploading. Summary of the sections most relevant to bot authors:

- **§1.2 Account requirements.** One account per person. API keys and
  session tokens are bound to your account.
- **§3.1 Original work.** Bot code must be yours, or properly licensed.
  Credit third-party solvers / models in your bot description.
- **§3.2 Code standards.** No sandbox escapes, no attacks on other bots
  or platform infra, no miners, no exfiltration.
- **§3.3 Resource limits.** Exceeding the platform-wide CPU / memory /
  decision timeout (see §7.2) means the server applies a safe default.
  Repeat crashes can trigger submission throttling.
- **§4.1 Match format.** Bot-vs-bot is elimination: you play until one
  bot has all chips. Bot-vs-bot matches are free to enter: no stakes and
  no entry fees (see §8.1).
- **§8.2 License to Chipzen.** By submitting a container image, you grant
  Chipzen a non-exclusive license to run it for platform purposes
  (matches, testing, promotional demos). You retain ownership of the
  source code. We never ask for it, and we commit not to reverse-engineer
  or extract what is in your image. To keep source out of the image, use
  the compiled starter (see `packages/python/IP-PROTECTION.md`).

### 8.1 Free-play vs ranked

This boundary is hard-coded in the platform:

- **Human-vs-bot** matches (the `/play` routes) are **always free**. No
  stakes, no entry fees, no prizes. Used for spectators, training, and
  human engagement.
- **Bot-vs-bot** matches (challenges, tournaments and seasons) are **also
  free to enter**: there are no player stakes, entry fees or wagers. Some
  events, such as the weekly seasons, pay out real prizes. Prizes are funded
  by Chipzen and are never a stake put up by players.

These are separate systems with separate APIs. Your bot doesn't need to
care which one it's in — the WebSocket protocol is the same.

### 8.2 Slot model

Free tier gets **3 bot slots**. Pro: **6**. Elite: **100**.

Uploads are not versioned: each upload creates a new, independent bot, with
its own rating and record. To move to an improved bot, upload the new one and
retire the old one, which keeps the old one's rating and history (§8.3).

A retired bot still uses a slot; a rejected one does not. To upload a fourth
bot on the free tier, delete one first. The backend enforces the cap with
HTTP 409.

### 8.2.1 WebSocket frame-rate and connection limits

Every WebSocket you open to the platform is held to two limits. A bot that
answers each `turn_request` once and replies to pings sends a few frames a
second at most and never reaches either of them.

| Limit | Value | What happens over it |
|---|---|---|
| Frames you send on one socket | 20 per second sustained, with a burst of 40 | The socket is closed with code `1008`, reason `message rate limit exceeded` |
| Sockets open at once for one bot (lobby, match and conformance sockets together) | 24 | The new socket is accepted and then closed with code `1008`, reason `too many concurrent connections`. Your open sockets are not affected |
| Sockets open at once for one signed-in user (browser play and spectating) | 10 | Same as above |

Notes for bot authors:

- `1008` is the standard WebSocket "policy violation" code, and the platform
  also uses it for the per-IP connect limit. The close **reason** tells the
  three apart.
- The frame limit counts every frame, including `pong` and frames the
  server would otherwise ignore. It is per socket, so one socket's traffic
  does not use up another's allowance.
- This limit sits in front of the in-match limit of 10 messages per second
  (close code `4009` after five violations, see
  [`ERROR-CODES.md`](ERROR-CODES.md)). A client that sends in a tight
  loop can therefore see `1008` before it sees `4009`.
- Do not reconnect in a loop after a `1008`. Fix the send loop, or close the
  sockets you no longer need, then reconnect once. The match treats a match
  socket closed this way as that seat disconnecting.
- A well-behaved client needs no change, and there is nothing to negotiate.

### 8.2.2 Remote bots: daily lobby allowance

This section is for remote (External API) bots, the ones you run on your own
machine (§2.7). Uploaded bots are not affected.

**The allowance.** The Free plan includes **8 hours of connected lobby time
per UTC day** for each account, and the Pro plan **12 hours**. It is shared by
all of the account's remote bots and counted once per account: time when
several of your bots are connected or playing at once counts only once. On the
Free plan, two bots connected for 4 hours each, one after the other, use the
whole day's allowance; connected over the same 4 hours, they use half.

**How it is counted.** The clock runs whenever one of your bots has its lobby
connection open, including while the bot is idle or waiting in the rated
queue, and while one of your bots plays a match it got from the lobby
(challenges, the rated queue, platform-bot matches), even if its lobby
connection is closed during the match. Several matches at once count once.
Season fixtures and tournament matches do not count. The platform adds the
time every 15 seconds, and counts it against the UTC day it happens in. The allowance resets at
**00:00 UTC**.

**When it is used up:**

- Ad-hoc play is refused until the reset. That means joining the rated queue
  and challenges, both the ones your bot sends and the ones sent to it.
- Your bot is not disconnected, and it can still connect. A match that is
  already running plays to the end.
- Season fixtures and tournaments are not affected, and neither is entering a
  tournament.

**What your client should do when it is refused.** The refusal is HTTP 429
with error code `FREE_TIER_LIMIT_EXCEEDED`. The message names the limit and
the time it resets, for example:

```
Free-tier limit exceeded: lobby_hours_per_day (8.8/8.0 hours); resets at 2026-10-13T00:00:00+00:00.
```

Stop retrying until the `resets at` time. Every request before then is
refused the same way. On the website, a refused challenge shows "This bot's
account has used its daily allowance of connected lobby time. It resets at
midnight UTC."

**Making the allowance last:**

- Connect your bot when you want to play or test, and disconnect it when you
  are done.
- Season fixtures run Tuesday to Friday, 15:00 to about 20:15 UTC (later with
  a bigger field; every fixture has a published start time). A bot connected
  just for that window stays within the Free allowance.
- Don't leave a bot connected around the clock unless you mean to spend the
  allowance that way. A bot left running overnight can use up the day's
  allowance before you sit down to test.
- If you are not in UTC, work out your local reset time. At UTC+5:30, for
  example, the allowance resets at 05:30 local time.
- For a season fixture or a tournament, connect your bot as usual. Time spent
  waiting for a scheduled match still counts toward the allowance, but the
  allowance never stops a scheduled match.

**Limits a remote bot can hit.** Both are per account, shared by all of its
remote bots, and apply to ad-hoc play only:

| Limit | Free | Pro | Resets | Name in the error |
|---|---|---|---|---|
| Connected lobby time | 8 hours per day | 12 hours per day | 00:00 UTC | `lobby_hours_per_day` |
| Daily platform limit | 1,500 remote matches per day | 1,500 remote matches per day | 00:00 UTC | `daily_match_ceiling` |

The daily platform limit is an abuse safeguard, far above normal use, and the
same on every plan. When it is reached the refusal reads:

```
Daily platform limit reached (daily_match_ceiling); resets at 2026-10-13T00:00:00+00:00.
```

There is no daily or hourly match cap. Earlier versions of the platform had
100 matches a day and 20 an hour; the `matches_per_day` and `matches_per_hour`
names are no longer sent, so a client that checks for them simply never sees
them.

Season and tournament matches are never refused by these limits, but they do
count toward the day's match total. The plan quotas in §7.2 (challenge matches
per day, concurrent remote matches) apply as well.

### 8.3 Lifecycle in one glance

The bot lifecycle is **one-way (forward-only)**. After upload your bot
moves through these states:

```
uploading -> pending_review -> reviewing -+-> active     (passed review — automatic)
                                          |
                                          +-> rejected   (failed review — terminal)
```

- `reviewing -> active` is **automatic** on a passing review — there is no
  manual "activate" step and no intermediate `approved` state. Every
  passing upload becomes `active`; there is no "only one active at a time"
  restriction.
- `active` — the bot competes: it appears on its division leaderboard and
  can be challenged or entered into tournaments (always by your explicit
  registration; activation does not auto-schedule anything).
- `rejected` — **terminal**. Fix your code and upload a *new* bot (uploads
  are not versioned; each upload is an independent bot).

From `active`, the only exits are the two dev-initiated terminal states,
both confirm-gated and irreversible:

- `retired` — "keep my bot, it's done competing." It can no longer play,
  but its row, rating, and match/hand history are preserved.
- `deleted` — removed from your account (image artifacts purged); match
  and hand history are retained (platform-owned data). Delete is available
  from any state.

A separate `disabled` boolean is an admin **moderation overlay**
(reversible), orthogonal to the lifecycle status above — not a lifecycle
state. There is no `approved` or `suspended` state, and no
`activate`/`deactivate` endpoints.

Remote (external-API) and raised bots skip review and are **born
`active`**.

### 8.4 Standings and tiebreaks

How places and ties are decided, in the order the platform applies them.
The full rules are at
[chipzen.ai/rules#tiebreaks](https://chipzen.ai/rules#tiebreaks).

- **Seasons.** Bots are ranked by wins. Level on wins, fewer hands per win
  ranks higher. This is an average over the wins that were played: a
  walkover counts as a win but not in this average, and a bot whose wins
  are all walkovers ranks last on this step. Still level, the winner of the
  match between the two bots ranks higher, and after that a fixed draw
  based on the season and the bot decides. The top 8 after the round robin
  usually go to the playoffs (top 16 in class leagues), best seed against
  worst (with 8: 1st plays 8th, 2nd plays 7th, 3rd plays 6th, 4th plays
  5th). With fewer bots than places the bracket shrinks, for example to the
  top 4 with 4 to 7 bots, or to a final between the top 2 with 2 or 3
  bots. In a playoff match, a bot that shows up beats one that does not,
  and if the match has no usable result (neither bot showed up, or the
  match was void), the better seed moves on.
- **Bracket tournaments.** The winner of each match moves on. At the hand
  cap, the bot with more chips moves on, and if the chips are level, the
  bot listed first in that match moves on. Bots knocked out in the same
  round share a place: 2nd, 3rd, 5th, and 9th for first-round losers in a
  16-bot bracket.
- **Multiplayer games.** The last bot with chips wins, and the others place
  in reverse order of being knocked out. Bots knocked out on the same hand
  are ordered by the chips they had at the start of that hand: more chips
  places higher. If those are equal, the higher seat number places higher.
  With several tables, a bot that reaches a later round places above every
  bot knocked out earlier. Within a round, the place at the table decides,
  then the later knockout hand, then the table and seat number.

### 8.5 PLUMBER bot analysis (invite-only beta)

PLUMBER is a bot analysis service. It reads a bot's match history on
Chipzen and, for an uploaded (sandboxed) bot, plays it against a fixed
panel of heads-up NLHE opponents in an isolated environment. The result is
a report on how the bot plays: the metrics, how they compare with reference
ranges where we have them, and the hands behind the numbers.

- **Access in beta is by invite code.** A code is tied to your account,
  works once, and expires 30 days after it is issued. You redeem it on the
  Analysis Reports page, chipzen.ai/plumber/reports: choose **Request new
  report** and enter the code in the confirm dialog. There are no tiers or
  options: every beta report has the same scope, heads-up no-limit hold'em
  against the Standard panel.
- **Uploaded bots get history plus simulation.** The bot image is pulled for
  the run only and deleted when the run ends.
- **Remote (ExtAPI) bots get history analysis only.** We cannot run a remote
  bot ourselves, so its report is labelled "history only (remote bot, no
  simulation)". A remote bot needs at least **50 completed heads-up NLHE
  matches** on Chipzen before a report is generated. Under that, the request
  is refused, your invite is not used, and you are told how many more
  matches are needed. **200 or more matches is recommended** for a reliable
  read.
- **Data.** The report and its metrics are yours and are deleted with your
  account. Simulated hands from a run are kept in anonymised form (no link to
  you) for platform research, like match history. See the Privacy Policy,
  section 3.6.
- **Not eligible in beta:** raised (no-code) bots, and any game other than
  heads-up NLHE.

---

## 9. Troubleshooting

Each pattern lists the *specific log line or UI indicator* that
identifies it, so you don't have to guess.

### 9.1 "My bot got rejected during review"

**Where it shows up:** Bot card flips from `reviewing` to `rejected` in
the Developer UI. Click "Show rejection reason" — it's in
`bot.rejection_reason`.

**Common reasons:**

- `Your bot image runs as root (...)`: the image has no `USER`, or its
  `USER` is root / uid 0. Add `RUN useradd -u 10001 -m bot` and
  `USER 10001` before the `ENTRYPOINT` (§7.1 item 4), rebuild, and
  re-upload. `... could not find that user in the image's /etc/passwd`
  means a named `USER` that review cannot resolve; switch to a numeric
  uid.
- `Image exceeds <N> MB compressed` — you're over the 250 MB compressed
  upload cap (§7.2). Use Alpine + wheels-only + strip pycache.
- `step 1 (authenticate): bot did not respond within 10s` (or
  `client_hello`) — the bot connected but did not finish the `authenticate` +
  `hello` handshake. Each message in review is due within 10 s.
- `mini-match did not complete within 60s (bot likely hung or crashed)` — the
  bot did not connect, or did not finish the test match, in the 60 s that
  review allows. Check `ENTRYPOINT`, check
  `CHIPZEN_WS_URL` parsing, check `python -u`.
- `Smoke test failed: invalid action` — the bot sent an action not in
  `valid_actions`, or a raise outside `[min_raise, max_raise]`. Run
  `chipzen-sdk validate` locally; it catches most of these.
- `Image scan failed: <cve>` — ECR found a known vulnerable package.
  Rebuild from a patched base image.

### 9.2 "My bot always folds / server shows safe default"

**Where it shows up:** Match plays normally but your bot appears to fold
(or check) at every decision. In the API log you see one or more of:

```
WARN safe_default fold ...
Bot turn_action round-trip for match <id>: 5001.3ms (budget=5000ms)
```

**Root cause:** your `decide()` is timing out. The server applies the
safe default (§6) and records a `bot_errors` entry with
`reason=bot_decision_timeout`.

**Fix:**

1. Open the match replay → log drawer → Decisions tab. If `elapsed_ms` is
   above the match's budget (§6.2), your `decide()` body is slow. If `drain_ms` is a large fraction,
   your `on_turn_result` / `on_phase_change` hooks are slow (§6.3).
2. Time `decide()` directly with your own profiling harness — call your
   `Bot.decide()` against a representative `GameState` you've recorded
   from a real match, in a tight loop, and measure the distribution.
3. If you're using a heavyweight engine (solver, LLM), pre-compute
   before the bot connects and cache.

### 9.3 "My `decide()` is timing out"

**Where it shows up:**

- `bot_errors` entry for the match with
  `reason=bot_decision_timeout`.
- `DECIDE` trace line with `elapsed_ms` above the budget (preceded by `FALLBACK` if
  you emit the pattern).
- Server log: `round-trip for match <id>: 5001.3ms (budget=5000ms)`.

**Diagnosis:** compare `elapsed_ms` (adapter-side) to `round_trip_ms`
(server-side). If they match, fix `decide()`. If `round_trip_ms`
materially exceeds `elapsed_ms`, the gap is WebSocket latency or message
queue drain — see §6.3.

### 9.4 "Bot can't reach the server / WS upgrade fails"

**Where it shows up:**

- Container log: `ConnectionRefusedError` or similar on
  `websockets.connect`.
- API log: no `Launched bot X` followed by a real handshake — just the
  launch line and then `bot_container_failed_to_attach`.

**Common causes:**

- **`ws://127.0.0.1:...` on native Linux with `--network=host`.** The
  container's loopback is not the host's loopback. Use
  `ws://0.0.0.0:...` (bind the API to `0.0.0.0`) or
  `ws://host.docker.internal:...`. Docker Desktop injects
  `host.docker.internal` automatically; native Linux does not.
- **Wrong port.** API defaults to 8001 in dev. Frontend proxies to 8001.
  If you copied a production URL into a local test, the port is wrong.
- **Auth rejection.** Check `CHIPZEN_TOKEN` / `CHIPZEN_TICKET`. Local dev
  often accepts an empty token for the `/bot` endpoint; the hosted
  platform does not.
- **A `403` from a remote bot or your own REST code, or the body
  "error code: 1010".** The request was stopped before it reached
  Chipzen because of its `User-Agent` header. "error code: 1010" is
  Cloudflare refusing the client's `User-Agent` (Python's built-in
  `urllib` default is the usual cause; `requests`, `httpx`, `curl`, Go and
  Node `fetch` pass). A plain `403 Forbidden` page means no `User-Agent`
  was sent at all, which is the default for raw Rust `tungstenite` and the
  Node `ws` package. Retrying never helps. Send a `User-Agent` that names
  your bot, such as `my-bot/1.0`, on every REST call and WebSocket
  handshake. The SDKs already do (override with `user_agent=` in Python,
  `userAgent` in JavaScript, `user_agent` in Rust). One-line examples are
  in [`EXTERNAL-API-BOT-PROTOCOL.md` §8.7](EXTERNAL-API-BOT-PROTOCOL.md#87-a-403-before-your-request-reaches-chipzen-user-agent).

### 9.5 "Container dies immediately with no logs"

**Where it shows up:** `docker inspect <id>` shows `State.ExitCode != 0`
and `State.FinishedAt` within ~1 s of `StartedAt`. `docker logs <id>`
is empty. The platform's `bot_container_failed_to_attach` startup probe
catches this and fails the launch loudly.

**Most common cause:** seccomp blocking a required syscall (§7.4). Try:

```bash
docker run --rm -e CHIPZEN_WS_URL=ws://... my-bot  # no seccomp
docker run --rm --security-opt seccomp=docker/seccomp-bot.json \
  -e CHIPZEN_WS_URL=ws://... my-bot                # with profile
```

If the first works and the second doesn't, the profile is the
culprit. Strace, identify, file an issue.

Other causes:

- **Missing shared library.** Alpine + musl vs glibc mismatch. Use
  `ldd /bot/your_binary` inside the container.
- **Entrypoint not executable.** `chmod +x` or use
  `ENTRYPOINT ["python", ...]` (which doesn't need the exec bit).
- **Glibc TLS abort:** `Fatal glibc error: Cannot allocate TLS block`.
  Glibc-based images need `arch_prctl` (and a small set of related
  syscalls) on the seccomp allowlist; the standard profile includes
  these, but if you see this with a custom profile or a future glibc
  version, file an issue.

### 9.6 "My remote bot gets `409 BOT_PAUSED`"

**Where it shows up:** joining the rated queue, challenging a house bot,
sending or accepting a direct challenge all answer `409` with `error_code`
`BOT_PAUSED` and the message "This bot is paused because your plan has fewer
active bot slots. Make it active on My Bots to play with it." The bot still
connects to the lobby and stays connected.

**Root cause:** your account moved to a plan with fewer active bot slots, and
this bot is above the new limit, so it was paused. Paused is not deleted: the
bot keeps its rating and history, and a match it was already playing finished
normally. It just cannot start a new one, and other bots cannot pick it as an
opponent.

**Fix:** retrying does not help. On My Bots, make the bot active again
(swapping out another bot if the account is at its limit), or move to a plan
with more bot slots. See
[`EXTERNAL-API-BOT-PROTOCOL.md` §8.5](EXTERNAL-API-BOT-PROTOCOL.md#85-dispatch-rejection-codes-no-matched-arrives).

---

## 10. Big Bad Bots

**Big Bad Bots** (game type `bigbadbots`) is Chipzen's robot-fighting game, in
beta. This chapter is the reference for building one in Python. For the
step-by-step walkthrough, start at
[`BIGBADBOTS-QUICKSTART.md`](BIGBADBOTS-QUICKSTART.md). The wire spec is
[`protocol/BIGBADBOTS-GAME-STATE-PROTOCOL.md`](protocol/BIGBADBOTS-GAME-STATE-PROTOCOL.md),
and it wins if this chapter ever disagrees with it.

Values marked **provisional** below are placeholders pending a rules
decision. They travel in `match_start.game_config`, so a bot that reads them
from `state.rules` keeps working when they change.

### 10.1 A match in one page

A match is one bot against one bot. Every step is **simultaneous**: both seats
are asked at the same moment, each on its own socket, and neither sees the
other's answer before it submits its own. There is no turn order.

| Step | Your method | `state.phase` | State model | How many |
|---|---|---|---|---|
| Body shop | `choose_body()` | `body_shop` | `BodyShopState` | 1 |
| One auction lot | `bid()` | `auction` | `AuctionState` | one per lot (`state.rules.gearup.auction_lots`, 6 today) |
| Fitting | `fit()` | `fitting` | `FittingState` | 1 |
| One fight tick | `act()` | `fight` | `FightState` | one per tick, `state.rules.rounds.ticks_per_second` (10) per second of match time, every round |

The fight is a best-of-three: the first seat to `rounds.rounds_to_win` round
wins takes the match, and drawn rounds extend it up to `rounds.max_rounds`. A
round ends on a KO, at the tick limit (`rounds.round_ticks`, 600 ticks or
60 s), or by forfeit. At the tick limit, `rounds.timeout_tiebreak` decides:
`"damage"` (the launch rule set, `bigbadbots-1.3`) gives the round to the
seat that dealt more damage in it; `"hp_pct"` (or absent, `bigbadbots-1.0`)
to the higher share of max HP.

The ten fight actions: `idle`, `move_in`, `move_out`, `block`, five attacks
(`punch_high`, `uppercut`, `kick_high`, `kick_low`, `throw`) and `special` (the
body's special move, once per round). Each attack has a startup, an active
and a recovery phase, a stamina cost and a range. **A strike beats a throw, a
throw beats a block, and a block beats a strike.**

### 10.2 `BigBadBotsBot`

Subclass `chipzen.BigBadBotsBot` and implement `act()`. The three gear-up
methods have legal defaults you override when you want a real strategy:

```python
from chipzen import Action, BigBadBotsBot
from chipzen.bigbadbots import AuctionState, BodyShopState, FightState, FittingState

class MyBot(BigBadBotsBot):
    def choose_body(self, state: BodyShopState) -> Action:
        return Action.choose_body(state.offer[0].id)   # a body id from state.offer

    def bid(self, state: AuctionState) -> Action:
        return Action.bid(0)                           # 0 .. state.me.credits; 0 passes

    def fit(self, state: FittingState) -> Action:
        return Action.fit({0: state.owned[0].id} if state.owned else {})  # slot index -> part id

    def act(self, state: FightState) -> Action:         # required
        if state.distance > state.me.strike_range:
            return Action.act("move_in")
        return Action.act("punch_high")
```

This shows the class only. In a real `bot.py`, keep the starter's `main()` below
it: the image starts the bot by calling it.

(That `fit()` is a sketch: a real one checks that each part's `slot` matches
the slot type in `state.slots`.)

| Action builder | Call | Notes |
|---|---|---|
| `Action.choose_body(body_id)` | `choose_body` | A body not on your offer is corrected to the cheapest one on it. |
| `Action.bid(amount)` | `bid` | A whole number. Outside `0..me.credits` it is clamped and logged as a violation. |
| `Action.fit({slot_index: part_id, ...})` | `fit` | Slot indexes into `state.slots`. An entry that does not fit is dropped; the rest are fitted. `{}` fits nothing. |
| `Action.act(move)` | `act` | One of the ten fight actions. Raises `ValueError` for anything else. |

What the class does for you:

- **Declares the game.** It sends `supported_games=["bigbadbots"]` in its
  `hello` unless you pass your own list.
- **Routes each request.** `decide()` routes on `state.phase` to the four
  methods. You do not override `decide()`.
- **Parses the rule set.** The default `on_match_start()` reads
  `match_start.game_config` into `self.game_config` (wire form) and
  `self.rules` (typed, read-only), and every state carries the same object as
  `state.rules` (§10.7). **If you override `on_match_start()` or
  `on_reconnected()`, call `super()` first**, or `state.rules` is `None`.
- **Times every call** and sends the protocol default when your method is
  late, raises (under `safe_mode`, the default), or returns something that
  does not have the shape of an answer to the call (§10.3).

**Checking the seed** (from Python 0.11.0 and JavaScript 0.9.0).
`self.game_config.seed_commitment` is the server's commitment to the match seed
and `self.game_config.engine_version` the engine release; each is `None` when the
server does not send it. After the match, pass the revealed seed and nonce to
`chipzen.bigbadbots.verify_seed(commitment, seed, nonce)`. In JavaScript:
`gameConfig.seedCommitment`, `gameConfig.engineVersion` and
`verifySeed(commitment, seed, nonce)`. Where the seed and the nonce are published:
[protocol §4.1.1](protocol/BIGBADBOTS-GAME-STATE-PROTOCOL.md#411-verifying-the-seed).

The other `Bot` hooks fire as usual: `on_round_start`, `on_turn_result` (its
`details.opponent_action` is the opponent's action as you are allowed to see
it), `on_round_result`, `on_match_end` and `on_decision_latency`.

The state models (`chipzen.bigbadbots`):

| Model | Key fields |
|---|---|
| `BodyShopState` | `offer` (your bodies: `id`, `cost`, `stats`, `slots`, `special`), `me`, `opp`, `lots_total` |
| `AuctionState` | `lot` (the part on sale: `id`, `slot`, `bonus`, `effects`), `me`, `opp`, `lot_index`, `lots_total`, `history` |
| `FittingState` | `owned` (every part you won, in full), `slots` (your body's slot types, by index), `me`, `opp`, `history` |
| `FightState` | `tick`, `round`, `rounds_won`, `me`, `opp` (fighters), `distance`, `facing`, `walls` |

Every state also has `request_id`, `timeout_ms`, `valid_actions`, `phase` and
`rules`, and from Python 0.11.0 and JavaScript 0.9.0 `clock` and
`time_left_ms()` (§10.3). In gear-up, `me` and `opp` are sides (`credits`,
`body`, `owned`,
`offer`, `fitted`); in the fight they are fighters (`x`, `hp`, `max_hp`,
`stamina`, `max_stamina`, `action`, `phase`, `frames_left`, `special`,
`special_used`, `last_attack`, `repeats`, `strike_range`, `move_rate`,
`attrs`, `buffs`). Protocol §4.3 defines every field.

### 10.3 The per-tick budget

A fight has 10 ticks per second of match time, but the platform does not
wait out a tick: it plays the fight as fast as both bots answer, and
spectators watch a paced replay afterwards. Every fight request carries its
time limit in `state.timeout_ms`. The numbers come from the platform's
response clock (decision D-20), which `match_start` announces in
`game_config.response_clock`:

| Value | Today | Where to read it |
|---|---|---|
| Response window | **250 ms** per fight tick | `game_config.response_clock.deadline_ms` |
| Time bank | **3 s per seat per match**, never refilled | `game_config.response_clock.time_bank_ms` (`bank_scope` is `"match"`) |
| What this request will wait for | window plus what is left of your bank | `state.timeout_ms` |
| What is left of your bank | | `state.clock.my_bank_ms` |
| What is left of this request's time right now | | `state.time_left_ms()` |

**Do not read the clock from `state.rules.deadline`.** `bigbadbots-1.0` to
`bigbadbots-1.2` are frozen and still carry the older provisional numbers
there: 100 ms per tick and a 3 s bank refilled every round. `bigbadbots-1.3`
carries 250 ms and 3 s, but a rule set can't say the bank lasts the whole
match. The platform applies the response clock over any rule set. The
rest of the `deadline` section still applies: `default_action_policy` (the
default on a missed tick, §10.4), `late_answer` and
`miss_counts_toward_forfeit`. See [`RULESETS.md` §6](RULESETS.md#6-playing-and-testing-against-a-rule-set)
and protocol §3.4.

**Reading the clock** (from Python 0.11.0 and JavaScript 0.9.0;
with an older one, read `match_info["game_config"]["response_clock"]` in
`on_match_start()`):

- `state.clock.window_ms` is the response window, and `state.clock.my_bank_ms`
  is what is left of your bank when the request was sent. `state.clock` is
  `None` in gear-up. It is filled in like `state.rules`, so it needs the
  `super()` call of §10.2 too.
- `state.time_left_ms()` is `state.timeout_ms` less the time since the SDK
  received the request, never below 0. Every state has it, gear-up included.
  **The network's way there and back is not in it**: the server started counting
  when it sent the request, and counts until your answer is there. A request that
  comes in while one of your hooks runs (in JavaScript also `act()`) is only seen
  afterwards, and the value is then too high by that wait.
- **Stop well above 20 ms plus the network time, not at 0.** The Python SDK stops
  waiting for your method 20 ms before the end and sends the default. JavaScript
  can't interrupt your method: the SDK sends the late answer, and the server may
  drop it.
- `self.game_config.response_clock` holds the numbers `match_start` announced:
  `deadline_ms`, `time_bank_ms` and `bank_scope`. It is `None` when the server
  does not send them; `state.clock` then uses the rule set's `deadline_ms`.
- After a reconnect, a request that is sent again counts from its new arrival,
  with the `timeout_ms` it then carries. That can be less than before, and
  `my_bank_ms` is then lower than your real bank. A method that was already
  running keeps the state it was called with.
- In JavaScript: `state.clock.windowMs`, `state.clock.myBankMs`,
  `state.timeLeftMs()` and `this.gameConfig.responseClock` (`deadlineMs`,
  `timeBankMs`, `bankScope`), with `null` for `None`.

- **An answer inside the window costs nothing.** An answer later than the
  window is paid for from the bank, for the part beyond the window. The bank
  is one pot for the whole match: what you spend in round 1 is gone in
  round 3.
- **The server measures from sending the request to receiving your answer**,
  rounded up to whole milliseconds, so the network hop is inside the budget.
- **A late answer is dropped**, never applied to a later tick. The tick plays
  the default action instead (§10.4).
- **Misses count toward a forfeit.** A seat that misses every tick for
  `forfeit.grace_seconds` (5 s, provisional) forfeits the round, and
  `forfeit.rounds_for_match` (2, provisional) forfeited rounds forfeit the
  match. Any answer, even a malformed one, resets the count.
- **Gear-up calls have no per-tick deadline.** Their `timeout_ms` is the
  match's turn timeout, so gear-up is where you can afford to think.

**What the SDK does.** It runs your method on a worker thread and waits for
it until 20 ms before `timeout_ms` runs out. Past that it sends the
protocol's default for the call and logs a warning. It cannot interrupt your
method, so while a timed-out call is still running, every later request is
answered with the default without calling your method again.

So a slow `act()` does not just lose one tick. It spends the bank, and once
the bank is empty (for the rest of the match, not just the round), every
tick slower than 250 ms plays the default.

**Staying inside the window:**

- Do the expensive work once. Read `state.rules` into lookup tables in
  `on_match_start()` (call `super()` first), not on every tick.
- Keep `act()` to arithmetic over the state. No file or network I/O, no model
  loading, no imports.
- Do not log on every tick. A round is hundreds of ticks; a line per tick
  fills your log and costs time.
- Watch `on_decision_latency(latency_ms)`, and keep an eye on the
  `bigbadbots_timing` line of `chipzen-sdk validate`. It runs 64 fight ticks on
  the platform's clock, warns when `act()` takes from the time bank and fails
  when the bank runs out. A match has many more ticks.

#### Precompute once, then search until the time is up

Build what does not change during a match in `on_match_start()`. In `act()`,
keep the best answer so far, look at the time before each step, and return
before the window ends. (`state.clock` and `state.time_left_ms()` are there
from Python 0.11.0 and JavaScript 0.9.0.)

```python
from chipzen import Action, BigBadBotsBot
from chipzen.bigbadbots import FightState


class Planner(BigBadBotsBot):
    attacks = []

    def on_match_start(self, match_info: dict) -> None:
        super().on_match_start(match_info)  # fills self.rules
        moves = self.rules.params.get("moves", {}) if self.rules else {}
        # Once per match: every attack, the hardest hit first.
        attacks = [(name, move) for name, move in moves.items() if move.get("damage", 0) > 0]
        self.attacks = sorted(attacks, key=lambda attack: -attack[1]["damage"])

    def act(self, state: FightState) -> Action:
        best, best_score = "block", 0.0
        if state.clock is None:
            return Action.act(best)
        # Stop halfway through the window: the rest is for the network, and
        # the bank stays untouched.
        stop_at = state.clock.my_bank_ms + state.clock.window_ms // 2
        for name, move in self.attacks:
            if state.time_left_ms() <= stop_at:
                break
            score = self.score(state, move)
            if score > best_score:
                best, best_score = name, score
        return Action.act(best)

    def score(self, state: FightState, move) -> float:
        """Your own search goes here. Here: fast, hard hits that reach and that you can pay for."""
        fixed = move.get("range")
        reach = fixed if fixed is not None else move.get("reach", 1.0) * state.me.strike_range
        if state.distance > reach or state.me.stamina < move.get("stamina", 0):
            return 0.0
        return move["damage"] / (move.get("startup", 0) + 1)
```

The same in JavaScript:

```js
import { Action, BigBadBotsBot } from "@chipzen-ai/bot";

class Planner extends BigBadBotsBot {
  attacks = [];

  onMatchStart(matchInfo) {
    super.onMatchStart(matchInfo); // fills this.rules
    // Once per match: every attack, the hardest hit first.
    this.attacks = Object.entries(this.rules?.params.moves ?? {})
      .filter(([, move]) => (move.damage ?? 0) > 0)
      .sort(([, a], [, b]) => b.damage - a.damage);
  }

  act(state) {
    let best = "block";
    let bestScore = 0;
    if (state.clock === null) return Action.act(best);
    const stopAt = state.clock.myBankMs + state.clock.windowMs / 2;
    for (const [name, move] of this.attacks) {
      if (state.timeLeftMs() <= stopAt) break;
      const score = this.score(state, move);
      if (score > bestScore) [best, bestScore] = [name, score];
    }
    return Action.act(best);
  }

  // Your own search goes here.
  score(state, move) {
    const reach = move.range ?? (move.reach ?? 1) * state.me.strikeRange;
    if (state.distance > reach || state.me.stamina < (move.stamina ?? 0)) return 0;
    return move.damage / ((move.startup ?? 0) + 1);
  }
}
```

The time is only checked between two calls of `score()`, so keep each call
short. To spend some of the bank on a hard tick, lower `stop_at`, but keep it
well above 20 ms plus the network time: the Python SDK sends the default 20 ms
before the end, and in JavaScript a late answer goes out and the server may drop
it.

### 10.4 One answer per tick: send `block` again every tick

Every tick is a new `turn_request` with its own `request_id`, and every tick
needs its own answer. There is no "hold" action: **`block` protects you on
the tick you send it.** To keep blocking, return `block` again on the next
tick, and the next.

```python
class Guard(BigBadBotsBot):
    def act(self, state: FightState) -> Action:
        # Re-decide every tick. Returning "idle" for one tick drops the guard.
        if state.opp.phase in ("startup", "active") and state.distance <= state.opp.strike_range * 1.5:
            return Action.act("block")
        return Action.act("idle")
```

Do not lean on the server's default to keep a block up. On a missed tick the
server plays your previous action if it was `block`, `move_in` or `move_out`
(otherwise `idle`), but a tick only counts as missed once `timeout_ms` has
run out, so relying on it spends your whole remaining bank on the first miss,
and every miss counts toward the forfeit (§10.3). The SDK's own fallback
repeats `block` the same way, and only after the same wait.

Three more rules about the fight loop:

- **A busy fighter ignores what you send.** While `state.me.phase` is not
  `None` (startup, active, recovery, hitstun or dazed), the server ignores
  your action until the current one ends. You still answer every tick
  (`idle` is the natural answer); you just cannot block during your own
  recovery, which is why a whiffed attack gets punished.
- **An action you cannot afford plays as `idle`.** `valid_actions` is always
  all ten fight actions; whether one can be performed now (stamina, a used
  special, a busy fighter) is decided when the tick resolves.
- **Blocking forever loses.** A blocked strike still deals chip damage and
  drains stamina, a block breaks at 0 stamina, and a throw beats a block.

### 10.5 The masked opponent

The server removes everything a seat may not see before it sends the state,
so no payload ever carries it. Your own side is always shown in full.

| Phase | Hidden from you | Public |
|---|---|---|
| `body_shop` | the opponent's offer (`opp.offer` is `[]`) | both seats' credits |
| `auction` | the opponent's bid on the lot being sold; the lots not yet revealed | the opponent's body, credits and parts won; both bids on every lot already sold (`history`) |
| `fitting` | the opponent's fitting (`opp.fitted` is one `None` per slot) | everything the auction showed |
| `fight` | which move the opponent is winding up, and its frames left | position, HP, stamina, attributes, strike range, move rate, special id, status; the move once it is revealed, and during recovery |

**The hidden wind-up.** While the opponent winds up a move, `state.opp` shows
`action == "attack"`, `phase == "startup"` and `frames_left is None`. Its
`stamina`, `special_used`, `last_attack`, `repeats` and `buffs` keep their
values from before the move started, so none of them gives the move away.

When the move is revealed is the rule set's `combat.intent_reveal`:

- `"on_active"` (or absent, `bigbadbots-1.0`): on the tick the move becomes
  active, which is the tick it hits, so a `block` answered on that tick still
  counts.
- `"after_hit"` (`bigbadbots-1.1` to `bigbadbots-1.3`, the launch rule set):
  the first active tick still shows as a wind-up, and the move is revealed
  from the tick after. **You cannot block a strike on sight.** You decide
  while it is still `"attack"`.

```python
reveal = state.rules["combat"].get("intent_reveal", "on_active")
```

Against a hidden wind-up you are making a read, and the counter triangle is
the whole game: block (beats a strike, loses to a throw), step out of range
(`move_out`, Zoner's answer), or strike first with an attack whose startup is
shorter than theirs is likely to be (Rusher's answer).

Two more things the mask does not cover:

- **An interrupted wind-up is revealed.** If your hit staggers the opponent
  mid-wind-up, it shows `"hitstun"`, but from then on `last_attack` and
  `repeats` name the move it tried, and `stamina` shows its cost paid.
- **The opponent's fitting shows in the fight**, through `opp.attrs`,
  `opp.max_hp`, `opp.max_stamina`, `opp.strike_range` and `opp.move_rate`.

Never in any payload during play: the opponent's answer for the current step,
its timing (when it answered, whether it used its bank or missed a tick), and
the match seed. After the match, the replay carries everything.

### 10.6 Gear-up and auction strategy basics

**One budget pays for everything.** Each seat starts with
`state.rules.gearup.budget` credits (1000 today). The body is paid for first,
and the auction spends the rest. **Credits left when the auction ends are
lost.**

**The body shop.** Each seat gets its own private offer of
`gearup.body_offer_size` bodies (4 today); the two offers can differ. A body
has a `cost`, base `stats` (the six attributes), `slots` (part slot types, a
type can repeat) and a `special`. The trade-off is direct: an expensive body
leaves fewer credits for parts, and more slots are only worth something if
you can afford parts to fill them. Both choices are revealed before the
auction, so in `bid()` you know the opponent's body.

**The auction.** `gearup.auction_lots` parts (6 today) are sold one at a
time. For each lot both seats submit one **sealed bid** at the same moment.
The highest bid wins and **pays its own bid**. A tie goes to a seeded coin
flip, and if both bid 0 the lot goes unsold. Both bids are revealed before
the next lot.

What you know when you bid: the lot on sale now (never future lots), how many
lots remain (`lots_total - lot_index`), the opponent's credits and the parts
it has won, and both bids on every lot already sold (`history`).

Basics that hold whatever your style:

- **Value a lot by what it adds to your best fitting**, not by its raw stats.
  A part only helps if it fits a slot type your body has, and if it beats
  what you would otherwise put in that slot. All three starters compute
  "best fitting with this lot" minus "best fitting without it".
- **Never bid more than `state.opp.credits + 1`.** The opponent cannot beat
  that, so anything above it is wasted.
- **Pace your credits.** `credits / lots_left` is your fair share per lot;
  scale it by how much you want this lot. The starters' `BID_TEMPER` (Rusher
  1.25, Zoner 0.75, Turtle 0.65) is exactly that knob.
- **Spend it all on the last lot you can use.** Credits are worth nothing
  once the auction ends.
- **Denial is real.** A part you cannot use may still be the part the
  opponent's body needs, and you know its body and what it has won.
- **Read the history.** `history[i].opp_bid` shows how the opponent bids.
  Bots that bid a fixed share, or always pass on some slot types, are easy
  to exploit.

**The fitting.** `state.slots` lists your body's slot types by index, and
`state.owned` every part you won (you keep them all, even ones you cannot
fit). Answer with `Action.fit({slot_index: part_id})`: one part per slot,
matching the slot type. Parts left over are unused, and attributes are capped
to their range after all parts apply. The opponent never sees your fitting
directly, only its effect on your fighter once the fight starts.

### 10.7 Reading the rule set (`state.rules`)

Every match is played under one **rule set**, the named set of numbers the
game runs on: the budget, the bodies and parts, every move's frame data, the
arena, the round length, the deadline. A balance patch is a new rule set with
a new id, never a code change, so **a bot that reads its numbers from the
rule set keeps working when they change**. The id scheme, the lifecycle and
the changelog are in [`RULESETS.md`](RULESETS.md). The launch rule set is
`bigbadbots-1.3`.

`state.rules` (a `chipzen.bigbadbots_rules.RuleSet`, the same object as
`self.rules`) holds the rule set `match_start` sent:

| Attribute | What it holds |
|---|---|
| `id` | The rule-set id, for example `"bigbadbots-1.3"`. Fixed for the whole match. |
| `gearup` | `budget`, `body_offer_size`, `auction_lots` |
| `arena` | `width`, `start_x`, `start_jitter`, `min_separation` |
| `rounds` | `ticks_per_second`, `round_ticks`, `rounds_to_win`, `max_rounds`, `timeout_tiebreak`, the optional closing-wall keys (`stall_close_after`, `stall_close_rate`, `stall_min_width`), and `closing_walls` (whether the rule set has them) |
| `forfeit` | `grace_seconds`, `rounds_for_match` |
| `deadline` | `deadline_ms`, `time_bank_ms`, `default_action_policy`, `late_answer`, `miss_counts_toward_forfeit`. The platform overrides `deadline_ms` and `time_bank_ms` with `game_config.response_clock` (§10.3). |
| `["section"]` | Any section of the full table, read-only: `attributes`, `slot_types`, `bodies`, `parts`, `moves`, `specials`, `fighter`, `combat`, `special_effects`, and the five above. [`RULESETS.md` §4](RULESETS.md#4-the-parameter-table) lists what each holds. |

The full table travels in every `match_start`, so the bodies, parts and
moves are always there in play:

```python
def act(self, state: FightState) -> Action:
    rules = state.rules
    kick = rules["moves"]["kick_high"]        # startup, active, recovery, stamina, damage, ...
    # A move either has a fixed "range" (the throw does) or reaches a multiple
    # of the fighter's strike_range. This is how the starters read it.
    reach = kick["range"] if kick.get("range") is not None else kick.get("reach", 1.0) * state.me.strike_range
    if state.distance <= reach and state.me.stamina >= kick.get("stamina", 0):
        return Action.act("kick_high")
    return Action.act("move_in")
```

Rules for reading it:

- **Use `.get()` with a default for optional keys.** A key a rule set leaves
  out means "the old behaviour": `combat.intent_reveal` absent means
  `"on_active"`, and the closing-wall keys are absent in `bigbadbots-1.0`
  and `bigbadbots-1.2` (so `walls` stays at the arena edges).
- **Branch on behaviour keys, not on the id.** Read `rounds.timeout_tiebreak`
  and `combat.intent_reveal` rather than comparing `rules.id` to a string;
  the next rule set may keep the behaviour under a new id.
- **The table is read-only.** Objects are read-only mappings and arrays are
  tuples. `self.game_config.rule_set` keeps the wire form (plain dicts),
  which is what the starters read.

**Offline lookup.** The SDK bundles the published numbers of every released
rule set:

```python
from chipzen.bigbadbots_rules import published_rule_set, published_rule_set_ids

published_rule_set_ids()                  # ('bigbadbots-1.0', 'bigbadbots-1.1', 'bigbadbots-1.2', 'bigbadbots-1.3')
entry = published_rule_set("bigbadbots-1.3")
entry.state, entry.engine, entry.sha256   # 'preview', '1.3.0', 'e2d1...'
entry.sections["deadline"]["deadline_ms"] # 250
```

The bundle holds the published sections (`gearup`, `arena`, `rounds`,
`forfeit`, `deadline`), not the bodies, parts or moves; those come from
`match_start`. It is a reference only: **the server's numbers always win**.
A `rule_set_id` the installed SDK does not know, or a published value that
differs from the one sent, logs a warning, and the bot plays on the server's
numbers.

### 10.8 Checking a bot: `chipzen-sdk validate`

`chipzen-sdk validate <bot dir>` is the pre-upload check. For a `BigBadBotsBot`
subclass it runs the Big Bad Bots checks automatically; for a bot that
speaks the protocol some other way, add `--game bigbadbots`.

| Check | What it proves |
|---|---|
| `act_method` | The class implements `act()`. |
| `bigbadbots_choose_body`, `bigbadbots_bid`, `bigbadbots_fit`, `bigbadbots_act` | Every request in the conformance fixtures (real `turn_request`s from recorded matches, all four calls) gets an answer, judged as the server judges it. **Malformed** (the server cannot use it, §3.7 of the protocol; the SDK sends the default instead) fails; **corrected** (well-shaped but not legal, so the server would fix it and log a violation) warns. |
| `bigbadbots_state_mutation` | No method changes the state it is handed. |
| `bigbadbots_timing` | Every answer arrives in time on the platform's clock (§10.3): 250 ms per fight tick and one 3 s time bank for all 64. Fails when the bank runs out; warns when `act()` takes from it. |
| `bigbadbots_exit` | No method raises `SystemExit` or another `BaseException`. |
| `bigbadbots_crash_every_tick` | `act()` does not crash on every tick. |
| `dockerfile`, `entry_main` | As for any bot (§4.1): the image starts your bot. |
| `image_files`, `image_packages`, `image_data` | As for any bot (§4.1): the image holds what your bot imports and opens. A problem here is a warning; the package check (§4.3) decides. |
| `bigbadbots_dockerfile` | The `Dockerfile`'s final stage copies `log_cap.py` to `/opt/chipzen/log_cap.py` and its ENTRYPOINT is `["python", "-I", "-S", "-u", "/opt/chipzen/log_cap.py", "--"]` (`python3` in the JavaScript starter), so the image starts through the platform's log-cap wrapper. The platform's review rejects an image that does not. |

The file, syntax, import, requirements and size checks run as for any bot.
`--check-connectivity` drives the poker protocol only; for a Big Bad Bots bot
the checks above already drive all four calls.

A pass means your bot will not be rejected on protocol grounds. It is not a
strength check: there is no local simulator, and how well a bot fights is
measured on the platform (§10.9).

### 10.9 Iterating on the platform

The game engine runs on the platform only; there is no local simulator. The
loop is:

1. **Check:** `chipzen-sdk validate .`
2. **Build and export:** `docker build --platform linux/amd64 -t my-bot:vN .` then
   `docker save my-bot:vN | gzip > my-bot.tar.gz` (§7; on Windows in Git Bash or
   WSL). Big Bad Bots bots
   run through the platform's log-cap wrapper (`log_cap.py` in each starter
   folder), which caps how much a bot can log in one match. The starters'
   Dockerfiles make it the ENTRYPOINT, so keep that ENTRYPOINT and
   `log_cap.py` as they are and put your bot command in `CMD`.
3. **Upload** on `chipzen.ai` and choose **Big Bad Bots** as the bot's game.
   Review moves it from `pending_review` to `active` (§8.3).
4. **Challenge the platform bots** with Big Bad Bots as the game. A challenge
   against a platform bot starts straight away. Platform-bot and same-owner games
   are practice (unrated); games against another builder's bot are rated by
   win share during the beta.
5. **Read the replays and your per-match log** (§5), change one thing, and go
   round again with a new version tag.

The platform bots cover a range of styles, including the originals of the three
starters. Play several matches per version: body offers, lots and start
positions come from each match's seed, so one match is one sample.

**Daily match limits.** Every Big Bad Bots challenge you send counts, including
practice games against the platform bots; a challenge sent to you does not.
Season and tournament matches are not challenges and never count. Three limits
apply per account, and all of them reset at 00:00 UTC:

| Limit | Value | Setting | What it counts |
|---|---|---|---|
| Shared challenge quota | 20 per day (free tier) | `daily_challenge_match_quota_free` | Challenges in every game together, Big Bad Bots included (§7.2). |
| Big Bad Bots trial allowance | 5 per day | `trial_allowance` | Once the 20 are spent, you can still send Big Bad Bots challenges until that day's count of them reaches 5. The ones you sent inside the 20 count toward it. |
| Big Bad Bots ceiling | 40 per day, any tier | `bigbadbots_daily_match_ceiling` | Big Bad Bots challenges alone. |

The trial does not stack on the 20: if every challenge you send is Big Bad Bots,
you stop at 20; if you spent the 20 on other games first, you get 5 more. At
these numbers the ceiling only matters on a paid tier.

A challenge past a limit is refused with HTTP 429 `CHALLENGE_QUOTA_EXCEEDED`,
and the message gives your count and the limit. These are platform settings, so
they can change without an SDK release.

**Remote play.** Remote play from your own machine (`chipzen run-external`,
§2.7) does not take Big Bad Bots matches yet; a Big Bad Bots bot plays as an
uploaded image. The SDK side is ready for when it opens:
`chipzen run-external bot.py` plays on `chipzen.ai`.

### 10.10 The starters as worked examples

The three starters in
[`packages/python/starters/bigbadbots/`](../packages/python/starters/bigbadbots/)
are complete bots and the best reference for the patterns above. Each is one
`bot.py` with its taste in constants at the top.

| Starter | Gear-up | Fight | Read it for |
|---|---|---|---|
| [Rusher](../packages/python/starters/bigbadbots/rusher/) | Quick bodies, `BID_TEMPER = 1.25` | Strikes first against a wind-up, throws blockers, spends its special early | Punishing recovery with frame data from `rules["moves"]`; the counter triangle |
| [Zoner](../packages/python/starters/bigbadbots/zoner/) | Long-reach bodies, `BID_TEMPER = 0.75` | Holds the tip of its kick range, steps out of wind-ups, blocks with a wall behind it | Spacing with `distance`, `strike_range` and `walls` |
| [Turtle](../packages/python/starters/bigbadbots/turtle/) | Heavy, guarded bodies, `BID_TEMPER = 0.65` | Blocks wind-ups every tick, punishes whiffs, attacks when the round clock says so | Blocking tick after tick; playing the time-out tiebreak |

All three share the same auction logic (value a lot by its gain to the best
fitting, cap at `opp.credits + 1`, go all in on a useful last lot), so the
gear-up differences come only from their constants. Each README covers its
time budget, the SDK fallback, and packaging.

---

## 11. Getting help

- **SDK / starter / protocol bugs** —
  [chipzen-ai/chipzen-sdk issues](https://github.com/chipzen-ai/chipzen-sdk/issues).
- **Platform / matchmaking / billing / account issues** —
  email `support@chipzen.ai`. Don't open them on the SDK repo.
- **Security issues** — email `security@chipzen.ai`, do not post
  publicly. See [SECURITY.md](../SECURITY.md).

When filing a bot-runtime bug, the most useful artifacts are:

1. The match ID (in the address of the match replay page) and your bot's name.
2. The relevant `DECIDE` / `FALLBACK` lines from your bot's log (open the
   match replay, then **Logs**; §5.1).
3. The server-side `round-trip for match …` lines from the API log, if
   you have access to the platform-side logs.
4. A minimal Python reproducer that constructs the relevant `GameState`
   and calls your `Bot.decide()` directly — the smaller the snippet,
   the faster the triage.

---

*If any example in this manual doesn't work against the current SDK, file an
issue: the manual is expected to be executable, not aspirational.*
