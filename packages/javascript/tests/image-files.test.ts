/**
 * `validate` fails a bot that imports a local file the image will not have: the
 * `image_files` check.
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

describe.each(["javascript", "bigbadbots"])("the %s starter", (template) => {
  it("fails, and says which files are missing", async () => {
    const found = await check(await project('import { odds } from "./strategy.js";', template));
    expect(found.map((r) => r.severity)).toEqual(["fail", "fail"]);
    expect(found[0]!.message).toContain(
      "strategy.js imports data/odds.js, but it will not be in the image: the Dockerfile does not copy it",
    );
    expect(found[1]!.message).toContain("bot.js imports strategy.js, but it will not be in the image");
    expect(found[1]!.message).toContain("The image needs it at strategy.js in the folder of bot.js.");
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

  it.each([
    ["a string", '"', "a"],
    ["a string of escapes", "'", "\\x41"],
    ["a template", "`", "a\n"],
    ["a template of escapes", "`", "\\\\"],
  ])("are found after %s of 20 MB", { timeout: 60_000 }, async (_what, quote, part) => {
    const big = `const DATA = ${quote}${part.repeat(20_000_000 / part.length)}${quote};\n`;
    const dir = await project("");
    writeFileSync(path.join(dir, "strategy.js"), `${big}import "./data/odds.js";\n`);
    edit(dir, "bot.js", /^/, `${big}import "./strategy.js";\n`);
    expect((await check(dir)).map((r) => r.severity)).toEqual(["fail", "fail"]);
  });

  it("import() only warns: the bot may never get there", async () => {
    const dir = await project('if (process.env.X) await import("./strategy.js");');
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
  const BOTH = ["data/odds.js", "strategy.js"];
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

  it("Dockerfile.dockerignore replaces the .dockerignore", async () => {
    const dir = await project('import "./strategy.js";');
    writeFileSync(path.join(dir, "Dockerfile"), `FROM node:22\nCOPY . .\n${START}`);
    writeFileSync(path.join(dir, ".dockerignore"), "strategy.js");
    writeFileSync(path.join(dir, "Dockerfile.dockerignore"), "");
    expect((await check(dir)).map((r) => r.severity)).toEqual(["pass"]);
    writeFileSync(path.join(dir, "Dockerfile.dockerignore"), "strategy.js");
    expect((await check(dir)).map((r) => r.severity)).toEqual(["fail"]);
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
    expect(found[0]!.message).toContain("bot.js, but it will not be in the image: the .dockerignore leaves it out");
    writeFileSync(path.join(dir, "bot.ts"), ""); // the image may compile it
    expect((await check(dir)).map((r) => r.severity)).toEqual(["warn"]);
  });

  it.each([
    "npm ci && npm run build",
    "npx tsc",
    "bun run build",
    "make tables",
    "NODE_ENV=production node gen.js",
    "node --max-old-space-size=4096 gen.js",
    '["node", "gen.js"]',
    '["mv", "out", "data"]',
    "if true; then cp -r out data; fi",
    "install -m 644 out/strategy.js strategy.js",
    "bun build --compile bot.ts --outfile=bot",
    "--mount=type=bind,source=.,target=/src npm ci",
  ])("files that RUN %s may have made only warn", async (run) => {
    const dir = await project('import "./strategy.js";');
    writeFileSync(path.join(dir, ".dockerignore"), "*.js\ndata\n");
    const stage = `FROM node:22 AS b\nCOPY . .\nRUN ${run}\n`;
    writeFileSync(path.join(dir, "Dockerfile"), stage + START);
    const found = await check(dir);
    expect(found.map((r) => r.severity)).toEqual(["warn", "warn", "warn"]);
    expect(found[2]!.message).toContain(
      "bot.js imports strategy.js, and validate could not follow whether the image gets it",
    );
    expect(found[2]!.message).toContain("Check that the image has it at strategy.js in the folder of bot.js.");
    writeFileSync(path.join(dir, "Dockerfile"), `${stage}FROM node:22\nCOPY --from=b /app /app\n${START}`);
    expect((await check(dir)).map((r) => r.severity)).toEqual(["warn", "warn", "warn"]);
  });

  it.each([
    "npm ci --omit=dev && npm cache clean --force",
    "--mount=type=cache,target=/root/.npm NODE_ENV=production npm install",
    "apt-get update > /dev/null 2>&1 \\\n  && apt-get install -y curl \\\n  && rm -rf /var/lib/apt/lists/*",
    "mkdir -p /app; chown -R node:node /app; adduser -D bot",
  ])("RUN %s makes no file of the bot", async (run) => {
    const dir = await project('import "./strategy.js";');
    writeFileSync(path.join(dir, "Dockerfile"), `FROM node:22\nCOPY package.json bot.js ./\nRUN ${run}\n${START}`);
    expect((await check(dir)).map((r) => r.severity)).toEqual(["fail", "fail"]);
    // An install runs the bot's own scripts, and they can.
    writeFileSync(path.join(dir, "package.json"), '{"type":"module","scripts":{"postinstall":"node gen.js"}}');
    expect((await check(dir)).map((r) => r.severity)).toEqual(["warn", "warn"]);
  });

  // Working bots, in forms that validate need not understand: it may warn, not fail.
  it.each([
    ["a name with a space, JSON", 'COPY ["bot.js", "my strategy.js", "./"]\n'],
    ["a name with a space, quoted", 'COPY bot.js "my strategy.js" ./\n'],
    ["a name with a space, escaped", "COPY bot.js my\\ strategy.js ./\n"],
    ["a name split over two lines", "COPY bot.js s\\\ntrategy.js ./\nCOPY --link my*.js ./\n"],
    ["the escape directive", "COPY bot.js strategy.js `\n  my*.js ./\n", "# escape=`\n"],
    ["a heredoc named after the file", 'COPY bot.js my*.js ./\nCOPY <<strategy.js ./\nexport {};\nstrategy.js\n'],
    ["a script that runs beside another", "COPY bot.js ./\nRUN node gen.js & wait\n"],
    ["ADD of a repository", "COPY bot.js ./\nADD git@example.com:me/bot.git ./\n"],
    ["ADD of an archive", "COPY bot.js ./\nADD rest.txz ./\n"],
    ["ONBUILD", "FROM base\nCOPY bot.js ./\n", "FROM node:22 AS base\nONBUILD COPY *.js ./\n"],
    ["SHELL", 'SHELL ["./make-files"]\nCOPY bot.js ./\nRUN npm ci\n'],
    ["install scripts of another folder", "COPY bot.js ./\nCOPY tools tools\nRUN npm ci --prefix tools\n"],
    ["NODE_OPTIONS", "COPY bot.js ./\nENV NODE_OPTIONS=--import=./gen.js\n"],
  ])("a working bot does not fail: %s", async (_what, steps, before = "") => {
    const dir = await project('import "./strategy.js";\nimport "./my strategy.js";');
    writeFileSync(path.join(dir, "strategy.js"), "export {};\n");
    writeFileSync(path.join(dir, "my strategy.js"), "export {};\n");
    if (steps.includes("tools")) {
      mkdirSync(path.join(dir, "tools"));
      writeFileSync(path.join(dir, "tools", "package.json"), '{"scripts":{"prepublish":"node gen.js"}}');
    }
    const from = steps.startsWith("FROM") ? "" : "FROM node:22\n";
    writeFileSync(path.join(dir, "Dockerfile"), `${before}${from}${steps}${START}`);
    const found = await check(dir);
    expect(found.length).toBeGreaterThan(0);
    expect(found.filter((r) => r.severity === "fail")).toEqual([]);
  });

  it("a linked folder, or an exception that Docker cleans up, is not a failure", async () => {
    const dir = await project('import "./strategy.js";');
    writeFileSync(path.join(dir, "Dockerfile"), `FROM node:22\nCOPY . .\n${START}`);
    writeFileSync(path.join(dir, ".dockerignore"), "data\n!data/../data/odds.js\n");
    expect((await check(dir)).map((r) => r.severity)).toEqual(["warn"]);
    writeFileSync(path.join(dir, ".dockerignore"), "");
    renameSync(path.join(dir, "data"), path.join(dir, "v2"));
    symlinkSync(path.join(dir, "v2"), path.join(dir, "data"), "junction");
    expect(await check(dir)).toMatchObject([PASS]);
  });

  it.each([
    ['ENTRYPOINT ["./start.sh"]', "warn"],
    ['ENTRYPOINT ["./start"]\nCMD ["node", "bot.js"]', "warn"],
    ["CMD node gen.js && node bot.js", "warn"],
    ['CMD ["sh", "-c", "node bot.js"]', "warn"],
    ['CMD ["npm", "start"]', "warn"],
    ['CMD ["bun", "run", "start"]', "warn"],
    ['CMD ["bun", "run", "bot.js"]', "fail"],
    ['ENTRYPOINT ["dumb-init", "--"]\nCMD ["node", "--enable-source-maps", "/app/bot.js"]', "fail"],
    ["CMD node bot.js", "fail"],
  ])("with %s a missing file is a %s", async (start, severity) => {
    const dir = await project('import "./strategy.js";');
    writeFileSync(path.join(dir, "start"), "#!/bin/sh\n");
    const copy = "FROM node:22\nWORKDIR /app\nCOPY bot.js start ./\n";
    writeFileSync(path.join(dir, "Dockerfile"), `${copy}${start}\n`);
    expect((await check(dir)).map((r) => r.severity)).toEqual([severity, severity]);
  });

  it.each([
    ["quoted names", 'FROM node:22\nCOPY "bot.js" "strategy.js" ./\nCOPY data \'data\'\n', []],
    ["a [...] pattern", "FROM node:22\nCOPY [a-z]*.js ./\nCOPY data data\n", []],
    ["heredocs", `FROM node:22\nCOPY bot.js ./\n${HEREDOCS}`, ["data/odds.js"]],
    ["a RUN step that writes them", "FROM node:22\nCOPY bot.js ./\nRUN bun gen.js > strategy.js\n", BOTH],
    ["another stage that made them", `FROM node:22 AS b\nRUN true\nFROM node:22\nWORKDIR /app\nCOPY bot.js ./\n${TAKEN}`, ["data/odds.js"]],
    ["a folder of another stage", "FROM node:22 AS b\nCOPY . .\nRUN npx tsc\nFROM node:22\nWORKDIR /app\nCOPY bot.js ./\nCOPY --from=b /out/ ./\n", BOTH],
    ["one place, written in two ways", "FROM node:22\nWORKDIR /app\nCOPY bot.js .\nCOPY strategy.js /app/\nCOPY data /app/data/\n", []],
    ["a destination in a variable", "FROM node:22\nCOPY bot.js ./\nCOPY strategy.js data $DIR/\n", BOTH],
    ["a folder that ends up as the entry's", "FROM node:22 AS b\nCOPY bot.js /src/\nFROM node:22\nCOPY --from=b /src /app\nCOPY . /app\n", []],
    ["a folder of another stage with a dot in its name", "FROM node:22 AS b\nCOPY . .\nRUN npx tsc\nFROM node:22\nCOPY --from=b /my.app /my.app\nCOPY bot.js /my.app/\n", BOTH],
    ["a bundler", "FROM node:22 AS b\nCOPY . .\nRUN npx esbuild --bundle bot.js\nFROM node:22\nCOPY --from=b /out/bot.js ./\n", []],
    ["a build argument", "FROM node:22\nARG SRC\nCOPY $SRC ./\n", ["bot.js", ...BOTH]],
    ["no COPY of the bot at all", "FROM node:22\nRUN git clone https://example.com/bot .\n", ["bot.js", ...BOTH]],
    ["a WORKDIR in a variable", "FROM node:22\nWORKDIR ${APP}\nCOPY bot.js strategy.js ./\nCOPY data $APP/data\n", []],
    ["a base image of their own", "FROM example.com/me/bots:1\nCOPY bot.js ./\n", BOTH],
    ["files under another name", "FROM node:22\nCOPY bot.js ./\nCOPY prod/strategy.prod.js ./strategy.js\nCOPY data.prod ./data\n", []],
    ["a folder with the files inside", "FROM node:22\nCOPY bot.js ./\nCOPY prod/ ./\n", []],
    ["files another stage has under another name", "FROM node:22 AS b\nRUN x\nFROM node:22\nCOPY bot.js ./\nCOPY --from=b /b/s.min.js ./strategy.js\nCOPY --from=b /b/o.min.js data/odds.js\n", []],
    ["a folder that the first stage has", "FROM node:22 AS b\nWORKDIR /app\nCOPY . .\nRUN npm ci\nFROM node:22\nWORKDIR /app\nCOPY package.json bot.js strategy.js ./\nCOPY --from=b /app/data ./data\n", []],
    ["RUN steps after they are copied", "FROM node:22\nCOPY . .\nRUN npm ci && npm run build\n", []],
  ])("is not a failure: %s", async (_what, dockerfile, unsure) => {
    const dir = await project('import "./strategy.js";');
    for (const file of ["prod/strategy.prod.js", "prod/strategy.js", "prod/data/odds.js", "data.prod/odds.js"]) {
      mkdirSync(path.dirname(path.join(dir, file)), { recursive: true });
      writeFileSync(path.join(dir, file), "");
    }
    writeFileSync(path.join(dir, "Dockerfile"), dockerfile + START);
    const found = await check(dir);
    if (unsure.length === 0) return expect(found).toMatchObject([PASS]);
    expect(found.map((r) => r.severity)).toEqual(unsure.map(() => "warn"));
    unsure.forEach((file, n) => expect(found[n]!.message).toContain(` ${file}, and validate could not`));
  });
});
