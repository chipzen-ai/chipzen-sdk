/// Cargo packages only what is in a crate's own folder, so each crate has a link to
/// the repo's LICENSE. `cargo package` puts the file itself in the crate.
#[cfg(unix)] // a Windows checkout may have no links
#[test]
fn both_crates_have_the_license() {
    let rust = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("..");
    let license = std::fs::read_to_string(rust.join("../../LICENSE")).unwrap();
    for name in ["chipzen-bot", "chipzen-sdk"] {
        let packaged = std::fs::read_to_string(rust.join(name).join("LICENSE"));
        assert_eq!(packaged.expect(name), license, "{name}");
    }
}
