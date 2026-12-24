//! `match_start.game_config` at a Big Bad Bots table (section 4.1).

use super::state::STATE_SHAPE;
use super::wire::{Object, StateParseError};
use serde::Serialize;
use serde_json::Value;
use sha2::{Digest, Sha256};

/// `game_config.response_clock`: the clock the fight ticks run on (section 3.4).
///
/// It overrides the window and the bank in the rule set's `deadline` section.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
#[non_exhaustive]
pub struct ResponseClock {
    /// The response window of one fight tick. An answer inside it is free.
    pub deadline_ms: i64,
    /// Each seat's time bank, which pays for answers later than the window.
    pub time_bank_ms: i64,
    /// `"match"`: one bank for the whole match, never refilled.
    pub bank_scope: String,
}

/// `match_start.game_config` at a Big Bad Bots table.
#[derive(Debug, Clone, PartialEq, Serialize)]
#[non_exhaustive]
pub struct BigBadBotsGameConfig {
    /// Always `"bigbadbots"`.
    pub variant: String,
    /// The rule set this match is pinned to, e.g. `"bigbadbots-1.3"`. Fixed
    /// for the whole match.
    pub rule_set_id: String,
    /// Always `2`.
    pub num_players: i64,
    /// The rule set's full parameter table, as sent. **Read the numbers from
    /// here**, or typed from `state.rules`; never hard-code them.
    pub rule_set: Value,
    /// The release of the game engine that plays the match, e.g. `"1.2.0"`.
    /// `None` from a server that does not send it.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub engine_version: Option<String>,
    /// The clock of the fight ticks. `None` from a server that does not send
    /// it; the rule set's `deadline` section is then the clock.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub response_clock: Option<ResponseClock>,
    /// The server's commitment to the match seed, 64 lowercase hex characters
    /// (section 4.1.1). Keep it, and check it with [`verify_seed`] after the
    /// match. `None` from a server that does not send it.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub seed_commitment: Option<String>,
}

impl BigBadBotsGameConfig {
    /// Parse a `game_config` object.
    ///
    /// # Errors
    ///
    /// A field is missing or mistyped, or `variant` is another game's.
    pub fn from_value(game_config: &Value) -> Result<Self, StateParseError> {
        Self::read(&Object::new(game_config, "game_config")?)
    }

    /// Parse the `game_config` of a `match_start` (or `reconnected`) message,
    /// as [`BigBadBotsBot::on_match_start`](super::BigBadBotsBot::on_match_start)
    /// gets it.
    ///
    /// # Errors
    ///
    /// As [`from_value`](Self::from_value).
    pub fn from_match_start(message: &Value) -> Result<Self, StateParseError> {
        Self::read(&Object::new(message, "match_start")?.object("game_config")?)
    }

    fn read(config: &Object) -> Result<Self, StateParseError> {
        let variant = config.string("variant")?;
        if variant != STATE_SHAPE {
            return config.fail("variant", &format!("{STATE_SHAPE:?}"));
        }
        // Keys added after the first release: an older server leaves them out.
        let added = |key: &str| match config.has(key) {
            true => config.opt_string(key),
            false => Ok(None),
        };
        let response_clock = match config.has("response_clock") {
            true if !config.value("response_clock")?.is_null() => {
                let clock = config.object("response_clock")?;
                let deadline_ms = clock.int("deadline_ms")?;
                if deadline_ms <= 0 {
                    return clock.fail("deadline_ms", "a positive integer");
                }
                let time_bank_ms = clock.int("time_bank_ms")?;
                if time_bank_ms < 0 {
                    return clock.fail("time_bank_ms", "an integer of 0 or more");
                }
                Some(ResponseClock {
                    deadline_ms,
                    time_bank_ms,
                    bank_scope: clock.string("bank_scope")?,
                })
            }
            _ => None,
        };
        config.object("rule_set")?;
        Ok(Self {
            variant,
            rule_set_id: config.string("rule_set_id")?,
            num_players: config.int("num_players")?,
            rule_set: config.value("rule_set")?.clone(),
            engine_version: added("engine_version")?,
            response_clock,
            seed_commitment: added("seed_commitment")?,
        })
    }

    /// The wire form, without the keys the server did not send.
    pub fn to_value(&self) -> Value {
        serde_json::to_value(self).expect("a game config is JSON")
    }
}

/// Whether `seed` and `nonce` open a match's `seed_commitment` (section 4.1.1).
///
/// `true` means the match was played from the seed the server fixed before the
/// first request. `commitment` is `game_config.seed_commitment`; `seed` and
/// `nonce` (64 lowercase hex characters) are revealed after the match.
///
/// ```
/// let commitment = "86caf2891ddf3637db400733ce70329093a94354887c255c1308e60656b827d6";
/// let nonce = "ab".repeat(32);
/// assert!(chipzen_bot::bigbadbots::verify_seed(commitment, 5096, &nonce));
/// assert!(!chipzen_bot::bigbadbots::verify_seed(commitment, 5097, &nonce));
/// ```
pub fn verify_seed(commitment: &str, seed: u64, nonce: &str) -> bool {
    let digest = Sha256::digest(format!("{nonce}{seed}"));
    let hex: String = digest.iter().map(|byte| format!("{byte:02x}")).collect();
    hex == commitment
}
