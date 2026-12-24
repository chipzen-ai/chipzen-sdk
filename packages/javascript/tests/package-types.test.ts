/** Each kind of TypeScript project gets the types that belong to the file it loads. */

import path from "node:path";

import ts from "typescript";
import { describe, expect, it } from "vitest";

const PKG = path.resolve(__dirname, "..");

const { ModuleKind, ModuleResolutionKind } = ts;
const ESM = ModuleKind.ESNext;
const COMMONJS = ModuleKind.CommonJS;

describe("import of @chipzen-ai/bot", () => {
  // The package finds itself by name, through `exports`, as an installed copy is found.
  it.each([
    ["node16, ESM", ModuleKind.Node16, ModuleResolutionKind.Node16, ESM, "index.d.ts"],
    ["node16, CommonJS", ModuleKind.Node16, ModuleResolutionKind.Node16, COMMONJS, "index.d.cts"],
    ["nodenext, ESM", ModuleKind.NodeNext, ModuleResolutionKind.NodeNext, ESM, "index.d.ts"],
    ["nodenext, CommonJS", ModuleKind.NodeNext, ModuleResolutionKind.NodeNext, COMMONJS, "index.d.cts"],
    ["bundler", ModuleKind.ESNext, ModuleResolutionKind.Bundler, ESM, "index.d.ts"],
  ] as const)("%s", (_name, module, moduleResolution, mode, types) => {
    const { resolvedModule } = ts.resolveModuleName(
      "@chipzen-ai/bot",
      path.join(PKG, "tests", "bot.ts"),
      { module, moduleResolution },
      ts.sys,
      undefined,
      undefined,
      mode,
    );
    expect(resolvedModule?.resolvedFileName).toBe(path.join(PKG, "dist", types));
  });
});
