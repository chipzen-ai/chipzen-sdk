//! The Big Bad Bots checks: how an answer is judged, and a bot's report.

use chipzen_bot::bigbadbots::{
    check_answer, check_turn_action, fallback_action, game_config, load_fixtures,
    run_bigbadbots_checks, AuctionState, BodyShopState, FightAction, FightState, Verdict, CALLS,
};
use chipzen_bot::{Action, BigBadBotsBot, ConformanceCheck, ConformanceSeverity as Severity};
use serde_json::{json, Value};
use std::time::Duration;

struct Plain;
impl BigBadBotsBot for Plain {
    fn act(&mut self, state: &FightState) -> Action {
        // The recorded requests' own clock: 3100 ms, 100 of them free.
        let clock = state.clock.unwrap();
        assert_eq!((clock.window_ms, clock.my_bank_ms), (100, 3000));
        assert_eq!(state.rules.as_ref().unwrap().id, "bigbadbots-1.0");
        Action::act(FightAction::Block)
    }
}

fn named<'a>(checks: &'a [ConformanceCheck], name: &str) -> &'a ConformanceCheck {
    let found = checks.iter().find(|check| check.name == name);
    found.unwrap_or_else(|| panic!("no {name} in {checks:?}"))
}

#[test]
fn every_recorded_answer_gets_the_reference_engines_verdict() {
    let fixtures = load_fixtures();
    for verdict in [Verdict::Ok, Verdict::Malformed] {
        assert!(fixtures.iter().any(|fixture| fixture.expect == verdict));
    }
    for fixture in fixtures {
        let check = check_turn_action(&fixture.request, &fixture.answer);
        assert_eq!(
            check.verdict, fixture.expect,
            "{}: {check:?}",
            fixture.answer
        );
        assert_eq!(check.reason.is_empty(), check.verdict == Verdict::Ok);
    }
}

#[test]
fn the_protocol_default_is_always_a_legal_answer() {
    for fixture in load_fixtures() {
        for previous in [None, Some(FightAction::Block), Some(FightAction::Throw)] {
            let action = fallback_action(&fixture.request, previous).unwrap();
            let check = check_answer(&fixture.request, &action);
            assert_eq!(check.verdict, Verdict::Ok, "{check:?}");
        }
    }
    let fight = json!({ "state": { "phase": "fight" } });
    let after = |previous| fallback_action(&fight, previous).unwrap();
    use FightAction::*;
    for (previous, expected) in [
        (None, Idle),
        (Some(Block), Block),
        (Some(MoveIn), MoveIn),
        (Some(MoveOut), MoveOut),
        (Some(KickLow), Idle),
        (Some(Special), Idle),
    ] {
        assert_eq!(after(previous), Action::act(expected));
    }
    for unreadable in [
        json!({}),
        json!({ "state": { "phase": "tea" } }),
        json!({ "state": { "phase": "body_shop", "offer": [] } }),
    ] {
        assert_eq!(fallback_action(&unreadable, None), None);
    }
}

#[test]
fn a_body_or_a_bid_is_corrected_or_malformed() {
    let fixtures = load_fixtures();
    let judge = |call: &str, action: Action| {
        let asked = |f: &&chipzen_bot::bigbadbots::Fixture| f.request["valid_actions"][0] == call;
        check_answer(&fixtures.iter().find(asked).unwrap().request, &action).verdict
    };
    assert_eq!(
        judge("choose_body", Action::choose_body("teapot")),
        Verdict::Corrected
    );
    assert_eq!(
        judge("choose_body", Action::choose_body("Tea Pot")),
        Verdict::Malformed
    );
    assert_eq!(judge("bid", Action::bid(-1)), Verdict::Corrected);
    assert_eq!(judge("bid", Action::bid(i64::MAX)), Verdict::Corrected);
    assert_eq!(
        judge("bid", Action::act(FightAction::Idle)),
        Verdict::Malformed
    );
}

#[test]
fn a_fitting_is_judged_entry_by_entry() {
    let request = json!({
        "request_id": "r",
        "valid_actions": ["fit"],
        "state": {
            "phase": "fitting",
            "slots": ["legs", "legs", "core"],
            "owned": [{"id": "spring", "slot": "legs"}, {"id": "spring", "slot": "legs"},
                      {"id": "plated", "slot": "core"}],
        },
    });
    let judge = |fit: Value| {
        let text = json!({"type": "turn_action", "request_id": "r", "action": "fit",
                          "params": {"fit": fit}})
        .to_string();
        check_turn_action(&request, &text)
    };
    assert_eq!(
        judge(json!({"0": "spring", "1": "spring", "2": "plated"})).verdict,
        Verdict::Ok
    );
    let check = judge(json!({"0": "plated", "7": "spring", "2": "whip"}));
    assert_eq!(check.verdict, Verdict::Corrected);
    for reason in [
        "slot 7 does not exist",
        "\"plated\" is a \"core\" part",
        "not a part you own",
    ] {
        assert!(check.reason.contains(reason), "{}", check.reason);
    }
    for wrong in [
        json!({"01": "spring"}),
        json!({"-1": "spring"}),
        json!({"0": 1}),
        json!([]),
    ] {
        assert_eq!(judge(wrong).verdict, Verdict::Malformed);
    }
}

#[test]
fn the_example_config_is_the_protocol_docs() {
    let path = concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/../../../docs/protocol/BIGBADBOTS-GAME-STATE-PROTOCOL.md"
    );
    let text = std::fs::read_to_string(path).unwrap().replace("\r\n", "\n");
    let found = text.split("```json\n").skip(1).any(|rest| {
        let block = rest.split("\n```").next().unwrap();
        let mut example: Value = serde_json::from_str(block).unwrap();
        if let Some(config) = example.as_object_mut() {
            config.remove("response_clock"); // the checks do not send one
        }
        example == game_config()
    });
    assert!(found);
}

#[test]
fn a_bot_with_the_defaults_passes_every_check() {
    let checks = run_bigbadbots_checks(Plain);
    for call in CALLS {
        let check = named(&checks, &format!("bigbadbots_{call}"));
        assert_eq!(check.severity, Severity::Pass, "{}", check.message);
    }
    assert_eq!(named(&checks, "bigbadbots_timing").severity, Severity::Pass);
    assert_eq!(checks.len(), 5);
}

#[test]
fn a_faulty_bot_is_told_what_is_wrong() {
    struct Faulty;
    impl BigBadBotsBot for Faulty {
        fn on_match_start(&mut self, _: &Value) {
            panic!("no table");
        }
        fn choose_body(&mut self, _: &BodyShopState) -> Action {
            Action::Check // another game's
        }
        fn bid(&mut self, state: &AuctionState) -> Action {
            Action::bid(state.me.credits + 1)
        }
        fn act(&mut self, _: &FightState) -> Action {
            panic!("no plan")
        }
    }
    let checks = run_bigbadbots_checks(Faulty);
    let expect = |name: &str, severity, text: &str| {
        let check = named(&checks, name);
        assert_eq!(check.severity, severity);
        assert!(check.message.contains(text), "{}", check.message);
    };
    expect("bigbadbots_match_start", Severity::Fail, "no table");
    expect(
        "bigbadbots_choose_body",
        Severity::Fail,
        "The SDK sends the protocol default (the first body on the offer)",
    );
    expect("bigbadbots_bid", Severity::Warn, "it is clamped to");
    expect("bigbadbots_fit", Severity::Pass, "legally");
    expect("bigbadbots_act", Severity::Fail, "no plan");
    expect(
        "bigbadbots_crash_every_tick",
        Severity::Fail,
        "never fights",
    );
}

#[test]
fn a_slow_tick_is_a_warning_past_the_window_and_a_failure_past_the_timeout() {
    struct Slow(u64);
    impl BigBadBotsBot for Slow {
        fn act(&mut self, _: &FightState) -> Action {
            std::thread::sleep(Duration::from_millis(std::mem::take(&mut self.0)));
            Action::act(FightAction::Idle)
        }
    }
    let first_tick = load_fixtures()
        .into_iter()
        .find(|fixture| fixture.request["state"]["phase"] == "fight")
        .unwrap();
    let timeout = first_tick.request["timeout_ms"].as_u64().unwrap();
    assert!(timeout > 500);
    let timing = |ms| named(&run_bigbadbots_checks(Slow(ms)), "bigbadbots_timing").clone();
    let check = timing(130);
    assert_eq!(check.severity, Severity::Warn);
    assert!(check.message.contains("100 ms response window 1 times"));
    assert_eq!(timing(timeout + 50).severity, Severity::Fail);
}
