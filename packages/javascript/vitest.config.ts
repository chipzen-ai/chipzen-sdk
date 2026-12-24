import { defineConfig } from "vitest/config";

export default defineConfig({
  test: {
    include: ["tests/**/*.test.ts"],
    coverage: {
      provider: "v8",
      reporter: ["text", "html"],
      include: ["src/**"],
      exclude: ["**/*.d.ts"],
    },
    pool: "forks",
    // A test file that needs more memory than this fails on every computer, not only in CI.
    execArgv: ["--max-old-space-size=1024"],
  },
});
