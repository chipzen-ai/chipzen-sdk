/**
 * `chipzen-sdk validate`, the `image_files` check: is each local file the bot
 * imports copied into the image?
 *
 * On the builder's computer `./strategy.js` sits next to `bot.js`. The image
 * build has only what the Dockerfile copies. The relative imports are followed
 * from the entry point, and each file must land at the same place relative to the
 * entry point, in the last stage or in the build stage that has the entry point.
 * Both files are read as text, which cannot settle it: the check only warns.
 *
 * The Python SDK's `chipzen/image_contents.py` has a like check.
 */

import fs from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

import { stripComments } from "./image_checks.js";
import { Image, missingFiles, readIfThere } from "./image_contents.js";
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

/** Every local file the bot loads, by its path in the bot folder, with a file that imports it. */
function importedFiles(root: string, entry: string): Map<string, string> {
  const found = new Map<string, string>();
  const queue = [entry];
  for (const name of queue) {
    if (!/\.[cm]?js$/.test(name)) continue;
    const strings: string[] = [];
    const code = stripComments(readIfThere(path.join(root, name)), (literal) =>
      literal.startsWith("`") ? "``" : `"${strings.push(literal.slice(1, -1)) - 1}"`,
    );
    for (const match of [...code.matchAll(STATIC_IMPORT), ...code.matchAll(DYNAMIC_IMPORT)]) {
      const rel = localFile(root, name, strings[Number(match[1])]!);
      if (rel === null || rel === entry || found.has(rel)) continue;
      found.set(rel, name);
      queue.push(rel);
    }
  }
  return found;
}

/** The `image_files` results. None without a Dockerfile. */
export function checkImageFiles(dir: string, entryPoint: string): ValidationResult[] {
  const root = path.resolve(dir);
  const entry = path.relative(root, path.resolve(entryPoint)).split(path.sep).join("/");
  const files = importedFiles(root, entry);
  const image = Image.of(root, [entry, ...files.keys()]);
  if (image === null) return [];
  const error = "ERR_MODULE_NOT_FOUND";
  const start = image.missingImport(entry, entry);
  if (start !== null) {
    const itself = new Map([[entry, start]]);
    return [missingFiles("image_files", "The bot starts from", itself, error, "add it to a COPY line")];
  }
  const lacks = new Map(
    [...files.keys()].flatMap((rel) => {
      const missing = image.missingImport(entry, rel);
      return missing === null ? [] : [[rel, missing] as const];
    }),
  );
  if (lacks.size > 0) {
    const importer = lacks.size === 1 ? files.get([...lacks.keys()][0]!) : "The bot";
    return [missingFiles("image_files", `${importer} imports`, lacks, error)];
  }
  const message = "No local file the bot imports looks missing from the image";
  return [{ severity: "pass", name: "image_files", message }];
}
