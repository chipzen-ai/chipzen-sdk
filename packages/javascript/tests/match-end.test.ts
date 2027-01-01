/**
 * The one line a remote match logs when it ends (`src/match_end.ts`).
 *
 * `packages/common/match_end_cases.json` holds the messages and their lines; the
 * Python and Rust tests read it too.
 */

import fs from "node:fs";
import path from "node:path";

import { afterEach, beforeEach, describe, expect, it, type MockInstance, vi } from "vitest";

import { Bot } from "../src/bot.js";
import {
  _setLobbyRecvTimeoutMs,
  type MatchResult,
  runExternalBot,
  type Transport,
} from "../src/external.js";
import { MatchEndLog, matchEndText, ownSeat } from "../src/match_end.js";
import { Action } from "../src/models.js";
import { RetryPolicy } from "../src/retry.js";

type Frame = Record<string, unknown>;
interface Case {
  name: string;
  game_type: string | null;
  seat: number | null;
  end: Frame;
  text: string;
}

const shared = JSON.parse(
  fs.readFileSync(path.resolve(__dirname, "../../common/match_end_cases.json"), "utf-8"),
) as { cases: Case[]; seats: Array<{ message: Frame; seat: number | null }> };

const named = (name: string): Case => shared.cases.find((c) => c.name === name)!;

/** Every game's real messages, plus some that a broken server could send. */
const GAMES = ["poker", "draw27", "ofc", "chess", "fogofwar", "bigbadbots"];
const played = [
  ...shared.cases.filter((c) => GAMES.includes(c.name.split(":")[0]!)),
  ...[
    "cancelled",
    "server error",
    "no results",
    "nothing in it",
    "results is a list of junk",
    "results is a text",
    "finishing_order is an object",
    "total_hands_played is a huge number",
    "terminal_status is an object",
    "reason is a list of junk",
    "control characters in a code",
  ].map(named),
];

let warn: MockInstance;
beforeEach(() => {
  _setLobbyRecvTimeoutMs(5);
  warn = vi.spyOn(console, "warn").mockImplementation(() => {});
});
afterEach(() => {
  _setLobbyRecvTimeoutMs(2000);
  vi.restoreAllMocks();
});

const lines = (): unknown[] => warn.mock.calls.map((call) => call[0] as unknown);

class FoldBot extends Bot {
  decide(): Action {
    return Action.fold();
  }
}

/** A step of a script: waits before the next frame. */
type Step = () => Promise<void>;

/** Plays the scripts of each match's connections, one after the other. */
async function run(
  lobby: Array<Frame | Step>,
  matches: Record<string, Array<Array<Frame | Step>>>,
  maxMatches: number,
): Promise<MatchResult[]> {
  const transport: Transport = async (url) => {
    const id = url.split("/ws/external/match/")[1]?.split("/")[0];
    const script = id === undefined ? [...lobby] : [...matches[id]!.shift()!];
    const next = async (): Promise<string | null> => {
      const item = script.shift();
      if (typeof item === "function") {
        await item();
        return next();
      }
      if (item !== undefined) return JSON.stringify(item);
      // A match connection is lost; the lobby stays open.
      return id === undefined ? new Promise(() => {}) : null;
    };
    return { send: () => {}, close: () => {}, reader: { next } };
  };
  return runExternalBot(new FoldBot(), {
    url: "wss://example.test/ws/external/bot/b1",
    token: "cz_extbot_x",
    config: null,
    retryPolicy: new RetryPolicy({ initialBackoffMs: 1, maxBackoffMs: 1 }),
    maxMatches,
    transport,
  });
}

const matched = (id: string, game: string | null = null): Frame => ({
  type: "matched",
  match_id: id,
  gateway_ws_url: `/ws/external/match/${id}/p1`,
  ...(game === null ? {} : { game_type: game }),
});
const hello = (): Frame => ({ type: "hello", selected_version: "1.0" });
const start = (own: number | null): Frame => ({
  type: "match_start",
  seats: [0, 1, 2, 3, 4, 5].map((seat) => ({ seat, is_self: seat === own })),
});
const ending = (c: Case, id = "m1"): Frame => ({ ...c.end, type: "match_end", match_id: id });

describe("the text", () => {
  it.each(shared.cases.map((c) => [c.name, c] as const))("%s", (_name, c) => {
    expect(matchEndText(c.end, c.seat, c.game_type)).toBe(c.text);
  });

  it.each(shared.seats.map((c) => [JSON.stringify(c.message), c] as const))(
    "the seat in %s",
    (_name, c) => {
      expect(ownSeat(c.message)).toBe(c.seat);
    },
  );
});

describe("the line", () => {
  it.each(played.map((c) => [c.name, c] as const))("%s", async (_name, c) => {
    const end = ending(c);
    const results = await run(
      [hello(), matched("m1", c.game_type)],
      { m1: [[hello(), start(c.seat), end]] },
      1,
    );
    expect(lines()).toEqual([`chipzen-sdk: match m1: ${c.text}`]);
    expect(results).toEqual([{ matchId: "m1", end }]);
  });

  it("comes once after a reconnect that does not name the seat", async () => {
    const c = named("poker: won");
    const matches = { m1: [[hello(), start(1)], [hello(), ending(c)]] };
    await run([hello(), matched("m1")], matches, 1);
    expect(matches.m1).toEqual([]);
    expect(lines()).toEqual(["chipzen-sdk: match m1: ended, you won after 237 hands"]);
  });

  it("does not come again when the lobby offers the match again", async () => {
    const c = named("poker: won");
    const pause: Step = () => new Promise((resolve) => setTimeout(resolve, 30));
    const gateway = { m1: [0, 1].map(() => [hello(), start(1), ending(c)]) };
    const results = await run([hello(), matched("m1"), pause, matched("m1")], gateway, 2);
    expect(results).toHaveLength(2);
    expect(lines()).toEqual(["chipzen-sdk: match m1: ended, you won after 237 hands"]);
  });

  it("still comes after the relay closed the connection without a result", async () => {
    const won = named("poker: won");
    const pause: Step = () => new Promise((resolve) => setTimeout(resolve, 30));
    const gateway = {
      m1: [named("the relay's own message"), won].map((c) => [hello(), start(1), ending(c)]),
    };
    await run([hello(), matched("m1"), pause, matched("m1")], gateway, 2);
    expect(lines()).toEqual([
      "chipzen-sdk: match m1: connection closed by the server, result not known",
      "chipzen-sdk: match m1: ended, you won after 237 hands",
    ]);
  });

  it("names the match when two run side by side", async () => {
    const c = named("poker: lost");
    // m1 starts first and ends last, and has another seat.
    const secondOver: Step = async () => {
      await vi.waitFor(() => expect(lines()).toHaveLength(1));
    };
    await run(
      [hello(), matched("m1"), matched("m2")],
      {
        m1: [[hello(), start(0), secondOver, ending(c)]],
        m2: [[hello(), start(1), ending(c, "m2")]],
      },
      2,
    );
    expect(lines()).toEqual([
      "chipzen-sdk: match m2: ended, you lost after 48 hands",
      "chipzen-sdk: match m1: ended, you won after 48 hands",
    ]);
  });

  it("changes nothing when it cannot be written", async () => {
    warn.mockImplementation(() => {
      throw new Error("no log today");
    });
    const end = ending(named("poker: won"));
    const results = await run([hello(), matched("m1")], { m1: [[hello(), start(1), end]] }, 1);
    expect(warn).toHaveBeenCalledTimes(1);
    expect(results).toEqual([{ matchId: "m1", end }]);
  });

  it("never throws", () => {
    const ends = new MatchEndLog();
    const hostile = new Proxy({}, { get: () => { throw new Error("no"); } });
    [null, 3, "x", [], hostile].forEach((end, i) => ends.tell(`m${i}`, end as Frame, 1));
    ends.tell(`a\nb${"x".repeat(500)}`, {}, 1);
    expect(lines()).toEqual([
      ...[0, 1, 2, 3, 4].map((i) => `chipzen-sdk: match m${i}: ended`),
      `chipzen-sdk: match a?b${"x".repeat(77)}...: ended`,
    ]);
  });
});
