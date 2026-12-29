/**
 * What a bot's image will hold, read from the Dockerfile as text: for the checks
 * `image_files` (what the bot imports) and `image_data` (what it reads).
 *
 * An image can get a file in more ways than can be seen here, so these checks only
 * warn. They say nothing when a build step may well make the file.
 */

import fs from "node:fs";
import path from "node:path";

import { copyOperands, dockerfileInstructions } from "./bigbadbots_dockerfile.js";
import type { ValidationResult } from "./validate.js";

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
export function ignoreList(dir: string): string {
  const own = path.join(dir, "Dockerfile.dockerignore");
  return readIfThere(fs.existsSync(own) ? own : path.join(dir, ".dockerignore"));
}

/** Whether the lines of a `.dockerignore` leave out `rel`. */
export function isIgnored(dockerignore: string, rel: string): boolean {
  let ignored = false;
  for (const raw of dockerignore.split(/\r?\n/)) {
    const line = raw.trim();
    if (!line || line.startsWith("#")) continue;
    const pattern = path.posix.normalize(`/${line.replace(/^!/, "").trim()}`).replace(/^\/|\/$/g, "");
    if (pattern && matches(rel, pattern, "(?:/.*)?")) ignored = !line.startsWith("!");
  }
  return ignored;
}

/** A RUN step that may well make files of the bot: a script, a compiler, a copy. */
const MAKES_FILES = new RegExp(
  '(?:^|&&|;|=\\S*\\s)\\s*(?:\\[\\s*")?(?:(?:npm|pnpm|yarn|bun)\\s+run|' +
    'bun\\s+\\S+\\.[cm]?[jt]s|(?:npx|bunx|tsc|make|node|cp|mv|git)(?=[\\s"]|$))',
);

/** A step of the Dockerfile. `to`: where a COPY puts things, by its full path. */
interface Step {
  keyword: string;
  args: string;
  sources: string[];
  to: string;
  /** The stage a `COPY --from` takes from; null: the bot folder. */
  from: string | null;
}

/** The steps of the last stage and of the stages it is built FROM. */
function stepsOf(stages: Stage[]): Step[] {
  const chain = finalChain(stages).reverse();
  const { base } = chain[0]!;
  let workdir = base.includes("oven/bun") ? "/home/bun/app" : "/";
  const full = (to: string): string => (/^[/$]/.test(to) ? to : path.posix.join(workdir, to));
  return chain.flatMap((stage) => stage.steps).map(({ keyword, args }) => {
    const step: Step = { keyword, args, sources: [], to: "", from: null };
    if (keyword === "WORKDIR") {
      workdir = full(args.replace(/["'{}]/g, ""));
    } else if (keyword === "COPY" || keyword === "ADD") {
      const { flags, operands } = copyOperands(args.replace(/[{}]/g, ""));
      step.sources = operands.slice(0, -1);
      step.to = full(operands.at(-1) ?? "");
      step.from = flags.find((flag) => flag.startsWith("--from="))?.slice(7).toLowerCase() ?? null;
    }
    return step;
  });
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

/** How an image seems to lack files, and the likely fix. `other`: not all in the same way. */
const MISSING = {
  ignored: ["the .dockerignore seems to leave # out of the image", "take # out of the .dockerignore"],
  elsewhere: [
    "the Dockerfile seems to copy # to another place",
    "copy # to the same place beside the bot as in your folder",
  ],
  buildStage: [
    "the Dockerfile seems to copy # only into a build stage",
    "copy # in the last stage too",
  ],
  notCopied: [
    "the Dockerfile does not seem to copy # into the image",
    "add # to the COPY line that has the bot",
  ],
  other: ["the image does not seem to get #", "look at the COPY lines and the .dockerignore"],
} as const;
type Missing = Exclude<keyof typeof MISSING, "other">;

/** One warning for all the files a check finds missing. `does`: "bot.js imports". */
export function missingFiles(
  name: string,
  does: string,
  files: Map<string, Missing>,
  error: string,
  copyFix?: string,
): ValidationResult {
  const names = [...files.keys()];
  const more = names.length > 3 ? ` and ${names.length - 3} more` : "";
  const ways = new Set(files.values());
  const way = ways.size === 1 ? [...ways][0]! : "other";
  const it = names.length === 1 ? "it" : "them";
  const [but, fix] = MISSING[way];
  const message =
    `${does} ${names.slice(0, 3).join(", ")}${more}, but ${but}. Without # the bot can stop after ` +
    `the upload with ${error}. This may be a false alarm, if your image gets # another way. ` +
    `Likely fix: ${way === "ignored" ? fix : (copyFix ?? fix)}. ` +
    "To be sure, run (needs Docker): chipzen-sdk validate . --package-check";
  return { severity: "warn", name, message: message.replace(/(?<= )#(?=[ .])/g, it) };
}

/** An image, as far as its Dockerfile tells. */
export class Image {
  private readonly dockerignore: string;
  /** The steps of each stage, with those of the stages it is built FROM. */
  private readonly steps: Step[][];
  /** The files in each stage, by their full path. */
  private readonly files: Set<string>[] = [];
  private readonly context: string[];

  /** The image of a bot folder, or null without a Dockerfile. `used`: the files to ask about. */
  static of(root: string, used: string[]): Image | null {
    const stages = stagesOf(readIfThere(path.join(root, "Dockerfile")));
    return stages.length === 0 ? null : new Image(root, used, stages);
  }

  private constructor(root: string, used: string[], stages: Stage[]) {
    this.dockerignore = ignoreList(root);
    this.steps = stages.map((_, i) => stepsOf(stages.slice(0, i + 1)));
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
  }

  /** Where the steps put `rel` from the bot folder. */
  private copied(steps: Step[], rel: string): string[] {
    if (isIgnored(this.dockerignore, rel)) return [];
    return steps.flatMap((step) => (step.from === null ? landings(step, rel) : []));
  }

  private missing(rel: string): Missing | null {
    const makesFiles = ({ keyword, args }: Step): boolean => keyword === "RUN" && MAKES_FILES.test(args);
    if (this.steps.some((steps) => steps.some(makesFiles))) return null;
    if (isIgnored(this.dockerignore, rel)) return "ignored";
    const copied = this.steps.some((steps) => this.copied(steps, rel).length > 0);
    return copied ? "buildStage" : "notCopied";
  }

  /** Why the image lacks `rel` at its place next to `entry`, or null if it has it. */
  missingImport(entry: string, rel: string): Missing | null {
    const isEntry = (file: string): boolean => file.endsWith(`/${path.posix.basename(entry)}`);
    const seen = path.posix.relative(path.posix.dirname(entry), rel);
    const last = this.files.length - 1;
    // Without the entry point in the last stage, the image runs what a build stage
    // made of it. So it may if the last stage takes the entry point from another one.
    const inLast = this.copied(this.steps[last]!, entry).some(isEntry);
    const stages = inLast ? [last] : [...this.files.keys()];
    for (const stage of stages) {
      const files = this.files[stage]!;
      for (const file of files) {
        if (isEntry(file) && files.has(path.posix.join(path.posix.dirname(file), seen))) return null;
      }
    }
    const missing = this.missing(rel);
    const copied = stages.some((stage) => this.copied(this.steps[stage]!, rel).length > 0);
    return missing !== null && copied ? "elsewhere" : missing;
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
    return this.missing(rel);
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
