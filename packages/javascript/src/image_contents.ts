/**
 * What a bot's image will hold, read from the Dockerfile as text: for the checks
 * `image_files` (what the bot imports) and `image_data` (what it reads).
 *
 * Where the Dockerfile does something that cannot be followed, an answer is not
 * `sure`, and the checks warn instead of failing.
 */

import fs from "node:fs";
import path from "node:path";

import { copyOperands, dockerfileInstructions, LOG_CAP_SCRIPT } from "./bigbadbots_dockerfile.js";

export function readIfThere(file: string): string {
  try {
    return fs.readFileSync(file, "utf-8");
  } catch {
    return "";
  }
}

interface Stage {
  base: string;
  name: string;
  steps: { keyword: string; args: string }[];
}

function stagesOf(dockerfile: string): Stage[] {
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
function finalChain(stages: Stage[]): Stage[] {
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
function matches(text: string, pattern: string, tail = ""): boolean {
  if (tail === "" && !/[*?[]/.test(pattern)) return text === pattern;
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
function restOfPath(source: string, rel: string): string | null {
  const clean = path.posix.normalize(source.replace(/^\/+/, "") || ".").replace(/\/$/, "");
  if (clean === ".") return rel;
  const patterns = clean.split("/");
  const parts = rel.split("/");
  if (patterns.length > parts.length || !patterns.every((p, i) => matches(parts[i]!, p))) return null;
  return parts.slice(patterns.length).join("/");
}

/** The ignore list Docker uses: `Dockerfile.dockerignore`, if there is one, replaces the other. */
function ignoreList(dir: string): string {
  const own = path.join(dir, "Dockerfile.dockerignore");
  return readIfThere(fs.existsSync(own) ? own : path.join(dir, ".dockerignore"));
}

function isIgnored(dockerignore: string, rel: string): boolean {
  let ignored = false;
  for (const raw of dockerignore.split(/\r?\n/)) {
    const line = raw.trim();
    if (!line || line.startsWith("#")) continue;
    const pattern = line.replace(/^!/, "").trim().replace(/^\.?\//, "").replace(/\/$/, "");
    if (pattern && matches(rel, pattern, "(?:/.*)?")) ignored = !line.startsWith("!");
  }
  return ignored;
}

/** The commands that surely make no file of the bot. Any other one may. */
const HARMLESS = new RegExp(
  "^(?:\\w+=\\S*\\s+)*(?:" +
    "(?:npm|pnpm|yarn|bun)\\s+(?:--\\S+\\s+)*(?:ci|i|install|add|cache)(?:\\s|$)|" +
    "(?:apt|apt-get|apk|mkdir|chmod|chown|rm|set|adduser|addgroup|useradd|groupadd)\\s|" +
    // The starters' own steps. The compiler needs every file the bot imports.
    "find\\s.*\\s-exec\\s+chmod\\s|bun\\s+build\\s+--compile\\s(?!.*\\.tsx?\\b))",
);

/** A step of the Dockerfile. `to`: where a COPY puts things, by its full path. */
interface Step {
  keyword: string;
  args: string;
  /** The stage a `COPY --from` takes from, or null: the bot folder. */
  from: string | null;
  sources: string[];
  to: string;
  workdir: string;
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
      from: flags.find((flag) => flag.startsWith("--from="))?.slice(7).toLowerCase() ?? null,
      sources: operands.slice(0, -1),
      // --parents keeps the folders: a place of its own, unlike any other.
      to: full((operands.at(-1) ?? "").replace(/[{}]/g, "")) + (flags.includes("--parents") ? "$" : ""),
      workdir,
    };
  });
}

/** Where a COPY puts `file`. A path with a "$" is not certain. */
function landings({ sources, to }: Step, file: string): string[] {
  return sources.flatMap((source) => {
    const rest = source.includes("$") ? "$" : restOfPath(source, file);
    if (rest === null) return [];
    const place = path.posix.join(to, rest || path.posix.basename(file));
    // `COPY bot.js /app` makes the file /app, unless that is a folder by then.
    const asFile = rest === "" && sources.length === 1 && !/[/.]$/.test(to);
    return asFile ? [place, path.posix.normalize(to)] : [place];
  });
}

/** Where the steps put `rel` from the bot folder. */
const placesOf = (steps: Step[], rel: string): string[] =>
  steps.flatMap((step) => (step.from === null ? landings(step, rel) : []));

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
  return steps.some(
    ({ from, sources, to }) =>
      (sources.length === 1 &&
        (from !== null || sources[0]!.startsWith("<<")) &&
        !to.endsWith("/") &&
        path.posix.basename(to) === name) ||
      (from !== null && sources.some((source) => path.posix.basename(source) === name)),
  );
}

/**
 * Whether the steps may bring `rel` in a way that cannot be followed. `wanted`: the
 * places where a folder of another stage may bring it.
 */
function mayBeBrought(steps: Step[], rel: string, wanted: string[]): boolean {
  const name = path.posix.basename(rel);
  return steps.some(({ keyword, args, from, sources, to }) => {
    if (keyword === "FROM") return true;
    if (keyword === "RUN") return mayMakeFiles(args);
    // ADD downloads, and unpacks archives.
    if (keyword === "ADD" && /:\/\/|\.(?:tar|tgz)\b/.test(args)) return true;
    if (from === null) return false;
    if (sources.some((source) => matches(name, path.posix.basename(source)))) return true;
    const folder = path.posix.join(to, "/");
    return !sources.every(isFile) && wanted.some((w) => mayBeSame(w, to) || w.startsWith(folder));
  });
}

/** Whether the image starts a script, which can make files before the bot runs. */
function startsScript(steps: Step[], context: string[]): boolean {
  const last = (keyword: string): string =>
    steps.filter((step) => step.keyword === keyword).at(-1)?.args ?? "";
  const command = `${last("ENTRYPOINT")} ${last("CMD")}`.replace(/["'[\],]/g, " ");
  if (/[;&|]|\bbun\s+(?:run\s+)?(?!run\s)\w[\w:-]*(?:\s|$)/.test(command)) return true;
  const copied = new Set(context.flatMap((file) => placesOf(steps, file)));
  const workdir = steps.at(-1)?.workdir ?? "?";
  return command.split(/\s+/).some((word) => {
    if (/\.sh$|^(?:\/\S*\/)?(?:(?:ba|da)?sh|npm|npx|pnpm|yarn)$/.test(word)) return true;
    if (word === "" || word === LOG_CAP_SCRIPT || /\.[cm]?js$/.test(word)) return false;
    return copied.has(path.posix.join(word.startsWith("/") ? "/" : workdir, word));
  });
}

/** Every file in the bot folder. */
function filesIn(root: string, folder = ""): string[] {
  return fs.readdirSync(path.join(root, folder), { withFileTypes: true }).flatMap((item) => {
    if (item.name === "node_modules" || item.name === ".git") return [];
    const rel = folder + item.name;
    return item.isDirectory() ? filesIn(root, `${rel}/`) : [rel];
  });
}

interface Missing {
  reason: string;
  /** False: something that cannot be followed may bring the file. */
  sure: boolean;
}

/** An image, as far as its Dockerfile tells. */
export class Image {
  private readonly dockerignore: string;
  /** The steps of each stage, with those of the stages it is built FROM. */
  private readonly all: Step[][];
  private readonly context: string[];
  private readonly held = new Map<number, Set<string>>();
  /** Something outside the steps can make files: an install hook, a start script. */
  private readonly hidden: boolean;

  /** The image of a bot folder, or null without a Dockerfile. */
  static of(root: string): Image | null {
    const stages = stagesOf(readIfThere(path.join(root, "Dockerfile")));
    return stages.length === 0 ? null : new Image(root, stages);
  }

  private constructor(
    root: string,
    private readonly stages: Stage[],
  ) {
    this.dockerignore = ignoreList(root);
    this.all = stages.map((_, i) => stepsOf(stages.slice(0, i + 1)));
    this.context = filesIn(root).filter((file) => !isIgnored(this.dockerignore, file));
    // `npm install` runs these.
    const hooks = /"(?:(?:pre|post)?install|prepare|prepublish)"\s*:/;
    this.hidden =
      hooks.test(readIfThere(path.join(root, "package.json"))) ||
      startsScript(this.all.at(-1)!, this.context);
  }

  /** The files that a stage has for certain, by their full path. */
  private filesOf(stage: number): Set<string> {
    const known = this.held.get(stage);
    if (known) return known;
    const files = new Set<string>();
    this.held.set(stage, files);
    for (const step of this.all[stage]!) {
      let sources = this.context;
      if (step.from !== null) {
        const named = this.stages.findIndex((s, i) => s.name === step.from || String(i) === step.from);
        const from = named >= 0 && named < stage ? [...this.filesOf(named)] : [];
        sources = from.filter((file) => file.startsWith("/")).map((file) => file.slice(1));
      }
      for (const file of sources) for (const place of landings(step, file)) files.add(place);
    }
    return files;
  }

  private reason(rel: string): string {
    if (isIgnored(this.dockerignore, rel)) return "the .dockerignore leaves it out";
    return this.all.some((steps) => placesOf(steps, rel).length > 0)
      ? "the Dockerfile copies it into a build stage, not into the last one"
      : "the Dockerfile does not copy it";
  }

  /** Why the image lacks `rel` at its place next to `entry`, or null if it has it. */
  missingImport(entry: string, rel: string): Missing | null {
    const has = (steps: Step[]): boolean => placesOf(steps, entry).length > 0;
    const last = this.all.length - 1;
    const inLast = has(this.all[last]!);
    // Without the entry point in the last stage, the image runs what a build stage
    // made of it, and any stage may bring the file.
    const used = [...this.all.entries()].filter(([stage]) => !inLast || stage === last);
    if (used.some(([, steps]) => isBrought(steps, rel))) return null;

    const ignored = isIgnored(this.dockerignore, rel);
    const seen = path.posix.relative(path.posix.dirname(entry), rel);
    let copied = false;
    let sure = !this.hidden && used.some(([, steps]) => has(steps));
    for (const [stage, steps] of used) {
      const wanted = placesOf(steps, entry).map((p) => path.posix.join(path.posix.dirname(p), seen));
      if (wanted.some((place) => this.filesOf(stage).has(place))) return null;
      const places = ignored ? [] : placesOf(steps, rel);
      copied ||= places.length > 0;
      if (
        mayBeBrought(steps, rel, inLast ? wanted : []) ||
        places.some((p) => wanted.length === 0 || wanted.some((w) => mayBeSame(p, w)))
      ) {
        sure = false;
      }
    }
    if (!copied) return { sure, reason: this.reason(rel) };
    const not = sure ? "not" : "maybe not";
    return { sure, reason: `the Dockerfile copies it, but ${not} to ${seen} as seen from ${entry}` };
  }

  /** Why the last stage lacks `rel`, or null if it has it, at whatever place. */
  missingData(rel: string): Missing | null {
    const steps = this.all.at(-1)!;
    if (isBrought(steps, rel)) return null;
    let sure = !this.hidden;
    if (!isIgnored(this.dockerignore, rel)) {
      const places = placesOf(steps, rel);
      if (places.some((place) => !place.endsWith("/$"))) return null;
      if (places.length > 0) sure = false;
      // `bun build --compile bot.js ranges.json` puts the file inside the program.
      const name = path.posix.basename(rel);
      const compiledIn = ({ keyword, args }: Step): boolean =>
        keyword === "RUN" && args.split(/&&|;/).some((c) => /\bbuild\b/.test(c) && c.includes(name));
      if (this.all.some((stage) => stage.some(compiledIn))) return null;
    }
    const files = [...this.filesOf(this.all.length - 1)];
    if (files.some((file) => file.endsWith(`/${rel}`))) return null;
    const wanted = path.posix.join(steps.at(-1)?.workdir ?? "?", rel);
    if (mayBeBrought(steps, rel, [wanted])) sure = false;
    return { sure, reason: this.reason(rel) };
  }
}
