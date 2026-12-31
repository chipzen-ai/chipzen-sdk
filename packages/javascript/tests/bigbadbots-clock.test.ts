/**
 * The Big Bad Bots response clock: `state.clock` and `state.timeLeftMs()`.
 * Mirrors the Python SDK's `tests/test_bigbadbots_clock.py`.
 */

import { readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  parseBigBadBotsGameConfig,
  parseBigBadBotsTurnRequest,
  StateParseError,
  toWireState,
  withRules,
  type BigBadBotsTurnState,
  type FightClock,
  type FightState,
} from "../src/bigbadbots.js";
import { BigBadBotsBot } from "../src/bigbadbots_bot.js";
import { _runSession, type AsyncMessageReader } from "../src/client.js";
import type { Action as ActionType } from "../src/models.js";
import { Action } from "../src/models.js";
import { runBigBadBotsChecks } from "../src/bigbadbots_validate.js";

type Json = Record<string, unknown>;

const HERE = path.dirname(fileURLToPath(import.meta.url));
const DOC = path.resolve(HERE, "..", "..", "..", "docs", "protocol", "BIGBADBOTS-GAME-STATE-PROTOCOL.md");
const PHASES = ["body_shop", "auction", "fitting", "fight"];
const D20 = { deadline_ms: 250, time_bank_ms: 3000, bank_scope: "match" };

const blocks: Json[] = [
  ...readFileSync(DOC, "utf-8")
    .replace(/\r\n/g, "\n")
    .matchAll(/^```json\n([\s\S]*?)\n```$/gm),
].map((m) => JSON.parse(m[1]!) as Json);

function request(phase: string, timeoutMs?: number): Json {
  const msg = structuredClone(
    blocks.find((b) => b.type === "turn_request" && (b.state as Json).phase === phase)!,
  );
  delete msg.seq;
  if (timeoutMs !== undefined) msg.timeout_ms = timeoutMs;
  return msg;
}

function config(changes: Json = {}): Json {
  const found = blocks.find((b) => b.variant === "bigbadbots" && "rule_set" in b)!;
  return { ...structuredClone(found), rule_set_id: "bigbadbots-1.2", ...changes };
}

function withoutClock(): Json {
  const raw = config();
  delete raw.response_clock;
  return raw;
}

class Recorder extends BigBadBotsBot {
  states: BigBadBotsTurnState[] = [];
  left: number[] = [];
  private note(state: BigBadBotsTurnState): void {
    this.states.push(state);
    this.left.push(state.timeLeftMs());
  }
  override chooseBody(state: Parameters<BigBadBotsBot["chooseBody"]>[0]): ActionType {
    this.note(state);
    return super.chooseBody(state);
  }
  override bid(state: Parameters<BigBadBotsBot["bid"]>[0]): ActionType {
    this.note(state);
    return super.bid(state);
  }
  override fit(state: Parameters<BigBadBotsBot["fit"]>[0]): ActionType {
    this.note(state);
    return super.fit(state);
  }
  act(state: FightState): ActionType {
    this.note(state);
    return Action.act("block");
  }
}

class NoSuper extends Recorder {
  override onMatchStart(): void {}
}

function learned(raw: Json, bot = new Recorder()): Recorder {
  bot.onMatchStart({ type: "match_start", game_config: raw });
  return bot;
}

function clockOf(bot: Recorder, timeoutMs: number): FightClock | null {
  bot.decide(parseBigBadBotsTurnRequest(request("fight", timeoutMs)));
  return bot.states.at(-1)!.clock;
}

async function play(bot: Recorder, frames: Json[], arrivedAt?: () => number): Promise<void> {
  const queue = [...frames];
  const reader: AsyncMessageReader = {
    next: async () => (queue.length ? JSON.stringify(queue.shift()) : null),
    receivedAt: () => arrivedAt?.(),
  };
  const ctx = { matchId: "m1", token: "tok", ticket: null, clientName: "t", clientVersion: "0" };
  await _runSession({ send: () => {}, close: () => {} }, bot, ctx, reader);
}

const hello = (): Json => ({
  type: "hello",
  selected_version: "1.0",
  game: blocks.find((b) => b.state_shape === "bigbadbots" && "phases" in b)!,
});
const matchEnd: Json = { type: "match_end", match_id: "m1", reason: "complete", results: [] };

let warn: ReturnType<typeof vi.spyOn>;
beforeEach(() => {
  warn = vi.spyOn(console, "warn").mockImplementation(() => {});
});
afterEach(() => {
  vi.restoreAllMocks();
});

/** Replaces `performance.now()`; returns the function that moves it on. */
function fakeTime(): (ms: number) => void {
  let now = 5000;
  vi.spyOn(performance, "now").mockImplementation(() => now);
  return (ms) => {
    now += ms;
  };
}

describe("game_config.response_clock", () => {
  it("is parsed", () => {
    expect(parseBigBadBotsGameConfig(config({ response_clock: D20 })).responseClock).toEqual({
      deadlineMs: 250,
      timeBankMs: 3000,
      bankScope: "match",
    });
  });

  it("is null when the server does not send it", () => {
    expect(parseBigBadBotsGameConfig(withoutClock()).responseClock).toBeNull();
    expect(parseBigBadBotsGameConfig(config({ response_clock: null })).responseClock).toBeNull();
  });

  it.each([
    [250],
    [[]],
    [{}],
    [{ ...D20, deadline_ms: "250" }],
    [{ ...D20, deadline_ms: 250.5 }],
    [{ ...D20, time_bank_ms: true }],
    [{ ...D20, bank_scope: 1 }],
    [{ ...D20, deadline_ms: 0 }],
    [{ ...D20, deadline_ms: -250 }],
    [{ ...D20, time_bank_ms: -1 }],
  ])("malformed (%j) fails the parser but not the match", (clock) => {
    const raw = config({ response_clock: clock });
    expect(() => parseBigBadBotsGameConfig(raw)).toThrow(StateParseError);
    const bot = learned(raw);
    expect(warn.mock.calls.join()).toMatch(/response_clock could not be read/);
    expect(bot.gameConfig!.responseClock).toBeNull();
    expect(bot.rules!.id).toBe("bigbadbots-1.2");
    expect(clockOf(bot, 3100)).toEqual({ windowMs: 100, myBankMs: 3000 });
  });

  it("another problem next to a malformed clock is still reported", () => {
    const raw = config({ response_clock: 7 });
    delete raw.rule_set;
    expect(() => learned(raw)).toThrow(/rule_set/);
  });
});

describe("state.clock", () => {
  it("takes the window from the platform, not from the rule set", () => {
    const bot = learned(config({ response_clock: D20 }));
    expect(bot.rules!.deadline.deadlineMs).toBe(100);
    expect(clockOf(bot, 3250)).toEqual({ windowMs: 250, myBankMs: 3000 });
  });

  it("falls back to the rule set's window", () => {
    expect(clockOf(learned(withoutClock()), 1600)).toEqual({ windowMs: 100, myBankMs: 1500 });
  });

  it.each([
    [251, 1],
    [250, 0],
    [249, 0],
    [1, 0],
  ])("with timeoutMs %i the bank is %i", (timeoutMs, myBankMs) => {
    const bot = learned(config({ response_clock: D20 }));
    expect(clockOf(bot, timeoutMs)).toEqual({ windowMs: 250, myBankMs });
  });

  it("does not need a readable rule set", () => {
    const raw = config({ response_clock: D20 });
    delete (raw.rule_set as Json).arena;
    const bot = learned(raw);
    expect(bot.rules).toBeNull();
    expect(clockOf(bot, 300)).toEqual({ windowMs: 250, myBankMs: 50 });
  });

  it("is null when nothing is known", () => {
    expect(clockOf(new Recorder(), 3250)).toBeNull();
    expect(clockOf(learned(config(), new NoSuper()), 3250)).toBeNull();
    const bot = new Recorder();
    const { clock: _none, ...byHand } = parseBigBadBotsTurnRequest(request("fight"));
    bot.decide(byHand as BigBadBotsTurnState);
    expect(bot.states[0]!.clock).toBeNull();
  });

  it.each<[string, Json]>([
    ["a raw config", { gameConfig: config() }],
    ["a raw rule set", { rules: config().rule_set }],
    ["its own rules", { rules: { moves: {} } }],
    ["no readable deadline", { rules: { deadline: null } }],
    ["plain values", { gameConfig: "bigbadbots-1.2", rules: 7 }],
    ["a window that is no number", { gameConfig: { responseClock: { deadlineMs: "250" } } }],
    ["a window that is not finite", { gameConfig: { responseClock: { deadlineMs: NaN } } }],
    ["undefined", { gameConfig: undefined, rules: undefined }],
  ])("a bot that skips super() and keeps %s loses no tick", async (_what, own) => {
    class Own extends Recorder {
      override onMatchStart(): void {
        Object.assign(this, own);
      }
    }
    const bot = new Own();
    const start = { type: "match_start", game_config: config() };
    await play(bot, [hello(), start, request("fight"), matchEnd]);
    expect(bot.states).toHaveLength(1);
    expect(bot.states[0]!.clock).toBeNull();
  });

  it("the names the SDK uses are free for a bot", () => {
    class Named extends Recorder {}
    const bot = Object.assign(new Named(), { fightClock: 3, readGameConfig: 4, withClock: 5 });
    learned(config(), bot);
    expect(clockOf(bot, 300)).toEqual({ windowMs: 250, myBankMs: 50 });
  });

  it("a match fills it in, in the fight only", async () => {
    const bot = new Recorder();
    const start = { type: "match_start", game_config: config() };
    await play(bot, [hello(), start, ...PHASES.map((p) => request(p)), matchEnd]);
    expect(bot.states.map((s) => s.phase)).toEqual(PHASES);
    expect(bot.states.map((s) => s.clock === null)).toEqual([true, true, true, false]);
    const fight = bot.states[3]!;
    expect(fight.clock).toEqual({ windowMs: 250, myBankMs: fight.timeoutMs - 250 });
  });

  it("is not in the wire state", () => {
    const bot = learned(config());
    const msg = request("fight");
    bot.decide(parseBigBadBotsTurnRequest(msg));
    expect(toWireState(bot.states[0]!)).toEqual(msg.state);
  });
});

describe("state.timeLeftMs()", () => {
  it.each(PHASES)("counts down in %s and never goes below 0", (phase) => {
    const pass = fakeTime();
    const state = parseBigBadBotsTurnRequest(request(phase, 1000));
    expect(state.timeLeftMs()).toBe(1000);
    pass(250);
    expect(state.timeLeftMs()).toBe(750);
    expect(withRules(state, null).timeLeftMs()).toBe(750);
    pass(749.5);
    expect(state.timeLeftMs()).toBe(0);
    pass(60_000);
    expect(state.timeLeftMs()).toBe(0);
  });

  it("does not stop a state from being compared or cloned", () => {
    const [a, b] = [request("fight"), request("fight")].map(parseBigBadBotsTurnRequest);
    expect(a).toEqual(b);
    expect(structuredClone(a)).toEqual(a);
  });

  it("decide() gives it to a state copied by hand", () => {
    const bot = new Recorder();
    for (const phase of PHASES) {
      bot.decide({ ...parseBigBadBotsTurnRequest(request(phase, 1000)) } as BigBadBotsTurnState);
    }
    expect(bot.left).toHaveLength(4);
    for (const left of bot.left) expect(left).toBeGreaterThan(500);
  });

  it("a state written by hand keeps its own", () => {
    const bot = learned(config());
    for (const phase of PHASES) {
      const state = parseBigBadBotsTurnRequest(request(phase, 1000));
      bot.decide({ ...state, timeLeftMs: () => 7 } as BigBadBotsTurnState);
    }
    expect(bot.left).toEqual([7, 7, 7, 7]);
  });

  it("counts from the arrival, not from the call", async () => {
    const bot = new Recorder();
    await play(bot, [hello(), request("fight", 1000), matchEnd], () => Date.now() - 300);
    expect(bot.left[0]).toBeGreaterThan(400);
    expect(bot.left[0]).toBeLessThanOrEqual(700);
  });

  it("a request sent again after a reconnect counts from its new arrival", async () => {
    const bot = new Recorder();
    await play(bot, [hello(), request("fight", 1000)], () => Date.now() - 600);
    const again = {
      type: "reconnected",
      game_config: config(),
      pending_request: request("fight", 1000),
    };
    await play(bot, [hello(), again, matchEnd], () => Date.now() - 100);
    expect(bot.left[0]).toBeLessThanOrEqual(400);
    expect(bot.left[1]).toBeGreaterThan(700);
    expect(bot.left[1]).toBeLessThanOrEqual(900);
  });
});

describe("the JavaScript example in DEV-MANUAL section 10.3", () => {
  type PlannerBot = BigBadBotsBot & {
    attacks: [string, Json][];
    score: (state: FightState, move: Json) => number;
  };

  function planner(): PlannerBot {
    const manual = readFileSync(path.resolve(HERE, "..", "..", "..", "docs", "DEV-MANUAL.md"), "utf-8");
    const found = [...manual.matchAll(/```js\r?\n([\s\S]*?)```/g)]
      .map((m) => m[1]!)
      .filter((code) => code.includes("class Planner "));
    expect(found).toHaveLength(1);
    const [importLine, ...code] = found[0]!.split(/\r?\n/);
    expect(importLine).toBe('import { Action, BigBadBotsBot } from "@chipzen-ai/bot";');
    const make = new Function("Action", "BigBadBotsBot", `${code.join("\n")}\nreturn new Planner();`);
    return make(Action, BigBadBotsBot) as PlannerBot;
  }

  function started(): PlannerBot {
    const raw = config({ response_clock: D20 });
    (raw.rule_set as Json).moves = {
      idle: {},
      punch_high: { startup: 2, stamina: 4, damage: 5, reach: 1.0, range: null },
      uppercut: { startup: 4, stamina: 12, damage: 12, reach: 0.9, range: null },
      throw: { startup: 3, stamina: 9, damage: 9, reach: 1.0, range: 1.2 },
    };
    const bot = planner();
    bot.onMatchStart({ type: "match_start", game_config: raw });
    return bot;
  }

  const fight = (distance: number): BigBadBotsTurnState => {
    const msg = request("fight", 3250);
    (msg.state as Json).distance = distance;
    return parseBigBadBotsTurnRequest(msg);
  };

  it("plays, and passes validate", async () => {
    const bot = started();
    expect(bot.attacks.map(([name]) => name)).toEqual(["uppercut", "throw", "punch_high"]);
    expect(["uppercut", "throw", "punch_high"]).toContain(bot.decide(fight(1.0)).action);
    expect(bot.decide(fight(9.0)).action).toBe("block");
    const results = await runBigBadBotsChecks(planner());
    expect(results.filter((r) => r.severity !== "pass")).toEqual([]);
  });

  it("stops inside the window", () => {
    const pass = fakeTime();
    const bot = started();
    bot.attacks = Array(100).fill(bot.attacks[0]);
    let tried = 0;
    bot.score = () => {
      tried += 1;
      pass(20);
      return 1;
    };
    bot.decide(fight(1.0));
    expect(tried).toBe(7); // 7 x 20 ms: the first check past 125 of the 250 ms
  });
});
