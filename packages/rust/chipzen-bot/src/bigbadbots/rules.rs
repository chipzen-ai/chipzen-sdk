//! Rule sets: `state.rules`, and the published rule sets the SDK bundles.
//!
//! Every match is played under exactly one **rule set**, the named set of
//! numbers the game runs on. `match_start.game_config` names it and carries
//! its full table. A balance patch is a new rule set with new numbers, so a bot
//! that reads its numbers from the rule set keeps working unchanged.
//!
//! **The server's numbers always win.** The bundled files are a reference; the
//! SDK never plays a bundled value in place of one `match_start` sent.

use super::config::BigBadBotsGameConfig;
use super::state::Part;
use super::wire::{Object, StateParseError};
use serde_json::Value;
use std::sync::OnceLock;

type Result<T> = std::result::Result<T, StateParseError>;

/// Where the rule-set spec lives: the id scheme, the lifecycle, the changelog.
pub const RULESETS_URL: &str =
    "https://github.com/chipzen-ai/chipzen-sdk/blob/main/docs/RULESETS.md";

/// `rounds.timeout_tiebreak` when a rule set leaves it out (`bigbadbots-1.0`):
/// at the tick limit the higher share of max HP wins (section 6.2).
pub const DEFAULT_TIMEOUT_TIEBREAK: &str = "hp_pct";

/// The published rule sets: copies of the Python package's files (a test
/// compares them).
const BUNDLED: [&str; 4] = [
    include_str!("../data/bigbadbots/rulesets/bigbadbots-1.0.json"),
    include_str!("../data/bigbadbots/rulesets/bigbadbots-1.1.json"),
    include_str!("../data/bigbadbots/rulesets/bigbadbots-1.2.json"),
    include_str!("../data/bigbadbots/rulesets/bigbadbots-1.3.json"),
];

/// `rule_set.gearup`: the budget and the size of the shop and the auction.
#[derive(Debug, Clone, PartialEq)]
#[non_exhaustive]
pub struct GearUpRules {
    /// Credits each seat starts with, for the body and the auction.
    pub budget: i64,
    /// How many bodies each seat is offered.
    pub body_offer_size: i64,
    /// How many parts the auction sells.
    pub auction_lots: i64,
}

/// `rule_set.arena`: the one-dimensional arena.
#[derive(Debug, Clone, PartialEq)]
#[non_exhaustive]
pub struct ArenaRules {
    /// Distance between the walls, in arena units.
    pub width: f64,
    /// Each seat's start position, by seat.
    pub start_x: Vec<f64>,
    /// The most the start positions shift each round.
    pub start_jitter: f64,
    /// The fighters never stand closer than this.
    pub min_separation: f64,
}

/// `rule_set.rounds`: ticks, round length and how a match is won.
#[derive(Debug, Clone, PartialEq)]
#[non_exhaustive]
pub struct RoundRules {
    pub ticks_per_second: i64,
    /// The most ticks a round lasts.
    pub round_ticks: i64,
    /// Round wins that take the match.
    pub rounds_to_win: i64,
    /// The most rounds a match plays, drawn rounds included.
    pub max_rounds: i64,
    /// Who wins a round that reaches `round_ticks`: `"hp_pct"` (the higher
    /// share of max HP; also what a rule set without the key plays) or
    /// `"damage"` (more damage dealt this round).
    pub timeout_tiebreak: String,
    /// Closing walls (`None` when the rule set has none): ticks with no damage
    /// before the walls start to close.
    pub stall_close_after: Option<i64>,
    /// How far each wall moves in per tick while closing.
    pub stall_close_rate: Option<f64>,
    /// The walls stop closing this far apart.
    pub stall_min_width: Option<f64>,
}

impl RoundRules {
    /// Whether the walls close in on a stalled round (section 6.2).
    pub fn closing_walls(&self) -> bool {
        self.stall_close_after.is_some()
    }
}

/// `rule_set.forfeit`: disconnects and forfeits (section 3.9).
#[derive(Debug, Clone, PartialEq)]
#[non_exhaustive]
pub struct ForfeitRules {
    /// Seconds of missed ticks before a seat forfeits the round.
    pub grace_seconds: f64,
    /// Forfeited rounds that forfeit the match.
    pub rounds_for_match: i64,
}

/// `rule_set.deadline`: missed and late answers (section 3.5).
///
/// **Not the clock of a platform match.** `game_config.response_clock`
/// overrides `deadline_ms` and `time_bank_ms` (section 3.4). Read a fight
/// request's time from [`FightState::clock`](super::FightState::clock) and
/// [`time_left_ms`](super::FightState::time_left_ms).
#[derive(Debug, Clone, PartialEq)]
#[non_exhaustive]
pub struct DeadlineRules {
    pub deadline_ms: i64,
    pub time_bank_ms: i64,
    /// What the server plays on a missed tick.
    pub default_action_policy: String,
    /// What happens to an answer that arrives too late.
    pub late_answer: String,
    /// Whether missed ticks count toward the disconnect forfeit.
    pub miss_counts_toward_forfeit: bool,
}

/// The rule set a match is played under, as `match_start` sent it.
///
/// The sections every bot needs are typed. Every section, including the
/// bodies, parts, moves and specials, is in `params`:
/// `rules.params["moves"]["throw"]["startup"].as_i64()`.
#[derive(Debug, Clone, PartialEq)]
#[non_exhaustive]
pub struct RuleSet {
    /// `game_config.rule_set_id`, e.g. `"bigbadbots-1.3"`.
    pub id: String,
    /// The full parameter table, `game_config.rule_set`.
    pub params: Value,
    pub gearup: GearUpRules,
    pub arena: ArenaRules,
    pub rounds: RoundRules,
    pub forfeit: ForfeitRules,
    pub deadline: DeadlineRules,
}

impl RuleSet {
    /// Build from a `rule_set_id` and its parameter table.
    ///
    /// # Errors
    ///
    /// One of the typed sections is missing, or one of its keys is missing or
    /// mistyped.
    pub fn from_rule_set(rule_set_id: &str, rule_set: &Value) -> Result<Self> {
        let table = Object::new(rule_set, "rule_set")?;
        let gearup = table.object("gearup")?;
        let arena = table.object("arena")?;
        let rounds = table.object("rounds")?;
        let forfeit = table.object("forfeit")?;
        let deadline = table.object("deadline")?;
        let opt_number = |key: &str| match rounds.has(key) {
            true => rounds.number(key).map(Some),
            false => Ok(None),
        };
        Ok(Self {
            id: rule_set_id.to_string(),
            params: rule_set.clone(),
            gearup: GearUpRules {
                budget: gearup.int("budget")?,
                body_offer_size: gearup.int("body_offer_size")?,
                auction_lots: gearup.int("auction_lots")?,
            },
            arena: ArenaRules {
                width: arena.number("width")?,
                start_x: arena.numbers("start_x")?,
                start_jitter: arena.number("start_jitter")?,
                min_separation: arena.number("min_separation")?,
            },
            rounds: RoundRules {
                ticks_per_second: rounds.int("ticks_per_second")?,
                round_ticks: rounds.int("round_ticks")?,
                rounds_to_win: rounds.int("rounds_to_win")?,
                max_rounds: rounds.int("max_rounds")?,
                timeout_tiebreak: match rounds.has("timeout_tiebreak") {
                    true => rounds.string("timeout_tiebreak")?,
                    false => DEFAULT_TIMEOUT_TIEBREAK.to_string(),
                },
                stall_close_after: match rounds.has("stall_close_after") {
                    true => Some(rounds.int("stall_close_after")?),
                    false => None,
                },
                stall_close_rate: opt_number("stall_close_rate")?,
                stall_min_width: opt_number("stall_min_width")?,
            },
            forfeit: ForfeitRules {
                grace_seconds: forfeit.number("grace_seconds")?,
                rounds_for_match: forfeit.int("rounds_for_match")?,
            },
            deadline: DeadlineRules {
                deadline_ms: deadline.int("deadline_ms")?,
                time_bank_ms: deadline.int("time_bank_ms")?,
                default_action_policy: deadline.string("default_action_policy")?,
                late_answer: deadline.string("late_answer")?,
                miss_counts_toward_forfeit: deadline.boolean("miss_counts_toward_forfeit")?,
            },
        })
    }

    /// Build from a parsed `match_start.game_config`.
    ///
    /// # Errors
    ///
    /// As [`from_rule_set`](Self::from_rule_set).
    pub fn from_game_config(config: &BigBadBotsGameConfig) -> Result<Self> {
        Self::from_rule_set(&config.rule_set_id, &config.rule_set)
    }

    /// A part by id, from the table's `parts` section; `None` if it is not
    /// there. An auction request names the parts you own by id only
    /// (`state.me.owned`), and this is what they are.
    pub fn part(&self, id: &str) -> Option<Part> {
        Part::from_table(id, self.params.get("parts")?.get(id)?)
    }

    /// This rule set's bundled entry, or `None` for an id this release lacks.
    pub fn published(&self) -> Option<&'static PublishedRuleSet> {
        published_rule_set(&self.id)
    }
}

/// A released rule set as published in `docs/RULESETS.md`, bundled with the SDK.
#[derive(Debug, Clone, PartialEq)]
#[non_exhaustive]
pub struct PublishedRuleSet {
    pub id: String,
    /// Its lifecycle state when this SDK release was cut: `"preview"`,
    /// `"live"`, `"deprecated"` or `"retired"`. The platform's can be newer.
    pub state: String,
    /// The engine release it was frozen with.
    pub engine: String,
    /// The date it was frozen, `YYYY-MM-DD` (UTC).
    pub frozen_on: String,
    /// The sha256 of its canonical content, as published.
    pub sha256: String,
    /// The sections of its table whose numbers are published. The full table
    /// always comes with `match_start`.
    pub sections: Value,
}

fn bundled() -> &'static [PublishedRuleSet] {
    static ENTRIES: OnceLock<Vec<PublishedRuleSet>> = OnceLock::new();
    ENTRIES.get_or_init(|| {
        let read = |text: &str| -> Result<PublishedRuleSet> {
            let data: Value = serde_json::from_str(text)
                .map_err(|error| StateParseError(format!("rule set file: {error}")))?;
            let file = Object::new(&data, "rule set file")?;
            file.object("rule_set")?;
            Ok(PublishedRuleSet {
                id: file.string("rule_set_id")?,
                state: file.string("state")?,
                engine: file.string("engine")?,
                frozen_on: file.string("frozen_on")?,
                sha256: file.string("sha256")?,
                sections: file.value("rule_set")?.clone(),
            })
        };
        let mut entries: Vec<_> = BUNDLED
            .iter()
            .map(|text| read(text).expect("the bundled rule sets are well formed"))
            .collect();
        entries.sort_by(|a, b| a.id.cmp(&b.id));
        entries
    })
}

/// The ids of every published rule set this SDK release bundles, sorted.
pub fn published_rule_set_ids() -> Vec<&'static str> {
    bundled().iter().map(|entry| entry.id.as_str()).collect()
}

/// A released rule set's published numbers, from the files in the SDK.
///
/// `None` for an id this release does not know: a rule set released after it,
/// or a local or test id. Never a substitute for what `match_start` sends.
pub fn published_rule_set(rule_set_id: &str) -> Option<&'static PublishedRuleSet> {
    bundled().iter().find(|entry| entry.id == rule_set_id)
}

/// Equal as JSON numbers go: `12` and `12.0` are the same value.
fn same(a: &Value, b: &Value) -> bool {
    match (a, b) {
        (Value::Number(x), Value::Number(y)) => x == y || x.as_f64() == y.as_f64(),
        (Value::Array(x), Value::Array(y)) => {
            x.len() == y.len() && x.iter().zip(y).all(|(x, y)| same(x, y))
        }
        (Value::Object(x), Value::Object(y)) => {
            x.len() == y.len()
                && x.iter()
                    .all(|(key, x)| y.get(key).is_some_and(|y| same(x, y)))
        }
        _ => a == b,
    }
}

fn differences(published: &Value, played: &Value, path: &str, found: &mut Vec<String>) {
    let Value::Object(entries) = published else {
        if !same(published, played) {
            found.push(format!("{path} is {played} (published: {published})"));
        }
        return;
    };
    for (key, value) in entries {
        let path = format!("{path}.{key}");
        match played.get(key) {
            Some(played) => differences(value, played, &path, found),
            None => found.push(format!("{path} is missing (published: {value})")),
        }
    }
}

/// What a bot should be warned about in the rule set `match_start` sent: an id
/// this release does not know, or a value that differs from the published one.
///
/// Either way the bot plays on what `match_start` sent, and nothing is
/// substituted. A session writes these to stderr. Empty when all is well.
pub fn rule_set_warnings(rules: &RuleSet) -> Vec<String> {
    let id = &rules.id;
    let Some(published) = rules.published() else {
        return vec![format!(
            "rule set {id:?} is not one this SDK release knows (it knows: {}); playing on the \
             values match_start sent. Upgrade chipzen-bot for its published numbers, and see \
             {RULESETS_URL}",
            published_rule_set_ids().join(", ")
        )];
    };
    let mut found = Vec::new();
    differences(&published.sections, &rules.params, "rule_set", &mut found);
    found
        .into_iter()
        .map(|difference| {
            format!("rule set {id:?}: match_start's {difference}; playing on match_start's value")
        })
        .collect()
}
