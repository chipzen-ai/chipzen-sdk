/**
 * `runBot`, which an uploaded bot uses, when the connection drops in the middle
 * of a match: on a real local WebSocket server.
 */
import { readFileSync } from "node:fs";
import type { AddressInfo } from "node:net";

import { afterEach, describe, expect, it, vi } from "vitest";
import { type WebSocket, WebSocketServer } from "ws";

import { BigBadBotsBot } from "../src/bigbadbots_bot.js";
import { Bot } from "../src/bot.js";
import { runBot } from "../src/client.js";
import { Action } from "../src/models.js";
import { RetryPolicy } from "../src/retry.js";

type Frame = Record<string, unknown>;
/** Frames to send, then how the connection ends: a close code, a close frame with no code, or a cut. */
type Script = [Frame[], number | "cut" | "no code"];

const HELLO = { type: "hello", selected_version: "1.0", game_type: "nlhe_6max" };
const SEATS = [
  { seat: 0, is_self: false },
  { seat: 1, is_self: true },
];
const START = { type: "match_start", match_id: "m1", seats: SEATS };
const END = { type: "match_end", match_id: "m1", reason: "complete" };
const turn = (id: string): Frame => ({
  type: "turn_request",
  match_id: "m1",
  request_id: id,
  valid_actions: ["fold", "check"],
  state: { your_hole_cards: ["Ah", "Kd"], pot: 100, your_stack: 900 },
});

const FIGHT = [
  ...readFileSync(
    new URL("../../../docs/protocol/BIGBADBOTS-GAME-STATE-PROTOCOL.md", import.meta.url),
    "utf-8",
  )
    .replace(/\r\n/g, "\n")
    .matchAll(/^```json\n([\s\S]*?)\n```$/gm),
]
  .map((block) => JSON.parse(block[1]!) as Frame)
  .find((b) => b.type === "turn_request" && (b.state as Frame).phase === "fight")!;

class Blocker extends BigBadBotsBot {
  act(): Action {
    return Action.act("block");
  }
}

class Checker extends Bot {
  seats: number[] = [];
  decide(state: { yourSeat: number }): Action {
    this.seats.push(state.yourSeat);
    return Action.check();
  }
}

describe("runBot after a drop in mid-match", () => {
  let wss: WebSocketServer | null = null;
  const answers: unknown[] = [];

  afterEach(async () => {
    const server = wss;
    wss = null;
    answers.length = 0;
    vi.restoreAllMocks();
    if (server) await new Promise<void>((resolve) => server.close(() => resolve()));
  });

  /** Plays `scripts[i]` on connection i; the last one repeats. */
  async function play(scripts: Script[], bot: Bot = new Checker(), hello: Frame = HELLO) {
    const server = new WebSocketServer({ host: "127.0.0.1", port: 0 });
    wss = server;
    await new Promise<void>((resolve) => server.once("listening", () => resolve()));
    let connections = 0;
    server.on("connection", (socket: WebSocket) => {
      const [frames, end] = scripts[Math.min(connections, scripts.length - 1)]!;
      connections += 1;
      const left = [...frames];
      const finish = () => {
        if (end === "cut") socket.terminate();
        else if (end === "no code") socket.close();
        else socket.close(end);
      };
      const next = () => {
        for (;;) {
          const frame = left.shift();
          if (!frame) return void setTimeout(finish, 5);
          socket.send(JSON.stringify(frame));
          if (frame.type === "turn_request" || frame.pending_request) return; // its answer goes on
        }
      };
      socket.on("message", (data) => {
        const message = JSON.parse(data.toString()) as Frame;
        if (message.type === "authenticate") socket.send(JSON.stringify(hello));
        if (message.type === "turn_action") answers.push(message.request_id);
        if (message.type !== "authenticate") next();
      });
    });
    const { port } = server.address() as AddressInfo;
    const run = runBot(`ws://127.0.0.1:${port}/ws/match/m1/bot`, bot, {
      token: "tok",
      retryPolicy: new RetryPolicy({
        maxReconnectAttempts: 3,
        initialBackoffMs: 1,
        maxBackoffMs: 1,
      }),
    }).catch((error: Error) => error);
    let timer: NodeJS.Timeout | undefined;
    const guard = new Promise<string>((resolve) => {
      timer = setTimeout(() => resolve("runBot kept reconnecting"), 3000);
    });
    const result = await Promise.race([run, guard]);
    clearTimeout(timer);
    return { result, connections };
  }

  it.each(["cut", 1011, 1012, 4011] as const)("plays on after %s", async (how) => {
    const bot = new Checker();
    const back = { type: "reconnected", seats: SEATS, pending_request: turn("r2") };
    const { result, connections } = await play(
      [
        [[START, turn("r1")], how],
        [[back, turn("r3"), END], 1000],
      ],
      bot,
    );
    expect(result).toMatchObject({ type: "match_end", reason: "complete" });
    expect(connections).toBe(2);
    expect(answers).toEqual(["r1", "r2", "r3"]);
    expect(bot.seats).toEqual([1, 1, 1]);
  });

  it.each([1000, 1001, "no code"] as const)("does not come back after a normal close (%s)", async (code) => {
    expect(await play([[[START, turn("r1")], code]])).toEqual({ result: null, connections: 1 });
  });

  it("does not take back a seat another connection took over", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    expect(await play([[[START, turn("r1")], 4000]])).toEqual({ result: null, connections: 1 });
    expect(warn).toHaveBeenCalledOnce();
  });

  it("does not come back after a terminal close", async () => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    const { result, connections } = await play([[[START, turn("r1")], 4010]]);
    expect(result).toMatchObject({ name: "ProtocolCloseError", code: 4010 });
    expect(connections).toBe(1);
  });

  it("gives up when the server refuses the seat each time", async () => {
    // The refusal: a full handshake, an `error` frame, then the close.
    const refusal = { type: "error", code: "duplicate_participant", message: "taken" };
    const { result, connections } = await play([
      [[START, turn("r1")], "cut"],
      [[refusal], 4011],
    ]);
    expect(result).toBeInstanceOf(Error);
    expect((result as Error).message).toContain("4011");
    expect(connections).toBe(4); // the match and 3 retries
  });

  it("does not count a Big Bad Bots request sent again as progress", async () => {
    const hello = { ...HELLO, game: { game_type: "bigbadbots", state_shape: "bigbadbots" } };
    const ask = (id: string): Frame => ({ ...FIGHT, seq: 2, request_id: id });
    const { result, connections } = await play(
      [
        [[ask("t1")], "cut"],
        [[ask("t1")], "cut"],
        [[ask("t2")], "cut"], // a new request: a fresh budget
        [[ask("t2")], "cut"],
      ],
      new Blocker(),
      hello,
    );
    expect(result).toBeInstanceOf(Error);
    expect(connections).toBe(6); // the third connect and 3 retries
    expect(answers).toEqual(["t1", "t1", "t2", "t2", "t2", "t2"]);
  });

  it("does not take a seat back when only the error frame says who has it", async () => {
    vi.spyOn(console, "warn").mockImplementation(() => {});
    const taken = { type: "error", seq: 1, code: "replaced_by_new_connection" };
    const { result, connections } = await play([
      [[{ ...START, seq: 5 }, { ...turn("r1"), seq: 6 }, taken], "cut"],
    ]);
    expect(result).toBeNull();
    expect(connections).toBe(1);
  });

  it("does not come back when the server refuses it for the match's game", async () => {
    const error = vi.spyOn(console, "error").mockImplementation(() => {});
    const refusal = {
      type: "error",
      code: "EXTAPI_CLIENT_GAME_UNSUPPORTED",
      message: "declare draw27",
    };
    expect(await play([[[refusal], 4002]])).toEqual({ result: null, connections: 1 });
    expect(error).toHaveBeenCalledOnce();
    expect(error.mock.calls[0]![0]).toContain("declare draw27");
  });
});
