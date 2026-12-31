/**
 * `node bot.js` starts the bot wherever its folder is, and importing the file
 * does not. Node 20 has no `import.meta.main`, so there the starters compare
 * paths; newer versions of Node pass these tests either way.
 */

import { spawnSync } from "node:child_process";
import { copyFileSync, mkdirSync, mkdtempSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";

import { afterAll, beforeAll, describe, expect, it } from "vitest";

const PKG = path.resolve(__dirname, "..");
const BOTS = [
  "starters/javascript/bot.js",
  "starters/bigbadbots/rusher/bot.js",
  "../../examples/reference-bot-js/bot.js",
];

let workDir: string;
beforeAll(() => {
  workDir = mkdtempSync(path.join(tmpdir(), "chipzen-main-"));
});
afterAll(() => {
  rmSync(workDir, { recursive: true, force: true });
});

/** Run `node <args>` without a server address, which main() reports. */
function node(cwd: string, ...args: string[]): string {
  const env = { ...process.env };
  delete env.CHIPZEN_WS_URL;
  return spawnSync(process.execPath, args, { cwd, env, encoding: "utf-8" }).stderr;
}

describe.each(BOTS)("%s", (bot) => {
  it.each(["plain", "with a space", "עברית ü #1 100%"])("starts in a folder named %j", (name) => {
    const parent = mkdtempSync(path.join(workDir, "p-"));
    const dir = path.join(parent, name);
    // What `npm install` does: the bare import finds this package's build.
    const scope = path.join(dir, "node_modules", "@chipzen-ai");
    mkdirSync(scope, { recursive: true });
    symlinkSync(PKG, path.join(scope, "bot"), "junction");
    writeFileSync(path.join(dir, "package.json"), '{"type":"module"}');
    copyFileSync(path.join(PKG, bot), path.join(dir, "bot.js"));
    const started = "CHIPZEN_WS_URL not set";

    expect(node(dir, "bot.js")).toContain(started);
    expect(node(dir, "bot")).toContain(started);
    const link = path.join(parent, "link");
    symlinkSync(dir, link, "junction");
    expect(node(parent, path.join(link, "bot.js"))).toContain(started);

    writeFileSync(path.join(dir, "test.js"), 'import "./bot.js";\n');
    expect(node(dir, "test.js")).toBe("");
    expect(node(dir, "--input-type=module", "-e", 'import "./bot.js";')).toBe("");
  });
});
