#!/usr/bin/env node
// Runs the command of @chipzen-ai/bot. Its package.json exports only the library, so the
// command file is found next to the library's entry file.
import { createRequire } from "node:module";
import { dirname, join } from "node:path";
import { pathToFileURL } from "node:url";

const entry = createRequire(import.meta.url).resolve("@chipzen-ai/bot");
await import(pathToFileURL(join(dirname(entry), "bin.js")).href);
