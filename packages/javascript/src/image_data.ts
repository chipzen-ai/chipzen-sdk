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

import { Image } from "./image_contents.js";
import type { ValidationResult } from "./validate.js";

/** Files that belong on the builder's computer, or that the build itself reads. */
const NOT_DATA = /^(?:Dockerfile|\.dockerignore|chipzen\.toml|\.env(?:\..*)?|package\.json)$|\.(?:[cm]?js|node)$/;

/**
 * The `image_data` results for the files in `opened`. Only problems are
 * reported: a bot that reads nothing gets no line.
 */
export function checkImageData(dir: string, opened: Iterable<string>): ValidationResult[] {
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
  const image = Image.of(dir, [...files]);
  if (image === null) return [];
  const results: ValidationResult[] = [];
  for (const rel of [...files].sort()) {
    const missing = image.missingData(rel);
    if (missing === null) continue;
    const { reason, sure } = missing;
    results.push({
      severity: sure ? "fail" : "warn",
      name: "image_data",
      message: !sure
        ? `The bot reads ${rel}, and validate could not follow whether the image gets it: ${reason}, ` +
          "but another step may bring it. Check that the image has it where the bot reads it. " +
          "If it does, ignore this."
        : `The bot reads ${rel}, but it will not be in the image: ${reason}. The read would fail ` +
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
