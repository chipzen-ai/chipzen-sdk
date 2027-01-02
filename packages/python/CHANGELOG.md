# Changelog

All notable changes to the `chipzen-bot` Python SDK will be documented
in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.11.1] — 2027-01-02

One change, for remote chess and Fog of War bots. Upgrade with `pip install -U chipzen-bot`.

### Changed

- **A remote chess or Fog of War bot keeps 400 ms for the way of its answer, not 150**
  (`send_margin_ms`). From far away an answer takes longer than 150 ms, so a bot that used
  its whole clock could lose on time. Measured there and back: about 150 ms from the Middle
  East, 250 ms from South-East Asia, now and then 400 ms. A bot that sets `send_margin_ms`
  itself keeps its value, and an uploaded bot stays at 150 ms.

## [0.11.0] — 2027-01-01

Minor release. Before you upgrade: `run_external_bot` raises `ValueError` for a bot id that
is not a UUID; a poker `decide()` that returns something other than an `Action` is folded;
`validate` can fail a bot that passed before (three players, a crash in `decide()`, an engine
that misses more than half of its moves); `validate --package-check` ends with exit code 1
when it cannot run. Upgrade with `pip install -U chipzen-bot`.

### Fixed

- **`validate` no longer counts files that do not get into the image** towards the 250 MB
  limit: what `.dockerignore` leaves out, `.venv`, `.git`, and archives in the bot
  folder itself, such as the finished `my-bot.tar.gz`. It does count one of these if a
  `COPY` or `ADD` line names it or a `!` line in `.dockerignore` takes it back in.
  Symbolic links are not followed.
- **The `.dockerignore` of every starter, and of what `init` writes, lists
  archives** (`*.tar`, `*.tar.gz`, `*.tgz`, `*.zip`), so a `COPY . .` no longer takes an
  old upload in the bot folder itself into the image. If your bot needs an archive
  there, add a line such as `!tables.zip`. In an older project, copy the lines from the starter.
- **`validate --check-connectivity` plays messages with the fields a match has.** The
  seat that acted was inside the `details` of `turn_result`; the server sends it on the
  message itself. `match_start`, `round_start`, `turn_request`, `action_rejected` and
  `match_end` also have the fields of the protocol documents now, and no others
  (`total_hands`, and `rank` and `score` in the results, are gone). `pot` and `stacks` in
  `turn_result` follow the actions, and `action_history` has the blinds. `validate` does not
  notice a bot that reads the seat with `details.get("seat")`: that raises nothing.
- **`validate --check-connectivity` warns when a hook such as `on_turn_result` raises an error.**
  In a match the SDK logs the error and plays on. The same happened in `validate`, but
  the results did not mention it. It also warns about an `async` hook, which never runs.
- **A wrong bot id is named as the problem.** `run_external_bot` stops before it
  connects when the bot id is not a UUID, such as the bot's name or a placeholder, and
  says where to find the id. It tried about 6 times and then blamed something else. If the token was given in
  its place, the message says so and does not show it. A lobby that refuses the bot id
  in a `url` is not tried again either.
- **`run_external_bot` no longer starts a match again that ended for this bot at the same
  moment.** When the lobby repeated `matched` in the instant the bot lost its seat, the
  bot connected again and could take the seat back from the connection that now holds it.
- **Big Bad Bots: `validate` uses the platform's clock**: 250 ms per fight tick and one
  3 s time bank for all its ticks. It warned above 100 ms, which the platform allows,
  and gave every tick a full bank, so a bot that would run out of time passed.
- **A bot that prints keeps its own answers when its output is closed**, for example
  after `python bot.py 2>&1 | head`. Each `print` to it raised an error inside
  `decide()`, so the SDK answered in the bot's place for the rest of the match. Such a
  line is lost now, nothing else. Bots that use `logging` never had the problem.
- **Big Bad Bots: a malformed answer is replaced by the protocol's default**, with the
  usual line in the log: in a fight the block or step of the tick before, otherwise
  `idle`. Examples are a bid of `12.0` and an extra parameter. The platform does not ask
  again after such an answer, and in a fight it counts as `idle`. An answer that is
  well-formed but not legal still goes out as it is.
- **Big Bad Bots: the default sent after an `action_rejected` repeats the tick before**
  the rejected one, not the rejected answer. The platform sends no `action_rejected` for
  this game today.
- **`run_external_bot` counts a match it has no bot for once.** The platform can send such a
  match again in the same instant; it was refused twice and counted twice towards
  `max_matches`, so the session could stop before the next match.
- **`run-external` finds the files beside your bot.** A bot that imports a helper file
  or a package from its own folder stopped with "No module named ...", although
  `validate` and `python bot.py` ran it. It also works from another directory. An installed or
  standard module with the same name wins over the file.
- **`chipzen.toml` works on Python 3.10 after a plain install.** `tomli`, which reads
  it there, is now installed with the package.
- **The package contains its licence**, the repo's `LICENSE` file.
- **The package check fails a bot whose `decide()` crashes** (#367). The SDK
  answers in place of such a bot, and `validate` called it "ready to upload". The
  check now fails and gives the reason, also for an image with an older SDK.
- **A poker `decide()` that returns something that is not an `Action` is folded**,
  like a crash. It ended the connection, over and over, until the match was lost.
- **The README's minimal bot has a `main()`** (#368), so it passes `validate` when
  pasted into the starter.
- **`validate --package-check` ends with exit code 1 when the check cannot run**
  (#372), for example without Docker, and says so. It ended with 0, which a script
  reads as passed. Without the option it is still a skip.
- **`validate` looks at where the Dockerfile copies the bot's own modules**, so it also notices a
  module copied to a folder the bot does not import from. It reads quoted names, simple
  variables, renames and heredocs, and a `COPY` it cannot read no longer stops it.
- **`run_bot` gives up when the server keeps refusing its seat.** The `error` frame of a
  refusal counted as progress, so the retries started again from zero each time and the
  bot tried forever.
- **A `go_command()` that returns the clock form gets the time it promises the engine**
  (#370): the bridge stopped the search after the `movetime` it would have sent.
- **An engine that hangs no longer costs the whole bank** on the move after it (#370).
- **`init` no longer offers remote play for chess and Fog of War** (#371). It is not
  open for these games yet. `init`, the starters' READMEs and `docs/CHESS-BOTS.md` now
  say so.
- **`validate` says plainly when it could not test your chess engine.** Windows
  and macOS cannot run the Linux engine your image needs. That failed the check,
  so the package check never ran. It is now one warning (`chess_engine`, exit code
  0) that says what was not checked and what to do, and the last line says that
  your engine was not tested. A missing, non-executable or crashing engine, or one
  for another system or processor, still fails, each with its own reason.
- **The package check runs a chess engine that `validate` did not run here** inside
  the image, as `chess-pack` does. A bot with a dead engine passed it before,
  because the SDK answered with its fallback moves.
- `docs/CHESS-BOTS.md` says how to put its two example bots into the starter: the
  class name in `main()` changes too.
- `init --template chess-uci` says where the engine goes, and the links in the
  chess and Fog of War starters' READMEs work in a new project.
- **`chess-pack` says when Git Bash changed the path in `--option`** (#364). It
  stops with the reason and the way around it. Before, the engine failed its check
  without a word about the path.
- **The example `TightAggressiveBot` looks at its cards.** It folded every hand in the
  small blind heads-up, also two aces, and bet after the flop without looking at the
  board. It now raises its good hands and folds the weak ones to a price.
- **The example `RandomBot` raises within the legal range with a short stack**, where
  the all-in is the only raise.

### Changed

- **`image_files`, `image_packages` and `image_data` warn and never fail.** 0.10.0 failed a bot
  when its Dockerfile seemed to leave out a file or a package, and refused some that work. The
  warning names what may be missing and the likely fix; `validate . --package-check` starts the
  image and decides.
- **`validate` also asks a poker bot a question at a table of three players** (#369),
  in the folder checks and in the package check, which starts the bot a second time
  for it. A bot that crashes with more than one opponent now fails.
- **`init` and the guides say to use a virtual environment** (#368). `pip install`
  fails without one on Debian and Ubuntu. `init` also says that PowerShell corrupts
  the `docker save | gzip` archive.
- **One line on stderr whenever the SDK answers in place of your bot**, in every
  game: `chipzen-sdk: your bot's answer was replaced: <reason>. Sent <action>
  instead.` It replaces the separate log messages of the step games. Each connection
  writes 20 of them and 5 tracebacks, then only the 100th, the 1000th and so on. See
  DEV-MANUAL section 4.3.
- **`chess_timing` and `fogofwar_timing` warn only when the bank would run out in a
  long game** (#373), 80 moves. They warned whenever an answer used some of the bank,
  which every normal engine does. A bot that seems to spend too much is asked one more
  time with little bank left; if it slows down there, the check passes.
- **`validate` and `chess-pack` fail a chess engine that gives no usable move on more
  than half of the requests** (#370), and say what to change. It was a warning unless
  the engine missed all of them.
- **An engine that has not answered once after 3 moves is not asked again in that
  match** (#370). One error in the log names `--clock-times`; before, each move waited
  for the engine and logged a warning of its own.

### Added

- **Prompts for every game in the AI guides.** `docs/BUILDING-WITH-AI-AGENTS.md` has one
  for a remote poker bot and for a first chess, Fog of War and Big Bad Bots bot, and its
  first poker prompt now also makes the upload file. `docs/PACKAGING-WITH-AI-AGENTS.md`
  has one that packages a UCI chess engine.
- **`init --template poker`** writes the poker starter, the one `init` writes without
  `--template`. The name was `python`, which still works. Help and error messages show
  `poker`.
- **`state.time_left_ms()` for chess and Fog of War**: how much of this move's time (the
  free window and your bank) is left right now, as in Big Bad Bots. The bot's
  `send_margin_ms` is part of it, so a search has to stop above that. CHESS-BOTS.md
  section 3 has an example.
- **`run_external_bot` tells the lobby which games the bot plays**
  (`supported_games` in the lobby client `hello`), so the platform can refuse a
  match your client cannot play before it starts. A `ChessBot`, `FogOfWarBot` or
  `BigBadBotsBot`, a `{game_type: bot}` mapping and `chipzen run-external` do this
  by themselves. A factory function is called once before connecting, to see which
  game its bots play; the first match gets that bot. A poker bot sends the same
  frames as before.
- **`chipzen-sdk --version`** prints the installed version of the package.
- **`init --template bigbadbots` starts a Big Bad Bots bot** (#328). It writes the
  Rusher starter, ready for `validate`, with the log-cap wrapper as the image's
  ENTRYPOINT. The links in that starter's README work in a new project.
- **`Bot.on_challenge`: answer direct challenges over the lobby connection**
  (#280). Return `True` to accept, `False` to decline or `None` to let the
  challenge expire. `run_external_bot` also takes `on_challenge=`, and
  `on_challenge_update=` for the outcome of challenges your bot sent. A bot
  without a hook sends and receives exactly what it did before, and so does any
  bot on a server that does not offer `inbound_challenges`. See DEV-MANUAL
  section 2.7. For a game with its own clock, such as chess,
  `challenge.decision_timeout_ms` is `None` and `rule_set_id`, `window_ms`,
  `bank_ms` and `ply_cap` describe the clock.
- **`LobbyControl`: stay connected without being in the lobby** (#284).
  `run_external_bot(..., lobby=LobbyControl())` gives your code `enter_lobby()`
  and `leave_lobby()`, and `on_lobby_state=` is called with each state. A bot
  that left the lobby is still seated for its fixtures and tournaments, and
  spends no lobby time. Nothing changes for a bot that does not use it. See
  DEV-MANUAL section 2.7.
- **Big Bad Bots: check that a match was played from the seed the server
  committed to** (#191). `BigBadBotsGameConfig` has `engine_version` and
  `seed_commitment` (`None` from a server that does not send them), and
  `chipzen.bigbadbots.verify_seed(commitment, seed, nonce)` checks the seed and
  nonce revealed after the match.
- **Big Bad Bots: the clock, and the time you have left** (#150).
  `state.clock.window_ms` is the response window of a fight tick and
  `state.clock.my_bank_ms` what is left of your time bank, from the platform's
  response clock (`BigBadBotsGameConfig.response_clock`). `state.time_left_ms()`
  says how much of `timeout_ms` is left now. The docs told you to work out the bank
  from `rules.deadline.deadline_ms`, which is 100 ms in rule sets 1.0 to 1.2 while
  the platform's window is 250 ms. DEV-MANUAL section 10.3 has an example that
  searches until the time is up. `dataclasses.asdict(state)` now includes `clock` and
  the arrival time (`_arrived_at`); `state.to_state()` does not.
- **`chess-pack --clock-times`, and `UciBridgeBot.clock_times`**, for a chess engine
  that reads only the clock (#370). The bridge then sends `go wtime ... btime ... winc
  ... binc ...` in place of `go movetime`, which such an engine never answers.
  `docs/CHESS-BOTS.md` section 5.2 says what an engine must support.

## [0.10.0] — 2026-12-24

Minor release. One command packages a chess engine for upload. Nothing else
changes. Upgrade with `pip install -U chipzen-bot`.

### Added

- **`chipzen-sdk chess-pack ./my-engine` packages a UCI chess engine for upload
  in one command.** It writes a bot folder from the `chess-uci` template with
  your engine in it, builds the linux/amd64 image, runs the engine inside that
  image on `validate`'s chess requests, runs the package check and writes
  `my-engine.tar.gz`. `--with` adds a network or an opening book, `--option
  Name=Value` sets a UCI option, `--name` and `--out` choose the name and the
  folder, `--no-build` stops at the bot folder and `--force` replaces what an
  earlier run wrote. It needs Docker, and works in any Windows terminal. No
  engine is bundled. See `docs/CHESS-BOTS.md` section 5.

## [0.9.0] — 2026-12-24

Minor release. `validate` can test the finished package, a remote bot comes back
after an outage of the platform, and one connection can serve a different bot per
game. Bots written for 0.8 keep working without changes; `run_external_bot` now
raises when it gives up for good, where it used to return. Upgrade with
`pip install -U chipzen-bot`.

### Added

- **`validate` can test the finished package.** As its last step it offers to
  build your Docker image, start it the way the platform does and play one
  recorded hand to it. It reports a bot that stops, does not connect, answers too
  late or answers with something the message did not offer. It needs Docker, and
  works for poker, chess, Fog of War and Big Bad Bots. `--package-check` runs it
  without asking and `--no-package-check` skips it. Without a terminal, or
  without Docker, it is skipped, which is not a failure. See DEV-MANUAL section
  4.3.
- **`run-external` says what to do next.** After connecting it says that the bot
  is waiting and how to get a first, unrated match. When the lobby refuses the
  token, or answers HTTP 403, it explains why at the first refusal.
- **`run-external` reads `CHIPZEN_BOT_ID` and `CHIPZEN_EXTBOT_TOKEN`**, the names
  the MCP server and the reference client use. Flags and `chipzen.toml` win.
- `init` also prints how to run the bot remotely, without Docker.
- **One connection, a bot per game.** `run_external_bot` also takes a mapping
  from `game_type` to a bot (an instance, a class or a factory), for example
  `{"poker": MyPokerBot, "draw27": MyDrawBot}`. The `game_type` of each
  `matched` push picks the bot; a push that names no game is poker. A match
  whose game has no bot is refused without opening its socket. A single bot or
  factory works exactly as before.
- `GameUnsupportedError`, for a match this client cannot play.
- `ConnectionLostError`, for a step game (Big Bad Bots, chess, Fog of War)
  whose connection was lost for good. `run_external_bot` records the match with
  `end: None` and `error_code: "connection_lost"`, and the `match_end` the bot's
  hook gets has `connection_lost: True`. A `match_end` without results from the
  relay is no longer taken for a played match at these games.

### Fixed

- **A remote bot comes back after an outage of the platform.** Once connected,
  `run_external_bot` gave up after 5 tries, about 16 seconds, and returned
  without an error, so the bot stayed offline until its owner started it again.
  It now keeps trying, with waits that grow to 60 seconds. The limit still holds
  for a token that is refused from the start. See DEV-MANUAL section 2.7.
- **When it does give up, it raises** (`run-external` exits with 1), also after a
  session that worked: when the token was revoked while connected (close code
  4002), or with `max_reconnect_attempts=0`. A bot that was replaced by a newer
  connection still returns normally, now also when only the close says so.
- **The log names the reason a lobby try failed.** It said "invalid or revoked
  token?" for every close code; 1013 now reads "the platform is not available
  right now".
- **`validate` no longer rejects packages.** It failed any `requirements.txt`
  entry other than numpy, scipy, websockets and chipzen-bot, saying the platform
  would refuse it. The platform runs the image you upload and installs nothing,
  so any package will do. It also no longer warns about `import os`.
- **`validate` catches four more images that build and then die at the start:**
  - no `main()`, or no `Dockerfile`, in a chess, Fog of War or Big Bad Bots
    folder (`dockerfile`, `entry_main`; poker had these already);
  - a second Python file the `Dockerfile` does not copy, or copies but does not
    compile (`image_files`);
  - a package that is installed on your computer but not by the `Dockerfile`
    (`image_packages`);
  - a data file the bot opens that the `Dockerfile` does not copy
    (`image_data`).
- **`validate` runs a `UciBridgeBot`'s engine.** It takes `engine/engine` in the
  bot folder for the image's `/bot/engine/engine`, and fails (`chess_engine`)
  when no engine starts or it gives no usable move. It used to check the SDK's
  fallback moves instead and pass.

- **`validate` shows a poker bot the flop, turn and river.** `smoke_test` called
  `decide()` on one preflop hand, and the `--check-connectivity` scenario
  "across preflop/flop/turn" sent that same hand three times, so a bot that
  crashed or hung on the flop passed. Each street is now a real state of its
  own, and each decision is timed.
- **`validate` uses the platform's 5 second limit** (`PLATFORM_TIMEOUT_MS`). It
  failed a bot at 500 ms.
- `validate` accepts `Action.all_in()`, and a passing `--check-connectivity` run
  no longer prints "Action rejected" warnings.

- **Starter images: a failed `pip install` stops the build.** `|| true`, meant
  for the clean-up after it, hid the failure, and the image had no SDK. A
  failed clean-up still does not stop the build.
- **Starter images compile every `.py` next to `bot.py`**, not only `bot.py`, so
  a bot can be split into modules.
- The UCI starter stores the engine once (`COPY --chmod`), not twice.
- `init` and the docs build with `--platform linux/amd64`, so an Apple Silicon
  Mac builds the image the platform can run.
- **2-7 Triple Draw: `Action.discard(state.hole_cards[:2])` works.** The `Card`
  objects were not turned into text, so the action could not be sent and the
  connection dropped at every attempt.

### Changed

- **`validate` says "ready to upload" only after the package check passed.** Its
  last line names what was and what was not checked.
- **A match refused with `EXTAPI_CLIENT_GAME_UNSUPPORTED` ends at once.** The
  server sends it when the client's `hello` did not declare the match's game.
  `run_external_bot` and `run_bot` log one line saying so and do not reconnect.
  `run_external_bot` records the match with `end: None`, `error_code` and
  `error_message` and goes on to the next one (it used to record the closing
  frame as a played match); `run_bot` raises `GameUnsupportedError`.
- **A move-list bot (`ChessBot`, `FogOfWarBot`) answers each request once.** If
  the same `request_id` is delivered again on a connection, the repeat is
  ignored. A retry after `action_rejected` is unchanged.
- **A step game carries on across a lost connection.** When the server sends the
  pending request again on a new connection:
  - an answer the bot already gave is sent again, instead of asking the bot again;
  - a `decide()` still running is waited for, instead of starting a second one.

  The SDK also reconnects while the bot is still thinking, notices a dead
  connection within 11 seconds, waits at most 4 seconds between attempts, and
  starts counting attempts from zero after each new request. Hold'em, 2-7 Triple
  Draw and OFC are unchanged.

## [0.8.1] — 2026-12-07

Patch release. No public API change; bots written for 0.8 keep working
without changes. `Action.all_in()` now shoves on a poker table, and the PyPI
"Documentation" link works. Upgrade with `pip install -U chipzen-bot`.

### Fixed

- **`Action.all_in()` now shoves** (#313). Poker tables offer no `all_in`
  action, so it was rejected and the retry checked or folded. The session now
  sends it as the shove the turn offers: `raise` to `state.max_raise` when
  `raise` is offered, else `call`, else `check`. A table that does offer
  `all_in` still gets `all_in`.
- **The PyPI "Documentation" link works.** It pointed at
  `chipzen.ai/docs/sdk`, which was never a page. It now points at the
  [developer manual](https://github.com/chipzen-ai/chipzen-sdk/blob/main/docs/DEV-MANUAL.md).
  (The old URL now redirects there too, so earlier releases' links work.)

## [0.8.0] — 2026-12-05

Minor release. It adds two games, chess and Fog of War, with their bot base
classes, starters and `validate` checks, and one poker property,
`GameState.is_all_in_only_raise`. Bots written for 0.7 keep working without
changes. Upgrade with `pip install -U chipzen-bot`.

### Added

- **Chess bots, standard chess (rule set `chess-1.0`).** See
  [`docs/CHESS-BOTS.md`](../../docs/CHESS-BOTS.md).
  - `chipzen.chess`: typed models for `state_shape: "chess"` (`ChessState`,
    `ChessClock`, `ChessGameConfig` with `engine_version`, `window_ms`,
    `bank_ms` and `ply_cap`), `ChessState.own_moves_left`, and
    `Action.move("e2e4")`.
  - `chipzen.ChessBot`: implement `choose_move(state)` and return one of
    `state.legal_moves`. The session loop sends a listed fallback move when the
    bot is too slow, raises, or answers a move that is not listed, and answers
    an `action_rejected` again with a listed move not sent yet, up to the
    platform's 3 answers per request (`MAX_ANSWERS_PER_REQUEST`).
  - `chipzen.chess_uci.UciBridgeBot`: plays the moves of a UCI engine you
    supply (none is bundled), with a legal fallback. `start_engine()` loads
    the engine before connecting, off the clock, and the bank is shared over
    the moves left before the ply cap when that is fewer than `moves_to_go`.
  - Two starters, `chipzen-sdk init <name> --template chess` (legal mover) and
    `--template chess-uci` (UCI bridge), and `chipzen-sdk validate` chess checks
    against recorded requests from Chipzen's chess engine.
  - The SDK has no chess rules and no chess library: it only reads the legal
    moves each request lists.
- **Fog of War bots (rule set `fogofwar-1.0`, game `fogofwar`)**
  ([#300](https://github.com/chipzen-ai/chipzen-sdk/issues/300)).
  See [`docs/CHESS-BOTS.md`](../../docs/CHESS-BOTS.md) section 8.
  - `chipzen.fogofwar`: strict models for `state_shape: "fogofwar"`
    (`FogOfWarState`: `my_moves`, `visible`, `pieces`, `castling`,
    `legal_moves`, no `fen` and no `moves`), with read-only view helpers
    (`captured_by`, `piece_at`, `my_pieces`, `seen_opponent_pieces`).
  - `chipzen.FogOfWarBot`: implement `choose_move(state)`; the same session
    behaviour as `ChessBot` (fallback, send margin, 3-answer retry cap). It
    declares `supported_games=["fogofwar"]`. Both now share a base,
    `chipzen.chess_bot.MoveListBot`.
  - The session loop accepts `state_shape: "fogofwar"`, and
    `parse_turn_request(..., state_shape="fogofwar")` returns a
    `FogOfWarState`.
  - A starter, `chipzen-sdk init <name> --template fogofwar`, and
    `chipzen-sdk validate` Fog of War checks against requests recorded from
    the platform's engine (`scripts/extract_fogofwar_fixtures.py`).
- **`GameState.is_all_in_only_raise`** (#272). `min_raise` is not capped by
  your stack, so with less behind than a full raise it is larger than
  `max_raise` while `raise` is still offered. The only legal raise is then the
  all-in, `Action.raise_to(state.max_raise)`, and this property is `True` in
  exactly that spot. The `decide()` docs no longer say a raise must satisfy
  `min_raise <= amount <= max_raise`; a legal amount is
  `min(min_raise, max_raise) <= amount <= max_raise`. `min_raise` itself is
  unchanged.

### Fixed

- **`run_external_bot()` no longer drops the result of a match that ends as
  the session stops.** On Python 3.12 and later, a match that finished in the
  same event-loop turn as the teardown (after an `evict`, or when
  `max_matches` was reached) could be missing from the returned results,
  because its done callback had not run yet. The teardown now gives those
  callbacks one more loop turn.

## [0.7.2] — 2026-12-03

Patch release. No public API change; bots written for 0.7 keep working
without changes. Upgrade with `pip install -U chipzen-bot`.

- **A lobby the server refuses is no longer retried forever**
  ([#306](https://github.com/chipzen-ai/chipzen-sdk/issues/306)). When the
  server closed the lobby before its `hello` (an invalid or revoked token),
  `run_external_bot` reconnected about every 1.5s with no backoff and no end,
  and on a shared IP that used up the platform's per-IP connect budget for the
  owner's other bots. Such a close now counts as a failed connect: the backoff
  grows, the retry budget applies, and a process that never got in raises
  `ConnectionRefusedError`.

## [0.7.1] — 2026-11-22

Patch release. No public API change; bots written for 0.7 keep working
without changes. Upgrade with `pip install -U chipzen-bot`.

- **Starter images ship with no setuid or setgid files** ([chipzen-ai/Chipzen#7830](https://github.com/chipzen-ai/Chipzen/issues/7830)).
  The `python:3.12-slim` base carries 11 (`su`, `passwd`, `mount` and more),
  and a setuid file is a way back to uid 0 from the image's non-root `USER`.
  The final stage of the poker starter (the one `chipzen-sdk init` writes) and
  of the three Big Bad Bots starters now runs
  `find / -xdev -perm /6000 -type f -exec chmod a-s {} +` before `USER`. If
  you built from an older starter, add that line to your own Dockerfile.

- **`chipzen run-external` builds a fresh bot for every match**
  ([#290](https://github.com/chipzen-ai/chipzen-sdk/issues/290)). The CLI
  used to build one instance of your bot and share it across every match, so
  overlapping matches (a paid plan allows more than one at a time) mixed
  their per-match state. Each match now gets its own bot. A single-match run
  still builds exactly one, and a broken `__init__` still exits 2 before
  connecting. No new flag; `run_external_bot()` is unchanged.
- **`run_external_bot()` tells the lobby which client is connected**
  ([#279](https://github.com/chipzen-ai/chipzen-sdk/issues/279)). After the
  server's lobby `hello`, the SDK sends one client `hello` with
  `client_name`, `client_version` and an empty `capabilities` list, once per
  lobby connection and again after a reconnect. `authenticate` is unchanged.
  A server that predates the frame ignores it, so nothing changes about how
  the bot connects or is matched.
- **`TurnResult.is_timeout` reads `details.is_timeout`.** The protocol docs put
  the flag inside `details`, next to `source`, so per-step results in step
  games always parsed as `False`. Frames that still carry it at the top level
  are read from there.

## [0.7.0] — 2026-11-12

Minor release. It adds two public names, `chipzen.ProtocolCloseError` and
`chipzen.TERMINAL_CLOSE_CODES`, and one `run_external_bot()` option,
`lobby_silence_timeout`. Bots written for 0.6 keep working without changes.

- **`chipzen-sdk init` now creates a bot that runs.** It writes the current
  starter (a `bot.py` with `main()` and the IP-protected Dockerfile), and
  `validate` now fails a project that would upload fine and then never start.
  Note that `validate` now fails a poker bot folder with no Dockerfile.
- **A remote bot comes back after the computer sleeps.** `run_external_bot()`
  notices a lobby that went quiet during sleep and reconnects by itself, so
  it no longer misses its matches.
- **A match the server ends for good stops at once.** A close code such as
  `4013` (no shared protocol version) now ends the match with a clear error
  instead of reconnecting in a loop.
- **After a reconnect, the bot knows its own seat and the button again.**

Upgrade with `pip install -U chipzen-bot`. The details of each fix follow.

### Fixed

- **After a real reconnect, the bot reads its own seat and the button**
  ([#199](https://github.com/chipzen-ai/chipzen-sdk/issues/199)). The match
  server sends no `reconnected` frame: a reconnecting bot runs the handshake
  again and the new session gets the next game frames, never `match_start`
  or the current hand's `round_start`. So `GameState.your_seat` read 0 for the rest of the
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
  `chipzen.TERMINAL_CLOSE_CODES` (4003, 4005, 4006, 4010, 4012, 4013) now end
  the match at once: one ERROR log line with the code and the server's reason,
  and a `chipzen.ProtocolCloseError` (`.code`, `.reason`). `run_bot()` raises
  it. `run_external_bot()` records the match with `end: None`, `close_code`
  and `close_reason`, and counts it toward `max_matches`. Other closes are
  unchanged: 1000 / 1001 still end normally, and 4000 and every other code
  are handled as before.

- **`chipzen-sdk init` writes the current Python starter, and `validate` fails
  a bot the uploaded image could not start**
  ([#260](https://github.com/chipzen-ai/chipzen-sdk/issues/260)). `init` used
  its own old templates: a `main.py` with no `main()`, no Dockerfile, and a
  README that told you to upload a zip. That project passed `validate` and then
  never played after upload. `init` now copies `packages/python/starters/python`
  byte for byte (`bot.py` with `main()`, the IP-protected `Dockerfile`,
  `.dockerignore`, `requirements.txt`, `README.md`, `.gitignore`); the wheel
  carries the starter as package data, so the two cannot drift. `validate` has
  two new poker checks: `dockerfile` (a Dockerfile whose final stage sets an
  ENTRYPOINT or CMD naming the entry point) and `entry_main` (the entry point
  has the `main()` that ENTRYPOINT calls, or an `if __name__ == "__main__":`
  block when the image runs the file as a script). A folder without a
  Dockerfile now fails `validate`.

- **`run_external_bot()` now notices a dead lobby after the host sleeps and
  reconnects** ([#136](https://github.com/chipzen-ai/chipzen-sdk/issues/136)).
  When a laptop slept, the server timed the bot out and closed the lobby, but the
  local socket could still look open for a long time after waking, so the SDK did
  not reconnect and missed its matches. The server pings the lobby every 15
  seconds, so the SDK now treats a lobby that has sent nothing at all for
  `lobby_silence_timeout` seconds (default 45, three missed pings) as dead: it
  drops the socket and reconnects with the retry policy's backoff. The gap is
  measured on the wall clock as well as the monotonic clock, so the first check
  after waking sees the whole sleep. Matches in progress are not affected, since
  they play on their own sockets. Nothing new is sent on the wire. Pass
  `lobby_silence_timeout=None` to turn the check off.

## [0.6.3] — 2026-11-06

### Fixed

- **`run_bot()` no longer reconnects forever to a server that accepts and then
  closes** ([#244](https://github.com/chipzen-ai/chipzen-sdk/issues/244)). The
  retry counter reset on every successful connect, so a server that took the
  socket and closed it straight away (for example with `1011`, every time) was
  retried indefinitely. The counter now resets only once a session made progress,
  meaning the server `hello` and a game frame after it. Connects that end before
  that count against `max_reconnect_attempts`. A session that got going and then
  dropped still starts a fresh budget.

- **A match seat taken over by another connection of the same bot is no longer
  taken back.** When a second live copy of a bot connects to the same match, the
  platform hands it the seat and closes the older match socket with `4000`, after an
  `error` frame with code `replaced_by_new_connection`
  ([#242](https://github.com/chipzen-ai/chipzen-sdk/issues/242)). `run_external_bot()`
  treated that as a drop and reconnected, so two copies took the seat from each other
  indefinitely. It now logs one line ("seat taken over by another connection of this
  bot; not reconnecting") and ends that match's task: no reconnect, no result entry,
  and not counted toward `max_matches`. A later `matched` for that same match is
  ignored; other matches play as normal. `run_bot()` returns `None` on the same close
  instead of retrying. Any other drop still reconnects as before.

## [0.6.2] — 2026-11-05

### Fixed

- **The poker starter's `table_position` no longer counts busted seats.** A busted seat
  stays in `opponent_stacks` with a stack of 0, so the old offset from the button was wrong
  once anyone had gone out. It now counts the seats still in, and treats two players
  left at any table as heads-up. See `POKER-GAME-STATE-PROTOCOL.md` section 5.9.

- **An OFC turn's safe fallback is now a legal placement.** When `decide()` raises or returns
  something that is not an `Action` on an OFC turn, or the answer gets `action_rejected`, the SDK
  sends the protocol's default placement (most free capacity, ties toward the bottom), as the
  JavaScript SDK does. It used to send a `fold` or a `place` with no placements, or end the session
  on a non-`Action` return.

- **A lobby reconnect during a live match no longer opens a second gateway.**
  The platform re-sends `matched` for an in-flight match on every lobby connect.
  `run_external_bot()` opened a new gateway for it, which the platform refused
  with `duplicate_participant`, and counted that as a finished match. With
  `max_matches` set, that could end the session and forfeit the healthy match.
  It now ignores a `matched` for a match it is still playing. A restarted process
  has nothing in play, so it still picks its match back up.

## [0.6.1] — 2026-11-03

### Added

- Big Bad Bots rule set `bigbadbots-1.3`, bundled for offline lookup: `bigbadbots-1.2` with a 250 ms
  `deadline.deadline_ms` and the part `strider` renamed `long_legs`. The server's numbers still win.

### Fixed

- **`chipzen validate`'s Big Bad Bots timing warning** now says the time bank
  is per match and never refills between rounds. It used to call it the round's
  bank.

## [0.6.0] — 2026-10-22

### Added

- **Big Bad Bots images start through the platform's log-cap wrapper.**
  The platform caps how much a Big Bad Bots bot may log in one match with a
  small stdlib-only wrapper, `log_cap.py`, that must be the image's
  ENTRYPOINT (the platform's review rejects an image that does not start
  through it). `rusher`, `zoner` and `turtle` now ship `log_cap.py` next to
  their Dockerfile (a pinned copy of `packages/common/log_cap.py`), copy it to
  `/opt/chipzen/log_cap.py` (root-owned, 0444), and set
  `ENTRYPOINT ["python", "-I", "-S", "-u", "/opt/chipzen/log_cap.py", "--"]`
  with the bot command as `CMD`.
- **`chipzen validate` checks a Big Bad Bots bot's Dockerfile** (new check
  `bigbadbots_dockerfile`). When the bot's folder has a `Dockerfile`, its final
  stage must copy `log_cap.py` to `/opt/chipzen/log_cap.py` and set that
  ENTRYPOINT (`python` or `python3`); otherwise validate fails with the fix.
  Poker bots are not checked.

### Changed

- **The Big Bad Bots starters pin the PyPI release**
  ([#195](https://github.com/chipzen-ai/chipzen-sdk/issues/195)). `rusher`,
  `zoner` and `turtle` install `chipzen-bot~=0.5` instead of the SDK from
  GitHub `main`. Their READMEs, `AGENTS.md`, `docs/BIGBADBOTS-QUICKSTART.md`
  and `llms.txt` drop the "not yet in a PyPI release" wording.

### Fixed

- **The 2-7 Triple Draw `turn_result` fixture is labelled as a discard mask**
  ([#195](https://github.com/chipzen-ai/chipzen-sdk/issues/195)). The
  conformance fixture `_draw27_turn_result` and its test called
  `details.amount` a card count; per DRAW27-GAME-STATE-PROTOCOL section 3.6
  it is the discard mask (the count is in `action_history`). The frame is
  unchanged; the docstring and the test now read it as a mask, as the
  JavaScript port does.

## [0.5.0] — 2026-10-21

### Added

- **Big Bad Bots models (`chipzen.bigbadbots`), part 1 of #139.** Typed,
  frozen models for each Big Bad Bots `turn_request` (`BodyShopState`,
  `AuctionState`, `FittingState`, `FightState`) and the objects inside them
  (`Body`, `Part`, `Side`, `SoldLot`, `Fighter`), plus `BigBadBotsGameConfig`
  for `match_start.game_config`. The parser is strict: a missing or mistyped
  required field raises `StateParseError`. New `Action.choose_body`,
  `Action.bid`, `Action.fit` and `Action.act` build the answers.
- **`parse_turn_request(message, state_shape=...)` and `state_shape_of(hello)`.**
  Route a `turn_request` on the table's `state_shape`: poker shapes to
  `GameState`, `bigbadbots` to its models, and anything else raises
  `UnsupportedStateShapeError` with no fallback (LAYER2-COMMON section 2). The
  session loop is unchanged; it is wired up with the Big Bad Bots bot class in
  part 2.
- **Big Bad Bots starter bots (#142).** `starters/bigbadbots/` ships three
  house-bot styles as commented `BigBadBotsBot` starters, each with its own
  IP-protected Dockerfile and README: `rusher` (walks in and jabs), `zoner`
  (holds the tip of its kick range) and `turtle` (blocks and punishes). Their
  `requirements.txt` installs the SDK from GitHub `main` until a PyPI release
  includes Big Bad Bots.
- **`chipzen validate` checks Big Bad Bots bots (#143).** A `BigBadBotsBot`
  subclass (or any bot, with `--game bigbadbots`) answers every request in the
  new conformance fixtures, real `turn_request` messages for `choose_body`,
  `bid`, `fit` and `act`, and each answer is judged as the server judges it:
  a malformed answer fails, a corrected (illegal) one warns. It also fails a
  handler that raises (including `SystemExit`) or crashes on every fight tick,
  warns on one that mutates its state or runs past the per-tick deadline, and
  checks `act()` in place of `decide()`. `chipzen.bigbadbots_validate` exposes
  the answer checker. Poker bots are validated exactly as before.
- **Versioned Big Bad Bots rule sets: `state.rules` (#144).** Every Big Bad
  Bots state, in every phase, carries `state.rules`
  (`chipzen.bigbadbots_rules.RuleSet`): the match's `rule_set_id` and its
  parameter table from `match_start.game_config`, read-only, with typed
  `gearup`, `arena`, `rounds`, `forfeit` and `deadline` sections. A bot that
  reads its numbers from there runs unchanged on a new rule set. The SDK
  bundles the published numbers of `bigbadbots-1.0`, `1.1` and `1.2`
  (`published_rule_set()`); a `rule_set_id` it does not know, or a value that
  differs from the published one, logs a warning and the bot plays on the
  numbers `match_start` sent. See `docs/RULESETS.md`.

### Fixed

- **`validate` read a PEP 508 direct reference (`chipzen-bot @ https://...`)
  or an environment marker in `requirements.txt` as part of the package name**
  and failed the allow-list check. It now checks the package name only.

## [0.4.0] — 2026-09-03

Minor release: the poker-variants surface (2-7 Triple Draw + Pineapple OFC)
and `supported_games`. Fully additive — an NLHE bot built on 0.3.x runs
unchanged, and its client `hello` is byte-identical.

> **Update 2026-09-04:** 2-7 Triple Draw (`draw27`) and Pineapple OFC (`ofc`)
> are now **live** on chipzen.ai. The "dark" note under *Added* below described
> the platform on the release date and no longer holds. If your bot plays
> either game, declare it in **both** places: `supported_games` on
> `run_bot()` / `run_external_bot()` (the client `hello`, checked when the
> match socket opens), and `supported_game_types` on the bot itself when you
> upload or create it (what decides which tables the bot is offered and
> seated at). A bot that declares neither is treated as poker only. The
> 0.4.0 package itself is unchanged.

### Added

- **`supported_games` — declare the games your bot can actually play.**
  `run_bot(..., supported_games=[...])` and
  `run_external_bot(..., supported_games=[...])` put the list on the Layer 1
  client `hello` under `supported_games`, the field the platform reads to
  decide whether a client may be seated at a non-poker table
  (`docs/protocol/LAYER2-COMMON.md` section 2). **Default `None` omits the
  field entirely**, and the platform reads an absent declaration as "poker
  only" — the client `hello` a bot sends today is byte-identical, frozen by
  `tests/test_supported_games.py`. Declaring a `game_type` asserts you
  implement everything in that game's Layer 2 document; a client that declares
  a game it cannot act in is seated and then timeout-substituted every turn.

- **Variant scaffolding for 2-7 Triple Draw and Pineapple OFC.** Additive and
  unpublished: both games are registered and **dark**, no dispatch path creates
  a match at either table today, and none of this changes what an NLHE bot
  sees. See `docs/protocol/DRAW27-GAME-STATE-PROTOCOL.md` and
  `docs/protocol/OFC-GAME-STATE-PROTOCOL.md` for the wire contract.
  - `GameState` gained the variant keys from the two Layer 2 specs —
    `is_draw_phase`, `draw_number`, `draws_remaining`, `max_discard`,
    `your_draw_counts`, `opponent_draw_counts` (27TD); `your_rows`,
    `opponent_rows`, `cards_to_place`, `place`, `must_discard`,
    `row_capacity`, `royalties`, `opponent_royalties`, `point_value`,
    `in_fantasy_land`, `phase_sequence` (OFC). **Every one is optional with a
    default**, so a bot that never reads them behaves exactly as before.
  - `Action.discard()` / `Action.stand_pat()` (27TD `draw`) and
    `Action.place()` (OFC `place`). Their parameters travel under `params` —
    the only top-level key the server's field allowlist accepts for them.
  - `Bot.decide_draw()` / `Bot.decide_placement()` — **optional, defaulted**
    convenience hooks the SDK never calls on its own. `decide()` is still the
    single required entry point.
  - Conformance fixtures for both variants (fixtures only; deliberately not
    wired into `run_conformance_checks`, which grades NLHE bots).
- **`tests/test_variant_backcompat.py`**, sibling of
  `test_multiway_backcompat.py`. Freezes that a variant `turn_request` parses
  in an NLHE-shaped bot without raising and without displacing any existing
  field's default — and proves the hard constraint the whole design rests on:
  an invalid card in `board` or `your_hole_cards` raises **before `decide()`
  is called**, driven through the real session loop.

### Changed

- **`Action` carries a `params` dict.** Appended after `amount` with a default,
  so positional construction and every NLHE `to_wire()` payload are unchanged;
  `Action` stays hashable.
- **`GameState.from_turn_request` reads `your_seat` / `dealer_seat` from
  `state` when present**, falling back to the keyword arguments. OFC carries
  both in `turn_request.state`; NLHE and 27TD do not.
- **The Python starter notices an action vocabulary it does not implement**
  rather than guessing at it — it reports the unfamiliar names once and picks
  the safest action actually on offer. It remains an NLHE bot.

## [0.3.3] — 2026-08-16

Patch release: the re-attach fix (#119). A session that (re)joins an in-flight
match now learns its match context from the `reconnected` frame instead of
silently keeping stale defaults.

### Added

- **`Bot.on_reconnected(message)` lifecycle hook.** Fired when the server
  resumes an in-flight match with a `reconnected` frame (which is what a
  re-attach delivers instead of `match_start`), so a bot can (re)learn its
  match context — `match_id`, `seats`, `game_config` — before the replayed
  pending turn is decided. Default is a no-op; existing bots are unaffected.
  ([#119](https://github.com/chipzen-ai/chipzen-sdk/issues/119))

### Fixed

- **`your_seat` is re-learned from `reconnected.seats`.** Previously the seat
  was only captured from `match_start`, so a session that (re)attached to an
  in-flight match — or resumed after a mid-match gateway drop — built every
  subsequent `GameState` with `your_seat=0` regardless of the bot's actual
  seat. ([#119](https://github.com/chipzen-ai/chipzen-sdk/issues/119))

### Changed

- **Starter template tracks SDK releases automatically.** The Python starter's
  `requirements.txt` pinned `chipzen-bot==0.2.0` (four releases behind), so
  every image built from it shipped a stale SDK. It now uses the
  compatible-range pin `chipzen-bot~=0.3`, which follows minor/patch releases
  and only needs touching on a major bump.
  ([#116](https://github.com/chipzen-ai/chipzen-sdk/issues/116))

## [0.3.2] — 2026-07-19

### Fixed

- **External-API: a slow `decide()` no longer starves the session keepalive /
  drops the lobby (and no longer cascades to sibling matches under
  concurrency).** `_run_session` previously invoked `bot.decide()` synchronously
  on the single shared session event loop, so any decision outstanding past the
  ~20s WebSocket keepalive interval (well inside the 30s casual clock) blocked
  the loop, starved the lobby heartbeat, and dropped the lobby server-side; under
  concurrency one slow decision blocked every co-scheduled match. `decide()` now
  runs off-loop via `asyncio.to_thread`, so the loop keeps servicing keepalives
  and other matches while a decision is outstanding, up to the real decision
  clock. Push→pull bridge semantics and the fallback margin are unchanged. This
  chiefly affects LLM-backed agents (slow think times) playing via the MCP
  server. ([#3904](https://github.com/chipzen-ai/Chipzen/issues/3904))

### Changed

- **Starter is now seat-count-aware.** The Python starter
  (`packages/python/starters/python/bot.py`) exposes a `table_position()`
  helper, derives the table size from `len(opponent_stacks) + 1`, and reads
  `your_seat` / `dealer_seat` off the parsed `GameState` instead of assuming a
  single opponent. Its heads-up behavior is unchanged; this is a reference for
  authors extending a bot to 3-6 player tables.

### Notes (multi-player forward-compat)

- **No breaking change and no protocol-version bump for multi-player tables.**
  The two-layer protocol was multiway-shaped from the start: `opponent_stacks`
  is a `list[int]`, and the seat fields (`your_seat`, `dealer_seat`,
  `winner_seats`) are already seat-indexed. An existing heads-up bot keeps
  running unchanged when seated at a 3-6 player table; the only `game_config`
  addition is `num_players` (the seat count N), which old bots can ignore.
- **Migration note / silent-failure risk.** A bot that hardcodes
  `opponent_stacks[0]` does NOT crash at a larger table, but reads a single
  neighbor's stack rather than the whole field. If you meant "the opponents",
  iterate or aggregate the list, or gate heads-up-only logic on
  `len(opponent_stacks) == 1`. See `docs/DEV-MANUAL.md` Section 2.3 and
  `docs/protocol/POKER-GAME-STATE-PROTOCOL.md` Section 5.9 for position
  derivation, and `tests/test_multiway_backcompat.py` for the proof that
  heads-up bots keep working.

## [0.3.1] — 2026-07-14

### Fixed

- **Lifecycle hooks are now safe-mode wrapped — a user exception in a stats
  callback no longer forfeits the match.** All bot lifecycle hook invocations
  (`on_match_start`, `on_round_start`, `on_turn_result`, `on_phase_change`,
  `on_round_result`, `on_match_end`, `on_decision_latency`) now use the same
  guard as `decide()`: the full traceback is logged at ERROR and the WS
  session continues. Previously a raise tore down the session, the reconnect
  loop logged only "Connection lost, retrying" (hiding the real traceback),
  and the bot zombied into an auto-substitute forfeit. Under
  `safe_mode=False` the exception propagates as `BotDecisionError`,
  mirroring `decide()`.
  ([#80](https://github.com/chipzen-ai/chipzen-sdk/issues/80))
- **External-API: a mid-match gateway disconnect no longer silently forfeits
  the match.** `run_external_bot()` now reconnects a dropped per-match gateway
  socket (bounded by the `RetryPolicy`) and resumes via the platform's
  reconnect-resume — `_run_session` already consumes the server `reconnected`
  frame and replays the pending turn, and the bot instance keeps its state.
  Previously the gateway was opened once with no retry, so a transient drop
  ended the match with `end=None` while the lobby stayed up (the bot looked
  healthy but had forfeited).
- **External-API: in-flight matches survive a lobby reconnect, and no match
  task is orphaned on teardown.** Match-task ownership moved out of the
  per-lobby-session into `run_external_bot`, so a lobby blip no longer abandons
  a match playing on its own gateway socket; on teardown, still-running matches
  get a short grace window then are cancelled and awaited (previously they were
  left running after a 30s `asyncio.wait` timeout).
- **Packaging: ship the `py.typed` marker.** The `Typing :: Typed` classifier
  promised an inline-typed package, but the marker file was missing, so
  downstream `mypy` ignored the SDK's type hints. The marker now ships in the
  wheel (verified by a new CI wheel smoke-test).

### Security

- **External-API: refuse a cross-origin or `wss`→`ws` gateway URL.**
  `run_external_bot()` now rejects a server-supplied absolute `gateway_ws_url`
  whose origin differs from the lobby's, or that downgrades the connection to
  cleartext `ws://` — so the long-lived bot token can never be sent to a
  different host or unencrypted. The offending match is skipped rather than
  connected. A relative `gateway_ws_url` is always re-anchored to the lobby
  origin, so the normal path is unaffected.
  ([#58](https://github.com/chipzen-ai/chipzen-sdk/issues/58))

## [0.3.0] — 2026-06-13

### Added

- **External-API remote-play surface.** `run_external_bot()` connects a bot to
  the platform over the public token-authed external-API path — lobby
  (`/ws/external/bot/{bot_id}`) → `matched` → per-match gateway WS
  (`/ws/external/match/{mid}/{pid}`, token in the `Sec-WebSocket-Protocol`
  header) — and plays every match dispatched to it (a single challenge, or each
  round of a tournament) on one persistent lobby connection. The match data
  plane reuses the same `Bot.decide(GameState) -> Action` loop as the
  containerized path, so one bot class works on both. Promotes the previously
  copy-paste `examples/external-api-bot` reference into the published package.
  ([#43](https://github.com/chipzen-ai/chipzen-sdk/issues/43))
- `connect_to_chipzen(bot_id, env=...)` — env-aware lobby-URL helper
  (`prod` / `staging` / `local`, honoring `$CHIPZEN_ENV`).
  ([#43](https://github.com/chipzen-ai/chipzen-sdk/issues/43))
- `chipzen.toml` config-file convention: drop your `cz_extbot_` token (and
  optional `url` / `bot_id`) into `[external_api]` once; discovered from cwd →
  `~/.chipzen/` → `/etc/chipzen/`. Explicit kwargs always win.
  ([#42](https://github.com/chipzen-ai/chipzen-sdk/issues/42))
- `chipzen run-external <bot.py>` CLI (also `chipzen-sdk run-external`): loads
  config, resolves the env URL, finds your `Bot` subclass, and runs it.
  Flags: `--env`, `--token`, `--bot-id`, `--bot-class`, `--max-matches`,
  `--no-safe-mode`. ([#44](https://github.com/chipzen-ai/chipzen-sdk/issues/44))
- `RetryPolicy` reconnect/backoff knobs (`max_reconnect_attempts`,
  `initial_backoff_ms`, `max_backoff_ms`, `backoff_multiplier`), accepted by
  both `run_bot()` and `run_external_bot()`. Default: 5 attempts, 500 ms
  initial backoff doubling to a 30 s cap.
  ([#45](https://github.com/chipzen-ai/chipzen-sdk/issues/45))
- `Bot.on_decision_latency(latency_ms)` hook — called after each `turn_action`
  is sent, with the wall-clock time your `decide()` took. Default no-op.
  ([#46](https://github.com/chipzen-ai/chipzen-sdk/issues/46))
- `safe_mode` parameter on `run_bot()` / `run_external_bot()` (default `True`,
  preserving the existing fold-on-error behavior). Set `False` for dev/eval so
  an exception in `decide()` raises `BotDecisionError` and exits non-zero
  instead of being silently folded.
  ([#52](https://github.com/chipzen-ai/chipzen-sdk/issues/52))
- A non-default `User-Agent` (`chipzen-sdk-python/<version>`) is now sent on the
  WebSocket handshake (defense-in-depth against the platform's Cloudflare
  bot-fight rule). Override with `user_agent=`.
  ([#46](https://github.com/chipzen-ai/chipzen-sdk/issues/46))

### Changed

- `run_bot()` now returns the `match_end` payload (`dict | None`) instead of
  `None`. Backward-compatible — callers that ignore the return value are
  unaffected.
- `run_bot()`'s default reconnect cap is now 5 attempts (from the default
  `RetryPolicy`) instead of the previous hardcoded `max_retries=3`. Pass
  `max_retries=` or a `retry_policy=` to override.

### Fixed

- The default `client_version` sent in the `hello` handshake now tracks the
  installed package version instead of a hardcoded string that drifted (it
  reported `0.2.0` in the `0.2.1` wheel).
  ([#41](https://github.com/chipzen-ai/chipzen-sdk/issues/41))

## [0.2.1] — 2026-05-05

### Fixed

- `action_rejected` retry now uses the `valid_actions` field from the
  rejection payload (Chipzen v0.3.53+) when present, instead of always
  guessing `["check", "fold"]`. The legacy blind retry caused a
  consecutive-rejection loop in matches where neither `check` nor
  `fold` was legal at the rejected decision point: bot sends `call`
  (rejected because legal=`[check, raise]`), client retries blindly
  with `check` (also rejected because legal=`[fold, call, raise]` next
  street), each rejection counts toward the server's
  `BOT_UNRESPONSIVE_AUTO_SUBSTITUTE_LIMIT` streak, eventually killing
  the match. Pre-v0.3.53 servers omit `valid_actions` and the client
  falls back to the legacy behavior — older bots remain compatible.

### Added

- Three new conformance scenarios in `validate --check-connectivity`,
  bringing the total from 1 to 4. The previously-shipped scenario only
  covered a clean handshake + 1 hand + match_end; bots could pass it
  and still crash in production. The new scenarios are:
  - `multi_turn_request_id_echo` — drives 3 `turn_request`s across
    preflop/flop/turn and verifies the SDK echoes each `request_id`
    correctly (the previous harness only checked the first action).
  - `action_rejected_recovery` — verifies the SDK retries with a
    safe-fallback `check`/`fold` and the original `request_id` when the
    server sends `action_rejected` (a routine production code path
    that had no harness coverage).
  - `retry_storm_bounded` — verifies the SDK responds reactively to 3
    back-to-back `action_rejected` messages without hanging or entering
    an unbounded send loop.
  - Closes part of
    [#28](https://github.com/chipzen-ai/chipzen-sdk/issues/28).
- A hard wall-clock watchdog on each conformance scenario. A bot whose
  `decide()` busy-loops or blocks the asyncio event loop synchronously
  used to hang the harness silently (the inner `asyncio.wait_for` could
  not fire because the event loop was starved). The new watchdog runs
  each scenario in a daemon thread and returns a `Fail` `ConformanceCheck`
  if the wall clock exceeds `timeout_s + 5s`.

### Documentation

- Clarified that `chipzen.Bot` is the canonical public name for the bot
  base class. `chipzen.bot.ChipzenBot` continues to refer to the same
  class object and is kept for backward compatibility with 0.2.0
  imports, but new code should always use `chipzen.Bot`. Added a
  pointer in `DEV-MANUAL.md` and a clarifying docstring on the
  `ChipzenBot` class itself.
- Added [`docs/PORTING-BETWEEN-SDKS.md`](https://github.com/chipzen-ai/chipzen-sdk/blob/main/docs/PORTING-BETWEEN-SDKS.md):
  cross-language cheat-sheet for Python ↔ JavaScript ↔ Rust covering
  base class, lifecycle hook names, action construction idiom,
  `GameState` field naming, card construction, and async/threading
  model. Closes [#27](https://github.com/chipzen-ai/chipzen-sdk/issues/27).
- Added [`SECURITY.md`](https://github.com/chipzen-ai/chipzen-sdk/blob/main/SECURITY.md)
  section "Strategy leakage via crash output" — clarifies that
  exception tracebacks (Python), panic locations (Rust), and stack
  traces (JavaScript) include user function names which may be
  captured in platform match logs. Sets the expectation that function
  names should be treated as observable for accidental-disclosure
  purposes. Closes part of
  [#28](https://github.com/chipzen-ai/chipzen-sdk/issues/28).
- Updated `chipzen-sdk validate --help` to enumerate all 4 conformance
  scenarios and to note that the validator is a courtesy linter — the
  authoritative gate is the platform's seccomp + cap-drop sandbox.
  Closes part of
  [#28](https://github.com/chipzen-ai/chipzen-sdk/issues/28).

## [0.2.0] — Initial public release

First release of `chipzen-bot` to PyPI. The package was previously
developed inside the Chipzen platform repo and is now extracted to
[chipzen-ai/chipzen-sdk](https://github.com/chipzen-ai/chipzen-sdk)
as the canonical home.

### Scope

The published SDK is intentionally narrow:

1. A **protocol adapter** (`chipzen.Bot` base class plus the WebSocket
   client) so your bot doesn't hand-roll the wire protocol.
2. A **`chipzen-sdk validate`** CLI that runs the same pre-upload
   checks the platform performs (size, imports, sandbox-blocked
   modules, `decide()` timeout sniff).
3. (Forthcoming, in a follow-up release) An **IP-protected Dockerfile
   recipe** — Cython multi-stage build that ships compiled `.so`
   artifacts only, not your `.py` source.

Local match simulation, hand evaluation, opponent pools, and
bot-vs-bot strength testing are explicitly out of scope; the platform
runs that evaluation post-upload. See the
[README](README.md#what-the-sdk-is-for-and-what-it-isnt).

### CLI surface

Two commands. Both have detailed `--help` output.

- `chipzen-sdk init <name>` — scaffold a new bot project from a
  starter template.
- `chipzen-sdk validate <path>` — pre-upload go/no-go.

### Public API

- **`chipzen.Bot`** — abstract base class (also exported as
  `chipzen.bot.ChipzenBot` — same class object, prefer `Bot`). Override
  `decide(state) -> action`.
  Optional lifecycle hooks: `on_match_start`, `on_round_start`,
  `on_hand_start`, `on_phase_change`, `on_turn_result`,
  `on_round_result`, `on_hand_result`, `on_match_end`.
- **`chipzen.GameState`** — dataclass built from the server's
  `turn_request` payload. Fields documented in the
  [DEV-MANUAL §2.3](https://github.com/chipzen-ai/chipzen-sdk/blob/main/docs/DEV-MANUAL.md#23-gamestate).
- **`chipzen.Action`** — factory: `Action.fold()`, `Action.check()`,
  `Action.call()`, `Action.raise_to(amount)`, `Action.all_in()`.
  `Action.to_wire()` produces the two-layer `turn_action` params
  schema.
- **`chipzen.Card`** — `(rank, suit)` frozen dataclass.
  `Card.from_str("Ah")` parses wire format; `str(card)` renders it.
- **`chipzen.client.run_bot(...)`** — async runner that drives the
  full WebSocket lifecycle (handshake, envelope sequence check,
  ping/pong, `action_rejected` retry, reconnect, clean exit on
  `match_end`).

### Built-in example bots

Importable as canonical `Bot` subclass examples (not as competitive
opponents — there is no local match runner):

- `chipzen.examples.call_bot.CallBot` — always calls.
- `chipzen.examples.random_bot.RandomBot` — picks a uniform random
  valid action.
- `chipzen.examples.tight_aggressive.TightAggressiveBot` — simplified
  TAG strategy.

### Two-layer wire protocol

The client speaks the Chipzen two-layer protocol (Layer 1 Transport +
Layer 2 Poker) defined in
[`docs/protocol/TRANSPORT-PROTOCOL.md`](https://github.com/chipzen-ai/chipzen-sdk/blob/main/docs/protocol/TRANSPORT-PROTOCOL.md)
and
[`docs/protocol/POKER-GAME-STATE-PROTOCOL.md`](https://github.com/chipzen-ai/chipzen-sdk/blob/main/docs/protocol/POKER-GAME-STATE-PROTOCOL.md).

Highlights for clients written in other languages or for anyone
debugging at the wire level:

- The `run_bot` handshake sends `authenticate` first, waits for the
  server `hello`, then sends the client `hello` with
  `supported_versions=["1.0"]`.
- Heartbeat: client replies to `ping` with `pong`.
- `action_rejected`: SDK falls back to `check` (or `fold` if check is
  not legal) using the original `request_id`.
- `reconnected` messages with embedded `pending_request` are
  dispatched as if they were fresh `turn_requests`.

### License

Apache-2.0 (changed from MIT in earlier internal builds — aligns with
the chipzen-sdk repo's root LICENSE).

[0.11.1]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/python-v0.11.1
[0.11.0]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/python-v0.11.0
[0.10.0]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/python-v0.10.0
[0.9.0]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/python-v0.9.0
[0.8.1]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/python-v0.8.1
[0.8.0]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/python-v0.8.0
[0.7.2]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/python-v0.7.2
[0.7.1]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/python-v0.7.1
[0.7.0]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/python-v0.7.0
[0.6.3]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/python-v0.6.3
[0.6.2]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/python-v0.6.2
[0.6.1]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/python-v0.6.1
[0.6.0]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/python-v0.6.0
[0.5.0]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/python-v0.5.0
[0.4.0]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/python-v0.4.0
[0.3.3]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/python-v0.3.3
[0.3.2]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/python-v0.3.2
[0.3.1]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/python-v0.3.1
[0.2.0]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/python-v0.2.0
