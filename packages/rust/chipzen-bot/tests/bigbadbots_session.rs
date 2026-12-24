//! A Big Bad Bots match through the real session loop: the clock and its
//! defaults, rejections, reconnects and refusals.
//!
//! Most tests use a scripted [`LobbyTransport`], as `tests/external.rs` does,
//! but one that waits for the bot like a server would ([`Step::Answer`]). The
//! last ones play over real sockets through [`run_bot`].

use async_trait::async_trait;
use chipzen_bot::bigbadbots::{
    published_rule_set, AuctionState, BodyShopState, FightAction, FightState,
};
use chipzen_bot::{
    run_bot, run_external_bot, run_external_with_transport, Action, BigBadBotsBot, Bot,
    ChipzenConfig, Error, GameState, LobbyTransport, MatchResult, MessageReader, MessageWriter,
    RetryPolicy, RunBotOptions, RunExternalOptions,
};
use futures_util::{SinkExt, StreamExt};
use serde_json::{json, Value};
use std::collections::VecDeque;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use tokio::io::AsyncReadExt;
use tokio::sync::Semaphore;
use tokio_tungstenite::accept_hdr_async;
use tokio_tungstenite::tungstenite::handshake::server::{Request, Response};
use tokio_tungstenite::tungstenite::Message;

// ---------------------------------------------------------------------------
// The bot
// ---------------------------------------------------------------------------

type Plan = dyn FnMut(&FightState) -> Action + Send;

/// Fights by `plan`, and writes down what it was asked and told.
struct Planned {
    log: Arc<Mutex<Vec<String>>>,
    plan: Box<Plan>,
}

impl Planned {
    fn new(plan: impl FnMut(&FightState) -> Action + Send + 'static) -> Self {
        Self {
            log: Arc::default(),
            plan: Box::new(plan),
        }
    }

    fn note(&self, line: impl Into<String>) {
        self.log.lock().unwrap().push(line.into());
    }
}

impl BigBadBotsBot for Planned {
    fn act(&mut self, state: &FightState) -> Action {
        self.note(format!("act {}", state.request_id));
        (self.plan)(state)
    }
    fn choose_body(&mut self, state: &BodyShopState) -> Action {
        self.note("choose_body");
        Action::choose_body(&state.offer[1].id)
    }
    fn bid(&mut self, _: &AuctionState) -> Action {
        self.note("bid");
        Action::bid(40)
    }
    fn on_match_start(&mut self, _: &Value) {
        self.note("on_match_start");
    }
    fn on_round_start(&mut self, _: &Value) {
        self.note("on_round_start");
    }
    fn on_turn_result(&mut self, _: &Value) {
        self.note("on_turn_result");
    }
    fn on_match_end(&mut self, results: &Value) {
        self.note(format!("on_match_end {results}"));
    }
    fn on_decision_latency(&mut self, latency_ms: f64) {
        assert!(latency_ms >= 0.0);
        self.note("on_decision_latency");
    }
}

// ---------------------------------------------------------------------------
// The server
// ---------------------------------------------------------------------------

#[derive(Clone)]
enum Step {
    Send(Value),
    /// Wait until the bot has answered once more on this connection.
    Answer,
    Sleep(u64),
    /// The socket closes with this code (`None`: no close frame).
    Close(Option<u16>),
    /// The socket breaks.
    Break,
}

#[derive(Default)]
struct Server {
    /// The script of each match connection in turn.
    connections: Mutex<VecDeque<Vec<Step>>>,
    /// The frames the bot sent, per match connection.
    sent: Mutex<Vec<Vec<(Instant, Value)>>>,
    lobby_sent: Arc<Mutex<Vec<Value>>>,
}

struct Reader {
    steps: VecDeque<Step>,
    answers: Arc<Semaphore>,
    /// The end of a [`Step::Sleep`] in progress, because `next` can be
    /// cancelled and called again.
    awake: Option<tokio::time::Instant>,
    close_code: Option<u16>,
}

#[async_trait]
impl MessageReader for Reader {
    async fn next(&mut self) -> Result<Option<String>, Error> {
        loop {
            match self.steps.front().cloned() {
                None => std::future::pending().await,
                Some(Step::Send(message)) => {
                    self.steps.pop_front();
                    return Ok(Some(message.to_string()));
                }
                Some(Step::Answer) => self.answers.acquire().await.unwrap().forget(),
                Some(Step::Sleep(ms)) => {
                    let end = tokio::time::Instant::now() + Duration::from_millis(ms);
                    tokio::time::sleep_until(*self.awake.get_or_insert(end)).await;
                    self.awake = None;
                }
                Some(Step::Close(code)) => {
                    self.close_code = code;
                    return Ok(None);
                }
                Some(Step::Break) => return Err(Error::Protocol("reset".into())),
            }
            self.steps.pop_front();
        }
    }

    fn close_code(&self) -> Option<u16> {
        self.close_code
    }
}

struct Writer {
    server: Arc<Server>,
    connection: usize,
    answers: Arc<Semaphore>,
}

#[async_trait]
impl MessageWriter for Writer {
    async fn send(&mut self, payload: String) -> Result<(), Error> {
        let frame: Value = serde_json::from_str(&payload).unwrap();
        if frame["type"] == "turn_action" {
            self.answers.add_permits(1);
        }
        self.server.sent.lock().unwrap()[self.connection].push((Instant::now(), frame));
        Ok(())
    }
}

struct LobbyWriter(Arc<Mutex<Vec<Value>>>);

#[async_trait]
impl MessageWriter for LobbyWriter {
    async fn send(&mut self, payload: String) -> Result<(), Error> {
        let frame = serde_json::from_str(&payload).unwrap();
        self.0.lock().unwrap().push(frame);
        Ok(())
    }
}

struct Transport(Arc<Server>);

fn reader(steps: Vec<Step>, answers: &Arc<Semaphore>) -> Box<dyn MessageReader> {
    Box::new(Reader {
        steps: steps.into(),
        answers: answers.clone(),
        awake: None,
        close_code: None,
    })
}

#[async_trait]
impl LobbyTransport for Transport {
    async fn connect_lobby(
        &self,
        _: &str,
        _: &str,
    ) -> Result<(Box<dyn MessageReader>, Box<dyn MessageWriter>), Error> {
        let steps = vec![
            Step::Send(json!({ "type": "hello", "endpoint": "lobby" })),
            Step::Send(json!({
                "type": "matched",
                "match_id": "m1",
                "game_type": "bigbadbots",
                "gateway_ws_url": "/ws/external/match/m1/p1",
            })),
        ];
        let writer = LobbyWriter(self.0.lobby_sent.clone());
        Ok((
            reader(steps, &Arc::new(Semaphore::new(0))),
            Box::new(writer),
        ))
    }

    async fn connect_gateway(
        &self,
        _: &str,
        _: &str,
        _: &str,
    ) -> Result<(Box<dyn MessageReader>, Box<dyn MessageWriter>), Error> {
        let steps = self.0.connections.lock().unwrap().pop_front();
        let steps = steps.expect("one connection too many");
        let mut sent = self.0.sent.lock().unwrap();
        sent.push(Vec::new());
        let answers = Arc::new(Semaphore::new(0));
        let writer = Writer {
            server: self.0.clone(),
            connection: sent.len() - 1,
            answers: answers.clone(),
        };
        Ok((reader(steps, &answers), Box::new(writer)))
    }
}

/// What came out of a match.
struct Played {
    result: Result<Vec<MatchResult>, Error>,
    server: Arc<Server>,
    log: Vec<String>,
}

impl Played {
    /// The answers on one connection, as (request_id, action).
    fn answers(&self, connection: usize) -> Vec<(String, String)> {
        let text = |value: &Value| value.as_str().unwrap().to_string();
        self.frames(connection)
            .iter()
            .filter(|(_, frame)| frame["type"] == "turn_action")
            .map(|(_, frame)| (text(&frame["request_id"]), text(&frame["action"])))
            .collect()
    }

    fn frames(&self, connection: usize) -> Vec<(Instant, Value)> {
        self.server.sent.lock().unwrap()[connection].clone()
    }

    fn connections(&self) -> usize {
        self.server.sent.lock().unwrap().len()
    }

    /// The match ended with a `match_end`.
    fn finished(&self) -> bool {
        matches!(&self.result, Ok(results) if results.len() == 1 && results[0].end.is_some())
    }

    /// The requests the bot's own `act` was called for.
    fn acted(&self) -> Vec<&str> {
        let acts = self.log.iter().filter_map(|line| line.strip_prefix("act "));
        acts.collect()
    }
}

fn is(answers: Vec<(String, String)>, expected: &[(&str, &str)]) {
    let answers: Vec<_> = answers
        .iter()
        .map(|(a, b)| (a.as_str(), b.as_str()))
        .collect();
    assert_eq!(answers, expected);
}

async fn play_with(bot: Planned, connections: Vec<Vec<Step>>, more: RunExternalOptions) -> Played {
    let server = Arc::new(Server {
        connections: Mutex::new(connections.into()),
        ..Server::default()
    });
    let log = bot.log.clone();
    let bot = Mutex::new(Some(bot));
    let options = RunExternalOptions {
        url: Some("wss://staging.chipzen.ai/ws/external/bot/b".into()),
        token: Some("cz_extbot_test".into()),
        config: Some(ChipzenConfig::default()),
        retry_policy: Some(RetryPolicy::new(3, 5, 10, 1.0).unwrap()),
        max_matches: Some(1),
        ..more
    };
    chipzen_bot::_set_lobby_recv_timeout_ms(50);
    let factory = move || bot.lock().unwrap().take().expect("one match");
    let run = run_external_with_transport(factory, options, Arc::new(Transport(server.clone())));
    let result = tokio::time::timeout(Duration::from_secs(20), run)
        .await
        .expect("the match should be over");
    let log = log.lock().unwrap().clone();
    Played {
        result,
        server,
        log,
    }
}

async fn play(bot: Planned, connections: Vec<Vec<Step>>) -> Played {
    play_with(bot, connections, RunExternalOptions::default()).await
}

// ---------------------------------------------------------------------------
// Messages: the protocol doc's published ones
// ---------------------------------------------------------------------------

fn published(phase: &str) -> Value {
    let path = concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/../../../docs/protocol/BIGBADBOTS-GAME-STATE-PROTOCOL.md"
    );
    let text = std::fs::read_to_string(path).unwrap().replace("\r\n", "\n");
    text.split("```json\n")
        .skip(1)
        .map(|rest| serde_json::from_str(rest.split("\n```").next().unwrap()).unwrap())
        .find(|m: &Value| m["type"] == "turn_request" && m["state"]["phase"] == phase)
        .unwrap()
}

/// A request without a `seq`, so that a script can use it anywhere.
fn request(phase: &str, id: &str, timeout_ms: u64) -> Value {
    let mut message = published(phase);
    message.as_object_mut().unwrap().remove("seq");
    message["match_id"] = json!("m1");
    message["request_id"] = json!(id);
    message["timeout_ms"] = json!(timeout_ms);
    message
}

/// Fight tick `id` of round 1, with plenty of time.
fn tick(id: &str) -> Step {
    Step::Send(request("fight", id, 5000))
}

fn tick_of(id: &str, round: i64, timeout_ms: u64) -> Step {
    let mut message = request("fight", id, timeout_ms);
    message["state"]["round"] = json!(round);
    Step::Send(message)
}

fn hello() -> Step {
    Step::Send(json!({
        "type": "hello",
        "match_id": "m1",
        "supported_versions": ["1.0"],
        "selected_version": "1.0",
        "game_type": "bigbadbots",
        "game": {"game_type": "bigbadbots", "variant": "bigbadbots", "state_shape": "bigbadbots"},
    }))
}

fn match_start_with(rule_set_id: &str, change: impl FnOnce(&mut Value)) -> Step {
    let mut config = json!({
        "variant": "bigbadbots",
        "rule_set_id": rule_set_id,
        "num_players": 2,
        "rule_set": published_rule_set("bigbadbots-1.0").unwrap().sections,
        "response_clock": {"deadline_ms": 250, "time_bank_ms": 3000, "bank_scope": "match"},
    });
    change(&mut config);
    Step::Send(json!({
        "type": "match_start",
        "match_id": "m1",
        "seats": [{"seat": 0, "is_self": true}, {"seat": 1, "is_self": false}],
        "turn_timeout_ms": 1000,
        "game_config": config,
    }))
}

fn match_start() -> Step {
    match_start_with("bigbadbots-1.0", |_| {})
}

fn match_end() -> Step {
    let results = json!([{"seat": 0, "rank": 1}]);
    Step::Send(json!({ "type": "match_end", "match_id": "m1", "results": results }))
}

fn rejected(id: &str) -> Step {
    Step::Send(json!({
        "type": "action_rejected",
        "match_id": "m1",
        "request_id": id,
        "reason": "invalid_params",
        "remaining_ms": 100,
    }))
}

use Step::{Answer, Break, Close, Send as Message_, Sleep};

fn punch(_: &FightState) -> Action {
    Action::act(FightAction::PunchHigh)
}

// ---------------------------------------------------------------------------
// The clock and the defaults
// ---------------------------------------------------------------------------

#[tokio::test]
async fn a_late_answer_is_the_default_and_the_bot_is_not_asked_while_it_thinks() {
    let bot = Planned::new(|state| {
        if state.request_id == "slow" {
            std::thread::sleep(Duration::from_millis(900));
        }
        Action::act(FightAction::KickLow)
    });
    let played = play(
        bot,
        vec![vec![
            hello(),
            match_start(),
            tick_of("slow", 1, 400),
            Answer,
            tick("busy"),
            Answer,
            Sleep(1000),
            tick("free"),
            Answer,
            match_end(),
        ]],
    )
    .await;
    assert!(played.finished());
    // The late answer is never sent, not even to a later request.
    let expected = [("slow", "idle"), ("busy", "idle"), ("free", "kick_low")];
    is(played.answers(0), &expected);
    assert_eq!(played.acted(), ["slow", "free"]);

    // In time: 20 ms before the 400 ms are up. And at once while it thinks.
    let frames = played.frames(0);
    let at = |id: &str| {
        frames
            .iter()
            .find(|(_, f)| f["request_id"] == id)
            .unwrap()
            .0
    };
    let hello = frames.iter().find(|(_, f)| f["type"] == "hello").unwrap().0;
    let waited = at("slow") - hello;
    assert!((380..600).contains(&waited.as_millis()), "{waited:?}");
    assert!(at("busy") - at("slow") < Duration::from_millis(150));
}

#[tokio::test]
async fn the_time_bank_is_time_to_think() {
    // Three times the 250 ms window, inside timeout_ms: the bot's own answer.
    let bot = Planned::new(|state| {
        let clock = state.clock.unwrap();
        assert_eq!((clock.window_ms, clock.my_bank_ms), (250, 1750));
        std::thread::sleep(Duration::from_millis(750));
        assert!((800..=1250).contains(&state.time_left_ms()));
        Action::act(FightAction::Uppercut)
    });
    let script = vec![
        hello(),
        match_start(),
        tick_of("a", 1, 2000),
        Answer,
        match_end(),
    ];
    let played = play(bot, vec![script]).await;
    is(played.answers(0), &[("a", "uppercut")]);
}

#[tokio::test]
async fn a_missed_tick_repeats_the_rounds_last_block_or_step() {
    let bot = Planned::new(|state| match state.request_id.as_str() {
        "block" => Action::act(FightAction::Block),
        "kick" => Action::act(FightAction::KickHigh),
        _ => panic!("no answer"),
    });
    let applied = |action: &str| {
        Message_(json!({
            "type": "turn_result",
            "details": {"phase": "fight", "round": 2, "tick": 9, "action": action},
        }))
    };
    let mut script = vec![hello(), match_start()];
    for step in [
        tick_of("block", 1, 5000),
        tick_of("a", 1, 5000), // still blocking
        tick_of("b", 2, 5000), // a new round forgets it
        tick_of("kick", 2, 5000),
        tick_of("c", 2, 5000), // a kick is not repeated
    ] {
        script.extend([step, Answer]);
    }
    // What the server applied counts, not what was sent.
    script.extend([
        applied("move_out"),
        tick_of("d", 2, 5000),
        Answer,
        match_end(),
    ]);
    let played = play(bot, vec![script]).await;
    is(
        played.answers(0),
        &[
            ("block", "block"),
            ("a", "block"),
            ("b", "idle"),
            ("kick", "kick_high"),
            ("c", "idle"),
            ("d", "move_out"),
        ],
    );
}

#[tokio::test]
async fn another_calls_answer_and_an_unreadable_request_get_the_default() {
    let bot = Planned::new(|_| Action::bid(3));
    let mut unreadable = request("auction", "auction", 5000);
    unreadable["state"].as_object_mut().unwrap().remove("lot");
    let mut shop = request("body_shop", "shop", 5000);
    let first = shop["state"]["offer"][0]["id"].clone();
    shop["state"]["lots_total"] = json!("six");
    let played = play(
        bot,
        vec![vec![
            hello(),
            match_start(),
            Message_(shop),
            Answer,
            Message_(unreadable),
            Answer,
            tick("fight"),
            Answer,
            match_end(),
        ]],
    )
    .await;
    let expected = [
        ("shop", "choose_body"),
        ("auction", "bid"),
        ("fight", "idle"),
    ];
    is(played.answers(0), &expected);
    let frames = played.frames(0);
    let params = |id: &str| {
        let found = frames.iter().find(|(_, f)| f["request_id"] == id);
        found.unwrap().1["params"].clone()
    };
    assert_eq!(params("shop"), json!({ "body": first }));
    assert_eq!(params("auction"), json!({ "amount": 0 }));
    assert!(!played.log.contains(&"choose_body".to_string()));
    assert!(!played.log.contains(&"bid".to_string()));
}

#[tokio::test]
async fn without_safe_mode_a_fault_ends_the_session() {
    let strict = || RunExternalOptions {
        safe_mode: Some(false),
        ..RunExternalOptions::default()
    };
    let script = || vec![vec![hello(), match_start(), tick("a"), Answer, match_end()]];
    let plans: [fn(&FightState) -> Action; 2] = [|_| panic!("boom"), |_| Action::bid(1)];
    for (plan, why) in plans
        .into_iter()
        .zip(["boom", "the bot returned bid, not one of idle"])
    {
        let played = play_with(Planned::new(plan), script(), strict()).await;
        assert!(
            matches!(&played.result, Err(Error::BotDecision(text)) if text.contains(why)),
            "{:?}",
            played.result
        );
        is(played.answers(0), &[]);
    }
    // A slow answer is no fault.
    let bot = Planned::new(|_| {
        std::thread::sleep(Duration::from_millis(300));
        Action::act(FightAction::Block)
    });
    let script = vec![
        hello(),
        match_start(),
        tick_of("a", 1, 100),
        Answer,
        match_end(),
    ];
    let played = play_with(bot, vec![script], strict()).await;
    assert!(played.finished());
    is(played.answers(0), &[("a", "idle")]);
}

#[tokio::test]
async fn a_ping_is_answered_while_the_bot_thinks() {
    let bot = Planned::new(|state| {
        std::thread::sleep(Duration::from_millis(400));
        punch(state)
    });
    let ping = Message_(json!({ "type": "ping" }));
    let script = vec![hello(), match_start(), tick("a"), ping, Answer, match_end()];
    let played = play(bot, vec![script]).await;
    let kinds: Vec<Value> = played
        .frames(0)
        .iter()
        .map(|(_, f)| f["type"].clone())
        .collect();
    assert_eq!(kinds, ["authenticate", "hello", "pong", "turn_action"]);
}

// ---------------------------------------------------------------------------
// Rejections
// ---------------------------------------------------------------------------

#[tokio::test]
async fn a_rejected_answer_is_retried_once_with_the_default() {
    let bot = Planned::new(|state| match state.request_id.as_str() {
        "a" => Action::act(FightAction::MoveIn),
        _ => punch(state),
    });
    let played = play(
        bot,
        vec![vec![
            hello(),
            match_start(),
            tick("a"),
            Answer,
            rejected("other"), // not a request of ours
            tick("b"),
            Answer,
            rejected("b"),
            Answer,
            rejected("b"), // no second retry
            tick("c"),
            Answer,
            match_end(),
        ]],
    )
    .await;
    // The default of "b" repeats the step of "a", not the rejected punch.
    let expected = [
        ("a", "move_in"),
        ("b", "punch_high"),
        ("b", "move_in"),
        ("c", "punch_high"),
    ];
    is(played.answers(0), &expected);
}

// ---------------------------------------------------------------------------
// Reconnects
// ---------------------------------------------------------------------------

#[tokio::test]
async fn an_answered_request_asked_again_gets_the_same_answer() {
    let mut calls = 0;
    let bot = Planned::new(move |_| {
        calls += 1;
        Action::act(match calls {
            1 => FightAction::Throw,
            _ => FightAction::Block,
        })
    });
    let played = play(
        bot,
        vec![
            vec![hello(), match_start(), tick("a"), Answer, Break],
            vec![
                hello(),
                tick_of("a", 1, 3000),
                Answer,
                tick("b"),
                Answer,
                match_end(),
            ],
        ],
    )
    .await;
    assert!(played.finished());
    is(played.answers(0), &[("a", "throw")]);
    is(played.answers(1), &[("a", "throw"), ("b", "block")]);
    assert_eq!(played.acted(), ["a", "b"]);
}

#[tokio::test]
async fn a_retried_default_is_the_kept_answer() {
    let bot = Planned::new(punch);
    let played = play(
        bot,
        vec![
            vec![
                hello(),
                match_start(),
                tick("a"),
                Answer,
                rejected("a"),
                Answer,
                Break,
            ],
            vec![hello(), tick("a"), Answer, match_end()],
        ],
    )
    .await;
    is(played.answers(1), &[("a", "idle")]);
}

#[tokio::test]
async fn a_decision_outlives_its_connection_and_is_asked_for_once() {
    let left = Arc::new(Mutex::new(Vec::new()));
    let seen = left.clone();
    let bot = Planned::new(move |state| {
        std::thread::sleep(Duration::from_millis(700));
        seen.lock().unwrap().push(state.time_left_ms());
        Action::act(FightAction::Special)
    });
    let played = play(
        bot,
        vec![
            vec![
                hello(),
                match_start(),
                tick_of("a", 1, 20_000),
                Sleep(100),
                Break,
            ],
            vec![hello(), tick_of("a", 1, 4_000), Answer, match_end()],
        ],
    )
    .await;
    assert!(played.finished());
    is(played.answers(0), &[]);
    is(played.answers(1), &[("a", "special")]);
    assert_eq!(played.acted(), ["a"]);
    // The time left counts from the new arrival.
    let left = left.lock().unwrap()[0];
    assert!((3000..4000).contains(&left), "{left}");
}

#[tokio::test]
async fn the_rules_and_the_last_action_outlive_a_connection() {
    let knew = Arc::new(Mutex::new(Vec::new()));
    let seen = knew.clone();
    let bot = Planned::new(move |state| {
        // Kept outside the bot: a failed assertion in here is only a default.
        let budget = state.rules.as_ref().map(|rules| rules.gearup.budget);
        let window = state.clock.map(|clock| clock.window_ms);
        seen.lock().unwrap().push((budget, window));
        match state.request_id.as_str() {
            "a" => Action::act(FightAction::MoveOut),
            _ => panic!("no answer"),
        }
    });
    let played = play(
        bot,
        vec![
            vec![hello(), match_start(), tick("a"), Answer, Break],
            vec![hello(), tick("b"), Answer, match_end()],
        ],
    )
    .await;
    is(played.answers(1), &[("b", "move_out")]);
    assert_eq!(played.acted(), ["a", "b"]);
    assert_eq!(*knew.lock().unwrap(), [(Some(1000), Some(250)); 2]);
}

#[tokio::test]
async fn attempts_start_again_with_each_new_request_and_stop_without_one() {
    // More breaks than the policy's 3 attempts, each after a new request.
    let mut connections: Vec<Vec<Step>> = (0..6)
        .map(|i| vec![hello(), tick(&format!("r{i}")), Answer, Break])
        .collect();
    connections.push(vec![hello(), match_end()]);
    let played = play(Planned::new(punch), connections).await;
    assert!(played.finished());

    // The same request again and again is no progress.
    let connections = vec![vec![hello(), tick("a"), Answer, Break]; 9];
    let played = play(Planned::new(punch), connections).await;
    assert!(!played.finished());
    assert_eq!(played.connections(), 4); // the first, then 3 attempts
    assert_eq!(played.acted(), ["a"]);
}

// ---------------------------------------------------------------------------
// Rule sets
// ---------------------------------------------------------------------------

#[tokio::test]
async fn an_unknown_rule_set_is_played_on_the_servers_numbers() {
    let bot = Planned::new(|state| {
        let rules = state.rules.as_ref().unwrap();
        assert_eq!(rules.id, "bigbadbots-9.0");
        assert_eq!((rules.gearup.budget, rules.published()), (77, None));
        Action::act(FightAction::Block)
    });
    let start = match_start_with("bigbadbots-9.0", |config| {
        config["rule_set"]["gearup"]["budget"] = json!(77);
    });
    let played = play(
        bot,
        vec![vec![hello(), start, tick("a"), Answer, match_end()]],
    )
    .await;
    is(played.answers(0), &[("a", "block")]);
}

#[tokio::test]
async fn an_unreadable_rule_set_leaves_rules_empty_and_the_bot_plays_on() {
    let bot = Planned::new(|state| {
        assert!(state.rules.is_none());
        assert_eq!(state.clock.unwrap().window_ms, 250);
        Action::act(FightAction::Block)
    });
    let start = match_start_with("bigbadbots-1.0", |config| {
        config["rule_set"] = json!({ "moves": {} });
    });
    let played = play(
        bot,
        vec![vec![hello(), start, tick("a"), Answer, match_end()]],
    )
    .await;
    is(played.answers(0), &[("a", "block")]);
}

#[tokio::test]
async fn an_unreadable_response_clock_costs_the_bot_only_that_clock() {
    for clock in [
        json!({ "deadline_ms": "soon" }),
        json!({ "deadline_ms": 0, "time_bank_ms": 2000, "bank_scope": "match" }),
        json!({ "deadline_ms": -250, "time_bank_ms": 2000, "bank_scope": "match" }),
        json!({ "deadline_ms": 250, "time_bank_ms": -1, "bank_scope": "match" }),
    ] {
        let seen = Arc::new(Mutex::new(None));
        let bot = Planned::new({
            let seen = seen.clone();
            move |state| {
                let rules = state.rules.as_ref().unwrap();
                let window = state.clock.unwrap().window_ms;
                *seen.lock().unwrap() = Some((window, rules.deadline.deadline_ms));
                Action::act(FightAction::Special)
            }
        });
        let start = match_start_with("bigbadbots-1.0", |config| {
            config["response_clock"] = clock.clone();
        });
        let played = play(
            bot,
            vec![vec![hello(), start, tick("a"), Answer, match_end()]],
        )
        .await;
        is(played.answers(0), &[("a", "special")]);
        // The rule set's window, 100 ms in 1.0.
        assert_eq!(*seen.lock().unwrap(), Some((100, 100)), "{clock}");
    }
}

// ---------------------------------------------------------------------------
// What the bot declares, and refusals
// ---------------------------------------------------------------------------

#[tokio::test]
async fn the_game_is_declared_in_the_lobby_and_in_the_match() {
    let script = || vec![vec![hello(), match_end()]];
    let played = play(Planned::new(punch), script()).await;
    let declared = |played: &Played| {
        let lobby = played.server.lobby_sent.lock().unwrap();
        let in_lobby =
            lobby.iter().find(|f| f["type"] == "hello").unwrap()["supported_games"].clone();
        (in_lobby, played.frames(0)[1].1["supported_games"].clone())
    };
    let own = json!(["bigbadbots"]);
    assert_eq!(declared(&played), (own.clone(), own));

    let options = RunExternalOptions {
        supported_games: Some(vec!["poker".into(), "bigbadbots".into()]),
        ..RunExternalOptions::default()
    };
    let played = play_with(Planned::new(punch), script(), options).await;
    let given = json!(["poker", "bigbadbots"]);
    assert_eq!(declared(&played), (given.clone(), given));
}

#[tokio::test]
async fn another_games_table_is_left_before_the_client_hello() {
    let poker = Message_(json!({ "type": "hello", "selected_version": "1.0" }));
    let played = play(Planned::new(punch), vec![vec![poker, Close(None)]; 9]).await;
    assert!(!played.finished());
    let kinds: Vec<Value> = played
        .frames(0)
        .iter()
        .map(|(_, f)| f["type"].clone())
        .collect();
    assert_eq!(kinds, ["authenticate"]);
}

#[tokio::test]
async fn a_refusal_is_not_retried_and_is_no_result() {
    let unsupported = Message_(json!({
        "type": "error",
        "code": "EXTAPI_CLIENT_GAME_UNSUPPORTED",
        "game_type": "bigbadbots",
        "message": "not declared",
    }));
    let played = play(Planned::new(punch), vec![vec![hello(), unsupported]]).await;
    assert!(!played.finished());
    assert_eq!(played.connections(), 1);

    // The relay's own match_end: the seat was not given back.
    let relay = Message_(json!({ "type": "match_end", "match_id": "m1", "source": "gateway" }));
    let played = play(Planned::new(punch), vec![vec![hello(), relay]]).await;
    assert!(!played.finished());
    assert_eq!(played.connections(), 1);
    let last = played.log.last().unwrap();
    assert!(last.starts_with("on_match_end") && last.contains("\"connection_lost\":true"));

    let taken = vec![hello(), Close(Some(4000))];
    let options = RunExternalOptions {
        max_matches: None,
        ..RunExternalOptions::default()
    };
    let server = Arc::new(Server::default());
    server.connections.lock().unwrap().push_back(taken);
    let run = run_external_with_transport(
        || Planned::new(punch),
        RunExternalOptions {
            url: Some("wss://staging.chipzen.ai/ws/external/bot/b".into()),
            token: Some("cz_extbot_test".into()),
            config: Some(ChipzenConfig::default()),
            ..options
        },
        Arc::new(Transport(server.clone())),
    );
    // Taken over by another connection: it must not connect again.
    let _ = tokio::time::timeout(Duration::from_secs(1), run).await;
    assert_eq!(server.sent.lock().unwrap().len(), 1);
}

// ---------------------------------------------------------------------------
// Over real sockets, through run_bot
// ---------------------------------------------------------------------------

/// Serve one connection per script on a local port; returns the frames the
/// bot sent on each.
async fn serve(connections: Vec<Vec<Step>>) -> (String, tokio::task::JoinHandle<Vec<Vec<Value>>>) {
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let url = format!("ws://{}/ws/match/m1/bot", listener.local_addr().unwrap());
    let served = tokio::spawn(async move {
        let mut all = Vec::new();
        for steps in connections {
            let (stream, _) = listener.accept().await.unwrap();
            let mut socket = tokio_tungstenite::accept_async(stream).await.unwrap();
            let mut sent = Vec::new();
            let mut answers = 0;
            for step in steps {
                match step {
                    Message_(message) => {
                        let text = Message::Text(message.to_string());
                        socket.send(text).await.unwrap();
                    }
                    Answer => {
                        answers += 1;
                        let count = |sent: &[Value]| {
                            sent.iter().filter(|f| f["type"] == "turn_action").count()
                        };
                        while count(&sent) < answers {
                            if let Message::Text(text) = socket.next().await.unwrap().unwrap() {
                                sent.push(serde_json::from_str(&text).unwrap());
                            }
                        }
                    }
                    Sleep(ms) => tokio::time::sleep(Duration::from_millis(ms)).await,
                    Close(_) => socket.close(None).await.unwrap(),
                    Break => break,
                }
            }
            all.push(sent);
        }
        all
    });
    (url, served)
}

#[tokio::test]
async fn a_whole_match_over_a_real_socket() {
    let bot = Planned::new(|state| {
        let far = state.distance > state.me.strike_range;
        Action::act(if far {
            FightAction::MoveIn
        } else {
            FightAction::PunchHigh
        })
    });
    let log = bot.log.clone();
    let mut script = vec![hello(), match_start()];
    for phase in ["body_shop", "auction", "fitting"] {
        script.extend([Message_(request(phase, phase, 5000)), Answer]);
    }
    for round in 1..=2 {
        script.push(Message_(
            json!({ "type": "round_start", "state": { "round": round } }),
        ));
        for (n, distance) in [(1, 5.0), (2, 0.5)] {
            let id = format!("r{round}t{n}");
            let mut message = request("fight", &id, 5000);
            message["state"]["round"] = json!(round);
            message["state"]["distance"] = json!(distance);
            script.extend([Message_(message), Answer]);
            script.push(Message_(json!({
                "type": "turn_result",
                "details": {"phase": "fight", "round": round, "tick": n, "action": "move_in"},
            })));
        }
    }
    script.push(match_end());
    let (url, served) = serve(vec![script]).await;
    let end = run_bot(&url, bot, RunBotOptions::default())
        .await
        .unwrap()
        .unwrap();
    assert_eq!(end["type"], "match_end");

    let sent = served.await.unwrap().remove(0);
    assert_eq!(sent[1]["type"], "hello");
    assert_eq!(sent[1]["supported_games"], json!(["bigbadbots"]));
    let offer = &published("body_shop")["state"]["offer"];
    let answers: Vec<(&Value, &Value, &Value)> = sent
        .iter()
        .filter(|f| f["type"] == "turn_action")
        .map(|f| (&f["request_id"], &f["action"], &f["params"]))
        .collect();
    assert_eq!(answers.len(), 7);
    assert_eq!(answers[0].2, &json!({ "body": offer[1]["id"] }));
    assert_eq!(answers[1].2, &json!({ "amount": 40 }));
    assert_eq!(answers[2].1, "fit");
    assert!(!answers[2].2["fit"].as_object().unwrap().is_empty());
    let fight: Vec<_> = answers[3..]
        .iter()
        .map(|(id, action, _)| json!([id, action]))
        .collect();
    assert_eq!(
        json!(fight),
        json!([
            ["r1t1", "move_in"],
            ["r1t2", "punch_high"],
            ["r2t1", "move_in"],
            ["r2t2", "punch_high"]
        ])
    );

    let log = log.lock().unwrap();
    assert_eq!(
        log[..3],
        ["on_match_start", "choose_body", "on_decision_latency"]
    );
    assert_eq!(log[log.len() - 2], "on_turn_result");
    assert_eq!(log[log.len() - 1], "on_match_end [{\"rank\":1,\"seat\":0}]");
    assert_eq!(
        log.iter()
            .filter(|line| *line == "on_decision_latency")
            .count(),
        7
    );
}

#[tokio::test]
async fn run_bot_reconnects_and_sends_the_kept_answer() {
    let (url, served) = serve(vec![
        vec![hello(), match_start(), tick("a"), Answer, Break],
        vec![hello(), tick("a"), Answer, match_end()],
    ])
    .await;
    let bot = Planned::new(punch);
    let log = bot.log.clone();
    let options = RunBotOptions {
        retry_policy: RetryPolicy::new(2, 5, 10, 1.0).unwrap(),
        ..RunBotOptions::default()
    };
    assert!(run_bot(&url, bot, options).await.unwrap().is_some());
    let sent = served.await.unwrap();
    for connection in &sent {
        let answer = connection
            .iter()
            .find(|f| f["type"] == "turn_action")
            .unwrap();
        assert_eq!(
            (&answer["request_id"], &answer["action"]),
            (&json!("a"), &json!("punch_high"))
        );
    }
    let acts = log
        .lock()
        .unwrap()
        .iter()
        .filter(|line| *line == "act a")
        .count();
    assert_eq!(acts, 1);
}

#[tokio::test]
async fn run_bot_gives_up_when_nothing_answers() {
    // A finished connection's progress must not refill the budget for ever.
    let (url, served) = serve(vec![vec![hello(), tick("a"), Answer, Break]]).await;
    let options = RunBotOptions {
        retry_policy: RetryPolicy::new(2, 5, 10, 1.0).unwrap(),
        ..RunBotOptions::default()
    };
    let run = run_bot(&url, Planned::new(punch), options);
    let run = tokio::time::timeout(Duration::from_secs(10), run)
        .await
        .unwrap();
    assert!(
        matches!(run, Err(Error::RetriesExhausted { .. })),
        "{run:?}"
    );
    served.await.unwrap();
}

/// Plays `bot` on a remote-play server that sends `frames` on the match socket
/// and then goes silent: it reads everything and answers nothing. Returns how
/// often the match was connected within `window`, and the WebSocket pings on
/// its first connection.
async fn silent_match<B: Bot>(
    bot: impl Fn() -> B + Send + Sync + 'static,
    frames: Vec<Step>,
    window: Duration,
) -> (usize, usize) {
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let address = listener.local_addr().unwrap();
    let connections = Arc::new(Mutex::new(Vec::<usize>::new()));
    let counted = connections.clone();
    let server = tokio::spawn(async move {
        let mut lobby = None;
        while let Ok((socket, _)) = listener.accept().await {
            let choose = |offer: &Request, mut answer: Response| {
                if offer.headers().contains_key("sec-websocket-protocol") {
                    let chosen = "chipzen-bot-token".parse().unwrap();
                    answer
                        .headers_mut()
                        .insert("sec-websocket-protocol", chosen);
                }
                Ok(answer)
            };
            let mut ws = accept_hdr_async(socket, choose).await.unwrap();
            let matched =
                json!({ "type": "matched", "match_id": "m1", "gateway_ws_url": "/ws/match" });
            let steps = match lobby {
                None => vec![Step::Send(json!({ "type": "hello" })), Step::Send(matched)],
                Some(_) => frames.clone(),
            };
            for step in steps {
                let Step::Send(message) = step else { panic!() };
                ws.send(Message::Text(message.to_string())).await.unwrap();
            }
            if lobby.is_none() {
                lobby = Some(ws);
                continue;
            }
            let at = counted.lock().unwrap().len();
            counted.lock().unwrap().push(0);
            let counted = counted.clone();
            // Below the WebSocket from here, so that no pong is sent. An empty
            // ping from a client is 0x89 0x80 and four bytes of mask.
            tokio::spawn(async move {
                let raw = ws.get_mut();
                let mut read = [0; 4096];
                while let Ok(n @ 1..) = raw.read(&mut read).await {
                    if n == 6 && read[..2] == [0x89, 0x80] {
                        counted.lock().unwrap()[at] += 1;
                    }
                }
            });
        }
    });
    let options = RunExternalOptions {
        url: Some(format!("ws://{address}/ws/external/bot/b1")),
        token: Some("cz_extbot_x".into()),
        retry_policy: Some(RetryPolicy::new(2, 5, 10, 1.0).unwrap()),
        config: Some(ChipzenConfig::default()),
        ..RunExternalOptions::default()
    };
    let _ = tokio::time::timeout(window, run_external_bot(bot, options)).await;
    server.abort();
    let connections = connections.lock().unwrap();
    (connections.len(), connections[0])
}

#[tokio::test]
async fn a_dead_match_connection_is_noticed_while_the_bot_thinks() {
    struct Poker;
    impl Bot for Poker {
        fn decide(&mut self, _: &GameState) -> Action {
            Action::Fold
        }
    }
    let thinker = || {
        Planned::new(|_| {
            std::thread::sleep(Duration::from_secs(15));
            Action::act(FightAction::Block)
        })
    };
    // Pinged after 5 s, lost 5 s later, and connected again.
    let window = Duration::from_millis(10_900);
    let poker_hello = Step::Send(json!({
        "type": "hello",
        "match_id": "m1",
        "supported_versions": ["1.0"],
        "selected_version": "1.0",
        "game_type": "nlhe_6max",
    }));
    let (own_clock, poker) = tokio::join!(
        silent_match(
            thinker,
            vec![hello(), match_start(), tick_of("a", 1, 60_000)],
            window
        ),
        silent_match(|| Poker, vec![poker_hello], window),
    );
    assert_eq!(own_clock, (2, 1));
    // Any other game's connection is left alone.
    assert_eq!(poker, (1, 0));
}
