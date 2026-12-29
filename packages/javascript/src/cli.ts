/**
 * CLI dispatcher for `chipzen-sdk` (init / validate).
 *
 * Mirrors the Python CLI's two-command surface. Uses Node's built-in
 * `parseArgs` so we don't pull in commander/yargs as a dep.
 */

import { parseArgs } from "node:util";
import path from "node:path";

import {
  askOnTerminal,
  lastLine,
  OFF_FLAG,
  ON_FLAG,
  type Outcome,
  packageCheck,
  someoneThere,
} from "./package_check.js";
import { runExternalCli } from "./run_external.js";
import { DEFAULT_TEMPLATE, scaffoldBot, TEMPLATES } from "./scaffold.js";
import {
  type ValidateGame,
  botGame,
  validateBot,
  DEFAULT_MAX_UPLOAD_BYTES,
  DEFAULT_TIMEOUT_WARN_MS,
  VALIDATE_GAMES,
} from "./validate.js";
import { VERSION } from "./version.js";

const COMMANDS = {
  init: "Scaffold a new bot project from a starter template",
  validate: "Run pre-upload checks: size, syntax, imports, smoke test, timeout",
  "run-external":
    "Run a bot on the external-API remote-play path (lobby -> matched -> play)",
} as const;

export async function main(argv: string[] = process.argv.slice(2)): Promise<void> {
  if (argv.length === 0 || argv[0] === "--help" || argv[0] === "-h") {
    printHelp();
    process.exit(argv.length === 0 ? 1 : 0);
  }

  if (argv[0] === "--version") {
    console.log(`@chipzen-ai/bot ${VERSION}`);
    return;
  }

  const [command, ...rest] = argv;
  try {
    await runCommand(command, rest);
  } catch (err) {
    // An unknown option, or one without its value: say so, without a stack.
    const code = String((err as NodeJS.ErrnoException | null)?.code);
    if (!code.startsWith("ERR_PARSE_ARGS_")) throw err;
    console.error(`error: ${(err as Error).message}`);
    console.error(`Run 'chipzen-sdk ${command} --help' for the options.`);
    process.exit(2);
  }
}

async function runCommand(command: string | undefined, rest: string[]): Promise<void> {
  switch (command) {
    case "init":
      await initCli(rest);
      return;
    case "validate":
      await validateCli(rest);
      return;
    case "run-external":
      await runExternalCli(rest);
      return;
    default:
      console.error(`Unknown command: ${command}`);
      console.error("");
      printHelp();
      process.exit(1);
  }
}

function printHelp(): void {
  console.log("Chipzen Bot SDK");
  console.log("");
  console.log("Usage: chipzen-sdk <command> [options]");
  console.log("");
  console.log("Commands:");
  for (const [name, desc] of Object.entries(COMMANDS)) {
    console.log(`  ${name.padEnd(14)} ${desc}`);
  }
  console.log("");
  console.log("Run 'chipzen-sdk <command> --help' for details on a specific command.");
  console.log("Run 'chipzen-sdk --version' for the installed version.");
}

// ---------------------------------------------------------------------------
// init
// ---------------------------------------------------------------------------

/** Why `init --template <name>` does not work for a name that is not in `TEMPLATES`. */
function noTemplate(name: string): string {
  if (/^(chess|fogofwar)/.test(name)) {
    return (
      "chess and Fog of War bots are Python only. Use the Python SDK: " +
      "pip install chipzen-bot, then chipzen-sdk init <name> --template " +
      name
    );
  }
  return (
    `there is no template ${JSON.stringify(name)}. The JavaScript SDK has ` +
    "one starter for poker (--template poker, the default) and one for Big Bad Bots " +
    "(--template bigbadbots)."
  );
}

async function initCli(args: string[]): Promise<void> {
  if (args[0] === "--help" || args[0] === "-h") {
    console.log("Usage: chipzen-sdk init <name> [--dir <parent>] [--template <name>]");
    console.log("");
    console.log("Scaffold a new Chipzen bot project under <parent>/<name>.");
    console.log("Default parent is the current directory.");
    console.log("");
    console.log("Templates:");
    console.log("  poker         A poker bot (the default)");
    console.log("  bigbadbots    Rusher, a Big Bad Bots bot");
    return;
  }

  const { values, positionals } = parseArgs({
    args,
    options: { dir: { type: "string" }, template: { type: "string" } },
    allowPositionals: true,
  });

  const templateName = values.template ?? DEFAULT_TEMPLATE;
  const template = TEMPLATES.get(templateName);
  if (template === undefined) {
    console.error(`error: ${noTemplate(templateName)}`);
    process.exit(2);
  }

  const name = positionals[0];
  if (!name) {
    console.error("error: chipzen-sdk init requires a <name> positional argument");
    process.exit(2);
  }

  try {
    const created = await scaffoldBot(name, { parentDir: values.dir, template: templateName });
    console.log(`Created bot project: ${created}`);
    console.log("");
    console.log("Next steps:");
    console.log(`  cd ${name}`);
    console.log("  npm install");
    for (const line of template.editHint) console.log(`  # ${line}`);
    console.log("  npx chipzen-sdk validate .");
    console.log("");
    console.log("Then upload it, and the platform runs it:");
    console.log("  docker build --platform linux/amd64 -t my-bot:v1 .");
    console.log("  # On Windows, run the next line in Git Bash or WSL: PowerShell corrupts the archive.");
    console.log("  docker save my-bot:v1 | gzip > my-bot.tar.gz");
    console.log("  # Upload my-bot.tar.gz through the Chipzen web UI. See README.md.");
    console.log("");
    if (template.noRemotePlay !== undefined) {
      console.log(`Remote play is not open for ${template.noRemotePlay} yet: a bot that runs on your own`);
      console.log("computer gets no matches. Upload the image to play.");
      return;
    }
    console.log("Or run it on this computer as a remote bot, without Docker:");
    console.log("  # Create a remote bot and its token in the Chipzen web UI, and put both in a");
    console.log("  # chipzen.toml file here:");
    console.log("  #   [external_api]");
    console.log('  #   bot_id = "<bot-uuid>"');
    console.log('  #   token = "cz_extbot_..."');
    console.log("  npx chipzen-sdk run-external bot.js");
  } catch (err) {
    console.error(`error: ${(err as Error).message}`);
    process.exit(1);
  }
}

// ---------------------------------------------------------------------------
// validate
// ---------------------------------------------------------------------------

async function validateCli(args: string[]): Promise<void> {
  if (args[0] === "--help" || args[0] === "-h") {
    console.log("Usage: chipzen-sdk validate <path> [options]");
    console.log("");
    console.log("Pre-upload validation. Checks performed:");
    console.log("  size            Directory size within upload limits");
    console.log("  file_structure  Entry point file (bot.js / bot.mjs / bot.cjs / main.js)");
    console.log("  syntax          Valid JavaScript via `node --check`");
    console.log("  imports         No blocked sandbox modules; warn on fs/fs-promises");
    console.log("  bot_class       Class extending Bot, ChipzenBot or BigBadBotsBot exists");
    console.log("  decide_method   Bot class implements decide()");
    console.log("  dockerfile      A Dockerfile whose ENTRYPOINT/CMD starts the bot");
    console.log("  entry_main      The entry point calls main() (the starter's entry block)");
    console.log("  image_files     The image seems to get every local file the bot imports (warns only)");
    console.log("  image_data      The image seems to get every file the bot reads (warns only)");
    console.log("  smoke_test      Bot can be instantiated; decide() returns an Action preflop");
    console.log("                  and on the flop, turn and river");
    console.log("  timeout         Every decide() completes within the time limit");
    console.log("");
    console.log("A Big Bad Bots bot (a BigBadBotsBot subclass, or --game bigbadbots)");
    console.log("gets these instead of decide_method / timeout:");
    console.log("  act_method                   BigBadBotsBot subclass implements act()");
    console.log("  bigbadbots_choose_body       Every conformance request of each call is");
    console.log("  bigbadbots_bid               answered, and each answer is judged as the");
    console.log("  bigbadbots_fit               server judges it: a malformed answer fails,");
    console.log("  bigbadbots_act               a corrected (illegal) one warns");
    console.log("  bigbadbots_state_mutation    No handler changes the state it is handed");
    console.log("  bigbadbots_timing            Answers in time: 250 ms per fight tick and");
    console.log("                               one 3 s time bank for all of them");
    console.log("  bigbadbots_exit              No handler calls process.exit()");
    console.log("  bigbadbots_crash_every_tick  act() does not throw on every tick");
    console.log("  bigbadbots_dockerfile        With a Dockerfile in the folder: the image");
    console.log("                               starts through the log-cap wrapper");
    console.log("");
    console.log("With --check-connectivity, four protocol scenarios also run:");
    console.log("  connectivity_full_match    Drive 1 canned match end-to-end");
    console.log("  multi_turn_request_id_echo Drive 3 turn_requests across phases");
    console.log("                             and verify request_id echo on each");
    console.log("  action_rejected_recovery   Verify safe-fallback retry on rejection");
    console.log("  retry_storm_bounded        Verify reactive response to 3 back-to-back");
    console.log("                             action_rejected messages");
    console.log("  hooks                      No hook such as onTurnResult throws (shown");
    console.log("                             only on a problem, as a warning), and none leaves");
    console.log("                             a rejected promise unhandled (a failure)");
    console.log("");
    console.log("Last step, the package check: validate offers to build your Docker image,");
    console.log("start it the way the platform does and play one recorded hand to it. It");
    console.log("needs Docker. Without a terminal to ask on (CI, scripts) it is skipped,");
    console.log(`unless ${ON_FLAG} is given. A skip is not a failure; a package that`);
    console.log(`fails the check is, and so is ${ON_FLAG} when the check cannot`);
    console.log("run, for example without Docker.");
    console.log("");
    console.log("The validator is a courtesy linter -- the authoritative gate is");
    console.log("server-side seccomp + cap-drop on the bot container.");
    console.log("");
    console.log("Options:");
    console.log("  --entry-point <name>      Override entry-point filename");
    console.log("  --max-size-mb <int>       Max upload size in MB (default: " +
      `${DEFAULT_MAX_UPLOAD_BYTES / (1024 * 1024)})`);
    console.log("  --timeout-warn-ms <int>   Warn-threshold for decide() in ms (default: " +
      `${DEFAULT_TIMEOUT_WARN_MS})`);
    console.log("  --check-connectivity      Run the 4 protocol-conformance scenarios (poker)");
    console.log("  --game <auto|nlhe|bigbadbots>");
    console.log("                            Which game's checks to run (default: auto, which");
    console.log("                            picks bigbadbots for a BigBadBotsBot subclass)");
    console.log(`  ${ON_FLAG}           Test the finished package too, without asking`);
    console.log(`  ${OFF_FLAG}        Do not test the finished package`);
    console.log("  --no-color                Disable colored output");
    return;
  }

  const { values, positionals } = parseArgs({
    args,
    options: {
      "entry-point": { type: "string" },
      "max-size-mb": { type: "string" },
      "timeout-warn-ms": { type: "string" },
      "check-connectivity": { type: "boolean" },
      game: { type: "string" },
      "package-check": { type: "boolean" },
      "no-package-check": { type: "boolean" },
      "no-color": { type: "boolean" },
    },
    allowPositionals: true,
  });

  const target = positionals[0];
  if (!target) {
    console.error("error: chipzen-sdk validate requires a <path> positional argument");
    process.exit(2);
  }

  const maxBytes = values["max-size-mb"]
    ? parseInt(values["max-size-mb"], 10) * 1024 * 1024
    : DEFAULT_MAX_UPLOAD_BYTES;
  const timeoutWarn = values["timeout-warn-ms"]
    ? parseInt(values["timeout-warn-ms"], 10)
    : DEFAULT_TIMEOUT_WARN_MS;

  const gameArg = values.game ?? "auto";
  if (gameArg !== "auto" && !(VALIDATE_GAMES as readonly string[]).includes(gameArg)) {
    console.error(
      `error: --game must be one of: auto, ${VALIDATE_GAMES.join(", ")} (got ${JSON.stringify(gameArg)})`,
    );
    process.exit(2);
  }

  const wanted = values["no-package-check"] ? false : values["package-check"];
  const dir = path.resolve(target);
  const game = gameArg === "auto" ? undefined : (gameArg as ValidateGame);
  const results = await validateBot(dir, {
    game,
    entryPoint: values["entry-point"],
    maxUploadBytes: maxBytes,
    timeoutWarnMs: timeoutWarn,
    checkConnectivity: values["check-connectivity"] ?? false,
  });

  const [green, yellow, red, reset] =
    !values["no-color"] && process.stdout.isTTY
      ? ["\x1b[92m", "\x1b[93m", "\x1b[91m", "\x1b[0m"]
      : ["", "", "", ""];
  const icons = {
    pass: `${green}PASS${reset}`,
    warn: `${yellow}WARN${reset}`,
    fail: `${red}FAIL${reset}`,
  };
  console.log("");
  console.log("Chipzen Bot Validation");
  console.log("=".repeat(50));
  for (const r of results) console.log(`  [${icons[r.severity]}] ${r.name}: ${r.message}`);
  console.log("");

  const failed = results.filter((r) => r.severity === "fail").length;
  let outcome: Outcome | null = null;
  if (failed === 0) {
    outcome = await packageCheck(dir, game ?? (await botGame(dir, values["entry-point"])), {
      wanted,
      ask: someoneThere() ? askOnTerminal : undefined,
    });
    if (outcome.status !== "skip") {
      console.log(`  [${icons[outcome.status]}] package: ${outcome.message}`);
      console.log("");
    }
  }
  const notRun = wanted === true && outcome?.status === "skip";
  const bad = failed > 0 || notRun || outcome?.status === "fail";
  const color = bad ? red : outcome?.status === "skip" ? yellow : green;
  console.log(`${color}${lastLine(failed, outcome, notRun)}${reset}`);
  if (bad) process.exit(1);
}
