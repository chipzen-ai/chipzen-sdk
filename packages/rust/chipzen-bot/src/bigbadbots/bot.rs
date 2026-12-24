//! The bot trait, and the protocol's default answers.

use super::session::Seat;
use super::state::{
    AuctionState, BigBadBotsTurnState, BodyShopState, FightAction, FightState, FittingState,
    STATE_SHAPE,
};
use crate::error::Error;
use crate::lobby_challenges::InboundChallenge;
use crate::models::Action;
use crate::play::Playable;
use serde_json::Value;

/// The fight actions the server repeats on a missed tick (section 3.5). Any
/// other previous action defaults to `idle`.
pub const REPEATED_ON_MISS: [FightAction; 3] = [
    FightAction::Block,
    FightAction::MoveIn,
    FightAction::MoveOut,
];

/// A Big Bad Bots bot: one method per phase, of which only
/// [`act`](Self::act) is required.
///
/// Every step is simultaneous: both seats are asked at the same moment, and
/// nothing about the opponent's answer reaches you before you answer.
///
/// Start it in its wrapper, [`BigBadBots`]`(my_bot)`, with
/// [`run_bot`](crate::run_bot) or [`run_external_bot`](crate::run_external_bot).
/// That declares `supported_games: ["bigbadbots"]` unless you pass your own
/// list, and plays Big Bad Bots tables only. The trait is separate from
/// [`Bot`](crate::Bot), the one for poker: a type may have both, and the wrapper says which
/// one plays.
///
/// **Timing.** The bot runs on a thread of its own. The SDK waits for an
/// answer until just short of the request's `timeout_ms`; past that it sends
/// the protocol's default for the call ([`fallback_action`]) and says so on
/// stderr. The same default goes out when a method panics (with `safe_mode`)
/// or its answer is malformed: an action of another call, a body or part id of
/// more than 64 characters, more than 64 `fit` entries, or an answer too long
/// to send. The server does not ask again after a malformed answer: in a fight
/// it would play `idle`, and a bot that was blocking would drop its guard. A late method cannot be interrupted:
/// while it is still running, later requests get the default without calling
/// the bot, and the other hooks wait for it.
///
/// **Rule sets.** Every state carries `rules`, the numbers this match is
/// played by. Read them from there and the bot runs unchanged on a new rule
/// set.
pub trait BigBadBotsBot: Send + 'static {
    /// Fight: this tick's action, built with [`Action::act`].
    ///
    /// Called once per tick, many times a second, so keep it fast: inside
    /// `state.clock`'s `window_ms` your time bank is never touched.
    fn act(&mut self, state: &FightState) -> Action;

    /// Body shop: buy one body from `state.offer`, with
    /// [`Action::choose_body`].
    ///
    /// The default buys the first body on the offer, which is also what the
    /// server applies when no answer arrives in time. Legal, not a strategy.
    fn choose_body(&mut self, state: &BodyShopState) -> Action {
        Action::choose_body(&state.offer[0].id)
    }

    /// Auction: one sealed bid on `state.lot`, from `0` to
    /// `state.me.credits`, with [`Action::bid`]. Called once per lot.
    ///
    /// The default bids `0` (pass), as the server does for a missed bid.
    fn bid(&mut self, _state: &AuctionState) -> Action {
        Action::bid(0)
    }

    /// Fitting: put parts from `state.owned` into the slots of `state.slots`,
    /// with [`Action::fit`].
    ///
    /// The default fits each slot, in order, with the first unused owned part
    /// of its type. Legal, not good: it ignores what the parts do. (The
    /// server's default for a missed fitting is the empty fitting.)
    fn fit(&mut self, state: &FittingState) -> Action {
        let mut unused: Vec<_> = state.owned.iter().collect();
        let mut fitting = Vec::new();
        for (index, slot) in state.slots.iter().enumerate() {
            if let Some(found) = unused.iter().position(|part| part.slot == *slot) {
                fitting.push((index, unused.remove(found).id.clone()));
            }
        }
        Action::fit(fitting)
    }

    /// The match starts. The message is as sent; parse its game config with
    /// [`BigBadBotsGameConfig::from_match_start`](super::BigBadBotsGameConfig::from_match_start).
    /// The SDK reads the rule set for `state.rules` by itself.
    fn on_match_start(&mut self, _msg: &Value) {}

    /// See [`Bot::on_round_start`](crate::Bot::on_round_start).
    fn on_round_start(&mut self, _msg: &Value) {}

    /// See [`Bot::on_phase_change`](crate::Bot::on_phase_change).
    fn on_phase_change(&mut self, _msg: &Value) {}

    /// See [`Bot::on_turn_result`](crate::Bot::on_turn_result).
    fn on_turn_result(&mut self, _msg: &Value) {}

    /// See [`Bot::on_round_result`](crate::Bot::on_round_result).
    fn on_round_result(&mut self, _msg: &Value) {}

    /// See [`Bot::on_match_end`](crate::Bot::on_match_end). When the server ended the match without
    /// giving a lost seat back, the value carries `"connection_lost": true`
    /// and no result.
    fn on_match_end(&mut self, _results: &Value) {}

    /// See [`Bot::on_reconnected`](crate::Bot::on_reconnected).
    fn on_reconnected(&mut self, _msg: &Value) {}

    /// See [`Bot::on_decision_latency`](crate::Bot::on_decision_latency).
    fn on_decision_latency(&mut self, _latency_ms: f64) {}

    /// See [`Bot::answers_challenges`](crate::Bot::answers_challenges).
    fn answers_challenges() -> bool
    where
        Self: Sized,
    {
        false
    }

    /// See [`Bot::on_challenge`](crate::Bot::on_challenge).
    fn on_challenge(&mut self, _challenge: &InboundChallenge) -> Option<bool> {
        None
    }

    /// See [`Bot::on_challenge_update`](crate::Bot::on_challenge_update).
    fn on_challenge_update(&mut self, _msg: &Value) {}
}

/// Starts a [`BigBadBotsBot`]: hand `BigBadBots(my_bot)` to
/// [`run_bot`](crate::run_bot), or a factory of it, `|| BigBadBots(MyBot)`, to
/// [`run_external_bot`](crate::run_external_bot).
///
/// ```no_run
/// # use chipzen_bot::bigbadbots::{FightAction, FightState};
/// use chipzen_bot::{run_bot, Action, BigBadBots, BigBadBotsBot, RunBotOptions};
///
/// struct MyFighter;
///
/// impl BigBadBotsBot for MyFighter {
///     fn act(&mut self, _state: &FightState) -> Action {
///         Action::act(FightAction::MoveIn)
///     }
/// }
///
/// # async fn play(url: &str) -> Result<(), chipzen_bot::Error> {
/// run_bot(url, BigBadBots(MyFighter), RunBotOptions::default()).await?;
/// # Ok(())
/// # }
/// ```
#[derive(Debug, Clone, Copy, Default)]
pub struct BigBadBots<B: BigBadBotsBot>(pub B);

impl<B: BigBadBotsBot> Playable for BigBadBots<B> {
    const GAME: Option<&'static str> = Some(STATE_SHAPE);
    type Player = Seat;

    fn sit(self, safe_mode: bool) -> Result<Seat, Error> {
        Seat::new(self.0, safe_mode)
    }

    fn answers_challenges() -> bool {
        B::answers_challenges()
    }

    fn on_challenge(&mut self, challenge: &InboundChallenge) -> Option<bool> {
        self.0.on_challenge(challenge)
    }

    fn on_challenge_update(&mut self, msg: &Value) {
        self.0.on_challenge_update(msg);
    }
}

/// Call the method for this phase.
pub(super) fn ask<B: BigBadBotsBot>(bot: &mut B, state: &BigBadBotsTurnState) -> Action {
    match state {
        BigBadBotsTurnState::BodyShop(state) => bot.choose_body(state),
        BigBadBotsTurnState::Auction(state) => bot.bid(state),
        BigBadBotsTurnState::Fitting(state) => bot.fit(state),
        BigBadBotsTurnState::Fight(state) => bot.act(state),
    }
}

/// The protocol's default answer to a Big Bad Bots `turn_request`: exactly
/// what the server applies to a seat that does not answer in time (section
/// 3.5).
///
/// - `body_shop`: the first body on the offer;
/// - `auction`: a bid of `0`;
/// - `fitting`: the empty fitting;
/// - `fight`: `previous`, this round's previous action, if it is one of
///   [`REPEATED_ON_MISS`], otherwise `idle`.
///
/// Works on the raw message, so it still answers when the payload failed to
/// parse. `None` when no default can be built (an unknown phase, or no
/// readable offer): then send nothing, and the server applies its own.
pub fn fallback_action(request: &Value, previous: Option<FightAction>) -> Option<Action> {
    let state = request.get("state")?;
    match state.get("phase")?.as_str()? {
        "fight" => Some(Action::act(
            previous
                .filter(|action| REPEATED_ON_MISS.contains(action))
                .unwrap_or(FightAction::Idle),
        )),
        "auction" => Some(Action::bid(0)),
        "fitting" => Some(Action::fit(Vec::<(usize, String)>::new())),
        "body_shop" => {
            let first = state.get("offer")?.get(0)?;
            Some(Action::choose_body(first.get("id")?.as_str()?))
        }
        _ => None,
    }
}

/// The longest id, in characters, and the most `fit` entries that today's
/// server takes (section 4.4). An answer it reads goes out as it is, also when
/// it is not legal: the server corrects it.
const MAX_ID: usize = 64;
const MAX_FIT_ENTRIES: usize = 64;

/// A bot message is at most 4096 bytes; a longer one closes the connection.
/// The rest is for the envelope.
const MAX_ANSWER_BYTES: usize = 3900;

/// What is malformed about an answer (section 3.7), as the end of the sentence
/// "the bot returned"; `None` when the server reads it.
///
/// Rust's types rule out the rest: a missing field, a bid that is not a 64-bit
/// integer, a slot that is not a number.
pub(crate) fn malformed(action: &Action, valid_actions: &[String]) -> Option<String> {
    let (name, params) = action.to_wire();
    if !valid_actions.iter().any(|valid| valid == name) {
        return Some(format!("{name}, not one of {}", valid_actions.join(", ")));
    }
    let too_long = |id: &String| id.chars().count() > MAX_ID;
    let wrong = match action {
        Action::ChooseBody(body) if too_long(body) => "a body id",
        Action::Fit(fitting) if fitting.values().any(too_long) => "a part id",
        Action::Fit(fitting) if fitting.len() > MAX_FIT_ENTRIES => {
            return Some(format!("{name} with more than {MAX_FIT_ENTRIES} entries"));
        }
        _ => {
            let bytes = serde_json::json!({ "action": name, "params": params }).to_string();
            return (bytes.len() > MAX_ANSWER_BYTES)
                .then(|| format!("{name} with more than {MAX_ANSWER_BYTES} bytes"));
        }
    };
    Some(format!(
        "{name} with {wrong} of more than {MAX_ID} characters"
    ))
}
