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

import { stripComments } from "./image_checks.js";
import { Image, readIfThere } from "./image_contents.js";
import type { ValidationResult } from "./validate.js";

// Both run on code whose strings are replaced by their number: `import "0"`.
/** `import "./x.js"`, `import ... from "./x.js"` and `export ... from "./x.js"`. */
const STATIC_IMPORT = new RegExp(
  '(?:^|[;}])[^\\S\\n]*(?:import\\s*|(?:import|export)\\b' +
    '(?:[^;"`=({}]*\\{[^;"`=({}]*\\}\\s*|[^;"`=({}]*)\\bfrom\\s*)"(\\d+)"',
  "gm",
);
/** `import("./x.js")`, with a plain string. */
const DYNAMIC_IMPORT = /(?<![\w$.])import\s*\(\s*"(\d+)"\s*[,)]/g;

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

/** The `image_files` results. None without a Dockerfile. */
export function checkImageFiles(dir: string, entryPoint: string): ValidationResult[] {
  const root = path.resolve(dir);
  const entry = path.relative(root, path.resolve(entryPoint)).split(path.sep).join("/");
  const results: ValidationResult[] = [];
  const files = [...importedFiles(root, entry)].sort();
  const image = Image.of(root, [entry, ...files.map(([file]) => file)]);
  if (image === null) return [];
  for (const [rel, by] of [[entry, null] as const, ...files]) {
    const found = image.missingImport(entry, rel);
    if (found === null) continue;
    const { reason } = found;
    // The image may compile the file from its TypeScript source.
    const source = rel.replace(/\.([cm]?)js$/, ".$1ts");
    const sure = found.sure && (source === rel || !fs.existsSync(path.join(root, source)));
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
