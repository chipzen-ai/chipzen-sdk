import { readFileSync } from "node:fs";
import path from "node:path";

import { afterEach, expect, it, vi } from "vitest";

import { main } from "../src/cli.js";

afterEach(() => {
  vi.restoreAllMocks();
});

/** What `chipzen-sdk <arg>` prints, and its exit code. */
async function run(arg: string): Promise<{ code: unknown; output: string }> {
  const lines: string[] = [];
  let code: unknown = 0;
  for (const name of ["log", "error"] as const) {
    vi.spyOn(console, name).mockImplementation((line: string) => void lines.push(line));
  }
  vi.spyOn(process, "exit").mockImplementation((given) => {
    code = given;
    throw new Error("exit");
  });
  await main([arg]).catch((err: Error) => {
    if (err.message !== "exit") throw err;
  });
  return { code, output: lines.join("\n") };
}

it("--version prints the package name and the version in package.json", async () => {
  const file = path.resolve(__dirname, "..", "package.json");
  const { version } = JSON.parse(readFileSync(file, "utf-8"));
  expect(await run("--version")).toEqual({ code: 0, output: `@chipzen-ai/bot ${version}` });
});

it("--help names --version", async () => {
  const { code, output } = await run("--help");
  expect(code).toBe(0);
  expect(output).toContain("chipzen-sdk --version");
});
