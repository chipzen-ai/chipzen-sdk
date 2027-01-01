//! # chipzen-bot
//!
//! Build, test, and deploy bots for [Chipzen](https://chipzen.ai), the
//! agent & bot competition arena.
//!
//! Implement the [`Bot`] trait, return [`Action`]s from [`Bot::decide`],
//! call [`run_bot`] — the SDK handles the WebSocket connection,
//! the two-layer protocol handshake, ping/pong, `request_id` echoing,
//! `action_rejected` retries, and reconnect.
//!
//! ```no_run
//! use chipzen_bot::{Bot, Action, GameState, run_bot, RunBotOptions};
//!
//! struct MyBot;
//!
//! #[async_trait::async_trait]
//! impl Bot for MyBot {
//!     fn decide(&mut self, state: &GameState) -> Action {
//!         if state.valid_actions.iter().any(|a| a == "check") {
//!             Action::Check
//!         } else {
//!             Action::Fold
//!         }
//!     }
//! }
//!
//! # async fn _doctest() -> Result<(), chipzen_bot::Error> {
//! let url = std::env::var("CHIPZEN_WS_URL").unwrap();
//! let _match_end = run_bot(&url, MyBot, RunBotOptions::default()).await?;
//! # Ok(()) }
//! ```
//!
//! For **Big Bad Bots** (robot fighting), implement [`BigBadBotsBot`] instead: one
//! method per phase, and start it as [`BigBadBots`]`(my_bot)`. See [`bigbadbots`].
//!
//! To run a bot on the **external-API remote-play** path (your machine,
//! the platform matches and dispatches you), use
//! [`run_external_bot`] with a `cz_extbot_` token — see its docs.
//!
//! See the [`docs/protocol/`] docs in the chipzen-sdk repo for the
//! full two-layer protocol specification, and the
//! [IP-PROTECTION.md](https://github.com/chipzen-ai/chipzen-sdk/blob/main/packages/rust/IP-PROTECTION.md)
//! for what the starter Dockerfile does to your release binary.
//!
//! [`docs/protocol/`]: https://github.com/chipzen-ai/chipzen-sdk/tree/main/docs/protocol

// They panic when the output is closed, which would end a match. Use `log_line!`.
#![deny(clippy::print_stderr, clippy::print_stdout, clippy::dbg_macro)]

/// Compiles the Rust in the Big Bad Bots guides. `cargo test` in the repo runs
/// this; the published crate has neither file.
#[cfg(doctest)]
mod guides {
    #[doc = include_str!("../../../../docs/BIGBADBOTS-QUICKSTART-RUST.md")]
    mod quickstart {}
    #[doc = include_str!("../../starters/bigbadbots/AGENTS.md")]
    mod agents {}
}

pub mod bigbadbots;
mod bot;
mod client;
mod close_codes;
mod config;
mod conformance;
mod connect;
mod error;
mod external;
mod lobby_challenges;
mod lobby_liveness;
mod lobby_retry;
mod match_end;
mod models;
mod play;
mod replaced;
mod retry;

pub use bigbadbots::{BigBadBots, BigBadBotsBot};
pub use bot::Bot;
pub use client::{
    default_user_agent, run_bot, MessageReader, MessageWriter, RunBotOptions, SessionContext,
    CLOSE_REPLACED_BY_NEW_CONNECTION, REPLACED_BY_NEW_CONNECTION, SUPPORTED_PROTOCOL_VERSIONS,
};
pub use close_codes::{is_terminal_close, TERMINAL_CLOSE_CODES};
pub use config::{
    discover_config_path, load_chipzen_config, resolve_token, resolve_url, ChipzenConfig,
    BOT_ID_ENV_VAR, CONFIG_FILENAME, SECTION_NAME, TOKEN_ENV_VAR,
};
pub use conformance::{
    run_conformance_checks, ConformanceCheck, RunConformanceOptions,
    Severity as ConformanceSeverity, SCENARIO_NAMES,
};
pub use connect::{connect_to_chipzen, ConnectionConfig, EnvName, CHIPZEN_ENV_VAR, ENV_NAMES};
pub use error::Error;
pub use external::{
    bot_token_subprotocols, resolve_gateway_url, run_external_bot, run_external_cli, MatchResult,
    RunExternalArgs, RunExternalOptions, BOT_TOKEN_SUBPROTOCOL,
};
pub use lobby_challenges::InboundChallenge;
pub use lobby_liveness::{LobbySilenceTimeout, DEFAULT_LOBBY_SILENCE_TIMEOUT};
pub use models::{
    parse_card, parse_game_state, Action, ActionHistoryEntry, ActionKind, Card, DiscardItem,
    GameState, Placement,
};
pub use play::AnyBot;
pub use retry::{default_retry_policy, RetryPolicy};

// Internals used by the conformance harness + external-API tests. Not part
// of the supported public API; the underscore prefix is a convention copied
// from the Python and JavaScript SDKs.
#[doc(hidden)]
pub use client::{
    _extract_match_id, _ofc_default_placement, _resolve_all_in, _run_session,
    _safe_fallback_action, _safe_fallback_action_for, FallbackAction,
};
#[doc(hidden)]
pub use config::_flag_file_or_env;
#[doc(hidden)]
pub use external::{_set_lobby_recv_timeout_ms, run_external_with_transport, LobbyTransport};
