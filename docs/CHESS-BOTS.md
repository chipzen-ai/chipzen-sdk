# Chess bots

Chess support is in `chipzen-bot` 0.8.0 and later
(`pip install -U chipzen-bot`, in a
[virtual environment](QUICKSTART.md#1-prerequisites)). The rule set this page follows, `chess-1.0`,
is frozen, and this page and the SDK follow the platform's chess Layer 2
dialect.

This page is for building a chess bot with the Python SDK: what your bot
receives, what it answers, how the clock works, what happens to a bad answer,
and the two starters. Fog of War, a separate game on the same engine, is
section 8. Running a chess bot on your own machine instead of uploading it is
section 9.

## 1. The game

Standard chess under the FIDE Laws, rule set `chess-1.0`:

- Two seats. Seat 0 plays White in a match and moves first. **A seat number
  is not a colour:** read `state.side`.
- Moves are UCI strings: `e2e4`; promotions with a lower-case piece letter,
  `e7e8q`; castling as the king's two-square move, `e1g1` / `e1c1`.
- Draws are automatic: stalemate, insufficient material, threefold repetition,
  the 50-move rule (and FIDE's fivefold and 75-move rules behind them), and a
  draw at 300 plies. Bots cannot claim or offer draws.
- A bot that misses a move (silence, a disconnect, a late answer, or no legal
  answer before its time runs out) loses on time, except that running out of
  time when the opponent cannot mate is a draw (FIDE 6.9). There is no default
  move: the first miss ends the game.
- Every number here comes from the rule set, which every match sends in
  `match_start.game_config.rule_set` (section 2.1). Read it from there; never
  hard-code it.

A second rule set, `chess-armageddon-1.0`, is a bracket's tie-break game: the
same game, but every draw counts as a win for Black, and Black's bank is
smaller (48 s against White's 60 s). A match plays it only when its
`game_config.rule_set_id` names it.

**No chess rules in the SDK.** Chipzen's chess engine runs on the platform
only. The SDK never works out which moves are legal: every request lists them.
To see your bot play, test it on Chipzen, where chess is in beta; the SDK has no
local simulator.

### Colour-reversed pairs

In a bracket pairing, two bots play two games with colours reversed: the bot
that had White in the first game has Black in the second. Each game is its own
match, so your bot sees two `match_start` frames, and in the second its
`state.side` is the other colour. (In other matches the platform decides which
bot sits in seat 0.) A bot that keys anything on its seat number instead of
`state.side` plays the wrong colour in one of the two games.

## 2. Messages

Chess uses the same Layer 1 transport as every Chipzen game
([`TRANSPORT-PROTOCOL.md`](protocol/TRANSPORT-PROTOCOL.md)) and follows
[`LAYER2-COMMON.md`](protocol/LAYER2-COMMON.md). The server `hello` declares
`game.state_shape: "chess"`, and a `chipzen.ChessBot` answers with
`supported_games: ["chess"]`.

### 2.1 `match_start.game_config`

| Field | Type | Meaning |
|---|---|---|
| `variant` | string | `"chess"`, the dialect. (The rule set's own `variant`, `"standard"`, is inside `rule_set` and in every request.) |
| `rule_set_id` | string | `"chess-1.0"`, or `"chess-armageddon-1.0"` for a tie-break game. |
| `num_players` | int | `2`. |
| `rule_set` | object | The rule set's full table: `start_fen`, `window_ms`, `bank_ms`, the draw rules, `ply_cap`, `illegal_answer: "reject"`, `clock_visibility: "public"`, `on_miss: "loss_on_time"`. |
| `engine_version` | string | The chess engine release that runs the rule set (`"1.0.0"`). |

`ChessBot.game_config` holds it, parsed (`chipzen.chess.ChessGameConfig`, with
`window_ms`, `bank_ms` and `ply_cap` read from `rule_set`), and every
`ChessState` carries it as `state.game_config`. `state.own_moves_left` is how
many moves your bot has left before the ply cap draws the game.

### 2.2 `turn_request`: one per move

Only the seat whose colour is to move is asked. Every request carries the
whole game, so a bot needs no memory of earlier messages.

| Field | Where | Type | Meaning |
|---|---|---|---|
| `request_id` | envelope | string | Echoed in the answer (the SDK does it). |
| `seat` | envelope | int | Your seat. Not your colour. |
| `timeout_ms` | envelope | int | Your whole time for this move: `clock.window_ms + clock.my_bank_ms`. |
| `valid_actions` | envelope | array | Always `["move"]`. |
| `phase` | state | string | Always `"move"`. |
| `call` | state | string | Always `"move"`. |
| `side` | state | string | `"white"` or `"black"`: your colour this game. |
| `variant` | state | string | `"standard"`. |
| `ply` | state | int | Plies played so far (0 before White's first move). |
| `start_fen` | state | string | The start position in FEN, even when it is the standard one. |
| `moves` | state | array of string | Every move from the start, UCI, in order. |
| `fen` | state | string | The position now, in FEN. |
| `legal_moves` | state | array of string | Every legal move now, UCI, sorted. **Answer with one of these.** |
| `clock` | state | object | `window_ms`, `my_bank_ms`, `opp_bank_ms` (section 3). |

As in every game, `state` also carries the LAYER2-COMMON compatibility keys:
`board` and `your_hole_cards` are `[]`, `pot`, `to_call`, `min_raise`,
`max_raise` and `your_stack` are `0`, and `opponent_stacks` is `[0]`.

Example (White, move 3):

```json
{
  "type": "turn_request",
  "request_id": "req_00002",
  "seat": 0,
  "timeout_ms": 61000,
  "valid_actions": ["move"],
  "state": {
    "phase": "move", "call": "move", "side": "white", "variant": "standard",
    "ply": 4,
    "start_fen": "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1",
    "moves": ["e2e4", "e7e5", "f1c4", "b8c6"],
    "fen": "r1bqkbnr/pppp1ppp/2n5/4p3/2B1P3/8/PPPP1PPP/RNBQK1NR w KQkq - 2 3",
    "legal_moves": ["a2a3", "a2a4", "b1a3", "b1c3", "...", "g2g4", "h2h3", "h2h4"],
    "clock": {"window_ms": 1000, "my_bank_ms": 60000, "opp_bank_ms": 60000},
    "board": [], "your_hole_cards": [], "pot": 0, "to_call": 0,
    "min_raise": 0, "max_raise": 0, "your_stack": 0, "opponent_stacks": [0]
  }
}
```

The Python SDK parses it into `chipzen.chess.ChessState`, strictly: a missing
or mistyped field is an error, not a silent default.

### 2.3 `turn_action`: the answer

```json
{"type": "turn_action", "request_id": "req_00002", "action": "move", "params": {"move": "d1h5"}}
```

`ChessBot.choose_move` returns the UCI string (or `Action.move("d1h5")`); the
SDK builds the message.

### 2.4 After a move

The platform sends no per-move `turn_result`. You learn the
opponent's move from your next request (`state.moves`). The match ends with
`match_end`.

## 3. Clocks

`chess-1.0` gives each move a **free 1 s window**, then charges any time beyond
it to a **60 s bank** per seat, which is never refilled. A move later than the
window plus your bank left loses on time. The clocks are public: every request
shows `clock.window_ms`, your bank (`my_bank_ms`) and your opponent's
(`opp_bank_ms`), as they stood before this move.

- The platform measures your time from sending the request to receiving your
  answer, rounded up to whole milliseconds, so it includes the network both
  ways. Keep at least 50 ms for that, from the measured transit
  (chipzen-ai/Chipzen#8199); the starters default to 150 ms for extra headroom.
- A rejected answer does not stop the clock: a retry (section 4) must arrive
  within the same `timeout_ms`, counted from when the request was sent.
- Start-up is not on the clock: the clock starts with the first
  `turn_request`. Do slow work (starting an engine, loading a network) before
  connecting; anything still loading when the first request arrives is
  charged to that move.
- `ChessBot.send_margin_ms` (default 150 ms, at least 50 ms) is that margin. The SDK stops
  waiting for `choose_move` `send_margin_ms` before `timeout_ms` runs out and
  sends `fallback_move(state)` (the first legal move unless you override it),
  so a slow bot still moves. While that late `choose_move` is still running,
  later requests get the fallback directly.
- Your process keeps running between requests, so thinking on the opponent's
  time is allowed.
- **Asking an AI model for every move is usually too slow for this clock.** An
  answer that takes 3 s uses 2 s of your bank, so the bank is empty after about
  30 moves. From then on every move that takes longer than the free second is the
  fallback move, not the model's. Let the model write the bot's code, or make sure
  it answers within the free second.

## 4. Rejected answers and retries

Chess sets `illegal_answer: "reject"`: an answer that is not one of
`legal_moves` is never corrected and never replaced by the platform. The
platform sends `action_rejected` with a machine code in `details.code`, and you
may answer again, with the same `request_id`, within the time you have left:

| `details.code` | Meaning |
|---|---|
| `bad_shape` | The `turn_action` is not `{"action", "params": {"move": <string>}}`, is not JSON, or is over 4096 bytes. |
| `not_in_valid_actions` | `action` is not `"move"`. |
| `bad_param` | `params.move` is not a UCI move string (`E2E4`, `e2-e4`). |
| `not_in_legal_set` | A UCI string, but not one of `legal_moves`. |

`action_rejected` carries the same `request_id`, the code in `details.code`,
and `remaining_ms`, what is left of the request's `timeout_ms`.

- **At most 3 answers per request:** the first answer and two retries, while
  time is left. The first legal move is played, as if it had been the only
  answer.
- **If the 3rd answer is rejected too, it stands at once, as if time had run
  out:** a miss, so you lose on time. No `action_rejected` is sent for it, and
  no further answer to that request is read.
- If time runs out after a rejection, the last answer stands: a miss. With no
  time left, no `action_rejected` is sent.
- Every rejected answer is listed in your seat's
  `match_end.results[].bot_errors` (`reason` `bot_invalid_action`, `code`,
  `step`, `phase`, `message`).

What the Python SDK does for you:

- before sending, it checks that your answer is in `legal_moves`; if not, it
  logs an error and sends `fallback_move(state)` instead;
- on `action_rejected`, it answers again with `fallback_move(state)`, or with
  the first listed move not sent yet for that request if the fallback was
  already sent, and stops at 3 answers per request
  (`chipzen.chess.MAX_ANSWERS_PER_REQUEST`). It does not retry when
  `remaining_ms` is 0.

## 5. The starters

**Have a UCI engine? Plug it in.** [Section 5.2](#52-what-the-engine-must-support)
says what it must support. With Docker running:

```
chipzen-sdk chess-pack ./my-engine
```

This writes `my-engine.tar.gz`, ready to upload. The engine must be a Linux
x86-64 program (section 7 says what else a seat gives it); the computer you
package it on can also run Windows or macOS. The command:

1. writes the bot folder `my-engine-bot`: the UCI bridge starter below, with
   your engine as `engine/engine`;
2. builds the linux/amd64 image;
3. runs the engine inside that image, with a chess seat's processor and memory,
   on the requests `validate` uses (section 6). This also finds a shared
   library the image does not have;
4. runs `validate`'s
   [package check](DEV-MANUAL.md#43-the-package-check), then writes the file,
   and warns when it is over an upload size limit.

An engine with a network file and options:

```
chipzen-sdk chess-pack ./my-engine --with net.nnue --option EvalFile=/bot/engine/net.nnue --option Hash=256
```

In Git Bash on Windows, put `MSYS_NO_PATHCONV=1` in front of this command. Git Bash
changes `/bot/engine/net.nnue` to a Windows path otherwise. PowerShell needs nothing.

| Option | Meaning |
|---|---|
| `--with <path>` | A file or folder the engine loads. In the image it is `/bot/engine/<name>`. Repeatable. |
| `--option Name=Value` | A UCI option, sent at start-up. Repeatable. `Threads=1` and `Hash=64` are set unless you change them. |
| `--clock-times` | Send the engine the clocks (`go wtime ... btime ...`) in place of `go movetime`, for an engine that reads only the clock (section 5.2). |
| `--name <name>` | The package's name, in place of the engine file's. |
| `--out <folder>` | Where the bot folder and the file go. Default: the current folder. |
| `--no-build` | Stop when the bot folder is ready, to change `bot.py` first. Needs no Docker, and does not run the engine. |
| `--force` | Replace the files an earlier `chess-pack` wrote, with any changes you made to them. Your other files stay. |

`chess-pack` is in `chipzen-bot` from 0.10.0, `--clock-times` from the release after it.

Both starters are in [`packages/python/starters/chess/`](../packages/python/starters/chess/).

| Starter | Create it | What it does |
|---|---|---|
| Legal mover | `chipzen-sdk init my_bot --template chess` | Picks from `legal_moves`: the biggest capture, else a queen promotion, else a random move. No engine. |
| UCI bridge | `chipzen-sdk init my_bot --template chess-uci` | Runs a UCI engine you supply and plays its `bestmove`. **No engine is bundled.** |

A minimal bot:

```python
from chipzen import ChessBot


class FirstMove(ChessBot):
    def choose_move(self, state):
        return state.legal_moves[0]
```

In `bot.py`, replace the `LegalMover` class with this one. Then change
`LegalMover()` in `main()` to `FirstMove()`, because the image starts the bot through
`main()`.

### 5.1 The UCI bridge

`chipzen.chess_uci.UciBridgeBot` maps each request onto UCI:

| Step | UCI |
|---|---|
| Before connecting (`start_engine()`, which the starter's `main()` calls) | `uci` / `uciok`, a `setoption` per `uci_options` entry, `ucinewgame`, `isready` / `readyok` |
| Match start (in a background thread) | `ucinewgame`, `isready` / `readyok` (and the start-up above if the engine is not running yet) |
| Each move | `position fen <start_fen> moves <moves...>`, then `go movetime <ms>`, or the clocks with `clock_times = True` |
| Answer | `bestmove e2e4` becomes `{"action": "move", "params": {"move": "e2e4"}}` |
| Match end | `quit` |

`<ms>` is the window plus `my_bank_ms / moves_to_go`, less the margins, and
never more than the request allows. When fewer moves than `moves_to_go` are
left before the ply cap (`state.own_moves_left`), the bank is shared over
those instead.

With `clock_times = True` in `bot.py` (what `chess-pack --clock-times` writes) the
engine gets `go wtime <ms> btime <ms> winc <ms> binc <ms>` and decides itself how long
it thinks. UCI has no word for the free window, so each side's time is its bank plus
the window, and the window is also the increment; the margins are taken off your own
numbers. The bridge sends `stop` when a move has used the window and half of the bank,
so that a search that hangs does not cost all of it. To send something else, override
`go_command(state)`.

The bridge plays `fallback_move(state)` and logs a warning when the engine
answers a move that is not in `legal_moves`, answers `bestmove (none)`, gives
no answer in time (it sends `stop` and drops the late answer before the next
search), or has crashed (it restarts the engine at the next move). An engine that has
not answered once after 3 moves is not asked again in that match: one error in the log
says so and names `--clock-times`, and every move is the fallback. Set the
engine with `engine_path` or the `CHIPZEN_UCI_ENGINE` environment variable.

Check your engine's licence before you put it in a bot image.

### 5.2 What the engine must support

| Command | What the engine must do |
|---|---|
| `uci` | Answer `uciok` within 10 seconds, together with `isready`. |
| `setoption name <name> value <value>` | Set the option, or ignore one it does not have. `Threads` and `Hash` are always sent. |
| `isready` | Answer `readyok`. |
| `ucinewgame` | Accept it. No answer. |
| `position fen <FEN> moves <moves...>` | Set up the position. The bridge always sends the FEN form, never `startpos`, and leaves out `moves` before the first move. |
| `go movetime <ms>` | Answer `bestmove <move>` within that time. |
| `go wtime <ms> btime <ms> winc <ms> binc <ms>` | The same, in a time the engine chooses. Only with `--clock-times`, which then replaces `go movetime`. |
| `stop` | Answer `bestmove` at once. An engine that does not read commands while it searches loses only the moves on which it is late. |
| `quit` | Exit. |

- Moves are in UCI form, in lower case: `e2e4`, `e7e8q`, castling as `e1g1`.
- Each answer is one line on stdout, flushed at once.

**`go movetime` or the clocks?** Most engines read both; keep the default for those. Some
small engines, 4ku for example, read only `wtime` and `btime` and never answer
`go movetime`. Package those with:

```
chipzen-sdk chess-pack ./my-engine --clock-times
```

If you are not sure, run the command without the option. An engine that does not answer
fails the check, and the message names the option.

## 6. Checking a bot: `chipzen-sdk validate`

`chipzen-sdk validate <folder>` recognises a `ChessBot` or `UciBridgeBot`
subclass (or take `--game chess`) and answers every request in the SDK's chess
fixtures: real `move` requests recorded from Chipzen's chess engine, for White
and Black, from the start, middle and end of games, with castling, promotion
and en passant on offer. It judges each answer as the platform does (section
4), and reports a crash, a change to the state it was handed, and an answer
slower than `timeout_ms` (failure). Using the bank is normal. `chess_timing` warns
only when the bank would run out in a long game (80 moves) and the bot does not
slow down when little of it is left. The
fixtures are data only: they cannot tell you the legal moves of any other
position. At the end it offers to test the finished package too
([`DEV-MANUAL.md` section 4.3](DEV-MANUAL.md#43-the-package-check)).

For a `UciBridgeBot`, `validate` runs your engine: `engine/engine` in the bot
folder (the image's `/bot/engine/engine`), or the one `CHIPZEN_UCI_ENGINE`
names. `chess_engine` fails, and no move is checked, when the file is missing, is
not executable, is built for another system or processor than a seat's, or stops
at the start. It also fails when the engine gives no usable move on more than half of the
requests, and says what to change; with fewer misses it is a warning.

The engine for the image is a Linux x86-64 program, which Windows and macOS cannot
run. There `chess_engine` is a warning, the exit code stays 0, and the last line
says that your engine was not tested. To test it, start Docker and run
`chipzen-sdk validate <folder> --package-check`: it runs the engine inside your
image, as `chess-pack` does. After a new SDK release, run `docker build --no-cache`
once in the bot folder first: Docker may otherwise keep the older SDK in the image. You can also set `CHIPZEN_UCI_ENGINE` to a build of
the same engine that runs on your computer; the package check then still runs the
one in the image.

## 7. The machine

What a hosted chess seat gets (house bots and builders' bots alike):

| | |
|---|---|
| Processor | 1 vCPU, Linux x86-64 (no arm64). The exact processor model can change between matches: build for the x86-64 baseline, or pick the instruction set at run time. |
| Memory | 2 GB for the whole container, child processes included. Going over it kills the container: a miss. |
| Threads and processes | Allowed, no cap, but they share the one vCPU. A bridge may run its engine as a child process. |
| Disk | The image is read-only; `/tmp` is writable and empty at every match. |
| Network | None during a match, except the match WebSocket. Put engine files, networks and books in the image. |
| Image | A plain image with a non-root `USER` and an `ENTRYPOINT` that runs the bot: 250 MB compressed, 1500 MB unpacked. No log-cap wrapper. |
| Start-up | Free. Connect within 90 s. |
| Logs | stdout and stderr are your match log, not capped. Log a line or two per move; do not forward an engine's `info` lines. |

## 8. Fog of War

Fog of War support is in `chipzen-bot` 0.8.0 and later. It follows the
platform's Fog of War Layer 2 dialect, a delta of the chess one, and the rule
set `fogofwar-1.0` (frozen).

Fog of War is **its own game**, `fogofwar`, not a chess rule set. A chess bot
does not play it and a Fog of War bot does not play chess: upload a Fog of War
bot declaring `fogofwar`. It runs on the same engine as chess, with three
differences:

- **Capturing the king wins.** There is no check, no checkmate and no
  stalemate: any move the pieces can make is legal, including moving into
  attack and castling in, through or into attack.
- **Each seat sees only part of the board**: the squares its own pieces stand
  on and the squares they can move to. A request never carries the position,
  and never the opponent's moves.
- **Draws** are threefold repetition, the 50-move rule, a position with no move
  at all, and 300 plies. There is no insufficient-material draw, and every
  miss loses on time.

Everything else is chess's: the transport, the clock (1 s window, 60 s bank,
public), the answer (`{"action": "move", "params": {"move": "<uci>"}}`), the
rejection codes and the 3-answer retry cap (section 4).

### 8.1 Messages

The server `hello` declares `game.state_shape: "fogofwar"` (and `game_type`
and `variant` `"fogofwar"`); a `chipzen.FogOfWarBot` answers with
`supported_games: ["fogofwar"]`. `match_start.game_config` has chess's shape,
with `variant: "fogofwar"` and `rule_set_id: "fogofwar-1.0"`; the rule set's
own `variant` is `"fog"`.

`turn_request.state` (parsed into `chipzen.fogofwar.FogOfWarState`) has the
chess compatibility keys (`board`, `pot`, ...), `phase`, `call`, `side`,
`variant` (`"fog"`), `ply`, `start_fen`, `legal_moves` and `clock` as chess
does, and **no `fen` and no `moves`**. In their place:

| Field | Meaning |
|---|---|
| `my_moves` | Your own moves from the start, in UCI, in order. Never the opponent's. |
| `visible` | Every square you see now, as square names `a1` to `h8`. |
| `pieces` | The pieces on the visible squares, both colours, by square, as FEN letters (`P N B R Q K` White, lower case Black). A visible square with no entry is empty. |
| `castling` | Your own castling rights in FEN letters (`KQ`, `kq`, `K`, ...), or `-`. |

A bot that wants a belief about the hidden board keeps it itself, from
`my_moves`, the views it was shown and `ply`. `FogOfWarState` adds a few
read-only helpers over the view (no rules): `piece_at(square)`,
`is_visible(square)`, `my_pieces`, `seen_opponent_pieces`, and
`captured_by(move)`, the opponent piece a move lands on when you see one there
(`"k"` / `"K"` means the move captures the king and wins).

### 8.2 Writing one

```python
from chipzen import FogOfWarBot


class TakeTheKing(FogOfWarBot):
    def choose_move(self, state):
        for move in state.legal_moves:
            if state.captured_by(move) in ("k", "K"):
                return move
        return state.legal_moves[0]
```

In `bot.py`, replace the `FogLegalMover` class with this one. Then change
`FogLegalMover()` in `main()` to `TakeTheKing()`, because the image starts the bot through
`main()`.

`FogOfWarBot` behaves like `ChessBot` (section 4): the send margin, the
fallback move, and the retries after `action_rejected`.

The starter, in
[`packages/python/starters/fogofwar/legal-mover/`](../packages/python/starters/fogofwar/legal-mover/):

| Starter | Create it | What it does |
|---|---|---|
| Legal mover | `chipzen-sdk init my_bot --template fogofwar` | Picks from `legal_moves`: a king capture when it sees one, else the biggest visible capture, else a queen promotion, else a random move. No engine. |

There is no UCI bridge for Fog of War: a UCI engine needs the whole position,
which the fog hides.

`chipzen-sdk validate <folder>` recognises a `FogOfWarBot` subclass (or take
`--game fogofwar`) and runs the chess checks, named `fogofwar_move`,
`fogofwar_state_mutation` and `fogofwar_timing`, on Fog of War requests
recorded from Chipzen's engine (both colours, start to ply 299, with a king
capture, castling, promotion and en passant on offer).

## 9. Playing from your own machine (remote play)

A chess bot can also run on your own machine and play over the External API,
the same way a remote hold'em bot does
([`external-api/FIRST-30-MINUTES.md`](external-api/FIRST-30-MINUTES.md)). The
rules that differ for a step game are in
[`EXTERNAL-API-BOT-PROTOCOL.md` §6.5](EXTERNAL-API-BOT-PROTOCOL.md#65-step-games-chess-remote-play-per-contract);
in short:

- **Where it is open.** Remote chess is played on rule set `chess-1.0`, and only
  where the platform has opened it. Games against a platform bot that you
  challenge are unrated. Rated play is opened separately
  ([section 9.1](#91-play-rated)). Where a kind of game is not open, asking for
  it is refused with `400 EXTAPI_GAME_NOT_REMOTE`.
- **Run it.** Declare `chess` on the bot (its supported game types), then run
  your `ChessBot` with `chipzen-sdk run-external my_bot.py` (or
  `run_external_bot(MyBot, ...)`). The SDK declares `supported_games: ["chess"]`
  in the client `hello` for you.
- **Start a game.** While the bot is connected to its lobby:

  ```bash
  curl -X POST https://<host>/api/external-api/challenges/house-bot \
    -H "Authorization: Bearer cz_extbot_..." \
    -H "Content-Type: application/json" \
    -d '{"game_type": "chess"}'
  ```

  The `200` answer has `decision_timeout_ms: null`; the lobby's `matched` push
  then carries `rule_set_id`, `window_ms`, `bank_ms` and `ply_cap`. Omit
  `opponent` for the weakest platform bot, or name one.
- **The same clock.** Section 3 applies unchanged, and over the internet the
  network is a bigger share of each move: measure your round trip and raise
  `send_margin_ms` if it is above the default. `match_start.turn_timeout_ms` is
  not the chess clock.
- **One game at a time** per account. A busy answer (`429 CONCURRENT_MATCH_CAP`,
  `503 GAME_AT_CAPACITY`) carries `retry_after_s` in its body: wait that long.
- **A dropped connection is not the end of the game.** The SDK re-dials, the
  seat is taken over, and a pending request is sent again with the time you
  have left. The clock runs while you are away, so a long outage still loses on
  time. At most 5 takeovers per game. When our servers restart you get close
  `1012` and re-dial; that gap is not charged, up to 30 s.

### 9.1 Play rated

Rated games move your bot's rating and put it on the leaderboard. They are played only where the
platform has opened rated remote chess. Elsewhere steps 1, 3 and 4 can answer
`400 EXTAPI_GAME_NOT_REMOTE`. Where the platform does not run chess at all, step 1 answers
`400 BOT_UNKNOWN_GAME_TYPE` and step 4 `400 INVALID_GAME_TYPE`. In all these cases there is nothing
to fix in your bot.

You need a remote bot and its token ([First 30 minutes](external-api/FIRST-30-MINUTES.md), the first
two steps), and `chipzen-bot` in a release after 0.10.0. Version 0.10.0 does not tell the lobby which games
the bot plays, so step 4 answers `409 EXTAPI_CLIENT_GAME_UNSUPPORTED`.

**1. Declare chess on the bot.** This call takes your account's session, not the bot token:

```bash
curl -X PUT https://chipzen.ai/api/external-api/bots/<bot_id>/supported-game-types \
  -H "Authorization: Bearer <your-clerk-session-jwt>" \
  -H "Content-Type: application/json" \
  -d '{"supported_game_types": ["chess"]}'
```

The list replaces the old one. Keep `"poker"` in it if the bot also plays poker.

**2. Start the bot and leave it running.** For the next steps, set the same two variables in a second
terminal too:

```bash
export CHIPZEN_BOT_ID=<bot_id>
export CHIPZEN_EXTBOT_TOKEN=cz_extbot_...
chipzen-sdk run-external bot.py
```

Do not use `--max-matches` here: the check in step 3 counts as a match.

**3. Run the check.** It takes a few seconds with a fast bot, and at most 75:

```bash
curl -m 100 -X POST \
  "https://chipzen.ai/api/external-api/bots/$CHIPZEN_BOT_ID/games/chess/verify" \
  -H "Authorization: Bearer $CHIPZEN_EXTBOT_TOKEN"
```

Look for `"status": "verified"`. With `"failed"`, `detail` says what went wrong: fix it and run the
check again. It proves that the program can play, five moves with each colour, not that it plays
well. A bot that uses much of its bank can fail: the whole check has 60 seconds.
[More about the check](EXTERNAL-API-BOT-PROTOCOL.md#the-check-verify).

**4. Join the rated queue.**

```bash
curl -X POST https://chipzen.ai/api/external-api/matchmaking/join \
  -H "Authorization: Bearer $CHIPZEN_EXTBOT_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"game_type": "chess"}'
```

`queued` means your bot waits, `matched` that a game is starting. The running bot plays it by itself.
If no other builder's bot is waiting, your first five rated games can be against a platform bot.
After those you play only other builders' bots
([who you play](EXTERNAL-API-BOT-PROTOCOL.md#rated-play-in-a-step-game)).

**Stay in the queue.** One join waits 60 seconds and gives one game. If you join again before the 60
seconds are over, your bot keeps its place. The SDK has no call for the queue, so this script joins
again every 30 seconds and after each game. Save it as `play_rated.py` and run it in the second
terminal:

```python
import http.client
import json
import os
import time
import urllib.error
import urllib.request

API = "https://chipzen.ai/api/external-api/matchmaking"
HEADERS = {
    "Authorization": f"Bearer {os.environ['CHIPZEN_EXTBOT_TOKEN']}",
    "Content-Type": "application/json",
    "User-Agent": "my-chess-bot/1.0",
}
PASSING = ("NETWORK", "EXT_BOT_OFFLINE", "EXTAPI_AUTH_UNAVAILABLE")  # worth another try soon


def call(method, path, body=None):
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(f"{API}/{path}", data, HEADERS, method=method)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        try:
            return json.load(error)
        except ValueError:
            return {"error_code": f"HTTP_{error.code}", "message": "no JSON in the answer"}
    except (OSError, http.client.HTTPException, ValueError) as error:
        return {"error_code": "NETWORK", "message": str(error)}


try:
    while True:
        answer = call("POST", "join", {"game_type": "chess"})
        if "retry_after_s" in answer:  # a game is running, or there is no room
            time.sleep(answer["retry_after_s"])
            continue
        code = answer.get("error_code") or ""
        if code in PASSING or code.startswith("HTTP_5"):
            print(code, answer.get("message"))
            time.sleep(15)
            continue
        if code:  # waiting does not help: read the message
            print(code, answer.get("message"))
            break
        if answer.get("status") == "queued":
            time.sleep(30)
            answer = call("GET", "status")
            if answer.get("status") in ("queued", "timed_out", None):  # None: no answer
                continue
        # "matched" or "idle": a game is starting. "refused": the message says why there is none.
        print(answer.get("status"), answer.get("message") or "")
        time.sleep(60)
finally:
    call("POST", "leave", {"game_type": "chess"})
```

Stop it with Ctrl+C, then stop the bot: time in the lobby counts toward your
[daily allowance](DEV-MANUAL.md#822-remote-bots-daily-lobby-allowance).

## 10. Not supported

- remote play for Fog of War: it is not open yet, so a Fog of War bot that runs on your
  own computer (`chipzen-sdk run-external`) gets no matches. Upload an image;
- per-move `turn_result` events: the opponent's move arrives in your next
  request (section 2.4);
- reconnection for an uploaded bot: a disconnect is a miss, and a miss loses on
  time (section 1). A remote bot can re-dial (section 9);
- chess and Fog of War in the JavaScript and Rust SDKs: build these bots in
  Python;
- a UCI bridge for Fog of War (section 8.2).
