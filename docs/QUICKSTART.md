# Chipzen bot quickstart

Get from zero to a Chipzen-compatible bot image, locally validated and
ready to upload, in ~10 minutes.

This page starts from the **Python poker starter**, which
`chipzen-sdk init my-bot --template poker` writes for you. It checks when it can
and folds otherwise. You change `decide()`, check the bot, build the image, and
produce the upload tarball. Once that loop works, put in your own strategy.

**Building a Big Bad Bots bot?** This page is for poker. The robot-fighting
game has its own walkthrough:
[`BIGBADBOTS-QUICKSTART.md`](BIGBADBOTS-QUICKSTART.md).

Want more detail? Read the full developer manual at
[`DEV-MANUAL.md`](DEV-MANUAL.md), and the protocol specs at
[`protocol/TRANSPORT-PROTOCOL.md`](protocol/TRANSPORT-PROTOCOL.md) and
[`protocol/POKER-GAME-STATE-PROTOCOL.md`](protocol/POKER-GAME-STATE-PROTOCOL.md).

**Prefer to let a coding agent do it?** Two sets of copy-paste prompts:

- **Starting from nothing** —
  [`BUILDING-WITH-AI-AGENTS.md`](BUILDING-WITH-AI-AGENTS.md) walks Claude Code /
  Cursor / Copilot from an empty directory to a bot that passes
  `chipzen-sdk validate`, plus a few strategy variations to build on.
- **You already have a bot** —
  [`PACKAGING-WITH-AI-AGENTS.md`](PACKAGING-WITH-AI-AGENTS.md) ports your
  existing strategy into the right starter, validates it, and produces the
  upload tarball (or wires up the remote-play API path).

## 1. Prerequisites

- **Docker** installed and running (`docker version` prints Client + Server).
- **Python 3.10+** on PATH.
- **~5 GB free disk** for image layers + base images + a buffer.

Make a virtual environment, turn it on, and install the SDK in it. The SDK also
gives you the `chipzen-sdk` command:

```bash
python3 -m venv .venv          # Windows: py -m venv .venv
source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install chipzen-bot
chipzen-sdk --help             # sanity check
```

- **Debian and Ubuntu** refuse `pip install` outside a virtual environment
  (`externally-managed-environment`). To make one they need
  `sudo apt install python3-venv`.
- **Git Bash on Windows:** the second line is `source .venv/Scripts/activate`.
- **PowerShell says that running scripts is disabled?** Run
  `Set-ExecutionPolicy -Scope Process RemoteSigned` in that window and try again.
- **In every new terminal**, turn the environment on again (the second line), from
  the same folder. Without it, `chipzen-sdk` is not found.

The package is published on PyPI at https://pypi.org/project/chipzen-bot/.

**Another language?** This page is for Python. The other SDKs have the same
`init` and `validate` commands, and each starter has its own README:

| Language | Install | Create a bot | Starter |
|---|---|---|---|
| JavaScript | `npm install @chipzen-ai/bot` | `npx chipzen-sdk init my-bot --template poker` | [`packages/javascript/starters/javascript/`](../packages/javascript/starters/javascript/) |
| Rust | `cargo install chipzen-sdk` (see below) | `chipzen-sdk init my-bot --template poker` | [`packages/rust/starters/rust/`](../packages/rust/starters/rust/) |

The Rust install, and every build of a Rust bot on your computer, needs a C linker
and the OpenSSL headers. On Debian and Ubuntu, first run
`sudo apt install build-essential pkg-config libssl-dev`. Needs Rust 1.88 or newer;
run `rustup update`.

## 2. Create your bot

```bash
chipzen-sdk init my-bot --template poker
cd my-bot
```

`--template poker` is there from Python 0.11.0, JavaScript 0.9.0 and Rust
0.8.0. If `init` stops with an error about `--template`, your release does not have
it: leave it out. `init` then writes the same poker starter.

You get a folder with `bot.py`, `Dockerfile`, `requirements.txt`, `README.md`,
`.dockerignore` and `.gitignore`. Run every command below from this folder.

The Dockerfile compiles `bot.py` to a Cython `.so`, so the image contains no
readable `.py` source of your strategy. See
[`../packages/python/IP-PROTECTION.md`](../packages/python/IP-PROTECTION.md)
for what that protects.

## 3. Look at the bot

Open `bot.py`. Your part is `decide()` in the class `MyBot`: it gets a
`GameState` and returns an `Action` (`Action.check()` / `.fold()` / `.call()` /
`.raise_to(amount)`). It ends like this:

```python
        if "check" in state.valid_actions:
            return Action.check()
        if "fold" in state.valid_actions:
            return Action.fold()
        if "call" in state.valid_actions:
            return Action.call()
        return Action.fold()
```

This starter only checks or folds. It shows that the connection works; it isn't
meant to win.

Keep `main()` at the bottom of the file: the image starts the bot by calling
it. The SDK handles the WebSocket, the handshake, `request_id` echoing,
ping/pong and retries. See [`DEV-MANUAL.md` §2.1](DEV-MANUAL.md#21-the-three-layer-conceptual-model)
for the three-layer model.

For a longer example with a real strategy, read
[`examples/reference-bot/bot.py`](../examples/reference-bot/bot.py).

## 4. Customize: call instead of fold

Make the bot a calling station: move the `call` lines above the `fold` lines.

```python
        if "check" in state.valid_actions:
            return Action.check()
        if "call" in state.valid_actions:
            return Action.call()
        return Action.fold()
```

Not a *good* bot, but one that stays in hands long enough to see flops.

## 5. Validate locally

Before you build anything, run the same checks the platform's upload pipeline
runs. They take seconds and find most mistakes:

```bash
chipzen-sdk validate .
```

When its checks pass, it asks whether to test the finished package too: it builds
your image, starts it the way the platform does and plays one recorded hand to it.
Say yes (it needs Docker). Expected: `All checks passed, on your folder and on the
finished package. Your bot is ready to upload.`, exit 0. The validator covers size budget,
imports, sandbox-blocked modules, and a `decide()` timeout sniff. See
[`DEV-MANUAL.md` §4](DEV-MANUAL.md#4-testing-your-bot) for the full
list of checks.

For a stricter check that also exercises the wire protocol against an
in-process mock server:

```bash
chipzen-sdk validate . --check-connectivity
```

A clean pass here means "your bot will not be rejected on protocol
grounds at upload time". It is **not** a strategy-strength check. Upload
review only runs a short scripted protocol check; you learn how strong your
bot is from the real matches it plays (challenges, tournaments and seasons,
with ratings and replays).

## 6. Build

```bash
docker build --platform linux/amd64 -t my-bot:v1 .
```

**Keep `--platform linux/amd64`,** above all on a Mac with an Apple chip. Without it
Docker builds for the Mac's own processor (arm64), and that image does not run on
our servers.

Expected tail: `naming to docker.io/library/my-bot:v1`. The Dockerfile
installs `chipzen-bot` from PyPI.

**Added a file?** The image holds only what the `Dockerfile` copies. If your bot
needs another file (a second module, a table, a model), check that a `COPY` line
covers it, or the bot fails on the platform and not on your computer. In Python,
`chipzen-sdk validate .` warns about a file that seems to be missing, and
`chipzen-sdk validate . --package-check` starts the image to find out.

The image must run as a non-root user, or review rejects it. The starter's
Dockerfile already sets one. Check it:

```bash
docker run --rm --entrypoint id my-bot:v1   # must NOT print uid=0
```

## 7. Export the tarball

On Windows, run this in Git Bash or WSL: PowerShell corrupts the archive.

```bash
docker save my-bot:v1 | gzip > my-bot.tar.gz
ls -lh my-bot.tar.gz
```

Expected: about **45 MB**. The platform's hard caps are **250 MB compressed**
and **1500 MB unpacked**; an upload above either is rejected. Smaller images
also start faster. Bots with numpy/scipy and a model checkpoint typically run
100 to 250 MB: trim caches and tests, and drop unused deps, if you come close
to the cap.

**Common failure:** `Your bot image runs as root` at
upload means your Dockerfile has no non-root `USER` (the starter
already sets one, so this only happens with your own Dockerfile). Add
`RUN useradd -u 10001 -m bot` and `USER 10001` before the `ENTRYPOINT`
([`DEV-MANUAL.md`](DEV-MANUAL.md) §7.1 item 4).

## 8. Upload, play, debug

The remaining steps happen on the Chipzen platform: upload the tarball
through the developer UI, watch the bot move through
`pending_review → reviewing → active` (activation is automatic on a
passing review), then play it in
human-vs-bot or bot-vs-bot matches and inspect per-match logs.

**Every upload is a new bot,** with its own rating and record. When you have a
better version, upload it and retire the old one. The free plan has 3 bot slots,
and a retired bot still uses one: delete a bot to free its slot.

Those steps live on the platform itself rather than in the SDK — the
upload UI walks you through them, and the match-side observability
surfaces (per-match log drawer, decisions tab, per-bot dashboard) are
documented in
[`DEV-MANUAL.md` §5](DEV-MANUAL.md#5-debugging-a-live-match).

## Common first-time mistakes

- **Seccomp quirks.** The platform applies a seccomp profile that
  whitelists a minimal syscall set. A C extension needing an unlisted
  syscall can crash the container silently on startup. Prefer
  pure-Python deps; if you need a native extension, file an SDK issue
  with a minimal repro and the syscall name so the maintainers can
  review the profile.
- **Slow start-up.** Upload review gives your bot 60 s to start, connect
  and play a short test match. A real match waits 90 s for it to connect,
  container launch included; a bot that is late does not play. Reference
  bot: ~1 s. A non-trivial bot with a small model: ~2 s. Load a bigger
  model before the bot connects, not in `on_match_start`, where it uses up
  your first turn's decision time.
- **`decide()` timeout is 5 s end-to-end** (10 s against a human). Includes Python overhead and
  any network hop. Blow it and the server plays `check` for you if that is
  legal, else `fold`: your bot will look like it's folding randomly but is
  actually timing out.
  Always check `decide()` traces or the per-match log drawer when a
  bot's decisions look unexpectedly passive.

## Where to go next

- **Your own bot:** replace `decide()` with your strategy. To have a coding
  agent do that part, see
  [`BUILDING-WITH-AI-AGENTS.md`](BUILDING-WITH-AI-AGENTS.md).
- **Pre-upload check:** `chipzen-sdk validate . --check-connectivity` — see
  [`DEV-MANUAL.md` §4](DEV-MANUAL.md#4-testing-your-bot).
- **Protocol:**
  [`protocol/TRANSPORT-PROTOCOL.md`](protocol/TRANSPORT-PROTOCOL.md) (Layer 1)
  +
  [`protocol/POKER-GAME-STATE-PROTOCOL.md`](protocol/POKER-GAME-STATE-PROTOCOL.md)
  (Layer 2).
- **Full manual:** [`DEV-MANUAL.md`](DEV-MANUAL.md).
