/**
 * `chipzen-sdk validate`, the `image_data` check: is each data file that the
 * bot reads copied into the image?
 *
 * On the builder's computer every file sits next to `bot.js`. The image holds
 * only what the Dockerfile's last stage puts there, and a missing file makes
 * `decide()` crash after the upload. Each file the bot reads while the checks
 * run is looked up in the Dockerfile, which is read as text.
 *
 * Same check as `check_image_data` in the Python SDK's `chipzen/image_contents.py`.
 */

import fs from "node:fs";
import { syncBuiltinESMExports } from "node:module";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { copyOperands, dockerfileInstructions } from "./bigbadbots_dockerfile.js";
import type { ValidationResult } from "./validate.js";

export interface Stage {
  base: string;
  name: string;
  steps: { keyword: string; args: string }[];
}

export function stagesOf(dockerfile: string): Stage[] {
  const stages: Stage[] = [];
  for (const { keyword, args } of dockerfileInstructions(dockerfile)) {
    if (keyword === "FROM") {
      const words = args.split(/\s+/).filter((word) => !word.startsWith("--"));
      const name = words[1]?.toLowerCase() === "as" ? (words[2] ?? "") : "";
      stages.push({ base: (words[0] ?? "").toLowerCase(), name: name.toLowerCase(), steps: [] });
    } else {
      stages.at(-1)?.steps.push({ keyword, args });
    }
  }
  return stages;
}

/** The last stage, and the earlier stages it is built FROM. */
export function finalChain(stages: Stage[]): Stage[] {
  const chain = [stages.at(-1)!];
  for (let i = stages.length - 2; i >= 0; i--) {
    if (stages[i]!.name && stages[i]!.name === chain.at(-1)!.base) chain.push(stages[i]!);
  }
  return chain;
}

/** One part of a path (`*.json`) as a regular expression source. */
function globSource(pattern: string): string {
  const wild: Record<string, string> = { "**/": "(?:.*/)?", "**": ".*", "*": "[^/]*", "?": "[^/]" };
  const tokens = pattern.match(/\*\*\/|\*\*|\*|\?|\[[^\]]+\]|\[|[^*?[]+/g) ?? [];
  const source = (t: string): string =>
    wild[t] ?? (/^\[.+\]$/.test(t) ? t : t.replace(/[.+^${}()|[\]\\]/g, "\\$&"));
  return tokens.map(source).join("");
}

/** Whether `text` matches. `[z-a]` is not a pattern: Docker stops on it. */
export function matches(text: string, pattern: string, tail = ""): boolean {
  try {
    return new RegExp(`^${globSource(pattern)}${tail}$`).test(text);
  } catch {
    return false;
  }
}

/**
 * What a COPY source (a file, a folder or a pattern) leaves of `rel`: its path in
 * the folder that is copied, "" for the file itself, null if it is not taken in.
 */
export function restOfPath(source: string, rel: string): string | null {
  const clean = path.posix.normalize(source.replace(/^\/+/, "") || ".").replace(/\/$/, "");
  if (clean === ".") return rel;
  const patterns = clean.split("/");
  const parts = rel.split("/");
  if (patterns.length > parts.length || !patterns.every((p, i) => matches(parts[i]!, p))) return null;
  return parts.slice(patterns.length).join("/");
}

/** Whether the stage copies `rel` from the bot folder. */
function copies(stage: Stage, rel: string): boolean {
  return stage.steps.some(({ keyword, args }) => {
    if (keyword === "RUN") return /--mount=\S*type=bind/.test(args);
    if (keyword !== "COPY" && keyword !== "ADD") return false;
    const { flags, operands } = copyOperands(args);
    if (flags.some((flag) => flag.startsWith("--from"))) return false;
    // A build argument gets the benefit of the doubt.
    return operands.slice(0, -1).some((s) => s.includes("$") || restOfPath(s, rel) !== null);
  });
}

/** The ignore list Docker uses: `Dockerfile.dockerignore`, if there is one, replaces the other. */
export function ignoreList(dir: string): string {
  const own = path.join(dir, "Dockerfile.dockerignore");
  return readIfThere(fs.existsSync(own) ? own : path.join(dir, ".dockerignore"));
}

/** What the image takes from other stages with `COPY --from`. */
function takenFromBuilders(chain: Stage[]): string[] {
  return chain.flatMap(({ steps }) =>
    steps.flatMap(({ keyword, args }) => {
      const { flags, operands } = copyOperands(args);
      const from = keyword === "COPY" && flags.some((flag) => flag.startsWith("--from"));
      return from ? operands.slice(0, -1) : [];
    }),
  );
}

export function isIgnored(dockerignore: string, rel: string): boolean {
  let ignored = false;
  for (const raw of dockerignore.split(/\r?\n/)) {
    const line = raw.trim();
    if (!line || line.startsWith("#")) continue;
    const pattern = line.replace(/^!/, "").trim().replace(/^\.?\//, "").replace(/\/$/, "");
    if (pattern && matches(rel, pattern, "(?:/.*)?")) ignored = !line.startsWith("!");
  }
  return ignored;
}

/** Why `rel` will not be in the image, or null if it will be. */
function missingFromImage(stages: Stage[], dockerignore: string, rel: string): string | null {
  if (isIgnored(dockerignore, rel)) return "the .dockerignore leaves it out";
  const chain = finalChain(stages);
  if (chain.some((stage) => copies(stage, rel))) return null;
  const taken = takenFromBuilders(chain);
  const name = path.posix.basename(rel);
  let reason = "the Dockerfile does not copy it";
  for (const stage of stages) {
    if (chain.includes(stage) || !copies(stage, rel)) continue;
    // A whole folder of the build stage, or the file itself, is copied on.
    const goesOn = taken.some((source) => {
      const last = path.posix.basename(source);
      return source.includes("$") || matches(name, last);
    });
    // `bun build --compile bot.js ranges.json` puts the file inside the program.
    const compiledIn = stage.steps.some(
      ({ keyword, args }) =>
        keyword === "RUN" && args.split(/&&|;/).some((c) => /\bbuild\b/.test(c) && c.includes(name)),
    );
    if (goesOn || compiledIn) return null;
    reason = "the Dockerfile copies it into a build stage, not into the last one";
  }
  return reason;
}

/** Files that belong on the builder's computer, or that the build itself reads. */
const NOT_DATA = /^(?:Dockerfile|\.dockerignore|chipzen\.toml|\.env(?:\..*)?|package\.json)$|\.(?:[cm]?js|node)$/;

export function readIfThere(file: string): string {
  try {
    return fs.readFileSync(file, "utf-8");
  } catch {
    return "";
  }
}

/**
 * The `image_data` results for the files in `opened`. Only problems are
 * reported: a bot that reads nothing gets no line.
 */
export function checkImageData(dir: string, opened: Iterable<string>): ValidationResult[] {
  const stages = stagesOf(readIfThere(path.join(dir, "Dockerfile")));
  if (stages.length === 0) return [];
  const dockerignore = ignoreList(dir);
  const root = fs.realpathSync(dir);
  const files = new Set<string>();
  for (const name of opened) {
    let real: string;
    try {
      real = fs.realpathSync(name);
      if (!fs.statSync(real).isFile()) continue;
    } catch {
      continue; // it is not on this computer either; decide() was told so
    }
    const rel = path.relative(root, real).split(path.sep).join("/");
    const outside = rel.startsWith("../") || path.isAbsolute(rel);
    if (outside || rel.split("/").includes("node_modules")) continue;
    if (!NOT_DATA.test(path.posix.basename(rel))) files.add(rel);
  }
  const results: ValidationResult[] = [];
  for (const rel of [...files].sort()) {
    const reason = missingFromImage(stages, dockerignore, rel);
    if (reason === null) continue;
    results.push({
      severity: "fail",
      name: "image_data",
      message:
        `The bot reads ${rel}, but it will not be in the image: ${reason}. The read would fail ` +
        `with ENOENT. Add a line to the Dockerfile's last stage: COPY ${rel} /bot/${rel}, and ` +
        `read it as "/bot/${rel}" or, from the bot's folder, "${rel}": in the compiled program ` +
        "import.meta.url does not point to that folder.",
    });
  }
  return results;
}

type AnyFunction = (...args: unknown[]) => unknown;

/** Whether an `fs` call's flags only read. */
function onlyReads(flags: unknown): boolean {
  if (flags === undefined || flags === null) return true;
  if (typeof flags === "string") return !/[wax+]/.test(flags);
  return typeof flags === "number" && (flags & (fs.constants.O_WRONLY | fs.constants.O_RDWR)) === 0;
}

/**
 * Run `work` and collect the path of every file opened for reading meanwhile.
 *
 * Node has no hook for this, so the functions of `node:fs` that open a file are
 * wrapped, and put back at the end. `syncBuiltinESMExports` makes a bot's
 * `import { readFileSync } from "node:fs"` see the wrapped ones too.
 */
export async function recordOpenedFiles<T>(
  work: () => Promise<T>,
): Promise<{ result: T; opened: Set<string> }> {
  const opened = new Set<string>();
  const undo: (() => void)[] = [];
  const watch = (owner: object, name: string, flagsOf: (args: unknown[]) => unknown): void => {
    const holder = owner as Record<string, AnyFunction>;
    const original = holder[name]!;
    const wrapped = function (this: unknown, ...args: unknown[]): unknown {
      const [file] = args;
      // Node's own module loader uses these too; what it reads, the build bundles.
      // And in Node 22 `readFileSync` calls `openSync`: the first call counts.
      const caller = new Error().stack?.split("\n")[2] ?? "";
      if (!/node:internal\/modules|\(node:fs:/.test(caller) && onlyReads(flagsOf(args))) {
        if (typeof file === "string") opened.add(path.resolve(file));
        else if (Buffer.isBuffer(file)) opened.add(path.resolve(file.toString()));
        else if (file instanceof URL && file.protocol === "file:") opened.add(fileURLToPath(file));
      }
      return original.apply(this, args);
    };
    holder[name] = Object.assign(wrapped, original);
    undo.push(() => {
      holder[name] = original;
    });
  };
  const inOptions = (args: unknown[]): unknown => (args[1] as { flag?: unknown } | null)?.flag;
  const inStream = (args: unknown[]): unknown => (args[1] as { flags?: unknown } | null)?.flags;
  const second = (args: unknown[]): unknown =>
    typeof args[1] === "function" ? undefined : args[1];
  for (const name of ["readFileSync", "readFile"]) watch(fs, name, inOptions);
  for (const name of ["openSync", "open"]) watch(fs, name, second);
  watch(fs, "createReadStream", inStream);
  watch(fs.promises, "readFile", inOptions);
  watch(fs.promises, "open", second);
  syncBuiltinESMExports();
  try {
    return { result: await work(), opened };
  } finally {
    for (const restore of undo) restore();
    syncBuiltinESMExports();
  }
}
