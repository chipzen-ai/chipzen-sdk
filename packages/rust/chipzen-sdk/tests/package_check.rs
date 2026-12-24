//! The package check, the last step of `chipzen-sdk validate`.
//!
//! No Docker here: the Python package's `fake_docker.py` takes its place, and
//! runs the real message server and a small bot as plain processes. What the
//! server judges is tested in `packages/python/tests/test_package_check.py`.

use chipzen_sdk::cli::{Cli, Command as SdkCommand};
use chipzen_sdk::package_check::{last_line, package_check, Outcome, QUESTION};
use clap::Parser;
use std::path::{Path, PathBuf};
use std::process::Command;

const PYTHON: &str = if cfg!(windows) { "python" } else { "python3" };

fn repo(path: &str) -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../..")
        .join(path)
}

/// Run the check with a fake docker whose environment holds `settings`.
/// `answer` is what a person types; `None` when nobody is there.
fn check(wanted: Option<bool>, answer: Option<Option<&str>>, settings: &[(&str, &str)]) -> Outcome {
    let port = std::net::TcpListener::bind("127.0.0.1:0")
        .and_then(|listener| listener.local_addr())
        .unwrap()
        .port();
    // The settings go into the command, because tests share one environment.
    let mut start = format!("import os, runpy; os.environ['PKGCHECK_PORT'] = '{port}'; ");
    for (name, value) in settings {
        // A JSON string is also a Python string literal.
        let value = serde_json::to_string(value).unwrap();
        start += &format!("os.environ['{name}'] = {value}; ");
    }
    let fake = repo("python/tests/fake_docker.py");
    start += &format!("runpy.run_path(r'{}', run_name='__main__')", fake.display());

    let mut ask = |question: &str| {
        assert_eq!(question, QUESTION);
        answer.unwrap().map(str::to_string)
    };
    package_check(
        Path::new("a-bot"),
        wanted,
        if answer.is_some() {
            Some(&mut ask)
        } else {
            None
        },
        &[PYTHON, "-c", &start],
    )
}

fn assert_skip(outcome: Outcome, reason: &str) {
    assert!(
        matches!(&outcome, Outcome::Skip(why) if why.contains(reason)),
        "{outcome:?}"
    );
}

fn assert_pass(outcome: Outcome) {
    assert!(
        matches!(&outcome, Outcome::Pass(report) if report.contains("all 4 recorded questions in time")
            && report.contains("; at a table of three players, it connected after")),
        "{outcome:?}"
    );
}

#[test]
fn yes_runs_it() {
    for answer in ["\n", "y\n", " YES \r\n"] {
        assert_pass(check(None, Some(Some(answer)), &[]));
    }
}

#[test]
fn no_skips_it() {
    assert_skip(
        check(None, Some(Some("n\n")), &[]),
        "you chose to skip it; --package-check runs it",
    );
}

#[test]
fn nobody_to_ask_skips_it_and_names_the_flag() {
    let reason = "nobody here to ask; --package-check runs it";
    assert_skip(check(None, None, &[]), reason);
    assert_skip(check(None, Some(None), &[]), reason); // the input ended
}

#[test]
fn the_flags_do_not_ask() {
    // An answer of "n" would skip the first, an answer of "y" run the second.
    assert_pass(check(Some(true), Some(Some("n")), &[]));
    assert_skip(
        check(Some(false), Some(Some("y")), &[]),
        "--no-package-check was given",
    );
}

#[test]
fn no_docker_is_a_skip() {
    let outcome = package_check(Path::new("a-bot"), Some(true), None, &["no-such-docker"]);
    assert_skip(outcome, "it needs Docker, which is not installed");
}

#[test]
fn docker_that_cannot_run_it_is_a_skip() {
    let not_running = "Docker is not running";
    assert_skip(
        check(Some(true), None, &[("FAKE_DOCKER", "stopped")]),
        not_running,
    );
    assert_skip(
        check(Some(true), None, &[("FAKE_DOCKER", "windows")]),
        not_running,
    );
    assert_skip(
        check(Some(true), None, &[("FAKE_DOCKER", "no-server")]),
        "message server",
    );
    assert_skip(
        check(Some(true), None, &[("FAKE_BOT", "docker-error")]),
        "no such runtime",
    );
}

#[test]
fn a_bad_package_fails_with_the_reason() {
    for (name, value, reason) in [
        (
            "FAKE_BOT",
            "crash",
            "stopped before it was done; it exited with code 1",
        ),
        ("FAKE_BOT", "crash", "FileNotFoundError: ranges.json"),
        (
            "FAKE_BOT",
            "late",
            "too late: the bot was still answering question 1 of 4",
        ),
        (
            "FAKE_BOT",
            "illegal",
            "it answered 'dance'; the message offered fold, call, raise",
        ),
        ("FAKE_DOCKER", "no-build", "docker build failed"),
        ("FAKE_USER", "root", "runs as root"),
    ] {
        let outcome = check(Some(true), None, &[(name, value)]);
        assert!(
            matches!(&outcome, Outcome::Fail(why) if why.contains(reason)),
            "{outcome:?}"
        );
    }
}

fn check_output(says: &str, agent: &str) -> Outcome {
    let settings = [("FAKE_SAYS", says), ("FAKE_AGENT", agent)];
    check(Some(true), None, &settings)
}

#[test]
fn fails_a_bot_whose_answers_the_sdk_replaced() {
    let line = "chipzen-sdk: your bot's answer was replaced: decide() crashed: no file. \
                Sent check instead.";
    let outcome = check_output(line, "chipzen-sdk-rust/9.0.0");
    assert!(
        matches!(&outcome, Outcome::Fail(why) if why.starts_with(
            "the SDK had to answer in place of your bot: decide() crashed: no file. Sent check"
        )),
        "{outcome:?}"
    );
}

#[test]
fn fails_a_bot_that_crashes_only_with_three_players() {
    let line = "chipzen-sdk: your bot's answer was replaced: decide() crashed: x. Sent fold.";
    let outcome = check(Some(true), None, &[("FAKE_SAYS_THREE", line)]);
    assert!(
        matches!(&outcome, Outcome::Fail(why) if why.starts_with(
            "at a table of three players, the SDK had to answer in place of your bot: decide()"
        )),
        "{outcome:?}"
    );
}

/// chipzen-bot up to 0.7.0 leaves only the message Rust prints for a panic.
#[test]
fn a_panic_fails_only_with_an_sdk_that_hides_it() {
    let panic = "\nthread 'main' (7) panicked at src/main.rs:22:34:\nindex out of bounds";
    let hook = "chipzen-sdk: bot on_round_result() panicked; ignoring it and continuing";
    let old = "chipzen-sdk-rust/0.7.0";

    let outcome = check_output(panic, old);
    assert!(
        matches!(&outcome, Outcome::Fail(why) if why.contains("your bot panicked")
            && why.contains("(0.7.0) hides a panic") && why.contains("src/main.rs:22:34")),
        "{outcome:?}"
    );
    assert_pass(check_output(&format!("{panic}\n{hook}"), old));
    assert_pass(check_output(panic, "chipzen-sdk-rust/0.7.1"));
    assert_pass(check_output(panic, "my-own-client"));
}

#[test]
fn says_when_an_older_sdk_cannot_tell() {
    for (agent, unseen) in [
        ("chipzen-sdk-rust/0.7.0", true),
        ("chipzen-sdk-rust/0.6.3", true),
        ("my-own-client", true),
        ("chipzen-sdk-rust/0.7.1", false),
        ("chipzen-sdk-rust/0.8.0-rc.1", false),
        ("chipzen-sdk-rust/1.0.0", false),
    ] {
        let outcome = check_output("", agent);
        assert!(
            matches!(&outcome, Outcome::Pass(report)
                if report.contains("Not checked: whether the SDK") == unseen),
            "{agent}: {outcome:?}"
        );
    }
}

#[test]
fn starts_the_image_with_its_own_entrypoint_and_no_network_and_cleans_up() {
    let dir = tempfile::tempdir().unwrap();
    let log = dir.path().join("log");
    assert_pass(check(
        Some(true),
        None,
        &[("FAKE_DOCKER_LOG", log.to_str().unwrap())],
    ));
    let commands: Vec<Vec<String>> = std::fs::read_to_string(&log)
        .unwrap()
        .lines()
        .map(|line| serde_json::from_str(line).unwrap())
        .collect();
    let after = |command: &[String], flag: &str| {
        command[command.iter().position(|arg| arg == flag).unwrap() + 1].clone()
    };
    let image = after(commands.iter().find(|c| c[0] == "build").unwrap(), "-t");
    let runs: Vec<_> = commands.iter().filter(|c| c[0] == "run").collect();
    let (server, bot) = (runs[0], runs[1]);
    assert!(image.starts_with("pkgcheck-"));
    assert_eq!(bot.last(), Some(&image));
    assert_eq!(after(server, "--network"), "none");
    assert_eq!(
        after(bot, "--network"),
        format!("container:{}", after(server, "--name"))
    );
    assert_eq!(after(bot, "--memory"), "512m");
    assert_eq!(after(bot, "--cpus"), "0.25");
    assert_eq!(commands.last().unwrap()[..], ["rmi", "-f", &image]);
}

/// Recorded messages only: the files are the Python package's, byte for byte,
/// and the module uses nothing else of this crate or the bot library.
#[test]
fn holds_only_the_shared_recordings() {
    let source = Path::new(env!("CARGO_MANIFEST_DIR")).join("src");
    for file in ["server.py", "recordings.json"] {
        let original = repo("python/src/chipzen/fixtures/package_check").join(file);
        let copy = source.join("package_check").join(file);
        assert!(
            std::fs::read(copy).unwrap() == std::fs::read(original).unwrap(),
            "{file} differs"
        );
    }
    let code = std::fs::read_to_string(source.join("package_check.rs")).unwrap();
    assert!(!code.contains("crate::") && !code.contains("chipzen_bot"));
}

#[test]
fn ready_to_upload_only_after_a_passed_package() {
    let line = |outcome| last_line(0, Some(&outcome));
    assert!(line(Outcome::Pass(String::new())).ends_with("ready to upload."));
    assert_eq!(
        line(Outcome::Skip("why".into())),
        "The checks on your folder passed. Not checked: the finished package (why)."
    );
    assert!(line(Outcome::Fail(String::new())).starts_with("The finished package failed."));
    let failed = last_line(2, None);
    assert!(failed.starts_with("2 checks failed."));
    assert!(failed.ends_with("Not checked: the finished package."));
}

#[test]
fn the_command_line_has_both_flags() {
    for (flags, expected) in [
        (&["--package-check"][..], (true, false)),
        (&["--no-package-check"], (false, true)),
        (&["--package-check", "--no-package-check"], (false, true)),
        (&[], (false, false)),
    ] {
        let args = [&["chipzen-sdk", "validate", "."], flags].concat();
        let SdkCommand::Validate {
            package_check,
            no_package_check,
            ..
        } = Cli::parse_from(args).command
        else {
            panic!("not validate");
        };
        assert_eq!((package_check, no_package_check), expected);
    }
}

/// Runs `validate` on a copy of the starter; whether it succeeded and its last line.
fn validate_starter(flags: &[&str]) -> (bool, String) {
    let parent = tempfile::tempdir().unwrap();
    let bot = parent.path().join("bot");
    for (from, to) in [
        ("Cargo.toml", "Cargo.toml"),
        ("Dockerfile", "Dockerfile"),
        ("src/main.rs", "src/main.rs"),
        ("src/lib.rs", "src/lib.rs"),
    ] {
        let to = bot.join(to);
        std::fs::create_dir_all(to.parent().unwrap()).unwrap();
        std::fs::copy(repo("rust/starters/rust").join(from), to).unwrap();
    }
    let done = Command::new(env!("CARGO_BIN_EXE_chipzen-sdk"))
        .args(["validate", bot.to_str().unwrap()])
        .args(flags)
        .env("CI", "true")
        .env("DOCKER_HOST", "tcp://127.0.0.1:1") // installed or not, it does not run
        .output()
        .unwrap();
    let output = String::from_utf8_lossy(&done.stdout);
    let last = output.trim().lines().last().unwrap();
    (done.status.success(), last.to_string())
}

#[test]
fn the_command_line_without_a_terminal_skips_it_and_succeeds() {
    let (succeeded, last) = validate_starter(&[]);
    assert!(succeeded, "{last}");
    assert!(last.contains("nobody here to ask; --package-check runs it"));
}

#[test]
fn a_check_asked_for_that_cannot_run_is_a_failure() {
    let (succeeded, last) = validate_starter(&["--package-check"]);
    assert!(!succeeded, "{last}");
    assert!(last.contains("the package check you asked for could not run: "));
    assert!(last.contains("Docker") && last.ends_with("The finished package was not checked."));
}
