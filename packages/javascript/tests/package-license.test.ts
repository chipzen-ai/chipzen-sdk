import { execFileSync } from "node:child_process";
import { readFileSync } from "node:fs";
import path from "node:path";

import { expect, it } from "vitest";

const PKG = path.resolve(__dirname, "..");

// The build makes the copy (CI builds before it tests).
it("the npm package contains the repo's LICENSE", () => {
  const packed = execFileSync("npm pack --dry-run --json --ignore-scripts", {
    cwd: PKG,
    encoding: "utf-8",
    shell: true,
  });
  expect(packed).toContain('"path": "LICENSE"');
  expect(readFileSync(path.join(PKG, "LICENSE"), "utf-8")).toBe(
    readFileSync(path.join(PKG, "..", "..", "LICENSE"), "utf-8"),
  );
});
