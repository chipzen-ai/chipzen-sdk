/**
 * `chipzen-sdk validate`, the `image_files` check: is each local file the bot
 * imports copied into the image?
 *
 * On the builder's computer `./strategy.js` sits next to `bot.js`. The image
 * build has only what the Dockerfile copies. The relative imports are followed
 * from the entry point, and each file must land at the same place relative to the
 * entry point, in the last stage or in the build stage that has the entry point.
 * Both files are read as text: where that does not settle it, the check only warns.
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

/** The commands that surely make no file of the bot. Any other one may. */
const HARMLESS = new RegExp(
  "^(?:\\w+=\\S*\\s+)*(?:" +
    "(?:npm|pnpm|yarn|bun)\\s+(?:--\\S+\\s+)*(?:ci|i|install|add|cache)(?:\\s|$)|" +
    "(?:apt|apt-get|apk|mkdir|chmod|chown|rm|set|adduser|addgroup|useradd|groupadd)\\s|" +
    // The starters' own steps. The compiler needs every file the bot imports.
    "find\\s.*\\s-exec\\s+chmod\\s|bun\\s+build\\s+--compile\\s(?!.*\\.tsx?\\b))",
);

interface Imported {
  importer: string;
  /** Loaded with `import()` only: the bot may never get there, or run without it. */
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
    for (const [pattern, mayFail] of [
      [STATIC_IMPORT, optional],
      [DYNAMIC_IMPORT, true],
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
  sources: string[];
  to: string;
}

/** The images that hold no file of a bot. Any other one may. */
const PLAIN_IMAGE =
  /^(?:(?:[\w.-]+\/)*library\/|docker\.io\/)?(?:node|oven\/bun|debian|ubuntu|alpine|scratch)(?:[:@]|$)|^gcr\.io\/distroless\//;

/**
 * The steps of a stage and of the stages it is built FROM. A path that starts with
 * "?" is in the base image's own folder: the Dockerfile sets no WORKDIR before it.
 */
function stepsOf(stages: Stage[]): Step[] {
  let workdir = "?";
  const full = (to: string): string => (/^[/$]/.test(to) ? to : `${workdir}/${to}`);
  const chain = finalChain(stages).reverse();
  const steps = chain.flatMap((stage) => stage.steps);
  const { base } = chain[0]!;
  if (!PLAIN_IMAGE.test(base)) steps.unshift({ keyword: "FROM", args: base });
  return steps.map(({ keyword, args }) => {
    if (keyword === "WORKDIR") workdir = full(args.replace(/["'{}]/g, ""));
    const copy = keyword === "COPY" || keyword === "ADD";
    const { flags, operands } = copy ? copyOperands(args) : { flags: [], operands: [] };
    return {
      keyword,
      args,
      fromStage: flags.some((flag) => flag.startsWith("--from")),
      sources: operands.slice(0, -1),
      // --parents keeps the folders: a place of its own, unlike any other.
      to: full((operands.at(-1) ?? "").replace(/[{}]/g, "")) + (flags.includes("--parents") ? "$" : ""),
    };
  });
}

/** Where the steps put `rel` from the bot folder. A path with a "$" is not certain. */
function placesOf(steps: Step[], rel: string): string[] {
  const places: string[] = [];
  for (const { fromStage, sources, to } of steps) {
    if (fromStage) continue;
    for (const source of sources) {
      const rest = source.includes("$") ? "$" : restOfPath(source, rel);
      if (rest === null) continue;
      places.push(path.posix.join(to, rest || path.posix.basename(rel)));
      // `COPY bot.js /app` makes the file /app, unless that is a folder by then.
      if (rest === "" && sources.length === 1 && !/[/.]$/.test(to)) {
        places.push(path.posix.normalize(to));
      }
    }
  }
  return places;
}

/** Whether the Dockerfile leaves open if two different places are the same. */
const mayBeSame = (a: string, b: string): boolean => (a + b).includes("$") || a[0] !== b[0];

/** Whether a RUN step may make files that the bot imports. */
function mayMakeFiles(args: string): boolean {
  const script = args
    .replace(/^(?:--(?!mount=\S*type=bind)\S+\s+)+/, "")
    .replace(/\d?>+\s*(?:\/dev\/null|&\d)/g, "");
  if (/[>`]|\$\(/.test(script)) return true;
  return script.split(/&&|\|\|?|;|\n/).some((c) => c.trim() !== "" && !HARMLESS.test(c.trim()));
}

/** Whether a COPY source is one file: a folder's name can have a dot too. */
const isFile = (source: string): boolean =>
  /\.(?:json|ya?ml|lockb?|toml|[cm]?[jt]s|py|sh|txt|md|crt|pem)$/.test(source);

/** Whether a step names `rel` as what it brings: a heredoc, or a COPY from another stage. */
function isBrought(steps: Step[], rel: string): boolean {
  const name = path.posix.basename(rel);
  return steps.some(({ fromStage, sources, to }) =>
    sources.some((source) =>
      source.startsWith("<<")
        ? path.posix.basename(to) === name
        : fromStage && path.posix.basename(source) === name,
    ),
  );
}

/**
 * Whether the steps may bring `rel` in a way that cannot be followed. `wanted`: the
 * places where a folder of another stage may bring it.
 */
function mayBeBrought(steps: Step[], rel: string, wanted: string[]): boolean {
  const name = path.posix.basename(rel);
  return steps.some(({ keyword, args, fromStage, sources, to }) => {
    if (keyword === "FROM") return true;
    if (keyword === "RUN") return mayMakeFiles(args);
    // ADD downloads, and unpacks archives.
    if (keyword === "ADD" && /:\/\/|\.(?:tar|tgz)\b/.test(args)) return true;
    if (!fromStage) return false;
    if (sources.some((source) => matches(name, path.posix.basename(source)))) return true;
    const folder = path.posix.join(to, "/");
    return !sources.every(isFile) && wanted.some((w) => mayBeSame(w, to) || w.startsWith(folder));
  });
}

interface Missing {
  reason: string;
  /** False: the Dockerfile has steps that may bring the file and cannot be followed. */
  sure: boolean;
}

/** Why the image does not get `rel` where the bot looks for it, or null if it does. */
function missing(
  stages: Stage[],
  dockerignore: string,
  entry: string,
  rel: string,
): Missing | null {
  const all = stages.map((_, i) => stepsOf(stages.slice(0, i + 1)));
  const has = (steps: Step[], file: string): boolean => placesOf(steps, file).length > 0;
  const inLast = has(all.at(-1)!, entry);
  // Without the entry point in the last stage, the image runs what a build stage
  // made of it, and any stage may bring the file.
  const used = inLast ? all.slice(-1) : all;
  if (used.some((steps) => isBrought(steps, rel))) return null;

  const ignored = isIgnored(dockerignore, rel);
  const seen = path.posix.relative(path.posix.dirname(entry), rel);
  let copied = false;
  let sure = used.some((steps) => has(steps, entry));
  for (const steps of used) {
    const wanted = placesOf(steps, entry).map((p) => path.posix.join(path.posix.dirname(p), seen));
    const places = ignored ? [] : placesOf(steps, rel);
    if (places.some((p) => wanted.includes(p))) return null;
    copied ||= places.length > 0;
    if (
      mayBeBrought(steps, rel, inLast ? wanted : []) ||
      places.some((p) => wanted.length === 0 || wanted.some((w) => mayBeSame(p, w)))
    ) {
      sure = false;
    }
  }
  if (ignored) return { sure, reason: "the .dockerignore leaves it out" };
  if (copied) {
    const not = sure ? "not" : "maybe not";
    return { sure, reason: `the Dockerfile copies it, but ${not} to ${seen} as seen from ${entry}` };
  }
  const reason = all.some((steps) => has(steps, rel))
    ? "the Dockerfile copies it into a build stage, not into the last one"
    : "the Dockerfile does not copy it";
  return { sure, reason };
}

/** The `image_files` results. None without a Dockerfile. */
export function checkImageFiles(dir: string, entryPoint: string): ValidationResult[] {
  const root = path.resolve(dir);
  const entry = path.relative(root, path.resolve(entryPoint)).split(path.sep).join("/");
  const stages = stagesOf(readIfThere(path.join(root, "Dockerfile")));
  if (stages.length === 0) return [];
  const dockerignore = readIfThere(path.join(root, ".dockerignore"));
  // `npm install` runs these, and they can make files.
  const hooks = /"(?:(?:pre|post)?install|prepare)"\s*:/.test(
    readIfThere(path.join(root, "package.json")),
  );

  const results: ValidationResult[] = [];
  const files = [...importedFiles(root, entry)].sort();
  for (const [rel, by] of [[entry, null] as const, ...files]) {
    const found = missing(stages, dockerignore, entry, rel);
    if (found === null) continue;
    const { reason } = found;
    // The image may compile the file from its TypeScript source.
    const sure = found.sure && !hooks && !fs.existsSync(path.join(root, rel.replace(/js$/, "ts")));
    const what = by === null ? "The bot starts from" : `${by.importer} imports`;
    const seen = path.posix.relative(path.posix.dirname(entry), rel);
    const place = by === null ? "where the image starts it" : `at ${seen} in the folder of ${entry}`;
    results.push({
      severity: sure && !by?.optional ? "fail" : "warn",
      name: "image_files",
      message: sure
        ? `${what} ${rel}, but it will not be in the image: ${reason}. The image build would ` +
          `stop, or the bot would stop with ERR_MODULE_NOT_FOUND. The image needs it ${place}.`
        : `${what} ${rel}, and validate could not follow whether the image gets it: ${reason}, ` +
          `but another step may bring it. Check that the image has it ${place}. ` +
          "If it does, ignore this.",
    });
    if (by === null && sure) return results; // without it there is no bot
  }
  if (results.length > 0) return results;
  const message = "Every local file the bot imports is copied into the image";
  return [{ severity: "pass", name: "image_files", message }];
}
