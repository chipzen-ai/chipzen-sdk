use thiserror::Error;

use crate::close_codes::{close_label, reason_or_default};

/// Top-level error type for SDK operations. Variants describe the
/// failure surface in terms users care about (connect failed, server
/// dropped us mid-handshake, peer sent something unparseable) rather
/// than transport internals.
///
/// Large variants (`Transport`, `Json`) are boxed so `Result<T, Error>`
/// stays small on the success path. The boxing is invisible to callers
/// thanks to the `From` impls below.
///
/// `#[non_exhaustive]`: a later release can add a failure kind without a
/// breaking change, so a `match` on it outside this crate needs a `_` arm.
#[derive(Debug, Error)]
#[non_exhaustive]
pub enum Error {
    #[error("WebSocket transport error: {0}")]
    Transport(Box<tokio_tungstenite::tungstenite::Error>),

    #[error("connection closed before {context}")]
    ConnectionClosed { context: &'static str },

    #[error("invalid URL: {0}")]
    InvalidUrl(#[from] url::ParseError),

    #[error("malformed protocol message: {0}")]
    Protocol(String),

    #[error("JSON serialization failed: {0}")]
    Json(Box<serde_json::Error>),

    #[error("retry budget exhausted ({attempts} attempts) — last error: {last_error}")]
    RetriesExhausted { attempts: u32, last_error: String },

    /// Raised when `bot.decide()` panics and `safe_mode` is off.
    ///
    /// Distinguished from transport/connection errors so the caller treats it
    /// as terminal (a deterministic bot bug, not a transient disconnect) and
    /// does NOT reconnect-retry it. See chipzen-ai/chipzen-sdk#52.
    #[error("bot decision error (safe_mode off): {0}")]
    BotDecision(String),

    /// Raised when a server-supplied gateway URL is cross-origin relative to
    /// the lobby, or downgrades `wss` to `ws`. Refused so the bot token is
    /// never sent to a different host or in cleartext.
    #[error("untrusted gateway URL: {0}")]
    UntrustedGateway(String),

    /// Another connection of this bot took the match seat over: the server
    /// sent an `error` frame with code `replaced_by_new_connection`, or closed
    /// the match socket with `4000` (chipzen-sdk#242).
    ///
    /// The match did not end; it goes on on the newer socket. Callers do NOT
    /// reconnect, which would only take the seat back.
    #[error("match seat taken over by another connection of this bot")]
    SeatReplaced,

    /// The server closed the match socket with a terminal 4xxx code (see
    /// [`TERMINAL_CLOSE_CODES`](crate::TERMINAL_CLOSE_CODES)), for example
    /// `4013` with reason "No mutually supported protocol version".
    ///
    /// The match is over for this bot: a reconnect would be refused the same
    /// way, so callers do NOT reconnect. `reason` is the server's close
    /// reason, empty when it sent none.
    #[error(
        "server closed the match socket with {}: {}",
        close_label(*.code),
        reason_or_default(.reason)
    )]
    ProtocolClose { code: u16, reason: String },

    /// The server refused this client because it did not declare the match's
    /// game in `supported_games`. The same `hello` would be refused again, so
    /// callers do NOT reconnect. `game_type` is the match's game, `None` when
    /// the server did not name it.
    #[error(
        "this client cannot play the match's game ({}): {reason}",
        .game_type.as_deref().unwrap_or("not named")
    )]
    GameUnsupported {
        game_type: Option<String>,
        reason: String,
    },

    /// The connection to a game with its own clock (Big Bad Bots) was lost and
    /// the server did not give the seat back, so how the match ended is not
    /// known here. Callers do NOT reconnect.
    #[error(
        "connection lost: the server did not give the seat back, and how the match ended is \
         not known here"
    )]
    ConnectionLost,

    /// The `bot_id` for the external-API lobby is not a UUID, for example the
    /// bot's name. The text says where to find the id, and never holds a token.
    #[error("{0}")]
    InvalidBotId(String),

    /// The external-API lobby connection is over for good: the server ended it
    /// with a final close, such as 4002 (token revoked) or 4001 for a
    /// wrong bot id in the URL, or it was lost and `max_reconnect_attempts` is 0.
    /// The text says which.
    #[error("{0}")]
    LobbyClosed(String),
}

impl From<tokio_tungstenite::tungstenite::Error> for Error {
    fn from(err: tokio_tungstenite::tungstenite::Error) -> Self {
        Error::Transport(Box::new(err))
    }
}

impl From<serde_json::Error> for Error {
    fn from(err: serde_json::Error) -> Self {
        Error::Json(Box::new(err))
    }
}
