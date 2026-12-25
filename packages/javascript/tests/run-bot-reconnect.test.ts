/**
 * `runBot`, which an uploaded bot uses, when the connection drops in the middle
 * of a match: on a real local WebSocket server.
 */
import type { AddressInfo } from "node:net";

import { afterEach, describe, expect, it, vi } from "vitest";
import { type WebSocket, WebSocketServer } from "ws";

import { Bot } from "../src/bot.js";
import { runBot } from "../src/client.js";
import { Action } from "../src/models.js";
import { RetryPolicy } from "../src/retry.js";

type Frame = Record<string, unknown>;
/** Frames to send, then how the connection ends: a close code, or cut with no close frame. */
type Script = [Frame[], number | "cut"];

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
  async function play(scripts: Script[], bot: Bot = new Checker()) {
    const server = new WebSocketServer({ host: "127.0.0.1", port: 0 });
    wss = server;
    await new Promise<void>((resolve) => server.once("listening", () => resolve()));
    let connections = 0;
    server.on("connection", (socket: WebSocket) => {
      const [frames, end] = scripts[Math.min(connections, scripts.length - 1)]!;
      connections += 1;
      const left = [...frames];
      const finish = () => (end === "cut" ? socket.terminate() : socket.close(end));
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
        if (message.type === "authenticate") socket.send(JSON.stringify(HELLO));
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

  it.each(["cut", 1006 + 5, 1012, 4011] as const)("plays on after %s", async (how) => {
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

  it.each([1000, 1001])("does not come back after a normal close (%i)", async (code) => {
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

});
