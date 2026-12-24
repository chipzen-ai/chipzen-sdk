import { copyFileSync } from "node:fs";

import { defineConfig } from "tsup";

export default defineConfig([
  // The ESM library and the CLI, built together: `splitting` puts what they share
  // in common chunks. The CLI must load the same `Bot` class as the bot file it
  // runs, and two separate bundles would each have their own
  // (chipzen-ai/chipzen-sdk#380). The CLI's shebang is in src/bin.ts.
  {
    entry: { index: "src/index.ts", bin: "src/bin.ts" },
    format: ["esm"],
    splitting: true,
    dts: { entry: { index: "src/index.ts" } },
    sourcemap: true,
    clean: true,
    // Keep `ws` external — it's a runtime dep the consumer resolves.
    external: ["ws"],
    target: "node20",
    outDir: "dist",
  },
  // The CommonJS library.
  {
    entry: { index: "src/index.ts" },
    format: ["cjs"],
    dts: true,
    sourcemap: true,
    clean: false, // already cleaned by the ESM build above
    external: ["ws"],
    target: "node20",
    outDir: "dist",
    // The CJS build has no import.meta.url; scaffold.ts uses it to find the
    // bundled starter folder (issue #239). tsup shims it from __filename.
    shims: true,
    // npm packs only files inside this folder, and always the LICENSE there. The
    // file is git-ignored; `prepack` runs this build, so every tarball has it.
    onSuccess: async () => copyFileSync("../../LICENSE", "LICENSE"),
  },
]);
