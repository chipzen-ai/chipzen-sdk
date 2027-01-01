//! The package check: the last step of `chipzen-sdk validate`.
//!
//! It builds the bot's Docker image, starts it the way the platform's upload
//! review does (its own entrypoint, the same environment variables, memory and
//! sandbox, no network) and plays one recorded hand to it. Then it starts it once
//! more, for a question at a table of three players: a real match never changes its
//! table.
//!
//! THE LIMIT: recorded messages only. No dealing, no rules, no opponent, no
//! result or score, and no way to chain hands into a match. The messages and the
//! program that sends them are in `package_check/`, copied byte for byte from the
//! Python package; `server.py` there says what may never be added. This module
//! only starts containers and reports what happened.

use serde_json::{json, Value};
use std::io::{BufRead, BufReader, IsTerminal, Read, Seek, Write};
use std::path::Path;
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicU32, Ordering};
use std::time::{Duration, Instant};

const SERVER: &str = include_str!("package_check/server.py");
const RECORDINGS: &str = include_str!("package_check/recordings.json");

pub const QUESTION: &str =
    "Also test the finished package? It builds your Docker image and starts your bot, \
     about 2 minutes when your code changed. [Y/n] ";

/// How much of the bot's own output a failure shows.
const LOG_LINES: usize = 15;
const LOG_WIDTH: usize = 200;

/// How the line starts that the SDK writes when it answers in place of the bot
/// (`REPLACED` in chipzen-bot). Such an answer is legal, so only this line tells.
const REPLACED: &str = "chipzen-sdk: your bot's answer was replaced: ";
/// The last chipzen-bot that does not write it.
const LAST_SILENT: [u32; 3] = [0, 7, 0];

/// What the step did: a skip's reason, or the check's report.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Outcome {
    Pass(String),
    Fail(String),
    Skip(String),
}

/// Puts the question to the person; `None` when the input ended.
pub type Ask<'a> = &'a mut dyn FnMut(&str) -> Option<String>;

/// Whether a person can answer a question here.
pub fn someone_there() -> bool {
    let ci = std::env::var("CI").is_ok_and(|value| !value.is_empty());
    !ci && std::io::stdin().is_terminal() && std::io::stdout().is_terminal()
}

/// Ask on the terminal.
pub fn ask_on_terminal(question: &str) -> Option<String> {
    print!("{question}");
    std::io::stdout().flush().ok()?;
    let mut line = String::new();
    match std::io::stdin().read_line(&mut line) {
        Ok(read) if read > 0 => Some(line),
        _ => None,
    }
}

/// Offer the check, and run it unless something says not to.
///
/// `wanted` is what the flags say (`None`: neither was given). `ask` is `None`
/// when nobody is there to answer. `docker` is the docker command.
pub fn package_check(
    bot_dir: &Path,
    wanted: Option<bool>,
    ask: Option<Ask>,
    docker: &[&str],
) -> Outcome {
    package_check_for("nlhe", bot_dir, wanted, ask, docker)
}

/// [`package_check`] for a bot that plays `game`: `"nlhe"` or `"bigbadbots"`.
pub fn package_check_for(
    game: &str,
    bot_dir: &Path,
    wanted: Option<bool>,
    ask: Option<Ask>,
    docker: &[&str],
) -> Outcome {
    let nobody = || Outcome::Skip("nobody here to ask; --package-check runs it".into());
    if wanted == Some(false) {
        return Outcome::Skip("--no-package-check was given".into());
    }
    if wanted.is_none() && ask.is_none() {
        return nobody();
    }
    let arch = match docker_arch(docker) {
        Ok(arch) => arch,
        Err(reason) => return Outcome::Skip(reason),
    };
    if let (None, Some(ask)) = (wanted, ask) {
        let Some(answer) = ask(QUESTION) else {
            return nobody();
        };
        if !["", "y", "yes"].contains(&answer.trim().to_lowercase().as_str()) {
            return Outcome::Skip("you chose to skip it; --package-check runs it".into());
        }
    }
    // An error here is Docker's, not the bot's.
    build_and_play(game, bot_dir, docker, &arch).unwrap_or_else(Outcome::Skip)
}

/// The processor Docker runs on, or why the check cannot run.
fn docker_arch(docker: &[&str]) -> Result<String, String> {
    let not_running = || "Docker is not running, or not set to Linux containers".to_string();
    let mut child = command(docker)
        .args(["version", "--format", "{{.Server.Os}}/{{.Server.Arch}}"])
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|_| "it needs Docker, which is not installed".to_string())?;
    if !wait(&mut child, Duration::from_secs(30)) {
        stop(&mut child);
        return Err(not_running());
    }
    let done = child.wait_with_output().map_err(|_| not_running())?;
    let answer = String::from_utf8_lossy(&done.stdout);
    match answer.trim().split_once('/') {
        Some(("linux", arch)) if done.status.success() => Ok(arch.to_string()),
        _ => Err(not_running()),
    }
}

fn build_and_play(
    game: &str,
    bot_dir: &Path,
    docker: &[&str],
    arch: &str,
) -> Result<Outcome, String> {
    let data: Value = serde_json::from_str(RECORDINGS).expect("recordings.json is JSON");
    if data["games"][game].is_null() {
        return Err(format!("there is no recording of {game}"));
    }
    // Names only have to differ from those of another check on this computer, also of one
    // that starts in the same microsecond in another thread of this process.
    static CHECKS: AtomicU32 = AtomicU32::new(0);
    let nth = CHECKS.fetch_add(1, Ordering::Relaxed);
    let since_1970 = std::time::UNIX_EPOCH.elapsed().unwrap_or_default();
    let micros = since_1970.as_micros();
    let name = format!("pkgcheck-{}-{micros}-{nth}", std::process::id());
    let image = format!("{name}:bot");

    println!("Building the package (docker build)...");
    let built = command(docker)
        .args(["build", "--platform", "linux/amd64", "-t", &image])
        .arg(bot_dir)
        .stdin(Stdio::null())
        .status();
    if !built.is_ok_and(|status| status.success()) {
        let message = "docker build failed; its output is above";
        return Ok(Outcome::Fail(message.into()));
    }
    let outcome = play_image(docker, arch, &name, &image, &data, game);
    let _ = command(docker).args(["rmi", "-f", &image]).output();
    outcome
}

fn play_image(
    docker: &[&str],
    arch: &str,
    name: &str,
    image: &str,
    data: &Value,
    game: &str,
) -> Result<Outcome, String> {
    let inspected = command(docker)
        .args(["image", "inspect", "--format", "{{.Config.User}}", image])
        .output()
        .map_err(|error| format!("Docker could not read the package: {error}"))?;
    if !inspected.status.success() {
        let error = String::from_utf8_lossy(&inspected.stderr);
        return Err(format!(
            "Docker could not read the package: {}",
            error.trim()
        ));
    }
    let user = String::from_utf8_lossy(&inspected.stdout);
    if ["", "root", "0"].contains(&user.trim().split(':').next().unwrap_or("")) {
        return Ok(Outcome::Fail(
            "the package runs as root, which the platform refuses. Add a user and a USER line \
             before the ENTRYPOINT, as the starter's Dockerfile does"
                .into(),
        ));
    }

    println!("Starting your bot...");
    let play = |steps, name: &str| play_recording(docker, arch, name, image, data, game, steps);
    let (outcome, silent) = play("steps", name)?;
    let Outcome::Pass(first) = outcome else {
        return Ok(outcome);
    };
    let has_more = !data["games"][game]["steps_three_players"].is_null();
    let again = if has_more {
        println!("Starting it again, at a table of three players...");
        play("steps_three_players", &format!("{name}-3"))?.0
    } else {
        Outcome::Pass(String::new())
    };
    let at_three = |message| format!("at a table of three players, {message}");
    Ok(match again {
        Outcome::Pass(second) => {
            let mut message = first;
            if has_more {
                message += &format!("; {}", at_three(second));
            }
            if silent {
                message += &format!(
                    ". Not checked: whether the SDK had to answer in place of your bot. The \
                     chipzen-bot in the image does not report that; a version after {} does",
                    last_silent()
                );
            }
            Outcome::Pass(message)
        }
        Outcome::Fail(why) => Outcome::Fail(at_three(why)),
        Outcome::Skip(why) => Outcome::Skip(why),
    })
}

/// Start the package and play `steps` of the recording, one recorded hand, to it.
/// The second value says that the bot's chipzen-bot may hide a replaced answer.
fn play_recording(
    docker: &[&str],
    arch: &str,
    name: &str,
    image: &str,
    data: &Value,
    game: &str,
    steps: &str,
) -> Result<(Outcome, bool), String> {
    let recording = &data["games"][game];
    let text = |value: &Value| value.as_str().unwrap_or_default().to_string();
    let memory = text(&recording["memory"]);

    let mut server = command(docker);
    server
        .args(["run", "--rm", "--name", &format!("{name}-server")])
        .args(["-i", "--network", "none", &text(&data["server_image"])])
        .args(["python", "-u", "-"]);
    let mut bot = command(docker);
    bot.args(["run", "--rm", "--name", &format!("{name}-bot")])
        .args(["--network", &format!("container:{name}-server")])
        .args(data["bot_args"].as_array().into_iter().flatten().map(text))
        .args(["--memory", &memory, "--memory-swap", &memory]);
    if arch == "amd64" {
        // Elsewhere the package is emulated, which is slow enough.
        bot.args(["--cpus", &text(&recording["cpus"])]);
    }
    bot.arg(image);

    // A JSON string is also a Python string literal.
    let literal = Value::String(json!({ "steps": recording[steps] }).to_string());
    let program = format!("{SERVER}\nmain(json.loads({literal}))\n");
    let mut stop_bot = command(docker);
    stop_bot.args(["rm", "-f", &format!("{name}-bot")]);
    let played = play(server, &program, bot, stop_bot);
    let (bot, server) = (format!("{name}-bot"), format!("{name}-server"));
    let _ = command(docker).args(["rm", "-f", &bot, &server]).output();
    let played = played?;

    if played.exit_code == Some(125) {
        // docker's own code for "docker run itself failed"
        return Err(format!(
            "Docker could not start the bot's container: {}",
            played.output
        ));
    }
    let said = |field: &str| played.verdict.as_ref().map(|verdict| &verdict[field]);
    let mut message = said("message").map_or("the bot stopped before it was done".into(), text);
    let passed = said("ok") == Some(&Value::Bool(true));
    let agent = said("user_agent").map_or(String::new(), text);
    let replaced = replaced_answer(&played.output, &agent);
    if passed && replaced.is_none() {
        return Ok((Outcome::Pass(message), is_silent(&agent) != Some(false)));
    }
    if let Some(replaced) = replaced {
        // Whatever else went wrong comes after it.
        message = replaced.trim_end_matches('.').to_string();
    } else if let Some(code) = played.exit_code {
        message += &format!("; it exited with code {code}");
        if code == 137 {
            message += &format!(" (it may have used more than its {memory} of memory)");
        }
    }
    if arch != "amd64" {
        message += ". This computer emulates the platform's processor, which is slower";
    }
    if !played.output.is_empty() {
        message += ". The bot's last output:";
        let lines: Vec<&str> = played.output.lines().collect();
        for line in &lines[lines.len().saturating_sub(LOG_LINES)..] {
            let line: String = line.chars().take(LOG_WIDTH).collect();
            message += &format!("\n      {line}");
        }
    }
    Ok((Outcome::Fail(message), false))
}

fn last_silent() -> String {
    LAST_SILENT.map(|part| part.to_string()).join(".")
}

/// Whether the bot's chipzen-bot is a version that does not write [`REPLACED`];
/// `None` when the bot does not say which version it has.
fn is_silent(user_agent: &str) -> Option<bool> {
    let version = user_agent.strip_prefix("chipzen-sdk-rust/")?;
    let parts: Vec<u32> = version
        .split(['.', '-', '+'])
        .take(3)
        .map_while(|part| part.parse().ok())
        .collect();
    (parts.len() == 3).then(|| parts[..] <= LAST_SILENT[..])
}

/// What to say when the bot's output shows that the SDK answered in its place.
fn replaced_answer(output: &str, user_agent: &str) -> Option<String> {
    if let Some((_, reason)) = output.lines().find_map(|line| line.split_once(REPLACED)) {
        return Some(format!(
            "the SDK had to answer in place of your bot: {}",
            reason.trim()
        ));
    }
    // An older SDK only leaves Rust's own message. A newer one is trusted: there a
    // panic without the line is one the bot caught itself.
    if is_silent(user_agent) != Some(true) {
        return None;
    }
    let is_panic = |line: &&str| line.starts_with("thread '") && line.contains(" panicked at ");
    let panics = output.lines().filter(is_panic).count();
    // The SDK reports a panic in a hook such as on_round_result, which costs no answer.
    let in_hooks = output
        .lines()
        .filter(|line| line.starts_with("chipzen-sdk: bot ") && line.contains("() panicked; "))
        .count();
    if panics <= in_hooks {
        return None;
    }
    Some(format!(
        "your bot panicked (see its output). Its chipzen-bot ({}) hides a panic in decide() by \
         sending check or fold, and does not say whether that happened. Fix the panic, or use a \
         version after {}, which does say it.",
        user_agent.trim_start_matches("chipzen-sdk-rust/"),
        last_silent()
    ))
}

/// The last line of `validate`: what was checked and what was not. Only a tested
/// package is ready to upload. `outcome` is `None` when a check on the folder failed.
pub fn last_line(failed: usize, outcome: Option<&Outcome>) -> String {
    match outcome {
        None => format!(
            "{failed} check{} failed. Fix the issues above before uploading. \
             Not checked: the finished package.",
            if failed == 1 { "" } else { "s" }
        ),
        Some(Outcome::Skip(reason)) => format!(
            "The checks on your folder passed. Not checked: the finished package ({reason})."
        ),
        Some(Outcome::Fail(_)) => "The finished package failed. The checks on your folder passed. \
             Fix the package before uploading."
            .into(),
        Some(Outcome::Pass(_)) => "All checks passed, on your folder and on the finished package. \
             Your bot is ready to upload."
            .into(),
    }
}

/// The last line instead, when the check was asked for by option and skipped for
/// `reason`. That is a failure: a script would read a skip as "passed".
pub fn not_run_line(reason: &str) -> String {
    format!(
        "The checks on your folder passed, but the package check you asked for could not run: \
         {reason}. The finished package was not checked."
    )
}

struct Played {
    /// The server's verdict; `None` when the bot stopped before there was one.
    verdict: Option<Value>,
    exit_code: Option<i32>,
    output: String,
}

/// Run both containers.
fn play(
    mut server: Command,
    program: &str,
    mut bot: Command,
    mut stop_bot: Command,
) -> Result<Played, String> {
    let no_server = |_| "Docker could not start the local message server".to_string();
    let mut server = server
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .map_err(no_server)?;
    if let Some(mut stdin) = server.stdin.take() {
        // When it ended already, the missing "ready" says so.
        let _ = stdin.write_all(program.as_bytes());
    }
    let mut said = BufReader::new(server.stdout.take().expect("stdout is piped"));
    let mut line = String::new();
    let _ = said.read_line(&mut line);
    if line.trim() != "ready" {
        stop(&mut server);
        return Err("Docker could not start the local message server (see above)".into());
    }

    let started = tempfile::tempfile().and_then(|log| {
        let (out, err) = (log.try_clone()?, log.try_clone()?);
        let bot = bot.stdin(Stdio::null()).stdout(out).stderr(err).spawn()?;
        Ok((log, bot))
    });
    let (mut log, mut bot) = match started {
        Ok(started) => started,
        Err(error) => {
            stop(&mut server);
            return Err(format!("the bot's container could not be started: {error}"));
        }
    };
    while !ended(&mut server) && !ended(&mut bot) {
        std::thread::sleep(Duration::from_millis(50));
    }
    // A bot that stopped: the server notices, if they were connected.
    wait(&mut server, Duration::from_secs(2));
    stop(&mut server);
    let mut last_line = String::new();
    let _ = said.read_to_string(&mut last_line);
    let verdict: Option<Value> = serde_json::from_str(last_line.trim()).ok();
    if verdict.as_ref().is_none_or(|v| v["gone"] == true) {
        // For the last output of a bot that is crashing.
        wait(&mut bot, Duration::from_secs(2));
    }
    let status = bot.try_wait().ok().flatten();
    if status.is_none() {
        // docker hands over the last of the bot's output when the container ends.
        let _ = stop_bot.output();
        wait(&mut bot, Duration::from_secs(10));
    }
    let exit_code = status.and_then(|status| status.code());
    stop(&mut bot);

    let mut output = Vec::new();
    let _ = log.rewind();
    let _ = log.read_to_end(&mut output);
    Ok(Played {
        verdict,
        exit_code,
        output: String::from_utf8_lossy(&output).trim().to_string(),
    })
}

fn command(docker: &[&str]) -> Command {
    let mut command = Command::new(docker[0]);
    command.args(&docker[1..]);
    command
}

fn ended(child: &mut Child) -> bool {
    !matches!(child.try_wait(), Ok(None))
}

/// Wait until the process ends, but no longer than `limit`. Says whether it ended.
fn wait(child: &mut Child, limit: Duration) -> bool {
    let started = Instant::now();
    while !ended(child) {
        if started.elapsed() > limit {
            return false;
        }
        std::thread::sleep(Duration::from_millis(50));
    }
    true
}

fn stop(child: &mut Child) {
    let _ = child.kill();
    let _ = child.wait();
}
