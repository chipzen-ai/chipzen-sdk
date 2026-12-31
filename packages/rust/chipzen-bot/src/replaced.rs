//! The line the SDK writes when it answers in place of the bot.
//!
//! A bot whose `decide()` panics, or returns an action that was not offered, is
//! kept in the match: the SDK sends a safe action. From outside that looks like a
//! bot that only checks and folds, so each time one line goes to stderr. It starts
//! with [`REPLACED`] in the Python, JavaScript and Rust SDKs alike, and the package
//! check of `chipzen-sdk validate` fails a bot that wrote it.

use std::cell::Cell;
use std::sync::Once;

/// How the line starts. The package check of all three SDKs looks for this text.
pub(crate) const REPLACED: &str = "chipzen-sdk: your bot's answer was replaced: ";

/// So that a bot that panics on every decision does not fill its log: how many
/// panic messages and how many lines one connection writes. After that, only the
/// 100th line, the 1000th and so on.
const MAX_PANICS: u64 = 5;
const MAX_LINES: u64 = 20;

/// The longest reason, in characters.
const MAX_REASON: usize = 300;

/// Values shorter than this are not hidden: they would also match ordinary words.
const SECRET_LENGTH: usize = 8;
/// Folders, which belong in a message such as "No such file".
const NOT_SECRET: &[&str] = &["HOME", "PWD", "OLDPWD"];

/// `eprintln!` that does not panic when stderr is closed. The library logs with
/// nothing else: a panic on a log line ends the match, and in the lobby all of
/// them. `lib.rs` denies the clippy lints for the usual macros.
macro_rules! log_line {
    ($($text:tt)*) => {{
        use std::io::Write;
        let _ = writeln!(std::io::stderr(), $($text)*);
    }};
}
pub(crate) use log_line;

/// Reports the answers the SDK replaced, on one connection.
pub(crate) struct ReplacedAnswers {
    /// The token and the values of the environment, longest first.
    secrets: Vec<String>,
    pub(crate) count: u64,
    /// Why the first action that was not on offer was replaced. `None`: there was none.
    pub(crate) not_offered: Option<String>,
}

impl ReplacedAnswers {
    pub(crate) fn new(token: Option<&str>, ticket: Option<&str>) -> Self {
        let environment = std::env::vars_os()
            .filter(|(name, _)| !NOT_SECRET.iter().any(|kept| name == kept))
            .map(|(_, value)| value.to_string_lossy().into_owned());
        let given = [token, ticket].into_iter().flatten().map(String::from);
        Self::hiding(environment.chain(given))
    }

    fn hiding(values: impl Iterator<Item = String>) -> Self {
        // A value of several lines (a key file) may appear with other line ends.
        let mut secrets: Vec<String> = values
            .flat_map(|value| {
                let lines = value.lines().map(|line| line.trim().to_string());
                lines.collect::<Vec<_>>()
            })
            .filter(|line| line.len() >= SECRET_LENGTH)
            .collect();
        secrets.sort_by_key(|secret| std::cmp::Reverse(secret.len()));
        secrets.dedup();
        Self {
            secrets,
            count: 0,
            not_offered: None,
        }
    }

    /// Whether the panic message of the next decision should still be printed.
    pub(crate) fn shows_panics(&self) -> bool {
        self.count < MAX_PANICS
    }

    /// Write the line, unless this connection has written enough of them.
    pub(crate) fn report(&mut self, reason: &str, sent: &str) {
        if let Some(line) = self.line(reason, sent) {
            log_line!("{line}");
        }
    }

    fn line(&mut self, reason: &str, sent: &str) -> Option<String> {
        self.count += 1;
        let count = self.count;
        let tenfold = count.to_string().trim_end_matches('0') == "1";
        if count > MAX_LINES && !tenfold {
            return None;
        }
        let mut shown = reason.to_string();
        for secret in &self.secrets {
            shown = shown.replace(secret.as_str(), "[hidden]");
        }
        shown = shown.split_whitespace().collect::<Vec<_>>().join(" ");
        if shown.chars().count() > MAX_REASON {
            shown = shown.chars().take(MAX_REASON).collect::<String>() + "...";
        }
        let mut line = format!("{REPLACED}{shown}. Sent {sent} instead.");
        if count >= MAX_LINES {
            let next = if count == MAX_LINES { 100 } else { count * 10 };
            line += &format!(" That is {count} times now; the next line comes at {next}.");
        }
        Some(line)
    }
}

thread_local! {
    static QUIET: Cell<bool> = const { Cell::new(false) };
}

/// Run `decide` without the message Rust prints for each panic.
///
/// That message comes from the process's panic hook, so the first call wraps the
/// hook that is there. Panics outside `decide` are still printed.
pub(crate) fn without_panic_message<T>(decide: impl FnOnce() -> T) -> T {
    static WRAP: Once = Once::new();
    WRAP.call_once(|| {
        let printing = std::panic::take_hook();
        std::panic::set_hook(Box::new(move |info| {
            if !QUIET.with(Cell::get) {
                printing(info);
            }
        }));
    });
    /// Also ends the quiet when `decide` panics.
    struct Loud;
    impl Drop for Loud {
        fn drop(&mut self) {
            QUIET.with(|quiet| quiet.set(false));
        }
    }
    QUIET.with(|quiet| quiet.set(true));
    let _loud = Loud;
    decide()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_bot_that_panics_for_ever_does_not_fill_the_log() {
        let mut replaced = ReplacedAnswers::hiding(std::iter::empty());
        let lines: Vec<String> = (0..12_345)
            .filter_map(|_| replaced.line("decide() crashed: boom", "fold"))
            .collect();
        assert_eq!(lines.len(), 20 + 3); // then the 100th, the 1000th and the 10000th
        assert_eq!(
            lines[0],
            format!("{REPLACED}decide() crashed: boom. Sent fold instead.")
        );
        assert!(lines[19].ends_with("That is 20 times now; the next line comes at 100."));
        assert!(lines[20].ends_with("That is 100 times now; the next line comes at 1000."));
        assert!(!replaced.shows_panics());
    }

    #[test]
    fn the_token_and_the_environment_are_hidden_on_one_short_line() {
        let values = ["cz_extbot_abcdef", "-----BEGIN\nAAAABBBB", "fast"];
        let mut replaced = ReplacedAnswers::hiding(values.into_iter().map(String::from));
        let reason = format!("a cz_extbot_abcdef\n AAAABBBB fast {}", "x".repeat(5000));
        let line = replaced.line(&reason, "fold").unwrap();
        assert!(line.contains("replaced: a [hidden] [hidden] fast xxx"));
        assert!(line.len() < 450 && !line.contains('\n'));

        let mut replaced = ReplacedAnswers::new(Some("cz_extbot_abcdef"), None);
        let line = replaced.line("cz_extbot_abcdef", "fold").unwrap();
        assert!(line.contains("replaced: [hidden]. Sent"));
    }

    #[test]
    fn the_quiet_ends_with_the_decision() {
        let caught = std::panic::catch_unwind(|| without_panic_message(|| panic!("unseen")));
        assert!(caught.is_err());
        assert!(!QUIET.with(Cell::get));
    }
}
