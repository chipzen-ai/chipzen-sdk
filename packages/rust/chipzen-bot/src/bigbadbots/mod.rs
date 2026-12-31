//! Big Bad Bots: typed models, rule sets, the bot trait and the checks.
//!
//! A Big Bad Bots match is two stages, gear-up (body shop, auction, fitting)
//! and the fight, and every step asks both seats at once. Implement
//! [`BigBadBotsBot`]: one method per phase, of which only
//! [`act`](BigBadBotsBot::act) is required. Start it as
//! [`BigBadBots`]`(my_bot)` with [`run_bot`](crate::run_bot) or
//! [`run_external_bot`](crate::run_external_bot); that declares the game too.
//!
//! ```
//! use chipzen_bot::bigbadbots::{FightAction, FightState};
//! use chipzen_bot::{Action, BigBadBotsBot};
//!
//! struct MyFighter;
//!
//! impl BigBadBotsBot for MyFighter {
//!     fn act(&mut self, state: &FightState) -> Action {
//!         if state.distance > state.me.strike_range {
//!             Action::act(FightAction::MoveIn)
//!         } else {
//!             Action::act(FightAction::PunchHigh)
//!         }
//!     }
//! }
//! ```
//!
//! | `state.phase` | Method | State |
//! |---|---|---|
//! | `body_shop` | [`choose_body`](BigBadBotsBot::choose_body) | [`BodyShopState`] |
//! | `auction` (per lot) | [`bid`](BigBadBotsBot::bid) | [`AuctionState`] |
//! | `fitting` | [`fit`](BigBadBotsBot::fit) | [`FittingState`] |
//! | `fight` (per tick) | [`act`](BigBadBotsBot::act) | [`FightState`] |
//!
//! The spec is `docs/protocol/BIGBADBOTS-GAME-STATE-PROTOCOL.md` in the
//! chipzen-sdk repo. Section numbers in this module refer to it.

mod bot;
mod config;
mod rules;
mod session;
mod state;
mod validate;
mod wire;

pub use bot::{fallback_action, BigBadBots, BigBadBotsBot, REPEATED_ON_MISS};
pub use config::{verify_seed, BigBadBotsGameConfig, ResponseClock};
pub use rules::{
    published_rule_set, published_rule_set_ids, rule_set_warnings, ArenaRules, DeadlineRules,
    ForfeitRules, GearUpRules, PublishedRuleSet, RoundRules, RuleSet, DEFAULT_TIMEOUT_TIEBREAK,
    RULESETS_URL,
};
pub use state::{
    parse_bigbadbots_turn_request, AuctionState, BigBadBotsTurnState, Body, BodyShopState,
    FightAction, FightClock, FightState, Fighter, FittingState, Part, Side, SoldLot, Winner,
    FIGHT_ACTIONS, GEARUP_ACTIONS, PHASES, STATE_SHAPE,
};
pub use validate::{
    answer_text, call_of, check_answer, check_turn_action, game_config, load_fixtures,
    run_bigbadbots_checks, AnswerCheck, Fixture, Verdict, CALLS,
};
pub use wire::StateParseError;
