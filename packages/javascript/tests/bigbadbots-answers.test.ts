/**
 * What the client does with an answer that does not have the shape of one.
 *
 * The platform does not ask again after a malformed Big Bad Bots answer, so the
 * SDK sends the protocol's default for the call instead. A well-shaped answer
 * that is not legal goes out as it is: the platform corrects it. Mirrors the
 * Python SDK's `tests/test_bigbadbots_answers.py`.
 */

import { readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { BigBadBotsBot } from "../src/bigbadbots_bot.js";
import { _BigBadBotsSeat, _runSession, BotDecisionError } from "../src/client.js";
import { Action } from "../src/models.js";

type Json = Record<string, unknown>;

const HERE = path.dirname(fileURLToPath(import.meta.url));
const DOC = path.resolve(HERE, "..", "..", "..", "docs", "protocol", "BIGBADBOTS-GAME-STATE-PROTOCOL.md");
const blocks: Json[] = [
  ...readFileSync(DOC, "utf-8")
    .replace(/\r\n/g, "\n")
    .matchAll(/^```json\n([\s\S]*?)\n```$/gm),
].map((m) => JSON.parse(m[1]!) as Json);
const PHASE: Json = { choose_body: "body_shop", bid: "auction", fit: "fitting", act: "fight" };
const hello: Json = {
  type: "hello",
  selected_version: "1.0",
  game: blocks.find((b) => b.state_shape === "bigbadbots" && "phases" in b)!,
};
const matchEnd: Json = { type: "match_end", match_id: "m1", reason: "complete", results: [] };

/** The fight gets a tick before the one under test. */
function turns(call: string): Json[] {
  const found = blocks.find((b) => b.type === "turn_request" && (b.state as Json).phase === PHASE[call])!;
  const { seq: _seq, ...request } = found;
  return call === "act" ? [{ ...request, request_id: "before" }, request] : [request];
}

/** Gives the same answer to every call, once it has blocked for one tick. */
class Answers extends BigBadBotsBot {
  private ticks = 0;
  constructor(private readonly make: () => unknown) {
    super();
  }
  override chooseBody(): Action {
    return this.make() as Action;
  }
  override bid(): Action {
    return this.make() as Action;
  }
  override fit(): Action {
    return this.make() as Action;
  }
  act(): Action {
    this.ticks += 1;
    return this.ticks === 1 ? Action.act("block") : (this.make() as Action);
  }
}

async function play(
  make: () => unknown,
  frames: Json[],
  opts: { safeMode?: boolean; bigBadBots?: _BigBadBotsSeat } = {},
): Promise<Json[]> {
  const sent: Json[] = [];
  const queue = [hello, ...frames];
  await _runSession(
    { send: (data) => void sent.push(JSON.parse(data) as Json), close: () => {} },
    new Answers(make),
    { matchId: "m1", token: "tok", ticket: null, clientName: "t", clientVersion: "0", ...opts },
    { next: async () => (queue.length ? JSON.stringify(queue.shift()) : null) },
  );
  return sent.filter((m) => m.type === "turn_action");
}

/** An Action built by hand: the constructor is private in TypeScript only. */
function byHand(action: unknown, params?: unknown): Action {
  return new (Action as unknown as new (a: unknown, n: undefined, p: unknown) => Action)(
    action,
    undefined,
    params,
  );
}
function changed(action: Action, params: Json): Action {
  Object.assign((action as unknown as { extraParams: Json }).extraParams, params);
  return action;
}
function withWire(toWire: () => unknown): Action {
  return Object.assign(Action.act("punch_high"), { toWire });
}
const loop: Json = {};
loop.self = loop;
const any = (value: unknown): never => value as never;
const slots = (n: number, part: string): Record<number, string> =>
  Object.fromEntries(Array.from({ length: n }, (_, i) => [i, part]));

const MALFORMED: Record<string, [string, () => unknown]> = {
  "act undefined": ["act", () => undefined],
  "act null": ["act", () => null],
  "act a string": ["act", () => "block"],
  "act a plain object": ["act", () => ({ action: "block" })],
  "act a poker action": ["act", () => Action.fold()],
  "act another call": ["act", () => Action.bid(5)],
  "act unknown, by the factory": ["act", () => Action.act(any("jump"))],
  "act unknown, by hand": ["act", () => byHand("jump")],
  "act a number for a name": ["act", () => byHand(5)],
  "act a list for a name": ["act", () => byHand(["block"])],
  "act extra params": ["act", () => byHand("punch_high", { power: 2 })],
  "act params a string": ["act", () => byHand("punch_high", "abc")],
  "act params a list": ["act", () => byHand("punch_high", [1])],
  "act params null on the wire": ["act", () => withWire(() => ({ action: "punch_high", params: null }))],
  "act toWire throws": ["act", () => withWire(() => { throw new Error("bug"); })],
  "act toWire gives nothing": ["act", () => withWire(() => undefined)],
  "bid undefined": ["bid", () => undefined],
  "bid a bare number": ["bid", () => 5],
  "bid a fight action": ["bid", () => Action.act("block")],
  "bid 12.5 by the factory": ["bid", () => Action.bid(12.5)],
  "bid '5' by the factory": ["bid", () => Action.bid(any("5"))],
  "bid no params": ["bid", () => byHand("bid")],
  "bid extra params": ["bid", () => byHand("bid", { amount: 5, lot: 1 })],
  "bid 12.5": ["bid", () => byHand("bid", { amount: 12.5 })],
  "bid '5'": ["bid", () => byHand("bid", { amount: "5" })],
  "bid true": ["bid", () => byHand("bid", { amount: true })],
  "bid null": ["bid", () => byHand("bid", { amount: null })],
  "bid undefined amount": ["bid", () => byHand("bid", { amount: undefined })],
  "bid NaN": ["bid", () => byHand("bid", { amount: NaN })],
  "bid Infinity": ["bid", () => byHand("bid", { amount: Infinity })],
  "bid past 64 bits": ["bid", () => byHand("bid", { amount: 2 ** 63 })],
  "bid 1e300": ["bid", () => byHand("bid", { amount: 1e300 })],
  "bid a BigInt": ["bid", () => byHand("bid", { amount: 5n })],
  "bid changed later": ["bid", () => changed(Action.bid(5), { amount: 5.5 })],
  "bid a loop": ["bid", () => byHand("bid", { amount: loop })],
  "choose_body undefined": ["choose_body", () => undefined],
  "choose_body no params": ["choose_body", () => byHand("choose_body")],
  "choose_body null": ["choose_body", () => byHand("choose_body", { body: null })],
  "choose_body a number": ["choose_body", () => byHand("choose_body", { body: 3 })],
  "choose_body extra params": ["choose_body", () => byHand("choose_body", { body: "golem", colour: "red" })],
  "choose_body too long": ["choose_body", () => Action.chooseBody("g".repeat(65))],
  "fit undefined": ["fit", () => undefined],
  "fit odd key, by the factory": ["fit", () => Action.fit({ arms: "capacitor" })],
  "fit no params": ["fit", () => byHand("fit")],
  "fit without the inner object": ["fit", () => byHand("fit", { 0: "capacitor" })],
  "fit null": ["fit", () => byHand("fit", { fit: null })],
  "fit a list": ["fit", () => byHand("fit", { fit: ["capacitor"] })],
  "fit a nested value": ["fit", () => byHand("fit", { fit: { 0: { id: "capacitor" } } })],
  "fit 65 entries": ["fit", () => Action.fit(slots(65, "a"))],
  "fit past the message limit": ["fit", () => Action.fit(slots(60, "a".repeat(64)))],
};

/** Well-shaped, or read by today's server, and what goes out. */
const KEPT: Record<string, [string, () => Action, Json]> = {
  "act by hand": ["act", () => byHand("punch_high"), {}],
  "act an extra field, left out": [
    "act",
    () => withWire(() => ({ action: "punch_high", params: {}, speed: 2 })),
    {},
  ],
  // JavaScript writes 12.0 as 12.
  "bid 12.0": ["bid", () => byHand("bid", { amount: 12.0 }), { amount: 12 }],
  "bid too high": ["bid", () => Action.bid(1e9), { amount: 1e9 }],
  "bid below zero": ["bid", () => Action.bid(-5), { amount: -5 }],
  "bid past 2^53": ["bid", () => byHand("bid", { amount: 2 ** 62 }), { amount: 2 ** 62 }],
  "choose_body not on the offer": ["choose_body", () => Action.chooseBody("nobody"), { body: "nobody" }],
  "choose_body undefined by the factory": [
    "choose_body",
    () => Action.chooseBody(any(undefined)),
    { body: "undefined" },
  ],
  "fit a slot that does not exist": [
    "fit",
    () => Action.fit({ 0: "capacitor", 42: "capacitor" }),
    { fit: { "0": "capacitor", "42": "capacitor" } },
  ],
  "fit one odd part": [
    "fit",
    () => Action.fit({ 0: "capacitor", 1: any(undefined) }),
    { fit: { "0": "capacitor", "1": "undefined" } },
  ],
  ...Object.fromEntries(
    [null, true, 7, 1.5].map((part) => [
      `fit a good part beside ${part}`,
      ["fit", () => byHand("fit", { fit: { 0: "capacitor", 1: part } }), { fit: { "0": "capacitor", "1": part } }],
    ]),
  ),
  "fit close to the message limit": [
    "fit",
    () => Action.fit(slots(50, "a".repeat(64))),
    { fit: slots(50, "a".repeat(64)) },
  ],
  "fit a leading zero": ["fit", () => byHand("fit", { fit: { "00": "capacitor" } }), { fit: { "00": "capacitor" } }],
};

const DEFAULTS: Json = {
  act: ["block", {}], // the tick before, not idle
  bid: ["bid", { amount: 0 }],
  fit: ["fit", { fit: {} }],
  choose_body: ["choose_body", { body: "warden" }], // the first on the offer
};

let error: ReturnType<typeof vi.spyOn>;
beforeEach(() => {
  vi.spyOn(console, "warn").mockImplementation(() => {});
  error = vi.spyOn(console, "error").mockImplementation(() => {});
});
afterEach(() => {
  vi.restoreAllMocks();
});
const errors = (): string => error.mock.calls.map((c) => c.join(" ")).join("\n");

describe("an answer of the wrong shape", () => {
  it.each(Object.keys(MALFORMED))("%s is replaced by the default", async (name) => {
    const [call, make] = MALFORMED[name]!;
    const answer = (await play(make, [...turns(call), matchEnd])).at(-1)!;
    expect([answer.action, answer.params]).toEqual(DEFAULTS[call]);
    expect(errors()).toContain("your bot's answer was replaced: decide() ");
  });

  it("names the error of a toWire that throws", async () => {
    const [call, make] = MALFORMED["act toWire throws"]!;
    await play(make, [...turns(call), matchEnd]);
    expect(errors()).toContain("toWire() threw Error: bug");
  });

  it.each(["bid 12.5", "bid NaN", "act extra params", "act toWire throws"])(
    "%s is terminal without safeMode",
    async (name) => {
      const [call, make] = MALFORMED[name]!;
      const run = play(make, [...turns(call), matchEnd], { safeMode: false });
      await expect(run).rejects.toThrow(BotDecisionError);
    },
  );
});

describe("an answer the platform reads", () => {
  it.each(Object.keys(KEPT))("%s goes out as it is", async (name) => {
    const [call, make, params] = KEPT[name]!;
    const answer = (await play(make, [...turns(call), matchEnd])).at(-1)!;
    expect(answer.params).toEqual(params);
    expect(answer).not.toHaveProperty("speed");
    expect(answer.action).toBe(make().action);
    expect(errors()).toBe("");
  });

  it("stays as it was when the bot changes the action afterwards", async () => {
    const action = Action.fit({ 0: "capacitor" });
    const bigBadBots = new _BigBadBotsSeat();
    const first = await play(() => action, turns("fit"), { bigBadBots });
    (action as unknown as { extraParams: { fit: Json } }).extraParams.fit["0"] = 5;
    const second = await play(() => undefined, [...turns("fit"), matchEnd], { bigBadBots });
    expect(second).toEqual(first);
    expect(second[0]!.params).toEqual({ fit: { "0": "capacitor" } });
  });
});
