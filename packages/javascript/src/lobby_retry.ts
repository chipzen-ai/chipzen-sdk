/**
 * When to try the lobby again, and when to stop. Mirrors the Python SDK's
 * `chipzen.lobby_retry`.
 *
 * `runExternalBot` holds one lobby connection for as long as the bot runs. An
 * outage of the platform must not end the bot: it comes back when the lobby
 * does.
 *
 * - **Once the lobby has let this process in, it keeps trying**, with no limit.
 *   The first tries follow the {@link RetryPolicy}. When its
 *   `maxReconnectAttempts` are used up, the waits grow from 20 to 60 seconds.
 * - **Before that, the policy's limit holds**: a token the lobby refuses from
 *   the start, or a wrong URL, ends with an error. A platform that says it is
 *   not available (close 1013 or an HTTP 5xx) does not count toward the limit.
 * - **Some answers go to the long waits at once.** A refused token (4001) after
 *   a session that worked can still be a fault of the platform, but trying fast
 *   does not help. An HTTP 403 can be the limit of connections per minute,
 *   which every bot behind one address shares and which a fast retry only runs
 *   into again.
 * - **Some closes are final** ({@link LobbyClose.final}): no new try.
 * - `maxReconnectAttempts: 0` turns reconnecting off, always.
 *
 * Every wait is shortened at random by up to a quarter, so that bots that lost
 * the lobby at the same moment do not all come back at the same moment.
 */

import { TERMINAL_CLOSE_CODES } from "./close_codes.js";
import { BOT_ID_HINT } from "./connect.js";
import type { RetryPolicy } from "./retry.js";

/** The long waits: the first one, and the longest. */
const SLOW_BACKOFF_MS = 20_000;
const MAX_SLOW_BACKOFF_MS = 60_000;

/**
 * A session shorter than this does not reset the waits. Without it, a lobby
 * that lets a bot in and drops it at once would be tried twice a second.
 */
export const STABLE_SESSION_MS = 30_000;

const CLOSE_POLICY_VIOLATION = 1008;
const CLOSE_SERVICE_RESTART = 1012;
const CLOSE_TRY_AGAIN_LATER = 1013;
const CLOSE_REPLACED = 4000;
const CLOSE_AUTH_FAILED = 4001;
const CLOSE_TOKEN_REVOKED = 4002;

/**
 * What ended a try, as far as the next wait is concerned: a refused token
 * (4001); maybe too many connections (HTTP 403 or 429, or 1008); the platform
 * said that it is not available (1012, 1013, HTTP 5xx); or anything else.
 */
export type Cause = "dropped" | "token" | "blocked" | "unavailable";

/** How one lobby connection went: whether it was let in, and its close. */
export class LobbyClose {
  code: number | undefined;
  reason = "";
  private establishedAt: number | undefined;

  constructor(private readonly now: () => number = () => performance.now()) {}

  get established(): boolean {
    return this.establishedAt !== undefined;
  }

  markEstablished(): void {
    this.establishedAt ??= this.now();
  }

  /** Milliseconds since the lobby let us in. */
  lastedMs(): number {
    return this.establishedAt === undefined ? 0 : this.now() - this.establishedAt;
  }

  /** Another connection of this bot took over. 4000 is a missed heartbeat too. */
  get replaced(): boolean {
    return this.code === CLOSE_REPLACED && this.reason.toLowerCase().startsWith("replaced");
  }

  /** The URL holds something that is not a bot id. 4001 is a refused token too. */
  get invalidBotId(): boolean {
    return (
      this.code === CLOSE_AUTH_FAILED && this.reason.toLowerCase().startsWith("invalid bot_id")
    );
  }

  /**
   * True for a close after which a new try would get the same answer. 4002 is
   * sent only when the server has read that the token is revoked, so unlike
   * most 4001 it is never a fault of the platform.
   */
  get final(): boolean {
    return (
      this.invalidBotId ||
      (this.code !== undefined &&
        (this.code === CLOSE_TOKEN_REVOKED || TERMINAL_CLOSE_CODES.has(this.code)))
    );
  }

  cause(): Cause {
    switch (this.code) {
      case CLOSE_AUTH_FAILED:
        return "token";
      case CLOSE_POLICY_VIOLATION:
        return "blocked";
      case CLOSE_SERVICE_RESTART:
      case CLOSE_TRY_AGAIN_LATER:
        return "unavailable";
      default:
        return "dropped";
    }
  }

  /** The reason in words, for the log line of a try that failed. */
  text(): string {
    if (this.invalidBotId) {
      return `the lobby address does not hold a valid bot id, close code 4001. ${BOT_ID_HINT}`;
    }
    switch (this.code) {
      case CLOSE_AUTH_FAILED:
        return "the server closed it before its hello: invalid or revoked token?";
      case CLOSE_SERVICE_RESTART:
      case CLOSE_TRY_AGAIN_LATER:
        return `the platform is not available right now, close code ${this.code}`;
      case CLOSE_POLICY_VIOLATION:
        return "too many connection attempts from this address, close code 1008";
      case CLOSE_TOKEN_REVOKED:
        return "the token was revoked, or the bot or its account is disabled, close code 4002";
      case undefined:
        return "the connection was lost before the server's hello";
      default:
        return `the server closed it with code ${this.code}${this.reason ? `: ${this.reason}` : ""}`;
    }
  }
}

/** The cause of a connect that threw: the HTTP status, if there was one. */
export function causeOfError(err: Error): Cause {
  // The text the `ws` package gives a handshake answered with plain HTTP.
  const status = Number(/Unexpected server response: (\d{3})/.exec(err.message)?.[1]);
  if (status === 403 || status === 429) return "blocked";
  if (status >= 500) return "unavailable";
  return "dropped";
}

/** The rules above, as a counter. One per `runExternalBot` call. */
export class LobbyRetry {
  /** The lobby has let this process in at least once. */
  connected = false;
  /** Tries that failed since the last stable session. */
  failures = 0;
  /** Those that count toward the policy's limit. */
  counted = 0;
  private slow = 0;

  /** @param jitter The part of a wait that is really waited (tests fix it). */
  constructor(
    private readonly policy: RetryPolicy,
    private readonly jitter: () => number = () => 0.75 + Math.random() * 0.25,
  ) {}

  /** A connection the lobby had let in is over. */
  sessionEnded(lastedMs: number): void {
    this.connected = true;
    this.counted = 0;
    if (lastedMs >= STABLE_SESSION_MS) {
      this.failures = 0;
      this.slow = 0;
    }
  }

  /** Whether a try that ended with `cause` counts toward the limit. */
  limited(cause: Cause): boolean {
    return !this.connected && cause !== "unavailable";
  }

  /** Milliseconds to wait before the next try; `null` means give up. */
  nextWaitMs(cause: Cause): number | null {
    const limit = this.policy.maxReconnectAttempts;
    this.failures += 1;
    if (this.limited(cause)) this.counted += 1;
    if (limit === 0 || this.counted > limit) return null;
    let waitMs = this.policy.backoffMs(Math.min(this.failures, limit));
    if (
      this.failures > limit ||
      cause === "blocked" ||
      (cause === "token" && this.connected)
    ) {
      // A limited try stays at the first long wait.
      if (!this.limited(cause)) this.slow += 1;
      const slowMs = SLOW_BACKOFF_MS * 2 ** Math.min(Math.max(this.slow - 1, 0), 4);
      waitMs = Math.max(waitMs, Math.min(slowMs, MAX_SLOW_BACKOFF_MS));
    }
    return waitMs * this.jitter();
  }
}
