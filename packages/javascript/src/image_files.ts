/**
 * `chipzen-sdk validate`, the `image_files` check: is each local file the bot
 * imports copied into the image?
 *
 * On the builder's computer `./strategy.js` sits next to `bot.js`. The image
 * build has only what the Dockerfile copies. The relative imports are followed
 * from the entry point and looked up in the Dockerfile. Both are read as text:
 * where that does not show how the bot's own files get in, nothing is reported.
 *
 * Same check as `image_files` in the Python SDK's `chipzen/image_contents.py`.
 */

import fs from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

import { stripComments } from "./image_checks.js";
import { missingFromImage, readIfThere, stagesOf } from "./image_data.js";
import type { ValidationResult } from "./validate.js";

/** `import "./x.js"`, `import ... from "./x.js"` and `export ... from "./x.js"`. */
const STATIC_IMPORT =
  /(?:^|[;}])\s*(?:import\s*|(?:import|export)\b[^;"'`=(]*?\bfrom\s*)["'](\.\.?\/[^"'\n]+)["']/gm;
/** `import("./x.js")`, with a plain string. */
const DYNAMIC_IMPORT = /(?<![\w$.])import\s*\(\s*["'](\.\.?\/[^"'\n]+)["']\s*[,)]/g;

interface Imported {
  importer: string;
  /** Loaded with `import()` in a file that catches errors: the bot may run without it. */
  optional: boolean;
}

/** The file `specifier` names, or null if it is not one in the bot folder. */
function localFile(root: string, importer: string, specifier: string): string | null {
  try {
    const file = fileURLToPath(new URL(specifier, pathToFileURL(path.join(root, importer))));
    const rel = path.relative(root, file).split(path.sep).join("/");
    const outside = rel.startsWith("../") || path.isAbsolute(rel);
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
    const code = stripComments(readIfThere(path.join(root, name)));
    const catches = /\bcatch\b/.test(code);
    for (const [pattern, mayFail] of [
      [STATIC_IMPORT, optional],
      [DYNAMIC_IMPORT, optional || catches],
    ] as const) {
      for (const match of code.matchAll(pattern)) {
        const rel = localFile(root, name, match[1]!);
        const known = rel === null ? undefined : found.get(rel);
        if (rel === null || rel === entry || (known && (!known.optional || mayFail))) continue;
        found.set(rel, { importer: name, optional: mayFail });
        queue.push({ name: rel, optional: mayFail });
      }
    }
  }
  return found;
}

/** The `image_files` results. None without a Dockerfile that visibly copies the entry point. */
export function checkImageFiles(dir: string, entryPoint: string): ValidationResult[] {
  const root = path.resolve(dir);
  const entry = path.relative(root, path.resolve(entryPoint)).split(path.sep).join("/");
  const stages = stagesOf(readIfThere(path.join(root, "Dockerfile")));
  const dockerignore = readIfThere(path.join(root, ".dockerignore"));
  if (stages.length === 0 || missingFromImage(stages, dockerignore, entry, true)) return [];

  const results: ValidationResult[] = [];
  for (const [rel, { importer, optional }] of [...importedFiles(root, entry)].sort()) {
    const reason = missingFromImage(stages, dockerignore, rel, true);
    if (reason === null) continue;
    results.push({
      severity: optional ? "warn" : "fail",
      name: "image_files",
      message:
        `${importer} imports ${rel}, but it will not be in the image: ${reason}. The image ` +
        "build would stop, or the bot would stop with ERR_MODULE_NOT_FOUND. Copy the file next " +
        `to where the Dockerfile copies ${entry}.`,
    });
  }
  if (results.length > 0) return results;
  return [
    {
      severity: "pass",
      name: "image_files",
      message: "Every local file the bot imports is copied into the image",
    },
  ];
}
