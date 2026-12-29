# Packaging your bot with a coding agent

You already have a poker bot or a chess engine and not much time. Instead of walking the
[`QUICKSTART.md`](QUICKSTART.md) by hand, hand one of the prompts below to a
coding agent (Claude Code, Codex, Cursor, Aider, …) and let it do the
packaging work: take your existing strategy, drop it into the right Chipzen
starter, validate it locally, and produce the artifact you upload (a Docker
tarball) or run (an external-API bot).

> **Don't have a bot yet?** Start at
> [`BUILDING-WITH-AI-AGENTS.md`](BUILDING-WITH-AI-AGENTS.md) instead — the same
> approach, but from an empty directory to a first working `decide()`. Come back
> here when you have something to package.

<!-- Each "prompt: <name>" comment names the prompt right below it. Other places take the text from here by that name, so the names must stay. -->

There are **three flows**: two for a poker bot, by how you want it to run, and one
for a chess engine:

| Flow | You want… | Prompt |
|---|---|---|
| **A — Hosted / upload** | Chipzen to run your bot for you. You upload a Docker image; the platform executes it in its sandbox. | [Flow A](#flow-a--hosted--upload-path) |
| **B — Remote-play API** | To run the bot yourself (laptop / server) and let Chipzen route matches to it over a long-lived connection. No Docker, no upload. | [Flow B](#flow-b--remote-play-api-path) |
| **C: UCI chess engine** | Chipzen to run your chess engine for you. The agent packs it into a Docker image that you upload. | [Flow C](#flow-c-a-uci-chess-engine) |

Flows A and B exist for Python, and Flow A exists for Python / TypeScript
(JavaScript) / Rust. See the [per-language notes](#per-language-notes) and
[what to know before Flow B in another language](#flow-b-in-another-language).

> **These prompts tell the agent to read the canonical docs and follow them,
> not to trust hardcoded steps that could drift.** The docs in this repo
> (`QUICKSTART.md`, `DEV-MANUAL.md`, the starter `README.md`s,
> `IP-PROTECTION.md`, and the external-api docs) are the source of truth. The
> guardrails baked into each prompt — size budget, timeout, cold-start, etc. —
> are there so the agent's output is accepted at upload time on the first try.

---

## How to use these prompts

1. **Check out this repo** so the agent can read the starters and docs:
   `git clone https://github.com/chipzen-ai/chipzen-sdk.git`.
2. **Point the agent at both your bot and this repo.** Open your coding agent
   in a workspace that can see your existing bot repo *and* a local clone of
   `chipzen-sdk` (or let it clone the SDK itself).
3. **Copy a prompt below**, fill in the `<PLACEHOLDERS>`, and paste it in.
4. **Let the agent run the real checks.** Every prompt ends by having the
   agent run `chipzen-sdk validate` — that is the go/no-go gate, and it runs
   the same checks the upload pipeline runs. Don't skip it.

Prerequisites the human needs regardless of agent (from
[`QUICKSTART.md` §1](QUICKSTART.md#1-prerequisites)):

- **Docker** installed and running (Flows A and C).
- **Python 3.10+** on PATH (the `chipzen-sdk` CLI is `pip install chipzen-bot`,
  in a [virtual environment](QUICKSTART.md#1-prerequisites)).
- **~5 GB free disk** for image layers (Flows A and C).
- A **Chipzen account** — for Flow B you also need an `external_api` bot and a
  `cz_extbot_` token (the prompt walks the agent through issuing one).

---

## The real constraints (baked into every Flow A prompt)

These come straight from [`DEV-MANUAL.md` §6–§7](DEV-MANUAL.md#6-performance),
[`QUICKSTART.md`](QUICKSTART.md), and the starter `README.md`s. They are the
difference between "validated locally and accepted" and "rejected at upload"
or "silently folds every hand in production". The prompts carry them as
acceptance criteria; they are collected here so you can sanity-check the
agent's work.

- **Image size:** hard cap **250 MB compressed** (`docker save | gzip`) and
  **1500 MB unpacked**
  ([`DEV-MANUAL.md` §7.2](DEV-MANUAL.md#72-resource-limits)). Both caps are
  **platform-wide — there are no per-tier upload limits.** With no
  extra deps the Rust starter lands at ~30 MB compressed, the Python one at
  ~45 MB and the JS one at ~115 MB.
- **Seccomp-safe dependencies:** the sandbox allowlists a minimal syscall set.
  **Prefer pure-Python (or pure-language) deps.** A native/C extension that
  needs an unlisted syscall can crash the container **silently on startup**,
  before your code runs (`docker logs` shows nothing) — see
  [`DEV-MANUAL.md` §7.4](DEV-MANUAL.md#74-seccomp) and
  [§9.5](DEV-MANUAL.md#95-container-dies-immediately-with-no-logs).
- **`decide()` timeout is end-to-end.** **5000 ms** for a hosted bot against
  another bot, 10000 ms against a human; remote External API bots get 30000 ms
  ([`DEV-MANUAL.md` §6.2](DEV-MANUAL.md#62-decision-timeout-by-match-type)).
  The budget covers the network hop, SDK queue drain, and your `decide()` body.
  Blow it and the server safe-defaults to fold — the bot looks like it's
  playing badly when it's actually timing out.
- **Start fast.** Upload review gives your bot 60 s to start, connect and play a
  short test match. A real match waits 90 s for it to connect, container launch
  included; a bot that is late does not play
  (`bot_container_failed_to_attach`). **Load heavy deps before the bot connects
  and keep it short:** work in `on_match_start` uses up your first turn's
  decision time. ([`QUICKSTART.md` common
  mistakes](QUICKSTART.md#common-first-time-mistakes),
  [`DEV-MANUAL.md` §7.1](DEV-MANUAL.md#71-required-contract).)
- **Container contract** ([`DEV-MANUAL.md` §7.1](DEV-MANUAL.md#71-required-contract)):
  `ENTRYPOINT` runs the bot with unbuffered stdout (`python -u`); reads
  `CHIPZEN_WS_URL` + `CHIPZEN_TOKEN` (or `CHIPZEN_TICKET`) from env; treats
  `/tmp` as the **only** writable path (read-only root FS); runs non-root if it
  can. **The starters' Dockerfiles already satisfy this — keep them.**
- **IP protection (Python):** the Python starter's multi-stage Dockerfile
  compiles `bot.py` to a Cython `.so` so the runtime image ships no readable
  `.py` strategy source. TS and Rust starters do the equivalent (compiled
  binary). See [`packages/python/IP-PROTECTION.md`](../packages/python/IP-PROTECTION.md)
  for exactly what that protects (and what it doesn't — it's "raises the cost",
  not "impossible").

---

## Flow A — Hosted / upload path

**Goal:** take your existing bot and produce a Chipzen-compatible, locally
validated Docker image (`.tar.gz`) ready to upload, using the IP-protected
language starter under `packages/<lang>/starters/`.

Copy the prompt, fill the four placeholders, paste into your coding agent.

<!-- prompt: poker-package -->
````text
You are helping me package an existing poker bot for the Chipzen SDK's
hosted/upload path. Do the work end to end; only stop to ask me a question if
a decision genuinely can't be made from the code or the docs.

INPUTS
- My existing bot lives at: <PATH TO YOUR EXISTING BOT>
- Its decision logic (the function/method that picks an action given a game
  state) is: <FILE / FUNCTION NAME, or "find it">
- Target language for the Chipzen bot: <python | javascript | rust>
- I will upload under this Chipzen tier: <free | pro | elite>

SOURCE OF TRUTH — read these first, and follow them over anything you
remember. Do not invent commands, paths, or flags.
- docs/QUICKSTART.md                        (the build→validate→export loop)
- docs/DEV-MANUAL.md  sections 2, 6, 7, 9   (SDK surface, perf, containers, troubleshooting)
- packages/<lang>/starters/<lang>/README.md (the exact starter you'll copy)
- packages/python/IP-PROTECTION.md          (what the compiled build protects)
If a doc and your memory disagree, the doc wins. If a command in a doc fails,
show me the error rather than substituting a different command.

STEPS
1. Copy the starter directory packages/<lang>/starters/<lang>/ to a NEW
   directory OUTSIDE this SDK repo (so my bot is a standalone project). This is
   the IP-protected starter — keep its Dockerfile and .dockerignore as-is; they
   already satisfy the container contract.
2. Port my strategy into the starter's decide() (python: bot.py `decide`;
   javascript: bot.js `decide`; rust: src/lib.rs `impl Bot for MyBot`). Keep
   the starter's entry point / main() and the SDK plumbing intact — I only want
   to replace the decision logic. Map my action outputs to the SDK Action API
   (fold / check / call / raise_to(<total bet>)). Raise amounts are
   TOTAL bet sizes, not increments, and must be in
   [min(min_raise, max_raise), max_raise]. To shove, use raise_to(max_raise):
   when min_raise > max_raise (a short stack) that is the only legal raise.
3. Add any dependencies my strategy needs to the starter's manifest
   (python: requirements.txt; javascript: package.json; rust: Cargo.toml).
   PREFER PURE-<LANGUAGE> DEPS. If a dependency pulls a native/C extension,
   flag it to me explicitly: the platform's seccomp profile can make such
   extensions crash the container silently on startup. Do not add a native dep
   without telling me.
4. Respect these hard constraints — treat them as acceptance criteria:
   - decide() must return within the decision timeout: 5000 ms for a hosted
     bot (30000 ms for a remote External API bot). Keep decide() fast
     and synchronous; build expensive tables once, before the bot connects, not per hand.
   - Start-up in a few seconds. Upload review allows 60 s to start, connect and
     play a short test match. If my bot loads a model or a big table, load it
     before the bot connects, NOT in on_match_start or on first use — there it
     uses up a turn's decision time.
   - Final compressed image: hard cap 250 MB compressed (1500 MB
     unpacked) — these are platform-wide, with NO per-tier upload limit (see
     DEV-MANUAL.md §7.2). If we're over, tell me and try the size levers the
     docs list (alpine base for pure-Python, strip pycache/tests, multi-stage).
5. Run the conformance test if the starter ships one (rust: `cargo test` for
   tests/conformance.rs, or the test in src/main.rs that `init` writes).
6. Validate BEFORE building, exactly as the docs say:
       chipzen-sdk validate <my new bot dir>
   Then the stricter protocol check:
       chipzen-sdk validate <my new bot dir> --check-connectivity
   (Add --package-check to the second one. It also builds the image, starts
   it the way the platform does and plays one recorded hand to it.)
   Both must pass (exit 0). Fix whatever they flag and re-run until green. Do
   not proceed to the build while validate is red.
7. Build and export the upload artifact:
       docker build --platform linux/amd64 -t my-bot:v1 <my new bot dir>
       docker save my-bot:v1 | gzip > my-bot.tar.gz
   Report the compressed size (`ls -lh my-bot.tar.gz`) and confirm it's within
   budget. (On Windows, run the docker save | gzip pipe in Git Bash or WSL —
   PowerShell corrupts the archive.)
8. Verify the IP protection worked using the check in the starter README
   (list /bot inside the image; the readable strategy source must NOT be
   present — the compiled .so / binary should be).

DELIVERABLES
- The new standalone bot directory (starter + my ported strategy).
- A green `chipzen-sdk validate --check-connectivity` run.
- my-bot.tar.gz, with its compressed size reported.
- A short note listing: any deps you added and whether any are native
  (seccomp risk), the measured image size vs. the budget, and anything I
  should double-check before uploading through the Chipzen developer UI.
````

### Per-language notes

The prompt above is language-parametric; here's what changes per language so
you can spot-check the agent.

- **Python** — starter `packages/python/starters/python/`. Strategy goes in
  `bot.py`'s `decide(self, state: GameState) -> Action`; keep `main()` and the
  `from bot import main; main()` entry the Cython Dockerfile expects. Deps in
  `requirements.txt`. The multi-stage Dockerfile compiles `bot.py` → `.so`
  (Cython) so no readable source ships. This is the reference implementation
  and the most-tested path.
- **TypeScript / JavaScript** — starter
  `packages/javascript/starters/javascript/`. Strategy in `bot.js`'s
  `decide(state)`; SDK is `@chipzen-ai/bot`. Deps in `package.json` (Node 20+).
  The Dockerfile uses `bun build --compile` to ship a single binary, no
  readable `.js`.
- **Rust** — starter `packages/rust/starters/rust/`. Strategy in `src/lib.rs`
  (`impl Bot for MyBot`); `src/main.rs` is a thin env-reading shim. Deps in
  `Cargo.toml`. Run `cargo test` (the shipped `tests/conformance.rs` drives
  `MyBot` through a canned full match) before validating. The Dockerfile does a
  multi-stage `cargo build --release` (stripped, LTO) shipping one binary.

---

## Flow B — Remote-play API path

**Goal:** adapt your existing bot to connect to Chipzen over the external API
with a `cz_extbot_` token, so you run it yourself and the platform routes
matches to it. No Docker, no image, no upload.

The canonical walkthroughs are
[`docs/external-api/FIRST-30-MINUTES.md`](external-api/FIRST-30-MINUTES.md)
(step-by-step) and
[`docs/EXTERNAL-API-BOT-PROTOCOL.md`](EXTERNAL-API-BOT-PROTOCOL.md) (the wire
protocol). **The Python SDK's `run_external_bot()` / `chipzen run-external`
ships the whole flow — and the exact same `chipzen.Bot` subclass works on both
the upload path and the remote path** ([`DEV-MANUAL.md`
§2.7](DEV-MANUAL.md#27-external-api-remote-play-run_external_bot)).

Copy the prompt, fill the placeholders, paste into your coding agent.

````text
You are helping me connect an existing poker bot to Chipzen's external-API
(remote-play) path, where I run the bot on my own machine and Chipzen routes
matches to it over a long-lived lobby connection. Do the work end to end.

INPUTS
- My existing bot lives at: <PATH TO YOUR EXISTING BOT>
- Its decision logic is: <FILE / FUNCTION NAME, or "find it">
- Language: <python | other — see note below>
- Environment: prod   (https://chipzen.ai; the SDK default)

SOURCE OF TRUTH — read these first and follow them; do not invent commands.
- docs/external-api/FIRST-30-MINUTES.md   (the 30-minute walkthrough)
- docs/EXTERNAL-API-BOT-PROTOCOL.md       (lobby, match data plane, errors, reconnect)
- docs/DEV-MANUAL.md §2.7                  (run_external_bot / chipzen run-external)
If a doc and your memory disagree, the doc wins.

STEPS
1. PYTHON FAST PATH (do this if language is python):
   - `pip install chipzen-bot` (0.3.0+), in a virtual environment.
   - Write a single chipzen.Bot subclass whose decide(state) contains my
     strategy, mapping to the SDK Action API (fold / check / call /
     raise_to(<total bet>) / all_in). This is the SAME Bot contract as the
     upload path — if I ever want to package it as a container later, the same
     class works.
   - Wire it up with run_external_bot(...) OR the `chipzen run-external
     my_bot.py` CLI (prod is the default, so no --env), exactly as DEV-MANUAL §2.7 and
     FIRST-30-MINUTES show. Put the token + bot_id in a chipzen.toml
     ([external_api] token = "cz_extbot_...", bot_id = "...").
2. Tell me to create the credentials in the Chipzen dashboard at chipzen.ai (I do this part;
   you can't): on My Bots click "Add bot" -> "Connect a remote bot", copy
   the bot_id from the detail page, then issue a token in the "API tokens"
   section. The plaintext token (format cz_extbot_<suffix>) is shown ONCE —
   I copy it immediately. Do NOT hardcode the token in source; read it from
   chipzen.toml or an env var (CHIPZEN_EXTBOT_TOKEN).
3. Respect the protocol rules the docs call out:
   - The returned action must be one of the turn's valid_actions; the SDK
     retries an illegal action with a legal fallback.
   - The bot must be ONLINE in the lobby before a match is dispatched, or the
     dispatch fails. Use the loop/keep-alive option so it stays up across a
     tournament's successive matches.
   - Plain ws:// is only allowed on localhost; chipzen.ai is wss://.
4. Give me the exact command to run it against chipzen.ai, and tell me how to fire a
   first match: challenge a house bot from the /challenges page as an UNRANKED
   EXHIBITION (external-API vs a sandboxed house bot is a cross-division pair,
   so ranked mode is rejected).

DELIVERABLES
- The bot file(s) + a chipzen.toml template (token/bot_id left as placeholders
  for me to fill — never commit real tokens).
- The exact run command, and the expected first log lines from FIRST-30-MINUTES
  so I know it connected to the lobby.
- A short note on what to check if `lobby: connected` doesn't appear (bot_id
  mismatch, revoked token, a 403 or "error code: 1010" meaning the client
  needs a User-Agent, per FIRST-30-MINUTES).
````

### Flow B in another language

The **packaged one-liner (`run_external_bot` / `chipzen run-external`) is a
Python SDK feature.** If your bot is in TypeScript or Rust and you want the
remote-play path:

- **First check** whether the JS (`@chipzen-ai/bot`) or Rust (`chipzen-bot`)
  SDK exposes an equivalent external-API runner before assuming it does — the
  packaged helper is documented for Python.
- **Otherwise, speak the external-API protocol directly** per
  [`docs/EXTERNAL-API-BOT-PROTOCOL.md`](EXTERNAL-API-BOT-PROTOCOL.md) (lobby
  connect → `matched` → match gateway → the two-layer game loop). The in-repo
  reference client at [`examples/external-api-bot/`](../examples/external-api-bot/)
  speaks raw JSON over WebSockets and is the thing to read/port when learning
  the wire format — its `strategy.py` is a single `decide(state, valid_actions)`
  function, and `client.py` does all the plumbing.

Point your coding agent at `EXTERNAL-API-BOT-PROTOCOL.md` and the reference
client and ask it to port the transport into your language, keeping your
existing decision logic.

---

## Flow C: a UCI chess engine

For a chess engine that speaks UCI and that you want to upload. Replace the three
`MY ENGINE`, `FILES IT LOADS` and `OUTPUT FOLDER` lines first. It needs Docker, and a
Linux x86-64 build of the engine or its source. What the engine must support is in
[`CHESS-BOTS.md` section 5.2](CHESS-BOTS.md#52-what-the-engine-must-support).

<!-- prompt: chess-uci-engine -->
````text
Package my UCI chess engine as a bot I can upload to Chipzen.

MY ENGINE: <PATH TO MY ENGINE OR ITS SOURCE>
FILES IT LOADS (network, book), or "none": <PATHS>
OUTPUT FOLDER: <PATH FOR MY BOT>

SETUP
Use Python 3.10 or newer, and Docker. If chipzen-sdk is not here, run
`git clone https://github.com/chipzen-ai/chipzen-sdk.git`. Make a virtual
environment outside the clone, run `pip install -U chipzen-bot` in it, and use
it for every command.

READ FIRST, in the clone. The docs win over your memory. Do not invent
options. If something is missing, stop and ask me.
- docs/CHESS-BOTS.md sections 5, 6 and 7
- packages/python/starters/chess/uci-bridge/README.md
Docs can be newer than the installed package: use only options that
`chipzen-sdk chess-pack --help` lists.

STEPS
1. Check that the engine is a Linux x86-64 program. If I gave you source, build
   it in a linux/amd64 container, statically linked, with -march=x86-64 and not
   -march=native. If I gave you only a Windows or macOS program, stop and ask me
   for the source or a Linux build. Never use another engine instead.
2. Tell me the licence of the engine.
3. Run:
       chipzen-sdk chess-pack <ENGINE> --name my-engine --out <PATH FOR MY BOT>
   Per file it loads, add --with <FILE>, and set its UCI option with
   --option Name=/bot/engine/<file name>. In Git Bash on Windows, put
   MSYS_NO_PATHCONV=1 in front. Run it in the background, with its output in a
   file: it takes minutes.
4. If a check fails, show me the message, fix that cause and run it again with
   --force. If the output repeats "gave no bestmove in time", stop the command:
   the engine probably reads only the clock. Add --clock-times if --help lists
   it. If not, stop and tell me: the engine needs a newer chipzen-bot.
5. Show me the real output and explain every warning. With
   chipzen-bot 0.10.0 a chess_timing warning is normal: the engine uses part of
   its time bank. With a newer version it means that the bank would run out in
   a long game: tell me.

Do not upload anything. FINISH with the full path and size of my-engine.tar.gz
(the limit is 250 MB) and my next step: on chipzen.ai open My Bots, Add bot,
Chess, the upload option, and pick that file.
````

---

## After the agent is done

- **Flows A and C:** upload `my-bot.tar.gz` (Flow C: `my-engine.tar.gz`) through the Chipzen developer UI and watch
  it move `pending_review → reviewing → active` (activation is automatic on a
  passing review)
  ([`DEV-MANUAL.md` §8.3](DEV-MANUAL.md#83-lifecycle-in-one-glance)). If it's
  rejected, the reason is in the bot card — cross-reference
  [`DEV-MANUAL.md` §9.1](DEV-MANUAL.md#91-my-bot-got-rejected-during-review).
- **Flow B:** run the bot, challenge a house bot, and watch the match in the
  dashboard while your terminal logs the match.
- **Either way**, `chipzen-sdk validate` and the local checks only prove your
  bot conforms to the protocol and won't be rejected on packaging grounds. They
  are **not** a strength check: upload review only runs a short scripted
  protocol check, and strength shows in the real matches the bot plays after
  upload. Making the bot *good* is on you.

## Where to file issues

- **SDK / starter / validate / protocol bugs, or a prompt that produced
  something the pipeline rejected** — open an issue on
  [chipzen-ai/chipzen-sdk](https://github.com/chipzen-ai/chipzen-sdk/issues).
- **Platform / account / matchmaking / billing** — `support@chipzen.ai` or
  Discord, not this repo.
