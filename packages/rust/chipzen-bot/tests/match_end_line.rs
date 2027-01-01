//! The one line a remote match logs when it ends, on stderr.
//!
//! Each test runs itself again as another process, which plays, and reads what
//! that process wrote. The cases are `packages/common/match_end_cases.json`, which
//! the Python and JavaScript tests read too.

use async_trait::async_trait;
use chipzen_bot::{
    run_external_with_transport, Action, AnyBot, BigBadBots, BigBadBotsBot, Bot, ChipzenConfig,
    Error, GameState, LobbyTransport, MessageReader, MessageWriter, RetryPolicy,
    RunExternalOptions,
};
use serde_json::{json, Value};
use std::collections::{HashMap, VecDeque};
use std::future::Future;
use std::path::Path;
use std::process::Command;
use std::sync::{Arc, Mutex};
use std::time::Duration;

const CHILD: &str = "CHIPZEN_TEST_MATCH_END";

/// Run `play` in a process of its own, and return the lines about a match in order.
/// `None` in that process. `test` is the name of the calling test.
async fn lines_of(test: &str, play: impl Future<Output = ()>) -> Option<Vec<String>> {
    if std::env::var_os(CHILD).is_some() {
        let in_time = tokio::time::timeout(Duration::from_secs(20), play).await;
        in_time.expect("the matches should be over");
        return None;
    }
    let output = Command::new(std::env::current_exe().unwrap())
        .args([test, "--exact", "--nocapture", "--test-threads=1"])
        .env(CHILD, "1")
        .output()
        .unwrap();
    let said = String::from_utf8(output.stderr).unwrap();
    assert!(output.status.success(), "{said}");
    let about_a_match = |line: &&str| line.starts_with("chipzen-sdk: match ");
    Some(
        said.lines()
            .filter(about_a_match)
            .map(String::from)
            .collect(),
    )
}

/// The frames of one connection; each comes after its wait.
type Script = Vec<(u64, Value)>;

struct Reader {
    script: VecDeque<(u64, Value)>,
    stays_open: bool,
}

#[async_trait]
impl MessageReader for Reader {
    async fn next(&mut self) -> Result<Option<String>, Error> {
        if let Some((wait, _)) = self.script.front_mut() {
            // The lobby cancels a read that takes long; the wait then starts again.
            tokio::time::sleep(Duration::from_millis(*wait)).await;
        }
        match self.script.pop_front() {
            Some((_, frame)) => Ok(Some(frame.to_string())),
            None if self.stays_open => std::future::pending().await,
            None => Ok(None),
        }
    }
}

struct Writer;

#[async_trait]
impl MessageWriter for Writer {
    async fn send(&mut self, _: String) -> Result<(), Error> {
        Ok(())
    }
}

struct Transport {
    lobby: Script,
    /// The connections of each match, one after the other.
    matches: Mutex<HashMap<String, VecDeque<Script>>>,
}

type Connection = (Box<dyn MessageReader>, Box<dyn MessageWriter>);

#[async_trait]
impl LobbyTransport for Transport {
    async fn connect_lobby(&self, _: &str, _: &str) -> Result<Connection, Error> {
        let script = self.lobby.clone().into();
        let stays_open = true;
        Ok((Box::new(Reader { script, stays_open }), Box::new(Writer)))
    }

    async fn connect_gateway(&self, url: &str, _: &str, _: &str) -> Result<Connection, Error> {
        let id = url.rsplit('/').next().unwrap();
        let mut matches = self.matches.lock().unwrap();
        let script = matches.get_mut(id).unwrap().pop_front().unwrap().into();
        let stays_open = false;
        Ok((Box::new(Reader { script, stays_open }), Box::new(Writer)))
    }
}

struct Plain;
impl Bot for Plain {
    fn decide(&mut self, _: &GameState) -> Action {
        Action::Fold
    }
}
impl BigBadBotsBot for Plain {
    fn act(&mut self, _: &chipzen_bot::bigbadbots::FightState) -> Action {
        unreachable!("no fight here")
    }
}

/// Plays the matches, and checks that each returned its message as it was sent.
async fn play<B: AnyBot>(
    factory: impl Fn() -> B + Send + Sync + 'static,
    lobby: Script,
    matches: Vec<(&str, Vec<Script>)>,
) {
    // How soon the lobby notices that the last match is over. It also cuts a wait
    // in the lobby's script short, so that must fit in.
    let waits = lobby.iter().any(|(wait, _)| *wait > 0);
    chipzen_bot::_set_lobby_recv_timeout_ms(if waits { 500 } else { 5 });
    let plays = matches.iter().map(|(_, scripts)| {
        let ends = |script: &&Script| script.last().unwrap().1["type"] == "match_end";
        scripts.iter().filter(ends).count()
    });
    let count: usize = plays.sum();
    let sent: Vec<Value> = matches
        .iter()
        .flat_map(|(_, scripts)| {
            scripts
                .iter()
                .map(|script| script.last().unwrap().1.clone())
        })
        .collect();
    let matches = matches
        .into_iter()
        .map(|(id, scripts)| (id.to_string(), scripts.into()))
        .collect();
    let transport = Transport {
        lobby,
        matches: Mutex::new(matches),
    };
    let options = RunExternalOptions {
        url: Some("wss://example.test/ws/external/bot/b1".into()),
        token: Some("cz_extbot_x".into()),
        config: Some(ChipzenConfig::default()),
        retry_policy: Some(RetryPolicy::new(3, 1, 1, 1.0).unwrap()),
        max_matches: Some(count as u64),
        ..RunExternalOptions::default()
    };
    let results = run_external_with_transport(factory, options, Arc::new(transport)).await;
    let results = results.unwrap();
    assert_eq!(results.len(), count);
    for result in results {
        assert!(sent.contains(&result.end.unwrap()));
    }
}

fn cases() -> Vec<Value> {
    let path = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../common/match_end_cases.json");
    let mut file: Value = serde_json::from_str(&std::fs::read_to_string(path).unwrap()).unwrap();
    serde_json::from_value(file["cases"].take()).unwrap()
}

fn case(name: &str) -> Value {
    cases().into_iter().find(|c| c["name"] == name).unwrap()
}

fn matched(id: &str, game: &Value) -> Value {
    json!({ "type": "matched", "match_id": id, "game_type": game,
            "gateway_ws_url": format!("/ws/external/match/{id}") })
}

fn hello(game: &Value) -> Value {
    let mut hello = json!({ "type": "hello", "selected_version": "1.0" });
    let shape = match game.as_str() {
        Some("draw27") => "27tripledraw",
        Some("ofc") => "pineapple",
        Some("bigbadbots") => "bigbadbots",
        _ => return hello,
    };
    hello["game"] = json!({ "game_type": game, "variant": game, "state_shape": shape });
    hello
}

fn start(own: &Value) -> Value {
    let seats: Vec<Value> = (0..6)
        .map(|seat| json!({ "seat": seat, "is_self": *own == seat }))
        .collect();
    json!({ "type": "match_start", "seats": seats })
}

fn ending(case: &Value, id: &str) -> Value {
    let mut end = case["end"].clone();
    end["type"] = json!("match_end");
    end["match_id"] = json!(id);
    end
}

fn now(frames: impl IntoIterator<Item = Value>) -> Script {
    frames.into_iter().map(|frame| (0, frame)).collect()
}

/// Every case of the games this SDK plays, each as a match of its own.
async fn play_cases(cases: &[Value]) {
    for case in cases {
        let game = &case["game_type"];
        let lobby = now([hello(&Value::Null), matched("m1", game)]);
        let script = now([hello(game), start(&case["seat"]), ending(case, "m1")]);
        if game == "bigbadbots" {
            play(|| BigBadBots(Plain), lobby, vec![("m1", vec![script])]).await;
        } else {
            play(|| Plain, lobby, vec![("m1", vec![script])]).await;
        }
    }
}

#[tokio::test]
async fn a_match_logs_its_end_and_returns_the_same_result() {
    let mut cases = cases();
    // This SDK has no chess bot.
    cases.retain(|c| c["game_type"] != "chess" && c["game_type"] != "fogofwar");
    let test = "a_match_logs_its_end_and_returns_the_same_result";
    let Some(lines) = lines_of(test, play_cases(&cases)).await else {
        return;
    };
    let wanted: Vec<String> = cases
        .iter()
        .map(|c| format!("chipzen-sdk: match m1: {}", c["text"].as_str().unwrap()))
        .collect();
    assert_eq!(lines, wanted);
}

#[tokio::test]
async fn one_line_after_a_reconnect_that_does_not_name_the_seat() {
    let none = Value::Null;
    let connections = vec![
        now([hello(&none), start(&json!(1))]),
        now([hello(&none), ending(&case("poker: won"), "m1")]),
    ];
    let lobby = now([hello(&none), matched("m1", &none)]);
    let test = "one_line_after_a_reconnect_that_does_not_name_the_seat";
    let played = play(|| Plain, lobby, vec![("m1", connections)]);
    if let Some(lines) = lines_of(test, played).await {
        let won = "chipzen-sdk: match m1: ended, you won after 237 hands";
        assert_eq!(lines, [won]);
    }
}

#[tokio::test]
async fn a_match_offered_again_after_its_end_gets_no_second_line() {
    let none = Value::Null;
    let connection = now([
        hello(&none),
        start(&json!(1)),
        ending(&case("poker: won"), "m1"),
    ]);
    let mut lobby = now([hello(&none), matched("m1", &none)]);
    lobby.push((100, matched("m1", &none)));
    let test = "a_match_offered_again_after_its_end_gets_no_second_line";
    let played = play(
        || Plain,
        lobby,
        vec![("m1", vec![connection.clone(), connection])],
    );
    if let Some(lines) = lines_of(test, played).await {
        let won = "chipzen-sdk: match m1: ended, you won after 237 hands";
        assert_eq!(lines, [won]);
    }
}

#[tokio::test]
async fn the_end_still_comes_after_the_relay_closed_without_a_result() {
    let none = Value::Null;
    let connections = ["the relay's own message", "poker: won"]
        .map(|name| now([hello(&none), start(&json!(1)), ending(&case(name), "m1")]));
    let mut lobby = now([hello(&none), matched("m1", &none)]);
    lobby.push((100, matched("m1", &none)));
    let test = "the_end_still_comes_after_the_relay_closed_without_a_result";
    let played = play(|| Plain, lobby, vec![("m1", connections.to_vec())]);
    if let Some(lines) = lines_of(test, played).await {
        let wanted = [
            "chipzen-sdk: match m1: connection closed by the server, result not known",
            "chipzen-sdk: match m1: ended, you won after 237 hands",
        ];
        assert_eq!(lines, wanted);
    }
}

#[tokio::test]
async fn two_matches_side_by_side() {
    let none = Value::Null;
    let lost = case("poker: lost");
    // m1 starts first and ends last, and has another seat.
    let mut first = now([hello(&none), start(&json!(0))]);
    first.push((300, ending(&lost, "m1")));
    let second = now([hello(&none), start(&json!(1)), ending(&lost, "m2")]);
    let lobby = now([hello(&none), matched("m1", &none), matched("m2", &none)]);
    let played = play(
        || Plain,
        lobby,
        vec![("m1", vec![first]), ("m2", vec![second])],
    );
    if let Some(lines) = lines_of("two_matches_side_by_side", played).await {
        let wanted = [
            "chipzen-sdk: match m2: ended, you lost after 48 hands",
            "chipzen-sdk: match m1: ended, you won after 48 hands",
        ];
        assert_eq!(lines, wanted);
    }
}
