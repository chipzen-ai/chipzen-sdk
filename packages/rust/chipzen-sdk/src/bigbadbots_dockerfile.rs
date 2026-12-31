//! `chipzen-sdk validate` on a Big Bad Bots bot: does its Dockerfile start the
//! bot through the platform's log-cap wrapper?
//!
//! Every Big Bad Bots bot runs under the platform's per-match log cap, and the
//! platform's review rejects an image whose ENTRYPOINT does not run it. The
//! starter ships the wrapper (`log_cap.py`) next to its Dockerfile, copies it
//! to [`LOG_CAP_SCRIPT`] and makes it the ENTRYPOINT, with the bot command as
//! CMD. The Python and JavaScript SDKs make the same check.

use std::path::Path;

/// Where a Big Bad Bots image keeps the platform's log-cap wrapper.
pub const LOG_CAP_SCRIPT: &str = "/opt/chipzen/log_cap.py";

/// The programs that may run the wrapper: `python3` in this SDK's starter (a
/// Debian Python that only runs the wrapper), `python` in the Python starters.
const PYTHONS: [&str; 2] = ["python3", "python"];

/// What comes after the program in the ENTRYPOINT. The bot command is CMD.
const WRAPPER_ARGS: [&str; 5] = ["-I", "-S", "-u", LOG_CAP_SCRIPT, "--"];

pub(crate) struct Instruction {
    pub(crate) keyword: String,
    pub(crate) args: String,
}

impl Instruction {
    fn new(whole: &str) -> Self {
        let whole = whole.trim();
        let (keyword, args) = whole.split_once(char::is_whitespace).unwrap_or((whole, ""));
        Self {
            keyword: keyword.to_ascii_uppercase(),
            args: args.trim().to_string(),
        }
    }
}

/// One entry per instruction, comments and line continuations resolved.
pub(crate) fn instructions(text: &str) -> Vec<Instruction> {
    let mut out = Vec::new();
    let mut current = String::new();
    let mut lines = text.lines();
    while let Some(raw) = lines.next() {
        let line = raw.trim();
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        if let Some(start) = raw.trim_end().strip_suffix('\\') {
            current.push_str(start);
            continue;
        }
        current.push_str(raw);
        let instruction = Instruction::new(&std::mem::take(&mut current));
        if ["RUN", "COPY", "ADD"].contains(&instruction.keyword.as_str()) {
            // The lines of a heredoc (`RUN <<EOF`) are not instructions.
            if let Some(end) = heredoc_end(&instruction.args) {
                let mut after = lines.clone();
                if after.any(|line| line.trim() == end) {
                    lines = after;
                }
            }
        }
        out.push(instruction);
    }
    if !current.trim().is_empty() {
        out.push(Instruction::new(&current)); // the file ends in a continuation
    }
    out
}

/// The word that ends the heredoc an instruction opens: `EOF` in `<<-"EOF"`.
fn heredoc_end(args: &str) -> Option<String> {
    args.split_whitespace().find_map(|word| {
        let (fd, end) = word.split_once("<<")?;
        let end = end.strip_prefix('-').unwrap_or(end);
        let end = end.trim_matches(|c| c == '"' || c == '\'');
        let is_word = !end.is_empty() && end.chars().all(|c| c.is_alphanumeric() || c == '_');
        (fd.chars().all(|c| c.is_ascii_digit()) && is_word).then(|| end.to_string())
    })
}

/// The flags and the paths of a COPY or an ADD, in either form.
pub(crate) fn copy_operands(args: &str) -> (Vec<&str>, Vec<String>) {
    let mut flags = Vec::new();
    let mut rest = args;
    while rest.starts_with("--") {
        let (flag, after) = rest.split_once(char::is_whitespace).unwrap_or((rest, ""));
        flags.push(flag);
        rest = after.trim_start();
    }
    if let Ok(paths) = serde_json::from_str::<Vec<String>>(rest) {
        return (flags, paths);
    }
    let paths = rest.split_whitespace();
    (flags, paths.map(|w| w.replace(['"', '\''], "")).collect())
}

/// Check the text of a Big Bad Bots bot's `Dockerfile` in `dir`: the final
/// build stage must copy `log_cap.py` (from a file in the build context, or
/// from another stage) to [`LOG_CAP_SCRIPT`] and make it the ENTRYPOINT, in
/// exec form.
///
/// # Errors
///
/// What is wrong, and how to put it right.
pub fn check_log_cap(dir: &Path, dockerfile: &str) -> Result<(), String> {
    let all = instructions(dockerfile);
    let last_from = all.iter().rposition(|i| i.keyword == "FROM");
    let final_stage = &all[last_from.map_or(0, |i| i + 1)..];

    let mut problems = Vec::new();
    let mut copied = false;
    for copy in final_stage
        .iter()
        .filter(|i| i.keyword == "COPY" || i.keyword == "ADD")
    {
        let (flags, mut sources) = copy_operands(&copy.args);
        let Some(destination) = sources.pop() else {
            continue;
        };
        if destination.trim_end_matches('/') == "/opt/chipzen" {
            sources.retain(|source| source.rsplit('/').next() == Some("log_cap.py"));
        } else if destination != LOG_CAP_SCRIPT {
            continue;
        }
        copied |= !sources.is_empty();
        if flags.iter().any(|flag| flag.starts_with("--from")) {
            continue;
        }
        for source in sources {
            if !dir.join(source.trim_start_matches('/')).is_file() {
                problems.push(format!(
                    "the Dockerfile copies {source} to {LOG_CAP_SCRIPT}, but there is no {source} \
                     in {}",
                    dir.display()
                ));
            }
        }
    }
    if !copied {
        problems.push(format!(
            "the Dockerfile's final stage does not copy log_cap.py to {LOG_CAP_SCRIPT}"
        ));
    }

    match final_stage.iter().rfind(|i| i.keyword == "ENTRYPOINT") {
        None => problems.push("the Dockerfile's final stage sets no ENTRYPOINT".to_string()),
        Some(entrypoint) => {
            let command: Vec<String> = serde_json::from_str(&entrypoint.args).unwrap_or_default();
            let runs_the_wrapper = command.split_first().is_some_and(|(program, args)| {
                PYTHONS.contains(&program.as_str()) && args == WRAPPER_ARGS
            });
            if !runs_the_wrapper {
                problems.push(format!("its ENTRYPOINT is {}", entrypoint.args));
            }
        }
    }

    if problems.is_empty() {
        return Ok(());
    }
    let entrypoint = [&PYTHONS[..1], &WRAPPER_ARGS].concat();
    Err(format!(
        "Big Bad Bots images must start through the log-cap wrapper: {}. Copy log_cap.py from a \
         Big Bad Bots starter folder into this folder, keep the starter's `COPY log_cap.py \
         {LOG_CAP_SCRIPT}` line and its ENTRYPOINT {entrypoint:?}, and put your bot command in \
         CMD.",
        problems.join("; ")
    ))
}
