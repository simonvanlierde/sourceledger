---
title: Follow a publisher revision
description: Fetch a source, notice changed bytes, and rebuild the output.
---

# Follow a publisher revision

This example uses a fictional two-row dataset. A local file stands in for a publisher,
so you can change its contents and see what sourceledger reports. Nothing is downloaded
from the internet.

## Install

You need Python 3.12 or later. Install the `sourceledger` command with [uv](https://docs.astral.sh/uv/), a Python package manager:

```sh
uv tool install sourceledger
```

Without uv, use `pipx install sourceledger` or `pip install sourceledger`, and run the scripts below with `python` in place of `uv run --no-project python`.

## Create a small source

Start in a new directory:

```sh
mkdir sourceledger-example
cd sourceledger-example
```

Save this as `setup.py`. It creates the publisher's file and a manifest with its full
local URL:

```python
from pathlib import Path

publisher = Path("publisher/annual.csv")
publisher.parent.mkdir(exist_ok=True)
publisher.write_text("year,co2_ppm\n2022,417.06\n2023,419.31\n", encoding="utf-8", newline="\n")
Path("sources.toml").write_text(
    f'''[[source]]
id = "co2"
status = "implemented"
url = "{publisher.resolve().as_uri()}"
vintage = "fictional example"
terms = "Fictional example data, dedicated to the public domain under CC0."
terms_url = "https://creativecommons.org/publicdomain/zero/1.0/"
license = "CC0-1.0"
redistribute = true
''',
    encoding="utf-8",
)
```

Run it. It is safe to run again:

```sh
uv run --no-project python setup.py
```

In `sources.toml`, `vintage` names the edition you expect (here a label).
`terms` and `license` record the publisher's reuse terms in words and as an [SPDX id](https://spdx.org/licenses/).
`redistribute = true` says those terms allow republishing the raw file.

## Fetch, build and validate

```sh
sourceledger fetch
sourceledger build
sourceledger validate
```

Fetch records 37 bytes and a checksum starting `943000a3ec89`. The checksum is the file's
SHA-256, a fingerprint that changes if any byte changes. Build writes
`data/processed/co2.csv` and `data/processed/datapackage.json`, which describes the outputs
as a [Data Package](https://datapackage.org/). Validation reports `0 problems`.
The output has the source's columns plus provenance columns naming its download.

Run `sourceledger fetch` again. It reports `unchanged`: the bytes still match.
For HTTP sources, a publisher that supports conditional requests can answer without
sending the file again. [Fetch status words](fetching.md#fetch-status-words) explains `new`, `fetched` and `relogged`.

## Revise the publisher's file

Keep the old log so you can compare versions:

```sh
cp data/fetches.jsonl before.jsonl
```

Save this as `revise.py`, then run it:

```python
from pathlib import Path

publisher = Path("publisher/annual.csv")
publisher.write_text(
    publisher.read_text(encoding="utf-8").replace("419.31", "419.32"),
    encoding="utf-8",
    newline="\n",
)
```

```sh
uv run --no-project python revise.py
sourceledger fetch
sourceledger validate
```

The new checksum starts `b5e4e235da30`. Fetch adds a record to the log. Validation exits
with code 1 because the existing output was built from the earlier download:

```text
data/processed/co2.csv: rows come from an earlier fetch than co2.csv; re-run build
1 problem
```

Compare the logs to see which source changed:

```sh
sourceledger revisions before.jsonl
```

`revisions` reports the old and new hashes. It exits 0: a revision is information;
your project's tests decide whether it changes the scientific result.

## Rebuild from the revision

```sh
sourceledger build
sourceledger validate
```

Validation reports `0 problems` again. The 2023 row now contains `419.32` and names the
new download's full SHA-256:

```text
b5e4e235da3066bccd4bf836b9f823b45709fb5e06afdb2b5328210c62c796e5
```

## Record a file another tool downloaded

If a tool such as pooch, DVC or your own script already downloads a source, keep it, and
give its file to `record` instead of running `fetch`. A copy stands in for that download here:

```sh
mkdir downloads
cp publisher/annual.csv downloads/annual.csv
sourceledger record co2 downloads/annual.csv --retrieved-at 2026-11-05T09:30:00Z
sourceledger build
sourceledger validate
```

`record` checks and copies the file into `data/raw/`, and logs it as recorded, not
fetched. The bytes are the ones you fetched last, so it reports `relogged`. After `build`, validation reports
`0 problems`, and every row now says it was retrieved at `2026-11-05T09:30:00Z`.
[Recipes](recipes.md#record-a-file-another-tool-downloaded) shows the code for pooch, DVC,
dlt and your own fetcher.

Keep `sources.toml` and the fetch log in version control. Keep the raw and processed
files out of git; [what to commit](https://github.com/simonvanlierde/sourceledger#what-to-commit)
explains why.

## Release the dataset

When the build validates, write the folder you publish, then check it:

```sh
sourceledger release release-v1
sourceledger release --check release-v1
```

`release` runs `validate` first and stops if it finds a problem. The folder holds
`data/co2.csv`, a `datapackage.json` that points into `data/`, and `SHA256SUMS`, so
`sha256sum -c SHA256SUMS` works inside it too. A source with `redistribute = false` would be
left out and listed as `excluded`.

`release` prints two lines, `skipped ro-crate: not in release_formats` and
`skipped croissant: not in release_formats`. They are normal: the optional
[RO-Crate](https://www.researchobject.org/ro-crate/specification/1.3/) (research archive) and
[Croissant](https://docs.mlcommons.org/croissant/) (ML dataset) metadata files
are off until you set `release_formats`; see
[release a dataset](reference.md#release-a-dataset).

Use `release --check` on a folder you made, as above. For a folder someone sent you, use `verify`: it works
offline and needs no manifest. [Check a dataset you received](check-a-dataset.md)
explains both.

## In Python

The same steps work from Python. Save this as `run.py` next to `sources.toml` and run
`uv run --no-project --with sourceledger python run.py` (inside a uv project, run
`uv add sourceledger` then `uv run python run.py`; with `pip install sourceledger`, run
`python run.py`):

```python
from pathlib import Path

import sourceledger

sources = sourceledger.load_manifest()
sourceledger.fetch(sources)
sourceledger.build(sources)
print(sourceledger.validate(sources))  # [] means no problems

for row in sourceledger.read_output(Path("data/processed/co2.csv")):
    print(row["year"], row["co2_ppm"], row["raw_sha256"][:12])
```

It prints `[]`, then one line per row. In this tutorial folder, the first line is
`2022 417.06 b5e4e235da30` (in a fresh folder right after `setup.py`, the hash starts `943000a3ec89`).
Each row carries `source_id`, `source_url`, `retrieved_at`, `vintage` and `raw_sha256`
beside the source's own columns. [Python API](api.md) lists every public function.

`load_manifest` also reads the settings above the first `[[source]]`, such as `output_format`,
and `build`, `validate` and `release` use them as the commands do.

For your own sources, use the [manifest and command reference](reference.md).
To check a dataset someone sent you, follow [check a dataset you received](check-a-dataset.md).
