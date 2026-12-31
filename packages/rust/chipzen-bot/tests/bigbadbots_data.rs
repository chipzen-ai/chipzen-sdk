//! The bundled Big Bad Bots data is a copy of the Python package's, which is
//! the source of truth. These tests fail when the copies drift.

use std::collections::BTreeMap;
use std::path::Path;

fn json_files(folder: &Path) -> BTreeMap<String, Vec<u8>> {
    let entries = std::fs::read_dir(folder).unwrap_or_else(|e| panic!("{folder:?}: {e}"));
    entries
        .map(|entry| entry.unwrap().path())
        .filter(|path| path.extension().is_some_and(|ext| ext == "json"))
        .map(|path| {
            let name = path.file_name().unwrap().to_string_lossy().into_owned();
            (name, std::fs::read(path).unwrap())
        })
        .collect()
}

fn assert_same_files(python: &str, rust: &str) {
    let crate_dir = Path::new(env!("CARGO_MANIFEST_DIR"));
    let source = json_files(&crate_dir.join("../../python/src/chipzen").join(python));
    let copy = json_files(&crate_dir.join("src/data/bigbadbots").join(rust));
    assert!(!source.is_empty());
    let names = |files: &BTreeMap<String, Vec<u8>>| files.keys().cloned().collect::<Vec<_>>();
    assert_eq!(names(&source), names(&copy));
    for (name, bytes) in &source {
        assert!(copy[name] == *bytes, "{rust}/{name} differs from Python's");
    }
}

#[test]
fn the_rule_sets_are_the_python_packages() {
    assert_same_files("rulesets/bigbadbots", "rulesets");
}

#[test]
fn the_fixtures_are_the_python_packages() {
    assert_same_files("fixtures/bigbadbots", "fixtures");
}

#[test]
fn every_rule_set_file_is_compiled_in() {
    let folder = Path::new(env!("CARGO_MANIFEST_DIR")).join("src/data/bigbadbots/rulesets");
    let files = json_files(&folder);
    let ids: Vec<&str> = files.keys().map(|n| n.trim_end_matches(".json")).collect();
    assert_eq!(chipzen_bot::bigbadbots::published_rule_set_ids(), ids);
}
