# The `chipzen-sdk` name packages

The SDK's command is `chipzen-sdk`, but the packages are `chipzen-bot` (PyPI) and `@chipzen-ai/bot` (npm). These two small packages make the obvious name work too:

| Folder | Registry | What it does |
|---|---|---|
| `python/` | [PyPI `chipzen-sdk`](https://pypi.org/project/chipzen-sdk/) | installs `chipzen-bot`; no code of its own |
| `javascript/` | [npm `chipzen-sdk`](https://www.npmjs.com/package/chipzen-sdk) | runs the command of `@chipzen-ai/bot` |

Both take the newest release of the real package, so an SDK release needs **no** release here. Release one only when its own files change.

## Releasing

Workflow: [`release-names.yml`](../../.github/workflows/release-names.yml). It publishes with short-lived credentials (OIDC trusted publishing); no token is stored.

1. Raise the version in `python/pyproject.toml` or `javascript/package.json`, and merge.
2. Push the tag `names-python-vX.Y.Z` or `names-javascript-vX.Y.Z` on that commit. The tag must match the version, or the build stops.

A manual run of the workflow only builds both packages; it never publishes.

## One-time setup

Each registry must trust the workflow once. The owner and repository are `chipzen-ai` and `chipzen-sdk`, and the workflow file is `release-names.yml`.

- **PyPI:** https://pypi.org/manage/project/chipzen-sdk/settings/publishing/ , environment `pypi`.
- **npm:** https://www.npmjs.com/package/chipzen-sdk/access , "Trusted Publisher", environment `npm`.
