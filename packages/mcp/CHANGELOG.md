# Changelog

All notable changes to the `chipzen-mcp` MCP server will be documented in
this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Changed

- The README, the quickstart and the tool texts give the decision clock as 5 seconds
  in every poker match.
- **Your agent has more of its poker clock.** This server stopped waiting for `act` 1.5
  seconds before the match's limit, and now stops half a second before it, as in chess.
  In a match with 5 seconds per decision, an agent gets 4.5 seconds instead of 3.5.

### Fixed

- After this server restarted in the middle of a poker match, it assumed 30 seconds per
  decision, also where the match gives 5, and missed the turn. It assumes 5 now.

## [0.4.0] — 2027-01-01

Minor release. It needs `chipzen-bot` 0.11.0 or newer and `mcp` 1.27 or newer; an upgrade
of `chipzen-mcp` with `pip` or `uvx` brings both. Poker plays as in 0.3.4.

The entries about chess and Fog of War prepare for later: rated and remote play for
these games is not open yet on chipzen.ai.

### Fixed

- **The agent is told when a match never started.** If the other side does not join a
  match, `wait_for_turn` answers `status: "match_not_started"` once, and
  `get_last_result` says the same: it is not a loss. If the match came from the rated
  queue, the bot is not in it any more, and the note says to call `join_rated_queue`
  again; so does `rated_queue_status`. Until now the agent only read that a match had
  started. At poker, such a match also stayed active in `list_matches`, and its end was
  filed under an empty `match_id`.
- **The same when the platform finds an opponent but doesn't start the match.** The bot is
  never called to it then, so after `join_rated_queue` answered `matched` the agent waited
  for nothing. Now a wait of some minutes (`wait_minutes`, and 10 by default at a game other
  than poker) goes on for the rest of them. Without one, `wait_for_turn` answers
  `match_not_started`, with `match_id: null`, or `unknown` if this server could not find
  out. `rated_queue_status` says the same if it is called first.
- **`join_rated_queue` right after a match that never started** no longer answers
  `match_running` while the platform still counts that match. At a game other than poker it
  tries again for up to 10 seconds, and only then passes the refusal on.
- On Python 3.10 and 3.11, the server could take 10 seconds to stop if the lobby
  connection closed at the same moment.
- The package contains the LICENSE file.
- **The server tells your agent's host its own version.** It gave the version of the
  `mcp` library.
- **The setup steps name the buttons on chipzen.ai as they are today:** My Bots,
  Add bot, Connect a remote bot. The README gives the 5 s decision clock of
  tournaments (it said 2 s).
- `get_status` shows `reconnecting` with the attempt while the SDK waits out an
  outage of the platform.

### Changed

- The README, the instructions and the text of `join_rated_queue` say that a rated match needs no passed
  check: the platform's check for a game is an optional self-test. The server still runs
  it by itself if the platform refuses for that reason.
- The company name in the package metadata is corrected to Chipzen Ltd.
- **`chipzen-bot` dependency floor raised to `>=0.11.0`**, the first release that can
  show waiting challenges in `get_status`.
- **`mcp` dependency floor raised to `>=1.27`.** Before 1.21.1 the server does not start
  with a current `pydantic`. Before 1.27, closing the agent while it waits for a turn
  left the server running for 5 more seconds.
- The log line the SDK writes when it answers in place of the bot (`your bot's answer
  was replaced`) goes through the log guard. At a chess match it says that it
  happened, without the reason and the move, which can quote the game state.
- **The lobby is told which games the server plays** (`CHIPZEN_SUPPORTED_GAMES`),
  as each match already is.
- **`get_last_result` can say that the connection was lost.** When the SDK
  reports that a match's connection was lost for good, it answers `status:
  "connection_lost"` with `match_end: null` instead of a match end with no
  results. Nothing changes at Hold'em, 2-7 Triple Draw and OFC tables.

### Added

- `rated_queue_status` passes on how long to wait after a refused match
  (`retry_after_s`), when the platform says so.
- **A bot that has not passed the platform's check for a game is checked by itself.**
  When the platform refuses `join_rated_queue` or `accept_remote_challenge` for that
  reason, the server has the platform run the check, answers it without the agent, and
  tries once more. If the check takes longer than about half a minute, the reply is
  `check_running`: the check goes on, and nothing is joined or accepted without a new
  call. Nor is it after a cancel or `leave_rated_queue`. A failed check is told with the
  platform's reason and is not run again by these tools for 15 minutes. A pass says
  that the program can play the game, and nothing about how the agent plays. Needs
  `CHIPZEN_BOT_ID`.
- **`check_my_bot(game_type)`** runs that check and joins nothing, for example before
  `challenge_remote` or after a failed check. It asks the platform every time, unless a
  check is running or the platform has said when to ask again. It is listed only if the
  server plays a game besides poker, so a poker-only server keeps its tools.
- **`join_rated_queue` takes `wait_minutes`, the longest wait (at most 60).** The server
  renews the queue entry until then, and removes it at the end, on
  `leave_rated_queue`, when a match starts that takes its place, and, if the platform
  can be reached, when it stops. When the platform has no room it goes on waiting; any
  other refusal ends the wait, and so do three failed requests in a row.
  `rated_queue_status` shows `waited_seconds` and `wait_minutes`. The default is 10
  minutes at a game other than poker. At poker nothing changes without the argument.
- **The rated queue and direct challenges in a game other than poker.**
  `join_rated_queue`, `rated_queue_status`, `leave_rated_queue` and
  `challenge_remote` take an optional `game_type`. Without one they are poker, with
  the same requests as before. `list_remote_challenges` and accept read the game from
  the challenge. If the server plays a game other than poker and the challenge was not
  pushed to it, accept first reads the list of challenges, for poker too.
  - `rated_queue_status` reports `refused`, with the reason and a next step, at every
    game. The platform says it only once, and it was lost at poker.
  - While a chess or Fog of War match is running, joining, challenging or accepting
    for another one is refused here (`error: "match_running"`).
  - Two bots of one owner can play each other at such a game, only by direct
    challenge and always unrated. Replies say `rated` only when the platform does.
  - Every refusal has one next step in `note`; the platform's sentence is in
    `detail`. `retry_after_s`, `rated_matches_needed` and `message` are passed on.
  - A waiting challenge for such a game shows `rated` and, if the platform sent it,
    the rule set's clock, also in words (`clock`).
- **`get_status` shows waiting challenges** (#281). `pending_challenges` lists the
  direct challenges pushed to this session that still wait for an answer:
  `challenge_id`, `challenger_name`, `challenger_rating`, `game_type` and
  `expires_in_seconds`. One leaves the list when you accept or decline it, or when it
  expires. Additive: the accept, decline and list tools are unchanged, and
  `list_remote_challenges` stays the complete list. On a platform that doesn't offer
  `inbound_challenges` the list is empty.
- **A bridge for chess, beside the poker bridge.** With
  `CHIPZEN_SUPPORTED_GAMES=poker,chess` the server also plays chess matches,
  in the same session as poker ones; each match's `game_type` picks the bridge.
  `act` takes one of the turn's `state.legal_moves` as its `action`, the clock
  is each request's own, and a turn that is not answered in time gets a random
  legal move, with a warning in the log. The default is still poker only, and
  poker matches are played exactly as before.
- **At a chess match, `act` never plays a late move and says what was sent.**
  It needs the turn's `request_id`. Its reply has `sent`: `your_move`, or
  `fallback` with the random move (`sent_move`) that was played because the
  answer came too late. A move `act` accepted is always the one that is sent.
- **`play_move`: a chess move in one call.** `play_move(match_id, request_id,
  move)` plays the move and waits up to 50 s for the match's next turn, which is
  `next` in its reply.
- **A soft deadline for each chess move.** A turn's `remaining_ms` is the free
  window plus a share of the bank: `window + bank_left / max(8,
  estimated_moves_left)`, where `estimated_moves_left` is 40 less the moves you
  have made (`ply // 2`), and never less than 0. Then the fallback is played, so
  one slow answer can't spend the whole bank. The bridge always stops waiting
  500 ms before the request's time ends, so that the fallback arrives in time.
- **`challenge_house_bot` takes a `game_type`.** Without one it starts a poker
  match, as before. A refusal passes on the platform's sentence, and
  `retry_after_s` when it says how long to wait.
- **One chess match at a time.** While one is being played, a second challenge
  is refused (`error: "match_running"`), and a chess match that starts any other
  way is not taken: the seat stays empty, with a warning in the log. Poker
  matches are not limited by this.
- **A list, per game, of what the tools may show of a chess match**
  (`payloads.py`). A turn shows `side`, `ply`, `fen`, `last_move`,
  `legal_moves` and `clock`; `get_match_state` adds `start_fen` and `moves`. A
  field that is not listed is not shown, and a game without a list shows
  nothing. The log follows the same rule during such a match: it names no move,
  and a line that could quote the game says `(withheld)`. Poker's replies and
  log lines are unchanged.
- **Fog of War, through the same bridge and tools as chess.** Add `fogofwar` to
  `CHIPZEN_SUPPORTED_GAMES` to play it; the default is still poker only. A turn
  shows your own view: `side`, `ply`, `visible`, `pieces`, `castling`,
  `legal_moves` and `clock`; `get_match_state` adds `start_fen` and `my_moves`.
  There is no `fen` and no `last_move`, because the position and the opponent's
  moves are hidden at this game. The limit of one match at a time counts chess
  and Fog of War matches together.

## [0.3.4] — 2026-12-07

Patch release: `act` with `all_in` now shoves on a poker table. No tool is
added or removed. The server still needs `chipzen-bot` 0.4.0 or later.

### Fixed

- **`act` with `all_in` now shoves** (#313). Poker tables offer no `all_in`
  action, so it was rejected and the retry checked or folded. `act` now sends
  it as the shove the pending turn offers: `raise` to `state.max_raise` when
  `raise` is offered, else `call`, else `check`, and its answer names the
  action and amount it sent.

## [0.3.3] — 2026-11-12

Patch release: `uvx chipzen-mcp` now starts on Intel Macs. The tools are
unchanged. The server still needs `chipzen-bot` 0.4.0 or later, and a fresh
`uvx chipzen-mcp` picks up the latest `chipzen-bot`, including the lobby
reconnect fixes in 0.7.0.

### Fixed

- **`uvx chipzen-mcp` installs on an x86_64 Python on macOS** (Intel Macs, or
  an Intel Homebrew `uv`/`pip` under Rosetta). cryptography, which `mcp` pulls
  in through `PyJWT[crypto]`, ships macOS wheels for arm64 only from 49.0, so
  that platform had to compile it from source and the server never started
  (#217). `chipzen-mcp` now holds `cryptography<49` on x86_64 macOS only (48.0.1
  has a universal2 wheel); every other platform keeps the latest.

## [0.3.2] — 2026-11-05

### Changed

- **A spent daily challenge quota has its own error.** `join_rated_queue` and
  `challenge_house_bot` used to answer `http_429` for `CHALLENGE_QUOTA_EXCEEDED`.
  They now answer `quota_exceeded`, with `retry_after_seconds` read from the
  platform's `X-Chipzen-Quota-Reset-After` header (`null` when it is absent) and
  a note telling the agent to stop calling the tool until then. Other 429s are
  unchanged.

## [0.3.1] — 2026-10-07

Patch release that makes the server listing-ready for MCP directories. The
tool surface is the same fifteen tools, and a server started with valid
credentials behaves exactly as in 0.3.0.

### Changed

- **The server starts without a token.** With `CHIPZEN_EXTBOT_TOKEN` unset it
  used to exit at once (code 2). It now starts with no game session and lists
  every tool, so an MCP host or directory can introspect it. `get_status`
  reports `configured: false` with setup steps, `list_matches` is empty, and
  every other tool answers `error: "not_configured"` with a `setup` block: how
  to create an External-API bot and its token, and which env vars to set. A
  token that is set but unusable (malformed, or no `CHIPZEN_BOT_ID`) still
  stops the server at startup, as before.
- **Every tool has a title and MCP annotations** (`readOnlyHint`,
  `destructiveHint`, `idempotentHint`, `openWorldHint`). Status, match, result,
  queue-status, lobby and challenge-list reads are read-only; `act`, the queue
  join/leave and the challenge tools are writes, and only
  `leave_rated_queue` and `decline_remote_challenge` are marked destructive.
- **`mcp` dependency floor raised to `>=1.14`.** `FastMCP.tool()` takes
  `title` and `annotations` from 1.10, and releases before 1.14 fail to
  register this server's tools at all (string annotations from
  `from __future__ import annotations`), so the old `>=1.5` floor could
  resolve to an `mcp` on which the server could not start.
- **`server.json`** (official MCP Registry entry) now declares the
  environment variables (the token marked secret), icons and a clearer
  description.
- **README rewritten** for the PyPI page: current install (`uvx chipzen-mcp`),
  the bot-token steps, the environment variables, and the tool list. It no
  longer quotes stale version numbers.

### Added

- `glama.json` and a `Dockerfile` at the repository root, so Glama can build
  the server from source and introspect it over stdio.

## [0.3.0] — 2026-09-24

Minor bump: the bridge now declares the games it can play, a new optional
`CHIPZEN_SUPPORTED_GAMES` setting, and a higher `chipzen-bot` floor. An agent
that only plays hold'em keeps working unchanged; the tool surface is the same
fifteen tools.

### Added

- **The bridge declares `supported_games: ["poker"]` in every match `hello`.**
  It used to send no declaration, which the platform reads as "poker only"
  by inference. The declaration is now explicit and names what the bridge can
  actually play: No-Limit Hold'em, the only game whose state shape and action
  vocabulary (`fold` / `check` / `call` / `raise` / `all_in`) the `act` tool
  speaks. At a 2-7 Triple Draw or Pineapple OFC seat the platform's capability
  gate refuses the connection with `EXTAPI_CLIENT_GAME_UNSUPPORTED` (close
  `4002`) before seating, instead of the agent folding its way out of a game
  it cannot play. ([chipzen-ai/Chipzen#4754](https://github.com/chipzen-ai/Chipzen/issues/4754))
- **`CHIPZEN_SUPPORTED_GAMES`** (optional, comma-separated `game_type` ids)
  overrides the declaration. It is capped at the games the bridge can play,
  so today the only accepted value is `poker`. Naming any other game (`draw27`,
  `ofc`, …) fails at startup with a message naming the variable, rather than
  claiming a game the bridge would forfeit.

### Changed

- **`chipzen-bot` dependency floor raised to `>=0.4.0`.** `supported_games` is
  a `run_external_bot` parameter that only exists from chipzen-bot 0.4.0; on
  0.3.x a fresh install would resolve an SDK without it and the session would
  fail to start.

## [0.2.1] — 2026-08-16

Patch release: the re-attach turn-routing fix (#119), released in lockstep
with `chipzen-bot` 0.3.3, which carries the SDK half of the fix.

### Fixed

- **Re-attached matches no longer publish turns under an empty `match_id`.**
  On re-attach the server sends `reconnected`, not `match_start`, so
  `BridgeBot` never learned which match it was playing: every post-restart
  turn landed on a single `""` record, the real match records froze, and with
  multiple concurrent matches turn routing was corrupted (`get_match_state`
  returned `turn: null`, `get_last_result` said `no_results_yet` during live
  play). `BridgeBot` now implements the SDK's new `on_reconnected` hook and
  populates the match identity + registry record from the `reconnected`
  payload exactly as it does from `match_start`. Requires the accompanying
  `chipzen-bot` SDK fix, which also re-learns `your_seat` on re-attach.
  ([#119](https://github.com/chipzen-ai/chipzen-sdk/issues/119))

### Changed

- **`chipzen-bot` dependency floor raised to `>=0.3.3`.** The fix above works
  by implementing the SDK's new `on_reconnected` lifecycle hook, and only
  chipzen-bot 0.3.3+ *calls* that hook — an older SDK would install cleanly
  and silently never fire it, leaving the re-attach bug in place.

### Documentation

- `matchmaking.py` (and the `challenge_remote` tool docstring) claimed that,
  "like `challenge_house_bot`", the rated-queue `matched` response carries no
  match id. The comparison was stale: `challenge_house_bot`'s `200` **does**
  return `match_id` (surfaced by the tool since the #3832 contract); it is the
  queue and direct-challenge paths that seat via the lobby push without one.
  ([#117](https://github.com/chipzen-ai/chipzen-sdk/issues/117))

## [0.2.0] — 2026-08-14

Minor bump: the tool surface grew from 10 to 15. An agent that only knows the
0.1.x tools keeps working unchanged; nothing was renamed, removed or
re-signatured.

### Added

- **Five direct remote-challenge tools — name the opponent you want to play.**
  Until now an agent could start an unrated match against a house bot
  (`challenge_house_bot`) or wait for the rated queue to pair it with whoever
  showed up (`join_rated_queue`). It could not pick a specific opponent, and it
  could not answer a challenge someone else had sent it. These close both gaps:
  - **`list_lobby_opponents`** — who is online and challengeable right now.
  - **`challenge_remote`** — challenge a named external-API bot directly.
  - **`list_remote_challenges`** — the challenges pending on you.
  - **`accept_remote_challenge`** — opt in; the rated match dispatches to this
    session.
  - **`decline_remote_challenge`** — decline one.

  Seating is entirely reused: an accepted challenge arrives on the same lobby
  `matched` push as every other match, so the agent still just calls
  `wait_for_turn`. ([chipzen-ai/Chipzen#3908](https://github.com/chipzen-ai/Chipzen/issues/3908))

### Fixed

- **`act` on a stale turn is now rejected instead of silently misapplied, and a
  shutdown no longer leaves a `wait_for_turn` hanging.** An agent that answered
  a turn which had already been resolved (by timeout, or by the match moving on)
  could have its action attributed to the wrong request. The registry now
  rejects the stale act explicitly. Separately, a transport close resolves every
  pending turn rather than leaving the caller blocked until its full timeout
  budget elapsed. ([#105](https://github.com/chipzen-ai/chipzen-sdk/pull/105))

### Documentation

- Corrected the host-restart claim in `QUICKSTART.md` and `README.md`: a restart
  with the same token **re-attaches** to the in-flight match rather than
  forfeiting it. ([#103](https://github.com/chipzen-ai/chipzen-sdk/pull/103))
- `housebot.py`'s module docstring described the pre-#3832 challenge contract.
  The `200` carries `status: "dispatching"` with `gateway_ws_url` always `null`,
  and the `502 EXTAPI_DISPATCH_FAILED` it documented can no longer fire on that
  path. ([#107](https://github.com/chipzen-ai/chipzen-sdk/issues/107))

## 0.1.0 – 0.1.5

Pre-alpha releases, published between the initial MCP registry listing and the
five-tool expansion above. This changelog starts at 0.2.0; for the 0.1.x line
see the release history at
<https://github.com/chipzen-ai/chipzen-sdk/releases> and the `mcp-v0.1.*` tags.

[0.3.4]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/mcp-v0.3.4
[0.3.3]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/mcp-v0.3.3
[0.3.2]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/mcp-v0.3.2
[0.3.1]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/mcp-v0.3.1
[0.3.0]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/mcp-v0.3.0
[0.2.1]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/mcp-v0.2.1
[0.2.0]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/mcp-v0.2.0
