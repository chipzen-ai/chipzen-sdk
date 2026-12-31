/**
 * What the server sends while a bot decides is read before the answer goes
 * out: `decide()` blocks the event loop, and a failing send must not hide a
 * takeover (#439). The server runs in a thread of its own, or it would wait too.
 */
import { createRequire } from "node:module";
import { Worker } from "node:worker_threads";

import { afterEach, describe, expect, it, vi } from "vitest";

import { Bot } from "../src/bot.js";
import { _runSession, runBot } from "../src/client.js";
import { Action } from "../src/models.js";
import { RetryPolicy } from "../src/retry.js";

const SERVER = `
const { parentPort, workerData } = require("node:worker_threads");
const { WebSocketServer } = require(workerData.ws);
const server = new WebSocketServer({ host: "127.0.0.1", port: 0 });
server.on("listening", () => parentPort.postMessage({ port: server.address().port }));
server.on("connection", (socket) => {
  parentPort.postMessage({ connected: true });
  socket.on("error", () => {});
  let heard = 0;
  socket.on("message", () => {
    heard += 1;
    if (heard === 1) socket.send(JSON.stringify({ type: "hello", selected_version: "1.0" }));
    if (heard !== 2) return;
    for (const frame of workerData.frames) socket.send(JSON.stringify(frame));
    socket.close(workerData.code);
    setTimeout(() => socket._socket.destroy(), 50); // long before the answer
  });
});
`;

const TURN = {
  type: "turn_request",
  match_id: "m1",
  request_id: "r1",
  valid_actions: ["fold", "check"],
  state: { your_hole_cards: ["Ah", "Kd"], pot: 100, your_stack: 900 },
};
const PING = { type: "ping" };
const TAKEN = { type: "error", code: "replaced_by_new_connection" };
const END = { type: "match_end", match_id: "m1", reason: "complete" };

class Slow extends Bot {
  ends = 0;
  onRoundResult(): void {
    this.decide();
  }
  decide(): Action {
    Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 300);
    return Action.check();
  }
  onMatchEnd(): void {
    this.ends += 1;
  }
}

describe("what came while the bot decided", () => {
  let worker: Worker | null = null;

  afterEach(async () => {
    vi.restoreAllMocks();
    await worker?.terminate();
    worker = null;
  });

  async function play(frames: object[], code: number) {
    let connections = 0;
    const ws = createRequire(import.meta.url).resolve("ws");
    const server = new Worker(SERVER, { eval: true, workerData: { ws, frames, code } });
    worker = server;
    const port = await new Promise<number>((resolve) =>
      server.on("message", (message: { port?: number }) => {
        if (message.port) resolve(message.port);
        else connections += 1;
      }),
    );
    const bot = new Slow();
    const result = await runBot(`ws://127.0.0.1:${port}/ws/match/m1/bot`, bot, {
      token: "tok",
      retryPolicy: new RetryPolicy({
        maxReconnectAttempts: 1,
        initialBackoffMs: 1,
        maxBackoffMs: 1,
      }),
    }).catch((error: Error) => error);
    await new Promise((resolve) => setTimeout(resolve, 50)); // the server's last message
    return { result, connections, ends: bot.ends };
  }

  it.each([
    ["the error frame", [TURN, PING, TAKEN], 4000],
    ["only the close", [TURN, PING, PING], 4000],
    ["after a slow hook", [{ type: "round_result" }, PING, PING, TAKEN], 4000],
  ])("a takeover is not taken back: %s", async (_name, frames, code) => {
    vi.spyOn(console, "warn").mockImplementation(() => {});
    expect(await play(frames, code)).toEqual({ result: null, connections: 1, ends: 0 });
  });

  it("a normal close ends the match", async () => {
    const played = await play([TURN, PING, PING], 1000);
    expect(played).toEqual({ result: null, connections: 1, ends: 0 });
  });

  it("the result is not lost", async () => {
    const played = await play([TURN, PING, END], 1000);
    expect(played).toEqual({ result: END, connections: 1, ends: 1 });
  });
});

it("an answer does not wait for another match's bot", async () => {
  const log: string[] = [];
  const session = (name: string, frames: object[]) => {
    class Logged extends Bot {
      decide(): Action {
        log.push(`${name} decides`);
        return Action.check();
      }
    }
    const socket = {
      send: (data: string) => {
        if (JSON.parse(data).type === "turn_action") log.push(`${name} answers`);
      },
      close: () => {},
    };
    const left = [...frames];
    // Each frame in a callback of its own, as from a socket.
    const next = () =>
      new Promise<string | null>((resolve) =>
        setImmediate(() => resolve(left.length ? JSON.stringify(left.shift()) : null)),
      );
    const context = { matchId: name, token: null, ticket: null, clientName: "t", clientVersion: "0" };
    return _runSession(socket, new Logged(), context, { next });
  };
  const frames = [{ type: "hello", selected_version: "1.0" }, TURN, END];
  await Promise.all([session("a", frames), session("b", frames)]);
  expect(log).toEqual(["a decides", "a answers", "b decides", "b answers"]);
});
