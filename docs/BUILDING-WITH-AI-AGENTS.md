# Building your first bot with an AI coding tool

Copy-paste prompts that produce a working Chipzen bot from nothing. There is one
for each of these:

| Bot | How it plays | Needs Docker |
|---|---|---|
| [Poker](#prompt-1-a-first-bot-that-plays) | You upload it | Yes |
| [Poker](#prompt-2-a-poker-bot-on-your-own-machine) | It runs on your own machine | No |
| [Chess](#prompt-3-a-first-chess-bot) | You upload it | Yes |
| [Fog of War](#prompt-4-a-first-fog-of-war-bot) | You upload it | Yes |
| [Big Bad Bots](#prompt-5-a-first-big-bad-bots-bot) | You upload it | Yes |

If you already have a poker bot and want it packaged for upload or wired to the
remote-play API, or have a UCI chess engine to upload, you want the other document:
[`PACKAGING-WITH-AI-AGENTS.md`](PACKAGING-WITH-AI-AGENTS.md). This one is for
starting from an empty directory.

For **Big Bad Bots** there are also AGENTS.md-style build guides:
[`packages/python/starters/bigbadbots/AGENTS.md`](../packages/python/starters/bigbadbots/AGENTS.md)
(Python),
[`packages/javascript/starters/bigbadbots/AGENTS.md`](../packages/javascript/starters/bigbadbots/AGENTS.md)
(JavaScript) or
[`packages/rust/starters/bigbadbots/AGENTS.md`](../packages/rust/starters/bigbadbots/AGENTS.md)
(Rust). [`BIGBADBOTS-QUICKSTART.md`](BIGBADBOTS-QUICKSTART.md) is the walkthrough.

Every prompt here follows the same shape: point the tool at files that exist in
this repo, tell it what to build, and end on a check the tool has to run rather
than a claim it can make. The check is the part that matters. A coding tool will
confidently produce a `decide()` that returns an action the server never offered,
and you will only find out when your bot folds every hand.

<!-- Each "prompt: <name>" comment names the prompt right below it. Other places take the text from here by that name, so the names must stay. -->

## Contents

- [Before you paste anything](#before-you-paste-anything)
- [Prompt 1: a first bot that plays](#prompt-1-a-first-bot-that-plays)
- [Strategy variations](#strategy-variations)
  - [A: tight-aggressive heads-up](#a-tight-aggressive-heads-up)
  - [B: pot-odds caller](#b-pot-odds-caller)
  - [C: position-aware opener](#c-position-aware-opener)
- [Prompt 2: a poker bot on your own machine](#prompt-2-a-poker-bot-on-your-own-machine)
- [Prompt 3: a first chess bot](#prompt-3-a-first-chess-bot)
- [Prompt 4: a first Fog of War bot](#prompt-4-a-first-fog-of-war-bot)
- [Prompt 5: a first Big Bad Bots bot](#prompt-5-a-first-big-bad-bots-bot)
- [Notes per tool](#notes-per-tool)
- [Checking what came back](#checking-what-came-back)
- [Ways these prompts go wrong](#ways-these-prompts-go-wrong)

## Before you paste anything

Prompt 1 and the strategy variations expect you to have done steps 1 and 2.
Prompts 2 to 5 tell the tool to do both itself.

**1. Clone the repo so the tool can read it.**

```bash
git clone https://github.com/chipzen-ai/chipzen-sdk.git
cd chipzen-sdk
```

The prompts reference repo paths directly. A tool that cannot open those paths
will fall back on whatever it remembers about poker APIs in general, which is
how you get a bot calling methods that do not exist.

**2. Install the SDK and the CLI** in a virtual environment (Debian and Ubuntu need
`sudo apt install python3-venv` for that; more in
[`QUICKSTART.md` §1](QUICKSTART.md#1-prerequisites)).

```bash
python3 -m venv .venv          # Windows: py -m venv .venv
source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install chipzen-bot        # Python 3.10+
chipzen-sdk --help
```

`chipzen-sdk validate` is the go/no-go gate at the end of every prompt. It runs
the same checks the upload pipeline runs, so a green validate means the pipeline
will accept your bot. It says nothing about whether the bot plays well.

**3. Know which files are worth putting in context.**

Adding the whole repo wastes context and buries the parts that matter. These are
the files the poker prompts actually depend on (prompts 2 to 5 name their own):

| File | Why the tool needs it |
|---|---|
| [`docs/QUICKSTART.md`](QUICKSTART.md) | The build, validate, export loop, and the common first-time mistakes |
| [`packages/python/starters/python/bot.py`](../packages/python/starters/python/bot.py) | The scaffold to copy. Ships a `table_position()` helper and a `main()` the Dockerfile expects |
| [`examples/reference-bot/bot.py`](../examples/reference-bot/bot.py) | A worked bot with real branching: preflop buckets, made-hand classes, opponent-aggression tracking |
| [`docs/DEV-MANUAL.md`](DEV-MANUAL.md) sections 2, 4, 6 | SDK surface, the local test harness, the decision-timeout budget |
| [`docs/protocol/POKER-GAME-STATE-PROTOCOL.md`](protocol/POKER-GAME-STATE-PROTOCOL.md) | Layer 2. What is in a `GameState` and what the fields mean |
| [`docs/protocol/TRANSPORT-PROTOCOL.md`](protocol/TRANSPORT-PROTOCOL.md) | Layer 1. Only needed if the tool starts hand-rolling WebSocket code, which it should not |
| [`docs/COMMON-PITFALLS.md`](COMMON-PITFALLS.md) | The mistakes that pass validate and lose matches |

For JavaScript or Rust, swap the starter path for
[`packages/javascript/starters/javascript/`](../packages/javascript/starters/javascript/)
or [`packages/rust/starters/rust/`](../packages/rust/starters/rust/), and see
[`docs/PORTING-BETWEEN-SDKS.md`](PORTING-BETWEEN-SDKS.md) for how the same bot
translates across the three.

## Prompt 1: a first bot that plays

For a first poker bot that you upload, start here. This produces a bot that is not
good but is correct: it never returns an illegal action, it stays in hands long
enough to see flops, and it passes validate. Get this green before asking for
strategy. Replace `<PATH FOR MY BOT>` first. It needs Docker.

<!-- prompt: poker-first-bot -->
````text
Build me a working Chipzen poker bot from the SDK starter.

READ THESE FIRST, and follow them over anything you remember about poker APIs.
If a doc and your memory disagree, the doc wins. Do not invent methods, fields
or CLI flags; if something you expect is missing, tell me instead of guessing.
- docs/QUICKSTART.md
- packages/python/starters/python/bot.py     (the scaffold you are copying)
- examples/reference-bot/bot.py              (a worked bot with real branching)
- docs/DEV-MANUAL.md sections 2 and 4        (SDK surface, local test harness)
- docs/protocol/POKER-GAME-STATE-PROTOCOL.md (what is in a GameState)

STEPS
1. Copy packages/python/starters/python/ to a new directory OUTSIDE this repo,
   at <PATH FOR MY BOT>. Keep the Dockerfile, .dockerignore and requirements.txt
   exactly as they are. Keep bot.py's main() and the `from bot import main`
   entry point the Dockerfile calls. You are replacing decide(), nothing else.
2. Write decide(self, state: GameState) -> Action with this behaviour:
   - Check when checking is free.
   - Call when the amount to call is at most 10% of my stack.
   - Otherwise fold.
   This is deliberately simple. I want a correct bot before a clever one.
3. Obey these rules, which are the ones that actually break bots:
   - The action you return MUST be in state.valid_actions. Read that list every
     time; never assume "fold" or "check" is available.
   - Action.raise_to(n) takes a TOTAL bet size, not an increment, and n must be
     within [min(state.min_raise, state.max_raise), state.max_raise]. Raise
     only when "raise" is in state.valid_actions. min_raise is not capped by
     the stack: when it is above max_raise (state.is_all_in_only_raise), the
     only legal raise is the all-in, Action.raise_to(state.max_raise).
   - decide() must be fast and synchronous. The end-to-end budget is 5000 ms
     for a hosted bot (30000 ms for a remote External API bot).
   - Keep start-up to a few seconds. Upload review allows 60 s to start, connect
     and play a short test match. If you need a table or a model, load it before
     the bot connects: work in on_match_start uses up the first turn's time.
4. Write a local test that drives decide() through the situations it branches
   on, constructing GameState directly. Cover at minimum: a free check, a cheap
   call, an expensive fold, and a turn where "check" is absent from
   valid_actions. Follow the harness described in DEV-MANUAL.md section 4.
5. Run the gate, in this order, and fix whatever it reports until both are green:
       chipzen-sdk validate <PATH FOR MY BOT>
       chipzen-sdk validate <PATH FOR MY BOT> --check-connectivity --package-check
   Do not tell me it is done while either is red. Show me the actual output.
6. When both runs in step 5 are green, make the upload file. Docker must be
   running; if it is not, stop and tell me. In <PATH FOR MY BOT> (on Windows in
   Git Bash or WSL: PowerShell corrupts the file):
       docker build --platform linux/amd64 -t my-bot:v1 .
       docker run --rm --entrypoint id my-bot:v1
       docker save my-bot:v1 | gzip > my-bot.tar.gz
       gzip -t my-bot.tar.gz && ls -lh my-bot.tar.gz
   The second command must not print uid=0. The file must be under 250 MB. Show
   me the real output. If a command fails, show me the error and fix the cause.
   Stop there: do not upload, and do not ask me for a password or a token.

DELIVERABLES
- The bot directory, with decide() replaced and everything else intact.
- The test file, and the output of running it.
- The output of both validate runs.
- A short note on which state fields you used and which you ignored.
- The full path and size of my-bot.tar.gz, and my next step: on chipzen.ai open
  My Bots, Add bot, the poker tab, the upload option, and pick that file.
````

The `--check-connectivity` run is the one worth waiting for. The static checks
only read your file; this one drives your bot through a canned protocol exchange
against an in-process mock WebSocket (handshake, a full hand, multi-turn
`request_id` echo, `match_end`). It catches a `decide()` that works on the states
you imagined and crashes on the ones the protocol actually sends.

## Strategy variations

These are for poker. Run them **after** Prompt 1 is green. Each one replaces `decide()` in a bot that
already works, so if validate goes red you know the strategy change caused it.

They are deliberately narrow. Each expresses one idea clearly enough that you can
read the result and see the idea in it, which is the point: these are examples of
how to say what you want, not strategies worth deploying.

### A: tight-aggressive heads-up

````text
Replace decide() in my working Chipzen bot with a tight-aggressive heads-up
strategy. Keep everything else, including main() and the entry point.

Read examples/reference-bot/bot.py first. Its _preflop_bucket() and
_made_hand_class() helpers are the shape I want; write your own in that style
rather than importing them, since that file is an example and not a library.

BEHAVIOUR
- Preflop: play few hands, and raise rather than call when you play one. Bucket
  hole cards into premium / strong / medium / weak from state.hole_cards. Open
  premium and strong hands with a raise to roughly 3x the minimum raise. Fold
  medium and weak hands to any meaningful bet.
- Postflop: with two pair or better, bet about two thirds of state.pot. With one
  pair, check, and call only bets up to a third of the pot. With nothing, check
  or fold. No bluffs.
- Never bet into aggression you have not accounted for. Track opponent raises
  within the current hand using the on_turn_result hook, reset per hand in
  on_round_start, and check the count before betting for value.

CONSTRAINTS
- Every returned action must be in state.valid_actions.
- Every raise amount must be clamped into
  [min(state.min_raise, state.max_raise), state.max_raise], and you may raise
  only when "raise" is in state.valid_actions. When min_raise > max_raise
  (a short stack), the only legal raise is Action.raise_to(state.max_raise).
- Heads-up means len(state.opponent_stacks) == 1. Do not hardcode that; read the
  table size as len(state.opponent_stacks) + 1 so the bot survives a 6-max seat.

Extend my existing tests to cover: a premium open, a fold to a big preflop
raise, a value bet with two pair, and a fold to postflop pressure with one pair.
Then run chipzen-sdk validate --check-connectivity and show me the output.
````

### B: pot-odds caller

````text
Replace decide() in my working Chipzen bot with a pot-odds strategy. Keep
main() and the entry point.

BEHAVIOUR
- Compute pot odds as state.to_call / (state.pot + state.to_call). Guard against
  a zero denominator.
- Call when the price is good, fold when it is not. Use a threshold I can change
  in one place, as a named constant at the top of the file, not a literal buried
  in a branch.
- Check when checking is free. This bot does not raise at all: it is a baseline
  for whether pot odds alone beat the passive house bots, so leave the raising
  branch out entirely rather than adding a token one.
- Do not use randomness. I want this bot's decisions reproducible so I can
  compare threshold values against each other.

packages/python/src/chipzen/examples/tight_aggressive.py has a pot-odds branch
you can read for the arithmetic, but it mixes in randomness and preflop logic
that I do not want here.

Write tests that pin the threshold behaviour: a call just inside the threshold,
a fold just outside it, and a free check. Then run
chipzen-sdk validate --check-connectivity and show me the output.
````

### C: position-aware opener

````text
Replace decide() in my working Chipzen bot with a position-aware opening
strategy. Keep main() and the entry point.

The starter you copied already ships a table_position() helper in bot.py that
derives position from state.your_seat, state.dealer_seat and the table size.
Read it and use it. Do not write your own.

BEHAVIOUR
- Preflop, open wider in late position than early position. Concretely: raise a
  broad range on the button or cutoff, a narrow one in early position, and
  defend the big blind against small raises.
- Postflop, continuation-bet when you were the preflop aggressor and the board
  is unthreatening. Check otherwise. You will need to remember whether you
  raised preflop, so track it per hand and reset it in on_round_start.
- Derive the table size as len(state.opponent_stacks) + 1 every time. The bot
  must behave sensibly heads-up, where table_position() returns "button_sb" or
  "big_blind", and at a 6-max table without changes.

CONSTRAINTS
- Every returned action must be in state.valid_actions.
- Clamp raises into [min(state.min_raise, state.max_raise), state.max_raise];
  when min_raise > max_raise the only legal raise is the all-in, max_raise.

Write tests that construct GameStates with your_seat and dealer_seat set so each
position branch is exercised, at both 2 and 6 players. Then run
chipzen-sdk validate --check-connectivity and show me the output.
````

## Prompt 2: a poker bot on your own machine

For a poker bot that runs on your computer and connects to Chipzen, with no upload
and no Docker. Replace `<PATH FOR MY BOT>` first. You put the bot's token in its
settings file yourself, and never in the chat.

<!-- prompt: poker-remote -->
````text
Build me a poker bot that runs on my own machine and connects to Chipzen.

SETUP
Use Python 3.11 or newer. If chipzen-sdk is not here, run
`git clone https://github.com/chipzen-ai/chipzen-sdk.git`. Make a virtual
environment outside the clone, run `pip install -U chipzen-bot` in it, and use
it for every command.

READ FIRST, in the clone. The docs win over your memory. Do not invent methods
or options. The docs can be newer than the installed package: if a command's
--help does not list an option, do not use it. If something is missing, stop
and ask me.
- docs/external-api/FIRST-30-MINUTES.md
- docs/DEV-MANUAL.md sections 2.3, 2.4 and 2.7
- docs/COMMON-PITFALLS.md sections 5 and 6

STEPS
1. Run `chipzen-sdk init <PATH FOR MY BOT>`. Change only decide() in bot.py, and
   keep all code in that file:
   - check when "check" is in state.valid_actions;
   - call when state.to_call is at most 10% of state.your_stack;
   - otherwise fold. Every answer must be in state.valid_actions.
   Keep decide() far below 5 seconds.
2. Write test_bot.py: a free check, a cheap call, an expensive fold, and a turn
   without "check". Install pytest in the environment and run it.
3. Run `chipzen-sdk validate <PATH FOR MY BOT> --check-connectivity`. Fix every
   failure and show me the real output.
4. Write chipzen.toml in the bot folder, with these placeholders:
       [external_api]
       token = "PASTE_TOKEN_HERE"
       bot_id = "PASTE_BOT_ID_HERE"
   Check that .gitignore lists chipzen.toml.

THE TOKEN IS MINE. Never ask me to paste it in this chat, never put it in code or
in a command, and do not open chipzen.toml after I fill it in. Do not start
the bot: that connects to Chipzen.

FINISH with what you built, the test and validate output, and my next steps:
1. On chipzen.ai: My Bots, "Add bot", "Connect a remote bot". Copy the bot id and
   the token (shown once) into chipzen.toml myself.
2. In the bot folder, with the environment on:
   `chipzen run-external bot.py --max-matches 1`
3. When it says "lobby: connected", start an unrated challenge against a Chipzen
   bot on chipzen.ai/challenges.
````

## Prompt 3: a first chess bot

For a chess bot that picks its moves by simple rules, ready to upload. Replace
`<PATH FOR MY BOT>` first. It needs Docker. If you already have a UCI engine, use
[the prompt that packages it](PACKAGING-WITH-AI-AGENTS.md#flow-c-a-uci-chess-engine)
instead.

<!-- prompt: chess-first-bot -->
````text
Build me a first chess bot for Chipzen, ready to upload.

SETUP
Use Python 3.10 or newer, and Docker. If chipzen-sdk is not here, run
`git clone https://github.com/chipzen-ai/chipzen-sdk.git`. Make a virtual
environment outside the clone, run `pip install -U chipzen-bot` in it, and use
it for every command.

READ FIRST, in the clone. The docs win over your memory. Do not invent methods
or options. The docs can be newer than the installed package: do not use what
the package does not have. If something is missing, stop and ask me.
- docs/CHESS-BOTS.md sections 1 to 7
- packages/python/starters/chess/legal-mover/bot.py

STEPS
1. Run `chipzen-sdk init <PATH FOR MY BOT> --template chess`. Ignore its
   hint about remote bots: chess is not open for them. Change the strategy in
   bot.py. Keep main(), the class name and the Dockerfile.
2. choose_move(state) returns one move from state.legal_moves, in this order:
   - the most valuable capture (the starter does this);
   - a promotion to a queen;
   - castling;
   - a pawn, knight or bishop move to d4, e4, d5 or e5;
   - any other move that does not take my last move straight back.
   Break ties the same way every time. My colour is state.side, not the seat.
   Answer within the free second. No AI model calls during a game.
3. Write test_bot.py with one test per rule, for both colours. Parse a request
   from the package's fixtures/chess/move.json with
   chipzen.chess.parse_chess_turn_request, and change fen, side, moves and
   legal_moves with dataclasses.replace. Install pytest and run it.
4. Run `chipzen-sdk validate <PATH FOR MY BOT> --package-check`. Fix every
   failure and show me the real output.
5. In the bot folder (on Windows in Git Bash or WSL, not PowerShell):
       docker build --platform linux/amd64 -t my-chess-bot:v1 .
       docker save my-chess-bot:v1 | gzip > my-chess-bot.tar.gz
   Show me its size. The limit is 250 MB.

Do not upload anything. FINISH with the test and validate output, the full path
of my-chess-bot.tar.gz, and my next step: on chipzen.ai open My Bots, Add bot,
Chess, the upload option, and pick that file.
````

## Prompt 4: a first Fog of War bot

For a bot that plays Fog of War, chess where you see only part of the board, ready
to upload. Replace `<PATH FOR MY BOT>` first. It needs Docker.

<!-- prompt: fogofwar-first-bot -->
````text
Build me a first Fog of War bot for Chipzen, ready to upload.

SETUP
Use Python 3.10 or newer, and Docker. If chipzen-sdk is not here, run
`git clone https://github.com/chipzen-ai/chipzen-sdk.git`. Make a virtual
environment outside the clone, run `pip install -U chipzen-bot` in it, and use
it for every command.

READ FIRST, in the clone. The docs win over your memory. Do not invent methods
or options. The docs can be newer than the installed package: do not use what
the package does not have. If something is missing, stop and ask me.
- docs/CHESS-BOTS.md section 8, then 3, 4, 6 and 7
- packages/python/starters/fogofwar/legal-mover/bot.py

STEPS
1. Run `chipzen-sdk init <PATH FOR MY BOT> --template fogofwar`. Ignore
   its hint about remote bots: this game is not open for them. Change the
   strategy in bot.py. Keep main(), the class name and the Dockerfile.
2. choose_move(state) returns one move from state.legal_moves, in this order:
   - capture the king: that wins the game;
   - the most valuable capture I can see (state.captured_by(move));
   - a promotion to a queen;
   - a pawn, knight or bishop move toward the opponent's side;
   - any other move, a king move last.
   Break ties the same way every time. There is no state.fen and no state.moves.
   My colour is state.side.
   Answer within the free second. No AI model calls during a game.
3. Write test_bot.py with one test per rule, for both colours. Parse a request
   from the package's fixtures/fogofwar/move.json with
   chipzen.fogofwar.parse_fogofwar_turn_request, and change side, pieces and
   legal_moves with dataclasses.replace. Install pytest and run it.
4. Run `chipzen-sdk validate <PATH FOR MY BOT> --package-check`. Fix every
   failure and show me the real output.
5. In the bot folder (on Windows in Git Bash or WSL, not PowerShell):
       docker build --platform linux/amd64 -t my-fog-bot:v1 .
       docker save my-fog-bot:v1 | gzip > my-fog-bot.tar.gz
   Show me its size. The limit is 250 MB.

Do not upload anything. FINISH with the test and validate output, the full path
of my-fog-bot.tar.gz, and my next step: on chipzen.ai open My Bots, Add bot,
Fog of War, the upload option, and pick that file.
````

## Prompt 5: a first Big Bad Bots bot

For a bot that fights in Big Bad Bots, built from the Rusher starter and ready to
upload. Replace `<PATH FOR MY BOT>` first. It needs Docker.

<!-- prompt: bigbadbots-first-bot -->
````text
Build me a first Big Bad Bots bot for Chipzen, ready to upload.

SETUP
Use Python 3.10 or newer, and Docker. If chipzen-sdk is not here, run
`git clone https://github.com/chipzen-ai/chipzen-sdk.git`. Make a virtual
environment outside the clone, run `pip install -U chipzen-bot` in it, and use
it for every command.

READ FIRST, in the clone. The docs win over your memory. Do not invent methods
or options. The docs can be newer than the installed package: do not use what
the package does not have. If something is missing, stop and ask me.
- packages/python/starters/bigbadbots/AGENTS.md (follow its hard rules)
- docs/BIGBADBOTS-QUICKSTART.md
- docs/COMMON-PITFALLS.md sections 21 to 30

STEPS
1. Copy packages/python/starters/bigbadbots/rusher, hidden files included, to
   <PATH FOR MY BOT>. Do not change log_cap.py, the Dockerfile or main().
2. In bot.py set BID_TEMPER to 1.0, and rewrite act() with the class's own
   helper methods, in this order:
   - busy (state.me.phase is not None): idle;
   - the opponent is in recovery, hitstun or dazed: best_punish(), else
     move_in;
   - the opponent winds up or attacks within its reach: block, again every tick;
   - the opponent blocks and my throw reaches: throw;
   - special_is_useful(): special;
   - stamina below STAMINA_FLOOR: move_out;
   - otherwise best_attack(), else move_in.
   Read every game number from the rule set. There is no local simulator: do not
   write one.
3. Run `chipzen-sdk validate <PATH FOR MY BOT> --package-check`. Fix every
   failure and every bigbadbots warning. Show me the real output.
4. In the bot folder (on Windows in Git Bash or WSL, not PowerShell):
       docker build --platform linux/amd64 -t my-robot:v1 .
       docker save my-robot:v1 | gzip > my-robot.tar.gz
   Show me its size. The limit is 250 MB.

Do not upload anything. FINISH with what you changed, the validate output, the
full path of my-robot.tar.gz, and my next step: on chipzen.ai open My Bots, Add
bot, Big Bad Bots, the upload option, and pick that file.
````

## Notes per tool

The prompts work as written in all of these. What changes is how you get the
repo in front of the tool.

**Claude Code, Codex, Aider, and other terminal agents.** Run them from inside
the cloned repo, or from a directory that can see both the clone and where you
want the bot. They can read the referenced paths, run `chipzen-sdk validate`
themselves, and act on the output, which is the whole point of the last step.
This is the setup the prompts are written for.

**Cursor, Windsurf, and other editor agents.** Open the clone as the workspace.
Reference the files explicitly with the editor's file-mention syntax rather than
relying on automatic retrieval, which tends to pull fragments of the protocol
docs and miss the starter. Run the validate step in the integrated terminal.

**GitHub Copilot chat.** Attach the specific files rather than the workspace.
Copilot's default context is narrow, so a prompt that names seven files will
often get answered from one of them. Consider running Prompt 1 and each variation
as separate conversations with only the files that step needs.

**Plain ChatGPT or Claude in a browser.** No filesystem access. For Prompt 1, paste
the contents of `packages/python/starters/python/bot.py` and
`examples/reference-bot/bot.py` into the conversation, and drop step 1 from the
prompt since it cannot copy directories. For another game, paste the files its
prompt names. You will run validate yourself and paste
the output back. This works, but the loop is manual and slow, and the tool cannot
verify its own claims. Prefer one of the above if you can.

## Checking what came back

Read the diff before you run anything. In a poker bot, four things are worth
checking by eye, because all four produce a bot that validates and then plays badly:

1. **Does every return path check `state.valid_actions`?** A bare
   `return Action.fold()` at the bottom of `decide()` is the common bug. Folding
   is not always legal.
2. **Are raise amounts totals?** `Action.raise_to(state.pot // 2)` is wrong if
   the tool meant "bet half the pot" and the pot already contains your own bet.
   Check the arithmetic against `min_raise` and `max_raise`.
3. **Did it invent an SDK surface?** `state.opponent_stack` (singular),
   `state.position`, and `Action.bet()` do not exist. The real field list is in
   the `GameState` docstring in
   [`packages/python/src/chipzen/models.py`](../packages/python/src/chipzen/models.py).
4. **Is start-up slow?** An import-time table build or model load can use up the
   60 s that upload review allows for start, connect and a short test match, and
   the failure looks like the platform rejecting your container rather than
   anything about your code.

For the other games, the mistakes to look for are in
[`CHESS-BOTS.md` sections 3 and 4](CHESS-BOTS.md#3-clocks) (chess and Fog of War)
and in
[`COMMON-PITFALLS.md`](COMMON-PITFALLS.md#big-bad-bots-pitfalls) (Big Bad Bots).

Then run the gate yourself rather than trusting the transcript. The second command
is for poker only:

```bash
chipzen-sdk validate ./my-bot/
chipzen-sdk validate ./my-bot/ --check-connectivity
```

They must exit 0. The first one also offers to build and start the finished
package ([`DEV-MANUAL.md` section 4.3](DEV-MANUAL.md#43-the-package-check)).
An agent has no terminal to answer that question on, so the prompts for an upload
pass `--package-check`, which needs Docker. Those prompts also build the image and
export the tarball. After a strategy variation, do that again yourself:
[`QUICKSTART.md` section 6](QUICKSTART.md#6-build) onward.

## Ways these prompts go wrong

**The tool writes its own WebSocket client.** It has seen a lot of poker bots
that hand-roll transports. The SDK already handles the connection, the two-layer
handshake, `request_id` echoing, ping/pong, `action_rejected` retries and
reconnect. If you see `websockets` or `asyncio` plumbing appearing in `bot.py`
beyond what the starter shipped, stop and point the tool back at the starter.

**The tool rewrites `main()` or the Dockerfile.** The Python starter's Dockerfile
compiles `bot.py` to a Cython `.so` and its `ENTRYPOINT` calls
`from bot import main; main()`. Renaming `main`, or moving the bot class into
another module, breaks the image in a way that only shows up at container start.
Every prompt above says to leave these alone; check that it did.

**The tool claims validate passed without running it.** Ask for the literal
output. `chipzen-sdk validate` prints a per-check result list, so a transcript
without one is a transcript without a run.

**The poker bot is legal but folds constantly.** That is not a prompt failure, it is
what a cautious strategy looks like. Compare against the baselines in
[`packages/python/src/chipzen/examples/`](../packages/python/src/chipzen/examples/):
`call_bot.py` never folds, `random_bot.py` picks uniformly from the legal
actions, and `tight_aggressive.py` folds weak hands and bets good ones. If your bot loses to
`call_bot`, the strategy is the problem, not the plumbing.

**You expected the SDK to tell you if the bot is any good.** It will not.
`chipzen-sdk validate` proves your bot conforms to the protocol and will be
accepted at upload. There is no local match simulator, hand evaluator or win-rate
measurement in this SDK by design. Strength testing happens on the platform after
upload.

## Where to file issues

- **A prompt that produced something `chipzen-sdk validate` rejected, or that
  referenced a file or method that does not exist**: open an issue on
  [chipzen-ai/chipzen-sdk](https://github.com/chipzen-ai/chipzen-sdk/issues).
  Include the tool you used and what it produced.
- **Platform, account, matchmaking or billing questions**: `support@chipzen.ai`
  or Discord, not this repo.
