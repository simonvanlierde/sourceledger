# Contributing

Bug reports, feature requests and pull requests are welcome. Read the [Code of Conduct](CODE_OF_CONDUCT.md) first, and
report vulnerabilities as [SECURITY.md](SECURITY.md) describes, not in a public issue.

## Report a bug or ask for a feature

Open an [issue](https://github.com/simonvanlierde/sourceledger/issues) with the bug or
feature form. For a bug, say what you did, what you expected and what happened, with the
release or commit you used. A question the README and docs don't answer is a gap in the docs: open
a feature request for it.

## Scope and response

One person maintains sourceledger, in their own time. Expect a reply to an issue or
pull request within about two weeks.

Before a large pull request, such as a new feature or a change to how something works,
open an issue and agree on the change there first. A small fix needs no issue. A pull
request outside what the project sets out to do is closed with a link to this section.

## Set up and check

<<<<<<< before updating
Use Python 3.12 or later, [uv](https://docs.astral.sh/uv/) and [just](https://just.systems/).
The `just check` docs step uses the Python version that `docs-site/pyproject.toml` sets.
From the checkout, install the dependencies and git hooks:

```sh
uv sync
uv tool install prek
prek install
just check
```

`just check` runs local Python and documentation checks. `just py-fmt` fixes lint and
formatting issues. CI also runs the Linux Python 3.12–3.15 matrix and a Windows 3.14
smoke test. The `platforms` workflow runs the Python 3.15 tests on macOS and Windows
weekly and on pull requests that change that workflow.
The citesync hook also requires a name, version, author, licence and DOI in both citation files;
[citesync.toml](../citesync.toml) lists the required fields.

## Build the documentation

Zensical builds the Markdown in `docs/`, including search and the Python API reference.
`just docs` builds it into `_docs/` in strict mode. `just docs-serve` previews it locally.
Every push to `main` deploys it to GitHub Pages at
the [documentation site](https://simonvanlierde.com/sourceledger/).

## Update the social card

[`docs/assets/og.png`](../docs/assets/og.png) is the 1200x630 card shown when the link is shared. It is rendered from
[`docs/og-card.html`](../docs/og-card.html), which draws the chain of custody of the revision example: the 2023 value
and the SHA-256 of the download, each before and after the publisher's change.
Rendering a new card needs Node and pnpm for the Playwright screenshot command. Edit the HTML, then run:

```sh
just og-card
```

Zensical serves `docs/assets/`, and `docs-overrides/main.html` holds the tags.

## Coding standard

- **Lint and format:** [ruff](https://docs.astral.sh/ruff/) with every rule on
  (`select = ["ALL"]`) and a short list of ignores in `pyproject.toml`, each with its
  reason. Lines are at most 120 characters. `ruff format` formats the code.
- **Types:** every function in `src/` is annotated, and [ty](https://docs.astral.sh/ty/) checks them.
  Silence a false positive with `# ty: ignore[<rule>]` and a reason, never a bare ignore.
- **Warnings:** fix every warning from ruff, ty, pytest or the build, or silence it where it
  arises with the reason. A pull request never leaves one behind.
- **Docstrings:** [Google style](https://google.github.io/styleguide/pyguide.html#38-comments-and-docstrings),
  checked by ruff. A docstring says what the function does and what it raises. A comment
  says why, not what the next line does.
- **Errors:** an expected failure raises `ValueError` or `OSError` with a message that
  names the source or file, so the command line can print it as one line.

## Tests

- A new behaviour comes with a test. A bug fix comes with a test that fails without the
  fix.
- Use a local file or a loopback HTTP server in place of a publisher. In normal
  tests, pytest-socket restricts `socket.socket.connect()` to `127.0.0.1` and `::1`.
  It does not block DNS lookups or connections from subprocesses.
- Tests that need a real service are marked `live`. The weekly CI job runs them with
  `uv run pytest -m live --force-enable-socket`. The Save Page Now contract runs against
  both the local server and the real service to catch changes in the real service.
- The README's examples run as tests (`tests/test_docs.py`), so a change that breaks
  them fails.
- `tests/golden/` holds the files a small dataset produces, byte for byte. A change to an
  output format fails `tests/test_golden.py`; when the change is intended, run
  `just py-test --update-goldens`, read `git diff tests/golden`, and say what changed in
  `CHANGELOG.md`.
- CI runs the suite on Python 3.12, 3.13, 3.14 and 3.15, and fails under 95% coverage
  of lines and branches. `just py-cov` shows the coverage locally.
- Code that reads outside input (the fetch log, response headers, parsed rows) gets a
  Hypothesis property test in `tests/test_properties.py` as well as examples.
- `just py-mutation` changes the code one small step at a time and checks that a test
  fails. A change no test notices is a survivor. It fails on a survivor that
  `tests/mutation-baseline.txt` does not list, and on a listed one that no longer survives.
  Kill a new survivor with a test, or, when no test could see the change, list it there
  with the reason. `just py-mutation-diff` checks only the functions your branch changed.
  CI runs it on each ready pull request that changes `src/`, as an advisory check, and
  runs the full check weekly. Run the full one before a release.
- CodSpeed runs `tests/test_benchmarks.py` on pushes to `main` and on ready-for-review
  pull requests that change source, tests, the Python environment or the benchmark
  workflow. It compares pull requests with `main`. Without `--codspeed`, each benchmark
  runs once as a plain test.

The HTML report baseline allows changes to HTML formatting and fallback or diagnostic wording.
It also allows equivalent ways to split a URL. Tests still check integrity, HTML escaping
and credential omission.

The table-reader baseline allows equivalent UTF-8 encodings. The Parquet writer tests check zstd
compression and deterministic repeated output. The Parquet reader allows equivalent serial or threaded decoding;
its tests still check the batch size and corruption detection.

## Dependencies

sourceledger has no runtime dependencies. It reads CSV and JSON with the standard
library and fetches with `urllib`. The optional `xlsx` extra adds openpyxl;
the `parquet` extra adds PyArrow; the `release` extra adds the RO-Crate and Croissant
validators. A new runtime dependency needs an issue first, saying why the standard library
cannot do the job.

Development tools are in the `dev` dependency group. All versions are locked in
`uv.lock`, and CI installs with `uv sync --locked`. uv only resolves releases that are at
least a week old (`exclude-newer` in `pyproject.toml`), and Renovate waits the same week
before it proposes an update. A compromised release is usually caught and yanked in that
time. `uv audit` checks every locked package against the OSV vulnerability database in CI,
and a pull request that adds a dependency with a known advisory fails the dependency
review check.

If `just check` fails on a security fix newer than that week, add the package to
`exclude-newer-package` under `[tool.uv]` in `pyproject.toml`, and remove it a week later
([how](https://github.com/simonvanlierde/project-templates/blob/main/docs/tooling.md#dependencies)).
=======
[DEVELOPMENT.md](../DEVELOPMENT.md) says how to install the tools, the dependencies
and the git hooks. `just check` runs the checks CI runs, and `just fmt` fixes and
formats.

uv locks only releases at least a week old. If `just check` fails on
a security fix newer than that, add the package to `exclude-newer-package` under `[tool.uv]` in `pyproject.toml`,
and remove it a week later ([how](https://github.com/simonvanlierde/project-templates/blob/main/docs/tooling.md#dependencies)).
>>>>>>> after updating

## Write commits and pull requests

- **Commits** follow [Conventional Commits 1.0.0](https://www.conventionalcommits.org/en/v1.0.0/):
  `type(scope): summary`, in the imperative, lower case, with no period. Add a body only
  when the change needs one, with a bullet per logical chunk.
- **The pull request title** becomes the squash commit subject, so it follows the same rule.
- **Both are checked** against [`committed.toml`](../committed.toml): a commit-msg
  hook (installed by `prek install`) refuses a commit message that breaks the rule, and
  the `pull request title` check fails a pull request whose title does. Lower case isn't
  checked. A revert is titled `revert: <original subject>`: rename the
  `Revert "..."` title that GitHub's Revert button writes.
- **The pull request body** has the shape of
  [the pull request template](pull_request_template.md): what it fixes and why, three or
  four bullets, a `Tested:` line with the proof (the command and its result, or a test
  that fails without the change), and a `Not checked:` line with what did not run and why,
  and any design choice or security path that only a person can judge. "Nothing" is fine.
- **The changelog** ([CHANGELOG.md](../CHANGELOG.md)) follows
  [Keep a Changelog 1.1.0](https://keepachangelog.com/en/1.1.0/). Write each entry for
  the people who use the project, not as a commit subject. Mark breaking changes
  **Breaking**, and put upgrade steps first under the version.
- **The release notes** are that version's changelog section.

<<<<<<< before updating
## Make a release

The maintainer first sets `version` and `date-released` in `CITATION.cff`, runs
`uv version X.Y.Z` for `pyproject.toml` and `uv.lock`, `just citation` for `codemeta.json`, and
puts the new tag in the `#:schema` line and the `report.schema.json` link of `docs/reference.md`,
and the new version in the `sourceledger==` pin of `docs/examples/pudl-revisions/generation.py`.
Commit the version, citation and documentation changes. Then run `just release X.Y.Z`
to commit the changelog. Review the complete release, run `just review-stamp`, and merge
all release commits. Update your checkout of `main`, then run `just release X.Y.Z` again
to sign and push the tag. [Publishing](https://github.com/simonvanlierde/project-templates/blob/main/docs/setup.md#publishing) has the steps and the one-time setup.

Before a release, list the entry points that take size-capped or user-sized input, or run hot,
and check each has a benchmark case. Add the missing ones.

=======
>>>>>>> after updating
## Benchmarks

A pull request that adds or changes a parser, importer, exporter or other code that takes
user-sized input adds or updates a benchmark case at the input's documented bound (size cap,
maximum items), so CodSpeed watches it.

## Sign off your commits

Every commit in a pull request has a `Signed-off-by:` line, which says you wrote the
change or have the right to submit it under this project's license: the
[Developer Certificate of Origin 1.1](https://developercertificate.org/). `git commit -s`
adds the line, and the commit-msg hook refuses a commit without it; after a refusal,
`git commit -s -F .git/COMMIT_EDITMSG` commits again with the message you wrote.

To sign off commits you already made:

```sh
git fetch origin
git rebase --signoff origin/main
```

From a fork, use the remote pointing at this repository (often `upstream`) instead of `origin`.
If you already pushed the branch, update it with `git push --force-with-lease`. Do not use
plain `git push --force`, which can overwrite work you have not seen.

The `dco` workflow checks every pull request, the maintainers' included, and fails on a commit without the line. Only commits a bot wrote in a pull request a bot opened are skipped.

## Who maintains this

Simon van Lierde maintains sourceledger. [GOVERNANCE.md](../GOVERNANCE.md) says how
decisions are made and how a maintainer is added; new maintainers are named here.
