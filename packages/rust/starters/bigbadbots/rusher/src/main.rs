//! Entry point of the bot. Your strategy lives in `bot.rs`.
//!
//! * On the platform: it starts this binary in a container and sets
//!   CHIPZEN_WS_URL and CHIPZEN_TOKEN (or CHIPZEN_TICKET). To test locally, set
//!   them yourself or pass the URL as the first argument.
//! * `bot run-external [--env staging] [--max-matches 1]`: remote play, from
//!   your own computer with a `cz_extbot_` token. Reads the token and the bot
//!   id from `chipzen.toml`, or pass --token and --bot-id. Remote play is not
//!   open for Big Bad Bots yet.

mod bot;

use bot::Rusher;
use chipzen_bot::{run_bot, run_external_cli, BigBadBots, EnvName, RunBotOptions, RunExternalArgs};
use std::io::{stderr, Write};

#[tokio::main]
async fn main() -> Result<(), chipzen_bot::Error> {
    let args: Vec<String> = std::env::args().skip(1).collect();

    if args.first().map(String::as_str) == Some("run-external") {
        return run_external_mode(&args[1..]).await;
    }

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

    run_bot(&url, BigBadBots(Rusher), options).await.map(|_| ())
}

/// Parse `run-external` flags and play. A fresh bot per match.
async fn run_external_mode(flags: &[String]) -> Result<(), chipzen_bot::Error> {
    let mut args = RunExternalArgs::new();
    let mut flags = flags.iter();
    while let Some(flag) = flags.next() {
        match flag.as_str() {
            "--env" => args.env = flags.next().and_then(|v| EnvName::parse(v)),
            "--token" => args.token = flags.next().cloned(),
            "--bot-id" => args.bot_id = flags.next().cloned(),
            "--max-matches" => args.max_matches = flags.next().and_then(|v| v.parse().ok()),
            "--no-safe-mode" => args.safe_mode = false,
            other => {
                let _ = writeln!(stderr(), "warning: ignoring unknown flag {other:?}");
            }
        }
    }
    let results = run_external_cli(|| BigBadBots(Rusher), args).await?;
    let _ = writeln!(stderr(), "played {} match(es)", results.len());
    Ok(())
}

/// `cargo test` hands every method of your bot requests from recorded matches
/// and judges each answer the way the server does.
#[cfg(test)]
mod tests {
    use super::Rusher;
    use chipzen_bot::bigbadbots::run_bigbadbots_checks;
    use chipzen_bot::ConformanceSeverity;

    #[test]
    fn the_bot_answers_every_recorded_request() {
        let checks = run_bigbadbots_checks(Rusher);
        assert!(!checks.is_empty(), "the SDK ran no checks");
        for check in &checks {
            // Shown by `cargo test -- --nocapture`. Look at the warnings too.
            println!("{:?} {}: {}", check.severity, check.name, check.message);
            assert_ne!(
                check.severity,
                ConformanceSeverity::Fail,
                "{}: {}",
                check.name,
                check.message,
            );
        }
    }
}
