use chipzen_sdk::{
    check_compiles, scaffold_bot, validate_bot, ScaffoldOptions, Severity, ValidateOptions,
};
use std::fs;
use std::path::Path;
use tempfile::tempdir;

fn scaffolded(name: &str, parent: &Path) -> std::path::PathBuf {
    let opts = ScaffoldOptions {
        parent_dir: Some(parent.to_path_buf()),
    };
    scaffold_bot(name, &opts).unwrap()
}

fn write(path: &Path, contents: &str) {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent).unwrap();
    }
    fs::write(path, contents).unwrap();
}

fn names_with_severity(results: &[chipzen_sdk::ValidationResult], sev: Severity) -> Vec<&str> {
    results
        .iter()
        .filter(|r| r.severity == sev)
        .map(|r| r.name.as_str())
        .collect()
}

#[test]
fn scaffolded_bot_passes_every_static_check() {
    let parent = tempdir().unwrap();
    let dir = scaffolded("scaffold_for_validate", parent.path());
    let results = validate_bot(&dir, &ValidateOptions::default()).unwrap();

    let passes = names_with_severity(&results, Severity::Pass);
    let fails = names_with_severity(&results, Severity::Fail);
    assert!(fails.is_empty(), "expected no fails, got: {fails:?}");
    assert!(passes.contains(&"size"));
    assert!(passes.contains(&"file_structure"));
    assert!(passes.contains(&"cargo_metadata"));
    assert!(passes.contains(&"imports"));
    assert!(passes.contains(&"bot_impl"));
    assert!(passes.contains(&"decide_method"));
    assert!(passes.contains(&"dockerfile"));
    assert!(passes.contains(&"entry_main"));
}

#[test]
fn validate_reports_missing_path() {
    let parent = tempdir().unwrap();
    let results = validate_bot(
        &parent.path().join("does-not-exist"),
        &ValidateOptions::default(),
    )
    .unwrap();
    assert_eq!(results[0].severity, Severity::Fail);
    assert_eq!(results[0].name, "file_structure");
}

#[test]
fn validate_reports_missing_cargo_toml() {
    let parent = tempdir().unwrap();
    let dir = parent.path().join("empty_dir");
    fs::create_dir(&dir).unwrap();
    let results = validate_bot(&dir, &ValidateOptions::default()).unwrap();
    let fails = names_with_severity(&results, Severity::Fail);
    assert!(fails.contains(&"file_structure"));
}

#[test]
fn validate_reports_missing_chipzen_bot_dependency() {
    let parent = tempdir().unwrap();
    let dir = parent.path().join("no_dep_bot");
    fs::create_dir(&dir).unwrap();
    write(
        &dir.join("Cargo.toml"),
        r#"[package]
name = "no_dep_bot"
version = "0.1.0"
edition = "2021"

[dependencies]
serde = "1"
"#,
    );
    write(
        &dir.join("src").join("main.rs"),
        "fn main() {} impl Bot for X {} fn decide() {}",
    );
    let results = validate_bot(&dir, &ValidateOptions::default()).unwrap();
    let imports_fail = results
        .iter()
        .find(|r| r.name == "imports" && r.severity == Severity::Fail)
        .expect("expected imports fail when chipzen-bot is missing");
    assert!(imports_fail.message.contains("chipzen-bot"));
}

#[test]
fn validate_reports_blocked_dependencies() {
    let parent = tempdir().unwrap();
    let dir = parent.path().join("blocked_deps");
    fs::create_dir(&dir).unwrap();
    write(
        &dir.join("Cargo.toml"),
        r#"[package]
name = "blocked_deps"
version = "0.1.0"
edition = "2021"

[dependencies]
chipzen-bot = "0.2"
pnet = "0.34"
"#,
    );
    write(
        &dir.join("src").join("main.rs"),
        "use chipzen_bot::*; impl Bot for X {} fn decide() {}",
    );
    let results = validate_bot(&dir, &ValidateOptions::default()).unwrap();
    let imports = results.iter().find(|r| r.name == "imports").unwrap();
    assert_eq!(imports.severity, Severity::Fail);
    assert!(imports.message.contains("pnet"));
}

#[test]
fn validate_warns_on_fs_friendly_dependencies_without_failing_run() {
    let parent = tempdir().unwrap();
    let dir = parent.path().join("warn_deps");
    fs::create_dir(&dir).unwrap();
    write(
        &dir.join("Cargo.toml"),
        r#"[package]
name = "warn_deps"
version = "0.1.0"
edition = "2021"

[dependencies]
chipzen-bot = "0.2"
tempfile = "3"
"#,
    );
    write(
        &dir.join("src").join("main.rs"),
        "impl Bot for X {} fn decide() {} fn main() { run_bot(url, X, options); }",
    );
    write(&dir.join("Dockerfile"), "FROM debian\nCMD [\"/bot\"]\n");
    let results = validate_bot(&dir, &ValidateOptions::default()).unwrap();
    let warns = names_with_severity(&results, Severity::Warn);
    assert!(warns.contains(&"imports"));
    assert!(names_with_severity(&results, Severity::Fail).is_empty());
}

#[test]
fn validate_reports_missing_bot_impl() {
    let parent = tempdir().unwrap();
    let dir = parent.path().join("no_bot_impl");
    fs::create_dir(&dir).unwrap();
    write(
        &dir.join("Cargo.toml"),
        r#"[package]
name = "no_bot_impl"
version = "0.1.0"
edition = "2021"

[dependencies]
chipzen-bot = "0.2"
"#,
    );
    write(
        &dir.join("src").join("main.rs"),
        "// Just a comment about Bot for ... but no actual impl.\nfn main() {}",
    );
    let results = validate_bot(&dir, &ValidateOptions::default()).unwrap();
    let bot_impl = results.iter().find(|r| r.name == "bot_impl").unwrap();
    assert_eq!(bot_impl.severity, Severity::Fail);
}

#[test]
fn validate_reports_missing_decide_method() {
    let parent = tempdir().unwrap();
    let dir = parent.path().join("no_decide");
    fs::create_dir(&dir).unwrap();
    write(
        &dir.join("Cargo.toml"),
        r#"[package]
name = "no_decide"
version = "0.1.0"
edition = "2021"

[dependencies]
chipzen-bot = "0.2"
"#,
    );
    write(
        &dir.join("src").join("main.rs"),
        "impl Bot for X { /* fn decide -- in a comment, not real */ }",
    );
    let results = validate_bot(&dir, &ValidateOptions::default()).unwrap();
    let decide = results.iter().find(|r| r.name == "decide_method").unwrap();
    assert_eq!(decide.severity, Severity::Fail);
}

#[test]
fn validate_handles_unparseable_cargo_toml() {
    let parent = tempdir().unwrap();
    let dir = parent.path().join("bad_toml");
    fs::create_dir(&dir).unwrap();
    write(&dir.join("Cargo.toml"), "this is not valid TOML {{{");
    write(&dir.join("src").join("main.rs"), "fn main() {}");
    let results = validate_bot(&dir, &ValidateOptions::default()).unwrap();
    let fails = names_with_severity(&results, Severity::Fail);
    assert!(fails.contains(&"cargo_metadata"));
}

/// The `(name, message)` of every failure, for a scaffold changed by `change`.
fn fails_after(change: impl Fn(&Path)) -> Vec<(String, String)> {
    let parent = tempdir().unwrap();
    let dir = scaffolded("changed_bot", parent.path());
    change(&dir);
    validate_bot(&dir, &ValidateOptions::default())
        .unwrap()
        .into_iter()
        .filter(|r| r.severity == Severity::Fail)
        .map(|r| (r.name, r.message))
        .collect()
}

fn edit(path: &Path, from: &str, to: &str) {
    let text = fs::read_to_string(path).unwrap();
    assert!(text.contains(from), "{from:?} not in {}", path.display());
    fs::write(path, text.replace(from, to)).unwrap();
}

fn repo_dir(relative: &str) -> std::path::PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join(relative)
}

#[test]
fn the_repo_starter_with_its_bot_in_lib_rs_passes() {
    let starter = repo_dir("../starters/rust");
    let results = validate_bot(&starter, &ValidateOptions::default()).unwrap();
    assert!(names_with_severity(&results, Severity::Fail).is_empty());
    let bot_impl = results.iter().find(|r| r.name == "bot_impl").unwrap();
    assert!(bot_impl.message.contains("src/lib.rs"));
    let entry_main = results.iter().find(|r| r.name == "entry_main").unwrap();
    assert!(entry_main.message.contains("src/main.rs"));
}

#[test]
fn the_reference_bot_lacks_only_its_dockerfile() {
    // It ships none on purpose (see its README).
    let example = repo_dir("../../../examples/reference-bot-rust");
    let results = validate_bot(&example, &ValidateOptions::default()).unwrap();
    assert_eq!(
        names_with_severity(&results, Severity::Fail),
        ["dockerfile"]
    );
}

#[test]
fn a_bot_in_a_module_of_its_own_is_found() {
    let fails = fails_after(|dir| {
        let main = dir.join("src").join("main.rs");
        edit(&main, "impl Bot for MyBot {", "impl MyBot {");
        edit(&main, "fn decide", "fn think");
        write(
            &dir.join("src").join("strategy").join("mod.rs"),
            "impl Bot for MyBot { fn decide(&mut self) {} }",
        );
    });
    assert_eq!(fails, []);
}

#[test]
fn a_missing_dockerfile_fails() {
    let fails = fails_after(|dir| fs::remove_file(dir.join("Dockerfile")).unwrap());
    assert_eq!(fails.len(), 1);
    assert_eq!(fails[0].0, "dockerfile");
    assert!(fails[0].1.starts_with("No Dockerfile in "));
}

#[test]
fn a_dockerfile_that_starts_nothing_fails() {
    let fails = fails_after(|dir| {
        edit(
            &dir.join("Dockerfile"),
            "ENTRYPOINT [\"dumb-init\", \"/bot/bot\"]",
            "",
        )
    });
    assert_eq!(fails.len(), 1);
    assert!(fails[0].1.contains("no ENTRYPOINT or CMD"));
}

#[test]
fn a_dockerfile_that_builds_another_binary_fails() {
    let fails = fails_after(|dir| {
        edit(
            &dir.join("Cargo.toml"),
            "name = \"bot\"",
            "name = \"shark\"",
        )
    });
    assert_eq!(fails.len(), 1);
    assert_eq!(fails[0].0, "dockerfile");
    assert!(fails[0].1.contains("`--bin bot`"));
    assert!(fails[0].1.contains("shark"));
}

#[test]
fn a_bot_that_never_connects_fails() {
    // The `use` line and a comment still name run_bot; only the call is gone.
    let fails = fails_after(|dir| {
        edit(
            &dir.join("src").join("main.rs"),
            "run_bot(&url, MyBot, options).await.map(|_| ())",
            "Ok(()) // run_bot(&url, MyBot, options)",
        )
    });
    assert_eq!(fails.len(), 1);
    assert_eq!(fails[0].0, "entry_main");
}

#[test]
fn compile_reports_the_compiler_error() {
    let parent = tempdir().unwrap();
    let dir = parent.path().join("plain");
    write(
        &dir.join("Cargo.toml"),
        "[package]\nname = \"plain\"\nversion = \"0.1.0\"\nedition = \"2021\"\n",
    );
    let main = dir.join("src").join("main.rs");
    write(&main, "fn main() { let _x: u32 = 1; }");
    assert_eq!(check_compiles(&dir).severity, Severity::Pass);

    write(&main, "fn main() {\n    let _x: u32 = \"one\";\n}");
    let result = check_compiles(&dir);
    assert_eq!(result.severity, Severity::Fail);
    assert_eq!(result.name, "compile");
    assert!(result.message.contains("E0308"), "{}", result.message);
    assert!(result.message.contains("main.rs:2"), "{}", result.message);
}
