/**
 * The Big Bad Bots conformance profile of `chipzen-sdk validate`
 * (chipzen-sdk#151 slice 2), and the JavaScript Rusher starter run through it.
 *
 * The checker is held to the reference engine's own verdicts: every pair in
 * the bundled fixtures (the Python SDK's, byte for byte) carries the label the
 * engine gave its answer, and `checkBigBadBotsTurnAction` must agree on each.
 */

import { createHash } from "node:crypto";
import { promises as fs, mkdtempSync, readFileSync, readdirSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

import { afterAll, beforeAll, describe, expect, it, vi } from "vitest";

import { type BigBadBotsTurnState, type FightState } from "../src/bigbadbots.js";
import { BigBadBotsBot } from "../src/bigbadbots_bot.js";
import { checkBigBadBotsDockerfile } from "../src/bigbadbots_dockerfile.js";
import {
  BIGBADBOTS_CALLS,
  BIGBADBOTS_VALIDATE_GAME_CONFIG,
  bigBadBotsCallOf,
  checkBigBadBotsAnswer,
  checkBigBadBotsTurnAction,
  loadBigBadBotsFixtures,
  runBigBadBotsChecks,
  type BigBadBotsCheck,
} from "../src/bigbadbots_validate.js";
import * as sdk from "../src/index.js";
import { Action } from "../src/models.js";
import { validateBot } from "../src/validate.js";

type Json = Record<string, unknown>;

const HERE = path.dirname(fileURLToPath(import.meta.url));
const PKG = path.resolve(HERE, "..");
const REPO = path.resolve(PKG, "..", "..");
const PY_FIXTURES = path.join(REPO, "packages", "python", "src", "chipzen", "fixtures", "bigbadbots");
const JS_FIXTURES = path.join(PKG, "src", "data", "bigbadbots", "fixtures");
const SDK_DIST = pathToFileURL(path.join(PKG, "dist", "index.js")).href;
const STARTER = path.join(PKG, "starters", "bigbadbots", "rusher");

let workDir: string;

beforeAll(() => {
  workDir = mkdtempSync(path.join(tmpdir(), "chipzen-bbb-validate-"));
});

afterAll(() => {
  rmSync(workDir, { recursive: true, force: true });
});

/** The starter's way to start: a main() the file calls when it is the program. */
const MAIN = "\nasync function main() {}\nif (import.meta.main) {\n  await main();\n}\n";

/**
 * Write a bot directory whose `@chipzen-ai/bot` import resolves to the in-repo
 * build, with the starter's Dockerfile, log-cap wrapper and (if it has none) a main().
 */
async function writeBot(name: string, source: string): Promise<string> {
  const dir = path.join(workDir, name);
  await fs.mkdir(dir, { recursive: true });
  for (const file of ["Dockerfile", "log_cap.py"]) {
    await fs.copyFile(path.join(STARTER, file), path.join(dir, file));
  }
  const program = /function main\(/.test(source) ? source : source + MAIN;
  await fs.writeFile(
    path.join(dir, "bot.js"),
    program.replace(/from\s+["']@chipzen-ai\/bot["']/g, `from ${JSON.stringify(SDK_DIST)}`),
    "utf-8",
  );
  await fs.writeFile(
    path.join(dir, "package.json"),
    JSON.stringify({ name, version: "0.0.0", type: "module", main: "bot.js" }),
    "utf-8",
  );
  return dir;
}

function byName(results: BigBadBotsCheck[] | { name: string; severity: string }[], name: string) {
  return results.filter((r) => r.name === name);
}

function fails(results: { severity: string }[]) {
  return results.filter((r) => r.severity === "fail");
}

// ---------------------------------------------------------------------------
// The fixtures
// ---------------------------------------------------------------------------

describe("the bundled conformance fixtures", () => {
  it("are the Python SDK's files, byte for byte", () => {
    const files = (dir: string) =>
      readdirSync(dir)
        .filter((f) => f.endsWith(".json"))
        .sort();
    expect(files(JS_FIXTURES)).toEqual(files(PY_FIXTURES));
    for (const file of files(PY_FIXTURES)) {
      expect(readFileSync(path.join(JS_FIXTURES, file), "utf-8"), file).toBe(
        readFileSync(path.join(PY_FIXTURES, file), "utf-8"),
      );
    }
  });

  it("load in match order, one call or all, as fresh copies", async () => {
    const all = await loadBigBadBotsFixtures();
    expect(all.length).toBeGreaterThan(100);
    const calls = all.map((p) => bigBadBotsCallOf(p.request));
    expect([...new Set(calls)]).toEqual([...BIGBADBOTS_CALLS]);
    const bids = await loadBigBadBotsFixtures("bid");
    expect(bids.every((p) => bigBadBotsCallOf(p.request) === "bid")).toBe(true);
    (bids[0]!.request as Json).request_id = "changed";
    expect((await loadBigBadBotsFixtures("bid"))[0]!.request.request_id).not.toBe("changed");
  });

  it("hold accepted and rejected answers", async () => {
    const labels = new Set((await loadBigBadBotsFixtures()).map((p) => p.expect));
    expect(labels.has("ok")).toBe(true);
    expect(labels.has("malformed")).toBe(true);
  });
});

// ---------------------------------------------------------------------------
// Judging one answer
// ---------------------------------------------------------------------------

describe("checkBigBadBotsTurnAction agrees with the reference engine", async () => {
  const pairs = await loadBigBadBotsFixtures();
  it.each(pairs.map((p) => [`${p.source} ${String(p.request.request_id)}`, p] as const))(
    "%s",
    (_name, pair) => {
      expect(checkBigBadBotsTurnAction(pair.request, pair.answer).verdict).toBe(pair.expect);
    },
  );
});

describe("checkBigBadBotsAnswer", async () => {
  const [bodyShop] = await loadBigBadBotsFixtures("choose_body");
  const auction = (await loadBigBadBotsFixtures("bid")).find((p) => p.expect === "ok")!;
  const fitting = (await loadBigBadBotsFixtures("fit")).find((p) => p.expect === "ok")!;
  const [fight] = await loadBigBadBotsFixtures("act");

  it("passes the SDK's own legal answers", () => {
    const offer = (bodyShop!.request.state as Json).offer as Json[];
    expect(checkBigBadBotsAnswer(bodyShop!.request, Action.chooseBody(offer[0]!.id as string))).toEqual({
      verdict: "ok",
      reason: "",
    });
    expect(checkBigBadBotsAnswer(auction.request, Action.bid(0)).verdict).toBe("ok");
    expect(checkBigBadBotsAnswer(fitting.request, Action.fit({})).verdict).toBe("ok");
    expect(checkBigBadBotsAnswer(fight!.request, Action.act("block")).verdict).toBe("ok");
  });

  it("refuses what is not an Action", () => {
    expect(checkBigBadBotsAnswer(fight!.request, "block")).toMatchObject({ verdict: "malformed" });
    expect(checkBigBadBotsAnswer(fight!.request, undefined).reason).toContain("not an Action");
    expect(checkBigBadBotsAnswer(fight!.request, Promise.resolve(Action.act("idle"))).reason).toContain(
      "Promise",
    );
  });

  it("judges an answer by its shape, not its class (a bot may import its own SDK copy)", () => {
    const lookalike = { toWire: () => ({ action: "block", params: {} }) };
    expect(checkBigBadBotsAnswer(fight!.request, lookalike).verdict).toBe("ok");
    const throwing = {
      toWire: () => {
        throw new Error("boom");
      },
    };
    expect(checkBigBadBotsAnswer(fight!.request, throwing)).toMatchObject({
      verdict: "malformed",
      reason: expect.stringContaining("boom"),
    });
  });

  it("corrects a bid above the credits and a body that is not on the offer", () => {
    const credits = ((auction.request.state as Json).me as Json).credits as number;
    expect(checkBigBadBotsAnswer(auction.request, Action.bid(credits + 1))).toMatchObject({
      verdict: "corrected",
      reason: `bid ${credits + 1} is outside 0..${credits}; it is clamped to ${credits}`,
    });
    expect(checkBigBadBotsAnswer(bodyShop!.request, Action.chooseBody("nobody")).verdict).toBe(
      "corrected",
    );
    expect(checkBigBadBotsAnswer(fitting.request, Action.fit({ 7: "capacitor" })).verdict).toBe(
      "corrected",
    );
  });

  it("reads a bid as the server does, from the text", () => {
    const text = (amount: string) =>
      `{"type": "turn_action", "match_id": "m", "request_id": ${JSON.stringify(
        auction.request.request_id,
      )}, "action": "bid", "params": {"amount": ${amount}}}`;
    expect(checkBigBadBotsTurnAction(auction.request, text("5")).verdict).toBe("ok");
    expect(checkBigBadBotsTurnAction(auction.request, text("5.0")).reason).toContain(
      "not a JSON integer",
    );
    expect(checkBigBadBotsTurnAction(auction.request, text("1e2")).verdict).toBe("malformed");
    expect(checkBigBadBotsTurnAction(auction.request, text("9223372036854775808")).reason).toContain(
      "signed 64-bit",
    );
    expect(checkBigBadBotsTurnAction(auction.request, text("-1")).verdict).toBe("corrected");
    expect(checkBigBadBotsTurnAction(auction.request, text('"5"')).verdict).toBe("malformed");
    expect(checkBigBadBotsTurnAction(auction.request, text("NaN")).verdict).toBe("malformed");
  });

  it("refuses an oversized message and a missing request_id echo", () => {
    expect(checkBigBadBotsTurnAction(fight!.request, " ".repeat(5000)).reason).toContain("4096");
    expect(
      checkBigBadBotsTurnAction(
        fight!.request,
        '{"type": "turn_action", "request_id": "other", "action": "idle"}',
      ).reason,
    ).toContain("request_id");
  });

  it("is on the public surface", () => {
    expect(sdk.checkBigBadBotsAnswer).toBe(checkBigBadBotsAnswer);
    expect(sdk.runBigBadBotsChecks).toBe(runBigBadBotsChecks);
    expect(sdk.VALIDATE_GAMES).toEqual(["nlhe", "bigbadbots"]);
  });
});

// ---------------------------------------------------------------------------
// Running a bot through the fixtures
// ---------------------------------------------------------------------------

class Blocker extends BigBadBotsBot {
  act(_state: FightState): Action {
    return Action.act("block");
  }
}

describe("runBigBadBotsChecks", () => {
  it("passes a bot that answers every call legally", async () => {
    const results = await runBigBadBotsChecks(new Blocker());
    expect(fails(results)).toEqual([]);
    for (const call of BIGBADBOTS_CALLS) {
      expect(byName(results, `bigbadbots_${call}`)).toEqual([
        expect.objectContaining({ severity: "pass" }),
      ]);
    }
    expect(byName(results, "bigbadbots_timing")[0]?.severity).toBe("pass");
    expect(byName(results, "bigbadbots_state_mutation")[0]?.severity).toBe("pass");
  });

  it("hands the bot the published game config first", async () => {
    const bot = new Blocker();
    await runBigBadBotsChecks(bot);
    expect(bot.gameConfig?.ruleSetId).toBe(BIGBADBOTS_VALIDATE_GAME_CONFIG.rule_set_id);
    expect(bot.rules?.deadline.deadlineMs).toBe(100);
  });

  it("fails a bot that throws on every tick", async () => {
    class Crasher extends BigBadBotsBot {
      act(): Action {
        throw new Error("no fight logic yet");
      }
    }
    const results = await runBigBadBotsChecks(new Crasher());
    expect(byName(results, "bigbadbots_act")[0]).toMatchObject({
      severity: "fail",
      message: expect.stringContaining("no fight logic yet"),
    });
    expect(byName(results, "bigbadbots_crash_every_tick")[0]?.severity).toBe("fail");
    expect(byName(results, "bigbadbots_bid")[0]?.severity).toBe("pass");
  });

  it("fails malformed answers and warns on corrected ones", async () => {
    class Sloppy extends BigBadBotsBot {
      override bid(state: sdk.AuctionState): Action {
        return Action.bid(state.me.credits + 50);
      }
      act(): Action {
        return Action.chooseBody("brawler");
      }
    }
    const results = await runBigBadBotsChecks(new Sloppy());
    expect(byName(results, "bigbadbots_bid")[0]?.severity).toBe("warn");
    expect(byName(results, "bigbadbots_act")[0]).toMatchObject({
      severity: "fail",
      message: expect.stringContaining("malformed"),
    });
  });

  it("catches process.exit() instead of exiting, and reports it", async () => {
    const realExit = process.exit;
    class Quitter extends BigBadBotsBot {
      act(): Action {
        process.exit(3);
      }
    }
    const results = await runBigBadBotsChecks(new Quitter());
    expect(process.exit).toBe(realExit);
    expect(byName(results, "bigbadbots_exit")[0]).toMatchObject({
      severity: "fail",
      message: expect.stringContaining("act() called process.exit(3)"),
    });
  });

  it("reports onMatchStart throwing, and keeps going", async () => {
    class BadStart extends Blocker {
      override onMatchStart(): void {
        throw new Error("setup failed");
      }
    }
    const results = await runBigBadBotsChecks(new BadStart());
    expect(byName(results, "bigbadbots_match_start")[0]).toMatchObject({ severity: "fail" });
    expect(byName(results, "bigbadbots_act")[0]?.severity).toBe("pass");
  });

  /** `bigbadbots_timing` for an `act` that takes `takes(state)` ms, on a fake clock. */
  async function timingWhenActTakes(takes: (state: FightState) => number) {
    vi.useFakeTimers({ toFake: ["performance"] });
    try {
      class Timed extends BigBadBotsBot {
        act(state: FightState): Action {
          vi.advanceTimersByTime(takes(state));
          return Action.act("idle");
        }
      }
      return byName(await runBigBadBotsChecks(new Timed()), "bigbadbots_timing")[0]!;
    } finally {
      vi.useRealTimers();
    }
  }

  it.each([
    [200, "pass"], // over the rule set's 100 ms, inside the platform's window
    [250, "pass"],
    [290, "warn"], // 64 ticks take 2,560 ms of the bank
    [310, "fail"], // they need 3,840 ms, more than the bank holds
  ])("runs the ticks on the platform's clock: %i ms each", async (ms, expected) => {
    const { severity, message } = await timingWhenActTakes(() => ms);
    expect(severity).toBe(expected);
    if (severity !== "pass") expect(message).toMatch(/250ms.*3000ms/);
  });

  it("spends the time bank over the ticks", async () => {
    const [first, second] = await loadBigBadBotsFixtures("act");
    const slow = new Set([first!.request.request_id]);
    const takes = (state: FightState) => (slow.has(state.requestId) ? 2000 : 1);
    expect(await timingWhenActTakes(takes)).toMatchObject({
      severity: "warn",
      message: expect.stringContaining("1 times in 64 ticks (slowest 2000ms) and left 1250 of"),
    });
    slow.add(second!.request.request_id); // alone it would fit too
    expect(await timingWhenActTakes(takes)).toMatchObject({
      severity: "fail",
      message: expect.stringMatching(/timeout_ms 1 times.*on 2 of 64 ticks/),
    });
  });

  it("does not fail a bot that watches its bank", async () => {
    const banks: number[] = [];
    const { severity } = await timingWhenActTakes(({ clock }) => {
      banks.push(clock!.myBankMs);
      return clock!.windowMs + Math.floor(clock!.myBankMs / 2);
    });
    expect(severity).toBe("warn");
    expect(banks[0]).toBe(3000);
    expect(banks[1]).toBe(1500);
    expect(banks.at(-1)).toBeLessThan(10);
  });

  it("accepts a plain decide() bot (validate --game bigbadbots)", async () => {
    const bot = {
      decide: (state: BigBadBotsTurnState) =>
        state.phase === "fight" ? Action.act("idle") : Action.bid(0),
    };
    const results = await runBigBadBotsChecks(bot);
    expect(byName(results, "bigbadbots_act")[0]?.severity).toBe("pass");
    expect(byName(results, "bigbadbots_choose_body")[0]?.severity).toBe("fail");
  });
});

// ---------------------------------------------------------------------------
// validateBot picks the Big Bad Bots profile
// ---------------------------------------------------------------------------

describe("validateBot on a Big Bad Bots bot", () => {
  it("runs the Big Bad Bots checks for a BigBadBotsBot subclass", async () => {
    const dir = await writeBot(
      "bbb_blocker",
      `
import { Action, BigBadBotsBot } from "@chipzen-ai/bot";

export class Blocker extends BigBadBotsBot {
  act(state) {
    return Action.act("block");
  }
}
`,
    );
    const results = await validateBot(dir, { checkConnectivity: true });
    expect(fails(results)).toEqual([]);
    const names = results.map((r) => r.name);
    expect(names).toContain("act_method");
    expect(names).toContain("bigbadbots_act");
    expect(names).not.toContain("decide_method");
    expect(byName(results, "connectivity")[0]?.severity).toBe("warn");
  });

  it("fails a BigBadBotsBot without act()", async () => {
    const dir = await writeBot(
      "bbb_no_act",
      `
import { Action, BigBadBotsBot } from "@chipzen-ai/bot";

export class Idle extends BigBadBotsBot {
  bid(state) {
    return Action.bid(0);
  }
}
`,
    );
    const results = await validateBot(dir);
    expect(byName(results, "act_method")[0]).toMatchObject({ severity: "fail" });
  });

  it("fails a bot whose image would start nothing: no main(), or no Dockerfile", async () => {
    const starter = readFileSync(path.join(STARTER, "bot.js"), "utf-8");
    const noMain = await writeBot("bbb_no_main", starter);
    const botJs = path.join(noMain, "bot.js");
    const source = await fs.readFile(botJs, "utf-8");
    await fs.writeFile(botJs, source.slice(0, source.indexOf("export async function main(")));
    const results = await validateBot(noMain);
    expect(byName(results, "entry_main")[0]).toMatchObject({ severity: "fail" });

    const noDockerfile = await writeBot("bbb_no_dockerfile", starter);
    await fs.rm(path.join(noDockerfile, "Dockerfile"));
    expect(fails(await validateBot(noDockerfile))).toEqual([
      expect.objectContaining({
        name: "dockerfile",
        message: expect.stringContaining("starters/bigbadbots/rusher"),
      }),
    ]);
  });

  it("--game bigbadbots runs the checks on a plain Bot through decide()", async () => {
    const dir = await writeBot(
      "bbb_plain",
      `
import { Action, Bot } from "@chipzen-ai/bot";

export class Plain extends Bot {
  decide(state) {
    switch (state.phase) {
      case "body_shop": return Action.chooseBody(state.offer[0].id);
      case "auction": return Action.bid(0);
      case "fitting": return Action.fit({});
      default: return Action.act("idle");
    }
  }
}
`,
    );
    const auto = await validateBot(dir);
    expect(auto.map((r) => r.name)).not.toContain("bigbadbots_act");
    const results = await validateBot(dir, { game: "bigbadbots" });
    expect(fails(results)).toEqual([]);
    expect(results.map((r) => r.name)).toContain("decide_method");
  });

  it("refuses an unknown game", async () => {
    const results = await validateBot(workDir, { game: "chess" as never });
    expect(results).toEqual([expect.objectContaining({ severity: "fail", name: "game" })]);
  });
});

// ---------------------------------------------------------------------------
// The JavaScript Rusher starter
// ---------------------------------------------------------------------------

describe("the JavaScript Rusher starter", () => {
  async function starterCopy(): Promise<string> {
    const source = readFileSync(path.join(STARTER, "bot.js"), "utf-8");
    return writeBot("rusher", source);
  }

  it("passes chipzen-sdk validate with no failure and no warning", async () => {
    const results = await validateBot(await starterCopy());
    expect(fails(results)).toEqual([]);
    expect(results.filter((r) => r.severity === "warn")).toEqual([]);
    for (const call of BIGBADBOTS_CALLS) {
      expect(byName(results, `bigbadbots_${call}`)[0]?.severity).toBe("pass");
    }
    expect(byName(results, "bot_class")[0]?.message).toBe("Found bot class: Rusher");
  });

  it("plays from the rule set: rushes in, then jabs once in range", async () => {
    const dir = await starterCopy();
    const { Rusher } = (await import(pathToFileURL(path.join(dir, "bot.js")).href)) as {
      Rusher: new () => BigBadBotsBot;
    };
    const bot = new Rusher();
    bot.onMatchStart({
      game_config: {
        ...BIGBADBOTS_VALIDATE_GAME_CONFIG,
        rule_set: {
          ...(BIGBADBOTS_VALIDATE_GAME_CONFIG.rule_set as Json),
          moves: {
            punch_high: { startup: 2, stamina: 6, damage: 6, reach: 1.0 },
            kick_high: { startup: 5, stamina: 14, damage: 13, reach: 1.4 },
          },
        },
      },
    });
    const [pair] = await loadBigBadBotsFixtures("act");
    const free = sdk.parseBigBadBotsTurnRequest(pair!.request) as FightState;
    const at = (distance: number) => bot.decide({ ...free, distance } as FightState).toWire().action;
    expect(at(8.0)).toBe("move_in");
    expect(at(free.me.strikeRange * 0.9)).toBe("punch_high");
  });

  it("ships the files a starter needs, and a non-root, digest-pinned Dockerfile", () => {
    const files = readdirSync(STARTER).sort();
    expect(files).toEqual([
      ".dockerignore",
      ".gitignore",
      "Dockerfile",
      "README.md",
      "bot.js",
      "log_cap.py",
      "package.json",
    ]);
    const dockerfile = readFileSync(path.join(STARTER, "Dockerfile"), "utf-8");
    const froms = [...dockerfile.matchAll(/^FROM\s+(\S+)/gm)].map((m) => m[1]!);
    expect(froms.length).toBe(2);
    for (const image of froms) expect(image).toMatch(/@sha256:[0-9a-f]{64}$/);
    expect(dockerfile).toMatch(/^USER 10001$/m);
    const pkg = JSON.parse(readFileSync(path.join(STARTER, "package.json"), "utf-8")) as Json;
    expect(pkg.type).toBe("module");
    expect(pkg.main).toBe("bot.js");
  });

  it("runs the bot under the pinned log-cap wrapper, with the bot command as CMD", () => {
    const dockerfile = readFileSync(path.join(STARTER, "Dockerfile"), "utf-8");
    expect(dockerfile).toContain("COPY log_cap.py /opt/chipzen/log_cap.py");
    expect(dockerfile).toContain("chmod 0444 /opt/chipzen/log_cap.py");
    expect(dockerfile).toMatch(
      /^ENTRYPOINT \["python3", "-I", "-S", "-u", "\/opt\/chipzen\/log_cap.py", "--"\]$/m,
    );
    expect(dockerfile).toMatch(/^CMD \["dumb-init", "\/bot\/bot"\]$/m);
    const pinned = readFileSync(path.join(REPO, "packages", "common", "log_cap.py.sha256"), "utf-8").trim();
    const copy = readFileSync(path.join(STARTER, "log_cap.py"));
    expect(createHash("sha256").update(copy).digest("hex")).toBe(pinned);
  });

  it("passes the Dockerfile check with its Dockerfile and wrapper in the folder", async () => {
    const results = await validateBot(await starterCopy());
    expect(fails(results)).toEqual([]);
    expect(byName(results, "bigbadbots_dockerfile")[0]?.severity).toBe("pass");
  });
});

// ---------------------------------------------------------------------------
// The Dockerfile must start the bot through the log-cap wrapper
// ---------------------------------------------------------------------------

describe("the Big Bad Bots Dockerfile check", () => {
  const GOOD_ENTRYPOINT = 'ENTRYPOINT ["python3", "-I", "-S", "-u", "/opt/chipzen/log_cap.py", "--"]';
  const GOOD = [
    "# syntax=docker/dockerfile:1.7",
    "FROM oven/bun:1-debian AS builder",
    "COPY package.json bot.js ./",
    "",
    "FROM debian:12-slim",
    "COPY --from=builder /build/bot /bot/bot",
    "COPY log_cap.py /opt/chipzen/log_cap.py",
    "RUN groupadd --system --gid 10001 bot \\",
    "    && chmod 0444 /opt/chipzen/log_cap.py",
    "USER 10001",
    GOOD_ENTRYPOINT,
    'CMD ["dumb-init", "/bot/bot"]',
    "",
  ].join("\n");

  async function dirWith(name: string, dockerfile: string | null, wrapper = true): Promise<string> {
    const dir = path.join(workDir, `dockerfile_${name}`);
    await fs.mkdir(dir, { recursive: true });
    if (dockerfile !== null) await fs.writeFile(path.join(dir, "Dockerfile"), dockerfile, "utf-8");
    if (wrapper) await fs.writeFile(path.join(dir, "log_cap.py"), "# the wrapper\n", "utf-8");
    return dir;
  }

  it("passes the starter's own Dockerfile and both interpreter spellings", async () => {
    expect((await checkBigBadBotsDockerfile(STARTER))[0]?.severity).toBe("pass");
    expect((await checkBigBadBotsDockerfile(await dirWith("good", GOOD)))[0]?.severity).toBe("pass");
    const python = GOOD.replace('["python3", "-I"', '["python", "-I"');
    expect((await checkBigBadBotsDockerfile(await dirWith("python", python)))[0]?.severity).toBe(
      "pass",
    );
    const intoDir = GOOD.replace(
      "COPY log_cap.py /opt/chipzen/log_cap.py",
      "COPY --chmod=0444 log_cap.py /opt/chipzen/",
    );
    expect((await checkBigBadBotsDockerfile(await dirWith("intodir", intoDir)))[0]?.severity).toBe(
      "pass",
    );
  });

  it("checks nothing without a Dockerfile", async () => {
    expect(await checkBigBadBotsDockerfile(await dirWith("none", null))).toEqual([]);
  });

  it.each([
    ['ENTRYPOINT ["dumb-init", "/bot/bot"]', "dumb-init"],
    ['ENTRYPOINT ["python3", "-u", "/opt/chipzen/log_cap.py", "--"]', '"-u"'],
    ["ENTRYPOINT python3 -I -S -u /opt/chipzen/log_cap.py --", "python3 -I"],
  ])("fails %s with the fix", async (entrypoint, shown) => {
    const dir = await dirWith(`ep_${shown.replace(/\W/g, "")}`, GOOD.replace(GOOD_ENTRYPOINT, entrypoint));
    const [result] = await checkBigBadBotsDockerfile(dir);
    expect(result?.severity).toBe("fail");
    expect(result?.message).toMatch(/^Big Bad Bots images must start through the log-cap wrapper: /);
    expect(result?.message).toContain(shown);
    expect(result?.message).toContain('["python3","-I","-S","-u","/opt/chipzen/log_cap.py","--"]');
    expect(result?.message).toContain("CMD");
  });

  it("fails a final stage with no ENTRYPOINT, no wrapper copy, or no wrapper file", async () => {
    const noEntrypoint = await dirWith("noep", GOOD.replace(GOOD_ENTRYPOINT + "\n", ""));
    expect((await checkBigBadBotsDockerfile(noEntrypoint))[0]?.message).toContain("sets no ENTRYPOINT");
    const noCopy = await dirWith("nocopy", GOOD.replace("COPY log_cap.py /opt/chipzen/log_cap.py\n", ""));
    expect((await checkBigBadBotsDockerfile(noCopy))[0]?.message).toContain("does not copy log_cap.py");
    const builderOnly = await dirWith(
      "builderonly",
      GOOD.replace("COPY log_cap.py /opt/chipzen/log_cap.py\n", "").replace(
        "COPY package.json bot.js ./",
        "COPY package.json bot.js ./\nCOPY log_cap.py /opt/chipzen/log_cap.py",
      ),
    );
    expect((await checkBigBadBotsDockerfile(builderOnly))[0]?.severity).toBe("fail");
    const noFile = await dirWith("nofile", GOOD, false);
    expect((await checkBigBadBotsDockerfile(noFile))[0]?.message).toContain("there is no log_cap.py");
  });

  it("is part of validateBot for a Big Bad Bots bot, and not for a poker bot", async () => {
    const b3 = await writeBot(
      "bbb_bad_dockerfile",
      `
import { Action, BigBadBotsBot } from "@chipzen-ai/bot";

export class Blocker extends BigBadBotsBot {
  act(state) {
    return Action.act("block");
  }
}
`,
    );
    await fs.writeFile(path.join(b3, "Dockerfile"), 'FROM debian:12-slim\nENTRYPOINT ["/bot/bot"]\n');
    expect(byName(await validateBot(b3), "bigbadbots_dockerfile")[0]?.severity).toBe("fail");

    const poker = await writeBot(
      "poker_with_dockerfile",
      `
import { Action, Bot } from "@chipzen-ai/bot";

export class Folder extends Bot {
  decide(state) {
    return Action.fold();
  }
}
`,
    );
    await fs.writeFile(path.join(poker, "Dockerfile"), 'FROM node:22\nENTRYPOINT ["node", "bot.js"]\n');
    const results = await validateBot(poker);
    expect(byName(results, "bigbadbots_dockerfile")).toEqual([]);
  });
});
