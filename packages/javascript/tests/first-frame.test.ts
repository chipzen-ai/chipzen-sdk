/**
 * The server's first frames may arrive in the same packet as its answer to the
 * WebSocket upgrade (chipzen-ai/chipzen-sdk#383). They used to be lost, and the bot
 * then waited for a `hello` that had already come.
 *
 * A real server on this machine: a fake transport cannot show it.
 */

import http from "node:http";
import type { AddressInfo } from "node:net";
import type { Duplex } from "node:stream";

import { afterEach, describe, expect, it, vi } from "vitest";
import { type WebSocket, WebSocketServer } from "ws";

import { Bot } from "../src/bot.js";
import { runBot } from "../src/client.js";
import { runExternalBot } from "../src/external.js";
import { Action } from "../src/models.js";
import { RetryPolicy } from "../src/retry.js";

type Frame = Record<string, unknown>;

/** How the server's first bytes reach the client. */
type Arrival =
  | "after the upgrade"
  | "one frame with the upgrade"
  | "two frames with the upgrade"
  | "half a frame with the upgrade";

const MATCH_HELLO: Frame = { type: "hello", selected_version: "1.0" };
const MATCH_START: Frame = {
  type: "match_start",
  match_id: "m1",
  seats: [
    { seat: 0, is_self: true },
    { seat: 1, is_self: false },
  ],
  turn_timeout_ms: 5000,
};
const TURN: Frame = {
  type: "turn_request",
  match_id: "m1",
  request_id: "r1",
  valid_actions: ["fold", "call", "raise"],
  state: {
    phase: "preflop",
    board: [],
    your_hole_cards: ["Ah", "Kd"],
    pot: 15,
    to_call: 5,
    min_raise: 20,
    max_raise: 995,
  },
};
const MATCH_END: Frame = { type: "match_end", match_id: "m1", reason: "complete" };
const LOBBY_HELLO: Frame = { type: "hello", endpoint: "lobby" };
const MATCHED: Frame = {
  type: "matched",
  match_id: "m1",
  participant_id: "p1",
  gateway_ws_url: "/ws/external/match/m1/p1",
  rated: false,
};

class RaiseBot extends Bot {
  decide(): Action {
    return Action.raiseTo(40);
  }
}

/** A text frame as a server sends it (no mask). */
function encode(frame: Frame): Buffer {
  const payload = Buffer.from(JSON.stringify(frame));
  const header =
    payload.length < 126
      ? Buffer.from([0x81, payload.length])
      : Buffer.from([0x81, 126, payload.length >> 8, payload.length & 0xff]);
  return Buffer.concat([header, payload]);
}

let server: http.Server | null = null;
let sockets: Duplex[] = [];
let actions: unknown[] = [];

/** A platform whose lobby and match sockets both open the way `arrival` says. */
async function startPlatform(arrival: Arrival): Promise<string> {
  const wss = new WebSocketServer({
    noServer: true,
    handleProtocols: (protocols) => [...protocols][0]!,
  });
  server = http.createServer();
  server.on("upgrade", (request, socket, head) => {
    sockets.push(socket);
    const lobby = request.url!.startsWith("/ws/external/bot/");
    const [first, second] = lobby ? [LOBBY_HELLO, MATCHED] : [MATCH_HELLO, MATCH_START];
    const bytes = encode(first!);

    // Everything written while corked leaves in one piece, upgrade answer included.
    socket.cork();
    let ws!: WebSocket;
    wss.handleUpgrade(request, socket, head, (opened) => (ws = opened));
    if (arrival === "one frame with the upgrade") socket.write(bytes);
    if (arrival === "two frames with the upgrade") {
      socket.write(Buffer.concat([bytes, encode(second!)]));
    }
    if (arrival === "half a frame with the upgrade") socket.write(bytes.subarray(0, 12));
    socket.uncork();
    if (arrival === "after the upgrade") setTimeout(() => socket.write(bytes), 50);
    if (arrival === "half a frame with the upgrade") {
      setTimeout(() => socket.write(bytes.subarray(12)), 50);
    }

    const send = (frame: Frame): void => ws.send(JSON.stringify(frame));
    ws.on("message", (data) => {
      const frame = JSON.parse(String(data)) as Frame;
      if (frame.type === "turn_action") {
        actions.push(frame.action);
        send(MATCH_END);
        return;
      }
      // The client's first frame on either socket is `authenticate`.
      if (lobby && frame.type === "authenticate") {
        if (arrival !== "two frames with the upgrade") setTimeout(() => send(MATCHED), 100);
      } else if (!lobby && frame.type === "hello") {
        if (arrival !== "two frames with the upgrade") send(MATCH_START);
        send(TURN);
      }
    });
  });
  await new Promise<void>((resolve) => server!.listen(0, "127.0.0.1", resolve));
  return `ws://127.0.0.1:${(server.address() as AddressInfo).port}`;
}

afterEach(async () => {
  for (const socket of sockets) socket.destroy();
  await new Promise((resolve) => (server ? server.close(resolve) : resolve(null)));
  server = null;
  sockets = [];
  actions = [];
  vi.restoreAllMocks();
});

const ONCE = new RetryPolicy({ maxReconnectAttempts: 0, initialBackoffMs: 1, maxBackoffMs: 1 });

describe.each<Arrival>([
  "after the upgrade",
  "one frame with the upgrade",
  "two frames with the upgrade",
  "half a frame with the upgrade",
])("the server's first bytes: %s", (arrival) => {
  it("runBot plays the match", async () => {
    const base = await startPlatform(arrival);
    const end = await runBot(`${base}/ws/match/m1/p1`, new RaiseBot(), {
      token: "t",
      retryPolicy: ONCE,
    });
    expect(end).toMatchObject({ type: "match_end" });
    expect(actions).toEqual(["raise"]);
  });

  it("runExternalBot reads the lobby and plays the match", async () => {
    vi.spyOn(console, "warn").mockImplementation(() => {});
    const base = await startPlatform(arrival);
    const results = await runExternalBot(new RaiseBot(), {
      url: `${base}/ws/external/bot/b1`,
      token: "cz_extbot_x",
      retryPolicy: ONCE,
      maxMatches: 1,
    });
    expect(results).toHaveLength(1);
    expect(actions).toEqual(["raise"]);
  });
});
