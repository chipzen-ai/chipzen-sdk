//! Big Bad Bots checks: answer shapes and the recorded fixtures.
//!
//! The fixtures hold wire messages only: real `turn_request`s from recorded
//! matches, covering all four calls, each with an example answer labelled by
//! the reference engine's own checks. [`run_bigbadbots_checks`] hands every
//! request to a bot and judges each answer the way the server does (section
//! 3.7).

use super::bot::ask;
use super::state::{parse_bigbadbots_turn_request, FIGHT_ACTIONS, STATE_SHAPE};
use super::{BigBadBotsBot, BigBadBotsGameConfig};
use crate::client::panic_message;
use crate::conformance::{ConformanceCheck, Severity};
use crate::models::Action;
use serde_json::{json, Value};
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::time::Instant;

/// The four calls, in match order.
pub const CALLS: [&str; 4] = ["choose_body", "bid", "fit", "act"];

/// The fixtures, per call: copies of the Python package's files (a test
/// compares them).
const FIXTURES: [&str; 4] = [
    include_str!("../data/bigbadbots/fixtures/choose_body.json"),
    include_str!("../data/bigbadbots/fixtures/bid.json"),
    include_str!("../data/bigbadbots/fixtures/fit.json"),
    include_str!("../data/bigbadbots/fixtures/act.json"),
];

/// Layer 1 cap on a bot message, as sent (TRANSPORT-PROTOCOL section 3.5).
const MAX_BOT_MESSAGE_BYTES: usize = 4096;
/// No body has more slots.
const MAX_FIT_ENTRIES: usize = 8;

/// What the server does with one answer.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Verdict {
    /// Applied as sent.
    Ok,
    /// Well-shaped but not legal. The nearest legal answer is applied, and a
    /// violation logged.
    Corrected,
    /// Not the call's shape. The server gives no second try: it plays `idle`
    /// in the fight, so a bot that was blocking drops its guard, and in the
    /// gear-up the cheapest body, a bid of 0 or no parts.
    Malformed,
}

/// A [`Verdict`] and why (empty for [`Verdict::Ok`]).
#[derive(Debug, Clone, PartialEq, Eq)]
#[non_exhaustive]
pub struct AnswerCheck {
    pub verdict: Verdict,
    pub reason: String,
}

type Checked = Result<(), AnswerCheck>;

fn malformed<T>(reason: impl Into<String>) -> Result<T, AnswerCheck> {
    Err(AnswerCheck {
        verdict: Verdict::Malformed,
        reason: reason.into(),
    })
}

fn corrected(reason: String) -> Checked {
    Err(AnswerCheck {
        verdict: Verdict::Corrected,
        reason,
    })
}

fn shortened(text: &str, limit: usize) -> String {
    if text.chars().count() <= limit {
        return text.to_string();
    }
    text.chars().take(limit - 3).collect::<String>() + "..."
}

fn short(value: &Value) -> String {
    shortened(&value.to_string(), 60)
}

/// The call a `turn_request` asks for, by its `state.phase`; `None` for any
/// other message.
pub fn call_of(request: &Value) -> Option<&'static str> {
    match request.pointer("/state/phase")?.as_str()? {
        "body_shop" => Some("choose_body"),
        "auction" => Some("bid"),
        "fitting" => Some("fit"),
        "fight" => Some("act"),
        _ => None,
    }
}

/// The `turn_action` the SDK sends for `action`, as text.
pub fn answer_text(request: &Value, action: &Action) -> String {
    let (name, params) = action.to_wire();
    json!({
        "type": "turn_action",
        "match_id": request["match_id"],
        "request_id": request["request_id"],
        "action": name,
        "params": params,
    })
    .to_string()
}

/// Judge what a bot returned for `request`.
pub fn check_answer(request: &Value, action: &Action) -> AnswerCheck {
    check_turn_action(request, &answer_text(request, action))
}

/// Judge a `turn_action` exactly as sent (its JSON text) against `request`.
pub fn check_turn_action(request: &Value, text: &str) -> AnswerCheck {
    match judge(request, text) {
        Ok(()) => AnswerCheck {
            verdict: Verdict::Ok,
            reason: String::new(),
        },
        Err(check) => check,
    }
}

fn judge(request: &Value, text: &str) -> Checked {
    if text.len() > MAX_BOT_MESSAGE_BYTES {
        return malformed(format!(
            "the message is {} bytes; a bot message is at most {MAX_BOT_MESSAGE_BYTES} and a \
             longer one closes the connection (4008)",
            text.len()
        ));
    }
    let message: Value = match serde_json::from_str(text) {
        Ok(message) => message,
        Err(error) => return malformed(format!("the message is not valid JSON ({error})")),
    };
    let Some(fields) = message.as_object() else {
        return malformed("the message is not a JSON object");
    };
    let known = ["type", "match_id", "request_id", "action", "params"];
    if let Some(extra) = fields.keys().find(|key| !known.contains(&key.as_str())) {
        return malformed(format!("unexpected top-level key {extra:?}"));
    }
    if message["type"] != "turn_action" {
        let kind = short(&message["type"]);
        return malformed(format!("type is {kind}, not \"turn_action\""));
    }
    if message["request_id"] != request["request_id"] {
        return malformed("request_id does not echo the request's");
    }
    let Some(call) = call_of(request) else {
        return malformed("the request is not a Big Bad Bots turn_request");
    };
    let valid: Vec<&str> = match request["valid_actions"].as_array() {
        Some(actions) if !actions.is_empty() => actions.iter().filter_map(Value::as_str).collect(),
        _ if call == "act" => FIGHT_ACTIONS.iter().map(|action| action.as_str()).collect(),
        _ => vec![call],
    };
    if !message["action"]
        .as_str()
        .is_some_and(|a| valid.contains(&a))
    {
        let action = short(&message["action"]);
        return malformed(format!("action {action} is not one of {valid:?}"));
    }

    let key = match call {
        "choose_body" => "body",
        "bid" => "amount",
        "fit" => "fit",
        _ => {
            return match fields.get("params") {
                None => Ok(()),
                Some(Value::Object(params)) if params.is_empty() => Ok(()),
                Some(params) => malformed(format!("act takes no params, got {}", short(params))),
            }
        }
    };
    let params = &message["params"];
    let value = match params.as_object() {
        Some(entries) if entries.len() == 1 => entries.get(key),
        _ => None,
    };
    let Some(value) = value else {
        let got = short(params);
        return malformed(format!(
            "{call} params must be exactly {{{key:?}: ...}}, got {got}"
        ));
    };
    match call {
        "choose_body" => check_body(&request["state"], value),
        "bid" => check_bid(&request["state"], value),
        _ => check_fit(&request["state"], value),
    }
}

/// The id of a body or a part: lower case, digits and `_`, at most 32 characters.
fn is_id(value: &Value) -> bool {
    let Some(id) = value.as_str() else {
        return false;
    };
    let rest = |byte: u8| byte.is_ascii_lowercase() || byte.is_ascii_digit() || byte == b'_';
    id.len() <= 32
        && id
            .bytes()
            .next()
            .is_some_and(|byte| byte.is_ascii_lowercase())
        && id.bytes().all(rest)
}

/// A slot index: a decimal string of at most two digits, no leading zeros.
fn slot_index(text: &str) -> Option<usize> {
    let digits = !text.is_empty() && text.bytes().all(|byte| byte.is_ascii_digit());
    if !digits || text.len() > 2 || (text.len() == 2 && text.starts_with('0')) {
        return None;
    }
    text.parse().ok()
}

fn items(value: &Value) -> &[Value] {
    value.as_array().map_or(&[], Vec::as_slice)
}

fn check_body(state: &Value, body: &Value) -> Checked {
    if !is_id(body) {
        return malformed(format!("body {} is not a body id", short(body)));
    }
    let offer: Vec<&Value> = items(&state["offer"]).iter().map(|b| &b["id"]).collect();
    if offer.contains(&body) {
        return Ok(());
    }
    let offered: Vec<String> = offer.iter().map(|id| id.to_string()).collect();
    corrected(format!(
        "body {body} is not on your offer [{}]; the cheapest one is bought",
        offered.join(", ")
    ))
}

fn check_bid(state: &Value, amount: &Value) -> Checked {
    let Some(bid) = amount.as_i64() else {
        return malformed(format!(
            "bid {} is not a JSON integer of 64 bits",
            short(amount)
        ));
    };
    match state["me"]["credits"].as_i64() {
        Some(credits) if !(0..=credits).contains(&bid) => corrected(format!(
            "bid {bid} is outside 0..{credits}; it is clamped to {}",
            bid.max(0).min(credits)
        )),
        _ => Ok(()),
    }
}

fn check_fit(state: &Value, fit: &Value) -> Checked {
    let Some(entries) = fit.as_object() else {
        let got = short(fit);
        return malformed(format!(
            "fit is {got}, not an object of slot index to part id"
        ));
    };
    if entries.len() > MAX_FIT_ENTRIES {
        let count = entries.len();
        return malformed(format!(
            "fit has {count} entries; at most {MAX_FIT_ENTRIES}"
        ));
    }
    let mut fitting = Vec::new();
    for (slot, part) in entries {
        let Some(index) = slot_index(slot) else {
            return malformed(format!(
                "fit slot {slot:?} is not a slot index (\"0\", \"1\", ...)"
            ));
        };
        if !is_id(part) {
            return malformed(format!(
                "fit slot {slot} holds {}, not a part id",
                short(part)
            ));
        }
        fitting.push((index, part));
    }

    let slots = items(&state["slots"]);
    let mut left: Vec<&Value> = items(&state["owned"]).iter().collect();
    let mut dropped = Vec::new();
    for (index, part) in fitting {
        let owned = left.iter().position(|owned| owned["id"] == *part);
        match (slots.get(index), owned) {
            (None, _) => dropped.push(format!("slot {index} does not exist")),
            (_, None) => dropped.push(format!(
                "{part} is not a part you own (or is already fitted)"
            )),
            (Some(slot), Some(owned)) if left[owned]["slot"] != *slot => dropped.push(format!(
                "{part} is a {} part, slot {index} is {slot}",
                left[owned]["slot"]
            )),
            (_, Some(owned)) => {
                left.remove(owned);
            }
        }
    }
    if dropped.is_empty() {
        return Ok(());
    }
    corrected(format!("fit entries dropped: {}", dropped.join("; ")))
}

/// One recorded request, with an example answer.
#[derive(Debug, Clone, PartialEq)]
#[non_exhaustive]
pub struct Fixture {
    /// The recording it is from.
    pub source: String,
    /// A `turn_request`.
    pub request: Value,
    /// A `turn_action` as sent: its text, which may not be valid JSON.
    pub answer: String,
    /// What the reference engine does with `answer`.
    pub expect: Verdict,
}

/// The recorded fixtures, all four calls in match order.
pub fn load_fixtures() -> Vec<Fixture> {
    let mut fixtures = Vec::new();
    for text in FIXTURES {
        let file: Value = serde_json::from_str(text).expect("a bundled fixture file is JSON");
        for pair in items(&file["pairs"]) {
            let text = |key: &str| pair[key].as_str().expect("a string").to_string();
            fixtures.push(Fixture {
                source: text("source"),
                request: pair["request"].clone(),
                answer: text("answer"),
                expect: match pair["expect"].as_str() {
                    Some("ok") => Verdict::Ok,
                    Some("corrected") => Verdict::Corrected,
                    Some("malformed") => Verdict::Malformed,
                    other => panic!("unknown verdict {other:?} in a bundled fixture"),
                },
            });
        }
    }
    fixtures
}

/// The `match_start.game_config` the checks open with: the protocol doc's
/// published, abridged example (section 4.1). A bot must answer legally with
/// only these sections; a real match sends the full table. The clock is
/// `response_clock` (section 3.4), not the rule set's own `deadline`.
pub fn game_config() -> Value {
    json!({
        "variant": STATE_SHAPE,
        "rule_set_id": "bigbadbots-1.0",
        "num_players": 2,
        "rule_set": {
            "gearup": {"budget": 1000, "body_offer_size": 4, "auction_lots": 6},
            "arena": {
                "width": 12.0,
                "start_x": [4.0, 8.0],
                "start_jitter": 1.0,
                "min_separation": 1.15
            },
            "rounds": {
                "ticks_per_second": 10,
                "round_ticks": 600,
                "rounds_to_win": 2,
                "max_rounds": 5
            },
            "forfeit": {"grace_seconds": 5, "rounds_for_match": 2},
            "deadline": {
                "deadline_ms": 100,
                "time_bank_ms": 3000,
                "default_action_policy": "repeat_block_or_move",
                "late_answer": "drop",
                "miss_counts_toward_forfeit": true
            }
        },
        "response_clock": {"deadline_ms": 250, "time_bank_ms": 3000, "bank_scope": "match"}
    })
}

/// What the server applies when a call gets no acceptable answer.
fn default_of(call: &str) -> &'static str {
    match call {
        "choose_body" => "the first body on the offer",
        "bid" => "a bid of 0",
        "fit" => "the empty fitting",
        _ => "idle (or the previous block/move)",
    }
}

#[derive(Default)]
struct Report {
    asked: usize,
    crashes: Vec<String>,
    malformed: Vec<String>,
    corrected: Vec<String>,
    slowest_ms: f64,
    over_window: usize,
    over_timeout: usize,
}

fn examples(items: &[String]) -> String {
    let shown = items[..items.len().min(2)].join("; ");
    match items.len() {
        0..=2 => shown,
        count => format!("{shown}; and {} more", count - 2),
    }
}

/// Hand every recorded request to `bot` and judge each answer.
///
/// The bot first gets a `match_start` with [`game_config`]. The fight ticks run
/// on one clock, as in a match: each has the response window plus what the ticks
/// before left of the time bank. The result holds
/// one `bigbadbots_<call>` per call and `bigbadbots_timing`; also
/// `bigbadbots_match_start` when that hook panicked, and
/// `bigbadbots_crash_every_tick` when every fight tick did. A method that
/// never returns makes this wait forever.
///
/// ```
/// # use chipzen_bot::bigbadbots::{run_bigbadbots_checks, FightAction, FightState};
/// # use chipzen_bot::{Action, BigBadBotsBot, ConformanceSeverity};
/// # struct MyFighter;
/// # impl BigBadBotsBot for MyFighter {
/// #     fn act(&mut self, _: &FightState) -> Action { Action::act(FightAction::Block) }
/// # }
/// for check in run_bigbadbots_checks(MyFighter) {
///     assert_ne!(check.severity, ConformanceSeverity::Fail, "{}", check.message);
/// }
/// ```
pub fn run_bigbadbots_checks<B: BigBadBotsBot>(mut bot: B) -> Vec<ConformanceCheck> {
    let mut results = Vec::new();
    let mut add = |severity, name: &str, message: String| {
        results.push(ConformanceCheck {
            severity,
            name: format!("bigbadbots_{name}"),
            message,
        });
    };
    let config = BigBadBotsGameConfig::from_value(&game_config()).expect("the example parses");
    let match_start = json!({
        "type": "match_start",
        "match_id": "fixture-validate",
        "turn_timeout_ms": 1000,
        "game_config": game_config(),
    });
    let started = catch_unwind(AssertUnwindSafe(|| {
        bot.on_match_start(&match_start);
    }));
    if let Err(panic) = started {
        let detail = shortened(&panic_message(panic.as_ref()), 120);
        add(
            Severity::Fail,
            "match_start",
            format!("on_match_start() panicked: {detail}"),
        );
    }

    let clock = config.response_clock.as_ref().expect("the example has one");
    let (window_ms, mut bank_ms) = (clock.deadline_ms, clock.time_bank_ms);
    let mut reports = CALLS.map(|call| (call, Report::default()));
    for Fixture { mut request, .. } in load_fixtures() {
        let call = call_of(&request).expect("the bundled fixtures have a phase");
        if call == "act" {
            request["timeout_ms"] = json!(window_ms + bank_ms);
        }
        let state = parse_bigbadbots_turn_request(&request)
            .expect("the bundled fixtures parse")
            .with_game_config(&config);
        let report = reports.iter_mut().find(|(name, _)| *name == call);
        let report = &mut report.expect("a call").1;
        report.asked += 1;
        let begun = Instant::now();
        let decided = catch_unwind(AssertUnwindSafe(|| ask(&mut bot, &state)));
        let ms = begun.elapsed().as_secs_f64() * 1000.0;
        report.slowest_ms = report.slowest_ms.max(ms);
        let late = ms.ceil() as i64 > state.timeout_ms();
        report.over_timeout += usize::from(late);
        let over_ms = ms.ceil() as i64 - window_ms;
        if call == "act" && over_ms > 0 {
            report.over_window += 1;
            bank_ms = if late { 0 } else { bank_ms - over_ms };
        }
        let id = state.request_id();
        match decided {
            Err(panic) => {
                let detail = shortened(&panic_message(panic.as_ref()), 80);
                report.crashes.push(format!("{id}: {detail}"));
            }
            Ok(action) => {
                let check = check_answer(&request, &action);
                let line = format!("{id}: {}", check.reason);
                match check.verdict {
                    Verdict::Ok => {}
                    Verdict::Corrected => report.corrected.push(line),
                    Verdict::Malformed => report.malformed.push(line),
                }
            }
        }
    }

    for (call, report) in &reports {
        let (asked, default) = (report.asked, default_of(call));
        if !report.crashes.is_empty() {
            let message = format!(
                "{call}() panicked on {} of {asked} requests ({}). The SDK sends the protocol \
                 default ({default}) instead.",
                report.crashes.len(),
                examples(&report.crashes)
            );
            add(Severity::Fail, call, message);
        }
        if !report.malformed.is_empty() {
            let message = format!(
                "{} of {asked} answers are malformed ({}). The SDK sends the protocol default \
                 ({default}) instead.",
                report.malformed.len(),
                examples(&report.malformed)
            );
            add(Severity::Fail, call, message);
        }
        if !report.corrected.is_empty() {
            let message = format!(
                "{} of {asked} answers are not legal and get corrected, with a violation logged \
                 ({}).",
                report.corrected.len(),
                examples(&report.corrected)
            );
            add(Severity::Warn, call, message);
        }
        if report.crashes.len() + report.malformed.len() + report.corrected.len() == 0 {
            let message = format!("{call}() answered all {asked} requests legally");
            add(Severity::Pass, call, message);
        }
    }

    let act = &reports[3].1;
    if act.crashes.len() == act.asked {
        let message = format!(
            "act() panicked on every one of {} fight ticks, so every tick plays the default and \
             the bot never fights.",
            act.asked
        );
        add(Severity::Fail, "crash_every_tick", message);
    }

    let late: Vec<String> = reports
        .iter()
        .filter(|(_, report)| report.over_timeout > 0)
        .map(|(call, report)| {
            format!(
                "{call}() ran past the request's timeout_ms {} times (slowest {:.0} ms)",
                report.over_timeout, report.slowest_ms
            )
        })
        .collect();
    if !late.is_empty() {
        let message = format!(
            "{}. A late answer is dropped and the call's default applies. A fight tick has \
             {window_ms} ms, plus what is left of a time bank of {} ms for the whole match; \
             act() took longer than {window_ms} ms on {} of {} ticks.",
            late.join("; "),
            clock.time_bank_ms,
            act.over_window,
            act.asked
        );
        add(Severity::Fail, "timing", message);
    } else if act.over_window > 0 {
        let message = format!(
            "act() took over the {window_ms} ms response window {} times in {} ticks (slowest \
             {:.0} ms) and left {bank_ms} of the {} ms time bank. The bank is per match and \
             never refills; once it is gone, every slower tick is missed.",
            act.over_window, act.asked, act.slowest_ms, clock.time_bank_ms
        );
        add(Severity::Warn, "timing", message);
    } else {
        let slowest = reports.iter().map(|(_, r)| r.slowest_ms);
        let slowest = slowest.fold(0.0, f64::max);
        let message = format!("every call answered in time (slowest {slowest:.1} ms)");
        add(Severity::Pass, "timing", message);
    }
    results
}
