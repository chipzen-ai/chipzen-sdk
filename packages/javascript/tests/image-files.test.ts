/**
 * `validate` warns when the image seems to lack a local file the bot imports: the
 * `image_files` check. It never fails a bot.
 */

import { mkdirSync, mkdtempSync, readFileSync, renameSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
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
/** The one warning, about the imports of `project()`. */
const WARNING = {
  severity: "warn",
  message: expect.stringMatching(/^The bot imports strategy\.js, data\/odds\.js, but .*--package-check$/),
};

describe.each(["javascript", "bigbadbots"])("the %s starter", (template) => {
  it("warns once, and says which files are missing", async () => {
    const dir = await project('import { odds } from "./strategy.js";', template);
    expect(await check(dir)).toMatchObject([WARNING]);
    edit(dir, "Dockerfile", COPY, "COPY package.json *.js ./");
    const [found, ...others] = await check(dir);
    expect(others).toEqual([]);
    expect(found!.message).toBe(
      "strategy.js imports data/odds.js, but the Dockerfile does not seem to copy it into the image. " +
        "Without it the bot can stop after the upload with ERR_MODULE_NOT_FOUND. " +
        "This may be a false alarm, if your image gets it another way. " +
        "Likely fix: add it to the COPY line that has the bot. " +
        "To be sure, run (needs Docker): chipzen-sdk validate . --package-check",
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
    '// ranges/*.json\nimport "./strategy.js";\n/* c */',
    'const f = (s) => /`/.test(s);\nimport "./strategy.js"; // `',
    'const g = "x/*", q = /[/*"]/;\nimport "./strategy.js"; /* c */',
  ])("%j is followed", async (head) => {
    expect(await check(await project(head))).toMatchObject([WARNING]);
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

  it.each([
    ["a string", '"', "a"],
    ["a string of escapes", "'", "\\x41"],
    ["a template", "`", "a\n"],
    ["a template of escapes", "`", "\\\\"],
  ])("are found after %s of 20 MB", { timeout: 60_000 }, async (_what, quote, part) => {
    const big = `const DATA = ${quote}${part.repeat(20_000_000 / part.length)}${quote};\n`;
    // Read but never loaded: loading files this big takes more memory than CI has.
    const dir = await project('if (process.env.X) await import("./strategy.js");');
    writeFileSync(path.join(dir, "strategy.js"), `${big}import "./data/odds.js";\n`);
    expect(await check(dir)).toMatchObject([WARNING]);
  });

  it("import() with a plain string is followed too", async () => {
    const dir = await project('if (process.env.X) await import("./strategy.js");');
    expect(await check(dir)).toMatchObject([WARNING]);
  });

  it("many files give one warning, which names three", async () => {
    const names = [1, 2, 3, 4, 5, 6, 7, 8].map((n) => `part${n}.js`);
    const dir = await project(names.map((name) => `import "./${name}";`).join("\n"));
    for (const name of names) writeFileSync(path.join(dir, name), "");
    const found = await check(dir);
    expect(found).toHaveLength(1);
    expect(found[0]!.message).toContain("The bot imports part1.js, part2.js, part3.js and 5 more, but");
    expect(found[0]!.message).not.toContain("part4.js");
  });
});

describe("the Dockerfile", () => {
  const HEREDOCS =
    'COPY <<EOF strategy.js\nimport "./data/odds.js";\nFROM here\nEOF\nRUN <<"END"\necho x > data/odds.js\nEND\n';
  const TAKEN = "COPY --from=b /gen/strategy.js ./\nCOPY --from=b /gen/*.js ./data/\n";
  const NPM = "FROM node:22 AS b\nWORKDIR /app\nCOPY . .\nRUN npm install\nFROM node:22\nWORKDIR /app\n";
  const START = 'CMD ["node", "bot.js"]\n';

  it.each([
    ["the .dockerignore", "FROM node:22\nCOPY . .\n", "the .dockerignore seems to leave them out", "data/\nstrategy.js"],
    ["one stage", "FROM node:22\nCOPY bot.js ./\n", "does not seem to copy them", ""],
    ["a build stage only", "FROM node:22 AS b\nCOPY . .\nFROM node:22\nCOPY bot.js ./\n", "only into a build stage", ""],
    ["two stages, npm", `${NPM}COPY --from=b /app/node_modules ./node_modules\nCOPY package.json bot.js ./\n`, "only into a build stage", ""],
    ["a [...] pattern in the .dockerignore", "FROM node:22\nCOPY . .\n", "the .dockerignore seems to leave them out", "[ds]*"],
    ["another folder", "FROM node:22\nCOPY bot.js ./\nCOPY strategy.js data ./elsewhere/\n", "to another place", ""],
    ["two ways", "FROM node:22\nCOPY bot.js data ./\n", "the image does not seem to get them", "strategy.js"],
    ["steps that make no file", "FROM node:22\nCOPY bot.js ./\nRUN npm ci && chown -R node:node .\n", "not seem to copy them", ""],
  ])("seems to leave the files out: %s", async (_what, dockerfile, reason, ignore) => {
    const dir = await project('import "./strategy.js";');
    writeFileSync(path.join(dir, "Dockerfile"), dockerfile + START);
    writeFileSync(path.join(dir, ".dockerignore"), ignore);
    const found = await check(dir);
    expect(found).toMatchObject([WARNING]);
    expect(found[0]!.message).toContain(reason);
  });

  it("Dockerfile.dockerignore replaces the .dockerignore", async () => {
    const dir = await project('import "./strategy.js";');
    writeFileSync(path.join(dir, "Dockerfile"), `FROM node:22\nCOPY . .\n${START}`);
    writeFileSync(path.join(dir, ".dockerignore"), "strategy.js");
    writeFileSync(path.join(dir, "Dockerfile.dockerignore"), "");
    expect(await check(dir)).toMatchObject([PASS]);
    writeFileSync(path.join(dir, "Dockerfile.dockerignore"), "strategy.js");
    expect((await check(dir))[0]!.message).toContain("bot.js imports strategy.js, but the .dockerignore");
  });

  it.each(["*.js", "[a-c]ot.js"])("a .dockerignore with %j leaves the bot itself out", async (line) => {
    const dir = await project("");
    writeFileSync(path.join(dir, ".dockerignore"), line);
    const found = await check(dir);
    expect(found.map((r) => r.severity)).toEqual(["warn"]);
    expect(found[0]!.message).toContain("The bot starts from bot.js, but the .dockerignore seems to leave it out");
  });

  it.each([
    ["npm ci && npm run build", "pass"],
    ["npx tsc", "pass"],
    ["bun run build", "pass"],
    ["make tables", "pass"],
    ["NODE_ENV=production node gen.js", "pass"],
    ['["node", "gen.js"]', "pass"],
    ['["mv", "out", "data"]', "pass"],
    ["--mount=type=bind,source=.,target=/src cp /src/*.js .", "pass"],
    ["if true; then cp -r out data; fi", "warn"],
    ["bun build --compile bot.ts --outfile=bot", "warn"],
  ])("RUN %s: %s", async (run, severity) => {
    const dir = await project('import "./strategy.js";');
    writeFileSync(path.join(dir, "Dockerfile"), `FROM node:22\nCOPY bot.js ./\nRUN ${run}\n${START}`);
    expect((await check(dir)).map((r) => r.severity)).toEqual([severity]);
  });

  // Bots that work, from ordinary to rare. A warning is allowed for some, a failure for none.
  it.each([
    ["quoted names", 'FROM node:22\nCOPY "bot.js" "strategy.js" ./\nCOPY data \'data\'\n', "pass"],
    ["a [...] pattern", "FROM node:22\nCOPY [a-z]*.js ./\nCOPY data data\n", "pass"],
    ["heredocs", `FROM node:22\nCOPY bot.js ./\n${HEREDOCS}`, "warn"],
    ["a RUN step that writes them", "FROM node:22\nCOPY bot.js ./\nRUN bun gen.js > strategy.js\n", "pass"],
    ["another stage that made them", `FROM node:22 AS b\nRUN true\nFROM node:22\nWORKDIR /app\nCOPY bot.js ./\n${TAKEN}`, "warn"],
    ["a folder of another stage", "FROM node:22 AS b\nCOPY . .\nRUN npx tsc\nFROM node:22\nWORKDIR /app\nCOPY bot.js ./\nCOPY --from=b /out/ ./\n", "pass"],
    ["one place, written in two ways", "FROM node:22\nWORKDIR /app\nCOPY bot.js .\nCOPY strategy.js /app/\nCOPY data /app/data/\n", "pass"],
    ["a destination in a variable", "FROM node:22\nCOPY bot.js ./\nCOPY strategy.js data $DIR/\n", "warn"],
    ["a folder that ends up as the entry's", "FROM node:22 AS b\nCOPY bot.js /src/\nFROM node:22\nCOPY --from=b /src /app\nCOPY . /app\n", "pass"],
    ["a folder of another stage with a dot in its name", "FROM node:22 AS b\nCOPY . .\nRUN npx tsc\nFROM node:22\nCOPY --from=b /my.app /my.app\nCOPY bot.js /my.app/\n", "pass"],
    ["a bundler", "FROM node:22 AS b\nCOPY . .\nRUN npx esbuild --bundle bot.js\nFROM node:22\nCOPY --from=b /out/bot.js ./\n", "pass"],
    ["a build argument", "FROM node:22\nARG SRC\nCOPY $SRC ./\n", "warn"],
    ["no COPY of the bot at all", "FROM node:22\nRUN git clone https://example.com/bot .\n", "pass"],
    ["a WORKDIR in a variable", "FROM node:22\nWORKDIR ${APP}\nCOPY bot.js strategy.js ./\nCOPY data $APP/data\n", "pass"],
    ["a base image of their own", "FROM example.com/me/bots:1\nCOPY bot.js ./\n", "warn"],
    ["files under another name", "FROM node:22\nCOPY bot.js ./\nCOPY prod/strategy.prod.js ./strategy.js\nCOPY data.prod ./data\n", "pass"],
    ["a folder with the files inside", "FROM node:22\nCOPY bot.js ./\nCOPY prod/ ./\n", "pass"],
    ["files another stage has under another name", "FROM node:22 AS b\nRUN x\nFROM node:22\nCOPY bot.js ./\nCOPY --from=b /b/s.min.js ./strategy.js\nCOPY --from=b /b/o.min.js data/odds.js\n", "pass"],
    ["a folder that the first stage has", "FROM node:22 AS b\nWORKDIR /app\nCOPY . .\nRUN npm ci\nFROM node:22\nWORKDIR /app\nCOPY package.json bot.js strategy.js ./\nCOPY --from=b /app/data ./data\n", "pass"],
    ["RUN steps after they are copied", "FROM node:22\nCOPY . .\nRUN npm ci && npm run build\n", "pass"],
    ["a name with a space, JSON", 'FROM node:22\nCOPY ["bot.js", "strategy.js", "my file.js", "./"]\nCOPY data data\n', "pass"],
    ["a name split over two lines", "FROM node:22\nCOPY bot.js s\\\ntrategy.js ./\nCOPY data data\n", "pass"],
    ["the escape directive", "# escape=`\nFROM node:22\nCOPY bot.js `\n  strategy.js ./\nCOPY data data\n", "warn"],
    ["a script that runs beside another", "FROM node:22\nCOPY bot.js ./\nRUN sleep 1 & node gen.js\n", "warn"],
    ["ADD of a repository", "FROM node:22\nCOPY bot.js ./\nADD git@example.com:me/bot.git ./\n", "warn"],
    ["ADD of an archive", "FROM node:22\nCOPY bot.js ./\nADD rest.txz ./\n", "warn"],
    ["ONBUILD", "FROM node:22 AS base\nONBUILD COPY . .\nFROM base\nCOPY bot.js ./\n", "warn"],
    ["a start script", 'FROM node:22\nCOPY bot.js start.sh ./\nENTRYPOINT ["./start.sh"]\n', "warn"],
    ["install scripts", "FROM node:22\nCOPY package.json bot.js gen.js ./\nRUN npm ci\n", "warn"],
    ["a bundle made at home", "FROM node:22\nCOPY package.json dist/bot.js ./\n", "warn"],
    ["a production version with fewer imports", "FROM node:22\nCOPY prod/bot.js ./bot.js\n", "warn"],
    ["a build from the parent folder", "FROM node:22\nCOPY bots/one/ ./\n", "warn"],
  ])("does not refuse a working bot: %s", async (_what, dockerfile, severity) => {
    const dir = await project('import "./strategy.js";');
    const others = ["prod/strategy.prod.js", "prod/strategy.js", "prod/data/odds.js", "data.prod/odds.js"];
    for (const file of [...others, "prod/bot.js", "dist/bot.js"]) {
      mkdirSync(path.dirname(path.join(dir, file)), { recursive: true });
      writeFileSync(path.join(dir, file), "");
    }
    writeFileSync(path.join(dir, "Dockerfile"), dockerfile + START);
    expect((await check(dir)).map((r) => r.severity)).toEqual([severity]);
  });

  it("does not refuse a bot with optional files", async () => {
    const dir = await project(
      'import fs from "node:fs";\nconst extra = new URL("./strategy.js", import.meta.url);\n' +
        'if (fs.existsSync(extra)) { await import("./strategy.js"); fs.readFileSync(extra); }',
    );
    const results = (await validateBot(dir)).filter((r) => r.severity !== "pass");
    expect(results.filter((r) => r.severity === "fail")).toEqual([]);
    expect(results.map((r) => r.name)).toContain("image_files");
  });

  it("a linked folder is copied", async () => {
    const dir = await project('import "./strategy.js";');
    writeFileSync(path.join(dir, "Dockerfile"), `FROM node:22\nCOPY . .\n${START}`);
    renameSync(path.join(dir, "data"), path.join(dir, "v2"));
    symlinkSync(path.join(dir, "v2"), path.join(dir, "data"), "junction");
    expect(await check(dir)).toMatchObject([PASS]);
  });
});
