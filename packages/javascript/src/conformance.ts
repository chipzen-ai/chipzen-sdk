/**
 * Protocol-conformance harness used by `chipzen-sdk validate --check-connectivity`.
 *
 * Mirrors the Python harness in `packages/python/src/chipzen/conformance.py`
 * — same scenario shape, same severity model, same canned protocol
 * exchange (handshake + one full hand + match_end). A clean run means
 * the upload pipeline will accept the bot on protocol grounds. It does
 * NOT mean the bot is good.
 *
 * Implementation: drives `_runSession` from `client.ts` against an
 * in-process mock WebSocket rather than spinning up a real server. The
 * `ws` transport is well-tested upstream; what we verify here is the
 * bot's own protocol handling, which is the only part the user's code
 * influences.
 */

import { inspect } from "node:util";

import {
  _runSession,
  type AsyncMessageReader,
  type HookWatch,
  type SessionWebSocket,
} from "./client.js";
import { type Bot } from "./bot.js";

export type Severity = "pass" | "warn" | "fail";

/** Single conformance scenario result. Same shape as `ValidationResult`. */
export interface ConformanceCheck {
  severity: Severity;
  name: string;
  message: string;
}

const MATCH_ID = "m_conformance_test";

/** The hold'em action vocabulary: the default legal set for a classified `turn_action`. */
export const NLHE_ACTIONS: ReadonlySet<string> = new Set(["fold", "check", "call", "raise", "all_in"]);
/** 2-7 Triple Draw's vocabulary: the hold'em one plus `draw`. Opt-in, per scenario. */
export const DRAW27_ACTIONS: ReadonlySet<string> = new Set([...NLHE_ACTIONS, "draw"]);
/** Pineapple OFC's vocabulary: `place` and nothing else. Opt-in, per scenario. */
export const OFC_ACTIONS: ReadonlySet<string> = new Set(["place"]);

// ---------------------------------------------------------------------------
// Mock WebSocket — replays a scripted message sequence
// ---------------------------------------------------------------------------

/**
 * Scripted reader: serves a fixed list of messages then signals close
 * with `null`. Implements the same interface `_NodeWebSocketReader`
 * does so `_runSession` can drive it directly.
 */
class _ScriptedReader implements AsyncMessageReader {
  private index = 0;

  constructor(
    private readonly messages: string[],
    /** Awaited before each message is handed out. */
    private readonly ready?: () => Promise<void>,
  ) {}

  async next(): Promise<string | null> {
    await this.ready?.();
    if (this.index >= this.messages.length) return null;
    return this.messages[this.index++] ?? null;
  }
}

/**
 * Capturing socket: records every payload the session loop sends so we
 * can verify the protocol envelopes after the scenario runs.
 */
class _CapturingSocket implements SessionWebSocket {
  readonly sent: string[] = [];
  send(data: string): void {
    this.sent.push(data);
  }
  close(): void {
    // no-op — the scripted reader controls the scenario lifetime.
  }
}

// ---------------------------------------------------------------------------
// Canned protocol messages — one full hand
// ---------------------------------------------------------------------------

/**
 * The server's handshake reply. `gameType` is the platform-level game
 * identifier (`nlhe_6max`, `draw27`, ...); the SDK does not branch on it.
 * It branches on the optional `game` descriptor's `state_shape`
 * (LAYER2-COMMON section 2), which is added only when `game` is passed.
 */
function serverHello(
  gameType = "nlhe_6max",
  game?: Record<string, unknown>,
): Record<string, unknown> {
  return {
    type: "hello",
    match_id: MATCH_ID,
    seq: 1,
    server_ts: "2026-04-13T14:30:05.123Z",
    supported_versions: ["1.0"],
    selected_version: "1.0",
    server_name: "chipzen",
    game_type: gameType,
    capabilities: [],
    ...(game ? { game } : {}),
  };
}

function matchStart(): Record<string, unknown> {
  return {
    type: "match_start",
    match_id: MATCH_ID,
    seq: 2,
    server_ts: "2026-04-13T14:30:06.000Z",
    seats: [
      { seat: 0, participant_id: "p0", display_name: "You", is_self: true },
      { seat: 1, participant_id: "p1", display_name: "Opp", is_self: false },
    ],
    game_config: {
      variant: "nlhe",
      starting_stack: 1000,
      small_blind: 5,
      big_blind: 10,
      ante: 0,
      num_players: 2,
    },
    turn_timeout_ms: 5000,
    your_seat: 0,
  };
}

function roundStart(): Record<string, unknown> {
  return {
    type: "round_start",
    match_id: MATCH_ID,
    seq: 3,
    server_ts: "2026-04-13T14:30:07.000Z",
    round_id: "r_1",
    round_number: 1,
    state: {
      hand_number: 1,
      dealer_seat: 0,
      your_hole_cards: ["Ah", "Kd"],
      pot: 15,
      post_blind_stacks: [995, 990],
      stacks: [1000, 1000],
      deck_commitment: "",
    },
  };
}

/** Internal, for tests: the hold'em `turn_request` fixture (Python `_turn_request`). */
export function _turnRequest(): Record<string, unknown> {
  return turnRequest();
}

/** The heads-up hand of `STREETS`. */
const HAND = (
  [
    [0, "post_small_blind", 5, "preflop"],
    [1, "post_big_blind", 10, "preflop"],
    [0, "call", 5, "preflop"],
    [1, "check", 0, "preflop"],
    [1, "check", 0, "flop"],
    [0, "check", 0, "flop"],
    [1, "raise", 10, "turn"],
    [0, "call", 10, "turn"],
    [1, "check", 0, "river"],
  ] as const
).map(([seat, action, amount, phase]) => ({ seat, action, amount, phase, is_timeout: false }));

/**
 * The decisions `validate` asks for: what changes in `turn_request` from one to
 * the next. First one heads-up hand, street by street: you post the small blind on
 * the button and call; the flop is checked to you, the opponent bets the turn, the
 * river is checked to you. The last one is preflop at a table of three, where there
 * are two opponents: the question a real match server sent, the same as in the
 * package check's recording. All are those of the Python SDK's `conformance.STREETS`.
 */
export const STREETS = {
  preflop: {
    validActions: ["fold", "call", "raise"],
    state: {
      board: [] as string[],
      pot: 15,
      your_stack: 995,
      opponent_stacks: [990],
      to_call: 5,
      min_raise: 20,
      max_raise: 995,
      action_history: HAND.slice(0, 2),
    },
  },
  flop: {
    validActions: ["check", "raise"],
    state: {
      board: ["2s", "7d", "Tc"],
      pot: 20,
      your_stack: 990,
      opponent_stacks: [990],
      to_call: 0,
      min_raise: 10,
      max_raise: 990,
      action_history: HAND.slice(0, 5),
    },
  },
  turn: {
    validActions: ["fold", "call", "raise"],
    state: {
      board: ["2s", "7d", "Tc", "Kh"],
      pot: 30,
      your_stack: 990,
      opponent_stacks: [980],
      to_call: 10,
      min_raise: 20,
      max_raise: 990,
      action_history: HAND.slice(0, 7),
    },
  },
  river: {
    validActions: ["check", "raise"],
    state: {
      board: ["2s", "7d", "Tc", "Kh", "3c"],
      pot: 40,
      your_stack: 980,
      opponent_stacks: [980],
      to_call: 0,
      min_raise: 10,
      max_raise: 980,
      action_history: HAND.slice(0, 9),
    },
  },
  "three players": {
    seat: 1,
    validActions: ["fold", "call", "raise"],
    state: {
      phase: "preflop",
      your_hole_cards: ["3h", "Ah"],
      board: [],
      pot: 250,
      your_stack: 9950,
      opponent_stacks: [9900, 9900],
      to_call: 50,
      min_raise: 200,
      max_raise: 10000,
      action_history: [
        { seat: 1, action: "post_small_blind", amount: 50, phase: "preflop", is_timeout: false },
        { seat: 2, action: "post_big_blind", amount: 100, phase: "preflop", is_timeout: false },
        { seat: 0, action: "call", amount: 100, phase: "preflop", is_timeout: false },
      ],
    },
  },
};
export type Street = keyof typeof STREETS;

/** The `turn_request` for one decision of {@link STREETS}. */
export function streetTurnRequest(street: Street): Record<string, unknown> {
  return turnRequest(street);
}

function turnRequest(street: Street = "preflop"): Record<string, unknown> {
  const asked = STREETS[street];
  return {
    type: "turn_request",
    match_id: MATCH_ID,
    seq: 4,
    server_ts: "2026-04-13T14:30:07.500Z",
    seat: "seat" in asked ? asked.seat : 0,
    request_id: "req_1",
    timeout_ms: 5000,
    turn_duration_ms: 5000,
    deadline_ts: 1776090612500,
    valid_actions: [...asked.validActions],
    state: {
      hand_number: 1,
      phase: street,
      your_hole_cards: ["Ah", "Kd"],
      ...structuredClone(asked.state),
    },
  };
}

function turnResult(
  seq = 5,
  {
    seat = 0,
    action = "call",
    amount = 5,
    pot = 20,
    stacks = [990, 990],
  } = {},
): Record<string, unknown> {
  return {
    type: "turn_result",
    match_id: MATCH_ID,
    seq,
    server_ts: "2026-04-13T14:30:08.000Z",
    seat,
    details: { action, amount, pot, stacks, is_timeout: false },
  };
}

function roundResult(
  seq = 6,
  { winner = 0, pot = 20, stacks = [1010, 990], actionHistory = HAND.slice(0, 3) as unknown[] } = {},
): Record<string, unknown> {
  return {
    type: "round_result",
    match_id: MATCH_ID,
    seq,
    server_ts: "2026-04-13T14:30:12.000Z",
    round_id: "r_1",
    round_number: 1,
    result: {
      hand_number: 1,
      winner_seats: [winner],
      pot,
      payouts: [{ seat: winner, amount: pot }],
      showdown: [],
      action_history: actionHistory,
      stacks,
      deck_commitment: "",
      deck_reveal: null,
    },
  };
}

/** `match_end` after one hand that left `stacks`, as `ownSeat` receives it. */
function matchEnd(
  seq = 7,
  { stacks = [1010, 990], startingStack = 1000, ownSeat = 0 } = {},
): Record<string, unknown> {
  const winner = stacks.indexOf(Math.max(...stacks));
  const name = (seat: number): string => (seat === ownSeat ? "You" : "Opp");
  return {
    type: "match_end",
    match_id: MATCH_ID,
    seq,
    server_ts: "2026-04-13T14:35:00.000Z",
    reason: "complete",
    results: stacks.map((stack, seat) => ({
      seat,
      name: name(seat),
      net_chips: stack - startingStack,
      hands_won: seat === winner ? 1 : 0,
      final_stack: stack,
      // A seat's own diagnostics: no other seat's entry has them.
      ...(seat === ownSeat ? { bot_errors: [], decision_latency_samples_ms: [3.2] } : {}),
    })),
    total_hands_played: 1,
    mode: "elimination",
    finishing_order: [winner, 1 - winner].map((seat, i) => ({
      place: i + 1,
      seat,
      name: name(seat),
    })),
    terminal_status: "completed",
  };
}

function turnRequestN(
  seq: number,
  requestId: string,
  street: Street = "preflop",
): Record<string, unknown> {
  return { ...turnRequest(street), seq, request_id: requestId };
}

function phaseChange(seq: number, phase: string, board: string[]): Record<string, unknown> {
  return {
    type: "phase_change",
    match_id: MATCH_ID,
    seq,
    server_ts: "2026-04-13T14:30:09.000Z",
    state: { phase, board },
  };
}

/**
 * Server-side rejection of a previously-sent `turn_action`. Drives the
 * SDK's safe-fallback retry path. The SDK should respond with a
 * `turn_action` echoing this same `request_id` and a safe action
 * (`check` or `fold`) within `remaining_ms`.
 */
function actionRejected(
  seq: number,
  requestId = "req_1",
  remainingMs = 4000,
): Record<string, unknown> {
  return {
    type: "action_rejected",
    match_id: MATCH_ID,
    seq,
    server_ts: "2026-04-13T14:30:08.000Z",
    request_id: requestId,
    reason: "Action 'check' is not valid. Valid actions: ['fold', 'call', 'raise']",
    message: "Action 'check' is not valid. Valid actions: ['fold', 'call', 'raise']",
    details: { valid_actions: ["fold", "call", "raise"] },
    submitted_action: "check",
    remaining_ms: remainingMs,
    valid_actions: ["fold", "call", "raise"],
  };
}

// ---------------------------------------------------------------------------
// 2-7 Triple Draw fixtures
//
// Fixtures ONLY, exactly like the Python SDK's: they are deliberately NOT
// wired into `runConformanceChecks`. An uploaded bot is a hold'em bot, and
// grading it at a table it never asked to sit at would fail every clean bot.
// They exist so tests can drive the real session loop with a real 27TD
// payload. The frames are the Python SDK's `_draw27_*` fixtures
// (`packages/python/src/chipzen/conformance.py`) value for value, so both
// SDKs are tested against the same frames; the shapes come from
// docs/protocol/DRAW27-GAME-STATE-PROTOCOL.md, the authority.
// ---------------------------------------------------------------------------

/** The server `hello`'s `game` descriptor at a 27TD table (DRAW27 section 1.1). */
export function _draw27GameDescriptor(): Record<string, unknown> {
  return {
    game_type: "draw27",
    variant: "27tripledraw",
    actions: ["call", "check", "draw", "fold", "raise"],
    phases: ["predraw", "draw1", "bet1", "draw2", "bet2", "draw3", "bet3", "showdown", "complete"],
    state_shape: "27tripledraw",
  };
}

/**
 * The server `hello` at a 27TD table. `withDescriptor` (the default) adds the
 * `game` descriptor a live 27TD table sends; without it the frame is the
 * Python fixture's `_server_hello(game_type="draw27")`.
 */
export function _draw27ServerHello(withDescriptor = true): Record<string, unknown> {
  return serverHello("draw27", withDescriptor ? _draw27GameDescriptor() : undefined);
}

/**
 * `match_start` for a heads-up 27TD table. `betting_structure` is FIXED
 * LIMIT, and the four sizes (`small_blind`, `big_blind`, `small_bet`,
 * `big_bet`) are four independent numbers. No `total_hands`, as for NLHE.
 */
export function _draw27MatchStart(seq = 2): Record<string, unknown> {
  return {
    type: "match_start",
    match_id: MATCH_ID,
    seq,
    server_ts: "2026-04-13T14:30:06.000Z",
    seats: [
      { seat: 0, participant_id: "p0", display_name: "You", is_self: true },
      { seat: 1, participant_id: "p1", display_name: "Opp", is_self: false },
    ],
    game_config: {
      variant: "27tripledraw",
      starting_stack: 10000,
      betting_structure: "fixed_limit",
      small_blind: 50,
      big_blind: 100,
      small_bet: 100,
      big_bet: 200,
      ante: 0,
      bet_cap: 5,
      num_betting_rounds: 4,
      num_draws: 3,
      cards_per_player: 5,
      escalation_unit: "small_bet",
      escalation_interval: 10,
      num_players: 2,
    },
    turn_timeout_ms: 5000,
    your_seat: 0,
  };
}

/** `round_start` for 27TD: five cards, and the new `draws_remaining`. */
export function _draw27RoundStart(seq = 3): Record<string, unknown> {
  return {
    type: "round_start",
    match_id: MATCH_ID,
    seq,
    server_ts: "2026-04-13T14:30:07.000Z",
    round_id: "r_1",
    round_number: 1,
    state: {
      hand_number: 1,
      dealer_seat: 0,
      your_hole_cards: ["Ah", "Kd", "9s", "7c", "3h"],
      pot: 150,
      post_blind_stacks: [9950, 9900],
      draws_remaining: 3,
      stacks: [10000, 10000],
      deck_commitment: "",
    },
  };
}

/**
 * `turn_request` for 27TD: a draw turn by default, else a betting turn. One
 * shape covers both; `is_draw_phase` says which. In a draw phase
 * `valid_actions` is exactly `["draw"]` and the BOUND on the discard
 * (`max_discard`) lives in the state. `board` is permanently `[]`.
 */
export function _draw27TurnRequest(
  seq = 4,
  requestId = "req_1",
  { drawPhase = true }: { drawPhase?: boolean } = {},
): Record<string, unknown> {
  const phaseBits: Record<string, unknown> = drawPhase
    ? {
        phase: "draw1",
        to_call: 0,
        min_raise: 0,
        max_raise: 0,
        is_draw_phase: true,
        draw_number: 1,
        draws_remaining: 3,
        max_discard: 5,
      }
    : {
        // Fixed limit: min_raise == max_raise, always. One legal size.
        phase: "bet1",
        to_call: 100,
        min_raise: 200,
        max_raise: 200,
        is_draw_phase: false,
        draw_number: 0,
        draws_remaining: 2,
        max_discard: 0,
      };
  return {
    type: "turn_request",
    match_id: MATCH_ID,
    seq,
    server_ts: "2026-04-13T14:30:07.500Z",
    seat: 0,
    request_id: requestId,
    timeout_ms: 5000,
    turn_duration_ms: 5000,
    deadline_ts: 1776090612500,
    valid_actions: drawPhase ? ["draw"] : ["fold", "call", "raise"],
    state: {
      hand_number: 1,
      board: [],
      your_hole_cards: ["Ah", "Kd", "9s", "7c", "3h"],
      pot: 400,
      your_stack: 9800,
      opponent_stacks: [9800],
      your_draw_counts: [],
      opponent_draw_counts: { "1": [] },
      action_history: [
        { seat: 0, action: "post_small_blind", amount: 50, phase: "predraw", is_timeout: false },
        { seat: 1, action: "post_big_blind", amount: 100, phase: "predraw", is_timeout: false },
      ],
      ...phaseBits,
    },
  };
}

/**
 * `turn_result` for a draw. Per DRAW27 section 3.6, `details.amount` here is
 * the server-normalized discard MASK (bit i = hand position i replaced), not
 * the count: `2` is position 1 alone. The public COUNT is what
 * `action_history` carries (section 3.4).
 */
export function _draw27TurnResult(seq = 5): Record<string, unknown> {
  return {
    type: "turn_result",
    match_id: MATCH_ID,
    seq,
    server_ts: "2026-04-13T14:30:08.000Z",
    seat: 0,
    details: { action: "draw", amount: 2, pot: 400, stacks: [9800, 9800], is_timeout: false },
  };
}

/**
 * `round_result` for 27TD: the envelope is unchanged; showdown is not.
 * `hand_rank` is a dash-joined rank string (`"8-6-4-3-2"`), NOT an NLHE
 * hand-rank enum value, and the LOWEST hand wins.
 */
export function _draw27RoundResult(seq = 6): Record<string, unknown> {
  return {
    type: "round_result",
    match_id: MATCH_ID,
    seq,
    server_ts: "2026-04-13T14:30:12.000Z",
    round_id: "r_1",
    round_number: 1,
    result: {
      hand_number: 1,
      winner_seats: [0],
      pot: 800,
      payouts: [{ seat: 0, amount: 800 }],
      showdown: [
        {
          seat: 0,
          hole_cards: ["8s", "6h", "4d", "3c", "2h"],
          hand_rank: "8-6-4-3-2",
          best_hand: ["8s", "6h", "4d", "3c", "2h"],
        },
        {
          seat: 1,
          hole_cards: ["Js", "9h", "6d", "4c", "2s"],
          hand_rank: "J-9-6-4-2",
          best_hand: ["Js", "9h", "6d", "4c", "2s"],
        },
      ],
      action_history: [],
      stacks: [10400, 9600],
      deck_commitment: "",
      deck_reveal: null,
    },
  };
}

/**
 * Handshake + one 27TD hand (a draw turn AND a betting turn) + match_end.
 * The hello carries the 27TD `game` descriptor unless `withDescriptor` is
 * false (the Python fixture's hello, which has none).
 */
export function _draw27Script(
  { withDescriptor = true }: { withDescriptor?: boolean } = {},
): Array<Record<string, unknown>> {
  return [
    _draw27ServerHello(withDescriptor),
    _draw27MatchStart(),
    _draw27RoundStart(),
    _draw27TurnRequest(4, "req_1", { drawPhase: true }),
    _draw27TurnResult(),
    _draw27TurnRequest(6, "req_2", { drawPhase: false }),
    _draw27RoundResult(7),
    matchEnd(8, { stacks: [10400, 9600], startingStack: 10000 }),
  ];
}

// ---------------------------------------------------------------------------
// Pineapple OFC fixtures
//
// Fixtures ONLY, like the 27TD ones above and for the same reason: they are
// deliberately NOT wired into `runConformanceChecks`. The frames are the
// Python SDK's `_ofc_*` fixtures (`packages/python/src/chipzen/conformance.py`)
// value for value; the shapes come from
// docs/protocol/OFC-GAME-STATE-PROTOCOL.md, the authority.
// ---------------------------------------------------------------------------

/** The server `hello`'s `game` descriptor at an OFC table (OFC section 1.1). */
export function _ofcGameDescriptor(): Record<string, unknown> {
  return {
    game_type: "ofc",
    variant: "pineapple",
    actions: ["place"],
    phases: ["deal1", "street2", "street3", "street4", "street5", "complete"],
    state_shape: "pineapple",
  };
}

/**
 * The server `hello` at an OFC table. `withDescriptor` (the default) adds the
 * `game` descriptor a live OFC table sends; without it the frame is the
 * Python fixture's `_server_hello(game_type="ofc_pineapple")`.
 */
export function _ofcServerHello(withDescriptor = true): Record<string, unknown> {
  return serverHello("ofc_pineapple", withDescriptor ? _ofcGameDescriptor() : undefined);
}

/**
 * `match_start` for a heads-up Pineapple OFC table. `scoring` is the key to
 * read first: `"points"`. There is NO `betting_structure` key and no blinds.
 * `point_value` is the ruled quantity (chips per point); `bank_points` is its
 * derivation, never a second source of truth.
 */
export function _ofcMatchStart(seq = 2): Record<string, unknown> {
  return {
    type: "match_start",
    match_id: MATCH_ID,
    seq,
    server_ts: "2026-04-13T14:30:06.000Z",
    seats: [
      { seat: 0, participant_id: "p0", display_name: "Opp", is_self: false },
      { seat: 1, participant_id: "p1", display_name: "You", is_self: true },
    ],
    game_config: {
      variant: "pineapple",
      starting_stack: 10000,
      scoring: "points",
      point_value: 50,
      bank_points: 200,
      rows: { top: 3, middle: 5, bottom: 5 },
      cards_per_seat: 17,
      cards_placed: 13,
      cards_per_street: [5, 3, 3, 3, 3],
      fantasy_land: {
        cards: 14,
        progressive: false,
        middle_stay: null,
        entry_min_pair_rank: 12,
      },
      min_seats: 2,
      max_seats: 3,
      rated_max_seats: 2,
      escalation_unit: "point_value",
      escalation_interval: 20,
      num_players: 2,
    },
    turn_timeout_ms: 5000,
    your_seat: 1,
  };
}

/** `round_start` for OFC: the opening set of five, plus the public seats. */
export function _ofcRoundStart(seq = 3): Record<string, unknown> {
  const emptySeat = (seat: number): Record<string, unknown> => ({
    seat,
    rows: { top: [], middle: [], bottom: [] },
    placed: 0,
    royalties: { top: 0, middle: 0, bottom: 0 },
    fouled: false,
    stack: 10000,
    in_fantasy_land: false,
    hidden: false,
  });
  return {
    type: "round_start",
    match_id: MATCH_ID,
    seq,
    server_ts: "2026-04-13T14:30:07.000Z",
    round_id: "r_1",
    round_number: 1,
    state: {
      hand_number: 1,
      dealer_seat: 0,
      your_seat: 1,
      your_hole_cards: ["2c", "3d", "4h", "5s", "6s"],
      cards_to_place: ["2c", "3d", "4h", "5s", "6s"],
      your_rows: { top: [], middle: [], bottom: [] },
      pot: 0,
      post_blind_stacks: [10000, 10000],
      point_value: 50,
      in_fantasy_land: false,
      phase_sequence: ["deal1", "street2", "street3", "street4", "street5", "complete"],
      seats: [emptySeat(0), emptySeat(1)],
      stacks: [10000, 10000],
      deck_commitment: "",
    },
  };
}

/**
 * `turn_request` for an OFC pineapple street: place 2, discard 1.
 *
 * `valid_actions` is exactly `["place"]` on every OFC turn: the SHAPE of a
 * legal placement lives in the state (`cards_to_place`, `place`,
 * `must_discard`, `row_capacity`). `board` is always `[]`, and `to_call` /
 * `min_raise` / `max_raise` are always `0`: OFC has no betting.
 */
export function _ofcTurnRequest(seq = 4, requestId = "req_1"): Record<string, unknown> {
  return {
    type: "turn_request",
    match_id: MATCH_ID,
    seq,
    server_ts: "2026-04-13T14:30:07.500Z",
    seat: 1,
    request_id: requestId,
    timeout_ms: 5000,
    turn_duration_ms: 5000,
    deadline_ts: 1776090612500,
    valid_actions: ["place"],
    state: {
      hand_number: 1,
      phase: "street2",
      board: [],
      your_hole_cards: ["9s", "Js", "Ks"],
      pot: 0,
      your_stack: 10000,
      opponent_stacks: [10000],
      to_call: 0,
      min_raise: 0,
      max_raise: 0,
      dealer_seat: 0,
      your_seat: 1,
      your_rows: { top: ["2c"], middle: ["3d", "4h"], bottom: ["5s", "6s"] },
      opponent_rows: { "0": { top: ["7c"], middle: ["8d", "9h"], bottom: ["Ts", "Jc"] } },
      cards_to_place: ["9s", "Js", "Ks"],
      place: 2,
      must_discard: 1,
      row_capacity: { top: 2, middle: 3, bottom: 3 },
      royalties: { top: 0, middle: 0, bottom: 0 },
      opponent_royalties: { "0": { top: 0, middle: 0, bottom: 0 } },
      point_value: 50,
      in_fantasy_land: false,
      phase_sequence: ["deal1", "street2", "street3", "street4", "street5", "complete"],
      action_history: [
        // Placement mask for the opening set, 2 bits per dealt card in deal
        // order (0 discard, 1 top, 2 middle, 3 bottom): 2c->top, 3d->middle,
        // 4h->middle, 5s->bottom, 6s->bottom, which is
        // 1 + (2<<2) + (2<<4) + (3<<6) + (3<<8) = 1001. It decodes to exactly
        // the `your_rows` above; deal1 discards nothing, so no code is 0.
        { seat: 1, action: "place", amount: 1001, phase: "deal1", is_timeout: false },
      ],
    },
  };
}

/**
 * `turn_result` for a placement: `amount` is the placement MASK (two bits
 * per dealt card, in deal order: 0 discard, 1 top, 2 middle, 3 bottom). The
 * trail carries masks and never cards, which keeps a hidden Fantasy Land
 * board hidden.
 */
export function _ofcTurnResult(seq = 5): Record<string, unknown> {
  return {
    type: "turn_result",
    match_id: MATCH_ID,
    seq,
    server_ts: "2026-04-13T14:30:08.000Z",
    seat: 1,
    details: { action: "place", amount: 14, pot: 0, stacks: [10000, 10000], is_timeout: false },
  };
}

/**
 * `round_result` for OFC: the showdown entries carry the OFC breakdown.
 * `pot` is the VIRTUAL pot (the chips transferred at settlement);
 * `hand_rank` is the bottom row's category as a display string, not an NLHE
 * enum value. Every seat appears: OFC has no fold.
 */
export function _ofcRoundResult(seq = 6): Record<string, unknown> {
  return {
    type: "round_result",
    match_id: MATCH_ID,
    seq,
    server_ts: "2026-04-13T14:30:12.000Z",
    round_id: "r_1",
    round_number: 1,
    result: {
      hand_number: 1,
      winner_seats: [1],
      pot: 300,
      payouts: [{ seat: 1, amount: 300, refund: 0 }],
      showdown: [
        {
          seat: 0,
          hole_cards: ["7c", "7d", "7h", "9c", "9d", "9h", "2c", "2d", "Ac", "Ad", "Ah", "Kc", "Kd"],
          hand_rank: "Two Pair",
          best_hand: ["Ac", "Ad", "Ah", "Kc", "Kd"],
          rows: {
            top: ["7c", "7d", "7h"],
            middle: ["9c", "9d", "9h", "2c", "2d"],
            bottom: ["Ac", "Ad", "Ah", "Kc", "Kd"],
          },
          row_royalties: { top: 10, middle: 12, bottom: 0 },
          royalties: 22,
          fouled: false,
          complete: true,
          points: -6,
          net_chips: -300,
          fantasy_land: true,
          in_fantasy_land: false,
        },
        {
          seat: 1,
          hole_cards: ["2c", "3d", "4h", "5s", "6s", "9s", "Js", "Ks", "Qs", "Th", "8c", "7d", "5h"],
          hand_rank: "Flush",
          best_hand: ["Ks", "Qs", "Js", "9s", "5s"],
          rows: {
            top: ["2c", "3d", "4h"],
            middle: ["6s", "8c", "7d", "5h", "Th"],
            bottom: ["Ks", "Qs", "Js", "9s", "5s"],
          },
          row_royalties: { top: 0, middle: 0, bottom: 4 },
          royalties: 4,
          fouled: false,
          complete: true,
          points: 6,
          net_chips: 300,
          fantasy_land: false,
          in_fantasy_land: false,
        },
      ],
      action_history: [],
      stacks: [9700, 10300],
      deck_commitment: "",
      deck_reveal: null,
    },
  };
}

/**
 * Handshake + one OFC placement turn + round_result + match_end. The hello
 * carries the OFC `game` descriptor unless `withDescriptor` is false (the
 * Python fixture's hello, which has none).
 */
export function _ofcScript(
  { withDescriptor = true }: { withDescriptor?: boolean } = {},
): Array<Record<string, unknown>> {
  return [
    _ofcServerHello(withDescriptor),
    _ofcMatchStart(),
    _ofcRoundStart(),
    _ofcTurnRequest(),
    _ofcTurnResult(),
    _ofcRoundResult(),
    matchEnd(7, { stacks: [9700, 10300], startingStack: 10000, ownSeat: 1 }),
  ];
}

function fullMatchScript(): string[] {
  return [
    serverHello(),
    matchStart(),
    roundStart(),
    turnRequest(),
    turnResult(),
    roundResult(),
    matchEnd(),
  ].map((m) => JSON.stringify(m));
}

/**
 * Three turn_requests across preflop/flop/turn — exercises request_id
 * echo on every turn. The original full-match script only checks the
 * first action; a bug where the second or later action drops or
 * mangles the `request_id` would pass the basic harness silently.
 */
function multiTurnScript(): string[] {
  return [
    serverHello(),
    matchStart(),
    roundStart(),
    turnRequestN(4, "req_1"),
    turnResult(5),
    turnResult(6, { seat: 1, action: "check", amount: 0 }),
    phaseChange(7, "flop", STREETS.flop.state.board),
    turnResult(8, { seat: 1, action: "check", amount: 0 }),
    turnRequestN(9, "req_2", "flop"),
    turnResult(10, { action: "check", amount: 0 }),
    phaseChange(11, "turn", STREETS.turn.state.board),
    turnResult(12, { seat: 1, action: "raise", amount: 10, pot: 30, stacks: [990, 980] }),
    turnRequestN(13, "req_3", "turn"),
    turnResult(14, { amount: 10, pot: 40, stacks: [980, 980] }),
    roundResult(15, { pot: 40, stacks: [1020, 980], actionHistory: HAND.slice(0, 8) }),
    matchEnd(16, { stacks: [1020, 980] }),
  ].map((m) => JSON.stringify(m));
}

/** The rest of the hand after the SDK's retry, a fold. */
function folded(seq: number): Array<Record<string, unknown>> {
  const fold = { seat: 0, action: "fold", amount: 0, phase: "preflop", is_timeout: false };
  return [
    turnResult(seq, { action: "fold", amount: 0, pot: 15, stacks: [995, 990] }),
    roundResult(seq + 1, {
      winner: 1,
      pot: 15,
      stacks: [995, 1005],
      actionHistory: [...HAND.slice(0, 2), fold],
    }),
    matchEnd(seq + 2, { stacks: [995, 1005] }),
  ];
}

/**
 * One `turn_request` followed by `action_rejected` — exercises the
 * SDK's safe-fallback retry. The full-match script never delivers an
 * `action_rejected`, so the SDK's retry path goes untested in
 * conformance even though it's a routine production code path.
 */
function actionRejectedScript(): string[] {
  return [
    serverHello(),
    matchStart(),
    roundStart(),
    turnRequestN(4, "req_1"),
    actionRejected(5, "req_1"),
    ...folded(6),
  ].map((m) => JSON.stringify(m));
}

/**
 * One `turn_request` followed by THREE consecutive `action_rejected`
 * messages. Catches a class of failure where a buggy SDK might enter
 * an infinite response loop or hang waiting for a non-rejection
 * message that never arrives. The SDK should be purely reactive: one
 * `turn_action` per incoming message, then exit cleanly on
 * `match_end`.
 */
function retryStormScript(): string[] {
  return [
    serverHello(),
    matchStart(),
    roundStart(),
    turnRequestN(4, "req_1"),
    actionRejected(5, "req_1"),
    actionRejected(6, "req_1"),
    actionRejected(7, "req_1"),
    ...folded(8),
  ].map((m) => JSON.stringify(m));
}

/** Internal, for tests: the poker scripts `validate` plays, by name, as JSON text. */
export const _pokerScripts: Readonly<Record<string, () => string[]>> = {
  fullMatch: fullMatchScript,
  multiTurn: multiTurnScript,
  actionRejected: actionRejectedScript,
  retryStorm: retryStormScript,
};

// ---------------------------------------------------------------------------
// Scenario evaluation
// ---------------------------------------------------------------------------

/** How many different errors of one hook the results show. */
const MAX_ERRORS_PER_HOOK = 3;
/** How long one scenario waits in all for the promises its hooks returned. */
const HOOK_WAIT_MS = 1000;
/** The pause after a match, for work a hook started and did not return. */
const AFTER_MATCH_MS = 50;

const sleep = (ms: number): Promise<void> => new Promise((resolve) => setTimeout(resolve, ms));

/**
 * What went wrong in the bot's hooks (`onTurnResult` and so on) in the scenarios.
 * An error a hook throws is a warning: in a match the SDK logs it and plays on. A
 * rejected promise that nothing handles is a failure: it can stop the bot's process.
 */
class HookErrors implements HookWatch {
  private readonly seen = new Map<string, Map<string, ConformanceCheck>>(); // by hook, by error
  private readonly hookOf = new WeakMap<object, string>(); // which hook returned a promise
  private pending: Array<Promise<unknown>> = [];
  private waitLeftMs = 0;

  /** Collect unhandled rejections until {@link stop}. Other listeners stay as they are. */
  start(): void {
    process.on("unhandledRejection", this.onUnhandled);
  }

  stop(): void {
    process.off("unhandledRejection", this.onUnhandled);
  }

  startScenario(): void {
    this.waitLeftMs = HOOK_WAIT_MS;
  }

  returned(hookName: string, value: unknown): void {
    if (!(value instanceof Promise)) return;
    this.hookOf.set(value, hookName);
    this.pending.push(value);
  }

  threw(hookName: string, error: unknown): void {
    const text = describeError(error);
    this.add(
      hookName,
      text,
      "warn",
      `${hookName}() threw ${text}. In a match the SDK logs the error and plays on, without ` +
        `what the hook should have done`,
    );
  }

  /**
   * Let the hooks finish, as the time between two messages does in a match. It only
   * looks at their promises: a handler on them would hide an unhandled rejection.
   */
  readonly settle = async (): Promise<void> => {
    await new Promise((resolve) => setImmediate(resolve));
    const start = performance.now();
    const isPending = (p: Promise<unknown>): boolean =>
      inspect(p, { depth: 0 }).includes("{ <pending>");
    while ((this.pending = this.pending.filter(isPending)).length > 0) {
      if (performance.now() - start >= this.waitLeftMs) {
        this.pending = []; // it had its time
        break;
      }
      await sleep(1);
    }
    this.waitLeftMs -= performance.now() - start;
  };

  /** Let a match's last hooks finish before the next match starts. */
  async endScenario(): Promise<void> {
    await this.settle();
    await sleep(AFTER_MATCH_MS);
  }

  /** One result for each different error of each hook, up to {@link MAX_ERRORS_PER_HOOK}. */
  results(): ConformanceCheck[] {
    return [...this.seen.values()].flatMap((errors) => [...errors.values()]);
  }

  private readonly onUnhandled = (error: unknown, promise: Promise<unknown>): void => {
    // Only a promise a hook returned is known to be that hook's.
    const hookName = this.hookOf.get(promise);
    const text = describeError(error);
    this.add(
      hookName,
      text,
      "fail",
      `a promise${hookName ? ` from ${hookName}()` : ""} was rejected and nothing handled it: ` +
        `${text}. In a match an unhandled rejection can stop the bot's process`,
    );
  };

  private add(
    hookName: string | undefined,
    text: string,
    severity: Severity,
    message: string,
  ): void {
    const key = `${severity} ${hookName ?? ""}`;
    const errors = this.seen.get(key) ?? new Map<string, ConformanceCheck>();
    this.seen.set(key, errors);
    if (errors.has(text) || errors.size >= MAX_ERRORS_PER_HOOK) return;
    const advice =
      hookName === "onTurnResult" ? ". Who acted is message.seat, not in the details" : "";
    errors.set(text, { severity, name: "hooks", message: message + advice });
  }
}

/** A thrown value, which can be anything, on one line. */
function describeError(error: unknown): string {
  const { name, message } = (error ?? {}) as { name?: unknown; message?: unknown };
  const said = message === undefined ? error : [name, message].filter(Boolean).join(": ");
  return String(said).replace(/\s+/g, " ").replace(/\.+$/, "");
}

interface ClassifyResult {
  ok: boolean;
  message: string;
}

/**
 * Validate a single payload the bot sent. Returns ok=true with a
 * non-fatal note for messages that aren't `turn_action`; returns
 * ok=false with a diagnostic for anything malformed.
 *
 * @param expectedRequestId The request_id the server sent for the turn
 *   this action is responding to. The SDK MUST echo this value back so
 *   the server can correlate, deduplicate, and route action_rejected
 *   retries.
 */
function classifyTurnAction(
  payload: string,
  expectedRequestId = "req_1",
  legalActions: ReadonlySet<string> = NLHE_ACTIONS,
): ClassifyResult {
  let msg: Record<string, unknown>;
  try {
    msg = JSON.parse(payload) as Record<string, unknown>;
  } catch (err) {
    return { ok: false, message: `sent payload was not valid JSON: ${(err as Error).message}` };
  }
  if (msg.type !== "turn_action") {
    return { ok: true, message: `non-action message (${JSON.stringify(msg.type)}) — ignored` };
  }
  if (msg.request_id !== expectedRequestId) {
    return {
      ok: false,
      message:
        `turn_action request_id ${JSON.stringify(msg.request_id)} did not echo the ` +
        `server's ${JSON.stringify(expectedRequestId)} — the server uses request_id for ` +
        `correlation, idempotency, and action_rejected retries`,
    };
  }
  // The wire shape is `{type, action, params}` (see Action.toWire). Older
  // bots may also nest action inside params, so check both spots.
  const params = (msg.params as Record<string, unknown> | undefined) ?? {};
  const action = (msg.action as string | undefined) ?? (params.action as string | undefined);
  if (!action || !legalActions.has(action)) {
    return {
      ok: false,
      message: `turn_action action ${JSON.stringify(action)} is not in the legal set`,
    };
  }
  return { ok: true, message: `sent turn_action: action=${JSON.stringify(action)}` };
}

/**
 * Internal, for tests: {@link classifyTurnAction}. `legalActions` defaults to
 * the hold'em vocabulary; pass {@link DRAW27_ACTIONS} for a 27TD exchange or
 * {@link OFC_ACTIONS} for an OFC one.
 */
export const _classifyTurnAction = classifyTurnAction;

/** Filter the captured-send buffer down to parsed `turn_action` payloads. */
function extractTurnActions(sent: string[]): Array<Record<string, unknown>> {
  const out: Array<Record<string, unknown>> = [];
  for (const payload of sent) {
    try {
      const parsed = JSON.parse(payload) as Record<string, unknown>;
      if (parsed.type === "turn_action") out.push(parsed);
    } catch {
      // ignore — non-JSON sends shouldn't happen in practice
    }
  }
  return out;
}

interface DriveResult {
  socket: _CapturingSocket;
  error: Error | null;
}

/**
 * Drive `_runSession` against `script` with a per-scenario timeout.
 * Returns the captured socket plus any error caught (timeout or
 * runtime exception). Callers inspect `socket.sent` for what the bot
 * emitted.
 *
 * Note on hung bots: `setTimeout` only fires when the event loop is
 * idle. A bot whose `decide()` busy-loops or calls a synchronous
 * blocking primitive (e.g. `Atomics.wait` on a sync int) starves the
 * event loop and prevents the timeout from firing. The Python SDK has
 * a daemon-thread watchdog for this; the JavaScript SDK does not yet
 * because the equivalent (a Worker thread) is heavier-weight and
 * deferred to a follow-up. Bots that block the loop will hang the
 * harness until process termination.
 */
async function driveSession(
  bot: Bot,
  script: string[],
  timeoutMs: number,
  hookErrors?: HookErrors,
): Promise<DriveResult> {
  const reader = new _ScriptedReader(script, hookErrors?.settle);
  const socket = new _CapturingSocket();
  hookErrors?.startScenario();
  try {
    await withTimeout(
      _runSession(
        socket,
        bot,
        {
          matchId: MATCH_ID,
          token: "conformance",
          ticket: null,
          clientName: "chipzen-sdk-conformance",
          clientVersion: "0.0.0",
          hookWatch: hookErrors,
        },
        reader,
      ),
      timeoutMs + (hookErrors ? HOOK_WAIT_MS : 0),
    );
    return { socket, error: null };
  } catch (err) {
    return { socket, error: err as Error };
  } finally {
    await hookErrors?.endScenario();
  }
}

/**
 * Internal, for tests: drive `_runSession` over `script` (frames as objects
 * or JSON text). Returns what the client sent and any error it raised.
 */
export async function _driveSession(
  bot: Bot,
  script: ReadonlyArray<Record<string, unknown> | string>,
  timeoutMs = 5000,
): Promise<{ sent: string[]; error: Error | null }> {
  const frames = script.map((m) => (typeof m === "string" ? m : JSON.stringify(m)));
  const { socket, error } = await driveSession(bot, frames, timeoutMs);
  return { sent: socket.sent, error };
}

/** Internal, for tests: the parsed `turn_action` frames among `sent`. */
export const _extractTurnActions = extractTurnActions;

async function withTimeout<T>(p: Promise<T>, timeoutMs: number): Promise<T> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  const timeout = new Promise<never>((_, reject) => {
    timer = setTimeout(
      () => reject(new Error(`timed out after ${timeoutMs}ms`)),
      timeoutMs,
    );
  });
  try {
    return await Promise.race([p, timeout]);
  } finally {
    if (timer) clearTimeout(timer);
  }
}

async function runFullMatchScenario(
  bot: Bot,
  timeoutMs: number,
  hookErrors?: HookErrors,
): Promise<ConformanceCheck> {
  const name = "connectivity_full_match";
  const { socket, error } = await driveSession(bot, fullMatchScript(), timeoutMs, hookErrors);

  if (error) {
    if (error.message.startsWith("timed out")) {
      return {
        severity: "fail",
        name,
        message:
          `bot did not complete the canned full-match exchange within ${timeoutMs}ms — ` +
          `either decide() is too slow or the bot is hung waiting on something`,
      };
    }
    return {
      severity: "fail",
      name,
      message: `bot raised ${error.constructor.name} during the canned exchange: ${error.message}`,
    };
  }

  if (socket.sent.length === 0) {
    return {
      severity: "fail",
      name,
      message:
        "bot did not send any messages during the canned exchange — at minimum the " +
        "client should have sent authenticate / hello / turn_action",
    };
  }

  const turnActions = extractTurnActions(socket.sent);
  if (turnActions.length === 0) {
    return {
      severity: "fail",
      name,
      message:
        "bot completed the exchange but never sent a turn_action — decide() may have " +
        "returned an unexpected value or the SDK's runner hit a fallback path",
    };
  }

  const verdict = classifyTurnAction(JSON.stringify(turnActions[0]));
  if (!verdict.ok) {
    return { severity: "fail", name, message: verdict.message };
  }
  return {
    severity: "pass",
    name,
    message: `completed handshake + 1 hand + match_end; ${verdict.message}`,
  };
}

/**
 * Drive three turn_requests and verify request_id is echoed correctly
 * on each. The full-match scenario only checks the first action; a
 * bug where the second-or-later action drops or rewrites the
 * `request_id` would slip through.
 */
async function runMultiTurnScenario(
  bot: Bot,
  timeoutMs: number,
  hookErrors?: HookErrors,
): Promise<ConformanceCheck> {
  const name = "multi_turn_request_id_echo";
  const { socket, error } = await driveSession(bot, multiTurnScript(), timeoutMs, hookErrors);

  if (error) {
    if (error.message.startsWith("timed out")) {
      return {
        severity: "fail",
        name,
        message: `bot did not complete the multi-turn exchange within ${timeoutMs}ms`,
      };
    }
    return {
      severity: "fail",
      name,
      message: `bot raised ${error.constructor.name} during the multi-turn exchange: ${error.message}`,
    };
  }

  const turnActions = extractTurnActions(socket.sent);
  const expectedIds = ["req_1", "req_2", "req_3"];

  if (turnActions.length < expectedIds.length) {
    return {
      severity: "fail",
      name,
      message:
        `expected ${expectedIds.length} turn_actions across preflop/flop/turn, ` +
        `saw only ${turnActions.length} — bot stopped responding partway through the hand`,
    };
  }

  for (let i = 0; i < expectedIds.length; i++) {
    const expectedId = expectedIds[i]!;
    const verdict = classifyTurnAction(JSON.stringify(turnActions[i]), expectedId);
    if (!verdict.ok) {
      return {
        severity: "fail",
        name,
        message: `turn ${i + 1} of 3 failed: ${verdict.message}`,
      };
    }
  }

  return {
    severity: "pass",
    name,
    message:
      `all ${expectedIds.length} turn_actions echoed request_id correctly across ` +
      `preflop/flop/turn`,
  };
}

/**
 * Drive a turn_request followed by action_rejected and verify the SDK
 * retries safely. On rejection the SDK should send a second
 * `turn_action` echoing the same `request_id` and using a safe action
 * (`check` or `fold`).
 */
async function runActionRejectedScenario(
  bot: Bot,
  timeoutMs: number,
  hookErrors?: HookErrors,
): Promise<ConformanceCheck> {
  const name = "action_rejected_recovery";
  const { socket, error } = await driveSession(bot, actionRejectedScript(), timeoutMs, hookErrors);

  if (error) {
    if (error.message.startsWith("timed out")) {
      return {
        severity: "fail",
        name,
        message:
          `bot did not complete the action_rejected scenario within ${timeoutMs}ms — ` +
          `the SDK's safe-fallback retry path may be hung`,
      };
    }
    return {
      severity: "fail",
      name,
      message: `bot raised ${error.constructor.name} during action_rejected handling: ${error.message}`,
    };
  }

  const turnActions = extractTurnActions(socket.sent);
  if (turnActions.length < 2) {
    return {
      severity: "fail",
      name,
      message:
        `expected 2 turn_actions (initial + safe-fallback retry), saw ${turnActions.length}; ` +
        `the SDK did not respond to the action_rejected message`,
    };
  }

  const retry = turnActions[1]!;
  if (retry.request_id !== "req_1") {
    return {
      severity: "fail",
      name,
      message:
        `safe-fallback retry used request_id ${JSON.stringify(retry.request_id)} instead of ` +
        `the original "req_1" — server-side correlation will fail`,
    };
  }

  const retryParams = (retry.params as Record<string, unknown> | undefined) ?? {};
  const retryAction =
    (retry.action as string | undefined) ?? (retryParams.action as string | undefined);
  if (retryAction !== "check" && retryAction !== "fold") {
    return {
      severity: "fail",
      name,
      message:
        `safe-fallback retry sent action ${JSON.stringify(retryAction)}; ` +
        `expected "check" or "fold" (the only universally-safe actions when valid_actions is unknown)`,
    };
  }

  return {
    severity: "pass",
    name,
    message:
      `action_rejected handled cleanly: original action sent, retry sent ${JSON.stringify(retryAction)} ` +
      `with original request_id`,
  };
}

/**
 * Drive a turn_request followed by THREE action_rejected messages
 * back-to-back. Catches a class of failure where a buggy SDK might
 * hang after the first rejection or enter an infinite send loop. The
 * SDK should respond reactively (one safe-fallback per rejection) and
 * exit cleanly when match_end arrives.
 */
async function runRetryStormScenario(
  bot: Bot,
  timeoutMs: number,
  hookErrors?: HookErrors,
): Promise<ConformanceCheck> {
  const name = "retry_storm_bounded";
  const { socket, error } = await driveSession(bot, retryStormScript(), timeoutMs, hookErrors);

  if (error) {
    if (error.message.startsWith("timed out")) {
      return {
        severity: "fail",
        name,
        message:
          `bot did not complete the retry-storm scenario within ${timeoutMs}ms — ` +
          `the SDK may be stuck in a retry loop`,
      };
    }
    return {
      severity: "fail",
      name,
      message: `bot raised ${error.constructor.name} during retry-storm handling: ${error.message}`,
    };
  }

  const turnActions = extractTurnActions(socket.sent);
  // Expected: 1 initial + 3 retries = 4 turn_actions total. The SDK is
  // reactive: each action_rejected provokes exactly one retry.
  const expectedCount = 4;
  if (turnActions.length !== expectedCount) {
    return {
      severity: turnActions.length < expectedCount ? "fail" : "warn",
      name,
      message:
        `expected ${expectedCount} turn_actions (1 initial + 3 retries) under retry storm, ` +
        `saw ${turnActions.length} — the SDK's retry behavior may be unbounded or may have ` +
        `stopped responding`,
    };
  }

  return {
    severity: "pass",
    name,
    message:
      `SDK responded to all 3 action_rejected messages with safe-fallback retries ` +
      `(${expectedCount} turn_actions total) and exited cleanly on match_end`,
  };
}

// ---------------------------------------------------------------------------
// Public entry point
// ---------------------------------------------------------------------------

export interface RunConformanceOptions {
  /** Per-scenario timeout in milliseconds. Default 10s. */
  timeoutMs?: number;
}

type Scenario = (bot: Bot, timeoutMs: number, hookErrors?: HookErrors) => Promise<ConformanceCheck>;

export const SCENARIOS: ReadonlyArray<{ name: string; fn: Scenario }> = [
  { name: "connectivity_full_match", fn: runFullMatchScenario },
  { name: "multi_turn_request_id_echo", fn: runMultiTurnScenario },
  { name: "action_rejected_recovery", fn: runActionRejectedScenario },
  { name: "retry_storm_bounded", fn: runRetryStormScenario },
];

/**
 * Run every conformance scenario against `bot` and return per-check results,
 * and one named `hooks` for each different error of the bot's hooks in them: a
 * warning for one they throw, a failure for a rejected promise nothing handles.
 * The same bot instance is reused across scenarios — matches the user's
 * production usage shape.
 *
 * Note: the JavaScript harness does not currently include a hard
 * wall-clock watchdog. A bot whose `decide()` blocks the event loop
 * (busy-loop, sync `Atomics.wait`) will hang the harness because
 * `setTimeout` cannot fire while the loop is starved. The Python SDK
 * uses a daemon thread for this; the JS equivalent is a Worker and is
 * deferred to a follow-up.
 */
export async function runConformanceChecks(
  bot: Bot,
  options: RunConformanceOptions = {},
): Promise<ConformanceCheck[]> {
  const timeoutMs = options.timeoutMs ?? 10_000;
  const hookErrors = new HookErrors();
  const results: ConformanceCheck[] = [];
  hookErrors.start();
  try {
    for (const { fn } of SCENARIOS) {
      results.push(await fn(bot, timeoutMs, hookErrors));
    }
  } finally {
    hookErrors.stop();
  }
  return [...results, ...hookErrors.results()];
}
