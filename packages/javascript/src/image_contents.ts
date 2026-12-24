/**
 * What a bot's image will hold, read from the Dockerfile as text: for the checks
 * `image_files` (what the bot imports) and `image_data` (what it reads).
 *
 * A file that looks missing is a failure only if the whole Dockerfile is made of
 * the plain forms below, which are fully understood. With anything else in it, a
 * working bot may get the file in a way that is not seen here: that is a warning.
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

/** The base images that hold no file of a bot. */
const PLAIN_IMAGE =
  /^(?:(?:[\w.-]+\/)*library\/|docker\.io\/)?(?:node|oven\/bun|debian|ubuntu|alpine|scratch)(?:[:@]|$)/;

/** A file name or pattern without variables, spaces, `..` and the like. */
const PLAIN_NAME = /^(?!.*\.\.)[\w@+.\-/*?[\]]+$/;

/** The shell commands that make no file of a bot. */
const PLAIN_COMMAND = new RegExp(
  "^(?:\\w+=[\\w.-]*\\s+)*(?:" +
    "(?:npm|pnpm|yarn|bun)\\s+(?:--\\S+\\s+)*(?:ci|i|install|add|cache)(?:\\s|$)|" +
    "(?:apt|apt-get|apk|mkdir|chmod|chown|rm|set|adduser|addgroup|useradd|groupadd)\\s|" +
    // The starters' own steps. The compiler needs every file the bot imports.
    "find\\s.*\\s-exec\\s+chmod\\s|bun\\s+build\\s+--compile\\s(?!.*\\.tsx?\\b))[^`$()<>&\"'\\\\!]*$",
);

/** node, bun or a compiled program, behind the usual wrappers. The group: the program. */
const PLAIN_START = new RegExp(
  `^(?:python3? -I -S -u ${LOG_CAP_SCRIPT} -- )?(?:(?:/usr/bin/)?(?:dumb-init|tini) (?:-- )?)?` +
    "(?:(?:/\\S+/)?(?:node|bun) (?:run )?(?:--[\\w-]+(?:=\\d+)? )*\\S+\\.[cm]?js|(\\S*/[\\w-]+))$",
);

function isPlainRun(args: string): boolean {
  const script = args
    .replace(/^(?:--mount=type=(?:cache|secret|tmpfs)\S*\s+)+/, "")
    .replace(/\d?>\s*(?:\/dev\/null|&\d)/g, "");
  return script.split(/&&|\|\|?|;/).every((command) => PLAIN_COMMAND.test(command.trim()));
}

/** A step of the Dockerfile. `to`: where a COPY puts things, by its full path. */
interface Step {
  keyword: string;
  args: string;
  sources: string[];
  to: string;
  /** The stage a `COPY --from` takes from; null: the bot folder. */
  from: string | null;
  plain: boolean;
}

/** The steps of the last stage and of the stages it is built FROM. */
function stepsOf(stages: Stage[]): Step[] {
  const chain = finalChain(stages).reverse();
  const { base } = chain[0]!;
  let workdir = base.includes("oven/bun") ? "/home/bun/app" : "/";
  const full = (to: string): string => (/^[/$]/.test(to) ? to : path.posix.join(workdir, to));
  const steps = chain.flatMap((stage) => stage.steps).map(({ keyword, args }) => {
    const step: Step = { keyword, args, sources: [], to: "", from: null, plain: false };
    if (keyword === "WORKDIR") {
      workdir = full(args.replace(/["'{}]/g, ""));
      step.plain = PLAIN_NAME.test(args);
    } else if (keyword === "COPY" || keyword === "ADD") {
      const { flags, operands } = copyOperands(args.replace(/[{}]/g, ""));
      step.sources = operands.slice(0, -1);
      step.to = full(operands.at(-1) ?? "");
      step.from = flags.find((flag) => flag.startsWith("--from="))?.slice(7).toLowerCase() ?? null;
      step.plain =
        keyword === "COPY" &&
        flags.every((flag) => /^--(?:from=|chown=|chmod=|link$)/.test(flag)) &&
        (step.from === null || findStage(stages, step.from) >= 0) &&
        operands.every((operand) => PLAIN_NAME.test(operand));
    } else if (keyword === "RUN") step.plain = isPlainRun(args);
    else {
      const known = /^(?:ARG|ENV|LABEL|EXPOSE|USER|ENTRYPOINT|CMD)$/.test(keyword);
      step.plain = known && !args.includes("NODE_OPTIONS");
    }
    return step;
  });
  const start = { keyword: "FROM", args: base, sources: [], to: workdir, from: null };
  return [...steps, { ...start, plain: PLAIN_IMAGE.test(base) }];
}

/** The number of the stage a `COPY --from` names, or -1. */
const findStage = (stages: Stage[], from: string): number =>
  stages.findIndex((stage, i) => stage.name === from || String(i) === from);

/** Where a COPY puts `file`. */
function landings({ sources, to }: Step, file: string): string[] {
  return sources.flatMap((source) => {
    const rest = restOfPath(source, file);
    if (rest === null) return [];
    const place = path.posix.join(to, rest || path.posix.basename(file));
    // `COPY bot.js /app` makes the file /app, unless that is a folder by then.
    return rest === "" && sources.length === 1 ? [place, path.posix.normalize(to)] : [place];
  });
}

export interface Missing {
  reason: string;
  /** The Dockerfile is plain, so the file is missing for certain. */
  sure: boolean;
}

/** An image, as far as its Dockerfile tells. */
export class Image {
  private readonly dockerignore: string;
  /** The steps of each stage, with those of the stages it is built FROM. */
  private readonly steps: Step[][];
  /** The files in each stage, by their full path. */
  private readonly files: Set<string>[] = [];
  private readonly context: string[];
  private readonly plain: boolean;

  /** The image of a bot folder, or null without a Dockerfile. `used`: the files to ask about. */
  static of(root: string, used: string[]): Image | null {
    const dockerfile = readIfThere(path.join(root, "Dockerfile"));
    const stages = stagesOf(dockerfile);
    return stages.length === 0 ? null : new Image(root, used, dockerfile, stages);
  }

  private constructor(root: string, used: string[], dockerfile: string, stages: Stage[]) {
    this.dockerignore = ignoreList(root);
    this.steps = stages.map((_, i) => stepsOf(stages.slice(0, i + 1)));
    const ignoreLines = this.dockerignore.split(/\r?\n/).map((line) => line.trim());
    const plain =
      !/^#\s*escape\s*=|<</im.test(dockerfile) &&
      ignoreLines.every((line) => /^(?:#|$)/.test(line) || PLAIN_NAME.test(line.replace(/^!/, ""))) &&
      this.steps.every((steps) => steps.every((step) => step.plain));

    const all = [...new Set([...filesIn(root), ...used])];
    this.context = all.filter((file) => !isIgnored(this.dockerignore, file));
    for (const steps of this.steps) {
      const files = new Set<string>();
      for (const step of steps) {
        const from = step.from === null ? -1 : findStage(stages, step.from);
        const taken = [...(this.files[from] ?? [])];
        // What a COPY names itself is there, or the build stops.
        const named = step.sources.filter((source) => step.from !== null || source.startsWith("<<"));
        for (const file of [...(step.from === null ? this.context : taken), ...named]) {
          for (const place of landings(step, file.replace(/^\//, ""))) files.add(place);
        }
      }
      this.files.push(files);
    }
    this.plain =
      plain && this.startsPlainly() && !this.context.some((file) => bringsOthers(root, file));
  }

  /** Whether the image starts the bot itself, not a script that can make files first. */
  private startsPlainly(): boolean {
    const steps = this.steps.at(-1)!;
    const last = (keyword: string): string =>
      steps.filter((step) => step.keyword === keyword).at(-1)?.args ?? "";
    const command = `${last("ENTRYPOINT")} ${last("CMD")}`.replace(/["[\],\s]+/g, " ").trim();
    if (command === "") return true; // the `dockerfile` check fails
    const start = PLAIN_START.exec(command);
    if (!start) return false;
    if (start[1] === undefined) return true;
    // A program from the bot folder can be a script.
    const program = path.posix.resolve(steps.at(-1)!.to, start[1]);
    return !this.context.some((file) => this.copied(steps, file).includes(program));
  }

  /** Where the steps put `rel` from the bot folder. */
  private copied(steps: Step[], rel: string): string[] {
    if (isIgnored(this.dockerignore, rel)) return [];
    return steps.flatMap((step) => (step.from === null ? landings(step, rel) : []));
  }

  private missing(rel: string, elsewhere: string | null): Missing {
    let reason = "the Dockerfile does not copy it";
    if (isIgnored(this.dockerignore, rel)) reason = "the .dockerignore leaves it out";
    else if (elsewhere !== null) reason = elsewhere;
    else if (this.steps.some((steps) => this.copied(steps, rel).length > 0)) {
      reason = "the Dockerfile copies it into a build stage, not into the last one";
    }
    return { reason, sure: this.plain };
  }

  /** Why the image lacks `rel` at its place next to `entry`, or null if it has it. */
  missingImport(entry: string, rel: string): Missing | null {
    const isEntry = (file: string): boolean => file.endsWith(`/${path.posix.basename(entry)}`);
    const seen = path.posix.relative(path.posix.dirname(entry), rel);
    const last = this.files.length - 1;
    // Without the entry point in the last stage, the image runs what a build stage
    // made of it. So it may if the last stage takes the entry point from another one.
    const inLast = this.plain
      ? [...this.files[last]!].some(isEntry)
      : this.copied(this.steps[last]!, entry).some(isEntry);
    const stages = inLast ? [last] : [...this.files.keys()];
    for (const stage of stages) {
      const files = this.files[stage]!;
      for (const file of files) {
        if (isEntry(file) && files.has(path.posix.join(path.posix.dirname(file), seen))) return null;
      }
    }
    const copied = stages.some((stage) => this.copied(this.steps[stage]!, rel).length > 0);
    const elsewhere = `the Dockerfile copies it, but not to ${seen} as seen from ${entry}`;
    return this.missing(rel, copied ? elsewhere : null);
  }

  /** Why the last stage lacks `rel`, or null if it has it, at whatever place. */
  missingData(rel: string): Missing | null {
    if (this.copied(this.steps.at(-1)!, rel).length > 0) return null;
    if ([...this.files.at(-1)!].some((file) => file.endsWith(`/${rel}`))) return null;
    // `bun build --compile bot.js ranges.json` puts the file inside the program.
    const compiledIn = ({ keyword, args }: Step): boolean =>
      keyword === "RUN" &&
      args.split(/&&|;/).some((c) => /\bbuild\b/.test(c) && c.includes(path.posix.basename(rel)));
    if (this.steps.some((steps) => steps.some(compiledIn))) return null;
    return this.missing(rel, null);
  }
}

/** Every file in the bot folder, by its path there. */
function filesIn(root: string, folder = ""): string[] {
  let items: fs.Dirent[] = [];
  try {
    items = fs.readdirSync(path.join(root, folder), { withFileTypes: true });
  } catch {
    // A folder this user may not read: what the bot itself uses is known without it.
  }
  return items.flatMap((item) => {
    if (item.name === "node_modules" || item.name === ".git") return [];
    const file = folder + item.name;
    return item.isDirectory() ? filesIn(root, `${file}/`) : [file];
  });
}

/** Whether a file of the bot can bring others: a link, or a script that a build step runs. */
function bringsOthers(root: string, file: string): boolean {
  if (fs.lstatSync(path.join(root, file), { throwIfNoEntry: false })?.isSymbolicLink()) return true;
  if (path.posix.basename(file) === "bunfig.toml") return true;
  const hooks = /"(?:(?:pre|post)?install|prepare|prepublish)"\s*:/;
  return path.posix.basename(file) === "package.json" && hooks.test(readIfThere(path.join(root, file)));
}
