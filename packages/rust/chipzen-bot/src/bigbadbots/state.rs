//! Typed models of the Big Bad Bots `turn_request` (section 4.3).
//!
//! The parsers are strict on purpose: a bot that declares `bigbadbots` asserts
//! it implements this dialect, and the spec marks every field below required.
//! So a missing or mistyped field is a [`StateParseError`], not a silent
//! default. Keys this release does not know are ignored.

use super::config::{BigBadBotsGameConfig, ResponseClock};
use super::rules::RuleSet;
use super::wire::{Object, StateParseError};
use serde::Serialize;
use serde_json::Value;
use std::collections::BTreeMap;
use std::sync::{Arc, Mutex};
use std::time::Instant;

type Result<T> = std::result::Result<T, StateParseError>;

/// The `game.state_shape`, `game_type` and `variant` of a Big Bad Bots table.
pub const STATE_SHAPE: &str = "bigbadbots";

/// The gear-up calls; each is also its answer's `action` string.
pub const GEARUP_ACTIONS: [&str; 3] = ["choose_body", "bid", "fit"];

/// The four `state.phase` strings, in match order.
pub const PHASES: [&str; 4] = ["body_shop", "auction", "fitting", "fight"];

/// One of the ten fight actions, for [`Action::act`](crate::Action::act).
///
/// Every one is in every fight request's `valid_actions`. Whether it can be
/// performed now is decided when the tick resolves: one the fighter cannot
/// perform plays as `idle`, or changes nothing while it is busy.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
#[non_exhaustive]
pub enum FightAction {
    Idle,
    MoveIn,
    MoveOut,
    Block,
    PunchHigh,
    Uppercut,
    KickHigh,
    KickLow,
    Throw,
    /// The body's own special move (`me.special`), once a round.
    Special,
}

/// The ten fight actions, in the protocol's order.
pub const FIGHT_ACTIONS: [FightAction; 10] = [
    FightAction::Idle,
    FightAction::MoveIn,
    FightAction::MoveOut,
    FightAction::Block,
    FightAction::PunchHigh,
    FightAction::Uppercut,
    FightAction::KickHigh,
    FightAction::KickLow,
    FightAction::Throw,
    FightAction::Special,
];

impl FightAction {
    /// The wire string, e.g. `"move_in"`.
    pub fn as_str(&self) -> &'static str {
        match self {
            FightAction::Idle => "idle",
            FightAction::MoveIn => "move_in",
            FightAction::MoveOut => "move_out",
            FightAction::Block => "block",
            FightAction::PunchHigh => "punch_high",
            FightAction::Uppercut => "uppercut",
            FightAction::KickHigh => "kick_high",
            FightAction::KickLow => "kick_low",
            FightAction::Throw => "throw",
            FightAction::Special => "special",
        }
    }

    /// The action with this wire string, or `None`.
    pub fn parse(text: &str) -> Option<Self> {
        FIGHT_ACTIONS.into_iter().find(|a| a.as_str() == text)
    }
}

impl std::fmt::Display for FightAction {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(self.as_str())
    }
}

// ---------------------------------------------------------------------------
// Payload objects (section 4.3.5)
// ---------------------------------------------------------------------------

/// A body on this seat's offer, in the body shop.
#[derive(Debug, Clone, PartialEq, Serialize)]
#[non_exhaustive]
pub struct Body {
    pub id: String,
    /// Credits it costs.
    pub cost: i64,
    /// Attribute name to base value.
    pub stats: BTreeMap<String, f64>,
    /// The body's part slots, by slot type. A type can repeat.
    pub slots: Vec<String>,
    /// The id of the body's special move.
    pub special: String,
}

impl Body {
    fn read(data: &Object) -> Result<Self> {
        Ok(Self {
            id: data.string("id")?,
            cost: data.int("cost")?,
            stats: data.number_map("stats")?,
            slots: data.strings("slots")?,
            special: data.string("special")?,
        })
    }
}

/// A body-mod part: the lot on sale, or one this seat owns.
#[derive(Debug, Clone, PartialEq, Serialize)]
#[non_exhaustive]
pub struct Part {
    pub id: String,
    /// The slot type it fits.
    pub slot: String,
    /// Attribute name to the amount it adds (negative subtracts).
    pub bonus: BTreeMap<String, f64>,
    /// Effect name to a number, for parts that change a rule rather than an
    /// attribute. Empty for most parts.
    pub effects: BTreeMap<String, f64>,
}

impl Part {
    fn read(data: &Object) -> Result<Self> {
        Ok(Self {
            id: data.string("id")?,
            slot: data.string("slot")?,
            bonus: data.number_map("bonus")?,
            effects: data.number_map("effects")?,
        })
    }

    /// From its entry in a rule set's table, which may leave an empty map out.
    pub(crate) fn from_table(id: &str, entry: &Value) -> Option<Self> {
        let entry = Object::new(entry, "part").ok()?;
        let map = |key: &str| match entry.has(key) {
            true => entry.number_map(key),
            false => Ok(BTreeMap::new()),
        };
        Some(Self {
            id: id.to_string(),
            slot: entry.string("slot").ok()?,
            bonus: map("bonus").ok()?,
            effects: map("effects").ok()?,
        })
    }
}

/// One seat's gear-up state: `me` in full, or `opp` masked (section 5).
#[derive(Debug, Clone, PartialEq, Serialize)]
#[non_exhaustive]
pub struct Side {
    /// Credits left. Public for both seats.
    pub credits: i64,
    /// This seat's offer, by body id. Always empty for `opp`.
    pub offer: Vec<String>,
    /// The chosen body, or `None` in the body shop.
    pub body: Option<String>,
    /// Parts won, by id. Public for both seats.
    pub owned: Vec<String>,
    /// One entry per slot of the chosen body, always null on the wire: a
    /// fitting is never shown during gear-up.
    pub fitted: Vec<()>,
}

impl Side {
    fn read(data: &Object) -> Result<Self> {
        Ok(Self {
            fitted: data.nulls("fitted")?,
            credits: data.int("credits")?,
            offer: data.strings("offer")?,
            body: data.opt_string("body")?,
            owned: data.strings("owned")?,
        })
    }
}

/// Who won a lot.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum Winner {
    Me,
    Opp,
}

/// One entry of `history`: a lot already sold.
#[derive(Debug, Clone, PartialEq, Serialize)]
#[non_exhaustive]
pub struct SoldLot {
    pub part: String,
    /// This seat's bid, as applied (after clamping).
    pub my_bid: i64,
    /// The opponent's bid, as applied.
    pub opp_bid: i64,
    /// `None` when both bid 0 and the lot went unsold.
    pub winner: Option<Winner>,
}

impl SoldLot {
    fn read(data: &Object) -> Result<Self> {
        Ok(Self {
            winner: match data.opt_string("winner")?.as_deref() {
                None => None,
                Some("me") => Some(Winner::Me),
                Some("opp") => Some(Winner::Opp),
                Some(_) => return data.fail("winner", "\"me\", \"opp\" or null"),
            },
            part: data.string("part")?,
            my_bid: data.int("my_bid")?,
            opp_bid: data.int("opp_bid")?,
        })
    }
}

/// One fighter in the fight: `me` in full, or `opp` masked (section 5).
///
/// While the opponent winds up a move, it shows as `action` `"attack"` in
/// `phase` `"startup"` with `frames_left` `None`, and its `stamina`,
/// `special_used`, `last_attack`, `repeats` and `buffs` keep their values from
/// before the move started.
#[derive(Debug, Clone, PartialEq, Serialize)]
#[non_exhaustive]
pub struct Fighter {
    /// Body id.
    pub body: String,
    /// Special move id.
    pub special: String,
    /// Position in the arena.
    pub x: f64,
    pub hp: f64,
    /// The round's maximum hit points.
    pub max_hp: f64,
    pub stamina: f64,
    /// The round's maximum stamina.
    pub max_stamina: f64,
    /// A move or special id, `"hitstun"`, `"dazed"`, `"attack"` (the opponent
    /// winding up), or `None` when free.
    pub action: Option<String>,
    /// `"startup"`, `"active"`, `"recovery"`, `"hitstun"`, `"dazed"`, or
    /// `None` when free.
    pub phase: Option<String>,
    /// Ticks left in the current phase; `None` for the opponent during a
    /// wind-up.
    pub frames_left: Option<i64>,
    /// Whether the special has been used this round.
    pub special_used: bool,
    /// The last attack started, for the repeated-move penalty.
    pub last_attack: Option<String>,
    /// How many times in a row `last_attack` has been used.
    pub repeats: i64,
    /// How far the fighter strikes, from its Reach.
    pub strike_range: f64,
    /// Distance per tick when moving, from its Speed.
    pub move_rate: f64,
    /// The six attributes after fitting and live buffs.
    pub attrs: BTreeMap<String, f64>,
    /// Active effect name to what is left of it: ticks for a timed effect,
    /// strikes for a per-strike one.
    pub buffs: BTreeMap<String, f64>,
}

impl Fighter {
    fn read(data: &Object) -> Result<Self> {
        Ok(Self {
            body: data.string("body")?,
            special: data.string("special")?,
            x: data.number("x")?,
            hp: data.number("hp")?,
            max_hp: data.number("max_hp")?,
            stamina: data.number("stamina")?,
            max_stamina: data.number("max_stamina")?,
            action: data.opt_string("action")?,
            phase: data.opt_string("phase")?,
            frames_left: data.opt_int("frames_left")?,
            special_used: data.boolean("special_used")?,
            last_attack: data.opt_string("last_attack")?,
            repeats: data.int("repeats")?,
            strike_range: data.number("strike_range")?,
            move_rate: data.number("move_rate")?,
            attrs: data.number_map("attrs")?,
            buffs: data.number_map("buffs")?,
        })
    }
}

// ---------------------------------------------------------------------------
// The clock
// ---------------------------------------------------------------------------

/// When a request arrived and how long it runs. Shared with the session, which
/// moves it on when the server sends the request again after a reconnect.
#[derive(Debug, Clone)]
pub(crate) struct Arrival(Arc<Mutex<(Instant, i64)>>);

impl Arrival {
    fn new(at: Instant, timeout_ms: i64) -> Self {
        Self(Arc::new(Mutex::new((at, timeout_ms))))
    }

    /// The request arrived again, with `timeout_ms` left now.
    pub(crate) fn again(&self, at: Instant, timeout_ms: i64) {
        *self.0.lock().unwrap_or_else(|e| e.into_inner()) = (at, timeout_ms);
    }

    fn left_ms(&self) -> i64 {
        let (at, timeout_ms) = *self.0.lock().unwrap_or_else(|e| e.into_inner());
        let spent = i64::try_from(at.elapsed().as_millis()).unwrap_or(i64::MAX);
        timeout_ms.saturating_sub(spent).max(0)
    }
}

/// Not part of what a request says, so two states never differ by it.
impl PartialEq for Arrival {
    fn eq(&self, _: &Self) -> bool {
        true
    }
}

/// A fight request's time, split into the free part and your bank (section 3.4).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[non_exhaustive]
pub struct FightClock {
    /// The response window: an answer inside it is free.
    pub window_ms: i64,
    /// What was left of your time bank when the request was sent. It pays for
    /// the part of an answer beyond the window, and is never refilled.
    pub my_bank_ms: i64,
}

// ---------------------------------------------------------------------------
// Turn request states
// ---------------------------------------------------------------------------

/// Declares a state: the fields every request carries, then its own.
macro_rules! turn_state {
    (
        $(#[$doc:meta])*
        $name:ident { $($(#[$field_doc:meta])* $field:ident: $type:ty,)* }
        from_match_start { $($(#[$ctx_doc:meta])* $ctx:ident: $ctx_type:ty,)* }
    ) => {
        $(#[$doc])*
        #[derive(Debug, Clone, PartialEq, Serialize)]
        #[non_exhaustive]
        pub struct $name {
            /// Echoed in the answer (the SDK does it).
            #[serde(skip)]
            pub request_id: String,
            /// The receiving seat. Every step asks both seats.
            #[serde(skip)]
            pub seat: i64,
            /// The whole time the server waits for this answer. See
            /// [`time_left_ms`](Self::time_left_ms) for what is left now.
            #[serde(skip)]
            pub timeout_ms: i64,
            /// The call's legal `action` strings.
            #[serde(skip)]
            pub valid_actions: Vec<String>,
            /// The rule set this match is played under, typed: its id and
            /// every number it plays by, as `match_start` sent them. **Read
            /// the numbers from here** and the bot runs unchanged on a new
            /// rule set. `None` only when no `match_start` was seen, or its
            /// table could not be read.
            #[serde(skip)]
            pub rules: Option<Arc<RuleSet>>,
            $($(#[$ctx_doc])* #[serde(skip)] pub $ctx: $ctx_type,)*
            /// `"body_shop"`, `"auction"`, `"fitting"` or `"fight"`.
            pub phase: String,
            $($(#[$field_doc])* pub $field: $type,)*
            /// Always empty: Big Bad Bots has no cards.
            pub board: Vec<Value>,
            /// Always empty.
            pub your_hole_cards: Vec<Value>,
            /// Always `0`: Big Bad Bots has no chips. Credits are on
            /// `me.credits` and `opp.credits`.
            pub pot: i64,
            /// Always `0`.
            pub to_call: i64,
            /// Always `0`.
            pub min_raise: i64,
            /// Always `0`.
            pub max_raise: i64,
            /// Always `0`.
            pub your_stack: i64,
            /// Always `[0]`.
            pub opponent_stacks: Vec<i64>,
            #[serde(skip)]
            arrival: Arrival,
        }

        impl $name {
            /// How much of `timeout_ms` is left now, never below 0.
            ///
            /// It counts from when the SDK saw the request; one sent again
            /// after a reconnect counts from its new arrival. The network's
            /// way there and back is not in it: the server's count started
            /// when it sent the request, and runs until your answer is there.
            ///
            /// The SDK stops waiting for your method 20 ms before the end and
            /// sends the protocol's default. So stop a search well above
            /// 20 ms plus the network time, not at 0.
            pub fn time_left_ms(&self) -> i64 {
                self.arrival.left_ms()
            }

            /// The `turn_request.state` payload this state was parsed from.
            /// Numbers typed `f64` here come out as JSON floats.
            pub fn to_state(&self) -> Value {
                serde_json::to_value(self).expect("a state is JSON")
            }
        }
    };
}

turn_state! {
    /// The `choose_body` call (phase `body_shop`, section 4.3.1). Answer with
    /// [`Action::choose_body`](crate::Action::choose_body).
    BodyShopState {
        /// This seat's side, in full.
        me: Side,
        /// The opponent's side, masked.
        opp: Side,
        /// Always `0` here.
        lot_index: i64,
        /// How many lots the auction will sell.
        lots_total: i64,
        /// Always empty here.
        history: Vec<SoldLot>,
        /// This seat's own offer, in full. The opponent's is never shown.
        offer: Vec<Body>,
    }
    from_match_start {}
}

turn_state! {
    /// One `bid` call (phase `auction`, section 4.3.2). Answer with
    /// [`Action::bid`](crate::Action::bid). Future lots are never shown, and
    /// neither is the opponent's bid on this one.
    AuctionState {
        /// This seat's side, in full.
        me: Side,
        /// The opponent's side, masked.
        opp: Side,
        /// 0-based index of the lot being sold.
        lot_index: i64,
        /// How many lots the auction sells.
        lots_total: i64,
        /// Every lot already sold, in order, with both bids.
        history: Vec<SoldLot>,
        /// The part being sold now.
        lot: Part,
    }
    from_match_start {}
}

turn_state! {
    /// The `fit` call (phase `fitting`, section 4.3.3). Answer with
    /// [`Action::fit`](crate::Action::fit), naming slots by their index into
    /// `slots`.
    FittingState {
        /// This seat's side, in full.
        me: Side,
        /// The opponent's side, masked.
        opp: Side,
        /// `lots_total`: the auction is over.
        lot_index: i64,
        /// How many lots the auction sold.
        lots_total: i64,
        /// Every lot sold, in order, with both bids.
        history: Vec<SoldLot>,
        /// Every part this seat won, in full, including more than its slots
        /// hold and parts for slot types its body lacks.
        owned: Vec<Part>,
        /// This seat's body's slot types, by slot index.
        slots: Vec<String>,
    }
    from_match_start {}
}

turn_state! {
    /// One `act` call: one fight tick (phase `fight`, section 4.3.4). Answer
    /// with [`Action::act`](crate::Action::act).
    FightState {
        /// The tick within the round, 0-based.
        tick: i64,
        /// The fight round, 1-based.
        round: i64,
        /// `[mine, opponent's]`.
        rounds_won: Vec<i64>,
        /// This seat's fighter, in full.
        me: Fighter,
        /// The opponent's fighter, masked.
        opp: Fighter,
        /// The distance between the two fighters, in arena units.
        distance: f64,
        /// `1` if the opponent is to this seat's right, `-1` if to its left.
        facing: i64,
        /// `[left, right]`: where the arena's walls stand this tick.
        walls: Vec<f64>,
    }
    from_match_start {
        /// `timeout_ms` split into the free window and your time bank. `None`
        /// when `match_start` named neither a response clock nor a readable
        /// rule set.
        clock: Option<FightClock>,
    }
}

/// Any parsed Big Bad Bots `turn_request`, by phase.
#[derive(Debug, Clone, PartialEq)]
#[non_exhaustive]
pub enum BigBadBotsTurnState {
    BodyShop(BodyShopState),
    Auction(AuctionState),
    Fitting(FittingState),
    Fight(Box<FightState>),
}

/// The same expression on whichever state it is.
macro_rules! each_state {
    ($turn:expr, $state:ident => $body:expr) => {
        match $turn {
            BigBadBotsTurnState::BodyShop($state) => $body,
            BigBadBotsTurnState::Auction($state) => $body,
            BigBadBotsTurnState::Fitting($state) => $body,
            BigBadBotsTurnState::Fight($state) => $body,
        }
    };
}

/// What a match's `match_start` adds to each of its requests.
#[derive(Debug, Clone, Default)]
pub(crate) struct MatchContext {
    pub(crate) rules: Option<Arc<RuleSet>>,
    pub(crate) response_clock: Option<ResponseClock>,
}

impl BigBadBotsTurnState {
    pub fn request_id(&self) -> &str {
        each_state!(self, state => &state.request_id)
    }

    /// `"body_shop"`, `"auction"`, `"fitting"` or `"fight"`.
    pub fn phase(&self) -> &str {
        each_state!(self, state => &state.phase)
    }

    pub fn timeout_ms(&self) -> i64 {
        each_state!(self, state => state.timeout_ms)
    }

    pub fn valid_actions(&self) -> &[String] {
        each_state!(self, state => &state.valid_actions)
    }

    pub fn rules(&self) -> Option<&Arc<RuleSet>> {
        each_state!(self, state => state.rules.as_ref())
    }

    /// See [`FightState::time_left_ms`].
    pub fn time_left_ms(&self) -> i64 {
        each_state!(self, state => state.time_left_ms())
    }

    /// See [`FightState::to_state`].
    pub fn to_state(&self) -> Value {
        each_state!(self, state => state.to_state())
    }

    /// Fill in `rules` and a fight's `clock` from a match's game config, as a
    /// session does on every request. For testing a bot without one.
    #[must_use]
    pub fn with_game_config(self, config: &BigBadBotsGameConfig) -> Self {
        self.with_context(&MatchContext {
            rules: RuleSet::from_game_config(config).ok().map(Arc::new),
            response_clock: config.response_clock.clone(),
        })
    }

    pub(crate) fn with_context(mut self, context: &MatchContext) -> Self {
        each_state!(&mut self, state => state.rules.clone_from(&context.rules));
        if let Self::Fight(state) = &mut self {
            let window = match (&context.response_clock, &context.rules) {
                (Some(clock), _) => Some(clock.deadline_ms),
                (None, Some(rules)) => Some(rules.deadline.deadline_ms),
                (None, None) => None,
            };
            state.clock = window.map(|window_ms| FightClock {
                window_ms,
                my_bank_ms: state.timeout_ms.saturating_sub(window_ms).max(0),
            });
        }
        self
    }

    pub(crate) fn arrival(&self) -> Arrival {
        each_state!(self, state => state.arrival.clone())
    }
}

/// Parse a Big Bad Bots `turn_request` into the model for its call, by
/// `state.phase`. Its [`time_left_ms`](FightState::time_left_ms) counts from
/// this call. `rules` and `clock` come from `match_start`: see
/// [`BigBadBotsTurnState::with_game_config`].
///
/// # Errors
///
/// `state` is missing, its `phase` is not one of the four, or a required field
/// is missing or mistyped.
pub fn parse_bigbadbots_turn_request(message: &Value) -> Result<BigBadBotsTurnState> {
    parse_arrived(message, Instant::now())
}

pub(crate) fn parse_arrived(message: &Value, at: Instant) -> Result<BigBadBotsTurnState> {
    let request = Object::new(message, "turn_request")?;
    let state = request.object("state")?;
    let timeout_ms = request.int("timeout_ms")?;
    let phase = state.string("phase")?;

    /// Reads a state: the common fields, then the given ones.
    macro_rules! read {
        ($name:ident { $($own:tt)* }) => {
            $name {
                request_id: request.string("request_id")?,
                seat: request.int("seat")?,
                timeout_ms,
                valid_actions: request.strings("valid_actions")?,
                rules: None,
                board: state.list("board")?,
                your_hole_cards: state.list("your_hole_cards")?,
                pot: state.int("pot")?,
                to_call: state.int("to_call")?,
                min_raise: state.int("min_raise")?,
                max_raise: state.int("max_raise")?,
                your_stack: state.int("your_stack")?,
                opponent_stacks: state.ints("opponent_stacks")?,
                arrival: Arrival::new(at, timeout_ms),
                phase,
                $($own)*
            }
        };
    }
    /// The same, with the fields the three gear-up calls share.
    macro_rules! read_gearup {
        ($name:ident { $($own:tt)* }) => {
            read!($name {
                me: Side::read(&state.object("me")?)?,
                opp: Side::read(&state.object("opp")?)?,
                lot_index: state.int("lot_index")?,
                lots_total: state.int("lots_total")?,
                history: state.objects("history", SoldLot::read)?,
                $($own)*
            })
        };
    }

    Ok(match phase.as_str() {
        "fight" => BigBadBotsTurnState::Fight(Box::new(read!(FightState {
            clock: None,
            tick: state.int("tick")?,
            round: state.int("round")?,
            rounds_won: state.ints("rounds_won")?,
            me: Fighter::read(&state.object("me")?)?,
            opp: Fighter::read(&state.object("opp")?)?,
            distance: state.number("distance")?,
            facing: state.int("facing")?,
            walls: state.numbers("walls")?,
        }))),
        "body_shop" => BigBadBotsTurnState::BodyShop(read_gearup!(BodyShopState {
            offer: state.objects("offer", Body::read)?,
        })),
        "auction" => BigBadBotsTurnState::Auction(read_gearup!(AuctionState {
            lot: Part::read(&state.object("lot")?)?,
        })),
        "fitting" => BigBadBotsTurnState::Fitting(read_gearup!(FittingState {
            owned: state.objects("owned", Part::read)?,
            slots: state.strings("slots")?,
        })),
        _ => {
            return state.fail(
                "phase",
                &format!("a Big Bad Bots phase (one of {PHASES:?})"),
            );
        }
    })
}
