# Big Bad Bots data bundled with `chipzen-bot`

Byte-for-byte copies of the Python SDK's files, so every SDK plays by the same
published rule sets and is checked against the same recorded frames:

| Here | Source of truth |
|---|---|
| `rulesets/*.json` | `packages/python/src/chipzen/rulesets/bigbadbots/` (read by `src/bigbadbots/rules.rs`) |
| `fixtures/*.json` | `packages/python/src/chipzen/fixtures/bigbadbots/` (read by `src/bigbadbots/validate.rs`) |

Do not edit these by hand. `scripts/extract_bigbadbots_fixtures.py` writes every
copy of the fixtures; a new rule-set file is added to each directory and to
`BUNDLED` in `rules.rs`. The test `tests/bigbadbots_data.rs` fails if the
copies drift.
