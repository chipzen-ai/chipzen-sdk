/**
 * `chipzen-sdk validate <path>` — pre-upload conformance checks.
 *
 * Mirrors the Python validator's check shape and severity model so a
 * `(severity, name, message)` tuple from either language renders the
 * same way in client tooling.
 */

import { execSync } from "node:child_process";
import { promises as fs } from "node:fs";
import path from "node:path";
import { pathToFileURL } from "node:url";

import { checkBigBadBotsDockerfile } from "./bigbadbots_dockerfile.js";
import { checkImageStart } from "./image_checks.js";
import { checkImageData, recordOpenedFiles } from "./image_data.js";
import { checkImageFiles } from "./image_files.js";
import { runBigBadBotsChecks, type BigBadBotsCheckable } from "./bigbadbots_validate.js";
import { parseGameState, type GameState, type RawTurnRequest } from "./models.js";
import { runConformanceChecks, STREETS, streetTurnRequest, type Street } from "./conformance.js";
import type { Bot } from "./bot.js";

const VALID_ACTION_KINDS = new Set(["fold", "check", "call", "raise", "all_in"]);

/**
 * Duck-type check for an `Action`. We can't use `instanceof Action`
 * because the bot under test imports `Action` from a separate module
 * graph (the published dist or a file:// URL) — those classes are
 * structurally identical to ours but reference-distinct, so
 * `instanceof` would always be false.
 */
function isAction(v: unknown): boolean {
  if (!v || typeof v !== "object") return false;
  const a = v as { action?: unknown; amount?: unknown };
  if (typeof a.action !== "string" || !VALID_ACTION_KINDS.has(a.action)) return false;
  if (a.action === "raise") {
    return typeof a.amount === "number" && Number.isFinite(a.amount) && a.amount >= 0;
  }
  return a.amount === undefined;
}

export type Severity = "pass" | "warn" | "fail";

export interface ValidationResult {
  severity: Severity;
  name: string;
  message: string;
}

export interface ValidateOptions {
  /** Override entry point filename (default: auto-detect bot.js / bot.mjs / bot.cjs). */
  entryPoint?: string;
  /** Hard-fail compressed-archive size threshold, in bytes. Defaults to 250 MB (platform cap). */
  maxUploadBytes?: number;
  /** Warn if `decide()` takes longer than this (ms). */
  timeoutWarnMs?: number;
  /**
   * If true, run the protocol-conformance harness after the smoke test
   * passes — drives the bot through one full canned match (handshake +
   * 1 hand + match_end) against an in-process mock WebSocket.
   */
  checkConnectivity?: boolean;
  /** Per-conformance-scenario timeout (ms). Default 10s. */
  conformanceTimeoutMs?: number;
  /**
   * Which game's checks to run: `"nlhe"` (poker) or `"bigbadbots"`. The
   * default picks `bigbadbots` for a `BigBadBotsBot` subclass and `nlhe`
   * otherwise. The Big Bad Bots checks hand the bot every request in the
   * bundled conformance fixtures and judge each answer the way the server
   * does (see `bigbadbots_validate.ts`).
   */
  game?: ValidateGame;
}

/** The games `validate` has checks for. */
export const VALIDATE_GAMES = ["nlhe", "bigbadbots"] as const;
export type ValidateGame = (typeof VALIDATE_GAMES)[number];

/** Base classes a bot class can extend, and the game each one implies (null: it does not say). */
const BOT_BASES: Record<string, ValidateGame | null> = {
  Bot: null,
  ChipzenBot: null,
  BigBadBotsBot: "bigbadbots",
};
const BOT_BASE_PATTERN = Object.keys(BOT_BASES).join("|");

// Compressed-archive hard cap enforced by the platform
// (bot_archive_max_compressed_mb = 250). Single, non-tiered cap; the
// upload endpoint rejects anything larger. The unpacked image is separately
// capped at 1500 MB.
export const DEFAULT_MAX_UPLOAD_BYTES = 250 * 1024 * 1024;
export const DEFAULT_TIMEOUT_WARN_MS = 100;
/** The platform's decision timeout at a poker table (`match_start.turn_timeout_ms`). */
export const PLATFORM_TIMEOUT_MS = 5000;

const ALLOWED_ENTRY_POINTS = ["bot.js", "bot.mjs", "bot.cjs", "main.js", "main.mjs"];

/**
 * Modules whose import would either fail in the platform sandbox or
 * indicate a class of bot we don't allow. Mirrors the Python
 * BLOCKED_MODULES set; not exhaustive — caught here as a fast pre-flight.
 */
const BLOCKED_MODULES = new Set([
  "node:child_process",
  "child_process",
  "node:cluster",
  "cluster",
  "node:dgram",
  "dgram",
  "node:dns",
  "dns",
  "node:net",
  "net",
  "node:tls",
  "tls",
  "node:repl",
  "repl",
  "node:vm",
  "vm",
  "node:worker_threads",
  "worker_threads",
]);

/**
 * Modules that might be fine but warrant a warning so the bot author
 * knows they're at the edge of what the sandbox tolerates.
 */
const WARN_MODULES = new Set(["node:fs", "fs", "node:fs/promises"]);

// ---------------------------------------------------------------------------
// Public entry
// ---------------------------------------------------------------------------

export async function validateBot(
  botPath: string,
  options: ValidateOptions = {},
): Promise<ValidationResult[]> {
  const results: ValidationResult[] = [];
  const maxBytes = options.maxUploadBytes ?? DEFAULT_MAX_UPLOAD_BYTES;
  const timeoutWarn = options.timeoutWarnMs ?? DEFAULT_TIMEOUT_WARN_MS;
  if (options.game !== undefined && !(VALIDATE_GAMES as readonly string[]).includes(options.game)) {
    return [
      {
        severity: "fail",
        name: "game",
        message: `Unknown game ${JSON.stringify(options.game)}; expected one of: ${VALIDATE_GAMES.join(", ")}`,
      },
    ];
  }

  let stat;
  try {
    stat = await fs.stat(botPath);
  } catch {
    results.push({
      severity: "fail",
      name: "file_structure",
      message: `Path not found: ${botPath}`,
    });
    return results;
  }
  if (!stat.isDirectory()) {
    results.push({
      severity: "fail",
      name: "file_structure",
      message: `Path is not a directory: ${botPath}`,
    });
    return results;
  }

  results.push(...(await checkDirectorySize(botPath, maxBytes)));
  results.push(
    ...(await checkDirectory(
      botPath,
      options.entryPoint,
      timeoutWarn,
      options.checkConnectivity ?? false,
      options.conformanceTimeoutMs ?? 10_000,
      options.game ?? null,
    )),
  );
  return results;
}

/** The game of a bot folder that passed the checks. */
export async function botGame(dir: string, entryPoint?: string): Promise<ValidateGame> {
  const entry = await findEntryPoint(dir, entryPoint);
  if (!entry) return "nlhe";
  const source = await fs.readFile(entry, "utf-8");
  const className = checkBotClass(source).message.replace("Found bot class: ", "");
  return botBaseGame(source, className) ?? "nlhe";
}

// ---------------------------------------------------------------------------
// Per-check implementations
// ---------------------------------------------------------------------------

async function checkDirectorySize(
  dir: string,
  maxBytes: number,
): Promise<ValidationResult[]> {
  const total = await dirTotalBytes(dir);
  const mb = total / (1024 * 1024);
  const limitMb = maxBytes / (1024 * 1024);
  if (total > maxBytes) {
    return [
      {
        severity: "fail",
        name: "size",
        message: `Directory is ${mb.toFixed(1)} MB, exceeds ${limitMb.toFixed(0)} MB upload limit`,
      },
    ];
  }
  return [
    {
      severity: "pass",
      name: "size",
      message: `Size OK (${mb.toFixed(1)} MB uncompressed / ${limitMb.toFixed(0)} MB limit)`,
    },
  ];
}

/** Run every check on a folder, and look up the files the bot read meanwhile. */
async function checkDirectory(
  ...args: Parameters<typeof runDirectoryChecks>
): Promise<ValidationResult[]> {
  const { result, opened } = await recordOpenedFiles(() => runDirectoryChecks(...args));
  return [...result, ...checkImageData(args[0], opened)];
}

async function runDirectoryChecks(
  dir: string,
  entryPointOverride: string | undefined,
  timeoutWarnMs: number,
  checkConnectivity: boolean,
  conformanceTimeoutMs: number,
  gameOverride: ValidateGame | null,
): Promise<ValidationResult[]> {
  const results: ValidationResult[] = [];

  const entry = await findEntryPoint(dir, entryPointOverride);
  if (!entry) {
    results.push({
      severity: "fail",
      name: "file_structure",
      message: `No entry point found. Expected one of: ${ALLOWED_ENTRY_POINTS.join(", ")}`,
    });
    return results;
  }
  results.push({
    severity: "pass",
    name: "file_structure",
    message: `Entry point found: ${path.basename(entry)}`,
  });

  // syntax — defer to `node --check` so we get Node's actual parser.
  const syntaxResult = await checkSyntax(entry);
  results.push(syntaxResult);
  if (syntaxResult.severity === "fail") return results;

  // imports — regex scan for blocked / warned modules.
  const source = await fs.readFile(entry, "utf-8");
  results.push(...checkImports(source, path.basename(entry)));

  // bot_class — regex scan for `class X extends Bot` (or BigBadBotsBot).
  const botClassResult = checkBotClass(source);
  results.push(botClassResult);
  if (botClassResult.severity === "fail") return results;
  const botClassName = botClassResult.message.replace("Found bot class: ", "");

  const baseGame = botBaseGame(source, botClassName);
  const game = gameOverride ?? baseGame ?? "nlhe";
  if (game === "bigbadbots") {
    results.push(
      ...(await checkBigBadBots(
        dir,
        entry,
        source,
        botClassName,
        baseGame === "bigbadbots",
        checkConnectivity,
      )),
    );
    return results;
  }

  // decide_method — regex scan for `decide(` inside the class body.
  const decideResult = checkDecideMethod(source, botClassName);
  results.push(decideResult);
  if (decideResult.severity === "fail") return results;

  // dockerfile + entry_main: can the uploaded image start the bot (#260, #239)?
  // image_files: does it have every file the bot imports?
  results.push(...(await checkImageStart(dir, entry, source)));
  results.push(...checkImageFiles(dir, entry));

  // smoke_test + timeout — dynamic import + invoke decide() on every street
  // and with three players.
  results.push(
    ...(await smokeTest(entry, botClassName, timeoutWarnMs, checkConnectivity, conformanceTimeoutMs)),
  );

  return results;
}

async function findEntryPoint(
  dir: string,
  override: string | undefined,
): Promise<string | null> {
  const candidates = override ? [override] : ALLOWED_ENTRY_POINTS;
  for (const name of candidates) {
    const candidate = path.join(dir, name);
    try {
      const s = await fs.stat(candidate);
      if (s.isFile()) return candidate;
    } catch {
      // try next
    }
  }
  return null;
}

async function checkSyntax(filePath: string): Promise<ValidationResult> {
  try {
    execSync(`node --check ${JSON.stringify(filePath)}`, {
      stdio: ["ignore", "pipe", "pipe"],
      timeout: 5000,
    });
    return { severity: "pass", name: "syntax", message: "Valid JavaScript syntax" };
  } catch (err) {
    const stderr = (err as { stderr?: Buffer }).stderr?.toString() ?? String(err);
    const firstLine = stderr.split("\n").find((l) => l.includes("SyntaxError")) ?? stderr.split("\n")[0] ?? stderr;
    return {
      severity: "fail",
      name: "syntax",
      message: `Syntax error: ${firstLine.trim()}`,
    };
  }
}

function checkImports(source: string, filename: string): ValidationResult[] {
  const results: ValidationResult[] = [];
  // Match `import ... from "X"` and `import("X")` and `require("X")`
  const importRe = /(?:from|import|require)\s*\(?\s*["']([^"']+)["']/g;
  const found = new Set<string>();
  let m;
  while ((m = importRe.exec(source)) !== null) {
    if (m[1]) found.add(m[1]);
  }

  const blocked: string[] = [];
  const warned: string[] = [];
  for (const mod of found) {
    if (BLOCKED_MODULES.has(mod)) blocked.push(mod);
    else if (WARN_MODULES.has(mod)) warned.push(mod);
  }

  if (blocked.length) {
    results.push({
      severity: "fail",
      name: "imports",
      message: `Blocked imports detected in ${filename}: ${blocked.join(", ")}`,
    });
  } else {
    results.push({
      severity: "pass",
      name: "imports",
      message: "No blocked imports detected",
    });
  }
  for (const w of warned) {
    results.push({
      severity: "warn",
      name: "imports",
      message: `Imports ${JSON.stringify(w)} — usable but the platform sandbox restricts what it can do`,
    });
  }
  return results;
}

function checkBotClass(source: string): ValidationResult {
  // Look for `class XYZ extends Bot` / `ChipzenBot` / `BigBadBotsBot`.
  const m = new RegExp(
    `class\\s+([A-Za-z_$][A-Za-z0-9_$]*)\\s+extends\\s+(?:${BOT_BASE_PATTERN})\\b`,
  ).exec(source);
  if (!m || !m[1]) {
    return {
      severity: "fail",
      name: "bot_class",
      message: "No class extending Bot, ChipzenBot or BigBadBotsBot found in entry point",
    };
  }
  return {
    severity: "pass",
    name: "bot_class",
    message: `Found bot class: ${m[1]}`,
  };
}

function checkDecideMethod(source: string, className: string): ValidationResult {
  return checkMethod(source, className, "decide");
}

function checkMethod(source: string, className: string, method: string): ValidationResult {
  // Find the class block, then look for `<method>(` inside it.
  // Imperfect (regex-based; nested classes / minified code can fool it),
  // but matches the Python validator's level of scrutiny for an alpha-tier
  // pre-flight check. The smoke_test below catches the actual runtime case.
  const name = `${method}_method`;
  const classBlock = extractClassBlock(source, className);
  if (!classBlock) {
    return {
      severity: "fail",
      name,
      message: `Could not isolate ${className}'s class body for ${method}() check`,
    };
  }
  if (!new RegExp(`\\b${method}\\s*\\(`).test(stripComments(classBlock))) {
    return {
      severity: "fail",
      name,
      message: `${className} does not implement ${method}()`,
    };
  }
  return {
    severity: "pass",
    name,
    message: `${className}.${method}() implemented`,
  };
}

/** The game the named class's base implies, or null when the base does not say. */
function botBaseGame(source: string, className: string): ValidateGame | null {
  const m = new RegExp(
    `class\\s+${className}\\s+extends\\s+(${BOT_BASE_PATTERN})\\b`,
  ).exec(source);
  return m && m[1] ? (BOT_BASES[m[1]] ?? null) : null;
}

/** The Big Bad Bots half of `checkDirectory`, after the bot class is found. */
async function checkBigBadBots(
  dir: string,
  entry: string,
  source: string,
  className: string,
  isBigBadBotsBot: boolean,
  checkConnectivity: boolean,
): Promise<ValidationResult[]> {
  const results: ValidationResult[] = [];

  // A BigBadBotsBot needs act() (its one method with no default); any other
  // bot playing Big Bad Bots answers through decide().
  const methodResult = checkMethod(source, className, isBigBadBotsBot ? "act" : "decide");
  results.push(methodResult);
  if (methodResult.severity === "fail") return results;

  results.push(...(await checkImageStart(dir, entry, source, "bigbadbots")));
  results.push(...checkImageFiles(dir, entry));
  results.push(...(await checkBigBadBotsDockerfile(dir)));

  const loaded = await loadBot(entry, className);
  if ("failure" in loaded) {
    results.push(loaded.failure);
    return results;
  }
  results.push({ severity: "pass", name: "smoke_test", message: `${className} instantiated` });
  results.push(...(await runBigBadBotsChecks(loaded.bot as unknown as BigBadBotsCheckable)));

  if (checkConnectivity) {
    results.push({
      severity: "warn",
      name: "connectivity",
      message:
        "skipped: the --check-connectivity scenarios are poker sessions; the " +
        "bigbadbots_* checks above already drive all four Big Bad Bots calls",
    });
  }
  return results;
}

type LoadedBot = { bot: { decide: (state: GameState) => unknown } } | { failure: ValidationResult };

/** Import the entry point and instantiate `className`, or say why that failed. */
async function loadBot(entry: string, className: string): Promise<LoadedBot> {
  let mod: Record<string, unknown>;
  try {
    // A file:// URL is required for an ESM dynamic import of an absolute path.
    mod = (await import(pathToFileURL(path.resolve(entry)).href)) as Record<string, unknown>;
  } catch (err) {
    return {
      failure: {
        severity: "fail",
        name: "smoke_test",
        message: `Failed to import bot: ${(err as Error).message}`,
      },
    };
  }

  const Cls = mod[className];
  if (typeof Cls !== "function") {
    return {
      failure: {
        severity: "fail",
        name: "smoke_test",
        message: `Bot class ${className} not exported from entry point — add \`export { ${className} }\``,
      },
    };
  }

  try {
    return { bot: new (Cls as { new (): { decide: (state: GameState) => unknown } })() };
  } catch (err) {
    return {
      failure: {
        severity: "fail",
        name: "smoke_test",
        message: `${className}() constructor threw: ${(err as Error).message}`,
      },
    };
  }
}

function extractClassBlock(source: string, className: string): string | null {
  const start = source.search(
    new RegExp(`class\\s+${className}\\s+extends\\s+(?:${BOT_BASE_PATTERN})\\b`),
  );
  if (start < 0) return null;
  // Find the opening brace, then scan forward counting braces.
  const braceIdx = source.indexOf("{", start);
  if (braceIdx < 0) return null;
  let depth = 1;
  for (let i = braceIdx + 1; i < source.length; i++) {
    if (source[i] === "{") depth++;
    else if (source[i] === "}") {
      depth--;
      if (depth === 0) return source.slice(braceIdx + 1, i);
    }
  }
  return null;
}

async function smokeTest(
  entry: string,
  className: string,
  timeoutWarnMs: number,
  checkConnectivity: boolean,
  conformanceTimeoutMs: number,
): Promise<ValidationResult[]> {
  const results: ValidationResult[] = [];

  const loaded = await loadBot(entry, className);
  if ("failure" in loaded) {
    results.push(loaded.failure);
    return results;
  }
  const bot = loaded.bot;

  // One decision per street and one with three players, each on its own state, each one timed.
  const streets = Object.keys(STREETS) as Street[];
  const problems = new Map<string, Street[]>(); // what went wrong -> the streets
  const answers: string[] = [];
  let slowest = { ms: 0, street: streets[0]! };
  for (const street of streets) {
    let problem: string | null = null;
    const state = parseGameState(streetTurnRequest(street) as unknown as RawTurnRequest);
    const start = performance.now();
    try {
      const action: unknown = bot.decide(state);
      if (isAction(action)) {
        answers.push(`${(action as { action: string }).action} (${street})`);
      } else {
        problem = `${className}.decide() returned ${describe(action)} — expected an Action`;
      }
    } catch (err) {
      problem = `${className}.decide() threw: ${(err as Error).message}`;
    }
    const ms = performance.now() - start;
    if (problem !== null) problems.set(problem, [...(problems.get(problem) ?? []), street]);
    if (ms > slowest.ms) slowest = { ms, street };
    // One late answer is enough; do not wait for the other streets.
    if (ms > PLATFORM_TIMEOUT_MS) break;
  }

  for (const [problem, where] of problems) {
    results.push({
      severity: "fail",
      name: "smoke_test",
      message: `${problem} (${where.join(", ")})`,
    });
  }
  if (problems.size === 0) {
    results.push({
      severity: "pass",
      name: "smoke_test",
      message: `decide() returned ${answers.join(", ")}`,
    });
  }

  const took = `decide() took ${slowest.ms.toFixed(1)} ms (${slowest.street})`;
  if (slowest.ms > PLATFORM_TIMEOUT_MS) {
    results.push({
      severity: "fail",
      name: "timeout",
      message: `${took}, exceeds the platform limit of ${PLATFORM_TIMEOUT_MS} ms`,
    });
  } else if (slowest.ms > timeoutWarnMs) {
    results.push({
      severity: "warn",
      name: "timeout",
      message:
        `${took}; the platform limit is ${PLATFORM_TIMEOUT_MS} ms. ` +
        "The platform's processor is likely slower than yours.",
    });
  } else {
    results.push({
      severity: "pass",
      name: "timeout",
      message: `Every decide() call completed in ${slowest.ms.toFixed(1)} ms or less`,
    });
  }
  if (problems.size > 0) return results;

  if (checkConnectivity) {
    // Reuse the bot instance — same shape the user's production code does.
    const conformance = await runConformanceChecks(bot as unknown as Bot, {
      timeoutMs: conformanceTimeoutMs,
    });
    results.push(...conformance);
  }

  return results;
}

function stripComments(source: string): string {
  // Strip /* ... */ block comments and // ... line comments. Doesn't try
  // to be string-literal-aware — false positives there are harmless for
  // the regex check that comes after.
  return source.replace(/\/\*[\s\S]*?\*\//g, "").replace(/\/\/[^\n]*/g, "");
}

function describe(v: unknown): string {
  if (v === null) return "null";
  if (v === undefined) return "undefined";
  return `${typeof v} ${JSON.stringify(v)}`;
}

async function dirTotalBytes(dir: string): Promise<number> {
  let total = 0;
  const entries = await fs.readdir(dir, { withFileTypes: true });
  for (const entry of entries) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      // Skip node_modules — it's not part of the upload context.
      if (entry.name === "node_modules" || entry.name === ".git") continue;
      total += await dirTotalBytes(full);
    } else if (entry.isFile()) {
      const s = await fs.stat(full);
      total += s.size;
    }
  }
  return total;
}
