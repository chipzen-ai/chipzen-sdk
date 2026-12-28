/**
 * The canned messages of `validate` have the fields of the protocol documents.
 *
 * A bot that reads a field where only `validate` has it passes and then
 * misplays in a match. So every canned message is held to the example of its
 * type in `docs/protocol`: the same keys, no more and no fewer.
 */
import { readFileSync } from "node:fs";
import { describe, expect, it, vi } from "vitest";

import { Bot } from "../src/bot.js";
import {
  _draw27Script,
  _ofcScript,
  _pokerScripts,
  runConformanceChecks,
  SCENARIOS,
} from "../src/conformance.js";
import { Action, type GameState } from "../src/models.js";

type Json = Record<string, any>;

const sleep = (ms: number): Promise<void> => new Promise((resolve) => setTimeout(resolve, ms));

/** message type -> the field the game's own document describes */
const PAYLOADS: Record<string, string> = {
  match_start: "game_config",
  round_start: "state",
  turn_request: "state",
  turn_result: "details",
  phase_change: "state",
  round_result: "result",
};

const SCRIPTS: Array<{ game: string; name: string; messages: Json[] }> = [
  ...Object.entries(_pokerScripts).map(([name, script]) => ({
    game: "POKER",
    name,
    messages: script().map((m) => JSON.parse(m) as Json),
  })),
  { game: "DRAW27", name: "draw27", messages: _draw27Script({ withDescriptor: false }) },
  { game: "OFC", name: "ofc", messages: _ofcScript({ withDescriptor: false }) },
];

/** The first JSON example under the first heading that has `heading` in it. */
function example(document: string, heading: string): Json | null {
  const url = new URL(`../../../docs/protocol/${document}`, import.meta.url);
  const sections = readFileSync(url, "utf-8").split(/^###? /m);
  const section = sections.find((s) => s.split("\n")[0]!.includes(heading))!;
  const found = /^```json\n(.*?)^```$/ms.exec(section);
  return found ? (JSON.parse(found[1]!) as Json) : null;
}

const keys = (value: Json): string[] => Object.keys(value).sort();

describe.each(SCRIPTS)("the canned messages of $name", ({ game, messages }) => {
  it("have the fields of the transport protocol", () => {
    for (const message of messages) {
      const documented = example("TRANSPORT-PROTOCOL.md", ` \`${message.type}\``)!;
      expect(keys(message), message.type).toEqual(keys(documented));
    }
  });

  it("have the fields of the game's protocol", () => {
    for (const message of messages) {
      const field = PAYLOADS[message.type];
      if (!field) continue;
      const heading = `(\`${message.type}.${field}\`)`;
      // Where a game's document has no example of its own, the shape is poker's.
      const documented =
        example(`${game}-GAME-STATE-PROTOCOL.md`, heading) ??
        example("POKER-GAME-STATE-PROTOCOL.md", heading)!;
      expect(keys(message[field]), message.type).toEqual(keys(documented));
    }
  });

  it("say who acted on the message and not in its details", () => {
    const results = messages.filter((m) => m.type === "turn_result");
    expect(results.length).toBeGreaterThan(0);
    for (const result of results) {
      expect(result.seat).toBeTypeOf("number");
      expect(result.details).not.toHaveProperty("seat");
    }
  });

  it("end with the results the transport protocol describes", () => {
    const own = messages.find((m) => m.type === "match_start")!.your_seat as number;
    const [opponent, self] = example("TRANSPORT-PROTOCOL.md", " `match_end`")!.results;
    const { results } = messages.at(-1)!;
    expect(keys(results[own])).toEqual(keys(self));
    expect(keys(results[1 - own])).toEqual(keys(opponent));
  });
});

class Caller extends Bot {
  decide(state: GameState): Action {
    return state.validActions.includes("call") ? Action.call() : Action.check();
  }
}

describe("the hooks results", () => {
  /** Their messages; the scenarios themselves must pass. */
  async function hookMessages(bot: Bot, severity = "warn"): Promise<string[]> {
    const log = vi.spyOn(console, "error").mockImplementation(() => {});
    // The test runner's own listener would fail the run.
    const listeners = process.rawListeners("unhandledRejection");
    process.removeAllListeners("unhandledRejection");
    const untouched = (): void => {};
    process.on("unhandledRejection", untouched);
    try {
      const results = await runConformanceChecks(bot);
      const scenarios = results.slice(0, SCENARIOS.length);
      expect(scenarios.map((r) => r.name)).toEqual(SCENARIOS.map((s) => s.name));
      expect(scenarios.every((r) => r.severity === "pass")).toBe(true);
      const extra = results.slice(SCENARIOS.length);
      expect(extra.every((r) => r.severity === severity && r.name === "hooks")).toBe(true);
      expect(process.rawListeners("unhandledRejection")).toEqual([untouched]);
      return extra.map((r) => r.message);
    } finally {
      process.removeAllListeners("unhandledRejection");
      for (const listener of listeners) process.on("unhandledRejection", listener as () => void);
      log.mockRestore();
    }
  }

  it("has one for a bot that needs the seat in the details", async () => {
    class SeatFromDetails extends Caller {
      override onTurnResult(message: Json): void {
        message.details.seat.toFixed();
      }
    }
    const [message, ...others] = await hookMessages(new SeatFromDetails());
    expect(others).toEqual([]);
    expect(message).toMatch(/^onTurnResult\(\) threw TypeError: .*'toFixed'\)\. In a match the SDK/);
    expect(message).toMatch(/Who acted is message\.seat, not in the details$/);
  });

  const HOOKS = [
    "onMatchStart",
    "onRoundStart",
    "onTurnResult",
    "onPhaseChange",
    "onRoundResult",
    "onDecisionLatency",
    "onMatchEnd",
  ] as const;

  it.each(HOOKS)("names the hook: %s", async (hook) => {
    const bot = new Caller();
    bot[hook] = () => {
      throw new Error("one\n two.");
    };
    const [message, ...others] = await hookMessages(bot);
    expect(others).toEqual([]);
    expect(message!.startsWith(`${hook}() threw Error: one two. In a match the SDK logs`)).toBe(true);
    expect(message!.includes("message.seat")).toBe(hook === "onTurnResult");
  });

  it.each(HOOKS)("fail an async hook, without ending validate: %s", async (hook) => {
    const bot = new Caller();
    bot[hook] = async () => {
      await new Promise((resolve) => setTimeout(resolve, 5));
      throw new Error("");
    };
    const [message, ...others] = await hookMessages(bot, "fail");
    expect(others).toEqual([]);
    const start = `a promise from ${hook}() was rejected and nothing handled it: Error. In a match`;
    expect(message!.startsWith(start)).toBe(true);
    expect(message).toContain("can stop the bot's process");
  });

  it("finds an error only after the bot's own action", async () => {
    class OwnActions extends Caller {
      seat = -1;
      override onMatchStart(message: Json): void {
        this.seat = message.your_seat;
      }
      override onTurnResult(message: Json): void {
        throw new Error(message.seat === this.seat ? "own" : "the opponent's");
      }
    }
    const found = (await hookMessages(new OwnActions())).map((m) => m.split(". ")[0]);
    expect(found).toEqual([
      "onTurnResult() threw Error: own",
      "onTurnResult() threw Error: the opponent's",
    ]);
  });

  it("fail an error of work that a hook started without await, and name no hook", async () => {
    class SavesInTheBackground extends Caller {
      async save(): Promise<void> {
        await sleep(3);
        throw new Error("disk full");
      }
      override onMatchEnd(): void {
        void this.save();
      }
    }
    expect(await hookMessages(new SavesInTheBackground(), "fail")).toEqual([
      "a promise was rejected and nothing handled it: Error: disk full. " +
        "In a match an unhandled rejection can stop the bot's process",
    ]);
  });

  it("show at most three different errors of one hook", async () => {
    let calls = 0;
    const bot = new Caller();
    bot.onTurnResult = () => {
      throw new Error(`call ${++calls}`);
    };
    const found = (await hookMessages(bot)).map((m) => m.split(". ")[0]);
    expect(found).toEqual([1, 2, 3].map((n) => `onTurnResult() threw Error: call ${n}`));
  });

  class SlowestAnswer extends Caller {
    latencies: number[] = [];
    slowest = 0;
    override onMatchStart(): void {
      this.latencies = [];
    }
    override onDecisionLatency(ms: number): void {
      this.latencies.push(ms);
    }
    override async onMatchEnd(): Promise<void> {
      this.slowest = this.latencies.reduce((a, b) => Math.max(a, b));
    }
  }
  class LastPot extends Caller {
    last: GameState | null = null;
    pot = 0;
    override onMatchStart(): void {
      this.last = null;
    }
    override decide(state: GameState): Action {
      this.last = state;
      return super.decide(state);
    }
    override onMatchEnd(): void {
      this.pot = this.last!.pot;
    }
  }
  class ThrowsInDecide extends Caller {
    override decide(): Action {
      throw new Error("boom");
    }
  }

  /** Handles the rejection itself, and returns the same promise. */
  class HandlesItsError extends Caller {
    override onTurnResult(): Promise<void> {
      const saved = sleep(2).then(() => {
        throw new Error("disk full");
      });
      saved.catch(() => {});
      return saved;
    }
  }
  /** Still closing one match's log when a next match without a pause starts. */
  class ClosesItsLog extends Caller {
    log: { lines: string[] } | null = null;
    override onMatchStart(): void {
      if (this.log) throw new Error("the last match's log is still open");
      this.log = { lines: [] };
    }
    override async onMatchEnd(): Promise<void> {
      await sleep(3);
      this.log!.lines.push("done");
      this.log = null;
    }
  }
  class LoadsItsModel extends Caller {
    model: { updates: number } | null = null;
    override async onMatchStart(): Promise<void> {
      this.model = null;
      await sleep(3);
      this.model = { updates: 0 };
    }
    override async onTurnResult(): Promise<void> {
      this.model!.updates += 1;
    }
    override onRoundResult(): void {
      this.model!.updates += 1;
    }
  }
  class NeverDone extends Caller {
    override onMatchEnd(): Promise<void> {
      return new Promise(() => {});
    }
  }

  it.each([
    Caller,
    SlowestAnswer,
    LastPot,
    ThrowsInDecide,
    HandlesItsError,
    ClosesItsLog,
    LoadsItsModel,
    NeverDone,
  ])(
    "has none for a bot whose hooks work in a match: %o",
    async (BotClass) => {
      expect(await hookMessages(new BotClass())).toEqual([]);
    },
    15_000,
  );
});
