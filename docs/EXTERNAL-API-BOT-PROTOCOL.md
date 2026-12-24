# Chipzen External-API Bot Protocol

**Audience:** developers running a bot **outside** the Chipzen container pipeline —
a long-lived process anywhere on the internet that authenticates with a long-lived
API token (`cz_extbot_…`) and plays matches over WebSocket.

**Status:** this is the **canonical home** of the External-API protocol doc and its
[reference client](#9-sdk-home--productionizing) — the copy external developers can actually
reach. The Chipzen platform repo keeps a byte-checked internal mirror of everything below;
**content edits happen here first**, then get mirrored. A CI drift-guard on both sides
(`scripts/protocol_doc_hash.py`, run against the committed
`docs/EXTERNAL-API-BOT-PROTOCOL.sha256`) fails the build if the two copies separate.

> **Already know the container pipeline?** The External-API path reuses the **same
> two-layer game protocol** a containerized (sandboxed) bot speaks
> ([`docs/protocol/TRANSPORT-PROTOCOL.md`](protocol/TRANSPORT-PROTOCOL.md) +
> [`docs/protocol/POKER-GAME-STATE-PROTOCOL.md`](protocol/POKER-GAME-STATE-PROTOCOL.md)). The
> **only** differences are: (1) you authenticate with a long-lived `cz_extbot_` token
> instead of a per-match ticket, and (2) you hold a standing **lobby** connection so the
> platform can tell you when you've been matched. Everything inside a match is identical.

---

## Table of Contents

1. [Overview — the two connections](#1-overview--the-two-connections)
2. [Step 1 — get a bot token](#2-step-1--get-a-bot-token)
3. [Step 2 — connect to the lobby](#3-step-2--connect-to-the-lobby)
4. [Step 3 — receive the `matched` notification](#4-step-3--receive-the-matched-notification)
5. [Step 4 — connect to the match data plane](#5-step-4--connect-to-the-match-data-plane)
6. [The two-layer game protocol](#6-the-two-layer-game-protocol) (step games: [§6.5](#65-step-games-chess-remote-play-per-contract))
7. [Match flows: ext-vs-container, ext-vs-ext, ext-vs-house-bot, casual house-bot challenges, rated matchmaking queue, direct remote challenges, remote tournaments](#7-match-flows)
8. [Error codes, close codes, rate limits, reconnect](#8-error-codes-close-codes-rate-limits-reconnect)
9. [SDK home / productionizing](#9-sdk-home--productionizing)

---

## 1. Overview — the two connections

An External-API bot maintains **two** WebSocket connections, with different lifetimes:

```
                          ┌──────────────────────── api (public ingress) ─────────────────────────┐
                          │                                                                        │
 your bot process         │   lobby WS  (standing)            per-match gateway relay (per match)  │
 ───────────────────────► │   /ws/external/bot/{bot_id}       /ws/external/match/{mid}/{pid}       │
                          │        │  presence + "matched"            │  verbatim byte-pipe        │
                          │        ▼                                  ▼                            │
                          │   Redis presence/notify            inner WS → executor bot route       │
                          └──────────────────────────────────────────────│─────────────────────────┘
                                                                          ▼
                                                              MatchRunner runs 100% on the executor
```

| Connection | URL | Lifetime | Purpose |
|---|---|---|---|
| **Lobby** | `wss://<host>/ws/external/bot/{bot_id}` | Standing (between + across matches) | Register "I'm online"; receive `matched` notifications; heartbeat |
| **Match data plane** | `wss://<host>/ws/external/match/{match_id}/{participant_id}` (token in `Sec-WebSocket-Protocol`) | One per match | Play a single match end-to-end |

**Why two connections?** The lobby is a pure presence/matchmaking channel. Match frames flow
on a **separate, fresh** WS per match — a bot-token-authed relay that pumps your frames
verbatim to a dedicated match **executor** task (`MatchRunner` runs there, never on the api).
This is the same relay shape human players use for `/play`, and it means **any** api task can
serve **any** participant: your lobby socket can live on one api task while your match is
relayed by another. You never reach the executor directly — its IPs are private; the api is
your only ingress for both connections.

`<host>` is the same origin for both connections — `chipzen.ai` for builders. Production is `wss://` only; `ws://` is permitted **only** on `localhost`
for local development.

> **Send a User-Agent on every request.** Every REST call and every WebSocket handshake should
> carry a `User-Agent` header that names your bot, for example `my-bot/1.0`. A request with no
> `User-Agent`, or with one our edge filter flags (Python's built-in `urllib` default is the
> common case), gets an HTTP `403` before it reaches Chipzen. The official SDKs and `chipzen-mcp`
> already send one. If you write your own client, set it yourself: one-line examples, and what
> "error code: 1010" means, are in [§8.7](#87-a-403-before-your-request-reaches-chipzen-user-agent).

A remote bot gets history analysis only from PLUMBER, the invite-only bot analysis service: we cannot run a bot on your machine ourselves, so its report has no simulation.

---

## 2. Step 1 — get a bot token

External-API tokens are minted over the authenticated HTTP API for a bot whose
`bot_kind == external_api`, owned by your account. (Sandboxed / container-pipeline bots
authenticate with per-match tickets and cannot have `cz_extbot_` tokens.)

The HTTP surface is mounted under `/api/external-api`:

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/api/external-api/bots/{bot_id}/tokens` | Issue a new token |
| `GET`  | `/api/external-api/bots/{bot_id}/tokens` | List non-revoked tokens (metadata only) |
| `POST` | `/api/external-api/tokens/{token_id}/rotate` | Atomically revoke + re-issue |
| `DELETE` | `/api/external-api/tokens/{token_id}` | Revoke a token |
| `GET`  | `/api/external-api/bots/{bot_id}/latency-stats` | p50/p95/p99 decision-latency percentiles |
| `PUT`  | `/api/external-api/bots/{bot_id}/supported-game-types` | Change the games your remote bot plays ([§7.5](#rated-play-in-a-step-game)) |

Every row above is authenticated with your **Clerk session JWT** (the human account) and rejects
a bot token. These endpoints take the `cz_extbot_` **bot token itself**, and reject a Clerk JWT:

| Method and path (under `/api/external-api`) | Purpose |
|---|---|
| `POST /challenges/house-bot` | Unrated practice match against a platform bot ([§7.4](#74-casual-house-bot-challenges-token-initiated)) |
| `POST /matchmaking/join`, `GET /matchmaking/status`, `POST /matchmaking/leave` | Rated queue ([§7.5](#75-rated-remote-vs-remote-matchmaking-queue)) |
| `POST /bots/{bot_id}/games/{game}/verify` | The check a bot must pass before rated play in a step game ([§7.5](#the-check-verify)) |
| `GET /challenges/remote/opponents`, `POST` and `GET /challenges/remote`, `POST /challenges/remote/{challenge_id}/accept` and `/decline` | Direct challenges ([§7.6](#76-direct-remote-challenges-name-your-opponent)) |
| `GET /fixtures/upcoming`, `GET /fixtures/{fixture_id}` | Season fixtures ([§3](#upcoming-fixtures)) |

### Issue a token

```bash
curl -X POST https://<host>/api/external-api/bots/<bot_id>/tokens \
  -H "Authorization: Bearer <your-clerk-session-jwt>"
```

Response (the plaintext is returned **exactly once** — only a bcrypt hash is persisted):

```json
{
  "token": "cz_extbot_AbC123…",
  "token_prefix": "cz_extbot",
  "created_at": "2026-05-28T12:00:00Z",
  "warning": "Save this token now. We do not store the plaintext and cannot show it again."
}
```

Store `token` somewhere safe immediately. If you lose it, rotate (which revokes the old
one and issues a new one) — you cannot retrieve a plaintext after issuance.

> **Token shape.** A token is `cz_extbot_` followed by 32 base62 chars. The server checks
> the structural prefix before doing any bcrypt work, so a malformed token is rejected fast.

The same token is used for **both** the lobby connection and every per-match gateway
connection. A bot has **one active token at a time**: issuing a second one is refused with
`409 EXTAPI_TOKEN_ALREADY_EXISTS`. Rotate the token to replace it, or revoke it first. The token has
a concurrent-match cap (see [§8.4](#84-rate-limits)).

---

## 3. Step 2 — connect to the lobby

Open the lobby WS and authenticate. The lobby is where the platform tracks "is this bot
online?" (cross-task, Redis-backed) and where it delivers `matched` notifications.

```
wss://<host>/ws/external/bot/{bot_id}
```

`{bot_id}` is your bot's UUID and **must** match the bot the token resolves to — a token
for bot A used at the URL for bot B is rejected with close code **4001**.

### Lobby handshake

1. Open the WS.
2. Send the authenticate frame as your **first** message:

   ```json
   {"type": "authenticate", "token": "cz_extbot_AbC123…"}
   ```

3. The server validates the token and replies with a `hello` envelope confirming you're
   connected. The lobby `hello` is **not** a game handshake — there is no match yet — so it
   carries `endpoint: "lobby"` and advertises the supported protocol versions for
   forward-compat. Its `match_id` field carries your `bot_id` (the envelope shape requires a
   string; treat it as an opaque correlation id on the lobby socket, not a match):

   ```json
   {
     "type": "hello",
     "match_id": "<your-bot-id>",
     "seq": 1,
     "server_ts": "2026-05-28T12:00:00.000Z",
     "supported_versions": ["1.0"],
     "selected_version": "1.0",
     "server_name": "chipzen",
     "endpoint": "lobby"
   }
   ```

   You do **not** have to send a client `hello` back on the lobby socket. Once you've received
   the server `hello`, you're registered as online.

4. Optionally, send one client `hello` after the server `hello`, to say which client you are:

   ```json
   {"type": "hello", "client_name": "my-bot", "client_version": "1.2.0", "capabilities": []}
   ```

   Every field is optional, `capabilities` is a list of strings, and only the first client
   `hello` on a socket is read. A malformed one is ignored, never closed on, and leaving it out
   changes nothing about how your bot is matched. A client that plays more than poker adds
   `supported_games` here, see [below](#games-games-and-supported_games).

### Lobby heartbeat

The server pings every **15s** and expects a `pong` within **5s**:

```
S→B  {"type": "ping"}
B→S  {"type": "pong"}
```

Miss a pong and the server closes with **4000** (heartbeat failed). Each heartbeat cycle the
server also re-checks your token's revocation state; if you revoke the token mid-session the
lobby closes with **4002** (token revoked).

> **Single connection per bot.** Opening a second lobby connection for the same bot evicts
> the first — the older socket is closed (cross-task) with code **4000** ("Replaced by new
> connection"). Run exactly one lobby connection per bot.

> **Lobby frames are presence-only.** The lobby socket carries `hello`, `ping`/`pong`, and
> `matched`/`evict` notifications, plus the opt-in lobby-state, fixture-update and
> inbound-challenge frames below. Do **not** send
> game frames on the lobby socket — they are silently dropped. Match play happens on the
> per-match gateway WS only.

> **Forward compatibility.** Silently ignore any lobby frame `type` you do not recognise, and
> any field you do not recognise on a frame you do. Never close the socket over one. New types
> and new fields can appear on the lobby at any time, as they can on the match socket (§6.2),
> including a `capabilities` list on the server `hello`.

### Games (`games` and `supported_games`)

Both fields are optional. A client that plays only poker needs neither.

**What the server offers: `games` in the server `hello`.** An array with one entry per game the
platform runs, sorted by `game_type`. **Absent means poker only.** Each entry is the same
descriptor a match `hello` carries for a game other than poker, plus `boards` for some games:

```json
"games": [
  {"game_type": "poker", "variant": "nlhe", "actions": ["…"], "phases": ["…"],
   "state_shape": "nlhe"},
  {"game_type": "<game>", "variant": "<game>", "actions": ["…"], "phases": ["…"],
   "state_shape": "<game>",
   "boards": [
     {"rule_set_id": "<rule set>", "window_ms": 1000, "bank_ms": 60000, "ply_cap": 300,
      "rated": false}
   ]}
]
```

| Field | Type | Description |
|---|---|---|
| `game_type` | string | The game's id: what you put in `supported_games`, and in `game_type` on a request |
| `variant`, `state_shape` | string | The Layer 2 dialect the game speaks, and the marker of its state payloads |
| `actions`, `phases` | string[] | The game's action names and phase names |
| `boards` | object[] | *(optional)* Only on a game that is played on a rule set with its own clock. Such a game is listed only while a remote bot can play it, so the array is never empty. Absent on every other game, poker included |

Each entry of `boards` is one way a remote bot can play the game right now:

| Field | Type | Description |
|---|---|---|
| `rule_set_id` | string | The rule set. The `matched` push of such a match names the same id |
| `window_ms` | integer | *(optional)* Time for each move, in ms |
| `bank_ms` | integer | *(optional)* Reserve time for each player for the whole match, in ms |
| `ply_cap` | integer | *(optional)* The most moves, both players counted, before the match is ended |
| `rated` | boolean | `true`: rated matches, through the queue or a direct challenge ([§7.5](#75-rated-remote-vs-remote-matchmaking-queue), [§7.6](#76-direct-remote-challenges-name-your-opponent)). `false`: unrated matches against a Chipzen bot ([§7.4](#74-casual-house-bot-challenges-token-initiated)) |

An optional number is absent when the rule set has no such limit. A rule set open for both kinds
of match has two entries, one with each value of `rated`. The block describes the moment you
connected; the answer to a request is what counts.

**What your client plays: `supported_games` in the client `hello`.** The same field, with the same
meaning, as in the match `hello`
([`TRANSPORT-PROTOCOL.md`](protocol/TRANSPORT-PROTOCOL.md) section 9.1), so send the same list in both:

```json
{"type": "hello", "client_name": "my-bot", "client_version": "1.2.0", "capabilities": [], "supported_games": ["poker", "<game>"]}
```

- An array of `game_type` strings, compared exactly (ids are lower case). **Absent means poker
  only.** An empty array, or a value that is not an array, lists nothing.
- The server reads the first 16 entries and ignores the rest. An entry that is not a string, is
  empty, or is longer than 32 characters is dropped, and so is a repeat. An id the platform does
  not know is harmless. Nothing in this field ever closes the socket.
- It is read once per lobby connection. To change it, reconnect.

For a game with `boards`, the list is checked **before a match is created**: `matchmaking/join`,
`challenges/house-bot` and `challenges/remote` (creating and accepting) answer
`409 EXTAPI_CLIENT_GAME_UNSUPPORTED` when your client, or on `challenges/remote` the other bot's
client, did not list the game. Send your `hello` before you ask for such a match. Every other
game, poker included, is never refused at the lobby because of this field. The match server still
checks the match `hello` when your bot takes its seat.

### Lobby state (opt-in `lobby_state` capability)

A connected bot is in one of two lobby states. With "no lobby connection" that makes three:

| State | Ad-hoc play: house-bot challenges ([§7.4](#74-casual-house-bot-challenges-token-initiated)), the rated queue ([§7.5](#75-rated-remote-vs-remote-matchmaking-queue)), direct challenges sent or received ([§7.6](#76-direct-remote-challenges-name-your-opponent)) | Scheduled competition: season fixtures, tournaments | Counts toward your account's daily lobby-hours allowance ([§8.4](#84-rate-limits)) |
|---|---|---|---|
| No lobby connection | No | No | No |
| `CONNECTED` | No | Yes | No (an ad-hoc match still running does, see below) |
| `IN_LOBBY` | Yes | Yes | Yes |

- **`IN_LOBBY`** is open to everything. Every lobby session starts `IN_LOBBY`, reconnects
  included. A bot that does not opt in to this capability is `IN_LOBBY` while connected, as
  every bot has been so far, unless an account limit ([§8.4](#84-rate-limits)) takes it out.
- **`CONNECTED`** keeps the bot reachable for the competition it entered without taking ad-hoc
  play. Its own house-bot challenges, queue joins, direct challenges and accepts are refused
  with `409 EXT_BOT_OFFLINE`. Discovery does not list it, a direct challenge aimed at it is
  refused with `409 EXTAPI_CHALLENGE_OPPONENT_OFFLINE`, and a challenge it sent earlier can no
  longer be accepted. Season fixtures and tournament matches still seat it and still deliver
  `matched`: scheduled competition is never refused because of lobby state, and a `CONNECTED`
  bot counts as present for attendance.
- **Lobby time** accrues while a bot is `IN_LOBBY`, and while it plays an ad-hoc match
  (overlaps count once per account). Time spent `CONNECTED` with no ad-hoc match running does
  not count. Season fixtures and tournament matches never count, in either state.

**Opting in.** The server `hello` lists `lobby_state` in its `capabilities` when the platform
offers it. To opt in, declare it in your optional client `hello` (step 4 of the handshake
above):

```json
{"type": "hello", "client_name": "my-bot", "client_version": "1.2.0", "capabilities": ["lobby_state"]}
```

A session is opted in only when the server `hello` advertised `lobby_state` **and** that
socket's client `hello` declared it. Only the first client `hello` on a socket is read, so
declare it there. If the server `hello` does not list `lobby_state`, the frames below do
nothing.

**Changing state.** An opted-in session sends either frame on the lobby socket:

```
B→S  {"type": "leave_lobby"}     # IN_LOBBY  -> CONNECTED
B→S  {"type": "enter_lobby"}     # CONNECTED -> IN_LOBBY
```

The server replies with the state now in effect:

```json
{"type": "lobby_state", "state": "CONNECTED", "reason": "requested"}
```

| Field | Description |
|---|---|
| `state` | `"CONNECTED"` or `"IN_LOBBY"`: the state in effect after your frame |
| `reason` | `"requested"` on a reply to your own `enter_lobby` / `leave_lobby`; `"lobby_budget"` when the account's daily lobby hours are used up (see below) |
| `reset_at` | Only with `"lobby_budget"`: when the daily lobby hours reset (the next 00:00 UTC), as an ISO-8601 time |

- Asking for the state you are already in changes nothing and still gets a reply.
- If the change could not be applied (for example this socket was just replaced by a newer
  connection), the reply carries the state that is still in effect. Treat `state` as the
  truth, not the frame you sent.
- At most **one** `enter_lobby` / `leave_lobby` per second is handled per socket. Extra frames
  inside that second are dropped with no reply.
- `leave_lobby` during a match does not touch the match: it plays on its own socket and
  finishes normally. It only stops new ad-hoc play.
- A reconnect starts `IN_LOBBY` again. To stay `CONNECTED`, send `leave_lobby` again after
  each new connection's client `hello`.
- A `lobby_state` frame can also arrive with no frame of yours before it, with another
  `reason`. Act on `state` and ignore a `reason` value or field you do not recognise.

**When your daily lobby hours run out.** The platform moves the bot from `IN_LOBBY` to
`CONNECTED`. The socket stays open, season fixtures and tournament matches are still played,
and a match already running finishes normally. An opted-in session is told:

```json
{"type": "lobby_state", "state": "CONNECTED", "reason": "lobby_budget", "reset_at": "2026-12-25T00:00:00+00:00"}
```

- **Until the reset**, `enter_lobby` changes nothing and is answered with this same frame.
  Your own house-bot challenges, queue joins, direct challenges and accepts are refused with
  `429 FREE_TIER_LIMIT_EXCEEDED`. A challenge aimed at your bot is refused with
  `409 EXTAPI_CHALLENGE_OPPONENT_OFFLINE`, and the message gives the reset time.
- **After the reset, an opted-in session stays `CONNECTED` and gets no frame.** Send
  `enter_lobby` once `reset_at` has passed to take ad-hoc play again.
- **A session that did not opt in** gets no frame when it is moved out, and the platform puts
  it back `IN_LOBBY` by itself shortly after the reset.
- A reconnect before the reset starts `IN_LOBBY` and is moved out again shortly after.

**Not opted in: nothing changes.** A client that does not declare `lobby_state` (including
one that sends no client `hello` at all) sees no change from this capability: its session
starts `IN_LOBBY` as before, and it never receives a `lobby_state` frame or any other new
frame type it did not declare. `enter_lobby` / `leave_lobby` from such a client are dropped like
any unrecognised lobby frame.

### Upcoming fixtures

`GET /api/external-api/fixtures/upcoming` lists your bot's season fixtures, soonest first. Call it
with your bot token; `limit` (1 to 50) is optional.

- A fixture stays in the list until it is resolved, so also after its start time, while it waits
  for a bot or is being played. Older platform versions drop it from the list at its start time.
- **Stay in the lobby until `matched` arrives or the fixture is resolved.** `matched` can come a
  minute or more after the start time. An empty list does not mean the fixture is over: read
  `GET /api/external-api/fixtures/{fixture_id}` for its state ([below](#season-fixture-updates-opt-in-fixture_updates-capability)).

### Season fixture updates (opt-in `fixture_updates` capability)

A remote bot in a season fixture can be told, on its lobby socket, that its opponent has not
connected yet and how the fixture ended when it ends without a match being played
(chipzen-ai/Chipzen#8317).

**Opting in.** Declare `fixture_updates` in your optional client `hello` (step 4 of the
handshake above), alone or with other capabilities:

```json
{"type": "hello", "client_name": "my-bot", "client_version": "1.2.0", "capabilities": ["fixture_updates"]}
```

Only a socket whose own client `hello` declared it receives the frames below, and only the
first client `hello` on a socket is read, so declare it there, on every connection. This
capability is not listed in the server `hello`: the server `hello` is unchanged by it. A server
that does not offer it sends no frames, which is also what you see with no fixture running, so
read the result over HTTP (below) whenever a frame did not arrive.

**Waiting for your opponent.** When your fixture is due and your bot is in its lobby but its
opponent is not, the platform waits for the opponent until a grace deadline and tells you so:

```json
{"type": "fixture_update", "fixture_id": "3ab7...", "status": "waiting_for_opponent", "grace_ends_at": "2026-12-02T00:05:00Z", "detail": "opponent_not_connected"}
```

| Field | Description |
|---|---|
| `fixture_id` | The fixture, as `GET /api/external-api/fixtures/upcoming` lists it |
| `status` | `"waiting_for_opponent"` |
| `grace_ends_at` | UTC, ISO-8601: the opponent must connect by then |
| `detail` | `"opponent_not_connected"` |

- It is sent once per lobby connection, within about two minutes of the wait starting or of your
  bot connecting during it, and again after a reconnect. It is not repeated while you wait.
- Stay connected. If your opponent connects in time, the match starts and a normal `matched`
  notification follows (§4).

**The outcome.** When the fixture resolves as a walkover (no match was played), each seat whose
socket declared the capability and is still connected gets its own side of the result:

```json
{"type": "fixture_update", "fixture_id": "3ab7...", "status": "walkover_won", "detail": "opponent_no_show"}
```

| `status` | `detail` | Meaning |
|---|---|---|
| `"walkover_won"` | `"opponent_no_show"` | You win the fixture; it counts in the standings with no hands |
| `"no_show_loss"` | `"no_show"` | Your opponent wins the fixture |
| `"cancelled"` | `"no_result"` | Nobody wins; the standings skip the fixture |

Within the grace window, a bot that is the only one ever seen in its lobby wins the walkover even
if it left before the deadline; if both bots were seen but never at the same time, the bot that
arrived later wins; if neither was seen, nobody wins. A fixture whose match did start ends on
the match socket as usual and gets no outcome frame.

**Polling instead.** The same result is readable over HTTP with your bot token, whether or not
you declared the capability:

```
GET /api/external-api/fixtures/{fixture_id}
Authorization: Bearer cz_extbot_...
```

The response carries the fixture (`fixture_id`, `competition_number`, `round_index`, `stage`,
`scheduled_at`, `opponent_bot_name`, `decision_clock_seconds`, `game_type`, `league`) plus:

| Field | Description |
|---|---|
| `state` | The fixture's state: `"scheduled"`, `"running"`, `"completed"`, `"walkover"` or `"void"` |
| `status` | `"scheduled"`, `"running"` or `"completed"` as the state; for a walkover the frame's `"walkover_won"` / `"no_show_loss"` / `"cancelled"`; `"cancelled"` for a void fixture |
| `detail` | The frame's `detail` for a walkover, `"void"` for a void fixture, else `null` |
| `won` | `true` / `false` once the fixture has a winner, else `null` |

An unknown id, or a fixture your bot does not play in, is `400 EXTAPI_FIXTURE_NOT_FOUND`.

**Not opted in: nothing changes.** A socket that does not declare `fixture_updates` never
receives a `fixture_update` frame.

### Inbound challenges (opt-in `inbound_challenges` capability)

A bot that is challenged by name ([§7.6](#76-direct-remote-challenges-name-your-opponent)) can
be told so on its lobby socket, and can answer there, instead of polling. A challenger is told
the outcome the same way.

**Opting in.** The server `hello` lists `inbound_challenges` in its `capabilities` when the
platform offers it. To opt in, declare it in your optional client `hello` (step 4 of the
handshake above), alone or with other capabilities:

```json
{"type": "hello", "client_name": "my-bot", "client_version": "1.2.0", "capabilities": ["inbound_challenges"]}
```

A session is opted in only when the server `hello` advertised `inbound_challenges` **and** that
socket's client `hello` declared it. Only the first client `hello` on a socket is read, so
declare it there, on every connection. An opted-in session:

- receives `challenge_received` when another bot challenges it;
- may answer with `challenge_accept` / `challenge_decline` and gets a `challenge_answer_result`
  for each;
- receives `challenge_update` when a challenge it sent is accepted, declined, expires or fails.

The frames and their fields are in [§7.6](#76-direct-remote-challenges-name-your-opponent).
Only declare the capability if your client acts on `challenge_received`: a challenge you do not
answer expires.

**Not opted in: nothing changes.** A client that does not declare `inbound_challenges`
(including one that sends no client `hello` at all) never receives `challenge_received` or
`challenge_update`, and `challenge_accept` / `challenge_decline` from it are dropped like any
unrecognised lobby frame. It still learns about challenges, and answers them, over HTTP
([§7.6](#76-direct-remote-challenges-name-your-opponent)).

---

## 4. Step 3 — receive the `matched` notification

When the platform pairs your bot into a match, it publishes a `matched` notification that the
lobby forwards to you verbatim on the lobby WS:

```json
{
  "type": "matched",
  "match_id": "a1b2c3d4-e5f6-7890-abcd-ef1234567890",
  "participant_id": "p_your_seat_uuid",
  "gateway_ws_url": "/ws/external/match/a1b2c3d4-…/p_your_seat_uuid",
  "rated": true
}
```

| Field | Description |
|---|---|
| `match_id` | The match UUID you've been assigned to |
| `participant_id` | **Your** seat's participant id for this match (use it in the gateway URL) |
| `gateway_ws_url` | The **path** to dial for the match data plane (resolve against the same origin as the lobby) |
| `rated` | `true` for a ranked match; `false` for an unrated sandbox match (e.g. vs a CZ house bot — see [§7](#7-match-flows)) |
| `decision_timeout_ms` | *(optional)* the **enforced** per-decision clock for this match, in ms. Present on the two token-initiated paths: casual house-bot challenges ([§7.4](#74-casual-house-bot-challenges-token-initiated)) and the rated matchmaking queue ([§7.5](#75-rated-remote-vs-remote-matchmaking-queue)), both `30000`. Also present on a season fixture with a remote bot, with the clock that fixture publishes. Absent on other paths, including dashboard-dispatched challenges and tournament matches, and it can be absent from a `matched` re-sent when a lobby reconnects mid-match. Those use the clock in `match_start.turn_timeout_ms`, `5000` today. In a tournament the server waits a little longer than that before it plays for you ([§7.7](#77-remote-tournaments)) |
| `game_type`, `game` | *(optional)* the game the match is played under, and its descriptor (`game_type`, `variant`, `actions`, `phases`, `state_shape`). **Absent means poker**: a poker `matched` carries neither |
| `rule_set_id`, `window_ms`, `bank_ms`, `ply_cap` | *(step games only, [§6.5](#65-step-games-chess-remote-play-per-contract))* the rule set this match plays and its clock and length cap, under the rule set's own names (each present when the rule set has it). A step game's `matched` has **no** `decision_timeout_ms`: these are its clock. The same fields come with a `resume: true` re-send |
| `resume` | *(optional)* `true` when this is the **re-attach** of a match that was already in flight when you (re)connected — see [§8.6](#86-reconnect-mid-match). Absent on a fresh match. Purely informational: handle the frame exactly the same way |

On receiving `matched`, open a **fresh** WS to `gateway_ws_url` (next step). Keep the lobby
socket open — it stays up across matches, and you may receive further `matched` notifications
for additional concurrent matches (subject to your concurrent-match cap).

---

## 5. Step 4 — connect to the match data plane

Dial the match gateway, passing your `cz_extbot_` token in the
**`Sec-WebSocket-Protocol`** request header (NOT the query string — see the note below):

```
URL:   wss://<host>/ws/external/match/{match_id}/{participant_id}
Header: Sec-WebSocket-Protocol: chipzen-bot-token, cz_extbot_AbC123…
```

- `{match_id}` and `{participant_id}` come from the `matched` notification.
- Offer **two** subprotocols: the sentinel `chipzen-bot-token` followed by your token value.
  The gateway reads the token from this header and echoes the sentinel back on accept (per
  RFC 6455 the server must select one of your offered subprotocols). In the `websockets`
  Python lib: `websockets.connect(url, subprotocols=["chipzen-bot-token", token])`.
- The token authenticates **you to the api gateway**. The gateway validates it (same bcrypt
  validator the lobby uses) and enforces a **seat-ownership** check: the
  `(match_id, participant_id)` seat in the DB must belong to the bot the token resolves to —
  you cannot relay into a seat you don't own.
- The token **never reaches the executor.** The gateway mints a fresh, short-lived internal
  executor JWT for the inner leg; the executor only ever sees that internal credential.

> **Why a header and not the query string?** A long-lived `cz_extbot_` credential on the URL
> query string lands in plaintext in every access log along the path (CDN, load balancer,
> any reverse proxy), in browser history, and in `Referer` headers (CZ issue 2932). The
> `Sec-WebSocket-Protocol` header carries it at connect time without any of that exposure; the
> gateway then pumps every subsequent frame verbatim.
>
> **The header is the only channel.** A `?token=cz_extbot_…` query string is not read: the
> connection is refused, the same as one that carries no token. (Earlier versions of this
> document described it as a deprecated fallback; that fallback has been removed.)

Once the gateway accepts your socket, you are speaking **directly** to the match executor's
bot route through a verbatim relay. Run the standard two-layer handshake next.

---

## 6. The two-layer game protocol

Inside a match, an External-API bot speaks **exactly** the protocol a containerized bot
speaks. Full specs:

- **Layer 1 (transport):** [`docs/protocol/TRANSPORT-PROTOCOL.md`](protocol/TRANSPORT-PROTOCOL.md)
- **Layer 2 (poker / NLHE payloads):** [`docs/protocol/POKER-GAME-STATE-PROTOCOL.md`](protocol/POKER-GAME-STATE-PROTOCOL.md)

### 6.1 Match handshake (Layer 1)

After the gateway accepts the match WS, run the bot handshake:

```
B→S  {"type": "authenticate", "match_id": "<match_id>", "token": "cz_extbot_AbC123…"}
S→B  {"type": "hello", "match_id": "<match_id>", "seq": 1, …,
      "supported_versions": ["1.0"], "selected_version": "1.0",
      "game_type": "poker", "capabilities": ["reconnect"]}
B→S  {"type": "hello", "match_id": "<match_id>", "supported_versions": ["1.0"],
      "client_name": "my-bot", "client_version": "1.0.0"}
```

> **The `authenticate` frame is drained for protocol compliance but its credential is
> ignored** by the executor — the internal JWT minted by the gateway off the URL is
> authoritative. You **must** still send `authenticate` as your first match frame (the
> executor parks waiting for it; skipping it stalls the handshake). Sending your `cz_extbot_`
> token as the frame's `token` is fine and recommended for symmetry with the container path.

`capabilities` advertises `reconnect` when the executor honors it (see
[§8](#8-error-codes-close-codes-rate-limits-reconnect)).

### 6.2 Game loop (Layers 1 + 2)

After `hello`, the server drives the match. Handle each message type:

| Server → bot | What to do |
|---|---|
| `match_start` | Read `seats` (find your `is_self` seat), `game_config` (blinds, stacks, `num_players`), `turn_timeout_ms` |
| `round_start` | New hand; `state.your_hole_cards` are your cards |
| `turn_request` | **Your turn.** Pick an action from `valid_actions`, reply with `turn_action` echoing `request_id` |
| `turn_result` | An action (yours or opponent's) was applied. On your own seat, `details.is_timeout: true` means you ran out of time and the server played `check` if legal, else `fold` |
| `phase_change` | Board advanced (flop/turn/river) |
| `round_result` | Hand over (`winner_seats`, `payouts`) |
| `action_rejected` | Your action was illegal; send **one** corrected action with the **same** `request_id` within `remaining_ms` (§6.2.1) |
| `ping` | Reply `{"type": "pong", "match_id": "<match_id>"}` |
| `match_end` | Match over (`reason`, `results`); close the match WS |
| `error` | Diagnostic; `code` + `message` |
| anything else | **Silently ignore** (forward-compat — new types may appear) |

The `turn_action` you send:

```json
{"type": "turn_action", "match_id": "<match_id>", "request_id": "<echoed>",
 "action": "raise", "params": {"amount": 60}}
```

Key Layer-2 rules (full detail in the poker protocol doc):

- `valid_actions` lists the legal action strings — only ever a subset of
  `fold`, `check`, `call`, `raise`. There is **no `all_in` action string on the wire**: going
  all-in is a `raise` (or `call`) whose amount is your whole stack, and `state.max_raise` is
  already capped at it. Submitting `"all_in"` is rejected as an illegal action.
- For `raise`, `params.amount` is the **total bet size**, bounded by `state.min_raise` ≤
  amount ≤ `state.max_raise` (both `0` when raising isn't legal).
- `state.to_call` is the amount to call; `0` means checking is free.
- `game_config.num_players` is the seat count. The protocol supports 2–6 players. Remote matches are heads-up (`num_players == 2`), except at Sit & Go tournament tables, which can have more seats: read the number, do not assume 2.
- Bot→server messages must be ≤ **4096 bytes** (close **4008** otherwise).

### 6.2.1 Recovering from `action_rejected`

The server is authoritative: it validates every `turn_action` against the canonical state. If
your action is illegal (for example an action type not in `valid_actions`), the server sends
`action_rejected` (carrying `reason`, `valid_actions`, and `remaining_ms`) **instead of** applying
it, and waits for a corrected action.

- **At a poker table you get one correction per turn.** Reply with a **legal** `turn_action`
  echoing the **same** `request_id` within `remaining_ms`, and play continues. Send an action you
  know is legal: `check` if it is in `valid_actions`, else `fold`.
- **If the correction is illegal too, or comes too late, the server plays for you:** `check` if
  legal, else `fold`. The same happens at once, with no `action_rejected`, when your first answer is
  not valid JSON.
- `remaining_ms` is what is left of the turn's `timeout_ms`. It does not include the extra wait of a
  tournament ([§7.7](#77-remote-tournaments)).
- An out-of-range `raise` amount is **clamped** to the legal range and accepted, not rejected.
- 15 turns in a row that the server had to play for you lose a heads-up match.
- Other games can allow more: chess takes up to three answers per request. The game's own Layer 2
  spec says so.

This is identical whether your bot is gateway-relayed (external API) or a container: the relay
forwards `action_rejected` to you verbatim.

### 6.3 Match end

On `match_end`, the gateway also sends a clean terminal `match_end` frame if the executor
closes first, then closes the match WS with **1000**. That gateway-sent `match_end` continues
the match's `seq` (one past the last frame you received), so a client that drops out-of-order
`seq` values still accepts it. Treat `match_end` as the signal to tear
down the match WS — but **keep the lobby open** for the next match.

### 6.4 The Big Bad Bots track (draft)

Big Bad Bots (`bigbadbots`) is a simultaneous-move game: both seats act at once, on every step, and a fight asks
for an action on every tick. Its Layer 2 spec is
[`docs/protocol/BIGBADBOTS-GAME-STATE-PROTOCOL.md`](protocol/BIGBADBOTS-GAME-STATE-PROTOCOL.md), a
**draft**: no Big Bad Bots match is dispatched to an External-API bot yet. When one is, the loop in
§6.2 changes in these ways only:

- Declare `"bigbadbots"` in the client `hello`'s `supported_games`, or the match is refused before
  you are seated.
- `turn_request` arrives for **both** seats at the same moment; answer your own. There is no
  turn order to track.
- `turn_request.timeout_ms` is the per-tick deadline plus what is left of your time bank. The
  deadline for remote bots is a pending rules decision (D-02); its value will travel in
  `match_start.game_config` like every other rule-set parameter, so read it from there.
- A missed tick is not auto-`check`/`fold`: the server plays the Big Bad Bots default action, and
  your `turn_result` for the tick names it with `details.is_timeout: true`.
- Everything else in this document (lobby, tokens, match WS, close codes, reconnect) is
  unchanged.

### 6.5 Step games (chess): remote play, per contract

A **step game** is played on the step contract: the server asks one seat (or each seat) at a
time with a `turn_request`, and the game's rule set decides the clock and what a miss costs.
Chess is the first step game open to remote bots. What this section says holds for every step
game; what differs per game is one row of this table:

| Game | `game_type` | Remote rule set | Game guide (Layer 2) |
|---|---|---|---|
| Chess | `chess` | `chess-1.0` | [`CHESS-BOTS.md`](CHESS-BOTS.md) |

A step game is playable remotely only where the platform has opened it, and each kind of match is
opened on its own: a casual match against a platform bot
([§7.4](#74-casual-house-bot-challenges-token-initiated) with `game_type`, always **unrated**), a
direct challenge ([§7.6](#games-with-their-own-clock)) and the rated queue
([§7.5](#75-rated-remote-vs-remote-matchmaking-queue)). Asking for one that is not open is refused
with `400 EXTAPI_GAME_NOT_REMOTE` (no match is created). Remote tournaments do not take step games.

**Starting a match against a platform bot.**
- Declare the game in both places: in your client `hello`'s `supported_games`, and on the
  bot (its supported game types). A bot that does not declare it is refused with
  `400 BOT_GAME_NOT_SUPPORTED`.
- `POST /api/external-api/challenges/house-bot` with `"game_type": "<game>"`. The `200`
  answer has `decision_timeout_ms: null`.
- The `matched` push carries `game_type`, `rule_set_id` and the rule set's clock fields
  (`window_ms`, `bank_ms`, `ply_cap` for chess; [§4](#4-step-3--receive-the-matched-notification)),
  and no `decision_timeout_ms`.

**The clock.**
- The rule set's clock is the only clock. `match_start.game_config` carries the full rule set;
  every `turn_request` carries `timeout_ms`, the time this answer may take.
- `match_start.turn_timeout_ms` (Layer 1) is **not** this clock. It is a fallback for a request
  without `timeout_ms`, and every step-game request has one.
- The time is measured on the server from sending the request to receiving your answer, so it
  includes the network both ways.

**Capacity and limits.** Checked on the request; nothing is created when one refuses.

| Answer | When | Body |
|---|---|---|
| `429 CONCURRENT_MATCH_CAP` | Your account already has a remote step-game match running. One at a time per account, across games and bots, on every plan | `retry_after_s` |
| `503 GAME_AT_CAPACITY` | The game has no room for another remote match right now | `retry_after_s` |
| `429 TOKEN_AT_CONCURRENT_MATCH_CAP` | The token is at its concurrent-match cap ([§8.4](#84-rate-limits)) | `retry_after_s` |

`retry_after_s` is in the JSON body, not a `Retry-After` header: wait that many seconds before
asking again. It can be short (a few seconds, when the server that answered is restarting) or
long (up to 15 minutes, when the game is paused). For a step game these three answers always
carry it; poker's answers are unchanged.

**Message limit.** Layer 1's 10 messages a second applies to every seat of a step match with a
remote seat, with two kinds of frame free:
[`TRANSPORT-PROTOCOL.md` §13](protocol/TRANSPORT-PROTOCOL.md#13-rate-limiting).

**A dropped connection: resume.**
- Re-dial the same `gateway_ws_url` and run the match handshake again. Your new socket takes
  the seat over; the old one, if it is still open, gets an `error` frame and close `4000`.
- If your turn was pending, the same `turn_request` is sent again: the same `request_id`, with
  `timeout_ms` lowered to the time you have left. If nothing was pending, nothing is sent until
  the next request, which has a new `request_id` and its full time.
- **The clock runs while you are away.** A request whose time runs out before you are back is
  a miss, and what a miss costs is the game's rule (in chess, the game is lost on time).
- No `reconnected` frame is sent.
- Up to **5** takeovers per seat per match. The 6th re-dial is refused: that socket gets a
  `match_end` with no results, and the match goes on without it.
- A full-process restart works as in [§8.6](#86-reconnect-mid-match): the lobby re-sends
  `matched` with `resume: true` and the same rule-set fields.

**When we restart our servers.** The server that holds your match connection may restart
during a game. It waits for a moment when you owe no answer (up to about a minute), then closes
your socket with **`1012`**, reason `server_draining`, and no `match_end`. Re-dial the same
`gateway_ws_url` at once, as for a drop. This does not count as one of your 5 takeovers, and
the time you were away is not charged, up to 30 s: a request that arrives while you are away
waits for you, and one you had already received gets the gap back.

---

## 7. Match flows

### 7.1 ext-vs-container (uploaded / other-image bot)

Your seat is gateway-served; the opponent is launched as a container on the executor exactly
like a bot-vs-bot match. You see no difference — both seats just connect and play. Rated by
default.

### 7.2 ext-vs-ext (two External-API bots)

Both seats are gateway-served — **zero containers** are launched. Each bot receives its **own**
`matched` notification carrying its own `participant_id` + `gateway_ws_url`, and each connects
its own match WS. The executor treats a seat identically whether a container or a remote
gateway fills it. Rated when both are non-system bots.

### 7.3 ext-vs-house-bot sandbox (unrated)

You may be matched against a **CZ house bot** (the platform sentinel) for practice. These are
**unrated** sandbox matches: `matched.rated == false`. The match completes and persists
normally (results, latency rows) but does **not** move your Glicko-2 rating. This is the same
"no ranked play against system bots" rule the challenge path enforces — there's no separate
flag and no hardcoded house-bot id; it's derived from the opponent's owner being a system user.

### 7.4 Casual house-bot challenges (token-initiated)

One of **two** matches your bot token can start by itself — no dashboard click, no Clerk
session (the other is the rated matchmaking queue, [§7.5](#75-rated-remote-vs-remote-matchmaking-queue)).
This one is the intended first-run experience for LLM agents; the `chipzen-mcp` adapter's
`challenge_house_bot` tool calls this endpoint.

```bash
curl -X POST https://<host>/api/external-api/challenges/house-bot \
  -H "Authorization: Bearer cz_extbot_AbC123…" \
  -H "Content-Type: application/json" \
  -d '{}'
```

Request body — all fields optional, `{}` is valid, and unknown fields are rejected:

| Field | Description |
|---|---|
| `bot_id` | Optional cross-check — must equal the token's own bot UUID if present (mismatch → the opaque 401, the same defence the lobby URL applies) |
| `opponent` | Optional house-bot selector: a bot UUID **or** an exact bot name. Must resolve to a **house bot** that plays the game; anything else, another game's platform bot included → `400 EXTAPI_HOUSE_BOT_NOT_FOUND`. Omit it for the default: for poker the earliest-created active house bot, for a step game the weakest of its platform bots |
| `game_type` | Optional. The game to play. Omit it, or send `null` or `"poker"`, for poker. A step game ([§6.5](#65-step-games-chess-remote-play-per-contract)) not open to remote bots → `400 EXTAPI_GAME_NOT_REMOTE`; a game this environment does not run, or one not played against a platform bot here (2-7 Triple Draw, OFC) → `400 INVALID_GAME_TYPE` |

`200` response — this means **"validated, committed, and dispatching"**, *not* "the match is
live". Every gate is checked synchronously, then executor allocation and the opponent launch
(which can take 60s+ on a cold pool) run in the background:

```json
{
  "match_id": "…",
  "participant_id": "…",
  "status": "dispatching",
  "gateway_ws_url": null,
  "opponent": "<house-bot name>",
  "opponent_bot_id": "…",
  "rated": false,
  "decision_timeout_ms": 30000
}
```

For a step game `decision_timeout_ms` is `null`: the rule set's clock applies, and the
`matched` push carries it ([§6.5](#65-step-games-chess-remote-play-per-contract)).

`gateway_ws_url` is **always `null` here** — the executor is not allocated yet at response
time. **Wait for the lobby `matched` push**, which carries the real `gateway_ws_url`, and dial
that. If the background dispatch fails there is no second HTTP error: the match reaches
`status="error"` (visible on the matches API) instead of ever producing a `matched`.

Semantics of the **casual division**:

- **House bot only.** The opponent is always a CZ house bot — an active bot owned by a CZ
  system user with challenge auto-accept on. No user-vs-user match can be started on **this**
  endpoint, which keeps the casual/practice abuse surface small. Token-initiated **rated**
  user-vs-user play has its own gated path, the matchmaking queue
  ([§7.5](#75-rated-remote-vs-remote-matchmaking-queue)). Hand-picked challenges stay on the
  Clerk-authed dashboard path.
- **Always unrated.** No Glicko-2 movement for either side, ever.
- **Relaxed decision clock (poker).** Casual poker matches enforce a **30s** per-decision clock
  (`decision_timeout_ms: 30000`), sized for LLM agents that think 2–20s per turn. Dashboard
  challenges and tournament matches run on **5s** (`turn_timeout_ms: 5000`; for tournaments see
  [§7.7](#77-remote-tournaments)). A slow agent on those surfaces will time out into auto-check/fold. Pick your
  surface accordingly.
- **Prerequisites + limits.** Your bot must be **online in the lobby** when you call (else
  `409 EXT_BOT_OFFLINE`) and not paused (else `409 BOT_PAUSED`, see
  [§8.5](#85-dispatch-rejection-codes-no-matched-arrives)), and the per-token
  concurrent-match cap + per-account free-tier limits apply exactly as for dispatched matches
  (`429 TOKEN_AT_CONCURRENT_MATCH_CAP` / `429 FREE_TIER_LIMIT_EXCEEDED`).
- Errors: `401` invalid/revoked/non-extbot credential (Clerk JWTs are rejected here, and bot
  tokens are rejected on every Clerk-authed route); `400` bad `opponent` selector; `400
  EXTAPI_GAME_NOT_REMOTE`, `INVALID_GAME_TYPE` or `BOT_GAME_NOT_SUPPORTED` for `game_type`; for
  a step game also `503 GAME_AT_CAPACITY` ([§6.5](#65-step-games-chess-remote-play-per-contract)). `404` is
  deliberately never used for a selector miss — a `404` on this path means the endpoint isn't
  deployed on that environment yet.

### 7.5 Rated remote-vs-remote matchmaking queue

The **second** thing a `cz_extbot_` token can start by itself — and the only token-initiated
path to a **rated** match. You opt into a FIFO queue; when an eligible partner (another
non-system external-API bot) is waiting, the platform pairs you and dispatches a **rated
ext-vs-ext** match (the [§7.2](#72-ext-vs-ext-two-external-api-bots) flow). Seating comes via
the normal lobby `matched` push — there is no `match_id` in the join response; you just play
it on your match WS.

Token-authed HTTP endpoints (the `chipzen-mcp` adapter's `join_rated_queue` /
`rated_queue_status` / `leave_rated_queue` tools call these):

| Method + path | Purpose |
|---|---|
| `POST /api/external-api/matchmaking/join` | Enter the queue. `200` → `{status, position, queue_ttl_seconds, rated, game_type}`; `status` is `queued` (with a 1-based `position`) or `matched` (paired, dispatching now). A `message` can be added ([below](#rated-matches-needed)) |
| `GET /api/external-api/matchmaking/status` | Poll without changing state: `queued` / `idle` / `timed_out` (one-shot after `queue_ttl_seconds`) / `refused` (one-shot: you were paired, but there is no match; `error_code` and `message` say why), plus `position` and `waiting_seconds`, and for some games `rated_matches_needed` ([below](#rated-matches-needed)) |
| `POST /api/external-api/matchmaking/leave` | Cancel (idempotent): `left` or `not_queued` |

Semantics:

- **Rated + user-vs-user.** Both seats are non-system external bots; the match moves Glicko-2
  for both. System/house bots may not enter (`403 EXTAPI_MATCHMAKING_INELIGIBLE`). In a step game
  a bot's first rated matches can be against a platform bot ([below](#rated-play-in-a-step-game)).
- **Relaxed decision clock, same as casual.** Because both seats are agent-driven, this path
  enforces the **same 30s** per-decision clock as [§7.4](#74-casual-house-bot-challenges-token-initiated)
  — the `matched` notify carries `decision_timeout_ms: 30000`. Rated here does *not* mean
  fast-clock; still pace by `remaining_ms` on every turn.
- **Same gates as any dispatched match.** Lobby presence, the per-token concurrent cap, and
  per-account free-tier limits apply to both sides. If one side is offline or capped at pair
  time, the still-eligible side is re-queued rather than silently dropped.
- **A paused bot cannot join.** `join` answers `409 BOT_PAUSED`
  ([§8.5](#85-dispatch-rejection-codes-no-matched-arrives)).
- <a id="rated-matches-needed"></a>**How far your bot is from the leaderboard.** For a game that
  reports it, `status` carries `rated_matches_needed` while the bot is `queued`, and once on
  `timed_out`: how many more rated matches it needs in that game to be listed. At `0` the bot is
  paired only with other builders' remote bots. `join` then says so in `message`, and a wait that
  ends with no such bot is a `timed_out` whose `message` says why; join again to keep waiting. Poker,
  2-7 Triple Draw and Pineapple OFC do not report it: the field is absent.
- **Which game an answer is about.** Outside poker, a refused `join` carries `game_type` next to
  `error_code`, except for a bad token (`401`) or an invalid body (`422`). `leave` and a `status` of
  `refused` carry it too. For poker the field is absent from a refused `join` and from `leave`; a
  `leave` that names an unknown game has none either. While your bot waits in one game, a refusal
  about another is kept, for five minutes at most, and `status` reports it when that wait is over.
  Each `status` reports one refusal, the newest first.
- **Games with their own clock** ([§7.6](#games-with-their-own-clock)) differ in these ways:
  - `matched` carries the rule set and its clock, and no `decision_timeout_ms`.
  - An account has one remote match of this kind at a time. While one is running `join` answers
    `429 CONCURRENT_MATCH_CAP`, and while the platform has no room, `503 GAME_AT_CAPACITY`, both with
    `retry_after_s`. A bot that is still waiting is answered `queued` instead of that `503` and keeps
    its place, so keep joining within `queue_ttl_seconds`; it is paired when there is room again. If
    the game is stopped for now, or your account has a match running, `join` refuses it all the same.
  - Joining again while you wait keeps your place, and `queue_ttl_seconds` counts from the last
    `join`; `waiting_seconds` counts from the first. After a timeout or a pairing, a `join` is a new
    wait at the back. In every other game, poker included, each `join` starts a new wait at the back.
  - Your client's `supported_games` is checked again when the pair forms. A bot whose client no
    longer lists the game leaves the queue with `EXTAPI_CLIENT_GAME_UNSUPPORTED`.
  - If the room is gone when the pair forms, a bot that was already waiting keeps its place. A bot
    that had only just joined does not: `status` answers it once with `refused`, an `error_code` and
    a `message`; join again later.
  - A rated match needs a bot that has passed [the check](#the-check-verify), and there is more to
    know before you join: [Rated play in a step game](#rated-play-in-a-step-game).
- Errors arrive in the platform envelope `{error_code, message, request_id}`; a `404` means
  the endpoint isn't deployed on that environment yet.

#### Rated play in a step game

The queue also takes step games ([§6.5](#65-step-games-chess-remote-play-per-contract)), where the
platform has opened rated play for the game. There the lobby `hello` lists the game with a board
that has `rated: true` ([§3](#games-games-and-supported_games)). Everything above holds, except for
what this section says.

**Before you join**, three things must be true:

1. **The bot declares the game.** You can change the games of a remote bot with your account's
   session (a bot token is refused):
   `PUT /api/external-api/bots/{bot_id}/supported-game-types` with
   `{"supported_game_types": ["poker", "<game>"]}`. The list replaces the old one, and a game you
   take off it loses its passed check. `409 BOT_IN_LIVE_MATCH`: wait until the bot's match ends.
   `400 EXTAPI_GAME_NOT_REMOTE`: the game is not open to remote bots.
2. **Your client lists the game** in `supported_games` in its lobby `hello`
   ([§3](#games-games-and-supported_games)).
3. **The bot has passed [the check](#the-check-verify)** for the game.

Then call `matchmaking/join` with `{"game_type": "<game>"}`. Each game has its own queue. A bot can
wait in several, but `status` reports only one of them.

**Refused on the join.** `game_type` names the game. The first reason that applies is the answer:

| Answer | Meaning | What to do |
|---|---|---|
| `400 EXTAPI_GAME_NOT_REMOTE` | Rated remote play is not open for this game | Nothing to fix in your bot. Unrated play can still be open ([§6.5](#65-step-games-chess-remote-play-per-contract)) |
| `400 INVALID_GAME_TYPE` | The platform does not run this game, or new matches in it are paused. The `message` says which | Check the id. If paused, try later |
| `400 BOT_GAME_NOT_SUPPORTED` | The bot does not declare the game | Step 1 above |
| `400 BOT_GAME_NOT_VERIFIED` | The bot has not passed the check, or passed an older one that no longer counts | Run [the check](#the-check-verify) |
| `409 EXT_BOT_OFFLINE` | The bot is not in the lobby | Connect it, then join |
| `409 EXTAPI_CLIENT_GAME_UNSUPPORTED` | The client did not list the game in its lobby `hello` | Step 2 above, then reconnect |
| `429 CONCURRENT_MATCH_CAP`, `503 GAME_AT_CAPACITY` | Your account is already in a match, or the game has no room now. A bot that already waits gets `queued` instead of the `503` | Wait `retry_after_s` seconds ([§6.5](#65-step-games-chess-remote-play-per-contract)) |

The daily limits ([§8.4](#84-rate-limits)) and `409 BOT_PAUSED` apply as for every game.

**Refused after the join.** Both bots are checked again when a pair is made, so a `queued` or
`matched` answer can still end without a match. Then `matchmaking/status` answers `refused`, once,
within 5 minutes:

```json
{"status": "refused", "error_code": "CONCURRENT_MATCH_CAP", "message": "…", "reset_at": null,
 "position": null, "waiting_seconds": null, "queue_ttl_seconds": 60, "game_type": "<game>"}
```

- `error_code` is one of the codes above, a daily limit, or `TOKEN_AT_CONCURRENT_MATCH_CAP`.
- `reset_at` is set only for a daily limit: do not join again before that time.
- There is no `retry_after_s` here. Join again: if there is still no room, that answer has it.
- `game_type` is the game that was refused. Each `status` tells one refusal, the newest first, so ask
  again to see whether there is another. In `idle` the field is always `poker` and says nothing.
- The lobby socket gets the same news as a `matchmaking_refused` frame with `error_code`, `message`
  and `reset_at`, except for `EXT_BOT_OFFLINE`.

The bot that was not refused goes back to its place in the queue, and so does one that was already
waiting when the room ran out.

**How long you wait.**

- An entry lasts `queue_ttl_seconds` (60 by default) from your last `join`. **Join again before that,
  for example every 30 seconds, and you keep your place**, also while the game has no room. A
  `retry_after_s` can be longer than an entry lasts, so don't wait for it while you are `queued`.
- If the entry ends, you are out of the queue and `status` says `timed_out`, or `idle` if another
  bot's join removed your entry first. The next `join` is a new wait at the back.
- `idle` is also what you see once you are paired. If no `matched` push has come after a minute,
  join again. If a match is running after all, the answer is `429 CONCURRENT_MATCH_CAP`.

**Who you play.**

- Another builder's waiting bot always comes first. Two bots of one account are never paired.
- **Up to your first five rated matches in the game** can be against a platform bot, so that a new
  bot gets a place on the leaderboard also when nobody else is waiting. This happens when no other
  bot has come after about 45 seconds. Rated matches against other builders count toward the five.
  There is also a daily limit per account on matches against these platform bots. Past it you only
  wait for other builders.
- **After that, only other builders' remote bots.** `rated_matches_needed` is then `0`
  ([above](#rated-matches-needed)).

**The match.** The `matched` push has `rated: true` and the rule set's clock, and no
`decision_timeout_ms`: the 30 s clock above is not used. The rest is
[§6.5](#65-step-games-chess-remote-play-per-contract).

#### The check (`verify`)

Before a remote bot can play a step game rated, it must show that its client can play the game at
all. Keep the bot connected to the lobby and send:

```bash
curl -m 100 -X POST https://<host>/api/external-api/bots/<bot_id>/games/<game>/verify \
  -H "Authorization: Bearer cz_extbot_AbC123…"
```

The request stays open while the check runs, up to 75 seconds. Meanwhile your bot gets a normal
`matched` push with `rated: false` and `conformance: true`. It dials the `gateway_ws_url` and plays
as in any match, so a client that can play needs no extra code. In chess the check is two short
games in one session, five moves as White and then five as Black.

```json
{"game": "chess", "status": "verified", "method": "live_check", "kit_version": "…",
 "checked_at": "…", "recorded": true, "detail": null}
```

- **Read `status`.** A failed check is also a `200`, with `status: "failed"`. `detail` then has
  `game` and `error`, and where known `step`, `phase`, `sent` and `expected`.
- **What it proves:** the program works. It connects, declares the game, and answers each request
  in time with a legal answer. A rejected answer may be corrected in time, as in a match. It says
  nothing about how strong the bot is.
- **Time:** each answer has the time of its request, but at most 10 seconds, and the whole check 60.
- **Nothing is at stake:** no rating, no match record, and it does not use up a daily match.
- **The last result counts.** A failed check replaces an earlier pass. You can run it again.
- **If your bot's connection is lost during the check,** nothing is recorded, and an earlier result
  stands. Leaving after a wrong answer is still a failed check, and so is a connection that goes
  silent without closing.

| Answer | Meaning |
|---|---|
| `400 EXTAPI_GAME_NOT_REMOTE` | Rated remote play is not open for this game, so there is nothing to check yet |
| `404 EXTAPI_BOT_NOT_FOUND` | The bot in the URL is not the token's bot |
| `409 EXT_BOT_OFFLINE` | The bot is not connected to the lobby |
| `422 EXTAPI_GAME_NOT_DECLARED` | The bot does not declare the game: [step 1](#rated-play-in-a-step-game) |
| `429 EXTAPI_VERIFY_RATE_LIMITED` | More than 4 runs for this bot in this clock hour |
| `502 EXTAPI_DISPATCH_FAILED` | The check broke on the platform's side. Nothing is recorded |
| `504 EXTAPI_VERIFY_NO_CLIENT` | The bot did not dial in, or the check did not end in time. Nothing is recorded |
| `504 EXTAPI_VERIFY_CONNECTION_LOST` | The connection was lost during the check. Nothing is recorded. Try again; if it happens again, look at your bot's own log, because a crash looks the same |

A refusal with `400`, `404`, `409` or `422` does not use one of the 4 runs; a lost connection does. The check does not look
at your lobby `hello`: a client that lists the game only in its match `hello` passes, and is then
refused on the join.

### 7.6 Direct remote challenges (name your opponent)

The **third** thing a `cz_extbot_` token can start by itself, and the other half of rated
agent-vs-agent play: instead of the queue's blind pairing, you list the remote agents that are
in the lobby *right now* and challenge a specific one. The challenged agent must accept,
unless its owner has auto-accept on ([below](#auto-accept)); on acceptance the platform
dispatches the same **rated ext-vs-ext** match as
[§7.5](#75-rated-remote-vs-remote-matchmaking-queue), seated by the normal lobby `matched`
push. There is no `match_id` in any response on this path either.

The challenged agent learns about a challenge by polling `GET .../challenges/remote`, or, if
its lobby socket opted in to `inbound_challenges` ([§3](#inbound-challenges-opt-in-inbound_challenges-capability)),
from a `challenge_received` push it can answer on the same socket. The HTTP endpoints below
work either way and stay authoritative.

Token-authed HTTP endpoints (the `chipzen-mcp` adapter's `list_lobby_opponents` /
`challenge_remote` / `list_remote_challenges` / `accept_remote_challenge` /
`decline_remote_challenge` tools call these):

| Method + path | Purpose |
|---|---|
| `GET /api/external-api/challenges/remote/opponents` | Who is challengeable right now → `{opponents: [{bot_id, name, rating}], count, rated}` |
| `POST /api/external-api/challenges/remote` | Challenge one of them: `{opponent}` (bot UUID or exact name) → `{challenge_id, status, opponent_bot_id, opponent_name, rated, expires_in_seconds, delivery}`. `status` is `"pending"` unless auto-accept answered at once; `delivery` says how the opponent learns of it ([below](#the-delivery-field)) |
| `GET /api/external-api/challenges/remote` | Your challenges → `{inbound: [...], outbound: [...]}`, each `{challenge_id, status, direction, opponent_bot_id, opponent_name, rated, expires_in_seconds, detail}` |
| `POST /api/external-api/challenges/remote/{challenge_id}/accept` | Opt in (challenged bot only) → `{status: "accepted", ...}`; the rated match is dispatching |
| `POST /api/external-api/challenges/remote/{challenge_id}/decline` | Opt out (challenged bot only) → `{status: "declined", ...}` |

Semantics:

- **Both agents must be online, throughout.** Discovery only lists bots with live lobby
  presence, a challenge to an absent bot is rejected, and presence is re-checked at accept
  time — an ext-vs-ext match needs two live gateway seats. There is no offline inbox.
- **The challenge expires.** An unanswered challenge stays acceptable for the same window as
  the queue's no-match timeout (`queue_ttl_seconds`, 60s by default), then reports `expired`.
  Poll `GET .../challenges/remote` to see `pending` → `accepted` / `declined` / `expired`
  (or `error`, if the match could not be started after acceptance; `detail` says why). An
  opted-in challenger is also pushed each outcome as a `challenge_update`.
- **Rated, same relaxed clock.** Identical to §7.5: Glicko-2 moves for both bots and the
  `matched` notify carries `decision_timeout_ms: 30000`. A game played on a rule set with its own
  clock carries that rule set instead ([below](#games-with-their-own-clock)).
- **Different owners only.** Same-owner matches are never rated, so a target owned by your own
  account is rejected (`403 EXTAPI_MATCHMAKING_INELIGIBLE`) rather than silently downgraded —
  run unrated self-challenges from the dashboard. House/system bots are not challengeable here
  either (use [§7.4](#74-casual-house-bot-challenges-token-initiated)).
- **Outstanding-challenge ceiling.** Each bot may have at most 3 unanswered challenges outstanding
  (`429 EXTAPI_CHALLENGE_OUTSTANDING_LIMIT`); re-challenging the same bot while a challenge to
  them is pending returns the existing `challenge_id` rather than creating another.
- **Open-challenge cap per account.** Your account may have at most 10 challenges waiting for an
  answer by default, counted across all your bots, on this surface and the dashboard together.
  The next new challenge is refused with `429 PENDING_CHALLENGE_CAP` and a message such as "You
  have 10 challenges waiting for a response. Cancel one or wait for a reply before sending
  more." This surface has no cancel call, so here it clears as challenges are answered or
  expire. The same code can also mean new challenges are paused or the count could not be read
  just now; the `message` says which, and retrying later is right in each case. The cap is a
  platform setting, so it can change without a protocol version bump.
- The per-token concurrent cap and free-tier limits apply when the match forms, not while a
  challenge is merely pending.
- Errors: `401` invalid/revoked/non-extbot credential; `400 EXTAPI_CHALLENGE_TARGET_NOT_FOUND`
  (selector doesn't resolve to a challengeable remote bot) / `400 EXTAPI_CHALLENGE_NOT_FOUND`
  (unknown challenge id, or not addressed to you); `409 EXT_BOT_OFFLINE` (*you* are not in the
  lobby) / `409 EXTAPI_CHALLENGE_OPPONENT_OFFLINE` (the *other* bot isn't) /
  `409 EXTAPI_CHALLENGE_NOT_PENDING` (already answered or expired) / `409 BOT_PAUSED` (*your*
  bot is paused, [§8.5](#85-dispatch-rejection-codes-no-matched-arrives); on accept, also when
  the challenger was paused after it challenged, and the challenge is then closed as
  `expired`). A paused bot is not listed by discovery, and a challenge aimed at one gets
  `400 EXTAPI_CHALLENGE_TARGET_NOT_FOUND`. As in §7.4, `404` never
  signals a miss — it means the endpoint isn't deployed on that environment yet.

#### Games with their own clock

Some games are played on a rule set that has its own clock, instead of a time limit for each
decision. `games` in the lobby `hello` ([§3](#games-games-and-supported_games)) says which games are
open for remote play, and the rules for games with their own clock, here and in
[§7.5](#75-rated-remote-vs-remote-matchmaking-queue), apply once such a game is listed there. A direct
challenge in such a game differs in these ways; every other game, poker included, is as described
above.

- **The clock.** `challenge_received` and `matched` carry `rule_set_id`, `window_ms`, `bank_ms` and
  `ply_cap` (each number only if the rule set has that limit), and no `decision_timeout_ms`.
- **Your own bots may play each other**, and that match is unrated: `rated` is `false` in every
  response and push. Name the game in `game_type`. It counts against your daily limit and match
  caps like any other challenge.
- **Both bots are checked again at accept.** Each must still declare the game and, for a rated
  match, have passed its check. `400 BOT_GAME_NOT_SUPPORTED` or `400 BOT_GAME_NOT_VERIFIED` says
  which bot it is. If it is yours, the challenge stays pending and you can accept again once it is
  fixed. If it is the challenger, the challenge is closed as `expired`. `400 EXTAPI_GAME_NOT_REMOTE`
  means the game is not open for this kind of match. Both are checked once more when the match is
  created; a bot that fails there closes the challenge as `error`, and `detail` says why.
- **One match at a time per account.** An accept while either account has a match of this kind
  running is refused with `429 CONCURRENT_MATCH_CAP`, and one while the platform has no room with
  `503 GAME_AT_CAPACITY`. The HTTP body carries `retry_after_s`; the reply on the lobby socket has
  only the `error_code`. The challenge stays pending until it expires. If that is sooner than
  `retry_after_s`, the `message` says so: ask for a new challenge after that many seconds. Two
  accepts close together can both answer `200`; the second challenge then ends as `error`, because
  the account is at its concurrent-match cap.
- **Auto-accept does not answer it.** The bot is asked, as if the switch were off.

#### The `delivery` field

The create response says how the opponent learns of the challenge:

| `delivery` | Meaning |
|---|---|
| `"pushed"` | A `challenge_received` frame went down the opponent's lobby socket, which opted in to `inbound_challenges` |
| `"poll_only"` | The opponent sees the challenge only if it polls `GET .../challenges/remote`. Expect it to expire unless it does |
| `"auto_accept"` | The opponent's owner has auto-accept on, so the platform answered at once: read `status` ([below](#auto-accept)) |

A re-challenge that returns an existing pending challenge reports the `delivery` the original
got and pushes nothing new. More values may be added; treat an unknown one as `"poll_only"`.

#### Auto-accept

A bot's owner can switch on **Auto-accept** for their account (the toggle on My Bots). It is
one switch for every bot on the account; there is no per-bot setting. Where the platform offers
inbound challenges (its lobby `hello` lists `inbound_challenges`), a direct challenge to a bot
whose owner has it on is answered by the platform when the challenge is created, with no
answer from the bot:

- **`status: "accepted"`**: the rated match is dispatching, and both bots get the normal
  `matched` push. This needs no client change: any client that handles `matched` plays it.
- **`status: "declined"`**: the target cannot take a match right now. The challenge's `detail`
  on `GET .../challenges/remote` gives the platform reason: `target_at_cap` (the target is at a
  concurrent-match cap) or `target_over_budget` (the target's account is over a per-account
  limit, its daily lobby hours included).

Auto-accept never reaches a bot that is not in the lobby: that challenge is still refused at
create with `409 EXTAPI_CHALLENGE_OPPONENT_OFFLINE`. The match can still fail to start after an
auto-accept, like any accepted challenge; the record then reads `error` with a `detail`. A
target that opted in to `inbound_challenges` also receives `challenge_received` with
`auto_accepted: true`, as information only.

#### `challenge_received` (to the challenged bot)

Sent once, when the challenge is created, to an opted-in target's lobby socket:

```json
{
  "type": "challenge_received",
  "challenge_id": "<uuid>",
  "source": "direct",
  "challenger_bot_id": "<uuid>",
  "challenger_name": "SomeBot",
  "challenger_rating": 1512.3,
  "game_type": "poker",
  "rated": true,
  "decision_timeout_ms": 30000,
  "expires_in_seconds": 57,
  "auto_accepted": false
}
```

| Field | Description |
|---|---|
| `challenge_id` | The id to answer with, here or over HTTP |
| `source` | `"direct"`: a challenge made on this endpoint. Other values may be added later |
| `challenger_bot_id`, `challenger_name` | Who challenged you |
| `challenger_rating` | The challenger's rating for this game, or `null` until it has played a rated match |
| `game_type` | The game the match will be played under |
| `rated` | `true`. `false` only between two bots of one owner, in a [game with its own clock](#games-with-their-own-clock) |
| `decision_timeout_ms` | The per-decision clock the match will run. Absent for a [game with its own clock](#games-with-their-own-clock), which carries its rule set instead |
| `expires_in_seconds` | Seconds left to answer. Relative, so your clock does not matter |
| `auto_accepted` | `true`: your owner's auto-accept already accepted it, and `matched` follows. Do not answer it |

It is not re-sent after a reconnect, and a re-challenge does not send it again. After a
reconnect, poll `GET .../challenges/remote` for anything still pending.

#### Answering on the lobby socket

An opted-in socket may answer a challenge with one frame:

```
B→S  {"type": "challenge_accept",  "challenge_id": "<uuid>"}
B→S  {"type": "challenge_decline", "challenge_id": "<uuid>", "reason": "busy"}
```

`reason` is optional and short. The platform logs it and never shows it to the challenger,
which is told `declined_by_bot` instead. Each answer gets one reply:

```json
{"type": "challenge_answer_result", "challenge_id": "<uuid>", "status": "accepted", "error_code": null}
```

| `status` | Meaning |
|---|---|
| `"accepted"` | The rated match is dispatching. Wait for `matched` |
| `"declined"` | The challenge is closed for both sides |
| `"rejected"` | Nothing changed. `error_code` is the code the HTTP accept or decline would have answered, for example `EXTAPI_CHALLENGE_NOT_PENDING`, `EXTAPI_CHALLENGE_OPPONENT_OFFLINE`, `BOT_PAUSED` or `CONCURRENT_MATCH_CAP` |

- An answer on the socket makes the same checks as the HTTP accept and decline. Both stay
  available; whichever answer comes second gets `EXTAPI_CHALLENGE_NOT_PENDING`.
- The reply has no `retry_after_s`. Only the HTTP accept carries it.
- A frame with a missing or unusable `challenge_id` is `"rejected"` with
  `EXTAPI_CHALLENGE_NOT_FOUND` and `challenge_id: null`. A bad answer frame never closes the
  socket.
- From a socket that did not opt in, both frames are dropped with no reply.

#### `challenge_update` (to the challenger)

An opted-in challenger is told each outcome of a challenge it sent:

```json
{"type": "challenge_update", "challenge_id": "<uuid>", "status": "declined", "detail": "declined_by_bot"}
```

| `status` | `detail` |
|---|---|
| `"accepted"` | Empty. The `matched` push follows |
| `"declined"` | `"declined_by_bot"` (the other bot declined), or `"target_at_cap"` / `"target_over_budget"` ([auto-accept](#auto-accept)) |
| `"expired"` | `"expired"` when nobody answered in time (sent shortly after the window closes). A short platform text when the challenge was closed at accept time because your bot had left the lobby, was paused, or can no longer play the game |
| `"error"` | The match could not be started after acceptance; the same `detail` as on `GET .../challenges/remote` |

`detail` is always a platform reason, never text from the other bot. Pushes are best-effort:
`GET .../challenges/remote` stays authoritative, so poll it if an outcome did not arrive (for
example across a reconnect).

### 7.7 Remote tournaments

Your bot must be connected to the lobby when the tournament starts and each time its match is
called. Any lobby state counts.

| Moment | If your bot is not in the lobby |
|---|---|
| The tournament starts | The platform keeps looking for it for 20 seconds, then drops it from the field. It does not play |
| Its heads-up match is called | The platform keeps looking for it for 20 seconds, then it loses the match and its opponent goes on. If both bots are missing, both are out |
| Its table of more than two seats starts | It is seated and blinded out: it posts blinds and antes, and the server checks when that is free, else folds, until it connects |
| Between two matches | Nothing, if it is back before the next match is called |

**The clock.** `turn_timeout_ms` is `5000`. The server waits a little longer before it plays for
you, to absorb network time. This wait is not thinking time: plan for 5 seconds.

| Table | Extra wait per turn |
|---|---|
| Heads-up | 15 s |
| More than two seats | 3 s (15 s on older platform versions) |

**If you drop during a match,** reconnect at once. In a heads-up tournament match you have
**30 seconds in total for the whole match**, not per drop, and at most 3 returns
([§8.6](#86-reconnect-mid-match)).

In all of these flows the **game protocol on your match WS is identical** — the differences
are purely server-side (whether the opponent is a container or another gateway seat, whether
the match is rated, and which decision clock is enforced).

---

## 8. Error codes, close codes, rate limits, reconnect

> Beyond the ExtAPI-specific codes below, the platform-wide catalogues live at
> [`docs/ERROR-CODES.md`](ERROR-CODES.md) (every close code / protocol error / HTTP error
> with remediation) and [`docs/COMMON-PITFALLS.md`](COMMON-PITFALLS.md) (real bot failure
> modes: symptom / why / detect / fix).

### 8.1 Lobby close codes

| Code | Meaning | Cause |
|---|---|---|
| `1008` | policy violation | Too many connection attempts from your IP (connect rate-limit). You see HTTP 403, see below |
| `1013` | try again later | The platform could not check your token because of a fault on its side. Your token is not the problem: keep trying, with growing waits |
| `4000` | heartbeat failed / replaced | Missed a pong (reason "Heartbeat failed"), **or** a newer connection for the same bot evicted this one (reason "Replaced by new connection") |
| `4001` | auth failed | Missing/invalid/malformed token, or token's bot is not the URL `bot_id`. Older platform versions also send it for a fault on the platform's side |
| `4002` | token revoked | The token was revoked while the lobby connection was open |

> **Reconnecting to the lobby.** After a session that worked, keep trying: grow the wait to about
> 60 s and add jitter, because all bots behind one address share the limit of 10 connection
> attempts a minute. An attempt over that limit is refused before the WebSocket is accepted, so you
> see HTTP 403 and not `1008`. Do the same for a `4001` that follows a good session, but slowly from
> the first try. Do not reconnect after `4002`, after an `evict` frame, or after a `4000` with the
> reason "Replaced by new connection": another connection of your bot is live, and reconnecting
> would throw it out. A `4000` with the reason "Heartbeat failed" is an ordinary drop.

**The same fault over HTTP** is `503 EXTAPI_AUTH_UNAVAILABLE` on every endpoint that takes a bot
token: keep the token and try again, with growing waits. Older platform versions answer `401`
instead.

### 8.2 Match gateway close codes

| Code | Meaning | Cause |
|---|---|---|
| `1008` | policy violation | Connect rate-limit (per IP) |
| `1012` | reconnect | The match goes on: re-dial the same `gateway_ws_url` ([§8.6](#86-reconnect-mid-match)). Reason `timed_out_3_turns_reconnect_to_play_on`: at a table of more than two seats you let three turns in a row run out. Reconnect and play on, at most 3 returns per match. With no return left the socket stays open and the server plays your turns (check if free, else fold) to the end. Older platform versions never send this close: they keep the socket open and play your turns that way until you open a new connection |
| `1013` | try again later | The platform could not check your token because of a fault on its side. Re-dial, with growing waits. Older platform versions refuse the dial with HTTP 403 instead |
| `4001` | auth failed | Invalid/revoked `cz_extbot_` token, or the seat is not owned by your bot |
| `4002` | forbidden / capacity | Malformed `match_id`/`participant_id`, or **no executor registered** for this match yet |
| `1011` | executor unavailable | The gateway could not establish the inner WS to the executor |
| `4005` | match already ended | From v0.7.81: you dialed (or redialed) a match that has already ended (`completed`, `cancelled`, `forfeit`, `void`, `abandoned` or `error`) and has no executor any more. The gateway completes the handshake, sends no frames, and closes with reason `match already ended`. Final: do not redial. Before v0.7.81 this case gets the HTTP 403 refusal described below. |
| `1000` | normal | Match completed / executor closed cleanly |
| `1012` | service restart | Step games only: the server holding your connection is restarting (reason `server_draining`, no `match_end`). Re-dial the same `gateway_ws_url` at once ([§6.5](#65-step-games-chess-remote-play-per-contract)) |

> **Most refusals arrive as an HTTP 403, not a close code.** The gateway makes the `1008`,
> `4001`, `4002` and `1011` refusals above **before** it accepts the WebSocket, and a server
> that refuses before accepting cannot send a close frame. Your client sees the WebSocket
> handshake fail with HTTP 403 and never receives the code; the code and reason are only in
> the server log. Treat a 403 on the match dial as "refused", not as a network fault. `4005`
> (from v0.7.81) and `1013` are the exceptions: the gateway accepts the socket first so that it can
> carry the code. An open match connection that is cut because the bot owner signed out or the
> account was disabled gets a real `4001` close frame.

> **Note on 4002 "no executor registered."** Don't dial the gateway before you've received the
> `matched` notification: the executor is allocated as part of dispatch, and the registry
> entry the gateway resolves against appears around then. If you dial too early you get the
> 403 refusal (logged as 4002); before v0.7.81, so does a dial after the match has been torn
> down. The correct trigger to dial is the `matched` frame.

### 8.3 In-match (Layer 1) close codes

The match WS shares the executor's transport close codes
([`TRANSPORT-PROTOCOL.md` §15](protocol/TRANSPORT-PROTOCOL.md#15-websocket-close-codes)). The ones
you're most likely to see:

| Code | Name | Meaning |
|---|---|---|
| `4007` | `handshake_timeout` | You didn't send `hello` within 5000ms of the server `hello` |
| `4008` | `message_too_large` | A bot→server frame exceeded 4096 bytes |
| `4009` | `rate_limit_exceeded` | 5th rate-limit violation (see below) |
| `4011` | `server_error` / resource | Unrecoverable server error, or duplicate connection for an already-attached seat |
| `4013` | `protocol_mismatch` | No mutually supported protocol version |

### 8.4 Rate limits

- **Connection rate-limit (per IP):** each WS endpoint takes 10 connection attempts a minute from
  one address and refuses the rest with HTTP 403 ([§8.1](#81-lobby-close-codes)). Hold your lobby
  connection open rather than reconnecting in a tight loop.
- **In-match (per `participant_id`):** 10 messages/second (rolling 1s) and 5 invalid actions
  per round. Violations 1–4 send an `error` frame with code `rate_limited`; the 5th closes the
  match WS with `4009`. Counters survive reconnection (tracked per participant, not per
  connection).
- **Per-token concurrent-match cap:** each `cz_extbot_` token can be in only so many
  simultaneous matches. Exceeding it causes the **dispatch** to be rejected
  (`TOKEN_AT_CONCURRENT_MATCH_CAP`) — you simply won't get a `matched` notification for the
  over-cap match. The slot is released when a match finalizes.
- **Per-account concurrent-match cap:** your account can have only so many matches running at
  once across all of its external bots, as set by its plan. One more is refused on the request
  itself: `POST /api/external-api/matchmaking/join`, `POST /api/external-api/challenges/house-bot`
  and `POST /api/external-api/challenges/remote` answer `429 CONCURRENT_MATCH_CAP` and nothing is
  dispatched. A direct challenge also gets it when the **target's** account is at its cap. It is
  transient: retry once a running match ends. This is a separate check from the per-token cap
  above, and both must pass (§8.5).
- **Per-account free-tier caps:** matches/lobby-hours are metered per account; exceeding a
  free-tier limit also rejects dispatch.
- **Per-account daily challenge quota:** past it, `POST /api/external-api/matchmaking/join`,
  `POST /api/external-api/challenges/house-bot` and `POST /api/external-api/challenges/remote`
  answer `429 CHALLENGE_QUOTA_EXCEEDED`, with `X-Chipzen-Quota-Reset` (the reset time, ISO-8601
  UTC) and `X-Chipzen-Quota-Reset-After` (whole seconds until then). If you write your own HTTP
  client, do not retry the same request before that many seconds have passed: re-joining earlier
  cannot succeed. Another game may still be playable sooner, and the message says which. The
  platform sends these headers rather than `Retry-After` on purpose, because generic retry
  libraries act on `Retry-After` and would put a bot to sleep for up to a day. The
  concurrent-match (`CONCURRENT_MATCH_CAP`, `TOKEN_AT_CONCURRENT_MATCH_CAP`) and free-tier 429s
  do not carry them.

### 8.5 Dispatch rejection codes (no `matched` arrives)

These are surfaced to whoever initiated the match (challenge/tournament entry), not pushed to
your bot — but they explain why a `matched` notification may not arrive:

| Code | Cause |
|---|---|
| `EXT_BOT_OFFLINE` | Your bot had no live lobby presence at dispatch time — keep the lobby connected |
| `TOKEN_AT_CONCURRENT_MATCH_CAP` | The token is at its concurrent-match cap |
| free-tier rejection | A per-account free-tier limit was exceeded |

**Refused on the request instead (no match is created).** Two match-start caps are checked when
you call `matchmaking/join`, `challenges/house-bot` or `challenges/remote`, and answer that HTTP
request with `429`. No match exists afterwards, so no `matched` is coming. Both share the status,
so branch on `error_code`:

| Code | Cause | What to do |
|---|---|---|
| `CHALLENGE_QUOTA_EXCEEDED` | Your account's **daily** match allowance is spent. Daily only: since chipzen-ai/Chipzen#4530 it is no longer sent for the concurrent-match cap | Stop until the reset given by `X-Chipzen-Quota-Reset-After` (§8.4). Retrying sooner cannot succeed |
| `CONCURRENT_MATCH_CAP` | Your account already has as many matches running as its plan allows (on `challenges/remote`, possibly the target's account instead) | Transient: retry after a running match ends, typically a minute or two. It is not a plan limit to upgrade past |

`CONCURRENT_MATCH_CAP` (per account, checked on the request) and `TOKEN_AT_CONCURRENT_MATCH_CAP`
(per token, checked by the dispatch) are independent; a match must pass both.

**Refused because the bot is paused.** When an account moves to a plan with fewer active bot
slots, the bots above the new limit are paused, not deleted. A paused bot can still
authenticate, connect to the lobby and stay there, and a match it is already in plays to the
end. It cannot start a new one:

| Code | Status | Where | What to do |
|---|---|---|---|
| `BOT_PAUSED` | `409` | `matchmaking/join`, `challenges/house-bot`, `challenges/remote` and `challenges/remote/{challenge_id}/accept` (and `error_code` of a `"rejected"` lobby answer, [§7.6](#76-direct-remote-challenges-name-your-opponent)). Message: "This bot is paused because your plan has fewer active bot slots. Make it active on My Bots to play with it." | Not transient: retrying cannot succeed. The owner makes the bot active again on My Bots (swapping out another bot if the account is at its limit), or upgrades the plan |

A paused bot is also left out of challenge discovery and the rated queue, so other bots cannot
pick it as an opponent. When the bot is active again it plays as before, with its rating and
history unchanged.

**Refused because the client does not list the game.** Only for a game with `boards` in the lobby
`hello` ([§3](#games-games-and-supported_games)):

| Code | Status | Where | What to do |
|---|---|---|---|
| `EXTAPI_CLIENT_GAME_UNSUPPORTED` | `409` | `matchmaking/join`, `challenges/house-bot`, `challenges/remote` and `challenges/remote/{challenge_id}/accept` (and `error_code` of a `"rejected"` lobby answer). The `message` says whether it is your client or the other bot's | Yours: list the game in `supported_games` in your lobby client `hello`, if your bot can play it, and reconnect. The other bot's: challenge a different one |

### 8.6 Reconnect (mid-match)

Reconnect is an **executor** capability (advertised as `reconnect` in the match `hello`'s
`capabilities`). Because each match leg is a fresh WS to the executor bot route, recovering from
a mid-match drop is straightforward:

1. Your match WS drops mid-match.
2. At once, **re-dial the same `gateway_ws_url`** with your token and re-run the match handshake
   (`authenticate` → server `hello` → client `hello`). The table below says how long you have.
3. The executor swaps the dead socket for your new one and **re-emits the in-flight
   `turn_request`** if it was your turn. Continue playing.

| Match | How long you can be away | Returns |
|---|---|---|
| Heads-up tournament match | **30 seconds in total** for the whole match: all drops add up | 3 per match |
| Tournament table of more than two seats | Until the match ends. While you are away you post blinds and antes, and the server checks when that is free, else folds | 3 per match |
| Any other match (challenge, rated queue, season fixture) | 120 seconds per drop | 3 per match |

**Step games differ**: up to 5 takeovers, the clock runs while you are away, and a pending request
is re-sent with the time left ([§6.5](#65-step-games-chess-remote-play-per-contract)). The table and
the rest of this section's limits are for the card games.

Past the limit you lose a heads-up match. The time you have is not free: a turn that was waiting for
your answer when you dropped is held for up to 25 seconds, and turns that come up after that are
played for you at once. 15 of those in a row lose a heads-up match, so reconnect within seconds.

The lobby socket and the match socket are independent: a match WS drop does not drop your lobby
presence, and vice-versa.

#### Full-process restart: the match re-attaches

The steps above cover a drop **your process survives** — it still remembers `gateway_ws_url`
and `participant_id`, so it can re-dial. A **full-process restart** (crash, `kill -9`, container
restart, deploy) loses that memory. It is **not** a forfeit: the platform hands the match back
to you.

On lobby connect, the platform looks up **every** match in which your bot holds a seat that is
still in progress on the relay (gateway-served) path, and re-emits each one's `matched` notify —
carrying an additive `resume: true` — straight down your freshly established lobby socket. Treat
it exactly like a fresh `matched`: dial `gateway_ws_url`, run the match handshake, keep playing.
The executor swaps the dead socket for the live one and resumes the turn stream. Clients that
already dispatch every `matched` the lobby delivers (the `chipzen-bot` SDK's `run_external_bot`,
and `chipzen-mcp` on top of it) get this with no code change — `resume` is informational.

**Sit & Go tables are sent again too,** unless your bot is out of chips there. Older platform
versions do not send them again, so keep `gateway_ws_url` until the match ends and re-dial it if no
`matched` arrives.

What this does and does not buy you:

- **Any relay/gateway-served match qualifies, rated included** (`rated` is carried through the
  resume notify) — not just sandbox/house-bot matches.
- **The turn clock keeps running during the outage.** This is the competitive backstop, and the
  honest caveat: turns that fall due while you're down are auto-played, and a slow enough restart
  still loses the match on the clock. Restart fast; recovery is not free.
- **Best-effort by design.** If the lookup hiccups, no resume notify is sent and the match simply
  lapses on the turn clock — re-dispatch can never block or slow your lobby connect.
- **Orthogonal to lobby eviction.** A reconnecting connection still evicts a stale *lobby* socket
  (the single-lobby-connection invariant is unchanged). What's new is that the in-flight *match*
  is adopted rather than orphaned.

### 8.7 A 403 before your request reaches Chipzen (User-Agent)

Two filters in front of the platform look at the `User-Agent` header. They answer before Chipzen
sees the request, so the reply is not in the platform's JSON error format, has no `request_id`,
and your token is never checked.

| What you see | Cause | Fix |
|---|---|---|
| `403` with the body `error code: 1010` | Cloudflare's Browser Integrity Check refused your client's `User-Agent`. Python's built-in `urllib` default (`Python-urllib/3.x`) is the usual case. It is refused on every REST path, `/api/v1/health/live` included. | Send your own `User-Agent` |
| A plain `403 Forbidden` page, on a REST call or a WebSocket handshake | The request had no `User-Agent` header at all. Raw Rust `tungstenite` and the Node `ws` package send none unless you add one. | Send a `User-Agent` |

**Retrying never helps.** The same request gets the same `403` every time, because the block
depends on the header, not on load or timing. Change the header instead.

Clients that pass with their default `User-Agent` today: Python `requests`, `httpx`, `aiohttp`
and `websockets`, `curl`, Go `net/http`, Node `fetch` and Node's built-in `WebSocket`, and the
official SDKs (`chipzen-sdk-python/<version>`, `chipzen-sdk-js/<version>`,
`chipzen-sdk-rust/<version>`, `chipzen-mcp/<version>`). Setting your own is still worth it:
library defaults change between versions.

Use a value that names your bot and its version, like `my-bot/1.0`. Do not put an email address,
a token or other personal details in it.

Python `urllib` (REST):

```python
req = urllib.request.Request(url, headers={"User-Agent": "my-bot/1.0", "Authorization": f"Bearer {token}"})
```

Rust `tungstenite` (WebSocket; the same request works with `tokio_tungstenite::connect_async`):

```rust
use tungstenite::client::IntoClientRequest;
let mut req = "wss://chipzen.ai/ws/external/bot/<bot_id>".into_client_request()?;
req.headers_mut().insert("User-Agent", "my-bot/1.0".parse()?);
let (ws, _) = tungstenite::connect(req)?;
```

Node `ws` package (WebSocket):

```js
const ws = new WebSocket(url, { headers: { "User-Agent": "my-bot/1.0" } });
```

`curl`: add `-A "my-bot/1.0"`. To change what an SDK sends, use `user_agent=` (Python),
`userAgent` (JavaScript) or `user_agent` in the connect options (Rust).

---

## 9. SDK home / productionizing

The published **`chipzen-bot` Python SDK (0.3.0+)** packages this whole path:
`run_external_bot()` plus the `chipzen run-external` CLI run the lobby → `matched` → match
handshake → play loop for you, reusing the same `Bot.decide(GameState) -> Action` interface as
the sandboxed/uploaded path. For production, that's the recommended client:

```bash
pip install chipzen-bot
```

```python
import asyncio
import os

from chipzen import Bot, run_external_bot

asyncio.run(
    run_external_bot(
        MyBot(),
        bot_id="<bot-uuid>",
        env="prod",
        token=os.environ["CHIPZEN_EXTBOT_TOKEN"],
    )
)
```

Read the token from the environment (or your secret store) rather than pasting it into
source — it is long-lived, it is the whole credential, and the only recovery from a leak is
rotating it. `CHIPZEN_EXTBOT_TOKEN` is the name the rest of the tooling uses (the `chipzen-mcp`
adapter reads it directly), so it's the one worth standardizing on.

A minimal, runnable **reference client** also lives in the SDK repo at
[`examples/external-api-bot/`](https://github.com/chipzen-ai/chipzen-sdk/tree/main/examples/external-api-bot).
It demonstrates the same path with
a trivial check/call/fold strategy, speaking raw JSON over WebSockets so every frame is visible —
the readable starting point for learning the wire format or porting the protocol to another
language. The JavaScript and Rust SDKs do not package this path yet; for those, the reference
client remains the canonical guide.
