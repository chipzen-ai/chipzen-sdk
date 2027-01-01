/**
 * WebSocket client for the Chipzen two-layer protocol.
 *
 * The user-facing surface is `runBot(url, bot, options)`. Internals
 * (session loop, mock-friendly helpers) are exported with `_` prefix
 * for the conformance harness and tests; they are not part of the
 * supported API.
 */

import WebSocket from "ws";

import {
  _withContext,
  BIGBADBOTS_STATE_SHAPE,
  parseBigBadBotsTurnRequest,
  StateParseError,
} from "./bigbadbots.js";
import {
  _checkedAnswer,
  type _WireAnswer,
  BigBadBotsBot,
  fallbackAction,
} from "./bigbadbots_bot.js";
import type { Bot } from "./bot.js";
import { _protocolCloseFor, _protocolCloseLog, ProtocolCloseError } from "./close_codes.js";
import { _surviveClosedOutput } from "./closed_output.js";
import { ownSeat } from "./match_end.js";
import {
  _turnSeatContext,
  Action,
  type GameState,
  parseGameState,
  POKER_STATE_SHAPES,
  stateShapeOf,
  UnsupportedStateShapeError,
} from "./models.js";
import { kindOf, ReplacedAnswers } from "./replaced.js";
import { DEFAULT_RETRY_POLICY, RetryPolicy } from "./retry.js";
import { VERSION } from "./version.js";

// ---------------------------------------------------------------------------
// Public surface
// ---------------------------------------------------------------------------

/**
 * Raised when `bot.decide()` (or a lifecycle hook) errors and `safeMode`
 * is `false`.
 *
 * Distinguished from transport/connection errors so the caller treats it
 * as terminal (a deterministic bot bug, not a transient disconnect) and
 * does NOT reconnect-retry it. See chipzen-ai/chipzen-sdk#52 (decide)
 * and #80 (lifecycle hooks).
 */
export class BotDecisionError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "BotDecisionError";
  }
}

/**
 * Close code the platform puts on a match socket whose seat another
 * connection of the same bot took over (chipzen-sdk#242). The lobby uses the
 * same code for the same reason.
 */
export const CLOSE_REPLACED_BY_NEW_CONNECTION = 4000;

/** The close reason, and the `code` of the `error` frame sent just before that close. */
export const REPLACED_BY_NEW_CONNECTION = "replaced_by_new_connection";

/**
 * Thrown by the session loop when another connection of this bot took the
 * match seat over: an `error` frame with code `replaced_by_new_connection`,
 * or a `4000` close. The match did not end; it goes on on the newer socket.
 * Reconnecting would only take the seat back, so callers end the match's
 * task instead.
 */
export class SeatReplacedError extends Error {
  constructor(message: string = REPLACED_BY_NEW_CONNECTION) {
    super(message);
    this.name = "SeatReplacedError";
  }
}

/** The one line logged when a match socket is taken over. */
export function _seatReplacedLog(matchId: string): string {
  return `chipzen-sdk: match ${matchId}: seat taken over by another connection of this bot; not reconnecting`;
}

/**
 * Optional knobs for `runBot`. All fields default to sensible values
 * matching the platform's expectations.
 */
export interface RunBotOptions {
  /** Bot API token. Required for the `/bot` endpoint; empty is fine for local dev. */
  token?: string | null;
  /** Single-use ticket alternative to `token` (competitive endpoints). */
  ticket?: string | null;
  /** Match UUID. Auto-extracted from the URL if not supplied. */
  matchId?: string;
  /** Client software name sent in the `hello` handshake. */
  clientName?: string;
  /** Client software version sent in the `hello` handshake. Defaults to the SDK version. */
  clientVersion?: string;
  /**
   * Reconnect attempt **cap**. When given, overrides the attempt count
   * from `retryPolicy` (the policy's backoff knobs still apply). When
   * omitted, the policy's `maxReconnectAttempts` is used.
   */
  maxRetries?: number;
  /**
   * {@link RetryPolicy} controlling reconnect attempts + exponential
   * backoff. Defaults to {@link DEFAULT_RETRY_POLICY}.
   */
  retryPolicy?: RetryPolicy;
  /**
   * When `true` (default), an exception thrown by `bot.decide()` is
   * logged and folded (a safe fallback action is sent). Set `false` for dev/eval so
   * the first exception propagates as a {@link BotDecisionError} and the
   * process exits non-zero (chipzen-ai/chipzen-sdk#52).
   */
  safeMode?: boolean;
  /**
   * Override the WS `User-Agent` header. Defaults to
   * `chipzen-sdk-js/<version>` (a non-default UA also clears the
   * platform's Cloudflare bot-fight rule; chipzen-ai/chipzen-sdk#46).
   */
  userAgent?: string;
  /**
   * The games this client can actually play, declared in the client
   * `hello` as `supported_games`: a list of `game_type` strings (`"poker"`,
   * `"draw27"`, `"ofc"`). See `docs/protocol/LAYER2-COMMON.md` section 2.
   *
   * `undefined` / `null` (the default) **omits the field entirely**, and the
   * platform reads an absent declaration as "poker only", so the default
   * `hello` is byte-identical to earlier releases. An empty list is sent as
   * is and means "supports nothing". At a non-poker table a client that has
   * not declared the seat's game is rejected before it is seated (close
   * `4002`). Declaring a `game_type` asserts you implement everything in
   * that game's Layer 2 spec, so do not declare a game your `decide()`
   * cannot play. A `BigBadBotsBot` declares `["bigbadbots"]` when this is
   * omitted.
   */
  supportedGames?: readonly string[] | null;
}

/** Protocol versions this client claims to support in the handshake. */
export const SUPPORTED_PROTOCOL_VERSIONS = ["1.0"] as const;

/** The `error` code of a server that does not seat this client at the match's game. */
const CLIENT_GAME_UNSUPPORTED = "EXTAPI_CLIENT_GAME_UNSUPPORTED";

/**
 * How long before a Big Bad Bots request's `timeout_ms` runs out the SDK
 * stops waiting and sends the default instead, so the answer still reaches
 * the server in time.
 */
export const BIGBADBOTS_SEND_MARGIN_MS = 20;

/**
 * Connect a bot to the Chipzen server and play until the match ends.
 *
 * Resolves on `match_end` (with the `match_end` payload, ignored by most
 * callers). When the connection drops in the middle of a match it connects
 * again and plays on. Rejects if the connection cannot be established (after
 * the reconnect budget is exhausted) or if `safeMode` is `false` and
 * `bot.decide()` throws (a terminal {@link BotDecisionError}). Resolves
 * `null`, logging one line and without reconnecting, if another connection
 * of this bot takes the seat over (a `4000` close). Rejects at once, without
 * reconnecting, with a {@link ProtocolCloseError} (code and reason, logged
 * once) if the server closes with a terminal 4xxx code such as `4013`; see
 * `close_codes.ts`.
 */
export async function runBot(
  url: string,
  bot: Bot,
  options: RunBotOptions = {},
): Promise<Record<string, unknown> | null> {
  _surviveClosedOutput();
  const matchId = options.matchId ?? _extractMatchId(url);
  const token = options.token ?? null;
  const ticket = options.ticket ?? null;
  const clientName = options.clientName ?? "chipzen-sdk";
  const clientVersion = options.clientVersion ?? VERSION;
  const safeMode = options.safeMode ?? true;
  const userAgent = options.userAgent ?? `chipzen-sdk-js/${clientVersion}`;
  const policy = options.retryPolicy ?? DEFAULT_RETRY_POLICY;
  // An explicit maxRetries caps the attempt count; the policy still
  // supplies the backoff progression.
  const maxAttempts = options.maxRetries ?? policy.maxReconnectAttempts;

  // One counter, as on the external path, but reset only once a session made
  // progress (the server hello plus a game frame). Resetting on every connect
  // meant a server that accepts and then closes before its hello was retried
  // forever (chipzen-sdk#244).
  let retries = 0;
  const bigBadBots = new _BigBadBotsSeat();
  for (;;) {
    let ws: WebSocket | null = null;
    let progressed = false;
    let gameRefusal: string | null = null;
    try {
      ws = new WebSocket(url, { headers: { "User-Agent": userAgent } });
      // Before waiting for `open`: the server's first frame can arrive with the
      // upgrade, and nobody would be listening yet (chipzen-ai/chipzen-sdk#383).
      const reader = new _NodeWebSocketReader(ws);
      await _waitForOpen(ws);
      const context = {
        matchId,
        token,
        ticket,
        clientName,
        clientVersion,
        safeMode,
        supportedGames: options.supportedGames ?? null,
        bigBadBots,
        onProgress: () => {
          progressed = true;
        },
        onGameUnsupported: (reason: string) => {
          gameRefusal = reason;
        },
      };
      const end = await _runSession(ws, bot, context, reader);
      if (end === null && gameRefusal !== null) {
        // The same hello would be refused again.
        console.error(
          `chipzen-sdk: match ${matchId}: this client cannot play the match's game: ` +
            `${gameRefusal || "no reason given"}; not reconnecting`,
        );
        return null;
      }
      if (end === null && reader.dropped()) {
        // As in Python, a normal close (1000, 1001, no code) ends the match quietly.
        throw new Error(
          `the connection was lost before match_end (close code ${reader.closeCode() ?? "none"})`,
        );
      }
      return end;
    } catch (err) {
      if (err instanceof SeatReplacedError) {
        // Another connection of this bot holds the seat now; reconnecting
        // would only take it back.
        console.warn(_seatReplacedLog(matchId));
        return null;
      }
      if (err instanceof ProtocolCloseError) {
        // A terminal 4xxx close (4013 protocol_mismatch, ...): the server
        // will refuse a reconnect the same way. Surface it, no retries.
        console.error(_protocolCloseLog(matchId, err));
        throw err;
      }
      if (err instanceof BotDecisionError) {
        // A deterministic bot bug (safeMode=false) — terminal, not a
        // transient disconnect. Do not reconnect-retry.
        throw err;
      }
      if (progressed) retries = 0; // the session got going: a fresh budget for this drop
      retries++;
      if (retries > maxAttempts) {
        throw err;
      }
      const waitMs = policy.backoffMs(retries);
      await new Promise((r) => setTimeout(r, waitMs));
    } finally {
      if (ws && ws.readyState !== WebSocket.CLOSED && ws.readyState !== WebSocket.CLOSING) {
        ws.close();
      }
    }
  }
}

// ---------------------------------------------------------------------------
// _runSession — internal session loop, exported for the conformance harness
// ---------------------------------------------------------------------------

/**
 * Minimal WebSocket-shaped interface the session loop needs. Real
 * `ws.WebSocket` instances satisfy it; the conformance mock also
 * implements it.
 */
export interface SessionWebSocket {
  send(data: string): void | Promise<void>;
  close(): void;
}

/** See {@link SessionContext.hookWatch}. */
export interface HookWatch {
  returned(hookName: string, value: unknown): void;
  threw(hookName: string, error: unknown): void;
}

interface SessionContext {
  matchId: string;
  token: string | null;
  ticket: string | null;
  clientName: string;
  clientVersion: string;
  /**
   * When `true` (default), a throw from `bot.decide()` is folded to a
   * safe fallback action. When `false`, it surfaces as a
   * {@link BotDecisionError} (terminal — never reconnect-retried).
   */
  safeMode?: boolean;
  /** See {@link RunBotOptions.supportedGames}. */
  supportedGames?: readonly string[] | null;
  /**
   * Called once, on the first frame after the server `hello` that is not a
   * `ping` or an `error`: the session made real progress. At a Big Bad Bots
   * table only a request not seen before is progress: the one the server sends
   * again after every reconnect is not. `runBot` uses it to decide
   * whether a later drop gets a fresh retry budget.
   */
  onProgress?: () => void;
  /** Called with the server's message when it refuses this client for the match's game. */
  onGameUnsupported?: (reason: string) => void;
  /** For `validate`: told how each lifecycle hook went. Changes nothing in the session. */
  hookWatch?: HookWatch;
  /**
   * What a Big Bad Bots match keeps across its connections: pass the same one
   * to every session of a match. Without it the session starts afresh.
   */
  bigBadBots?: _BigBadBotsSeat;
  /** Takes this bot's seat, once a message named it. One for all connections of a match. */
  seatSeen?: { seat: number | null };
}

/**
 * Whether a bot returned an `Action`. Not `instanceof` alone: `validate` plays
 * with a bot whose `Action` class comes from the bot's own copy of the SDK.
 */
function isAction(value: unknown): value is Action {
  if (value instanceof Action) return true;
  const like = value as Partial<Action> | null | undefined;
  return typeof like?.action === "string" && typeof like.toWire === "function";
}

/**
 * Run `bot.decide()` with timing + safeMode handling. Returns the action
 * to send plus the wall-clock decision time in ms.
 *
 * Under safeMode a thrown error (or a non-Action return) is reported on
 * stderr (`replaced.ts`) and folded to a safe fallback; otherwise a thrown error is re-raised as a
 * {@link BotDecisionError} so the caller treats it as terminal.
 */
function _decide(
  bot: Bot,
  state: ReturnType<typeof parseGameState>,
  validActions: string[] | undefined,
  safeMode: boolean,
  replaced: ReplacedAnswers,
): { action: Action; latencyMs: number } {
  const start = Date.now();
  let action: Action;
  try {
    action = bot.decide(state);
    if (!isAction(action)) {
      // User code returned the wrong type. Under safeMode, fold; otherwise
      // this is a deterministic bug — surface it.
      if (!safeMode) {
        throw new BotDecisionError(
          `bot.decide() returned a non-Action value (${typeof action})`,
        );
      }
      const returned = kindOf(action);
      action = _safeFallbackAction(validActions, state);
      replaced.report(`decide() returned ${returned}, not an Action`, action.action);
    }
  } catch (err) {
    if (err instanceof BotDecisionError) throw err;
    if (!safeMode) {
      throw new BotDecisionError(err instanceof Error ? err.message : String(err));
    }
    action = _safeFallbackAction(validActions, state);
    replaced.crashed(err, action.action);
  }
  action = _resolveAllIn(action, state.validActions, state.maxRaise);
  return { action, latencyMs: Date.now() - start };
}

/**
 * The seat of the `is_self` entry in a `match_start` / `reconnected` frame's
 * `seats` roster (TRANSPORT-PROTOCOL section 8.3), or `null` when the frame
 * has none. Mirrors the Python loop: an `is_self` entry without a numeric
 * `seat` reads as seat 0.
 */
function _selfSeat(msg: Record<string, unknown>): number | null {
  const roster = Array.isArray(msg.seats) ? (msg.seats as unknown[]) : [];
  for (const seatInfo of roster) {
    if (seatInfo && typeof seatInfo === "object" && (seatInfo as Record<string, unknown>).is_self) {
      const seat = (seatInfo as Record<string, unknown>).seat;
      return typeof seat === "number" && Number.isFinite(seat) ? seat : 0;
    }
  }
  return null;
}

/**
 * Invoke a bot lifecycle hook with the same safe-mode guard as `_decide`.
 *
 * A user exception in a lifecycle/stats callback must never tear down the
 * WS session (chipzen-ai/chipzen-sdk#80): historically the throw killed
 * the connection, the reconnect path hid the real error, and the bot
 * zombied into an auto-substitute forfeit. The SDK otherwise stays quiet,
 * but a swallowed user bug must be LOUD — log the full stack to stderr
 * and keep the session alive.
 *
 * Under `safeMode = false` (dev/eval) the error propagates as a
 * {@link BotDecisionError} so the bug surfaces immediately — mirroring
 * the `_decide` semantics.
 */
function _callHook(
  hookName: string,
  invoke: () => unknown,
  safeMode: boolean,
  watch?: HookWatch,
): void {
  try {
    const value = invoke();
    watch?.returned(hookName, value);
  } catch (err) {
    watch?.threw(hookName, err);
    console.error(
      `chipzen-sdk: bot ${hookName}() threw; ignoring it and continuing the session (chipzen-ai/chipzen-sdk#80)`,
      err instanceof Error ? (err.stack ?? err.message) : err,
    );
    if (!safeMode) {
      throw new BotDecisionError(err instanceof Error ? err.message : String(err));
    }
  }
}

/** The games `bot` declares by its type. `null` for a poker bot, which declares nothing. */
export function _ownGames(bot: Bot): readonly string[] | null {
  return bot instanceof BigBadBotsBot ? [BIGBADBOTS_STATE_SHAPE] : null;
}

/**
 * Drive a single connected session: handshake + message loop until
 * `match_end`. Returns the `match_end` payload on a clean finish, or
 * `null` if the handshake failed / the socket closed without a
 * `match_end` (the caller decides whether to reconnect). Throws
 * {@link SeatReplacedError} on a `4000` close or the
 * `replaced_by_new_connection` error frame before it: another connection
 * of this bot took the seat over, so the caller must not reconnect.
 * Throws {@link ProtocolCloseError} on a terminal 4xxx close (`4013`, ...):
 * the server would refuse a reconnect the same way.
 * Exported for the conformance harness in `conformance.ts`.
 */
export async function _runSession(
  ws: WebSocket | SessionWebSocket,
  bot: Bot,
  ctx: SessionContext,
  /**
   * Pass the reader you created before the socket opened. One created here misses
   * a frame that arrived with the upgrade.
   */
  readerOverride?: AsyncMessageReader,
): Promise<Record<string, unknown> | null> {
  openSessions += 1;
  try {
    return await playSession(ws, bot, ctx, readerOverride);
  } finally {
    openSessions -= 1;
  }
}

/** The sessions this process has open now: more than one in remote play. */
let openSessions = 0;

async function playSession(
  ws: WebSocket | SessionWebSocket,
  bot: Bot,
  ctx: SessionContext,
  readerOverride?: AsyncMessageReader,
): Promise<Record<string, unknown> | null> {
  const reader = readerOverride ?? new _NodeWebSocketReader(ws as WebSocket);
  const safeMode = ctx.safeMode ?? true;
  let onProgress = ctx.onProgress;
  // A 4000 close: another connection of this bot took the seat over.
  const seatReplaced = (): boolean => reader.closeCode?.() === CLOSE_REPLACED_BY_NEW_CONNECTION;
  // A terminal 4xxx close (4013, ...): the match is over for this bot.
  const terminalClose = (): ProtocolCloseError | null =>
    _protocolCloseFor(reader.closeCode?.(), reader.closeReason?.());

  // --- Layer 1 handshake ------------------------------------------------
  const auth: Record<string, unknown> = {
    type: "authenticate",
    match_id: ctx.matchId,
    client_name: ctx.clientName,
    client_version: ctx.clientVersion,
  };
  if (ctx.token) auth.token = ctx.token;
  if (ctx.ticket) auth.ticket = ctx.ticket;
  await sendJson(ws, auth);

  const helloRaw = await reader.next();
  if (!helloRaw) {
    if (seatReplaced()) throw new SeatReplacedError();
    const terminal = terminalClose();
    if (terminal) throw terminal;
    throw new Error("connection closed before server hello");
  }
  const hello = parseJson(helloRaw);
  if (hello.type === "error" && hello.code === REPLACED_BY_NEW_CONNECTION) {
    // Taken over during the handshake; a 4000 close follows.
    throw new SeatReplacedError();
  }
  if (hello.type !== "hello") {
    throw new Error(`expected server hello, got ${hello.type ?? "<no type>"}`);
  }

  // LAYER2-COMMON section 2: branch on `state_shape` before parsing any
  // state. An NLHE hello carries no `game` descriptor (shape `null`), so
  // every poker table keeps the path it has always taken. A shape this
  // release cannot parse ends the session rather than being read as NLHE.
  let stateShape: string | null;
  try {
    stateShape = stateShapeOf(hello);
  } catch (err) {
    console.error(
      `chipzen-sdk: server hello has a malformed game descriptor: ${(err as Error).message}`,
    );
    return null;
  }
  const isBigBadBots = stateShape === BIGBADBOTS_STATE_SHAPE;
  if (!isBigBadBots && !POKER_STATE_SHAPES.has(stateShape)) {
    console.error(`chipzen-sdk: ${new UnsupportedStateShapeError(stateShape).message}`);
    return null;
  }
  if (bot instanceof BigBadBotsBot && !isBigBadBots) {
    console.error(
      `chipzen-sdk: ${bot.constructor.name} is a BigBadBotsBot but the table's state_shape ` +
        `is ${JSON.stringify(stateShape)}; it cannot play here`,
    );
    return null;
  }
  const supportedGames = ctx.supportedGames ?? _ownGames(bot);

  // `supported_games` is appended LAST and only when the caller declared
  // something, so a bot that declares nothing sends the exact hello it has
  // always sent; the platform reads an absent list as "poker only".
  const clientHello: Record<string, unknown> = {
    type: "hello",
    match_id: ctx.matchId,
    supported_versions: [...SUPPORTED_PROTOCOL_VERSIONS],
  };
  if (supportedGames !== null) clientHello.supported_games = [...supportedGames];
  await sendJson(ws, clientHello);

  const replaced = new ReplacedAnswers([ctx.token, ctx.ticket]);
  const bbbSeat = ctx.bigBadBots ?? new _BigBadBotsSeat();
  const bbb = isBigBadBots
    ? new _BigBadBotsTurns(ws, bot, reader, ctx.matchId, safeMode, replaced, bbbSeat)
    : null;

  // --- Message loop -----------------------------------------------------
  let lastSeq = 0;
  // The last turn we answered, kept so an `action_rejected` for it can be
  // retried with a fallback built from that turn's state (an OFC default
  // placement needs the cards and the row capacity).
  let lastTurn: { requestId: string; state: GameState } | null = null;
  // Seat context, tracked as the Python loop does (#194): a hold'em or 27TD
  // turn state carries neither `your_seat` nor `dealer_seat`, so the seat is
  // taken from `match_start` (or `reconnected`) and the button from each
  // `round_start`. An OFC turn state carries both, and its own values win
  // (parseGameState). `seatKnown` / `dealerKnown` record whether this
  // session saw the frame that carries each one: a reconnect runs a fresh
  // session that sees neither `match_start` nor this hand's `round_start`,
  // and until it does the seat comes from `turn_request.seat` and the button
  // from the hand's blinds (chipzen-ai/chipzen-sdk#199).
  const seats = { yourSeat: 0, dealerSeat: 0, seatKnown: false, dealerKnown: false };
  for (;;) {
    const raw = await reader.next();
    if (raw === null) {
      if (seatReplaced()) throw new SeatReplacedError();
      const terminal = terminalClose();
      if (terminal) throw terminal;
      // Connection closed (peer or transport) without a match_end. Caller
      // decides whether to retry — we just exit the loop here.
      return null;
    }

    let msg: Record<string, unknown>;
    try {
      msg = parseJson(raw);
    } catch {
      // Malformed envelope — log + continue. Real production deployments
      // never emit invalid JSON; this is for adversarial-input robustness.
      continue;
    }

    const type = msg.type as string | undefined;
    // An `error` sent just before a close is numbered from 1 again.
    if (typeof msg.seq === "number" && type !== "error") {
      if (msg.seq <= lastSeq) {
        // Sequence regression — likely a retransmit. Skip silently.
        continue;
      }
      lastSeq = msg.seq;
    }

    if (ctx.seatSeen?.seat === null) ctx.seatSeen.seat = ownSeat(msg);

    let movedOn: boolean;
    if (bbb) {
      movedOn = type === "turn_request" && msg.request_id !== bbbSeat.askedId;
      if (movedOn) bbbSeat.askedId = msg.request_id;
    } else {
      // Not an `error`: the server greets a client it then refuses.
      movedOn = type !== "ping" && type !== "error";
    }
    if (onProgress && movedOn) {
      onProgress();
      onProgress = undefined;
    }
    switch (type) {
      case "ping":
        await sendAnswer(ws, { type: "pong", match_id: ctx.matchId });
        break;

      case "match_start": {
        const selfSeat = _selfSeat(msg);
        if (selfSeat !== null) {
          seats.yourSeat = selfSeat;
          seats.seatKnown = true;
        }
        _callHook("onMatchStart", () => bot.onMatchStart(msg), safeMode, ctx.hookWatch);
        break;
      }

      case "round_start": {
        const roundState = msg.state as Record<string, unknown> | undefined;
        const dealer = roundState && typeof roundState === "object" ? roundState.dealer_seat : undefined;
        if (typeof dealer === "number" && Number.isFinite(dealer)) {
          seats.dealerSeat = dealer;
          seats.dealerKnown = true;
        }
        _callHook("onRoundStart", () => bot.onRoundStart(msg), safeMode, ctx.hookWatch);
        break;
      }

      case "phase_change":
        _callHook("onPhaseChange", () => bot.onPhaseChange(msg), safeMode, ctx.hookWatch);
        break;

      case "turn_result":
        bbb?.noteTurnResult(msg);
        _callHook("onTurnResult", () => bot.onTurnResult(msg), safeMode, ctx.hookWatch);
        break;

      case "round_result":
        _callHook("onRoundResult", () => bot.onRoundResult(msg), safeMode, ctx.hookWatch);
        break;

      case "turn_request": {
        if (bbb) {
          await bbb.answer(msg);
          break;
        }
        const requestId = (msg.request_id as string | undefined) ?? "";
        const state = parseGameState(msg, _turnSeatContext(msg, seats));
        lastTurn = { requestId, state };
        // _decide handles timing + safeMode; under safeMode=false it
        // throws BotDecisionError, which propagates out of _runSession.
        const { action, latencyMs } = _decide(
          bot,
          state,
          msg.valid_actions as string[] | undefined,
          safeMode,
          replaced,
        );
        await sendAnswer(ws, {
          type: "turn_action",
          match_id: ctx.matchId,
          request_id: requestId,
          ...action.toWire(),
        });
        _callHook("onDecisionLatency", () => bot.onDecisionLatency(latencyMs), safeMode, ctx.hookWatch);
        break;
      }

      case "action_rejected": {
        if (bbb) {
          await bbb.retryRejected(msg);
          break;
        }
        // Server rejected our action. Retry with a safe fallback,
        // echoing the original request_id.
        const requestId = (msg.request_id as string | undefined) ?? "";
        const validActions = (msg.valid_actions as string[] | undefined) ?? ["fold"];
        const rejectedState = lastTurn?.requestId === requestId ? lastTurn.state : undefined;
        const fallback = _safeFallbackAction(validActions, rejectedState);
        await sendAnswer(ws, {
          type: "turn_action",
          match_id: ctx.matchId,
          request_id: requestId,
          ...fallback.toWire(),
        });
        break;
      }

      case "reconnected": {
        // The server is replaying state after we reconnected. Re-learn
        // seat context from `reconnected.seats` (same schema as
        // `match_start.seats`, TRANSPORT-PROTOCOL §8.15) exactly as a
        // `match_start` would deliver it: on a re-attach this session
        // never saw `match_start`, so without this the replayed pending
        // turn below would be decided with yourSeat=0
        // (chipzen-ai/chipzen-sdk#121, the JS analog of #119).
        // The button is kept from the last `round_start` this session saw.
        const relearnedSeat = _selfSeat(msg);
        if (relearnedSeat !== null) {
          seats.yourSeat = relearnedSeat;
          seats.seatKnown = true;
        }
        _callHook("onReconnected", () => bot.onReconnected(msg), safeMode, ctx.hookWatch);
        // If a pending_request is included, dispatch it as if it were a
        // fresh turn_request.
        const pending = msg.pending_request as Record<string, unknown> | undefined;
        if (bbb && pending && typeof pending === "object") {
          await bbb.answer(pending);
        } else if (pending && pending.type === "turn_request") {
          // Replay the pending turn exactly like a fresh turn_request,
          // with the seat re-learned from the reconnected frame. A hold'em
          // or 27TD state does not carry `your_seat`; an OFC state does, and
          // the state's own value wins (as in the Python SDK).
          const requestId = (pending.request_id as string | undefined) ?? "";
          const state = parseGameState(pending, _turnSeatContext(pending, seats));
          lastTurn = { requestId, state };
          const { action, latencyMs } = _decide(
            bot,
            state,
            pending.valid_actions as string[] | undefined,
            safeMode,
            replaced,
          );
          await sendAnswer(ws, {
            type: "turn_action",
            match_id: ctx.matchId,
            request_id: requestId,
            ...action.toWire(),
          });
          _callHook("onDecisionLatency", () => bot.onDecisionLatency(latencyMs), safeMode, ctx.hookWatch);
        }
        break;
      }

      case "match_end":
        _callHook(
          "onMatchEnd",
          () => bot.onMatchEnd((msg.results as Record<string, unknown>) ?? msg),
          safeMode,
          ctx.hookWatch,
        );
        return msg; // clean exit — hand the match_end payload to the caller

      case "error":
        if (msg.code === REPLACED_BY_NEW_CONNECTION) {
          // A 4000 close follows; end here rather than wait for it.
          throw new SeatReplacedError();
        }
        if (msg.code === CLIENT_GAME_UNSUPPORTED) {
          ctx.onGameUnsupported?.(typeof msg.message === "string" ? msg.message : "");
        }
        // Non-fatal — log + continue (the real logging plumbing belongs
        // in the bot author's code; the SDK stays quiet).
        break;

      default:
        // Unknown message type — forward-compat: just ignore.
        break;
    }
  }
}

// ---------------------------------------------------------------------------
// Big Bad Bots turn handling
// ---------------------------------------------------------------------------

/**
 * What the client remembers of one Big Bad Bots match while its connection
 * changes: one per match, never shared between two. After a reconnect the server
 * sends the pending request again, with the same `request_id` and the time left,
 * because it never read the answer. So the answer is kept and sent again.
 */
export class _BigBadBotsSeat {
  /** The `request_id` of the last request received. */
  askedId: unknown = undefined;
  /** The last request answered, while an `action_rejected` for it can be retried. */
  request: Record<string, unknown> | null = null;
  /** The last answer, and the request it is for. */
  answer: { requestId: unknown; wire: _WireAnswer } | null = null;
  /** The time the last answer took, until the bot's hook was told. */
  unreportedMs: number | null = null;
  /**
   * The previous fight action, as applied, keyed by round: the server's
   * default for a missed tick repeats it if it was block/move_in/move_out
   * and resets every round (protocol section 3.5).
   */
  lastFight: { round: unknown; action: string | null } = { round: null, action: null };
  /** What `lastFight` was before the last answer, in case that is rejected. */
  fightBefore: { round: unknown; action: string | null } = this.lastFight;
}

/**
 * The Big Bad Bots side of one session: only used when the server hello
 * declares `state_shape: "bigbadbots"`. Exported for tests; not part of the
 * supported API.
 */
export class _BigBadBotsTurns {
  /**
   * The requests this connection has received. One the bot has answered comes
   * again on a new connection because the answer never arrived.
   */
  private readonly asked = new Set<string>();

  constructor(
    private readonly ws: WebSocket | SessionWebSocket,
    private readonly bot: Bot,
    private readonly reader: AsyncMessageReader,
    private readonly matchId: string,
    private readonly safeMode: boolean,
    private readonly replaced: ReplacedAnswers = new ReplacedAnswers(),
    private readonly seat: _BigBadBotsSeat = new _BigBadBotsSeat(),
  ) {}

  private previousFightAction(request: Record<string, unknown>): string | null {
    const state = request.state as Record<string, unknown> | undefined;
    const round = state && typeof state === "object" ? state.round : undefined;
    const { lastFight } = this.seat;
    if (lastFight.round !== null && lastFight.round === round) return lastFight.action;
    return null;
  }

  /** The protocol default for a request, in place of an answer of the bot's. */
  private replacement(request: Record<string, unknown>): { action: _WireAnswer | null; sent: string } {
    const action = fallbackAction(request, this.previousFightAction(request))?.toWire() ?? null;
    return { action, sent: action?.action ?? "nothing" };
  }

  private fallback(request: Record<string, unknown>, why: string): _WireAnswer | null {
    const { action } = this.replacement(request);
    const sent = action ? JSON.stringify(action) : "(none: the server applies its own)";
    console.warn(
      `chipzen-sdk: Big Bad Bots request ${String(request.request_id)}: ${why}; ` +
        `sending the protocol default ${sent}`,
    );
    return action;
  }

  /**
   * Decide one request: the bot's action or the protocol default.
   *
   * Never sends a silent wrong action. The default (section 3.5) replaces
   * the bot's answer, and stderr says so, when the payload fails to parse,
   * `decide` throws (`safeMode`), `decide` returns something malformed
   * ({@link _checkedAnswer}), or the request already waited out its budget
   * (`timeout_ms` less {@link BIGBADBOTS_SEND_MARGIN_MS}) behind earlier
   * work, in which case the bot is not called. `decide` is synchronous and
   * cannot be interrupted, so an answer that comes back past its budget is
   * still sent, with a warning: if it missed `timeout_ms` the server drops
   * it and plays the same default. Under `safeMode = false` a parse
   * failure, a throw or a malformed answer is a {@link BotDecisionError}; a
   * slow answer is not.
   */
  decide(request: Record<string, unknown>): { action: _WireAnswer | null; latencyMs: number } {
    const arrived = this.reader.receivedAt?.();
    const start = Date.now();
    const waited = arrived === undefined ? 0 : Math.max(start - arrived, 0);
    const elapsed = (): number => Date.now() - start;

    let state;
    try {
      state = _withContext(parseBigBadBotsTurnRequest(request), {
        arrivedAt: performance.now() - waited,
      });
    } catch (err) {
      if (!(err instanceof StateParseError)) throw err;
      console.error(`chipzen-sdk: Big Bad Bots turn_request failed to parse: ${err.message}`);
      if (!this.safeMode) throw new BotDecisionError(err.message);
      return { action: this.fallback(request, "the payload failed to parse"), latencyMs: elapsed() };
    }

    const budgetMs = Math.max(state.timeoutMs - BIGBADBOTS_SEND_MARGIN_MS, 1);
    if (waited >= budgetMs) {
      const why = `it waited ${waited}ms behind earlier work, past its ${budgetMs}ms budget`;
      return { action: this.fallback(request, why), latencyMs: elapsed() };
    }

    let returned: unknown;
    try {
      // `Bot.decide` is typed for poker; at this table it takes the Big Bad
      // Bots model (`BigBadBotsBot.decide` accepts both).
      returned = (this.bot.decide as (s: unknown) => unknown).call(this.bot, state);
    } catch (err) {
      if (err instanceof BotDecisionError) throw err;
      if (!this.safeMode) {
        throw new BotDecisionError(err instanceof Error ? err.message : String(err));
      }
      const { action, sent } = this.replacement(request);
      this.replaced.crashed(err, sent);
      return { action, latencyMs: elapsed() };
    }

    let action: _WireAnswer;
    try {
      action = _checkedAnswer(returned, state.validActions);
    } catch (err) {
      const message = `decide() returned ${(err as Error).message}`;
      if (!this.safeMode) throw new BotDecisionError(message);
      const { action: sentAction, sent } = this.replacement(request);
      this.replaced.report(message, sent);
      return { action: sentAction, latencyMs: elapsed() };
    }

    const latencyMs = elapsed();
    if (waited + latencyMs > budgetMs) {
      console.warn(
        `chipzen-sdk: Big Bad Bots request ${state.requestId}: answered ${waited + latencyMs}ms ` +
          `after it arrived, past its ${budgetMs}ms budget; sending it anyway (the server drops ` +
          "an answer later than timeout_ms and plays the protocol default)",
      );
    }
    return { action, latencyMs };
  }

  /**
   * Answer one `turn_request` (or a `reconnected.pending_request`), or send its
   * kept answer again.
   */
  async answer(request: Record<string, unknown>): Promise<void> {
    const { seat } = this;
    const requestId = request.request_id;
    if (typeof requestId === "string" && !this.asked.has(requestId)) {
      this.asked.add(requestId);
      if (seat.answer?.requestId === requestId) {
        // With the time left now.
        if (seat.request?.request_id === requestId) seat.request = request;
        await this.sendKept();
        return;
      }
    }
    const { action, latencyMs } = this.decide(request);
    if (seat.request?.request_id !== requestId) seat.fightBefore = seat.lastFight;
    seat.request = request;
    if (action === null) return;
    // Kept before it is sent: a lost connection does not say what arrived.
    this.keep(request, action);
    seat.unreportedMs = latencyMs;
    await this.sendKept();
  }

  /** `wire` is the answer to `request` from here on, and in a fight what the server repeats on the next miss. */
  private keep(request: Record<string, unknown>, wire: _WireAnswer): void {
    this.seat.answer = { requestId: request.request_id, wire };
    const state = request.state as Record<string, unknown> | undefined;
    if (state && typeof state === "object" && state.phase === "fight") {
      this.seat.lastFight = { round: state.round, action: wire.action };
    }
  }

  private async sendKept(): Promise<void> {
    const { seat } = this;
    if (seat.answer === null) return;
    await sendAnswer(this.ws, {
      type: "turn_action",
      match_id: this.matchId,
      request_id: seat.answer.requestId, // MUST echo
      ...seat.answer.wire,
    });
    const latencyMs = seat.unreportedMs;
    if (latencyMs === null) return;
    seat.unreportedMs = null;
    _callHook("onDecisionLatency", () => this.bot.onDecisionLatency(latencyMs), this.safeMode);
  }

  /**
   * Retry an `action_rejected` once with the request's protocol default,
   * which is always well-shaped (section 3.7). A second rejection gets no
   * retry; the server applies the default itself when the time runs out.
   */
  async retryRejected(msg: Record<string, unknown>): Promise<void> {
    const requestId = msg.request_id;
    console.warn(
      `chipzen-sdk: action rejected (${String(msg.reason)}): ${String(msg.message ?? "")} -- ` +
        `${String(msg.remaining_ms ?? 0)}ms remaining`,
    );
    const { seat } = this;
    const rejected = seat.request;
    if (rejected === null || rejected.request_id !== requestId) {
      console.warn(`chipzen-sdk: no retry for rejected request ${String(requestId)}`);
      return;
    }
    seat.request = null;
    // The default repeats the tick before this one, not the rejected answer.
    seat.lastFight = seat.fightBefore;
    const retry = this.fallback(rejected, "the answer was rejected");
    if (retry === null) return;
    this.keep(rejected, retry);
    await this.sendKept();
  }

  /**
   * Track the fight action as applied (after defaults and corrections):
   * what the server repeats on a missed tick.
   */
  noteTurnResult(msg: Record<string, unknown>): void {
    const details = msg.details as Record<string, unknown> | undefined;
    if (!details || typeof details !== "object" || details.phase !== "fight") return;
    const { lastFight } = this.seat;
    this.seat.lastFight = {
      round: "round" in details ? details.round : lastFight.round,
      action: typeof details.action === "string" ? details.action : lastFight.action,
    };
  }
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

export interface AsyncMessageReader {
  next(): Promise<string | null>;
  /**
   * Optional: when (`Date.now()`) the message the last `next()` returned
   * arrived. The Big Bad Bots loop uses it to see how long a request
   * already waited behind earlier work; readers without it count as no wait.
   */
  receivedAt?(): number | undefined;
  /**
   * Optional: the close code once `next()` has resolved `null` (`undefined`
   * while open, or when the socket closed with no close frame). A `4000`
   * means another connection of this bot took the seat over.
   */
  closeCode?(): number | undefined;
  /**
   * Optional: the close reason the server sent, once `next()` has resolved
   * `null` (`undefined` while open or when there was no close frame).
   */
  closeReason?(): string | undefined;
}

/** How long after a socket error the reader waits for the `close` event. */
const ERROR_CLOSE_MS = 1000;

/**
 * Adapts a `ws.WebSocket` to a pull-based async iterator the session
 * loop can drive.
 *
 * Resolves with `null` when the underlying socket closes. Errors on
 * the socket are not surfaced to consumers — they cause `next()` to
 * return `null` and the caller's outer reconnect logic decides what to do.
 */
export class _NodeWebSocketReader implements AsyncMessageReader {
  private readonly queue: Array<{ msg: string; at: number }> = [];
  private readonly waiters: Array<(msg: string | null) => void> = [];
  private closed = false;
  private lastAt: number | undefined;
  private code: number | undefined;
  private reason: string | undefined;

  constructor(ws: WebSocket) {
    ws.on("message", (data) => {
      const msg = data.toString();
      const at = Date.now();
      const w = this.waiters.shift();
      if (w) {
        this.lastAt = at;
        w(msg);
      } else {
        this.queue.push({ msg, at });
      }
    });
    ws.on("close", (code: number, reason: Buffer) => {
      this.code = code;
      this.reason = reason?.toString();
      this._close();
    });
    // `close` follows, with the code the server sent. If it takes long, stop anyway.
    ws.on("error", () => setTimeout(() => this._close(), ERROR_CLOSE_MS).unref());
  }

  async next(): Promise<string | null> {
    const queued = this.queue.shift();
    if (queued !== undefined) {
      this.lastAt = queued.at;
      return queued.msg;
    }
    if (this.closed) return null;
    return new Promise((resolve) => this.waiters.push(resolve));
  }

  receivedAt(): number | undefined {
    return this.lastAt;
  }

  closeCode(): number | undefined {
    return this.code;
  }

  closeReason(): string | undefined {
    return this.reason;
  }

  /** Whether the socket closed other than normally (1000, 1001, or a close frame with no code). */
  dropped(): boolean {
    return this.closed && ![1000, 1001, 1005].includes(this.code ?? 0);
  }

  private _close(): void {
    if (this.closed) return;
    this.closed = true;
    while (this.waiters.length) {
      const w = this.waiters.shift();
      if (w) w(null);
    }
  }
}

export function _waitForOpen(ws: WebSocket): Promise<void> {
  if (ws.readyState === WebSocket.OPEN) return Promise.resolve();
  return new Promise((resolve, reject) => {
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
}

/**
 * Turn an `Action.allIn()` into the shove the table offers.
 *
 * Poker tables offer no `all_in` action: a shove is `raise` to `maxRaise`
 * (POKER-GAME-STATE-PROTOCOL section 2), and sending `all_in` gets
 * `action_rejected`. So an all-in is resolved against the offered actions at
 * send time: `raise` to `maxRaise` when `raise` is offered, else `call` when
 * `call` is offered (a call is capped at your stack), else `check`. A table
 * that does offer `all_in` gets it as is. Every other action is returned
 * unchanged.
 */
export function _resolveAllIn(
  action: Action,
  validActions: readonly string[] | undefined,
  maxRaise: number,
): Action {
  const valid = new Set(validActions ?? []);
  if (action.action !== "all_in" || valid.has("all_in")) return action;
  if (valid.has("raise")) return Action.raiseTo(maxRaise);
  if (valid.has("call")) return Action.call();
  return Action.check();
}

/**
 * The action sent in place of the bot's when `decide()` throws or returns a
 * non-`Action` (under safeMode), and on an `action_rejected` retry.
 *
 * `check` when legal, else `fold`, mirroring the server's own auto-action
 * (TRANSPORT-PROTOCOL section 8.12). The variant turns that offer neither
 * get that variant's protocol default instead:
 *
 * - a 2-7 Triple Draw draw turn (`["draw"]`): a stand pat;
 * - a Pineapple OFC turn (`["place"]`): the default placement of
 *   OFC-GAME-STATE-PROTOCOL.md section 5.9, built from `state` (see
 *   {@link _ofcDefaultPlacement}).
 */
export function _safeFallbackAction(
  validActions: readonly string[] | undefined,
  state?: GameState,
): Action {
  const valid = new Set(validActions ?? []);
  if (valid.has("check")) return Action.check();
  if (!valid.has("fold")) {
    // A 2-7 Triple Draw draw turn offers exactly `["draw"]`, so `fold` would
    // be rejected; a stand pat is the server's own default there.
    if (valid.has("draw")) return Action.standPat();
    // An OFC turn offers exactly `["place"]`: no fold, no check.
    if (valid.has("place")) return _ofcDefaultPlacement(state);
  }
  return Action.fold();
}

/**
 * Pineapple OFC: the protocol's default placement (OFC-GAME-STATE-PROTOCOL.md
 * section 5.9), which is also what the server substitutes for a seat that
 * times out: each card goes to the row with the most remaining capacity,
 * ties toward the back (`bottom`, then `middle`, then `top`). The first
 * `state.place` of `state.cardsToPlace` are placed and the next
 * `state.mustDiscard` are discarded, so the result is legal for any state
 * the server sends.
 *
 * Without a state (an `action_rejected` for a turn this session never saw)
 * it is an empty placement, which the server rejects and then applies its
 * own default for, as it would for no answer at all.
 */
export function _ofcDefaultPlacement(state?: GameState): Action {
  const capacity: Record<string, number> = { ...(state?.rowCapacity ?? {}) };
  // Back to front, then any row name this release has not heard of.
  const order = ["bottom", "middle", "top"].filter((name) => name in capacity);
  for (const name of Object.keys(capacity)) if (!order.includes(name)) order.push(name);

  const cards = [...(state?.cardsToPlace ?? [])];
  const place = state?.place ?? 0;
  const placements: Array<[string, string]> = [];
  for (const card of cards.slice(0, place)) {
    let best: string | undefined;
    for (const row of order) {
      // Strictly greater, so a tie keeps the row nearer the back.
      if ((capacity[row] ?? 0) > (best === undefined ? 0 : (capacity[best] ?? 0))) best = row;
    }
    if (best === undefined) break;
    placements.push([card, best]);
    capacity[best] = (capacity[best] ?? 0) - 1;
  }
  return Action.place(placements, cards.slice(place, place + (state?.mustDiscard ?? 0)));
}

/**
 * Pull `match_id` out of a Chipzen WebSocket URL. Path shape is
 * `.../ws/match/<match_id>/...`. Returns `""` if the URL doesn't
 * match the expected pattern.
 */
export function _extractMatchId(url: string): string {
  // Match the segment between "/ws/match/" and the next "/" (or end of URL).
  // Permissive on the inner shape — server-side IDs may be UUIDs,
  // shortened hashes, or namespaced strings like `m_abc_123`.
  const m = /\/ws\/match\/([^/?#]+)/.exec(url);
  return m ? (m[1] ?? "") : "";
}

/**
 * Send an answer, once what arrived while the bot blocked the event loop was
 * read. A send that fails would close the socket with a takeover (4000) or a
 * `match_end` still unread.
 *
 * Not while other matches are open: the wait would include their bots' thinking.
 */
async function sendAnswer(
  ws: WebSocket | SessionWebSocket,
  msg: Record<string, unknown>,
): Promise<void> {
  // The first turn ends the round the bot blocked; sockets are read in the next.
  for (let turn = 0; turn < 2 && openSessions === 1; turn++) {
    await new Promise<void>((resolve) => setImmediate(resolve));
  }
  await sendJson(ws, msg);
}

async function sendJson(
  ws: WebSocket | SessionWebSocket,
  msg: Record<string, unknown>,
): Promise<void> {
  const payload = JSON.stringify(msg);
  const result = (ws as { send: (data: string) => unknown }).send(payload);
  if (result && typeof (result as Promise<unknown>).then === "function") {
    await (result as Promise<unknown>);
  }
}

function parseJson(raw: string): Record<string, unknown> {
  return JSON.parse(raw) as Record<string, unknown>;
}
