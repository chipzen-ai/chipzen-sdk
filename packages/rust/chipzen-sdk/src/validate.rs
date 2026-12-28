//! `chipzen-sdk validate <path>` — pre-upload conformance checks.
//!
//! Mirrors the Python and JavaScript validators' check shape and
//! severity model so a `(severity, name, message)` tuple from any of
//! the three SDKs renders identically in client tooling.
//!
//! [`validate_bot`] reads the files; [`check_compiles`] runs `cargo check`
//! and is separate because it is slow the first time. Neither plays the bot:
//! a Rust bot is compiled into its own binary, so the conformance scenarios
//! run from the bot's own tests (`chipzen_bot::run_conformance_checks`, and for
//! Big Bad Bots `chipzen_bot::bigbadbots::run_bigbadbots_checks`).

use crate::bigbadbots_dockerfile::check_log_cap;
use anyhow::{Context, Result};
use serde::Deserialize;
use std::collections::HashSet;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Severity {
    Pass,
    Warn,
    Fail,
}

#[derive(Debug, Clone)]
pub struct ValidationResult {
    pub severity: Severity,
    pub name: String,
    pub message: String,
}

#[derive(Debug, Clone)]
pub struct ValidateOptions {
    /// Hard-fail compressed-archive size threshold, in bytes. Defaults to
    /// 250 MB (platform cap).
    pub max_upload_bytes: u64,
}

impl Default for ValidateOptions {
    fn default() -> Self {
        Self {
            max_upload_bytes: DEFAULT_MAX_UPLOAD_BYTES,
        }
    }
}

// Compressed-archive hard cap enforced by the platform
// (bot_archive_max_compressed_mb = 250). Single, non-tiered cap; the
// upload endpoint rejects anything larger. The unpacked image is separately
// capped at 1500 MB.
pub const DEFAULT_MAX_UPLOAD_BYTES: u64 = 250 * 1024 * 1024;

/// Crates whose presence in `Cargo.toml` indicates a class of bot we
/// don't allow. Mirrors the BLOCKED_MODULES sets in the Python and
/// JavaScript validators.
///
/// **This is a courtesy linter, not a security gate.** Notable
/// limitations:
///
/// - The most common Rust process-spawn vector is
///   [`std::process::Command`], which is part of the standard library
///   and **cannot be blocked at the Cargo dep level at all**. The
///   server-side seccomp policy is what actually prevents `execve` /
///   `clone` / `fork` syscalls.
/// - Anything reachable through a `[build-dependencies]` or transitive
///   dep is also outside this list.
/// - Macro-generated code can hide what looks like a banned API
///   behind a sanctioned one.
///
/// The runtime sandbox (`--cap-drop=ALL` + read-only rootfs +
/// seccomp-bpf restricting outbound network egress to the platform
/// WebSocket endpoint) is the authoritative gate. This list catches
/// the most common upload-blocking issues a developer's laptop can
/// surface in 100ms; relying on it for security would be a mistake.
const BLOCKED_DEPS: &[&str] = &[
    // Process spawning / OS escape
    "subprocess", // (placeholder; cargo deps don't usually have this name)
    "duct",
    "command-group",
    // Raw socket / packet-level networking
    "pnet",
    "pcap",
    "raw_socket",
];

const WARN_DEPS: &[&str] = &[
    // FS access — usable but the sandbox is restrictive about
    // reads/writes outside /bot/.
    "tempfile", "tempdir", "memmap2",
];

pub fn validate_bot(path: &Path, opts: &ValidateOptions) -> Result<Vec<ValidationResult>> {
    let mut results = Vec::new();

    let metadata = match fs::metadata(path) {
        Ok(m) => m,
        Err(_) => {
            results.push(fail(
                "file_structure",
                format!("Path not found: {}", path.display()),
            ));
            return Ok(results);
        }
    };
    if !metadata.is_dir() {
        results.push(fail(
            "file_structure",
            format!("Path is not a directory: {}", path.display()),
        ));
        return Ok(results);
    }

    results.extend(check_size(path, opts.max_upload_bytes)?);

    let cargo_toml_path = path.join("Cargo.toml");
    let main_rs = path.join("src").join("main.rs");
    let lib_rs = path.join("src").join("lib.rs");
    if !cargo_toml_path.is_file() {
        results.push(fail(
            "file_structure",
            "Cargo.toml not found in project root".to_string(),
        ));
        return Ok(results);
    }
    if !main_rs.is_file() && !lib_rs.is_file() {
        results.push(fail(
            "file_structure",
            "Neither src/main.rs nor src/lib.rs found".to_string(),
        ));
        return Ok(results);
    }
    results.push(pass(
        "file_structure",
        format!(
            "Cargo.toml + {} present",
            if main_rs.is_file() {
                "src/main.rs"
            } else {
                "src/lib.rs"
            }
        ),
    ));

    let cargo_text = fs::read_to_string(&cargo_toml_path).context("reading Cargo.toml")?;
    let manifest: CargoManifest = match toml::from_str(&cargo_text) {
        Ok(m) => m,
        Err(e) => {
            results.push(fail(
                "cargo_metadata",
                format!("Cargo.toml is not parseable: {e}"),
            ));
            return Ok(results);
        }
    };

    results.extend(check_cargo_metadata(&manifest));
    results.extend(check_dependencies(&manifest));

    let sources = read_sources(path)?;
    results.push(check_bot_impl(&sources));
    let bigbadbots = plays_bigbadbots(&sources);
    results.push(match bigbadbots {
        true => check_method("act_method", "act", &sources),
        false => check_method("decide_method", "decide", &sources),
    });
    let hint = match bigbadbots {
        true => BIGBADBOTS_STARTER_HINT,
        false => STARTER_HINT,
    };
    results.push(check_dockerfile(path, &manifest, hint)?);
    if bigbadbots {
        results.extend(check_bigbadbots_dockerfile(path)?);
    }
    results.push(check_entry_main(&sources, hint));

    Ok(results)
}

// ---------------------------------------------------------------------------
// Per-check implementations
// ---------------------------------------------------------------------------

fn check_size(dir: &Path, max_bytes: u64) -> Result<Vec<ValidationResult>> {
    let total = dir_total_bytes(dir)?;
    let mb = total as f64 / (1024.0 * 1024.0);
    let limit_mb = max_bytes / (1024 * 1024);
    if total > max_bytes {
        return Ok(vec![fail(
            "size",
            format!("Directory is {mb:.1} MB, exceeds {limit_mb} MB upload limit"),
        )]);
    }
    Ok(vec![pass(
        "size",
        format!("Size OK ({mb:.1} MB uncompressed / {limit_mb} MB limit)"),
    )])
}

fn check_cargo_metadata(manifest: &CargoManifest) -> Vec<ValidationResult> {
    let mut out = Vec::new();
    let pkg = match manifest.package.as_ref() {
        Some(p) => p,
        None => {
            out.push(fail(
                "cargo_metadata",
                "Cargo.toml is missing the [package] table".to_string(),
            ));
            return out;
        }
    };
    if pkg.name.is_empty() {
        out.push(fail("cargo_metadata", "package.name is empty".to_string()));
    } else {
        out.push(pass(
            "cargo_metadata",
            format!("package.name = {:?}, version = {:?}", pkg.name, pkg.version),
        ));
    }
    out
}

fn check_dependencies(manifest: &CargoManifest) -> Vec<ValidationResult> {
    let mut out = Vec::new();
    let deps: HashSet<&str> = manifest.dependencies.keys().map(String::as_str).collect();

    if !deps.contains("chipzen-bot") {
        out.push(fail(
            "imports",
            "chipzen-bot dependency missing from Cargo.toml — add `chipzen-bot = \"0.7\"`"
                .to_string(),
        ));
        return out;
    }

    let blocked: Vec<&&str> = BLOCKED_DEPS.iter().filter(|d| deps.contains(*d)).collect();
    if !blocked.is_empty() {
        let names: Vec<String> = blocked.iter().map(|d| (***d).to_string()).collect();
        out.push(fail(
            "imports",
            format!(
                "Blocked dependencies detected in Cargo.toml: {}",
                names.join(", ")
            ),
        ));
    } else {
        out.push(pass(
            "imports",
            "No blocked dependencies detected".to_string(),
        ));
    }

    for w in WARN_DEPS.iter().filter(|d| deps.contains(*d)) {
        out.push(warn(
            "imports",
            format!("Depends on {w:?} — usable but the platform sandbox restricts what it can do"),
        ));
    }
    out
}

/// A `.rs` file under `src/`: its path from the project root (with `/`), and
/// its text without comments.
struct SourceFile {
    name: String,
    code: String,
}

/// Every `.rs` file under `src/`, so a bot in `src/lib.rs` (the starter's
/// layout) or in a module of its own is found as well as one in `src/main.rs`.
fn read_sources(dir: &Path) -> Result<Vec<SourceFile>> {
    let mut sources = Vec::new();
    let mut pending: Vec<PathBuf> = vec![dir.join("src")];
    while let Some(folder) = pending.pop() {
        for entry in
            fs::read_dir(&folder).with_context(|| format!("reading {}", folder.display()))?
        {
            let path = entry?.path();
            if path.is_dir() {
                pending.push(path);
            } else if path.extension().is_some_and(|e| e == "rs") {
                let text = fs::read_to_string(&path)
                    .with_context(|| format!("reading {}", path.display()))?;
                let name = path.strip_prefix(dir).unwrap_or(&path);
                sources.push(SourceFile {
                    name: name.to_string_lossy().replace('\\', "/"),
                    code: strip_comments(&text),
                });
            }
        }
    }
    sources.sort_by(|a, b| a.name.cmp(&b.name));
    Ok(sources)
}

fn check_bot_impl(sources: &[SourceFile]) -> ValidationResult {
    // `impl Bot for X`, with or without a path prefix or generics.
    let found = sources.iter().find(|s| {
        s.code
            .lines()
            .any(|l| l.contains("impl") && l.contains("Bot for"))
    });
    match found {
        Some(s) => pass("bot_impl", format!("impl Bot for ... found in {}", s.name)),
        None => fail(
            "bot_impl",
            "No `impl Bot for ...` found in src/".to_string(),
        ),
    }
}

/// `impl BigBadBotsBot for X`: a bot with one method per phase, no `decide`.
fn plays_bigbadbots(sources: &[SourceFile]) -> bool {
    let is_impl = |line: &str| line.contains("impl") && line.contains("BigBadBotsBot for");
    sources.iter().any(|s| s.code.lines().any(is_impl))
}

/// Whether the project in `dir` is a Big Bad Bots bot.
pub(crate) fn is_bigbadbots(dir: &Path) -> bool {
    read_sources(dir).is_ok_and(|sources| plays_bigbadbots(&sources))
}

/// `check` is the result's name, `method` the one method a bot must have.
fn check_method(check: &str, method: &str, sources: &[SourceFile]) -> ValidationResult {
    let defined = format!("fn {method}");
    match sources.iter().find(|s| s.code.contains(&defined)) {
        Some(s) => pass(check, format!("{defined}(...) found in {}", s.name)),
        None => fail(check, format!("No file in src/ implements {defined}(...)")),
    }
}

/// A Big Bad Bots image must run under the platform's log cap. Without a
/// Dockerfile there is nothing to add to what [`check_dockerfile`] says.
fn check_bigbadbots_dockerfile(dir: &Path) -> Result<Option<ValidationResult>> {
    let path = dir.join("Dockerfile");
    if !path.is_file() {
        return Ok(None);
    }
    let text = fs::read_to_string(&path).with_context(|| format!("reading {}", path.display()))?;
    let name = "bigbadbots_dockerfile";
    Ok(Some(match check_log_cap(dir, &text) {
        Ok(()) => pass(
            name,
            "Dockerfile starts the bot through the log-cap wrapper".to_string(),
        ),
        Err(problem) => fail(name, problem),
    }))
}

const STARTER_HINT: &str =
    "Run `chipzen-sdk init <name> --template poker` for a fresh project to copy from.";
const BIGBADBOTS_STARTER_HINT: &str =
    "Run `chipzen-sdk init <name> --template bigbadbots` for a fresh project to copy from.";

/// The upload is a Docker image, so there must be a Dockerfile, it must start
/// something, and a `cargo build --bin` in it must name a binary that exists.
fn check_dockerfile(dir: &Path, manifest: &CargoManifest, hint: &str) -> Result<ValidationResult> {
    let path = dir.join("Dockerfile");
    if !path.is_file() {
        return Ok(fail(
            "dockerfile",
            format!(
                "No Dockerfile in {}. The platform runs the Docker image you upload \
                 (docker build, then docker save | gzip), so this folder cannot be packaged. \
                 Copy Dockerfile and .dockerignore into it. {hint}",
                dir.display()
            ),
        ));
    }
    let text = fs::read_to_string(&path).with_context(|| format!("reading {}", path.display()))?;
    let lines: Vec<Vec<&str>> = text
        .lines()
        .map(|l| l.split_whitespace().collect::<Vec<_>>())
        .filter(|words| words.first().is_some_and(|w| !w.starts_with('#')))
        .collect();

    let bins = binary_names(dir, manifest);
    for words in &lines {
        let wanted = words.iter().enumerate().find_map(|(i, w)| match *w {
            "--bin" => words.get(i + 1).copied(),
            _ => w.strip_prefix("--bin="),
        });
        let Some(wanted) = wanted else { continue };
        // `$NAME` is a build argument: not ours to resolve.
        if !wanted.contains('$') && !bins.iter().any(|b| b == wanted) {
            return Ok(fail(
                "dockerfile",
                format!(
                    "The Dockerfile builds `--bin {wanted}`, but this project's binary is {}. \
                     Use the same name in Cargo.toml ([[bin]] name) and in the Dockerfile.",
                    if bins.is_empty() {
                        "missing (there is no src/main.rs)".to_string()
                    } else {
                        bins.join(", ")
                    }
                ),
            ));
        }
    }

    // What counts is the last stage: a stage before it is thrown away.
    let is = |words: &[&str], name: &str| words[0].eq_ignore_ascii_case(name);
    let last_stage = lines.iter().rposition(|w| is(w, "FROM")).unwrap_or(0);
    let start = lines[last_stage.min(lines.len())..]
        .iter()
        .find(|w| is(w, "ENTRYPOINT") || is(w, "CMD"));
    Ok(match start {
        Some(words) => pass(
            "dockerfile",
            format!("Dockerfile starts the bot with: {}", words.join(" ")),
        ),
        None => fail(
            "dockerfile",
            format!(
                "The Dockerfile's last stage has no ENTRYPOINT or CMD, so the image starts \
                 nothing. End it as the starter's Dockerfile does, for example \
                 `ENTRYPOINT [\"dumb-init\", \"/bot/bot\"]`. {hint}"
            ),
        ),
    })
}

/// The names `cargo build --bin` accepts: each `[[bin]]`, the package itself
/// when `src/main.rs` has no `[[bin]]` of its own, and `src/bin/*`.
fn binary_names(dir: &Path, manifest: &CargoManifest) -> Vec<String> {
    let mut names: Vec<String> = manifest.bin.iter().filter_map(|b| b.name.clone()).collect();
    let main_is_named = manifest
        .bin
        .iter()
        .any(|b| b.path.as_deref() == Some("src/main.rs"));
    if !main_is_named && dir.join("src").join("main.rs").is_file() {
        names.extend(manifest.package.iter().map(|p| p.name.clone()));
    }
    if let Ok(entries) = fs::read_dir(dir.join("src").join("bin")) {
        for path in entries.flatten().map(|e| e.path()) {
            if path.is_dir() || path.extension().is_some_and(|e| e == "rs") {
                names.extend(path.file_stem().map(|n| n.to_string_lossy().into_owned()));
            }
        }
    }
    names.sort();
    names.dedup();
    names
}

/// The binary must connect when it starts: some file has to call `run_bot`.
fn check_entry_main(sources: &[SourceFile], hint: &str) -> ValidationResult {
    // A call, `run_bot(` or `run_bot::<..>(`; not `my_run_bot(` or the import.
    let calls_run_bot = |code: &str| {
        code.match_indices("run_bot").any(|(i, name)| {
            let before = code[..i].chars().next_back();
            let after = code[i + name.len()..].trim_start();
            !before.is_some_and(|c| c.is_alphanumeric() || c == '_')
                && (after.starts_with('(') || after.starts_with("::<"))
        })
    };
    match sources.iter().find(|s| calls_run_bot(&s.code)) {
        Some(s) => pass("entry_main", format!("{} calls run_bot(...)", s.name)),
        None => fail(
            "entry_main",
            format!(
                "Nothing in src/ calls run_bot(...), so the image would start and never connect. \
                 Keep the starter's main(), which reads CHIPZEN_WS_URL and calls run_bot. \
                 {hint}"
            ),
        ),
    }
}

/// The `compile` result: does `cargo check` accept the project?
///
/// Writes to the project's `target/` like any cargo command, and downloads the
/// dependencies the first time.
pub fn check_compiles(dir: &Path) -> ValidationResult {
    let cargo = std::env::var_os("CARGO").unwrap_or_else(|| "cargo".into());
    let output = Command::new(cargo)
        .args(["check", "--quiet", "--message-format", "short"])
        .current_dir(dir)
        .output();
    let output = match output {
        Ok(output) => output,
        Err(e) => {
            return warn(
                "compile",
                format!("Could not run cargo ({e}), so nothing checked that this code compiles"),
            )
        }
    };
    if output.status.success() {
        return pass("compile", "cargo check succeeded".to_string());
    }
    let stderr = String::from_utf8_lossy(&output.stderr);
    let from_first_error: Vec<&str> = stderr
        .lines()
        .skip_while(|l| !l.contains("error"))
        .filter(|l| !l.trim().is_empty() && !l.contains(": warning: "))
        .take(MAX_COMPILER_LINES)
        .collect();
    fail(
        "compile",
        format!(
            "cargo check failed, so the image cannot be built:\n    {}",
            from_first_error.join("\n    ")
        ),
    )
}

const MAX_COMPILER_LINES: usize = 12;

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

fn pass(name: &str, message: String) -> ValidationResult {
    ValidationResult {
        severity: Severity::Pass,
        name: name.to_string(),
        message,
    }
}

fn warn(name: &str, message: String) -> ValidationResult {
    ValidationResult {
        severity: Severity::Warn,
        name: name.to_string(),
        message,
    }
}

fn fail(name: &str, message: String) -> ValidationResult {
    ValidationResult {
        severity: Severity::Fail,
        name: name.to_string(),
        message,
    }
}

fn strip_comments(source: &str) -> String {
    // Strip /* ... */ block comments and // ... line comments. Doesn't
    // try to be string-literal-aware — false positives there are
    // harmless for the regex-ish checks that come after.
    let no_block = strip_block_comments(source);
    no_block
        .lines()
        .map(|l| {
            // Find // outside of a string literal — for an alpha tier
            // check we just drop everything after the first // that
            // isn't inside the trivial `"..."` window. Good enough.
            match l.find("//") {
                Some(idx) => &l[..idx],
                None => l,
            }
        })
        .collect::<Vec<_>>()
        .join("\n")
}

fn strip_block_comments(source: &str) -> String {
    let mut out = String::with_capacity(source.len());
    let mut chars = source.char_indices().peekable();
    while let Some((i, c)) = chars.next() {
        if c == '/' && source[i..].starts_with("/*") {
            chars.next(); // consume '*'
            while let Some((_, c2)) = chars.next() {
                if c2 == '*' && chars.peek().is_some_and(|(_, n)| *n == '/') {
                    chars.next();
                    break;
                }
            }
        } else {
            out.push(c);
        }
    }
    out
}

fn dir_total_bytes(dir: &Path) -> Result<u64> {
    let mut total: u64 = 0;
    for entry in fs::read_dir(dir).with_context(|| format!("reading {}", dir.display()))? {
        let entry = entry?;
        let name = entry.file_name();
        let name = name.to_string_lossy();
        if name == "target" || name == ".git" {
            continue;
        }
        let ft = entry.file_type()?;
        let path = entry.path();
        if ft.is_dir() {
            total = total.saturating_add(dir_total_bytes(&path)?);
        } else if ft.is_file() {
            total = total.saturating_add(entry.metadata()?.len());
        }
    }
    Ok(total)
}

// ---------------------------------------------------------------------------
// Cargo.toml deserialization (only the fields we care about)
// ---------------------------------------------------------------------------

#[derive(Debug, Deserialize)]
struct CargoManifest {
    package: Option<PackageMetadata>,
    #[serde(default)]
    bin: Vec<BinTarget>,
    #[serde(default)]
    dependencies: std::collections::BTreeMap<String, toml::Value>,
}

#[derive(Debug, Deserialize)]
struct PackageMetadata {
    name: String,
    #[serde(default)]
    version: String,
}

#[derive(Debug, Deserialize)]
struct BinTarget {
    name: Option<String>,
    path: Option<String>,
}
