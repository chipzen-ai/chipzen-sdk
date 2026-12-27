//! Argument parsing + command dispatch for `chipzen-sdk`.

use crate::package_check::{
    ask_on_terminal, last_line, not_run_line, package_check_for, someone_there, Ask, Outcome,
};
use crate::scaffold::{scaffold_bigbadbots_bot, scaffold_bot, ScaffoldOptions};
use crate::validate::{
    check_compiles, is_bigbadbots, validate_bot, Severity, ValidateOptions,
    DEFAULT_MAX_UPLOAD_BYTES,
};
use anyhow::{bail, Context, Result};
use chipzen_bot::{
    _flag_file_or_env, connect_to_chipzen, load_chipzen_config, ChipzenConfig, EnvName,
    BOT_ID_ENV_VAR, TOKEN_ENV_VAR,
};
use clap::{Parser, Subcommand};
use std::path::PathBuf;

/// The template `init` writes when none is named.
const DEFAULT_TEMPLATE: &str = "rust";

const ABOUT: &str = "CLI for the Chipzen bot SDK: scaffold and validate bot projects";

#[derive(Debug, Parser)]
#[command(name = "chipzen-sdk", version, about = ABOUT, long_about = None)]
pub struct Cli {
    #[command(subcommand)]
    pub command: Command,
}

#[derive(Debug, Subcommand)]
pub enum Command {
    /// Scaffold a new bot project from the starter template.
    Init {
        /// Project name (used as the directory name and Cargo.toml `name`).
        name: String,
        /// Parent directory to create the project in (default: current dir).
        #[arg(long)]
        dir: Option<PathBuf>,
        /// Which starter to write: 'rust' (poker) or 'bigbadbots'.
        #[arg(long, value_parser = [DEFAULT_TEMPLATE, "bigbadbots"], default_value = DEFAULT_TEMPLATE)]
        template: String,
    },
    /// Run pre-upload checks: size, file_structure, cargo_metadata,
    /// imports, bot_impl, decide_method, dockerfile, entry_main, and compile
    /// (`cargo check`, which writes to the project's `target/`).
    ///
    /// A Big Bad Bots bot (`impl BigBadBotsBot`) gets act_method in place of
    /// decide_method, and bigbadbots_dockerfile: the image must start through
    /// the platform's log-cap wrapper.
    ///
    /// Note: there is no `--check-connectivity` flag (cf. the Python
    /// and JavaScript SDKs). In Rust the protocol-conformance harness
    /// ships as a library function — `chipzen_bot::run_conformance_checks`
    /// — which runs 5 canned scenarios:
    ///
    /// * `connectivity_full_match` — handshake + 1 hand + match_end
    /// * `multi_turn_request_id_echo` — 3 turn_requests, request_id echo
    /// * `action_rejected_recovery` — safe-fallback retry on rejection
    /// * `retry_storm_bounded` — reactive response to 3 back-to-back
    ///   action_rejected messages
    /// * `three_player_table` — one question with two opponents; a panic fails
    ///
    /// Run your bot through these with `cargo test`: a project from `init`
    /// has the test at the end of `src/main.rs`. For Big Bad Bots the function
    /// is `chipzen_bot::bigbadbots::run_bigbadbots_checks`, which hands each
    /// method requests from recorded matches.
    ///
    /// Last step, the package check: `validate` offers to build your Docker
    /// image, start it the way the platform does and play one recorded hand
    /// to it. It needs Docker. Without a terminal to ask on (CI, scripts) it
    /// is skipped, unless `--package-check` is given. A skip is not a
    /// failure; a package that fails the check is, and so is `--package-check`
    /// when the check cannot run, for example without Docker.
    ///
    /// The validator is a courtesy linter — the authoritative gate is
    /// server-side seccomp + cap-drop on the bot container.
    Validate {
        /// Path to the bot project directory.
        path: PathBuf,
        /// Override max upload size in MB (default: 250).
        #[arg(long)]
        max_size_mb: Option<u64>,
        /// Test the finished package too, without asking.
        #[arg(long, overrides_with = "no_package_check")]
        package_check: bool,
        /// Do not test the finished package.
        #[arg(long, overrides_with = "package_check")]
        no_package_check: bool,
        /// Disable colored output.
        #[arg(long)]
        no_color: bool,
    },
    /// Resolve + print the external-API remote-play connection (lobby URL,
    /// env, token presence) from chipzen.toml + flags, without connecting.
    ///
    /// Unlike Python's `chipzen run-external my_bot.py`, the Rust `chipzen-sdk`
    /// binary cannot dynamically load and run a bot from a file — a Rust bot
    /// is compiled into its own binary. So this subcommand is a config doctor:
    /// it does the same chipzen.toml discovery + env-aware URL resolution
    /// `run_external_bot` does and reports what it found, so you can verify
    /// your setup before wiring `chipzen_bot::run_external_cli` into your bot
    /// binary's `main` (the scaffolded starter ships a `run-external` mode
    /// that calls it). The token is never printed.
    RunExternal {
        /// Target environment for the lobby URL. Defaults to $CHIPZEN_ENV if
        /// set, otherwise 'prod'.
        #[arg(long, value_parser = ["prod", "staging", "local"])]
        env: Option<String>,
        /// External-API token (cz_extbot_...). Overrides [external_api].token
        /// in chipzen.toml. Only its presence is reported, never its value.
        #[arg(long)]
        token: Option<String>,
        /// External-API bot UUID. Overrides [external_api].bot_id in
        /// chipzen.toml. Required when no [external_api].url is set.
        #[arg(long)]
        bot_id: Option<String>,
    },
}

pub fn run(cli: Cli) -> Result<()> {
    match cli.command {
        Command::Init {
            name,
            dir,
            template,
        } => run_init(&name, dir, template == "bigbadbots"),
        Command::Validate {
            path,
            max_size_mb,
            package_check,
            no_package_check,
            no_color,
        } => {
            let wanted = (package_check || no_package_check).then_some(package_check);
            run_validate(&path, max_size_mb, wanted, no_color)
        }
        Command::RunExternal { env, token, bot_id } => {
            run_external(env.as_deref(), token.as_deref(), bot_id.as_deref())
        }
    }
}

/// Resolve the external-API connection from chipzen.toml + flags and print a
/// summary. Mirrors the resolution `run_external_bot` does so a dev can
/// confirm their setup before wiring the bot binary. Never prints the token.
fn run_external(
    env: Option<&str>,
    explicit_token: Option<&str>,
    explicit_bot_id: Option<&str>,
) -> Result<()> {
    let config: Option<ChipzenConfig> =
        load_chipzen_config(None).context("reading chipzen.toml")?;

    // Branch 1: a verbatim url in chipzen.toml wins outright.
    let config_url = config.as_ref().and_then(|c| c.url.clone());
    let (url, resolved_env) = if let Some(url) = config_url {
        (url, None)
    } else {
        // Branch 2: env-derived url. Need a bot_id.
        let bot_id = _flag_file_or_env(
            explicit_bot_id.map(str::to_string),
            config.as_ref().and_then(|c| c.bot_id.as_ref()),
            std::env::var(BOT_ID_ENV_VAR).ok(),
        );
        let Some(bot_id) = bot_id.filter(|s| !s.is_empty()) else {
            bail!(
                "No lobby URL is configured. Either:\n  \
                 - Pass --bot-id <id>, or\n  \
                 - Set [external_api].bot_id in chipzen.toml, or\n  \
                 - Set the CHIPZEN_BOT_ID environment variable, or\n  \
                 - Set [external_api].url in chipzen.toml for a verbatim URL."
            );
        };
        let env_name = env
            .map(|e| EnvName::parse(e).ok_or_else(|| anyhow::anyhow!("unknown env {e:?}")))
            .transpose()?;
        let conn = connect_to_chipzen(&bot_id, env_name, None, config.clone())
            .map_err(|e| anyhow::anyhow!("{e}"))?;
        (conn.url, conn.env.map(|e| e.as_str().to_string()))
    };

    let token = _flag_file_or_env(
        explicit_token.map(str::to_string),
        config.as_ref().and_then(|c| c.token.as_ref()),
        std::env::var(TOKEN_ENV_VAR).ok(),
    );

    println!("Chipzen external-API connection");
    println!("{}", "=".repeat(50));
    println!("  lobby URL : {url}");
    if let Some(env) = resolved_env {
        println!("  env       : {env}");
    }
    println!(
        "  token     : {}",
        if token.is_some() {
            "present (cz_extbot_…)"
        } else {
            "MISSING — pass --token, set [external_api].token in chipzen.toml, or set CHIPZEN_EXTBOT_TOKEN"
        }
    );
    if let Some(cfg) = config.as_ref().and_then(|c| c.path.as_ref()) {
        println!("  config    : {}", cfg.display());
    } else {
        println!("  config    : none found on the search path");
    }
    println!();
    if token.is_none() {
        bail!("no external-API token resolved — cannot run a remote-play session");
    }
    println!(
        "Setup looks good. Wire chipzen_bot::run_external_cli(|| MyBot, args) into your bot\n\
         binary's main to play (the scaffolded starter's `run-external` mode does this)."
    );
    Ok(())
}

fn run_init(name: &str, parent_dir: Option<PathBuf>, bigbadbots: bool) -> Result<()> {
    let opts = ScaffoldOptions { parent_dir };
    let scaffold = match bigbadbots {
        true => scaffold_bigbadbots_bot,
        false => scaffold_bot,
    };
    let created = scaffold(name, &opts).with_context(|| format!("scaffolding project {name:?}"))?;
    println!("Created bot project: {}", created.display());
    println!();
    println!("Next steps:");
    println!("  cd {name}");
    println!("  # Needs Rust 1.88 or newer; run `rustup update`");
    println!("  # Debian and Ubuntu: sudo apt install build-essential pkg-config libssl-dev");
    println!("  cargo build");
    if bigbadbots {
        println!(
            "  # Edit src/bot.rs: the constants at the top, then act(). Leave log_cap.py as it is"
        );
        println!("  cargo test                       # plays your bot through recorded requests");
    } else {
        println!("  # Edit decide() in src/main.rs to implement your strategy");
        println!("  cargo test                       # plays your bot through test hands");
    }
    println!("  chipzen-sdk validate .");
    println!();
    println!("Then upload it, and the platform runs it:");
    let image = name.to_lowercase(); // Docker refuses capitals in an image name
    println!("  docker build --platform linux/amd64 -t {image}:v1 .");
    println!(
        "  # On Windows, run the next line in Git Bash or WSL: PowerShell corrupts the archive."
    );
    println!("  docker save {image}:v1 | gzip > {name}.tar.gz");
    println!("  # Upload {name}.tar.gz through the Chipzen web UI. See README.md.");
    println!();
    if bigbadbots {
        println!("Remote play, from your own computer, is not open for Big Bad Bots yet.");
        return Ok(());
    }
    println!("Or run it on this computer as a remote bot, without Docker:");
    println!("  # Create a remote bot and its token in the Chipzen web UI, and put both in a");
    println!("  # chipzen.toml file here:");
    println!("  #   [external_api]");
    println!("  #   bot_id = \"<bot-uuid>\"");
    println!("  #   token = \"cz_extbot_...\"");
    println!("  cargo run --release -- run-external");
    Ok(())
}

fn run_validate(
    path: &std::path::Path,
    max_size_mb: Option<u64>,
    wanted: Option<bool>,
    no_color: bool,
) -> Result<()> {
    let opts = ValidateOptions {
        max_upload_bytes: max_size_mb
            .map(|mb| mb * 1024 * 1024)
            .unwrap_or(DEFAULT_MAX_UPLOAD_BYTES),
    };
    let mut results = validate_bot(path, &opts)?;
    if !results.iter().any(|r| r.severity == Severity::Fail) {
        eprintln!("Running cargo check (the first run also builds the dependencies)...");
        results.push(check_compiles(path));
    }
    let color = !no_color && std::io::IsTerminal::is_terminal(&std::io::stdout());
    let paint = |code: &'static str| if color { code } else { "" };
    let (green, yellow) = (paint("\x1b[92m"), paint("\x1b[93m"));
    let (red, reset) = (paint("\x1b[91m"), paint("\x1b[0m"));

    println!();
    println!("Chipzen Bot Validation");
    println!("{}", "=".repeat(50));
    for r in &results {
        let icon = match r.severity {
            Severity::Pass => format!("{green}PASS{reset}"),
            Severity::Warn => format!("{yellow}WARN{reset}"),
            Severity::Fail => format!("{red}FAIL{reset}"),
        };
        println!("  [{icon}] {}: {}", r.name, r.message);
    }
    println!();

    let is_fail = |r: &&crate::validate::ValidationResult| r.severity == Severity::Fail;
    let fails = results.iter().filter(is_fail).count();
    if fails > 0 {
        println!("{red}{}{reset}", last_line(fails, None));
        std::process::exit(1);
    }
    let (game, uncalled, played) = match is_bigbadbots(path) {
        true => ("bigbadbots", "your bot's methods", "recorded requests"),
        false => ("nlhe", "decide()", "test hands"),
    };
    println!(
        "These checks do not call {uncalled}. To play your bot through {played}, run\n\
         cargo test. A project from `chipzen-sdk init` has the test at the end of\n\
         src/main.rs. If yours has none, make a new project and copy it from there."
    );
    println!();

    let mut terminal = ask_on_terminal;
    let ask: Option<Ask> = if someone_there() {
        Some(&mut terminal)
    } else {
        None
    };
    let outcome = package_check_for(game, path, wanted, ask, &["docker"]);
    if let (Some(true), Outcome::Skip(reason)) = (wanted, &outcome) {
        println!("{red}{}{reset}", not_run_line(reason));
        std::process::exit(1);
    }
    let color = match &outcome {
        Outcome::Pass(message) => {
            println!("  [{green}PASS{reset}] package: {message}\n");
            green
        }
        Outcome::Fail(message) => {
            println!("  [{red}FAIL{reset}] package: {message}\n");
            red
        }
        Outcome::Skip(_) => yellow,
    };
    println!("{color}{}{reset}", last_line(0, Some(&outcome)));
    if matches!(outcome, Outcome::Fail(_)) {
        std::process::exit(1);
    }
    Ok(())
}
