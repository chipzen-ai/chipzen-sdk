# Changelog

All notable changes to the `chipzen-sdk` Rust CLI binary will be
documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.8.0] — not released yet

Released with `chipzen-bot` 0.8.0, which it requires. It needs Rust 1.88. `validate` can fail a
bot that passed before, and `--package-check` ends with exit code 1 when it cannot run. In the
library, `cli::Command::Init` has a new field. Install with
`cargo install chipzen-sdk --version 0.8.0`.

### Added

- **`init --template poker`** writes the poker starter, the one `init` writes without
  `--template`.
- **`init --template bigbadbots`** writes the Big Bad Bots starter, Rusher (#155). Without
  `--template`, `init` writes the poker starter as before. In the library,
  `cli::Command::Init` has the new field `template` for it.
- **`validate` checks a Big Bad Bots bot** (#155): that it has `fn act`, and that its
  Dockerfile starts the bot through the platform's log-cap wrapper. The package check
  plays it a recorded Big Bad Bots match.

### Fixed

- **`validate --package-check` can run twice at the same moment.** Two checks that started
  in the same microsecond in one process used the same container name.
- **`validate` no longer counts files that do not get into the image** towards the 250 MB
  limit: what `.dockerignore` leaves out, `.venv`, `.git`, `target`, and archives in the bot
  folder itself, such as the finished `my-bot.tar.gz`. It does count one of these if a
  `COPY` or `ADD` line names it or a `!` line in `.dockerignore` takes it back in.
  So a folder that the Dockerfile copies, as in `COPY target/release/bot /bot`,
  counts now; it never did before.
  Symbolic links are not followed.
- **The `.dockerignore` that `init` writes lists `.venv` and
  archives** (`*.tar`, `*.tar.gz`, `*.tgz`, `*.zip`), so a `COPY . .` no longer takes an
  old upload in the bot folder itself into the image. If your bot needs an archive
  there, add a line such as `!tables.zip`. In an older project, copy the lines from the starter.
- **The package check fails a bot whose `decide()` panics** (#367). The SDK answers
  in place of such a bot, and `validate` called it "ready to upload". The check now
  fails and gives the reason. An image with `chipzen-bot` 0.7.0 or older does not say
  what happened, so there any panic fails the check.
- **`validate` no longer links to a test that does not compile in your project**
  (#368). `init` now writes that test, at the end of `src/main.rs`, and `cargo test`
  runs it.
- **`validate --package-check` ends with exit code 1 when the check cannot run**
  (#372), for example without Docker, and says so. It ended with 0, which a script
  reads as passed. Without the option it is still a skip.
- **The `src/main.rs` that `init` writes no longer uses `eprintln!`**, which panics when
  stderr is closed and so could stop a remote bot before it played. In an older project,
  write `let _ = writeln!(std::io::stderr(), "...");` instead, with `use std::io::Write;`.
- The published crate contains the LICENSE file.
- The `docker` commands that `init` prints work for a name with capitals, such as
  `MyBot`, and a poker project's `.gitignore` leaves out the `.tar.gz` you upload.
- **`init` refuses a name that cargo refuses**: one that starts with a digit or a
  dash, and reserved names such as `fn` and `test`. With a digit
  first it created a project that cargo rejects.

### Changed

- **`chipzen-sdk init` pins `chipzen-bot = "0.8"`**, and so does the `validate` hint for a
  missing dependency.
- The company name in the package metadata is corrected to Chipzen Ltd.
- **Needs Rust 1.88 or newer**, instead of 1.75: packages the SDK depends on need it, so
  a fresh build with an older Rust already failed. Run `rustup update`.
- **`init`'s Dockerfile builds on Debian 12, the release it runs on.** It named
  `rust:1-slim`, which has moved to Debian 13. That works for the starter, but a bot that
  uses a newer system function would build and then not start. In an older project, change
  the first `FROM` to `rust:1-slim-bookworm`.
- **The package check also asks a question at a table of three players** (#369). It
  starts the bot a second time for it. A bot that panics with more than one opponent
  now fails.
- `init` and the README it writes say which packages Debian and Ubuntu need, and that
  PowerShell corrupts the `docker save | gzip` archive (#368).

## [0.7.0] — 2026-12-24

Released in lockstep with `chipzen-bot` 0.7.0, which it now requires
(`chipzen-bot = "0.7"`). Install with
`cargo install chipzen-sdk --version 0.7.0`.

### Added

- **`validate` can test the finished package.** As its last step it offers to
  build your Docker image, start it the way the platform does and play one
  recorded poker hand to it. It reports a bot that stops, does not connect,
  answers too late or answers with something the message did not offer. It needs
  Docker. `--package-check` runs it without asking and `--no-package-check` skips
  it. Without a terminal, or without Docker, it is skipped, which is not a
  failure. "Ready to upload" now appears only after this check passed. See
  DEV-MANUAL section 4.3.

### Changed

- **`chipzen-sdk init` pins `chipzen-bot = "0.7"`**, and the `validate` hint for a
  missing `chipzen-bot` dependency names `"0.7"` too.

## [0.6.0] — 2026-12-07

Released in lockstep with `chipzen-bot` 0.6.0, which it now requires
(`chipzen-bot = "0.6"`). Install with
`cargo install chipzen-sdk --version 0.6.0`.

### Changed

- **`chipzen-sdk init` pins `chipzen-bot = "0.6"`.** A new project starts on
  the release with `GameState::is_all_in_only_raise()` and the `Action::AllIn`
  shove fix (#313). The `validate` hint for a missing `chipzen-bot`
  dependency names `"0.6"` too.

## [0.5.1] — 2026-11-22

Released in lockstep with `chipzen-bot` 0.5.1. Install with
`cargo install chipzen-sdk --version 0.5.1`.

### Changed

- **The starter image ships with no setuid or setgid files** ([chipzen-ai/Chipzen#7830](https://github.com/chipzen-ai/Chipzen/issues/7830)).
  The `debian:12-slim` runtime base carries 11 (`su`, `passwd`,
  `mount` and more), and a setuid file is a way back to uid 0 from the
  image's non-root `USER`. The Dockerfile `chipzen-sdk init` writes (and the
  starter in `packages/rust/starters/rust`) now runs
  `find / -xdev -perm /6000 -type f -exec chmod a-s {} +` before `USER`. If
  you built from an older starter, add that line to your own Dockerfile.

## [0.5.0] — 2026-11-12

Released in lockstep with `chipzen-bot` 0.5.0, which it now requires
(`chipzen-bot = "0.5"`). `chipzen-sdk init` now starts new projects on the
current SDK.

### Fixed

- **`chipzen-sdk init` pins the current `chipzen-bot`.** The `Cargo.toml` it
  wrote asked for `chipzen-bot = "0.3"`, so a new project built against 0.3.x
  and missed every fix since. It now asks for `"0.5"`. The `validate` hint for
  a missing `chipzen-bot` dependency names `"0.5"` too (it said `"0.2"`).

## [0.4.0] — 2026-11-06

### Changed

- Released in lockstep with `chipzen-bot` 0.4.0, which it now requires
  (`chipzen-bot = "0.4"`). No change to the CLI itself.

## [0.3.2] — 2026-10-18

Released in lockstep with `chipzen-bot` 0.3.2 (the reconnect seat fix and the
`on_reconnected` hook, #121). No change to the CLI itself.

## [0.3.1] — 2026-08-14

Released in lockstep with `chipzen-bot` 0.3.1, which is where the substantive
change for this version lives (the safe-fallback fix). The CLI carries one
correction of its own. No API item was added, removed or re-signatured.

### Fixed

- **`validate` no longer passes bots the upload endpoint will reject.**
  `DEFAULT_MAX_UPLOAD_BYTES` was 500 MB while the platform enforces a single,
  non-tiered **250 MB** compressed-archive cap (with the built image separately
  capped at 200 MB). A bot between 250 and 500 MB validated locally and was then
  refused at upload. The constant and the `--max-size-mb` help text now both say
  250. The constant's type and name are unchanged; only its value moved, so
  callers reading it keep compiling and simply get the correct threshold.

## [0.3.0] — 2026-06-13

Published to crates.io on 2026-06-13 via `workflow_dispatch` (the first
publish, before Trusted Publishing could be configured on a crate that did not
yet exist). The notes below were written at the time but were never cut out of
`[Unreleased]`, so they are recorded here retroactively rather than being
attributed to 0.3.1.

### Added

- **`chipzen-sdk run-external`** subcommand — resolves the external-API
  remote-play connection (lobby URL, env, token presence) from
  `chipzen.toml` + flags (`--env` / `--token` / `--bot-id`) and prints what
  it found, without connecting. Because a Rust bot is compiled into its own
  binary (the `chipzen-sdk` tool can't dynamically load and run one the way
  Python's `chipzen run-external my_bot.py` does), this is a config doctor:
  it does the same discovery + env-aware URL resolution `run_external_bot`
  does so you can verify your setup before wiring
  `chipzen_bot::run_external_cli` into your bot binary's `main`. The token is
  never printed. Part of
  [#57](https://github.com/chipzen-ai/chipzen-sdk/issues/57).
- The scaffolded starter (`chipzen-sdk init`) now emits a `run-external`
  mode in `src/main.rs` (flags mirror the Python CLI) and depends on
  `chipzen-bot = "0.3"`, so a new bot can play the external-API remote-play
  path out of the box.

### Documentation

- Updated `chipzen-sdk validate --help` to mention all 4 conformance
  scenarios available via `chipzen_bot::run_conformance_checks` and
  to clarify that the validator is a courtesy linter — the
  authoritative gate is server-side seccomp + cap-drop on the bot
  container. Closes part of
  [#28](https://github.com/chipzen-ai/chipzen-sdk/issues/28).
- Documented the known limitations of `BLOCKED_DEPS` in
  `validate.rs`: the most common Rust process-spawn vector is
  `std::process::Command`, which is built-in and cannot be blocked at
  the Cargo dep level. Build-deps and macro-generated code are also
  outside this list. The runtime sandbox (cap-drop + seccomp) is the
  authoritative gate. Closes part of
  [#28](https://github.com/chipzen-ai/chipzen-sdk/issues/28).

## [0.2.0] — Initial public release

First release of `chipzen-sdk` to crates.io. Companion CLI for the
[`chipzen-bot`](../chipzen-bot/) Rust SDK library.

### CLI surface

Two subcommands. Both have detailed `--help` output via clap.

- **`chipzen-sdk init <name> [--dir <parent>]`** — scaffold a new bot
  project. Emits `Cargo.toml` (depends on `chipzen-bot`, declares
  `[[bin]] name = "bot"` so the IP-protected Dockerfile's
  `cp target/release/bot /build/bot` works regardless of the user's
  package name), `src/main.rs` (a `MyBot` impl + tokio main),
  `Dockerfile` (real IP-protected `cargo build --release` recipe,
  byte-identical to the canonical starter at
  [`packages/rust/starters/rust/`](../starters/rust/)), `.gitignore`,
  `.dockerignore`, `README.md`.
- **`chipzen-sdk validate <path> [--max-size-mb N] [--no-color]`** —
  pre-upload go/no-go. Checks: `size`, `file_structure` (Cargo.toml
  + `src/main.rs`|`lib.rs`), `cargo_metadata` (parses + has
  `[package]` + non-empty `name`), `imports` (FAIL if `chipzen-bot`
  is missing; BLOCKED list: `pnet`, `pcap`, `raw_socket`, `duct`,
  `command-group`; WARN list: `tempfile`, `tempdir`, `memmap2`),
  `bot_impl` (regex), `decide_method` (regex).

### What's intentionally NOT here

The `validate` command does NOT have a `--check-connectivity` flag.
In Rust we can't dynamically import a user's bot the way Python and
JavaScript can — there's no equivalent of `dlopen` for safe Rust
types. The protocol-conformance harness ships as a library function
(`chipzen_bot::run_conformance_checks`) that users call from their
`tests/conformance.rs` and exercise via `cargo test`. The starter at
[`packages/rust/starters/rust/`](../starters/rust/) ships a working
template.

### Packaging

- MSRV: **Rust 1.75** (pinned via workspace `[workspace.package]`).
- Argument parser: **clap 4** with derive.
- TOML parser: **toml 0.8** (used by `validate` to read user
  Cargo.toml manifests).
- Released to crates.io via **Trusted Publishing** (OIDC) — see
  [`packages/rust/RELEASING.md`](../RELEASING.md). No long-lived
  `CARGO_REGISTRY_TOKEN` secret.

### License

Apache-2.0.

[0.8.0]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/rust-v0.8.0
[0.7.0]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/rust-v0.7.0
[0.6.0]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/rust-v0.6.0
[0.5.1]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/rust-v0.5.1
[0.5.0]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/rust-v0.5.0
[0.4.0]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/rust-v0.4.0
[0.3.2]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/rust-v0.3.2
[0.3.1]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/rust-v0.3.1
[0.3.0]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/rust-v0.3.0
[0.2.0]: https://github.com/chipzen-ai/chipzen-sdk/releases/tag/rust-v0.2.0
