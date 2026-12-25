//! Rusher: a Big Bad Bots starter bot.
//!
//! Fast bodies, fast hands. Rusher buys a quick body, bids hard for the parts
//! it wants, then walks straight in, jabs, throws anyone who blocks, and spends
//! its special the first time it can.
//!
//! It is one of the Chipzen platform bots, rewritten as a short, readable
//! starter on the SDK's [`BigBadBotsBot`]. Change the constants at the top to
//! change its taste; change the methods to change how it thinks.
//!
//! How a match runs (`docs/protocol/BIGBADBOTS-GAME-STATE-PROTOCOL.md`):
//!
//! 1. `choose_body`: buy one body from your offer.
//! 2. `bid`: one sealed bid per auction lot.
//! 3. `fit`: put the parts you won into your body's slots.
//! 4. `act`: one fight action per tick, ten ticks a second, until the match ends.
//!
//! Every number this bot plays by (move speeds, ranges, stamina costs) is read
//! from the match's rule set (`state.rules`), so it keeps working when a new
//! rule set changes them. The SDK handles the connection, the timing, and the
//! safe default answer if a decision ever runs late or panics.

use chipzen_bot::bigbadbots::{
    AuctionState, Body, BodyShopState, FightAction, FightState, Fighter, FittingState, Part,
    RuleSet,
};
use chipzen_bot::{Action, BigBadBotsBot};
use serde_json::Value;
use std::collections::BTreeMap;

// ---------------------------------------------------------------------------
// Rusher's taste. These are the knobs: change them and the bot plays differently.
// ---------------------------------------------------------------------------

/// How much Rusher values one point of each attribute when it shops. Speed and
/// power matter most; reach and guard least.
const ATTRIBUTE_WEIGHTS: [(&str, f64); 6] = [
    ("health", 0.8),
    ("power", 1.2),
    ("speed", 1.6),
    ("reach", 0.8),
    ("guard", 0.6),
    ("stamina", 1.0),
];

/// Value per unit of a part's rule effect (`Part::effects`). A stabilizer's
/// `recovery: -1` is one tick less recovery after every move, so it is worth
/// twelve attribute points; the other effects are fractions.
const EFFECT_VALUES: [(&str, f64); 3] = [
    ("regen_mult", 40.0),
    ("block_chip", 40.0),
    ("recovery", -12.0),
];

/// A bonus, in the same points, for the bodies Rusher likes: the quick ones.
const BODY_TASTE: [(&str, f64); 4] = [
    ("wisp", 25.0),
    ("brawler", 25.0),
    ("viper", 15.0),
    ("scrapper", 8.0),
];

/// Rough value of one filled slot, used to compare bodies before any part is won.
const SLOT_VALUE: f64 = 20.0;

/// Rough price of a part, to guess how many slots the leftover credits can fill.
const PART_PRICE_GUESS: f64 = 120.0;

/// How hard it bids: 1.0 spends its fair share of credits on an average part.
/// Rusher overpays.
const BID_TEMPER: f64 = 1.25;

/// What an average part is worth, in attribute points.
const TYPICAL_PART_VALUE: f64 = 20.0;

/// Rusher walks in until it stands within this fraction of its own high-kick
/// reach: "in your face".
const PREFERRED_RANGE: f64 = 0.6;

/// A bonus, in damage points, for the moves Rusher likes.
const MOVE_TASTE: [(&str, f64); 3] = [("punch_high", 1.0), ("throw", 1.5), ("uppercut", 1.0)];

/// Below this stamina Rusher stops starting new attacks and catches its breath.
const STAMINA_FLOOR: f64 = 15.0;

/// The five attacks every body has.
const ATTACKS: [FightAction; 5] = [
    FightAction::PunchHigh,
    FightAction::Uppercut,
    FightAction::KickHigh,
    FightAction::KickLow,
    FightAction::Throw,
];

/// Closes in, jabs, throws blockers, spends its special early.
pub struct Rusher;

impl BigBadBotsBot for Rusher {
    fn choose_body(&mut self, state: &BodyShopState) -> Action {
        let credits = state.me.credits;
        let score = |body: &Body| {
            // More slots are worth more, but only as many as the leftover
            // credits can plausibly fill.
            let affordable = (credits - body.cost) as f64 / PART_PRICE_GUESS;
            weigh(&body.stats, &ATTRIBUTE_WEIGHTS)
                + taste(&BODY_TASTE, &body.id)
                + SLOT_VALUE * affordable.min(body.slots.len() as f64)
        };
        let in_budget = state.offer.iter().filter(|body| body.cost <= credits);
        let choice = best_of(in_budget, |body| Some(score(body)))
            // Nothing affordable: the cheapest is the least bad.
            .or_else(|| state.offer.iter().min_by_key(|body| body.cost));
        // The offer is never empty; an unknown id would buy the cheapest.
        Action::choose_body(choice.map_or("", |body| &body.id))
    }

    fn bid(&mut self, state: &AuctionState) -> Action {
        let rules = Rules::of(&state.rules);
        let credits = state.me.credits;
        if credits <= 0 {
            return Action::bid(0);
        }
        // What does this lot add to the best fitting of the parts already won?
        let slots = rules.slots(state.me.body.as_deref().unwrap_or_default());
        // (The auction names your parts by id; the rule set says what they are.)
        let owned = state.me.owned.iter();
        let mut parts: Vec<Part> = owned
            .filter_map(|id| state.rules.as_ref()?.part(id))
            .collect();
        let before = fitting_value(&slots, &parts);
        parts.push(state.lot.clone());
        let gain = fitting_value(&slots, &parts) - before;
        if gain <= 0.0 {
            return Action::bid(0);
        }
        // Never bid more than the opponent could possibly beat.
        let cap = credits.min(state.opp.credits + 1);
        let lots_left = state.lots_total - state.lot_index;
        if lots_left <= 1 {
            return Action::bid(cap); // last lot: credits are worth nothing after it
        }
        let fair_share = credits as f64 / lots_left as f64;
        let amount = fair_share * (gain / TYPICAL_PART_VALUE) * BID_TEMPER;
        Action::bid((amount as i64).clamp(0, cap))
    }

    fn fit(&mut self, state: &FittingState) -> Action {
        let fitting = best_fitting(&state.slots, &state.owned);
        Action::fit(fitting.into_iter().map(|(slot, part)| (slot, &part.id)))
    }

    /// The fight: one decision per tick.
    fn act(&mut self, state: &FightState) -> Action {
        let rules = Rules::of(&state.rules);
        Action::act(rules.next_move(&state.me, &state.opp, state.distance))
    }
}

// ---------------------------------------------------------------------------
// Gear-up: what a part is worth, and where it goes
// ---------------------------------------------------------------------------

/// `table`'s number for `name`, 0 if it has none.
fn taste(table: &[(&str, f64)], name: &str) -> f64 {
    let entry = table.iter().find(|(key, _)| *key == name);
    entry.map_or(0.0, |(_, value)| *value)
}

fn weigh(values: &BTreeMap<String, f64>, weights: &[(&str, f64)]) -> f64 {
    values.iter().map(|(k, v)| taste(weights, k) * v).sum()
}

/// What one part adds, in attribute points, by Rusher's weights.
fn part_value(part: &Part) -> f64 {
    weigh(&part.bonus, &ATTRIBUTE_WEIGHTS) + weigh(&part.effects, &EFFECT_VALUES)
}

/// The best part for each slot: for each slot type, the most valuable parts of
/// that type, one per slot. Parts worth nothing stay out.
fn best_fitting<'a>(slots: &[String], parts: &'a [Part]) -> Vec<(usize, &'a Part)> {
    let mut ranked: Vec<&Part> = parts.iter().filter(|p| part_value(p) > 0.0).collect();
    ranked.sort_by(|a, b| part_value(b).total_cmp(&part_value(a)));
    let mut fitting = Vec::new();
    for (index, slot) in slots.iter().enumerate() {
        if let Some(found) = ranked.iter().position(|part| part.slot == *slot) {
            fitting.push((index, ranked.remove(found)));
        }
    }
    fitting
}

fn fitting_value(slots: &[String], parts: &[Part]) -> f64 {
    let fitting = best_fitting(slots, parts);
    fitting.iter().map(|(_, part)| part_value(part)).sum()
}

/// The first of the options with the highest score. No score: not an option.
fn best_of<T>(
    options: impl IntoIterator<Item = T>,
    score: impl Fn(&T) -> Option<f64>,
) -> Option<T> {
    let mut best: Option<(T, f64)> = None;
    for option in options {
        let Some(new) = score(&option) else { continue };
        if best.as_ref().map_or(true, |(_, old)| new > *old) {
            best = Some((option, new));
        }
    }
    best.map(|(option, _)| option)
}

// ---------------------------------------------------------------------------
// Reading the rule set, and the fight
// ---------------------------------------------------------------------------

/// The match's full rule-set table, or `null` when there is none: looking
/// anything up in it then finds nothing, and the bot falls back on guesses.
struct Rules<'a>(&'a Value);

impl<'a> Rules<'a> {
    fn of(rules: &'a Option<std::sync::Arc<RuleSet>>) -> Self {
        Rules(rules.as_ref().map_or(&Value::Null, |rules| &rules.params))
    }

    /// A body's slot types, from the rule set's body table.
    fn slots(&self, body: &str) -> Vec<String> {
        let slots = self.0["bodies"][body]["slots"].as_array();
        let names = slots.into_iter().flatten().filter_map(Value::as_str);
        names.map(String::from).collect()
    }

    /// A move's frame data (`moves`, then `specials`).
    fn move_data(&self, id: &str) -> &'a Value {
        let moves = &self.0["moves"][id];
        if moves.is_null() {
            &self.0["specials"][id]
        } else {
            moves
        }
    }

    fn number(&self, id: &str, key: &str, unknown: f64) -> f64 {
        self.move_data(id)[key].as_f64().unwrap_or(unknown)
    }

    /// Ticks from starting a move to its first hit. Unknown counts as slow.
    fn startup(&self, id: &str) -> f64 {
        self.number(id, "startup", 5.0)
    }

    /// A move's listed damage before attributes. Unknown counts as small.
    fn damage(&self, id: &str) -> f64 {
        self.number(id, "damage", 5.0)
    }

    /// How far a move reaches for this fighter. A move either has a fixed
    /// `range` (the throw does) or reaches a multiple of the fighter's
    /// `strike_range`.
    fn reach(&self, id: &str, me: &Fighter) -> f64 {
        let fixed = self.move_data(id)["range"].as_f64();
        fixed.unwrap_or_else(|| self.number(id, "reach", 1.0) * me.strike_range)
    }

    fn can_afford(&self, id: &str, me: &Fighter) -> bool {
        me.stamina >= self.number(id, "stamina", 0.0)
    }

    /// Whether this fighter can start the move now and it reaches.
    fn can_land(&self, id: &str, me: &Fighter, distance: f64) -> bool {
        self.can_afford(id, me) && distance <= self.reach(id, me)
    }

    fn next_move(&self, me: &Fighter, opp: &Fighter, distance: f64) -> FightAction {
        // Busy with a move or stunned: the server ignores any answer.
        if me.phase.is_some() {
            return FightAction::Idle;
        }

        let opp_action = opp.action.as_deref().unwrap_or_default();
        match (opp.phase.as_deref(), opp.frames_left) {
            // 1. The opponent is stuck (recovering, stunned, dazed, or
            //    mid-swing): hit it with the best move that lands before it can
            //    act again.
            (Some(phase @ ("recovery" | "hitstun" | "dazed" | "active")), Some(left))
                if left > 0 =>
            {
                let swinging = phase == "active";
                let mut window = left as f64;
                if swinging {
                    window += self.number(opp_action, "recovery", 0.0);
                }
                if let Some(punish) = self.best_punish(me, distance, window) {
                    return punish;
                }
                // Nothing reaches in time. Mid-swing it may still hit us: guard.
                // Otherwise walk in to be closer for the next chance.
                return match swinging {
                    true => FightAction::Block,
                    false => FightAction::MoveIn,
                };
            }
            // 2. The opponent is winding up a hidden move. Rusher does not wait
            //    to find out what it is: if its fastest move reaches, it
            //    strikes first.
            (Some("startup"), _) => {
                let fastest = best_of(ATTACKS, |attack| {
                    let lands = self.can_land(attack.as_str(), me, distance);
                    lands.then(|| -self.startup(attack.as_str()))
                });
                return fastest.unwrap_or(FightAction::Block);
            }
            _ => {}
        }

        // 3. Both free. Spend the special as soon as it can do something.
        if self.special_is_useful(me, distance) {
            return FightAction::Special;
        }

        // Out of breath: step back and recover instead of swinging.
        if me.stamina < STAMINA_FLOOR {
            return match distance < opp.strike_range {
                true => FightAction::MoveOut,
                false => FightAction::Idle,
            };
        }

        if let Some(attack) = self.best_attack(me, opp_action, distance) {
            return attack;
        }

        // Nothing lands from here: walk in until we are in Rusher's range.
        match distance > PREFERRED_RANGE * self.reach("kick_high", me) {
            true => FightAction::MoveIn,
            false => FightAction::Idle,
        }
    }

    /// Rusher's favourite attack from here: the most damage per tick of wind-up
    /// (fast hands), plus its taste, and a throw against a blocker.
    fn best_attack(&self, me: &Fighter, opp_action: &str, distance: f64) -> Option<FightAction> {
        best_of(ATTACKS, |attack| {
            let id = attack.as_str();
            if !self.can_land(id, me, distance) {
                return None;
            }
            let mut score = self.damage(id) / self.startup(id).max(1.0) + taste(&MOVE_TASTE, id);
            if *attack == FightAction::Throw && opp_action == "block" {
                score += 5.0; // throws go through a block
            }
            Some(score)
        })
    }

    /// The most damaging move that hits before `window` runs out.
    fn best_punish(&self, me: &Fighter, distance: f64, window: f64) -> Option<FightAction> {
        let mut options = ATTACKS.to_vec();
        if self.move_data(&me.special)["kind"] == "strike" && !me.special_used {
            options.push(FightAction::Special);
        }
        best_of(options, |option| {
            let id = match option {
                FightAction::Special => &me.special,
                attack => attack.as_str(),
            };
            let in_time = self.can_land(id, me, distance) && self.startup(id) < window;
            let damage = self.damage(id) + taste(&MOVE_TASTE, id);
            (in_time && damage > 0.0).then_some(damage)
        })
    }

    /// Rusher fires its special early: a striking special as soon as it
    /// reaches, a power-up as soon as it is close. A stance (a long-lasting
    /// utility special, like a counter) is only worth it against a swing, so it
    /// is left alone here.
    fn special_is_useful(&self, me: &Fighter, distance: f64) -> bool {
        let data = self.move_data(&me.special);
        if me.special_used || data.is_null() || !self.can_afford(&me.special, me) {
            return false;
        }
        if data["kind"] == "strike" {
            return distance <= self.reach(&me.special, me);
        }
        let is_stance = self.number(&me.special, "active", 1.0) >= 5.0;
        !is_stance && distance <= me.strike_range * 1.2
    }
}
