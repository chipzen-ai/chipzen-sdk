//! When to try the lobby again, and when to stop. Mirrors the Python SDK's
//! `chipzen.lobby_retry`.
//!
//! `run_external_bot` holds one lobby connection for as long as the bot runs.
//! An outage of the platform must not end the bot: it comes back when the
//! lobby does.
//!
//! * **Once the lobby has let this process in, it keeps trying**, with no
//!   limit. The first tries follow the [`RetryPolicy`]. When its
//!   `max_reconnect_attempts` are used up, the waits grow from 20 to 60 seconds.
//! * **Before that, the policy's limit holds**: a token the lobby refuses from
//!   the start, or a wrong URL, ends with an error. A platform that says it is
//!   not available (close 1013 or an HTTP 5xx) does not count toward the limit.
//! * **Some answers go to the long waits at once.** A refused token (4001)
//!   after a session that worked can still be a fault of the platform, but
//!   trying fast does not help. An HTTP 403 can be the limit of connections per
//!   minute, which every bot behind one address shares and which a fast retry
//!   only runs into again.
//! * **Some closes are final** ([`LobbyClose::is_final`]): no new try.
//! * `max_reconnect_attempts = 0` turns reconnecting off, always.
//!
//! Every wait is shortened at random by up to a quarter, so that bots that lost
//! the lobby at the same moment do not all come back at the same moment.

use crate::close_codes::is_terminal_close;
use crate::connect::BOT_ID_HINT;
use crate::error::Error;
use crate::retry::RetryPolicy;
use std::collections::hash_map::RandomState;
use std::hash::{BuildHasher, Hasher};
use std::time::Duration;
use tokio::time::Instant;
use tokio_tungstenite::tungstenite;

/// The long waits: the first one, and the longest.
const SLOW_BACKOFF_MS: u64 = 20_000;
const MAX_SLOW_BACKOFF_MS: u64 = 60_000;

/// A session shorter than this does not reset the waits. Without it, a lobby
/// that lets a bot in and drops it at once would be tried twice a second.
const STABLE_SESSION: Duration = Duration::from_secs(30);

const CLOSE_POLICY_VIOLATION: u16 = 1008;
const CLOSE_SERVICE_RESTART: u16 = 1012;
const CLOSE_TRY_AGAIN_LATER: u16 = 1013;
const CLOSE_REPLACED: u16 = 4000;
const CLOSE_AUTH_FAILED: u16 = 4001;
const CLOSE_TOKEN_REVOKED: u16 = 4002;

/// What ended a try, as far as the next wait is concerned.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum Cause {
    /// A network fault, or anything not listed below.
    Dropped,
    /// The lobby refused the token (4001).
    Token,
    /// HTTP 403 or 429, or 1008: maybe too many connections.
    Blocked,
    /// The platform said so: 1012, 1013, HTTP 5xx.
    Unavailable,
}

/// How one lobby connection went: whether it was let in, and its close.
#[derive(Debug, Default)]
pub(crate) struct LobbyClose {
    pub(crate) code: Option<u16>,
    pub(crate) reason: String,
    pub(crate) established: Option<Instant>,
}

impl LobbyClose {
    /// Another connection of this bot took over. 4000 is a missed heartbeat too.
    pub(crate) fn is_replaced(&self) -> bool {
        self.code == Some(CLOSE_REPLACED)
            && self.reason.to_ascii_lowercase().starts_with("replaced")
    }

    /// The URL holds something that is not a bot id. 4001 is a refused token too.
    fn is_invalid_bot_id(&self) -> bool {
        self.code == Some(CLOSE_AUTH_FAILED)
            && self
                .reason
                .to_ascii_lowercase()
                .starts_with("invalid bot_id")
    }

    /// True for a close after which a new try would get the same answer. 4002
    /// is sent only when the server has read that the token is revoked, so
    /// unlike most 4001 it is never a fault of the platform.
    pub(crate) fn is_final(&self) -> bool {
        self.is_invalid_bot_id()
            || self
                .code
                .is_some_and(|c| c == CLOSE_TOKEN_REVOKED || is_terminal_close(c))
    }

    pub(crate) fn cause(&self) -> Cause {
        match self.code {
            Some(CLOSE_AUTH_FAILED) => Cause::Token,
            Some(CLOSE_POLICY_VIOLATION) => Cause::Blocked,
            Some(CLOSE_SERVICE_RESTART | CLOSE_TRY_AGAIN_LATER) => Cause::Unavailable,
            _ => Cause::Dropped,
        }
    }

    /// The reason in words, for the log line of a try that failed.
    pub(crate) fn text(&self) -> String {
        match self.code {
            Some(CLOSE_AUTH_FAILED) if self.is_invalid_bot_id() => {
                format!(
                    "the lobby address does not hold a valid bot id, close code 4001. {BOT_ID_HINT}"
                )
            }
            Some(CLOSE_AUTH_FAILED) => {
                "the server closed it before its hello: invalid or revoked token?".to_string()
            }
            Some(code @ (CLOSE_SERVICE_RESTART | CLOSE_TRY_AGAIN_LATER)) => {
                format!("the platform is not available right now, close code {code}")
            }
            Some(CLOSE_POLICY_VIOLATION) => {
                "too many connection attempts from this address, close code 1008".to_string()
            }
            Some(CLOSE_TOKEN_REVOKED) => {
                "the token was revoked, or the bot or its account is disabled, close code 4002"
                    .to_string()
            }
            Some(code) if self.reason.is_empty() => {
                format!("the server closed it with code {code}")
            }
            Some(code) => format!("the server closed it with code {code}: {}", self.reason),
            None if self.established.is_some() => "the connection was lost".to_string(),
            None => "the connection was lost before the server's hello".to_string(),
        }
    }
}

/// The cause of a connect that failed: the HTTP status, if there was one.
pub(crate) fn cause_of_error(err: &Error) -> Cause {
    if let Error::Transport(inner) = err {
        if let tungstenite::Error::Http(response) = inner.as_ref() {
            return match response.status().as_u16() {
                403 | 429 => Cause::Blocked,
                500..=599 => Cause::Unavailable,
                _ => Cause::Dropped,
            };
        }
    }
    Cause::Dropped
}

/// The part of a wait that is really waited, from 0.75 to 1. `RandomState` is
/// the standard library's own source of randomness: no dependency for this.
fn random_jitter() -> f64 {
    let random = RandomState::new().build_hasher().finish();
    0.75 + 0.25 * (random as f64 / u64::MAX as f64)
}

/// The rules above, as a counter. One per `run_external_bot` call.
pub(crate) struct LobbyRetry {
    policy: RetryPolicy,
    jitter: fn() -> f64,
    /// The lobby has let this process in at least once.
    pub(crate) connected: bool,
    /// Tries that failed since the last stable session.
    pub(crate) failures: u32,
    /// Those that count toward the policy's limit.
    counted: u32,
    slow: u32,
}

impl LobbyRetry {
    pub(crate) fn new(policy: RetryPolicy) -> Self {
        Self {
            policy,
            jitter: random_jitter,
            connected: false,
            failures: 0,
            counted: 0,
            slow: 0,
        }
    }

    /// A connection the lobby had let in is over.
    pub(crate) fn session_ended(&mut self, lasted: Duration) {
        self.connected = true;
        self.counted = 0;
        if lasted >= STABLE_SESSION {
            self.failures = 0;
            self.slow = 0;
        }
    }

    /// How long to wait before the next try; `None` means give up.
    pub(crate) fn next_wait(&mut self, cause: Cause) -> Option<Duration> {
        let limit = self.policy.max_reconnect_attempts;
        // Whether this try counts toward the limit.
        let limited = !self.connected && cause != Cause::Unavailable;
        self.failures = self.failures.saturating_add(1);
        if limited {
            self.counted += 1;
        }
        if limit == 0 || self.counted > limit {
            return None;
        }
        let mut wait_ms = self.policy.backoff_ms(self.failures.min(limit));
        if self.failures > limit
            || cause == Cause::Blocked
            || (cause == Cause::Token && self.connected)
        {
            if !limited {
                // A limited try stays at the first long wait.
                self.slow = self.slow.saturating_add(1);
            }
            let slow_ms = SLOW_BACKOFF_MS << self.slow.saturating_sub(1).min(4);
            wait_ms = wait_ms.max(slow_ms.min(MAX_SLOW_BACKOFF_MS));
        }
        Some(Duration::from_millis(wait_ms).mul_f64((self.jitter)()))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const HOUR: Duration = Duration::from_secs(3600);

    fn retry(limit: u32, jitter: fn() -> f64) -> LobbyRetry {
        let policy = RetryPolicy {
            max_reconnect_attempts: limit,
            ..RetryPolicy::default()
        };
        LobbyRetry {
            jitter,
            ..LobbyRetry::new(policy)
        }
    }

    fn waits(retry: &mut LobbyRetry, cause: Cause, tries: usize) -> Vec<Option<f64>> {
        (0..tries)
            .map(|_| retry.next_wait(cause).map(|d| d.as_secs_f64()))
            .collect()
    }

    fn some(waits: &[f64]) -> Vec<Option<f64>> {
        waits.iter().copied().map(Some).collect()
    }

    #[test]
    fn after_a_session_the_waits_grow_to_a_minute_and_never_end() {
        let mut r = retry(5, || 1.0);
        r.session_ended(HOUR);
        let all = waits(&mut r, Cause::Dropped, 2000);
        assert_eq!(all[..8], some(&[0.5, 1.0, 2.0, 4.0, 8.0, 20.0, 40.0, 60.0]));
        assert!(all[8..].iter().all(|w| *w == Some(60.0)));
    }

    #[test]
    fn a_refused_token_after_a_session_is_tried_slowly_from_the_first() {
        let mut r = retry(5, || 1.0);
        r.session_ended(HOUR);
        assert_eq!(
            waits(&mut r, Cause::Token, 4),
            some(&[20.0, 40.0, 60.0, 60.0])
        );
    }

    #[test]
    fn a_token_refused_from_the_start_keeps_its_limit_and_pace() {
        let mut r = retry(5, || 1.0);
        let all = waits(&mut r, Cause::Token, 6);
        assert_eq!(all[..5], some(&[0.5, 1.0, 2.0, 4.0, 8.0]));
        assert_eq!(all[5], None);
    }

    #[test]
    fn the_connection_limit_is_waited_out_within_the_first_tries() {
        let mut r = retry(5, || 0.75);
        let all = waits(&mut r, Cause::Blocked, 6);
        assert_eq!(all[5], None);
        assert!(all.iter().flatten().sum::<f64>() > 60.0);
    }

    #[test]
    fn a_platform_that_is_not_available_does_not_count_toward_the_limit() {
        let mut r = retry(2, || 1.0);
        assert!(!waits(&mut r, Cause::Unavailable, 50).contains(&None));
        assert_eq!(waits(&mut r, Cause::Token, 3)[2], None);
    }

    #[test]
    fn a_short_session_does_not_reset_the_waits() {
        let mut r = retry(5, || 1.0);
        let mut all = Vec::new();
        for _ in 0..8 {
            r.session_ended(Duration::from_secs(1));
            all.extend(waits(&mut r, Cause::Dropped, 1));
        }
        assert_eq!(all, some(&[0.5, 1.0, 2.0, 4.0, 8.0, 20.0, 40.0, 60.0]));
        r.session_ended(STABLE_SESSION);
        assert_eq!(waits(&mut r, Cause::Dropped, 1), some(&[0.5]));
    }

    #[test]
    fn zero_attempts_turns_reconnecting_off() {
        let mut r = retry(0, || 1.0);
        r.session_ended(HOUR);
        assert_eq!(r.next_wait(Cause::Unavailable), None);
    }

    #[test]
    fn the_jitter_is_spread_and_in_range() {
        let all: Vec<f64> = (0..200).map(|_| random_jitter()).collect();
        let (min, max) = all
            .iter()
            .fold((f64::MAX, f64::MIN), |(lo, hi), x| (lo.min(*x), hi.max(*x)));
        assert!(min >= 0.75 && max <= 1.0);
        assert!(max - min > 0.1);
    }

    #[test]
    fn each_close_code_has_its_own_reason() {
        for (code, cause, text, is_final) in [
            (Some(4001), Cause::Token, "invalid or revoked token?", false),
            (Some(1013), Cause::Unavailable, "the platform is not", false),
            (Some(1008), Cause::Blocked, "too many connection", false),
            (Some(4002), Cause::Dropped, "the token was revoked", true),
            (Some(4013), Cause::Dropped, "code 4013: why", true),
            (Some(1011), Cause::Dropped, "code 1011: why", false),
            (None, Cause::Dropped, "the connection was lost", false),
        ] {
            let close = LobbyClose {
                code,
                reason: "why".to_string(),
                established: None,
            };
            assert_eq!(close.cause(), cause, "{code:?}");
            assert!(close.text().contains(text), "{code:?}: {}", close.text());
            assert_eq!(close.is_final(), is_final, "{code:?}");
        }
    }

    #[test]
    fn a_wrong_bot_id_is_final_and_not_blamed_on_the_token() {
        let mut close = LobbyClose {
            code: Some(4001),
            reason: "Invalid bot_id: use the bot's id".to_string(),
            established: None,
        };
        assert!(close.is_final());
        assert!(close.text().contains("does not hold a valid bot id"));
        assert!(!close.text().contains("token"));
        close.code = Some(1011);
        assert!(!close.is_final());
    }

    #[test]
    fn an_http_answer_has_a_cause() {
        for (status, cause) in [
            (403, Cause::Blocked),
            (503, Cause::Unavailable),
            (404, Cause::Dropped),
        ] {
            let response = tungstenite::http::Response::builder()
                .status(status)
                .body(None)
                .unwrap();
            let err = Error::from(tungstenite::Error::Http(response));
            assert_eq!(cause_of_error(&err), cause);
        }
    }
}
