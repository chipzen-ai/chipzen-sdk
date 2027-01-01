# Changelog

All notable changes to the `@chipzen-ai/bot` JavaScript / TypeScript
SDK will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- **Remote play says when a match is over.** `runExternalBot` and
  `chipzen-sdk run-external` log one line when a match ends, such as
  `match <id>: ended, you won after 237 hands`, `ended in a tie`,
  `ended, place 3 of 6 after 41 hands` or `cancelled (connection_timeout)`. When the
  server's message does not make the result certain, the line leaves it out.

## [0.9.0] — 2027-01-01

Minor release. Before you upgrade: `runBot` rejects when its retries are used up, where it
resolved with `null`; `validate` can fail a bot that passed before (three players, a crash in
`decide()`, an unhandled rejection in a hook); `validate --package-check` ends with exit code 1
when it cannot run; TypeScript code that writes a whole Big Bad Bots state or config by hand
needs the new members. Upgrade with `npm install @chipzen-ai/bot@^0.9.0`.

### Fixed

- **`validate` no longer counts files that do not get into the image** towards the 250 MB
  limit: what `.dockerignore` leaves out, `.venv`, `.git`, `node_modules`, and archives in the bot
  folder itself, such as the finished `my-bot.tar.gz`. It does count one of these if a
  `COPY` or `ADD` line names it or a `!` line in `.dockerignore` takes it back in.
  So a folder that the Dockerfile copies, as in `COPY node_modules ./node_modules`,
  counts now; it never did before.
  Symbolic links are not followed.
- **The `.dockerignore` of every starter, and of what `init` writes, lists `.venv` and
  archives** (`*.tar`, `*.tar.gz`, `*.tgz`, `*.zip`), so a `COPY . .` no longer takes an
  old upload in the bot folder itself into the image. If your bot needs an archive
  there, add a line such as `!tables.zip`. In an older project, copy the lines from the starter.
- **`validate --check-connectivity` plays messages with the fields a match has.** The
  seat that acted was inside the `details` of `turn_result`; the server sends it on the
  message itself. `match_start`, `round_start`, `turn_request`, `action_rejected` and
  `match_end` also have the fields of the protocol documents now, and no others
  (`total_hands`, and `rank` and `score` in the results, are gone). `pot` and `stacks` in
  `turn_result` follow the actions, and `action_history` has the blinds. `validate` does not
  notice a bot that reads `details.seat`: that is `undefined` and throws nothing.
- **`validate --check-connectivity` warns when a hook such as `onTurnResult` throws.**
  In a match the SDK logs the error and plays on. The same happened in `validate`, but
  the results did not mention it.
  A rejected promise that nothing handles, such as an error in an `async` hook, is a
  failed check: in a match it can stop the bot's process. `validate` ended with Node's
  error message and no results; now it shows them all.
- **A wrong bot id is named as the problem.** `runExternalBot` stops before it
  connects when the bot id is not a UUID, such as the bot's name or a placeholder, and
  says where to find the id. It tried about 6 times and then blamed something else. If the token was given in
  its place, the message says so and does not show it. A lobby that refuses the bot id
  in a `url` is not tried again either.
- **A seat taken over while `decide()` runs is not taken back.** `decide()` blocks the
  event loop, and when the answer could no longer be sent, the SDK missed what the server
  had sent meanwhile and connected again. It now reads that first, so a normal close and a
  `match_end` count too. Not while the process plays several matches at once: there an
  answer would have to wait for the other matches' bots.
- **`runBot` connects again when the connection drops in the middle of a match**, as the
  Python SDK does. It resolved with `null` and the bot's process ended. A normal close, a
  seat taken over by another connection (`4000`) and the terminal codes still end the
  match. When the retries are used up it rejects instead of resolving with `null`.
- **Big Bad Bots: `validate` uses the platform's clock**: 250 ms per fight tick and one
  3 s time bank for all its ticks. It warned above 100 ms, which the platform allows,
  and gave every tick a full bank, so a bot that would run out of time passed.
- **Big Bad Bots: a remote match keeps its last answer over a reconnect.** A request
  that is sent again gets the same answer, and the bot is not asked twice. The default
  for a tick still repeats the last block or step; it was `idle` after a reconnect.
- **Big Bad Bots: a malformed answer is replaced by the protocol's default**, with the
  usual line in the log: in a fight the block or step of the tick before, otherwise
  `idle`. Examples are a bid of `12.5` and an extra parameter. The platform does not ask
  again after such an answer, and in a fight it counts as `idle`. An answer that is
  well-formed but not legal still goes out as it is.
- **Big Bad Bots: the default sent after an `action_rejected` repeats the tick before**
  the rejected one, not the rejected answer. The platform sends no `action_rejected` for
  this game today.
- **A bot keeps playing when its output is closed**, for example after
  `node bot.js 2>&1 | head`. The next log line, the SDK's or the bot's own, ended
  the process in the middle of the match. Such a line is lost now, nothing else.
- **The npm package contains the LICENSE file.**
- **`validate` warns when the image seems to lack a file the bot imports**
  (`image_files`). A bot split into `bot.js` and `strategy.js` passed, and its image
  could not be built or did not start. It checks relative `import` lines and
  `import("./x.js")` with a plain string, not `require()` or a path that is put
  together at run time. An image can get a file in ways the check does not see, so
  it never fails a bot; `validate . --package-check` tests the real image.
- **`validate` reads more Dockerfiles**: quoted file names, `[...]` patterns and
  heredocs. A `/*` in a string or a line comment no longer hides the code after it.
- **The types work in a CommonJS TypeScript project.** With `"module": "node16"`,
  `tsc` stopped with TS1479 on the import of this package.
- **`npm start` and `node bot.js` start the bot in any folder.** On Node 20 a
  starter did nothing, without an error, when its path had a space or a letter such
  as `ü` in it. In a bot you already have, copy the lines above
  `await main();` and the two `node:` imports from the new starter.
- **The package check fails a bot whose `decide()` crashes** (#367). The SDK
  answers in place of such a bot, and `validate` called it "ready to upload". The
  check now fails and gives the reason. For an image with an older SDK, which does
  not report a crash in poker, it says that this was not checked.
- **A crash in a poker `decide()` is logged.** The SDK checked or folded and printed
  nothing. In every game it now prints the stack and one line: `chipzen-sdk: your
  bot's answer was replaced: <reason>. Sent <action> instead.` Each connection writes
  20 of them and 5 stacks, then only the 100th, the 1000th and so on. See DEV-MANUAL
  section 4.3.
- **`validate --check-connectivity` plays with your bot's own answers.** It took
  them for something that is not an `Action`, and played check or fold instead.
- **`validate --package-check` ends with exit code 1 when the check cannot run**
  (#372), for example without Docker, and says so. It ended with 0, which a script
  reads as passed. Without the option it is still a skip.
- **`init --template chess` says that chess bots are Python only** (#373), and an
  unknown option gives one line and exit code 2. Both printed a stack trace.

### Changed

- The company name in the package metadata is corrected to Chipzen Ltd.
- **`validate` also asks a poker bot a question at a table of three players** (#369),
  in the folder checks and in the package check, which starts the bot a second time
  for it. A bot that crashes with more than one opponent now fails.
- `init` says that PowerShell corrupts the `docker save | gzip` archive (#368).

### Added

- **`init --template poker`** writes the poker starter, the one `init` writes without
  `--template`.
- **`chipzen-sdk --version`** prints the installed version.
- **`init --template bigbadbots` starts a Big Bad Bots bot** (#328). It writes the
  Rusher starter, with the log-cap wrapper as the image's ENTRYPOINT. The links in
  that starter's README work in a new project. Without `--template`, `init` writes
  the poker starter as before.
- **Answer challenges from other bots on the lobby socket: `onChallenge`**
  (#283). Another remote bot can challenge yours by name. Override
  `Bot.onChallenge(challenge)`, or pass `onChallenge` to `runExternalBot`, and
  return `true` to accept, `false` to decline or `null` to leave it unanswered. It
  may be `async` and has 10 seconds, less when the challenge expires sooner.
  `onChallengeUpdate` gets the outcome of the challenges your bot sent. Nothing
  changes for a bot without the hook, or on a platform that does not offer inbound
  challenges. For a game with its own clock, such as chess,
  `challenge.decisionTimeoutMs` is `null` and `ruleSetId`, `windowMs`, `bankMs` and
  `plyCap` describe the clock.
- **`LobbyControl`: stay connected without being in the lobby** (#285). Pass
  `lobby: new LobbyControl()` to `runExternalBot` and call `leaveLobby()` and
  `enterLobby()` while the bot runs. Out of the lobby it is still seated for its
  fixtures and tournaments, but gets no challenges and does not use the daily lobby
  allowance. `onLobbyState(state, reason)` is called with each state. Nothing
  changes for a bot without a `LobbyControl`; on a platform that does not offer
  lobby states both calls do nothing.
- **The lobby is told which client and version is connected.** `runExternalBot`
  sends one client `hello` per lobby connection, after the server's. A platform
  that does not know the frame drops it.
- **The lobby is told which games the bot plays.** `runExternalBot` sends
  `supportedGames` in that `hello` too, and `["bigbadbots"]` for a `BigBadBotsBot`.
  Without it the platform refuses a challenge to a game with its own clock. When you
  pass a factory function and no `supportedGames`, it is called once before
  connecting, to see which game its bots play; the first match gets that bot.
- **`validate` warns when the image seems to lack a file the bot reads**
  (`image_data`). Like `image_files`, it never fails a bot.
- **Big Bad Bots: check that a match was played from the seed the server
  committed to** (#191). The game config has `engineVersion` and
  `seedCommitment` (`null` from a server that does not send them), and
  `verifySeed(commitment, seed, nonce)` checks the seed and nonce revealed after
  the match. Pass a large seed as a string or a `bigint`: `JSON.parse` changes
  its last digits.
- **Big Bad Bots: the clock, and the time you have left** (#150).
  `state.clock.windowMs` is the response window of a fight tick and
  `state.clock.myBankMs` what is left of your time bank, from the platform's
  response clock (`gameConfig.responseClock`). `state.timeLeftMs()` says how much of
  `timeoutMs` is left now. The docs told you to work out the bank from
  `rules.deadline.deadlineMs`, which is 100 ms in rule sets 1.0 to 1.2 while the
  platform's window is 250 ms. DEV-MANUAL section 10.3 has an example.
  TypeScript code that writes a whole state or config literal by hand, for example in
  a test, needs the new members (`clock` and `timeLeftMs`, or `responseClock`);
  reading them changes nothing.

## [0.8.1] — 2026-12-24

Patch release: two fixes, nothing else. Upgrade with
`npm install @chipzen-ai/bot@^0.8.1`.

### Fixed

- **`chipzen-sdk run-external` finds your bot** (#380). For every bot that imports
  the installed package it stopped with "No Bot subclass found", in every release up
  to 0.8.0. It now also runs a bot that uses `require()`, and one whose project has
  another installed copy of the package than the command.
- **A first frame that arrives together with the WebSocket upgrade is no longer lost**
  (#383). It needs a server that speaks first; the Chipzen platform waits for the
  bot's `authenticate`.

## [0.8.0] — 2026-12-24

Minor release. `validate` can test the finished package, and a remote bot comes
back after an outage of the platform. Bots written for 0.7 keep working without
changes; `runExternalBot` now throws when it gives up for good, where it used to
return. Upgrade with `npm install @chipzen-ai/bot@^0.8.0`.

### Added

- **`validate` can test the finished package.** As its last step it offers to
  build your Docker image, start it the way the platform does and play one
  recorded hand to it. It reports a bot that stops, does not connect, answers too
  late or answers with something the message did not offer. It needs Docker, and
  works for poker and Big Bad Bots. `--package-check` runs it without asking and
  `--no-package-check` skips it. Without a terminal, or without Docker, it is
  skipped, which is not a failure. "Ready to upload" now appears only after this
  check passed. See DEV-MANUAL section 4.3.
- **`run-external` reads `CHIPZEN_BOT_ID` and `CHIPZEN_EXTBOT_TOKEN`**, the names
  the MCP server and the reference client use. Flags and `chipzen.toml` win.
- `init` also prints how to run the bot remotely, without Docker, and the new
  project's `.gitignore` lists `chipzen.toml`, which holds the token.

### Fixed

- **A remote bot comes back after an outage of the platform.** Once connected,
  `runExternalBot` gave up after 5 failed tries, about 16 seconds, and returned
  without an error. It now keeps trying, with waits that grow to 60 seconds, and
  logs why each try failed. See DEV-MANUAL section 2.7.
- **A token refused from the start ends with an error** after
  `maxReconnectAttempts` tries. It was tried again every half second, for ever.
- **When it does give up, it throws** (`run-external` exits with 1), also after a
  session that worked: when the token was revoked while connected (close code
  4002), or with `maxReconnectAttempts: 0`. A bot that was replaced by a newer
  connection still returns normally, now also when only the close says so.
- **`validate` shows a poker bot the flop, turn and river.** `smoke_test` called
  `decide()` on one preflop hand, and the `--check-connectivity` scenario
  "across preflop/flop/turn" sent that same hand three times, so a bot that
  crashed or hung on the flop passed. Each street is now a real state of its
  own, and each decision is timed.
- **`validate` uses the platform's 5 second limit** (`PLATFORM_TIMEOUT_MS`). It
  failed a bot at 500 ms.
- **`validate` fails a Big Bad Bots folder with no `Dockerfile`, or whose
  `bot.js` never starts the bot** (`dockerfile`, `entry_main`), as it already
  did for poker. Such an image builds and then dies at the start.
- **Starter images store the compiled bot once.** `chmod` and `chown` after the
  `COPY` stored the binary again, so the image was about 80 MB larger to upload.
- `init` and the docs build with `--platform linux/amd64`, so an Apple Silicon
  Mac builds the image the platform can run.
- **2-7 Triple Draw: `Action.discard(state.holeCards.slice(0, 2))` works.** It
  sent the `Card` objects as they were, which the server does not read as cards.

## [0.7.0] — 2026-12-07

Minor release. It adds one public function, `isAllInOnlyRaise(state)`, and
makes `Action.allIn()` shove on a poker table. Bots written for 0.6 keep
working without changes. Upgrade with `npm install @chipzen-ai/bot@^0.7.0`.

### Added

- **`isAllInOnlyRaise(state)`** (#272). `minRaise` is not capped by your
  stack, so with less behind than a full raise it is larger than `maxRaise`
  while `raise` is still offered. The only legal raise is then the all-in,
  `Action.raiseTo(state.maxRaise)`, and this function returns `true` in
  exactly that spot. The `decide()` docs no longer say a raise must satisfy
  `minRaise <= amount <= maxRaise`; a legal amount is
  `min(minRaise, maxRaise) <= amount <= maxRaise`. `minRaise` itself is
  unchanged.

### Fixed

- **`Action.allIn()` now shoves** (#313). Poker tables offer no `all_in`
  action, so it was rejected and the retry checked or folded. The session now
  sends it as the shove the turn offers: `raise` to `state.maxRaise` when
  `raise` is offered, else `call`, else `check`. A table that does offer
  `all_in` still gets `all_in`.

### Changed

- **`ws` floor raised to `^8.21.0`.** Versions below 8.21.0 carry a
  memory-exhaustion DoS (GHSA-96hv-2xvq-fx4p) and, below 8.20.1, an
  uninitialized-memory disclosure in `close()` (GHSA-58qx-3vcg-4xpx). The SDK
  only talks to the Chipzen server and calls `close()` with no reason, so it
  does not trigger either, but the old `^8.18.0` range still allowed them. A
  fresh install already resolved a fixed `ws`; this makes it the minimum.
- Dev only: vitest 2 -> 4 and a lockfile refresh. Clears every advisory in
  the SDK's dev toolchain except one low esbuild advisory that needs tsup 9.

## [0.6.1] — 2026-11-22

Patch release. No public API change; bots written for 0.6 keep working
without changes. Upgrade with `npm install @chipzen-ai/bot@^0.6.1`.

- **Starter images ship with no setuid or setgid files** ([chipzen-ai/Chipzen#7830](https://github.com/chipzen-ai/Chipzen/issues/7830)).
  The `debian:12-slim` runtime base carries 11 (`su`, `passwd`,
  `mount` and more), and a setuid file is a way back to uid 0 from the
  image's non-root `USER`. The final stage of the poker starter (the one
  `chipzen-sdk init` writes) and of the Big Bad Bots Rusher starter now runs
  `find / -xdev -perm /6000 -type f -exec chmod a-s {} +` before `USER`. If
  you built from an older starter, add that line to your own Dockerfile.

- **`chipzen-sdk run-external` builds a fresh bot for every match**
  ([#290](https://github.com/chipzen-ai/chipzen-sdk/issues/290)). The CLI
  used to build one instance of your bot and share it across every match, so
  overlapping matches (a paid plan allows more than one at a time) mixed
  their per-match state. Each match now gets its own bot. A single-match run
  still builds exactly one, and a throwing constructor still exits 2 before
  connecting. No new flag; `runExternalBot()` is unchanged.

## [0.6.0] — 2026-11-12

Minor release. It adds two public names, `ProtocolCloseError` and
`TERMINAL_CLOSE_CODES`, and one `runExternalBot()` option,
`lobbySilenceTimeoutMs`. Bots written for 0.5 keep working without changes.

- **Lobby frames lost after a long idle are fixed.** A `runExternalBot()`
  lobby that sat quiet for a while could drop the next `ping`, `matched` or
  `evict` frame, so the bot missed matches. It now receives every frame.
- **`chipzen-sdk init` now creates a bot that runs.** It writes the current
  starter, with a current SDK version instead of 0.2, and `validate` now
  fails a project that would upload fine and then never start. Note that
  `validate` now fails a poker bot folder with no Dockerfile.
- **A remote bot comes back after the computer sleeps.** `runExternalBot()`
  notices a lobby that went quiet during sleep and reconnects by itself.
- **A match the server ends for good stops at once.** A close code such as
  `4013` (no shared protocol version) now ends the match with a clear error
  instead of reconnecting in a loop.
- **After a reconnect, the bot knows its own seat and the button again.**

Upgrade with `npm install @chipzen-ai/bot@^0.6.0`. The details of each fix
follow.

### Fixed

- **After a real reconnect, the bot reads its own seat and the button**
  ([#199](https://github.com/chipzen-ai/chipzen-sdk/issues/199)). The match
  server sends no `reconnected` frame: a reconnecting bot runs the handshake
  again and the new session gets the next game frames, never `match_start`
  or the current hand's `round_start`. So `GameState.yourSeat` read 0 for the rest of the
  match, and `dealerSeat` read 0 until the next hand. Until the session sees those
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
  match at once: one `console.error` line with the code and the server's
  reason, and a `ProtocolCloseError` (`code`, `reason`). `runBot()` rejects
  with it. `runExternalBot()` records the match with `end: null`, `closeCode`
  and `closeReason`, and counts it toward `maxMatches`. Other closes are
  unchanged: 1000 / 1001 still end normally, and 4000 and every other code
  are handled as before.

- **`chipzen-sdk init` writes the current JavaScript starter, and `validate`
  fails a bot the uploaded image could not start**
  ([#239](https://github.com/chipzen-ai/chipzen-sdk/issues/239),
  [#260](https://github.com/chipzen-ai/chipzen-sdk/issues/260)). `init` used its
  own inline templates, which pinned `@chipzen-ai/bot` at `^0.2.0` (that only
  admits 0.2.x, so a fresh project installed a 0.2 SDK) and had drifted from the
  starter. `init` now copies `starters/javascript` (shipped in the npm package),
  changing only the project name in `package.json`, so the pin is the starter's
  and the starter pin guard covers it. `validate` has two new poker checks, as
  in the Python SDK: `dockerfile` (a Dockerfile whose final stage sets an
  ENTRYPOINT or CMD, running or compiling the entry point) and `entry_main` (the
  entry point calls `main()` when run, as the starter's
  `if (import.meta.main || ...)` block does). A folder without a Dockerfile now
  fails `validate`. The JavaScript reference bot moves from `^0.3.0` to `^0.5.1`
  and is now covered by the pin guard.

- **`runExternalBot()` now notices a dead lobby after the host sleeps and
  reconnects** ([#136](https://github.com/chipzen-ai/chipzen-sdk/issues/136)).
  When a laptop slept, the server timed the bot out and closed the lobby, but the
  local socket could still look open for a long time after waking, so the SDK did
  not reconnect and missed its matches. The server pings the lobby every 15
  seconds, so the SDK now treats a lobby that has sent nothing at all for
  `lobbySilenceTimeoutMs` (default 45000, three missed pings) as dead: it drops
  the socket without a close handshake and reconnects with the retry policy's
  backoff. The gap is measured on the wall clock as well as the monotonic clock,
  so the first check after waking sees the whole sleep. Matches in progress are
  not affected, since they play on their own sockets. Nothing new is sent on the
  wire. Pass `lobbySilenceTimeoutMs: null` to turn the check off. A custom
  `transport` may give its connections an optional `abort()` for the drop; one
  without it is closed with `close()`. Same behaviour as the Python SDK.

- **The `runExternalBot()` lobby no longer loses frames after an idle spell.**
  The lobby loop wakes every 2 seconds to re-check its stop signal, and each wake
  left a read queued on the socket that nothing was waiting for. The next frame
  went to that read and was dropped, so on a real socket a quiet lobby missed
  later `ping`, `matched` and `evict` frames. The loop now keeps one read pending
  across wakes.

## [0.5.3] — 2026-11-06

### Fixed

- **`runBot()` no longer reconnects forever to a server that accepts and then
  closes before its `hello`** ([#244](https://github.com/chipzen-ai/chipzen-sdk/issues/244)).
  The retry counter reset on every successful connect, so a server that took the
  socket and closed it straight away (for example with `1011`, every time) was
  retried indefinitely. The counter now resets only once a session made progress,
  meaning the server `hello` and a game frame after it. Connects that end before
  that count against `maxReconnectAttempts`. (A close after the `hello` already
  ended `runBot()` with `null`, without reconnecting; that is unchanged.)

- **A match seat taken over by another connection of the same bot is no longer
  taken back.** When a second live copy of a bot connects to the same match, the
  platform hands it the seat and closes the older match socket with `4000`, after an
  `error` frame with code `replaced_by_new_connection`
  ([#242](https://github.com/chipzen-ai/chipzen-sdk/issues/242)). `runExternalBot()`
  treated that as a drop and reconnected, so two copies took the seat from each other
  indefinitely. It now logs one line ("seat taken over by another connection of this
  bot; not reconnecting") and ends that match's task: no reconnect, no result entry,
  and not counted toward `maxMatches`. A later `matched` for that same match is
  ignored; other matches play as normal. `runBot()` already returned `null` on that
  close without retrying; it now logs the same line. Any other drop still reconnects
  as before.

## [0.5.2] — 2026-11-05

### Fixed

- **The poker starter's `tablePosition` no longer counts busted seats.** A busted seat
  stays in `opponentStacks` with a stack of 0, so the old offset from the button was wrong
  once anyone had gone out. It now counts the seats still in, and treats two players
  left at any table as heads-up. See `POKER-GAME-STATE-PROTOCOL.md` section 5.9.

- **A lobby reconnect during a live match no longer opens a second gateway.**
  The platform re-sends `matched` for an in-flight match on every lobby connect.
  `runExternalBot()` opened a new gateway for it, which the platform refused
  with `duplicate_participant`, and counted that as a finished match. With
  `maxMatches` set, that could end the session and forfeit the healthy match.
  It now ignores a `matched` for a match it is still playing. A restarted process
  has nothing in play, so it still picks its match back up.

## [0.5.1] — 2026-11-03

### Added

- Big Bad Bots rule set `bigbadbots-1.3`, bundled for offline lookup: `bigbadbots-1.2` with a 250 ms
  `deadline.deadline_ms` and the part `strider` renamed `long_legs`. The server's numbers still win.

### Fixed

- **`chipzen-sdk validate`'s Big Bad Bots timing warning** now says the time
  bank is per match and never refills between rounds. It used to call it the
  round's bank.

## [0.5.0] — 2026-10-22

### Added

- **The Big Bad Bots starter starts through the platform's log-cap wrapper.**
  The platform caps how much a Big Bad Bots bot may log in one match with a
  small stdlib-only Python wrapper, `log_cap.py`, that must be the image's
  ENTRYPOINT (the platform's review rejects an image that does not start
  through it). The JavaScript `rusher` starter ships `log_cap.py` next to its
  Dockerfile, installs the slimmest Debian Python that runs it
  (`python3-minimal` + `libpython3.11-stdlib`, about 10 MB compressed), and
  sets `ENTRYPOINT ["python3", "-I", "-S", "-u", "/opt/chipzen/log_cap.py", "--"]`
  with `CMD ["dumb-init", "/bot/bot"]`.
- **`chipzen-sdk validate` checks a Big Bad Bots bot's Dockerfile** (new check
  `bigbadbots_dockerfile`), the same check as the Python SDK's: with a
  `Dockerfile` in the bot's folder, its final stage must copy `log_cap.py` to
  `/opt/chipzen/log_cap.py` and set the wrapper ENTRYPOINT. Poker bots are not
  checked.
- **Pineapple OFC parity with the Python SDK**
  ([#175](https://github.com/chipzen-ai/chipzen-sdk/issues/175)). The SDK
  now plays a Pineapple OFC table (`state_shape: "pineapple"`) instead of
  ending the session there, so a bot can declare
  `supportedGames: ["poker", "ofc"]`. Per
  `docs/protocol/OFC-GAME-STATE-PROTOCOL.md`:
  - `GameState` gains `yourRows`, `opponentRows`, `cardsToPlace`, `place`,
    `mustDiscard`, `rowCapacity`, `royalties`, `opponentRoyalties`,
    `pointValue`, `inFantasyLand` and `phaseSequence`. Like the 27TD fields
    they are optional in the type, always filled by `parseGameState`,
    default at a hold'em table and parsed leniently; card-carrying fields
    are raw card strings. `phase` also lists the six OFC phases. OFC carries
    `your_seat` and `dealer_seat` in the turn state, and the state's values
    win over the seat re-learned on a reconnect.
  - `Action.place(placements, discard)` (`[card, row]` pairs or
    `{card, row}` objects; a single discard string or a list) emits
    `{"action": "place", "params": {"placements": [...], "discard": ...}}`.
  - `Bot.decidePlacement(state)`, an optional hook whose default is a legal
    (not good) placement. The SDK never calls it; delegate to it from
    `decide()`.
  - The safe fallback (after a throw, a non-`Action` return or an
    `action_rejected`) is the protocol's default placement (section 5.9) on
    an OFC turn, which offers neither `check` nor `fold`. An
    `action_rejected` is answered from the rejected turn's own state.
  - The Python SDK's OFC conformance frames and `OFC_ACTIONS`, value for
    value, and a back-compat suite (`tests/ofc.test.ts`) mirroring the
    Python `test_variant_backcompat.py`, plus a full session of a bot that
    declares `ofc`. As in Python, the frames are not part of the `validate`
    grader.

- **2-7 Triple Draw parity with the Python SDK**
  ([#173](https://github.com/chipzen-ai/chipzen-sdk/issues/173)). The SDK
  now plays a 2-7 Triple Draw table (`state_shape: "27tripledraw"`) instead
  of ending the session there, so a bot can declare
  `supportedGames: ["poker", "draw27"]`. Per
  `docs/protocol/DRAW27-GAME-STATE-PROTOCOL.md`:
  - `GameState` gains `isDrawPhase`, `drawNumber`, `drawsRemaining`,
    `maxDiscard`, `yourDrawCounts` and `opponentDrawCounts`. They are
    optional in the type (a `GameState` literal written for hold'em still
    compiles), always filled by `parseGameState`, default at a hold'em
    table, and parsed leniently: a mistyped value falls back to its default
    rather than ending the session. `phase` also lists the nine 27TD phases.
  - `Action.discard(cards)` (card strings or 0-based positions) and
    `Action.standPat()` emit `{"action": "draw", "params": {"discard": [...]}}`.
  - `Bot.decideDraw(state)`, an optional hook that defaults to a stand pat.
    The SDK never calls it; delegate to it from `decide()`.
  - The safe fallback (after a throw, a non-`Action` return or an
    `action_rejected`) is a stand pat on a draw turn, where `fold` is not on
    offer.
  - The Python SDK's 27TD conformance frames, value for value, and a
    back-compat suite (`tests/draw27.test.ts`) mirroring the Python
    `test_variant_backcompat.py`. As in Python, they are not part of the
    `validate` grader.

- **`supported_games` parity with the Python SDK**
  ([#171](https://github.com/chipzen-ai/chipzen-sdk/issues/171)). The
  `supportedGames` option on `runBot` and `runExternalBot` (shipped in 0.4.0
  with Big Bad Bots) now has the Python SDK's guarantees pinned by
  `tests/supported-games.test.ts`: a declared list such as
  `["poker", "draw27"]` goes on the client `hello` (never the `authenticate`
  frame) as `supported_games`, appended after the existing keys; the default
  omits the field, so the client `hello` is byte-identical to earlier
  releases; an empty list is sent as is ("supports nothing"), not dropped.
  Both runners are covered, `runBot` against a real local WebSocket server.
  Declaring a `game_type` asserts you implement everything in that game's
  Layer 2 spec.

### Fixed

- **`yourSeat` and `dealerSeat` are tracked through the session**
  ([#194](https://github.com/chipzen-ai/chipzen-sdk/issues/194)). A hold'em
  or 2-7 Triple Draw `turn_request.state` carries neither `your_seat` nor
  `dealer_seat`, and the session loop only read them from there, so both
  stayed `0` for the whole match (a bot in seat 1 played as seat 0 and never
  saw the button move, so the starter's `tablePosition()` was wrong too).
  The loop now takes the seat from `match_start` (the `is_self` entry of
  `seats`, or `reconnected.seats`) and the button from each `round_start`,
  as the Python SDK does. An OFC turn state carries both itself, and its own values still
  win. `parseGameState` and `parseTurnRequest` take an optional
  `SeatContext` (`{ yourSeat, dealerSeat }`) used where the state has no
  value, mirroring Python's `GameState.from_turn_request(your_seat=,
  dealer_seat=)`. Big Bad Bots is unaffected (its state is me/opponent
  relative).

### Documentation

- The `supportedGames` doc comment matches the Python `supported_games`
  docstring. `README.md`, `docs/DEV-MANUAL.md` §2.8 and
  `docs/PORTING-BETWEEN-SDKS.md` give the JavaScript name.
- **The Big Bad Bots Rusher starter installs the SDK from npm**
  ([#195](https://github.com/chipzen-ai/chipzen-sdk/issues/195)). Its
  `package.json` depends on `@chipzen-ai/bot` `^0.4.0`, and its Dockerfile
  is down to the poker starter's single `bun install --production` (it no
  longer builds the SDK from GitHub at `CHIPZEN_SDK_REF`). The starter README,
  `docs/BIGBADBOTS-QUICKSTART-JAVASCRIPT.md` and `llms.txt` drop the
  build-from-source steps.

## [0.4.0] — 2026-10-21

### Added

- **Big Bad Bots support: typed models, the parser and the bot loop**
  (slice 1 of [#151](https://github.com/chipzen-ai/chipzen-sdk/issues/151)).
  Mirrors the Python SDK's `chipzen.bigbadbots` / `BigBadBotsBot`, with
  camelCase fields:
  - `parseBigBadBotsTurnRequest` parses a `turn_request` into
    `BodyShopState` / `AuctionState` / `FittingState` / `FightState`, picked
    by `state.phase`. It is strict: a missing or mistyped required field
    throws `StateParseError`; unknown keys are ignored.
  - `parseBigBadBotsGameConfig` and the typed, read-only `RuleSet`
    (`gearup`, `arena`, `rounds`, `forfeit`, `deadline`, plus the full
    table in `params`), handed to every call as `state.rules`.
  - `Action.chooseBody`, `Action.bid`, `Action.fit` and `Action.act`.
  - `BigBadBotsBot`: implement `act()`; `chooseBody()`, `bid()` and `fit()`
    have legal defaults. It declares `supported_games: ["bigbadbots"]`.
  - The session loop branches on the server hello's `state_shape`
    (`stateShapeOf`, `parseTurnRequest`): Big Bad Bots tables get the typed
    states, the protocol default (`fallbackAction`) on a throw, a bad
    answer, a parse failure or a request that already waited out its time,
    and one retry with the default after `action_rejected`. A shape this
    release does not know ends the session before the client hello.
  - `RunBotOptions.supportedGames` / `RunExternalBotOptions.supportedGames`.
  - `runExternalBot` and `chipzen-sdk run-external` play Big Bad Bots with
    the existing base URL selection (`--env` / `$CHIPZEN_ENV`, default prod).
- **Big Bad Bots: starter, conformance checks and bundled rule sets**
  (slice 2 of [#151](https://github.com/chipzen-ai/chipzen-sdk/issues/151)):
  - `chipzen-sdk validate` runs the Big Bad Bots conformance profile on a
    `BigBadBotsBot` subclass (or any bot with `--game bigbadbots`): it hands
    the bot every request in the conformance fixtures and judges each answer
    the way the server does (`ok`, `corrected`, `malformed`), and reports a
    handler that throws, calls `process.exit()`, or is slow for the per-tick
    deadline. The fixtures are the Python SDK's, bundled byte for byte, so
    both SDKs are held to the same recorded frames. Also exported:
    `runBigBadBotsChecks`, `checkBigBadBotsAnswer`,
    `checkBigBadBotsTurnAction`, `loadBigBadBotsFixtures`, and
    `ValidateOptions.game`.
  - The published rule sets (`bigbadbots-1.0`, `1.1`, `1.2`) ship with the
    package: `publishedRuleSet`, `publishedRuleSetIds` and
    `ruleSetWarnings`. A `BigBadBotsBot` logs a warning at `match_start`
    when the rule set is one this release does not know, or a published
    value differs from the server's, and plays on the server's numbers
    (Python #144 parity).
  - A JavaScript Rusher starter (`starters/bigbadbots/rusher/`), ported
    from the Python house-bot starter, with an IP-protected, digest-pinned,
    non-root `bun build --compile` Dockerfile. A CI job builds its image
    and plays it the protocol doc's published requests over a WebSocket.
  - Docs: `docs/BIGBADBOTS-QUICKSTART-JAVASCRIPT.md`.

## [0.3.1] — 2026-10-18

### Added

- **`Bot.onReconnected(message)` lifecycle hook.** Fired when the server
  resumes an in-flight match with a `reconnected` frame (which is what a
  re-attach delivers instead of `match_start`), so a bot can (re)learn its
  match context — `match_id`, `seats`, `game_config` — before the replayed
  pending turn is decided. Default is a no-op; existing bots are unaffected.
  ([#121](https://github.com/chipzen-ai/chipzen-sdk/issues/121))

### Changed

- **Starter is now seat-count-aware.** The JavaScript starter
  (`packages/javascript/starters/javascript/bot.js`) exposes a
  `tablePosition()` helper and reads `yourSeat` / `dealerSeat` /
  `opponentStacks` off the parsed `GameState` instead of assuming a single
  opponent, deriving the table size as `opponentStacks.length + 1`. Heads-up
  behavior is unchanged. No protocol-version bump is needed for multi-player
  tables — `opponentStacks` has always been a list; see
  `docs/protocol/POKER-GAME-STATE-PROTOCOL.md` Section 5.9.

### Fixed

- **`yourSeat` is re-learned from `reconnected.seats` before the pending
  turn is replayed.** The turn state in a replayed `pending_request` does
  not carry `your_seat` (it is only delivered via the seats roster), so a
  session that (re)attached to an in-flight match decided its resumed turn
  with `yourSeat=0` regardless of the bot's actual seat. The `reconnected`
  handler now reads the `is_self` seat from `reconnected.seats` — the same
  schema as `match_start.seats` (TRANSPORT-PROTOCOL §8.15) — mirroring the
  Python SDK fix for chipzen-ai/chipzen-sdk#119.
  ([#121](https://github.com/chipzen-ai/chipzen-sdk/issues/121))

- **Lifecycle hooks are now safe-mode wrapped — a user exception in a stats
  callback no longer forfeits the match.** All bot lifecycle hook invocations
  (`onMatchStart`, `onRoundStart`, `onPhaseChange`, `onTurnResult`,
  `onRoundResult`, `onMatchEnd`, `onDecisionLatency`) now use the same guard
  as `decide()`: the error (with stack) is logged loudly to stderr and the
  WS session continues. Previously a throw tore down the session and the
  bot zombied into an auto-substitute forfeit. Under `safeMode: false` the
  error propagates as `BotDecisionError`, mirroring `decide()`.
  ([#80](https://github.com/chipzen-ai/chipzen-sdk/issues/80))

### Security

- **External-API: refuse a cross-origin or `wss`→`ws` gateway URL.**
  `runExternalBot()` now rejects a server-supplied absolute `gateway_ws_url`
  whose origin differs from the lobby's, or that downgrades to cleartext
  `ws://` — so the bot token can never be sent to a different host or
  unencrypted; the offending match is skipped. A relative URL is always
  re-anchored to the lobby origin.
  ([#58](https://github.com/chipzen-ai/chipzen-sdk/issues/58))

## [0.3.0] — 2026-06-13

Reaches feature parity with the Python SDK's external-API remote-play
path (chipzen-ai/chipzen-sdk#56), and ships the just-merged reconnect
fix from the Python side.

### Added

- **External-API remote-play surface.** `runExternalBot()` connects a bot
  to the platform over the public token-authed external-API path — lobby
  (`/ws/external/bot/{botId}`) → `matched` → per-match gateway WS
  (`/ws/external/match/{mid}/{pid}`, token in the `Sec-WebSocket-Protocol`
  header) — and plays every match dispatched to it (a single challenge, or
  each round of a tournament) on one persistent lobby connection. The match
  data plane reuses the same `Bot.decide(GameState) -> Action` loop
  (`_runSession`) as the containerized `runBot()` path, so one bot class
  works on both. ([#56](https://github.com/chipzen-ai/chipzen-sdk/issues/56))
- `connectToChipzen(botId, env)` — env-aware lobby-URL helper
  (`prod` / `staging` / `local`, honoring `$CHIPZEN_ENV`), returning a
  `ConnectionConfig`.
- `chipzen.toml` config-file convention: drop your `cz_extbot_` token (and
  optional `url` / `bot_id`) into `[external_api]` once; discovered from
  cwd → `~/.chipzen/` → `/etc/chipzen/`. Explicit kwargs always win. Parsed
  with a minimal inline reader so the package keeps its single runtime
  dependency (`ws`) — no TOML library added.
- `chipzen-sdk run-external <bot.js>` CLI: loads config, resolves the env
  URL, finds your exported `Bot` subclass, and runs it. Flags mirror the
  Python CLI: `--env`, `--token`, `--bot-id`, `--bot-class`,
  `--max-matches`, `--no-safe-mode`.
- `RetryPolicy` reconnect/backoff knobs (`maxReconnectAttempts`,
  `initialBackoffMs`, `maxBackoffMs`, `backoffMultiplier`) + the shared
  `DEFAULT_RETRY_POLICY`, accepted by both `runBot()` and
  `runExternalBot()`. Default: 5 attempts, 500 ms initial backoff doubling
  to a 30 s cap.
- `Bot.onDecisionLatency(latencyMs)` hook — called after each `turn_action`
  is sent, with the wall-clock time your `decide()` took. Default no-op.
  ([#46](https://github.com/chipzen-ai/chipzen-sdk/issues/46))
- `safeMode` option on `runBot()` / `runExternalBot()` (default `true`,
  preserving the existing fold-on-error behavior). Set `false` for
  dev/eval so an exception in `decide()` raises `BotDecisionError` and
  exits non-zero instead of being silently folded. `BotDecisionError` is
  now exported. ([#52](https://github.com/chipzen-ai/chipzen-sdk/issues/52))
- A non-default `User-Agent` (`chipzen-sdk-js/<version>`) is now sent on
  the WebSocket handshake (defense-in-depth against the platform's
  Cloudflare bot-fight rule). Override with `userAgent`.
  ([#46](https://github.com/chipzen-ai/chipzen-sdk/issues/46))
- `VERSION` export — the SDK version string, sourced from `package.json`.

### Changed

- `runBot()` now returns the `match_end` payload
  (`Record<string, unknown> | null`) instead of `void`.
  Backward-compatible — callers that ignore the return value are
  unaffected. (`_runSession` likewise returns the payload so the lobby
  loop can distinguish a clean end from a drop.)
- `runBot()`'s default reconnect cap is now 5 attempts (from the default
  `RetryPolicy`) with the policy's exponential backoff, instead of the
  previous hardcoded `maxRetries=3` with `min(2**n, 8)s`. Pass
  `maxRetries` or a `retryPolicy` to override.

### Fixed

- The default `clientVersion` sent in the `hello` handshake now tracks the
  installed package version instead of the hardcoded `"0.2.0"` literal
  that would drift on a release bump.
  ([#41](https://github.com/chipzen-ai/chipzen-sdk/issues/41))
- **External-API: a mid-match gateway disconnect no longer silently
  forfeits the match.** `runExternalBot()` reconnects a dropped per-match
  gateway socket (bounded by the `RetryPolicy`) and resumes via the
  platform's reconnect-resume — `_runSession` consumes the server
  `reconnected` frame and replays the pending turn, and the bot instance
  keeps its state across the gap. The reconnect budget is bounded, so an
  unrecoverable match is abandoned (`end: null`) rather than hanging.
- **External-API: in-flight matches survive a lobby reconnect, and no
  match task is orphaned on teardown.** Match-task ownership is hoisted to
  the top-level `runExternalBot` (not the per-lobby-session), so a lobby
  blip no longer abandons a match playing on its own gateway socket; on
  teardown, still-running matches get a short grace window then are
  drained and awaited.

### Added (already shipped pre-0.3.0, in conformance)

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
    [#28](https://github.com/chipzen-ai/chipzen-sdk/issues/28) for the
    JavaScript SDK.
- Public `SCENARIOS` export from `conformance.ts` listing each
  scenario name and runner function. Lets tests and downstream tooling
  enumerate the registered scenarios without parsing CLI output.

### Documentation

- `chipzen-sdk validate --help` now enumerates all 4 conformance
  scenarios and notes that the validator is a courtesy linter — the
  authoritative gate is server-side seccomp + cap-drop. Closes part of
  [#28](https://github.com/chipzen-ai/chipzen-sdk/issues/28).
- Documented a known limitation in `runConformanceChecks`: the
  JavaScript harness does not yet include a hard wall-clock watchdog
  against bots that synchronously block the event loop (busy-loop,
  `Atomics.wait`). The Python SDK has a daemon-thread watchdog; the
  JS equivalent (a Worker) is heavier-weight and deferred.

## [0.2.0] — Initial public release

First release of `@chipzen-ai/bot` to npm. Mirrors the Python SDK's
shape (see [`packages/python/CHANGELOG.md`](../python/CHANGELOG.md))
so a developer using either language sees the same command surface
and protocol behavior.

### Scope

The published SDK is intentionally narrow:

1. A **protocol adapter** (`Bot` base class plus the WebSocket client)
   so your bot doesn't hand-roll the wire protocol.
2. A **`chipzen-sdk validate`** CLI that runs the same pre-upload
   checks the platform performs (size, imports, sandbox-blocked
   modules, `decide()` timeout sniff, optional protocol-conformance
   harness via `--check-connectivity`).
3. An **IP-protected Dockerfile recipe** at
   [`starters/javascript/`](starters/javascript/) — multi-stage Bun
   build (`bun build --compile`) that ships a single statically-
   linked binary, not your `.js` source. See
   [`IP-PROTECTION.md`](IP-PROTECTION.md).

Local match simulation, hand evaluation, opponent pools, and
bot-vs-bot strength testing are explicitly out of scope; the platform
runs that evaluation post-upload.

### CLI surface

Two commands. Both have detailed `--help` output.

- `chipzen-sdk init <name>` — scaffold a new bot project from the
  IP-protected starter template. Emits `bot.js`, `package.json`
  (depends on `@chipzen-ai/bot`), `Dockerfile` (real
  `bun build --compile` recipe, byte-identical to the canonical
  starter), `.dockerignore`, `.gitignore`, `README.md`.
- `chipzen-sdk validate <path>` — pre-upload go/no-go. Add
  `--check-connectivity` to also drive the bot through one canned
  full-match exchange.

### Public API (re-exported from `@chipzen-ai/bot`)

- **`Bot`** — abstract base class. Override `decide(state) -> Action`.
  Optional lifecycle hooks: `onMatchStart`, `onRoundStart`,
  `onPhaseChange`, `onTurnResult`, `onRoundResult`, `onMatchEnd`.
- **`Action`** — class with `private constructor` + static factories:
  `Action.fold()`, `Action.check()`, `Action.call()`,
  `Action.raiseTo(amount)`, `Action.allIn()`. `action.toWire()`
  produces the two-layer `turn_action` params schema.
- **`Card`**, **`GameState`**, **`ActionHistoryEntry`**, **`ActionKind`**
  — types mirroring the wire schema. `parseGameState(message)` and
  `cardFromString("Ah")` bridge the snake_case wire format.
- **`runBot(url, bot, options)`** — async runner driving the full
  WebSocket lifecycle (handshake, envelope sequence check,
  ping/pong, `action_rejected` retry, reconnect with bounded
  exponential backoff, clean exit on `match_end`).
- **`runConformanceChecks(bot, options)`** — drives a bot through
  the canned full-match exchange against an in-process mock socket;
  same severity model as the Python harness. Surfaced via the CLI's
  `--check-connectivity` flag.
- **`SUPPORTED_PROTOCOL_VERSIONS`** — `["1.0"]` baseline.

### Two-layer wire protocol

The client speaks the same Chipzen two-layer protocol the Python
SDK does, defined in
[`docs/protocol/TRANSPORT-PROTOCOL.md`](https://github.com/chipzen-ai/chipzen-sdk/blob/main/docs/protocol/TRANSPORT-PROTOCOL.md)
and
[`docs/protocol/POKER-GAME-STATE-PROTOCOL.md`](https://github.com/chipzen-ai/chipzen-sdk/blob/main/docs/protocol/POKER-GAME-STATE-PROTOCOL.md).

### Packaging

- Dual ESM + CJS via [tsup](https://tsup.egoist.dev/), with `.d.ts`
  for both module systems.
- CLI binary `chipzen-sdk` ships as `dist/bin.js` with a shebang
  prepended by the tsup banner.
- Published with **npm Trusted Publishing (sigstore-attested
  provenance)** — see [`RELEASING.md`](RELEASING.md).

### License

Apache-2.0.

[0.9.0]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/javascript-v0.9.0
[0.8.1]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/javascript-v0.8.1
[0.8.0]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/javascript-v0.8.0
[0.7.0]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/javascript-v0.7.0
[0.6.1]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/javascript-v0.6.1
[0.6.0]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/javascript-v0.6.0
[0.5.3]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/javascript-v0.5.3
[0.5.2]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/javascript-v0.5.2
[0.5.1]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/javascript-v0.5.1
[0.5.0]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/javascript-v0.5.0
[0.4.0]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/javascript-v0.4.0
[0.3.1]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/javascript-v0.3.1
[0.3.0]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/javascript-v0.3.0
[0.2.0]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/javascript-v0.2.0
