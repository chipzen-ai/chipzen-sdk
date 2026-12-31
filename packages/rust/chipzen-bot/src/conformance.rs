//! Protocol-conformance harness — drives a `Bot` through one canned
//! handshake + hand + match_end against an in-process mock socket and
//! reports per-scenario verdicts.
//!
//! Mirrors the Python (`chipzen.conformance`) and JavaScript
//! (`chipzen-bot` / `runConformanceChecks`) harnesses — same scenario
//! shape, same severity model, same canned exchange — so a clean run
//! in any of the three SDKs means the upload pipeline will accept the
//! bot on protocol grounds. It does NOT mean the bot is good.

use crate::bot::Bot;
use crate::client::{run_session_with, MessageReader, MessageWriter, SessionContext};
use crate::error::Error;
use crate::replaced::ReplacedAnswers;
use async_trait::async_trait;
use serde_json::{json, Value};
use std::sync::{Arc, Mutex};

/// Severity of a single conformance verdict. Same shape as
/// `chipzen_sdk::Severity`; the CLI renders them uniformly.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Severity {
    Pass,
    Warn,
    Fail,
}

/// One conformance scenario's verdict.
#[derive(Debug, Clone)]
pub struct ConformanceCheck {
    pub severity: Severity,
    pub name: String,
    pub message: String,
}

/// Optional knobs for [`run_conformance_checks`].
#[derive(Debug, Clone)]
pub struct RunConformanceOptions {
    /// Per-scenario timeout. Default 10s — well above the platform's
    /// per-action 5-second budget but still bounded for CI use.
    pub timeout: std::time::Duration,
}

impl Default for RunConformanceOptions {
    fn default() -> Self {
        Self {
            timeout: std::time::Duration::from_secs(10),
        }
    }
}

const MATCH_ID: &str = "m_conformance_test";
const VALID_ACTION_KINDS: &[&str] = &["fold", "check", "call", "raise", "all_in"];

// ---------------------------------------------------------------------------
// Mock reader / writer
// ---------------------------------------------------------------------------

struct ScriptedReader {
    messages: Vec<String>,
    index: usize,
}

#[async_trait]
impl MessageReader for ScriptedReader {
    async fn next(&mut self) -> Result<Option<String>, Error> {
        if self.index >= self.messages.len() {
            return Ok(None);
        }
        let msg = self.messages[self.index].clone();
        self.index += 1;
        Ok(Some(msg))
    }
}

#[derive(Clone, Default)]
struct CapturingWriter {
    sent: Arc<Mutex<Vec<String>>>,
}

#[async_trait]
impl MessageWriter for CapturingWriter {
    async fn send(&mut self, payload: String) -> Result<(), Error> {
        self.sent
            .lock()
            .expect("CapturingWriter mutex poisoned")
            .push(payload);
        Ok(())
    }
}

// ---------------------------------------------------------------------------
// Canned scripts
// ---------------------------------------------------------------------------

const FLOP: &[&str] = &["2s", "7d", "Tc"];
const TURN: &[&str] = &["2s", "7d", "Tc", "Kh"];

/// The heads-up hand the scenarios play: seat, action, amount and phase.
const HAND: &[(u8, &str, u64, &str)] = &[
    (0, "post_small_blind", 5, "preflop"),
    (1, "post_big_blind", 10, "preflop"),
    (0, "call", 5, "preflop"),
    (1, "check", 0, "preflop"),
    (1, "check", 0, "flop"),
    (0, "check", 0, "flop"),
    (1, "raise", 10, "turn"),
    (0, "call", 10, "turn"),
];

fn action_history(actions: &[(u8, &str, u64, &str)]) -> Value {
    let entry = |&(seat, action, amount, phase): &(u8, &str, u64, &str)| {
        json!({
            "seat": seat,
            "action": action,
            "amount": amount,
            "phase": phase,
            "is_timeout": false,
        })
    };
    actions.iter().map(entry).collect()
}

fn server_hello() -> Value {
    json!({
        "type": "hello",
        "match_id": MATCH_ID,
        "seq": 1,
        "server_ts": "2026-04-13T14:30:05.123Z",
        "supported_versions": ["1.0"],
        "selected_version": "1.0",
        "server_name": "chipzen",
        "game_type": "nlhe_6max",
        "capabilities": [],
    })
}

fn match_start() -> Value {
    json!({
        "type": "match_start",
        "match_id": MATCH_ID,
        "seq": 2,
        "server_ts": "2026-04-13T14:30:06.000Z",
        "seats": [
            { "seat": 0, "participant_id": "p0", "display_name": "You", "is_self": true },
            { "seat": 1, "participant_id": "p1", "display_name": "Opp", "is_self": false },
        ],
        "game_config": {
            "variant": "nlhe",
            "starting_stack": 1000,
            "small_blind": 5,
            "big_blind": 10,
            "ante": 0,
            "num_players": 2,
        },
        "turn_timeout_ms": 5000,
        "your_seat": 0,
    })
}

fn round_start() -> Value {
    json!({
        "type": "round_start",
        "match_id": MATCH_ID,
        "seq": 3,
        "server_ts": "2026-04-13T14:30:07.000Z",
        "round_id": "r_1",
        "round_number": 1,
        "state": {
            "hand_number": 1,
            "dealer_seat": 0,
            "your_hole_cards": ["Ah", "Kd"],
            "pot": 15,
            "post_blind_stacks": [995, 990],
            "stacks": [1000, 1000],
            "deck_commitment": "",
        },
    })
}

/// One decision of a heads-up hand. You post the small blind on the button and
/// call; the flop is checked to you, and the opponent bets the turn. The same
/// hand as the Python and JavaScript harnesses play.
fn turn_request_n(seq: u64, request_id: &str, street: &str) -> Value {
    let (board, pot, your_stack, opponent_stack, to_call, min_raise, played) = match street {
        "flop" => (FLOP, 20, 990, 990, 0, 10, 5),
        "turn" => (TURN, 30, 990, 980, 10, 20, 7),
        _ => (&[][..], 15, 995, 990, 5, 20, 2),
    };
    let valid_actions = match to_call {
        0 => json!(["check", "raise"]),
        _ => json!(["fold", "call", "raise"]),
    };
    json!({
        "type": "turn_request",
        "match_id": MATCH_ID,
        "seq": seq,
        "server_ts": "2026-04-13T14:30:07.500Z",
        "seat": 0,
        "request_id": request_id,
        "timeout_ms": 5000,
        "turn_duration_ms": 5000,
        "deadline_ts": 1776090612500_u64,
        "valid_actions": valid_actions,
        "state": {
            "hand_number": 1,
            "phase": street,
            "board": board,
            "your_hole_cards": ["Ah", "Kd"],
            "pot": pot,
            "your_stack": your_stack,
            "opponent_stacks": [opponent_stack],
            "to_call": to_call,
            "min_raise": min_raise,
            "max_raise": your_stack,
            "action_history": action_history(&HAND[..played]),
        },
    })
}

fn turn_result(seq: u64, seat: u8, action: &str, amount: u64, pot: u64, stacks: &[i64]) -> Value {
    json!({
        "type": "turn_result",
        "match_id": MATCH_ID,
        "seq": seq,
        "server_ts": "2026-04-13T14:30:08.000Z",
        "seat": seat,
        "details": {
            "action": action,
            "amount": amount,
            "pot": pot,
            "stacks": stacks,
            "is_timeout": false,
        },
    })
}

fn phase_change(seq: u64, phase: &str, board: &[&str]) -> Value {
    json!({
        "type": "phase_change",
        "match_id": MATCH_ID,
        "seq": seq,
        "server_ts": "2026-04-13T14:30:09.000Z",
        "state": { "phase": phase, "board": board },
    })
}

fn round_result(seq: u64, winner: u8, pot: u64, stacks: &[i64], played: Value) -> Value {
    json!({
        "type": "round_result",
        "match_id": MATCH_ID,
        "seq": seq,
        "server_ts": "2026-04-13T14:30:12.000Z",
        "round_id": "r_1",
        "round_number": 1,
        "result": {
            "hand_number": 1,
            "winner_seats": [winner],
            "pot": pot,
            "payouts": [{ "seat": winner, "amount": pot }],
            "showdown": [],
            "action_history": played,
            "stacks": stacks,
            "deck_commitment": "",
            "deck_reveal": null,
        },
    })
}

fn heads_up_end(seq: u64, stacks: &[i64]) -> Value {
    match_end(seq, &["You", "Opp"], 0, 1000, stacks)
}

/// `match_end` after one hand that left `stacks`, as `own_seat` receives it.
fn match_end(
    seq: u64,
    names: &[&str],
    own_seat: usize,
    starting_stack: i64,
    stacks: &[i64],
) -> Value {
    let mut order: Vec<usize> = (0..stacks.len()).collect();
    order.sort_by_key(|&seat| std::cmp::Reverse(stacks[seat]));
    let results: Vec<Value> = (stacks.iter().enumerate())
        .map(|(seat, stack)| {
            let mut result = json!({
                "seat": seat,
                "name": names[seat],
                "net_chips": stack - starting_stack,
                "hands_won": u8::from(seat == order[0]),
                "final_stack": stack,
            });
            if seat == own_seat {
                // A seat's own diagnostics: no other seat's entry has them.
                result["bot_errors"] = json!([]);
                result["decision_latency_samples_ms"] = json!([3.2]);
            }
            result
        })
        .collect();
    let finishing_order: Vec<Value> = (order.iter().enumerate())
        .map(|(i, &seat)| json!({ "place": i + 1, "seat": seat, "name": names[seat] }))
        .collect();
    json!({
        "type": "match_end",
        "match_id": MATCH_ID,
        "seq": seq,
        "server_ts": "2026-04-13T14:35:00.000Z",
        "reason": "complete",
        "results": results,
        "total_hands_played": 1,
        "mode": "elimination",
        "finishing_order": finishing_order,
        "terminal_status": "completed",
    })
}

/// Server-side rejection of a previously-sent `turn_action`. Drives
/// the SDK's safe-fallback retry path. The SDK should respond with a
/// `turn_action` echoing this same `request_id` and a safe action
/// (`check` or `fold`) within `remaining_ms`.
fn action_rejected(seq: u64, request_id: &str) -> Value {
    json!({
        "type": "action_rejected",
        "match_id": MATCH_ID,
        "seq": seq,
        "server_ts": "2026-04-13T14:30:08.000Z",
        "request_id": request_id,
        "reason": "Action 'check' is not valid. Valid actions: ['fold', 'call', 'raise']",
        "message": "Action 'check' is not valid. Valid actions: ['fold', 'call', 'raise']",
        "details": { "valid_actions": ["fold", "call", "raise"] },
        "submitted_action": "check",
        "remaining_ms": 4000,
        "valid_actions": ["fold", "call", "raise"],
    })
}

fn full_match_script() -> Vec<String> {
    [
        server_hello(),
        match_start(),
        round_start(),
        turn_request_n(4, "req_1", "preflop"),
        turn_result(5, 0, "call", 5, 20, &[990, 990]),
        round_result(6, 0, 20, &[1010, 990], action_history(&HAND[..3])),
        heads_up_end(7, &[1010, 990]),
    ]
    .into_iter()
    .map(|v| v.to_string())
    .collect()
}

/// Three turn_requests across preflop/flop/turn — exercises request_id
/// echo on every turn. The original full-match script only checks the
/// first action; a bug where the second-or-later action drops or
/// rewrites the `request_id` would slip through.
fn multi_turn_script() -> Vec<String> {
    [
        server_hello(),
        match_start(),
        round_start(),
        turn_request_n(4, "req_1", "preflop"),
        turn_result(5, 0, "call", 5, 20, &[990, 990]),
        turn_result(6, 1, "check", 0, 20, &[990, 990]),
        phase_change(7, "flop", FLOP),
        turn_result(8, 1, "check", 0, 20, &[990, 990]),
        turn_request_n(9, "req_2", "flop"),
        turn_result(10, 0, "check", 0, 20, &[990, 990]),
        phase_change(11, "turn", TURN),
        turn_result(12, 1, "raise", 10, 30, &[990, 980]),
        turn_request_n(13, "req_3", "turn"),
        turn_result(14, 0, "call", 10, 40, &[980, 980]),
        round_result(15, 0, 40, &[1020, 980], action_history(HAND)),
        heads_up_end(16, &[1020, 980]),
    ]
    .into_iter()
    .map(|v| v.to_string())
    .collect()
}

/// What the server sends after the SDK's retry, a fold.
fn folded(seq: u64) -> Value {
    turn_result(seq, 0, "fold", 0, 15, &[995, 990])
}

fn fold_result(seq: u64) -> Value {
    let played = [HAND[0], HAND[1], (0, "fold", 0, "preflop")];
    round_result(seq, 1, 15, &[995, 1005], action_history(&played))
}

/// One turn_request followed by an action_rejected — exercises the
/// SDK's safe-fallback retry path. The full-match script never
/// delivers an action_rejected, so the SDK's retry path goes untested
/// in conformance even though it's a routine production code path.
fn action_rejected_script() -> Vec<String> {
    [
        server_hello(),
        match_start(),
        round_start(),
        turn_request_n(4, "req_1", "preflop"),
        action_rejected(5, "req_1"),
        folded(6),
        fold_result(7),
        heads_up_end(8, &[995, 1005]),
    ]
    .into_iter()
    .map(|v| v.to_string())
    .collect()
}

/// One turn_request followed by THREE consecutive action_rejected
/// messages. Catches a class of failure where a buggy SDK might enter
/// an infinite response loop or hang waiting for a non-rejection
/// message that never arrives. The SDK should be purely reactive: one
/// safe-fallback `turn_action` per rejection, then exit cleanly on
/// `match_end`.
fn retry_storm_script() -> Vec<String> {
    [
        server_hello(),
        match_start(),
        round_start(),
        turn_request_n(4, "req_1", "preflop"),
        action_rejected(5, "req_1"),
        action_rejected(6, "req_1"),
        action_rejected(7, "req_1"),
        folded(8),
        fold_result(9),
        heads_up_end(10, &[995, 1005]),
    ]
    .into_iter()
    .map(|v| v.to_string())
    .collect()
}

/// A table of three players, where there are two opponents: the messages a real
/// match server sent, up to the first question; then the bot wins the hand. The
/// same question as in the Python and JavaScript `validate` and in the package
/// check's recording.
fn three_players_script() -> Vec<String> {
    [
        server_hello(),
        json!({
            "type": "match_start",
            "match_id": MATCH_ID,
            "seq": 1,
            "server_ts": "2026-12-24T12:00:00.000Z",
            "seats": [
                {
                    "seat": 0,
                    "display_name": "Opponent 1",
                    "participant_id": "p0",
                    "is_self": false
                },
                {
                    "seat": 1,
                    "display_name": "Your bot",
                    "participant_id": "p1",
                    "is_self": true
                },
                {
                    "seat": 2,
                    "display_name": "Opponent 2",
                    "participant_id": "p2",
                    "is_self": false
                }
            ],
            "game_config": {
                "variant": "nlhe",
                "starting_stack": 10000,
                "small_blind": 50,
                "big_blind": 100,
                "ante": 0,
                "num_players": 3
            },
            "turn_timeout_ms": 5000,
            "your_seat": 1
        }),
        json!({
            "type": "round_start",
            "match_id": MATCH_ID,
            "seq": 2,
            "server_ts": "2026-12-24T12:00:00.000Z",
            "round_id": "r_1",
            "round_number": 1,
            "state": {
                "hand_number": 1,
                "dealer_seat": 0,
                "your_hole_cards": [
                    "3h",
                    "Ah"
                ],
                "pot": 150,
                "post_blind_stacks": [
                    10000,
                    9950,
                    9900
                ],
                "stacks": [
                    10000,
                    10000,
                    10000
                ],
                "deck_commitment": "44c27650c938f1807aa706d2384f0edc5d9af98da7c094d04c0f44c6e8f3e4e2"
            }
        }),
        json!({
            "type": "turn_result",
            "match_id": MATCH_ID,
            "seq": 3,
            "server_ts": "2026-12-24T12:00:00.000Z",
            "seat": 0,
            "details": {
                "action": "call",
                "amount": 100,
                "pot": 250,
                "stacks": [
                    9900,
                    9950,
                    9900
                ],
                "is_timeout": false
            }
        }),
        json!({
            "type": "turn_request",
            "match_id": MATCH_ID,
            "seq": 4,
            "server_ts": "2026-12-24T12:00:00.000Z",
            "seat": 1,
            "request_id": "req_three_players",
            "timeout_ms": 5000,
            "turn_duration_ms": 5000,
            "deadline_ts": 1798113605000_u64,
            "valid_actions": [
                "fold",
                "call",
                "raise"
            ],
            "state": {
                "hand_number": 1,
                "phase": "preflop",
                "board": [],
                "your_hole_cards": [
                    "3h",
                    "Ah"
                ],
                "pot": 250,
                "your_stack": 9950,
                "opponent_stacks": [
                    9900,
                    9900
                ],
                "to_call": 50,
                "min_raise": 200,
                "max_raise": 10000,
                "action_history": [
                    {
                        "seat": 1,
                        "action": "post_small_blind",
                        "amount": 50,
                        "phase": "preflop",
                        "is_timeout": false
                    },
                    {
                        "seat": 2,
                        "action": "post_big_blind",
                        "amount": 100,
                        "phase": "preflop",
                        "is_timeout": false
                    },
                    {
                        "seat": 0,
                        "action": "call",
                        "amount": 100,
                        "phase": "preflop",
                        "is_timeout": false
                    }
                ]
            }
        }),
        turn_result(5, 1, "call", 50, 300, &[9900, 9900, 9900]),
        round_result(
            6,
            1,
            300,
            &[9900, 10200, 9900],
            action_history(&[
                (1, "post_small_blind", 50, "preflop"),
                (2, "post_big_blind", 100, "preflop"),
                (0, "call", 100, "preflop"),
                (1, "call", 50, "preflop"),
            ]),
        ),
        match_end(
            7,
            &["Opponent 1", "Your bot", "Opponent 2"],
            1,
            10000,
            &[9900, 10200, 9900],
        ),
    ]
    .into_iter()
    .map(|v| v.to_string())
    .collect()
}

fn ctx() -> SessionContext {
    SessionContext::new(
        MATCH_ID.to_string(),
        Some("conformance".to_string()),
        None,
        "chipzen-sdk-conformance".to_string(),
        "0.0.0".to_string(),
    )
}

// ---------------------------------------------------------------------------
// Scenario evaluation
// ---------------------------------------------------------------------------

#[derive(Debug)]
struct ClassifyResult {
    ok: bool,
    message: String,
}

/// Validate a single payload the bot sent. ok=true with a non-fatal
/// note for messages that aren't `turn_action`; ok=false with a
/// diagnostic for anything malformed.
///
/// `expected_request_id` is the request_id the server sent for the
/// turn this action is responding to. The SDK MUST echo it back so
/// the server can correlate, deduplicate, and route action_rejected
/// retries.
fn classify_turn_action(payload: &str, expected_request_id: &str) -> ClassifyResult {
    let msg: Value = match serde_json::from_str(payload) {
        Ok(v) => v,
        Err(e) => {
            return ClassifyResult {
                ok: false,
                message: format!("sent payload was not valid JSON: {e}"),
            }
        }
    };
    if msg.get("type").and_then(|v| v.as_str()) != Some("turn_action") {
        return ClassifyResult {
            ok: true,
            message: format!(
                "non-action message ({:?}) — ignored",
                msg.get("type").and_then(|v| v.as_str())
            ),
        };
    }
    if msg.get("request_id").and_then(|v| v.as_str()) != Some(expected_request_id) {
        return ClassifyResult {
            ok: false,
            message: format!(
                "turn_action request_id {:?} did not echo the server's {expected_request_id:?} — \
                 the server uses request_id for correlation, idempotency, and \
                 action_rejected retries",
                msg.get("request_id")
            ),
        };
    }
    let action = msg.get("action").and_then(|v| v.as_str()).or_else(|| {
        msg.get("params")
            .and_then(|p| p.get("action"))
            .and_then(|v| v.as_str())
    });
    let Some(action) = action else {
        return ClassifyResult {
            ok: false,
            message: "turn_action missing `action` field".to_string(),
        };
    };
    if !VALID_ACTION_KINDS.contains(&action) {
        return ClassifyResult {
            ok: false,
            message: format!("turn_action action {action:?} is not in the legal set"),
        };
    }
    ClassifyResult {
        ok: true,
        message: format!("sent turn_action: action={action:?}"),
    }
}

/// Filter the captured-send buffer down to parsed `turn_action`
/// payloads. The string form is preserved alongside the parsed value
/// so callers can re-pass the original string to
/// [`classify_turn_action`] without re-serializing.
fn extract_turn_actions(sent: &[String]) -> Vec<(String, Value)> {
    sent.iter()
        .filter_map(|payload| {
            let parsed: Value = serde_json::from_str(payload).ok()?;
            if parsed.get("type").and_then(|t| t.as_str()) == Some("turn_action") {
                Some((payload.clone(), parsed))
            } else {
                None
            }
        })
        .collect()
}

/// Outcome of `drive_session` — either the captured writer if the
/// session completed cleanly, or a `Severity::Fail` diagnostic if the
/// timeout fired, the inner future returned an error, or the bot returned an
/// action that was not on offer (in a match the SDK sends another one instead).
enum DriveOutcome {
    Completed(Vec<String>),
    Failed { fail_message: String },
}

async fn drive_session<B: Bot>(
    bot: &mut B,
    script: Vec<String>,
    timeout: std::time::Duration,
) -> DriveOutcome {
    drive_session_with(bot, script, timeout, ctx()).await
}

async fn drive_session_with<B: Bot>(
    bot: &mut B,
    script: Vec<String>,
    timeout: std::time::Duration,
    context: SessionContext,
) -> DriveOutcome {
    let mut reader = ScriptedReader {
        messages: script,
        index: 0,
    };
    let mut writer = CapturingWriter::default();

    let mut replaced = ReplacedAnswers::new(None, None);
    let mut game_refused = false;
    let session_future = run_session_with(
        &mut reader,
        &mut writer,
        bot,
        &context,
        &mut replaced,
        &mut game_refused,
    );
    let result = tokio::time::timeout(timeout, session_future).await;

    match result {
        Err(_) => DriveOutcome::Failed {
            fail_message: format!(
                "did not complete within {timeout:?} — either decide() is too slow or \
                 the bot is hung waiting on something"
            ),
        },
        Ok(Err(e)) => DriveOutcome::Failed {
            fail_message: format!("session returned {e:?}"),
        },
        Ok(Ok(_match_end)) => {
            if let Some(reason) = replaced.not_offered {
                return DriveOutcome::Failed {
                    fail_message: format!("got an action that is not on offer: {reason}"),
                };
            }
            let sent = writer
                .sent
                .lock()
                .expect("CapturingWriter mutex poisoned")
                .clone();
            DriveOutcome::Completed(sent)
        }
    }
}

async fn run_full_match_scenario<B: Bot>(
    bot: &mut B,
    timeout: std::time::Duration,
) -> ConformanceCheck {
    let name = "connectivity_full_match".to_string();
    let sent = match drive_session(bot, full_match_script(), timeout).await {
        DriveOutcome::Failed { fail_message } => {
            return ConformanceCheck {
                severity: Severity::Fail,
                name,
                message: format!("full-match scenario {fail_message}"),
            }
        }
        DriveOutcome::Completed(sent) => sent,
    };

    if sent.is_empty() {
        return ConformanceCheck {
            severity: Severity::Fail,
            name,
            message: "bot did not send any messages during the canned exchange — at minimum \
                     the client should have sent authenticate / hello / turn_action"
                .to_string(),
        };
    }

    let turn_actions = extract_turn_actions(&sent);
    if turn_actions.is_empty() {
        return ConformanceCheck {
            severity: Severity::Fail,
            name,
            message: "bot completed the exchange but never sent a turn_action — decide() may \
                     have returned an unexpected value or the SDK's runner hit a fallback path"
                .to_string(),
        };
    }

    let (raw, _) = &turn_actions[0];
    let verdict = classify_turn_action(raw, "req_1");
    if !verdict.ok {
        return ConformanceCheck {
            severity: Severity::Fail,
            name,
            message: verdict.message,
        };
    }
    ConformanceCheck {
        severity: Severity::Pass,
        name,
        message: format!(
            "completed handshake + 1 hand + match_end; {}",
            verdict.message
        ),
    }
}

/// Drive three turn_requests and verify request_id is echoed correctly
/// on each. The full-match scenario only checks the first action; a
/// bug where the second-or-later action drops or rewrites the
/// `request_id` would slip through.
async fn run_multi_turn_scenario<B: Bot>(
    bot: &mut B,
    timeout: std::time::Duration,
) -> ConformanceCheck {
    let name = "multi_turn_request_id_echo".to_string();
    let sent = match drive_session(bot, multi_turn_script(), timeout).await {
        DriveOutcome::Failed { fail_message } => {
            return ConformanceCheck {
                severity: Severity::Fail,
                name,
                message: format!("multi-turn scenario {fail_message}"),
            }
        }
        DriveOutcome::Completed(sent) => sent,
    };

    let turn_actions = extract_turn_actions(&sent);
    let expected_ids = ["req_1", "req_2", "req_3"];

    if turn_actions.len() < expected_ids.len() {
        return ConformanceCheck {
            severity: Severity::Fail,
            name,
            message: format!(
                "expected {} turn_actions across preflop/flop/turn, saw only {} — \
                 bot stopped responding partway through the hand",
                expected_ids.len(),
                turn_actions.len(),
            ),
        };
    }

    for (i, expected_id) in expected_ids.iter().enumerate() {
        let (raw, _) = &turn_actions[i];
        let verdict = classify_turn_action(raw, expected_id);
        if !verdict.ok {
            return ConformanceCheck {
                severity: Severity::Fail,
                name,
                message: format!("turn {} of 3 failed: {}", i + 1, verdict.message),
            };
        }
    }

    ConformanceCheck {
        severity: Severity::Pass,
        name,
        message: format!(
            "all {} turn_actions echoed request_id correctly across preflop/flop/turn",
            expected_ids.len()
        ),
    }
}

/// Drive a turn_request followed by an action_rejected and verify the
/// SDK retries safely. On rejection the SDK should send a second
/// `turn_action` echoing the same `request_id` and using a safe
/// action (`check` or `fold`).
async fn run_action_rejected_scenario<B: Bot>(
    bot: &mut B,
    timeout: std::time::Duration,
) -> ConformanceCheck {
    let name = "action_rejected_recovery".to_string();
    let sent = match drive_session(bot, action_rejected_script(), timeout).await {
        DriveOutcome::Failed { fail_message } => {
            return ConformanceCheck {
                severity: Severity::Fail,
                name,
                message: format!("action_rejected scenario {fail_message}"),
            }
        }
        DriveOutcome::Completed(sent) => sent,
    };

    let turn_actions = extract_turn_actions(&sent);
    if turn_actions.len() < 2 {
        return ConformanceCheck {
            severity: Severity::Fail,
            name,
            message: format!(
                "expected 2 turn_actions (initial + safe-fallback retry), saw {}; \
                 the SDK did not respond to the action_rejected message",
                turn_actions.len()
            ),
        };
    }

    let (_, retry) = &turn_actions[1];
    let retry_request_id = retry
        .get("request_id")
        .and_then(|v| v.as_str())
        .unwrap_or("");
    if retry_request_id != "req_1" {
        return ConformanceCheck {
            severity: Severity::Fail,
            name,
            message: format!(
                "safe-fallback retry used request_id {retry_request_id:?} instead of \
                 the original \"req_1\" — server-side correlation will fail"
            ),
        };
    }

    let retry_action = retry.get("action").and_then(|v| v.as_str()).or_else(|| {
        retry
            .get("params")
            .and_then(|p| p.get("action"))
            .and_then(|v| v.as_str())
    });
    let Some(action) = retry_action else {
        return ConformanceCheck {
            severity: Severity::Fail,
            name,
            message: "safe-fallback retry was missing the `action` field".to_string(),
        };
    };
    if action != "check" && action != "fold" {
        return ConformanceCheck {
            severity: Severity::Fail,
            name,
            message: format!(
                "safe-fallback retry sent action {action:?}; expected \"check\" or \"fold\" \
                 (the only universally-safe actions when valid_actions is unknown)"
            ),
        };
    }

    ConformanceCheck {
        severity: Severity::Pass,
        name,
        message: format!(
            "action_rejected handled cleanly: original action sent, retry sent {action:?} \
             with original request_id"
        ),
    }
}

/// Drive a turn_request followed by THREE action_rejected messages
/// back-to-back. Catches a class of failure where a buggy SDK might
/// hang after the first rejection or enter an infinite send loop. The
/// SDK should respond reactively (one safe-fallback per rejection)
/// and exit cleanly when match_end arrives.
async fn run_retry_storm_scenario<B: Bot>(
    bot: &mut B,
    timeout: std::time::Duration,
) -> ConformanceCheck {
    let name = "retry_storm_bounded".to_string();
    let sent = match drive_session(bot, retry_storm_script(), timeout).await {
        DriveOutcome::Failed { fail_message } => {
            return ConformanceCheck {
                severity: Severity::Fail,
                name,
                message: format!("retry-storm scenario {fail_message}"),
            }
        }
        DriveOutcome::Completed(sent) => sent,
    };

    let turn_actions = extract_turn_actions(&sent);
    // Expected: 1 initial + 3 retries = 4 turn_actions total. The SDK
    // is reactive: each action_rejected provokes exactly one retry.
    let expected_count = 4;
    if turn_actions.len() != expected_count {
        let severity = if turn_actions.len() < expected_count {
            Severity::Fail
        } else {
            Severity::Warn
        };
        return ConformanceCheck {
            severity,
            name,
            message: format!(
                "expected {expected_count} turn_actions (1 initial + 3 retries) under \
                 retry storm, saw {} — the SDK's retry behavior may be unbounded or \
                 may have stopped responding",
                turn_actions.len()
            ),
        };
    }

    ConformanceCheck {
        severity: Severity::Pass,
        name,
        message: format!(
            "SDK responded to all 3 action_rejected messages with safe-fallback retries \
             ({expected_count} turn_actions total) and exited cleanly on match_end"
        ),
    }
}

/// Ask one question at a table of three players. Unlike the other scenarios this
/// one fails a bot whose `decide()` panics, which is what a bot written for one
/// opponent does here. In a match the SDK would fold in its place.
async fn run_three_players_scenario<B: Bot>(
    bot: &mut B,
    timeout: std::time::Duration,
) -> ConformanceCheck {
    let name = "three_player_table".to_string();
    let mut context = ctx();
    context.safe_mode = false;
    let driven = drive_session_with(bot, three_players_script(), timeout, context).await;
    let verdict = match driven {
        DriveOutcome::Failed { fail_message } => Err(fail_message),
        DriveOutcome::Completed(sent) => match extract_turn_actions(&sent).first() {
            None => Err("the bot sent no turn_action".to_string()),
            Some((raw, _)) => {
                let verdict = classify_turn_action(raw, "req_three_players");
                if verdict.ok {
                    Ok(verdict.message)
                } else {
                    Err(verdict.message)
                }
            }
        },
    };
    let (severity, message) = match verdict {
        Ok(message) => (Severity::Pass, message),
        Err(message) => (Severity::Fail, message),
    };
    ConformanceCheck {
        severity,
        name,
        message: format!("with two opponents: {message}"),
    }
}

// ---------------------------------------------------------------------------
// Public entry
// ---------------------------------------------------------------------------

/// The set of conformance scenario names registered with
/// [`run_conformance_checks`]. Listed in the order they're executed.
/// Useful for downstream tooling that wants to enumerate scenarios
/// without parsing CLI output.
pub const SCENARIO_NAMES: &[&str] = &[
    "connectivity_full_match",
    "multi_turn_request_id_echo",
    "action_rejected_recovery",
    "retry_storm_bounded",
    "three_player_table",
];

/// Drive `bot` through every conformance scenario and return per-check
/// verdicts. The bot instance is consumed (passed by value) — matches
/// the production usage shape where `run_bot` also takes ownership.
///
/// A bot that returns an action that is not in `valid_actions` fails the
/// scenario. Raise amounts are not checked.
///
/// Note on hung bots: the timeout uses `tokio::time::timeout` which
/// cancels at await points inside the session loop. A bot whose
/// `decide()` synchronously busy-loops (or calls a long-blocking
/// non-async function) starves the tokio runtime task and prevents
/// the timeout from firing on time. The Python SDK has a daemon-thread
/// hard watchdog for this; the Rust equivalent (running decide in
/// `tokio::task::spawn_blocking`) is more invasive and deferred to a
/// follow-up. Bots that block their task will hang the harness.
pub async fn run_conformance_checks<B>(
    mut bot: B,
    options: RunConformanceOptions,
) -> Vec<ConformanceCheck>
where
    // The compiler shows the next line when the type is no poker bot.
    B: Bot, // poker only; Big Bad Bots has `run_bigbadbots_checks`
{
    vec![
        run_full_match_scenario(&mut bot, options.timeout).await,
        run_multi_turn_scenario(&mut bot, options.timeout).await,
        run_action_rejected_scenario(&mut bot, options.timeout).await,
        run_retry_storm_scenario(&mut bot, options.timeout).await,
        run_three_players_scenario(&mut bot, options.timeout).await,
    ]
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::BTreeSet;

    /// The first JSON example in `document` under the first heading that has
    /// `heading` in it. `None` in the published crate, which has no documents.
    fn example(document: &str, heading: &str) -> Option<Value> {
        let crate_folder = env!("CARGO_MANIFEST_DIR");
        if !std::path::Path::new(&format!("{crate_folder}/../starters/rust")).exists() {
            return None; // not in the repo
        }
        let path = format!("{crate_folder}/../../../docs/protocol/{document}");
        let text = std::fs::read_to_string(&path).unwrap_or_else(|e| panic!("{path}: {e}"));
        let section = text
            .split("\n### ")
            .find(|section| section.lines().next().unwrap().contains(heading))
            .unwrap_or_else(|| panic!("{document} has no heading with {heading}"));
        let (_, fenced) = section.split_once("```json\n").unwrap();
        Some(serde_json::from_str(fenced.split_once("\n```").unwrap().0).unwrap())
    }

    fn keys(value: &Value) -> BTreeSet<&str> {
        value
            .as_object()
            .unwrap()
            .keys()
            .map(String::as_str)
            .collect()
    }

    /// A bot that reads a field where only the checks have it passes and then
    /// misplays in a match.
    #[test]
    fn the_canned_messages_have_the_fields_of_the_protocol_documents() {
        let scripts = [
            full_match_script(),
            multi_turn_script(),
            action_rejected_script(),
            retry_storm_script(),
            three_players_script(),
        ];
        for text in scripts.iter().flatten() {
            let message: Value = serde_json::from_str(text).unwrap();
            let kind = message["type"].as_str().unwrap();
            let Some(documented) = example("TRANSPORT-PROTOCOL.md", &format!(" `{kind}`")) else {
                return;
            };
            assert_eq!(keys(&message), keys(&documented), "{kind}");

            let field = match kind {
                "match_start" => "game_config",
                "round_start" | "turn_request" | "phase_change" => "state",
                "turn_result" => "details",
                "round_result" => "result",
                "match_end" => {
                    // The document shows the frame of seat 1.
                    for result in message["results"].as_array().unwrap() {
                        let own = usize::from(result["name"].as_str().unwrap().starts_with("You"));
                        assert_eq!(keys(result), keys(&documented["results"][own]));
                    }
                    continue;
                }
                _ => continue,
            };
            let heading = format!("(`{kind}.{field}`)");
            let documented = example("POKER-GAME-STATE-PROTOCOL.md", &heading).unwrap();
            assert_eq!(keys(&message[field]), keys(&documented), "{heading}");
        }
    }

    #[test]
    fn who_acted_is_on_the_message_and_not_in_its_details() {
        let scripts = [multi_turn_script(), three_players_script()];
        for text in scripts.iter().flatten() {
            let message: Value = serde_json::from_str(text).unwrap();
            if message["type"] == "turn_result" {
                assert!(message["seat"].is_u64());
                assert!(message["details"].get("seat").is_none());
            }
        }
    }

    #[test]
    fn the_seats_have_the_same_names_at_the_end_of_the_match() {
        for script in [full_match_script(), three_players_script()] {
            let first: Value = serde_json::from_str(&script[1]).unwrap();
            let last: Value = serde_json::from_str(script.last().unwrap()).unwrap();
            let names = |list: &Value, key: &str| -> Vec<Value> {
                let list = list.as_array().unwrap();
                list.iter().map(|seat| seat[key].clone()).collect()
            };
            assert_eq!(
                names(&first["seats"], "display_name"),
                names(&last["results"], "name")
            );
        }
    }
}
