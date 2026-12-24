//! Big Bad Bots models, against the messages the protocol doc publishes and
//! the recorded fixtures.

use chipzen_bot::bigbadbots::{
    load_fixtures, parse_bigbadbots_turn_request, published_rule_set, rule_set_warnings,
    verify_seed, BigBadBotsGameConfig, BigBadBotsTurnState, FightAction, FightState, RuleSet,
    Winner, FIGHT_ACTIONS,
};
use chipzen_bot::{Action, ActionKind};
use serde_json::{json, Value};
use std::time::Duration;

/// Every JSON object the protocol doc publishes.
fn published() -> Vec<Value> {
    let path = concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/../../../docs/protocol/BIGBADBOTS-GAME-STATE-PROTOCOL.md"
    );
    let text = std::fs::read_to_string(path).unwrap().replace("\r\n", "\n");
    text.split("```json\n")
        .skip(1)
        .map(|rest| serde_json::from_str(rest.split("\n```").next().unwrap()).unwrap())
        .collect()
}

fn request(phase: &str) -> Value {
    published()
        .into_iter()
        .find(|m| m["type"] == "turn_request" && m["state"]["phase"] == phase)
        .unwrap()
}

fn game_config() -> Value {
    published()
        .into_iter()
        .find(|message| message.get("rule_set_id").is_some())
        .unwrap()
}

fn fight(message: &Value) -> FightState {
    match parse_bigbadbots_turn_request(message).unwrap() {
        BigBadBotsTurnState::Fight(state) => *state,
        other => panic!("not a fight: {other:?}"),
    }
}

/// Equal, with `12` and `12.0` the same number.
fn assert_same(a: &Value, b: &Value) {
    match (a, b) {
        (Value::Number(x), Value::Number(y)) => assert_eq!(x.as_f64(), y.as_f64()),
        (Value::Array(x), Value::Array(y)) => {
            assert_eq!(x.len(), y.len());
            x.iter().zip(y).for_each(|(x, y)| assert_same(x, y));
        }
        (Value::Object(x), Value::Object(y)) => {
            assert!(x.keys().eq(y.keys()), "{a} and {b}");
            x.iter().for_each(|(key, x)| assert_same(x, &y[key]));
        }
        _ => assert_eq!(a, b),
    }
}

fn error_of(message: &Value) -> String {
    parse_bigbadbots_turn_request(message)
        .unwrap_err()
        .to_string()
}

#[test]
fn every_published_and_recorded_request_round_trips() {
    let mut requests: Vec<Value> = load_fixtures().into_iter().map(|f| f.request).collect();
    requests.extend(
        published()
            .into_iter()
            .filter(|m| m["type"] == "turn_request"),
    );
    assert!(requests.len() > 100);
    for message in requests {
        let state = parse_bigbadbots_turn_request(&message).unwrap();
        assert_same(&state.to_state(), &message["state"]);
        assert_eq!(state.request_id(), message["request_id"]);
        assert_eq!(state.phase(), message["state"]["phase"]);
        assert_eq!(json!(state.timeout_ms()), message["timeout_ms"]);
        assert_eq!(json!(state.valid_actions()), message["valid_actions"]);
    }
}

#[test]
fn each_phase_has_its_own_state() {
    let parse = |phase: &str| parse_bigbadbots_turn_request(&request(phase)).unwrap();
    match parse("body_shop") {
        BigBadBotsTurnState::BodyShop(state) => {
            assert_eq!(state.offer.len(), state.me.offer.len());
            assert!(state.me.body.is_none() && state.opp.offer.is_empty());
        }
        other => panic!("{other:?}"),
    }
    match parse("auction") {
        BigBadBotsTurnState::Auction(state) => assert!(!state.lot.slot.is_empty()),
        other => panic!("{other:?}"),
    }
    match parse("fitting") {
        BigBadBotsTurnState::Fitting(state) => {
            assert_eq!(state.me.fitted.len(), state.slots.len());
            assert_eq!(state.lot_index, state.lots_total);
            let winners: Vec<_> = state.history.iter().map(|lot| lot.winner).collect();
            assert!(winners.contains(&Some(Winner::Me)) || winners.contains(&Some(Winner::Opp)));
        }
        other => panic!("{other:?}"),
    }
    let state = fight(&request("fight"));
    assert_eq!(state.walls.len(), 2);
    assert_eq!(state.opp.action.as_deref(), Some("attack"));
    assert_eq!(state.opp.frames_left, None);
}

#[test]
fn a_missing_or_mistyped_field_is_an_error_that_names_it() {
    let base = request("fight");
    let with = |pointer: &str, value: Value| {
        let mut message = base.clone();
        *message.pointer_mut(pointer).unwrap() = value;
        error_of(&message)
    };
    let mut message = base.clone();
    message["state"].as_object_mut().unwrap().remove("tick");
    assert_eq!(
        error_of(&message),
        "turn_request.state: missing required field \"tick\""
    );
    let mut message = base.clone();
    message["state"]["me"]
        .as_object_mut()
        .unwrap()
        .remove("action");
    assert_eq!(
        error_of(&message),
        "turn_request.state.me: missing required field \"action\""
    );
    assert_eq!(
        with("/state/me/x", json!("left")),
        "turn_request.state.me.x: expected a finite number, got \"left\""
    );
    // Every integer is a JSON integer, and a boolean is no number.
    assert!(with("/state/tick", json!(12.0)).ends_with("expected an integer, got 12.0"));
    assert!(with("/state/distance", json!(true)).contains("a finite number"));
    assert!(with("/state/opp/special_used", json!(0)).contains("opp.special_used: expected a bool"));
    assert!(with("/state/walls", json!([0.0, null])).contains("an array of finite numbers"));
    assert!(with("/state/phase", json!("tea")).contains("a Big Bad Bots phase"));
    assert!(with("/state", json!([])).contains("turn_request.state: expected an object"));
    let mut message = request("body_shop");
    message["state"]["offer"][1]["cost"] = json!(null);
    assert!(error_of(&message).starts_with("turn_request.state.offer[1].cost: expected an int"));
}

#[test]
fn an_unknown_key_is_ignored() {
    let mut message = request("fight");
    message["state"]["weather"] = json!("rain");
    message["state"]["me"]["mood"] = json!(3);
    assert_eq!(fight(&message), fight(&request("fight")));
}

#[test]
fn the_game_config_is_typed() {
    let mut raw = game_config();
    let config = BigBadBotsGameConfig::from_match_start(&json!({ "game_config": raw })).unwrap();
    assert_eq!(config.rule_set_id, "bigbadbots-1.0");
    let clock = config.response_clock.clone().unwrap();
    assert_eq!((clock.deadline_ms, clock.time_bank_ms), (250, 3000));
    assert_eq!(clock.bank_scope, "match");
    assert_eq!(
        (&config.engine_version, &config.seed_commitment),
        (&None, &None)
    );
    assert_eq!(config.to_value(), raw); // no key the server did not send

    raw["engine_version"] = json!("1.2.0");
    raw["seed_commitment"] = json!("ab".repeat(32));
    raw.as_object_mut().unwrap().remove("response_clock"); // an older server
    let config = BigBadBotsGameConfig::from_value(&raw).unwrap();
    assert_eq!(config.engine_version.as_deref(), Some("1.2.0"));
    assert_eq!(config.response_clock, None);
    assert_eq!(config.to_value(), raw);

    for (key, value, expected) in [
        (
            "variant",
            json!("chess"),
            "game_config.variant: expected \"bigbadbots\"",
        ),
        (
            "engine_version",
            json!(1),
            "engine_version: expected a string or null",
        ),
        (
            "response_clock",
            json!({}),
            "response_clock: missing required field \"deadline_ms\"",
        ),
        (
            "response_clock",
            json!({ "deadline_ms": 0, "time_bank_ms": 2000, "bank_scope": "match" }),
            "response_clock.deadline_ms: expected a positive integer, got 0",
        ),
        (
            "response_clock",
            json!({ "deadline_ms": 250, "time_bank_ms": -1, "bank_scope": "match" }),
            "response_clock.time_bank_ms: expected an integer of 0 or more, got -1",
        ),
        ("rule_set", json!([]), "rule_set: expected an object"),
    ] {
        let mut wrong = raw.clone();
        wrong[key] = value;
        let error = BigBadBotsGameConfig::from_value(&wrong)
            .unwrap_err()
            .to_string();
        assert!(error.contains(expected), "{error}");
    }

    // An empty bank is a clock too.
    let mut empty = raw.clone();
    empty["response_clock"] =
        json!({ "deadline_ms": 250, "time_bank_ms": 0, "bank_scope": "match" });
    let config = BigBadBotsGameConfig::from_value(&empty).unwrap();
    assert_eq!(config.response_clock.unwrap().time_bank_ms, 0);
}

#[test]
fn a_seed_is_checked_against_its_commitment() {
    // The protocol doc's worked example, section 4.1.1.
    let commitment = "86caf2891ddf3637db400733ce70329093a94354887c255c1308e60656b827d6";
    let nonce = "ab".repeat(32);
    assert!(verify_seed(commitment, 5096, &nonce));
    assert!(!verify_seed(commitment, 5097, &nonce));
    assert!(!verify_seed(commitment, 5096, &"ba".repeat(32)));
    // Exact up to the largest seed, where a double is not.
    let largest = i64::MAX as u64;
    assert!(!verify_seed(commitment, largest, &nonce));
}

#[test]
fn the_fight_clock_is_the_response_clocks() {
    let mut message = request("fight");
    message["timeout_ms"] = json!(2250);
    let mut raw = game_config();
    let clock = |message: &Value, raw: &Value| {
        let config = BigBadBotsGameConfig::from_value(raw).unwrap();
        let state = parse_bigbadbots_turn_request(message).unwrap();
        match state.with_game_config(&config) {
            BigBadBotsTurnState::Fight(state) => state.clock.map(|c| (c.window_ms, c.my_bank_ms)),
            other => panic!("{other:?}"),
        }
    };
    // Rule set 1.0 says 100 ms; the platform's clock overrides it.
    assert_eq!(raw["rule_set"]["deadline"]["deadline_ms"], 100);
    assert_eq!(clock(&message, &raw), Some((250, 2000)));
    raw.as_object_mut().unwrap().remove("response_clock");
    assert_eq!(clock(&message, &raw), Some((100, 2150)));
    message["timeout_ms"] = json!(60); // asked again after a reconnect
    assert_eq!(clock(&message, &raw), Some((100, 0)));
    raw["rule_set"] = json!({});
    assert_eq!(clock(&message, &raw), None);
    assert_eq!(fight(&message).clock, None);
}

#[test]
fn time_left_counts_down_and_stops_at_zero() {
    let mut message = request("fight");
    message["timeout_ms"] = json!(60_000);
    let state = fight(&message);
    std::thread::sleep(Duration::from_millis(30));
    let left = state.time_left_ms();
    assert!((50_000..=59_970).contains(&left), "{left}");
    message["timeout_ms"] = json!(10);
    let state = parse_bigbadbots_turn_request(&message).unwrap();
    std::thread::sleep(Duration::from_millis(30));
    assert_eq!(state.time_left_ms(), 0);
    message = request("auction");
    message["timeout_ms"] = json!(60_000);
    assert!(
        parse_bigbadbots_turn_request(&message)
            .unwrap()
            .time_left_ms()
            > 50_000
    );
}

#[test]
fn a_rule_set_is_typed_and_keeps_its_whole_table() {
    let mut raw = game_config()["rule_set"].clone();
    raw["moves"] = json!({ "throw": { "startup": 3 } });
    let rules = RuleSet::from_rule_set("bigbadbots-1.0", &raw).unwrap();
    assert_eq!(rules.gearup.budget, 1000);
    assert_eq!(rules.arena.start_x, [4.0, 8.0]);
    assert_eq!(rules.rounds.round_ticks, 600);
    assert_eq!(rules.rounds.timeout_tiebreak, "hp_pct"); // left out in 1.0
    assert!(!rules.rounds.closing_walls());
    assert_eq!(rules.forfeit.grace_seconds, 5.0);
    assert!(rules.deadline.miss_counts_toward_forfeit);
    assert_eq!(rules.params["moves"]["throw"]["startup"], 3);
    raw["rounds"].as_object_mut().unwrap().remove("max_rounds");
    let error = RuleSet::from_rule_set("x", &raw).unwrap_err().to_string();
    assert_eq!(
        error,
        "rule_set.rounds: missing required field \"max_rounds\""
    );
}

#[test]
fn a_part_is_looked_up_by_id() {
    let mut table = published_rule_set("bigbadbots-1.3")
        .unwrap()
        .sections
        .clone();
    let without = RuleSet::from_rule_set("x", &table).unwrap();
    assert_eq!(without.part("spring"), None);

    table["parts"] = json!({
        "spring": {"slot": "legs", "bonus": {"speed": 20, "stamina": -5}, "effects": {}},
        "stabilizer": {"slot": "head", "effects": {"recovery": -1}},
        "broken": {"slot": 7},
    });
    let rules = RuleSet::from_rule_set("x", &table).unwrap();
    let spring = rules.part("spring").unwrap();
    assert_eq!(
        (spring.id.as_str(), spring.slot.as_str()),
        ("spring", "legs")
    );
    assert_eq!(
        (spring.bonus["speed"], spring.bonus["stamina"]),
        (20.0, -5.0)
    );
    let stabilizer = rules.part("stabilizer").unwrap();
    assert!(stabilizer.bonus.is_empty() && stabilizer.effects["recovery"] == -1.0);
    assert_eq!((rules.part("broken"), rules.part("unknown")), (None, None));
}

#[test]
fn every_published_rule_set_reads_and_matches_itself() {
    for id in chipzen_bot::bigbadbots::published_rule_set_ids() {
        let published = published_rule_set(id).unwrap();
        let rules = RuleSet::from_rule_set(id, &published.sections).unwrap();
        assert_eq!(rules.published(), Some(published));
        assert_eq!(rule_set_warnings(&rules), Vec::<String>::new());
        assert_eq!(published.sha256.len(), 64);
    }
    let typed = |id| RuleSet::from_rule_set(id, &published_rule_set(id).unwrap().sections);
    let rules = typed("bigbadbots-1.3").unwrap();
    assert_eq!(rules.deadline.deadline_ms, 250);
    assert_eq!(rules.rounds.timeout_tiebreak, "damage");
    assert!(!rules.rounds.closing_walls());
    assert!(typed("bigbadbots-1.1").unwrap().rounds.closing_walls());
}

#[test]
fn an_unknown_or_changed_rule_set_is_a_warning_and_the_servers_numbers_stand() {
    let sections = &published_rule_set("bigbadbots-1.3").unwrap().sections;
    let rules = RuleSet::from_rule_set("bigbadbots-9.9", sections).unwrap();
    assert_eq!(rules.published(), None);
    let warnings = rule_set_warnings(&rules);
    assert_eq!(warnings.len(), 1);
    assert!(warnings[0].contains("\"bigbadbots-9.9\" is not one this SDK release knows"));
    assert!(warnings[0].contains("bigbadbots-1.0, bigbadbots-1.1"));

    let mut changed = sections.clone();
    let budget = changed["gearup"]["budget"].clone();
    changed["gearup"]["budget"] = json!(7);
    let rules = RuleSet::from_rule_set("bigbadbots-1.3", &changed).unwrap();
    assert_eq!(rules.gearup.budget, 7);
    let warnings = rule_set_warnings(&rules);
    assert!(
        warnings.iter().any(|w| w.contains(&format!(
            "rule_set.gearup.budget is 7 (published: {budget}); playing on match_start's value"
        ))),
        "{warnings:?}"
    );
}

#[test]
fn the_actions_go_out_as_the_protocol_publishes_them() {
    let wire = |action: Action| {
        let (name, params) = action.to_wire();
        (name.to_string(), params)
    };
    let answers: Vec<(String, Value)> = published()
        .iter()
        .filter(|m| m["type"] == "turn_action")
        .map(|m| {
            (
                m["action"].as_str().unwrap().to_string(),
                m["params"].clone(),
            )
        })
        .collect();
    assert_eq!(answers.len(), 4);
    let body = answers[0].1["body"].as_str().unwrap();
    assert_eq!(wire(Action::choose_body(body)), answers[0]);
    let amount = answers[1].1["amount"].as_i64().unwrap();
    assert_eq!(wire(Action::bid(amount)), answers[1]);
    let fitting = answers[2].1["fit"].as_object().unwrap().iter();
    let fitting = fitting.map(|(slot, part)| (slot.parse().unwrap(), part.as_str().unwrap()));
    assert_eq!(wire(Action::fit(fitting)), answers[2]);
    let act = FightAction::parse(&answers[3].0).unwrap();
    assert_eq!(wire(Action::act(act)), (answers[3].0.clone(), json!({})));

    for action in FIGHT_ACTIONS {
        let kind = Action::act(action).kind();
        assert_eq!(ActionKind::parse(kind.as_str()), Some(kind));
        assert_eq!(FightAction::parse(&action.to_string()), Some(action));
    }
    for kind in [ActionKind::ChooseBody, ActionKind::Bid, ActionKind::Fit] {
        assert_eq!(ActionKind::parse(kind.as_str()), Some(kind));
    }
    assert_eq!(FightAction::parse("bid"), None);
    let names: Vec<&str> = FIGHT_ACTIONS.iter().map(FightAction::as_str).collect();
    assert_eq!(json!(names), request("fight")["valid_actions"]);
}
