//! The `size` check of `validate`: what of the bot folder counts.
//!
//! `packages/common/folder_size_cases.json` holds the cases, which the Python and
//! JavaScript tests read too.

use chipzen_sdk::folder_size::folder_size;
use chipzen_sdk::{validate_bot, Severity, ValidateOptions, ValidationResult};
use serde_json::Value;
use std::fs;
use std::path::Path;
use tempfile::tempdir;

fn write(dir: &Path, name: &str, data: &[u8]) {
    let path = dir.join(name);
    fs::create_dir_all(path.parent().unwrap()).unwrap();
    fs::write(path, data).unwrap();
}

fn strings(value: &Value) -> Vec<&str> {
    let list = value.as_array().into_iter().flatten();
    list.map(|item| item.as_str().unwrap()).collect()
}

#[cfg(unix)]
fn link(target: &str, path: &Path) {
    std::os::unix::fs::symlink(target, path).unwrap();
}

/// Windows allows links only to some users.
#[cfg(not(unix))]
fn link(_target: &str, _path: &Path) {}

#[test]
fn what_counts() {
    let cases = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../common/folder_size_cases.json");
    let cases: Value = serde_json::from_str(&fs::read_to_string(cases).unwrap()).unwrap();
    let cases = cases["cases"].as_array().unwrap();
    assert!(!cases.is_empty());
    for case in cases {
        let above = tempdir().unwrap();
        // A link that leads out of the bot folder must not count this one.
        write(above.path(), "outside.bin", &[0; 100_000]);
        let bot = above.path().join("bot");
        fs::create_dir(&bot).unwrap();
        let counted = strings(&case["counted"]);
        let mut expected = 0;
        let mut add = |name: &str, data: &[u8]| {
            write(&bot, name, data);
            if counted.contains(&name) {
                expected += data.len() as u64;
            }
        };
        for (key, name) in [
            ("dockerfile", "Dockerfile"),
            ("dockerignore", ".dockerignore"),
        ] {
            if let Some(text) = case[key].as_str() {
                add(name, text.as_bytes());
            }
        }
        for (number, name) in strings(&case["files"]).into_iter().enumerate() {
            add(name, &vec![0; 1 << number]);
        }
        for (name, target) in case["links"].as_object().into_iter().flatten() {
            link(target.as_str().unwrap(), &bot.join(name));
        }
        let found = folder_size(&bot).unwrap();
        assert_eq!(found.total, expected, "{}", case["name"]);
        let archives = strings(&case["not_counted"]);
        assert_eq!(found.archives, archives, "{}", case["name"]);
    }
}

#[test]
fn target_is_left_out_unless_the_dockerfile_copies_from_it() {
    let bot = tempdir().unwrap();
    write(bot.path(), "target/release/bot", b"12345");
    assert_eq!(folder_size(bot.path()).unwrap().total, 0);
    let dockerfile = "FROM x\nCOPY target/release/bot /bot\n";
    write(bot.path(), "Dockerfile", dockerfile.as_bytes());
    let total = folder_size(bot.path()).unwrap().total;
    assert_eq!(total, 5 + dockerfile.len() as u64);
}

/// 300 MB, of which the disk holds nothing.
fn big(path: &Path) {
    let file = fs::File::create(path).unwrap();
    file.set_len(300 * 1024 * 1024).unwrap();
}

fn size_result(dir: &Path) -> ValidationResult {
    let results = validate_bot(dir, &ValidateOptions::default()).unwrap();
    results.into_iter().find(|r| r.name == "size").unwrap()
}

#[test]
fn a_finished_upload_beside_the_bot_passes() {
    let bot = tempdir().unwrap();
    big(&bot.path().join("my-bot.tar.gz"));
    let result = size_result(bot.path());
    assert_eq!(result.severity, Severity::Pass);
    let note = "Not counted: my-bot.tar.gz (";
    assert!(result.message.contains(note), "{}", result.message);
}

#[test]
fn a_big_weights_file_fails_until_dockerignore_has_it() {
    let bot = tempdir().unwrap();
    big(&bot.path().join("weights.bin"));
    let result = size_result(bot.path());
    assert_eq!(result.severity, Severity::Fail);
    assert!(result.message.contains("300.0 MB"), "{}", result.message);
    assert!(result.message.contains(".dockerignore"));
    write(bot.path(), ".dockerignore", b"*.bin\n");
    assert_eq!(size_result(bot.path()).severity, Severity::Pass);
}
