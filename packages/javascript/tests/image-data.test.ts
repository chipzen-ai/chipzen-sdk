/**
 * `validate` fails a bot that reads a data file the image will not have: the
 * `image_data` check.
 */

import { spawnSync } from "node:child_process";
import { promises as fs, mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { pathToFileURL } from "node:url";

import { afterAll, beforeAll, describe, expect, it } from "vitest";

import { checkImageData, recordOpenedFiles } from "../src/image_data.js";
import { validateBot, type ValidationResult } from "../src/validate.js";

const ROOT = path.resolve(__dirname, "..");
const STARTER = path.join(ROOT, "starters", "javascript");
const STARTER_DOCKERFILE = readFileSync(path.join(STARTER, "Dockerfile"), "utf-8");
// The build: Node cannot import the TypeScript source (CI builds before it tests).
const SDK = pathToFileURL(path.join(ROOT, "dist", "index.js")).href;

let workDir: string;
let counter = 0;
beforeAll(() => {
  workDir = mkdtempSync(path.join(tmpdir(), "chipzen-data-"));
});
afterAll(() => {
  rmSync(workDir, { recursive: true, force: true });
});

/** A bot folder with a `ranges.json`; `head` and `body` go into bot.js. */
async function folder(head: string, body: string, dockerfile = STARTER_DOCKERFILE): Promise<string> {
  const dir = path.join(workDir, `bot-${counter++}`);
  await fs.mkdir(path.join(dir, "data"), { recursive: true });
  const here = JSON.stringify(dir);
  const bot = `import { Bot, Action, runBot } from ${JSON.stringify(SDK)};
import path from "node:path";
${head}
const DIR = ${here};
export class MyBot extends Bot {
  decide(state) {
    ${body}
    return Action.fold();
  }
}
export async function main() {
  await runBot(process.env.CHIPZEN_WS_URL, new MyBot());
}
if (import.meta.main) {
  await main();
}
`;
  await fs.writeFile(path.join(dir, "bot.js"), bot);
  await fs.writeFile(path.join(dir, "ranges.json"), "{}");
  await fs.writeFile(path.join(dir, "data", "flop.bin"), "x");
  await fs.writeFile(path.join(dir, "package.json"), '{"type":"module"}');
  await fs.writeFile(path.join(dir, "Dockerfile"), dockerfile);
  return dir;
}

const imageData = (results: ValidationResult[]): ValidationResult[] =>
  results.filter((r) => r.name === "image_data");

const READS: [string, string, string][] = [
  ["a named readFileSync", 'import { readFileSync } from "node:fs";', "readFileSync(path.join(DIR, 'ranges.json'));"],
  ["fs.openSync", 'import fs from "fs";', "fs.closeSync(fs.openSync(path.join(DIR, 'ranges.json')));"],
  ["fs/promises at start-up", 'import { readFile } from "node:fs/promises";\nawait readFile(new URL("ranges.json", import.meta.url));', ""],
];

describe("validate", () => {
  it.each(READS)("%s of a file that is not copied fails", async (_what, head, body) => {
    const found = imageData(await validateBot(await folder(head, body)));
    expect(found).toHaveLength(1);
    expect(found[0]!.severity).toBe("fail");
    expect(found[0]!.message).toContain("The bot reads ranges.json, but it will not be in the image");
    expect(found[0]!.message).toContain("COPY ranges.json /bot/ranges.json");
  });

  it("says nothing once the file is copied, or when the bot reads nothing", async () => {
    const [, head, body] = READS[0]!;
    const copied = `${STARTER_DOCKERFILE}\nCOPY ranges.json /bot/ranges.json\n`;
    expect(imageData(await validateBot(await folder(head, body, copied)))).toEqual([]);
    expect(imageData(await validateBot(await folder("", "")))).toEqual([]);
  });

  it("a JSON file the bot imports is not a read: the build bundles it", async () => {
    const head = 'import ranges from "./ranges.json" with { type: "json" };';
    const bundled = STARTER_DOCKERFILE.replace("bot.js ./", "bot.js ranges.json ./");
    // The command, on its own: vitest puts its own loader in place of Node's.
    const command = [path.join(ROOT, "dist", "bin.js"), "validate", "--no-package-check"];
    const dir = await folder(head, "", bundled);
    const { stdout } = spawnSync(process.execPath, [...command, dir], { encoding: "utf-8" });
    expect(stdout).toContain("[PASS] image_files");
    expect(stdout).not.toContain("image_data");
  });

  it("a file the bot writes, or one that is not there, is not a finding", async () => {
    const head = 'import fs from "node:fs";';
    const body = `fs.writeFileSync(path.join(DIR, "log.txt"), "x");
      fs.closeSync(fs.openSync(path.join(DIR, "ranges.json"), "a"));
      try { fs.readFileSync(path.join(DIR, "none.json")); } catch {}`;
    expect(imageData(await validateBot(await folder(head, body)))).toEqual([]);
  });
});

describe("where the Dockerfile puts a file", () => {
  const check = async (dockerfile: string, file = "ranges.json", ignore = ""): Promise<string> => {
    const dir = await folder("", "", dockerfile);
    await fs.writeFile(path.join(dir, ".dockerignore"), ignore);
    return checkImageData(dir, [path.join(dir, file)])[0]?.message ?? "";
  };
  const BUILD = "FROM oven/bun:1 AS build\nCOPY . .\nRUN bun build --compile bot.js --outfile=bot\n";

  it.each([
    ["the folder", "FROM oven/bun:1\nCOPY . /bot/\n", "data/flop.bin"],
    ["a pattern", "FROM oven/bun:1\nCOPY *.json /bot/\n", "ranges.json"],
    ["a sub-folder", "FROM oven/bun:1\nCOPY ./data /bot/data\n", "data/flop.bin"],
    ["a stage it is built from", "FROM a AS base\nCOPY . .\nFROM base\nCMD x\n", "ranges.json"],
    ["a build stage, and on", `${BUILD}FROM debian\nCOPY --from=build /ranges.json /bot/\n`, "ranges.json"],
    ["the program itself", `${BUILD.replace("bot.js", "bot.js ranges.json")}FROM debian\n`, "ranges.json"],
  ])("copied with %s", async (_what, dockerfile, file) => {
    expect(await check(dockerfile, file)).toBe("");
  });

  it.each([
    ["under another name", "COPY ranges.prod.json ranges.json\n", undefined],
    ["as a heredoc", "COPY <<EOF ranges.json\n{}\nEOF\n", undefined],
    ["from another stage, under another name", "COPY --from=x /r.json ./ranges.json\n", undefined],
    ["by a RUN step", "RUN node gen.js\n", "warn"],
    ["by a start script", 'ENTRYPOINT ["./start.sh"]\n', "warn"],
    ["by nothing", "COPY other.json ./\n", "fail"],
  ])("brought %s", async (_what, step, severity) => {
    const dir = await folder("", "", `FROM node:22\nCOPY bot.js ./\n${step}`);
    await fs.writeFile(path.join(dir, "ranges.prod.json"), "{}");
    const [found] = checkImageData(dir, [path.join(dir, "ranges.json")]);
    expect(found?.severity).toBe(severity);
    if (severity === "warn") expect(found?.message).toContain("reads ranges.json, and validate could not");
  });

  it("not copied", async () => {
    expect(await check("FROM debian\nCOPY *.json /bot/\n", "data/flop.bin")).toContain("does not copy it");
    expect(await check(`${BUILD}FROM debian\nCOPY --from=build /build/bot /bot/bot\n`)).toContain(
      "copies it into a build stage, not into the last one",
    );
    const all = "FROM debian\nCOPY . /bot/\n";
    expect(await check(all, "ranges.json", "*.json\n")).toContain("the .dockerignore leaves it out");
    expect(await check(all, "ranges.json", "*.json\n!ranges.json\n")).toBe("");
  });
});

it("puts node:fs back", async () => {
  const { default: nodeFs } = await import("node:fs");
  const before = nodeFs.readFileSync;
  await expect(recordOpenedFiles(() => Promise.reject(new Error("x")))).rejects.toThrow("x");
  expect(nodeFs.readFileSync).toBe(before);
});
