#!/usr/bin/env node
/**
 * Run the bot commands of the packed JavaScript package, as a user has it.
 *
 * Usage: node scripts/check_js_packed_cli.mjs    (after `pnpm build` in packages/javascript)
 *
 * Packs the package and installs it with npm in clean folders outside the repo.
 * There, `chipzen-sdk run-external` plays one match against a local stand-in for
 * the platform, and `chipzen-sdk validate` checks the same bot. The bots import
 * the installed package: the tests inside the repo load one copy of the source for
 * both, so they did not see that the command and the library each had their own
 * `Bot` class (chipzen-ai/chipzen-sdk#380).
 *
 * It also checks what else a new builder meets in the installed package: the
 * license, the version, the types, and a new project started with `node bot.js` and
 * given a second file.
 */

import { execFileSync, spawn } from "node:child_process";
import fs from "node:fs";
import { createRequire } from "node:module";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const PACKAGE = path.join(path.dirname(fileURLToPath(import.meta.url)), "../packages/javascript");
const TIMEOUT_MS = 30_000;

// Raises to 40, which the SDK never does by itself: its own answers are check and fold.
const POKER = (load, save) => `${load}
class MyBot extends Bot {
  decide(state) {
    return state.validActions.includes("raise") ? Action.raiseTo(40) : Action.fold();
  }
}
${save}
`;
const ESM = POKER('import { Action, Bot } from "@chipzen-ai/bot";', "export { MyBot };");
const COMMONJS = POKER(
  'const { Action, Bot } = require("@chipzen-ai/bot");',
  "module.exports = { MyBot };",
);
const BIG_BAD_BOTS = `import { Action, BigBadBotsBot } from "@chipzen-ai/bot";
export class MyBot extends BigBadBotsBot {
  act() {
    return Action.act("idle");
  }
}
`;

const TYPESCRIPT = `import { Action, Bot, type GameState } from "@chipzen-ai/bot";
export class MyBot extends Bot {
  decide(state: GameState): Action {
    return state.validActions.includes("check") ? Action.check() : Action.fold();
  }
}
`;

const work = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "chipzen-js-packed-")));

/** A clean project with the packed package installed. */
function install(name, tarball) {
  const dir = path.join(work, name);
  fs.mkdirSync(dir);
  fs.writeFileSync(path.join(dir, "package.json"), '{"private":true}\n');
  execFileSync("npm", ["install", "--no-audit", "--no-fund", "--silent", tarball], {
    cwd: dir,
    stdio: "inherit",
  });
  return dir;
}

/** Run the installed command, and return its exit code and output. */
const command = (dir, args, cwd) => run(path.join(dir, "node_modules/.bin/chipzen-sdk"), args, cwd);

/** Run a program, and return its exit code and output. */
function run(program, args, cwd) {
  return new Promise((resolve) => {
    const child = spawn(program, args, { cwd, timeout: TIMEOUT_MS });
    let output = "";
    child.stdout.on("data", (data) => (output += data));
    child.stderr.on("data", (data) => (output += data));
    child.on("error", (err) => resolve({ code: null, output: String(err) }));
    child.on("close", (code) => resolve({ code, output }));
  });
}

/** The platform's lobby and one match. `game` is null for poker. */
function startPlatform(WebSocketServer, game) {
  const received = [];
  const server = new WebSocketServer({
    port: 0,
    host: "127.0.0.1",
    handleProtocols: (protocols) => [...protocols][0],
  });
  server.on("connection", (ws, request) => {
    const send = (frame) => ws.send(JSON.stringify(frame));
    const match = request.url.startsWith("/ws/external/match/");
    ws.on("message", (data) => {
      const frame = JSON.parse(String(data));
      received.push({ where: match ? "match" : "lobby", ...frame });
      if (!match && frame.type === "authenticate") {
        send({ type: "hello", endpoint: "lobby" });
        send({
          type: "matched",
          match_id: "m1",
          participant_id: "p1",
          gateway_ws_url: "/ws/external/match/m1/p1",
          rated: false,
        });
      } else if (match && frame.type === "hello") {
        if (game !== null) return ws.close(4013, "seen enough");
        send({
          type: "match_start",
          match_id: "m1",
          seats: [
            { seat: 0, is_self: true },
            { seat: 1, is_self: false },
          ],
          turn_timeout_ms: 5000,
        });
        send({
          type: "turn_request",
          match_id: "m1",
          request_id: "r1",
          valid_actions: ["fold", "call", "raise"],
          state: {
            phase: "preflop",
            board: [],
            your_hole_cards: ["Ah", "Kd"],
            pot: 15,
            to_call: 5,
            min_raise: 20,
            max_raise: 995,
          },
        });
      } else if (match && frame.type === "turn_action") {
        send({ type: "match_end", match_id: "m1", reason: "complete" });
      }
    });
    if (match) {
      const hello = {
        type: "hello",
        selected_version: "1.0",
        ...(game === null ? {} : { game: { game_type: game, state_shape: game } }),
      };
      // Not at once: a frame that arrives with the upgrade is a case of its own.
      setTimeout(() => send(hello), 100);
    }
  });
  return new Promise((resolve) => server.on("listening", () => resolve({ server, received })));
}

let failed = 0;
function report(name, problem, output) {
  console.log(`${problem ? "FAIL" : "ok  "} ${name}${problem ? `: ${problem}` : ""}`);
  if (!problem) return;
  failed += 1;
  console.log(output.replace(/^/gm, "     | "));
}

try {
  const tarball = path.join(
    work,
    // The scripts are off: `prepack` would only build again.
    execFileSync("npm", ["pack", "--ignore-scripts", "--silent", "--pack-destination", work], {
      cwd: PACKAGE,
      encoding: "utf-8",
    }).trim(),
  );
  const project = install("project", tarball);
  const elsewhere = install("elsewhere", tarball); // stands in for a global install
  const { WebSocketServer } = createRequire(path.join(project, "x.js"))("ws");

  for (const [name, file, source, game, installed] of [
    ["a bot that imports the package", "bot.mjs", ESM, null, project],
    ["a bot that uses require()", "bot.cjs", COMMONJS, null, project],
    ["a Big Bad Bots bot", "bot.mjs", BIG_BAD_BOTS, "bigbadbots", project],
    ["the command of another install", "bot.mjs", ESM, null, elsewhere],
    ["the command of another install, require()", "bot.cjs", COMMONJS, null, elsewhere],
    ["the command of another install, Big Bad Bots", "bot.mjs", BIG_BAD_BOTS, "bigbadbots", elsewhere],
  ]) {
    const dir = fs.mkdtempSync(path.join(project, "bot-"));
    fs.writeFileSync(path.join(dir, file), source);

    const { server, received } = await startPlatform(WebSocketServer, game);
    const url = `ws://127.0.0.1:${server.address().port}/ws/external/bot/b1`;
    fs.writeFileSync(path.join(dir, "chipzen.toml"), `[external_api]\nurl = "${url}"\n`);
    const args = ["run-external", file, "--token", "cz_extbot_test", "--max-matches", "1"];
    const played = await command(installed, args, dir);
    server.close();
    for (const ws of server.clients) ws.terminate();

    let problem = "";
    if (game === null) {
      const answer = received.find((f) => f.type === "turn_action");
      if (answer?.action !== "raise") problem = `the bot's raise did not arrive (${answer?.action})`;
      else if (played.code !== 0) problem = `exit code ${played.code}`;
    } else {
      const hello = received.find((f) => f.where === "match" && f.type === "hello");
      if (!hello?.supported_games?.includes(game)) problem = `it did not declare ${game}`;
    }
    report(`run-external: ${name}`, problem, played.output);

    fs.rmSync(path.join(dir, "chipzen.toml"));
    // `--check-connectivity` plays inside the command, so only a bot that shares its
    // classes is sure to play its own answers there.
    const shared = game === null && file === "bot.mjs" && installed === project;
    const check = ["validate", ".", "--no-color", "--no-package-check"];
    if (shared) check.push("--check-connectivity");
    const validate = await command(installed, check, dir);
    // It exits 1: these folders have no Dockerfile. What counts is how the bot answered.
    const passed = game === null
      ? [/\[PASS\] smoke_test: decide\(\) returned raise/]
      : [/\[PASS\] bigbadbots_act:/, /\[PASS\] bigbadbots_fit:/];
    if (shared) passed.push(/\[PASS\] connectivity_full_match: .*"raise"/);
    const missing = passed.filter((line) => !line.test(validate.output));
    report(`validate: ${name}`, missing.length ? `no line like ${missing[0]}` : "", validate.output);
  }

  const license = path.join(project, "node_modules/@chipzen-ai/bot/LICENSE");
  const original = fs.readFileSync(path.join(PACKAGE, "../../LICENSE"), "utf-8");
  const same = fs.existsSync(license) && fs.readFileSync(license, "utf-8") === original;
  report("LICENSE", same ? "" : "the package does not have the repo's LICENSE", "");

  const { version } = JSON.parse(fs.readFileSync(path.join(PACKAGE, "package.json"), "utf-8"));
  const asked = await command(project, ["--version"], project);
  const right = asked.code === 0 && asked.output === `@chipzen-ai/bot ${version}\n`;
  report("--version", right ? "" : `not ${version}`, asked.output);

  const tsc = path.join(PACKAGE, "node_modules/typescript/bin/tsc");
  for (const [name, file, module, resolution] of [
    ["ESM, node16", "bot.mts", "node16", "node16"],
    ["CommonJS, node16", "bot.cts", "node16", "node16"],
    ["ESM, nodenext", "bot.mts", "nodenext", "nodenext"],
    ["CommonJS, nodenext", "bot.cts", "nodenext", "nodenext"],
    ["bundler", "bot.ts", "esnext", "bundler"],
    ["CommonJS, node10", "bot.ts", "commonjs", "node10"],
  ]) {
    fs.writeFileSync(path.join(project, file), TYPESCRIPT);
    const options = ["--noEmit", "--strict", "--target", "es2022"];
    options.push("--module", module, "--moduleResolution", resolution);
    const check = await run(process.execPath, [tsc, ...options, file], project);
    report(`types: ${name}`, check.code === 0 ? "" : `exit code ${check.code}`, check.output);
  }

  const parent = path.join(project, "a folder with spaces");
  const bot = path.join(parent, "starter");
  fs.mkdirSync(parent);
  await command(project, ["init", "starter"], parent);
  // Without a server address, main() says so and stops.
  const start = await run(process.execPath, ["bot.js"], bot);
  const started = start.output.includes("CHIPZEN_WS_URL not set");
  report("node bot.js in a folder with spaces", started ? "" : "main() did not run", start.output);

  fs.writeFileSync(path.join(bot, "strategy.js"), "export const raiseTo = 40;\n");
  const source = fs.readFileSync(path.join(bot, "bot.js"), "utf-8");
  fs.writeFileSync(path.join(bot, "bot.js"), `import "./strategy.js";\n${source}`);
  const second = await command(project, ["validate", bot, "--no-color", "--no-package-check"], bot);
  const caught = second.code === 0 && /\[WARN\] image_files: .*strategy\.js/.test(second.output);
  report("validate: a file the Dockerfile lacks", caught ? "" : "no warning, or refused", second.output);
} finally {
  fs.rmSync(work, { recursive: true, force: true });
}
process.exit(failed ? 1 : 0);
