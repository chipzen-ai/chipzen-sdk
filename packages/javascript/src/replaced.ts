/**
 * The line the SDK writes when it answers in place of the bot.
 *
 * A bot whose `decide()` crashes, or returns something that is not an answer,
 * is kept in the match: the SDK sends a safe action. From outside that looks
 * like a bot that only checks and folds, so each time one line goes to stderr.
 * It starts with `REPLACED` in the Python, JavaScript and Rust SDKs alike, and
 * the package check of `chipzen-sdk validate` fails a bot that wrote it.
 */

/** How the line starts. The package check of all three SDKs looks for this text. */
export const REPLACED = "chipzen-sdk: your bot's answer was replaced: ";

/**
 * So that a bot that crashes on every decision does not fill its log: how many
 * stacks and how many lines one connection writes. After that, only the 100th
 * line, the 1000th and so on.
 */
const MAX_STACKS = 5;
const MAX_LINES = 20;

/** The longest reason, in characters. */
const MAX_REASON = 300;

/** Values shorter than this are not hidden: they would also match ordinary words. */
const SECRET_LENGTH = 8;
/** Folders, which belong in a message such as "no such file". */
const NOT_SECRET = new Set(["HOME", "PWD", "OLDPWD"]);

/** `text` without `secrets` and without the values of the environment. */
export function hideSecrets(
  text: string,
  secrets: readonly (string | null | undefined)[] = [],
  environ: Record<string, string | undefined> = process.env,
): string {
  const values = Object.entries(environ)
    .filter(([name]) => !NOT_SECRET.has(name))
    .map(([, value]) => value);
  const parts = new Set<string>();
  // A value of several lines (a key file) may appear with other line ends.
  for (const value of [...values, ...secrets]) {
    for (const part of (value ?? "").split(/\r?\n/)) parts.add(part.trim());
  }
  return [...parts]
    .filter((part) => part.length >= SECRET_LENGTH)
    .sort((a, b) => b.length - a.length)
    .reduce((shown, part) => shown.replaceAll(part, "[hidden]"), text);
}

/** `error` as text. The bot may throw anything, also something that cannot be printed. */
function asText(error: unknown, field: "message" | "stack"): string {
  try {
    if (!(error instanceof Error)) return String(error);
    const summary = `${error.name}${error.message ? `: ${error.message}` : ""}`;
    return field === "stack" ? String(error.stack ?? summary) : summary;
  } catch {
    return "an error that cannot be printed";
  }
}

/** What a value that is not an answer is, for the log: its kind, not its contents. */
export function kindOf(value: unknown): string {
  if (value === null || typeof value !== "object") {
    return value === null ? "null" : typeof value;
  }
  if (typeof (value as { then?: unknown }).then === "function") {
    return "a Promise (decide() must not be async)";
  }
  return "an object";
}

/** Reports the answers the SDK replaced, on one connection. */
export class ReplacedAnswers {
  private count = 0;

  constructor(private readonly secrets: readonly (string | null | undefined)[] = []) {}

  /** `decide()` threw `error`; the SDK sends `sent`. */
  crashed(error: unknown, sent: string): void {
    if (this.count < MAX_STACKS) {
      console.error(hideSecrets(asText(error, "stack"), this.secrets));
    }
    this.report(`decide() crashed: ${asText(error, "message")}`, sent);
  }

  /** Write the line, unless this connection has written enough of them. */
  report(reason: string, sent: string): void {
    this.count++;
    if (this.count > MAX_LINES && !/^10+$/.test(String(this.count))) return;
    let shown = hideSecrets(reason, this.secrets).split(/\s+/).join(" ").trim();
    if (shown.length > MAX_REASON) shown = `${shown.slice(0, MAX_REASON)}...`;
    let line = `${REPLACED}${shown}. Sent ${sent} instead.`;
    if (this.count >= MAX_LINES) {
      const next = this.count === MAX_LINES ? 100 : this.count * 10;
      line += ` That is ${this.count} times now; the next line comes at ${next}.`;
    }
    console.error(line);
  }
}
