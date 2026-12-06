import { afterEach, describe, expect, it, vi } from "vitest";

import { Bot } from "../src/bot.js";
import {
  _extractMatchId,
  _resolveAllIn,
  _runSession,
  _safeFallbackAction,
  BotDecisionError,
  type AsyncMessageReader,
  type SessionWebSocket,
} from "../src/client.js";
import { Action, type GameState } from "../src/models.js";

// ---------------------------------------------------------------------------
// _extractMatchId
// ---------------------------------------------------------------------------

describe("_extractMatchId", () => {
  it("pulls match_id from a UUID-shaped path", () => {
    expect(
      _extractMatchId("ws://localhost:8001/ws/match/abc123-def-456/bot"),
    ).toBe("abc123-def-456");
  });

  it("pulls match_id from a participant-id path", () => {
    expect(
      _extractMatchId("ws://localhost:8001/ws/match/m_abc/p_xyz"),
    ).toBe("m_abc");
  });

  it("returns empty string for URLs without /ws/match/", () => {
    expect(_extractMatchId("ws://localhost:8001/something/else")).toBe("");
    expect(_extractMatchId("not even a url")).toBe("");
  });
});

// ---------------------------------------------------------------------------
// _safeFallbackAction
// ---------------------------------------------------------------------------

describe("_safeFallbackAction", () => {
  it("returns check when check is legal", () => {
    expect(_safeFallbackAction(["fold", "check", "call"]).action).toBe("check");
  });

  it("returns fold when check is not legal", () => {
    expect(_safeFallbackAction(["fold", "call"]).action).toBe("fold");
    expect(_safeFallbackAction(["fold"]).action).toBe("fold");
  });

  it("returns fold for empty / undefined valid_actions", () => {
    expect(_safeFallbackAction([]).action).toBe("fold");
    expect(_safeFallbackAction(undefined).action).toBe("fold");
  });
});

// ---------------------------------------------------------------------------
// Mock infrastructure for session tests
// ---------------------------------------------------------------------------

class ScriptedReader implements AsyncMessageReader {
  private idx = 0;
  constructor(private readonly messages: Array<Record<string, unknown>>) {}
  async next(): Promise<string | null> {
    if (this.idx >= this.messages.length) return null;
    const msg = this.messages[this.idx++];
    return JSON.stringify(msg);
  }
}

class CapturingSocket implements SessionWebSocket {
  readonly sent: string[] = [];
  send(data: string): void {
    this.sent.push(data);
  }
  close(): void {
    /* no-op */
  }
  /** Convenience: parsed sent messages. */
  get sentParsed(): Array<Record<string, unknown>> {
    return this.sent.map((s) => JSON.parse(s) as Record<string, unknown>);
  }
}

class RecordingBot extends Bot {
  events: string[] = [];
  states: GameState[] = [];
  reconnectedMessage: Record<string, unknown> | null = null;
  decide(state: GameState): Action {
    this.events.push("decide");
    this.states.push(state);
    if (state.validActions.includes("check")) return Action.check();
    if (state.validActions.includes("call")) return Action.call();
    return Action.fold();
  }
  override onMatchStart(_m: Record<string, unknown>): void {
    this.events.push("match_start");
  }
  override onRoundStart(_m: Record<string, unknown>): void {
    this.events.push("round_start");
  }
  override onPhaseChange(_m: Record<string, unknown>): void {
    this.events.push("phase_change");
  }
  override onTurnResult(_m: Record<string, unknown>): void {
    this.events.push("turn_result");
  }
  override onRoundResult(_m: Record<string, unknown>): void {
    this.events.push("round_result");
  }
  override onMatchEnd(_r: Record<string, unknown>): void {
    this.events.push("match_end");
  }
  override onReconnected(m: Record<string, unknown>): void {
    this.events.push("reconnected");
    this.reconnectedMessage = m;
  }
}

class FailingBot extends Bot {
  decide(_state: GameState): Action {
    throw new Error("intentional failure for testing");
  }
}

const SESSION_CTX = {
  matchId: "m_test",
  token: "tok",
  ticket: null,
  clientName: "test",
  clientVersion: "0.0.0",
};

// ---------------------------------------------------------------------------
// _runSession — handshake + happy path
// ---------------------------------------------------------------------------

describe("_runSession handshake", () => {
  it("sends authenticate, then client hello, after server hello", async () => {
    const reader = new ScriptedReader([
      { type: "hello", match_id: "m_test", seq: 1 },
      { type: "match_end", match_id: "m_test", seq: 2 },
    ]);
    const ws = new CapturingSocket();
    const bot = new RecordingBot();

    await _runSession(ws, bot, SESSION_CTX, reader);

    const sent = ws.sentParsed;
    expect(sent[0]?.type).toBe("authenticate");
    expect(sent[0]?.token).toBe("tok");
    expect(sent[1]?.type).toBe("hello");
    expect(sent[1]?.supported_versions).toEqual(["1.0"]);
  });

  it("throws when the connection closes before server hello", async () => {
    const reader = new ScriptedReader([]);
    const ws = new CapturingSocket();
    await expect(
      _runSession(ws, new RecordingBot(), SESSION_CTX, reader),
    ).rejects.toThrow(/before server hello/);
  });

  it("throws on a non-hello first message", async () => {
    const reader = new ScriptedReader([
      { type: "error", match_id: "m_test", code: "auth_failed" },
    ]);
    const ws = new CapturingSocket();
    await expect(
      _runSession(ws, new RecordingBot(), SESSION_CTX, reader),
    ).rejects.toThrow(/expected server hello/);
  });
});

// ---------------------------------------------------------------------------
// _runSession — full match lifecycle
// ---------------------------------------------------------------------------

describe("_runSession full match lifecycle", () => {
  it("walks through the canonical message sequence", async () => {
    const reader = new ScriptedReader([
      { type: "hello", match_id: "m_test", seq: 1 },
      { type: "match_start", match_id: "m_test", seq: 2 },
      { type: "round_start", match_id: "m_test", seq: 3 },
      {
        type: "turn_request",
        match_id: "m_test",
        seq: 4,
        request_id: "req_1",
        valid_actions: ["fold", "call", "raise"],
        state: {
          hand_number: 1,
          phase: "preflop",
          your_hole_cards: ["Ah", "Kd"],
          to_call: 5,
        },
      },
      { type: "turn_result", match_id: "m_test", seq: 5 },
      { type: "phase_change", match_id: "m_test", seq: 6 },
      { type: "round_result", match_id: "m_test", seq: 7 },
      { type: "match_end", match_id: "m_test", seq: 8 },
    ]);
    const ws = new CapturingSocket();
    const bot = new RecordingBot();

    await _runSession(ws, bot, SESSION_CTX, reader);

    // All lifecycle hooks fired in order
    expect(bot.events).toEqual([
      "match_start",
      "round_start",
      "decide",
      "turn_result",
      "phase_change",
      "round_result",
      "match_end",
    ]);

    // Bot sent authenticate, hello, and one turn_action
    const types = ws.sentParsed.map((m) => m.type);
    expect(types).toContain("authenticate");
    expect(types).toContain("hello");
    expect(types).toContain("turn_action");

    const turnAction = ws.sentParsed.find((m) => m.type === "turn_action");
    expect(turnAction?.request_id).toBe("req_1");
    expect(turnAction?.action).toBe("call");
  });
});

// ---------------------------------------------------------------------------
// _runSession — adversarial / robustness
// ---------------------------------------------------------------------------

describe("_runSession robustness", () => {
  it("responds to ping with pong", async () => {
    const reader = new ScriptedReader([
      { type: "hello", match_id: "m_test", seq: 1 },
      { type: "ping", match_id: "m_test", seq: 2 },
      { type: "match_end", match_id: "m_test", seq: 3 },
    ]);
    const ws = new CapturingSocket();
    await _runSession(ws, new RecordingBot(), SESSION_CTX, reader);
    expect(ws.sentParsed.some((m) => m.type === "pong")).toBe(true);
  });

  it("ignores malformed JSON envelopes mid-loop", async () => {
    // Reader that inserts a malformed payload between two valid messages.
    let idx = 0;
    const messages = [
      JSON.stringify({ type: "hello", match_id: "m_test", seq: 1 }),
      "this is not json",
      JSON.stringify({ type: "match_end", match_id: "m_test", seq: 2 }),
    ];
    const reader: AsyncMessageReader = {
      async next() {
        if (idx >= messages.length) return null;
        return messages[idx++] ?? null;
      },
    };
    const ws = new CapturingSocket();
    const bot = new RecordingBot();
    // Should resolve cleanly on match_end despite the bad payload, returning
    // the match_end payload.
    const end = await _runSession(ws, bot, SESSION_CTX, reader);
    expect(end?.type).toBe("match_end");
    expect(bot.events).toContain("match_end");
  });

  it("safe-fallbacks when bot.decide throws", async () => {
    const reader = new ScriptedReader([
      { type: "hello", match_id: "m_test", seq: 1 },
      {
        type: "turn_request",
        match_id: "m_test",
        seq: 2,
        request_id: "req_x",
        valid_actions: ["fold", "check"],
        state: { hand_number: 1, phase: "preflop" },
      },
      { type: "match_end", match_id: "m_test", seq: 3 },
    ]);
    const ws = new CapturingSocket();
    await _runSession(ws, new FailingBot(), SESSION_CTX, reader);
    const turnAction = ws.sentParsed.find((m) => m.type === "turn_action");
    // check is legal in valid_actions, so fallback picks check
    expect(turnAction?.action).toBe("check");
    expect(turnAction?.request_id).toBe("req_x");
  });

  it("retries with safe fallback on action_rejected", async () => {
    const reader = new ScriptedReader([
      { type: "hello", match_id: "m_test", seq: 1 },
      {
        type: "action_rejected",
        match_id: "m_test",
        seq: 2,
        request_id: "req_y",
        valid_actions: ["fold", "check"],
      },
      { type: "match_end", match_id: "m_test", seq: 3 },
    ]);
    const ws = new CapturingSocket();
    await _runSession(ws, new RecordingBot(), SESSION_CTX, reader);
    const turnAction = ws.sentParsed.find((m) => m.type === "turn_action");
    expect(turnAction?.action).toBe("check");
    expect(turnAction?.request_id).toBe("req_y");
  });

  it("reconnected re-learns seat, fires onReconnected, then replays the pending turn (#121)", async () => {
    // chipzen-ai/chipzen-sdk#121 (JS analog of #119): a session that
    // (re)attaches to an in-flight match sees `reconnected` instead of
    // `match_start` — it must still learn yourSeat from the seats array
    // and surface match context via the onReconnected hook, and the
    // replayed pending turn must be built with the re-learned seat (not
    // the yourSeat=0 default).
    const pending = {
      type: "turn_request",
      match_id: "m_test",
      seq: 0,
      request_id: "req_resume",
      valid_actions: ["fold", "check"],
      // NOTE: no `your_seat` here — TRANSPORT-PROTOCOL §3.3 does not put
      // it in the turn state; it only exists in the seats roster.
      state: { hand_number: 7, phase: "preflop" },
    };
    const reader = new ScriptedReader([
      { type: "hello", match_id: "m_test", seq: 1 },
      {
        type: "reconnected",
        match_id: "m_test",
        seq: 2,
        round_number: 3,
        match_state: "in_progress",
        seats: [
          { seat: 0, participant_id: "p1", display_name: "Opp", is_self: false },
          { seat: 1, participant_id: "p0", display_name: "You", is_self: true },
        ],
        game_config: { small_blind: 5, big_blind: 10, starting_stack: 1000 },
        state: {},
        pending_request: pending,
      },
      { type: "match_end", match_id: "m_test", seq: 3 },
    ]);
    const ws = new CapturingSocket();
    const bot = new RecordingBot();

    await _runSession(ws, bot, SESSION_CTX, reader);

    // The hook fired with the full reconnected message, BEFORE the
    // pending turn was decided — so a bot can (re)learn match identity
    // in time.
    expect(bot.events).toEqual(["reconnected", "decide", "match_end"]);
    expect(bot.reconnectedMessage?.match_id).toBe("m_test");

    // yourSeat was re-learned from reconnected.seats (is_self at seat 1).
    expect(bot.states).toHaveLength(1);
    expect(bot.states[0]?.yourSeat).toBe(1);

    // The pending request was answered like a fresh turn_request.
    const turnAction = ws.sentParsed.find((m) => m.type === "turn_action");
    expect(turnAction?.request_id).toBe("req_resume");
  });

  it("ignores unknown message types (forward-compat)", async () => {
    const reader = new ScriptedReader([
      { type: "hello", match_id: "m_test", seq: 1 },
      { type: "future_event_we_dont_know_about", match_id: "m_test", seq: 2 },
      { type: "match_end", match_id: "m_test", seq: 3 },
    ]);
    const ws = new CapturingSocket();
    const end = await _runSession(ws, new RecordingBot(), SESSION_CTX, reader);
    // Clean exit on match_end returns the payload.
    expect(end?.type).toBe("match_end");
  });
});

// ---------------------------------------------------------------------------
// _runSession — lifecycle-hook safety (chipzen-ai/chipzen-sdk#80)
// ---------------------------------------------------------------------------

/** A bot whose `onRoundResult` throws — the #80 failure shape. */
class CrashingHookBot extends RecordingBot {
  override onRoundResult(_m: Record<string, unknown>): void {
    this.events.push("round_result");
    throw new Error("winner key missing");
  }
}

function crashingHookScript(): Array<Record<string, unknown>> {
  return [
    { type: "hello", match_id: "m_test", seq: 1 },
    { type: "round_result", match_id: "m_test", seq: 2 }, // hook throws here
    {
      type: "turn_request",
      match_id: "m_test",
      seq: 3,
      request_id: "req_after_crash",
      valid_actions: ["fold", "check"],
      state: { hand_number: 2, phase: "preflop" },
    },
    { type: "match_end", match_id: "m_test", seq: 4 },
  ];
}

describe("_runSession lifecycle-hook safety (#80)", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("keeps the session alive when a lifecycle hook throws, and logs loudly", async () => {
    const errorSpy = vi.spyOn(console, "error").mockImplementation(() => {});
    const reader = new ScriptedReader(crashingHookScript());
    const ws = new CapturingSocket();
    const bot = new CrashingHookBot();

    const end = await _runSession(ws, bot, SESSION_CTX, reader);

    // Session survived to a clean match_end.
    expect(end?.type).toBe("match_end");
    expect(bot.events).toContain("match_end");

    // The next decide() after the throwing hook was still answered.
    const turnAction = ws.sentParsed.find((m) => m.type === "turn_action");
    expect(turnAction?.request_id).toBe("req_after_crash");
    expect(bot.events).toContain("decide");

    // The failure was logged loudly, naming the hook, with the stack.
    expect(errorSpy).toHaveBeenCalled();
    const [message, detail] = errorSpy.mock.calls[0] ?? [];
    expect(String(message)).toContain("onRoundResult");
    expect(String(detail)).toContain("winner key missing");
  });

  it("propagates a hook error as BotDecisionError when safeMode is false", async () => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    const reader = new ScriptedReader(crashingHookScript());
    const ws = new CapturingSocket();

    await expect(
      _runSession(ws, new CrashingHookBot(), { ...SESSION_CTX, safeMode: false }, reader),
    ).rejects.toThrow(BotDecisionError);
  });
});

// ---------------------------------------------------------------------------
// Action.allIn() resolves to the shove the table offers (#313)
// ---------------------------------------------------------------------------

describe("_resolveAllIn", () => {
  it("raises to maxRaise when raise is offered", () => {
    const action = _resolveAllIn(Action.allIn(), ["fold", "call", "raise"], 995);
    expect(action.toWire()).toEqual({ action: "raise", params: { amount: 995 } });
  });

  it("calls when raise is not offered", () => {
    expect(_resolveAllIn(Action.allIn(), ["fold", "call"], 0).action).toBe("call");
  });

  it("checks when neither raise nor call is offered", () => {
    expect(_resolveAllIn(Action.allIn(), ["check"], 0).action).toBe("check");
  });

  it("keeps an all_in the table offers", () => {
    expect(_resolveAllIn(Action.allIn(), ["fold", "call", "all_in"], 500).action).toBe("all_in");
  });

  it("leaves every other action alone", () => {
    for (const action of [Action.fold(), Action.check(), Action.call(), Action.raiseTo(40)]) {
      expect(_resolveAllIn(action, ["fold", "check", "call", "raise"], 995)).toBe(action);
    }
  });
});

describe("_runSession sends Action.allIn() as a real shove", () => {
  class ShoveBot extends Bot {
    decide(_state: GameState): Action {
      return Action.allIn();
    }
  }

  const turn = (validActions: string[], toCall: number, maxRaise: number) => ({
    type: "turn_request",
    match_id: "m_test",
    seq: 4,
    request_id: "req_1",
    valid_actions: validActions,
    state: {
      hand_number: 1,
      phase: "preflop",
      your_hole_cards: ["Ah", "Kd"],
      your_stack: 995,
      to_call: toCall,
      min_raise: 20,
      max_raise: maxRaise,
    },
  });

  const run = async (request: Record<string, unknown>) => {
    const reader = new ScriptedReader([
      { type: "hello", match_id: "m_test", seq: 1 },
      { type: "match_start", match_id: "m_test", seq: 2 },
      { type: "round_start", match_id: "m_test", seq: 3 },
      request,
      { type: "match_end", match_id: "m_test", seq: 5 },
    ]);
    const ws = new CapturingSocket();
    await _runSession(ws, new ShoveBot(), SESSION_CTX, reader);
    return ws.sentParsed.filter((m) => m.type === "turn_action");
  };

  it("sends raise to max_raise when raise is offered", async () => {
    const actions = await run(turn(["fold", "call", "raise"], 5, 995));
    expect(actions).toHaveLength(1);
    expect(actions[0]?.action).toBe("raise");
    expect(actions[0]?.params).toEqual({ amount: 995 });
  });

  it("sends call when raise is not offered", async () => {
    const actions = await run(turn(["fold", "call"], 995, 0));
    expect(actions.map((a) => [a.action, a.params])).toEqual([["call", {}]]);
  });
});
