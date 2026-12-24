//! `Bot::on_challenge`: direct challenges over the lobby socket
//! (chipzen-ai/chipzen-sdk#282), and the lobby client `hello` it needs.
//!
//! `docs/EXTERNAL-API-BOT-PROTOCOL.md` sections 3 and 7.6. The transport is
//! faked. A lobby script can wait for something to happen before its next frame.

use async_trait::async_trait;
use chipzen_bot::{
    run_external_with_transport, Action, Bot, Error, GameState, InboundChallenge, LobbyTransport,
    MessageReader, MessageWriter, RetryPolicy, RunExternalOptions,
};
use serde_json::{json, Value};
use std::collections::VecDeque;
use std::sync::{Arc, Mutex};
use std::time::Duration;

type Log = Arc<Mutex<Vec<Value>>>;

enum Step {
    Frame(Value),
    /// Go on when this many frames were sent on the connection.
    Sent(usize),
    /// Go on when the hooks were called this many times.
    Called(usize),
    Sleep(u64),
    Drop,
}
use Step::{Called, Drop as Lost, Frame, Sent, Sleep};

struct Reader {
    script: VecDeque<Step>,
    sent: Log,
    called: Log,
}

#[async_trait]
impl MessageReader for Reader {
    async fn next(&mut self) -> Result<Option<String>, Error> {
        // Cancel-safe: a step leaves the script only when it is done.
        loop {
            match self.script.front() {
                Some(Sent(n)) if self.sent.lock().unwrap().len() < *n => {
                    tokio::time::sleep(Duration::from_millis(1)).await;
                }
                Some(Called(n)) if self.called.lock().unwrap().len() < *n => {
                    tokio::time::sleep(Duration::from_millis(1)).await;
                }
                Some(Sent(_) | Called(_)) => {
                    self.script.pop_front();
                }
                Some(Sleep(ms)) => {
                    tokio::time::sleep(Duration::from_millis(*ms)).await;
                    self.script.pop_front();
                }
                Some(Frame(_)) => {
                    let Some(Frame(frame)) = self.script.pop_front() else {
                        unreachable!()
                    };
                    return Ok(Some(frame.to_string()));
                }
                Some(Lost) | None => return Ok(None),
            }
        }
    }
}

struct Writer {
    sent: Log,
    /// The frame type whose send fails, as on a socket that just closed.
    failing: &'static str,
}

#[async_trait]
impl MessageWriter for Writer {
    async fn send(&mut self, payload: String) -> Result<(), Error> {
        let frame: Value = serde_json::from_str(&payload).unwrap();
        if frame["type"] == self.failing {
            return Err(Error::Protocol("socket closed".into()));
        }
        self.sent.lock().unwrap().push(frame);
        Ok(())
    }
}

struct Lobbies {
    scripts: Mutex<VecDeque<Vec<Step>>>,
    /// What was sent, per connection.
    sent: Mutex<Vec<Log>>,
    called: Log,
    failing: &'static str,
}

#[async_trait]
impl LobbyTransport for Lobbies {
    async fn connect_lobby(
        &self,
        _url: &str,
        _user_agent: &str,
    ) -> Result<(Box<dyn MessageReader>, Box<dyn MessageWriter>), Error> {
        let script = self.scripts.lock().unwrap().pop_front();
        let sent = Log::default();
        self.sent.lock().unwrap().push(Arc::clone(&sent));
        Ok((
            Box::new(Reader {
                script: script.expect("one connection too many").into(),
                sent: Arc::clone(&sent),
                called: Arc::clone(&self.called),
            }),
            Box::new(Writer {
                sent,
                failing: self.failing,
            }),
        ))
    }

    async fn connect_gateway(
        &self,
        _url: &str,
        _token: &str,
        _user_agent: &str,
    ) -> Result<(Box<dyn MessageReader>, Box<dyn MessageWriter>), Error> {
        unreachable!("no match in these tests")
    }
}

/// Answers with `answer`, and notes each call in `called` when it is done.
struct Answering {
    answer: fn(&InboundChallenge) -> Option<bool>,
    called: Log,
}

impl Bot for Answering {
    fn decide(&mut self, _state: &GameState) -> Action {
        Action::Fold
    }
    fn answers_challenges() -> bool {
        true
    }
    fn on_challenge(&mut self, challenge: &InboundChallenge) -> Option<bool> {
        self.called
            .lock()
            .unwrap()
            .push(json!(format!("{challenge:?}")));
        (self.answer)(challenge)
    }
    fn on_challenge_update(&mut self, msg: &Value) {
        self.called.lock().unwrap().push(msg.clone());
        assert_ne!(msg["detail"], "panic", "boom");
    }
}

/// Implements the hook but does not opt in.
struct NotOptedIn(Log);

impl Bot for NotOptedIn {
    fn decide(&mut self, _state: &GameState) -> Action {
        Action::Fold
    }
    fn on_challenge(&mut self, _challenge: &InboundChallenge) -> Option<bool> {
        self.0.lock().unwrap().push(json!("called"));
        Some(true)
    }
}

fn hello() -> Step {
    Frame(json!({"type": "hello", "endpoint": "lobby", "capabilities": ["inbound_challenges"]}))
}
fn old_hello() -> Step {
    Frame(json!({"type": "hello", "endpoint": "lobby"}))
}
fn ping() -> Step {
    Frame(json!({"type": "ping"}))
}
fn evict() -> Step {
    Frame(json!({"type": "evict"}))
}

fn challenge_frame() -> Value {
    json!({
        "type": "challenge_received",
        "challenge_id": "c1",
        "source": "direct",
        "challenger_bot_id": "b2",
        "challenger_name": "SomeBot",
        "challenger_rating": 1512.5,
        "game_type": "poker",
        "rated": true,
        "decision_timeout_ms": 30000,
        "expires_in_seconds": 57,
        "auto_accepted": false,
    })
}

/// The challenge with one field changed.
fn challenge_with(key: &str, value: Value) -> Step {
    let mut frame = challenge_frame();
    frame[key] = value;
    Frame(frame)
}

fn challenge() -> Step {
    Frame(challenge_frame())
}

struct Played {
    /// What was sent, per connection.
    sent: Vec<Vec<Value>>,
    called: Vec<Value>,
}

impl Played {
    fn kinds(&self) -> Vec<&str> {
        self.sent[0]
            .iter()
            .map(|frame| frame["type"].as_str().unwrap())
            .collect()
    }
}

async fn run<B: Bot>(
    scripts: Vec<Vec<Step>>,
    failing: &'static str,
    options: RunExternalOptions,
    bot: impl Fn(Log) -> B + Send + Sync + 'static,
) -> Played {
    let called = Log::default();
    let transport = Arc::new(Lobbies {
        scripts: Mutex::new(scripts.into()),
        sent: Mutex::default(),
        called: Arc::clone(&called),
        failing,
    });
    let for_bot = Arc::clone(&called);
    let session = run_external_with_transport(
        move || bot(Arc::clone(&for_bot)),
        RunExternalOptions {
            url: Some("wss://staging.chipzen.ai/ws/external/bot/test-bot-uuid".into()),
            token: Some("cz_extbot_x".into()),
            config: Some(Default::default()),
            retry_policy: Some(RetryPolicy {
                max_reconnect_attempts: 3,
                initial_backoff_ms: 1,
                max_backoff_ms: 1,
                ..Default::default()
            }),
            ..options
        },
        Arc::clone(&transport),
    );
    tokio::time::timeout(Duration::from_secs(20), session)
        .await
        .expect("the session did not end")
        .unwrap();
    let sent = transport.sent.lock().unwrap();
    let called = called.lock().unwrap().clone();
    Played {
        sent: sent.iter().map(|s| s.lock().unwrap().clone()).collect(),
        called,
    }
}

/// One connection, with a bot that opted in and gives `answer`.
async fn play(script: Vec<Step>, answer: fn(&InboundChallenge) -> Option<bool>) -> Played {
    run(vec![script], "", Default::default(), move |called| {
        Answering { answer, called }
    })
    .await
}

#[tokio::test]
async fn client_hello_goes_out_once_after_the_server_hello() {
    let script = vec![
        Sleep(20),
        Sent(1),
        hello(),
        hello(),
        ping(),
        Sent(3),
        evict(),
    ];
    let played = run(vec![script], "", Default::default(), NotOptedIn).await;
    assert_eq!(
        played.sent[0],
        [
            json!({"type": "authenticate", "token": "cz_extbot_x"}),
            json!({
                "type": "hello",
                "client_name": "chipzen-sdk-rust",
                "client_version": env!("CARGO_PKG_VERSION"),
                "capabilities": [], // not declared, though the server offers it
            }),
            json!({"type": "pong"}),
        ]
    );
}

#[tokio::test]
async fn nothing_is_sent_after_authenticate_before_the_server_hello() {
    let played = play(vec![Sleep(20), evict()], |_| Some(true)).await;
    assert_eq!(played.kinds(), ["authenticate"]);
}

#[tokio::test]
async fn client_hello_carries_the_callers_name_and_version() {
    let options = RunExternalOptions {
        client_name: Some("my-client".into()),
        client_version: Some("9.9".into()),
        ..Default::default()
    };
    let played = run(vec![vec![old_hello(), evict()]], "", options, NotOptedIn).await;
    assert_eq!(played.sent[0][1]["client_name"], "my-client");
    assert_eq!(played.sent[0][1]["client_version"], "9.9");
}

#[tokio::test]
async fn a_failed_client_hello_does_not_change_how_the_session_ends() {
    // Reads the evict: a second connection would panic the transport.
    let scripts = vec![vec![hello(), evict()]];
    let played = run(scripts, "hello", Default::default(), NotOptedIn).await;
    assert_eq!(played.kinds(), ["authenticate"]);
}

#[tokio::test]
async fn true_accepts_and_false_declines() {
    let script = || vec![hello(), challenge(), Sent(3), evict()];
    let accepted = play(script(), |_| Some(true)).await;
    assert_eq!(
        accepted.sent[0][1]["capabilities"],
        json!(["inbound_challenges"])
    );
    assert_eq!(
        accepted.sent[0][2],
        json!({"type": "challenge_accept", "challenge_id": "c1"})
    );
    let declined = play(script(), |_| Some(false)).await;
    assert_eq!(
        declined.sent[0][2],
        json!({"type": "challenge_decline", "challenge_id": "c1"})
    );
}

#[tokio::test]
async fn the_hook_gets_every_field() {
    let script = vec![hello(), challenge(), Sent(3), evict()];
    let played = play(script, |c| {
        Some(
            c.challenge_id == "c1"
                && c.source == "direct"
                && c.challenger_bot_id == "b2"
                && c.challenger_name == "SomeBot"
                && c.challenger_rating == Some(1512.5)
                && c.game_type == "poker"
                && c.rated
                && c.decision_timeout_ms == Some(30_000)
                && c.expires_in_seconds == 57.0
                && !c.auto_accepted,
        )
    })
    .await;
    assert_eq!(played.kinds()[2], "challenge_accept");
}

#[tokio::test]
async fn optional_fields_have_defaults() {
    let mut frame = challenge_frame();
    for key in ["challenger_rating", "game_type", "auto_accepted"] {
        frame.as_object_mut().unwrap().remove(key);
    }
    let played = play(vec![hello(), Frame(frame), Sent(3), evict()], |c| {
        Some(c.challenger_rating.is_none() && c.game_type == "poker" && !c.auto_accepted)
    })
    .await;
    assert_eq!(played.kinds()[2], "challenge_accept");
}

#[tokio::test]
async fn none_or_a_panic_sends_nothing_and_the_lobby_goes_on() {
    for answer in [|_: &_| None, |_: &InboundChallenge| panic!("boom")] {
        let script = vec![
            hello(),
            challenge(),
            Called(1),
            Sleep(20),
            // The same bot still takes the next one.
            challenge_with("challenge_id", json!("c2")),
            Called(2),
            Sleep(20),
            ping(),
            Sent(3),
            evict(),
        ];
        let played = play(script, answer).await;
        assert_eq!(played.kinds(), ["authenticate", "hello", "pong"]);
    }
}

#[tokio::test]
async fn a_late_answer_is_not_sent() {
    // Leaves the hook 50 ms.
    let script = vec![
        hello(),
        challenge_with("expires_in_seconds", json!(2.05)),
        Called(1),
        Sleep(300),
        evict(),
    ];
    let played = play(script, |_| {
        std::thread::sleep(Duration::from_millis(150));
        Some(true)
    })
    .await;
    assert_eq!(played.kinds(), ["authenticate", "hello"]);
}

#[tokio::test]
async fn a_challenge_that_waited_too_long_for_the_hook_is_skipped() {
    let script = vec![
        hello(),
        challenge(),
        challenge_with("expires_in_seconds", json!(2.05)),
        Sent(3),
        Sleep(50),
        evict(),
    ];
    let played = play(script, |_| {
        std::thread::sleep(Duration::from_millis(200));
        Some(true)
    })
    .await;
    assert_eq!(played.called.len(), 1);
    assert_eq!(
        played.kinds(),
        ["authenticate", "hello", "challenge_accept"]
    );
}

#[tokio::test]
async fn the_heartbeat_is_answered_while_the_hook_thinks() {
    let script = vec![hello(), challenge(), Called(1), ping(), Sent(4), evict()];
    let played = play(script, |_| {
        std::thread::sleep(Duration::from_millis(200));
        Some(true)
    })
    .await;
    assert_eq!(played.kinds()[2..], ["pong", "challenge_accept"]);
}

#[tokio::test]
async fn a_hook_that_never_returns_does_not_hold_up_the_end() {
    let script = vec![hello(), challenge(), Called(1), evict()];
    let played = play(script, |_| loop {
        std::thread::park();
    })
    .await;
    assert_eq!(played.kinds(), ["authenticate", "hello"]);
}

#[tokio::test]
async fn the_hook_is_not_called_when_there_is_nothing_to_answer() {
    let script = vec![
        hello(),
        challenge_with("auto_accepted", json!(true)),
        challenge_with("expires_in_seconds", json!(2)),
        // Unreadable frames, and one of a kind this release does not know.
        Frame(json!({"type": "challenge_received"})),
        challenge_with("challenge_id", Value::Null),
        challenge_with("challenge_id", json!("")),
        challenge_with("expires_in_seconds", json!("soon")),
        Frame(json!({"type": "something_new"})),
        ping(),
        Sent(3),
        Sleep(20),
        evict(),
    ];
    let played = play(script, |_| Some(true)).await;
    assert!(played.called.is_empty());
    assert_eq!(played.kinds(), ["authenticate", "hello", "pong"]);
}

#[tokio::test]
async fn a_server_that_does_not_offer_it_never_reaches_the_hook() {
    let odd = Frame(json!({"type": "hello", "capabilities": "inbound_challenges"}));
    for server_hello in [old_hello(), odd] {
        let script = vec![
            server_hello,
            challenge(),
            ping(),
            Sent(3),
            Sleep(20),
            evict(),
        ];
        let played = play(script, |_| Some(true)).await;
        assert!(played.called.is_empty());
        assert_eq!(played.kinds(), ["authenticate", "hello", "pong"]);
        assert_eq!(played.sent[0][1]["capabilities"], json!([]));
    }
}

#[tokio::test]
async fn a_bot_that_did_not_opt_in_is_never_asked() {
    let scripts = vec![vec![hello(), challenge(), Sleep(50), evict()]];
    let played = run(scripts, "", Default::default(), NotOptedIn).await;
    assert!(played.called.is_empty());
    assert_eq!(played.kinds(), ["authenticate", "hello"]);
}

#[tokio::test]
async fn each_reconnect_opts_in_again() {
    let scripts = vec![
        vec![hello(), Lost],
        vec![old_hello(), Lost],
        vec![hello(), challenge(), Sent(3), evict()],
    ];
    let played = run(scripts, "", Default::default(), |called| Answering {
        answer: |_| Some(true),
        called,
    })
    .await;
    let declared: Vec<_> = played.sent.iter().map(|s| &s[1]["capabilities"]).collect();
    let on = json!(["inbound_challenges"]);
    assert_eq!(declared, [&on, &json!([]), &on]);
    assert_eq!(played.sent[2][2]["type"], "challenge_accept");
}

#[tokio::test]
async fn an_answer_that_cannot_be_sent_does_not_end_the_session() {
    let scripts = vec![vec![
        hello(),
        challenge(),
        Called(1),
        Sleep(20),
        ping(),
        Sent(3),
        evict(),
    ]];
    let played = run(scripts, "challenge_accept", Default::default(), |called| {
        Answering {
            answer: |_| Some(true),
            called,
        }
    })
    .await;
    assert_eq!(played.kinds(), ["authenticate", "hello", "pong"]);
}

#[tokio::test]
async fn updates_reach_the_bot_also_after_a_panic() {
    let update = |detail: &str| {
        json!({"type": "challenge_update", "challenge_id": "c9", "status": "declined",
               "detail": detail})
    };
    let result = json!({"type": "challenge_answer_result", "challenge_id": "c1", "status": "ok"});
    let script = vec![
        hello(),
        Frame(result),
        Frame(update("panic")),
        Frame(update("x")),
        Called(2),
        evict(),
    ];
    let played = play(script, |_| None).await;
    assert_eq!(played.called, [update("panic"), update("x")]);
    assert_eq!(played.kinds(), ["authenticate", "hello"]);
}

/// A game on a rule set with its own clock: no `decision_timeout_ms`.
fn chess_frame() -> Value {
    let mut frame = challenge_frame();
    frame.as_object_mut().unwrap().remove("decision_timeout_ms");
    frame["game_type"] = json!("chess");
    frame["rule_set_id"] = json!("chess-1.0");
    frame["window_ms"] = json!(1000);
    frame["bank_ms"] = json!(60000);
    frame["ply_cap"] = json!(300);
    frame
}

fn has_the_chess_clock(c: &InboundChallenge) -> bool {
    c.game_type == "chess"
        && c.decision_timeout_ms.is_none()
        && c.rule_set_id.as_deref() == Some("chess-1.0")
        && (c.window_ms, c.bank_ms, c.ply_cap) == (Some(1000), Some(60_000), Some(300))
}

#[tokio::test]
async fn a_challenge_with_its_own_clock_reaches_the_hook() {
    let script = vec![hello(), Frame(chess_frame()), Sent(3), evict()];
    let played = play(script, |c| Some(c.rated && has_the_chess_clock(c))).await;
    assert_eq!(
        played.sent[0][2],
        json!({"type": "challenge_accept", "challenge_id": "c1"})
    );
}

#[tokio::test]
async fn an_unrated_challenge_from_an_own_bot_reaches_the_hook() {
    let mut frame = chess_frame();
    frame["rated"] = json!(false);
    frame["challenger_rating"] = Value::Null;
    let script = vec![hello(), Frame(frame), Sent(3), evict()];
    // Declines when every field is right, so both answers are covered.
    let played = play(script, |c| {
        Some(c.rated || c.challenger_rating.is_some() || !has_the_chess_clock(c))
    })
    .await;
    assert_eq!(
        played.sent[0][2],
        json!({"type": "challenge_decline", "challenge_id": "c1"})
    );
}

#[tokio::test]
async fn a_limit_the_rule_set_does_not_have_is_none() {
    let mut frame = chess_frame();
    for key in ["bank_ms", "ply_cap"] {
        frame.as_object_mut().unwrap().remove(key);
    }
    let script = vec![hello(), Frame(frame), Sent(3), evict()];
    let played = play(script, |c| {
        Some((c.window_ms, c.bank_ms, c.ply_cap) == (Some(1000), None, None))
    })
    .await;
    assert_eq!(played.kinds()[2], "challenge_accept");
}

#[tokio::test]
async fn a_poker_challenge_has_no_rule_set() {
    let script = vec![hello(), challenge(), Sent(3), evict()];
    let played = play(script, |c| {
        Some(c.rule_set_id.is_none() && (c.window_ms, c.bank_ms, c.ply_cap) == (None, None, None))
    })
    .await;
    assert_eq!(played.kinds()[2], "challenge_accept");
}

#[tokio::test]
async fn a_challenge_without_a_usable_clock_is_refused() {
    let chess_with = |key: &str, value: Value| {
        let mut frame = chess_frame();
        frame[key] = value;
        Frame(frame)
    };
    let script = vec![
        hello(),
        // Neither a time per decision nor a rule set.
        challenge_with("decision_timeout_ms", Value::Null),
        chess_with("rule_set_id", Value::Null),
        challenge_with("decision_timeout_ms", json!("soon")),
        chess_with("rule_set_id", json!("")),
        chess_with("rule_set_id", json!(1)),
        chess_with("window_ms", json!("soon")),
        chess_with("rated", Value::Null),
        ping(),
        Sent(3),
        Sleep(20),
        evict(),
    ];
    let played = play(script, |_| Some(true)).await;
    assert!(played.called.is_empty());
    assert_eq!(played.kinds(), ["authenticate", "hello", "pong"]);
}

#[tokio::test]
async fn junk_clock_fields_do_not_cost_a_poker_challenge() {
    for (key, junk) in [
        ("rule_set_id", json!("")),
        ("rule_set_id", json!(1)),
        ("window_ms", json!("soon")),
    ] {
        let script = vec![hello(), challenge_with(key, junk), Sent(3), evict()];
        let played = play(script, |c| {
            Some(
                c.decision_timeout_ms == Some(30_000)
                    && c.rule_set_id.is_none()
                    && c.window_ms.is_none(),
            )
        })
        .await;
        assert_eq!(played.kinds()[2], "challenge_accept");
    }
}
