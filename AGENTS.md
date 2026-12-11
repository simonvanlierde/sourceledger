# AGENTS.md

Notes for coding agents working on sourceledger. The `justfile` holds every command;
`just` lists them.

## Check

Run `just check` before you call a change done. It runs the local stack checks and
`local-check` from `just/local.just` if present. CI may run extra checks.
`just fmt` fixes what it can first.

## Test

- Python: `just py-test`. Extra arguments reach the test runner.

## Docs

`README.md` is for users. `DEVELOPMENT.md` has the setup, the checks and the maintainer tasks, and `just release` cuts a release.
Record user-facing changes under `[Unreleased]` in `CHANGELOG.md`.
`.github/CONTRIBUTING.md` has the commit and sign-off rules.
