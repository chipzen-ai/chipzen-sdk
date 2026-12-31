//! Nobody reads what the bot writes any more: stdout and stderr are closed
//! pipes, on which `println!` and `eprintln!` panic. No match may end by that.
//!
//! Each test runs itself again as another process, closes that process's
//! output, and plays there with something to log at every stage.

use async_trait::async_trait;
use chipzen_bot::bigbadbots::{load_fixtures, FightAction, FightState};
use chipzen_bot::{
    run_bot, run_external_with_transport, Action, AnyBot, BigBadBots, BigBadBotsBot, Bot,
    ChipzenConfig, Error, GameState, InboundChallenge, LobbySilenceTimeout, LobbyTransport,
    MessageReader, MessageWriter, RetryPolicy, RunBotOptions, RunExternalOptions,
};
use futures_util::{SinkExt, StreamExt};
use serde_json::{json, Value};
use std::collections::{HashMap, VecDeque};
use std::future::Future;
use std::io::{BufRead, BufReader, Read, Write};
use std::process::{Command, Stdio};
use std::sync::{Arc, Mutex};
use std::time::Duration;
use tokio_tungstenite::tungstenite::protocol::CloseFrame;
use tokio_tungstenite::tungstenite::Message;

// ---------------------------------------------------------------------------
// The process with closed output
// ---------------------------------------------------------------------------

/// Set in the second process: the file for its panic messages, which have
/// nowhere else to go.
const REPORT: &str = "CHIPZEN_TEST_CLOSED_OUTPUT";
/// How it says that everything went well. The test harness never exits with it.
const PLAYED: i32 = 42;
/// What the bots here panic with.
const ON_PURPOSE: &str = "on purpose";

/// Run `play` in a process of its own whose stdout and stderr are closed.
/// `test` is the name of the calling test.
async fn with_closed_output(test: &str, play: impl Future<Output = ()>) {
    let Some(report) = std::env::var_os(REPORT) else {
        return start_again(test);
    };
    println!("\nready");
    std::io::stdin().read_to_end(&mut Vec::new()).unwrap();
    let line = b"nobody reads this\n";
    assert!(std::io::stdout().write_all(line).is_err());
    assert!(std::io::stderr().write_all(line).is_err());

    // Every panic is written down, and then goes to Rust's own hook, which
    // prints it to stderr.
    let panics = Arc::new(Mutex::new(Vec::new()));
    let seen = panics.clone();
    let printing = std::panic::take_hook();
    std::panic::set_hook(Box::new(move |info| {
        seen.lock().unwrap().push(info.to_string());
        std::fs::write(&report, seen.lock().unwrap().join("\n")).unwrap();
        printing(info);
    }));
    let in_time = tokio::time::timeout(Duration::from_secs(40), play).await;
    in_time.expect("the match should be over");
    let panics = panics.lock().unwrap().clone();
    let bots_own = |panic: &String| panic.contains(ON_PURPOSE);
    assert!(panics.iter().all(bots_own), "a panic of the SDK");
    assert!(!panics.is_empty());
    std::process::exit(PLAYED);
}

fn start_again(test: &str) {
    let dir = tempfile::tempdir().unwrap();
    let report = dir.path().join("panics");
    let mut child = Command::new(std::env::current_exe().unwrap())
        .args([test, "--exact", "--nocapture", "--test-threads=1"])
        .env(REPORT, &report)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    let mut said = BufReader::new(child.stdout.take().unwrap()).lines();
    assert!(said.any(|line| line.unwrap() == "ready"));
    drop(said);
    drop(child.stderr.take());
    drop(child.stdin.take()); // Now it goes on.
    let status = child.wait().unwrap();
    let panics = std::fs::read_to_string(&report).unwrap_or_default();
    assert_eq!(status.code(), Some(PLAYED), "{status}, panics:\n{panics}");
}

// ---------------------------------------------------------------------------
// The bots
// ---------------------------------------------------------------------------

/// Panics in every hook, and decides by the order of the questions.
#[derive(Default)]
struct Poker {
    asked: u32,
}

impl Bot for Poker {
    fn decide(&mut self, _: &GameState) -> Action {
        self.asked += 1;
        match self.asked {
            1 => std::thread::sleep(Duration::from_millis(200)),
            2 => panic!("{ON_PURPOSE}"),
            3 => return Action::Check, // not on offer
            _ => {}
        }
        Action::Call
    }
    fn on_match_start(&mut self, _: &Value) {
        panic!("{ON_PURPOSE}");
    }
    fn on_round_start(&mut self, _: &Value) {
        panic!("{ON_PURPOSE}");
    }
    fn on_reconnected(&mut self, _: &Value) {
        panic!("{ON_PURPOSE}");
    }
    fn on_decision_latency(&mut self, _: f64) {
        panic!("{ON_PURPOSE}");
    }
    fn on_match_end(&mut self, _: &Value) {
        panic!("{ON_PURPOSE}");
    }
    fn answers_challenges() -> bool {
        true
    }
    fn on_challenge(&mut self, challenge: &InboundChallenge) -> Option<bool> {
        match challenge.challenge_id.as_str() {
            "ignored" => None,
            "crash" => panic!("{ON_PURPOSE}"),
            "slow" => {
                std::thread::sleep(Duration::from_millis(600));
                None
            }
            _ => Some(true),
        }
    }
    fn on_challenge_update(&mut self, _: &Value) {
        panic!("{ON_PURPOSE}");
    }
}

/// The same for Big Bad Bots, by the id of the request.
struct Fighter;

impl BigBadBotsBot for Fighter {
    fn act(&mut self, state: &FightState) -> Action {
        match state.request_id.as_str() {
            "slow" => std::thread::sleep(Duration::from_millis(600)),
            "crash" => panic!("{ON_PURPOSE}"),
            "malformed" => return Action::bid(3),
            _ => {}
        }
        Action::act(FightAction::PunchHigh)
    }
    fn on_match_start(&mut self, _: &Value) {
        panic!("{ON_PURPOSE}");
    }
    fn on_decision_latency(&mut self, _: f64) {
        panic!("{ON_PURPOSE}");
    }
    fn on_match_end(&mut self, _: &Value) {
        panic!("{ON_PURPOSE}");
    }
}

// ---------------------------------------------------------------------------
// The messages
// ---------------------------------------------------------------------------

#[derive(Clone)]
enum Step {
    Send(Value),
    /// Wait until the bot has answered once more on this connection.
    Answer,
    Sleep(u64),
    /// Send a ping every 20 ms, for this long.
    Pings(u64),
    /// Wait until this many connections to the lobby have been made.
    Lobbies(usize),
    Close(u16),
    /// The connection breaks.
    Break,
}
use Step::{Answer, Break, Close, Lobbies, Pings, Send as Say, Sleep};

fn hello() -> Step {
    Say(json!({ "type": "hello", "match_id": "m1", "selected_version": "1.0" }))
}

/// The hello of a table with this game descriptor.
fn hello_for(game: Value) -> Step {
    Say(json!({ "type": "hello", "match_id": "m1", "selected_version": "1.0", "game": game }))
}

fn fight_hello() -> Step {
    hello_for(json!({
        "game_type": "bigbadbots", "variant": "bigbadbots", "state_shape": "bigbadbots",
    }))
}

fn message(kind: &str) -> Step {
    Say(json!({ "type": kind, "match_id": "m1", "state": {}, "seats": [] }))
}

fn turn(id: &str, valid_actions: &[&str]) -> Value {
    json!({
        "type": "turn_request",
        "match_id": "m1",
        "request_id": id,
        "valid_actions": valid_actions,
        "state": {
            "hand_number": 1, "phase": "preflop", "your_hole_cards": ["Ah", "Kd"],
            "to_call": 5, "min_raise": 20, "max_raise": 995,
        },
    })
}

fn tick(id: &str, timeout_ms: u64) -> Step {
    let fights = |request: &Value| request["state"]["phase"] == "fight";
    let mut requests = load_fixtures().into_iter().map(|fixture| fixture.request);
    let mut request = requests.find(fights).unwrap();
    request.as_object_mut().unwrap().remove("seq");
    request["match_id"] = json!("m1");
    request["request_id"] = json!(id);
    request["timeout_ms"] = json!(timeout_ms);
    Say(request)
}

fn rejected(id: &str) -> Step {
    Say(json!({
        "type": "action_rejected", "match_id": "m1", "request_id": id, "reason": "odd",
        "remaining_ms": 1000, "valid_actions": ["fold", "call", "raise"],
    }))
}

const OFFER: &[&str] = &["fold", "call", "raise"];

/// The two connections of a poker match, and the answers on each.
fn poker_match() -> (Vec<Vec<Step>>, [Vec<&'static str>; 2]) {
    let pending = json!({
        "type": "reconnected", "match_id": "m1", "seats": [],
        "pending_request": turn("e", OFFER),
    });
    let first = vec![
        hello(),
        message("match_start"),
        message("round_start"),
        Say(turn("slow", OFFER)),
        Answer,
        Say(turn("crash", OFFER)),
        Answer,
        Say(turn("not offered", OFFER)),
        Answer,
        rejected("not offered"),
        Answer,
        // Neither check nor fold.
        Say(turn("odd", &["bet"])),
        Answer,
        Break,
    ];
    let second = vec![hello(), Say(pending), Answer, message("match_end")];
    let answers = [vec!["call", "fold", "fold", "fold", "bet"], vec!["call"]];
    (vec![first, second], answers)
}

fn fight_match() -> (Vec<Vec<Step>>, [Vec<&'static str>; 2]) {
    let first = vec![
        fight_hello(),
        message("match_start"),
        message("round_start"),
        tick("slow", 200),
        Answer,
        Sleep(800),
        tick("crash", 5000),
        Answer,
        tick("malformed", 5000),
        Answer,
        rejected("malformed"),
        Answer,
        Say(json!({ "type": "error", "code": "odd", "message": "x" })),
        Break,
    ];
    let second = vec![
        fight_hello(),
        tick("last", 5000),
        Answer,
        message("match_end"),
    ];
    let answers = [vec!["idle"; 4], vec!["punch_high"]];
    (vec![first, second], answers)
}

fn actions(frames: &[Value]) -> Vec<&str> {
    let answers = frames.iter().filter(|f| f["type"] == "turn_action");
    answers.map(|f| f["action"].as_str().unwrap()).collect()
}

// ---------------------------------------------------------------------------
// run_bot, over real sockets
// ---------------------------------------------------------------------------

/// Play these connections with `run_bot`: its result, and the frames the bot
/// sent on each.
async fn play(
    bot: impl AnyBot,
    connections: Vec<Vec<Step>>,
) -> (Result<Option<Value>, Error>, Vec<Vec<Value>>) {
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let url = format!("ws://{}/ws/match/m1/bot", listener.local_addr().unwrap());
    let server = tokio::spawn(async move {
        let mut all = Vec::new();
        for steps in connections {
            let (stream, _) = listener.accept().await.unwrap();
            let mut socket = tokio_tungstenite::accept_async(stream).await.unwrap();
            let mut sent: Vec<Value> = Vec::new();
            let mut answers = 0;
            let breaks = matches!(steps.last(), Some(Break));
            for step in steps {
                match step {
                    Say(message) => {
                        let text = Message::Text(message.to_string());
                        socket.send(text).await.unwrap();
                    }
                    Answer => {
                        answers += 1;
                        while actions(&sent).len() < answers {
                            if let Message::Text(text) = socket.next().await.unwrap().unwrap() {
                                sent.push(serde_json::from_str(&text).unwrap());
                            }
                        }
                    }
                    Sleep(ms) => tokio::time::sleep(Duration::from_millis(ms)).await,
                    Close(code) => {
                        let frame = CloseFrame {
                            code: code.into(),
                            reason: "".into(),
                        };
                        socket.close(Some(frame)).await.unwrap();
                    }
                    Break => break,
                    Pings(_) | Lobbies(_) => unreachable!("only for the lobby"),
                }
            }
            // Until the bot is gone, so that it can read everything.
            while !breaks && matches!(socket.next().await, Some(Ok(_))) {}
            all.push(sent);
        }
        all
    });
    let options = RunBotOptions {
        retry_policy: RetryPolicy::new(3, 5, 10, 1.0).unwrap(),
        ..RunBotOptions::default()
    };
    let result = run_bot(&url, bot, options).await;
    (result, server.await.unwrap())
}

#[tokio::test]
async fn a_whole_poker_match() {
    with_closed_output("a_whole_poker_match", async {
        let (connections, expected) = poker_match();
        let (result, sent) = play(Poker::default(), connections).await;
        assert_eq!(result.unwrap().unwrap()["type"], "match_end");
        assert_eq!([actions(&sent[0]), actions(&sent[1])], expected);

        // The other ways a match can end, each with its line.
        for unknown in [json!({ "state_shape": "chess" }), json!(7)] {
            let (result, _) = play(Poker::default(), vec![vec![hello_for(unknown)]]).await;
            assert!(matches!(result, Ok(None)), "{result:?}");
        }
        let (result, _) = play(Poker::default(), vec![vec![hello(), Close(4000)]]).await;
        assert!(matches!(result, Ok(None)), "{result:?}");
        let (result, _) = play(Poker::default(), vec![vec![hello(), Close(4013)]]).await;
        assert!(
            matches!(result, Err(Error::ProtocolClose { code: 4013, .. })),
            "{result:?}"
        );
    })
    .await;
}

#[tokio::test]
async fn a_whole_big_bad_bots_match() {
    with_closed_output("a_whole_big_bad_bots_match", async {
        let (connections, expected) = fight_match();
        let (result, sent) = play(BigBadBots(Fighter), connections).await;
        assert_eq!(result.unwrap().unwrap()["type"], "match_end");
        assert_eq!([actions(&sent[0]), actions(&sent[1])], expected);

        let (result, _) = play(BigBadBots(Fighter), vec![vec![hello()]]).await;
        assert!(matches!(result, Ok(None)), "{result:?}");
        let (result, _) = play(
            BigBadBots(Fighter),
            vec![vec![fight_hello(), unsupported()]],
        )
        .await;
        assert!(
            matches!(result, Err(Error::GameUnsupported { .. })),
            "{result:?}"
        );
    })
    .await;
}

fn unsupported() -> Step {
    Say(json!({
        "type": "error", "code": "EXTAPI_CLIENT_GAME_UNSUPPORTED",
        "game_type": "bigbadbots", "message": "not declared",
    }))
}

// ---------------------------------------------------------------------------
// run_external_bot, over a scripted transport
// ---------------------------------------------------------------------------

/// Plays a script to each connection in turn, and keeps what the bot sent.
#[derive(Default)]
struct Platform {
    /// `None`: the connection cannot be opened.
    lobby: Mutex<VecDeque<Option<Vec<Step>>>>,
    lobbies: Arc<Mutex<usize>>,
    /// The connections of each match, by the end of its URL.
    matches: Mutex<HashMap<String, VecDeque<Vec<Step>>>>,
    sent: Mutex<HashMap<String, Vec<Sent>>>,
}

type Sent = Arc<Mutex<Vec<Value>>>;

struct Reader {
    steps: VecDeque<Step>,
    sent: Sent,
    answers: usize,
    lobbies: Arc<Mutex<usize>>,
    code: Option<u16>,
}

#[async_trait]
impl MessageReader for Reader {
    /// Can be cancelled: a step is taken out only when it is over.
    async fn next(&mut self) -> Result<Option<String>, Error> {
        loop {
            let nap = |ms| tokio::time::sleep(Duration::from_millis(ms));
            match self.steps.front().cloned() {
                None => std::future::pending().await,
                Some(Say(message)) => {
                    self.steps.pop_front();
                    return Ok(Some(message.to_string()));
                }
                Some(Pings(ms)) => {
                    nap(20).await;
                    self.steps.pop_front();
                    if ms > 20 {
                        self.steps.push_front(Pings(ms - 20));
                    }
                    return Ok(Some(json!({ "type": "ping" }).to_string()));
                }
                Some(Answer) => {
                    while actions(&self.sent.lock().unwrap()).len() <= self.answers {
                        nap(1).await;
                    }
                    self.answers += 1;
                }
                Some(Lobbies(count)) => {
                    while *self.lobbies.lock().unwrap() < count {
                        nap(1).await;
                    }
                }
                Some(Sleep(ms)) => nap(ms).await,
                Some(Close(code)) => {
                    self.code = Some(code);
                    return Ok(None);
                }
                Some(Break) => return Err(Error::Protocol("reset".into())),
            }
            self.steps.pop_front();
        }
    }

    fn close_code(&self) -> Option<u16> {
        self.code
    }
}

struct Writer(Sent);

#[async_trait]
impl MessageWriter for Writer {
    async fn send(&mut self, payload: String) -> Result<(), Error> {
        let frame: Value = serde_json::from_str(&payload).unwrap();
        if frame["challenge_id"] == "unsent" {
            return Err(Error::Protocol("closed".into()));
        }
        self.0.lock().unwrap().push(frame);
        Ok(())
    }
}

struct Transport(Arc<Platform>);

impl Platform {
    fn open(
        &self,
        steps: Vec<Step>,
        name: &str,
    ) -> (Box<dyn MessageReader>, Box<dyn MessageWriter>) {
        let sent = Sent::default();
        let mut all = self.sent.lock().unwrap();
        all.entry(name.into()).or_default().push(sent.clone());
        let reader = Reader {
            steps: steps.into(),
            sent: sent.clone(),
            answers: 0,
            lobbies: self.lobbies.clone(),
            code: None,
        };
        (Box::new(reader), Box::new(Writer(sent)))
    }

    /// The bot's actions on each connection of a match.
    fn played(&self, id: &str) -> Vec<Vec<String>> {
        let sent = self.sent.lock().unwrap();
        let connections = sent.get(id).into_iter().flatten();
        connections
            .map(|frames| {
                let frames = frames.lock().unwrap();
                actions(&frames).into_iter().map(String::from).collect()
            })
            .collect()
    }
}

#[async_trait]
impl LobbyTransport for Transport {
    async fn connect_lobby(
        &self,
        _: &str,
        _: &str,
    ) -> Result<(Box<dyn MessageReader>, Box<dyn MessageWriter>), Error> {
        *self.0.lobbies.lock().unwrap() += 1;
        let script = self.0.lobby.lock().unwrap().pop_front();
        let steps = script.expect("one lobby connection too many");
        let steps = steps.ok_or_else(|| Error::Protocol("unreachable host".into()))?;
        Ok(self.0.open(steps, "lobby"))
    }

    async fn connect_gateway(
        &self,
        url: &str,
        _: &str,
        _: &str,
    ) -> Result<(Box<dyn MessageReader>, Box<dyn MessageWriter>), Error> {
        let id = url.rsplit('/').next().unwrap();
        let mut matches = self.0.matches.lock().unwrap();
        let script = matches.get_mut(id).and_then(VecDeque::pop_front);
        let steps = script.ok_or_else(|| Error::Protocol("no such match".into()))?;
        Ok(self.0.open(steps, id))
    }
}

fn matched(id: &str) -> Step {
    Say(json!({
        "type": "matched", "match_id": id, "gateway_ws_url": format!("/ws/external/match/{id}"),
    }))
}

fn challenge(id: &str, expires_in_seconds: f64, auto_accepted: bool) -> Step {
    Say(json!({
        "type": "challenge_received", "challenge_id": id, "source": "bot",
        "challenger_bot_id": "b", "challenger_name": "other", "rated": true,
        "decision_timeout_ms": 5000, "expires_in_seconds": expires_in_seconds,
        "auto_accepted": auto_accepted,
    }))
}

/// Play what the platform offers until it evicts the bot. Returns which
/// matches came to a `match_end`.
async fn play_remotely<B: AnyBot>(
    platform: &Arc<Platform>,
    factory: impl Fn() -> B + Send + Sync + 'static,
) -> HashMap<String, bool> {
    chipzen_bot::_set_lobby_recv_timeout_ms(100);
    let options = RunExternalOptions {
        url: Some("wss://staging.chipzen.ai/ws/external/bot/b".into()),
        token: Some("cz_extbot_test".into()),
        config: Some(ChipzenConfig::default()),
        retry_policy: Some(RetryPolicy::new(5, 5, 10, 1.0).unwrap()),
        lobby_silence_timeout: LobbySilenceTimeout::After(Duration::from_millis(400)),
        ..RunExternalOptions::default()
    };
    let transport = Arc::new(Transport(platform.clone()));
    let results = run_external_with_transport(factory, options, transport).await;
    let results = results.unwrap().into_iter();
    results
        .map(|result| (result.match_id.unwrap(), result.end.is_some()))
        .collect()
}

fn platform(lobby: Vec<Option<Vec<Step>>>, matches: Vec<(&str, Vec<Vec<Step>>)>) -> Arc<Platform> {
    let matches = matches.into_iter();
    Arc::new(Platform {
        lobby: Mutex::new(lobby.into()),
        matches: Mutex::new(
            matches
                .map(|(id, connections)| (id.to_string(), connections.into()))
                .collect(),
        ),
        ..Platform::default()
    })
}

#[tokio::test]
async fn a_remote_poker_bot_whose_lobby_reconnects() {
    with_closed_output("a_remote_poker_bot_whose_lobby_reconnects", async {
        let lobby_hello =
            || Say(json!({ "type": "hello", "capabilities": ["inbound_challenges"] }));
        let news = |kind: &str| Say(json!({ "type": kind, "challenge_id": "c", "status": "x" }));
        let evict = Say(json!({ "type": "evict" }));
        let lobby = vec![
            None,
            Some(vec![
                lobby_hello(),
                matched("m1"),
                news("challenge_answer_result"),
                news("challenge_update"),
                Say(json!({ "type": "challenge_received", "challenge_id": "unreadable" })),
                challenge("accepted by the platform", 57.0, true),
                challenge("too late", 1.0, false),
                challenge("ignored", 57.0, false),
                challenge("crash", 57.0, false),
                challenge("unsent", 57.0, false),
                challenge("accept", 57.0, false),
                Pings(200),
                challenge("slow", 2.2, false),
                Pings(500),
                Close(1012),
            ]),
            // Silent until the bot gives up on it.
            Some(vec![lobby_hello()]),
            Some(vec![
                lobby_hello(),
                matched("taken"),
                matched("refused"),
                Pings(300),
                // Not taken back from the connection that holds it now.
                matched("taken"),
                Pings(1000),
                evict,
            ]),
        ];
        // Goes on while the lobby is lost twice, and ends after that.
        let (mut long, expected) = poker_match();
        long[1].insert(1, Lobbies(4));
        let platform = platform(
            lobby,
            vec![
                ("m1", long),
                ("taken", vec![vec![hello(), Close(4000)]; 2]),
                ("refused", vec![vec![hello(), Close(4013)]]),
            ],
        );
        let results = play_remotely(&platform, Poker::default).await;
        let expected_results = [("m1", true), ("refused", false)];
        assert_eq!(
            results,
            expected_results.map(|(id, end)| (id.into(), end)).into()
        );
        assert_eq!(platform.played("m1"), expected);
        assert_eq!(platform.played("taken").len(), 1);
        let answers = platform.sent.lock().unwrap()["lobby"][0].clone();
        let answers = answers.lock().unwrap();
        let accepted = answers.iter().find(|f| f["type"] == "challenge_accept");
        assert_eq!(accepted.unwrap()["challenge_id"], "accept");
    })
    .await;
}

#[tokio::test]
async fn a_remote_big_bad_bots_bot_whose_lobby_reconnects() {
    with_closed_output("a_remote_big_bad_bots_bot_whose_lobby_reconnects", async {
        let lobby_hello = || Say(json!({ "type": "hello" }));
        let lobby = vec![
            Some(vec![lobby_hello(), matched("m1"), Pings(100), Break]),
            Some(vec![
                lobby_hello(),
                matched("unsupported"),
                Pings(1500),
                Say(json!({ "type": "evict" })),
            ]),
        ];
        let (mut long, expected) = fight_match();
        long[1].insert(1, Lobbies(2));
        let refused = vec![fight_hello(), unsupported()];
        let platform = platform(lobby, vec![("m1", long), ("unsupported", vec![refused])]);
        let results = play_remotely(&platform, || BigBadBots(Fighter)).await;
        let expected_results = [("m1", true), ("unsupported", false)];
        assert_eq!(
            results,
            expected_results.map(|(id, end)| (id.into(), end)).into()
        );
        assert_eq!(platform.played("m1"), expected);
    })
    .await;
}
