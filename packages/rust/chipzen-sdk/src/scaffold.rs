//! `chipzen-sdk init <name>` — scaffold a new Chipzen bot project.
//!
//! Mirrors the Python and JavaScript scaffold shape. Emits a Cargo
//! project that depends on `chipzen-bot`, with a starter `MyBot` impl
//! and a Dockerfile placeholder (replaced with the real IP-protected
//! recipe in Phase 3 PR 3).

use anyhow::{anyhow, bail, Context, Result};
use std::fs;
use std::path::{Path, PathBuf};

#[derive(Debug, Default, Clone)]
pub struct ScaffoldOptions {
    /// Where to create the project. `None` means current directory.
    pub parent_dir: Option<PathBuf>,
}

/// Write the poker starter (`init --template poker`, the default).
pub fn scaffold_bot(name: &str, opts: &ScaffoldOptions) -> Result<PathBuf> {
    write_project(
        name,
        opts,
        &[
            ("Cargo.toml", &cargo_toml(name)),
            ("src/main.rs", MAIN_RS_TEMPLATE),
            (".gitignore", GITIGNORE_TEMPLATE),
            (".dockerignore", DOCKERIGNORE_TEMPLATE),
            ("README.md", &readme_template(name)),
            ("Dockerfile", DOCKERFILE_TEMPLATE),
        ],
    )
}

/// The Big Bad Bots starter, `packages/rust/starters/bigbadbots/rusher/`, file
/// by file. The copies are inside this crate because the published crate has
/// only its own folder; a test keeps them equal to the starter. Two names
/// differ: cargo leaves a folder with a `Cargo.toml` out of the package, and
/// Git would obey the `.gitignore`.
const BIGBADBOTS_FILES: [(&str, &str); 8] = [
    (
        "Cargo.toml",
        include_str!("templates/bigbadbots/manifest.toml"),
    ),
    (
        "src/main.rs",
        include_str!("templates/bigbadbots/src/main.rs"),
    ),
    (
        "src/bot.rs",
        include_str!("templates/bigbadbots/src/bot.rs"),
    ),
    (".gitignore", include_str!("templates/bigbadbots/gitignore")),
    (
        ".dockerignore",
        include_str!("templates/bigbadbots/.dockerignore"),
    ),
    ("README.md", include_str!("templates/bigbadbots/README.md")),
    (
        "Dockerfile",
        include_str!("templates/bigbadbots/Dockerfile"),
    ),
    (
        "log_cap.py",
        include_str!("templates/bigbadbots/log_cap.py"),
    ),
];

/// The starter's package name, which `init` replaces by the project's.
const BIGBADBOTS_PACKAGE: &str = "name = \"chipzen-rusher\"";

/// Write the Big Bad Bots starter (`init --template bigbadbots`).
pub fn scaffold_bigbadbots_bot(name: &str, opts: &ScaffoldOptions) -> Result<PathBuf> {
    let mut files = BIGBADBOTS_FILES;
    let manifest = files[0]
        .1
        .replacen(BIGBADBOTS_PACKAGE, &format!("name = {name:?}"), 1);
    files[0].1 = &manifest;
    write_project(name, opts, &files)
}

fn write_project(name: &str, opts: &ScaffoldOptions, files: &[(&str, &str)]) -> Result<PathBuf> {
    if !is_valid_project_name(name) {
        bail!(
            "Invalid project name {name:?}. Use ASCII letters, digits, underscores, and dashes only."
        );
    }
    if let Some(reason) = refused_by_cargo(name) {
        bail!(
            "Invalid project name {name:?}: it {reason}. Try {:?}.",
            format!("bot-{}", name.trim_start_matches('-'))
        );
    }
    let parent = match &opts.parent_dir {
        Some(p) => p.clone(),
        None => std::env::current_dir().context("could not resolve current directory")?,
    };
    let project_dir = parent.join(name);

    if project_dir.exists() {
        return Err(anyhow!(
            "Directory already exists: {}",
            project_dir.display()
        ));
    }

    fs::create_dir_all(&project_dir)
        .with_context(|| format!("creating {}", project_dir.display()))?;
    fs::create_dir_all(project_dir.join("src"))
        .with_context(|| format!("creating {}/src", project_dir.display()))?;

    for (file, contents) in files {
        write_file(&project_dir.join(file), contents)?;
    }

    Ok(project_dir)
}

fn write_file(path: &Path, contents: &str) -> Result<()> {
    fs::write(path, contents).with_context(|| format!("writing {}", path.display()))
}

fn is_valid_project_name(name: &str) -> bool {
    !name.is_empty()
        && name
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || c == '_' || c == '-')
}

/// Rust's keywords and `test`: `cargo new` refuses these too.
const RESERVED_NAMES: &str = "\
    Self abstract as async await become box break const continue crate do dyn else enum \
    extern false final fn for if impl in let loop macro match mod move mut override priv \
    pub ref return self static struct super trait true try type typeof unsafe unsized use \
    virtual where while yield test";

fn refused_by_cargo(name: &str) -> Option<&'static str> {
    if name.starts_with(|c: char| c.is_ascii_digit()) {
        return Some("starts with a digit, which cargo does not allow");
    }
    if name.starts_with('-') {
        return Some("starts with a dash, which cargo does not allow");
    }
    let name = name.replace('-', "_");
    let reserved = RESERVED_NAMES.split(' ').any(|word| word == name);
    reserved.then_some("is reserved in Rust projects")
}

fn cargo_toml(name: &str) -> String {
    format!(
        r#"[package]
name = "{name}"
version = "0.1.0"
edition = "2021"
# Needs Rust 1.88 or newer. An error about this line, or about `resolver` below,
# means yours is older: run `rustup update`.
rust-version = "1.88"
resolver = "3"

# The release binary is named `bot` so the IP-protected Dockerfile can
# `cp target/release/bot /build/bot` without knowing the package name.
[[bin]]
name = "bot"
path = "src/main.rs"

[dependencies]
chipzen-bot = "0.8"
tokio = {{ version = "1", features = ["macros", "rt-multi-thread"] }}

[profile.release]
opt-level = 3
lto = "thin"
strip = "symbols"
codegen-units = 1
"#
    )
}

const MAIN_RS_TEMPLATE: &str = r#"//! Chipzen starter bot — replace `decide` with your strategy.
//! The SDK handles WebSocket, handshake, ping/pong, retries, and reconnect.
//!
//! Two ways to play:
//!   * Default (containerized / direct match URL): the platform's executor
//!     runs this binary in a container and injects CHIPZEN_WS_URL +
//!     CHIPZEN_TOKEN. `cargo run` with those set, or pass the URL as the
//!     first argument, to test locally.
//!   * `bot run-external [--env staging] [--max-matches 1]`: external-API
//!     remote-play — run on YOUR machine with a `cz_extbot_` token and let
//!     the platform match + dispatch you. Reads token/bot_id/url from a
//!     `chipzen.toml` (or pass --token / --bot-id). See the SDK docs.

use chipzen_bot::{
    run_bot, run_external_cli, Action, Bot, EnvName, GameState, RunBotOptions, RunExternalArgs,
};
use std::io::{stderr, Write};

struct MyBot;

impl Bot for MyBot {
    fn decide(&mut self, state: &GameState) -> Action {
        // Return one of: Action::Fold, Action::Check, Action::Call,
        // Action::Raise(amount), Action::AllIn. The chosen action's
        // wire-form must be in state.valid_actions; a raise amount is the
        // total bet, within min(state.min_raise, state.max_raise)..=state.max_raise.
        // A short stack can see min_raise > max_raise
        // (state.is_all_in_only_raise()): the only raise is then
        // Action::Raise(state.max_raise as u64), the all-in.
        if state.valid_actions.iter().any(|a| a == "check") {
            Action::Check
        } else {
            Action::Fold
        }
    }
}

#[tokio::main]
async fn main() -> Result<(), chipzen_bot::Error> {
    let args: Vec<String> = std::env::args().skip(1).collect();

    if args.first().map(String::as_str) == Some("run-external") {
        // External-API remote-play: your machine connects to the lobby and
        // the platform matches + dispatches you. Flags mirror the Python CLI.
        return run_external_mode(&args[1..]).await.map(|_| ());
    }

    // Default: containerized / direct-match path. The platform injects
    // CHIPZEN_WS_URL and CHIPZEN_TOKEN (or CHIPZEN_TICKET) at launch; for
    // local testing set them yourself or pass the URL as the first argument.
    let url = args
        .first()
        .cloned()
        .or_else(|| std::env::var("CHIPZEN_WS_URL").ok())
        .unwrap_or_else(|| {
            let _ = writeln!(
                stderr(),
                "error: CHIPZEN_WS_URL not set and no URL passed on the command line"
            );
            std::process::exit(1);
        });

    let options = RunBotOptions {
        token: std::env::var("CHIPZEN_TOKEN").ok(),
        ticket: std::env::var("CHIPZEN_TICKET").ok(),
        ..Default::default()
    };

    run_bot(&url, MyBot, options).await.map(|_| ())
}

/// Parse `run-external` flags and play. A fresh `MyBot` per match.
async fn run_external_mode(flags: &[String]) -> Result<(), chipzen_bot::Error> {
    let mut args = RunExternalArgs::new();
    let mut i = 0;
    while i < flags.len() {
        match flags[i].as_str() {
            "--env" => {
                i += 1;
                args.env = flags.get(i).and_then(|e| EnvName::parse(e));
            }
            "--token" => {
                i += 1;
                args.token = flags.get(i).cloned();
            }
            "--bot-id" => {
                i += 1;
                args.bot_id = flags.get(i).cloned();
            }
            "--max-matches" => {
                i += 1;
                args.max_matches = flags.get(i).and_then(|v| v.parse().ok());
            }
            "--no-safe-mode" => args.safe_mode = false,
            other => {
                let _ = writeln!(stderr(), "warning: ignoring unknown flag {other:?}");
            }
        }
        i += 1;
    }
    let results = run_external_cli(|| MyBot, args).await?;
    let _ = writeln!(stderr(), "played {} match(es)", results.len());
    Ok(())
}

/// `cargo test` plays your bot through the SDK's test scenarios, without a
/// server: a full match, several turns, rejected answers.
#[cfg(test)]
mod tests {
    use super::MyBot;
    use chipzen_bot::{run_conformance_checks, ConformanceSeverity, RunConformanceOptions};

    #[tokio::test]
    async fn my_bot_passes_every_conformance_scenario() {
        let results = run_conformance_checks(MyBot, RunConformanceOptions::default()).await;
        assert!(!results.is_empty(), "the SDK ran no conformance scenarios");
        for check in &results {
            assert_eq!(
                check.severity,
                ConformanceSeverity::Pass,
                "conformance check {:?} failed: {}",
                check.name,
                check.message,
            );
        }
    }
}
"#;

const GITIGNORE_TEMPLATE: &str =
    "target/\nCargo.lock\n*.tar.gz\n.env\n.env.*\n.DS_Store\n# Never commit your external-API token.\nchipzen.toml\n";

const DOCKERIGNORE_TEMPLATE: &str =
    "target/\n.git/\n.venv/\n*.tar\n*.tar.gz\n*.tgz\n*.zip\n.gitignore\n.env\n.env.*\n*.md\nREADME*\nLICENSE*\n.DS_Store\n";

// Kept identical to packages/rust/starters/rust/Dockerfile so a
// scaffolded project and the canonical starter directory ship the same
// recipe. A test enforces this byte-identity invariant.
const DOCKERFILE_TEMPLATE: &str = r#"# syntax=docker/dockerfile:1.7
#
# IP-protected Chipzen Rust bot image.
#
# Multi-stage build that compiles the bot to a single, statically-
# linked release binary in the builder stage, then ships only that
# binary in the runtime stage. The runtime image contains no readable
# Rust source for your strategy code — only the stripped binary.
#
# See https://github.com/chipzen-ai/chipzen-sdk/blob/main/packages/rust/IP-PROTECTION.md
# for what this protects (and what it doesn't).
#
# Build:   docker build --platform linux/amd64 -t my-bot:v1 .
# Export:  docker save my-bot:v1 | gzip > my-bot.tar.gz
#
# Build context for this directory should be small (Cargo.toml +
# src/ + this file). The .dockerignore alongside this file keeps the
# target/ build cache and editor metadata out.

# -----------------------------------------------------------------------------
# Stage 1: cargo build --release. The .rs source lives only in this stage and
# is discarded before the runtime stage starts.
# -----------------------------------------------------------------------------
# Base pinned by tag — Dependabot can rotate to digest pinning later. The tag
# names Debian 12 (bookworm), the release the runtime stage below uses: a
# binary built on a newer Debian may not start on an older one. Change both
# stages together.
FROM rust:1-slim-bookworm AS builder

WORKDIR /build

# Build tools needed by tokio-tungstenite's `native-tls` feature
# (links against system openssl). pkg-config tells the openssl-sys
# build script where libssl + libcrypto live.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        pkg-config \
        libssl-dev \
    && rm -rf /var/lib/apt/lists/*

# Bring in the bot source + manifest. Only these are copied — keep
# the build context narrow so the .dockerignore is the only allowlist.
COPY Cargo.toml ./
COPY src/ ./src/

# Build the release binary. The starter's [profile.release] is already
# tuned for a small, symbol-stripped binary (lto=thin, opt-level=3,
# codegen-units=1).
RUN cargo build --release --bin bot \
    && cp target/release/bot /build/bot \
    && rm -rf src/ target/ Cargo.toml

# -----------------------------------------------------------------------------
# Stage 2: Runtime. Only the compiled binary + ENTRYPOINT.
# No .rs source for the bot's strategy is present.
# -----------------------------------------------------------------------------
# Base pinned by tag — Dependabot can rotate to digest pinning later. Tag:
# debian:12-slim. Matches the glibc the builder stage links against and
# carries libssl3 + ca-certs for outbound TLS to the platform's wss://.
FROM debian:12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        libssl3 \
        dumb-init \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /bot

# Copy ONLY the compiled binary from the builder stage.
COPY --from=builder /build/bot /bot/bot
RUN chmod +x /bot/bot

# Run as non-root (defense in depth — the platform also applies seccomp
# and cap-drop on top of this).
# The same step clears the setuid and setgid bits the base image ships
# (su, passwd, mount and a few more). The bot needs none of them, and a
# setuid file is a way back to uid 0 from a non-root USER. Keep this step
# after anything that installs packages, just before USER.
RUN groupadd --system --gid 10001 bot \
    && useradd --system --uid 10001 --gid bot --home-dir /bot --shell /usr/sbin/nologin bot \
    && chown -R bot:bot /bot \
    && find / -xdev -perm /6000 -type f -exec chmod a-s {} +
USER 10001

ENTRYPOINT ["dumb-init", "/bot/bot"]
"#;
pub const _DOCKERFILE_TEMPLATE_FOR_TEST: &str = DOCKERFILE_TEMPLATE;

fn readme_template(name: &str) -> String {
    let image = name.to_lowercase(); // Docker refuses capitals in an image name
    format!(
        r#"# {name}

A poker bot for the [Chipzen](https://chipzen.ai) platform.

## Quick start

Needs Rust 1.88 or newer; run `rustup update`. On Debian and Ubuntu, first run
`sudo apt install build-essential pkg-config libssl-dev`.

```bash
cargo build
```

This starter only checks or folds. It shows that the connection works; it isn't
meant to win. Edit `src/main.rs` to implement your strategy in the `decide` method.

Play it through the SDK's test hands (the test is at the end of `src/main.rs`):

```bash
cargo test
```

Validate before uploading:

```bash
chipzen-sdk validate .
```

Build and export the upload tarball (on Windows, run the `docker save` line in Git
Bash or WSL: PowerShell corrupts the archive):

```bash
docker build --platform linux/amd64 -t {image}:v1 .
docker save {image}:v1 | gzip > {name}.tar.gz
```

Then upload via the Chipzen platform UI.
"#
    )
}
