/** The line the SDK writes when it answers in place of the bot. */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { Bot } from "../src/bot.js";
import { _runSession, type AsyncMessageReader } from "../src/client.js";
import { Action } from "../src/models.js";
import { hideSecrets, REPLACED, ReplacedAnswers } from "../src/replaced.js";

let error: ReturnType<typeof vi.spyOn>;
beforeEach(() => {
  error = vi.spyOn(console, "error").mockImplementation(() => {});
});
afterEach(() => {
  vi.unstubAllEnvs();
  vi.restoreAllMocks();
});
const logged = (): string[] => error.mock.calls.map((call) => String(call[0]));
const lines = (): string[] => logged().filter((text) => text.startsWith(REPLACED));

/** Ask a bot with this `decide` one question; returns the action it sent. */
async function answerOf(decide: () => unknown): Promise<unknown> {
  class OneAnswerBot extends Bot {
    decide(): Action {
      return decide() as Action;
    }
  }
  const frames = [
    { type: "hello", selected_version: "1.0", supported_versions: ["1.0"] },
    {
      type: "turn_request",
      request_id: "r1",
      valid_actions: ["fold", "check"],
      state: { hand_number: 1, phase: "flop", board: [], your_hole_cards: ["Ah", "Kd"] },
    },
    { type: "match_end", results: {} },
  ].map((frame) => JSON.stringify(frame));
  const reader: AsyncMessageReader = { next: async () => frames.shift() ?? null };
  const sent: Record<string, unknown>[] = [];
  const ws = { send: (data: string) => void sent.push(JSON.parse(data)), close: () => {} };
  const ctx = { matchId: "m", token: "cz_extbot_secret", ticket: null };
  await _runSession(ws, new OneAnswerBot(), { ...ctx, clientName: "t", clientVersion: "0" }, reader);
  return sent.find((message) => message.type === "turn_action")?.action;
}

describe("a poker bot", () => {
  it("that crashes is answered for, and the log says why, with the stack", async () => {
    const action = await answerOf(() => {
      throw new TypeError("no range\nfor cz_extbot_secret");
    });
    expect(action).toBe("check");
    expect(lines()).toEqual([
      `${REPLACED}decide() crashed: TypeError: no range for [hidden]. Sent check instead.`,
    ]);
    expect(logged()[0]).toMatch(/TypeError: no range[^]*\n\s+at /);
    expect(logged().join("\n")).not.toContain("cz_extbot_secret");
  });

  it.each([
    [undefined, "undefined"],
    [{ action: "fold" }, "an object"],
    [Promise.resolve(Action.fold()), "a Promise (decide() must not be async)"],
  ])("that returns %o is answered for, and the log says so", async (value, shown) => {
    expect(await answerOf(() => value)).toBe("check");
    expect(lines()).toEqual([
      `${REPLACED}decide() returned ${shown}, not an Action. Sent check instead.`,
    ]);
  });

  it("may use another copy of the SDK, as in validate", async () => {
    const other = { action: "fold", toWire: () => ({ action: "fold", params: {} }) };
    expect(await answerOf(() => other)).toBe("fold");
    expect(logged()).toEqual([]);
  });

  it("that answers writes nothing", async () => {
    expect(await answerOf(() => Action.fold())).toBe("fold");
    expect(logged()).toEqual([]);
  });
});

it("a bot that crashes for ever does not fill the log", () => {
  const replaced = new ReplacedAnswers();
  for (let i = 0; i < 12_345; i++) replaced.crashed(new Error("boom"), "fold");
  expect(lines()).toHaveLength(20 + 3); // then the 100th, the 1000th and the 10000th
  expect(logged()).toHaveLength(20 + 3 + 5); // five stacks
  expect(lines()[19]).toMatch(/That is 20 times now; the next line comes at 100\.$/);
  expect(lines()[20]).toMatch(/That is 100 times now; the next line comes at 1000\.$/);
});

it("hides the environment, but not folders and short values", () => {
  const environ = { API_KEY: "sk-0123456789", PEM: "-----BEGIN\nAAAABBBB", HOME: "/home/me", M: "fast" };
  expect(hideSecrets("sk-0123456789 AAAABBBB /home/me/x fast", [], environ)).toBe(
    "[hidden] [hidden] /home/me/x fast",
  );
});

it("survives an error that cannot be printed", () => {
  new ReplacedAnswers().crashed(Object.create(null), "fold");
  expect(lines()[0]).toContain("an error that cannot be printed");
});
