//! Big Bad Bots in the command line: `init --template bigbadbots`, what
//! `validate` checks, and the package check's recorded match.

use chipzen_bot::bigbadbots::{
    answer_text, call_of, load_fixtures, parse_bigbadbots_turn_request, BigBadBotsGameConfig,
    BigBadBotsTurnState,
};
use chipzen_bot::BigBadBotsBot;
use chipzen_sdk::package_check::{package_check_for, Outcome};
use chipzen_sdk::{
    scaffold_bigbadbots_bot, validate_bot, ScaffoldOptions, Severity, ValidateOptions,
};
use serde_json::Value;
use std::collections::BTreeMap;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;
use tempfile::tempdir;

fn repo(relative: &str) -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../..")
        .join(relative)
}

fn scaffolded(name: &str, parent: &Path) -> PathBuf {
    let opts = ScaffoldOptions {
        parent_dir: Some(parent.to_path_buf()),
    };
    scaffold_bigbadbots_bot(name, &opts).unwrap()
}

// ---------------------------------------------------------------------------
// init
// ---------------------------------------------------------------------------

/// Every file under `dir`, by its path with `/`.
fn files_under(dir: &Path) -> BTreeMap<String, Vec<u8>> {
    let mut files = BTreeMap::new();
    let mut pending = vec![dir.to_path_buf()];
    while let Some(folder) = pending.pop() {
        for path in fs::read_dir(&folder)
            .unwrap()
            .map(|entry| entry.unwrap().path())
        {
            if path.is_dir() {
                pending.push(path);
            } else {
                let name = path.strip_prefix(dir).unwrap().to_string_lossy();
                files.insert(name.replace('\\', "/"), fs::read(&path).unwrap());
            }
        }
    }
    files
}

/// `init --template bigbadbots` writes the starter folder, byte for byte and
/// file by file, with the project's name in Cargo.toml. If this fails, copy
/// the starter's files to `src/templates/bigbadbots/`.
#[test]
fn the_bigbadbots_template_is_the_starter() {
    let parent = tempdir().unwrap();
    let output = Command::new(env!("CARGO_BIN_EXE_chipzen-sdk"))
        .args(["init", "my_fighter", "--template", "bigbadbots", "--dir"])
        .arg(parent.path())
        .output()
        .unwrap();
    assert!(output.status.success());
    let said = String::from_utf8(output.stdout).unwrap();
    assert!(said.contains("src/bot.rs") && said.contains("not open for Big Bad Bots yet"));
    assert!(!said.contains("decide()"));

    let written = files_under(&parent.path().join("my_fighter"));
    let mut starter = files_under(&repo("rust/starters/bigbadbots/rusher"));
    let manifest = String::from_utf8(starter.remove("Cargo.toml").unwrap()).unwrap();
    let renamed = manifest.replacen("name = \"chipzen-rusher\"", "name = \"my_fighter\"", 1);
    assert_ne!(renamed, manifest);
    starter.insert("Cargo.toml".into(), renamed.into_bytes());
    let names = |files: &BTreeMap<String, Vec<u8>>| files.keys().cloned().collect::<Vec<_>>();
    assert_eq!(names(&written), names(&starter));
    for (name, contents) in &starter {
        assert!(written[name] == *contents, "{name} differs");
    }
}

#[test]
fn the_poker_template_is_the_default() {
    let parent = tempdir().unwrap();
    let init = |folder: &str, extra: &[&str]| {
        let dir = parent.path().join(folder);
        let output = Command::new(env!("CARGO_BIN_EXE_chipzen-sdk"))
            .args(["init", "a_bot", "--dir"])
            .arg(&dir)
            .args(extra)
            .output()
            .unwrap();
        assert!(output.status.success(), "{output:?}");
        files_under(&dir.join("a_bot"))
    };
    let default = init("default", &[]);
    assert!(default.contains_key("src/main.rs"));
    assert!(init("named", &["--template", "poker"]) == default);
}

#[test]
fn an_unknown_template_is_refused() {
    let output = Command::new(env!("CARGO_BIN_EXE_chipzen-sdk"))
        .args(["init", "a_bot", "--template", "teapot"])
        .output()
        .unwrap();
    assert!(!output.status.success());
    let said = String::from_utf8(output.stderr).unwrap();
    assert!(said.contains("[possible values: poker, bigbadbots]"));
}

/// The starter compiles and answers every recorded request.
#[test]
fn cargo_test_works_in_a_new_bigbadbots_project() {
    let parent = tempdir().unwrap();
    let dir = scaffolded("tested_fighter", parent.path());
    // This repo's chipzen-bot, not the published one.
    let sdk = repo("rust/chipzen-bot");
    let mut manifest = fs::read_to_string(dir.join("Cargo.toml")).unwrap();
    manifest += &format!("\n[patch.crates-io]\nchipzen-bot = {{ path = {sdk:?} }}\n");
    fs::write(dir.join("Cargo.toml"), manifest).unwrap();
    let output = Command::new(env!("CARGO"))
        .arg("test")
        .current_dir(&dir)
        .env("CARGO_TARGET_DIR", dir.join("target"))
        .env("RUSTFLAGS", "-D warnings")
        .output()
        .unwrap();
    let out = String::from_utf8_lossy(&output.stdout);
    let err = String::from_utf8_lossy(&output.stderr);
    assert!(output.status.success(), "{out}\n{err}");
    assert!(out.contains("1 passed"), "{out}");
}

#[path = "../../starters/bigbadbots/rusher/src/bot.rs"]
mod rusher;

/// The change the quickstart asks for is one line of the starter.
#[test]
fn the_quickstarts_diff_applies_to_the_starter() {
    let guide = fs::read_to_string(repo("../docs/BIGBADBOTS-QUICKSTART-RUST.md")).unwrap();
    let removed = guide.lines().find_map(|line| line.strip_prefix("-const "));
    let bot = fs::read_to_string(repo("rust/starters/bigbadbots/rusher/src/bot.rs")).unwrap();
    assert!(bot.contains(&format!("\nconst {}\n", removed.unwrap())));
}

/// `packages/common/rusher_answers.json`, which a Python test checks too.
#[test]
fn rusher_answers_as_the_python_starter_does() {
    let recorded = fs::read_to_string(repo("common/rusher_answers.json")).unwrap();
    let recorded: Value = serde_json::from_str(&recorded).unwrap();
    let config = BigBadBotsGameConfig::from_value(&recorded["game_config"]).unwrap();
    let mut fixtures = BTreeMap::<_, Vec<Value>>::new();
    for fixture in load_fixtures() {
        let call = call_of(&fixture.request).unwrap();
        fixtures.entry(call).or_default().push(fixture.request);
    }

    let mut bot = rusher::Rusher;
    let answers = recorded["answers"].as_array().unwrap();
    assert!(answers.len() > 200);
    for answer in answers {
        let index = answer["index"].as_u64().unwrap() as usize;
        let mut request = fixtures[answer["call"].as_str().unwrap()][index].clone();
        for (key, value) in answer["set"].as_object().unwrap() {
            match value.as_object() {
                Some(fields) => fields.iter().for_each(|(name, value)| {
                    request["state"][key][name] = value.clone();
                }),
                None => request["state"][key] = value.clone(),
            }
        }
        let state = parse_bigbadbots_turn_request(&request).unwrap();
        let action = match state.with_game_config(&config) {
            BigBadBotsTurnState::BodyShop(state) => bot.choose_body(&state),
            BigBadBotsTurnState::Auction(state) => bot.bid(&state),
            BigBadBotsTurnState::Fitting(state) => bot.fit(&state),
            BigBadBotsTurnState::Fight(state) => bot.act(&state),
            other => panic!("{other:?}"),
        };
        let sent: Value = serde_json::from_str(&answer_text(&request, &action)).unwrap();
        assert_eq!(sent["action"], answer["action"], "{answer}");
        assert_eq!(sent["params"], answer["params"], "{answer}");
    }
}

// ---------------------------------------------------------------------------
// validate
// ---------------------------------------------------------------------------

const COPY: &str = "COPY log_cap.py /opt/chipzen/log_cap.py\n";
const ENTRYPOINT: &str =
    r#"ENTRYPOINT ["python3", "-I", "-S", "-u", "/opt/chipzen/log_cap.py", "--"]"#;

/// The severity and message of each result by the name of the check, for the
/// starter changed by `change`.
fn validated(change: impl Fn(&Path)) -> BTreeMap<String, (Severity, String)> {
    let parent = tempdir().unwrap();
    let dir = scaffolded("changed_fighter", parent.path());
    change(&dir);
    let results = validate_bot(&dir, &ValidateOptions::default()).unwrap();
    let entry = |r: chipzen_sdk::ValidationResult| (r.name, (r.severity, r.message));
    results.into_iter().map(entry).collect()
}

/// The log-cap check's result, for the starter's Dockerfile with `from`
/// replaced by `to`.
fn log_cap_check(from: &str, to: &str) -> (Severity, String) {
    let mut results = validated(|dir| {
        let path = dir.join("Dockerfile");
        let text = fs::read_to_string(&path).unwrap();
        assert_eq!(text.matches(from).count(), 1, "{from:?}");
        fs::write(path, text.replace(from, to)).unwrap();
    });
    results.remove("bigbadbots_dockerfile").unwrap()
}

#[test]
fn the_starter_passes_every_check() {
    let results = validated(|_| {});
    for (name, (severity, message)) in &results {
        assert_eq!(*severity, Severity::Pass, "{name}: {message}");
    }
    assert!(results["act_method"].1.contains("src/bot.rs"));
    assert!(results.contains_key("bigbadbots_dockerfile"));
    assert!(!results.contains_key("decide_method"));
}

#[test]
fn a_bot_without_act_fails() {
    let results = validated(|dir| {
        let path = dir.join("src/bot.rs");
        let text = fs::read_to_string(&path).unwrap();
        fs::write(path, text.replace("fn act(", "fn react(")).unwrap();
    });
    let (severity, message) = &results["act_method"];
    assert_eq!(*severity, Severity::Fail);
    assert!(message.contains("fn act(...)"));
}

/// The Dockerfiles of the other SDKs' starters pass as well.
#[test]
fn every_starters_dockerfile_passes_the_log_cap_check() {
    for starter in [
        "python/starters/bigbadbots/rusher",
        "python/starters/bigbadbots/turtle",
        "python/starters/bigbadbots/zoner",
        "javascript/starters/bigbadbots/rusher",
    ] {
        let results = validated(|dir| {
            fs::copy(repo(starter).join("Dockerfile"), dir.join("Dockerfile")).unwrap();
        });
        let (severity, message) = &results["bigbadbots_dockerfile"];
        assert_eq!(*severity, Severity::Pass, "{starter}: {message}");
    }
}

#[test]
fn a_dockerfile_that_goes_around_the_log_cap_fails_with_the_fix() {
    let shell = "ENTRYPOINT python3 -I -S -u /opt/chipzen/log_cap.py --";
    let not_isolated = r#"ENTRYPOINT ["python3", "-u", "/opt/chipzen/log_cap.py", "--"]"#;
    let bare = r#"ENTRYPOINT ["dumb-init", "/bot/bot"]"#;
    let later = format!("{ENTRYPOINT}\n{bare}");
    let in_builder = "FROM debian:12-slim\n";
    for (from, to, reason) in [
        (
            ENTRYPOINT,
            bare,
            r#"its ENTRYPOINT is ["dumb-init", "/bot/bot"]"#,
        ),
        (ENTRYPOINT, &later, "its ENTRYPOINT is [\"dumb-init\""),
        (ENTRYPOINT, shell, "its ENTRYPOINT is python3 -I"),
        (
            ENTRYPOINT,
            not_isolated,
            r#"its ENTRYPOINT is ["python3", "-u""#,
        ),
        (ENTRYPOINT, "", "sets no ENTRYPOINT"),
        (COPY, "", "does not copy log_cap.py"),
        (COPY, "COPY log_cap.py /bot/\n", "does not copy log_cap.py"),
        (
            COPY,
            "COPY bot.toml /opt/chipzen/\n",
            "does not copy log_cap.py",
        ),
        (
            COPY,
            "# COPY log_cap.py /opt/chipzen/log_cap.py\n",
            "does not copy log_cap.py",
        ),
        (
            COPY,
            "COPY wrap.py /opt/chipzen/log_cap.py\n",
            "there is no wrap.py",
        ),
        // Only what the final stage does counts.
        (
            in_builder,
            &format!("{COPY}{ENTRYPOINT}\n{in_builder}\nFROM scratch\n"),
            "",
        ),
    ] {
        let (severity, message) = log_cap_check(from, to);
        if reason.is_empty() {
            assert_eq!(severity, Severity::Pass, "{message}");
            continue;
        }
        assert_eq!(severity, Severity::Fail, "{to}");
        assert!(message.contains(reason), "{message}");
        assert!(
            message.starts_with("Big Bad Bots images must start through the log-cap wrapper: ")
                && message.contains(ENTRYPOINT)
                && message.ends_with("put your bot command in CMD."),
            "{message}"
        );
    }
    let missing = validated(|dir| fs::remove_file(dir.join("log_cap.py")).unwrap());
    let (severity, message) = &missing["bigbadbots_dockerfile"];
    assert_eq!(*severity, Severity::Fail);
    assert!(message.contains("there is no log_cap.py in "));
}

#[test]
fn other_ways_to_write_the_same_dockerfile_pass() {
    let python = ENTRYPOINT.replace("python3", "python");
    let continued = ENTRYPOINT.replace("[", "\\\n  # the wrapper\n  [");
    let heredoc = format!("RUN <<EOF\nENTRYPOINT /bin/sh\nFROM scratch\nEOF\n{ENTRYPOINT}");
    for (from, to) in [
        (ENTRYPOINT, python.as_str()),
        (ENTRYPOINT, &continued),
        (ENTRYPOINT, &heredoc),
        (COPY, "copy --chmod=0444 log_cap.py /opt/chipzen/\n"),
        (COPY, "COPY [\"log_cap.py\", \"/opt/chipzen/log_cap.py\"]\n"),
        (COPY, "ADD ./log_cap.py bot.toml /opt/chipzen\n"),
        (COPY, "COPY --from=builder /w.py /opt/chipzen/log_cap.py\n"),
    ] {
        let (severity, message) = log_cap_check(from, to);
        assert_eq!(severity, Severity::Pass, "{to}\n{message}");
    }
}

#[test]
fn a_missing_dockerfile_names_the_template() {
    let results = validated(|dir| fs::remove_file(dir.join("Dockerfile")).unwrap());
    let (severity, message) = &results["dockerfile"];
    assert_eq!(*severity, Severity::Fail);
    assert!(message.contains("--template bigbadbots"));
    assert!(!results.contains_key("bigbadbots_dockerfile"));
}

// ---------------------------------------------------------------------------
// The package check (no Docker: the Python package's fake takes its place)
// ---------------------------------------------------------------------------

/// Run the check with a fake docker whose environment holds `settings`.
fn package(game: &str, settings: &[(&str, &str)]) -> Outcome {
    let mut start = String::from("import os, runpy; ");
    for (name, value) in settings {
        start += &format!("os.environ[{name:?}] = {value:?}; ");
    }
    let fake = repo("python/tests/fake_docker.py");
    start += &format!("runpy.run_path(r'{}', run_name='__main__')", fake.display());
    let python = if cfg!(windows) { "python" } else { "python3" };
    let docker = [python, "-c", &start];
    package_check_for(game, Path::new("a-bot"), Some(true), None, &docker)
}

#[test]
fn the_package_plays_the_recorded_match() {
    let agent = ("FAKE_AGENT", "chipzen-sdk-rust/9.0.0");
    let outcome = package("bigbadbots", &[agent]);
    // One table of two: no second start, unlike poker.
    assert!(
        matches!(&outcome, Outcome::Pass(report)
            if report.contains("recorded questions in time") && !report.contains("three players")
                && !report.contains("Not checked")),
        "{outcome:?}"
    );
    let line = "chipzen-sdk: your bot's answer was replaced: act() panicked: x. Sent idle instead.";
    let outcome = package("bigbadbots", &[agent, ("FAKE_SAYS", line)]);
    assert!(
        matches!(&outcome, Outcome::Fail(why)
            if why.starts_with("the SDK had to answer in place of your bot: act() panicked")),
        "{outcome:?}"
    );
    let outcome = package("teapot", &[]);
    assert!(matches!(&outcome, Outcome::Skip(why) if why.contains("no recording of teapot")));
}

/// The command line picks the game by itself.
#[test]
fn validate_tells_a_big_bad_bots_bot_from_a_poker_bot() {
    let parent = tempdir().unwrap();
    let dir = scaffolded("told_apart", parent.path());
    // This repo's chipzen-bot, not the published one.
    let sdk = repo("rust/chipzen-bot");
    let mut manifest = fs::read_to_string(dir.join("Cargo.toml")).unwrap();
    manifest += &format!("\n[patch.crates-io]\nchipzen-bot = {{ path = {sdk:?} }}\n");
    fs::write(dir.join("Cargo.toml"), manifest).unwrap();
    let output = Command::new(env!("CARGO_BIN_EXE_chipzen-sdk"))
        .args(["validate", "--no-package-check", "--no-color"])
        .arg(&dir)
        .output()
        .unwrap();
    let said = String::from_utf8(output.stdout).unwrap();
    assert!(output.status.success(), "{said}");
    assert!(said.contains("do not call your bot's methods") && !said.contains("decide()"));
}
