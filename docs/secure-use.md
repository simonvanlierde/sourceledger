---
title: Use sourceledger safely
redirect_from:
  - /releases.html
description: What sourceledger checks for you when it downloads and builds data, and what it leaves to you.
---

# Use sourceledger safely

sourceledger downloads files from servers you don't control, and you may publish what it
builds. This page lists what it checks for you, and what you still have to do.

## Treat sources.toml as code

sourceledger trusts the manifest as much as your code: it downloads every URL in it. It
also follows `file://` URLs, which the tests use. Review a change to `sources.toml` as you
would a code change.

## Use https

Write each `url` as `https://` where the publisher serves it. sourceledger accepts `http://`
for a source without `headers`, but then anyone on the network path can change the bytes.
A `sha256` pin, described below, catches that for a fixed file.

These checks apply to every fetch:

- A redirect from a public host to a loopback, private or link-local address is refused.
  The check uses the address the connection actually reached, not a separate DNS lookup,
  so a name that changes its answer cannot get past it. Behind an HTTP(S) proxy the
  connection goes to the proxy, so the check is skipped there. That is the remaining gap.
  Without this, a third-party server could make the fetch save an internal service's
  response under the manifest's URL.
- A redirect that changes the scheme, host or port drops the `headers` from the manifest.
  An API key meant for one host never goes to another, and never goes out over http after
  a redirect from https.
- Redirects discard their unused response bodies, so a redirect cannot make urllib
  buffer an unlimited body before it follows the next URL.
- The URL a redirect ends at is logged as `final_url` without its query and fragment, so
  the signature of a signed download link is not published with the dataset.
- The file is requested and stored uncompressed, so the SHA-256 is always that of the file
  as published.
- An HTML page is refused when the source expects data, so a login, error or maintenance
  page served with status 200 never replaces the raw file or reaches the log. The check
  reads the start of the body, not the Content-Type. A source whose URL ends in `.htm` or
  `.html`, with `format = "file"`, or with a `sha256` pin keeps the page as served.
  The check is a heuristic: it catches pages that start with a usual HTML tag, after
  whitespace, an XML declaration or comments.

## Keep API keys in environment variables

A source that needs a key names an environment variable in `headers`:

```toml
headers = { Authorization = "env:EIA_TOKEN" }
```

- A literal value in `headers` is a manifest error, so a key never lands in git.
- A source with `headers` must have an https `url`, so the key never crosses the network
  in clear text.
- The fetch record lists the header names, never their values. The log does the same.
- The Internet Archive request for `archive = true` sends no `headers`. Don't use
  `archive` on a source that needs a login: the archive could not fetch it anyway.

In CI, put the key in a repository secret and pass it to the job as an environment
variable.

## Pin the SHA-256 of a fixed release

For a file that should never change, such as a dated release, set `sha256` in the
manifest:

```toml
sha256 = "38fe14e8b0ed..."  # all 64 characters, as sha256sum prints them
```

`fetch` then refuses bytes with another hash, and `build` and `validate` refuse a raw file
that no longer matches. Without a pin, a change upstream is recorded as a new version and
shown by `revisions`, but not refused.

## Limit what a download can cost

- `max_bytes` caps each download, 200 MiB unless set. A gzipped file or an Excel
  workbook is also refused when it unpacks past the cap.
- A gzipped JSON file, or any part of an Excel workbook, is refused when it unpacks to over
  1 MiB and to more than 100 times its packed size. Ordinary workbooks pack about 10 times.
  Padding that packs to nothing cannot buy a bigger table, and a huge shared string or
  style part that packs to almost nothing is refused before it is read. A gzipped CSV file has no such limit, since it is read a
  row at a time and sparse numeric CSV can pack past 100 times.
- A JSON or Excel table may hold at most 8 cells per byte of its JSON text or its sheet.
  If a real table needs more, read it with
  [your own parser](recipes.md#write-a-custom-reader).
- These limits bound what a small file can ask for, not memory: an honest 200 MiB JSON or
  Excel file can still need tens of gigabytes.
- The cap limits the input, not the output. Every CSV output row repeats the five
  provenance columns, so a table of short rows can build to about 40 times the size its
  file unpacks to. Parquet output stores those repeated values once per column chunk.
  An Excel cell that refers to a shared string repeats the whole string, so an Excel
  table may hold at most 8 characters of text per byte of its sheet and shared strings.
- `fetch` refuses a symlink at `data/raw/.lock` or `data/fetches.jsonl`.
- `timeout_s` caps the time for one source. It is not a hard limit; see
  [download limits and retries](fetching.md).

## Record files from other tools with care

`record` takes the file at the path you give it, so treat that path like a manifest URL.
It applies the same checks as a fetch to the bytes: the `sha256` pin, and `max_bytes` when it copies the file. With `copy=False` it only hashes the file and sets no cap. It
takes only a regular file, never a pipe or device.

The log, the record and `datapackage.json` go out with your dataset, so `record` keeps
nothing it can recognize as a secret:

- A URL with a user name or password is refused.
- Any other URL loses its query and fragment.
- A parameter whose name looks like a credential is refused. That covers a name that holds
  `token`, `secret`, `passw` or `credential`, or has `key`, `auth`, `sig`, `session` or
  `cookie` as a part (`x-api-key`, `apiKey`, `sig`).

Values are published as given, and a secret under another name gets through. Pass only what
describes the request.

## Check redistribute before you publish raw files

Every implemented source must say whether its terms let you republish the raw file:
`redistribute = true` or `false`. `validate` fails without it. sourceledger never
publishes anything itself. It records `redistribute` in `datapackage.json`, and shows it in
the `status` and `attribution` reports. The README tells you to keep `data/raw/` and
`data/processed/` out of git, so a push never republishes them.

`build` prepares a local working dataset. For `format = "file"` it copies the original
file into `data/processed/`, even when `redistribute = false`. That flag records reuse
terms; it does not prevent private local processing. A successful `validate` or `verify`
checks integrity and does not clear the dataset for publication.

Files sourceledger writes in the project get the usual mode for your umask, so colleagues
who share the folder can read them. Files that hold the bytes of a `redistribute = false`
source are the exception: only you can read its raw file and its built table or copy.
Its fetch record and `datapackage.json` hold only metadata and follow the umask.
On Windows, files get the folder's permissions.

Before you publish a dataset, check the sources marked `redistribute = false`.
[`release`](reference.md#release-a-dataset) leaves their files out, raw copies and tables
alike, and refuses a folder in which a file has their bytes under another name. Outputs built
from several sources can still hold their values, so check the terms for those too.

## Check a dataset you downloaded

Unzip the archive first: `python -m zipfile -e release-v1.zip .`.

`sourceledger verify DIR` checks each file a published `datapackage.json` lists against
the size and SHA-256 it gives. When the folder has a `SHA256SUMS`, it also checks every file
against it, so a file added after the release, such as a restricted raw file, is a problem.
It needs no network, no manifest and no log. It refuses a path that leads out of the folder,
including through a symlink. A folder without `SHA256SUMS` still passes, with only the
files `datapackage.json` lists checked, so a deleted `SHA256SUMS` hides an added file.

`sha256sum -c SHA256SUMS` checks the same sums without sourceledger, but only for the files
`SHA256SUMS` lists. It misses a file added after the release; `verify` does not.

`sourceledger release --check DIR` also checks a received folder, but it is not offline. Both
metadata validators fetch or open what the folder's metadata names: the RO-Crate validator
fetches the `@context` in `ro-crate-metadata.json`, and the Croissant validator follows an
`@context` or `@import` in `croissant.json`, a local file included. So the folder's author
chooses which addresses and files they read. On a folder you do not trust, use `verify`.

## Check a sourceledger release

Each release is built and published by the
[release workflow](https://github.com/simonvanlierde/sourceledger/blob/main/.github/workflows/python-release.yml),
with no API token. PyPI keeps a signed record of the workflow run that built each file.
These checks use `uvx` (from [uv](https://docs.astral.sh/uv/)) and the GitHub CLI (`gh`) on files downloaded from PyPI or GitHub Releases.
In the commands below, replace `<version>` with the release you downloaded, such as the one in the
file name. To check a wheel, pass its path:

```sh
uvx pypi-attestations verify pypi --repository https://github.com/simonvanlierde/sourceledger \
  sourceledger-<version>-py3-none-any.whl
```

GitHub also keeps a signed build-provenance attestation for each file:

```sh
gh attestation verify sourceledger-<version>-py3-none-any.whl \
  --repo simonvanlierde/sourceledger \
  --signer-workflow simonvanlierde/sourceledger/.github/workflows/python-release.yml
```

Both fail unless the file is byte for byte the one this repository's workflow built.
Each GitHub release asset has its provenance beside it as `<asset>.intoto.jsonl`,
so you can check a downloaded file without asking GitHub:

```sh
gh attestation verify sourceledger-<version>-py3-none-any.whl \
  --repo simonvanlierde/sourceledger \
  --signer-workflow simonvanlierde/sourceledger/.github/workflows/python-release.yml \
  --bundle sourceledger-<version>-py3-none-any.whl.intoto.jsonl
```

A release also carries a CycloneDX SBOM (a list of the dependencies), `sourceledger-<version>.tar.gz.cdx.json`.
It lists the locked dependencies of the `xlsx`, `parquet` and `release` extras, at
the versions the release was tested with. Its attestation,
`sourceledger-<version>.tar.gz.sbom.intoto.jsonl`, ties it to the source archive (sdist, `.tar.gz`):

```sh
gh attestation verify sourceledger-<version>.tar.gz \
  --repo simonvanlierde/sourceledger \
  --signer-workflow simonvanlierde/sourceledger/.github/workflows/python-release.yml \
  --bundle sourceledger-<version>.tar.gz.sbom.intoto.jsonl --predicate-type https://cyclonedx.org/bom
```

Release tags are signed with the SSH key in
[`.github/allowed_signers`](https://github.com/simonvanlierde/sourceledger/blob/main/.github/allowed_signers),
and the release workflow publishes nothing for a tag signed with another key. To check a tag,
with the `allowed_signers` file from `main`, not the one in the tagged tree:

```sh
git -c gpg.ssh.allowedSignersFile=.github/allowed_signers tag -v v<version>
```

You can also rebuild a release from its tag and compare. Built with the uv version the
release workflow pins, the wheel and sdist match the ones on PyPI byte for byte. Replace
`<uv-version>` with the `version:` under `setup-uv` in `.github/workflows/python-release.yml` at that tag:

```sh
git clone https://github.com/simonvanlierde/sourceledger && cd sourceledger
mkdir sl-<version> && git archive v<version> | tar -x -C sl-<version>
uvx --from uv==<uv-version> uv build sl-<version> -o dist
sha256sum dist/*
```

Compare the hashes with the ones under "Download files" on PyPI.

### Older releases

- 0.2.0 added the GitHub build-provenance attestation. Before it, only the PyPI record exists.
- 0.3.0 began signing release tags.
- 0.3.1 to 0.4.0 attached one bundle for all files, `sourceledger-<version>.sigstore.json`,
  in place of one `.intoto.jsonl` per file.
- 0.5.0 added the SBOM. Its SBOM listed only the package itself, because sourceledger has no
  required dependencies. From 0.5.1 it lists the extras' locked dependencies.

## How dependencies are chosen

sourceledger has no runtime dependencies, so installing it pulls in no other code. The
optional `xlsx` extra adds openpyxl, `parquet` adds PyArrow, and `release` adds the RO-Crate
and Croissant validators.
[CONTRIBUTING.md](https://github.com/simonvanlierde/sourceledger/blob/main/.github/CONTRIBUTING.md#dependencies)
explains how the development tools are locked and audited.

[What the checks establish](assurance-case.md) explains their trust assumptions, evidence and limits.

## Report a problem

Report a vulnerability privately, as
[SECURITY.md](https://github.com/simonvanlierde/sourceledger/blob/main/.github/SECURITY.md)
describes.
