//! WebSocket client for the Chipzen two-layer protocol.
//!
//! The user-facing surface is [`run_bot`]. Internals (the session
//! loop, helper extractors, the `MessageReader`/`MessageWriter`
//! traits) are exported with an underscore prefix or behind
//! `#[doc(hidden)]` for the conformance harness — they are not part
//! of the supported API.

use crate::bot::Bot;
use crate::close_codes::{protocol_close_log, terminal_close_of};
use crate::error::Error;
use crate::models::{parse_game_state, Action, GameState};
use crate::play::{AnyBot, Player};
use crate::replaced::{log_line, without_panic_message, ReplacedAnswers};
use crate::retry::RetryPolicy;
use async_trait::async_trait;
use futures_util::{SinkExt, StreamExt};
use serde::Serialize;
use serde_json::{json, Value};
use std::panic::AssertUnwindSafe;
use std::time::Duration;
use tokio_tungstenite::{
    connect_async,
    tungstenite::{client::IntoClientRequest, http::header::USER_AGENT, Error as WsError, Message},
};

/// Protocol versions this client claims to support in the handshake.
pub const SUPPORTED_PROTOCOL_VERSIONS: &[&str] = &["1.0"];

/// Close code the platform puts on a match socket whose seat another
/// connection of the same bot took over (chipzen-sdk#242). The lobby uses the
/// same code for the same reason.
pub const CLOSE_REPLACED_BY_NEW_CONNECTION: u16 = 4000;

/// The close reason, and the `code` of the `error` frame sent just before
/// that close.
pub const REPLACED_BY_NEW_CONNECTION: &str = "replaced_by_new_connection";

/// The `error` code of a client that did not declare the match's game.
pub(crate) const CLIENT_GAME_UNSUPPORTED: &str = "EXTAPI_CLIENT_GAME_UNSUPPORTED";

/// The one line logged when a match socket is taken over.
pub(crate) fn seat_replaced_log(match_id: &str) -> String {
    format!(
        "chipzen-sdk: match {match_id}: seat taken over by another connection of this bot; \
         not reconnecting"
    )
}

/// The one line logged when a match is over for this bot without a result.
pub(crate) fn match_over_log(match_id: &str, error: &Error) -> String {
    format!("chipzen-sdk: match {match_id}: {error}; not reconnecting")
}

const DEFAULT_CLIENT_NAME: &str = "chipzen-sdk-rust";
const DEFAULT_CLIENT_VERSION: &str = env!("CARGO_PKG_VERSION");

/// Default `User-Agent` header sent on the WebSocket handshake. A
/// non-default UA also clears the platform's Cloudflare bot-fight rule
/// (chipzen-ai/chipzen-sdk#46).
pub fn default_user_agent() -> String {
    format!("chipzen-sdk-rust/{DEFAULT_CLIENT_VERSION}")
}

/// Optional knobs for [`run_bot`]. Defaults match the platform's
/// expectations.
#[derive(Debug, Clone)]
pub struct RunBotOptions {
    /// Bot API token. Required for the `/bot` endpoint; empty is fine
    /// for local dev.
    pub token: Option<String>,
    /// Single-use ticket alternative to `token` (competitive
    /// endpoints).
    pub ticket: Option<String>,
    /// Match UUID. Auto-extracted from the URL if `None`.
    pub match_id: Option<String>,
    /// Client software name sent in the `hello` handshake.
    pub client_name: Option<String>,
    /// Client software version sent in the `hello` handshake. Defaults to
    /// the crate version (chipzen-ai/chipzen-sdk#41).
    pub client_version: Option<String>,
    /// Reconnect-pacing policy (attempt cap + exponential backoff).
    pub retry_policy: RetryPolicy,
    /// When `true` (default), a panic in `decide()` is caught and folded —
    /// a transient bug won't forfeit a competitive match. Set `false` for
    /// dev/eval so the first panic propagates as [`Error::BotDecision`] and
    /// exits non-zero (chipzen-ai/chipzen-sdk#52).
    pub safe_mode: bool,
    /// Override the WS `User-Agent` header. Defaults to
    /// `chipzen-sdk-rust/<version>` (chipzen-ai/chipzen-sdk#46).
    pub user_agent: Option<String>,
    /// The games this client can actually play, declared in the client
    /// `hello` as `supported_games`: a list of `game_type` strings
    /// (`"poker"`, `"draw27"`, `"ofc"`). See
    /// `docs/protocol/LAYER2-COMMON.md` section 2.
    ///
    /// `None` (the default) **omits the field entirely**, and the platform
    /// reads an absent declaration as "poker only", so the default `hello`
    /// is byte-identical to earlier releases. An empty list is sent as is
    /// and means "supports nothing". At a non-poker table a client that has
    /// not declared the seat's game is rejected before it is seated (close
    /// `4002`). Declaring a `game_type` asserts you implement everything in
    /// that game's Layer 2 spec, so do not declare a game your `decide()`
    /// cannot play. This release plays `poker`, `draw27` (2-7 Triple Draw:
    /// branch on `state.is_draw_phase`, see [`crate::Bot::decide_draw`]) and
    /// `ofc` (Pineapple OFC: branch on `"place"` in `state.valid_actions`,
    /// see [`crate::Bot::decide_placement`]).
    ///
    /// A [`crate::BigBadBots`] bot declares `["bigbadbots"]` when this is `None`.
    pub supported_games: Option<Vec<String>>,
}

impl Default for RunBotOptions {
    fn default() -> Self {
        Self {
            token: None,
            ticket: None,
            match_id: None,
            client_name: None,
            client_version: None,
            retry_policy: RetryPolicy::default(),
            safe_mode: true,
            user_agent: None,
            supported_games: None,
        }
    }
}

/// Opaque per-session bag the session loop threads through. Public so
/// the conformance harness can construct one.
#[derive(Debug, Clone)]
pub struct SessionContext {
    pub match_id: String,
    pub token: Option<String>,
    pub ticket: Option<String>,
    pub client_name: String,
    pub client_version: String,
    /// When `false`, a panicking `decide()` surfaces as
    /// [`Error::BotDecision`] instead of being folded to a safe action.
    pub safe_mode: bool,
    /// The `game_type`s declared on the client `hello` as
    /// `supported_games`. `None` omits the field (see
    /// [`RunBotOptions::supported_games`]).
    pub supported_games: Option<Vec<String>>,
}

impl SessionContext {
    /// A context with `safe_mode` on — the common case. Lets existing
    /// callers (tests, conformance harness) construct a context with the
    /// historical field set without naming `safe_mode` explicitly.
    pub fn new(
        match_id: String,
        token: Option<String>,
        ticket: Option<String>,
        client_name: String,
        client_version: String,
    ) -> Self {
        Self {
            match_id,
            token,
            ticket,
            client_name,
            client_version,
            safe_mode: true,
            supported_games: None,
        }
    }
}

/// Connect a bot to the Chipzen server and play until the match ends.
///
/// When the connection drops in the middle of a match it connects again and
/// plays on. Returns the `match_end` payload on a clean finish. Returns `None`
/// if the server closed the match normally without a `match_end`, refused this
/// client because of the match's game, or another connection of this bot took
/// the seat over (a `4000` close; logged once, never retried). Returns
/// [`Error::RetriesExhausted`] once `retry_policy.max_reconnect_attempts`
/// reconnects are used up, or [`Error::BotDecision`] if `decide()` panics under
/// `safe_mode = false`. Returns [`Error::ProtocolClose`] at once, logged once
/// and never retried, if the server closes with a terminal 4xxx code such as
/// `4013` (see [`TERMINAL_CLOSE_CODES`](crate::TERMINAL_CLOSE_CODES)).
///
/// For a [`BigBadBots`](crate::BigBadBots) bot, also [`Error::GameUnsupported`]
/// and [`Error::ConnectionLost`], logged once and never retried. The attempts
/// start again from zero once a connection brought a new request.
pub async fn run_bot<B>(url: &str, bot: B, options: RunBotOptions) -> Result<Option<Value>, Error>
where
    // The compiler shows the next line when the type is no bot.
    B: AnyBot, // a `Bot` (poker), or another game's wrapper: `BigBadBots(my_bot)`
{
    let match_id = options
        .match_id
        .clone()
        .unwrap_or_else(|| _extract_match_id(url));
    let client_version = options
        .client_version
        .clone()
        .unwrap_or_else(|| DEFAULT_CLIENT_VERSION.to_string());
    let user_agent = options
        .user_agent
        .clone()
        .unwrap_or_else(default_user_agent);
    let ctx = SessionContext {
        match_id,
        token: options.token.clone(),
        ticket: options.ticket.clone(),
        client_name: options
            .client_name
            .clone()
            .unwrap_or_else(|| DEFAULT_CLIENT_NAME.to_string()),
        client_version,
        safe_mode: options.safe_mode,
        supported_games: options.supported_games.clone(),
    };

    let policy = options.retry_policy;
    let max_attempts = policy.max_reconnect_attempts;

    let mut player = bot.sit(ctx.safe_mode)?;
    let mut retries: u32 = 0;
    loop {
        let result: Result<Option<Value>, Error> = async {
            let request = build_handshake_request(url, &user_agent)?;
            let (ws_stream, _) = connect_async(request).await?;
            let (mut write_half, mut read_half) = ws_stream.split();
            let mut reader = WsReader {
                inner: &mut read_half,
                close_code: None,
                close_reason: None,
            };
            let mut writer = WsWriter {
                inner: &mut write_half,
            };
            player.session(&mut reader, &mut writer, &ctx).await
        }
        .await;

        match result {
            Ok(end) => return Ok(end),
            // Another connection of this bot holds the seat now; reconnecting
            // would only take it back.
            Err(Error::SeatReplaced) => {
                log_line!("{}", seat_replaced_log(&ctx.match_id));
                return Ok(None);
            }
            // A deterministic bot bug (safe_mode off) — terminal, not a
            // transient disconnect. Do not reconnect-retry; propagate so the
            // process exits non-zero.
            Err(e @ Error::BotDecision(_)) => return Err(e),
            // A terminal 4xxx close (4013 protocol_mismatch, ...): the server
            // will refuse a reconnect the same way. Surface it, no retries.
            Err(e @ Error::ProtocolClose { .. }) => {
                log_line!("{}", protocol_close_log(&ctx.match_id, &e));
                return Err(e);
            }
            // The server would refuse a reconnect the same way.
            Err(e @ (Error::GameUnsupported { .. } | Error::ConnectionLost)) => {
                log_line!("{}", match_over_log(&ctx.match_id, &e));
                return Err(e);
            }
            Err(err) => {
                if player.progressed() {
                    retries = 0; // the session got going: a fresh budget
                }
                retries += 1;
                if retries > max_attempts {
                    return Err(Error::RetriesExhausted {
                        attempts: retries,
                        last_error: err.to_string(),
                    });
                }
                let backoff_ms = policy.backoff_ms(retries);
                tokio::time::sleep(std::time::Duration::from_millis(backoff_ms)).await;
            }
        }
    }
}

/// Build the tungstenite handshake request for `url`, attaching the
/// `User-Agent` header. tokio-tungstenite does not set a UA by default;
/// some hosts (Cloudflare bot-fight) reject the empty UA.
fn build_handshake_request(
    url: &str,
    user_agent: &str,
) -> Result<tokio_tungstenite::tungstenite::handshake::client::Request, Error> {
    let mut request = url.into_client_request().map_err(Error::from)?;
    if let Ok(value) = user_agent.parse() {
        request.headers_mut().insert(USER_AGENT, value);
    }
    Ok(request)
}

// ---------------------------------------------------------------------------
// Session loop — internal, exposed for the conformance harness
// ---------------------------------------------------------------------------

/// Pull-based async iterator over inbound messages. Real impl wraps
/// `tokio_tungstenite::WebSocketStream`; the conformance harness
/// provides a scripted impl.
#[async_trait]
pub trait MessageReader: Send {
    /// Returns the next message as a UTF-8 string, or `None` if the
    /// underlying transport has closed cleanly. Errors should be
    /// surfaced through [`Error`] rather than this return type so the
    /// session loop can decide whether to retry.
    async fn next(&mut self) -> Result<Option<String>, Error>;

    /// The close code the server sent, once [`next`](Self::next) has
    /// returned `None`. `None` while open, or when the socket closed with no
    /// close frame. A `4000` means another connection of this bot took the
    /// seat over. Readers that cannot tell keep the default.
    fn close_code(&self) -> Option<u16> {
        None
    }

    /// The close reason the server sent, once [`next`](Self::next) has
    /// returned `None`. `None` while open, or when there was no close frame.
    /// Readers that cannot tell keep the default.
    fn close_reason(&self) -> Option<String> {
        None
    }
}

/// Push-based async sender for outbound messages.
#[async_trait]
pub trait MessageWriter: Send {
    async fn send(&mut self, payload: String) -> Result<(), Error>;
}

// Boxed trait objects forward to their inner impl so callers (e.g. the
// external-API transport, which returns `Box<dyn ...>`) can hand them to
// the generic [`_run_session`] without re-wrapping.
#[async_trait]
impl MessageReader for Box<dyn MessageReader> {
    async fn next(&mut self) -> Result<Option<String>, Error> {
        (**self).next().await
    }

    fn close_code(&self) -> Option<u16> {
        (**self).close_code()
    }

    fn close_reason(&self) -> Option<String> {
        (**self).close_reason()
    }
}

#[async_trait]
impl MessageWriter for Box<dyn MessageWriter> {
    async fn send(&mut self, payload: String) -> Result<(), Error> {
        (**self).send(payload).await
    }
}

/// Drive a single connected session: handshake + message loop until
/// `match_end`. Public-but-hidden so the conformance harness (and the
/// external-API gateway leg) can reuse it against any transport.
///
/// Returns the `match_end` payload (the full envelope) on a clean
/// finish, or `None` if the socket closed normally without a `match_end`.
/// Returns [`Error::ConnectionClosed`] on any other close (a drop the caller
/// may reconnect through). Returns [`Error::BotDecision`] if
/// `decide()` panics under `ctx.safe_mode = false`, and
/// [`Error::SeatReplaced`] on a `4000` close or the
/// `replaced_by_new_connection` error frame before it (another connection of
/// this bot took the seat over; the caller must not reconnect). Returns
/// [`Error::ProtocolClose`] on a terminal 4xxx close (`4013`, ...): the
/// server would refuse a reconnect the same way.
pub async fn _run_session<R, W, B>(
    reader: &mut R,
    writer: &mut W,
    bot: &mut B,
    ctx: &SessionContext,
) -> Result<Option<Value>, Error>
where
    R: MessageReader,
    W: MessageWriter,
    B: Bot,
{
    let mut replaced = ReplacedAnswers::new(ctx.token.as_deref(), ctx.ticket.as_deref());
    run_session_with(reader, writer, bot, ctx, &mut replaced, &mut false).await
}

/// How long a session whose connection broke waits for what the server sent before.
const LAST_FRAMES_WAIT: Duration = Duration::from_secs(1);

/// [`_run_session`], for a caller that also wants to know what was replaced.
///
/// `game_refused` is kept for the whole match: the server refused this client
/// because of the match's game, and would refuse the same hello again.
pub(crate) async fn run_session_with<R, W, B>(
    reader: &mut R,
    writer: &mut W,
    bot: &mut B,
    ctx: &SessionContext,
    replaced: &mut ReplacedAnswers,
    game_refused: &mut bool,
) -> Result<Option<Value>, Error>
where
    R: MessageReader,
    W: MessageWriter,
    B: Bot,
{
    match message_loop(reader, writer, bot, ctx, replaced, game_refused).await {
        Err(error @ Error::Transport(_)) => {
            // Often a failed send: `decide()` blocks this loop, so what the
            // server sent meanwhile, such as a takeover, is still unread.
            let last = tokio::time::timeout(
                LAST_FRAMES_WAIT,
                last_frames(reader, bot, ctx, game_refused),
            );
            match last.await {
                Ok(Some(end)) => end,
                _ if *game_refused => Ok(None),
                _ => Err(error),
            }
        }
        end => end,
    }
}

/// Read what is left on a connection that can no longer be written to. `Some`
/// if it says how the match ended for this bot.
async fn last_frames<R: MessageReader, B: Bot>(
    reader: &mut R,
    bot: &mut B,
    ctx: &SessionContext,
    game_refused: &mut bool,
) -> Option<Result<Option<Value>, Error>> {
    while let Ok(Some(raw)) = reader.next().await {
        let Ok(msg) = serde_json::from_str::<Value>(&raw) else {
            continue;
        };
        match msg.get("type").and_then(|v| v.as_str()) {
            Some("match_end") => return Some(finish(bot, ctx, msg)),
            Some("error") => {
                if let Err(error) = note_error(&msg, ctx, game_refused) {
                    return Some(Err(error));
                }
            }
            _ => {}
        }
    }
    if reader.close_code() == Some(CLOSE_REPLACED_BY_NEW_CONNECTION) {
        return Some(Err(Error::SeatReplaced));
    }
    if let Some(error) = terminal_close_of(reader) {
        return Some(Err(error));
    }
    matches!(reader.close_code(), Some(1000 | 1001)).then_some(Ok(None))
}

/// Tell the bot the result, and hand back the `match_end`.
fn finish<B: Bot>(bot: &mut B, ctx: &SessionContext, msg: Value) -> Result<Option<Value>, Error> {
    let results = msg.get("results").cloned().unwrap_or_else(|| msg.clone());
    call_hook("on_match_end", ctx.safe_mode, || bot.on_match_end(&results))?;
    Ok(Some(msg))
}

/// An `error` frame: `Err` when the seat was taken over. The others are not
/// final by themselves; the SDK stays quiet so user code controls the logging.
fn note_error(msg: &Value, ctx: &SessionContext, game_refused: &mut bool) -> Result<(), Error> {
    match msg.get("code").and_then(|v| v.as_str()) {
        // A 4000 close follows; end here rather than wait for it.
        Some(REPLACED_BY_NEW_CONNECTION) => return Err(Error::SeatReplaced),
        Some(CLIENT_GAME_UNSUPPORTED) if !*game_refused => {
            *game_refused = true; // a close follows
            log_line!(
                "chipzen-sdk: match {}: this client cannot play the match's game: {}",
                ctx.match_id,
                msg.get("message")
                    .and_then(|v| v.as_str())
                    .unwrap_or("no reason given")
            );
        }
        _ => {}
    }
    Ok(())
}

async fn message_loop<R, W, B>(
    reader: &mut R,
    writer: &mut W,
    bot: &mut B,
    ctx: &SessionContext,
    replaced: &mut ReplacedAnswers,
    game_refused: &mut bool,
) -> Result<Option<Value>, Error>
where
    R: MessageReader,
    W: MessageWriter,
    B: Bot,
{
    let supported_games = ctx.supported_games.as_deref();
    if !handshake(reader, writer, ctx, None, supported_games).await? {
        return Ok(None);
    }

    // --- Message loop ---------------------------------------------------------
    let mut last_seq: i64 = 0;
    // Seat context, tracked as the Python loop does (the Rust analog of
    // chipzen-ai/chipzen-sdk#194): a hold'em or 27TD turn state carries
    // neither `your_seat` nor `dealer_seat`, so the seat is taken from
    // `match_start` (or `reconnected`) and the button from each
    // `round_start`. A turn state that does carry them (OFC's does) wins.
    let mut seats = Seats::default();
    // The last turn this session answered, kept so an `action_rejected` for
    // it can be retried with a fallback built from that turn's state (an OFC
    // default placement needs the cards and the row capacity).
    let mut last_turn: Option<(String, GameState)> = None;
    while let Some(raw) = reader.next().await? {
        let msg: Value = match serde_json::from_str(&raw) {
            Ok(v) => v,
            // Malformed envelope — log + continue. Real production
            // deployments never emit invalid JSON; this is for
            // adversarial-input robustness.
            Err(_) => continue,
        };

        let mtype = msg.get("type").and_then(|v| v.as_str()).unwrap_or("");
        if let Some(seq) = msg.get("seq").and_then(Value::as_i64) {
            // An `error` sent just before a close is numbered from 1 again.
            if mtype != "error" {
                if seq <= last_seq {
                    continue; // sequence regression / retransmit
                }
                last_seq = seq;
            }
        }

        match mtype {
            "ping" => {
                let pong = json!({ "type": "pong", "match_id": ctx.match_id });
                writer.send(pong.to_string()).await?;
            }
            "match_start" => {
                if let Some(seat) = self_seat(&msg) {
                    seats.your_seat = seat;
                    seats.seat_known = true;
                }
                call_hook("on_match_start", ctx.safe_mode, || bot.on_match_start(&msg))?
            }
            "round_start" => {
                if let Some(dealer) = msg
                    .get("state")
                    .and_then(|s| s.get("dealer_seat"))
                    .and_then(Value::as_i64)
                {
                    seats.dealer_seat = dealer;
                    seats.dealer_known = true;
                }
                call_hook("on_round_start", ctx.safe_mode, || bot.on_round_start(&msg))?
            }
            "phase_change" => call_hook("on_phase_change", ctx.safe_mode, || {
                bot.on_phase_change(&msg)
            })?,
            "turn_result" => {
                call_hook("on_turn_result", ctx.safe_mode, || bot.on_turn_result(&msg))?
            }
            "round_result" => call_hook("on_round_result", ctx.safe_mode, || {
                bot.on_round_result(&msg)
            })?,
            "turn_request" => {
                let request_id = msg
                    .get("request_id")
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .to_string();
                let state = parse_turn(&msg, &seats);
                let (action, latency_ms) =
                    decide_timed(bot, &state, &msg, ctx.safe_mode, replaced)?;
                last_turn = Some((request_id.clone(), state));
                send_turn_action(writer, &ctx.match_id, &request_id, action).await?;
                call_hook("on_decision_latency", ctx.safe_mode, || {
                    bot.on_decision_latency(latency_ms)
                })?;
            }
            "action_rejected" => {
                let request_id = msg
                    .get("request_id")
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .to_string();
                let valid_actions: Vec<String> = msg
                    .get("valid_actions")
                    .and_then(|v| v.as_array())
                    .map(|arr| {
                        arr.iter()
                            .filter_map(|v| v.as_str().map(String::from))
                            .collect()
                    })
                    .unwrap_or_else(|| vec!["fold".to_string()]);
                // A rejection of a turn this session never saw has no state:
                // an OFC fallback is then an empty placement, which the
                // server rejects and replaces with its own default.
                let rejected_state = last_turn
                    .as_ref()
                    .filter(|(id, _)| *id == request_id)
                    .map(|(_, state)| state);
                let fallback = _safe_fallback_action_for(&valid_actions, rejected_state)?;
                send_turn_action(writer, &ctx.match_id, &request_id, fallback).await?;
            }
            "reconnected" => {
                // Mid-session after a reconnect. Re-learn seat context from
                // `reconnected.seats` (same schema as `match_start.seats`,
                // TRANSPORT-PROTOCOL §8.15) exactly as a `match_start` would
                // deliver it: on a re-attach this session never saw
                // `match_start`, so without this the replayed pending turn
                // below would be decided with your_seat=0
                // (chipzen-ai/chipzen-sdk#121, the Rust analog of #119).
                // The button is kept from the last `round_start` seen.
                if let Some(seat) = self_seat(&msg) {
                    seats.your_seat = seat;
                    seats.seat_known = true;
                }
                call_hook("on_reconnected", ctx.safe_mode, || bot.on_reconnected(&msg))?;
                // Replay the pending request as if it were a fresh
                // turn_request so the bot acts on it, with the seat
                // re-learned from the reconnected frame (the pending state
                // itself does not carry `your_seat`).
                if let Some(pending) = msg.get("pending_request") {
                    if pending.get("type").and_then(|v| v.as_str()) == Some("turn_request") {
                        let request_id = pending
                            .get("request_id")
                            .and_then(|v| v.as_str())
                            .unwrap_or("")
                            .to_string();
                        let state = parse_turn(pending, &seats);
                        let (action, latency_ms) =
                            decide_timed(bot, &state, pending, ctx.safe_mode, replaced)?;
                        last_turn = Some((request_id.clone(), state));
                        send_turn_action(writer, &ctx.match_id, &request_id, action).await?;
                        call_hook("on_decision_latency", ctx.safe_mode, || {
                            bot.on_decision_latency(latency_ms)
                        })?;
                    }
                }
            }
            "match_end" => return finish(bot, ctx, msg),
            "error" => note_error(&msg, ctx, game_refused)?,
            _ => {
                // Forward-compat: silently ignore unknown message types.
            }
        }
    }

    if reader.close_code() == Some(CLOSE_REPLACED_BY_NEW_CONNECTION) {
        return Err(Error::SeatReplaced);
    }
    if let Some(err) = terminal_close_of(reader) {
        return Err(err);
    }
    match reader.close_code() {
        // Not a normal close: worth a reconnect. After a refusal because of the
        // game it is not, as the same hello would be refused again.
        Some(code) if !matches!(code, 1000 | 1001) && !*game_refused => {
            Err(Error::ConnectionClosed {
                context: "match_end",
            })
        }
        // Stream closed without match_end. Caller decides whether to retry.
        _ => Ok(None),
    }
}

/// The Layer 1 handshake: authenticate, the server's `hello`, the client's.
/// `plays` is the one `state_shape` the bot plays, `None` for a poker bot.
/// `false`: this bot cannot play the table, and the client `hello` was not sent.
pub(crate) async fn handshake<R, W>(
    reader: &mut R,
    writer: &mut W,
    ctx: &SessionContext,
    plays: Option<&str>,
    supported_games: Option<&[String]>,
) -> Result<bool, Error>
where
    R: MessageReader,
    W: MessageWriter,
{
    // --- Layer 1 handshake ----------------------------------------------------
    let mut auth = json!({
        "type": "authenticate",
        "match_id": ctx.match_id,
        "client_name": ctx.client_name,
        "client_version": ctx.client_version,
    });
    if let Some(t) = ctx.token.as_deref().filter(|s| !s.is_empty()) {
        auth["token"] = Value::String(t.to_string());
    } else if let Some(t) = ctx.ticket.as_deref().filter(|s| !s.is_empty()) {
        auth["ticket"] = Value::String(t.to_string());
    } else {
        auth["token"] = Value::String(String::new());
    }
    writer.send(auth.to_string()).await?;

    let Some(hello_raw) = reader.next().await? else {
        if reader.close_code() == Some(CLOSE_REPLACED_BY_NEW_CONNECTION) {
            return Err(Error::SeatReplaced);
        }
        if let Some(err) = terminal_close_of(reader) {
            return Err(err);
        }
        return Err(Error::ConnectionClosed {
            context: "server hello",
        });
    };
    let hello: Value = serde_json::from_str(&hello_raw)?;
    if hello.get("type").and_then(|v| v.as_str()) == Some("error")
        && hello.get("code").and_then(|v| v.as_str()) == Some(REPLACED_BY_NEW_CONNECTION)
    {
        // Taken over during the handshake; a 4000 close follows.
        return Err(Error::SeatReplaced);
    }
    if hello.get("type").and_then(|v| v.as_str()) != Some("hello") {
        return Err(Error::Protocol(format!(
            "expected server hello, got {:?}",
            hello.get("type")
        )));
    }

    // LAYER2-COMMON section 2: branch on `state_shape` before parsing any
    // state. An NLHE hello carries no `game` descriptor (shape `None`), so
    // every poker table keeps the path it has always taken. A shape this
    // release cannot parse ends the session (as in the Python and JavaScript
    // SDKs) rather than being read as NLHE.
    let shape = state_shape_of(&hello);
    match (shape, plays) {
        (Err(detail), _) => {
            log_line!("chipzen-sdk: server hello has a malformed game descriptor: {detail}");
            return Ok(false);
        }
        (Ok(shape), Some(game)) if shape != Some(game) => {
            log_line!(
                "chipzen-sdk: this bot plays only {game}, but the table's state_shape is \
                 {shape:?}; it cannot play here"
            );
            return Ok(false);
        }
        (Ok(_), Some(_)) => {}
        (Ok(shape), None) if !POKER_STATE_SHAPES.contains(&shape) => {
            log_line!(
                "chipzen-sdk: cannot parse state_shape {shape:?}: this SDK release does not \
                 know it, so it cannot play this table"
            );
            return Ok(false);
        }
        (Ok(_), None) => {}
    }

    let client_hello = ClientHello {
        client_name: &ctx.client_name,
        client_version: &ctx.client_version,
        match_id: &ctx.match_id,
        supported_versions: SUPPORTED_PROTOCOL_VERSIONS,
        kind: "hello",
        supported_games,
    };
    writer.send(serde_json::to_string(&client_hello)?).await?;
    Ok(true)
}

/// The `state_shape`s this release parses with [`parse_game_state`]: `None`
/// is a server `hello` with no `game` descriptor, which means NLHE,
/// `"27tripledraw"` is 2-7 Triple Draw and `"pineapple"` is Pineapple OFC.
/// Any other shape is refused rather than read as hold'em.
const POKER_STATE_SHAPES: &[Option<&str>] = &[None, Some("27tripledraw"), Some("pineapple")];

/// The `state_shape` a server `hello` advertises: `Ok(None)` when it has no
/// `game` descriptor (poker), `Err` when the descriptor is present but does
/// not carry a string `state_shape`.
fn state_shape_of(hello: &Value) -> Result<Option<&str>, String> {
    match hello.get("game") {
        None | Some(Value::Null) => Ok(None),
        Some(game) => match game.get("state_shape") {
            Some(Value::String(shape)) => Ok(Some(shape.as_str())),
            other => Err(format!(
                "game.state_shape is {}, not a string",
                other.map_or_else(|| "missing".to_string(), Value::to_string)
            )),
        },
    }
}

/// Seat context the session loop carries into each turn.
///
/// `seat_known` / `dealer_known` record whether this session saw the frame
/// that carries each one. A reconnect runs a fresh session that sees neither
/// `match_start` nor this hand's `round_start`; until it does, the seat comes
/// from `turn_request.seat` and the button from the hand's blinds
/// (chipzen-ai/chipzen-sdk#199).
#[derive(Debug, Default)]
struct Seats {
    /// The bot's seat, from `match_start` / `reconnected`.
    your_seat: i64,
    /// The button, from the latest `round_start`.
    dealer_seat: i64,
    seat_known: bool,
    dealer_known: bool,
}

/// `seats[].seat` of the entry flagged `is_self` in a `match_start` or
/// `reconnected` frame (TRANSPORT-PROTOCOL §8.15: the same schema).
fn self_seat(msg: &Value) -> Option<i64> {
    msg.get("seats")?
        .as_array()?
        .iter()
        .find(|s| s.get("is_self").and_then(Value::as_bool).unwrap_or(false))?
        .get("seat")?
        .as_i64()
}

/// Parse a `turn_request` with the session's seat context filled in where
/// the turn state does not carry it (a hold'em or 27TD state never does; an
/// OFC state does, and its own values win).
///
/// When the session never saw the frame that carries a value (a reconnect,
/// chipzen-ai/chipzen-sdk#199), the seat is the Layer 1 `turn_request.seat`,
/// which is always the receiving client's seat (TRANSPORT-PROTOCOL section
/// 8.5), and the button is derived from the hand's blinds.
fn parse_turn(msg: &Value, seats: &Seats) -> GameState {
    let mut state = parse_game_state(msg);
    let raw_int = |key: &str| {
        msg.get("state")
            .and_then(|s| s.get(key))
            .and_then(Value::as_i64)
    };
    let your_seat = if seats.seat_known {
        seats.your_seat
    } else {
        msg.get("seat")
            .and_then(Value::as_i64)
            .unwrap_or(seats.your_seat)
    };
    let dealer_seat = if seats.dealer_known {
        seats.dealer_seat
    } else {
        msg.get("state")
            .and_then(|s| derive_dealer_seat(s, your_seat))
            .unwrap_or(seats.dealer_seat)
    };
    if raw_int("your_seat").is_none() {
        state.your_seat = your_seat;
    }
    if raw_int("dealer_seat").is_none() {
        state.dealer_seat = dealer_seat;
    }
    state
}

/// The button, worked out from a hold'em or 27TD turn state's blinds.
///
/// POKER-GAME-STATE-PROTOCOL sections 5.3 and 5.9: with two live seats the
/// button posts the small blind; with three or more it is the live seat just
/// before the small blind. A live seat is your own, or one that has chips or
/// appears in this hand's `action_history`. `None` when the state carries no
/// `post_small_blind` entry (an OFC state, a malformed one) or the seats do
/// not add up. Mirrors the Python SDK's `_derive_dealer_seat`.
pub(crate) fn derive_dealer_seat(state: &Value, your_seat: i64) -> Option<i64> {
    let stacks: Vec<i64> = state
        .get("opponent_stacks")
        .and_then(Value::as_array)
        .map(|a| a.iter().map(|v| v.as_i64().unwrap_or(0)).collect())
        .unwrap_or_default();
    let history: Vec<&Value> = state
        .get("action_history")
        .and_then(Value::as_array)
        .map(|a| a.iter().filter(|e| e.is_object()).collect())
        .unwrap_or_default();
    let table_size = stacks.len() as i64 + 1;
    if !(0..table_size).contains(&your_seat) {
        return None;
    }
    let seat_of = |e: &Value| e.get("seat").and_then(Value::as_i64);
    let others = (0..table_size).filter(|s| *s != your_seat);
    let mut live: Vec<i64> = others
        .zip(stacks.iter())
        .filter(|(seat, stack)| **stack > 0 || history.iter().any(|e| seat_of(e) == Some(*seat)))
        .map(|(seat, _)| seat)
        .collect();
    live.push(your_seat);
    live.sort_unstable();
    let small_blind = history
        .iter()
        .find(|e| e.get("action").and_then(Value::as_str) == Some("post_small_blind"))
        .and_then(|e| seat_of(e))?;
    let index = live.iter().position(|s| *s == small_blind)?;
    match live.len() {
        0 | 1 => None,
        2 => Some(small_blind),
        n => Some(live[(index + n - 1) % n]),
    }
}

/// The Layer 1 client `hello` frame.
///
/// The first five fields are declared in the exact order the frame has
/// always gone on the wire (the `json!` map it replaced serialized its keys
/// sorted), so a client that declares nothing sends byte-identical text to
/// earlier releases, whatever `serde_json` features the final binary
/// enables. `supported_games` (chipzen-ai/chipzen-sdk#172) is appended
/// **last** and only when declared: the platform reads an absent
/// declaration as "poker only", which is what every deployed bot relies
/// on, while an empty list means "supports nothing". `supported_games` is
/// on the server's handshake field allowlist; any other key closes the
/// socket.
#[derive(Serialize)]
struct ClientHello<'a> {
    client_name: &'a str,
    client_version: &'a str,
    match_id: &'a str,
    supported_versions: &'a [&'a str],
    #[serde(rename = "type")]
    kind: &'static str,
    #[serde(skip_serializing_if = "Option::is_none")]
    supported_games: Option<&'a [String]>,
}

/// Send a `turn_action` envelope echoing `request_id`.
pub(crate) async fn send_turn_action<W: MessageWriter>(
    writer: &mut W,
    match_id: &str,
    request_id: impl Serialize,
    action: FallbackAction,
) -> Result<(), Error> {
    let (action_str, params) = action.to_wire();
    let payload = json!({
        "type": "turn_action",
        "match_id": match_id,
        "request_id": request_id,
        "action": action_str,
        "params": params,
    });
    writer.send(payload.to_string()).await
}

/// Run `bot.decide(state)` with timing + safe_mode handling, returning
/// `(action, latency_ms)`.
///
/// A panic in `decide()` is caught. Under `safe_mode` it is folded to a
/// safe-fallback action (so a transient bug doesn't forfeit a competitive
/// match); under `safe_mode = false` it surfaces as [`Error::BotDecision`]
/// so the caller treats it as terminal. If `decide()` returns an action
/// that isn't legal for the current `valid_actions`, the safe fallback is
/// substituted regardless of `safe_mode` (mirrors the existing Rust + JS
/// behavior). An `Action::AllIn` is first resolved to the shove the table
/// offers (see [`_resolve_all_in`]), so it is never swapped for the fallback.
/// Each substitution is reported on stderr (see [`crate::replaced`]).
///
/// Errors from [`_safe_fallback_action`] (an empty `valid_actions`)
/// propagate: there is nothing legal left to send.
fn decide_timed<B: Bot>(
    bot: &mut B,
    state: &GameState,
    msg: &Value,
    safe_mode: bool,
    replaced: &mut ReplacedAnswers,
) -> Result<(FallbackAction, f64), Error> {
    let start = std::time::Instant::now();
    let show_panic = !safe_mode || replaced.shows_panics();
    let outcome = std::panic::catch_unwind(AssertUnwindSafe(|| {
        if show_panic {
            bot.decide(state)
        } else {
            without_panic_message(|| bot.decide(state))
        }
    }));
    let latency_ms = start.elapsed().as_secs_f64() * 1000.0;

    let action = match outcome {
        Ok(action) => _resolve_all_in(action, &state.valid_actions, state.max_raise),
        Err(payload) => {
            let detail = panic_message(payload.as_ref());
            if !safe_mode {
                return Err(Error::BotDecision(detail));
            }
            // safe_mode: fold the panic into a safe action so the match
            // continues. valid_actions drives check-vs-fold-vs-first-valid.
            let fallback = _safe_fallback_action_for(&state.valid_actions, Some(state))?;
            replaced.report(
                &format!("decide() crashed: {detail}"),
                &fallback.to_wire().0,
            );
            return Ok((fallback, latency_ms));
        }
    };

    if action_is_legal(&action, &state.valid_actions) {
        Ok((FallbackAction::Typed(action), latency_ms))
    } else {
        let valid = msg
            .get("valid_actions")
            .and_then(|v| v.as_array())
            .map(|arr| {
                arr.iter()
                    .filter_map(|v| v.as_str().map(String::from))
                    .collect::<Vec<_>>()
            })
            .unwrap_or_else(|| state.valid_actions.clone());
        let fallback = _safe_fallback_action_for(&valid, Some(state))?;
        let reason = format!(
            "decide() returned {}, not one of {}",
            action.kind().as_str(),
            valid.join(", ")
        );
        replaced.report(&reason, &fallback.to_wire().0);
        replaced.not_offered.get_or_insert(reason);
        Ok((fallback, latency_ms))
    }
}

/// Invoke a bot lifecycle hook with the same safe-mode guard as
/// [`decide_timed`] (chipzen-ai/chipzen-sdk#80).
///
/// A panic in a lifecycle/stats hook must never tear down the WS session:
/// historically it unwound through the session loop, the reconnect path
/// obscured the real failure, and the bot zombied into an auto-substitute
/// forfeit. The panic is caught and reported loudly on stderr (the default
/// panic hook has already printed the panic location/backtrace); the
/// session continues. Under `safe_mode = false` (dev/eval) it surfaces as
/// [`Error::BotDecision`] so the bug is terminal — mirroring `decide()`.
pub(crate) fn call_hook<F: FnOnce()>(name: &str, safe_mode: bool, hook: F) -> Result<(), Error> {
    match std::panic::catch_unwind(AssertUnwindSafe(hook)) {
        Ok(()) => Ok(()),
        Err(payload) => {
            let detail = panic_message(payload.as_ref());
            log_line!(
                "chipzen-sdk: bot {name}() panicked; ignoring it and continuing the session \
                 (chipzen-ai/chipzen-sdk#80): {detail}"
            );
            if safe_mode {
                Ok(())
            } else {
                Err(Error::BotDecision(detail))
            }
        }
    }
}

/// Best-effort extraction of a panic message from the `catch_unwind`
/// payload (the common `&str` / `String` cases; otherwise a generic note).
pub(crate) fn panic_message(payload: &(dyn std::any::Any + Send)) -> String {
    if let Some(s) = payload.downcast_ref::<&str>() {
        (*s).to_string()
    } else if let Some(s) = payload.downcast_ref::<String>() {
        s.clone()
    } else {
        "decide() panicked".to_string()
    }
}

fn action_is_legal(action: &Action, valid: &[String]) -> bool {
    let needed = action.kind().as_str();
    valid.iter().any(|v| v == needed)
}

/// A safe-fallback selection resolved from the server's `valid_actions`.
///
/// `Typed` carries one of the [`Action`]s this SDK models. `Raw` is the
/// escape hatch for an action string it does *not* model — an unmodelled
/// variant table's action, or a `raise` whose amount the fallback path
/// cannot know. A `Raw` action is echoed verbatim on the wire with empty
/// `params`, exactly mirroring the Python SDK's
/// `Action(action=valid_actions[0])`.
///
/// Kept as a separate fallback-only type: an action kind [`Action`] does
/// not model yet still needs an answer, and bots only ever *return* an
/// [`Action`]. (2-7 Triple Draw's `draw` and Pineapple OFC's `place` are
/// modelled, so their fallbacks are a typed stand pat and a typed default
/// placement.)
#[doc(hidden)]
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum FallbackAction {
    /// One of the action kinds this SDK models.
    Typed(Action),
    /// An action string echoed verbatim, with empty `params`.
    Raw(String),
}

impl FallbackAction {
    /// Serialize to the `(action, params)` pair of the `turn_action`
    /// payload — the owned-string counterpart of [`Action::to_wire`].
    pub fn to_wire(&self) -> (String, Value) {
        match self {
            FallbackAction::Typed(action) => {
                let (name, params) = action.to_wire();
                (name.to_string(), params)
            }
            FallbackAction::Raw(name) => (name.clone(), json!({})),
        }
    }
}

/// Turn an `Action::AllIn` into the shove the table offers.
///
/// Poker tables offer no `all_in` action: a shove is `raise` to `max_raise`
/// (POKER-GAME-STATE-PROTOCOL section 2), and an `all_in` not in
/// `valid_actions` used to be swapped for the check/fold fallback. So an
/// all-in is resolved against the offered actions at send time:
/// `Action::Raise(max_raise)` when `raise` is offered, else `Action::Call`
/// when `call` is offered (a call is capped at your stack), else
/// `Action::Check`. A table that does offer `all_in` gets it as is. Every
/// other action is returned unchanged.
pub fn _resolve_all_in(action: Action, valid_actions: &[String], max_raise: i64) -> Action {
    let offered = |name: &str| valid_actions.iter().any(|a| a == name);
    if action != Action::AllIn || offered("all_in") {
        return action;
    }
    if offered("raise") {
        Action::Raise(max_raise.max(0) as u64)
    } else if offered("call") {
        Action::Call
    } else {
        Action::Check
    }
}

/// Pick a safe action from the legal set: prefer `check`, else `fold`,
/// else a **stand pat** on a 2-7 Triple Draw draw turn (`["draw"]`, where
/// the stand pat is also the server's own timeout substitute), else an
/// **empty placement** on a Pineapple OFC turn (`["place"]`; with no turn
/// state there is nothing to place, so the server applies its own default,
/// see [`_safe_fallback_action_for`]), else the **first valid action** the
/// server offered. Public-but-hidden so the conformance harness can use the
/// same logic when it doesn't have a real bot to drive.
///
/// This mirrors the Python SDK's `_safe_fallback_action`
/// (`packages/python/src/chipzen/client.py`) so both SDKs degrade
/// identically. The first-valid branch matters when the bot is seated at a
/// table whose action set it does not model (a variant table offering only
/// `["draw"]`): blindly answering `check`/`fold` there is rejected, retried,
/// rejected again, and the bot spins until the auto-substitute streak limit
/// kills the match (chipzen-ai/Chipzen#4244). Taking that branch is logged
/// at warn level on stderr — degrading silently is worse than degrading
/// loudly.
///
/// # Errors
///
/// [`Error::Protocol`] when `valid_actions` is empty: the server offered
/// nothing legal, so there is no action to fall back to. An explicit error
/// beats guessing `fold` and having it rejected forever.
pub fn _safe_fallback_action(valid_actions: &[String]) -> Result<FallbackAction, Error> {
    _safe_fallback_action_for(valid_actions, None)
}

/// [`_safe_fallback_action`] with the turn's state, which a Pineapple OFC
/// turn (`["place"]`, no check, no fold) needs: there the fallback is the
/// protocol's default placement built from `state` (see
/// [`_ofc_default_placement`]). The session passes the state of the turn
/// being answered, and on an `action_rejected` the state of the turn it
/// rejects (`None` for a turn this session never saw).
pub fn _safe_fallback_action_for(
    valid_actions: &[String],
    state: Option<&GameState>,
) -> Result<FallbackAction, Error> {
    if valid_actions.iter().any(|a| a == "check") {
        return Ok(FallbackAction::Typed(Action::Check));
    }
    if valid_actions.iter().any(|a| a == "fold") {
        return Ok(FallbackAction::Typed(Action::Fold));
    }
    // A 2-7 Triple Draw draw turn offers exactly `["draw"]`: no check, no
    // fold. A stand pat is legal in every draw phase and is the protocol's
    // timeout default (DRAW27-GAME-STATE-PROTOCOL.md section 5.5).
    if valid_actions.iter().any(|a| a == "draw") {
        return Ok(FallbackAction::Typed(Action::stand_pat()));
    }
    // A Pineapple OFC turn offers exactly `["place"]`. The protocol's default
    // placement is also the server's own timeout substitute
    // (OFC-GAME-STATE-PROTOCOL.md section 5.9).
    if valid_actions.iter().any(|a| a == "place") {
        return Ok(FallbackAction::Typed(_ofc_default_placement(state)));
    }

    let Some(first) = valid_actions.first() else {
        return Err(Error::Protocol(
            "no safe fallback action available: the server offered an empty valid_actions list"
                .to_string(),
        ));
    };

    log_line!(
        "chipzen-sdk: neither `check` nor `fold` is legal here (valid_actions={valid_actions:?}); \
         falling back to the first valid action {first:?}. This bot does not model the action set \
         of the table it is seated at (chipzen-ai/Chipzen#4244)."
    );

    Ok(match first.as_str() {
        // `check` / `fold` are handled above; the remaining modelled kinds
        // that need no params map to a typed action.
        "call" => FallbackAction::Typed(Action::Call),
        "all_in" => FallbackAction::Typed(Action::AllIn),
        // Everything else — an unmodelled variant action, or `raise` whose
        // amount this path cannot know — is echoed verbatim, as Python does.
        _ => FallbackAction::Raw(first.clone()),
    })
}

/// Pineapple OFC: the protocol's default placement
/// (OFC-GAME-STATE-PROTOCOL.md section 5.9), which is also what the server
/// substitutes for a seat that times out: each card goes to the row with
/// the most remaining capacity, ties toward the back (`bottom`, then
/// `middle`, then `top`). The first `state.place` of `state.cards_to_place`
/// are placed and the next `state.must_discard` are discarded, so the result
/// is legal for any state the server sends.
///
/// Without a state (an `action_rejected` for a turn this session never saw)
/// it is an empty placement, which the server rejects and then applies its
/// own default for, as it would for no answer at all.
pub fn _ofc_default_placement(state: Option<&GameState>) -> Action {
    let Some(state) = state else {
        return Action::place(Vec::<(String, String)>::new(), Vec::<String>::new());
    };
    let mut capacity = state.row_capacity.clone();
    // Back to front, then any row name this release has not heard of.
    let mut order: Vec<String> = ["bottom", "middle", "top"]
        .into_iter()
        .filter(|name| capacity.contains_key(*name))
        .map(String::from)
        .collect();
    for name in capacity.keys() {
        if !order.contains(name) {
            order.push(name.clone());
        }
    }

    let cards = &state.cards_to_place;
    let place = usize::try_from(state.place).unwrap_or(0).min(cards.len());
    let mut placements: Vec<(String, String)> = Vec::new();
    for card in &cards[..place] {
        let mut best: Option<&String> = None;
        for row in &order {
            let free = capacity.get(row).copied().unwrap_or(0);
            let best_free = best.and_then(|b| capacity.get(b).copied()).unwrap_or(0);
            // Strictly greater, so a tie keeps the row nearer the back.
            if free > best_free {
                best = Some(row);
            }
        }
        let Some(best) = best else { break };
        placements.push((card.clone(), best.clone()));
        if let Some(free) = capacity.get_mut(best) {
            *free -= 1;
        }
    }
    let discard_end = place
        .saturating_add(usize::try_from(state.must_discard).unwrap_or(0))
        .min(cards.len());
    Action::place(placements, &cards[place..discard_end])
}

/// Pull `match_id` out of a Chipzen WebSocket URL. Path shape is
/// `.../ws/match/<match_id>/...`. Returns an empty string if the URL
/// doesn't match the expected pattern. Permissive on the inner shape
/// — server-side IDs may be UUIDs, shortened hashes, or namespaced
/// strings like `m_abc_123`.
pub fn _extract_match_id(url: &str) -> String {
    let needle = "/ws/match/";
    let Some(start) = url.find(needle) else {
        return String::new();
    };
    let after = &url[start + needle.len()..];
    let end = after.find(['/', '?', '#']).unwrap_or(after.len());
    after[..end].to_string()
}

// ---------------------------------------------------------------------------
// Real WebSocket adapters — bridge tokio-tungstenite to the trait surface
// ---------------------------------------------------------------------------

struct WsReader<'a, S>
where
    S: StreamExt<Item = Result<Message, WsError>> + Unpin,
{
    inner: &'a mut S,
    close_code: Option<u16>,
    close_reason: Option<String>,
}

#[async_trait]
impl<'a, S> MessageReader for WsReader<'a, S>
where
    S: StreamExt<Item = Result<Message, WsError>> + Unpin + Send,
{
    async fn next(&mut self) -> Result<Option<String>, Error> {
        loop {
            match self.inner.next().await {
                Some(Ok(Message::Text(t))) => return Ok(Some(t.to_string())),
                Some(Ok(Message::Ping(_))) => {
                    // Tungstenite auto-replies to control pings, but
                    // some peers send Ping as a Text-style heartbeat.
                    // Surface it so the session loop's `ping` handler
                    // can respond if needed.
                    continue;
                }
                Some(Ok(Message::Close(frame))) => {
                    self.close_code = frame.as_ref().map(|f| u16::from(f.code));
                    self.close_reason = frame.map(|f| f.reason.to_string());
                    return Ok(None);
                }
                None => return Ok(None),
                Some(Ok(_)) => continue, // binary, pong, etc.
                Some(Err(e)) => return Err(Error::from(e)),
            }
        }
    }

    fn close_code(&self) -> Option<u16> {
        self.close_code
    }

    fn close_reason(&self) -> Option<String> {
        self.close_reason.clone()
    }
}

struct WsWriter<'a, S>
where
    S: SinkExt<Message, Error = WsError> + Unpin,
{
    inner: &'a mut S,
}

#[async_trait]
impl<'a, S> MessageWriter for WsWriter<'a, S>
where
    S: SinkExt<Message, Error = WsError> + Unpin + Send,
{
    async fn send(&mut self, payload: String) -> Result<(), Error> {
        self.inner
            .send(Message::Text(payload))
            .await
            .map_err(Error::from)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Panics, raises (which is not offered) and checks, in that order, for ever.
    struct Unsteady(u32);
    impl Bot for Unsteady {
        fn decide(&mut self, _: &GameState) -> Action {
            self.0 += 1;
            match self.0 % 3 {
                1 => panic!("no such range"),
                2 => Action::Raise(40),
                _ => Action::Check,
            }
        }
    }

    #[test]
    fn each_answer_the_sdk_replaces_is_reported_and_still_sent() {
        let msg = json!({
            "type": "turn_request",
            "request_id": "r1",
            "valid_actions": ["fold", "check"],
            "state": {"phase": "flop"},
        });
        let state = parse_turn(&msg, &Seats::default());
        let mut replaced = ReplacedAnswers::new(None, None);
        let mut bot = Unsteady(0);
        // Beyond the point where the panic messages stop.
        for (turn, expected) in [1, 2, 2, 3, 4, 4, 5, 6, 6].into_iter().enumerate() {
            let (action, _) = decide_timed(&mut bot, &state, &msg, true, &mut replaced).unwrap();
            assert_eq!(action.to_wire().0, "check");
            assert_eq!(replaced.count, expected, "turn {turn}");
        }
        assert!(decide_timed(&mut bot, &state, &msg, false, &mut replaced).is_err());
        assert_eq!(replaced.count, 6); // not replaced: the panic ends the bot
    }
}
