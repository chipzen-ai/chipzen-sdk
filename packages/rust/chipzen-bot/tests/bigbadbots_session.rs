//! A Big Bad Bots match through the real session loop: the clock and its
//! defaults, rejections, reconnects and refusals.
//!
//! Most tests use a scripted [`LobbyTransport`], as `tests/external.rs` does,
//! but one that waits for the bot like a server would ([`Step::Answer`]). The
//! last ones play over real sockets through [`run_bot`].

use async_trait::async_trait;
use chipzen_bot::bigbadbots::{
    published_rule_set, AuctionState, BodyShopState, FightAction, FightState, FittingState,
};
use chipzen_bot::{
    run_bot, run_external_bot, run_external_with_transport, Action, AnyBot, BigBadBots,
    BigBadBotsBot, Bot, ChipzenConfig, Error, GameState, LobbyTransport, MatchResult,
    MessageReader, MessageWriter, RetryPolicy, RunBotOptions, RunExternalOptions,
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
use tokio_tungstenite::tungstenite::protocol::CloseFrame;
use tokio_tungstenite::tungstenite::Message;

// ---------------------------------------------------------------------------
// The bot
// ---------------------------------------------------------------------------

type Plan = dyn FnMut(&FightState) -> Action + Send;

/// Lets a bot and its server wait for each other, so that no test depends on
/// how fast the machine is.
#[derive(Clone)]
struct Gate(Arc<Semaphore>);

impl Gate {
    fn new() -> Self {
        Self(Arc::new(Semaphore::new(0)))
    }

    fn open(&self) {
        self.0.add_permits(1);
    }

    /// Wait on the bot's thread; `false` if the gate did not open in time.
    fn pass_within(&self, ms: u64) -> bool {
        let end = Instant::now() + Duration::from_millis(ms);
        loop {
            if let Ok(permit) = self.0.try_acquire() {
                permit.forget();
                return true;
            }
            if Instant::now() >= end {
                return false;
            }
            std::thread::sleep(Duration::from_millis(1));
        }
    }

    fn pass(&self) {
        assert!(self.pass_within(15_000), "the gate stayed shut");
    }
}

/// Fights by `plan`, and writes down what it was asked and told.
struct Planned {
    log: Arc<Mutex<Vec<String>>>,
    plan: Box<Plan>,
    /// Opens when `on_round_start` runs, so when every call before it is over.
    hooked: Gate,
}

impl Planned {
    fn new(plan: impl FnMut(&FightState) -> Action + Send + 'static) -> Self {
        Self {
            log: Arc::default(),
            plan: Box::new(plan),
            hooked: Gate::new(),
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
        self.hooked.open();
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
    Open(Gate),
    Wait(Gate),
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
    sent: Mutex<Vec<Vec<(tokio::time::Instant, Value)>>>,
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
                Some(Step::Open(gate)) => gate.open(),
                Some(Step::Wait(gate)) => gate.0.acquire().await.unwrap().forget(),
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
        self.server.sent.lock().unwrap()[self.connection]
            .push((tokio::time::Instant::now(), frame));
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

    fn frames(&self, connection: usize) -> Vec<(tokio::time::Instant, Value)> {
        self.server.sent.lock().unwrap()[connection].clone()
    }

    /// When the first answer to this request left.
    fn answered_at(&self, id: &str) -> tokio::time::Instant {
        let frames = self.frames(0);
        let answer = frames.iter().find(|(_, f)| f["request_id"] == id);
        answer.unwrap().0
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
    let log = bot.log.clone();
    play_bot(bot, log, connections, more).await
}

async fn play_bot(
    bot: impl BigBadBotsBot + 'static,
    log: Arc<Mutex<Vec<String>>>,
    connections: Vec<Vec<Step>>,
    more: RunExternalOptions,
) -> Played {
    let server = Arc::new(Server {
        connections: Mutex::new(connections.into()),
        ..Server::default()
    });
    let bot = Mutex::new(Some(bot));
    let retry_policy = more
        .retry_policy
        .unwrap_or(RetryPolicy::new(3, 5, 10, 1.0).unwrap());
    let options = RunExternalOptions {
        url: Some("wss://staging.chipzen.ai/ws/external/bot/b".into()),
        token: Some("cz_extbot_test".into()),
        config: Some(ChipzenConfig::default()),
        retry_policy: Some(retry_policy),
        max_matches: Some(1),
        ..more
    };
    chipzen_bot::_set_lobby_recv_timeout_ms(50);
    let factory = move || BigBadBots(bot.lock().unwrap().take().expect("one match"));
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

fn round_start() -> Step {
    Step::Send(json!({ "type": "round_start", "state": { "round": 1 } }))
}

/// A `reconnected` frame with these extra fields.
fn reconnected(fields: Value) -> Step {
    let mut message = json!({ "type": "reconnected", "match_id": "m1", "round_number": 1 });
    let extra = fields.as_object().unwrap().clone();
    message.as_object_mut().unwrap().extend(extra);
    Step::Send(message)
}

use Step::{Answer, Break, Close, Open, Send as Message_, Sleep, Wait};

fn punch(_: &FightState) -> Action {
    Action::act(FightAction::PunchHigh)
}

// ---------------------------------------------------------------------------
// The clock and the defaults
// ---------------------------------------------------------------------------

#[tokio::test]
async fn a_late_answer_is_the_default_and_the_bot_is_not_asked_while_it_thinks() {
    let release = Gate::new();
    let held = release.clone();
    let bot = Planned::new(move |state| {
        if state.request_id == "slow" {
            held.pass();
        }
        Action::act(FightAction::KickLow)
    });
    let thought = bot.hooked.clone();
    let script = vec![
        hello(),
        match_start(),
        tick_of("slow", 1, 400),
        Answer,
        tick_of("busy", 1, 10_000),
        Answer,
        Open(release),
        round_start(),
        Wait(thought),
        tick("free"),
        Answer,
        match_end(),
    ];
    let played = play(bot, vec![script]).await;
    assert!(played.finished());
    // The late answer is never sent, not even to a later request.
    let expected = [("slow", "idle"), ("busy", "idle"), ("free", "kick_low")];
    is(played.answers(0), &expected);
    assert_eq!(played.acted(), ["slow", "free"]);
    // While the bot thinks the default goes out at once, not after 10 s.
    let waited = played.answered_at("busy") - played.answered_at("slow");
    assert!(waited < Duration::from_secs(5), "{waited:?}");
}

/// The clock stands still but for the wait itself, which it jumps over.
#[tokio::test(start_paused = true)]
async fn the_default_leaves_20_ms_before_the_time_is_up() {
    let release = Gate::new();
    let held = release.clone();
    let bot = Planned::new(move |state| {
        held.pass();
        punch(state)
    });
    let script = vec![
        hello(),
        match_start(),
        tick_of("a", 1, 400),
        Answer,
        Open(release),
        match_end(),
    ];
    let played = play(bot, vec![script]).await;
    is(played.answers(0), &[("a", "idle")]);
    let hello = played.frames(0)[1].0;
    let waited = (played.answered_at("a") - hello).as_millis();
    assert!((380..390).contains(&waited), "{waited}");
}

#[tokio::test]
async fn the_time_counts_from_the_requests_arrival() {
    // "b" arrives while the bot thinks about "a", and waits its turn.
    let (arrived, answered) = (Gate::new(), Gate::new());
    let (b_is_here, b_is_answered) = (arrived.clone(), answered.clone());
    let left = Arc::new(Mutex::new(None));
    let seen = left.clone();
    let bot = Planned::new(move |state| {
        if state.request_id == "a" {
            b_is_here.pass();
            std::thread::sleep(Duration::from_millis(2500));
            return punch(state);
        }
        *seen.lock().unwrap() = Some(state.time_left_ms());
        // Its 2500 ms are over, so the default must leave before this gives up.
        b_is_answered.pass_within(1800);
        Action::act(FightAction::Block)
    });
    let script = vec![
        hello(),
        match_start(),
        tick_of("a", 1, 60_000),
        tick_of("b", 1, 2500),
        Open(arrived),
        Answer,
        Answer,
        Open(answered),
        match_end(),
    ];
    let played = play(bot, vec![script]).await;
    is(played.answers(0), &[("a", "punch_high"), ("b", "idle")]);
    assert_eq!(*left.lock().unwrap(), Some(0));
}

#[tokio::test]
async fn the_time_bank_is_time_to_think() {
    // Three times the 250 ms window, inside timeout_ms: the bot's own answer.
    let seen = Arc::new(Mutex::new(None));
    let facts = seen.clone();
    let bot = Planned::new(move |state| {
        std::thread::sleep(Duration::from_millis(750));
        // Kept outside the bot: a failed assertion in here is only a default.
        *facts.lock().unwrap() = Some((state.clock.unwrap(), state.time_left_ms()));
        Action::act(FightAction::Uppercut)
    });
    let script = vec![
        hello(),
        match_start(),
        tick_of("a", 1, 10_000),
        Answer,
        match_end(),
    ];
    let played = play(bot, vec![script]).await;
    is(played.answers(0), &[("a", "uppercut")]);
    let (clock, left) = seen.lock().unwrap().unwrap();
    assert_eq!((clock.window_ms, clock.my_bank_ms), (250, 9750));
    assert!((1..=9250).contains(&left), "{left}");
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

/// Gives the same answer to every call.
struct Always(Action);

impl BigBadBotsBot for Always {
    fn choose_body(&mut self, _: &BodyShopState) -> Action {
        self.0.clone()
    }
    fn bid(&mut self, _: &AuctionState) -> Action {
        self.0.clone()
    }
    fn fit(&mut self, _: &FittingState) -> Action {
        self.0.clone()
    }
    fn act(&mut self, _: &FightState) -> Action {
        self.0.clone()
    }
}

/// What is sent when the bot answers `phase` with `action`.
async fn sent_for(phase: &str, action: Action, safe_mode: bool) -> Result<(Value, Value), Error> {
    let ask = Message_(request(phase, "a", 5000));
    let script = vec![hello(), match_start(), ask, Answer, match_end()];
    let options = RunExternalOptions {
        safe_mode: Some(safe_mode),
        ..RunExternalOptions::default()
    };
    let played = play_bot(Always(action), Arc::default(), vec![script], options).await;
    let frames = played.frames(0);
    played.result?;
    let (_, answer) = frames.iter().find(|(_, f)| f["request_id"] == "a").unwrap();
    Ok((answer["action"].clone(), answer["params"].clone()))
}

#[tokio::test]
async fn a_malformed_answer_is_replaced_by_the_default() {
    let first = published("body_shop")["state"]["offer"][0]["id"].clone();
    let long = "g".repeat(65);
    let entries = |count: usize, part: &str| Action::fit((0..count).map(|slot| (slot, part)));
    for (phase, answer, name, params) in [
        (
            "body_shop",
            Action::choose_body(&long),
            "choose_body",
            json!({ "body": first }),
        ),
        ("auction", Action::Check, "bid", json!({ "amount": 0 })),
        (
            "fitting",
            Action::fit([(0, long.as_str())]),
            "fit",
            json!({ "fit": {} }),
        ),
        ("fitting", entries(65, "p"), "fit", json!({ "fit": {} })),
        // Too long to send: the server would close the connection.
        (
            "fitting",
            entries(60, &long[..64]),
            "fit",
            json!({ "fit": {} }),
        ),
        ("fight", Action::bid(3), "idle", json!({})),
        ("fight", Action::Fold, "idle", json!({})),
    ] {
        let sent = sent_for(phase, answer.clone(), true).await.unwrap();
        assert_eq!(sent, (json!(name), params), "{phase}");
        let strict = sent_for(phase, answer, false).await;
        assert!(
            matches!(&strict, Err(Error::BotDecision(why)) if why.contains("the bot returned")),
            "{phase}: {strict:?}"
        );
    }
}

#[tokio::test]
async fn an_answer_the_server_reads_goes_out_as_it_is() {
    // Not legal, but well-shaped: the server corrects it.
    let wide = "\u{e9}".repeat(64);
    let many: Vec<(usize, &str)> = (0..64).map(|slot| (slot, "p")).collect();
    let (_, all) = Action::fit(many.clone()).to_wire();
    for (phase, answer, params) in [
        (
            "body_shop",
            Action::choose_body("nobody"),
            json!({ "body": "nobody" }),
        ),
        (
            "body_shop",
            Action::choose_body(&wide),
            json!({ "body": wide }),
        ),
        (
            "auction",
            Action::bid(i64::MAX),
            json!({ "amount": i64::MAX }),
        ),
        ("auction", Action::bid(-5), json!({ "amount": -5 })),
        (
            "fitting",
            Action::fit([(42, "p")]),
            json!({ "fit": { "42": "p" } }),
        ),
        ("fitting", Action::fit(many), all),
    ] {
        let sent = sent_for(phase, answer, false).await.unwrap();
        assert_eq!(sent.1, params, "{phase}");
    }
}

#[tokio::test]
async fn a_malformed_answer_in_a_fight_keeps_the_guard_up() {
    let bot = Planned::new(|state| match state.request_id.as_str() {
        "a" => Action::act(FightAction::Block),
        _ => Action::bid(3),
    });
    let script = vec![
        hello(),
        match_start(),
        tick("a"),
        Answer,
        tick("b"),
        Answer,
        match_end(),
    ];
    let played = play(bot, vec![script]).await;
    is(played.answers(0), &[("a", "block"), ("b", "block")]);
}

/// One match with every line the session can log, on a stderr that is closed.
/// The test runs itself again as another process for that.
#[tokio::test]
async fn a_closed_stderr_does_not_lose_the_match() {
    const NAME: &str = "a_closed_stderr_does_not_lose_the_match";
    const CHILD: &str = "CHIPZEN_TEST_CLOSED_STDERR";
    if std::env::var_os(CHILD).is_none() {
        let mut child = std::process::Command::new(std::env::current_exe().unwrap())
            .args([NAME, "--exact", "--nocapture"])
            .env(CHILD, "1")
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .unwrap();
        drop(child.stderr.take());
        drop(child.stdin.take()); // now it may start
        let output = child.wait_with_output().unwrap();
        let said = String::from_utf8_lossy(&output.stdout);
        assert!(output.status.success(), "{said}");
        assert!(said.contains("1 passed"), "{said}");
        return;
    }
    std::io::stdin().read_line(&mut String::new()).unwrap();
    use std::io::Write;
    let written = writeln!(std::io::stderr(), "x");
    assert!(written.is_err(), "stderr should be closed");

    let release = Gate::new();
    let held = release.clone();
    let bot = Planned::new(move |state| match state.request_id.as_str() {
        "malformed" => Action::bid(3),
        "gone" | "last" => {
            held.pass();
            punch(state)
        }
        _ => punch(state),
    });
    let odd = match_start_with("bigbadbots-9.0", |config| {
        config["response_clock"] = json!({ "deadline_ms": "soon" });
    });
    let unreadable = match_start_with("bigbadbots-1.0", |config| {
        config["rule_set"] = json!({ "moves": {} });
    });
    let error = Message_(json!({ "type": "error", "code": "odd", "message": "x" }));
    let mut first = vec![hello(), odd, unreadable, error];
    first.extend([tick("malformed"), Answer, rejected("malformed"), Answer]);
    first.extend([rejected("malformed"), tick("gone"), Sleep(100), Break]);
    let second = vec![
        hello(),
        Open(release.clone()),
        tick("gone"),
        Answer,
        tick_of("last", 1, 100),
        Answer,
        match_end(), // while the bot still thinks
    ];
    let played = play(bot, vec![first, second]).await;
    release.open();
    assert!(played.finished(), "{:?}", played.result);
    is(
        played.answers(0),
        &[("malformed", "idle"), ("malformed", "idle")],
    );
    is(
        played.answers(1),
        &[("gone", "punch_high"), ("last", "idle")],
    );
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
    let release = Gate::new();
    let held = release.clone();
    let bot = Planned::new(move |_| {
        held.pass();
        Action::act(FightAction::Block)
    });
    let script = vec![
        hello(),
        match_start(),
        tick_of("a", 1, 100),
        Answer,
        Open(release),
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
    let (thinking, asked_again) = (Gate::new(), Gate::new());
    let (it_thinks, it_may_answer) = (thinking.clone(), asked_again.clone());
    let bot = Planned::new(move |state| {
        it_thinks.open();
        it_may_answer.pass();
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
                Wait(thinking),
                Break,
            ],
            vec![
                hello(),
                tick_of("a", 1, 4_000),
                Open(asked_again),
                Answer,
                match_end(),
            ],
        ],
    )
    .await;
    assert!(played.finished());
    is(played.answers(0), &[]);
    is(played.answers(1), &[("a", "special")]);
    assert_eq!(played.acted(), ["a"]);
    // The time left counts from the new arrival.
    let left = left.lock().unwrap()[0];
    assert!(left <= 4000, "{left}");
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

#[tokio::test]
async fn five_connections_without_a_new_request_are_enough() {
    let many = || RunExternalOptions {
        retry_policy: Some(RetryPolicy::new(50, 1, 2, 1.0).unwrap()),
        ..RunExternalOptions::default()
    };
    let idle = || vec![hello(), Close(None)];
    let played = play_with(Planned::new(punch), vec![idle(); 9], many()).await;
    assert!(!played.finished());
    assert_eq!(played.connections(), 5);

    // A new request starts the count again.
    let mut connections = vec![idle(); 4];
    connections.push(vec![hello(), tick("a"), Answer, Break]);
    connections.extend(vec![idle(); 9]);
    let played = play_with(Planned::new(punch), connections, many()).await;
    assert!(!played.finished());
    assert_eq!(played.connections(), 10);
}

#[tokio::test]
async fn a_final_close_code_is_not_followed_by_a_reconnect() {
    for code in chipzen_bot::TERMINAL_CLOSE_CODES {
        let close = || vec![hello(), match_start(), Close(Some(*code))];
        let played = play(Planned::new(punch), vec![close(); 9]).await;
        assert!(!played.finished());
        assert_eq!(played.connections(), 1, "{code}");

        let (url, served) = serve(vec![close()]).await;
        let result = run_bot(&url, BigBadBots(Planned::new(punch)), quick()).await;
        assert!(
            matches!(&result, Err(Error::ProtocolClose { code: got, .. }) if got == code),
            "{result:?}"
        );
        served.await.unwrap();
    }
}

#[tokio::test]
async fn an_abnormal_close_is_followed_by_a_reconnect() {
    for code in [1011, 1012, 4002, 4008] {
        let connections = || {
            vec![
                vec![hello(), match_start(), tick("a"), Answer, Close(Some(code))],
                vec![hello(), tick("b"), Answer, match_end()],
            ]
        };
        let played = play(Planned::new(punch), connections()).await;
        assert!(played.finished(), "{code}");
        assert_eq!(played.connections(), 2, "{code}");

        let (url, served) = serve(connections()).await;
        let end = run_bot(&url, BigBadBots(Planned::new(punch)), quick())
            .await
            .unwrap();
        assert!(end.is_some(), "{code}");
        assert_eq!(served.await.unwrap().len(), 2);
    }
}

type Known = Arc<Mutex<Vec<(Option<String>, Option<i64>)>>>;

/// Writes down the rule set and the window each tick is played with.
fn knowing() -> (Planned, Known) {
    let known = Known::default();
    let seen = known.clone();
    let bot = Planned::new(move |state| {
        let rules = state.rules.as_ref().map(|rules| rules.id.clone());
        let window = state.clock.map(|clock| clock.window_ms);
        seen.lock().unwrap().push((rules, window));
        punch(state)
    });
    (bot, known)
}

#[tokio::test]
async fn reconnected_brings_the_rules_and_the_pending_request() {
    let config = |id: &str, window: i64| {
        json!({
            "variant": "bigbadbots",
            "rule_set_id": id,
            "num_players": 2,
            "rule_set": published_rule_set(id).unwrap().sections,
            "response_clock":
                {"deadline_ms": window, "time_bank_ms": 3000, "bank_scope": "match"},
        })
    };
    // The first thing this client hears of the match.
    let back = reconnected(json!({
        "game_config": config("bigbadbots-1.1", 300),
        "pending_request": request("fight", "a", 5000),
    }));
    // It takes the place of what was known.
    let again = reconnected(json!({
        "game_config": config("bigbadbots-1.2", 400),
        "pending_request": request("fight", "b", 5000),
    }));
    let (bot, known) = knowing();
    let played = play(
        bot,
        vec![
            vec![hello(), back, Answer, Break],
            vec![hello(), again, Answer, match_end()],
        ],
    )
    .await;
    assert!(played.finished());
    is(played.answers(0), &[("a", "punch_high")]);
    is(played.answers(1), &[("b", "punch_high")]);
    let of = |id: &str, window| (Some(id.to_string()), Some(window));
    assert_eq!(
        *known.lock().unwrap(),
        [of("bigbadbots-1.1", 300), of("bigbadbots-1.2", 400)]
    );
}

#[tokio::test]
async fn reconnected_without_a_readable_game_config_keeps_the_rules_and_the_clock() {
    let (bot, known) = knowing();
    let mut connections = vec![vec![hello(), match_start(), tick("a"), Answer, Break]];
    for (n, config) in [
        json!({ "game_config": null }),
        json!({ "game_config": 7 }),
        json!({ "game_config": { "rule_set_id": "bigbadbots-1.0", "rule_set": {} } }),
        json!({}),
    ]
    .into_iter()
    .enumerate()
    {
        let ask = tick(&format!("b{n}"));
        connections.push(vec![hello(), reconnected(config), ask, Answer, Break]);
    }
    connections.push(vec![hello(), match_end()]);
    let played = play(bot, connections).await;
    assert!(played.finished());
    let expected = (Some("bigbadbots-1.0".to_string()), Some(250));
    assert_eq!(*known.lock().unwrap(), vec![expected; 5]);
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
        || BigBadBots(Planned::new(punch)),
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

fn quick() -> RunBotOptions {
    RunBotOptions {
        retry_policy: RetryPolicy::new(2, 5, 10, 1.0).unwrap(),
        ..RunBotOptions::default()
    }
}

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
                    Open(gate) => gate.open(),
                    Wait(gate) => gate.0.acquire().await.unwrap().forget(),
                    Close(code) => {
                        let frame = code.map(|code| CloseFrame {
                            code: code.into(),
                            reason: "".into(),
                        });
                        socket.close(frame).await.unwrap();
                        while let Some(Ok(_)) = socket.next().await {}
                    }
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
    let end = run_bot(&url, BigBadBots(bot), RunBotOptions::default())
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
    assert!(run_bot(&url, BigBadBots(bot), options)
        .await
        .unwrap()
        .is_some());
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
    let run = run_bot(&url, BigBadBots(Planned::new(punch)), options);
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
async fn silent_match<B: AnyBot>(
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
        BigBadBots(Planned::new(|_| {
            std::thread::sleep(Duration::from_secs(15));
            Action::act(FightAction::Block)
        }))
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
