/**
 * `validate` fails a bot that imports a local file the image will not have: the
 * `image_files` check.
 */

import { mkdirSync, mkdtempSync, readFileSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";

import { afterAll, beforeAll, describe, expect, it } from "vitest";

import { scaffoldBot } from "../src/scaffold.js";
import { validateBot, type ValidationResult } from "../src/validate.js";

const PKG = path.resolve(__dirname, "..");
const COPY = "COPY package.json bot.js ./";

let workDir: string;
let counter = 0;
beforeAll(() => {
  workDir = mkdtempSync(path.join(tmpdir(), "chipzen-files-"));
  // What `npm install` does: the bare import finds this package's build.
  const scope = path.join(workDir, "node_modules", "@chipzen-ai");
  mkdirSync(scope, { recursive: true });
  symlinkSync(PKG, path.join(scope, "bot"), "junction");
});
afterAll(() => {
  rmSync(workDir, { recursive: true, force: true });
});

/** A new project whose bot.js starts with `head`, with a strategy.js and a data/odds.js. */
async function project(head: string, template = "javascript"): Promise<string> {
  const dir = await scaffoldBot(`bot_${counter++}`, { parentDir: workDir, template });
  edit(dir, "bot.js", /^/, `${head}\n`);
  writeFileSync(path.join(dir, "strategy.js"), 'export { odds } from "./data/odds.js";\n');
  mkdirSync(path.join(dir, "data"));
  writeFileSync(path.join(dir, "data", "odds.js"), "export const odds = 1;\n");
  return dir;
}

function edit(dir: string, file: string, from: string | RegExp, to: string): void {
  const text = readFileSync(path.join(dir, file), "utf-8");
  expect(text.search(from)).toBeGreaterThan(-1);
  writeFileSync(path.join(dir, file), text.replace(from, to));
}

async function check(dir: string): Promise<ValidationResult[]> {
  return (await validateBot(dir)).filter((r) => r.name === "image_files");
}

const PASS = { severity: "pass", name: "image_files" };

describe.each(["javascript", "bigbadbots"])("the %s starter", (template) => {
  it("fails, and says which files are missing", async () => {
    const found = await check(await project('import { odds } from "./strategy.js";', template));
    expect(found.map((r) => r.severity)).toEqual(["fail", "fail"]);
    expect(found[0]!.message).toContain(
      "strategy.js imports data/odds.js, but it will not be in the image: the Dockerfile does not copy it",
    );
    expect(found[1]!.message).toContain("bot.js imports strategy.js, but it will not be in the image");
    expect(found[1]!.message).toContain(
      "Copy it to strategy.js in the folder where the Dockerfile copies bot.js.",
    );
  });

  it.each([
    "COPY package.json *.js ./\nCOPY data ./data",
    "COPY package.json *.js ./\nCOPY data/*.js data/",
    "COPY . .",
  ])("passes with %j", async (copy) => {
    const dir = await project('import "./strategy.js";', template);
    edit(dir, "Dockerfile", COPY, copy);
    expect(await check(dir)).toMatchObject([PASS]);
  });
});

describe("the imports", () => {
  it.each([
    'import "./strategy.js";',
    'import{odds}from"./strategy.js";',
    'import {\n  odds, // the odds\n} from "./strategy.js";',
    'export * from "./strategy.js";',
    'import path from "node:path"; import * as s from "./strategy.js?v=1";',
    'const s = await import("./strategy.js");',
    '// ranges/*.json\nimport "./strategy.js";\n/* c */',
    'const g = "x/*", q = /[/*"]/;\nimport "./strategy.js"; /* c */',
  ])("%j is followed", async (head) => {
    expect((await check(await project(head))).map((r) => r.severity)).toEqual(["fail", "fail"]);
  });

  it.each([
    '// import "./strategy.js";',
    '/*\nimport "./strategy.js";\n*/',
    'export const FILE = "./strategy.js";',
    'const file = "./strategy.js"; if (!file) await import(file);',
    "const s = `\nimport './strategy.js';\n`;",
    `const s = 'x; import "./strategy.js"; import("./strategy.js")';`,
    'import "./node_modules/x/index.js";',
  ])("%j is not an import that can be judged", async (head) => {
    expect(await check(await project(head))).toMatchObject([PASS]);
  });

  it("import() in a file that catches errors only warns", async () => {
    const dir = await project('try { await import("./strategy.js"); } catch {}');
    expect((await check(dir)).map((r) => r.severity)).toEqual(["warn", "warn"]);
    edit(dir, "bot.js", /^/, 'import "./strategy.js";\n');
    expect((await check(dir)).map((r) => r.severity)).toEqual(["fail", "fail"]);
  });
});

describe("the Dockerfile", () => {
  const HEREDOCS =
    'COPY <<EOF strategy.js\nimport "./data/odds.js";\nFROM here\nEOF\nRUN <<"END"\necho x > data/odds.js\nEND\n';
  const TAKEN = "COPY --from=b /gen/strategy.js ./\nCOPY --from=b /gen/*.js ./data/\n";
  const NPM = "FROM node:22 AS b\nWORKDIR /app\nCOPY . .\nRUN npm install\nFROM node:22\nWORKDIR /app\n";
  const START = 'CMD ["node", "bot.js"]\n';

  it.each([
    ["the .dockerignore", "FROM node:22\nCOPY . .\n", "the .dockerignore leaves it out", "data/\nstrategy.js"],
    ["one stage", "FROM node:22\nCOPY bot.js ./\n", "does not copy it", ""],
    ["a build stage only", "FROM node:22 AS b\nCOPY . .\nFROM node:22\nCOPY bot.js ./\n", "into a build stage", ""],
    ["two stages, npm", `${NPM}COPY --from=b /app/node_modules ./node_modules\nCOPY package.json bot.js ./\n`, "into a build stage", ""],
    ["a [...] pattern in the .dockerignore", "FROM node:22\nCOPY . .\n", "the .dockerignore leaves it out", "[ds]*"],
    ["another folder", "FROM node:22\nCOPY bot.js ./\nCOPY strategy.js data ./elsewhere/\n", "not to strategy.js as seen from bot.js", ""],
  ])("leaves the file out: %s", async (_what, dockerfile, reason, ignore) => {
    const dir = await project('import "./strategy.js";');
    writeFileSync(path.join(dir, "Dockerfile"), dockerfile + START);
    writeFileSync(path.join(dir, ".dockerignore"), ignore);
    const found = await check(dir);
    expect(found.map((r) => r.severity)).toEqual(["fail", "fail"]);
    expect(found[1]!.message).toContain(reason);
  });

  it("COPY of a folder copies what is in it", async () => {
    const dir = await project('import "./strategy.js";');
    edit(dir, "Dockerfile", COPY, "COPY package.json *.js data ./");
    const found = await check(dir);
    expect(found.map((r) => r.severity)).toEqual(["fail"]);
    expect(found[0]!.message).toContain("copies it, but not to data/odds.js as seen from bot.js");
  });

  it.each(["*.js", "[a-c]ot.js"])("a .dockerignore with %j leaves the bot itself out", async (line) => {
    const dir = await project("");
    writeFileSync(path.join(dir, ".dockerignore"), line);
    const found = await check(dir);
    expect(found.map((r) => r.severity)).toEqual(["fail"]);
    expect(found[0]!.message).toContain("bot.js will not be in the image: the .dockerignore leaves it out");
    writeFileSync(path.join(dir, "bot.ts"), ""); // the image may compile it
    expect(await check(dir)).toMatchObject([PASS]);
  });

  it.each([
    ["quoted names", 'FROM node:22\nCOPY "bot.js" "strategy.js" ./\nCOPY data \'data\'\n', 1],
    ["a [...] pattern", "FROM node:22\nCOPY [a-z]*.js ./\nCOPY data data\n", 1],
    ["heredocs", `FROM node:22\nCOPY bot.js ./\n${HEREDOCS}`, 1],
    ["a RUN step that writes them", "FROM node:22\nCOPY bot.js ./\nRUN bun gen.js > strategy.js\n", 1],
    ["another stage that made them", `FROM node:22 AS b\nRUN x\nFROM node:22\nWORKDIR /app\nCOPY bot.js ./\n${TAKEN}`, 1],
    ["a folder of another stage", "FROM node:22 AS b\nCOPY . .\nFROM node:22\nWORKDIR /app\nCOPY bot.js ./\nCOPY --from=b /out/ ./\n", 1],
    ["one place, written in two ways", "FROM node:22\nWORKDIR /app\nCOPY bot.js .\nCOPY strategy.js /app/\nCOPY data /app/data/\n", 1],
    ["a destination in a variable", "FROM node:22\nCOPY bot.js ./\nCOPY strategy.js data $DIR/\n", 1],
    ["a folder that ends up as the entry's", "FROM node:22 AS b\nCOPY bot.js /src/\nFROM node:22\nCOPY --from=b /src /app\nCOPY . /app\n", 1],
    ["a bundler", "FROM node:22 AS b\nCOPY . .\nRUN npx esbuild --bundle bot.js\nFROM node:22\nCOPY --from=b /out/bot.js ./\n", 1],
    ["a build argument", "FROM node:22\nARG SRC\nCOPY $SRC ./\n", 1],
    ["no COPY of the bot at all", "FROM node:22\nRUN git clone https://example.com/bot .\n", 0],
  ])("is not a failure: %s", async (_what, dockerfile, lines) => {
    const dir = await project('import "./strategy.js";');
    writeFileSync(path.join(dir, "Dockerfile"), dockerfile + START);
    expect(await check(dir)).toMatchObject(Array(lines).fill(PASS));
  });
});
