# Shared files

Files that more than one package uses.

| File | Purpose |
|---|---|
| [`log_cap.py`](log_cap.py) | The platform's per-match log-cap wrapper. Every Big Bad Bots image starts through it: its ENTRYPOINT is `python -I -S -u /opt/chipzen/log_cap.py --` and the bot command is `CMD`. Stdlib only. |
| [`log_cap.py.sha256`](log_cap.py.sha256) | The pinned sha256 of `log_cap.py`. |
| [`folder_size_cases.json`](folder_size_cases.json) | Bot folders, and which of their files the size check of `validate` counts. The Python, JavaScript and Rust tests all read it, so the three checks cannot drift apart. |
| [`match_end_cases.json`](match_end_cases.json) | `match_end` messages, and the line that remote play logs for each. The Python, JavaScript and Rust tests all read it, so the three SDKs say the same. |
| [`rusher_answers.json`](rusher_answers.json) | What the Rusher starter answers to recorded requests. The Python and Rust tests both read it, so the two starters cannot drift apart. `packages/python/tests/test_rusher_answers.py` writes it. |

`log_cap.py` is a byte-identical copy of the platform's own wrapper
(`src/chipzen/bots/log_cap.py` in chipzen-ai/Chipzen), which is its canonical
home: the platform defines what the cap does and its review checks that every
Big Bad Bots image starts through it. Each Big Bad Bots starter carries its own
copy next to its Dockerfile, so a starter folder copied out of this repo still
builds with `docker build .`.

Do not edit `log_cap.py` here. A change is made in the platform repo first,
then copied here; `python scripts/log_cap_hash.py --sync` copies it into the
starters and rewrites the `.sha256`, and `EXPECTED_DIGEST` in that script and
the platform repo's pin are bumped together. CI's "Log-cap wrapper mirror
guard" job (`python scripts/log_cap_hash.py --check`) fails on any copy that
does not match.
