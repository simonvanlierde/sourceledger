# Developing sourceledger

How to set up the project, run its checks and look after it. [The README](README.md) is for the people who use it.

## Set up

You need [uv](https://docs.astral.sh/uv/) 0.13.9 or later, [just](https://just.systems) and [Node.js](https://nodejs.org) 26.

```sh
uv sync
just docs-sync
uv tool install prek==0.5.7   # once per machine, the version CI uses
prek install     # git hooks
```

## Check

```sh
just check       # lint, types and tests for every stack here
just fmt         # apply each stack's fixes and formatting
just hooks       # run commit hooks on all files (some hooks rewrite files)
just py-matrix   # tests on every Python version CI covers (3.12 to 3.15)
just py-mutation   # check whether tests catch planted bugs (slow; CI runs weekly)
just py-mutation-diff   # same for code changed since origin/main (CI runs on PRs)
just py-property   # extended property tests (CI runs weekly in property.yml)
```

`just` lists every local task. CI workflows in [.github/workflows/](.github/workflows/) run additional checks beyond `just check`.

## Maintainer tasks

Run `just repo-settings` once after pushing to protect `main` and `v*` tags.

Run `just release X.Y.Z` to cut a release. [Publishing](https://github.com/simonvanlierde/project-templates/blob/main/docs/setup.md#publishing) has the steps and the one-time setup.

Before a release, list the entry points that take size-capped or user-sized input, or run hot,
and verify each has a benchmark case.

### Documentation

The documentation is the Markdown in [`docs/`](docs), published at `https://simonvanlierde.github.io/sourceledger/` with an API reference from the docstrings. `just docs` builds it into `_docs/` and fails on a broken link, and `just docs-serve` previews it.

Every push to `main` deploys it to GitHub Pages once `just repo-settings` has turned Pages on. A Pages site is public, even when the repo is private. CI fails when a page's first visit, gzipped, weighs over its budget: 200 kB unless [`.github/scripts/page-weight.mjs`](.github/scripts/page-weight.mjs) sets another. `just docs-page-weight` runs the same check after `just docs`.
