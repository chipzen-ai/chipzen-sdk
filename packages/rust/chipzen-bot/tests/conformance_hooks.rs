//! What the conformance checks say about a bot whose hooks panic.

use chipzen_bot::{
    run_conformance_checks, Action, Bot, ConformanceSeverity, GameState, RunConformanceOptions,
};
use serde_json::Value;

fn call_or_check(state: &GameState) -> Action {
    if state.valid_actions.iter().any(|a| a == "call") {
        Action::Call
    } else {
        Action::Check
    }
}

/// Looks for the acting seat where no server puts it.
struct SeatFromDetails;
impl Bot for SeatFromDetails {
    fn decide(&mut self, state: &GameState) -> Action {
        call_or_check(state)
    }

    fn on_turn_result(&mut self, msg: &Value) {
        msg["details"]["seat"].as_u64().expect("no seat in details");
    }
}

/// Reads fields that the protocol documents promise.
#[derive(Default)]
struct ReadsWhatIsPromised {
    last_result: Option<Value>,
}
impl Bot for ReadsWhatIsPromised {
    fn decide(&mut self, state: &GameState) -> Action {
        call_or_check(state)
    }

    fn on_turn_result(&mut self, msg: &Value) {
        let seat = msg["seat"].as_u64().unwrap() as usize;
        msg["details"]["stacks"][seat].as_i64().unwrap();
    }

    fn on_match_start(&mut self, _msg: &Value) {
        self.last_result = None;
    }

    fn on_round_result(&mut self, msg: &Value) {
        self.last_result = Some(msg["result"].clone());
    }

    fn on_match_end(&mut self, results: &Value) {
        let last_result = self.last_result.as_ref().expect("no round_result");
        assert_eq!(results[0]["final_stack"], last_result["stacks"][0]);
    }
}

async fn failures<B: Bot>(bot: B) -> Vec<String> {
    run_conformance_checks(bot, RunConformanceOptions::default())
        .await
        .into_iter()
        .filter(|check| check.severity == ConformanceSeverity::Fail)
        .map(|check| format!("{}: {}", check.name, check.message))
        .collect()
}

#[tokio::test]
async fn a_bot_that_needs_the_seat_in_the_details_fails() {
    let failures = failures(SeatFromDetails).await;
    assert_eq!(failures.len(), 1, "{failures:?}");
    assert!(failures[0].starts_with("three_player_table: "));
    assert!(failures[0].contains("no seat in details"));
}

#[tokio::test]
async fn a_bot_that_reads_what_the_documents_promise_passes() {
    assert_eq!(
        failures(ReadsWhatIsPromised::default()).await,
        Vec::<String>::new()
    );
}
