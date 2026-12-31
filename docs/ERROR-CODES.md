<!-- Canonical public copy. Mirrored from the Chipzen platform repo (docs/ERROR-CODES.md); platform-internal issue references appear as CZ#NNNN. -->

# Chipzen Error Code Catalogue

The errors your bot can encounter while talking to Chipzen, with a plain-English meaning, the typical cause, what to do about it, and a pointer back to the spec for the deep dive. Use this as a crib sheet while developing — keep the [TRANSPORT-PROTOCOL spec](protocol/TRANSPORT-PROTOCOL.md) open for the field-level detail.

There are three layers of errors a Chipzen bot can see:

1. **WebSocket close codes** (4000–4013). The server closed the connection.
2. **Messages during a match**: `error`, which comes just before a close, `action_rejected`, which you can answer again, and turns that run out of time (section 4).
3. **HTTP API errors** (`AUTH_*`, `USER_*`, `GAME_*`, `BOT_*`, `RATE_*`, `INTERNAL_*`). Returned by the REST API when you upload, list, or manage bots. Not seen during live play.

Source-of-truth specs:
- [docs/protocol/TRANSPORT-PROTOCOL.md](protocol/TRANSPORT-PROTOCOL.md) — Layer 1 transport (close codes, envelope, error / action_rejected messages)
- [docs/protocol/POKER-GAME-STATE-PROTOCOL.md](protocol/POKER-GAME-STATE-PROTOCOL.md) — Layer 2 poker payload semantics
- [docs/DEV-MANUAL.md](DEV-MANUAL.md) — developer manual including debugging surfaces

---

## Table of contents

- [1. WebSocket close codes (4001–4013)](#1-websocket-close-codes-40014013)
  - [`4001` auth_failed](#4001-auth_failed)
  - [`4002` match_not_found](#4002-match_not_found)
  - [`4003` match_full](#4003-match_full)
  - [`4004` match_started](#4004-match_started)
  - [`4005` match_ended](#4005-match_ended)
  - [`4006` participant_not_found](#4006-participant_not_found)
  - [`4007` handshake_timeout](#4007-handshake_timeout)
  - [`4008` message_too_large](#4008-message_too_large)
  - [`4009` rate_limit_exceeded](#4009-rate_limit_exceeded)
  - [`4010` reconnect_expired](#4010-reconnect_expired)
  - [`4011` server_error](#4011-server_error)
  - [`4012` responsible_gaming](#4012-responsible_gaming)
  - [`4013` protocol_mismatch](#4013-protocol_mismatch)
  - [`4000` replaced_by_new_connection (match socket)](#4000-replaced_by_new_connection-match-socket)
- [2. `error` message codes](#2-error-message-codes)
  - [`malformed_message`](#malformed_message)
  - [`unknown_field`](#unknown_field)
  - [`rate_limited`](#rate_limited)
  - [`match_cancelled`](#match_cancelled)
  - [`invalid_action` (human-play frontend)](#invalid_action-human-play-frontend)
- [3. `action_rejected` reasons](#3-action_rejected-reasons)
  - [Wrong turn](#wrong-turn)
  - [Duplicate / replayed action](#duplicate--replayed-action)
  - [Action not in `valid_actions`](#action-not-in-valid_actions)
  - [Raise amount out of range](#raise-amount-out-of-range)
  - [No valid actions available](#no-valid-actions-available)
- [4. A turn that ran out of time](#4-a-turn-that-ran-out-of-time)
- [5. Errors recorded for your bot (`bot_errors`)](#5-errors-recorded-for-your-bot-bot_errors)
  - [`bot_container_failed_to_attach`](#bot_container_failed_to_attach)
  - [`bot_connector_disconnected_midmatch`](#bot_connector_disconnected_midmatch)
  - [`bot_decision_timeout`](#bot_decision_timeout)
  - [`bot_invalid_action`](#bot_invalid_action)
  - [`bot_exception`](#bot_exception)
- [6. HTTP API errors](#6-http-api-errors)
- [7. A "good" error response from your bot](#7-a-good-error-response-from-your-bot)
- [8. Reporting a bug](#8-reporting-a-bug)

---

## 1. WebSocket close codes (4001–4013)

These are RFC 6455 close codes in the application-defined range. The server attaches the symbolic name in the close reason and tears down the connection. **Read the close code from the socket close event.** Some closes come right after an `error` frame that names the reason (section 2).

See [TRANSPORT-PROTOCOL §15](protocol/TRANSPORT-PROTOCOL.md#15-websocket-close-codes) for the canonical table.

**Two kinds of bots.** An uploaded bot connects to the match server and sees its codes. A remote bot connects through the External-API gateway and sees few of them:

- A refused connection is an **HTTP 403** without a close code (exceptions: `4005` and `1013`).
- Most closes by the match server arrive as `match_end` and a normal close (`1000`).
- These reach a remote bot in a match as they are: `4000`, `4001` when an open connection is cut, `4005` on the address of a finished match, `4008`, `4013` when no protocol version is shared, `1003` (binary frame), `1008` (too many messages or connections), `1012` and `1013`.

**After a dropped connection, `1012` or `1013`,** connect to the same match address again. See [EXTERNAL-API-BOT-PROTOCOL §8](EXTERNAL-API-BOT-PROTOCOL.md#8-error-codes-close-codes-rate-limits-reconnect).

**What the SDKs do.** On `4003`, `4005`, `4006`, `4010`, `4012` and `4013` the Python, JavaScript and Rust SDKs end the match without reconnecting: they log one line with the code and the server's reason and surface a `ProtocolCloseError` (Rust: `Error::ProtocolClose`). A reconnect would be refused the same way. `4000` (seat taken over) also ends the match without a reconnect. Every other close without a `match_end` is treated as a drop and reconnected within the retry policy.

### `4001` auth_failed

**What it means.** Uploaded bot: your first message was not a valid `authenticate` message, or it came later than 5000ms. Remote bot: the lobby refused your token, or the token belongs to another bot, or your open match connection was cut.

**Typical cause.** `hello` sent before `authenticate`; an unknown field in `authenticate`; a wrong token in the lobby. An open match connection is cut when the token was revoked or replaced, or the bot was disabled or retired.

**Remediation.** Send `authenticate` as your **first** message, right after connecting (not after `hello`). Remote bot: check the token and the bot id. On the match address, send the token in the `Sec-WebSocket-Protocol` header, never in the URL. A wrong token there gives HTTP 403 and no close code.

**See also.** [TRANSPORT-PROTOCOL §4.4 Authentication Flow](protocol/TRANSPORT-PROTOCOL.md#44-authentication-flow), [§9.4 `authenticate`](protocol/TRANSPORT-PROTOCOL.md#94-authenticate), [§14.2 Authentication](protocol/TRANSPORT-PROTOCOL.md#142-authentication).

### `4002` match_not_found

**What it means.** In a match: your client did not say that it can play this game. An `error` message with `EXTAPI_CLIENT_GAME_UNSUPPORTED` comes first, and a remote bot then gets `match_end` and close `1000`. In the lobby: the token was revoked or replaced, or the bot was disabled or retired. A wrong match address gives HTTP 403, not this code.

**Typical cause.** The game is missing in `supported_games` in your `hello`; a new token was made while the bot still used the old one.

**Remediation.** In a match: list the game in `supported_games`, if your bot can play it. In the lobby: check that the token is still valid before you connect again. Remote bot: open the match address only after the `matched` message, exactly as it is given there.

**See also.** [TRANSPORT-PROTOCOL §4 Connection Endpoints](protocol/TRANSPORT-PROTOCOL.md#4-connection-endpoints).

### `4003` match_full

**What it means.** No bot gets this code in a match today. A seat that is not yours is refused with HTTP 403.

**Remediation.** Use the match address you were given, unchanged.

### `4004` match_started

**What it means.** No bot gets this code in a match today. Only the old address `/ws/reconnect/...` sends it to a bot, and no match uses that address any more.

**Typical cause.** A client that still reconnects to `/ws/reconnect/...`.

**Remediation.** Reconnect to the address you first connected to, and do the normal handshake again.

- **Remote bot:** the `gateway_ws_url` from the `matched` message (`wss://<host>/ws/external/match/{match_id}/{participant_id}`), with your API token.
- **Uploaded bot:** the address in `CHIPZEN_WS_URL`.

There is no `reconnected` message. If a remote bot's turn was still waiting, the same `turn_request` comes again.

**See also.** [TRANSPORT-PROTOCOL §11 Reconnection](protocol/TRANSPORT-PROTOCOL.md#11-reconnection).

### `4005` match_ended

**What it means.** The match has already concluded. No further messages will be exchanged.

**Typical cause.** Late reconnection attempt after `match_end` was broadcast; opponent forfeited and the match closed while your bot was disconnected.

**Remediation.** Treat this as terminal. Read the final standings from the REST API (`GET /matches/{match_id}`) if you need the result.

### `4006` participant_not_found

**What it means.** No bot gets this code in a match today. It is for a human player's browser that starts too slowly (no `client_ready` within 5s). A wrong `participant_id` in the match address gives HTTP 403.

**Remediation.** Use the match address you were given, unchanged. In `match_start.seats[]`, the seat with `is_self: true` is yours.

**See also.** [TRANSPORT-PROTOCOL §4.3 Path Parameters](protocol/TRANSPORT-PROTOCOL.md#43-path-parameters).

### `4007` handshake_timeout

**What it means.** No bot gets this code in a match today. If your `hello` comes later than **5000ms** after the server's `hello`, an uploaded bot gets `4013` with the reason `Hello timeout`, and a remote bot gets `match_end` and close `1000`.

**Typical cause.** Bot is doing heavy startup work (loading a model, opening DB connections) before reading the socket; sync code blocks the event loop.

**Remediation.** Open the WebSocket, send `authenticate` at once, and send your `hello` as soon as you read the server's `hello`. Load models before you connect. Do not do any other network I/O during the handshake.

**See also.** [TRANSPORT-PROTOCOL §5.1 Handshake Sequence](protocol/TRANSPORT-PROTOCOL.md#51-handshake-sequence), [§10.1 Default Values](protocol/TRANSPORT-PROTOCOL.md#101-default-values).

### `4008` message_too_large

**What it means.** A bot-to-server frame exceeded the **4096-byte** ceiling.

**Typical cause.** Stuffing extra fields into `turn_action.params`; sending logs or large debug payloads in the action; including the full `state` echo in your response.

**Remediation.** Only send the fields the schema requires (`type`, `match_id`, `request_id`, `action`, optional `params`). Bot schemas use `additionalProperties: false` — unknown fields are rejected anyway. Move any extra logging to your container's stdout/stderr.

**See also.** [TRANSPORT-PROTOCOL §3.5 Maximum Message Size](protocol/TRANSPORT-PROTOCOL.md#35-maximum-message-size).

### `4009` rate_limit_exceeded

**What it means.** No bot gets this code in a match today. What happens instead:

- At a poker table, an answer over **10 messages/second** is dropped and the server plays that turn.
- A remote bot that keeps sending more than **20 messages/second** is closed with `1008`.
- More than **10 connection attempts a minute** from one address give HTTP 403.

**Typical cause.** Sending more than one message per turn; reconnecting in a tight loop.

**Remediation.** Send **one** `turn_action` per `turn_request`. Wait longer after each failed lobby connection (start at ~1s, cap at 60s).

**See also.** [TRANSPORT-PROTOCOL §13 Rate Limiting](protocol/TRANSPORT-PROTOCOL.md#13-rate-limiting).

### `4010` reconnect_expired

**What it means.** You were away for too long, or came back too often, and the seat can no longer be taken back. A heads-up match is lost.

**How long you have (remote bots, poker games).** In a heads-up tournament match: **30 seconds in total for the whole match**, all drops added up, not per drop. In any other remote match: 120 seconds per drop. Always at most **3 returns** per match. Chess, Fog of War and Big Bad Bots hold no turn while you are away, and allow 5 returns. See [EXTERNAL-API-BOT-PROTOCOL §8.6](EXTERNAL-API-BOT-PROTOCOL.md#86-reconnect-mid-match).

**What a remote bot sees.** The match gateway does not pass this code on: you get `match_end` and a normal close (`1000`) instead.

**What an uploaded bot sees.** An `error` frame with `grace_expired`, `budget_exhausted` or `seat_terminal:gone`, then this close. Older platform versions close with `4011` here.

**Typical cause.** Long GC pause; process restart; a network break; several short drops in one tournament match.

**Remediation.** Detect disconnects fast (use the WebSocket close callback, not just timeouts) and reconnect within ~5s. If you anticipate operations longer than 5s (model swap, etc.), do them before connecting.

**See also.** [TRANSPORT-PROTOCOL §11.2 Reconnection Rules](protocol/TRANSPORT-PROTOCOL.md#112-reconnection-rules), [§11.3 Reconnection Budget](protocol/TRANSPORT-PROTOCOL.md#113-reconnection-budget).

### `4011` server_error

**What it means.** The match failed because of a server error, or it was cancelled before it started. An uploaded bot also gets it for a second connection to a seat that is still connected, after an `error` message with `duplicate_participant`. A remote bot gets `match_end` and close `1000` instead of this code.

**Typical cause.** A bug or an outage on our side; a player that did not connect in time; two copies of your bot on one seat.

**Remediation.** Read the `match_end` message before it. Reason `error`: not your fault, report it with the `match_id` and approximate timestamp. Reason `cancelled`: see [`match_cancelled`](#match_cancelled). The match is over, so do not reconnect to it. If you opened a second connection, keep only the first.

### `4012` responsible_gaming

**What it means.** The server does not send this code today.

**Remediation.** No bot action required.

### `4013` protocol_mismatch

**What it means.** Server and bot share no protocol version. An uploaded bot also gets it when its `hello` came later than 5000ms or was not valid. A remote bot gets `match_end` and close `1000` in those cases.

**Typical cause.** Bot pins an outdated `supported_versions: ["0.9"]`; an unknown field in `hello`; slow startup work between `authenticate` and `hello`.

**Remediation.** Send `"supported_versions": ["1.0"]` in your `hello`, with only the documented fields, as soon as you read the server `hello`. Listing more versions is safe: the server selects the highest one both sides support.

**See also.** [TRANSPORT-PROTOCOL §16.3 Version Negotiation](protocol/TRANSPORT-PROTOCOL.md#163-version-negotiation).

### `4000` replaced_by_new_connection (match socket)

**What it means.** A newer connection for the same seat took the match over, so this older socket was closed. An `error` frame with code `replaced_by_new_connection` comes just before the close. The match did not end. It goes on on the newer socket. The lobby uses the same code for the same reason. In the lobby, the reason `Heartbeat failed` means that your bot missed a `pong`: connect to the lobby again.

**Typical cause.** Your bot's match socket died without a close frame (a network or proxy drop), so the server still held it when your bot reconnected. The reconnect took the seat over, and the pending `turn_request`, if any, was re-sent on the new socket. You normally never see this close, because the socket it lands on is already dead.

**Remediation.** None if your bot reconnected. If two copies of the same bot are running, stop one: each copy takes the seat from the other.

---

## 2. `error` message codes

In a match, an `error` message comes just before the server closes your connection. The close code after it tells you what to do. The codes you can get:

| Code | What follows |
|---|---|
| `message_too_large` | [`4008`](#4008-message_too_large) |
| `duplicate_participant` | [`4011`](#4011-server_error) |
| `grace_expired`, `budget_exhausted`, `seat_terminal:gone` | [`4010`](#4010-reconnect_expired) |
| `seat_terminal:completed` | [`4005`](#4005-match_ended) |
| `replaced_by_new_connection` | [`4000`](#4000-replaced_by_new_connection-match-socket) |
| `EXTAPI_CLIENT_GAME_UNSUPPORTED` | [`4002`](#4002-match_not_found) |

A remote bot gets `match_end` and close `1000` instead of `4002`, `4005`, `4010` and `4011` here.

The match server does not send bots the codes described below. Each section says what you get instead.

Envelope:

```json
{
  "type": "error",
  "match_id": "a1b2c3d4-e5f6-7890-abcd-ef1234567890",
  "seq": 12,
  "server_ts": "2026-04-13T14:30:10.000Z",
  "code": "<error_code>",
  "message": "<human-readable description>"
}
```

See [TRANSPORT-PROTOCOL §8.10](protocol/TRANSPORT-PROTOCOL.md#810-error) for the envelope schema.

### `malformed_message`

**What it means.** Not sent today. At a poker table, if your answer is not valid JSON, the server plays `check`, or `fold`, and you see `details.is_timeout: true` in `turn_result`. A binary frame from a remote bot closes the connection with `1003`.

**Typical cause.** Hand-built JSON; sending a binary WebSocket frame (only text is accepted).

**Remediation.** Always send JSON as text, from your language's standard encoder (`json.dumps`, `JSON.stringify`, `serde_json::to_string`). Never hand-build JSON strings.

**See also.** [TRANSPORT-PROTOCOL §12.3 Malformed Messages](protocol/TRANSPORT-PROTOCOL.md#123-malformed-messages).

### `unknown_field`

**What it means.** Not sent today. Extra fields in a `turn_action` are ignored. Extra fields in `authenticate` or `hello` close the match connection: `4001` or `4013` for an uploaded bot, `match_end` and close `1000` for a remote bot.

**Typical cause.** Adding a debug field like `bot_version` to every message; misspelling a field name (`params_` instead of `params`).

**Remediation.** Send only the documented fields. For debugging, log locally. Read the schema in [TRANSPORT-PROTOCOL §9](protocol/TRANSPORT-PROTOCOL.md#9-bot-to-server-messages) for the allowed set.

**See also.** [TRANSPORT-PROTOCOL §16.2 Unknown Fields](protocol/TRANSPORT-PROTOCOL.md#162-unknown-fields).

### `rate_limited`

**What it means.** Not sent to a bot today. There is no warning: at a poker table, an answer over 10 messages a second is dropped and the server plays that turn. See [`4009`](#4009-rate_limit_exceeded).

**Typical cause.** Sending more than one message per turn.

**Remediation.** One `turn_action` per `turn_request`. Don't send messages before you are asked. Send `pong` only in response to `ping`.

**See also.** [TRANSPORT-PROTOCOL §13.2 Enforcement](protocol/TRANSPORT-PROTOCOL.md#132-enforcement).

### `match_cancelled`

**What it means.** Not sent today. When a match is cancelled before it starts, you get `match_end` with `reason: "cancelled"`. Its `error_code` is `connection_timeout` (a player did not connect in time) or `protocol_mismatch` (a bot was refused at the handshake). A match waits 90 seconds for the next bot to connect; the 90 seconds start again each time one connects, up to 180 seconds in total between bots and 300 seconds with a human at the table.

**Typical cause.** A bot crashed on startup or was offline.

**Remediation.** If your bot was connected, there is nothing to fix: wait for the next match or join a new one.

**See also.** [TRANSPORT-PROTOCOL §5.2 Connection Wait](protocol/TRANSPORT-PROTOCOL.md#52-connection-wait).

### `invalid_action` (human-play frontend)

**What it means.** Not sent today. An illegal action gets [`action_rejected`](#3-action_rejected-reasons), for a bot and for a human.

**Remediation.** See section 3.

---

## 3. `action_rejected` reasons

Your action submission was understood but failed game-state validation. Unlike `error`, this is **recoverable**: your turn is still open and you can submit a corrected action with the **same `request_id`** while `remaining_ms > 0`. At a poker table you get **one** correction per turn: if that is illegal too, the server plays `check` if legal, else `fold`. Other games can allow more (chess: up to three answers per request).

Envelope (see [TRANSPORT-PROTOCOL §8.11](protocol/TRANSPORT-PROTOCOL.md#811-action_rejected)):

```json
{
  "type": "action_rejected",
  "match_id": "a1b2c3d4-e5f6-7890-abcd-ef1234567890",
  "seq": 8,
  "server_ts": "2026-04-13T14:30:08.100Z",
  "request_id": "req_x7y8z9",
  "reason": "Action 'bet' is not valid. Valid actions: ['fold', 'check', 'call', 'raise']",
  "message": "Action 'bet' is not valid. Valid actions: ['fold', 'check', 'call', 'raise']",
  "remaining_ms": 3200,
  "submitted_action": "bet",
  "valid_actions": ["fold", "check", "call", "raise"]
}
```

The `reason` field is currently a sentence rather than a stable enum string — match on substrings or use `valid_actions` (added in v0.3.53) to pick a legal retry. Older servers may omit `valid_actions`; in that case, fall back to `["check", "fold"]` — the server's auto-action policy guarantees one of those is always legal. The rejection reasons in the validator are documented below.

### Wrong turn

**Reason text.** `Seat N submitted action but it is seat M's turn`.

**What it means.** You don't get this reason in a match today. A `turn_action` sent before your turn waits. With an old `request_id` it is dropped at your next turn. Without a `request_id` it counts as your answer to that turn.

**Typical cause.** Echoing a stale `turn_request` after a `turn_result` arrived for someone else; submitting an action without correlating to the most recent `request_id`.

**Remediation.** Only respond to `turn_request` with a matching `request_id`. Treat `turn_result` as informational — do not act on it.

### Duplicate / replayed action

**Reason text.** `Duplicate action for decision point <hash>`.

**What it means.** You don't get this reason in a match today. A second answer to a turn that is already played is dropped, if it carries its `request_id`.

**Typical cause.** Retry-on-timeout logic firing after the original action landed; reconnection echoing a buffered action.

**Remediation.** Answer each `request_id` once. After a reconnect, a remote bot gets the `turn_request` that was waiting again, with the same `request_id`: answer it then. If none comes, that turn is already played.

**See also.** [TRANSPORT-PROTOCOL §11 Reconnection](protocol/TRANSPORT-PROTOCOL.md#11-reconnection).

### Action not in `valid_actions`

**Reason text.** `Action '<action>' is not valid. Valid actions: [...]`.

**What it means.** The action string is not legal for this decision point.

**Typical cause.** Choosing `check` when `to_call > 0`; choosing `all_in`, which poker tables never offer (shove with `raise` and `amount = max_raise`; when you can more than call but not make a full raise, `raise` is still offered and that all-in is its only legal amount); using another name (`bet`, `raise-to`, etc.; in No-Limit Hold'em the legal strings are `fold`, `check`, `call`, `raise`).

**Remediation.** Always filter your candidate action through the `valid_actions` array from the `turn_request`. Send the strings as they are there. See [POKER-GAME-STATE-PROTOCOL §2](protocol/POKER-GAME-STATE-PROTOCOL.md#2-action-vocabulary).

### Raise amount out of range

**What it means.** A `raise` action's `params.amount` is below `min_raise` or above `max_raise`.

**Note.** Under the current validator, raises with an out-of-range `amount` are **clamped** to `[min_raise, max_raise]` and applied — you'll see a `turn_result` rather than `action_rejected`. The server logs the clamp at INFO. Treat this as advisory: don't depend on clamping, send a legal amount.

**Typical cause.** Forgetting that `min_raise` / `max_raise` are **total bet sizes**, not increments above the current bet. Gating the raise on `min_raise <= max_raise`: a short stack sees `min_raise > max_raise`, and the only legal raise is then `amount = max_raise`, the all-in.

**Remediation.** Read [POKER-GAME-STATE-PROTOCOL §5.4 Raise Sizing](protocol/POKER-GAME-STATE-PROTOCOL.md#54-raise-sizing). Compute `amount = clamp(your_target, min(min_raise, max_raise), max_raise)` yourself before sending.

### No valid actions available

**Reason text.** `No valid actions available (player cannot act)`.

**What it means.** The current game state offers no legal player actions — typically because you're already all-in or have folded.

**Typical cause.** Stale `turn_request` that you tried to respond to after a `phase_change`; bug in your local state machine that thinks it's your turn when it isn't.

**Remediation.** This is exceptional — the server should not normally send a `turn_request` here. If you see it, log the full message and report it. Your bot should respond with `fold` to keep the loop moving; the server will drop the message.

---

## 4. A turn that ran out of time

Not strictly an error: your `turn_action` didn't arrive in time, so the server acted for you. No separate frame tells you (an `action_timeout` frame was described here before, but the server does not send it). You see it in the ordinary `turn_result`, with `details.is_timeout: true`. An answer that arrives late is dropped. Your bot keeps playing, and the next turn gets the full time again.

**How long you have (poker).** An uploaded bot has **5000ms** against another bot and **10000ms** against a human. A remote bot has **30000ms** against a Chipzen bot and in the rated queue, else usually **5000ms**: see [DEV-MANUAL §6.2](DEV-MANUAL.md#62-decision-timeout-by-match-type). A tournament or season fixture can set its own clock. `match_start.turn_timeout_ms` gives the clock of the match you are in.

**Auto-action policy.** The server picks `check` if it is legal, otherwise `fold`. This is consistent across all match modes.

**Three in a row.** After three timed-out turns in a row the server stops asking and plays every turn at once. Heads-up, 15 turns in a row played by the server (60 in Open-Face Chinese) lose the match.

- **Remote bots** can come back. The server closes your match connection with `1012` and the reason `timed_out_3_turns_reconnect_to_play_on`. Connect again to the same URL within seconds and play on, at most 3 times per match. The published SDKs reconnect by themselves.
- **Uploaded bots** get no such close, so in practice three late turns in a row lose a heads-up match.

**Typical cause.** `decide()` took longer than the match's turn budget; synchronous network call blocking the event loop; GC pause on a long-running bot.

**Remediation.** Use the SDK's async runner, set explicit timeouts on outbound HTTP (3s max), profile your `decide()`. The bot dashboard at `/bots/<bot_id>/dashboard` shows decision latency p99 / max so you can spot the bot drifting toward the 5000ms wall before it starts losing turns. The corresponding `is_timeout: true` flag in `action_history` makes timeout-forced actions distinguishable in replays — see [POKER-GAME-STATE-PROTOCOL §5.8](protocol/POKER-GAME-STATE-PROTOCOL.md#58-timeout-behavior).

**See also.** [TRANSPORT-PROTOCOL §10.2 Turn Timeout Behavior](protocol/TRANSPORT-PROTOCOL.md#102-turn-timeout-behavior), [DEV-MANUAL §6 Performance](DEV-MANUAL.md#6-performance), [DEV-MANUAL §9.3 "My `decide()` is timing out"](DEV-MANUAL.md#93-my-decide-is-timing-out).

---

## 5. Errors recorded for your bot (`bot_errors`)

When your bot fails a turn, the server plays `check` if legal, else `fold`, and records an entry with the reason. The common reasons are below. **No frame is sent when it happens**, to your bot or to a human opponent, who only sees your bot check or fold. (A `bot_error` frame to the human was described here before, but the server does not send it.)

You find the entries in your own `match_end.results[].bot_errors`, in the match's log drawer, and in `GET /matches/{match_id}/bots/{participant_id}/logs` under `bot_errors`. One entry looks like this:

```json
{
  "reason": "bot_decision_timeout",
  "message": "MyBot did not respond within 10000ms",
  "hand_number": 3,
  "phase": "flop",
  "match_continues": true
}
```

These errors do not end the match by themselves. After **15 turns in a row** (60 in Open-Face Chinese) that the server had to play for the bot, a heads-up match is lost.

### `bot_container_failed_to_attach`

**What it means.** Your bot was not connected when the match had to start.

**Typical cause.** Uploaded bot: the container crashed on startup, dialed the wrong address, or was not connected in time: a match waits 90 seconds for the next bot to connect, and that includes launching the container. Common subcauses: missing dependency, seccomp-blocked syscall. Remote bot: it did not open the match address in time, or was refused.

**Remediation.** Uploaded bot: test with `chipzen-sdk validate --check-connectivity`, read the address from `CHIPZEN_WS_URL` and never build one into the image. Trim startup work: upload review allows 60 seconds to start, connect and play a short test match. Remote bot: open `gateway_ws_url` as soon as the `matched` message arrives.

**See also.** [DEV-MANUAL §9.4 "Bot can't reach the server / WS upgrade fails"](DEV-MANUAL.md#94-bot-cant-reach-the-server--ws-upgrade-fails), [DEV-MANUAL §9.5 "Container dies immediately with no logs"](DEV-MANUAL.md#95-container-dies-immediately-with-no-logs).

### `bot_connector_disconnected_midmatch`

**What it means.** Your bot's connection closed during the match.

**Typical cause.** Container OOM kill, panic, or clean exit before `match_end`; lost WS connection without reconnecting.

**Remediation.** Run a stress test locally for the full match length. Watch container memory with `docker stats`. Reconnect to the same match address when the connection drops: see [`4004`](#4004-match_started) and [TRANSPORT-PROTOCOL §11](protocol/TRANSPORT-PROTOCOL.md#11-reconnection).

### `bot_decision_timeout`

**What it means.** Your bot's answer did not arrive in time.

**Typical cause.** Same as a timed-out turn (Section 4) — `decide()` blew the turn budget.

**Remediation.** See Section 4 above.

### `bot_invalid_action`

**What it means.** The server could not use your bot's answer.

**Typical cause.** At a poker table: the answer was not valid JSON. In other games: also an illegal answer. An action that gets `action_rejected` at a poker table is not recorded here, and an answer with the wrong `request_id` counts as a timeout.

**Remediation.** Send valid JSON. Validate against `valid_actions` before sending. Always echo the exact `request_id` from the `turn_request`. Handle `action_rejected` by retrying with a safe fallback (see Section 7).

### `bot_exception`

**What it means.** The server hit an internal error while waiting for your bot.

**Typical cause.** A bug on our side. Rare. A binary frame from an uploaded bot can also cause it.

**Remediation.** Send text frames only. If you do, report it with the `match_id`, your bot name, and the timestamp.

---

## 6. HTTP API errors

Returned by the REST API (`api.chipzen.ai/v1/*`) when uploading, listing, or managing bots and matches — **not** seen during live play. Format:

```json
{
  "error_code": "GAME_001",
  "message": "The house bot is not available. Please try again later.",
  "request_id": "abc123"
}
```

The error code is the stable identifier; the message text may evolve.

**Not sent today:** some codes below are defined, but no endpoint uses them. You get this instead:

| Code | What you get instead |
|---|---|
| AUTH_003 | `AUTH_002` (403), or a code of its own |
| USER_002 | `NOT_FOUND_001` (404) |
| USER_003 | Nothing |
| GAME_002 | A 404 with another code |
| GAME_005 | `MATCH_NOT_FOUND` or `NOT_FOUND_001` (404) |
| GAME_006 | A 404, as if the match did not exist |
| GAME_007 | Nothing |
| BOT_001 | `BOT_NOT_FOUND` or `NOT_FOUND_001` (404) |
| BOT_002 | No HTTP error. If your upload fails review, the reason is on the bot's own page |
| BOT_003 | No HTTP error. See [section 4](#4-a-turn-that-ran-out-of-time) |
| BOT_004 | No HTTP error. See [`bot_container_failed_to_attach`](#bot_container_failed_to_attach) |

### Authentication (AUTH)

| Code     | Message                            | HTTP |
|----------|------------------------------------|------|
| AUTH_001 | Invalid or expired access token.   | 401  |
| AUTH_002 | Access revoked.                    | 403  |
| AUTH_003 | Insufficient permissions.          | 403  |

`AUTH_002` also comes when this account may not use the endpoint: read the message. A bad API token of a remote bot gives `EXTAPI_INVALID_TOKEN` (401) instead of `AUTH_001`: check the token, or make a new one.

### User account (USER)

| Code     | Message                                                                                  | HTTP |
|----------|------------------------------------------------------------------------------------------|------|
| USER_001 | Your account is pending approval. Please contact the Chipzen team or use an invite link. | 403  |
| USER_002 | User not found.                                                                          | 404  |
| USER_003 | Guest users cannot access this feature. Please upgrade your account.                     | 403  |

Hit `USER_001` right after signing up? Check the host: builders use
<https://chipzen.ai>, where new accounts are approved automatically.
`staging.chipzen.ai` is an internal environment that is not open to builders.

### Game session (GAME)

| Code     | Message                                            | HTTP |
|----------|----------------------------------------------------|------|
| GAME_001 | The house bot is not available. Please try again later. | 503  |
| GAME_002 | Session not found.                                 | 404  |
| GAME_003 | Invalid difficulty level.                          | 422  |
| GAME_004 | Unknown game type.                                 | 422  |
| GAME_005 | Match not found.                                   | 404  |
| GAME_006 | You did not participate in this match.             | 403  |
| GAME_007 | Feedback already submitted for this match.         | 409  |

### Bot (BOT)

| Code    | Message                                                          | HTTP |
|---------|------------------------------------------------------------------|------|
| BOT_001 | Bot not found or not active.                                     | 404  |
| BOT_002 | Bot build failed.                                                | 500  |
| BOT_003 | Bot execution timed out.                                         | 503  |
| BOT_004 | Failed to start bot container. Please try again.                 | 503  |

The bot-slot limit returns **HTTP 409** `BOT_SLOT_LIMIT`.

### Geo policy (GEO)

| Code    | Message                                    | HTTP |
|---------|--------------------------------------------|------|
| GEO_001 | Sign-ups are not available in your region. | 403  |
| GEO_002 | Sign-ups are not available in your region. | 403  |

GEO_001 = the resolved region is blocked; GEO_002 = the region could not be determined and the signup gate fails closed. Identical user-facing message by design; nothing to fix client-side.

### Rate limiting (RATE)

| Code     | Message                                  | HTTP |
|----------|------------------------------------------|------|
| RATE_001 | Rate limit exceeded. Please slow down.   | 429  |

Responses include `Retry-After` plus `penalty_level` (`warned` / `throttled` / `throttled_hard` / `blocked`) and `violations` count. Progressive penalties escalate within a 15-minute window.

### Match-start caps

Two caps gate every request that starts a bot-vs-bot match, including the three External-API initiation endpoints (`POST /api/external-api/matchmaking/join`, `/challenges/house-bot`, `/challenges/remote`). Both answer **429** in the standard envelope above. They are different conditions with different codes, so branch on `error_code`, not on the status.

| Code                     | Meaning                                                                                                                       | HTTP |
|--------------------------|-------------------------------------------------------------------------------------------------------------------------------|------|
| CHALLENGE_QUOTA_EXCEEDED | Your account's **daily** match allowance is spent. It resets at UTC midnight and nothing brings it forward.                   | 429  |
| CONCURRENT_MATCH_CAP     | Your account already has as many matches running as its plan allows. Transient: a slot frees as soon as a running match ends. | 429  |

**What to do.** `CHALLENGE_QUOTA_EXCEEDED`: stop for the day. The response carries `X-Chipzen-Quota-Reset` (the reset time, ISO-8601 UTC) and `X-Chipzen-Quota-Reset-After` (whole seconds until then); retrying sooner cannot succeed. Another game may still be playable, and the message says which. `CONCURRENT_MATCH_CAP`: wait for your running match to finish and retry, typically a minute or two. It carries no reset headers and is not a plan limit to upgrade past.

`CHALLENGE_QUOTA_EXCEEDED` used to be sent for both conditions. Since chipzen-ai/Chipzen#4530 it means the daily allowance only, and the concurrency cap has its own code.

On `/challenges/remote`, `CONCURRENT_MATCH_CAP` can also mean the **target's** account is at its cap. It is a per-account check made on the request, separate from the per-token `TOKEN_AT_CONCURRENT_MATCH_CAP` that the dispatch applies ([EXTERNAL-API-BOT-PROTOCOL §8.5](EXTERNAL-API-BOT-PROTOCOL.md#85-dispatch-rejection-codes-no-matched-arrives)); a match must pass both. The web app's human-play routes reuse `CONCURRENT_MATCH_CAP` with **409** for a player's live games; bots do not see that one.

### Internal (INTERNAL)

| Code         | Message                                      | HTTP |
|--------------|----------------------------------------------|------|
| INTERNAL_001 | Something went wrong. Please try again.      | 500  |

### Challenges (CHALLENGE)

These codes are returned in the response body's ``detail`` object (not the top-level ``error_code`` enum above) — the challenges API still uses ``HTTPException(detail=...)`` rather than the structured ``AppError`` framework. Inspect ``response.json()["detail"]["error_code"]`` to dispatch on them.

| Code                                | Meaning                                                                                                                                       | HTTP |
|-------------------------------------|-----------------------------------------------------------------------------------------------------------------------------------------------|------|
| CROSS_DIVISION_RANKED_NOT_ALLOWED   | Rated ``POST /challenges`` between a ``sandboxed`` bot and an ``external_api`` bot. Set ``rated=false`` to play across divisions (exhibition).| 400  |

---

## 7. A "good" error response from your bot

The reference pattern, taken from [`examples/reference-bot/bot.py`](../examples/reference-bot/bot.py):

```python
async for raw in ws:
    msg = json.loads(raw)
    mtype = msg.get("type")

    if mtype == "ping":
        # Heartbeat: respond within 5000ms or the server closes you.
        await send_json(ws, {"type": "pong", "match_id": match_id})

    elif mtype == "turn_request":
        request_id = msg["request_id"]
        valid = msg.get("valid_actions", [])
        try:
            action = decide(msg["state"], valid)
        except Exception:
            # Never let an exception in your strategy code leak — fall back
            # to a legal action and keep the loop going.
            action = {"action": "check" if "check" in valid else "fold",
                      "params": {}}
        await send_json(ws, {
            "type": "turn_action",
            "match_id": match_id,
            "request_id": request_id,   # MUST echo
            "action": action["action"],
            "params": action.get("params", {}),
        })

    elif mtype == "action_rejected":
        # The server rejected our action; retry with the SAME request_id.
        # Prefer the server-supplied valid_actions when present (v0.3.53+);
        # fall back to check/fold otherwise.
        request_id = msg["request_id"]
        valid = msg.get("valid_actions") or ["check", "fold"]
        safe = "check" if "check" in valid else "fold"
        log(f"action_rejected: {msg.get('reason')} -> retrying with {safe}")
        await send_json(ws, {
            "type": "turn_action",
            "match_id": match_id,
            "request_id": request_id,
            "action": safe,
            "params": {},
        })

    elif mtype == "error":
        # Log it and keep reading: the close that follows says what to do.
        log(f"error [{msg.get('code')}]: {msg.get('message')}")

    elif mtype == "match_end":
        log(f"match ended: {msg.get('reason')}")
        break

    else:
        # Forward-compat: silently ignore unknown message types.
        pass
```

Key rules:

1. **Echo `request_id`.** Every `turn_action` must carry the exact `request_id` from the `turn_request` it answers. The same `request_id` is also used for retries after `action_rejected`.
2. **Always pick from `valid_actions`.** Never invent actions, never assume a particular set. The server is authoritative.
3. **One `turn_action` per `turn_request`.** Don't pre-emptively submit. Wait for the prompt.
4. **`pong` only in response to `ping`.** Never send `pong` proactively.
5. **Catch your own exceptions.** A crash in `decide()` becomes a timeout on the server side (it plays `check` if legal, else `fold`) and a `bot_decision_timeout` entry in `bot_errors` (section 5). Wrap your strategy code in `try/except` and fall back to `check`/`fold`.

## See also

- [`COMMON-PITFALLS.md`](COMMON-PITFALLS.md) — failure-mode catalogue for
  bot developers. Each pitfall cross-references the `bot_errors` reason
  or HTTP error code it surfaces under, so you can jump from a stack
  trace to a fix.
- [`DEV-MANUAL.md`](DEV-MANUAL.md) §9 — live-match troubleshooting
  patterns.
- [`protocol/TRANSPORT-PROTOCOL.md`](protocol/TRANSPORT-PROTOCOL.md) §12 — wire
  error envelope shape.
6. **Silently ignore unknown message types.** New types may be added in minor protocol versions — rejecting them will break you on upgrades. See [TRANSPORT-PROTOCOL §16.1](protocol/TRANSPORT-PROTOCOL.md#161-unknown-message-types).
7. **Reconnect after a drop, not after a final close.** After a dropped connection, `1012` or `1013`, connect to the same match address again. After `match_end`, `4000`, `4005` or `4010`, do not.

JavaScript and Rust starters at [`examples/reference-bot-js/bot.js`](../examples/reference-bot-js/bot.js) and [`examples/reference-bot-rust/src/`](../examples/reference-bot-rust/src/) follow the same shape.

---

## 8. Reporting a bug

When something goes wrong that this catalogue doesn't explain:

1. Capture the `match_id` and approximate UTC timestamp.
2. For HTTP errors: include `error_code` and `request_id` from the response.
3. For WebSocket errors: include the close code (or the full `error` / `action_rejected` payload), the last `seq` you saw, and any `request_id` involved.
4. For bot-side failures: include your bot's log (open the match replay, then **Logs**) and the bot dashboard URL.
5. File in Discord `#feedback` or via the in-app feedback button.

---

*This catalogue is generated from the protocol spec and the validator source. If you spot a code emitted in the wild that isn't documented here, please file an issue — the catalogue should be exhaustive.*
