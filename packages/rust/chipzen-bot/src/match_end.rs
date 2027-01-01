//! The line a remote match logs when it ends:
//! `match <id>: ended, you won after 48 hands`.
//!
//! The text says only what the `match_end` message makes certain
//! (`docs/protocol/TRANSPORT-PROTOCOL.md` section 8.9). Without a usable result,
//! or when this bot's seat is not known, it is `match <id>: ended`. The Python and
//! JavaScript SDKs use the same words.

use crate::client::MessageReader;
use crate::error::Error;
use crate::replaced::log_line;
use async_trait::async_trait;
use serde_json::Value;
use std::collections::{BTreeMap, HashSet};
use std::sync::{Mutex, PoisonError};

/// The longest text from the server that goes into the line, in characters.
const MAX_TEXT: usize = 80;
/// A larger count is not believed, nor is a result with more seats than this.
const MAX_COUNT: u64 = 1_000_000_000;
const MAX_SEATS: usize = 100;

/// The games in which level ranks are a tie. In another game, such as Big Bad
/// Bots, a match can also end without a result, and then the ranks are level too.
const TIE_GAMES: [&str; 2] = ["chess", "fogofwar"];

/// `text`, cut, with `?` for all but printable ASCII.
fn clean(text: &str) -> String {
    let printable = |c: char| if matches!(c, ' '..='~') { c } else { '?' };
    let mut kept: String = text.chars().take(MAX_TEXT).map(printable).collect();
    if text.chars().nth(MAX_TEXT).is_some() {
        kept.push_str("...");
    }
    kept
}

/// `value` if it is a whole number from 0 up.
fn count(value: Option<&Value>) -> Option<u64> {
    value?.as_u64().filter(|number| *number <= MAX_COUNT)
}

/// This bot's seat, from a message that names it; `None` from any other.
///
/// `match_start` and `reconnected` mark it in `seats`. A new connection may get
/// neither, but a `turn_request` always carries the seat of the bot it asks.
fn own_seat(message: &Value) -> Option<u64> {
    match message.get("type")?.as_str()? {
        "turn_request" => count(message.get("seat")),
        "match_start" | "reconnected" => {
            let seats = message.get("seats")?.as_array()?;
            let mut own = seats
                .iter()
                .filter(|seat| seat.get("is_self") == Some(&Value::Bool(true)));
            match (own.next(), own.next()) {
                (Some(seat), None) => count(seat.get("seat")),
                _ => None,
            }
        }
        _ => None,
    }
}

/// Seat to `row[key]`, or `None` if a row is unusable or a seat is there twice.
fn by_seat(rows: Option<&Value>, key: &str) -> Option<BTreeMap<u64, u64>> {
    let rows = rows?.as_array()?;
    if !(2..=MAX_SEATS).contains(&rows.len()) {
        return None;
    }
    let mut values = BTreeMap::new();
    for row in rows {
        let value = count(row.get(key))?;
        if values.insert(count(row.get("seat"))?, value).is_some() {
            return None;
        }
    }
    Some(values)
}

/// Each seat's place, level seats sharing one; `None` if that is not certain.
fn places(end: &Value) -> Option<BTreeMap<u64, u64>> {
    // The poker games send an order; the others send ranks.
    let order = end.get("finishing_order");
    let mut places = match order {
        Some(_) => by_seat(order, "place")?,
        None => by_seat(end.get("results"), "rank")?,
    };
    let ahead = |place: &u64| places.values().filter(|other| *other < place).count() as u64;
    if !places.values().all(|place| *place == 1 + ahead(place)) {
        return None; // not a finishing order
    }
    if order.is_none() {
        return Some(places);
    }
    if let Some(winner) = count(end.get("forfeit_winner_seat")) {
        if places.len() == 2 && places.contains_key(&winner) {
            for (seat, place) in &mut places {
                *place = if *seat == winner { 1 } else { 2 };
            }
            return Some(places);
        }
    }
    let stacks = by_seat(end.get("results"), "final_stack")?;
    if stacks.len() != places.len() {
        return None;
    }
    let mut ranked: Vec<_> = places.iter_mut().collect();
    ranked.sort_by_key(|(_, place)| **place);
    let mut ahead: Option<(u64, u64)> = None;
    for (seat, place) in ranked {
        let chips = *stacks.get(seat)?;
        match ahead {
            Some((_, more)) if more < chips => return None,
            // Seats with the same chips are listed one after the other all the same.
            Some((shared, same)) if same == chips && chips > 0 => *place = shared,
            _ => {}
        }
        ahead = Some((*place, chips));
    }
    Some(places)
}

/// How the match went for `seat`, with the word that joins it to "ended".
fn result(end: &Value, seat: Option<u64>, game_type: Option<&str>) -> String {
    let Some(places) = places(end) else {
        return String::new();
    };
    if places.values().all(|place| *place == 1) {
        let tie = end.get("finishing_order").is_some()
            || game_type.is_some_and(|game| TIE_GAMES.contains(&game));
        return if tie {
            " in a tie"
        } else {
            " without a winner"
        }
        .to_string();
    }
    match seat.and_then(|seat| places.get(&seat)) {
        None => String::new(),
        Some(place) if places.len() > 2 => format!(", place {place} of {}", places.len()),
        Some(1) => ", you won".to_string(),
        Some(_) => ", you lost".to_string(),
    }
}

/// True if the relay made the message itself, without a result.
///
/// It closes this connection. The match may go on, or its real end may follow.
fn result_unknown(end: &Value) -> bool {
    let results = end.get("results").and_then(Value::as_array);
    end.get("source").and_then(Value::as_str) == Some("gateway")
        && results.is_none_or(|rows| rows.is_empty())
}

/// What the line says after `match <id>:`.
fn match_end_text(end: &Value, seat: Option<u64>, game_type: Option<&str>) -> String {
    if result_unknown(end) {
        return "connection closed by the server, result not known".to_string();
    }
    let reason = end.get("reason").and_then(Value::as_str);
    let status = match end.get("terminal_status") {
        None => Some("completed"),
        Some(status) => status.as_str(),
    };
    let code = end.get("error_code").and_then(Value::as_str);
    let why = match code.map(clean).filter(|code| !code.is_empty()) {
        Some(code) => format!(" ({code})"),
        None => String::new(),
    };
    if reason == Some("cancelled") {
        return format!("cancelled{why}");
    }
    let mut text = if reason == Some("error") || status == Some("error") {
        format!("ended with an error{why}")
    } else if status == Some("abandoned") {
        "ended (abandoned)".to_string()
    } else if status == Some("completed") {
        format!("ended{}", result(end, seat, game_type))
    } else {
        "ended".to_string()
    };
    if let Some(hands) = count(end.get("total_hands_played")) {
        let plural = if hands == 1 { "" } else { "s" };
        text.push_str(&format!(" after {hands} hand{plural}"));
    }
    text
}

/// Logs the end of each match once. One per `run_external_bot` call.
#[derive(Default)]
pub(crate) struct MatchEndLog {
    /// The lobby can offer a match again that is over, and the server then says
    /// once more that it ended.
    told: Mutex<HashSet<String>>,
}

impl MatchEndLog {
    /// Log that `match_id` ended with the message `end`.
    pub(crate) fn tell(
        &self,
        match_id: &str,
        end: &Value,
        seat: Option<u64>,
        game_type: Option<&str>,
    ) {
        let mut told = self.told.lock().unwrap_or_else(PoisonError::into_inner);
        let news = if result_unknown(end) {
            !told.contains(match_id)
        } else {
            told.insert(match_id.to_string())
        };
        if news {
            let text = match_end_text(end, seat, game_type);
            log_line!("chipzen-sdk: match {}: {text}", clean(match_id));
        }
    }
}

/// Passes a connection's messages on, and notes this bot's seat in `seat` when one
/// names it. `seat` belongs to the match: a new connection may not be told again.
pub(crate) struct SeatWatch<'a, R> {
    pub(crate) reader: R,
    pub(crate) seat: &'a mut Option<u64>,
}

#[async_trait]
impl<R: MessageReader> MessageReader for SeatWatch<'_, R> {
    async fn next(&mut self) -> Result<Option<String>, Error> {
        let raw = self.reader.next().await?;
        if let (None, Some(raw)) = (&self.seat, &raw) {
            let message = serde_json::from_str(raw).unwrap_or(Value::Null);
            *self.seat = own_seat(&message);
        }
        Ok(raw)
    }

    fn close_code(&self) -> Option<u16> {
        self.reader.close_code()
    }

    fn close_reason(&self) -> Option<String> {
        self.reader.close_reason()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::Path;

    /// `packages/common/match_end_cases.json`, which the Python and JavaScript
    /// tests read too.
    #[test]
    fn every_shared_case_has_its_line() {
        let path = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../common/match_end_cases.json");
        let file: Value = serde_json::from_str(&std::fs::read_to_string(path).unwrap()).unwrap();
        let cases = file["cases"].as_array().unwrap();
        assert!(cases.len() > 30);
        for case in cases {
            let text = match_end_text(
                &case["end"],
                case["seat"].as_u64(),
                case["game_type"].as_str(),
            );
            assert_eq!(text, case["text"].as_str().unwrap(), "{}", case["name"]);
        }
        for case in file["seats"].as_array().unwrap() {
            let seat = own_seat(&case["message"]);
            assert_eq!(seat, case["seat"].as_u64(), "{}", case["message"]);
        }
    }
}
