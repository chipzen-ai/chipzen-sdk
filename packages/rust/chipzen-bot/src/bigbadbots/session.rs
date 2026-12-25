//! One Big Bad Bots match, across all of its connections.
//!
//! The bot lives on a thread of its own, so that a slow answer costs its
//! request and nothing else: the session sends the default in time, keeps
//! reading, and can reconnect meanwhile. What must outlive a connection is in
//! [`Seat`]: after a reconnect the server sends the pending request again,
//! with the same `request_id` and the time left, because it never read the
//! answer. So the answer is kept and sent again, and a decision still running
//! is waited for, never started twice.

use super::bot::{ask, malformed};
use super::config::BigBadBotsGameConfig;
use super::rules::{rule_set_warnings, RuleSet};
use super::state::{parse_arrived, Arrival, BigBadBotsTurnState, FightAction, MatchContext};
use super::wire::StateParseError;
use super::{fallback_action, BigBadBotsBot, STATE_SHAPE};
use crate::client::{
    call_hook, handshake, panic_message, send_turn_action, FallbackAction, MessageReader,
    MessageWriter, SessionContext, CLOSE_REPLACED_BY_NEW_CONNECTION, REPLACED_BY_NEW_CONNECTION,
};
use crate::close_codes::terminal_close_of;
use crate::error::Error;
use crate::models::Action;
use crate::play::Player;
use crate::replaced::{log_line, without_panic_message, ReplacedAnswers};
use async_trait::async_trait;
use serde_json::{json, Value};
use std::collections::{HashSet, VecDeque};
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::sync::{mpsc as jobs, Arc};
use std::time::{Duration, Instant};
use tokio::sync::{mpsc, oneshot};

/// How long before a request's `timeout_ms` the SDK stops waiting for the bot,
/// so that the default still arrives in time.
const SEND_MARGIN_MS: i64 = 20;

/// How long the end of a match waits for a method that is still running.
const LAST_HOOK_WAIT: Duration = Duration::from_secs(5);

/// The bot's stack: what a program's main thread has.
const STACK_BYTES: usize = 8 * 1024 * 1024;

/// The `error` code of a client that did not declare the match's game.
const CLIENT_GAME_UNSUPPORTED: &str = "EXTAPI_CLIENT_GAME_UNSUPPORTED";

// ---------------------------------------------------------------------------
// The bot's thread
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, Copy)]
enum Hook {
    MatchStart,
    RoundStart,
    PhaseChange,
    TurnResult,
    RoundResult,
    Reconnected,
}

/// What the session hands to the bot's thread, which does it in order.
enum Job {
    Hook(Hook, Value),
    Latency(f64),
    Decide {
        state: Box<BigBadBotsTurnState>,
        show_panic: bool,
        reply: oneshot::Sender<Result<Action, String>>,
    },
    /// The last one. `reached`: everything before it is done.
    End {
        results: Value,
        reached: oneshot::Sender<()>,
        done: oneshot::Sender<()>,
    },
}

fn work<B: BigBadBotsBot>(
    mut bot: B,
    safe_mode: bool,
    todo: jobs::Receiver<Job>,
    failures: mpsc::UnboundedSender<Error>,
) {
    // Without safe_mode a panic in a hook ends the session.
    let hook = |name: &str, run: &mut dyn FnMut()| {
        if let Err(error) = call_hook(name, safe_mode, run) {
            let _ = failures.send(error);
        }
    };
    while let Ok(job) = todo.recv() {
        match job {
            Job::Hook(which, msg) => match which {
                Hook::MatchStart => hook("on_match_start", &mut || bot.on_match_start(&msg)),
                Hook::RoundStart => hook("on_round_start", &mut || bot.on_round_start(&msg)),
                Hook::PhaseChange => hook("on_phase_change", &mut || bot.on_phase_change(&msg)),
                Hook::TurnResult => hook("on_turn_result", &mut || bot.on_turn_result(&msg)),
                Hook::RoundResult => hook("on_round_result", &mut || bot.on_round_result(&msg)),
                Hook::Reconnected => hook("on_reconnected", &mut || bot.on_reconnected(&msg)),
            },
            Job::Latency(ms) => {
                hook("on_decision_latency", &mut || bot.on_decision_latency(ms));
            }
            Job::Decide {
                state,
                show_panic,
                reply,
            } => {
                let decided = catch_unwind(AssertUnwindSafe(|| {
                    if show_panic {
                        ask(&mut bot, &state)
                    } else {
                        without_panic_message(|| ask(&mut bot, &state))
                    }
                }));
                let _ = reply.send(decided.map_err(|payload| panic_message(payload.as_ref())));
            }
            Job::End {
                results,
                reached,
                done,
            } => {
                let _ = reached.send(());
                hook("on_match_end", &mut || bot.on_match_end(&results));
                drop(bot);
                let _ = done.send(());
                return;
            }
        }
    }
}

// ---------------------------------------------------------------------------
// The seat
// ---------------------------------------------------------------------------

/// A decision the bot's thread is working on, or has finished while there was
/// no connection.
struct Decision {
    /// The request it will answer; `None` once that one got the default.
    request_id: Option<String>,
    reply: oneshot::Receiver<Result<Action, String>>,
    started: Instant,
    arrival: Arrival,
}

/// What the client keeps of one match while its connection changes.
pub struct Seat {
    todo: jobs::Sender<Job>,
    /// Panics in hooks, without `safe_mode`.
    failures: mpsc::UnboundedReceiver<Error>,
    /// The rule set and the clock, from `match_start`.
    context: MatchContext,
    /// The last request received, on any connection.
    asked: Option<Value>,
    /// The last request answered, until an `action_rejected` for it.
    request: Option<Value>,
    /// The last answer, and the request it is for.
    answer: Option<(Value, Action)>,
    /// The time the last answer took, until the bot's hook was told.
    unreported_ms: Option<f64>,
    decision: Option<Decision>,
    /// The previous fight action as applied, and its round: the server repeats
    /// it on a missed tick, and forgets it every round.
    last_fight: Option<(i64, FightAction)>,
    /// What `last_fight` was before the last answer, in case that is rejected.
    fight_before: Option<(i64, FightAction)>,
    /// Whether the current connection brought a request not seen before.
    progressed: bool,
}

/// A message's `game_config`. An unreadable `response_clock` must not cost the
/// bot its rule set: it is dropped, with a warning.
fn read_game_config(message: &Value) -> Result<BigBadBotsGameConfig, StateParseError> {
    BigBadBotsGameConfig::from_match_start(message).or_else(|error| {
        let mut rest = message["game_config"].clone();
        let Some(_) = rest
            .as_object_mut()
            .and_then(|c| c.remove("response_clock"))
        else {
            return Err(error);
        };
        // If something else is wrong, this fails for that.
        let config = BigBadBotsGameConfig::from_value(&rest)?;
        log_line!(
            "chipzen-sdk: game_config.response_clock could not be read ({error}); it is ignored. \
             Without an earlier one, state.clock uses the rule set's own deadline"
        );
        Ok(config)
    })
}

impl Seat {
    /// Start the bot's thread.
    pub(crate) fn new<B: BigBadBotsBot>(bot: B, safe_mode: bool) -> Result<Self, Error> {
        let (todo, jobs) = jobs::channel();
        let (failed, failures) = mpsc::unbounded_channel();
        std::thread::Builder::new()
            .name("chipzen-bot".into())
            .stack_size(STACK_BYTES)
            .spawn(move || work(bot, safe_mode, jobs, failed))
            .map_err(|error| Error::Protocol(format!("could not start the bot: {error}")))?;
        Ok(Self {
            todo,
            failures,
            context: MatchContext::default(),
            asked: None,
            request: None,
            answer: None,
            unreported_ms: None,
            decision: None,
            last_fight: None,
            fight_before: None,
            progressed: false,
        })
    }

    fn tell(&self, job: Job) {
        // Fails only once the match is over.
        let _ = self.todo.send(job);
    }

    /// Read the rule set and the clock of a `match_start` or `reconnected`.
    /// What cannot be read leaves what the seat knows as it is. The bot plays
    /// on whatever the server sent; what is odd about it is a warning.
    fn learn_match(&mut self, msg: &Value) {
        let read = read_game_config(msg).and_then(|config| {
            if let Some(clock) = &config.response_clock {
                self.context.response_clock = Some(clock.clone());
            }
            RuleSet::from_game_config(&config)
        });
        match read {
            Ok(rules) => {
                for warning in rule_set_warnings(&rules) {
                    log_line!("chipzen-sdk: {warning}");
                }
                self.context.rules = Some(Arc::new(rules));
            }
            Err(error) => log_line!(
                "chipzen-sdk: the match's rule set could not be read ({error}); state.rules is \
                 {}, and the message's game_config holds the raw table",
                match &self.context.rules {
                    Some(known) => format!("still {:?}", known.id),
                    None => "None".into(),
                }
            ),
        }
    }

    /// The protocol's default answer to `request`.
    fn default_for(&self, request: &Value) -> Option<Action> {
        let round = request.pointer("/state/round").and_then(Value::as_i64);
        let previous = self
            .last_fight
            .filter(|(of_round, _)| Some(*of_round) == round)
            .map(|(_, action)| action);
        fallback_action(request, previous)
    }

    /// The default, with a line that says why the bot's answer is not used.
    fn default_because(&self, request: &Value, why: &str) -> Option<Action> {
        let action = self.default_for(request);
        log_line!(
            "chipzen-sdk: Big Bad Bots request {}: {why}; sending the protocol default ({})",
            request["request_id"],
            told(action.as_ref())
        );
        action
    }

    /// Whether the bot is still busy with another request.
    fn busy(&mut self, request_id: Option<&str>) -> bool {
        let Some(decision) = &mut self.decision else {
            return false;
        };
        if decision.request_id.is_some() && decision.request_id.as_deref() == request_id {
            return false;
        }
        if decision.reply.try_recv() == Err(oneshot::error::TryRecvError::Empty) {
            return true;
        }
        self.decision = None; // finished, but nobody waits for it any more
        false
    }

    /// Give the bot its last hook. Bounded only while it is still deciding.
    async fn finish(&mut self, results: Value) -> Result<(), Error> {
        let (reached, at_last) = oneshot::channel();
        let (done, over) = oneshot::channel();
        self.tell(Job::End {
            results,
            reached,
            done,
        });
        if tokio::time::timeout(LAST_HOOK_WAIT, at_last).await.is_err() {
            log_line!(
                "chipzen-sdk: the match is over but the bot is still deciding; not waiting for \
                 on_match_end()"
            );
            return Ok(());
        }
        let _ = over.await;
        self.failures.try_recv().map_or(Ok(()), Err)
    }
}

/// An answer as the log names it.
fn told(action: Option<&Action>) -> String {
    match action.map(Action::to_wire) {
        None => "nothing: the server applies its own".into(),
        Some((name, params)) if params == json!({}) => name.into(),
        Some((name, params)) => format!("{name} {params}"),
    }
}

// ---------------------------------------------------------------------------
// One connection
// ---------------------------------------------------------------------------

/// One connection, and what arrived on it while the bot was deciding.
struct Link<'a, R, W> {
    reader: &'a mut R,
    writer: &'a mut W,
    match_id: &'a str,
    waiting: VecDeque<(Instant, String)>,
    /// Set once the socket is gone; `Err` is why.
    over: Option<Result<(), Error>>,
}

/// How a decision ended.
enum Thought {
    Answer(Result<Action, String>),
    TimeUp,
    /// The socket closed first. The bot thinks on.
    Gone,
}

impl<R: MessageReader, W: MessageWriter> Link<'_, R, W> {
    /// The next message and when it arrived; `None` once the socket closed.
    async fn next(
        &mut self,
        failures: &mut mpsc::UnboundedReceiver<Error>,
    ) -> Result<Option<(Instant, String)>, Error> {
        if let Some(message) = self.waiting.pop_front() {
            return Ok(Some(message));
        }
        if let Some(over) = self.over.take() {
            return over.map(|()| None);
        }
        tokio::select! {
            biased;
            Some(error) = failures.recv() => Err(error),
            message = self.reader.next() => {
                Ok(message?.map(|raw| (Instant::now(), raw)))
            }
        }
    }

    /// Wait for the bot until `deadline`, reading on meanwhile. Pings are
    /// answered at once, the rest waits its turn.
    async fn think(
        &mut self,
        decision: &mut Decision,
        failures: &mut mpsc::UnboundedReceiver<Error>,
        deadline: Instant,
    ) -> Result<Thought, Error> {
        loop {
            let message = tokio::select! {
                biased;
                Some(error) = failures.recv() => return Err(error),
                reply = &mut decision.reply => {
                    let stopped = |_| Err("the bot's thread has ended".to_string());
                    return Ok(Thought::Answer(reply.unwrap_or_else(stopped)));
                }
                message = self.reader.next(), if self.over.is_none() => message,
                () = tokio::time::sleep_until(deadline.into()) => return Ok(Thought::TimeUp),
            };
            let over = match message {
                Ok(Some(raw)) => {
                    let is_ping =
                        serde_json::from_str::<Value>(&raw).is_ok_and(|msg| msg["type"] == "ping");
                    if !is_ping {
                        self.waiting.push_back((Instant::now(), raw));
                        continue;
                    }
                    match self.pong().await {
                        Ok(()) => continue,
                        Err(error) => Err(error),
                    }
                }
                Ok(None) => Ok(()),
                Err(error) => Err(error),
            };
            self.over = Some(over);
            return Ok(Thought::Gone);
        }
    }

    async fn pong(&mut self) -> Result<(), Error> {
        let pong = json!({ "type": "pong", "match_id": self.match_id });
        self.writer.send(pong.to_string()).await
    }

    /// Send the seat's kept answer.
    async fn send_kept(&mut self, seat: &mut Seat) -> Result<(), Error> {
        let Some((request_id, action)) = &seat.answer else {
            return Ok(());
        };
        let action = FallbackAction::Typed(action.clone());
        send_turn_action(self.writer, self.match_id, request_id, action).await?;
        if let Some(ms) = seat.unreported_ms.take() {
            seat.tell(Job::Latency(ms));
        }
        Ok(())
    }
}

#[async_trait]
impl Player for Seat {
    const OWN_CLOCK: bool = true;

    fn progressed(&mut self) -> bool {
        std::mem::take(&mut self.progressed)
    }

    async fn session<R: MessageReader, W: MessageWriter>(
        &mut self,
        reader: &mut R,
        writer: &mut W,
        ctx: &SessionContext,
    ) -> Result<Option<Value>, Error> {
        let mut replaced = ReplacedAnswers::new(ctx.token.as_deref(), ctx.ticket.as_deref());
        run(reader, writer, self, ctx, &mut replaced).await
    }
}

/// Play one connection of a match: handshake, then the message loop until
/// `match_end`. The return values are those of
/// [`_run_session`](crate::client::_run_session).
async fn run<R: MessageReader, W: MessageWriter>(
    reader: &mut R,
    writer: &mut W,
    seat: &mut Seat,
    ctx: &SessionContext,
    replaced: &mut ReplacedAnswers,
) -> Result<Option<Value>, Error> {
    seat.progressed = false;
    let own = [STATE_SHAPE.to_string()];
    let games = ctx.supported_games.as_deref().unwrap_or(&own);
    if !handshake(reader, writer, ctx, Some(STATE_SHAPE), Some(games)).await? {
        return Ok(None);
    }

    let mut link = Link {
        reader,
        writer,
        match_id: &ctx.match_id,
        waiting: VecDeque::new(),
        over: None,
    };
    let mut last_seq: Option<i64> = None;
    // The requests this connection has received. One the bot has answered comes
    // again on a new connection because the answer never arrived.
    let mut asked: HashSet<String> = HashSet::new();

    while let Some((at, raw)) = link.next(&mut seat.failures).await? {
        let Ok(msg) = serde_json::from_str::<Value>(&raw) else {
            continue;
        };
        if let Some(seq) = msg.get("seq").and_then(Value::as_i64) {
            if last_seq.is_some_and(|last| seq <= last) {
                continue; // a retransmit
            }
            last_seq = Some(seq);
        }

        match msg.get("type").and_then(Value::as_str).unwrap_or("") {
            "ping" => link.pong().await?,
            "match_start" => {
                seat.learn_match(&msg);
                seat.tell(Job::Hook(Hook::MatchStart, msg));
            }
            "round_start" => seat.tell(Job::Hook(Hook::RoundStart, msg)),
            "phase_change" => seat.tell(Job::Hook(Hook::PhaseChange, msg)),
            "round_result" => seat.tell(Job::Hook(Hook::RoundResult, msg)),
            "turn_result" => {
                // The action as applied, after defaults and corrections, is
                // what the server repeats on a missed tick.
                let details = &msg["details"];
                if let (Some("fight"), Some(round), Some(action)) = (
                    details["phase"].as_str(),
                    details["round"].as_i64(),
                    details["action"].as_str().and_then(FightAction::parse),
                ) {
                    seat.last_fight = Some((round, action));
                }
                seat.tell(Job::Hook(Hook::TurnResult, msg));
            }
            "turn_request" => {
                if seat.asked.as_ref() != msg.get("request_id") {
                    seat.progressed = true;
                }
                answer(&mut link, seat, msg, at, &mut asked, ctx, replaced).await?;
            }
            "reconnected" => {
                if !msg["game_config"].is_null() {
                    seat.learn_match(&msg);
                }
                let pending = msg["pending_request"].clone();
                seat.tell(Job::Hook(Hook::Reconnected, msg));
                if pending["type"] == "turn_request" {
                    answer(&mut link, seat, pending, at, &mut asked, ctx, replaced).await?;
                }
            }
            "action_rejected" => {
                // Not expected: the server plays a malformed answer as section
                // 3.7 says and does not ask again. If one comes all the same,
                // send the default once.
                let id = &msg["request_id"];
                let Some(request) = seat.request.take_if_id(id) else {
                    log_line!("chipzen-sdk: request {id}: rejected again or unknown; no retry");
                    continue;
                };
                seat.last_fight = seat.fight_before;
                let why = format!("the answer was rejected ({})", msg["reason"]);
                if let Some(retry) = seat.default_because(&request, &why) {
                    seat.remember_fight(&request, &retry);
                    seat.answer = Some((id.clone(), retry));
                    link.send_kept(seat).await?;
                }
            }
            "match_end" => {
                let results = msg.get("results").filter(|results| !is_empty(results));
                if msg["source"] == "gateway" && results.is_none() {
                    // The relay made it itself: the seat was not given back,
                    // and how the match ended is not known here.
                    let mut lost = msg.clone();
                    lost["connection_lost"] = json!(true);
                    seat.finish(lost).await?;
                    return Err(Error::ConnectionLost);
                }
                let results = msg.get("results").unwrap_or(&msg).clone();
                seat.finish(results).await?;
                return Ok(Some(msg));
            }
            "error" => {
                let code = msg["code"].as_str().unwrap_or("");
                let message = msg["message"].as_str().unwrap_or("");
                if code == REPLACED_BY_NEW_CONNECTION {
                    return Err(Error::SeatReplaced);
                }
                if code == CLIENT_GAME_UNSUPPORTED {
                    return Err(Error::GameUnsupported {
                        game_type: msg["game_type"].as_str().map(String::from),
                        reason: message.to_string(),
                    });
                }
                log_line!("chipzen-sdk: server error {code}: {message}");
            }
            _ => {} // forward compatibility
        }
    }

    let code = link.reader.close_code();
    if code == Some(CLOSE_REPLACED_BY_NEW_CONNECTION) {
        return Err(Error::SeatReplaced);
    }
    if let Some(error) = terminal_close_of(link.reader) {
        return Err(error);
    }
    match code {
        None | Some(1000 | 1001) => Ok(None),
        // Not a normal close: worth a reconnect on every path.
        Some(_) => Err(Error::ConnectionClosed {
            context: "match_end",
        }),
    }
}

fn is_empty(results: &Value) -> bool {
    match results {
        Value::Null => true,
        Value::Array(items) => items.is_empty(),
        Value::Object(fields) => fields.is_empty(),
        _ => false,
    }
}

trait TakeIfId {
    /// Take the request out if it has this id.
    fn take_if_id(&mut self, id: &Value) -> Option<Value>;
}

impl TakeIfId for Option<Value> {
    fn take_if_id(&mut self, id: &Value) -> Option<Value> {
        match self {
            Some(request) if request["request_id"] == *id => self.take(),
            _ => None,
        }
    }
}

impl Seat {
    /// An answer to a fight tick is what the server repeats on the next miss.
    fn remember_fight(&mut self, request: &Value, action: &Action) {
        let round = request.pointer("/state/round").and_then(Value::as_i64);
        if let (Some(round), Action::Act(action)) = (round, action) {
            self.last_fight = Some((round, *action));
        }
    }
}

/// Answer one request, or send its kept answer again.
async fn answer<R: MessageReader, W: MessageWriter>(
    link: &mut Link<'_, R, W>,
    seat: &mut Seat,
    request: Value,
    at: Instant,
    asked: &mut HashSet<String>,
    ctx: &SessionContext,
    replaced: &mut ReplacedAnswers,
) -> Result<(), Error> {
    let id = request["request_id"].clone();
    seat.asked = Some(id.clone());
    let new_here = id.as_str().is_some_and(|id| asked.insert(id.to_string()));
    if new_here && seat.answer.as_ref().is_some_and(|(of, _)| *of == id) {
        if seat.request.as_ref().is_some_and(|r| r["request_id"] == id) {
            seat.request = Some(request); // with the time left now
        }
        return link.send_kept(seat).await;
    }

    let started = match &seat.decision {
        Some(running) if running.request_id.as_deref() == id.as_str() && id.is_string() => {
            running.started
        }
        _ => at,
    };
    let Some(action) = decide(link, seat, &request, at, ctx, replaced).await? else {
        return Ok(()); // the connection is gone; the bot thinks on
    };
    let latency_ms = started.elapsed().as_secs_f64() * 1000.0;
    seat.fight_before = seat.last_fight;
    if let Some(action) = &action {
        seat.remember_fight(&request, action);
    }
    seat.request = Some(request);
    if let Some(action) = action {
        seat.answer = Some((id, action));
        seat.unreported_ms = Some(latency_ms);
        link.send_kept(seat).await?;
    }
    Ok(())
}

/// The answer to one request: the bot's, or the protocol's default.
///
/// The default replaces the bot's answer, never silently, when the payload
/// does not parse, the bot panics, its answer is [`malformed`], or it is still
/// deciding [`SEND_MARGIN_MS`] before the time is up. Without `safe_mode` the
/// first three are errors.
///
/// The outer `None`: the connection closed first. The inner: there is no
/// default to send.
async fn decide<R: MessageReader, W: MessageWriter>(
    link: &mut Link<'_, R, W>,
    seat: &mut Seat,
    request: &Value,
    at: Instant,
    ctx: &SessionContext,
    replaced: &mut ReplacedAnswers,
) -> Result<Option<Option<Action>>, Error> {
    let id = request["request_id"].as_str();
    if seat.busy(id) {
        let why = "the previous decision is still running";
        return Ok(Some(seat.default_because(request, why)));
    }
    let state = match parse_arrived(request, at) {
        Ok(state) => state.with_context(&seat.context),
        Err(error) if !ctx.safe_mode => return Err(Error::BotDecision(error.to_string())),
        Err(error) => {
            let why = format!("it could not be read ({error})");
            return Ok(Some(seat.default_because(request, &why)));
        }
    };

    let valid_actions = state.valid_actions().to_vec();
    let budget_ms = state.timeout_ms().saturating_sub(SEND_MARGIN_MS).max(1);
    let mut decision = match seat.decision.take() {
        // `busy` said it is this request's: the server asks again.
        Some(running) => {
            running.arrival.again(at, state.timeout_ms());
            running
        }
        None => {
            let (reply, answer) = oneshot::channel();
            let decision = Decision {
                request_id: id.map(String::from),
                reply: answer,
                started: at,
                arrival: state.arrival(),
            };
            seat.tell(Job::Decide {
                state: Box::new(state),
                show_panic: !ctx.safe_mode || replaced.shows_panics(),
                reply,
            });
            decision
        }
    };
    let deadline = at + Duration::from_millis(budget_ms.unsigned_abs());
    let thought = link
        .think(&mut decision, &mut seat.failures, deadline)
        .await?;
    let why = match thought {
        Thought::Gone => {
            log_line!(
                "chipzen-sdk: Big Bad Bots request {}: connection lost while deciding; \
                 reconnecting meanwhile",
                request["request_id"]
            );
            seat.decision = Some(decision);
            return Ok(None);
        }
        Thought::TimeUp => {
            decision.request_id = None; // this request gets the default now
            seat.decision = Some(decision);
            let why = format!("no answer within {budget_ms} ms");
            return Ok(Some(seat.default_because(request, &why)));
        }
        Thought::Answer(Ok(action)) => match malformed(&action, &valid_actions) {
            None => return Ok(Some(Some(action))),
            Some(what) => format!("the bot returned {what}"),
        },
        Thought::Answer(Err(panic)) if !ctx.safe_mode => return Err(Error::BotDecision(panic)),
        Thought::Answer(Err(panic)) => format!("the bot crashed: {panic}"),
    };
    if !ctx.safe_mode {
        return Err(Error::BotDecision(why));
    }
    let default = seat.default_for(request);
    replaced.report(&why, &told(default.as_ref()));
    Ok(Some(default))
}
