/**
 * The package check: the last step of `chipzen-sdk validate`.
 *
 * It builds the bot's Docker image, starts it the way the platform's upload
 * review does (its own entrypoint, the same environment variables, memory and
 * sandbox, no network) and plays one recorded hand to it.
 *
 * THE LIMIT: recorded messages only. No dealing, no rules, no opponent, no
 * result or score, and no way to chain hands into a match. The messages and the
 * program that sends them are in `package_check/`, copied byte for byte from the
 * Python package; `server.py` there says what may never be added. This module
 * only starts containers and reports what happened.
 */

import { type ChildProcess, spawn } from "node:child_process";
import { randomBytes } from "node:crypto";
import { readFileSync } from "node:fs";
import path from "node:path";
import { createInterface } from "node:readline/promises";
import { fileURLToPath } from "node:url";

import type { ValidateGame } from "./validate.js";

export const QUESTION =
  "Also test the finished package? It builds your Docker image and starts your bot, " +
  "about 1 minute the first time, less after that. [Y/n] ";
export const ON_FLAG = "--package-check";
export const OFF_FLAG = "--no-package-check";

/** How much of the bot's own output a failure shows. */
const LOG_LINES = 15;
const LOG_WIDTH = 200;

/** What the step did: `message` is a skip's reason, or the check's report. */
export interface Outcome {
  status: "pass" | "fail" | "skip";
  message: string;
}

export interface PackageCheckOptions {
  /** What the flags say; undefined when neither was given. */
  wanted?: boolean;
  /** Puts the question to the person (null: the input ended); undefined when nobody is there. */
  ask?: (question: string) => Promise<string | null>;
  /** The docker command. */
  docker?: string[];
}

interface Recording {
  memory: string;
  cpus: string;
}

/** Docker, not the bot, stopped the check. */
class CouldNotRunError extends Error {}

const skip = (message: string): Outcome => ({ status: "skip", message });

/** Whether a person can answer a question here. */
export function someoneThere(): boolean {
  return !process.env.CI && Boolean(process.stdin.isTTY && process.stdout.isTTY);
}

/** Ask on the terminal. */
export async function askOnTerminal(question: string): Promise<string | null> {
  const terminal = createInterface({ input: process.stdin, output: process.stdout });
  const ended = new Promise<null>((resolve) => terminal.once("close", () => resolve(null)));
  terminal.once("SIGINT", () => process.exit(130));
  try {
    return await Promise.race([terminal.question(question), ended]);
  } finally {
    terminal.close();
  }
}

/** Offer the check, and run it unless something says not to. */
export async function packageCheck(
  botDir: string,
  game: ValidateGame,
  options: PackageCheckOptions = {},
): Promise<Outcome> {
  const { wanted, ask, docker = ["docker"] } = options;
  const nobody = skip(`nobody here to ask; ${ON_FLAG} runs it`);
  if (wanted === false) return skip(`${OFF_FLAG} was given`);
  if (wanted === undefined && !ask) return nobody;
  const query = ["version", "--format", "{{.Server.Os}}/{{.Server.Arch}}"];
  const version = await run([...docker, ...query], "pipe", 30_000);
  if (version.code === null) return skip("it needs Docker, which is not installed");
  const [system, arch] = version.output.trim().split("/");
  if (version.code !== 0 || system !== "linux") {
    return skip("Docker is not running, or not set to Linux containers");
  }
  if (wanted === undefined && ask) {
    const answer = await ask(QUESTION);
    if (answer === null) return nobody;
    if (!["", "y", "yes"].includes(answer.trim().toLowerCase())) {
      return skip(`you chose to skip it; ${ON_FLAG} runs it`);
    }
  }
  try {
    return await buildAndPlay(botDir, game, docker, arch ?? "");
  } catch (err) {
    if (err instanceof CouldNotRunError) return skip(err.message);
    throw err;
  }
}

async function buildAndPlay(
  botDir: string,
  game: ValidateGame,
  docker: string[],
  arch: string,
): Promise<Outcome> {
  // package_check/ is next to both src/ and dist/.
  const dataDir = path.join(path.dirname(fileURLToPath(import.meta.url)), "..", "package_check");
  const data = JSON.parse(readFileSync(path.join(dataDir, "recordings.json"), "utf-8"));
  const recording: Recording = data.games[game];
  const name = `pkgcheck-${randomBytes(5).toString("hex")}`;
  const image = `${name}:bot`;
  const [serverName, botName] = [`${name}-server`, `${name}-bot`];

  console.log("Building the package (docker build)...");
  const build = ["build", "--platform", "linux/amd64", "-t", image, path.resolve(botDir)];
  if ((await run([...docker, ...build], "inherit")).code !== 0) {
    return { status: "fail", message: "docker build failed; its output is above" };
  }
  let played: Played;
  try {
    const user = await run([...docker, "image", "inspect", "--format", "{{.Config.User}}", image]);
    if (user.code !== 0) {
      throw new CouldNotRunError(`Docker could not read the package: ${user.output.slice(-300)}`);
    }
    if (["", "root", "0"].includes(user.output.trim().split(":")[0] ?? "")) {
      return {
        status: "fail",
        message:
          "the package runs as root, which the platform refuses. Add a user and a USER line " +
          "before the ENTRYPOINT, as the starter's Dockerfile does",
      };
    }
    console.log("Starting your bot...");
    const limits = ["--memory", recording.memory, "--memory-swap", recording.memory];
    // Elsewhere the package is emulated, which is slow enough.
    if (arch === "amd64") limits.push("--cpus", recording.cpus);
    const start = [...docker, "run", "--rm", "--name"];
    const server = ["-i", "--network", "none", data.server_image, "python", "-u", "-"];
    const bot = ["--network", `container:${serverName}`, ...data.bot_args, ...limits, image];
    // A JSON string is also a Python string literal.
    const program =
      readFileSync(path.join(dataDir, "server.py"), "utf-8") +
      `\nmain(json.loads(${JSON.stringify(JSON.stringify(recording))}))\n`;
    played = await play([...start, serverName, ...server], program, [...start, botName, ...bot]);
  } finally {
    await run([...docker, "rm", "-f", botName, serverName]);
    await run([...docker, "rmi", "-f", image]);
  }

  const { verdict, exitCode, output } = played;
  if (exitCode === 125) {
    // docker's own code for "docker run itself failed"
    throw new CouldNotRunError(`Docker could not start the bot's container: ${output.slice(-300)}`);
  }
  if (verdict?.ok) return { status: "pass", message: verdict.message };
  let message = verdict?.message ?? "the bot stopped before it was done";
  if (exitCode !== null) {
    message += `; it exited with code ${exitCode}`;
    if (exitCode === 137) {
      message += ` (it may have used more than its ${recording.memory} of memory)`;
    }
  }
  if (arch !== "amd64") {
    message += ". This computer emulates the platform's processor, which is slower";
  }
  if (output) {
    const tail = output.split(/\r?\n/).slice(-LOG_LINES);
    message += `. The bot's last output:\n${tail.map((line) => `      ${line.slice(0, LOG_WIDTH)}`).join("\n")}`;
  }
  return { status: "fail", message };
}

interface Played {
  verdict: { ok: boolean; message: string; gone?: boolean } | null;
  exitCode: number | null;
  output: string;
}

/** Run both containers: the server's verdict, and the bot's exit code and output. */
async function play(
  serverCommand: string[],
  program: string,
  botCommand: string[],
): Promise<Played> {
  const server = start(serverCommand, ["pipe", "pipe", "inherit"]);
  let bot: Started | undefined;
  try {
    server.child.stdin?.on("error", () => {}); // it ended already; no "ready" says so
    server.child.stdin?.end(program);
    const ready = new Promise<void>((resolve) => {
      server.child.stdout?.on("data", () => server.output().startsWith("ready") && resolve());
    });
    await Promise.race([ready, server.ended]);
    if (!server.output().startsWith("ready")) {
      throw new CouldNotRunError("Docker could not start the local message server (see above)");
    }
    bot = start(botCommand, ["ignore", "pipe", "pipe"]);
    await Promise.race([server.ended, bot.ended]);
    // A bot that stopped: the server notices, if they were connected.
    await Promise.race([server.ended, sleep(2000)]);
    const lastLine = server.output().trim().split("\n").slice(1).join("");
    const verdict = lastLine ? JSON.parse(lastLine) : null;
    // For the last output of a bot that is crashing.
    if (!verdict || verdict.gone) await Promise.race([bot.ended, sleep(2000)]);
    return { verdict, exitCode: bot.child.exitCode, output: bot.output().trim() };
  } finally {
    server.child.kill("SIGKILL");
    bot?.child.kill("SIGKILL");
  }
}

interface Started {
  child: ChildProcess;
  output: () => string;
  /** The exit code; null when it could not start, -1 when it was killed. */
  ended: Promise<number | null>;
}

function start(
  command: string[],
  stdio: ("pipe" | "ignore" | "inherit")[],
  timeout?: number,
): Started {
  const child = spawn(command[0]!, command.slice(1), { stdio, timeout });
  let output = "";
  for (const stream of [child.stdout, child.stderr]) {
    stream?.setEncoding("utf-8").on("data", (text: string) => (output += text));
  }
  const ended = new Promise<number | null>((resolve) => {
    child.once("error", () => resolve(null));
    child.once("close", (code) => resolve(code ?? -1));
  });
  return { child, output: () => output, ended };
}

async function run(
  command: string[],
  out: "pipe" | "inherit" = "pipe",
  timeout?: number,
): Promise<{ code: number | null; output: string }> {
  const started = start(command, ["ignore", out, out], timeout);
  return { code: await started.ended, output: started.output() };
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms).unref());
}

/** What was checked and what was not. Only a tested package is ready to upload. */
export function lastLine(failed: number, outcome: Outcome | null): string {
  if (outcome === null) {
    return (
      `${failed} check${failed === 1 ? "" : "s"} failed. Fix the issues above before uploading. ` +
      "Not checked: the finished package."
    );
  }
  switch (outcome.status) {
    case "skip":
      return (
        "The checks on your folder passed. Not checked: the finished package " +
        `(${outcome.message}).`
      );
    case "fail":
      return (
        "The finished package failed. The checks on your folder passed. Fix the package " +
        "before uploading."
      );
    case "pass":
      return (
        "All checks passed, on your folder and on the finished package. " +
        "Your bot is ready to upload."
      );
  }
}
