/**
 * `chipzen-sdk validate`, the `image_files` check: is each local file the bot
 * imports copied into the image?
 *
 * On the builder's computer `./strategy.js` sits next to `bot.js`. The image
 * build has only what the Dockerfile copies. The relative imports are followed
 * from the entry point, and each file must land at the same place relative to the
 * entry point, in the last stage or in the build stage that has the entry point.
 * Both files are read as text: where that does not settle it, nothing fails.
 *
 * The Python SDK's `chipzen/image_contents.py` has the same check.
 */

import fs from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

import { copyOperands } from "./bigbadbots_dockerfile.js";
import { stripComments } from "./image_checks.js";
import {
  finalChain,
  isIgnored,
  matches,
  readIfThere,
  restOfPath,
  type Stage,
  stagesOf,
} from "./image_data.js";
import type { ValidationResult } from "./validate.js";

// Both run on code whose strings are replaced by their number: `import "0"`.
/** `import "./x.js"`, `import ... from "./x.js"` and `export ... from "./x.js"`. */
const STATIC_IMPORT = /(?:^|[;}])\s*(?:import\s*|(?:import|export)\b[^;"`=(]*?\bfrom\s*)"(\d+)"/gm;
/** `import("./x.js")`, with a plain string. */
const DYNAMIC_IMPORT = /(?<![\w$.])import\s*\(\s*"(\d+)"\s*[,)]/g;

/** A command that can make or move files without naming them. */
const MAKES_FILES = new RegExp(
  "--mount=\\S*type=bind|^[\\s(]*(?:--\\S+\\s+)*(?:" +
    "(?:node|bun|sh|bash|python3?)\\s+(?:run\\s+)?\\S+\\.\\w+|" +
    "\\./\\S|git\\s+clone\\b|(?:cp|mv|ln|tar|unzip)\\s)",
);

interface Imported {
  importer: string;
  /** Loaded with `import()` in a file that catches errors: the bot may run without it. */
  optional: boolean;
}

/** The file `specifier` names, or null if it is not one in the bot folder. */
function localFile(root: string, importer: string, specifier: string): string | null {
  if (!/^\.\.?\//.test(specifier)) return null; // a package
  try {
    const file = fileURLToPath(new URL(specifier, pathToFileURL(path.join(root, importer))));
    const rel = path.relative(root, file).split(path.sep).join("/");
    // `npm install` puts node_modules in the image, not a COPY.
    const outside = /^\.\.\/|(?:^|\/)node_modules\//.test(rel) || path.isAbsolute(rel);
    return !outside && fs.statSync(file).isFile() ? rel : null;
  } catch {
    return null; // importing it reports the error
  }
}

/** Every local file the bot loads, by its path in the bot folder. */
function importedFiles(root: string, entry: string): Map<string, Imported> {
  const found = new Map<string, Imported>();
  const queue = [{ name: entry, optional: false }];
  for (const { name, optional } of queue) {
    if (!/\.[cm]?js$/.test(name)) continue;
    const strings: string[] = [];
    const code = stripComments(readIfThere(path.join(root, name)), (literal) =>
      literal.startsWith("`") ? "``" : `"${strings.push(literal.slice(1, -1)) - 1}"`,
    );
    const catches = /\bcatch\b/.test(code);
    for (const [pattern, mayFail] of [
      [STATIC_IMPORT, optional],
      [DYNAMIC_IMPORT, optional || catches],
    ] as const) {
      for (const match of code.matchAll(pattern)) {
        const rel = localFile(root, name, strings[Number(match[1])]!);
        const known = rel === null ? undefined : found.get(rel);
        if (rel === null || rel === entry || (known && (!known.optional || mayFail))) continue;
        found.set(rel, { importer: name, optional: mayFail });
        queue.push({ name: rel, optional: mayFail });
      }
    }
  }
  return found;
}

/** A step of the Dockerfile. `to`: where a COPY puts things, by its full path. */
interface Step {
  keyword: string;
  args: string;
  fromStage: boolean;
  parents: boolean;
  sources: string[];
  to: string;
}

/**
 * The steps of a stage and of the stages it is built FROM. A path that starts with
 * "?" is in the base image's own folder: the Dockerfile sets no WORKDIR before it.
 */
function stepsOf(stages: Stage[]): Step[] {
  let workdir = "?";
  const full = (to: string): string => (to.startsWith("/") ? to : `${workdir}/${to}`);
  const all = finalChain(stages).reverse().flatMap((stage) => stage.steps);
  return all.map(({ keyword, args }) => {
    if (keyword === "WORKDIR") workdir = full(args.replace(/["']/g, ""));
    const copy = keyword === "COPY" || keyword === "ADD";
    const { flags, operands } = copy ? copyOperands(args) : { flags: [], operands: [] };
    return {
      keyword,
      args,
      fromStage: flags.some((flag) => flag.startsWith("--from")),
      parents: flags.some((flag) => flag.startsWith("--parents")),
      sources: operands.slice(0, -1),
      to: full(operands.at(-1) ?? ""),
    };
  });
}

/** Where the steps put `rel` from the bot folder. null: a place that cannot be told. */
function placesOf(steps: Step[], rel: string): (string | null)[] {
  const places: (string | null)[] = [];
  for (const { fromStage, parents, sources, to } of steps) {
    if (fromStage) continue;
    for (const source of sources) {
      const rest = source.includes("$") ? "" : restOfPath(source, rel);
      if (rest === null) continue;
      if (parents || (source + to).includes("$")) {
        places.push(null);
        continue;
      }
      places.push(path.posix.join(to, rest || path.posix.basename(rel)));
      // `COPY bot.js /app` makes the file /app, unless that is a folder by then.
      if (rest === "" && sources.length === 1 && !/[/.]$/.test(to)) {
        places.push(path.posix.normalize(to));
      }
    }
  }
  return places;
}

/** Whether a shell command may write the file `name`. */
function mayWrite(command: string, name: string): boolean {
  if (MAKES_FILES.test(command)) return true;
  if (!command.includes(name) || /^\s*(?:rm|chmod|chown)\b/.test(command)) return false;
  if (!/\bbuild\b/.test(command)) return true;
  const outputs = command.split(/--out\w*[=\s]|>/).slice(1);
  return outputs.some((output) => output.trim().split(/\s/)[0]!.endsWith(name));
}

const isFolder = (source: string): boolean => !/\.[a-z]\w*$/i.test(source);

/**
 * Whether the steps may put `rel` in the image in another way than from the bot
 * folder. `wanted`: the places where a folder of another stage may bring it.
 */
function mayBeMade(steps: Step[], rel: string, wanted: (string | null)[]): boolean {
  const name = path.posix.basename(rel);
  return steps.some(({ keyword, args, fromStage, sources, to }) => {
    if (keyword === "RUN") return args.split(/&&|\|\|?|;|\n/).some((c) => mayWrite(c, name));
    if (sources.some((source) => source.startsWith("<<"))) return path.posix.basename(to) === name;
    // ADD downloads, and unpacks archives.
    if (keyword === "ADD" && /:\/\/|\.(?:tar|tgz)\b/.test(args)) return true;
    if (!fromStage) return false;
    if (sources.some((source) => matches(name, path.posix.basename(source)))) return true;
    const folder = path.posix.join(to, "/");
    return (
      sources.some(isFolder) &&
      wanted.some((w) => w === null || to.includes("$") || w[0] !== to[0] || w.startsWith(folder))
    );
  });
}

/** Why the image will not have `rel` where the bot looks for it, or null if it may. */
function missing(stages: Stage[], dockerignore: string, entry: string, rel: string): string | null {
  const all = stages.map((_, i) => stepsOf(stages.slice(0, i + 1)));
  const has = (steps: Step[], file: string): boolean => placesOf(steps, file).length > 0;
  const last = all.at(-1)!;
  const inLast = has(last, entry);
  // Without the entry point in the last stage, the image runs what a build stage
  // made of it, and any stage may bring the file.
  if (!inLast && all.some((steps) => mayBeMade(steps, rel, []))) return null;

  const ignored = isIgnored(dockerignore, rel);
  if (!inLast && !ignored && all.some((s) => has(s, rel) && !has(s, entry))) return null;
  const seen = path.posix.relative(path.posix.dirname(entry), rel);
  let copied = false;
  for (const steps of inLast ? [last] : all.filter((s) => has(s, entry))) {
    const wanted = placesOf(steps, entry).map((p) => p && path.posix.join(path.posix.dirname(p), seen));
    if (mayBeMade(steps, rel, wanted)) return null;
    if (ignored) continue;
    const places = placesOf(steps, rel);
    const fits = (p: string | null, w: string | null): boolean =>
      p === null || w === null || p[0] !== w[0] || p === w;
    if (places.some((p) => wanted.some((w) => fits(p, w)))) return null;
    copied ||= places.length > 0;
  }
  if (ignored) return "the .dockerignore leaves it out";
  if (copied) return `the Dockerfile copies it, but not to ${seen} as seen from ${entry}`;
  return all.some((steps) => has(steps, rel))
    ? "the Dockerfile copies it into a build stage, not into the last one"
    : "the Dockerfile does not copy it";
}

/** The `image_files` results. None without a Dockerfile that visibly copies the entry point. */
export function checkImageFiles(dir: string, entryPoint: string): ValidationResult[] {
  const root = path.resolve(dir);
  const entry = path.relative(root, path.resolve(entryPoint)).split(path.sep).join("/");
  const stages = stagesOf(readIfThere(path.join(root, "Dockerfile")));
  const dockerignore = readIfThere(path.join(root, ".dockerignore"));
  const copied = stages.some((_, i) => placesOf(stepsOf(stages.slice(0, i + 1)), entry).length > 0);
  if (!copied) return [];

  const name = "image_files";
  /** The reason, unless the image may compile the file from its TypeScript source. */
  const reasonFor = (rel: string): string | null =>
    fs.existsSync(path.join(root, rel.replace(/js$/, "ts")))
      ? null
      : missing(stages, dockerignore, entry, rel);

  const noEntry = reasonFor(entry);
  if (noEntry !== null) {
    const message = `${entry} will not be in the image: ${noEntry}. Without it there is no bot.`;
    return [{ severity: "fail", name, message }];
  }
  const results: ValidationResult[] = [];
  for (const [rel, { importer, optional }] of [...importedFiles(root, entry)].sort()) {
    const reason = reasonFor(rel);
    if (reason === null) continue;
    const seen = path.posix.relative(path.posix.dirname(entry), rel);
    results.push({
      severity: optional ? "warn" : "fail",
      name,
      message:
        `${importer} imports ${rel}, but it will not be in the image: ${reason}. The image ` +
        "build would stop, or the bot would stop with ERR_MODULE_NOT_FOUND. Copy it to " +
        `${seen} in the folder where the Dockerfile copies ${entry}.`,
    });
  }
  if (results.length > 0) return results;
  const message = "Every local file the bot imports is copied into the image";
  return [{ severity: "pass", name, message }];
}
