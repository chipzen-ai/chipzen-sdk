/**
 * External-API remote-play entry point: {@link runExternalBot}.
 *
 * Where `runBot` connects a bot to a *known* match URL (the
 * containerized/upload path — the platform's executor hands the container
 * its `/ws/match/{matchId}/{participantId}` URL), this module implements
 * the **external-API remote-play** path: a developer runs their bot on
 * their own machine, authenticates with a long-lived `cz_extbot_` token,
 * and the platform matches and dispatches them like any other competitor.
 *
 * The flow:
 *
 *     lobby WS  /ws/external/bot/{botId}      (token in authenticate frame)
 *         -> one optional client hello after the server's hello
 *            (client_name, client_version, capabilities, supported_games)
 *         -> "matched" notify (carries matchId + gatewayWsUrl)
 *         -> per-match gateway WS /ws/external/match/{mid}/{pid}
 *                                  (token in Sec-WebSocket-Protocol header)
 *         -> two-layer bot handshake + game loop to match_end
 *
 * The **match data plane is identical** to the containerized path, so the
 * game loop here reuses `_runSession` from `client.ts` verbatim — the only
 * external-API-specific code is the lobby connection and the per-match
 * gateway handshake. A developer writes ONE `Bot` subclass and it works on
 * both paths.
 *
 * The lobby is held open for the bot's whole session and each `matched`
 * plays in its own task (Promise), so the 15-second lobby heartbeat is
 * answered even while a multi-minute match is in flight. This is what lets
 * a single connection serve a whole tournament (the bot is "checked in"
 * via lobby presence and matched once per round).
 *
 * The lobby also watches its own liveness (see `lobby_liveness.ts`): a lobby
 * that hears nothing at all for `lobbySilenceTimeoutMs` is dropped and
 * reconnected, which catches a half-open socket after the host sleeps
 * (chipzen-ai/chipzen-sdk#136). A lobby that was reached once is tried again
 * for as long as the process runs, so that a bot comes back after an outage of
 * the platform (see `lobby_retry.ts`).
 *
 * Mirrors the Python SDK's `chipzen.external`, including the reconnect
 * fix: a dropped gateway socket RECONNECTS and resumes; match-task
 * ownership is hoisted to the top level so a lobby reconnect doesn't kill
 * in-flight matches; teardown drains-then-cancels, never orphaning a task.
 */

import WebSocket from "ws";

import type { Bot } from "./bot.js";
import {
  _ownGames,
  _NodeWebSocketReader,
  _BigBadBotsSeat,
  _runSession,
  _seatReplacedLog,
  type AsyncMessageReader,
  BotDecisionError,
  SeatReplacedError,
} from "./client.js";
import { _protocolCloseLog, ProtocolCloseError } from "./close_codes.js";
import { _surviveClosedOutput } from "./closed_output.js";
import {
  type ChipzenConfig,
  loadChipzenConfig,
  resolveToken,
} from "./config.js";
import { connectToChipzen, type EnvName } from "./connect.js";
import {
  ChallengeDesk,
  type ChallengeHook,
  type ChallengeUpdateCallback,
  INBOUND_CHALLENGES,
  ownChallengeHook,
} from "./lobby_challenges.js";
import {
  LOBBY_STATE,
  type LobbyControl,
  type LobbyStateCallback,
  REASON_CONNECTED,
  reportState,
} from "./lobby_state.js";
import {
  _lobbySilenceLog,
  LobbyLiveness,
  resolveLobbySilenceTimeoutMs,
} from "./lobby_liveness.js";
import { causeOfError, LobbyClose, LobbyRetry } from "./lobby_retry.js";
import { MatchEndLog } from "./match_end.js";
import { DEFAULT_RETRY_POLICY, RetryPolicy } from "./retry.js";
import { VERSION } from "./version.js";

/**
 * Sentinel subprotocol that marks the `cz_extbot_` token in the
 * `Sec-WebSocket-Protocol` header (CZ issue 2932 moved the token off the
 * query string, where it leaked into proxy access logs). Must match the
 * value the platform's api gateway expects.
 */
export const BOT_TOKEN_SUBPROTOCOL = "chipzen-bot-token";

/**
 * How long the lobby loop blocks on a single `reader.next()` before waking
 * to re-check the stop signal. Short enough that a stop is honored
 * promptly; long enough that the loop isn't a busy-wait. Mutable so tests
 * can shrink it.
 */
export let LOBBY_RECV_TIMEOUT_MS = 2000;

/** Test hook: override {@link LOBBY_RECV_TIMEOUT_MS}. */
export function _setLobbyRecvTimeoutMs(ms: number): void {
  LOBBY_RECV_TIMEOUT_MS = ms;
}

/**
 * On teardown, how long to let still-in-flight matches finish before
 * cancelling them, so nothing is left orphaned.
 */
export const MATCH_DRAIN_GRACE_MS = 5000;

/**
 * Build the `Sec-WebSocket-Protocol` offer that carries the bot token.
 *
 * Returns `[sentinel, token]` — the sentinel marks "the next value is my
 * bot token". The api gateway extracts the token from this header (so it
 * never appears in any access log / URL) and echoes the sentinel back on
 * accept.
 */
export function botTokenSubprotocols(token: string): [string, string] {
  return [BOT_TOKEN_SUBPROTOCOL, token];
}

function normaliseBase(url: string): string {
  // Strip path/query/fragment, keeping scheme + authority only. Tolerate a
  // bare `host:port` without a scheme (defaults to wss).
  try {
    const u = new URL(url);
    return `${u.protocol}//${u.host}`;
  } catch {
    // Not a parseable absolute URL; treat the whole thing as host[:port].
    const host = url.replace(/\/+$/, "");
    return `wss://${host}`;
  }
}

/**
 * Resolve the `matched.gateway_ws_url` path against the lobby origin.
 *
 * The `matched` notification carries `gateway_ws_url` as a *path*
 * (`/ws/external/match/{mid}/{pid}`). The `cz_extbot_` token is NOT on the
 * query string — it travels in the `Sec-WebSocket-Protocol` header. A
 * future server that returns a full URL is passed through unchanged.
 */
export function resolveGatewayUrl(lobbyUrl: string, gatewayWsPath: string): string {
  if (gatewayWsPath.startsWith("ws://") || gatewayWsPath.startsWith("wss://")) {
    // Absolute URL from the server: honor it only if it stays on the same
    // origin as the lobby and doesn't downgrade wss -> ws. Otherwise the bot
    // token could be sent to an attacker-/misconfig-supplied host (or in
    // cleartext). A relative path is re-anchored to the lobby origin below, so
    // it's inherently same-origin.
    const lobby = new URL(normaliseBase(lobbyUrl));
    const gateway = new URL(gatewayWsPath);
    const downgrade = lobby.protocol === "wss:" && gateway.protocol !== "wss:";
    if (gateway.host !== lobby.host || downgrade) {
      throw new Error(
        `refusing gateway URL ${gatewayWsPath}: cross-origin or insecure relative to ` +
          `lobby ${lobby.protocol}//${lobby.host} (the bot token must not be sent to a ` +
          `different host or in cleartext)`,
      );
    }
    return gatewayWsPath;
  }
  return `${normaliseBase(lobbyUrl)}${gatewayWsPath}`;
}

/** Parse a WS frame into an object (`{}` on non-object / bad JSON). */
function loads(raw: string): Record<string, unknown> {
  try {
    const msg = JSON.parse(raw) as unknown;
    return msg !== null && typeof msg === "object" && !Array.isArray(msg)
      ? (msg as Record<string, unknown>)
      : {};
  } catch {
    return {};
  }
}

/** Whether the server's lobby `hello` lists `capability`. */
function offers(serverHello: Record<string, unknown>, capability: string): boolean {
  return Array.isArray(serverHello.capabilities) && serverHello.capabilities.includes(capability);
}

/**
 * Send the optional client `hello` on the lobby socket, best effort.
 *
 * Sent once per lobby connection, after the server `hello`
 * (`docs/EXTERNAL-API-BOT-PROTOCOL.md` section 3, step 4). It tells the platform
 * which client and version is connected and which lobby capabilities it supports.
 * A server that predates it drops the frame, so it never changes how the bot is
 * matched. Declaring a capability tells the server it may send frames that depend
 * on it, so `capabilities` holds only what this session handles and the server
 * offered.
 *
 * It is NOT part of the `authenticate` frame: that frame's strict field check
 * closes the socket with 4001 on a server that does not know a field.
 *
 * The server may already have closed the socket right after its own `hello` (an
 * `evict` and a close, for example). That must not change how the session ends, so
 * a failed send is ignored: the next read still delivers what arrived before it.
 */
async function sendLobbyClientHello(
  conn: ExternalConnection,
  clientName: string,
  clientVersion: string,
  capabilities: readonly string[],
  supportedGames: readonly string[],
): Promise<void> {
  try {
    await conn.send(
      JSON.stringify({
        type: "hello",
        client_name: clientName,
        client_version: clientVersion,
        capabilities,
        // Left out when empty: the server reads that as "poker only".
        ...(supportedGames.length > 0 && { supported_games: supportedGames }),
      }),
    );
  } catch {
    // Read on.
  }
}

/** A factory that produces a fresh {@link Bot} per match (or returns the same one). */
export type BotFactory = () => Bot;

/**
 * Normalize the `bot` argument into a per-match instance factory.
 *
 * Accepts either:
 *
 * - a `Bot` **instance** — reused for every match (correct for the common
 *   case of sequential tournament matches), or
 * - a **callable** returning a fresh `Bot` (a factory function) — a new
 *   instance per match, the right choice for overlapping matches with
 *   per-match mutable state.
 *
 * (TS class constructors are also callable; passing `MyBot` works, but the
 * idiomatic JS form is `() => new MyBot()`.)
 */
export function asFactory(bot: Bot | BotFactory): BotFactory {
  // A Bot instance has a `decide` method; a factory function does not (it
  // returns one when called). Disambiguate on `decide`.
  if (bot && typeof (bot as Bot).decide === "function") {
    const instance = bot as Bot;
    return () => instance;
  }
  if (typeof bot === "function") {
    return bot as BotFactory;
  }
  throw new TypeError(
    "runExternalBot(bot=...) must be a Bot instance or a callable returning one, " +
      `got ${typeof bot}.`,
  );
}

/** `make`, except that the first bot it returns is `first`. */
function firstThen(first: Bot, make: BotFactory): BotFactory {
  let ready: Bot | null = first;
  return () => {
    const bot = ready ?? make();
    ready = null;
    return bot;
  };
}

// ---------------------------------------------------------------------------
// Transport — injectable so tests can drive the lobby/gateway without a
// real network (mirrors the Python tests' monkeypatch of websockets.connect).
// ---------------------------------------------------------------------------

/** A connected WS-shaped object the lobby loop / `_runSession` drive. */
export interface ExternalConnection {
  /** Send a string frame. */
  send(data: string): void | Promise<void>;
  /** Pull-based message reader; resolves `null` when the socket closes. */
  reader: AsyncMessageReader;
  /** Close the underlying socket. */
  close(): void;
  /**
   * Drop the TCP connection without a close handshake. Used on a lobby that
   * has gone silent: a half-open socket never answers a close frame. Optional;
   * a connection without it is closed with {@link close}.
   */
  abort?(): void;
}

/** Options handed to a {@link Transport} on connect. */
export interface TransportConnectOptions {
  /** WS `User-Agent` header value. */
  userAgent: string;
  /**
   * Sec-WebSocket-Protocol offer (gateway leg carries `[sentinel, token]`).
   * Omitted for the lobby leg.
   */
  subprotocols?: string[];
}

/** Opens WS connections for the external path. Injectable for tests. */
export type Transport = (
  url: string,
  options: TransportConnectOptions,
) => Promise<ExternalConnection>;

const MAX_WS_PAYLOAD = 2 ** 24; // 16 MiB — large round_result / deck_reveal frames.

/** Default transport: a real `ws.WebSocket`. */
const defaultTransport: Transport = async (url, options) => {
  const ws = new WebSocket(url, options.subprotocols ?? [], {
    headers: { "User-Agent": options.userAgent },
    maxPayload: MAX_WS_PAYLOAD,
  });
  // Before waiting for `open`: the server's first frame can arrive with the
  // upgrade, and nobody would be listening yet (chipzen-ai/chipzen-sdk#383).
  const reader = new _NodeWebSocketReader(ws);
  await new Promise<void>((resolve, reject) => {
    const onOpen = (): void => {
      ws.removeListener("error", onError);
      resolve();
    };
    const onError = (err: Error): void => {
      ws.removeListener("open", onOpen);
      reject(err);
    };
    ws.once("open", onOpen);
    ws.once("error", onError);
  });
  return {
    send: (data: string) => ws.send(data),
    reader,
    close: () => {
      if (ws.readyState !== WebSocket.CLOSED && ws.readyState !== WebSocket.CLOSING) {
        ws.close();
      }
    },
    abort: () => ws.terminate(),
  };
};

/**
 * Backoff sleep. Indirected through a module-level binding so tests can
 * replace it with an instant, recording stub (mirrors the Python tests'
 * monkeypatch of `asyncio.sleep`).
 */
let sleep = (ms: number): Promise<void> => new Promise((r) => setTimeout(r, ms));

/** Test hook: replace the backoff sleep (e.g. to record delays instantly). */
export function _setSleep(fn: (ms: number) => Promise<void>): void {
  sleep = fn;
}

/** Test hook: restore the default real backoff sleep. */
export function _resetSleep(): void {
  sleep = (ms: number): Promise<void> => new Promise((r) => setTimeout(r, ms));
}

/** The longest single sleep between two lobby tries. */
const LOBBY_WAIT_SLICE_MS = 1000;

/**
 * Wait before the next lobby try, in slices: a session that is over (its last
 * match just ended) does not wait it out, and leaves no long timer behind that
 * would keep the process alive.
 */
async function waitUnlessStopped(ms: number, stop: { value: boolean }): Promise<void> {
  for (let left = ms; left > 0 && !stop.value; left -= LOBBY_WAIT_SLICE_MS) {
    await sleep(Math.min(left, LOBBY_WAIT_SLICE_MS));
  }
}

/**
 * Wait up to `timeoutMs` for a pending lobby read; `undefined` if the timeout
 * elapsed first.
 *
 * The caller passes the SAME pending `reader.next()` promise again after a
 * timeout instead of calling `next()` anew. A `next()` that lost the race is
 * still queued on the reader and takes the next frame; a fresh call would
 * queue behind it, and that frame would go to a promise nobody awaits.
 */
async function recvWithTimeout(
  read: Promise<string | null>,
  timeoutMs: number,
): Promise<string | null | undefined> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  const timeout = new Promise<undefined>((resolve) => {
    timer = setTimeout(() => resolve(undefined), timeoutMs);
  });
  try {
    return await Promise.race([read, timeout]);
  } finally {
    if (timer) clearTimeout(timer);
  }
}

/** Per-match result recorded by the session. */
export interface MatchResult {
  matchId: string | null;
  end: Record<string, unknown> | null;
  /**
   * Set when the server ended the match with a terminal 4xxx close
   * (`close_codes.ts`, for example `4013`); `end` is then `null`.
   */
  closeCode?: number;
  /** The server's close reason that went with {@link closeCode}. */
  closeReason?: string;
}

/**
 * A match-play Promise with a `done` flag so the lobby loop can prune
 * settled tasks from the shared list across reconnects (mirrors Python's
 * `match_tasks[:] = [t for t in match_tasks if not t.done()]`).
 */
interface MatchTask {
  promise: Promise<void>;
  done: boolean;
  /** How a repeat `matched` finds this task. */
  matchId: string;
}

interface PlayMatchParams {
  gatewayUrl: string;
  matchId: string;
  token: string;
  bot: Bot;
  policy: RetryPolicy;
  clientName: string;
  clientVersion: string;
  safeMode: boolean;
  supportedGames: readonly string[] | null;
  userAgent: string;
  transport: Transport;
  /** The game the `matched` message named; none means poker. */
  gameType: unknown;
  ends: MatchEndLog;
}

/**
 * Play one match end-to-end over the per-match gateway WS, reconnecting
 * across a mid-match drop.
 *
 * Opens the gateway WS (token in the `Sec-WebSocket-Protocol` header) and
 * hands off to `_runSession` for the two-layer handshake + game loop —
 * the exact data-plane code the containerized path runs.
 *
 * If the socket drops before `match_end`, reconnect (bounded by `policy`)
 * and let the platform's reconnect-resume re-deliver the pending turn:
 * `_runSession` already consumes the server `reconnected` frame and
 * replays its `pending_request`, and the same `bot` instance carries its
 * state across the gap.
 *
 * Returns the `match_end` payload, or `null` if the match could not be
 * completed within the reconnect budget. `ends` logs how the match ended.
 *
 * Throws {@link BotDecisionError} (safeMode=false) without retrying — a
 * deterministic bot bug is terminal.
 *
 * Throws {@link SeatReplacedError}, after logging one line, on a `4000`
 * close (or the `replaced_by_new_connection` error frame before it): another
 * connection of this bot took the seat over. That is not a drop.
 * Reconnecting would take the seat back, and two live copies of one bot
 * would trade it forever, so the match's task ends with no result.
 *
 * Throws {@link ProtocolCloseError}, after logging one line with the code and
 * reason, on a terminal 4xxx close (`4013` no mutually supported protocol
 * version, ...): the server would refuse a reconnect the same way.
 */
async function playOneMatch(params: PlayMatchParams): Promise<Record<string, unknown> | null> {
  const { gatewayUrl, matchId, token, bot, policy, transport } = params;
  let attempt = 0;
  const bigBadBots = new _BigBadBotsSeat();
  const seatSeen: { seat: number | null } = { seat: null };
  for (;;) {
    let conn: ExternalConnection | null = null;
    let reason: string;
    try {
      conn = await transport(gatewayUrl, {
        userAgent: params.userAgent,
        subprotocols: botTokenSubprotocols(token),
      });
      // The inner leg's token is the gateway's internal JWT (authoritative);
      // the executor ignores the value we send, but the authenticate frame
      // MUST be first. _runSession sends an empty token when token+ticket
      // are both null.
      const end = await _runSession(
        conn,
        bot,
        {
          matchId,
          token: null,
          ticket: null,
          clientName: params.clientName,
          clientVersion: params.clientVersion,
          safeMode: params.safeMode,
          supportedGames: params.supportedGames,
          bigBadBots,
          seatSeen,
        },
        conn.reader,
      );
      if (end !== null) {
        params.ends.tell(matchId, end, seatSeen.seat, params.gameType);
        return end; // clean match_end — done
      }
      // _runSession returned null: the socket closed without a match_end
      // (a drop). Try to resume.
      reason = "closed without match_end";
    } catch (err) {
      if (err instanceof SeatReplacedError) {
        console.warn(_seatReplacedLog(matchId));
        throw err; // the seat is held elsewhere — never reconnect-retry
      }
      if (err instanceof ProtocolCloseError) {
        console.error(_protocolCloseLog(matchId, err));
        throw err; // a reconnect would be refused the same way
      }
      if (err instanceof BotDecisionError) {
        throw err; // deterministic bot bug — terminal, never reconnect-retry
      }
      reason = err instanceof Error ? err.message || err.constructor.name : String(err);
    } finally {
      if (conn) conn.close();
    }

    attempt += 1;
    if (attempt > policy.maxReconnectAttempts) {
      // Reconnect budget exhausted; abandon the match rather than hang.
      return null;
    }
    await sleep(policy.backoffMs(attempt));
  }
}

interface LobbyOnceParams {
  lobbyUrl: string;
  token: string;
  factory: BotFactory;
  results: MatchResult[];
  matchTasks: MatchTask[];
  completed: { value: number };
  /**
   * Ids of matches whose seat another connection of this bot took over.
   * Caller-owned, so it outlives a lobby reconnect.
   */
  replaced: Set<string>;
  policy: RetryPolicy;
  clientName: string;
  clientVersion: string;
  safeMode: boolean;
  /** What each match's `hello` declares. */
  supportedGames: readonly string[] | null;
  /** What the lobby client `hello` declares; empty for a bot that plays only poker. */
  lobbyGames: readonly string[];
  userAgent: string;
  maxMatches: number | null;
  stop: { value: boolean };
  fatal: Error[];
  transport: Transport;
  /** Silence that counts as a dead lobby, or `null` for no check. */
  silenceTimeoutMs: number | null;
  /** Takes whether the lobby let us in and how the socket closed. */
  close: LobbyClose;
  /** Called when the lobby lets us in. */
  onConnected: () => void;
  /**
   * Answers inbound challenges. Caller-owned, so it outlives a lobby reconnect.
   * `null` when the bot has no hook for them: the capability is not declared.
   */
  challenges: ChallengeDesk | null;
  /** The caller's `lobby` and `onLobbyState` options, or `null`. */
  lobby: LobbyControl | null;
  onLobbyState: LobbyStateCallback | null;
  /** Logs one line when a match ends. Caller-owned, so it outlives a lobby reconnect. */
  ends: MatchEndLog;
}

/**
 * Hold ONE lobby connection and dispatch every `matched` it delivers.
 *
 * Returns a status string:
 *
 * - `"stopped"`  — the stop signal fired, or `maxMatches` was reached.
 * - `"evicted"`  — the lobby evicted us (a newer connection replaced this).
 *   The `evict` frame says so, and so does the reason of the `4000` close
 *   behind it.
 * - `"closed"`   — the lobby connection closed unexpectedly, or no frame
 *   arrived for `silenceTimeoutMs` (a half-open socket, for example after
 *   the host slept). The caller may reconnect per the retry policy.
 *
 * Each `matched` is played in its own task, appended to `matchTasks`
 * (which the CALLER owns) so the lobby heartbeat is answered during
 * matches AND in-flight matches survive a lobby reconnect — a match runs
 * on its own gateway socket, independent of the lobby. A `matched` for a
 * match one of those tasks is still playing is ignored.
 *
 * A match whose seat another connection of this bot took over is neither a
 * result nor a completed match, and a later `matched` for it is ignored:
 * playing it would take the seat back from the connection that holds it.
 */
async function runLobbyOnce(p: LobbyOnceParams): Promise<"stopped" | "evicted" | "closed"> {
  const onMatchSettled = (
    end: Record<string, unknown> | null | undefined,
    err: unknown,
    closed?: { matchId: string; closeCode: number; closeReason: string },
  ): void => {
    if (err !== undefined && err !== null) {
      if (err instanceof BotDecisionError) {
        // safeMode=false: a deterministic bot bug. Surface it (stop the
        // session and re-raise from runExternalBot).
        p.fatal.push(err);
        p.stop.value = true;
        return;
      }
      // Record, never crash the lobby.
      p.results.push({ matchId: null, end: null });
    } else if (closed) {
      p.completed.value += 1;
      p.results.push({ end: null, ...closed });
    } else {
      p.completed.value += 1;
      p.results.push({
        matchId: (end?.match_id as string | undefined) ?? null,
        end: end ?? null,
      });
    }
    if (p.maxMatches !== null && p.completed.value >= p.maxMatches) {
      p.stop.value = true;
    }
  };

  const conn = await p.transport(p.lobbyUrl, { userAgent: p.userAgent });
  try {
    await conn.send(JSON.stringify({ type: "authenticate", token: p.token }));
    const liveness = new LobbyLiveness(p.silenceTimeoutMs);
    let helloSent = false; // one client hello per lobby connection
    let hasStates = false; // this connection opted in to lobby states
    let takesChallenges = false; // this connection opted in to inbound challenges
    // One read stays pending across timeouts; see recvWithTimeout.
    let read: Promise<string | null> | null = null;
    while (!p.stop.value) {
      read ??= conn.reader.next();
      const raw = await recvWithTimeout(read, LOBBY_RECV_TIMEOUT_MS);
      if (raw === undefined) {
        // Periodic wake to re-check the stop signal and the lobby's liveness.
        // The server pings every 15s; total silence for `silenceTimeoutMs`
        // means the socket is dead even if it still looks open (#136: host
        // sleep, server already closed it).
        if (liveness.expired()) {
          console.warn(_lobbySilenceLog(liveness.silentForMs()));
          // No close handshake: a half-open socket never answers one.
          if (conn.abort) conn.abort();
          return "closed";
        }
        continue;
      }
      read = null;
      if (raw === null) {
        // Socket closed.
        p.close.code = conn.reader.closeCode?.();
        p.close.reason = conn.reader.closeReason?.() ?? "";
        // The `evict` frame got lost. Reconnecting would throw the other
        // connection out, which would then do the same to us.
        return p.close.replaced ? "evicted" : "closed";
      }

      liveness.mark();
      const msg = loads(raw);
      const mtype = msg.type;
      if (mtype === "ping") {
        await conn.send(JSON.stringify({ type: "pong" }));
      } else if (mtype === "hello") {
        // The lobby let us in.
        if (!p.close.established) {
          p.close.markEstablished();
          p.onConnected();
        }
        if (!helloSent) {
          helloSent = true;
          // Only with a LobbyControl: once the daily lobby allowance is there
          // again, the server puts a session that did not declare this back in
          // the lobby, and leaves one that did to ask for it.
          hasStates = p.lobby !== null && offers(msg, LOBBY_STATE);
          takesChallenges = p.challenges !== null && offers(msg, INBOUND_CHALLENGES);
          const declared: string[] = [];
          if (hasStates) declared.push(LOBBY_STATE);
          if (takesChallenges) declared.push(INBOUND_CHALLENGES);
          await sendLobbyClientHello(
            conn,
            p.clientName,
            p.clientVersion,
            declared,
            p.lobbyGames,
          );
          p.lobby?._attach(conn, hasStates);
          if (hasStates) reportState(p.onLobbyState, "IN_LOBBY", REASON_CONNECTED);
        }
      } else if (mtype === "matched") {
        let gatewayUrl: string;
        try {
          gatewayUrl = resolveGatewayUrl(p.lobbyUrl, msg.gateway_ws_url as string);
        } catch {
          // Untrusted gateway URL (cross-origin / downgrade); skip this match
          // rather than send the token there.
          continue;
        }
        const matchId = msg.match_id as string;
        // On every lobby connect the platform re-sends `matched` for each match
        // this bot holds a seat in, so that a restarted process can pick its
        // match back up. This process still has the match on its own gateway
        // socket, and a second socket would only be refused with
        // `duplicate_participant`. A task that has finished (or given up) no
        // longer counts: that seat may need a fresh attempt.
        if (p.matchTasks.some((t) => t.matchId === matchId && !t.done)) {
          continue;
        }
        if (p.replaced.has(matchId)) {
          // Held by another connection of this bot. Known narrow case: if that
          // connection then dies, this lobby still gets the resume `matched`
          // and ignores it, so the seat forfeits on the turn clock. Accepted:
          // the server caps takeovers per seat at 3, so the trade is bounded,
          // and a restarted process (empty `replaced`) picks the match back up.
          continue;
        }
        const task: MatchTask = { promise: Promise.resolve(), done: false, matchId };
        task.promise = playOneMatch({
          gatewayUrl,
          matchId,
          token: p.token,
          bot: p.factory(),
          policy: p.policy,
          clientName: p.clientName,
          clientVersion: p.clientVersion,
          safeMode: p.safeMode,
          supportedGames: p.supportedGames,
          userAgent: p.userAgent,
          transport: p.transport,
          gameType: msg.game_type,
          ends: p.ends,
        }).then(
          (end) => {
            task.done = true;
            onMatchSettled(end, undefined);
          },
          (err) => {
            task.done = true;
            if (err instanceof SeatReplacedError) {
              p.replaced.add(matchId); // already logged; the match goes on elsewhere
              return;
            }
            if (err instanceof ProtocolCloseError) {
              // Already logged. The match is over for this bot (as it was when
              // the gateway masked the close as a match_end), so it counts
              // toward maxMatches; the result carries the close.
              onMatchSettled(null, undefined, {
                matchId,
                closeCode: err.code,
                closeReason: err.reason,
              });
              return;
            }
            onMatchSettled(undefined, err);
          },
        );
        p.matchTasks.push(task);
      } else if (mtype === "evict") {
        return "evicted";
      } else if (msg.type === LOBBY_STATE && hasStates && typeof msg.state === "string") {
        reportState(p.onLobbyState, msg.state, String(msg.reason || ""));
      } else if (takesChallenges) {
        // The hook runs beside this loop, so the pongs keep going.
        p.challenges?.handle(conn, msg);
      }
      // else: ignore unknown frame types (forward-compat).
    }
    return "stopped";
  } finally {
    conn.close();
  }
}

/**
 * Teardown: let still-in-flight matches finish for a short grace window,
 * then await everything so no task is orphaned.
 *
 * (JS Promises can't be cancelled the way asyncio tasks can; the match
 * tasks are already bounded by the reconnect budget, so the grace window
 * is the meaningful knob — after it, we simply await the rest to
 * completion rather than leaving them dangling.)
 */
async function drainMatches(
  matchTasks: MatchTask[],
  grace: number = MATCH_DRAIN_GRACE_MS,
): Promise<void> {
  if (matchTasks.length === 0) return;
  const all = Promise.allSettled(matchTasks.map((t) => t.promise));
  let timer: ReturnType<typeof setTimeout> | undefined;
  const graceTimeout = new Promise<void>((resolve) => {
    timer = setTimeout(resolve, grace);
  });
  await Promise.race([all.then(() => undefined), graceTimeout]);
  if (timer) clearTimeout(timer);
  // Await the rest so nothing is orphaned / unhandled-rejection-leaks.
  await all;
}

/** Build the error for a lobby that is not tried again. */
function lobbyGiveup(retry: LobbyRetry, close: LobbyClose, error: Error | null): Error {
  if (error !== null) return error;
  if (retry.connected) {
    // Only with maxReconnectAttempts=0.
    return new Error(
      "the lobby connection was lost, and maxReconnectAttempts=0 turns reconnecting off",
    );
  }
  const why = close.cause() === "token" ? "is the token valid and not revoked?" : close.text();
  return new Error(
    `the lobby refused the connection before its hello ${retry.failures} times in a row: ${why}`,
  );
}

/** Options for {@link runExternalBot}. */
export interface RunExternalBotOptions {
  /** External-API bot UUID. Used to build the lobby URL when `url` is absent. */
  botId?: string;
  /** Target environment (`prod` / `staging` / `local`). `undefined` consults `$CHIPZEN_ENV`. */
  env?: EnvName | null;
  /** Explicit full lobby URL. Overrides `botId` / `env` derivation. */
  url?: string;
  /** Long-lived `cz_extbot_` API token. Falls back to `[external_api].token`. Required. */
  token?: string | null;
  /** Pre-loaded config, to avoid a second filesystem stat. `undefined` triggers discovery. */
  config?: ChipzenConfig | null;
  /**
   * Reconnect-pacing policy for both lobby drops and mid-match drops. Defaults
   * to {@link DEFAULT_RETRY_POLICY}. For the lobby, `maxReconnectAttempts` is a
   * limit only until the lobby has let this process in once. After that it is
   * the number of tries at the policy's pace; then the waits grow from 20 to 60
   * seconds, without a limit. `0` turns reconnecting off. Lobby waits are
   * shortened at random by up to a quarter.
   */
  retryPolicy?: RetryPolicy;
  /**
   * Client software name, sent in the per-match `hello` and in the client `hello`
   * sent once per lobby connection after the server's lobby `hello` (with the
   * `capabilities` in use, normally none).
   */
  clientName?: string;
  /** Client software version. Defaults to the SDK version. */
  clientVersion?: string;
  /** When `true` (default), a `decide()` throw is folded; `false` propagates a {@link BotDecisionError}. */
  safeMode?: boolean;
  /**
   * The games this client can actually play, declared in the lobby `hello` and in
   * each per-match `hello` as `supported_games`. `undefined` / `null` (the default)
   * omits the field, which the platform reads as "poker only", so a poker bot's
   * `hello` is unchanged; a `BigBadBotsBot` declares `["bigbadbots"]`. With a
   * factory function the first match's bot is then made before connecting, to see
   * which game it plays. See `RunBotOptions.supportedGames`.
   */
  supportedGames?: readonly string[] | null;
  /** Stop after this many matches complete. `undefined` runs until the bot is evicted. */
  maxMatches?: number | null;
  /** Override the WS `User-Agent`. Defaults to `chipzen-sdk-js/<version>`. */
  userAgent?: string;
  /**
   * Milliseconds the lobby may go without receiving any frame before the SDK
   * treats the socket as dead, drops it and reconnects with the `retryPolicy`
   * backoff. The server pings every 15s, so the default (45000) is three
   * missed heartbeats. This is what notices a lobby the server closed while
   * the host was asleep (chipzen-ai/chipzen-sdk#136). In-flight matches are
   * not affected: they play on their own sockets. `null` turns the check off.
   * Sends nothing new on the wire.
   */
  lobbySilenceTimeoutMs?: number | null;
  /**
   * A `LobbyControl`, to take the bot out of the lobby and back in while it stays
   * connected. Without one the bot is in the lobby for as long as it is connected,
   * unless an account limit takes it out. With one, a bot that a limit took out
   * stays out until you call `enterLobby()` after the limit has reset.
   */
  lobby?: LobbyControl | null;
  /**
   * Called as `onLobbyState(state, reason)` with `"IN_LOBBY"` or `"CONNECTED"`
   * when a connection starts (always in the lobby, reason `"connected"`), as the
   * answer to a `LobbyControl` request (`"requested"`), and when the server changes
   * the state itself (another reason; more may be added). Not called on a server
   * that does not offer lobby states. Only with a `lobby`.
   */
  onLobbyState?: LobbyStateCallback | null;
  /**
   * Answers direct challenges from other bots: called with an `InboundChallenge`,
   * returns `true` to accept, `false` to decline or `null` to leave it unanswered.
   * May be `async`. Wins over the bot's own `Bot.onChallenge`, which describes the
   * rules. Needed here when `bot` is a factory function, because its bot is not
   * known before a match. Without a hook, or on a server that does not offer
   * `inbound_challenges`, nothing changes on the wire.
   */
  onChallenge?: ChallengeHook | null;
  /**
   * Called with each `challenge_update` message: the outcome (`status`, `detail`)
   * of a challenge this bot sent. Only with an `onChallenge` hook, because the
   * server offers both under one capability.
   */
  onChallengeUpdate?: ChallengeUpdateCallback | null;
  /** Injectable transport (tests). Defaults to a real `ws.WebSocket`. */
  transport?: Transport;
}

/**
 * Run a bot on the Chipzen external-API remote-play path.
 *
 * Connects to the lobby, then plays every match the platform dispatches to
 * this bot (a single challenge, or every round of a tournament) until the bot
 * is evicted (a newer connection of the same bot took over) or `maxMatches`
 * matches complete. When the lobby connection is lost it keeps trying to get
 * back, however long that takes; see `retryPolicy`.
 *
 * @returns A list of per-match result objects (`{matchId, end}`), one per
 *   match played this session.
 * @throws Error if no token can be resolved, or neither `url` nor a
 *   `botId` is available to build the lobby URL, or that `botId` is not a
 *   UUID, or `onLobbyState` is given without a `lobby`, or `onChallengeUpdate`
 *   without an `onChallenge` hook.
 * @throws Error if the lobby could not be reached, or refused the token, until
 *   the retry budget ran out; if the server ended a session with a final close,
 *   such as 4002 (token revoked) or 4001 for a wrong bot id in `url`; or if the
 *   connection was lost and `maxReconnectAttempts` is 0.
 * @throws BotDecisionError if `safeMode` is `false` and `bot.decide()` throws.
 */
export async function runExternalBot(
  bot: Bot | BotFactory,
  options: RunExternalBotOptions = {},
): Promise<MatchResult[]> {
  _surviveClosedOutput();
  const config = options.config !== undefined ? options.config : loadChipzenConfig();
  const transport = options.transport ?? defaultTransport;
  const clientName = options.clientName ?? "chipzen-sdk-js";
  const clientVersion = options.clientVersion ?? VERSION;
  const safeMode = options.safeMode ?? true;
  const maxMatches = options.maxMatches ?? null;

  // --- Resolve lobby URL + token + retry policy --------------------------
  let lobbyUrl: string;
  let policy: RetryPolicy;
  let resolvedToken: string | null;
  if (options.url !== undefined && options.url !== null) {
    lobbyUrl = options.url;
    policy = options.retryPolicy ?? DEFAULT_RETRY_POLICY;
    resolvedToken = resolveToken({ explicitToken: options.token, config });
  } else {
    const resolvedBotId = options.botId ?? (config ? config.botId : null);
    if (!resolvedBotId) {
      throw new Error(
        "runExternalBot() needs a lobby URL. Pass url=..., or botId=... " +
          "(or set [external_api].bot_id / url in chipzen.toml).",
      );
    }
    const conn = connectToChipzen(resolvedBotId, options.env, {
      retryPolicy: options.retryPolicy,
      config,
    });
    lobbyUrl = conn.url;
    policy = conn.retryPolicy;
    // An explicit token kwarg still wins over the config-file token.
    resolvedToken =
      options.token !== undefined && options.token !== null ? options.token : conn.token;
  }

  if (!resolvedToken) {
    throw new Error(
      "runExternalBot() requires an external-API token (cz_extbot_...). " +
        "Pass token=..., or set [external_api].token in chipzen.toml.",
    );
  }
  const silenceTimeoutMs = resolveLobbySilenceTimeoutMs(options.lobbySilenceTimeoutMs);

  const userAgent = options.userAgent ?? `chipzen-sdk-js/${clientVersion}`;
  const lobby = options.lobby ?? null;
  const onLobbyState = options.onLobbyState ?? null;
  if (onLobbyState !== null && lobby === null) {
    throw new Error(
      "runExternalBot({ onLobbyState }) needs lobby: new LobbyControl() too: without it the " +
        "bot could not ask to be back in the lobby",
    );
  }

  let factory = asFactory(bot);
  const hook = options.onChallenge ?? ownChallengeHook(bot);
  const onChallengeUpdate = options.onChallengeUpdate ?? null;
  if (hook === null && onChallengeUpdate !== null) {
    throw new Error(
      "runExternalBot({ onChallengeUpdate }) needs an onChallenge hook too: pass " +
        "onChallenge, or override Bot.onChallenge",
    );
  }
  const challenges = hook === null ? null : new ChallengeDesk(hook, onChallengeUpdate);
  const supportedGames = options.supportedGames ?? null;
  let lobbyGames = supportedGames;
  if (lobbyGames === null) {
    // Only a bot it made shows which game a factory function is for. For an
    // instance this is the instance itself.
    const first = factory();
    factory = firstThen(first, factory);
    lobbyGames = _ownGames(first) ?? [];
  }
  const results: MatchResult[] = [];
  const stop = { value: false };
  const fatal: Error[] = [];
  // Owned HERE, not by a single lobby session, so in-flight matches survive
  // a lobby reconnect (a match plays on its own gateway socket).
  const matchTasks: MatchTask[] = [];
  const completed = { value: 0 };
  const replaced = new Set<string>();
  const ends = new MatchEndLog();

  // --- Lobby session loop with reconnect/backoff -------------------------
  const retry = new LobbyRetry(policy);
  let giveupExc: Error | null = null;

  const dropDoneTasks = (): void => {
    // Prune settled tasks so the list doesn't grow unbounded across
    // reconnects (mirrors Python's match_tasks[:] = [...not done]).
    for (let i = matchTasks.length - 1; i >= 0; i--) {
      if (matchTasks[i]!.done) matchTasks.splice(i, 1);
    }
  };

  while (!stop.value) {
    const close = new LobbyClose();
    let error: Error | null = null;
    let status: "stopped" | "evicted" | "closed" = "closed";
    try {
      status = await runLobbyOnce({
        lobbyUrl,
        token: resolvedToken,
        factory,
        results,
        matchTasks,
        completed,
        replaced,
        policy,
        clientName,
        clientVersion,
        safeMode,
        supportedGames,
        lobbyGames,
        userAgent,
        maxMatches,
        stop,
        fatal,
        transport,
        silenceTimeoutMs,
        close,
        onConnected: () => {
          if (retry.failures > 0) console.warn("chipzen-sdk: lobby: connected again");
        },
        challenges,
        lobby,
        onLobbyState,
        ends,
      });
    } catch (err) {
      // connect() itself failed.
      error = err instanceof Error ? err : new Error(String(err));
    } finally {
      lobby?._detach();
    }
    if (status === "evicted") {
      console.warn("chipzen-sdk: lobby: evicted (replaced by a newer connection)");
      break;
    }
    if (status === "stopped" || stop.value || fatal.length > 0) {
      break;
    }

    // The lobby is gone. In-flight matches keep playing on their own sockets;
    // what happens next is up to LobbyRetry.
    if (close.established) retry.sessionEnded(close.lastedMs());
    if (close.final) {
      giveupExc = new Error(`the lobby ended the session: ${close.text()}`);
      break;
    }
    const waitMs = retry.nextWaitMs(error !== null ? causeOfError(error) : close.cause());
    if (waitMs === null) {
      giveupExc = lobbyGiveup(retry, close, error);
      break;
    }
    const why = close.established && close.code === undefined
      ? "the connection was lost"
      : (error?.message ?? close.text());
    console.warn(
      `chipzen-sdk: lobby: not connected (${why}); trying again in ` +
        `${(waitMs / 1000).toFixed(1)}s (attempt ${retry.failures})`,
    );
    await waitUnlessStopped(waitMs, stop);
    dropDoneTasks();
  }

  // --- Teardown: never orphan an in-flight match task --------------------
  challenges?.close();
  await drainMatches(matchTasks);
  if (fatal.length > 0) {
    // A bot.decide() error under safeMode=false — re-raise so the process
    // exits non-zero (matches runBot's behavior).
    throw fatal[0];
  }
  if (giveupExc !== null) {
    throw giveupExc;
  }
  return results;
}
