/**
 * A scripted lobby for `runExternalBot`. A script can hold a condition: the next
 * frame then waits until it is true, so no test depends on timing.
 */

import { Bot } from "../src/bot.js";
import {
  type ExternalConnection,
  runExternalBot,
  type RunExternalBotOptions,
  type Transport,
} from "../src/external.js";
import { Action } from "../src/models.js";
import { RetryPolicy } from "../src/retry.js";

export type Frame = Record<string, unknown>;
export type Condition = (lobby: Lobby) => boolean;

export const PING: Frame = { type: "ping" };
export const EVICT: Frame = { type: "evict" };
/** The connection is lost. */
export const DROP = null;

export class PlainBot extends Bot {
  decide(): Action {
    return Action.fold();
  }
}

/** One scripted lobby connection; records what the bot sent. */
export class Lobby implements ExternalConnection {
  sent: Frame[] = [];
  /** Frame types whose send fails, as on a socket that just closed. */
  failing: string[] = [];
  constructor(private readonly script: Array<Frame | Condition | null>) {}
  send(data: string): void {
    const frame = JSON.parse(data) as Frame;
    if (this.failing.includes(frame.type as string)) throw new Error("socket closed");
    this.sent.push(frame);
  }
  close(): void {}
  reader = {
    next: async (): Promise<string | null> => {
      while (typeof this.script[0] === "function") {
        while (!this.script[0](this)) await new Promise((r) => setTimeout(r, 1));
        this.script.shift();
      }
      const item = this.script.shift() as Frame | null | undefined;
      return item ? JSON.stringify(item) : null;
    },
  };
  get kinds(): unknown[] {
    return this.sent.map((m) => m.type);
  }
  get declared(): unknown[] {
    return this.sent.filter((m) => m.type === "hello").map((m) => m.capabilities);
  }
}

export async function run(
  bot: Bot,
  lobbies: Lobby[],
  options: RunExternalBotOptions = {},
): Promise<void> {
  const pending = [...lobbies];
  const transport: Transport = async () => pending.shift()!;
  await runExternalBot(bot, {
    url: "wss://staging.chipzen.ai/ws/external/bot/test-bot-uuid",
    token: "cz_extbot_x",
    retryPolicy: new RetryPolicy({
      maxReconnectAttempts: 3,
      initialBackoffMs: 1,
      maxBackoffMs: 1,
    }),
    transport,
    ...options,
  });
}

export async function play(
  bot: Bot,
  script: Array<Frame | Condition | null>,
  options: RunExternalBotOptions = {},
): Promise<Lobby> {
  const lobby = new Lobby(script);
  await run(bot, [lobby], options);
  return lobby;
}
