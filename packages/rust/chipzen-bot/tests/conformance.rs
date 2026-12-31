use chipzen_bot::{
    run_conformance_checks, Action, Bot, ConformanceSeverity, GameState, RunConformanceOptions,
    SCENARIO_NAMES,
};

struct CallBot;
impl Bot for CallBot {
    fn decide(&mut self, state: &GameState) -> Action {
        if state.valid_actions.iter().any(|a| a == "call") {
            Action::Call
        } else if state.valid_actions.iter().any(|a| a == "check") {
            Action::Check
        } else {
            Action::Fold
        }
    }
}

struct ThrowingBot;
impl Bot for ThrowingBot {
    fn decide(&mut self, _state: &GameState) -> Action {
        // Returning a non-legal action is the closest analog to "decide
        // panicked" that exercises _run_session's fallback path
        // without requiring panic catching.
        Action::Raise(99_999_999)
    }
}

#[tokio::test]
async fn passes_when_bot_completes_canned_full_match() {
    let results = run_conformance_checks(CallBot, RunConformanceOptions::default()).await;
    assert_eq!(results.len(), SCENARIO_NAMES.len());

    let full_match = results
        .iter()
        .find(|r| r.name == "connectivity_full_match")
        .expect("full_match scenario missing");
    assert_eq!(full_match.severity, ConformanceSeverity::Pass);
    assert!(
        full_match
            .message
            .contains("handshake + 1 hand + match_end"),
        "unexpected message: {}",
        full_match.message
    );
    assert!(
        full_match.message.contains("turn_action: action=\"call\""),
        "unexpected message: {}",
        full_match.message
    );

    // None of the scenarios should fail for a well-behaved bot.
    let fails: Vec<_> = results
        .iter()
        .filter(|r| r.severity == ConformanceSeverity::Fail)
        .collect();
    assert!(
        fails.is_empty(),
        "Unexpected failures: {:?}",
        fails
            .iter()
            .map(|r| (&r.name, &r.message))
            .collect::<Vec<_>>()
    );
}

#[tokio::test]
async fn passes_when_bot_returns_invalid_action_thanks_to_safe_fallback() {
    // The session loop substitutes a safe fallback when decide() picks
    // an action that's not in valid_actions, so the protocol exchange
    // still completes cleanly. Conformance verifies SDK plumbing, not
    // user-code happiness — this is expected to pass on every scenario.
    let results = run_conformance_checks(ThrowingBot, RunConformanceOptions::default()).await;
    assert_eq!(results.len(), SCENARIO_NAMES.len());
    let fails: Vec<_> = results
        .iter()
        .filter(|r| r.severity == ConformanceSeverity::Fail)
        .collect();
    assert!(
        fails.is_empty(),
        "Expected SDK fallback to keep the wire exchange green even when decide returns \
         invalid actions; got fails: {:?}",
        fails
            .iter()
            .map(|r| (&r.name, &r.message))
            .collect::<Vec<_>>()
    );
}

#[tokio::test]
async fn registers_every_scenario() {
    assert_eq!(
        SCENARIO_NAMES,
        &[
            "connectivity_full_match",
            "multi_turn_request_id_echo",
            "action_rejected_recovery",
            "retry_storm_bounded",
            "three_player_table",
        ]
    );
}

#[tokio::test]
async fn multi_turn_scenario_passes_for_well_behaved_bot() {
    let results = run_conformance_checks(CallBot, RunConformanceOptions::default()).await;
    let multi_turn = results
        .iter()
        .find(|r| r.name == "multi_turn_request_id_echo")
        .expect("multi_turn scenario missing");
    assert_eq!(
        multi_turn.severity,
        ConformanceSeverity::Pass,
        "multi_turn message: {}",
        multi_turn.message
    );
    assert!(
        multi_turn.message.contains("3 turn_actions"),
        "expected scenario summary to mention 3 turn_actions, got: {}",
        multi_turn.message
    );
}

#[tokio::test]
async fn action_rejected_scenario_verifies_safe_fallback_with_original_request_id() {
    let results = run_conformance_checks(CallBot, RunConformanceOptions::default()).await;
    let recovery = results
        .iter()
        .find(|r| r.name == "action_rejected_recovery")
        .expect("action_rejected_recovery scenario missing");
    assert_eq!(
        recovery.severity,
        ConformanceSeverity::Pass,
        "action_rejected_recovery message: {}",
        recovery.message
    );
    // Pass message should name the safe action used (check or fold).
    assert!(
        recovery.message.contains("\"check\"") || recovery.message.contains("\"fold\""),
        "expected pass message to identify the safe-fallback action; got: {}",
        recovery.message
    );
    assert!(
        recovery.message.contains("original request_id"),
        "expected pass message to confirm request_id was preserved; got: {}",
        recovery.message
    );
}

#[tokio::test]
async fn retry_storm_scenario_confirms_four_turn_actions_total() {
    let results = run_conformance_checks(CallBot, RunConformanceOptions::default()).await;
    let storm = results
        .iter()
        .find(|r| r.name == "retry_storm_bounded")
        .expect("retry_storm_bounded scenario missing");
    assert_eq!(
        storm.severity,
        ConformanceSeverity::Pass,
        "retry_storm message: {}",
        storm.message
    );
    // 1 initial + 3 retries = 4 turn_actions total.
    assert!(
        storm.message.contains("4 turn_actions"),
        "expected pass message to confirm 4-turn-action total; got: {}",
        storm.message
    );
    assert!(
        storm.message.contains("exited cleanly on match_end"),
        "expected pass message to confirm clean exit; got: {}",
        storm.message
    );
}

/// Records what `decide` is shown.
struct StreetLog(std::sync::Arc<std::sync::Mutex<Vec<(String, usize)>>>);
impl Bot for StreetLog {
    fn decide(&mut self, state: &GameState) -> Action {
        assert_eq!(
            state.valid_actions.iter().any(|a| a == "check"),
            state.to_call == 0
        );
        assert!(state.min_raise <= state.max_raise && state.max_raise <= state.your_stack);
        let seen = (state.phase.clone(), state.board.len());
        self.0.lock().unwrap().push(seen);
        if state.to_call == 0 {
            Action::Check
        } else {
            Action::Call
        }
    }
}

#[tokio::test]
async fn the_multi_turn_scenario_shows_a_real_flop_and_turn() {
    let log = std::sync::Arc::new(std::sync::Mutex::new(Vec::new()));
    run_conformance_checks(StreetLog(log.clone()), RunConformanceOptions::default()).await;
    let seen = log.lock().unwrap().clone();
    let shown = |phase: &str, cards: usize| seen.contains(&(phase.to_string(), cards));
    assert!(shown("preflop", 0) && shown("flop", 3) && shown("turn", 4));
}

struct DrawBot;
impl Bot for DrawBot {
    fn decide(&mut self, _state: &GameState) -> Action {
        Action::Draw(vec![])
    }
}

/// `check` is on offer on the flop only.
struct AlwaysCheckBot;
impl Bot for AlwaysCheckBot {
    fn decide(&mut self, _state: &GameState) -> Action {
        Action::Check
    }
}

#[tokio::test]
async fn an_action_that_is_not_on_offer_fails_every_scenario() {
    let mut results = run_conformance_checks(DrawBot, RunConformanceOptions::default()).await;
    for check in &results {
        assert_eq!(check.severity, ConformanceSeverity::Fail, "{check:?}");
        assert!(
            check
                .message
                .contains("decide() returned draw, not one of fold, call, raise"),
            "{check:?}"
        );
    }
    results = run_conformance_checks(AlwaysCheckBot, RunConformanceOptions::default()).await;
    assert!(results
        .iter()
        .all(|r| r.message.contains("decide() returned check, not one of")));
}

struct OneOpponentBot;
impl Bot for OneOpponentBot {
    fn decide(&mut self, state: &GameState) -> Action {
        assert_eq!(state.opponent_stacks.len(), 1, "one opponent only");
        CallBot.decide(state)
    }
}

/// The other scenarios have one opponent, so only the three-player one fails.
#[tokio::test]
async fn a_bot_that_panics_with_three_players_fails() {
    let results = run_conformance_checks(OneOpponentBot, RunConformanceOptions::default()).await;
    let fails: Vec<_> = results
        .iter()
        .filter(|r| r.severity == ConformanceSeverity::Fail)
        .collect();
    assert_eq!(fails.len(), 1, "{fails:?}");
    assert_eq!(fails[0].name, "three_player_table");
    assert!(
        fails[0].message.contains("one opponent only"),
        "{}",
        fails[0].message
    );
}
