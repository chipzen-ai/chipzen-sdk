/**
 * The lobby after a refusal or an outage: what is tried again, and what ends
 * the bot. Mirrors the Python SDK's `test_external_lobby_retry.py`.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { WebSocketServer } from "ws";

import { Bot } from "../src/bot.js";
import {
  _resetSleep,
  _setLobbyRecvTimeoutMs,
  _setSleep,
  runExternalBot,
  type RunExternalBotOptions,
  type Transport,
} from "../src/external.js";
import {
  type Cause,
  causeOfError,
  LobbyClose,
  LobbyRetry,
  STABLE_SESSION_MS,
} from "../src/lobby_retry.js";
import { Action } from "../src/models.js";
import { RetryPolicy } from "../src/retry.js";

class FoldBot extends Bot {
  decide(): Action {
    return Action.fold();
  }
}

const waits = (retry: LobbyRetry, cause: Cause, tries: number): Array<number | null> =>
  Array.from({ length: tries }, () => {
    const ms = retry.nextWaitMs(cause);
    return ms === null ? null : ms / 1000;
  });

const connectedRetry = (policy = new RetryPolicy(), jitter = (): number => 1): LobbyRetry => {
  const retry = new LobbyRetry(policy, jitter);
  retry.sessionEnded(3_600_000);
  return retry;
};

describe("LobbyRetry", () => {
  it("grows the waits to a minute after a session, and never ends", () => {
    const all = waits(connectedRetry(), "dropped", 2000);
    expect(all.slice(0, 8)).toEqual([0.5, 1, 2, 4, 8, 20, 40, 60]);
    expect(new Set(all.slice(8))).toEqual(new Set([60]));
  });

  it("tries a refused token after a session slowly from the first", () => {
    expect(waits(connectedRetry(), "token", 4)).toEqual([20, 40, 60, 60]);
  });

  it("keeps limit and pace for a token refused from the start", () => {
    const retry = new LobbyRetry(new RetryPolicy(), () => 1);
    expect(waits(retry, "token", 6)).toEqual([0.5, 1, 2, 4, 8, null]);
  });

  it("waits out the connection limit within the first tries", () => {
    const all = waits(new LobbyRetry(new RetryPolicy(), () => 0.75), "blocked", 6);
    expect(all.pop()).toBeNull();
    expect(all.reduce<number>((sum, s) => sum + (s ?? 0), 0)).toBeGreaterThan(60);
  });

  it("does not count a platform that is not available", () => {
    const retry = new LobbyRetry(new RetryPolicy({ maxReconnectAttempts: 2 }), () => 1);
    expect(waits(retry, "unavailable", 50)).not.toContain(null);
    expect(waits(retry, "token", 3)[2]).toBeNull();
  });

  it("does not reset the waits after a short session", () => {
    const retry = new LobbyRetry(new RetryPolicy(), () => 1);
    const all = Array.from({ length: 9 }, () => {
      retry.sessionEnded(1000);
      return waits(retry, "dropped", 1)[0];
    });
    expect(all).toEqual([0.5, 1, 2, 4, 8, 20, 40, 60, 60]);
    retry.sessionEnded(STABLE_SESSION_MS);
    expect(waits(retry, "dropped", 1)).toEqual([0.5]);
  });

  it("maxReconnectAttempts 0 turns reconnecting off", () => {
    const retry = connectedRetry(new RetryPolicy({ maxReconnectAttempts: 0 }));
    expect(retry.nextWaitMs("unavailable")).toBeNull();
  });

  it("spreads the waits, never above what it says", () => {
    const all = Array.from({ length: 200 }, () => {
      const retry = new LobbyRetry(new RetryPolicy());
      retry.sessionEnded(3_600_000);
      return waits(retry, "token", 3)[2]!;
    });
    expect(Math.min(...all)).toBeGreaterThanOrEqual(45);
    expect(Math.max(...all)).toBeLessThanOrEqual(60);
    expect(Math.max(...all) - Math.min(...all)).toBeGreaterThan(5);
  });
});

describe("causes and reasons", () => {
  it.each<[number | undefined, Cause, string, boolean]>([
    [4001, "token", "invalid or revoked token?", false],
    [1013, "unavailable", "the platform is not available", false],
    [1008, "blocked", "too many connection attempts", false],
    [4002, "dropped", "the token was revoked", true],
    [4013, "dropped", "code 4013: why", true],
    [1011, "dropped", "code 1011: why", false],
    [undefined, "dropped", "the connection was lost", false],
  ])("close code %s", (code, cause, text, final) => {
    const close = new LobbyClose();
    close.code = code;
    close.reason = "why";
    expect(close.cause()).toBe(cause);
    expect(close.text()).toContain(text);
    expect(close.final).toBe(final);
  });

  it("a wrong bot id is final, and only with 4001", () => {
    const close = new LobbyClose();
    close.reason = "Invalid bot_id: use the bot's id";
    close.code = 1011;
    expect(close.final).toBe(false);
    close.code = 4001;
    expect(close.final).toBe(true);
    expect(close.text()).toContain("does not hold a valid bot id");
    expect(close.text()).not.toContain("token");
  });

  it("reads the HTTP status of a refused handshake", async () => {
    const statuses: Array<[number, Cause]> = [
      [403, "blocked"],
      [503, "unavailable"],
      [404, "dropped"],
    ];
    for (const [status, cause] of statuses) {
      const server = new WebSocketServer({
        // Without it macOS can give a port that another program uses on 127.0.0.1.
        host: "127.0.0.1",
        port: 0,
        verifyClient: (_info, done) => done(false, status),
      });
      await new Promise((resolve) => server.once("listening", resolve));
      const { port } = server.address() as { port: number };
      // A real socket: this pins the error text of the `ws` package.
      const err = await runExternalBot(new FoldBot(), {
        url: `ws://127.0.0.1:${port}/ws/external/bot/b`,
        token: "cz_extbot_x",
        config: null,
        retryPolicy: new RetryPolicy({ maxReconnectAttempts: 0 }),
      }).then(
        () => null,
        (e: Error) => e,
      );
      server.close();
      expect(causeOfError(err!), err!.message).toBe(cause);
    }
  });
});

// ---------------------------------------------------------------------------
// runExternalBot against a scripted lobby, on a fake clock
// ---------------------------------------------------------------------------

type Close = { close: number; reason?: string };
type Script = Array<Record<string, unknown> | Close> | Error;

const HELLO = { type: "hello", endpoint: "lobby" };
const EVICT = { type: "evict" };
const REFUSED: Close = { close: 4001, reason: "Invalid token" };
const WRONG_BOT_ID: Close = {
  close: 4001,
  reason: "Invalid bot_id: use the bot's id, a UUID, not its name",
};
const UNAVAILABLE: Close = { close: 1013, reason: "Try again later" };

describe("runExternalBot", () => {
  let nowMs = 0;
  let connects: number[] = [];
  let warnings: string[] = [];

  beforeEach(() => {
    nowMs = 0;
    connects = [];
    warnings = [];
    _setLobbyRecvTimeoutMs(5);
    _setSleep(async (ms) => {
      nowMs += ms;
    });
    vi.spyOn(console, "warn").mockImplementation((line: string) => void warnings.push(line));
  });
  afterEach(() => {
    _setLobbyRecvTimeoutMs(2000);
    _resetSleep();
    vi.restoreAllMocks();
  });

  const run = (next: () => Script, options: RunExternalBotOptions = {}): Promise<unknown> => {
    const transport: Transport = async () => {
      connects.push(nowMs);
      const script = next();
      if (script instanceof Error) throw script;
      const items = [...script];
      let closed: Close | undefined;
      return {
        send: () => {},
        close: () => {},
        reader: {
          next: async () => {
            const item = items.shift() ?? { close: 1006 };
            if ("close" in item) {
              closed = item as Close;
              return null;
            }
            return JSON.stringify(item);
          },
          closeCode: () => closed?.close,
          closeReason: () => closed?.reason,
        },
      };
    };
    return runExternalBot(new FoldBot(), {
      url: "ws://test/ws/external/bot/b",
      token: "cz_extbot_x",
      config: null,
      transport,
      ...options,
    });
  };
  const list = (scripts: Script[]) => (): Script => {
    const script = scripts.shift();
    if (script === undefined) throw new Error("one connect too many");
    return script;
  };

  it.each<[string, Script]>([
    ["4001", [REFUSED]],
    ["1013", [UNAVAILABLE]],
    ["no connection", new Error("ECONNREFUSED")],
  ])("is back after an hour of %s", async (_name, answer) => {
    const outageMs = 3_600_000;
    let first = true;
    await run(() => {
      if (first) {
        first = false;
        return [HELLO, { close: 1001 }];
      }
      return nowMs < outageMs ? answer : [HELLO, EVICT];
    });
    const last = connects[connects.length - 1]!;
    expect(last).toBeGreaterThanOrEqual(outageMs);
    expect(last).toBeLessThanOrEqual(outageMs + 60_000);
    expect(connects.length).toBeLessThan(100);
    expect(warnings).toContain("chipzen-sdk: lobby: connected again");
  });

  it("ends with an error when the token is refused from the start", async () => {
    await expect(run(() => [REFUSED])).rejects.toThrow(/6 times in a row: is the token valid/);
    expect(connects).toHaveLength(6);
    expect(nowMs).toBeLessThan(16_000);
  });

  it("ends at the first refusal of a wrong bot id, and does not blame the token", async () => {
    const err = await run(list([[WRONG_BOT_ID]])).then(
      () => null,
      (e: Error) => e,
    );
    expect(err?.message).toMatch(/valid bot id.*Copy the id/);
    expect(err!.message + warnings.join("\n")).not.toContain("token");
    expect(connects).toHaveLength(1);
  });

  it("ends at the first refusal over a real socket, closed right after the accept", async () => {
    _setLobbyRecvTimeoutMs(2000);
    const server = new WebSocketServer({ host: "127.0.0.1", port: 0 });
    let accepted = 0;
    server.on("connection", (ws) => {
      accepted += 1;
      ws.close(4001, WRONG_BOT_ID.reason);
    });
    await new Promise((resolve) => server.once("listening", resolve));
    const { port } = server.address() as { port: number };
    await expect(
      runExternalBot(new FoldBot(), {
        url: `ws://127.0.0.1:${port}/ws/external/bot/MyBot`,
        token: "cz_extbot_x",
        config: null,
      }),
    ).rejects.toThrow(/does not hold a valid bot id/);
    server.close();
    expect(accepted).toBe(1);
  });

  it("does not blame the token for a 1013 from the start", async () => {
    const scripts: Script[] = Array.from({ length: 20 }, () => [UNAVAILABLE]);
    await run(list([...scripts, [HELLO, EVICT]]));
    expect(warnings.join("\n")).toContain("the platform is not available right now");
    expect(warnings.join("\n")).not.toContain("token");
  });

  it("ends with an error at once when the token is revoked while connected", async () => {
    await expect(
      run(list([[HELLO, { close: 4002, reason: "Token revoked" }]])),
    ).rejects.toThrow(/revoked/);
    expect(connects).toHaveLength(1);
  });

  it.each<[string, Script]>([
    ["the evict frame", [HELLO, EVICT]],
    ["only the close", [HELLO, { close: 4000, reason: "Replaced by new connection" }]],
  ])("a replaced bot ends cleanly and does not come back: %s", async (_name, script) => {
    // No error either: a supervisor would restart it, and throw the other one out.
    await expect(run(list([script]))).resolves.toEqual([]);
    expect(connects).toHaveLength(1);
  });

  it("a missed heartbeat is not a replacement", async () => {
    await run(list([[HELLO, { close: 4000, reason: "Heartbeat failed" }], [HELLO, EVICT]]));
    expect(connects).toHaveLength(2);
  });

  it("ends with an error when reconnecting is turned off", async () => {
    const retryPolicy = new RetryPolicy({ maxReconnectAttempts: 0 });
    await expect(run(list([[HELLO, { close: 1001 }]]), { retryPolicy })).rejects.toThrow(
      /maxReconnectAttempts=0/,
    );
  });
});
