//! The lobby after a refusal or an outage: what is tried again, and what ends
//! the bot. Mirrors the Python SDK's `test_external_lobby_retry.py`. Tokio's
//! paused clock makes an outage of an hour take no time.

use async_trait::async_trait;
use chipzen_bot::{
    run_external_with_transport, Action, Bot, Error, GameState, LobbyTransport, MatchResult,
    MessageReader, MessageWriter, RetryPolicy, RunExternalOptions,
};
use serde_json::json;
use std::collections::VecDeque;
use std::sync::{Arc, Mutex};
use std::time::Duration;
use tokio::time::Instant;

#[derive(Default)]
struct FoldBot;

impl Bot for FoldBot {
    fn decide(&mut self, _state: &GameState) -> Action {
        Action::Fold
    }
}

/// What the lobby does with one connection.
#[derive(Clone, Copy)]
enum Script {
    /// The connect itself fails.
    NoConnection,
    /// Closed before the server's `hello`.
    Refused(u16, &'static str),
    /// Let in, then closed.
    Session(u16, &'static str),
    /// Let in, then replaced by a newer connection.
    Evicted,
}

type NextScript = Box<dyn Fn(usize, Duration) -> Script + Send + Sync>;

/// Asks `next` for each connection's script: its number, and the time.
struct Lobby {
    next: NextScript,
    started: Instant,
    connects: Mutex<Vec<Duration>>,
}

struct Reader {
    frames: VecDeque<String>,
    close: Option<(u16, &'static str)>,
    closed: bool,
}

#[async_trait]
impl MessageReader for Reader {
    async fn next(&mut self) -> Result<Option<String>, Error> {
        let frame = self.frames.pop_front();
        self.closed = frame.is_none();
        Ok(frame)
    }
    fn close_code(&self) -> Option<u16> {
        self.close.filter(|_| self.closed).map(|c| c.0)
    }
    fn close_reason(&self) -> Option<String> {
        self.close.filter(|_| self.closed).map(|c| c.1.to_string())
    }
}

struct Writer;

#[async_trait]
impl MessageWriter for Writer {
    async fn send(&mut self, _payload: String) -> Result<(), Error> {
        Ok(())
    }
}

#[async_trait]
impl LobbyTransport for Lobby {
    async fn connect_lobby(
        &self,
        _url: &str,
        _user_agent: &str,
    ) -> Result<(Box<dyn MessageReader>, Box<dyn MessageWriter>), Error> {
        let now = self.started.elapsed();
        let number = {
            let mut connects = self.connects.lock().unwrap();
            connects.push(now);
            connects.len()
        };
        let hello = json!({"type": "hello", "endpoint": "lobby"}).to_string();
        let evict = json!({"type": "evict"}).to_string();
        let (frames, close) = match (self.next)(number, now) {
            Script::NoConnection => {
                return Err(Error::ConnectionClosed {
                    context: "the test's handshake",
                })
            }
            Script::Refused(code, reason) => (vec![], Some((code, reason))),
            Script::Session(code, reason) => (vec![hello], Some((code, reason))),
            Script::Evicted => (vec![hello, evict], None),
        };
        let reader = Reader {
            frames: frames.into(),
            close,
            closed: false,
        };
        Ok((Box::new(reader), Box::new(Writer)))
    }

    async fn connect_gateway(
        &self,
        _url: &str,
        _token: &str,
        _user_agent: &str,
    ) -> Result<(Box<dyn MessageReader>, Box<dyn MessageWriter>), Error> {
        unreachable!("no match is dispatched in these tests")
    }
}

async fn run(
    retry_policy: Option<RetryPolicy>,
    next: impl Fn(usize, Duration) -> Script + Send + Sync + 'static,
) -> (Result<Vec<MatchResult>, Error>, Vec<Duration>) {
    let lobby = Arc::new(Lobby {
        next: Box::new(next),
        started: Instant::now(),
        connects: Mutex::new(Vec::new()),
    });
    let options = RunExternalOptions {
        url: Some("ws://test/ws/external/bot/b".to_string()),
        token: Some("cz_extbot_x".to_string()),
        retry_policy,
        ..Default::default()
    };
    let result = run_external_with_transport(FoldBot::default, options, Arc::clone(&lobby)).await;
    let connects = lobby.connects.lock().unwrap().clone();
    (result, connects)
}

#[tokio::test(start_paused = true)]
async fn the_bot_is_back_after_an_hour_of_refusals() {
    let outage = Duration::from_secs(3600);
    for answer in [
        Script::Refused(4001, "Invalid token"),
        Script::Refused(1013, "Try again later"),
        Script::NoConnection,
    ] {
        let (result, connects) = run(None, move |number, now| match number {
            1 => Script::Session(1001, "going away"),
            _ if now < outage => answer,
            _ => Script::Evicted,
        })
        .await;
        assert!(result.unwrap().is_empty());
        let last = *connects.last().unwrap();
        assert!(last >= outage && last <= outage + Duration::from_secs(61));
        // Slowly: under two tries a minute on average, and never a burst.
        assert!(connects.len() < 100, "{} tries", connects.len());
    }
}

#[tokio::test(start_paused = true)]
async fn a_token_refused_from_the_start_ends_with_an_error() {
    let (result, connects) = run(None, |_, _| Script::Refused(4001, "Invalid token")).await;
    let message = result.unwrap_err().to_string();
    assert!(message.contains("is the token valid"), "{message}");
    assert_eq!(connects.len(), 6);
    assert!(connects[5] < Duration::from_secs(17));
}

#[tokio::test(start_paused = true)]
async fn a_wrong_bot_id_ends_the_bot_at_the_first_refusal() {
    let reason = "Invalid bot_id: use the bot's id, a UUID, not its name";
    let (result, connects) = run(None, move |_, _| Script::Refused(4001, reason)).await;
    let message = result.unwrap_err().to_string();
    assert!(
        message.contains("does not hold a valid bot id"),
        "{message}"
    );
    assert!(message.contains("Copy the id"), "{message}");
    assert!(!message.contains("token"), "{message}");
    assert_eq!(connects.len(), 1);
}

#[tokio::test(start_paused = true)]
async fn a_1013_from_the_start_is_waited_out() {
    let (result, connects) = run(None, |number, _| match number {
        21 => Script::Evicted,
        _ => Script::Refused(1013, "Try again later"),
    })
    .await;
    assert!(result.unwrap().is_empty());
    assert_eq!(connects.len(), 21);
}

#[tokio::test(start_paused = true)]
async fn a_token_revoked_while_connected_ends_with_an_error_at_once() {
    let (result, connects) = run(None, |_, _| Script::Session(4002, "Token revoked")).await;
    assert!(result.unwrap_err().to_string().contains("revoked"));
    assert_eq!(connects.len(), 1);
}

#[tokio::test(start_paused = true)]
async fn a_replaced_bot_ends_cleanly_and_does_not_come_back() {
    // No error either: a supervisor would restart it, and throw the other one out.
    for script in [
        Script::Evicted,
        Script::Session(4000, "Replaced by new connection"), // the evict frame got lost
    ] {
        let (result, connects) = run(None, move |_, _| script).await;
        assert!(result.unwrap().is_empty());
        assert_eq!(connects.len(), 1);
    }
}

#[tokio::test(start_paused = true)]
async fn a_missed_heartbeat_is_not_a_replacement() {
    let (result, connects) = run(None, |number, _| match number {
        1 => Script::Session(4000, "Heartbeat failed"),
        _ => Script::Evicted,
    })
    .await;
    assert!(result.is_ok());
    assert_eq!(connects.len(), 2);
}

#[tokio::test(start_paused = true)]
async fn reconnecting_turned_off_ends_with_an_error() {
    let policy = RetryPolicy::new(0, 500, 30_000, 2.0).unwrap();
    let (result, connects) = run(Some(policy), |_, _| Script::Session(1001, "")).await;
    let message = result.unwrap_err().to_string();
    assert!(message.contains("max_reconnect_attempts = 0"), "{message}");
    assert_eq!(connects.len(), 1);
}
