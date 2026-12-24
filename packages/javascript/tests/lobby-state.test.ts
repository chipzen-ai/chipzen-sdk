/**
 * Leaving and entering the lobby while connected: `LobbyControl`
 * (chipzen-ai/chipzen-sdk#285).
 *
 * "Lobby state" in `docs/EXTERNAL-API-BOT-PROTOCOL.md` section 3.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { LobbyControl } from "../src/index.js";
import {
  type Condition,
  DROP,
  EVICT,
  type Frame,
  Lobby,
  PING,
  PlainBot,
  play,
  run,
} from "./lobby-harness.js";

const HELLO: Frame = { type: "hello", endpoint: "lobby", capabilities: ["lobby_state"] };
const OLD_HELLO: Frame = { type: "hello", endpoint: "lobby" };
const LEFT: Frame = { type: "lobby_state", state: "CONNECTED", reason: "requested" };
const ENTERED: Frame = { type: "lobby_state", state: "IN_LOBBY", reason: "requested" };

const sent =
  (kind: string): Condition =>
  (lobby) =>
    lobby.kinds.includes(kind);
let lines: string[] = [];
const count = (text: string): number => lines.filter((line) => line.includes(text)).length;

beforeEach(() => {
  lines = [];
  vi.spyOn(console, "warn").mockImplementation((line: unknown) => {
    lines.push(String(line));
  });
});
afterEach(() => {
  vi.restoreAllMocks();
});

describe("LobbyControl", () => {
  it("leaves and enters, and the callback gets each state", async () => {
    const control = new LobbyControl();
    const states: string[][] = [];
    const lobby = await play(
      new PlainBot(),
      [HELLO, sent("leave_lobby"), LEFT, sent("enter_lobby"), ENTERED, EVICT],
      {
        lobby: control,
        onLobbyState: (state, reason) => {
          states.push([state, reason]);
          if (reason === "connected") control.leaveLobby();
          else if (state === "CONNECTED") control.enterLobby();
        },
      },
    );
    expect(lobby.sent.slice(2)).toEqual([{ type: "leave_lobby" }, { type: "enter_lobby" }]);
    expect(lobby.declared).toEqual([["lobby_state"]]);
    expect(states).toEqual([
      ["IN_LOBBY", "connected"],
      ["CONNECTED", "requested"],
      ["IN_LOBBY", "requested"],
    ]);
  });

  it.each([[OLD_HELLO], [{ ...OLD_HELLO, capabilities: "lobby_state" }]])(
    "a server that does not offer it gets no frame (%o)",
    async (hello) => {
      const control = new LobbyControl();
      const onLobbyState = vi.fn();
      const callBoth: Condition = () => {
        control.leaveLobby();
        control.enterLobby();
        return true;
      };
      const lobby = await play(new PlainBot(), [hello, callBoth, LEFT, PING, EVICT], {
        lobby: control,
        onLobbyState,
      });
      expect(lobby.kinds).toEqual(["authenticate", "hello", "pong"]);
      expect(lobby.declared).toEqual([[]]);
      expect(onLobbyState).not.toHaveBeenCalled();
      expect(count("does not offer lobby states")).toBe(1);
    },
  );

  // Else it would stay out of the lobby once its daily allowance had run out: the
  // server puts only a session that did not declare `lobby_state` back.
  it("a bot that does not use it does not declare it", async () => {
    const lobby = await play(new PlainBot(), [HELLO, LEFT, PING, EVICT]);
    expect(lobby.kinds).toEqual(["authenticate", "hello", "pong"]);
    expect(lobby.declared).toEqual([[]]);
    expect(count("state CONNECTED")).toBe(0);
  });

  it("is declared together with inbound challenges", async () => {
    const hello = { ...HELLO, capabilities: ["inbound_challenges", "lobby_state"] };
    const lobby = await play(new PlainBot(), [hello, EVICT], {
      lobby: new LobbyControl(),
      onChallenge: () => null,
    });
    expect(lobby.declared).toEqual([["lobby_state", "inbound_challenges"]]);
  });

  it("a bot the allowance took out can ask to be back", async () => {
    const control = new LobbyControl();
    const spent = { type: "lobby_state", state: "CONNECTED", reason: "lobby_budget" };
    const lobby = await play(
      new PlainBot(),
      [HELLO, spent, sent("enter_lobby"), ENTERED, EVICT],
      {
        lobby: control,
        onLobbyState: (_state, reason) => {
          if (reason === "lobby_budget") control.enterLobby();
        },
      },
    );
    expect(lobby.kinds).toEqual(["authenticate", "hello", "enter_lobby"]);
    expect(count("state CONNECTED (lobby_budget)")).toBe(1);
  });

  it("a callback without a control is refused", async () => {
    await expect(run(new PlainBot(), [], { onLobbyState: () => {} })).rejects.toThrow(
      /LobbyControl/,
    );
  });

  it("a reconnect starts in the lobby, and the request is not repeated", async () => {
    const control = new LobbyControl();
    const states: string[][] = [];
    const first = new Lobby([HELLO, sent("leave_lobby"), LEFT, DROP]);
    const second = new Lobby([HELLO, PING, EVICT]);
    await run(new PlainBot(), [first, second], {
      lobby: control,
      onLobbyState: (state, reason) => {
        states.push([state, reason]);
        if (states.length === 1) control.leaveLobby();
      },
    });
    expect(second.kinds).toEqual(["authenticate", "hello", "pong"]);
    expect(second.declared).toEqual([["lobby_state"]]);
    expect(states).toEqual([
      ["IN_LOBBY", "connected"],
      ["CONNECTED", "requested"],
      ["IN_LOBBY", "connected"],
    ]);
  });

  it("calls while not connected do nothing and are logged once", async () => {
    const control = new LobbyControl();
    control.leaveLobby();
    control.leaveLobby();
    const lobby = await play(new PlainBot(), [HELLO, PING, EVICT], { lobby: control });
    control.leaveLobby();
    expect(lobby.kinds).toEqual(["authenticate", "hello", "pong"]);
    expect(count("not connected to the lobby")).toBe(1);
  });

  it("unknown and unreadable frames are ignored", async () => {
    const states: string[][] = [];
    const lobby = await play(
      new PlainBot(),
      [
        HELLO,
        { type: "something_new" },
        { type: "lobby_state" },
        { type: "lobby_state", state: null, reason: "requested" },
        { type: "lobby_state", state: "CONNECTED" },
        PING,
        EVICT,
      ],
      {
        lobby: new LobbyControl(),
        onLobbyState: (state, reason) => {
          states.push([state, reason]);
        },
      },
    );
    expect(states).toEqual([
      ["IN_LOBBY", "connected"],
      ["CONNECTED", ""],
    ]);
    expect(lobby.kinds).toEqual(["authenticate", "hello", "pong"]);
  });

  it.each([
    [
      "throws",
      () => {
        throw new Error("boom");
      },
    ],
    ["rejects", () => Promise.reject(new Error("boom"))],
  ])("a callback that %s does not end the lobby", async (_name, onLobbyState) => {
    const lobby = await play(new PlainBot(), [HELLO, LEFT, PING, EVICT], {
      lobby: new LobbyControl(),
      onLobbyState,
    });
    expect(lobby.kinds).toEqual(["authenticate", "hello", "pong"]);
    expect(count("boom")).toBe(2);
  });

  it("a socket that closes before the request is sent is not an error", async () => {
    const control = new LobbyControl();
    const lobby = new Lobby([HELLO, PING, EVICT]);
    lobby.failing = ["leave_lobby"];
    await run(new PlainBot(), [lobby], {
      lobby: control,
      onLobbyState: () => control.leaveLobby(),
    });
    expect(lobby.kinds).toEqual(["authenticate", "hello", "pong"]);
  });
});
