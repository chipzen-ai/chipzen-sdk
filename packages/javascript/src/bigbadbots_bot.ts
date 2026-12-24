/**
 * Base class for Big Bad Bots bots, and the safe fallback answers.
 *
 * Extend {@link BigBadBotsBot} and implement `act()` (one fight tick). The
 * three gear-up calls have working defaults you can override:
 * `chooseBody()`, `bid()` and `fit()`.
 *
 * The session loop is the same one every Chipzen bot runs (`runBot` /
 * `runExternalBot`): at a table whose server `hello` declares
 * `state_shape: "bigbadbots"` it parses each `turn_request` into the model
 * for its call and hands it to `decide()`, which routes on `state.phase`. A
 * `BigBadBotsBot` declares `supported_games: ["bigbadbots"]` in its `hello`
 * unless the caller passes its own list.
 *
 * Mirrors the Python SDK's `chipzen.BigBadBotsBot`. See
 * `docs/protocol/BIGBADBOTS-GAME-STATE-PROTOCOL.md`; section numbers below
 * refer to it.
 */

import {
  _withContext,
  gameConfigFromMatchStart,
  isBigBadBotsState,
  parseBigBadBotsGameConfig,
  ruleSetFromGameConfig,
  StateParseError,
  withRules,
  type AuctionState,
  type BigBadBotsGameConfig,
  type BigBadBotsTurnState,
  type BodyShopState,
  type FightActionKind,
  type FightClock,
  type FightState,
  type FittingState,
  type RuleSet,
} from "./bigbadbots.js";
import { ruleSetWarnings } from "./bigbadbots_rules.js";
import { Bot } from "./bot.js";
import { Action, type GameState } from "./models.js";
import { kindOf } from "./replaced.js";

/** The fight actions the server repeats on a missed tick (section 3.5). Any other previous action defaults to `idle`. */
export const REPEATED_ON_MISS: readonly FightActionKind[] = ["block", "move_in", "move_out"];

/**
 * Base class for a Big Bad Bots bot: one method per phase.
 *
 * | `state.phase`        | Method         | State model      |
 * |----------------------|----------------|------------------|
 * | `body_shop`          | `chooseBody()` | `BodyShopState`  |
 * | `auction` (per lot)  | `bid()`        | `AuctionState`   |
 * | `fitting`            | `fit()`        | `FittingState`   |
 * | `fight` (per tick)   | `act()`        | `FightState`     |
 *
 * Only `act()` is required. Every step is simultaneous: both seats are asked
 * at the same moment, and nothing about the opponent's answer reaches you
 * before you answer.
 *
 * **Rule sets.** Every state carries `state.rules`, the rule set this match
 * is played under: its id and every number it plays by, as `match_start`
 * sent them. Read the numbers from there and the bot runs unchanged when a
 * new rule set changes them.
 *
 * **Timing.** A fight tick's `state.timeoutMs` is the response window plus
 * what is left of your time bank (section 3.4), which lasts the whole match;
 * `state.clock` has the two apart, and `state.timeLeftMs()` says how much of
 * `timeoutMs` is left now. The methods are synchronous and JavaScript cannot
 * interrupt them, so keep `act()` well inside `state.clock.windowMs`. The SDK sends the protocol's default
 * for the call (see {@link fallbackAction}) and logs a warning when a method
 * throws (under `safeMode`), returns something that does not have the
 * shape of an answer to the call (a Promise included), or when a request already
 * waited out its time behind a slow earlier answer. An answer that comes
 * back after its time is still sent; the server drops a late answer and
 * plays that same default (section 3.5).
 *
 * The lifecycle hooks of {@link Bot} (`onMatchStart`, `onRoundStart`,
 * `onTurnResult`, `onRoundResult`, `onMatchEnd`, `onDecisionLatency`, ...)
 * all fire as usual.
 *
 * @example
 * ```ts
 * import { Action, BigBadBotsBot, type FightState } from "@chipzen-ai/bot";
 *
 * export class MyFighter extends BigBadBotsBot {
 *   act(state: FightState): Action {
 *     if (state.distance > state.me.strikeRange) return Action.act("move_in");
 *     return Action.act("punch_high");
 *   }
 * }
 * ```
 */
export abstract class BigBadBotsBot extends Bot {
  /**
   * The rule set and its full parameter table, parsed from
   * `match_start.game_config` (or `reconnected.game_config`) by the default
   * `onMatchStart` / `onReconnected`. `null` until then. If you override
   * either hook, call `super` to keep it.
   */
  gameConfig: BigBadBotsGameConfig | null = null;

  /** `gameConfig`'s rule set, typed and read-only; the same object every call gets as `state.rules`. */
  rules: RuleSet | null = null;

  // ------------------------------------------------------------------
  // Routing
  // ------------------------------------------------------------------

  /**
   * Route one `turn_request` to the method for its phase. You do not
   * normally override this; override the per-phase methods. It fills in
   * `state.rules` from {@link rules}, and on a fight tick `state.clock`,
   * before routing.
   *
   * @throws TypeError if `state` is not a Big Bad Bots state (the bot was seated at a poker table).
   */
  override decide(state: GameState | BigBadBotsTurnState): Action {
    if (!isBigBadBotsState(state)) {
      throw new TypeError("BigBadBotsBot received a poker GameState; it only plays bigbadbots");
    }
    let s = this.rules !== null && state.rules === null ? withRules(state, this.rules) : state;
    // A state built by hand, or copied with `{ ...state }`, has no timeLeftMs.
    if (typeof s.timeLeftMs !== "function") s = _withContext(s, {});
    switch (s.phase) {
      case "fight":
        return this.act(withClock(s, this.gameConfig));
      case "auction":
        return this.bid(s);
      case "body_shop":
        return this.chooseBody(s);
      case "fitting":
        return this.fit(s);
      default:
        throw new RangeError(
          `not a Big Bad Bots phase: ${JSON.stringify((s as { phase?: unknown }).phase)}`,
        );
    }
  }

  // ------------------------------------------------------------------
  // One method per phase
  // ------------------------------------------------------------------

  /**
   * Body shop: buy one body from `state.offer`.
   *
   * The default buys the **first body on the offer**, which is also what the
   * server applies when no answer arrives in time (section 3.5). It is a
   * legal answer, not a strategy.
   */
  chooseBody(state: BodyShopState): Action {
    const first = state.offer[0];
    if (first === undefined) throw new RangeError("the body shop offer is empty");
    return Action.chooseBody(first.id);
  }

  /**
   * Auction: one sealed bid on `state.lot`, from `0` to `state.me.credits`.
   *
   * Called once per lot. The default bids `0` (pass), which is also the
   * server's default for a missed bid.
   */
  bid(_state: AuctionState): Action {
    return Action.bid(0);
  }

  /**
   * Fitting: put parts from `state.owned` into the slots of `state.slots`.
   *
   * Name slots by their index into `state.slots`. The default fits each
   * slot, in order, with the first unused owned part of that slot's type.
   * That is **legal, not good**: it ignores what the parts do. (The server's
   * default for a missed fitting is the empty fitting.)
   */
  fit(state: FittingState): Action {
    const fitting: Record<number, string> = {};
    const used = new Set<number>();
    state.slots.forEach((slotType, slotIndex) => {
      const partIndex = state.owned.findIndex(
        (part, i) => !used.has(i) && part.slot === slotType,
      );
      if (partIndex >= 0) {
        fitting[slotIndex] = state.owned[partIndex]!.id;
        used.add(partIndex);
      }
    });
    return Action.fit(fitting);
  }

  /**
   * Fight: this tick's action, built with `Action.act`.
   *
   * Called once per tick, several times a second, so keep it fast: stay
   * inside `state.clock.windowMs` and the time bank is never
   * touched. `state.validActions` is always all ten fight actions; whether
   * one can be performed now (stamina, a busy fighter, a used special) is
   * decided when the tick resolves.
   */
  abstract act(state: FightState): Action;

  // ------------------------------------------------------------------
  // Match context
  // ------------------------------------------------------------------

  /**
   * Parse `match_start.game_config` into {@link gameConfig} and {@link rules}.
   *
   * Logs a warning when the rule set is not one this SDK release knows, or
   * differs from its published numbers (`ruleSetWarnings`); the bot plays on
   * the values `match_start` sent either way.
   *
   * If you override this, call `super.onMatchStart(matchInfo)`.
   */
  override onMatchStart(matchInfo: Record<string, unknown>): void {
    this.learnGameConfig(matchInfo);
  }

  /**
   * Re-learn {@link gameConfig} and {@link rules} from a `reconnected` message.
   * If you override this, call `super.onReconnected(message)`.
   */
  override onReconnected(message: Record<string, unknown>): void {
    if ("game_config" in message) this.learnGameConfig(message);
  }

  private learnGameConfig(message: Record<string, unknown>): void {
    this.gameConfig = readGameConfig(message);
    try {
      this.rules = ruleSetFromGameConfig(this.gameConfig);
    } catch (err) {
      if (!(err instanceof StateParseError)) throw err;
      // The server's table lacks a section the typed view needs. Keep
      // playing: gameConfig.ruleSet still holds everything it sent.
      this.rules = null;
      console.warn(
        `chipzen-sdk: rule set ${JSON.stringify(this.gameConfig.ruleSetId)} could not be read ` +
          `into state.rules (${err.message}); it is null for this match, and ` +
          "gameConfig.ruleSet holds the raw table",
      );
      return;
    }
    for (const warning of ruleSetWarnings(this.rules)) console.warn(`chipzen-sdk: ${warning}`);
  }
}

/**
 * `state` with its `clock` filled in, when the window is known. Must never
 * throw: a bot that does not call `super.onMatchStart` may keep anything in
 * `gameConfig` and `rules`.
 */
function withClock(state: FightState, config: BigBadBotsGameConfig | null): FightState {
  if ((state.clock ?? null) !== null) return state;
  const rules = state.rules as { deadline?: Partial<RuleSet["deadline"]> | null } | null;
  const windowMs: unknown = config?.responseClock?.deadlineMs ?? rules?.deadline?.deadlineMs;
  if (typeof windowMs !== "number" || !Number.isFinite(windowMs)) {
    // `undefined` in a state written by hand becomes `null`.
    return state.clock === null ? state : _withContext(state, { clock: null });
  }
  const clock: FightClock = Object.freeze({
    windowMs,
    myBankMs: Math.max(state.timeoutMs - windowMs, 0),
  });
  return _withContext(state, { clock });
}

function readGameConfig(message: Record<string, unknown>): BigBadBotsGameConfig {
  try {
    return gameConfigFromMatchStart(message);
  } catch (err) {
    const raw = message?.game_config;
    if (!(err instanceof StateParseError) || raw === null || typeof raw !== "object") throw err;
    if (!("response_clock" in raw)) throw err;
    // An unreadable clock must not cost the bot its rule set. If something
    // else is wrong, this throws for that.
    const { response_clock: _unreadable, ...rest } = raw as Record<string, unknown>;
    const config = parseBigBadBotsGameConfig(rest);
    console.warn(
      `chipzen-sdk: game_config.response_clock could not be read (${err.message}); ` +
        "state.clock uses the rule set's own deadline for this match",
    );
    return config;
  }
}

// ---------------------------------------------------------------------------
// The safe fallback (section 3.5)
// ---------------------------------------------------------------------------

/**
 * The protocol's default answer for a Big Bad Bots `turn_request`.
 *
 * This is exactly what the server applies to a seat that does not answer in
 * time (section 3.5), so sending it never plays something the protocol
 * would not have played anyway:
 *
 * - `body_shop`: the first body on the offer;
 * - `auction`: a bid of `0`;
 * - `fitting`: the empty fitting;
 * - `fight`: `previousFightAction` if it is `block`, `move_in` or
 *   `move_out`, otherwise `idle`.
 *
 * Works on the raw message, so it still answers when the payload itself
 * failed to parse. Returns `null` when no default can be built (an unknown
 * phase, or a body shop with no readable offer); the caller then sends
 * nothing and the server applies its own default when the time runs out.
 */
export function fallbackAction(
  request: Record<string, unknown>,
  previousFightAction: string | null,
): Action | null {
  const state = request?.state;
  if (state === null || typeof state !== "object" || Array.isArray(state)) return null;
  const s = state as Record<string, unknown>;
  switch (s.phase) {
    case "fight":
      if ((REPEATED_ON_MISS as readonly (string | null)[]).includes(previousFightAction)) {
        return Action.act(previousFightAction as FightActionKind);
      }
      return Action.act("idle");
    case "auction":
      return Action.bid(0);
    case "fitting":
      return Action.fit({});
    case "body_shop": {
      const offer = s.offer;
      if (Array.isArray(offer) && offer.length > 0) {
        const first = offer[0] as Record<string, unknown> | null;
        if (first && typeof first === "object" && typeof first.id === "string") {
          return Action.chooseBody(first.id);
        }
      }
      return null;
    }
    default:
      return null;
  }
}

/**
 * Whether `action` is an {@link Action} naming one of `validActions`.
 *
 * Used to catch a handler that returned something the server would reject
 * outright (`undefined`, a Promise, a poker action, a gear-up action in the
 * fight) before it is sent.
 */
export function isAnswerShaped(action: unknown, validActions: readonly string[]): action is Action {
  return action instanceof Action && validActions.includes(action.action);
}

/** An answer as it goes on the wire. */
export interface _WireAnswer {
  readonly action: string;
  readonly params: Readonly<Record<string, unknown>>;
}

/**
 * The longest id or slot key, and the most `fit` entries, that today's server
 * takes. The table in section 4.4 is stricter. An answer between the two is sent
 * as it is: the server reads it, and may use the rest of a fitting.
 */
const MAX_TEXT = 64;
const MAX_FIT_ENTRIES = 64;
/** A bot message is at most 4096 bytes; a longer one closes the connection. The rest is for the envelope. */
const MAX_ANSWER_BYTES = 3900;

/**
 * `action` as it goes on the wire, if it has the shape of an answer.
 *
 * The rules are those of section 4.4. A legal answer is not required: the
 * server corrects a body that is not on the offer or a bid that is too high.
 * The result is a copy, so nothing the bot does later can change it. It has
 * `action` and `params` only; the server reads no other field.
 *
 * @throws RangeError if the server would take the answer for malformed. The
 * message continues "decide() returned".
 */
export function _checkedAnswer(action: unknown, validActions: readonly string[]): _WireAnswer {
  if (!(action instanceof Action)) {
    throw new RangeError(`${kindOf(action)}, not one of ${validActions.join(", ")}`);
  }
  let raw: unknown;
  try {
    raw = action.toWire();
  } catch (err) {
    throw new RangeError(`an action whose toWire() threw ${String(err)}`);
  }
  if (!isObject(raw)) throw new RangeError(`an action whose toWire() gave ${kindOf(raw)}`);
  let text: string;
  let wire: Record<string, unknown>;
  try {
    text = JSON.stringify({ action: raw.action, params: raw.params });
    wire = JSON.parse(text) as Record<string, unknown>;
  } catch (err) {
    throw new RangeError(`an action that cannot be sent as JSON (${String(err)})`);
  }
  const { action: name, params = {} } = wire;
  if (typeof name !== "string" || !validActions.includes(name)) {
    throw new RangeError(
      `${String(name).slice(0, MAX_TEXT)}, not one of ${validActions.join(", ")}`,
    );
  }
  if (Buffer.byteLength(text, "utf-8") > MAX_ANSWER_BYTES) {
    throw new RangeError(`${name} with more than ${MAX_ANSWER_BYTES} bytes`);
  }
  if (!isObject(params) || !paramsShaped(name, params)) {
    throw new RangeError(`${name} with malformed params ${JSON.stringify(params).slice(0, 100)}`);
  }
  return { action: name, params };
}

/** Whether `params`, as read from JSON, are those of the answer `name`. */
function paramsShaped(name: string, params: Record<string, unknown>): boolean {
  const keys = Object.keys(params);
  const only = (key: string): boolean => keys.length === 1 && keys[0] === key;
  switch (name) {
    case "choose_body":
      return only("body") && isShortText(params.body);
    case "bid": {
      const { amount } = params;
      // Whole and in the signed 64-bit range: JSON.stringify writes such a number in full.
      return (
        only("amount") && Number.isInteger(amount) && (amount as number) >= -(2 ** 63) && (amount as number) < 2 ** 63
      );
    }
    case "fit": {
      if (!only("fit") || !isObject(params.fit)) return false;
      const entries = Object.entries(params.fit);
      // The server drops an odd part alone, and fits the others.
      return (
        entries.length <= MAX_FIT_ENTRIES &&
        entries.every(([slot, part]) => isShortText(slot) && (isShortText(part) || isPlain(part)))
      );
    }
    default:
      return keys.length === 0; // a fight action
  }
}

function isObject(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function isPlain(value: unknown): boolean {
  return value === null || typeof value === "number" || typeof value === "boolean";
}

function isShortText(value: unknown): boolean {
  return typeof value === "string" && [...value].length <= MAX_TEXT;
}
