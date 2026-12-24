/**
 * Leaving and entering the lobby without disconnecting: {@link LobbyControl}.
 *
 * A connected remote bot is `IN_LOBBY` (open to ad-hoc play, and using the
 * account's daily lobby allowance) or `CONNECTED` (seated for its fixtures and
 * tournaments only). See "Lobby state" in `docs/EXTERNAL-API-BOT-PROTOCOL.md`
 * section 3.
 *
 * Mirrors the Python SDK's `chipzen.lobby_state`.
 */

/**
 * The lobby capability behind the `enter_lobby` / `leave_lobby` / `lobby_state`
 * frames.
 */
export const LOBBY_STATE = "lobby_state";

/**
 * The `reason` the SDK itself reports when a connection starts, which it always
 * does in the lobby. The server sends no frame for that.
 */
export const REASON_CONNECTED = "connected";

const NOT_CONNECTED = "the bot is not connected to the lobby";
const NOT_OFFERED = "this server does not offer lobby states";

/** Takes the state (`"IN_LOBBY"` or `"CONNECTED"`) and the reason for it. */
export type LobbyStateCallback = (state: string, reason: string) => void | Promise<void>;

/** One lobby connection, as far as the control needs it. */
interface Sender {
  send(data: string): void | Promise<void>;
}

/**
 * Lets your code take a running bot out of the lobby and back in.
 *
 * Make one, pass it to one `runExternalBot` call, and use it from anywhere:
 *
 * ```ts
 * const lobby = new LobbyControl();
 * await runExternalBot(() => new MyBot(), {
 *   token, botId, lobby,
 *   onLobbyState: (state, reason) => {
 *     if (reason === "connected") lobby.leaveLobby(); // every connection starts in the lobby
 *   },
 * });
 * ```
 *
 * Both methods return at once. The answer is the `onLobbyState` call. While the
 * bot is not connected, or on a server that does not offer lobby states, they do
 * nothing (the log says so once). The server handles at most one request per
 * second and drops the others without an answer.
 */
export class LobbyControl {
  private conn: Sender | null = null;
  private idleReason = NOT_CONNECTED;
  private readonly logged = new Set<string>();

  /** Ask to be `IN_LOBBY`: open to ad-hoc play, using the lobby allowance. */
  enterLobby(): void {
    this.request("enter_lobby", "enterLobby");
  }

  /**
   * Ask to be `CONNECTED`: seated for fixtures and tournaments only.
   *
   * A match being played is not touched. A reconnect starts in the lobby again.
   */
  leaveLobby(): void {
    this.request("leave_lobby", "leaveLobby");
  }

  /** @internal The lobby session: this connection is open. */
  _attach(conn: Sender, offered: boolean): void {
    this.conn = offered ? conn : null;
    if (!offered) this.idleReason = NOT_OFFERED;
  }

  /** @internal The lobby session: the connection is gone. */
  _detach(): void {
    this.conn = null;
    this.idleReason = NOT_CONNECTED;
  }

  private request(type: string, method: string): void {
    if (this.conn !== null) {
      void send(this.conn, type);
      return;
    }
    if (this.logged.has(this.idleReason)) return;
    this.logged.add(this.idleReason);
    console.warn(`chipzen-sdk: lobby: ${method} does nothing: ${this.idleReason}`);
  }
}

async function send(conn: Sender, type: string): Promise<void> {
  try {
    await conn.send(JSON.stringify({ type }));
  } catch {
    // The socket closed first. The reconnect reports the state it starts in.
  }
}

/** Log a lobby state and hand it to the caller's `onLobbyState`. */
export function reportState(
  callback: LobbyStateCallback | null,
  state: string,
  reason: string,
): void {
  console.warn(`chipzen-sdk: lobby: state ${state} (${reason})`);
  if (callback === null) return;
  // A callback bug, thrown or rejected, must not end the lobby.
  void (async () => callback(state, reason))().catch((err: unknown) => {
    console.warn(
      "chipzen-sdk: lobby: onLobbyState threw " +
        (err instanceof Error ? `${err.name}: ${err.message}` : String(err)),
    );
  });
}
