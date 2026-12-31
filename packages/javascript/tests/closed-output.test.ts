/**
 * A bot whose output nobody reads any more (`node bot.js 2>&1 | head`) plays its
 * match to the end. Each bot is a process of its own with both pipes closed, and
 * every answer below comes with log lines, of the bot and of the SDK.
 */

import { spawn } from "node:child_process";
import { once } from "node:events";
import type { AddressInfo } from "node:net";
import path from "node:path";
import { pathToFileURL } from "node:url";

import { afterEach, beforeEach, expect, it } from "vitest";
import { type WebSocket, WebSocketServer } from "ws";

type Json = Record<string, unknown>;

const SDK = pathToFileURL(path.resolve(__dirname, "..", "dist", "index.js")).href;
const TURNS = 20;

const BOT = `
  import { Bot, runBot, runExternalBot } from ${JSON.stringify(SDK)};
  class Loud extends Bot {
    decide() {
      console.log("thinking");
      console.error("thinking");
      throw new Error("bug"); // the SDK logs it and answers
    }
  }
  const url = process.env.BOT_URL;
  // Start only once the pipes are closed.
  process.stdin.once("data", async () => {
    if (url.includes("/lobby")) {
      await runExternalBot(new Loud(), { url, token: "t", config: null, maxMatches: 1 });
    } else {
      await runBot(url, new Loud(), { token: "t" });
    }
    process.exit(0);
  });
`;

let server: WebSocketServer;
beforeEach(async () => {
  server = new WebSocketServer({ host: "127.0.0.1", port: 0 });
  await once(server, "listening");
});
afterEach(async () => {
  for (const socket of server.clients) socket.terminate();
  await new Promise((resolve) => server.close(resolve));
});

/** The server's side of a poker match: one request after the other. */
function match(socket: WebSocket, answers: Json[]): void {
  const send = (frame: Json): void => socket.send(JSON.stringify({ match_id: "m1", ...frame }));
  const ask = (): void =>
    send({
      type: "turn_request",
      request_id: `req_${answers.length}`,
      valid_actions: ["fold", "check"],
      state: { hand_number: 1, phase: "preflop" },
    });
  socket.on("message", (data) => {
    const frame = JSON.parse(String(data)) as Json;
    if (frame.type === "authenticate") {
      send({ type: "hello", selected_version: "1.0", game_type: "nlhe" });
    } else if (frame.type === "hello") {
      ask();
    } else if (frame.type === "turn_action") {
      answers.push(frame);
      if (answers.length < TURNS) ask();
      else send({ type: "match_end", reason: "complete", results: [] });
    }
  });
}

/** Run the bot with closed output; resolves to its exit code. */
async function run(where: string): Promise<number | null> {
  const { port } = server.address() as AddressInfo;
  const child = spawn(process.execPath, ["--input-type=module", "-e", BOT], {
    env: { ...process.env, BOT_URL: `ws://127.0.0.1:${port}${where}` },
    stdio: ["pipe", "pipe", "pipe"],
  });
  child.stdout.destroy();
  child.stderr.destroy();
  child.stdin.write("go\n");
  const timer = setTimeout(() => child.kill("SIGKILL"), 20_000);
  const [code] = (await once(child, "exit")) as [number | null];
  clearTimeout(timer);
  return code;
}

it("plays a match to the end", async () => {
  const answers: Json[] = [];
  server.on("connection", (socket) => match(socket, answers));
  expect(await run("/ws/match/m1/bot")).toBe(0);
  expect(answers.map((a) => a.action)).toEqual(Array(TURNS).fill("check"));
}, 30_000);

it("stays in the lobby over a dropped connection and plays the match it gets", async () => {
  const answers: Json[] = [];
  let lobbies = 0;
  server.on("connection", (socket, request) => {
    if (!request.url!.includes("/lobby")) return match(socket, answers);
    lobbies += 1;
    socket.once("message", () => {
      socket.send(JSON.stringify({ type: "hello", endpoint: "lobby" }));
      if (lobbies === 1) return socket.close(1011, "restart"); // logged by the SDK
      socket.send(
        JSON.stringify({
          type: "matched",
          match_id: "m1",
          participant_id: "p1",
          gateway_ws_url: "/ws/external/match/m1/p1",
        }),
      );
    });
  });
  expect(await run("/ws/external/bot/b1/lobby")).toBe(0);
  expect(lobbies).toBeGreaterThan(1);
  expect(answers).toHaveLength(TURNS);
}, 30_000);
