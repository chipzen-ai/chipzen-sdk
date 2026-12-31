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

import {
  _setHookTimeoutMs,
  HOOK_TIMEOUT_MS,
  type InboundChallenge,
  ownChallengeHook,
  parseInboundChallenge,
} from "../src/lobby_challenges.js";
import { runExternalCli } from "../src/run_external.js";
import { VERSION } from "../src/version.js";
import {
  type Condition,
  DROP,
  EVICT,
  type Frame,
  Lobby,
  PING,
  PlainBot,
  play,
  run,
} from "./lobby-harness.js";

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

const HELLO: Frame = { type: "hello", endpoint: "lobby", capabilities: ["inbound_challenges"] };
const OLD_HELLO: Frame = { type: "hello", endpoint: "lobby" };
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

class YesBot extends PlainBot {
  override onChallenge(): boolean {
    return true;
  }
}

const answers = (lobby: Lobby): Frame[] =>
  lobby.sent.filter((m) => /^challenge_(accept|decline)$/.test(String(m.type)));
const answered: Condition = (lobby) => answers(lobby).length > 0;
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
    expect(answers(lobby)).toEqual([frame]);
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
    expect(answers(lobby)).toEqual([ACCEPT]);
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
    expect(answers(lobby)).toEqual([]);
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
    expect(answers(lobby)).toEqual([]);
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
    expect(answers(lobby)).toEqual([]);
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
    expect(answers(lobby)).toEqual([]);
    expect(lines.some((line) => line.includes("auto_accepted=true"))).toBe(true);
  });

  it("a socket that closes before the answer is only logged", async () => {
    const lobby = new Lobby([HELLO, CHALLENGE, logged("the connection closed"), EVICT]);
    lobby.failing = ["challenge_accept"];
    await run(new YesBot(), [lobby]);
    expect(answers(lobby)).toEqual([]);
  });

  it("a session that ends drops a hook that is still running", async () => {
    const lobby = await play(new PlainBot(), [HELLO, CHALLENGE, EVICT], {
      onChallenge: () => new Promise(() => {}),
    });
    expect(answers(lobby)).toEqual([]);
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
    expect(answers(lobby)).toEqual([DECLINE]);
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
      await runExternalCli([file, "--token", "t", "--bot-id", "1b4e28ba-2fa1-11d2-883f-0016d3cca427"]);
      const hook = cli.options.onChallenge as ((c: InboundChallenge) => unknown) | null;
      expect(hook !== null).toBe(hasHook);
      if (hook) expect(hook(parseInboundChallenge(CHALLENGE))).toBe(true);
    } finally {
      cli.options = undefined;
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});

describe("a game on a rule set with its own clock", () => {
  const without = (frame: Frame, ...keys: string[]): Frame =>
    Object.fromEntries(Object.entries(frame).filter(([key]) => !keys.includes(key))) as Frame;
  const CHESS: Frame = {
    ...without(CHALLENGE, "decision_timeout_ms"),
    game_type: "chess",
    rule_set_id: "chess-1.0",
    window_ms: 1000,
    bank_ms: 60000,
    ply_cap: 300,
  };
  // Two bots of one owner: unrated.
  const OWN_BOT: Frame = { ...CHESS, rated: false, challenger_rating: null };

  it.each([
    ["rated", CHESS, true, ACCEPT],
    ["rated", CHESS, false, DECLINE],
    ["own-bot", OWN_BOT, true, ACCEPT],
    ["own-bot", OWN_BOT, false, DECLINE],
  ])("a %s challenge reaches the hook (%#)", async (_name, frame, answer, sent) => {
    const seen: InboundChallenge[] = [];
    const settled: Condition = (lobby) =>
      answers(lobby).length > 0 || lines.some((line) => line.includes("unreadable"));
    const lobby = await play(new PlainBot(), [HELLO, frame, settled, EVICT], {
      onChallenge: (challenge) => {
        seen.push(challenge);
        return answer;
      },
    });
    expect(answers(lobby)).toEqual([sent]);
    expect(seen).toEqual([
      {
        challengeId: "c1",
        source: "direct",
        challengerBotId: "b2",
        challengerName: "SomeBot",
        challengerRating: frame.challenger_rating,
        gameType: "chess",
        rated: frame.rated,
        decisionTimeoutMs: null,
        expiresInSeconds: 57,
        autoAccepted: false,
        ruleSetId: "chess-1.0",
        windowMs: 1000,
        bankMs: 60000,
        plyCap: 300,
      },
    ]);
  });

  it("a limit the rule set does not have is absent", () => {
    const challenge = parseInboundChallenge(without(CHESS, "bank_ms", "ply_cap"));
    expect(challenge.windowMs).toBe(1000);
    expect(challenge).not.toHaveProperty("bankMs");
    expect(challenge).not.toHaveProperty("plyCap");
  });

  it("a poker challenge has no rule set", () => {
    const challenge = parseInboundChallenge(CHALLENGE);
    expect(challenge.decisionTimeoutMs).toBe(30000);
    expect(challenge).not.toHaveProperty("ruleSetId");
  });

  it.each([{ rule_set_id: "" }, { rule_set_id: 1 }, { window_ms: "soon" }])(
    "junk in %o does not cost a poker challenge",
    (junk) => {
      expect(parseInboundChallenge({ ...CHALLENGE, ...junk })).toEqual(
        parseInboundChallenge(CHALLENGE),
      );
    },
  );

  it.each([
    ["poker without a time per decision", without(CHALLENGE, "decision_timeout_ms")],
    ["no time per decision and no rule set", without(CHESS, "rule_set_id")],
    ["a null time per decision", { ...CHALLENGE, decision_timeout_ms: null }],
    ["a time per decision that is no number", { ...CHALLENGE, decision_timeout_ms: "soon" }],
    ["an empty rule set", { ...CHESS, rule_set_id: "" }],
    ["a rule set that is no string", { ...CHESS, rule_set_id: 1 }],
    ["a limit that is no number", { ...CHESS, window_ms: "soon" }],
    ["no rated", without(CHESS, "rated")],
  ])("%s is refused", (_name, frame) => {
    expect(() => parseInboundChallenge(frame)).toThrow();
  });
});
