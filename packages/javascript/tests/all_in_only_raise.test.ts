/**
 * chipzen-sdk#272: `minRaise` is not capped by the stack, so a short stack
 * sees `minRaise > maxRaise` with `raise` still offered. The only legal raise
 * is then the all-in, and `isAllInOnlyRaise` names that spot.
 */
import { describe, expect, it } from "vitest";

import { isAllInOnlyRaise, parseGameState } from "../src/index.js";

// The live 6-max spot from the issue: small blind with 3,986 behind facing a
// 2,000 big blind.
function turn(minRaise: number, maxRaise: number, validActions: string[]) {
  return parseGameState({
    request_id: "r1",
    valid_actions: validActions,
    state: {
      hand_number: 7,
      phase: "preflop",
      board: [],
      your_hole_cards: ["Qs", "Qh"],
      pot: 3000,
      your_stack: 3986,
      opponent_stacks: [20000, 20000],
      to_call: 2000,
      min_raise: minRaise,
      max_raise: maxRaise,
      action_history: [],
    },
  });
}

describe("isAllInOnlyRaise", () => {
  it("is true for a short stack, and minRaise keeps the raw value", () => {
    const state = turn(8000, 5986, ["fold", "call", "raise"]);
    expect(state.minRaise).toBe(8000);
    expect(state.maxRaise).toBe(5986);
    expect(isAllInOnlyRaise(state)).toBe(true);
  });

  it("is false when a full raise is possible", () => {
    expect(isAllInOnlyRaise(turn(4000, 5986, ["fold", "call", "raise"]))).toBe(false);
  });

  it("is false when minRaise equals maxRaise", () => {
    expect(isAllInOnlyRaise(turn(5986, 5986, ["fold", "call", "raise"]))).toBe(false);
  });

  it("is false when raise is not offered", () => {
    expect(isAllInOnlyRaise(turn(8000, 5986, ["fold", "call"]))).toBe(false);
  });

  it("is false for a non-betting state (all zeros)", () => {
    expect(isAllInOnlyRaise({ validActions: ["place"], minRaise: 0, maxRaise: 0 })).toBe(false);
  });
});
