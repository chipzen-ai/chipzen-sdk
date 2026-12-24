/**
 * The Big Bad Bots response clock: `state.clock` and `state.timeLeftMs()`.
 * Mirrors the Python SDK's `tests/test_bigbadbots_clock.py`.
 */

import { readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import ts from "typescript";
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
    this.left.push(state.timeLeftMs!());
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
  return bot.states.at(-1)!.clock ?? null;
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
    expect(state.timeLeftMs!()).toBe(1000);
    pass(250);
    expect(state.timeLeftMs!()).toBe(750);
    expect(withRules(state, null).timeLeftMs!()).toBe(750);
    pass(749.5);
    expect(state.timeLeftMs!()).toBe(0);
    pass(60_000);
    expect(state.timeLeftMs!()).toBe(0);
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

it("a state or config written by hand without the clock members still compiles", () => {
  const file = path.join(HERE, "by-hand.ts");
  const source = `
    import type { BigBadBotsGameConfig, FightState } from "../src/bigbadbots.js";
    declare const state: Omit<FightState, "clock" | "timeLeftMs">;
    declare const config: Omit<BigBadBotsGameConfig, "responseClock">;
    export const used: [FightState, BigBadBotsGameConfig] = [state, config];
  `;
  const options: ts.CompilerOptions = {
    strict: true,
    noEmit: true,
    skipLibCheck: true,
    target: ts.ScriptTarget.ES2022,
    module: ts.ModuleKind.NodeNext,
    moduleResolution: ts.ModuleResolutionKind.NodeNext,
  };
  const host = ts.createCompilerHost(options);
  const { fileExists, getSourceFile } = host;
  host.fileExists = (name) => name === file || fileExists(name);
  host.getSourceFile = (name, version) =>
    name === file ? ts.createSourceFile(name, source, version) : getSourceFile(name, version);
  const program = ts.createProgram([file], options, host);
  const problems = program.getSemanticDiagnostics(program.getSourceFile(file));
  expect(problems.map((d) => ts.flattenDiagnosticMessageText(d.messageText, "\n"))).toEqual([]);
}, 30_000);
