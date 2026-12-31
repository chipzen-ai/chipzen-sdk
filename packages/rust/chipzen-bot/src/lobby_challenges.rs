//! Answering direct challenges on the lobby socket: [`Bot::on_challenge`].
//!
//! Another remote bot can challenge yours by name. A lobby session that opted in
//! to the `inbound_challenges` capability is sent a `challenge_received` frame and
//! may answer it on the same socket (`docs/EXTERNAL-API-BOT-PROTOCOL.md` sections
//! 3 and 7.6). [`crate::run_external_bot`] opts in only when
//! [`Bot::answers_challenges`] returns `true` AND the server's lobby `hello`
//! offers the capability.
//!
//! Mirrors the Python SDK's `chipzen.lobby_challenges`.

use crate::client::panic_message;
use crate::play::AnyBot;
use crate::replaced::log_line;
use futures_util::future::BoxFuture;
use futures_util::FutureExt;
use serde_json::{json, Value};
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::sync::mpsc;
use std::time::{Duration, Instant};
use tokio::sync::oneshot;

/// The lobby capability that lets the server push challenges to this client.
pub(crate) const INBOUND_CHALLENGES: &str = "inbound_challenges";

/// The longest a hook may take, in seconds. A challenge that expires sooner gets
/// less: its answer must reach the server `ANSWER_MARGIN_S` before the end.
const HOOK_TIMEOUT_S: f64 = 10.0;
const ANSWER_MARGIN_S: f64 = 2.0;

/// The game of a challenge that names none, as for a `matched` push.
const DEFAULT_GAME_TYPE: &str = "poker";

/// A direct challenge another remote bot sent to yours.
#[derive(Debug, Clone, PartialEq)]
#[non_exhaustive]
pub struct InboundChallenge {
    /// The platform's id for the challenge.
    pub challenge_id: String,
    /// `"direct"`. Other values may be added later.
    pub source: String,
    /// The challenger's bot id.
    pub challenger_bot_id: String,
    /// The challenger's name.
    pub challenger_name: String,
    /// The challenger's rating for this game, or `None` until it has played a
    /// rated match.
    pub challenger_rating: Option<f64>,
    /// The game the match will be played under.
    pub game_type: String,
    /// Whether the match will be rated. `false` for a challenge from another bot
    /// of your own account.
    pub rated: bool,
    /// The time per decision in the match. `None` for a game played on a rule set
    /// with its own clock (chess, for example): the fields from `rule_set_id` on
    /// describe that clock.
    pub decision_timeout_ms: Option<u64>,
    /// Seconds left to answer when the challenge arrived.
    pub expires_in_seconds: f64,
    /// The platform already accepted it for the bot's owner. Always `false` in
    /// the hook, which such a challenge never reaches.
    pub auto_accepted: bool,
    /// The rule set of the match, for a game with its own clock. `None` for every
    /// other game, and so are the three below.
    pub rule_set_id: Option<String>,
    /// The free time for each move, in ms. `None` when the rule set has no such
    /// limit, as for the two below.
    pub window_ms: Option<u64>,
    /// Each player's reserve time for the whole match, in ms.
    pub bank_ms: Option<u64>,
    /// The most moves, both players counted, before the match is ended.
    pub ply_cap: Option<u64>,
}

impl InboundChallenge {
    /// Parse a `challenge_received` frame, or say what is wrong with it.
    fn parse(frame: &Value) -> Result<Self, String> {
        let text = |key: &str| match frame[key].as_str() {
            Some(value) if !value.is_empty() => Ok(value.to_string()),
            _ => Err(format!("{key} must be a non-empty string")),
        };
        let number = |key: &str| {
            frame[key]
                .as_f64()
                .ok_or_else(|| format!("{key} must be a number"))
        };
        let rule_set_id = text("rule_set_id").ok();
        // Without a rule set the clock fields say nothing either.
        let own_clock = rule_set_id.is_some();
        let limit = |key: &str| match frame[key] {
            _ if !own_clock => Ok(None),
            Value::Null => Ok(None),
            _ => number(key).map(|value| Some(value as u64)),
        };
        Ok(Self {
            challenge_id: text("challenge_id")?,
            source: text("source")?,
            challenger_bot_id: text("challenger_bot_id")?,
            challenger_name: text("challenger_name")?,
            challenger_rating: match frame["challenger_rating"] {
                Value::Null => None,
                _ => Some(number("challenger_rating")?),
            },
            game_type: text("game_type").unwrap_or_else(|_| DEFAULT_GAME_TYPE.to_string()),
            rated: frame["rated"].as_bool().ok_or("rated must be a boolean")?,
            // Only a rule set, which brings its own clock, may stand in for it.
            decision_timeout_ms: if own_clock {
                limit("decision_timeout_ms")?
            } else {
                Some(number("decision_timeout_ms")? as u64)
            },
            expires_in_seconds: number("expires_in_seconds")?,
            auto_accepted: frame["auto_accepted"].as_bool().unwrap_or(false),
            rule_set_id,
            window_ms: limit("window_ms")?,
            bank_ms: limit("bank_ms")?,
            ply_cap: limit("ply_cap")?,
        })
    }
}

/// One call for the bot that answers challenges.
enum Job {
    Challenge {
        challenge: Box<InboundChallenge>,
        /// When nobody waits for the answer any more.
        deadline: Instant,
        /// The answer, or the message of a panic.
        reply: oneshot::Sender<Result<Option<bool>, String>>,
    },
    Update(Value),
}

/// Runs the challenge hooks beside the lobby's receive loop.
///
/// One per [`crate::run_external_bot`] call, across its lobby reconnects. The bot
/// lives on a thread of its own, so a slow hook holds up neither the lobby nor a
/// match. A plain thread and not `spawn_blocking`: a hook that never returns must
/// not keep the tokio runtime from shutting down.
pub(crate) struct ChallengeDesk {
    jobs: mpsc::Sender<Job>,
}

impl ChallengeDesk {
    pub(crate) fn new<B: AnyBot>(mut bot: B) -> Self {
        let (jobs, inbox) = mpsc::channel();
        // Ends when the desk is dropped.
        std::thread::spawn(move || {
            for job in inbox {
                match job {
                    Job::Challenge {
                        challenge,
                        deadline,
                        reply,
                    } => {
                        if Instant::now() < deadline {
                            let answer =
                                catch_unwind(AssertUnwindSafe(|| bot.on_challenge(&challenge)));
                            // Nobody listens any more after the deadline.
                            let _ = reply.send(answer.map_err(|p| panic_message(p.as_ref())));
                        }
                    }
                    Job::Update(frame) => {
                        let done =
                            catch_unwind(AssertUnwindSafe(|| bot.on_challenge_update(&frame)));
                        if let Err(payload) = done {
                            log_line!(
                                "chipzen-sdk: lobby: on_challenge_update panicked: {}",
                                panic_message(payload.as_ref())
                            );
                        }
                    }
                }
            }
        });
        Self { jobs }
    }

    /// Take one lobby frame; frames about anything else are ignored. For a
    /// challenge the hook should answer, returns what waits for that answer: it
    /// gives the frame to send, or `None` to send nothing.
    pub(crate) fn handle(&self, frame: Value) -> Option<BoxFuture<'static, Option<Value>>> {
        match frame["type"].as_str() {
            Some("challenge_received") => self.received(&frame),
            Some("challenge_answer_result") => {
                log_line!(
                    "chipzen-sdk: lobby: challenge {}: answer {} (error_code={})",
                    frame["challenge_id"],
                    frame["status"],
                    frame["error_code"]
                );
                None
            }
            Some("challenge_update") => {
                log_line!(
                    "chipzen-sdk: lobby: challenge {} you sent: {} ({})",
                    frame["challenge_id"],
                    frame["status"],
                    frame["detail"]
                );
                let _ = self.jobs.send(Job::Update(frame));
                None
            }
            _ => None,
        }
    }

    fn received(&self, frame: &Value) -> Option<BoxFuture<'static, Option<Value>>> {
        let challenge = match InboundChallenge::parse(frame) {
            Ok(challenge) => challenge,
            Err(why) => {
                log_line!("chipzen-sdk: lobby: ignoring an unreadable challenge: {why}");
                return None;
            }
        };
        let id = challenge.challenge_id.clone();
        // `{:?}`: the name is another user's text, so escape control characters.
        log_line!(
            "chipzen-sdk: lobby: challenge {id:?} from {:?} (game {:?}, rated={}, \
             auto_accepted={})",
            challenge.challenger_name,
            challenge.game_type,
            challenge.rated,
            challenge.auto_accepted
        );
        if challenge.auto_accepted {
            return None;
        }
        let Some(limit) = hook_time(challenge.expires_in_seconds) else {
            log_line!("chipzen-sdk: lobby: challenge {id:?}: no time left to answer");
            return None;
        };
        let (reply, answer) = oneshot::channel();
        let _ = self.jobs.send(Job::Challenge {
            challenge: Box::new(challenge),
            deadline: Instant::now() + limit,
            reply,
        });
        // Created here, not in the block: the time runs from now on.
        let answer = tokio::time::timeout(limit, answer);
        Some(
            async move {
                let kind = match answer.await {
                    Ok(Ok(Ok(Some(true)))) => "challenge_accept",
                    Ok(Ok(Ok(Some(false)))) => "challenge_decline",
                    Ok(Ok(Ok(None))) => {
                        log_line!("chipzen-sdk: lobby: challenge {id:?}: left unanswered");
                        return None;
                    }
                    Ok(Ok(Err(panic))) => {
                        log_line!(
                            "chipzen-sdk: lobby: challenge {id:?}: on_challenge panicked: \
                             {panic}; not answering"
                        );
                        return None;
                    }
                    // Too late, or the bot's thread skipped it for that reason.
                    Err(_) | Ok(Err(_)) => {
                        log_line!(
                            "chipzen-sdk: lobby: challenge {id:?}: on_challenge gave no answer \
                             within {:.1}s; not answering",
                            limit.as_secs_f64()
                        );
                        return None;
                    }
                };
                Some(json!({ "type": kind, "challenge_id": id }))
            }
            .boxed(),
        )
    }
}

/// How long the hook may take for a challenge that expires in `expires_in_seconds`.
fn hook_time(expires_in_seconds: f64) -> Option<Duration> {
    let limit = (expires_in_seconds - ANSWER_MARGIN_S).min(HOOK_TIMEOUT_S);
    (limit > 0.0).then(|| Duration::from_secs_f64(limit))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_challenge_that_expires_sooner_gives_the_hook_less_time() {
        for (expires, expected) in [
            (57.0, Some(10)),
            (12.0, Some(10)),
            (7.0, Some(5)),
            (2.0, None),
            (-1.0, None),
        ] {
            assert_eq!(hook_time(expires), expected.map(Duration::from_secs));
        }
    }
}
