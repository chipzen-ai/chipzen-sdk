//! `run_bot`, which an uploaded bot uses, when the connection drops in the
//! middle of a poker match: on a real local WebSocket server.

use chipzen_bot::{run_bot, Action, Bot, Error, GameState, RetryPolicy, RunBotOptions};
use futures_util::{SinkExt, StreamExt};
use serde_json::{json, Value};
use std::borrow::Cow;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;
use tokio::net::TcpListener;
use tokio_tungstenite::tungstenite::protocol::CloseFrame;
use tokio_tungstenite::tungstenite::Message;

#[derive(Clone, Copy)]
enum End {
    Code(u16),
    NoCode,
    Cut,
}

type Script = (Vec<Value>, End);

struct Checker(Arc<Mutex<Vec<i64>>>);

/// Still thinking when the server has long closed the socket.
struct Slow(Arc<AtomicUsize>);
impl Bot for Slow {
    fn decide(&mut self, _state: &GameState) -> Action {
        std::thread::sleep(Duration::from_millis(300));
        Action::Check
    }
    fn on_match_end(&mut self, _results: &Value) {
        self.0.fetch_add(1, Ordering::SeqCst);
    }
}

impl Bot for Checker {
    fn decide(&mut self, state: &GameState) -> Action {
        self.0.lock().unwrap().push(state.your_seat);
        Action::Check
    }
}

struct Played {
    result: Result<Option<Value>, Error>,
    connections: usize,
    answers: Vec<String>,
    seats: Vec<i64>,
}

fn seats() -> Value {
    json!([{ "seat": 0, "is_self": false }, { "seat": 1, "is_self": true }])
}

fn start() -> Value {
    json!({ "type": "match_start", "match_id": "m1", "seats": seats() })
}

fn turn(id: &str) -> Value {
    json!({
        "type": "turn_request",
        "match_id": "m1",
        "request_id": id,
        "valid_actions": ["fold", "check"],
        "state": { "your_hole_cards": ["Ah", "Kd"], "pot": 100, "your_stack": 900 },
    })
}

fn match_end() -> Value {
    json!({ "type": "match_end", "match_id": "m1", "reason": "complete" })
}

/// Plays `scripts[i]` on connection i; the last one repeats. Three retries.
async fn play(scripts: Vec<Script>) -> Played {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let port = listener.local_addr().unwrap().port();
    let connections = Arc::new(AtomicUsize::new(0));
    let answers = Arc::new(Mutex::new(Vec::new()));
    let (counter, heard) = (Arc::clone(&connections), Arc::clone(&answers));
    let server = tokio::spawn(async move {
        while let Ok((stream, _)) = listener.accept().await {
            let n = counter.fetch_add(1, Ordering::SeqCst);
            let (frames, end) = scripts[n.min(scripts.len() - 1)].clone();
            let mut ws = tokio_tungstenite::accept_async(stream).await.unwrap();
            ws.next().await; // authenticate
            let hello = json!({ "type": "hello", "selected_version": "1.0" });
            ws.send(Message::Text(hello.to_string())).await.unwrap();
            ws.next().await; // the bot's hello
            for frame in frames {
                ws.send(Message::Text(frame.to_string())).await.unwrap();
                if frame["type"] == "turn_request" || frame.get("pending_request").is_some() {
                    let Some(Ok(Message::Text(answer))) = ws.next().await else {
                        break;
                    };
                    let answer: Value = serde_json::from_str(&answer).unwrap();
                    let id = answer["request_id"].as_str().unwrap().to_string();
                    heard.lock().unwrap().push(id);
                }
            }
            let frame = match end {
                End::Cut => continue, // dropped with no close frame
                End::NoCode => None,
                End::Code(code) => Some(CloseFrame {
                    code: code.into(),
                    reason: Cow::Borrowed("why"),
                }),
            };
            let _ = ws.close(frame).await;
            while let Some(Ok(_)) = ws.next().await {}
        }
    });
    let options = RunBotOptions {
        token: Some("tok".to_string()),
        retry_policy: RetryPolicy {
            max_reconnect_attempts: 3,
            initial_backoff_ms: 1,
            max_backoff_ms: 1,
            ..RetryPolicy::default()
        },
        ..RunBotOptions::default()
    };
    let asked = Arc::new(Mutex::new(Vec::new()));
    let url = format!("ws://127.0.0.1:{port}/ws/match/m1/bot");
    let run = run_bot(&url, Checker(Arc::clone(&asked)), options);
    let result = tokio::time::timeout(Duration::from_secs(5), run)
        .await
        .expect("run_bot kept reconnecting");
    server.abort();
    let (answers, seats) = (answers.lock().unwrap(), asked.lock().unwrap());
    Played {
        result,
        connections: connections.load(Ordering::SeqCst),
        answers: answers.clone(),
        seats: seats.clone(),
    }
}

#[tokio::test]
async fn plays_on_after_a_drop() {
    for end in [End::Cut, End::Code(1011), End::Code(1012), End::Code(4011)] {
        let back = json!({
            "type": "reconnected", "seats": seats(), "pending_request": turn("r2"),
        });
        let played = play(vec![
            (vec![start(), turn("r1")], end),
            (vec![back, turn("r3"), match_end()], End::Code(1000)),
        ])
        .await;
        assert_eq!(played.result.unwrap().unwrap()["reason"], "complete");
        assert_eq!(played.connections, 2);
        assert_eq!(played.answers, ["r1", "r2", "r3"]);
        assert_eq!(played.seats, [1, 1, 1]);
    }
}

#[tokio::test]
async fn does_not_come_back_after_a_normal_close() {
    for end in [End::Code(1000), End::Code(1001), End::NoCode] {
        let played = play(vec![(vec![start(), turn("r1")], end)]).await;
        assert!(played.result.unwrap().is_none());
        assert_eq!(played.connections, 1);
    }
}

#[tokio::test]
async fn does_not_take_back_a_seat_another_connection_took_over() {
    let numbered = |mut frame: Value, seq: i64| {
        frame["seq"] = seq.into();
        frame
    };
    // An `error` sent just before a close is numbered from 1 again.
    let taken = json!({ "type": "error", "seq": 1, "code": "replaced_by_new_connection" });
    let told = vec![numbered(start(), 5), numbered(turn("r1"), 6), taken];
    for script in [
        (vec![start(), turn("r1")], End::Code(4000)),
        (told, End::Cut),
    ] {
        let played = play(vec![script]).await;
        assert!(played.result.unwrap().is_none());
        assert_eq!(played.connections, 1);
    }
}

#[tokio::test]
async fn does_not_come_back_after_a_terminal_close() {
    let played = play(vec![(vec![start(), turn("r1")], End::Code(4010))]).await;
    assert!(matches!(
        played.result,
        Err(Error::ProtocolClose { code: 4010, .. })
    ));
    assert_eq!(played.connections, 1);
}

#[tokio::test]
async fn does_not_come_back_when_refused_for_the_matchs_game() {
    let refusal = json!({
        "type": "error", "code": "EXTAPI_CLIENT_GAME_UNSUPPORTED", "message": "declare draw27",
    });
    for end in [End::Code(4002), End::Cut] {
        let played = play(vec![(vec![refusal.clone()], end)]).await;
        assert!(played.result.unwrap().is_none());
        assert_eq!(played.connections, 1);
    }
}

#[tokio::test]
async fn gives_up_when_the_seat_is_refused_each_time() {
    let refusal = json!({ "type": "error", "code": "duplicate_participant", "message": "taken" });
    let played = play(vec![
        (vec![start(), turn("r1")], End::Cut),
        (vec![refusal], End::Code(4011)),
    ])
    .await;
    assert!(matches!(played.result, Err(Error::RetriesExhausted { .. })));
    assert_eq!(played.connections, 4); // the match and 3 retries
}

/// The server sends `frames` and `code` while `decide()` runs, then drops the
/// socket, so the bot's next sends fail. Returns also how often `on_match_end` ran.
async fn told_while_deciding(frames: Vec<Value>, code: u16) -> (Played, usize) {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let port = listener.local_addr().unwrap().port();
    let connections = Arc::new(AtomicUsize::new(0));
    let counter = Arc::clone(&connections);
    let server = tokio::spawn(async move {
        while let Ok((stream, _)) = listener.accept().await {
            counter.fetch_add(1, Ordering::SeqCst);
            let mut ws = tokio_tungstenite::accept_async(stream).await.unwrap();
            ws.next().await; // authenticate
            let hello = json!({ "type": "hello", "selected_version": "1.0" });
            ws.send(Message::Text(hello.to_string())).await.unwrap();
            ws.next().await; // the bot's hello
            let _ = ws.send(Message::Text(turn("r1").to_string())).await;
            for frame in &frames {
                let _ = ws.send(Message::Text(frame.to_string())).await;
            }
            let reason = Cow::Borrowed("why");
            let code = code.into();
            let _ = ws.close(Some(CloseFrame { code, reason })).await;
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
    });
    let options = RunBotOptions {
        token: Some("tok".to_string()),
        retry_policy: RetryPolicy {
            max_reconnect_attempts: 1,
            initial_backoff_ms: 1,
            max_backoff_ms: 1,
            ..RetryPolicy::default()
        },
        ..RunBotOptions::default()
    };
    let ends = Arc::new(AtomicUsize::new(0));
    let url = format!("ws://127.0.0.1:{port}/ws/match/m1/bot");
    let result = run_bot(&url, Slow(Arc::clone(&ends)), options).await;
    server.abort();
    let played = Played {
        result,
        connections: connections.load(Ordering::SeqCst),
        answers: Vec::new(),
        seats: Vec::new(),
    };
    (played, ends.load(Ordering::SeqCst))
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn what_came_while_deciding_counts_when_the_answer_cannot_be_sent() {
    // Answering the pings is what fails first, before the rest is read.
    let ping = json!({ "type": "ping" });
    let taken = json!({ "type": "error", "code": "replaced_by_new_connection" });
    for (frames, code) in [
        (vec![ping.clone(), taken], 4000),
        (vec![ping.clone(), ping.clone()], 4000),
        (vec![ping.clone(), ping.clone()], 1000),
    ] {
        let (played, _) = told_while_deciding(frames, code).await;
        assert!(played.result.unwrap().is_none(), "{code}");
        assert_eq!(played.connections, 1, "{code}");
    }

    let (played, _) = told_while_deciding(vec![ping.clone(), ping.clone()], 4010).await;
    let final_close = matches!(played.result, Err(Error::ProtocolClose { code: 4010, .. }));
    assert!(final_close);
    assert_eq!(played.connections, 1);

    let (played, ends) = told_while_deciding(vec![ping, match_end()], 1000).await;
    assert_eq!(played.result.unwrap().unwrap()["reason"], "complete");
    assert_eq!((played.connections, ends), (1, 1));
}
