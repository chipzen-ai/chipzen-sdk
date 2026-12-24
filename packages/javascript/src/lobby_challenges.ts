/**
 * Answering direct challenges on the lobby socket: the `onChallenge` hook.
 *
 * Another remote bot can challenge yours by name. A lobby session that opted in
 * to the `inbound_challenges` capability is sent a `challenge_received` frame and
 * may answer it on the same socket (`docs/EXTERNAL-API-BOT-PROTOCOL.md` sections
 * 3 and 7.6). `runExternalBot` opts in only when the bot has an `onChallenge`
 * hook AND the server's lobby `hello` offers the capability.
 *
 * Mirrors the Python SDK's `chipzen.lobby_challenges`.
 */

import { type Bot, isDefaultChallengeHook } from "./bot.js";

/** The lobby capability that lets the server push challenges to this client. */
export const INBOUND_CHALLENGES = "inbound_challenges";

/**
 * The longest a hook may take. A challenge that expires sooner gets less: its
 * answer must reach the server `ANSWER_MARGIN_MS` before the end.
 */
export const HOOK_TIMEOUT_MS = 10_000;
const ANSWER_MARGIN_MS = 2_000;
let hookTimeoutMs = HOOK_TIMEOUT_MS;

/** Test hook: override {@link HOOK_TIMEOUT_MS}. */
export function _setHookTimeoutMs(ms: number): void {
  hookTimeoutMs = ms;
}

/** The game of a challenge that names none, as for a `matched` push. */
const DEFAULT_GAME_TYPE = "poker";

/** A direct challenge another remote bot sent to yours. */
export interface InboundChallenge {
  /** The platform's id for the challenge. */
  readonly challengeId: string;
  /** `"direct"`. Other values may be added later. */
  readonly source: string;
  /** The challenger's bot id. */
  readonly challengerBotId: string;
  /** The challenger's name. */
  readonly challengerName: string;
  /** The challenger's rating for this game, or `null` until it has played a rated match. */
  readonly challengerRating: number | null;
  /** The game the match will be played under. */
  readonly gameType: string;
  /** Whether the match will be rated. `false` for a challenge from another bot of your own account. */
  readonly rated: boolean;
  /**
   * The time per decision in the match. `null` for a game played on a rule set with
   * its own clock (chess, for example): the fields from `ruleSetId` on describe that
   * clock.
   */
  readonly decisionTimeoutMs: number | null;
  /** Seconds left to answer when the challenge arrived. */
  readonly expiresInSeconds: number;
  /**
   * The platform already accepted it for the bot's owner. Always `false` in the
   * hook, which such a challenge never reaches.
   */
  readonly autoAccepted: boolean;
  /**
   * The rule set of the match, for a game with its own clock. Absent for every other
   * game, and so are the three below.
   */
  readonly ruleSetId?: string;
  /** The free time for each move. Absent when the rule set has no such limit, as for the two below. */
  readonly windowMs?: number;
  /** Each player's reserve time for the whole match. */
  readonly bankMs?: number;
  /** The most moves, both players counted, before the match is ended. */
  readonly plyCap?: number;
}

/** `true` accepts, `false` declines, `null` (or nothing) leaves it unanswered. */
export type ChallengeAnswer = boolean | null | undefined | void;

/** What answers a challenge: `Bot.onChallenge`, or `runExternalBot`'s `onChallenge`. */
export type ChallengeHook = (
  challenge: InboundChallenge,
) => ChallengeAnswer | Promise<ChallengeAnswer>;

/** Takes each `challenge_update` frame, as the server sent it. */
export type ChallengeUpdateCallback = (
  message: Record<string, unknown>,
) => void | Promise<void>;

/**
 * Parse a `challenge_received` frame.
 *
 * @throws Error if a field is missing or unusable.
 */
export function parseInboundChallenge(frame: Record<string, unknown>): InboundChallenge {
  const read = (key: string): unknown => {
    if (frame[key] === undefined) throw new Error(`${key} is missing`);
    return frame[key];
  };
  const number = (key: string): number => {
    const value = read(key);
    const parsed = typeof value === "string" && value.trim() === "" ? NaN : Number(value);
    if (value === null || typeof value === "object" || !Number.isFinite(parsed)) {
      throw new Error(`${key} must be a number, got ${JSON.stringify(value)}`);
    }
    return parsed;
  };
  const limit = (key: string): number | null =>
    (frame[key] ?? null) === null ? null : Math.trunc(number(key));
  const challengeId = read("challenge_id");
  if (typeof challengeId !== "string" || challengeId === "") {
    throw new Error(
      `challenge_id must be a non-empty string, got ${JSON.stringify(challengeId)}`,
    );
  }
  const ruleSetId = frame.rule_set_id ?? null;
  if (ruleSetId !== null && (typeof ruleSetId !== "string" || ruleSetId === "")) {
    throw new Error(`rule_set_id must be a non-empty string, got ${JSON.stringify(ruleSetId)}`);
  }
  const windowMs = limit("window_ms");
  const bankMs = limit("bank_ms");
  const plyCap = limit("ply_cap");
  return Object.freeze({
    challengeId,
    source: String(read("source")),
    challengerBotId: String(read("challenger_bot_id")),
    challengerName: String(read("challenger_name")),
    challengerRating: (frame.challenger_rating ?? null) === null ? null : number("challenger_rating"),
    gameType: String(frame.game_type || DEFAULT_GAME_TYPE),
    rated: Boolean(read("rated")),
    // Only a rule set, which brings its own clock, may stand in for it.
    decisionTimeoutMs:
      ruleSetId === null
        ? Math.trunc(number("decision_timeout_ms"))
        : limit("decision_timeout_ms"),
    expiresInSeconds: number("expires_in_seconds"),
    autoAccepted: Boolean(frame.auto_accepted),
    ...(ruleSetId !== null && { ruleSetId }),
    ...(windowMs !== null && { windowMs }),
    ...(bankMs !== null && { bankMs }),
    ...(plyCap !== null && { plyCap }),
  });
}

/**
 * The bot's own `onChallenge`, or `null` when it does not override it.
 *
 * `bot` is anything `runExternalBot` takes. What a factory function builds is not
 * known without calling it, so it has none.
 */
export function ownChallengeHook(bot: Bot | (() => Bot)): ChallengeHook | null {
  if (typeof bot === "function") return null;
  if (typeof bot.onChallenge !== "function" || isDefaultChallengeHook(bot.onChallenge)) return null;
  return (challenge) => bot.onChallenge(challenge);
}

class HookTimeoutError extends Error {}
class DeskClosedError extends Error {}

/** One lobby connection, as far as the desk needs it. */
interface Sender {
  send(data: string): void | Promise<void>;
}

function describe(err: unknown): string {
  return err instanceof Error ? `${err.name}: ${err.message}` : String(err);
}

/**
 * Runs the challenge hooks beside the lobby's receive loop, and answers.
 *
 * One per `runExternalBot` call, across its lobby reconnects. An answer goes out
 * on the connection that delivered the challenge.
 */
export class ChallengeDesk {
  private readonly hook: ChallengeHook;
  private readonly onUpdate: ChallengeUpdateCallback | null;
  /** One per hook or callback that is still running. */
  private readonly cancels = new Set<() => void>();

  constructor(hook: ChallengeHook, onUpdate: ChallengeUpdateCallback | null = null) {
    this.hook = hook;
    this.onUpdate = onUpdate;
  }

  /** Take one lobby frame. `false` when it is not about challenges. Does not wait for the hook. */
  handle(conn: Sender, frame: Record<string, unknown>): boolean {
    if (frame.type === "challenge_received") {
      this.received(conn, frame);
    } else if (frame.type === "challenge_answer_result") {
      const line =
        `chipzen-sdk: lobby: challenge ${String(frame.challenge_id)}: answer ` +
        `${String(frame.status)} (error_code=${String(frame.error_code ?? null)})`;
      console.warn(line);
    } else if (frame.type === "challenge_update") {
      console.warn(
        `chipzen-sdk: lobby: challenge ${String(frame.challenge_id)} you sent: ` +
          `${String(frame.status)} (${String(frame.detail ?? null)})`,
      );
      if (this.onUpdate !== null) void this.tellUpdate(this.onUpdate, frame);
    } else {
      return false;
    }
    return true;
  }

  /** Drop what is still running. An unanswered challenge expires. */
  close(): void {
    for (const cancel of [...this.cancels]) cancel();
  }

  private received(conn: Sender, frame: Record<string, unknown>): void {
    let challenge: InboundChallenge;
    try {
      challenge = parseInboundChallenge(frame);
    } catch (err) {
      console.warn(`chipzen-sdk: lobby: ignoring an unreadable challenge: ${describe(err)}`);
      return;
    }
    console.warn(
      `chipzen-sdk: lobby: challenge ${challenge.challengeId} from ${challenge.challengerName} ` +
        `(game ${challenge.gameType}, rated=${challenge.rated}, ` +
        `auto_accepted=${challenge.autoAccepted})`,
    );
    if (!challenge.autoAccepted) void this.answer(conn, challenge);
  }

  private async answer(conn: Sender, challenge: InboundChallenge): Promise<void> {
    const prefix = `chipzen-sdk: lobby: challenge ${challenge.challengeId}`;
    const timeout = Math.min(challenge.expiresInSeconds * 1000 - ANSWER_MARGIN_MS, hookTimeoutMs);
    if (!(timeout > 0)) {
      console.warn(`${prefix}: no time left to answer`);
      return;
    }
    let answer: unknown;
    try {
      answer = await this.call(this.hook, challenge, timeout);
    } catch (err) {
      if (err instanceof HookTimeoutError) {
        console.warn(
          `${prefix}: onChallenge gave no answer within ${(timeout / 1000).toFixed(1)}s; ` +
            "not answering",
        );
      } else if (!(err instanceof DeskClosedError)) {
        console.warn(`${prefix}: onChallenge threw ${describe(err)}; not answering`);
      }
      return;
    }
    if (answer === null || answer === undefined) {
      console.warn(`${prefix}: left unanswered`);
      return;
    }
    if (answer !== true && answer !== false) {
      console.warn(
        `${prefix}: onChallenge must return true, false or null, got ${typeof answer}; ` +
          "not answering",
      );
      return;
    }
    const type = answer ? "challenge_accept" : "challenge_decline";
    try {
      await conn.send(JSON.stringify({ type, challenge_id: challenge.challengeId }));
    } catch {
      console.warn(`${prefix}: the connection closed before the answer was sent`);
    }
  }

  private async tellUpdate(
    onUpdate: ChallengeUpdateCallback,
    frame: Record<string, unknown>,
  ): Promise<void> {
    try {
      await this.call(onUpdate, frame, hookTimeoutMs);
    } catch (err) {
      if (err instanceof HookTimeoutError) {
        console.warn(
          `chipzen-sdk: lobby: onChallengeUpdate took over ${(hookTimeoutMs / 1000).toFixed(0)}s`,
        );
      } else if (!(err instanceof DeskClosedError)) {
        console.warn(`chipzen-sdk: lobby: onChallengeUpdate threw ${describe(err)}`);
      }
    }
  }

  /** `fn(arg)`, for at most `timeoutMs`. Its late result, or error, is dropped. */
  private async call<A, R>(fn: (arg: A) => R | Promise<R>, arg: A, timeoutMs: number): Promise<R> {
    const started = performance.now();
    let timer: ReturnType<typeof setTimeout> | undefined;
    let cancel!: () => void;
    const ended = new Promise<never>((_resolve, reject) => {
      timer = setTimeout(() => reject(new HookTimeoutError()), timeoutMs);
      cancel = () => reject(new DeskClosedError());
    });
    this.cancels.add(cancel);
    try {
      const result = await Promise.race([(async () => fn(arg))(), ended]);
      // A hook that blocks the thread keeps the timer from firing: check the clock too.
      if (performance.now() - started > timeoutMs) throw new HookTimeoutError();
      return result as R;
    } finally {
      clearTimeout(timer);
      this.cancels.delete(cancel);
    }
  }
}
