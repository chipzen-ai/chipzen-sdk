import { promises as fs } from "node:fs";
import { mkdirSync, mkdtempSync, readFileSync, readdirSync, rmSync, symlinkSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";

import { afterAll, beforeAll, describe, expect, it, vi } from "vitest";

import {
  STARTER_FILES,
  STARTER_GITIGNORE,
  TEMPLATES,
  scaffoldBot,
  starterDir,
  withProjectName,
} from "../src/scaffold.js";
import { main } from "../src/cli.js";
import { validateBot } from "../src/validate.js";

const PKG = path.resolve(__dirname, "..");
const STARTER = path.join(PKG, "starters", "javascript");

let workDir: string;

beforeAll(() => {
  workDir = mkdtempSync(path.join(tmpdir(), "chipzen-scaffold-"));
});

afterAll(() => {
  rmSync(workDir, { recursive: true, force: true });
});

describe("init writes the starter, so the two cannot drift (#239, #260)", () => {
  it("reads the starter folder in the repo", () => {
    expect(path.resolve(starterDir())).toBe(STARTER);
  });

  it("the starter folder holds exactly STARTER_FILES plus .gitignore", () => {
    const onDisk = readdirSync(STARTER).filter((n) => n !== "node_modules").sort();
    expect(onDisk).toEqual([...STARTER_FILES, ".gitignore"].sort());
  });

  it("the npm package ships every starter file init reads", () => {
    const pkg = JSON.parse(readFileSync(path.join(PKG, "package.json"), "utf-8"));
    for (const file of STARTER_FILES) {
      expect(pkg.files).toContain(`starters/javascript/${file}`);
    }
  });

  it("STARTER_GITIGNORE is the starter's .gitignore (npm never packs that file)", () => {
    expect(readFileSync(path.join(STARTER, ".gitignore"), "utf-8").replace(/\r\n/g, "\n")).toBe(
      STARTER_GITIGNORE,
    );
  });

  it("every file is byte-identical to the starter, except the name in package.json", async () => {
    const projectDir = await scaffoldBot("drift_bot", { parentDir: workDir });
    expect(readdirSync(projectDir).sort()).toEqual([...STARTER_FILES, ".gitignore"].sort());
    for (const file of STARTER_FILES) {
      const written = readFileSync(path.join(projectDir, file));
      const starter = readFileSync(path.join(STARTER, file));
      if (file === "package.json") {
        expect(written.toString("utf-8")).toBe(withProjectName(starter.toString("utf-8"), "drift_bot"));
      } else {
        expect(written.equals(starter), file).toBe(true);
      }
    }
  });

  it.each([...TEMPLATES.keys()])("%s: no old upload gets into the image", async (template) => {
    const projectDir = await scaffoldBot(`ignore_${template}`, { parentDir: workDir, template });
    const lines = readFileSync(path.join(projectDir, ".dockerignore"), "utf-8").split(/\r?\n/);
    expect(lines).toEqual(
      expect.arrayContaining([".git/", ".venv/", "*.tar", "*.tar.gz", "*.tgz", "*.zip"]),
    );
  });

  it("package.json keeps the starter's SDK pin and gets the project name", async () => {
    const projectDir = await scaffoldBot("gamma_bot", { parentDir: workDir });
    const pkg = JSON.parse(await fs.readFile(path.join(projectDir, "package.json"), "utf-8"));
    const starterPkg = JSON.parse(readFileSync(path.join(STARTER, "package.json"), "utf-8"));
    expect(pkg.name).toBe("gamma_bot");
    expect(pkg.dependencies["@chipzen-ai/bot"]).toBe(starterPkg.dependencies["@chipzen-ai/bot"]);
    // The pin #239 reported: ^0.2.0 only admits 0.2.x.
    expect(pkg.dependencies["@chipzen-ai/bot"]).not.toBe("^0.2.0");
    expect(pkg.type).toBe("module");
  });
});

describe("scaffoldBot", () => {
  it("creates the project directory under parentDir", async () => {
    const projectDir = await scaffoldBot("alpha_bot", { parentDir: workDir });
    expect(projectDir).toBe(path.join(workDir, "alpha_bot"));
    const stat = await fs.stat(projectDir);
    expect(stat.isDirectory()).toBe(true);
  });

  it("scaffolded bot.js exports a Bot subclass, a main() and the entry block", async () => {
    const projectDir = await scaffoldBot("delta_bot", { parentDir: workDir });
    const source = await fs.readFile(path.join(projectDir, "bot.js"), "utf-8");
    expect(source).toMatch(/import\s+\{[^}]*Bot[^}]*\}\s+from\s+["']@chipzen-ai\/bot["']/);
    expect(source).toMatch(/class\s+MyBot\s+extends\s+Bot\b/);
    expect(source).toMatch(/decide\s*\(/);
    expect(source).toMatch(/export\s+async\s+function\s+main\s*\(/);
    expect(source).toMatch(/if \(isProgram\) \{\s*await main\(\);/);
  });

  it("scaffolded Dockerfile is the IP-protected Bun-compile multi-stage build", async () => {
    const projectDir = await scaffoldBot("zeta_bot", { parentDir: workDir });
    const dockerfile = await fs.readFile(path.join(projectDir, "Dockerfile"), "utf-8");
    expect(dockerfile).toMatch(/FROM oven\/bun:1-debian AS builder/);
    expect(dockerfile).toMatch(/bun build --compile --minify --sourcemap=none/);
    expect(dockerfile).toMatch(/rm bot\.js/);
    expect(dockerfile).toMatch(/FROM debian:12-slim/);
    expect(dockerfile).toMatch(/COPY --from=builder --chmod=755 \/build\/bot \/bot\/bot/);
    // A chmod or chown of the binary in a later step stores it a second time.
    expect(dockerfile).not.toMatch(/chown -R|chmod \+x/);
  });

  it("the README has the current upload flow and decision clock", async () => {
    const projectDir = await scaffoldBot("readme_bot", { parentDir: workDir });
    const readme = await fs.readFile(path.join(projectDir, "README.md"), "utf-8");
    expect(readme).toContain("docker save my-bot:v1 | gzip > my-bot.tar.gz");
    expect(readme).toContain("5 seconds");
    expect(readme.toLowerCase()).not.toContain(".zip");
    expect(readme).not.toContain("](../");
  });

  it("init then validate passes every check up to the smoke test", async () => {
    // The scaffold imports @chipzen-ai/bot bare; in this workspace pnpm
    // self-resolves it, outside it `npm install` comes first. The static and
    // image checks must pass for a fresh project either way.
    const projectDir = await scaffoldBot("validate_bot", { parentDir: workDir });
    const results = await validateBot(projectDir);
    const byName = new Map(results.map((r) => [r.name, r.severity]));
    for (const name of [
      "size",
      "file_structure",
      "syntax",
      "imports",
      "bot_class",
      "decide_method",
      "dockerfile",
      "entry_main",
    ]) {
      expect(byName.get(name), name).toBe("pass");
    }
  });

  it("rejects invalid project names", async () => {
    await expect(scaffoldBot("has spaces", { parentDir: workDir })).rejects.toThrow(/Invalid/);
    await expect(scaffoldBot("with/slash", { parentDir: workDir })).rejects.toThrow(/Invalid/);
    await expect(scaffoldBot("", { parentDir: workDir })).rejects.toThrow(/Invalid/);
  });

  it("refuses to clobber an existing directory", async () => {
    await scaffoldBot("epsilon_bot", { parentDir: workDir });
    await expect(scaffoldBot("epsilon_bot", { parentDir: workDir })).rejects.toThrow(
      /already exists/,
    );
  });

  it("withProjectName changes only the name", () => {
    const original = '{\n  "name": "chipzen-starter-bot",\n  "version": "0.2.0"\n}\n';
    expect(withProjectName(original, "my-bot")).toBe(
      '{\n  "name": "my-bot",\n  "version": "0.2.0"\n}\n',
    );
    expect(() => withProjectName("{}", "x")).toThrow(/no "name"/);
  });
});

describe("init --template bigbadbots writes the Rusher starter", () => {
  const RUSHER = path.join(PKG, "starters", "bigbadbots", "rusher");
  const files = TEMPLATES.get("bigbadbots")?.files ?? [];
  const create = (name: string): Promise<string> =>
    scaffoldBot(name, { parentDir: workDir, template: "bigbadbots" });

  it("the starter folder holds exactly the template's files plus .gitignore", () => {
    expect(path.resolve(starterDir("bigbadbots"))).toBe(RUSHER);
    const onDisk = readdirSync(RUSHER).filter((n) => n !== "node_modules").sort();
    expect(onDisk).toEqual([...files, ".gitignore"].sort());
    expect(readFileSync(path.join(RUSHER, ".gitignore"), "utf-8").replace(/\r\n/g, "\n")).toBe(
      STARTER_GITIGNORE,
    );
  });

  it("the npm package ships every file init reads", () => {
    const pkg = JSON.parse(readFileSync(path.join(PKG, "package.json"), "utf-8"));
    expect(files).toContain("log_cap.py");
    for (const file of files) {
      expect(pkg.files).toContain(`starters/bigbadbots/rusher/${file}`);
    }
  });

  it("every file is byte-identical to the starter, except the name in package.json", async () => {
    const projectDir = await create("bbb_same");
    expect(readdirSync(projectDir).sort()).toEqual([...files, ".gitignore"].sort());
    for (const file of files) {
      const written = readFileSync(path.join(projectDir, file), "utf-8");
      const starter = readFileSync(path.join(RUSHER, file), "utf-8");
      expect(written, file).toBe(
        file === "package.json" ? withProjectName(starter, "bbb_same") : starter,
      );
    }
  });

  it("passes validate with no failure and no warning", async () => {
    const projectDir = await create("bbb_valid");
    // What `npm install` does: the bare import finds this package's build.
    const scope = path.join(projectDir, "node_modules", "@chipzen-ai");
    mkdirSync(scope, { recursive: true });
    symlinkSync(PKG, path.join(scope, "bot"), "junction");
    const results = await validateBot(projectDir);
    expect(results.filter((r) => r.severity !== "pass")).toEqual([]);
    const names = results.map((r) => r.name);
    expect(names).toContain("bigbadbots_act");
    expect(names).toContain("bigbadbots_dockerfile");
  });

  it("the image starts through the log-cap wrapper", async () => {
    const projectDir = await create("bbb_log_cap");
    const lines = readFileSync(path.join(projectDir, "Dockerfile"), "utf-8").split(/\r?\n/);
    expect(lines.filter((line) => line.startsWith("ENTRYPOINT"))).toEqual([
      'ENTRYPOINT ["python3", "-I", "-S", "-u", "/opt/chipzen/log_cap.py", "--"]',
    ]);
    expect(lines).toContain("COPY log_cap.py /opt/chipzen/log_cap.py");
    const reference = readFileSync(path.join(PKG, "..", "common", "log_cap.py"));
    expect(readFileSync(path.join(projectDir, "log_cap.py")).equals(reference)).toBe(true);
  });

  it("the closing text and the README are true for the game", async () => {
    const lines: string[] = [];
    const log = vi.spyOn(console, "log").mockImplementation((line: string) => {
      lines.push(line);
    });
    try {
      await main(["init", "bbb_cli", "--dir", workDir, "--template", "bigbadbots"]);
    } finally {
      log.mockRestore();
    }
    const out = lines.join("\n");
    expect(out).toContain("act()");
    expect(out).not.toContain("decide()");
    expect(out).toContain("Remote play is not open for Big Bad Bots yet");
    expect(out).not.toMatch(/run-external|chipzen\.toml/);
    const readme = readFileSync(path.join(workDir, "bbb_cli", "README.md"), "utf-8");
    expect(readme).toContain("Remote play is not open for Big Bad Bots yet");
    expect(readme).not.toContain("](../");
  });

  it("scaffoldBot refuses an unknown template and writes nothing", async () => {
    await expect(
      scaffoldBot("bbb_unknown", { parentDir: workDir, template: "go" }),
    ).rejects.toThrow(/unknown template "go"; expected one of: poker, bigbadbots/);
    expect(readdirSync(workDir)).not.toContain("bbb_unknown");
  });
});

describe("chipzen-sdk init", () => {
  it("--template poker writes the same project as no --template", async () => {
    const log = vi.spyOn(console, "log").mockImplementation(() => {});
    const projects: Map<string, string>[] = [];
    try {
      for (const [folder, extra] of [["default", []], ["named", ["--template", "poker"]]] as const) {
        const parent = path.join(workDir, `same-${folder}`);
        await main(["init", "my_bot", "--dir", parent, ...extra]);
        const dir = path.join(parent, "my_bot");
        projects.push(
          new Map(readdirSync(dir).map((f) => [f, readFileSync(path.join(dir, f), "latin1")])),
        );
      }
    } finally {
      log.mockRestore();
    }
    const library = await scaffoldBot("my_bot", {
      parentDir: path.join(workDir, "same-library"),
      template: "poker",
    });
    projects.push(
      new Map(readdirSync(library).map((f) => [f, readFileSync(path.join(library, f), "latin1")])),
    );
    expect([...projects[0]!.keys()].sort()).toEqual([...STARTER_FILES, ".gitignore"].sort());
    expect(projects[1]).toEqual(projects[0]);
    expect(projects[2]).toEqual(projects[0]);
  });

  it("--help lists the poker template", async () => {
    const log = vi.spyOn(console, "log").mockImplementation(() => {});
    try {
      await main(["init", "--help"]);
      expect(log.mock.calls.flat().join("\n")).toMatch(/^  poker +A poker bot \(the default\)$/m);
    } finally {
      log.mockRestore();
    }
  });

  it("prints both ways to play", async () => {
    const lines: string[] = [];
    const log = vi.spyOn(console, "log").mockImplementation((line: string) => {
      lines.push(line);
    });
    const parent = mkdtempSync(path.join(tmpdir(), "chipzen-init-"));
    try {
      await main(["init", "next_steps_bot", "--dir", parent]);
    } finally {
      log.mockRestore();
      rmSync(parent, { recursive: true, force: true });
    }
    const out = lines.join("\n");
    expect(out).toContain("docker build --platform linux/amd64 -t my-bot:v1 .");
    expect(out).toMatch(/PowerShell corrupts the archive\.\n  docker save my-bot:v1 \| gzip/);
    expect(out).toContain("npx chipzen-sdk run-external bot.js");
    expect(out).toContain("chipzen.toml");
    expect(out).toContain("[external_api]");
  });

  it.each([
    [["init", "x", "--template", "chess"], "chess and Fog of War bots are Python only"],
    [["init", "x", "--template", "chess-uci"], "--template chess-uci"],
    [["init", "x", "--template", "fogofwar"], "Python only"],
    [["init", "x", "--template", "go"], "one starter for poker (--template poker"],
    [["init", "x", "--nope"], "--nope"],
    [["validate", ".", "--nope"], "--nope"],
  ])("%j gives an error without a stack trace", async (args, text) => {
    const lines: string[] = [];
    const error = vi.spyOn(console, "error").mockImplementation((line: string) => {
      lines.push(line);
    });
    const exit = vi.spyOn(process, "exit").mockImplementation((code) => {
      throw new Error(`exit ${code}`);
    });
    try {
      await expect(main(args)).rejects.toThrow("exit 2");
    } finally {
      error.mockRestore();
      exit.mockRestore();
    }
    expect(lines[0]).toMatch(/^error: /);
    expect(lines.join("\n")).toContain(text);
    expect(lines.join("\n")).not.toContain("    at ");
  });
});
