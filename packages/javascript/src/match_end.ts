/**
 * The line a remote match logs when it ends:
 * `match <id>: ended, you won after 48 hands`.
 *
 * The text says only what the `match_end` message makes certain
 * (`docs/protocol/TRANSPORT-PROTOCOL.md` section 8.9). Without a usable result,
 * or when this bot's seat is not known, it is `match <id>: ended`. The Python and
 * Rust SDKs use the same words.
 */

type Message = Record<string, unknown>;

/** The longest text from the server that goes into the line, in characters. */
const MAX_TEXT = 80;
/** A larger count is not believed, nor is a result with more seats than this. */
const MAX_COUNT = 1e9;
const MAX_SEATS = 100;

/**
 * The games in which level ranks are a tie. In another game, such as Big Bad
 * Bots, a match can also end without a result, and then the ranks are level too.
 */
const TIE_GAMES: readonly unknown[] = ["chess", "fogofwar"];

/** `value` if it is a text, cut, with `?` for all but printable ASCII. */
function clean(value: unknown): string {
  if (typeof value !== "string") return "";
  // By code point, as in the other SDKs: one `?` for an emoji.
  const chars = [...value.slice(0, 2 * (MAX_TEXT + 1))];
  const text = chars
    .slice(0, MAX_TEXT)
    .map((c) => (c >= " " && c <= "~" ? c : "?"))
    .join("");
  return chars.length > MAX_TEXT ? `${text}...` : text;
}

/** `value` if it is a whole number from 0 up. */
function count(value: unknown): number | null {
  return typeof value === "number" && Number.isInteger(value) && value >= 0 && value <= MAX_COUNT
    ? value
    : null;
}

function isObject(value: unknown): value is Message {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/**
 * This bot's seat, from a message that names it; `null` from any other.
 *
 * `match_start` and `reconnected` mark it in `seats`. A new connection may get
 * neither, but a `turn_request` always carries the seat of the bot it asks.
 */
export function ownSeat(message: Message): number | null {
  if (message.type === "turn_request") return count(message.seat);
  if (message.type !== "match_start" && message.type !== "reconnected") return null;
  if (!Array.isArray(message.seats)) return null;
  const own = message.seats.filter((s) => isObject(s) && s.is_self === true) as Message[];
  return own.length === 1 ? count(own[0]!.seat) : null;
}

/** Seat -> `row[key]`, or `null` if a row is unusable or a seat is there twice. */
function bySeat(rows: unknown, key: string): Map<number, number> | null {
  if (!Array.isArray(rows) || rows.length < 2 || rows.length > MAX_SEATS) return null;
  const values = new Map<number, number>();
  for (const row of rows as unknown[]) {
    const seat = isObject(row) ? count(row.seat) : null;
    const value = isObject(row) ? count(row[key]) : null;
    if (seat === null || value === null || values.has(seat)) return null;
    values.set(seat, value);
  }
  return values;
}

/** Each seat's place, level seats sharing one; `null` if that is not certain. */
function placesOf(end: Message): Map<number, number> | null {
  const byOrder = "finishing_order" in end; // the poker games; the others send ranks
  const places = byOrder ? bySeat(end.finishing_order, "place") : bySeat(end.results, "rank");
  if (places === null) return null;
  const all = [...places.values()];
  // Anything else is not a finishing order.
  if (!all.every((place) => place === 1 + all.filter((other) => other < place).length)) return null;
  if (!byOrder) return places;
  const winner = count(end.forfeit_winner_seat);
  if (places.size === 2 && winner !== null && places.has(winner)) {
    return new Map([...places.keys()].map((seat) => [seat, seat === winner ? 1 : 2]));
  }
  const stacks = bySeat(end.results, "final_stack");
  if (stacks?.size !== places.size) return null;
  let ahead: { place: number; chips: number } | null = null;
  for (const [seat, listed] of [...places].sort((a, b) => a[1] - b[1])) {
    const chips = stacks.get(seat);
    if (chips === undefined || (ahead !== null && ahead.chips < chips)) return null;
    // Seats with the same chips are listed one after the other all the same.
    const place: number = ahead !== null && chips > 0 && ahead.chips === chips ? ahead.place : listed;
    places.set(seat, place);
    ahead = { place, chips };
  }
  return places;
}

/** How the match went for `seat`, with the word that joins it to "ended". */
function resultOf(end: Message, seat: number | null, gameType: unknown): string {
  const places = placesOf(end);
  if (places === null) return "";
  if ([...places.values()].every((place) => place === 1)) {
    const tie = "finishing_order" in end || TIE_GAMES.includes(gameType);
    return tie ? " in a tie" : " without a winner";
  }
  const place = seat === null ? undefined : places.get(seat);
  if (place === undefined) return "";
  if (places.size > 2) return `, place ${place} of ${places.size}`;
  return place === 1 ? ", you won" : ", you lost";
}

/**
 * True if the relay made the message itself, without a result.
 *
 * It closes this connection. The match may go on, or its real end may follow.
 */
function resultUnknown(end: Message): boolean {
  const known = Array.isArray(end.results) && end.results.length > 0;
  return end.source === "gateway" && !known;
}

/** What the line says after `match <id>:`. */
export function matchEndText(end: Message, seat: number | null, gameType?: unknown): string {
  if (resultUnknown(end)) return "connection closed by the server, result not known";
  const status = end.terminal_status === undefined ? "completed" : end.terminal_status;
  const code = clean(end.error_code);
  const why = code ? ` (${code})` : "";
  if (end.reason === "cancelled") return `cancelled${why}`;
  let text: string;
  if (end.reason === "error" || status === "error") text = `ended with an error${why}`;
  else if (status === "abandoned") text = "ended (abandoned)";
  else text = `ended${status === "completed" ? resultOf(end, seat, gameType) : ""}`;
  const hands = count(end.total_hands_played);
  return hands === null ? text : `${text} after ${hands} hand${hands === 1 ? "" : "s"}`;
}

/** Logs the end of each match once. One per `runExternalBot` call. */
export class MatchEndLog {
  /**
   * The lobby can offer a match again that is over, and the server then says once
   * more that it ended.
   */
  private readonly told = new Set<string>();

  /** Log that `matchId` ended with the message `end`. Never throws. */
  tell(matchId: string, end: Message, seat: number | null, gameType?: unknown): void {
    try {
      if (this.told.has(matchId)) return;
      let text = "ended";
      try {
        if (!resultUnknown(end)) this.told.add(matchId);
        text = matchEndText(end, seat, gameType);
      } catch {
        // A message nobody thought of.
      }
      console.warn(`chipzen-sdk: match ${clean(String(matchId))}: ${text}`);
    } catch {
      // The line is an extra; the match is played.
    }
  }
}
