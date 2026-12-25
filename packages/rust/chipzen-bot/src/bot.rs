//! The `Bot` trait — the user-facing extension point.
//!
//! Implement [`Bot::decide`] to return one [`crate::Action`] per
//! `turn_request`. Override the lifecycle hooks if you want to react
//! to match/round events (default impls do nothing).

use crate::bigbadbots::BigBadBotsTurnState;
use crate::lobby_challenges::InboundChallenge;
use crate::models::{Action, GameState};
use serde_json::Value;

/// User-implementable poker bot.
///
/// `Bot` is `Send + 'static` so [`crate::run_bot`] can move the
/// instance into the async session loop. It is intentionally **not**
/// `Sync` — only the session loop calls into it, and forcing `Sync`
/// would push every implementation into wrapping its strategy state
/// in a `Mutex` for no benefit.
///
/// All hook methods take `&mut self` so a bot can keep mutable state
/// (opponent model, hand counter, etc.) without interior mutability.
///
/// The `*_msg` arguments are passed as raw `serde_json::Value` for
/// forward-compat — the protocol may add fields the SDK doesn't yet
/// know about, and consumers can read them without waiting for an SDK
/// update.
pub trait Bot: Send + 'static {
    /// Required: pick the next action. Must be in
    /// `state.valid_actions`; a raise amount is the total bet, and a legal
    /// one satisfies `min(state.min_raise, state.max_raise) <= amount <=
    /// state.max_raise`. `min_raise` is not capped by your stack: when it is
    /// larger than `max_raise` ([`GameState::is_all_in_only_raise`]) the only
    /// legal raise is the all-in, `Action::Raise(state.max_raise as u64)`.
    /// Poker tables offer no `all_in` action, so `Action::AllIn` is sent as
    /// exactly that shove: `raise` to `max_raise` when `raise` is offered,
    /// else `call`, else `check` (chipzen-ai/chipzen-sdk#313). The session
    /// loop substitutes a safe fallback if your decide panics or
    /// returns an invalid action (`check`, else `fold`; a stand pat on a
    /// 2-7 Triple Draw draw turn; the protocol's default placement on a
    /// Pineapple OFC turn) — but lean on the validator
    /// (`chipzen-sdk validate`) to catch those during development.
    ///
    /// `decide` is the only method the session loop calls for a turn, at
    /// every table. A bot that plays 2-7 Triple Draw or Pineapple OFC
    /// branches here:
    ///
    /// ```ignore
    /// fn decide(&mut self, state: &GameState) -> Action {
    ///     if state.valid_actions.iter().any(|a| a == "place") {
    ///         return self.decide_placement(state); // Pineapple OFC
    ///     }
    ///     if state.is_draw_phase {
    ///         return self.decide_draw(state); // 2-7 Triple Draw
    ///     }
    ///     // ... betting decision ...
    /// }
    /// ```
    fn decide(&mut self, state: &GameState) -> Action;

    /// 2-7 Triple Draw: return your `draw` action for a draw turn. Called
    /// only if your [`Bot::decide`] calls it; the SDK never does on its own.
    ///
    /// The default is a **stand pat** ([`Action::stand_pat`]), which is also
    /// what the server substitutes for a seat that times out in a draw
    /// phase. It is legal in every draw phase, so the default is never
    /// rejected; it is just rarely the best draw.
    ///
    /// Discard at most `state.max_discard` cards with [`Action::discard`].
    /// The bound lives in the state, not in `state.valid_actions` (which is
    /// exactly `["draw"]` on a draw turn).
    /// See `docs/protocol/DRAW27-GAME-STATE-PROTOCOL.md`.
    fn decide_draw(&mut self, _state: &GameState) -> Action {
        Action::stand_pat()
    }

    /// Pineapple OFC: return your `place` action for a placement turn.
    /// Called only if your [`Bot::decide`] calls it; the SDK never does on
    /// its own.
    ///
    /// The default fills the rows with free capacity in `bottom`, `middle`,
    /// `top` order and discards the leftovers. That is **legal, not good**:
    /// it respects `state.place`, `state.must_discard` and
    /// `state.row_capacity`, and it will happily foul. Override it.
    ///
    /// Legality matters more here than anywhere else in the protocol: OFC
    /// rejects an illegal placement rather than clamping it, because
    /// placement is irrevocable and there is no defensible "nearest legal
    /// placement". Build the answer with [`Action::place`].
    /// See `docs/protocol/OFC-GAME-STATE-PROTOCOL.md`.
    fn decide_placement(&mut self, state: &GameState) -> Action {
        let mut capacity = state.row_capacity.clone();
        // Canonical order first, then any row name this SDK release has not
        // heard of, so an added row is filled rather than ignored.
        let mut rows: Vec<String> = ["bottom", "middle", "top"]
            .into_iter()
            .filter(|name| capacity.contains_key(*name))
            .map(String::from)
            .collect();
        for name in capacity.keys() {
            if !rows.contains(name) {
                rows.push(name.clone());
            }
        }

        let cards = &state.cards_to_place;
        let place = usize::try_from(state.place).unwrap_or(0).min(cards.len());
        let mut placements: Vec<(String, String)> = Vec::new();
        for card in &cards[..place] {
            if let Some(row) = rows
                .iter()
                .find(|row| capacity.get(*row).is_some_and(|free| *free > 0))
            {
                placements.push((card.clone(), row.clone()));
                *capacity.get_mut(row).expect("row is in capacity") -= 1;
            }
        }
        let discard_end = place
            .saturating_add(usize::try_from(state.must_discard).unwrap_or(0))
            .min(cards.len());
        Action::place(placements, &cards[place..discard_end])
    }

    /// Called when the server's `match_start` arrives. Use for
    /// per-match setup (read game_config, prep opponent model).
    fn on_match_start(&mut self, _msg: &Value) {}

    /// Called when each new hand starts.
    fn on_round_start(&mut self, _msg: &Value) {}

    /// Called when the betting phase changes (preflop → flop, etc.).
    fn on_phase_change(&mut self, _msg: &Value) {}

    /// Called after every turn the server resolves — yours or any
    /// opponent's. Useful for opponent modeling.
    fn on_turn_result(&mut self, _msg: &Value) {}

    /// Called when a hand ends with the result envelope.
    fn on_round_result(&mut self, _msg: &Value) {}

    /// Called when the match ends. Last chance to flush state if you
    /// were persisting anything to disk.
    fn on_match_end(&mut self, _results: &Value) {}

    /// Called when the server resumes an in-flight match after a
    /// reconnect.
    ///
    /// On re-attach the server sends `reconnected` — NOT `match_start` —
    /// so [`Bot::on_match_start`] does not fire for a session that
    /// (re)joined a match already in progress. Override this to
    /// (re)learn match context: the message carries `match_id`, `seats`,
    /// and `game_config` in the same shape as `match_start`, plus the
    /// current `round_number` and `state` snapshot (see
    /// `docs/protocol/TRANSPORT-PROTOCOL.md` §8.15).
    ///
    /// Default impl is a no-op (chipzen-ai/chipzen-sdk#121).
    fn on_reconnected(&mut self, _msg: &Value) {}

    /// Called after each `turn_action` is sent, with your decision time
    /// in milliseconds.
    ///
    /// `latency_ms` is the wall-clock time [`Bot::decide`] took for the turn
    /// just sent. The platform enforces a per-turn timeout (default 5000ms,
    /// announced in `match_start.turn_timeout_ms`); logging this lets you
    /// catch a bot drifting toward the limit before it starts timing out.
    ///
    /// Default impl is a no-op. Override to record / log timings
    /// (chipzen-ai/chipzen-sdk#46).
    fn on_decision_latency(&mut self, _latency_ms: f64) {}

    /// Whether this bot answers direct challenges with [`Bot::on_challenge`].
    /// **Return `true` here when you implement that method**: Rust cannot see
    /// whether a default was replaced, and without this the server is not told
    /// and the method is never called.
    ///
    /// Default `false`: nothing is declared, and challenges to your bot are
    /// answered by auto-accept or over HTTP.
    fn answers_challenges() -> bool
    where
        Self: Sized,
    {
        false
    }

    /// Called when another remote bot challenges yours by name.
    ///
    /// `Some(true)` accepts, `Some(false)` declines, `None` (the default) leaves
    /// it to expire. Only [`crate::run_external_bot`] calls it, and only when
    /// [`Bot::answers_challenges`] returns `true` and the server offers inbound
    /// challenges.
    ///
    /// - You have at most 10 seconds, less when the challenge expires sooner. A
    ///   late answer or a panic counts as `None`.
    /// - It runs on a bot of its own, which the factory builds when the session
    ///   starts, in its own thread. It does not see the state of the bots that
    ///   play, and it handles one challenge at a time.
    /// - It is not called for a challenge the platform already accepted for you
    ///   (Auto-accept in your bot's settings).
    ///
    /// ```
    /// # use chipzen_bot::{Action, Bot, GameState, InboundChallenge};
    /// # struct MyBot;
    /// impl Bot for MyBot {
    /// #   fn decide(&mut self, _state: &GameState) -> Action { Action::Fold }
    ///     fn answers_challenges() -> bool {
    ///         true
    ///     }
    ///     fn on_challenge(&mut self, challenge: &InboundChallenge) -> Option<bool> {
    ///         Some(challenge.game_type == "poker")
    ///     }
    /// }
    /// ```
    fn on_challenge(&mut self, _challenge: &InboundChallenge) -> Option<bool> {
        None
    }

    /// Called with each `challenge_update` message: the outcome (`status`,
    /// `detail`) of a challenge this bot sent. On the same bot and under the same
    /// conditions as [`Bot::on_challenge`], because the server offers both
    /// together.
    fn on_challenge_update(&mut self, _msg: &Value) {}

    /// Not part of the API: implement [`crate::BigBadBotsBot`] instead.
    #[doc(hidden)]
    fn _decide_bigbadbots(&mut self, _state: &BigBadBotsTurnState) -> Action {
        panic!("this bot does not play bigbadbots")
    }

    /// Not part of the API: the one game a bot of this type plays, by its
    /// `state_shape`. `None` for a poker bot.
    #[doc(hidden)]
    fn _own_game() -> Option<&'static str>
    where
        Self: Sized,
    {
        None
    }
}
