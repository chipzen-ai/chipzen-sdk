/**
 * What a Big Bad Bots match keeps while its connection changes, played through
 * `runExternalBot` over a scripted transport, and the default after an
 * `action_rejected`. Mirrors the Python SDK's session tests.
 */

import { readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { FightState } from "../src/bigbadbots.js";
import { BigBadBotsBot } from "../src/bigbadbots_bot.js";
import {
  _resetSleep,
  _setLobbyRecvTimeoutMs,
  _setSleep,
  runExternalBot,
  type Transport,
} from "../src/external.js";
import { Action } from "../src/models.js";

type Json = Record<string, unknown>;
type Move = Parameters<typeof Action.act>[0];

const HERE = path.dirname(fileURLToPath(import.meta.url));
const DOC = path.resolve(HERE, "..", "..", "..", "docs", "protocol", "BIGBADBOTS-GAME-STATE-PROTOCOL.md");
const blocks: Json[] = [
  ...readFileSync(DOC, "utf-8")
    .replace(/\r\n/g, "\n")
    .matchAll(/^```json\n([\s\S]*?)\n```$/gm),
].map((m) => JSON.parse(m[1]!) as Json);
const FIGHT = blocks.find((b) => b.type === "turn_request" && (b.state as Json).phase === "fight")!;
const GAME = blocks.find((b) => b.state_shape === "bigbadbots" && "phases" in b)!;
const CONFIG = blocks.find((b) => b.variant === "bigbadbots" && "rule_set" in b)!;

const hello: Json = { type: "hello", selected_version: "1.0", game: GAME };
const matchStart: Json = {
  type: "match_start",
  match_id: "m1",
  seats: [{ seat: 0, is_self: true }],
  game_config: CONFIG,
};
const matchEnd: Json = { type: "match_end", match_id: "m1", reason: "complete", results: [] };

function tick(id: string, round = 1, timeoutMs = 3000): Json {
  const { seq: _seq, ...rest } = FIGHT;
  return {
    ...rest,
    request_id: id,
    timeout_ms: timeoutMs,
    state: { ...(FIGHT.state as Json), round },
  };
}
const reconnected = (pending?: Json): Json => ({
  type: "reconnected",
  round_number: 1,
  game_config: CONFIG,
  ...(pending ? { pending_request: pending } : {}),
});
const rejected = (id: string): Json => ({
  type: "action_rejected",
  request_id: id,
  reason: "invalid_params",
  remaining_ms: 900,
});
const applied = (action: string): Json => ({
  type: "turn_result",
  details: { phase: "fight", round: 1, action },
});

/** Plays its moves in order; a `null`, and every tick after the last, throws. */
class Planned extends BigBadBotsBot {
  readonly asked: string[] = [];
  readonly left: number[] = [];
  readonly latencies: number[] = [];
  constructor(
    private readonly moves: readonly (Move | null)[],
    private readonly thinking: () => void = () => {},
  ) {
    super();
  }
  act(state: FightState): Action {
    const move = this.moves[this.asked.length];
    this.asked.push(state.requestId);
    this.left.push(state.timeLeftMs());
    this.thinking();
    if (!move) throw new Error("no move");
    return Action.act(move);
  }
  override onDecisionLatency(ms: number): void {
    this.latencies.push(ms);
  }
}

/** One match per entry of `matches`, each a list of connections; a connection without `match_end` is a drop. */
async function play(
  bots: BigBadBotsBot | BigBadBotsBot[],
  matches: Json[][][],
  lost: () => boolean = () => false,
): Promise<{ sent: Json[][][]; ended: number }> {
  const sent: Json[][][] = matches.map(() => []);
  const transport: Transport = async (url) => {
    const found = /\/ws\/external\/match\/m(\d+)\//.exec(url);
    if (!found) {
      const pushes: Json[] = [
        { type: "hello", endpoint: "lobby" },
        ...matches.map((_, i) => ({
          type: "matched",
          match_id: `m${i + 1}`,
          participant_id: "p1",
          gateway_ws_url: `/ws/external/match/m${i + 1}/p1`,
        })),
      ];
      const next = async (): Promise<string | null> =>
        pushes.length ? JSON.stringify(pushes.shift()) : new Promise(() => {});
      return { send: () => {}, close: () => {}, reader: { next } };
    }
    const match = Number(found[1]) - 1;
    const connection = sent[match]!.length;
    const frames = [...matches[match]![connection]!];
    const out: Json[] = [];
    sent[match]!.push(out);
    return {
      send: (data: string) => {
        // The first connection is gone: like a closed WebSocket, it says nothing.
        if (connection === 0 && lost()) return;
        const msg = JSON.parse(data) as Json;
        if (msg.type === "turn_action") out.push(msg);
      },
      close: () => {},
      reader: {
        next: async () => (frames.length ? JSON.stringify(frames.shift()) : null),
        receivedAt: () => Date.now(),
      },
    };
  };
  const all = Array.isArray(bots) ? [...bots] : null;
  const results = await runExternalBot(all ? () => all.shift()! : (bots as BigBadBotsBot), {
    url: "wss://example.test/ws/external/bot/b1",
    token: "tok",
    config: null,
    maxMatches: matches.length,
    supportedGames: ["bigbadbots"],
    transport,
  });
  return { sent, ended: results.filter((r) => r.end !== null).length };
}

const pairs = (answers: Json[]): unknown[] => answers.map((a) => [a.request_id, a.action]);

beforeEach(() => {
  _setLobbyRecvTimeoutMs(5);
  _setSleep(async () => {});
  vi.spyOn(console, "warn").mockImplementation(() => {});
  vi.spyOn(console, "error").mockImplementation(() => {});
});
afterEach(() => {
  _setLobbyRecvTimeoutMs(2000);
  _resetSleep();
  vi.restoreAllMocks();
});

describe("a Big Bad Bots match over a reconnect", () => {
  it("starts as usual when the connection was lost before match_start", async () => {
    const bot = new Planned(["throw"]);
    const { sent, ended } = await play(bot, [[[hello], [hello, matchStart, tick("a"), matchEnd]]]);
    expect(ended).toBe(1);
    expect(pairs(sent[0]![1]!)).toEqual([["a", "throw"]]);
  });

  it.each([
    ["as a turn_request", (): Json[] => [reconnected(), tick("a", 1, 900)]],
    ["as a pending_request", (): Json[] => [reconnected(tick("a", 1, 900))]],
  ])("a request answered before and sent again %s gets the same answer", async (_how, again) => {
    const bot = new Planned(["throw", "block"]);
    const { sent } = await play(bot, [
      [
        [hello, matchStart, tick("a")],
        [hello, ...again(), tick("b"), matchEnd],
      ],
    ]);
    expect(pairs(sent[0]![0]!)).toEqual([["a", "throw"]]);
    expect(pairs(sent[0]![1]!)).toEqual([
      ["a", "throw"],
      ["b", "block"],
    ]);
    expect(bot.asked).toEqual(["a", "b"]);
    expect(bot.latencies).toHaveLength(2);
  });

  it("an answer worked out while the connection was lost is sent on the next one", async () => {
    let lost = false;
    const bot = new Planned(["special"], () => {
      lost = true;
    });
    const { sent } = await play(
      bot,
      [[[hello, matchStart, tick("a")], [hello, reconnected(tick("a")), matchEnd]]],
      () => lost,
    );
    expect(sent[0]![0]).toEqual([]);
    expect(pairs(sent[0]![1]!)).toEqual([["a", "special"]]);
    expect(bot.asked).toEqual(["a"]);
  });

  it("the same answer goes out on every new connection", async () => {
    const bot = new Planned(["throw"]);
    const { sent } = await play(bot, [
      [
        [hello, matchStart, tick("a")],
        [hello, reconnected(tick("a"))],
        [hello, reconnected(tick("a")), matchEnd],
      ],
    ]);
    expect(sent[0]!.map(pairs)).toEqual(Array(3).fill([["a", "throw"]]));
    expect(bot.asked).toEqual(["a"]);
  });

  it("a request with a new id is put to the bot, with its own time", async () => {
    const bot = new Planned(["block", "throw"]);
    const { sent } = await play(bot, [
      [
        [hello, matchStart, tick("a", 1, 9000)],
        [hello, reconnected(tick("b", 1, 1000)), matchEnd],
      ],
    ]);
    expect(pairs(sent[0]![1]!)).toEqual([["b", "throw"]]);
    expect(bot.left[1]).toBeGreaterThan(500);
    expect(bot.left[1]).toBeLessThanOrEqual(1000);
  });

  it.each([
    ["what the bot sent", ["block"], [], 1, "block"],
    ["the action as applied", ["throw"], [applied("move_out")], 1, "move_out"],
    ["nothing in a new round", ["block"], [], 2, "idle"],
  ] as const)("the default after a reconnect repeats %s", async (_what, moves, more, round, expected) => {
    const { sent } = await play(new Planned(moves), [
      [
        [hello, matchStart, tick("a"), ...more],
        [hello, reconnected(tick("b", round)), matchEnd],
      ],
    ]);
    expect(pairs(sent[0]![1]!)).toEqual([["b", expected]]);
  });

  it("nothing is kept for the next match, or shared with one at the same time", async () => {
    const bots = [new Planned(["block"]), new Planned([null, null])];
    const { sent, ended } = await play(bots, [
      [[hello, matchStart, tick("a")], [hello, tick("a"), matchEnd]],
      [[hello, matchStart, tick("a")], [hello, tick("b"), matchEnd]],
    ]);
    expect(ended).toBe(2);
    expect(sent[0]!.map(pairs)).toEqual([[["a", "block"]], [["a", "block"]]]);
    expect(sent[1]!.map(pairs)).toEqual([[["a", "idle"]], [["b", "idle"]]]);
    expect(bots.map((b) => b.asked)).toEqual([["a"], ["a", "b"]]);
  });
});

describe("the default after action_rejected", () => {
  const once = async (bot: Planned, ...frames: Json[]): Promise<unknown[]> => {
    const { sent } = await play(bot, [[[hello, matchStart, ...frames, matchEnd]]]);
    return sent[0]![0]!.map((a) => a.action);
  };

  it("repeats the tick before, and is what the next default repeats", async () => {
    const bot = new Planned(["block", "punch_high"]);
    const answers = await once(bot, tick("a"), tick("b"), rejected("b"), rejected("b"), tick("c"));
    expect(answers).toEqual(["block", "punch_high", "block", "block"]);
  });

  it("does not repeat a rejected step", async () => {
    const bot = new Planned(["punch_high", "move_in"]);
    const answers = await once(bot, tick("a"), tick("b"), rejected("b"), tick("c"));
    expect(answers).toEqual(["punch_high", "move_in", "idle", "idle"]);
  });

  it("repeats the tick before as it was applied", async () => {
    const bot = new Planned(["block", "punch_high"]);
    const answers = await once(bot, tick("a"), applied("idle"), tick("b"), rejected("b"));
    expect(answers).toEqual(["block", "punch_high", "idle"]);
  });

  it("does not repeat the round before", async () => {
    const bot = new Planned(["block", "punch_high"]);
    const answers = await once(bot, tick("a"), tick("b", 2), rejected("b"));
    expect(answers).toEqual(["block", "punch_high", "idle"]);
  });

  it("is kept over a reconnect, and gets no second retry there", async () => {
    const bot = new Planned(["block", "punch_high"]);
    const { sent } = await play(bot, [
      [
        [hello, matchStart, tick("a"), tick("b"), rejected("b")],
        [hello, reconnected(tick("b")), rejected("b"), matchEnd],
      ],
    ]);
    expect(pairs(sent[0]![1]!)).toEqual([["b", "block"]]);
  });

  it("repeats the tick before when the answer is rejected on the next connection", async () => {
    const bot = new Planned(["block", "punch_high"]);
    const { sent } = await play(bot, [
      [
        [hello, matchStart, tick("a"), tick("b")],
        [hello, reconnected(tick("b")), rejected("b"), matchEnd],
      ],
    ]);
    expect(pairs(sent[0]![1]!)).toEqual([
      ["b", "punch_high"],
      ["b", "block"],
    ]);
  });
});
