//! External-API remote-play entry point: [`run_external_bot`].
//!
//! Where [`crate::run_bot`] connects a bot to a *known* match URL (the
//! containerized/upload path — the platform's executor hands the container
//! its `/ws/match/{match_id}/{participant_id}` URL), this module implements
//! the **external-API remote-play** path: a developer runs their bot on
//! their own machine, authenticates with a long-lived `cz_extbot_` token,
//! and the platform matches and dispatches them exactly like any other
//! competitor.
//!
//! The flow (documented in `docs/EXTERNAL-API-BOT-PROTOCOL.md`):
//!
//! ```text
//! lobby WS  /ws/external/bot/{bot_id}      (token in authenticate frame)
//!     -> client "hello" after the server's (client_name, client_version, capabilities)
//!     -> "matched" notify (carries match_id + gateway_ws_url)
//!     -> per-match gateway WS  /ws/external/match/{mid}/{pid}
//!                               (token in Sec-WebSocket-Protocol header)
//!     -> two-layer bot handshake + game loop to match_end
//! ```
//!
//! The **match data plane is identical** to the containerized path, so the
//! game loop here reuses [`crate::_run_session`] verbatim — the only
//! external-API-specific code is the lobby connection and the per-match
//! gateway handshake. A developer writes ONE [`Bot`] and it works on both
//! paths.
//!
//! The lobby is held open for the bot's whole session and each `matched`
//! plays in its own task, so the lobby heartbeat is answered even while a
//! multi-minute match is in flight. This is what lets a single connection
//! serve a whole tournament (the bot is "checked in" via lobby presence and
//! matched once per round). Match-task ownership is hoisted above the lobby
//! session so a lobby reconnect doesn't kill in-flight matches, and a
//! dropped gateway socket reconnects and resumes via the server's
//! `reconnected` / `pending_request` frame.
//!
//! The lobby also watches its own liveness (see [`LobbySilenceTimeout`]): a
//! lobby that hears nothing at all for the timeout is dropped and
//! reconnected, which catches a half-open socket after the host sleeps
//! (chipzen-ai/chipzen-sdk#136).

use crate::client::{
    default_user_agent, match_over_log, seat_replaced_log, MessageReader, MessageWriter,
    SessionContext,
};
use crate::close_codes::protocol_close_log;
use crate::config::{
    _flag_file_or_env, load_chipzen_config, resolve_token, resolve_url, ChipzenConfig,
    BOT_ID_ENV_VAR, TOKEN_ENV_VAR,
};
use crate::connect::{connect_to_chipzen, EnvName};
use crate::error::Error;
use crate::lobby_challenges::{ChallengeDesk, INBOUND_CHALLENGES};
use crate::lobby_liveness::{lobby_silence_log, LobbyLiveness, LobbySilenceTimeout};
use crate::lobby_retry::{cause_of_error, Cause, LobbyClose, LobbyRetry};
use crate::match_end::{MatchEndLog, SeatWatch};
use crate::play::{AnyBot, Player};
use crate::replaced::log_line;
use crate::retry::RetryPolicy;
use async_trait::async_trait;
use futures_util::stream::{FuturesUnordered, StreamExt};
use serde_json::{json, Value};
use std::collections::HashSet;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;
use tokio::task::JoinSet;

/// Sentinel subprotocol that marks the `cz_extbot_` token in the
/// `Sec-WebSocket-Protocol` header (CZ issue 2932 moved the token off the
/// query string, where it leaked into proxy access logs). Must match the
/// value the platform's api gateway expects.
pub const BOT_TOKEN_SUBPROTOCOL: &str = "chipzen-bot-token";

/// How long the lobby loop blocks on a single `recv` before waking to
/// re-check the stop signal (milliseconds). Short enough that a stop is
/// honored promptly; long enough that the loop isn't a busy-wait. Stored in
/// an atomic so tests can shrink it (mirrors the Python suite's monkeypatch
/// of `_LOBBY_RECV_TIMEOUT_S`).
static LOBBY_RECV_TIMEOUT_MS: AtomicU64 = AtomicU64::new(2_000);

fn lobby_recv_timeout() -> Duration {
    Duration::from_millis(LOBBY_RECV_TIMEOUT_MS.load(Ordering::Relaxed))
}

/// Override the lobby recv timeout. Hidden test hook — not part of the
/// supported API.
#[doc(hidden)]
pub fn _set_lobby_recv_timeout_ms(ms: u64) {
    LOBBY_RECV_TIMEOUT_MS.store(ms, Ordering::Relaxed);
}

/// On teardown, how long to let still-in-flight matches finish before
/// cancelling them, so nothing is left orphaned.
const MATCH_DRAIN_GRACE: Duration = Duration::from_secs(5);

/// A game with its own clock (Big Bad Bots): the longest wait between two
/// reconnect attempts, because the clock runs meanwhile.
const OWN_CLOCK_MAX_BACKOFF_MS: u64 = 4_000;

/// The same: how many connections in a row may bring no new request before the
/// SDK stops. The server gives a seat back 5 times in a match.
const MAX_STALLED_CONNECTIONS: u32 = 5;

/// The same: a match connection that is dead without being closed is dropped
/// within 10 s, and a connection attempt nobody answers is given up after 10 s.
const OWN_CLOCK_KEEPALIVE: Keepalive = Keepalive {
    interval: Duration::from_secs(5),
    pong_timeout: Duration::from_secs(5),
    open_timeout: Duration::from_secs(10),
};

const DEFAULT_CLIENT_NAME: &str = "chipzen-sdk-rust";

/// Build the `Sec-WebSocket-Protocol` offer that carries the bot token:
/// `[sentinel, token]`. The sentinel marks "the next value is my bot
/// token"; the api gateway extracts the token from this header (so it never
/// appears in any access log / URL) and echoes the sentinel back on accept.
pub fn bot_token_subprotocols(token: &str) -> Vec<String> {
    vec![BOT_TOKEN_SUBPROTOCOL.to_string(), token.to_string()]
}

/// Strip any path/query from a URL, keeping scheme + host(:port) only.
/// Tolerates a bare `host:port` without a scheme (defaults to `wss`).
fn normalise_base(url: &str) -> String {
    let (scheme, rest) = match url.split_once("://") {
        Some((s, r)) => (s, r),
        None => ("wss", url),
    };
    // Authority ends at the first '/', '?' or '#'.
    let end = rest.find(['/', '?', '#']).unwrap_or(rest.len());
    let authority = &rest[..end];
    format!("{scheme}://{authority}")
}

/// Split a ws/wss URL into `(scheme, authority)` where authority is
/// `host[:port]`. Mirrors [`normalise_base`]'s parsing.
fn split_origin(url: &str) -> (&str, &str) {
    let (scheme, rest) = match url.split_once("://") {
        Some((s, r)) => (s, r),
        None => ("wss", url),
    };
    let end = rest.find(['/', '?', '#']).unwrap_or(rest.len());
    (scheme, &rest[..end])
}

/// Resolve the `matched.gateway_ws_url` path against the lobby origin.
///
/// The `matched` notification carries `gateway_ws_url` as a *path*
/// (`/ws/external/match/{mid}/{pid}`). The `cz_extbot_` token is NOT on the
/// query string — it travels in the `Sec-WebSocket-Protocol` header.
///
/// A server that returns a full URL is honored ONLY if it stays on the same
/// origin as the lobby and does not downgrade `wss` → `ws` — otherwise the bot
/// token would be sent to an attacker-/misconfig-supplied host (or in
/// cleartext). A relative path is re-anchored to the lobby origin, so it's
/// inherently same-origin.
///
/// # Errors
/// Returns [`Error::UntrustedGateway`] if `gateway_ws_path` is an absolute URL
/// on a different origin than the lobby, or downgrades a `wss` lobby to `ws`.
pub fn resolve_gateway_url(lobby_url: &str, gateway_ws_path: &str) -> Result<String, Error> {
    if gateway_ws_path.starts_with("ws://") || gateway_ws_path.starts_with("wss://") {
        let lobby_base = normalise_base(lobby_url);
        let (lobby_scheme, lobby_authority) = split_origin(&lobby_base);
        let (gw_scheme, gw_authority) = split_origin(gateway_ws_path);
        let downgrade = lobby_scheme == "wss" && gw_scheme != "wss";
        if gw_authority != lobby_authority || downgrade {
            return Err(Error::UntrustedGateway(format!(
                "{gateway_ws_path:?}: cross-origin or insecure relative to lobby \
                 {lobby_scheme}://{lobby_authority} (the bot token must not be sent to a \
                 different host or in cleartext)"
            )));
        }
        return Ok(gateway_ws_path.to_string());
    }
    Ok(format!("{}{}", normalise_base(lobby_url), gateway_ws_path))
}

/// Parse a WS frame into a JSON object (`{}` on non-object / bad JSON).
fn loads(raw: &str) -> Value {
    match serde_json::from_str::<Value>(raw) {
        Ok(v @ Value::Object(_)) => v,
        _ => json!({}),
    }
}

/// Whether the server's lobby `hello` lists `capability`.
fn offers(server_hello: &Value, capability: &str) -> bool {
    server_hello["capabilities"]
        .as_array()
        .is_some_and(|list| list.iter().any(|item| item == capability))
}

/// One per-match result collected during a session.
#[derive(Debug, Clone)]
pub struct MatchResult {
    /// The match id, when known (from the `match_end` payload).
    pub match_id: Option<String>,
    /// The full `match_end` payload on a clean finish, or `None` if the
    /// match was abandoned after exhausting the reconnect budget, or the
    /// server ended it with a terminal 4xxx close (logged to stderr with the
    /// code and reason).
    pub end: Option<Value>,
}

/// Options for [`run_external_bot`]. Mirrors the Python kwargs.
#[derive(Debug, Clone, Default)]
pub struct RunExternalOptions {
    /// External-API bot UUID. Used to build the lobby URL when `url` is not
    /// given; falls back to `[external_api].bot_id` in `chipzen.toml`.
    pub bot_id: Option<String>,
    /// Target environment. `None` consults `$CHIPZEN_ENV` then defaults to
    /// `prod`.
    pub env: Option<EnvName>,
    /// Explicit full lobby URL (`wss://.../ws/external/bot/{bot_id}`).
    /// Overrides `bot_id` / `env` URL derivation when set.
    pub url: Option<String>,
    /// Long-lived `cz_extbot_` API token. Falls back to
    /// `[external_api].token` in `chipzen.toml`. Required.
    pub token: Option<String>,
    /// Pre-loaded config, to avoid a second filesystem stat.
    pub config: Option<ChipzenConfig>,
    /// Reconnect-pacing policy for both lobby drops and mid-match gateway
    /// drops. `None` uses [`RetryPolicy::default`]. For the lobby,
    /// `max_reconnect_attempts` is a limit only until the lobby has let this
    /// process in once. After that it is the number of tries at the policy's
    /// pace; then the waits grow from 20 to 60 seconds, without a limit. `0`
    /// turns reconnecting off. Lobby waits are shortened at random by up to a
    /// quarter.
    pub retry_policy: Option<RetryPolicy>,
    /// Sent in the lobby and per-match `hello`. Defaults to
    /// `chipzen-sdk-rust`.
    pub client_name: Option<String>,
    /// Sent in the lobby and per-match `hello`. Defaults to the crate
    /// version.
    pub client_version: Option<String>,
    /// When `true` (default), a panic in `decide()` is folded; `false`
    /// propagates it as a terminal [`Error::BotDecision`].
    pub safe_mode: Option<bool>,
    /// Stop after this many matches complete. `None` runs until the
    /// bot is evicted. `Some(1)` plays a single challenge.
    pub max_matches: Option<u64>,
    /// Override the WS `User-Agent`. Defaults to `chipzen-sdk-rust/<version>`.
    pub user_agent: Option<String>,
    /// The games this client can actually play, declared in the lobby `hello`
    /// and in each per-match `hello` as `supported_games`. `None` (the default)
    /// omits the field, which the platform reads as "poker only", so the default
    /// `hello` is unchanged. An empty list is left out in the lobby and sent as
    /// is to a match. See
    /// [`crate::RunBotOptions::supported_games`].
    pub supported_games: Option<Vec<String>>,
    /// How long the lobby may go without receiving any frame before the SDK
    /// treats the socket as dead, drops it and reconnects with the
    /// `retry_policy` backoff. The default (45 seconds) is three missed
    /// server pings. This is what notices a lobby the server closed while the
    /// host was asleep (chipzen-ai/chipzen-sdk#136). In-flight matches are not
    /// affected: they play on their own sockets.
    /// [`LobbySilenceTimeout::Off`] turns the check off. Sends nothing new on
    /// the wire.
    pub lobby_silence_timeout: LobbySilenceTimeout,
}

// ---------------------------------------------------------------------------
// CLI helper — the Rust equivalent of `chipzen run-external <bot.py>`.
// ---------------------------------------------------------------------------

/// Parsed `run-external` flags, mirroring the Python CLI
/// (`--env`/`--token`/`--bot-id`/`--max-matches`/`--no-safe-mode`).
///
/// Rust cannot dynamically load a bot from a file the way Python's
/// `chipzen run-external my_bot.py` does — a Rust bot is compiled into a
/// binary. The equivalent is [`run_external_cli`]: wire it into your own
/// bot binary's `main` (the scaffolded starter does this for you) and it
/// loads `chipzen.toml`, resolves the env-aware lobby URL, and runs your
/// bot via [`run_external_bot`]. Build this struct however you like — from
/// `clap`, from env vars, or by hand — so this crate stays argument-parser
/// agnostic.
#[derive(Debug, Clone, Default)]
pub struct RunExternalArgs {
    /// `--env prod|staging|local`. `None` consults `$CHIPZEN_ENV` then
    /// defaults to `prod`.
    pub env: Option<EnvName>,
    /// `--token`. Overrides `[external_api].token` in `chipzen.toml`.
    pub token: Option<String>,
    /// `--bot-id`. Overrides `[external_api].bot_id`. Required when no
    /// `[external_api].url` is configured.
    pub bot_id: Option<String>,
    /// `--max-matches`. `None` keeps running (tournament
    /// check-in); `Some(1)` plays a single challenge.
    pub max_matches: Option<u64>,
    /// `--no-safe-mode` sets this to `false` (let a `decide()` panic crash
    /// the process). Defaults to `true`.
    pub safe_mode: bool,
    /// The games this bot can actually play, declared in the lobby `hello` and in
    /// each per-match `hello` as `supported_games`. Unlike the flags above this is usually
    /// fixed in your bot's code rather than read from the command line.
    /// `None` (the default) omits the field ("poker only"). See
    /// [`RunExternalOptions::supported_games`].
    pub supported_games: Option<Vec<String>>,
}

impl RunExternalArgs {
    /// A default args set with `safe_mode` on — the common case.
    pub fn new() -> Self {
        Self {
            env: None,
            token: None,
            bot_id: None,
            max_matches: None,
            safe_mode: true,
            supported_games: None,
        }
    }

    /// The [`RunExternalOptions`] that [`run_external_cli`] runs with.
    fn into_options(self) -> RunExternalOptions {
        RunExternalOptions {
            bot_id: self.bot_id,
            env: self.env,
            token: self.token,
            max_matches: self.max_matches,
            safe_mode: Some(self.safe_mode),
            supported_games: self.supported_games,
            ..Default::default()
        }
    }
}

/// The Rust equivalent of the `chipzen run-external` CLI: resolve config +
/// env URL + token from `args`, a discovered `chipzen.toml` or the
/// `CHIPZEN_BOT_ID` and `CHIPZEN_EXTBOT_TOKEN` variables, in that order, then
/// run `factory`'s bot via [`run_external_bot`].
///
/// Wire this into your bot binary's `main` — the scaffolded starter ships a
/// `run-external` subcommand that calls it. `factory` produces one bot per
/// match (`|| MyBot::default()`).
///
/// # Errors
///
/// Surfaces the same errors as [`run_external_bot`] (no token, no URL,
/// malformed config, or a terminal [`Error::BotDecision`] under
/// `safe_mode = false`).
pub async fn run_external_cli<B, F>(
    factory: F,
    args: RunExternalArgs,
) -> Result<Vec<MatchResult>, Error>
where
    // The compiler shows the next line when the type is no bot.
    B: AnyBot, // a `Bot` (poker), or another game's wrapper: `BigBadBots(my_bot)`
    F: Fn() -> B + Send + Sync + 'static,
{
    let config = load_chipzen_config(None)?;
    let file = config.as_ref();
    let mut options = args.into_options();
    options.bot_id = _flag_file_or_env(
        options.bot_id,
        file.and_then(|c| c.bot_id.as_ref()),
        std::env::var(BOT_ID_ENV_VAR).ok(),
    );
    options.token = _flag_file_or_env(
        options.token,
        file.and_then(|c| c.token.as_ref()),
        std::env::var(TOKEN_ENV_VAR).ok(),
    );
    options.config = config;
    run_external_bot(factory, options).await
}

// ---------------------------------------------------------------------------
// Transport seam — real impl wraps tokio-tungstenite; tests script it.
// ---------------------------------------------------------------------------

/// Opens lobby + gateway WebSocket connections. Abstracted so tests can
/// drive [`run_external_with_transport`] against scripted sockets, exactly
/// as the conformance harness drives `_run_session`.
///
/// A connection is returned as a boxed [`MessageReader`] + [`MessageWriter`]
/// pair. Implementors must be `Send + Sync + 'static` (a single transport is
/// shared across the lobby loop and every spawned match task).
///
/// Dropping both halves should drop the connection without a close
/// handshake: that is how the lobby abandons a socket that has gone silent,
/// since a half-open socket never answers a close frame.
#[async_trait]
pub trait LobbyTransport: Send + Sync + 'static {
    /// Open the lobby WS at `url`, sending `user_agent` on the handshake.
    async fn connect_lobby(
        &self,
        url: &str,
        user_agent: &str,
    ) -> Result<(Box<dyn MessageReader>, Box<dyn MessageWriter>), Error>;

    /// Open the per-match gateway WS at `url`. `token` travels in the
    /// `Sec-WebSocket-Protocol` header (see [`bot_token_subprotocols`]).
    async fn connect_gateway(
        &self,
        url: &str,
        token: &str,
        user_agent: &str,
    ) -> Result<(Box<dyn MessageReader>, Box<dyn MessageWriter>), Error>;

    /// [`connect_gateway`](Self::connect_gateway) for a game with its own
    /// clock (Big Bad Bots), which runs on while the connection is dead. The
    /// real transport pings the server on it every 5 s and gives an error when
    /// no pong comes within 5 s. The default is `connect_gateway`.
    async fn connect_gateway_keepalive(
        &self,
        url: &str,
        token: &str,
        user_agent: &str,
    ) -> Result<(Box<dyn MessageReader>, Box<dyn MessageWriter>), Error> {
        self.connect_gateway(url, token, user_agent).await
    }
}

/// How a connection notices that the other end is gone.
#[derive(Clone, Copy)]
struct Keepalive {
    /// From one WebSocket ping to the next.
    interval: Duration,
    /// How long the pong may take.
    pong_timeout: Duration,
    /// How long opening the connection may take.
    open_timeout: Duration,
}

/// Production transport: real tokio-tungstenite sockets.
struct WsTransport;

#[async_trait]
impl LobbyTransport for WsTransport {
    async fn connect_lobby(
        &self,
        url: &str,
        user_agent: &str,
    ) -> Result<(Box<dyn MessageReader>, Box<dyn MessageWriter>), Error> {
        ws_transport::connect(url, user_agent, None, None).await
    }

    async fn connect_gateway(
        &self,
        url: &str,
        token: &str,
        user_agent: &str,
    ) -> Result<(Box<dyn MessageReader>, Box<dyn MessageWriter>), Error> {
        ws_transport::connect(url, user_agent, Some(token), None).await
    }

    async fn connect_gateway_keepalive(
        &self,
        url: &str,
        token: &str,
        user_agent: &str,
    ) -> Result<(Box<dyn MessageReader>, Box<dyn MessageWriter>), Error> {
        let keepalive = Some(OWN_CLOCK_KEEPALIVE);
        ws_transport::connect(url, user_agent, Some(token), keepalive).await
    }
}

// ---------------------------------------------------------------------------
// Public entry point
// ---------------------------------------------------------------------------

/// Run a bot on the Chipzen external-API remote-play path.
///
/// Connects to the lobby, then plays every match the platform dispatches to
/// this bot (a single challenge, or every round of a tournament) until the bot
/// is evicted (a newer connection of the same bot took over) or `max_matches`
/// matches complete. When the lobby connection is lost it keeps trying to get
/// back, however long that takes; see [`RunExternalOptions::retry_policy`].
///
/// `factory` produces one bot instance per match. Pass a closure that
/// returns a fresh bot (`|| MyBot::default()`) for correct per-match state
/// when matches may overlap; the same closure can capture-and-clone shared
/// config. Each match runs in its own task on its own gateway socket.
///
/// Returns one [`MatchResult`] per match played this session.
///
/// # Errors
///
/// * [`Error::Protocol`] if no token can be resolved, neither a `url` nor a
///   `bot_id` is given or in `chipzen.toml`, or `lobby_silence_timeout`
///   is `After(Duration::ZERO)`.
/// * [`Error::InvalidBotId`] if the `bot_id` is not a UUID.
/// * [`Error::RetriesExhausted`] if the lobby refused every try, for example
///   because the token is not valid, until the retry budget ran out. A lobby
///   that could not be reached at all gives the last connection error.
/// * [`Error::LobbyClosed`] if the server ended the session with a final close,
///   such as 4002 (token revoked) or 4001 for a wrong bot id in `url`, or the
///   connection was lost and `max_reconnect_attempts` is 0.
/// * [`Error::BotDecision`] if `decide()` panics under `safe_mode = false`.
pub async fn run_external_bot<B, F>(
    factory: F,
    options: RunExternalOptions,
) -> Result<Vec<MatchResult>, Error>
where
    // The compiler shows the next line when the type is no bot.
    B: AnyBot, // a `Bot` (poker), or another game's wrapper: `BigBadBots(my_bot)`
    F: Fn() -> B + Send + Sync + 'static,
{
    run_external_with_transport(factory, options, Arc::new(WsTransport)).await
}

/// Testable core of [`run_external_bot`], generic over the transport.
///
/// `run_external_bot` calls this with the real `WsTransport`; tests pass a
/// scripted transport to exercise the lobby/gateway/reconnect logic without
/// a server.
pub async fn run_external_with_transport<B, F, T>(
    factory: F,
    options: RunExternalOptions,
    transport: Arc<T>,
) -> Result<Vec<MatchResult>, Error>
where
    B: AnyBot,
    F: Fn() -> B + Send + Sync + 'static,
    T: LobbyTransport,
{
    let config = match options.config {
        Some(c) => Some(c),
        None => load_chipzen_config(None)?,
    };

    // --- Resolve lobby URL + token + retry policy --------------------------
    let bot_id = options
        .bot_id
        .clone()
        .or_else(|| config.as_ref().and_then(|c| c.bot_id.clone()))
        .filter(|s| !s.is_empty());
    // A url in chipzen.toml is complete, so it needs no bot_id. With a bot_id,
    // connect_to_chipzen() below prefers that url too.
    let url = options.url.or_else(|| match bot_id {
        Some(_) => None,
        None => resolve_url(None, config.as_ref()).filter(|s| !s.is_empty()),
    });
    let (lobby_url, policy, resolved_token) = if let Some(url) = url {
        let policy = options.retry_policy.unwrap_or_default();
        let token = resolve_token(options.token.as_deref(), config.as_ref());
        (url, policy, token)
    } else {
        let Some(bot_id) = bot_id else {
            return Err(Error::Protocol(
                "run_external_bot() needs a lobby URL. Set url, or bot_id (or \
                 [external_api].bot_id / url in chipzen.toml)."
                    .to_string(),
            ));
        };
        let conn = connect_to_chipzen(&bot_id, options.env, options.retry_policy, config.clone())?;
        // An explicit token still wins over the config-file token.
        let token = match options.token.as_deref() {
            Some(t) => Some(t.to_string()),
            None => conn.token.clone(),
        };
        (conn.url, conn.retry_policy, token)
    };

    let Some(resolved_token) = resolved_token.filter(|t| !t.is_empty()) else {
        return Err(Error::Protocol(
            "run_external_bot() requires an external-API token (cz_extbot_...). Pass \
             token, or set [external_api].token in chipzen.toml."
                .to_string(),
        ));
    };
    let silence_timeout = options.lobby_silence_timeout.resolve()?;

    let client_version = options
        .client_version
        .clone()
        .unwrap_or_else(|| env!("CARGO_PKG_VERSION").to_string());
    let user_agent = options
        .user_agent
        .clone()
        .unwrap_or_else(default_user_agent);
    let client_name = options
        .client_name
        .clone()
        .unwrap_or_else(|| DEFAULT_CLIENT_NAME.to_string());
    let safe_mode = options.safe_mode.unwrap_or(true);

    let session = Arc::new(SessionParams {
        token: resolved_token,
        client_name,
        client_version,
        safe_mode,
        user_agent,
        policy,
        max_matches: options.max_matches,
        supported_games: options
            .supported_games
            .or_else(|| B::GAME.map(|game| vec![game.to_string()])),
        silence_timeout,
    });

    // Shared mutable session state — owned HERE, not by a single lobby
    // session, so in-flight matches survive a lobby reconnect.
    let results: Arc<Mutex<Vec<MatchResult>>> = Arc::new(Mutex::new(Vec::new()));
    let completed = Arc::new(AtomicU64::new(0));
    let stop = Arc::new(AtomicBool::new(false));
    let fatal: Arc<Mutex<Option<Error>>> = Arc::new(Mutex::new(None));
    // Ids of matches whose seat another connection of this bot took over.
    let replaced: Arc<Mutex<HashSet<String>>> = Arc::new(Mutex::new(HashSet::new()));
    // Ids of matches a task in `match_tasks` is still playing. Owned here for
    // the same reason as `match_tasks`: it must outlive a lobby reconnect.
    let live: Arc<Mutex<HashSet<String>>> = Arc::new(Mutex::new(HashSet::new()));
    let ends = Arc::new(MatchEndLog::default());
    let mut match_tasks: JoinSet<()> = JoinSet::new();
    // The bot that answers challenges, if it wants to. Also outlives a reconnect.
    let challenges = B::answers_challenges().then(|| ChallengeDesk::new(factory()));

    // --- Lobby session loop with reconnect/backoff -------------------------
    let mut retry = LobbyRetry::new(session.policy);
    let mut giveup: Option<Error> = None;

    while !stop.load(Ordering::SeqCst) {
        let mut close = LobbyClose::default();
        let run = run_lobby_once(
            &transport,
            &lobby_url,
            &factory,
            &session,
            &results,
            &completed,
            &stop,
            &fatal,
            &replaced,
            &live,
            &ends,
            &mut match_tasks,
            challenges.as_ref(),
            &mut close,
            retry.failures > 0,
        )
        .await;

        let error = match run {
            Ok(LobbyStatus::Stopped) => break,
            Ok(LobbyStatus::Evicted) => {
                log_line!("chipzen-sdk: lobby: evicted (replaced by a newer connection)");
                break;
            }
            Ok(LobbyStatus::Closed) => None,
            // connect() itself failed.
            Err(exc) => Some(exc),
        };
        if stop.load(Ordering::SeqCst) || fatal.lock().unwrap().is_some() {
            break;
        }

        // The lobby is gone. In-flight matches keep playing on their own
        // sockets; what happens next is up to LobbyRetry.
        if let Some(since) = close.established {
            retry.session_ended(since.elapsed());
        }
        if close.is_final() {
            giveup = Some(Error::LobbyClosed(format!(
                "the lobby ended the session: {}",
                close.text()
            )));
            break;
        }
        let cause = error.as_ref().map_or_else(|| close.cause(), cause_of_error);
        let Some(wait) = retry.next_wait(cause) else {
            giveup = Some(lobby_giveup(&retry, &close, error));
            break;
        };
        log_line!(
            "chipzen-sdk: lobby: not connected ({}); trying again in {:.1}s (attempt {})",
            error.map_or_else(|| close.text(), |e| e.to_string()),
            wait.as_secs_f64(),
            retry.failures
        );
        wait_unless_stopped(wait, &stop).await;
    }

    // --- Teardown: never orphan an in-flight match task --------------------
    drain_and_cancel(&mut match_tasks).await;

    if let Some(err) = fatal.lock().unwrap().take() {
        return Err(err);
    }
    if let Some(err) = giveup {
        return Err(err);
    }

    let out = std::mem::take(&mut *results.lock().unwrap());
    Ok(out)
}

/// Build the error for a lobby that is not tried again.
fn lobby_giveup(retry: &LobbyRetry, close: &LobbyClose, error: Option<Error>) -> Error {
    if let Some(error) = error {
        return error;
    }
    if retry.connected {
        // Only with max_reconnect_attempts = 0.
        return Error::LobbyClosed(
            "the lobby connection was lost, and max_reconnect_attempts = 0 turns reconnecting off"
                .to_string(),
        );
    }
    let why = match close.cause() {
        Cause::Token => "is the token valid and not revoked?".to_string(),
        _ => close.text(),
    };
    Error::RetriesExhausted {
        attempts: retry.failures,
        last_error: format!("the lobby refused the connection before its hello: {why}"),
    }
}

/// Wait before the next lobby try, but wake up when the session is over (its
/// last match just ended).
async fn wait_unless_stopped(wait: Duration, stop: &AtomicBool) {
    let until = tokio::time::Instant::now() + wait;
    while !stop.load(Ordering::SeqCst) {
        let left = until.saturating_duration_since(tokio::time::Instant::now());
        if left.is_zero() {
            break;
        }
        tokio::time::sleep(left.min(Duration::from_secs(1))).await;
    }
}

/// Immutable per-session parameters shared with every spawned match task.
struct SessionParams {
    token: String,
    client_name: String,
    client_version: String,
    safe_mode: bool,
    user_agent: String,
    policy: RetryPolicy,
    max_matches: Option<u64>,
    supported_games: Option<Vec<String>>,
    /// Silence that counts as a dead lobby, or `None` for no check.
    silence_timeout: Option<Duration>,
}

/// Why a single lobby connection ended.
enum LobbyStatus {
    /// Caller's stop signal fired or `max_matches` reached — do not reconnect.
    Stopped,
    /// The lobby evicted us (a newer connection replaced this one).
    Evicted,
    /// The lobby connection closed unexpectedly, or no frame arrived for the
    /// silence timeout (a half-open socket, for example after the host
    /// slept) — the caller may reconnect.
    Closed,
}

/// Hold ONE lobby connection and dispatch every `matched` it delivers.
///
/// Each `matched` is spawned into `match_tasks` (owned by the caller) so the
/// lobby heartbeat is answered during matches AND in-flight matches survive
/// a lobby reconnect — a match runs on its own gateway socket. A `matched`
/// for a match one of those tasks is still playing (its id is in `live`) is
/// ignored.
///
/// A `matched` for a match in `replaced` (its seat was taken over by another
/// connection of this bot) is ignored: playing it would take the seat back
/// from the connection that holds it.
///
/// `challenges` is `None` when the bot does not answer challenges: the capability
/// is then not declared.
///
/// `ends` logs one line when a match ends.
///
/// `close` takes whether the lobby let us in and how the socket closed.
#[allow(clippy::too_many_arguments)]
async fn run_lobby_once<B, F, T>(
    transport: &Arc<T>,
    lobby_url: &str,
    factory: &F,
    session: &Arc<SessionParams>,
    results: &Arc<Mutex<Vec<MatchResult>>>,
    completed: &Arc<AtomicU64>,
    stop: &Arc<AtomicBool>,
    fatal: &Arc<Mutex<Option<Error>>>,
    replaced: &Arc<Mutex<HashSet<String>>>,
    live: &Arc<Mutex<HashSet<String>>>,
    ends: &Arc<MatchEndLog>,
    match_tasks: &mut JoinSet<()>,
    challenges: Option<&ChallengeDesk>,
    close: &mut LobbyClose,
    after_failure: bool,
) -> Result<LobbyStatus, Error>
where
    B: AnyBot,
    F: Fn() -> B + Send + Sync + 'static,
    T: LobbyTransport,
{
    let (mut reader, mut writer) = transport
        .connect_lobby(lobby_url, &session.user_agent)
        .await?;

    // Lobby auth frame.
    writer
        .send(json!({ "type": "authenticate", "token": session.token }).to_string())
        .await?;

    let mut liveness = LobbyLiveness::new(session.silence_timeout);
    // Set once this connection opted in to inbound challenges.
    let mut desk: Option<&ChallengeDesk> = None;
    // Challenges the bot is still thinking about. An answer goes out on the
    // connection that delivered the challenge, so they end with it.
    let mut answers = FuturesUnordered::new();
    while !stop.load(Ordering::SeqCst) {
        let recv = tokio::select! {
            recv = tokio::time::timeout(lobby_recv_timeout(), reader.next()) => recv,
            Some(answer) = answers.next() => {
                if let Some(answer) = answer {
                    let answer: Value = answer;
                    if writer.send(answer.to_string()).await.is_err() {
                        log_line!(
                            "chipzen-sdk: lobby: challenge {}: the connection closed before \
                             the answer was sent",
                            answer["challenge_id"]
                        );
                    }
                }
                continue;
            }
        };
        let raw = match recv {
            // Periodic wake to re-check the stop signal and the lobby's
            // liveness. The server pings every 15s; total silence for the
            // timeout means the socket is dead even if it still looks open
            // (#136: host sleep, server already closed it). Returning drops
            // the reader and writer, which drops the socket without a close
            // handshake the dead peer would never answer.
            Err(_elapsed) => {
                if liveness.expired() {
                    log_line!("{}", lobby_silence_log(liveness.silent_for()));
                    return Ok(LobbyStatus::Closed);
                }
                continue;
            }
            Ok(Ok(Some(raw))) => raw,
            // Clean close.
            Ok(Ok(None)) => {
                close.code = reader.close_code();
                close.reason = reader.close_reason().unwrap_or_default();
                if close.is_replaced() {
                    // The `evict` frame got lost. Reconnecting would throw the
                    // other connection out, which would then do the same to us.
                    return Ok(LobbyStatus::Evicted);
                }
                return Ok(LobbyStatus::Closed);
            }
            // Transport error → treat as a drop the caller may reconnect.
            Ok(Err(_)) => return Ok(LobbyStatus::Closed),
        };

        liveness.mark();
        let msg = loads(&raw);
        match msg.get("type").and_then(|v| v.as_str()) {
            Some("ping") => {
                // A failed send means the socket is closed. Read on: an
                // `evict` may have arrived before the close.
                let _ = writer.send(json!({ "type": "pong" }).to_string()).await;
            }
            Some("hello") => {
                // The lobby let us in. Only the first hello is answered.
                if close.established.is_none() {
                    close.established = Some(tokio::time::Instant::now());
                    if after_failure {
                        log_line!("chipzen-sdk: lobby: connected again");
                    }
                    desk = challenges.filter(|_| offers(&msg, INBOUND_CHALLENGES));
                    let declared: &[&str] = match desk {
                        Some(_) => &[INBOUND_CHALLENGES],
                        None => &[],
                    };
                    // Declare only what this session handles. A failed send means
                    // the socket is closed: read on, as for the pong.
                    let mut hello = json!({
                        "type": "hello",
                        "client_name": session.client_name,
                        "client_version": session.client_version,
                        "capabilities": declared,
                    });
                    // Left out when empty: the server reads that as "poker only".
                    if let Some(games) = session.supported_games.as_ref().filter(|g| !g.is_empty())
                    {
                        hello["supported_games"] = json!(games);
                    }
                    let _ = writer.send(hello.to_string()).await;
                }
            }
            Some("matched") => {
                let gateway_path = msg
                    .get("gateway_ws_url")
                    .and_then(|v| v.as_str())
                    .unwrap_or("");
                let match_id = msg
                    .get("match_id")
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .to_string();
                // Untrusted gateway URL (cross-origin / downgrade) → skip this
                // match rather than send the token there.
                let gateway_url = match resolve_gateway_url(lobby_url, gateway_path) {
                    Ok(url) => url,
                    Err(_) => continue,
                };
                // On every lobby connect the platform re-sends `matched` for
                // each match this bot holds a seat in, so that a restarted
                // process can pick its match back up. This process still has
                // the match on its own gateway socket, and a second socket
                // would only be refused with `duplicate_participant`. A task
                // that has finished (or given up) no longer counts: that seat
                // may need a fresh attempt.
                if live.lock().unwrap().contains(&match_id) {
                    continue;
                }
                if replaced.lock().unwrap().contains(&match_id) {
                    // Held by another connection of this bot. Known narrow
                    // case: if that connection then dies, this lobby still
                    // gets the resume `matched` and ignores it, so the seat
                    // forfeits on the turn clock. Accepted: the server caps
                    // takeovers per seat at 3, so the trade is bounded, and a
                    // restarted process (empty `replaced`) picks the match
                    // back up.
                    continue;
                }

                // Marked live before the task starts, so a repeat on this same
                // socket is ignored too.
                let live_match = LiveMatch::new(live, &match_id);
                let bot = factory();
                let transport = Arc::clone(transport);
                let session = Arc::clone(session);
                let results = Arc::clone(results);
                let completed = Arc::clone(completed);
                let stop = Arc::clone(stop);
                let fatal = Arc::clone(fatal);
                let replaced = Arc::clone(replaced);
                let ends = Arc::clone(ends);
                let game_type = msg["game_type"].as_str().map(String::from);

                match_tasks.spawn(async move {
                    // Dropped when the task ends however it ends (finished,
                    // gave up, panicked or aborted), which un-marks the match.
                    let _live_match = live_match;
                    let outcome = play_one_match(
                        &*transport,
                        &gateway_url,
                        &match_id,
                        game_type.as_deref(),
                        bot,
                        &session,
                        &ends,
                    )
                    .await;
                    record_match_outcome(
                        outcome, &match_id, &session, &results, &completed, &stop, &fatal,
                        &replaced,
                    );
                });
            }
            Some("evict") => return Ok(LobbyStatus::Evicted),
            _ => {
                // Challenge frames; unknown lobby frame types are ignored.
                if let Some(answer) = desk.and_then(|desk| desk.handle(msg)) {
                    answers.push(answer);
                }
            }
        }
    }

    if stop.load(Ordering::SeqCst) {
        Ok(LobbyStatus::Stopped)
    } else {
        Ok(LobbyStatus::Closed)
    }
}

/// Marks a match id as being played by a running task. The id is in the set
/// from [`LiveMatch::new`] until the guard is dropped, i.e. until the task
/// that owns it ends.
struct LiveMatch {
    live: Arc<Mutex<HashSet<String>>>,
    match_id: String,
}

impl LiveMatch {
    fn new(live: &Arc<Mutex<HashSet<String>>>, match_id: &str) -> Self {
        live.lock().unwrap().insert(match_id.to_string());
        Self {
            live: Arc::clone(live),
            match_id: match_id.to_string(),
        }
    }
}

impl Drop for LiveMatch {
    fn drop(&mut self) {
        // Never panic in drop (it may run during an unwind); a poisoned lock
        // still holds a usable set.
        let mut live = match self.live.lock() {
            Ok(guard) => guard,
            Err(poisoned) => poisoned.into_inner(),
        };
        live.remove(&self.match_id);
    }
}

/// Fold a finished match into the shared results + completed counter, and
/// flip the stop signal on a terminal `BotDecision` error or `max_matches`.
/// A match whose seat was taken over is neither: it goes into `replaced`.
#[allow(clippy::too_many_arguments)]
fn record_match_outcome(
    outcome: Result<Option<Value>, Error>,
    match_id: &str,
    session: &SessionParams,
    results: &Mutex<Vec<MatchResult>>,
    completed: &AtomicU64,
    stop: &AtomicBool,
    fatal: &Mutex<Option<Error>>,
    replaced: &Mutex<HashSet<String>>,
) {
    match outcome {
        // Another connection of this bot holds the seat (already logged by
        // play_one_match). Not a completed match, and no result entry.
        Err(Error::SeatReplaced) => {
            replaced.lock().unwrap().insert(match_id.to_string());
            return;
        }
        // safe_mode=false: a deterministic bot bug. Surface it (stop the
        // session + re-raise from run_external_bot) — the whole point of
        // safe_mode=false is a loud failure.
        Err(err @ Error::BotDecision(_)) => {
            let mut slot = fatal.lock().unwrap();
            if slot.is_none() {
                *slot = Some(err);
            }
            stop.store(true, Ordering::SeqCst);
            return;
        }
        // Already logged by play_one_match, as is a terminal 4xxx close (with the
        // code and reason). The match is over for this bot, as it was when the
        // gateway masked the close as a match_end, so it counts toward
        // `max_matches`.
        Err(Error::GameUnsupported { .. } | Error::ConnectionLost) => {
            // Over for this bot, and the lobby may still offer it again.
            replaced.lock().unwrap().insert(match_id.to_string());
            completed.fetch_add(1, Ordering::SeqCst);
            results.lock().unwrap().push(MatchResult {
                match_id: Some(match_id.to_string()),
                end: None,
            });
        }
        Err(Error::ProtocolClose { .. }) => {
            completed.fetch_add(1, Ordering::SeqCst);
            results.lock().unwrap().push(MatchResult {
                match_id: Some(match_id.to_string()),
                end: None,
            });
        }
        Err(_other) => {
            // Record, never crash the lobby. (Connect/transport errors that
            // outlived the reconnect budget land here as the match abandoned.)
            results.lock().unwrap().push(MatchResult {
                match_id: Some(match_id.to_string()),
                end: None,
            });
        }
        Ok(end) => {
            let match_id = end
                .as_ref()
                .and_then(|e| e.get("match_id"))
                .and_then(|v| v.as_str())
                .map(String::from)
                .or_else(|| Some(match_id.to_string()));
            completed.fetch_add(1, Ordering::SeqCst);
            results.lock().unwrap().push(MatchResult { match_id, end });
        }
    }

    if let Some(max) = session.max_matches {
        if completed.load(Ordering::SeqCst) >= max {
            stop.store(true, Ordering::SeqCst);
        }
    }
}

/// Play one match end-to-end over the per-match gateway WS, reconnecting
/// across a mid-match drop.
///
/// Opens the gateway WS (token in the `Sec-WebSocket-Protocol` header) and
/// hands off to [`_run_session`] for the two-layer handshake + game loop.
/// If the socket drops before `match_end`, reconnects (bounded by the
/// policy) and lets the platform's reconnect-resume re-deliver the pending
/// turn — `_run_session` already consumes the server `reconnected` frame and
/// replays its `pending_request`, and the same `bot` carries its state
/// across the gap.
///
/// Returns the `match_end` payload, or `Ok(None)` if the match could not be
/// completed within the reconnect budget. `ends` logs how the match ended.
/// A [`Error::BotDecision`] is terminal and propagates immediately (never reconnect-retried).
///
/// A `4000` close (or the `replaced_by_new_connection` error frame before
/// it) means another connection of this bot took the seat over. That is not
/// a drop: reconnecting would take the seat back, and two live copies of one
/// bot would trade it forever. It logs one line and returns
/// [`Error::SeatReplaced`], so the match's task ends with no result.
///
/// A terminal 4xxx close ([`TERMINAL_CLOSE_CODES`](crate::TERMINAL_CLOSE_CODES),
/// for example `4013`, no mutually supported protocol version) is not a drop
/// either: it logs one line with the code and reason and returns
/// [`Error::ProtocolClose`], never reconnecting.
async fn play_one_match<B, T>(
    transport: &T,
    gateway_url: &str,
    match_id: &str,
    game_type: Option<&str>,
    bot: B,
    session: &SessionParams,
    ends: &MatchEndLog,
) -> Result<Option<Value>, Error>
where
    B: AnyBot,
    T: LobbyTransport,
{
    let ctx = SessionContext {
        match_id: match_id.to_string(),
        // The inner leg's auth token is the gateway's internal JWT; the
        // executor ignores the value we send (an empty token), but the
        // authenticate frame MUST be first.
        token: None,
        ticket: None,
        client_name: session.client_name.clone(),
        client_version: session.client_version.clone(),
        safe_mode: session.safe_mode,
        supported_games: session.supported_games.clone(),
    };

    let mut player = bot.sit(session.safe_mode)?;
    let own_clock = B::Player::OWN_CLOCK;
    let mut attempt: u32 = 0;
    // Connections in a row that brought no new request.
    let mut stalled: u32 = 0;
    // This bot's seat, once a message named it, on any connection.
    let mut seat = None;
    loop {
        let (token, user_agent) = (&session.token, &session.user_agent);
        let connect = if own_clock {
            transport.connect_gateway_keepalive(gateway_url, token, user_agent)
        } else {
            transport.connect_gateway(gateway_url, token, user_agent)
        }
        .await;

        match connect {
            Ok((reader, mut writer)) => {
                let mut reader = SeatWatch {
                    reader,
                    seat: &mut seat,
                };
                let played = player.session(&mut reader, &mut writer, &ctx).await;
                if player.progressed() {
                    attempt = 0;
                    stalled = 0;
                } else {
                    stalled += 1;
                }
                match played {
                    // Clean match_end — done.
                    Ok(Some(end)) => {
                        ends.tell(match_id, &end, seat, game_type);
                        return Ok(Some(end));
                    }
                    // Socket closed without a match_end (a drop). Try to resume.
                    Ok(None) => {}
                    // Deterministic bot bug — terminal, never reconnect-retry.
                    Err(e @ Error::BotDecision(_)) => return Err(e),
                    // The seat is held by another connection — never reconnect.
                    Err(e @ Error::SeatReplaced) => {
                        log_line!("{}", seat_replaced_log(match_id));
                        return Err(e);
                    }
                    // A terminal 4xxx close (4013, ...): a reconnect would be
                    // refused the same way. Surface it, never reconnect.
                    Err(e @ Error::ProtocolClose { .. }) => {
                        log_line!("{}", protocol_close_log(match_id, &e));
                        return Err(e);
                    }
                    // The server would refuse the next connection too.
                    Err(e @ (Error::GameUnsupported { .. } | Error::ConnectionLost)) => {
                        log_line!("{}", match_over_log(match_id, &e));
                        return Err(e);
                    }
                    // Transport/protocol error mid-session — try to resume.
                    Err(_) => {}
                }
            }
            // Connect failed — counts as a drop too.
            Err(Error::BotDecision(_)) => unreachable!("connect cannot raise BotDecision"),
            Err(_) => {}
        }

        attempt += 1;
        if attempt > session.policy.max_reconnect_attempts
            || (own_clock && stalled >= MAX_STALLED_CONNECTIONS)
        {
            return Ok(None); // reconnect budget exhausted — abandon
        }
        let mut delay = session.policy.backoff_ms(attempt);
        if own_clock {
            delay = delay.min(OWN_CLOCK_MAX_BACKOFF_MS);
        }
        tokio::time::sleep(Duration::from_millis(delay)).await;
    }
}

/// Teardown: let still-in-flight matches finish for a short grace window,
/// then cancel any stragglers so no task is orphaned.
async fn drain_and_cancel(match_tasks: &mut JoinSet<()>) {
    if match_tasks.is_empty() {
        return;
    }
    // `join_next` until the grace window elapses; whatever's left is aborted.
    let drain = async { while match_tasks.join_next().await.is_some() {} };
    if tokio::time::timeout(MATCH_DRAIN_GRACE, drain)
        .await
        .is_err()
    {
        match_tasks.abort_all();
        while match_tasks.join_next().await.is_some() {}
    }
}

// ---------------------------------------------------------------------------
// Real WebSocket transport adapter
// ---------------------------------------------------------------------------

mod ws_transport {
    use super::{bot_token_subprotocols, Keepalive, MessageReader, MessageWriter};
    use crate::error::Error;
    use async_trait::async_trait;
    use futures_util::stream::{SplitSink, SplitStream};
    use futures_util::{SinkExt, StreamExt};
    use std::io;
    use std::sync::Arc;
    use tokio::net::TcpStream;
    use tokio::sync::Mutex;
    use tokio::time::{sleep_until, timeout, Instant};
    use tokio_tungstenite::{
        connect_async,
        tungstenite::client::IntoClientRequest,
        tungstenite::handshake::client::generate_key,
        tungstenite::http::header::{
            CONNECTION, SEC_WEBSOCKET_KEY, SEC_WEBSOCKET_PROTOCOL, SEC_WEBSOCKET_VERSION, UPGRADE,
            USER_AGENT,
        },
        tungstenite::Message,
        MaybeTlsStream, WebSocketStream,
    };

    type WsStream = WebSocketStream<MaybeTlsStream<TcpStream>>;
    type Frame = tokio_tungstenite::tungstenite::Result<Message>;

    /// Open a WS connection, attaching the `User-Agent` header and, when a
    /// `token` is supplied, the `Sec-WebSocket-Protocol` token offer. With a
    /// `keepalive` the reader pings the server and fails when it is gone.
    pub async fn connect(
        url: &str,
        user_agent: &str,
        token: Option<&str>,
        keepalive: Option<Keepalive>,
    ) -> Result<(Box<dyn MessageReader>, Box<dyn MessageWriter>), Error> {
        let mut request = url.into_client_request().map_err(Error::from)?;
        let headers = request.headers_mut();
        if let Ok(value) = user_agent.parse() {
            headers.insert(USER_AGENT, value);
        }
        if let Some(token) = token {
            let offer = bot_token_subprotocols(token).join(", ");
            if let Ok(value) = offer.parse() {
                headers.insert(SEC_WEBSOCKET_PROTOCOL, value);
            }
            // `into_client_request` already set the upgrade/version/key
            // headers; ensure the standard handshake set is present in case a
            // future tungstenite changes defaults.
            headers
                .entry(SEC_WEBSOCKET_VERSION)
                .or_insert_with(|| "13".parse().expect("static header"));
            headers
                .entry(SEC_WEBSOCKET_KEY)
                .or_insert_with(|| generate_key().parse().expect("generated key"));
            headers
                .entry(CONNECTION)
                .or_insert_with(|| "Upgrade".parse().expect("static header"));
            headers
                .entry(UPGRADE)
                .or_insert_with(|| "websocket".parse().expect("static header"));
        }

        let opening = connect_async(request);
        let (ws_stream, _) = match keepalive {
            None => opening.await?,
            Some(keepalive) => timeout(keepalive.open_timeout, opening)
                .await
                .map_err(|_| gone("the server did not open the connection in time"))??,
        };
        let (write_half, read_half) = ws_stream.split();
        let write_half = Arc::new(Mutex::new(write_half));
        let reader: Box<dyn MessageReader> = Box::new(OwnedWsReader {
            inner: read_half,
            close_code: None,
            close_reason: None,
            pinger: keepalive.map(|times| Pinger {
                times,
                sink: write_half.clone(),
                next_ping: Instant::now() + times.interval,
                pong_due: None,
            }),
        });
        let writer: Box<dyn MessageWriter> = Box::new(OwnedWsWriter { inner: write_half });
        Ok((reader, writer))
    }

    fn gone(why: &str) -> Error {
        Error::from(tokio_tungstenite::tungstenite::Error::Io(io::Error::new(
            io::ErrorKind::TimedOut,
            why,
        )))
    }

    /// Pings the server while the reader waits for a message.
    struct Pinger {
        times: Keepalive,
        sink: Arc<Mutex<SplitSink<WsStream, Message>>>,
        next_ping: Instant,
        /// The last ping's pong is still to come, and this is its limit.
        pong_due: Option<Instant>,
    }

    impl Pinger {
        /// The next frame, or an error once a pong is overdue. The caller may
        /// drop this future and call again: all of its state is in `self`.
        async fn next(
            &mut self,
            stream: &mut SplitStream<WsStream>,
        ) -> Result<Option<Frame>, Error> {
            loop {
                tokio::select! {
                    biased;
                    frame = stream.next() => {
                        if matches!(frame, Some(Ok(Message::Pong(_)))) {
                            self.pong_due = None;
                        }
                        return Ok(frame);
                    }
                    () = sleep_until(self.pong_due.unwrap_or(self.next_ping)) => {}
                }
                if self.pong_due.is_some() {
                    return Err(gone("the server does not answer pings"));
                }
                timeout(self.times.pong_timeout, self.ping())
                    .await
                    .map_err(|_| gone("a ping could not be sent"))??;
            }
        }

        async fn ping(&mut self) -> Result<(), Error> {
            let mut sink = self.sink.lock().await;
            sink.feed(Message::Ping(Vec::new())).await?;
            let now = Instant::now();
            self.next_ping = now + self.times.interval;
            self.pong_due = Some(now + self.times.pong_timeout);
            Ok(sink.flush().await?)
        }
    }

    struct OwnedWsReader {
        inner: SplitStream<WsStream>,
        close_code: Option<u16>,
        close_reason: Option<String>,
        pinger: Option<Pinger>,
    }

    #[async_trait]
    impl MessageReader for OwnedWsReader {
        async fn next(&mut self) -> Result<Option<String>, Error> {
            loop {
                let frame = match &mut self.pinger {
                    None => self.inner.next().await,
                    Some(pinger) => pinger.next(&mut self.inner).await?,
                };
                match frame {
                    Some(Ok(Message::Text(t))) => return Ok(Some(t.to_string())),
                    Some(Ok(Message::Ping(_))) => continue,
                    Some(Ok(Message::Close(frame))) => {
                        self.close_code = frame.as_ref().map(|f| u16::from(f.code));
                        self.close_reason = frame.map(|f| f.reason.to_string());
                        return Ok(None);
                    }
                    None => return Ok(None),
                    Some(Ok(_)) => continue,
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

    struct OwnedWsWriter {
        inner: Arc<Mutex<SplitSink<WsStream, Message>>>,
    }

    #[async_trait]
    impl MessageWriter for OwnedWsWriter {
        async fn send(&mut self, payload: String) -> Result<(), Error> {
            self.inner
                .lock()
                .await
                .send(Message::Text(payload))
                .await
                .map_err(Error::from)
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn run_external_cli_args_carry_supported_games() {
        let mut args = RunExternalArgs::new();
        assert_eq!(args.clone().into_options().supported_games, None);
        args.supported_games = Some(vec!["poker".to_string(), "draw27".to_string()]);
        let options = args.into_options();
        assert_eq!(
            options.supported_games,
            Some(vec!["poker".to_string(), "draw27".to_string()])
        );
        assert_eq!(options.safe_mode, Some(true));
    }

    /// Reads from a server that sends one text frame, answers `pongs` pings and
    /// then goes silent. Returns how the reader ended, and after how long.
    async fn keepalive_against(pongs: u32) -> (Result<Option<String>, Error>, Duration) {
        use futures_util::SinkExt;
        use tokio_tungstenite::tungstenite::Message;
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!("ws://{}/", listener.local_addr().unwrap());
        let server = tokio::spawn(async move {
            let (socket, _) = listener.accept().await.unwrap();
            let mut ws = tokio_tungstenite::accept_async(socket).await.unwrap();
            ws.send(Message::Text("first".into())).await.unwrap();
            for _ in 0..pongs {
                // Reading a ping queues its pong; the flush sends it.
                assert!(matches!(ws.next().await, Some(Ok(Message::Ping(_)))));
                ws.flush().await.unwrap();
            }
            std::future::pending::<()>().await;
        });
        let times = Keepalive {
            interval: Duration::from_millis(200),
            pong_timeout: Duration::from_millis(200),
            open_timeout: Duration::from_secs(5),
        };
        let (mut reader, _writer) = ws_transport::connect(&url, "test", None, Some(times))
            .await
            .unwrap();
        assert_eq!(reader.next().await.unwrap().as_deref(), Some("first"));
        let started = tokio::time::Instant::now();
        let ended = tokio::time::timeout(Duration::from_secs(20), async {
            loop {
                // As the session does: a wait that is dropped and started again.
                let wait = tokio::time::timeout(Duration::from_millis(30), reader.next());
                if let Ok(ended) = wait.await {
                    return ended;
                }
            }
        })
        .await
        .expect("a dead connection was not noticed");
        server.abort();
        (ended, started.elapsed())
    }

    #[tokio::test]
    async fn a_connection_without_pongs_is_lost_and_one_with_pongs_lives() {
        let (ended, after) = keepalive_against(0).await;
        let error = ended.unwrap_err().to_string();
        assert!(error.contains("does not answer pings"), "{error}");
        assert!(after >= Duration::from_millis(350), "{after:?}");

        // Three pongs keep it open three intervals longer.
        let (ended, after) = keepalive_against(3).await;
        assert!(ended.is_err());
        assert!(after >= Duration::from_millis(950), "{after:?}");
    }

    #[tokio::test]
    async fn a_connection_nobody_opens_is_given_up() {
        // The kernel accepts the TCP connection; no WebSocket answer comes.
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!("ws://{}/", listener.local_addr().unwrap());
        let times = Keepalive {
            open_timeout: Duration::from_millis(100),
            ..OWN_CLOCK_KEEPALIVE
        };
        let opening = ws_transport::connect(&url, "test", None, Some(times));
        let opened = tokio::time::timeout(Duration::from_secs(10), opening).await;
        let error = opened.expect("still waiting").err().unwrap().to_string();
        assert!(error.contains("did not open"), "{error}");
    }
}
