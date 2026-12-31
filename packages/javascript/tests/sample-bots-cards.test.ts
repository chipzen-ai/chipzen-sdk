/**
 * A sample poker bot that claims to play its cards never folds two aces.
 *
 * Every `.js` file in the folders below is searched for poker bots, so a new
 * sample is covered as soon as it is there. Big Bad Bots is another game: its
 * bots have no `decide()`.
 */

import { copyFileSync, mkdirSync, mkdtempSync, readFileSync, readdirSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { pathToFileURL } from "node:url";

import { afterAll, beforeAll, describe, expect, it, vi } from "vitest";

import { parseGameState, type Action, type GameState } from "../src/index.js";

const PKG = path.resolve(__dirname, "..");
const SAMPLE_DIRS = ["starters", "../../examples"];

/**
 * Samples that do not claim to look at their cards, and why. Add a bot here
 * only if its own text says the same.
 */
const EXEMPT = [
  // The empty starter: checks or folds until you write decide().
  "starters/javascript/bot.js",
];

const SAMPLES = SAMPLE_DIRS.flatMap((dir) =>
  readdirSync(path.join(PKG, dir), { recursive: true, encoding: "utf-8" })
    .filter((file) => file.endsWith(".js") && !file.includes("node_modules"))
    .map((file) => path.posix.join(dir, file.split(path.sep).join("/"))),
).filter((file) => /^\s+(async\s+)?decide\(/m.test(readFileSync(path.join(PKG, file), "utf-8")));

interface PokerBot {
  decide(state: GameState): Action;
  onMatchStart(message: Record<string, unknown>): void;
  onRoundStart(message: Record<string, unknown>): void;
  onTurnResult(message: Record<string, unknown>): void;
}

let workDir: string;
beforeAll(() => {
  workDir = mkdtempSync(path.join(tmpdir(), "chipzen-cards-"));
  // What `npm install` does: the bare import finds this package's build.
  const scope = path.join(workDir, "node_modules", "@chipzen-ai");
  mkdirSync(scope, { recursive: true });
  symlinkSync(PKG, path.join(scope, "bot"), "junction");
  writeFileSync(path.join(workDir, "package.json"), '{"type":"module"}');
  // The reference bot logs every decision.
  vi.spyOn(process.stderr, "write").mockReturnValue(true);
});
afterAll(() => {
  vi.restoreAllMocks();
  rmSync(workDir, { recursive: true, force: true });
});

/** The bot class a sample exports. */
async function load(file: string): Promise<new () => PokerBot> {
  const copy = path.join(workDir, file.replace(/[^a-z]+/gi, "-") + ".js");
  copyFileSync(path.join(PKG, file), copy);
  const module = (await import(/* @vite-ignore */ pathToFileURL(copy).href)) as Record<string, unknown>;
  const bots = Object.values(module).filter(
    (value) => typeof value === "function" && typeof value.prototype?.decide === "function",
  );
  expect(bots, `${file} exports one bot`).toHaveLength(1);
  return bots[0] as new () => PokerBot;
}

const raise = (seat: number, amount: number) => ({
  seat,
  action: "raise",
  amount,
  phase: "preflop",
  is_timeout: false,
});

/** A state at 5/10 blinds, parsed from the message the server sends. */
function state(fields: Record<string, unknown>, valid = ["fold", "call", "raise"]): GameState {
  return parseGameState({
    valid_actions: valid,
    state: {
      hand_number: 1,
      phase: "preflop",
      board: [],
      your_hole_cards: ["Ah", "As"],
      opponent_stacks: [1000],
      action_history: [],
      ...fields,
    },
  });
}

const FIVE = [1000, 1000, 1000, 1000, 1000];
const SITUATIONS: Array<[string, GameState]> = [
  [
    "heads-up small blind",
    state({ pot: 15, to_call: 5, your_stack: 995, min_raise: 20, max_raise: 1000 }),
  ],
  [
    "heads-up big blind facing a raise",
    state({ pot: 40, to_call: 20, your_stack: 990, min_raise: 50, max_raise: 1000, action_history: [raise(1, 30)] }),
  ],
  [
    "heads-up big blind facing an all-in",
    state(
      { pot: 1010, to_call: 990, your_stack: 990, min_raise: 1990, max_raise: 1000, action_history: [raise(1, 1000)] },
      ["fold", "call"],
    ),
  ],
  [
    "heads-up small blind with a short stack",
    state({ pot: 15, to_call: 5, your_stack: 7, min_raise: 20, max_raise: 12 }),
  ],
  [
    "six seats, first to act",
    state({ pot: 15, to_call: 10, your_stack: 1000, min_raise: 20, max_raise: 1000, opponent_stacks: FIVE }),
  ],
  [
    "six seats, facing an all-in",
    state(
      {
        pot: 1015,
        to_call: 1000,
        your_stack: 1000,
        min_raise: 1990,
        max_raise: 1000,
        opponent_stacks: FIVE,
        action_history: [raise(3, 1000)],
      },
      ["fold", "call"],
    ),
  ],
];

describe.each(SAMPLES.filter((file) => !EXEMPT.includes(file)))("%s", (file) => {
  it.each(SITUATIONS)("does not fold two aces: %s", async (_name, situation) => {
    const SampleBot = await load(file);
    // Many times, because a sample may use random numbers.
    for (let i = 0; i < 100; i++) {
      const action = new SampleBot().decide(situation);
      expect(situation.validActions).toContain(action.action);
      expect(action.action).not.toBe("fold");
    }
  });
});

it("finds the samples, and every exemption is still needed", () => {
  expect(SAMPLES).toContain("../../examples/reference-bot-js/bot.js");
  expect(SAMPLES).toEqual(expect.arrayContaining(EXEMPT));
});

describe("the reference bot", () => {
  async function seated(): Promise<PokerBot> {
    const bot = new (await load("../../examples/reference-bot-js/bot.js"))();
    bot.onMatchStart({ seats: [{ seat: 0, is_self: true }, { seat: 1, is_self: false }] });
    bot.onRoundStart({});
    return bot;
  }

  it("raises a strong hand in an unopened pot, and calls a small raise with it", async () => {
    const bot = await seated();
    const tens = { your_hole_cards: ["Th", "Ts"], pot: 15, your_stack: 995, min_raise: 20, max_raise: 1000 };
    expect(bot.decide(state({ ...tens, to_call: 5 })).action).toBe("raise");
    expect(bot.decide(state({ ...tens, to_call: 20, action_history: [raise(1, 30)] })).action).toBe("call");
  });

  it("does not take its own raise for the opponent's", async () => {
    // The server puts the acting seat next to `details`, not in it.
    const flop = state(
      {
        phase: "flop",
        board: ["Ad", "7c", "2s"],
        pot: 60,
        to_call: 0,
        your_stack: 970,
        min_raise: 10,
        max_raise: 970,
      },
      ["check", "raise"],
    );
    const bot = await seated();
    bot.onTurnResult({ seat: 0, details: { action: "raise", amount: 30 } });
    expect(bot.decide(flop).action).toBe("raise");
    bot.onTurnResult({ seat: 1, details: { action: "raise", amount: 90 } });
    expect(bot.decide(flop).action).toBe("check");
  });
});
