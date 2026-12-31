/**
 * Keep a bot playing when nobody reads its output any more.
 *
 * `node bot.js 2>&1 | head` closes the pipe after ten lines. Node then reports
 * every later `console` line as an `error` event on `process.stdout` or
 * `process.stderr`, and an `error` event nobody listens to ends the process, in
 * the middle of a match.
 */

let kept = false;

/** From now on a line that cannot be written is lost, and nothing else happens. */
export function _surviveClosedOutput(): void {
  if (kept) return;
  kept = true;
  for (const stream of [process.stdout, process.stderr]) stream.on("error", () => {});
}
