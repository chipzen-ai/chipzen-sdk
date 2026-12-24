/**
 * The `onChallenge` hook: direct challenges over the lobby socket
 * (chipzen-ai/chipzen-sdk#283), and the lobby client `hello` it needs.
 *
 * `docs/EXTERNAL-API-BOT-PROTOCOL.md` sections 3 and 7.6. The transport is faked.
 * A lobby script can hold a condition: the next frame then waits until it is true,
 * so no test depends on timing.
 */

import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { Bot } from "../src/bot.js";
import {
  type ExternalConnection,
  runExternalBot,
  type RunExternalBotOptions,
  type Transport,
} from "../src/external.js";
import {
  _setHookTimeoutMs,
  HOOK_TIMEOUT_MS,
  type InboundChallenge,
  ownChallengeHook,
  parseInboundChallenge,
} from "../src/lobby_challenges.js";
import { Action } from "../src/models.js";
import { RetryPolicy } from "../src/retry.js";
import { runExternalCli } from "../src/run_external.js";
import { VERSION } from "../src/version.js";

const cli = vi.hoisted(() => ({ options: undefined as Record<string, unknown> | undefined }));
vi.mock("../src/external.js", async (importOriginal) => {
  const real = await importOriginal<typeof import("../src/external.js")>();
  return {
    ...real,
    // The CLI tests set `options`; every other test runs the real one.
    runExternalBot: (...args: Parameters<typeof real.runExternalBot>) => {
      if (cli.options === undefined) return real.runExternalBot(...args);
      cli.options = args[1] as Record<string, unknown>;
      return Promise.resolve([]);
    },
  };
});

type Frame = Record<string, unknown>;
type Condition = (lobby: Lobby) => boolean;

const HELLO: Frame = { type: "hello", endpoint: "lobby", capabilities: ["inbound_challenges"] };
const OLD_HELLO: Frame = { type: "hello", endpoint: "lobby" };
const PING: Frame = { type: "ping" };
const EVICT: Frame = { type: "evict" };
const DROP = null;
const CHALLENGE: Frame = {
  type: "challenge_received",
  challenge_id: "c1",
  source: "direct",
  challenger_bot_id: "b2",
  challenger_name: "SomeBot",
  challenger_rating: 1512.3,
  game_type: "poker",
  rated: true,
  decision_timeout_ms: 30000,
  expires_in_seconds: 57,
  auto_accepted: false,
};
const ACCEPT = { type: "challenge_accept", challenge_id: "c1" };
const DECLINE = { type: "challenge_decline", challenge_id: "c1" };

class PlainBot extends Bot {
  decide(): Action {
    return Action.fold();
  }
}
class YesBot extends PlainBot {
  override onChallenge(): boolean {
    return true;
  }
}

/** One scripted lobby connection; records what the bot sent. */
class Lobby implements ExternalConnection {
  sent: Frame[] = [];
  /** Frame types whose send fails, as on a socket that just closed. */
  failing: string[] = [];
  constructor(private readonly script: Array<Frame | Condition | null>) {}
  send(data: string): void {
    const frame = JSON.parse(data) as Frame;
    if (this.failing.includes(frame.type as string)) throw new Error("socket closed");
    this.sent.push(frame);
  }
  close(): void {}
  reader = {
    next: async (): Promise<string | null> => {
      while (typeof this.script[0] === "function") {
        while (!this.script[0](this)) await new Promise((r) => setTimeout(r, 1));
        this.script.shift();
      }
      const item = this.script.shift() as Frame | null | undefined;
      return item ? JSON.stringify(item) : null;
    },
  };
  get kinds(): unknown[] {
    return this.sent.map((m) => m.type);
  }
  get answers(): Frame[] {
    return this.sent.filter((m) => /^challenge_(accept|decline)$/.test(String(m.type)));
  }
  get declared(): unknown[] {
    return this.sent.filter((m) => m.type === "hello").map((m) => m.capabilities);
  }
}

async function run(bot: Bot, lobbies: Lobby[], options: RunExternalBotOptions = {}): Promise<void> {
  const pending = [...lobbies];
  const transport: Transport = async () => pending.shift()!;
  await runExternalBot(bot, {
    url: "wss://staging.chipzen.ai/ws/external/bot/test-bot-uuid",
    token: "cz_extbot_x",
    retryPolicy: new RetryPolicy({
      maxReconnectAttempts: 3,
      initialBackoffMs: 1,
      maxBackoffMs: 1,
    }),
    transport,
    ...options,
  });
}

async function play(
  bot: Bot,
  script: Array<Frame | Condition | null>,
  options: RunExternalBotOptions = {},
): Promise<Lobby> {
  const lobby = new Lobby(script);
  await run(bot, [lobby], options);
  return lobby;
}

const answered: Condition = (lobby) => lobby.answers.length > 0;
let lines: string[] = [];
const logged =
  (text: string): Condition =>
  () =>
    lines.some((line) => line.includes(text));

beforeEach(() => {
  lines = [];
  vi.spyOn(console, "warn").mockImplementation((line: unknown) => {
    lines.push(String(line));
  });
});
afterEach(() => {
  _setHookTimeoutMs(HOOK_TIMEOUT_MS);
  vi.restoreAllMocks();
});

describe("the lobby client hello", () => {
  it("goes out once, after the server hello and never inside authenticate", async () => {
    let beforeHello: unknown[] = [];
    const lobby = await play(new PlainBot(), [
      (l) => {
        beforeHello = l.kinds;
        return true;
      },
      HELLO,
      HELLO,
      PING,
      EVICT,
    ]);
    expect(beforeHello).toEqual(["authenticate"]);
    expect(lobby.sent).toEqual([
      { type: "authenticate", token: "cz_extbot_x" },
      {
        type: "hello",
        client_name: "chipzen-sdk-js",
        client_version: VERSION,
        capabilities: [], // no hook: not declared, though the server offers it
      },
      { type: "pong" },
    ]);
  });

  it("carries the caller's client name and version", async () => {
    const lobby = await play(new PlainBot(), [OLD_HELLO, EVICT], {
      clientName: "my-client",
      clientVersion: "9.9",
    });
    expect(lobby.sent[1]).toMatchObject({ client_name: "my-client", client_version: "9.9" });
  });

  it("does not change how the session ends when the socket is already closed", async () => {
    const lobby = new Lobby([HELLO, EVICT]);
    lobby.failing = ["hello"];
    await run(new PlainBot(), [lobby]); // reads the evict: no second connection
    expect(lobby.kinds).toEqual(["authenticate"]);
  });
});

describe("answers", () => {
  it.each([
    [true, ACCEPT],
    [false, DECLINE],
  ])("%s is sent as an answer", async (answer, frame) => {
    const seen: InboundChallenge[] = [];
    const lobby = await play(new PlainBot(), [HELLO, CHALLENGE, answered, EVICT], {
      onChallenge: (challenge) => {
        seen.push(challenge);
        return answer;
      },
    });
    expect(lobby.answers).toEqual([frame]);
    expect(lobby.declared).toEqual([["inbound_challenges"]]);
    expect(seen).toEqual([
      {
        challengeId: "c1",
        source: "direct",
        challengerBotId: "b2",
        challengerName: "SomeBot",
        challengerRating: 1512.3,
        gameType: "poker",
        rated: true,
        decisionTimeoutMs: 30000,
        expiresInSeconds: 57,
        autoAccepted: false,
      },
    ]);
  });

  it("an async hook is awaited", async () => {
    const lobby = await play(new PlainBot(), [HELLO, CHALLENGE, answered, EVICT], {
      onChallenge: async () => true,
    });
    expect(lobby.answers).toEqual([ACCEPT]);
  });

  it.each([
    ["null", () => null, "left unanswered"],
    ["nothing", () => undefined, "left unanswered"],
    ["not a boolean", (() => "yes") as never, "must return true, false or null"],
    [
      "a throw",
      () => {
        throw new Error("boom");
      },
      "boom",
    ],
    ["a rejection", () => Promise.reject(new Error("boom")), "boom"],
  ])("%s sends nothing and the lobby goes on", async (_name, onChallenge, text) => {
    const lobby = await play(new PlainBot(), [HELLO, CHALLENGE, logged(text), PING, EVICT], {
      onChallenge,
    });
    expect(lobby.kinds).toEqual(["authenticate", "hello", "pong"]);
  });

  it("a hook that times out sends nothing, also when it answers later", async () => {
    _setHookTimeoutMs(20);
    let finish!: (answer: boolean) => void;
    const late = new Promise<boolean>((resolve) => (finish = resolve));
    const lobby = await play(
      new PlainBot(),
      [
        HELLO,
        CHALLENGE,
        logged("gave no answer"),
        () => {
          finish(true);
          return true;
        },
        PING,
        EVICT,
      ],
      { onChallenge: () => late },
    );
    expect(lobby.answers).toEqual([]);
  });

  it("a hook that blocks past its time sends nothing", async () => {
    _setHookTimeoutMs(10);
    const lobby = await play(
      new PlainBot(),
      [HELLO, CHALLENGE, logged("gave no answer"), EVICT],
      {
        onChallenge: () => {
          const end = performance.now() + 30;
          while (performance.now() < end);
          return true;
        },
      },
    );
    expect(lobby.answers).toEqual([]);
  });

  it.each([
    [57, 10_000],
    [12, 10_000],
    [7, 5_000],
  ])("expiring in %ss gives the hook %sms", async (expires, expected) => {
    const timers = vi.spyOn(globalThis, "setTimeout");
    const challenge = { ...CHALLENGE, expires_in_seconds: expires };
    await play(new PlainBot(), [HELLO, challenge, logged("left unanswered"), EVICT], {
      onChallenge: () => null,
      lobbySilenceTimeoutMs: null,
    });
    const waits = timers.mock.calls.map(([, ms]) => ms);
    expect(waits.filter((ms) => ms === 10_000 || ms === 5_000)).toEqual([expected]);
  });

  it("no time left does not call the hook", async () => {
    const onChallenge = vi.fn(() => true);
    const challenge = { ...CHALLENGE, expires_in_seconds: 2 };
    const lobby = await play(new PlainBot(), [HELLO, challenge, logged("no time left"), EVICT], {
      onChallenge,
    });
    expect(onChallenge).not.toHaveBeenCalled();
    expect(lobby.answers).toEqual([]);
  });

  it("the heartbeat is answered while the hook thinks", async () => {
    let finish!: (answer: boolean) => void;
    const answer = new Promise<boolean>((resolve) => (finish = resolve));
    const pongSent: Condition = (lobby) => {
      if (!lobby.kinds.includes("pong")) return false;
      finish(true);
      return true;
    };
    const lobby = await play(new PlainBot(), [HELLO, CHALLENGE, PING, pongSent, answered, EVICT], {
      onChallenge: () => answer,
    });
    expect(lobby.kinds.slice(2)).toEqual(["pong", "challenge_accept"]);
  });

  it("an auto-accepted challenge does not call the hook", async () => {
    const onChallenge = vi.fn(() => true);
    const challenge = { ...CHALLENGE, auto_accepted: true };
    const lobby = await play(new PlainBot(), [HELLO, challenge, PING, EVICT], { onChallenge });
    expect(onChallenge).not.toHaveBeenCalled();
    expect(lobby.answers).toEqual([]);
    expect(lines.some((line) => line.includes("auto_accepted=true"))).toBe(true);
  });

  it("a socket that closes before the answer is only logged", async () => {
    const lobby = new Lobby([HELLO, CHALLENGE, logged("the connection closed"), EVICT]);
    lobby.failing = ["challenge_accept"];
    await run(new YesBot(), [lobby]);
    expect(lobby.answers).toEqual([]);
  });

  it("a session that ends drops a hook that is still running", async () => {
    const lobby = await play(new PlainBot(), [HELLO, CHALLENGE, EVICT], {
      onChallenge: () => new Promise(() => {}),
    });
    expect(lobby.answers).toEqual([]);
  });
});

describe("opting in", () => {
  it.each([[OLD_HELLO], [{ ...OLD_HELLO, capabilities: "inbound_challenges" }]])(
    "a server that does not offer it never reaches the hook (%o)",
    async (hello) => {
      const onChallenge = vi.fn(() => true);
      const lobby = await play(new PlainBot(), [hello, CHALLENGE, PING, EVICT], { onChallenge });
      expect(onChallenge).not.toHaveBeenCalled();
      expect(lobby.kinds).toEqual(["authenticate", "hello", "pong"]);
      expect(lobby.declared).toEqual([[]]);
    },
  );

  it("each reconnect opts in again", async () => {
    const lobbies = [
      new Lobby([HELLO, DROP]),
      new Lobby([OLD_HELLO, DROP]),
      new Lobby([HELLO, EVICT]),
    ];
    await run(new YesBot(), lobbies);
    expect(lobbies.map((l) => l.declared)).toEqual([
      [["inbound_challenges"]],
      [[]],
      [["inbound_challenges"]],
    ]);
  });

  it("unknown and unreadable frames are ignored", async () => {
    const onChallenge = vi.fn(() => true);
    const lobby = await play(
      new PlainBot(),
      [
        HELLO,
        { type: "something_new" },
        { type: "challenge_received" },
        { ...CHALLENGE, challenge_id: null },
        { ...CHALLENGE, challenge_id: "" },
        { ...CHALLENGE, expires_in_seconds: "soon" },
        PING,
        EVICT,
      ],
      { onChallenge },
    );
    expect(onChallenge).not.toHaveBeenCalled();
    expect(lobby.kinds).toEqual(["authenticate", "hello", "pong"]);
    expect(lines.filter((line) => line.includes("unreadable challenge"))).toHaveLength(4);
  });

  it("a frame without the optional fields is read with their defaults", () => {
    const { challenger_rating: _r, game_type: _g, auto_accepted: _a, ...frame } = CHALLENGE;
    expect(parseInboundChallenge(frame)).toMatchObject({
      challengerRating: null,
      gameType: "poker",
      autoAccepted: false,
    });
  });
});

describe("results and updates", () => {
  const UPDATE = { type: "challenge_update", challenge_id: "c9", status: "declined", detail: "x" };

  it("are logged, and updates reach the callback", async () => {
    const updates: Frame[] = [];
    const result = {
      type: "challenge_answer_result",
      challenge_id: "c1",
      status: "rejected",
      error_code: "BOT_PAUSED",
    };
    await play(new YesBot(), [HELLO, result, UPDATE, () => updates.length > 0, EVICT], {
      onChallengeUpdate: (message) => {
        updates.push(message);
      },
    });
    expect(updates).toEqual([UPDATE]);
    expect(lines.some((line) => line.includes("BOT_PAUSED"))).toBe(true);
    expect(lines.some((line) => line.includes("challenge c9 you sent: declined"))).toBe(true);
  });

  it("an update callback that throws does not end the lobby", async () => {
    const lobby = await play(new YesBot(), [HELLO, UPDATE, logged("boom"), PING, EVICT], {
      onChallengeUpdate: () => {
        throw new Error("boom");
      },
    });
    expect(lobby.kinds).toContain("pong");
  });

  it("an update callback without a hook is refused", async () => {
    await expect(run(new PlainBot(), [], { onChallengeUpdate: () => {} })).rejects.toThrow(
      /onChallenge hook/,
    );
  });
});

describe("whose hook", () => {
  it("a bot instance brings its own; a default one or a factory has none", () => {
    const challenge = parseInboundChallenge(CHALLENGE);
    expect(ownChallengeHook(new YesBot())?.(challenge)).toBe(true);
    expect(ownChallengeHook(new PlainBot())).toBeNull();
    const factory = vi.fn(() => new YesBot());
    expect(ownChallengeHook(factory)).toBeNull();
    expect(factory).not.toHaveBeenCalled();
  });

  it("the option wins over the bot's own hook", async () => {
    const lobby = await play(new YesBot(), [HELLO, CHALLENGE, answered, EVICT], {
      onChallenge: () => false,
    });
    expect(lobby.answers).toEqual([DECLINE]);
  });

  it.each([
    ["onChallenge() { return true; }", true],
    ["", false],
  ])("the CLI hands over the bot's hook (%s)", async (body, hasHook) => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "chipzen-js-challenge-"));
    vi.spyOn(console, "error").mockImplementation(() => {});
    cli.options = {};
    try {
      const file = path.join(dir, "bot.mjs");
      const botModule = path.resolve(__dirname, "../src/bot.ts");
      fs.writeFileSync(
        file,
        `import { Bot } from ${JSON.stringify(botModule)};\n` +
          `export class MyBot extends Bot { decide() {} ${body} }\n`,
      );
      await runExternalCli([file, "--token", "t", "--bot-id", "b1"]);
      const hook = cli.options.onChallenge as ((c: InboundChallenge) => unknown) | null;
      expect(hook !== null).toBe(hasHook);
      if (hook) expect(hook(parseInboundChallenge(CHALLENGE))).toBe(true);
    } finally {
      cli.options = undefined;
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});
