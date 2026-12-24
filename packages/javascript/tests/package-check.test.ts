/**
 * The package check, the last step of `chipzen-sdk validate`.
 *
 * No Docker here: the Python package's `fake_docker.py` takes its place, and
 * runs the real message server and a small bot as plain processes. What the
 * server judges is tested in `packages/python/tests/test_package_check.py`.
 */

import { cpSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { createServer, type AddressInfo } from "node:net";
import { tmpdir } from "node:os";
import path from "node:path";
import { pathToFileURL } from "node:url";

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { main } from "../src/cli.js";
import {
  lastLine,
  packageCheck,
  type PackageCheckOptions,
  QUESTION,
  REPLACED,
  someoneThere,
} from "../src/package_check.js";
import { botGame, VALIDATE_GAMES } from "../src/validate.js";

const ROOT = path.resolve(__dirname, "..");
const PYTHON = path.resolve(ROOT, "..", "python");
const STARTER = path.join(ROOT, "starters", "javascript");
const FAKE = [
  process.platform === "win32" ? "python" : "python3",
  path.join(PYTHON, "tests", "fake_docker.py"),
];

// Each check starts about eight processes, which a busy machine does slowly.
vi.setConfig({ testTimeout: 30_000 });

let logDir: string;

beforeEach(async () => {
  const server = createServer();
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  vi.stubEnv("PKGCHECK_PORT", String((server.address() as AddressInfo).port));
  await new Promise((resolve) => server.close(resolve));
  logDir = mkdtempSync(path.join(tmpdir(), "chipzen-package-"));
  vi.stubEnv("FAKE_DOCKER_LOG", path.join(logDir, "log"));
  vi.spyOn(console, "log").mockImplementation(() => {});
});

afterEach(() => {
  vi.unstubAllEnvs();
  vi.restoreAllMocks();
  rmSync(logDir, { recursive: true, force: true });
});

const check = (options: PackageCheckOptions, game: (typeof VALIDATE_GAMES)[number] = "nlhe") =>
  packageCheck(STARTER, game, { docker: FAKE, ...options });

const dockerRuns = (): string[][] =>
  readFileSync(path.join(logDir, "log"), "utf-8")
    .trim()
    .split("\n")
    .map((line) => JSON.parse(line));

const neverAsk = async (): Promise<string> => {
  throw new Error("asked");
};

describe("whether it runs", () => {
  it.each(["", "y", " YES "])("answer %j runs it", async (answer) => {
    const ask = vi.fn(async () => answer);
    expect(await check({ ask })).toMatchObject({ status: "pass" });
    expect(ask).toHaveBeenCalledWith(QUESTION);
  });

  it("no skips it", async () => {
    const outcome = await check({ ask: async () => "n" });
    expect(outcome.status).toBe("skip");
    expect(outcome.message).toContain("--package-check");
    expect(dockerRuns().map((command) => command[0])).toEqual(["version"]);
  });

  it("nobody to ask, or the input ending, skips it and names the flag", async () => {
    const skipped = { status: "skip", message: "nobody here to ask; --package-check runs it" };
    expect(await check({})).toEqual(skipped);
    expect(await check({ ask: async () => null })).toEqual(skipped);
  });

  it("the flags do not ask", async () => {
    expect((await check({ wanted: true, ask: neverAsk })).status).toBe("pass");
    expect((await check({ wanted: false, ask: neverAsk })).status).toBe("skip");
  });

  it("no Docker is a skip", async () => {
    expect(await check({ wanted: true, docker: ["no-such-docker-command"] })).toEqual({
      status: "skip",
      message: "it needs Docker, which is not installed",
    });
  });

  it.each(["stopped", "windows"])("Docker %s is a skip", async (mode) => {
    vi.stubEnv("FAKE_DOCKER", mode);
    const outcome = await check({ ask: neverAsk });
    expect(outcome.status).toBe("skip");
    expect(outcome.message).toContain("Docker is not running");
  });

  it("CI has nobody to ask", () => {
    vi.stubEnv("CI", "true");
    expect(someoneThere()).toBe(false);
  });
});

describe("what it finds", () => {
  it.each(VALIDATE_GAMES)("a good bot passes: %s", async (game) => {
    const outcome = await check({ wanted: true }, game);
    expect(outcome).toMatchObject({ status: "pass" });
    expect(outcome.message).toContain("recorded questions in time");
  });

  it.each([
    [{ FAKE_BOT: "crash" }, "stopped before it was done; it exited with code 1"],
    [{ FAKE_BOT: "crash" }, "FileNotFoundError: ranges.json"],
    [{ FAKE_BOT: "late" }, "too late: the bot was still answering question 1 of 4 (preflop)"],
    [{ FAKE_BOT: "illegal" }, "it answered 'dance'; the message offered fold, call, raise"],
    [{ FAKE_DOCKER: "no-build" }, "docker build failed"],
    [{ FAKE_USER: "root" }, "runs as root"],
  ])("%o fails with the reason", async (settings, reason) => {
    for (const [name, value] of Object.entries(settings)) vi.stubEnv(name, value);
    const outcome = await check({ wanted: true });
    expect(outcome.status).toBe("fail");
    expect(outcome.message).toContain(reason);
  });

  it("starts a poker bot again, at a table of three players", async () => {
    const { message } = await check({ wanted: true });
    expect(message).toContain("answered all 4 recorded questions in time");
    expect(message).toContain("; at a table of three players, it connected after");
    vi.stubEnv("FAKE_SAYS_THREE", `${REPLACED}decide() crashed: Error: x. Sent fold instead.`);
    const outcome = await check({ wanted: true });
    expect(outcome.status).toBe("fail");
    expect(outcome.message).toMatch(
      /^at a table of three players, the SDK had to answer in place of your bot: decide\(\) crashed/,
    );
  });

  it("fails a bot whose answers the SDK replaced", async () => {
    vi.stubEnv("FAKE_SAYS", `${REPLACED}decide() crashed: Error: no file. Sent check instead.`);
    const outcome = await check({ wanted: true });
    expect(outcome.status).toBe("fail");
    expect(outcome.message).toMatch(
      /^the SDK had to answer in place of your bot: decide\(\) crashed: Error: no file\. Sent check/,
    );
    vi.stubEnv("FAKE_SAYS", "chipzen-sdk: bot decide() threw TypeError: x");
    const older = await check({ wanted: true }, "bigbadbots");
    expect(older.status).toBe("fail");
    expect(older.message).toContain("decide() crashed: TypeError: x.");
  });

  it.each([
    ["chipzen-sdk-js/0.8.0", true],
    ["chipzen-sdk-js/0.7.12", true],
    ["my-own-client", true],
    ["chipzen-sdk-js/0.8.1", true],
    ["chipzen-sdk-js/0.8.2", false],
    ["chipzen-sdk-js/0.9.0", false],
    ["chipzen-sdk-js/1.0.0", false],
  ])("with %s it says a crash cannot be seen: %s", async (agent, unseen) => {
    vi.stubEnv("FAKE_AGENT", agent);
    const outcome = await check({ wanted: true });
    expect(outcome.status).toBe("pass");
    expect(outcome.message.includes("Not checked: whether decide() crashed")).toBe(unseen);
  });

  it.each([{ FAKE_DOCKER: "no-server" }, { FAKE_BOT: "docker-error" }])(
    "%o is not the bot's fault",
    async (settings) => {
      for (const [name, value] of Object.entries(settings)) vi.stubEnv(name, value);
      expect((await check({ wanted: true })).status).toBe("skip");
    },
  );

  it("starts the image with its own entrypoint and no network, and cleans up", async () => {
    await check({ wanted: true });
    const commands = dockerRuns();
    const image = commands.find((c) => c[0] === "build")![4]!;
    const [server, bot] = commands.filter((c) => c[0] === "run") as [string[], string[]];
    const after = (command: string[], flag: string) => command[command.indexOf(flag) + 1];
    expect(image).toMatch(/^pkgcheck-/);
    expect(bot.at(-1)).toBe(image);
    expect(after(server, "--network")).toBe("none");
    expect(after(bot, "--network")).toBe(`container:${after(server, "--name")}`);
    expect(after(bot, "--memory")).toBe("512m");
    expect(after(bot, "--cpus")).toBe("0.25");
    expect(commands.at(-1)).toEqual(["rmi", "-f", image]);
  });
});

describe("recorded messages only", () => {
  it("the files are the Python package's, byte for byte", () => {
    const original = path.join(PYTHON, "src", "chipzen", "fixtures", "package_check");
    for (const file of ["server.py", "recordings.json"]) {
      const copy = readFileSync(path.join(ROOT, "package_check", file));
      expect(copy.equals(readFileSync(path.join(original, file))), file).toBe(true);
    }
    const { files } = JSON.parse(readFileSync(path.join(ROOT, "package.json"), "utf-8"));
    expect(files).toContain("package_check");
  });

  it("imports no game logic", () => {
    const source = readFileSync(path.join(ROOT, "src", "package_check.ts"), "utf-8");
    const imports = [...source.matchAll(/^(import .*|\} )from "(\.[^"]+)";$/gm)];
    expect(imports.map((found) => found[0])).toEqual([
      'import type { ValidateGame } from "./validate.js";',
    ]);
  });
});

describe("the command line", () => {
  it("is ready to upload only after a passed package", () => {
    expect(lastLine(0, { status: "pass", message: "" })).toContain("ready to upload");
    expect(lastLine(0, { status: "skip", message: "why" })).toBe(
      "The checks on your folder passed. Not checked: the finished package (why).",
    );
    expect(lastLine(0, { status: "fail", message: "" })).toContain("The finished package failed");
    expect(lastLine(2, null)).toMatch(/^2 checks failed.*Not checked: the finished package\.$/);
  });

  /** The starter, importing this repo's build (CI builds before it tests). */
  function starterCopy(): string {
    const dir = path.join(logDir, "bot");
    cpSync(STARTER, dir, { recursive: true });
    const bot = path.join(dir, "bot.js");
    const sdk = pathToFileURL(path.join(ROOT, "dist", "index.js")).href;
    writeFileSync(bot, readFileSync(bot, "utf-8").replace('"@chipzen-ai/bot"', `"${sdk}"`));
    return dir;
  }

  it("fails when the check was asked for and cannot run", async () => {
    vi.stubEnv("DOCKER_HOST", "tcp://127.0.0.1:1"); // installed or not, it does not run
    vi.spyOn(process, "exit").mockImplementation((code) => {
      throw new Error(`exit ${code}`);
    });
    await expect(main(["validate", starterCopy(), "--package-check"])).rejects.toThrow("exit 1");
    expect(vi.mocked(console.log).mock.lastCall![0]).toMatch(
      /the package check you asked for could not run: .*Docker.*\. The finished package was not checked\.$/,
    );
  });

  it("without a terminal skips it, says so and succeeds", async () => {
    const dir = starterCopy();
    vi.stubEnv("CI", "true");
    const exit = vi.spyOn(process, "exit").mockImplementation((code) => {
      throw new Error(`exit ${code}`);
    });
    await main(["validate", dir]);
    expect(exit).not.toHaveBeenCalled();
    expect(vi.mocked(console.log).mock.lastCall![0]).toContain("--package-check runs it");
  });

  it("knows the game of a folder", async () => {
    expect(await botGame(STARTER)).toBe("nlhe");
    expect(await botGame(path.join(ROOT, "starters", "bigbadbots", "rusher"))).toBe("bigbadbots");
  });
});
