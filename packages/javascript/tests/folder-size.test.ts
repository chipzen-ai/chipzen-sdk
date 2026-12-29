/**
 * The `size` check of `validate`: what of the bot folder counts.
 *
 * `packages/common/folder_size_cases.json` holds the cases, which the Python and
 * Rust tests read too.
 */

import fs from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";

import { afterEach, beforeEach, describe, expect, it } from "vitest";

import { archivesNote, folderSize } from "../src/folder_size.js";
import { validateBot } from "../src/validate.js";

interface Case {
  name: string;
  dockerfile?: string;
  dockerignore?: string;
  files: string[];
  links?: Record<string, string>;
  counted: string[];
  not_counted?: string[];
}

const { cases } = JSON.parse(
  fs.readFileSync(path.resolve(__dirname, "../../common/folder_size_cases.json"), "utf-8"),
) as { cases: Case[] };

let above: string;
let bot: string;

beforeEach(() => {
  above = fs.mkdtempSync(path.join(tmpdir(), "chipzen-size-"));
  bot = path.join(above, "bot");
  fs.mkdirSync(bot);
  // A link that leads out of the bot folder must not count this one.
  fs.writeFileSync(path.join(above, "outside.bin"), Buffer.alloc(100_000));
});

afterEach(() => fs.rmSync(above, { recursive: true, force: true }));

function write(name: string, data: string | Buffer): void {
  fs.mkdirSync(path.dirname(path.join(bot, name)), { recursive: true });
  fs.writeFileSync(path.join(bot, name), data);
}

/** 300 MB, of which the disk holds nothing. */
function big(name: string): void {
  write(name, "");
  fs.truncateSync(path.join(bot, name), 300 * 1024 * 1024);
}

async function sizeResult(): Promise<{ severity: string; message: string }> {
  return (await validateBot(bot)).find((result) => result.name === "size")!;
}

describe("what the size check counts", () => {
  it.each(cases)("$name", async (c) => {
    const texts = { Dockerfile: c.dockerfile, ".dockerignore": c.dockerignore };
    let expected = 0;
    for (const [name, text] of Object.entries(texts)) {
      if (text === undefined) continue;
      write(name, text);
      if (c.counted.includes(name)) expected += Buffer.byteLength(text);
    }
    c.files.forEach((name, number) => {
      write(name, Buffer.alloc(2 ** number));
      if (c.counted.includes(name)) expected += 2 ** number;
    });
    for (const [name, target] of Object.entries(c.links ?? {})) {
      fs.symlinkSync(target, path.join(bot, name));
    }
    expect(await folderSize(bot)).toEqual({ total: expected, archives: c.not_counted ?? [] });
  });

  it("leaves out node_modules, unless the Dockerfile copies it", async () => {
    write("node_modules/ws/index.js", "12345");
    expect((await folderSize(bot)).total).toBe(0);
    const dockerfile = "FROM x\nCOPY node_modules ./node_modules\n";
    write("Dockerfile", dockerfile);
    expect((await folderSize(bot)).total).toBe(5 + dockerfile.length);
  });

  it("passes a bot beside its finished upload", async () => {
    write("bot.js", "// a bot\n");
    big("my-bot.tar.gz");
    const { severity, message } = await sizeResult();
    expect(severity).toBe("pass");
    expect(message).toContain("Not counted: my-bot.tar.gz (");
  });

  it("fails a big weights file until .dockerignore has it", async () => {
    write("bot.js", "// a bot\n");
    big("weights.bin");
    const { severity, message } = await sizeResult();
    expect(severity).toBe("fail");
    expect(message).toContain("300.0 MB");
    expect(message).toContain(".dockerignore");
    write(".dockerignore", "*.bin\n");
    expect((await sizeResult()).severity).toBe("pass");
  });

  it("names three archives", () => {
    expect(archivesNote([])).toBe("");
    const names = ["a.zip", "b.zip", "c.zip", "d.zip", "e.zip"];
    expect(archivesNote(names)).toContain("a.zip, b.zip, c.zip and 2 more (");
  });
});
