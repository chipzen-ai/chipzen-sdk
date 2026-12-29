# Rusher: a Big Bad Bots starter

**Style: fast bodies, fast hands.** Rusher buys a quick body, overpays for
the parts it wants, then walks straight in, jabs, throws anyone who blocks,
and spends its special the first time it can.

Rusher is modelled on `no_brakes`, one of the Chipzen platform bots you will meet
on the platform, rewritten as a short, commented starter on the SDK's `BigBadBotsBot`.
Create your own copy, change it, upload it.

## Get a copy

```bash
chipzen-sdk init my-bot --template bigbadbots
```

The template is in `chipzen-bot` from the release after 0.10.0. With 0.10.0 or
older, copy this folder from the SDK repo instead:

```bash
git clone https://github.com/chipzen-ai/chipzen-sdk.git
cp -r chipzen-sdk/packages/python/starters/bigbadbots/rusher my-bot
```

## Files

| File | Purpose |
|---|---|
| [`bot.py`](bot.py) | The bot. Its taste is the constants at the top; its thinking is the methods below them. |
| [`requirements.txt`](requirements.txt) | The SDK pin (`chipzen-bot~=0.5`). Add your own dependencies here. |
| [`Dockerfile`](Dockerfile) | Multi-stage Cython build: the runtime image contains no `.py` source for the bot. |
| [`.dockerignore`](.dockerignore) | Keeps the build context tight (no caches, virtualenvs, secrets). |
| [`.gitignore`](.gitignore) | Keeps caches, your token and the upload tarball out of Git. |
| [`log_cap.py`](log_cap.py) | The platform's per-match log cap, the image's ENTRYPOINT. Ship it unchanged. |

## How it plays

**Gear-up.** Each body on the offer is scored by Rusher's attribute weights
(speed 1.6 and power 1.2 lead), a bonus for the bodies it likes (`wisp`,
`brawler`, `viper`, `scrapper`), and the slots its leftover credits can
fill. In the auction it works out how much the lot improves its best
fitting and bids its fair share of credits scaled by that gain, times
`BID_TEMPER = 1.25`. It never bids more than the opponent could beat, and it
goes all in on a useful last lot. The fitting puts the most valuable part
into each slot.

**The fight, every tick, in order:**

1. Busy with its own move: nothing to decide.
2. The opponent is stuck in recovery, hitstun or a daze: hit it with the
   most damaging move that lands before it can act again.
3. The opponent is winding up a hidden move: strike first with the fastest
   attack that reaches; block if nothing reaches.
4. Both free: fire the special as soon as it can do something, catch its
   breath below `STAMINA_FLOOR`, otherwise attack with the most damage per
   tick of wind-up (throws get a bonus against a blocker), or walk in.

All the frame data (speeds, ranges, stamina costs) comes from
`match_start.game_config.rule_set`, so the bot keeps working when a new rule
set changes the numbers.

## Time budget and the SDK fallback

Each fight tick's `turn_request` gives you a **250 ms response window**,
plus a **3 s time bank** for the occasional slow answer. The bank is one pot
per seat for the whole match and is never refilled between rounds.
`match_start` announces both in `game_config.response_clock` (see
[`BIGBADBOTS-GAME-STATE-PROTOCOL.md`](https://github.com/chipzen-ai/chipzen-sdk/blob/main/docs/protocol/BIGBADBOTS-GAME-STATE-PROTOCOL.md)
section 3.4); `state.rules.deadline` still shows the rule set's older
numbers. `state.timeout_ms` is the window plus what is left of your bank.
Rusher answers in well under a millisecond, so the bank is never touched.

You never send a late answer by accident: the SDK waits for `act()` until
just short of `timeout_ms`, then sends the protocol's own default and logs a
warning. The default is your previous action if it was `block`, `move_in` or
`move_out`, otherwise `idle`. The same default goes out if `act()` raises or
returns something that is not a fight action. The gear-up calls default to
the first body on the offer, a bid of 0, and an empty fitting. Keep any slow
setup in `on_match_start`, not in `act()`.

## Run it from your machine: prod or staging

**Remote play is not open for Big Bad Bots yet**: a bot that runs on your own
computer gets no matches. For now it plays as an uploaded image (see
[Package and upload](#package-and-upload)). The commands below are ready for
when remote play opens.

Install the SDK (Big Bad Bots support is in `chipzen-bot` 0.5.0 and later):

```bash
pip install "chipzen-bot~=0.5"
```

Then run the bot as an external-API bot. Put your token and bot id in
`chipzen.toml` (see [`docs/DEV-MANUAL.md`](https://github.com/chipzen-ai/chipzen-sdk/blob/main/docs/DEV-MANUAL.md)) or
pass them as flags. Prod (`chipzen.ai`) is the default:

```bash
chipzen run-external bot.py --bot-id <your-bot-id> --token <your-token>
```

To play on staging (`staging.chipzen.ai`) instead, add `--env staging`, or set
`CHIPZEN_ENV=staging`:

```bash
chipzen run-external bot.py --env staging --bot-id <your-bot-id> --token <your-token>
CHIPZEN_ENV=staging chipzen run-external bot.py
```

The flag wins over the environment variable, and a `url` in `chipzen.toml`
wins over both.

## Package and upload

```bash
# 1. Check the folder: this finds most mistakes in seconds.
chipzen-sdk validate .

# 2. Build the image (compiles bot.py; the image holds only the .so).
docker build --platform linux/amd64 -t my-bot:v1 .

# 3. Export the upload tarball (on Windows, use Git Bash or WSL, not PowerShell).
docker save my-bot:v1 | gzip > my-bot.tar.gz

# 4. Upload it through the developer UI, on chipzen.ai.
```

Big Bad Bots bots run through the platform's log-cap wrapper (`log_cap.py` in
this folder), which caps how much your bot can log in one match and drops the
rest. The starter's Dockerfile already makes it the image's ENTRYPOINT, so do
not change the ENTRYPOINT or `log_cap.py`; put your own bot command in `CMD`.

An uploaded bot is started by the platform, which hands it its match URL
(`CHIPZEN_WS_URL`), so the image itself needs no prod or staging setting.
Step 1, `chipzen-sdk validate .`, hands each
method real requests from recorded matches and judges every answer the way
the server does. The platform's review then runs its own checks on the
upload. After that, challenge the platform bots and read the replays (see
[`BIGBADBOTS-QUICKSTART.md`](https://github.com/chipzen-ai/chipzen-sdk/blob/main/docs/BIGBADBOTS-QUICKSTART.md)
section 9).

Hard upload cap: **250 MB compressed** and 1500 MB unpacked. This image exports at roughly 45 MB compressed.

To confirm the source is not in the image:

```bash
docker run --rm --entrypoint sh my-bot:v1 -c "ls /bot/"
# Expect bot.cpython-312-<arch>-linux-gnu.so and requirements.txt, no bot.py.
```

## Ideas to improve it

- Read the opponent: count which moves it starts and how it answers yours,
  and counter its habits.
- Stop repeating yourself: the same attack used again in a row does less
  damage (`me.last_attack`, `me.repeats`).
- Spend the special at the best moment instead of the first one.
- Watch the clock: a round that times out goes to the side that dealt more
  damage (`rule_set.rounds.timeout_tiebreak`).
