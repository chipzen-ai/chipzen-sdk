/**
 * How much of a bot folder can get into the image: for the `size` check of
 * `chipzen-sdk validate`.
 *
 * Counted is every file that `.dockerignore` lets through, except `.git`, `.venv`,
 * `node_modules` and archives in the bot folder itself. An archive there is nearly
 * always the finished upload; one in a subfolder counts. A bot that needs one of these in its image says so, and then it
 * counts: a `COPY` or `ADD` line of the Dockerfile names it (`COPY tables.zip ./`,
 * not just `COPY . .`), or a `!` line of `.dockerignore` takes it back in.
 *
 * The Python and Rust SDKs have the same rule (`folder_size.py` and `folder_size.rs`),
 * and `packages/common/folder_size_cases.json` tests all three. Only `node_modules`
 * is this SDK's own: `npm install` makes it anew in the image.
 */

import { promises as fs } from "node:fs";
import path from "node:path";

import { copyOperands, dockerfileInstructions } from "./bigbadbots_dockerfile.js";
import { ignoreList, isIgnored, readIfThere } from "./image_contents.js";

// Both are lines of a .dockerignore. The archives are files in the bot folder itself.
const FOLDERS = "**/.git\n**/.venv\n**/node_modules\n";
const ARCHIVES = "*.tar\n*.tar.gz\n*.tgz\n*.zip\n";

/** The folders and archives above that a COPY or ADD names, as `!` lines. */
function namedInDockerfile(dir: string): string {
  return dockerfileInstructions(readIfThere(path.join(dir, "Dockerfile")))
    .filter(({ keyword }) => keyword === "COPY" || keyword === "ADD")
    .map(({ args }) => copyOperands(args))
    .filter(({ flags }) => !flags.some((flag) => flag.startsWith("--from")))
    .flatMap(({ operands }) => operands.slice(0, -1))
    .map((source) => path.posix.normalize(source).replace(/^\/+/, ""))
    .filter((source) => isIgnored(FOLDERS + ARCHIVES, source))
    .map((source) => `!${source}\n`)
    .join("");
}

/** The bytes that count, and the archives that do not. */
export async function folderSize(dir: string): Promise<{ total: number; archives: string[] }> {
  const after = namedInDockerfile(dir) + ignoreList(dir);
  const lines = FOLDERS + after;
  // With a `!` line, a folder that is left out can still hold a file that is not.
  const lookEverywhere = /^\s*!/m.test(after);
  let total = 0;
  const archives: string[] = [];
  const walk = async (folder: string): Promise<void> => {
    for (const entry of await fs.readdir(path.join(dir, folder), { withFileTypes: true })) {
      const rel = folder + entry.name;
      // A symbolic link is neither a file nor a folder here. Docker does not follow it either.
      if (entry.isDirectory()) {
        if (lookEverywhere || !isIgnored(lines, rel)) await walk(`${rel}/`);
      } else if (entry.isFile()) {
        if (!isIgnored(folder === "" ? FOLDERS + ARCHIVES + after : lines, rel)) total += (await fs.stat(path.join(dir, rel))).size;
        else if (!isIgnored(lines, rel)) archives.push(rel);
      }
    }
  };
  await walk("");
  return { total, archives: archives.sort() };
}

/** What the result says about the archives that do not count. */
export function archivesNote(archives: string[]): string {
  if (archives.length === 0) return "";
  const more = archives.length > 3 ? ` and ${archives.length - 3} more` : "";
  const names = archives.slice(0, 3).join(", ");
  return `. Not counted: ${names}${more} (if your image needs it, name it in a COPY line)`;
}
