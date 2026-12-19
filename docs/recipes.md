---
parent: /getting-started.html
title: Recipes
description: Record files that pooch, DVC, dlt or your own code downloaded, write a custom reader, and publish only a build that validates.
redirect_from:
  - /readers.html
---

# Recipes

sourceledger's own `fetch` downloads one URL per source. When another tool already does
the downloading, keep it, and hand each file to `record`. The file gets the same log line,
record and provenance columns as a fetched one, marked as recorded rather than fetched.

`record` copies the file into `data/raw/` and leaves the original where it is. It checks
the source's `sha256` pin. With a copy (the default) it also checks `max_bytes`; `copy=False`
only hashes the file and sets no cap. It refuses a URL that holds a user name or
password, and keeps another URL without its query, where a signed download link keeps its
secret. Pass `retrieved_at` only when the tool tells you when it downloaded the file:
without it, the record states no download time instead of guessing one.

## Record a file another tool downloaded

Each recipe assumes a `sources.toml` with an implemented source whose `url` is the file's
address. The [reference](reference.md#other-commands) lists every `record` option.

### pooch

[Pooch](https://www.fatiando.org/pooch/) downloads the file once and checks its SHA-256
before returning the cached path. Set `sha256` in the source's manifest entry so Pooch
and sourceledger check the same pin. Replace `annual` with your source ID:

```python
from pathlib import Path

import pooch
import sourceledger

source = next(s for s in sourceledger.load_manifest() if s["id"] == "annual")
path = pooch.retrieve(source["url"], known_hash=source["sha256"])
sourceledger.record(source, Path(path))
```

A bad pin stops retrieval before `record` runs. Pooch returns a path without the
download time or response headers. Leave `retrieved_at` unset so sourceledger records
when it took in the file and leaves the download time empty. Running the recipe again
with the same bytes adds no new fetch-log entry.

### DVC

After `dvc import-url https://example.org/annual.csv data/import/annual.csv`, the
`annual.csv.dvc` file holds the URL and, for most HTTP servers, its ETag:

```sh
sourceledger record annual data/import/annual.csv \
  --url https://example.org/annual.csv --etag '<deps[0].etag from annual.csv.dvc, double quotes included>'
```

The ETag is kept only when the URL is the source's own, so a later `sourceledger fetch`
can ask the server whether the file changed. Copy it with its double quotes (`'"f432…-5"'`):
without them the server cannot match it.

### dlt

[dlt](https://dlthub.com)'s `RESTClient` follows pagination and authentication. It yields
parsed pages, not files, so write the items you keep to one file and record that. The
provenance then points at this file, not at the bytes the API sent, so pass the request
in `parameters`. The items must be a JSON array of objects, and the source needs
`format = "json"`, since an API URL has no `.json` ending to tell the reader:

```python
import json
from datetime import UTC, datetime
from pathlib import Path

import sourceledger
from dlt.sources.helpers.rest_client import RESTClient

started = datetime.now(UTC)
client = RESTClient(base_url="https://api.example.org")
items = [item for page in client.paginate("/indicators", params={"country": "NL"}) for item in page]
path = Path("downloads/indicators-nl.json")
path.parent.mkdir(exist_ok=True)
path.write_text(json.dumps(items), encoding="utf-8")
source = next(s for s in sourceledger.load_manifest() if s["id"] == "indicators-nl")
sourceledger.record(source, path, retrieved_at=started, parameters={"endpoint": "/indicators", "country": "NL"})
```

Each page also carries its `requests` response as `page.response`, with the headers and
final URL, if you would rather record every page as a source of its own.

### Your own fetcher

A project that builds its own requests keeps that code, and calls `record` once per file.
This loop downloads one file per country:

```python
from datetime import UTC, datetime
from pathlib import Path
from urllib.request import urlopen

import sourceledger

sources = {s["id"]: s for s in sourceledger.load_manifest()}
for country in ("nl", "be"):
    source = sources[f"population-{country}"]
    started = datetime.now(UTC)
    with urlopen(source["url"]) as response:
        body, etag = response.read(), response.headers.get("ETag", "")
    path = Path("downloads") / f"population-{country}.csv"
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(body)
    sourceledger.record(source, path, retrieved_at=started, etag=etag, parameters={"country": country})
```

`parameters` keeps what the request asked for, in the log and in every copy of the
dataset's records. Never put a token or password in it.

## Compare two versions by row key

`align_rows` pairs rows present in both versions, using the key columns you name.
It keeps their original values and provenance, including unchanged values and zeros.
Rows added or removed between versions are outside this inner alignment.

Both tables must fit in memory: two tables of 1.5 million rows and 10 text columns
peaked at about 3.4 GB. For larger tables, use a Polars join. The function validates every input key, including unmatched rows,
and rejects duplicates. It returns shallow snapshots in the earlier table's order.
Key cells must be nonblank strings or integers; `2020` and `"2020"` remain different keys.
Other cells need not be numeric. The function neither changes them nor decides whether they differ.

This example applies a project's own relative-change rule to two tables with `country`, `year` and `value` columns:

```python
import math
from pathlib import Path

from sourceledger import align_rows, read_output

pairs = align_rows(read_output(Path("before.csv")), read_output(Path("after.csv")), keys=("country", "year"))
changes = []
for before, after in pairs.values():
    old, new = float(before["value"]), float(after["value"])
    if not math.isfinite(old) or not math.isfinite(new):
        raise ValueError("comparison needs finite values")
    if old != 0:
        changes.append(abs((new - old) / abs(old)))
n = len(changes)
share = sum(change > 1e-9 for change in changes) / n if n else None
print({"change_n": n, "change_share_changed": share})
```

Here `change_n` counts comparable nonzero bases, including unchanged values.
The example chooses the threshold, rejects nonfinite values and excludes zero bases after validating keys.
Checking units and deciding which versions to compare also belong in the project.

If your project already uses pandas or Polars, use its join with explicit keys and one-to-one validation.
For numeric tolerances and comparison reports, use
[DataComPy](https://capitalone.github.io/datacompy/pandas_usage.html).
For exact keyed CSV/JSON changes, including additions and removals, consider
[csv-diff](https://github.com/simonw/csv-diff).
See the [scope decision](decisions/0007-align-rows-without-comparison-policy.md) for the alternatives.

## Write a custom reader

For a file you want to keep unchanged, set `format = "file"`; you do not need a reader.
For tables, `parse_source` chooses `parse_csv`, `parse_json` or `parse_xlsx`.

To read another table format, write a function that takes a source's manifest table and raw bytes.
Return the column names and rows: any iterable of mappings, whose cells may be numbers or None as well as text
(None is written as an empty cell). Pass the function to your project's command:

```python
# src/my_dataset/pipeline.py
import sourceledger
from sourceledger import Source


def parse(source: Source, payload: bytes) -> tuple[list[str], list[dict[str, str]]]:
    """Add a branch on source["id"] for a format the default reader cannot read."""
    return sourceledger.parse_source(source, payload)


def main() -> None:
    sourceledger.entry(parse=parse, prog="my-dataset", user_agent="my-dataset")
```

```toml
# pyproject.toml
[project.scripts]
my-dataset = "my_dataset.pipeline:main"
```

`my-dataset build` uses your reader. The other stages keep their usual behavior.
Publishers see `my-dataset` as the User-Agent when you fetch.

If your project ships `sources.toml` inside its package, pass the path as
`manifest=Path(__file__).with_name("sources.toml")`. The
[project-templates](https://github.com/simonvanlierde/project-templates) `data-pipeline`
kind sets this up, with CI and a weekly revision report.

The stages are also functions: `load_manifest`, `fetch`, `record`, `build`, `validate`,
`revisions`, `compare_releases` (two release folders or descriptors), `status`, `attribution`, `verify`, `release`, `check_release`, `report` and
`entry`. `verified(source)` returns a source's fetch record and raw bytes after checking that
both are current, for a reader that needs them.

## Add a project-specific stage

Keep project stages in your own command. This example adds `inventory`, which lists declared
source IDs. It parses that stage's arguments before loading the manifest. Help and unknown options
therefore leave the project untouched. Other stages retain sourceledger's arguments and exit codes.

```python
import argparse
import sys

import sourceledger


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if args[:1] == ["inventory"]:
        parser = argparse.ArgumentParser(prog="my-dataset inventory")
        parser.parse_args(args[1:])
        for source in sourceledger.load_manifest():
            print(source["id"])
        return
    sourceledger.entry(args, prog="my-dataset", user_agent="my-dataset")
```

Point your console script at this `main` function as in the custom-reader example above.
`my-dataset inventory --help` describes the project stage. `my-dataset --help` lists the
stages handled by sourceledger, so list `inventory` in your project's usage docs too.

### Call a stage from your own CLI

If your project already owns its argument parser, call the public Python functions from
its command handlers. This example checks built outputs using the name and format from
the selected manifest. Wire `main` to your console script as above and run it from the
project root so `validate` can find `data/raw/` and `data/processed/`.

```python
import argparse
from pathlib import Path

import sourceledger


def main() -> int:
    parser = argparse.ArgumentParser(description="Check the built dataset.", allow_abbrev=False)
    parser.add_argument("--manifest", type=Path, default=Path("sources.toml"))
    manifest = parser.parse_args().manifest
    try:
        problems = sourceledger.validate(
            sourceledger.load_manifest(manifest),
            output_format=sourceledger.load_output_format(manifest),
            name=sourceledger.load_package_name(manifest),
        )
    except (OSError, ValueError) as error:
        parser.exit(3, f"error: {error}\n")
    for problem in problems:
        print(problem)
    return 1 if problems else 0
```

In this example, exit code 0 means validation passed, 1 means it found problems,
and 3 means the check could not run. The argument parser handles usage errors with code 2.

## Publish a build only when it validates

[`release`](reference.md#release-a-dataset) does this for you: it validates, writes the folder
beside `OUT_DIR` and moves it into place only after its checks pass. The code below is the
manual version.

`build` replaces each output in place. To publish a folder that is either the old dataset
or a complete new one, build into a fresh folder, validate it, and only then swap it in:

```python
import shutil
from pathlib import Path

import sourceledger

sources = sourceledger.load_manifest()
output_format = sourceledger.load_output_format()
name = sourceledger.load_package_name()
published, staged = Path("data/published"), Path("data/staged")
shutil.rmtree(staged, ignore_errors=True)
shutil.rmtree("data/previous", ignore_errors=True)  # left by a run that stopped between the renames
sourceledger.build(sources, processed=staged, output_format=output_format, name=name)
if problems := sourceledger.validate(sources, processed=staged, output_format=output_format, name=name):
    raise SystemExit("\n".join(problems))
if published.exists():
    published.rename("data/previous")
staged.rename(published)
shutil.rmtree("data/previous", ignore_errors=True)
```

Each rename is atomic. Between the two, `data/published` is briefly missing, never half
written.

## Check for revisions every week

A scheduled CI job can copy the log, fetch, and report what changed:

```sh
cp data/fetches.jsonl before.jsonl
sourceledger fetch
sourceledger revisions before.jsonl
```

`revisions` exits 0 when sources changed; your own tests decide whether a revision breaks
the dataset. Commit the new log so the next run compares against it.

## Follow a publisher's revision across two releases

A publisher that issues numbered releases changes the file and the URL together. The
[Public Utility Data Liberation Project](https://github.com/catalyst-cooperative/pudl)
(PUDL) publishes its tables under CC-BY-4.0. This recipe fetches one table from the
v2026.9.0 and v2026.10.0 releases, lets sourceledger report that the file changed and
which release each version came from, and then uses a short script to find what changed.
It ends by building a release folder of each version and comparing the two, which is what
someone who holds only those folders can do. It downloads about 23 MB.

Save this as `sources.toml`. The Parquet file is kept as it is, so the source needs
`format = "file"`:

```toml
[[source]]
id = "pudl-generators"
name = "PUDL yearly generators"
status = "implemented"
format = "file"
url = "https://s3.us-west-2.amazonaws.com/pudl.catalyst.coop/v2026.9.0/out_eia__yearly_generators.parquet"
vintage = "PUDL v2026.9.0, DOI 10.5281/zenodo.22720286"
terms = "The PUDL data and documentation are published under the Creative Commons Attribution License v4.0 (CC-BY-4.0)."
terms_url = "https://github.com/catalyst-cooperative/pudl#licensing"
license = "CC-BY-4.0"
redistribute = true
```

Fetch the first release. `data/raw/` holds only the newest file, so keep a copy of this
one, and copy the log as well:

```sh
sourceledger fetch
cp data/raw/pudl-generators.parquet v2026.9.0.parquet
cp data/fetches.jsonl before.jsonl
```

```text
pudl-generators  new        12,979,286 B  048faf5314ba  PUDL v2026.9.0, DOI 10.5281/zenodo.22720286  https://s3.us-west-2.amazonaws.com/pudl.catalyst.coop/v2026.9.0/out_eia__yearly_generators.parquet
```

Build and release this version, so the folder `v1` holds the file and its provenance:

```sh
sourceledger build
sourceledger release v1
```

In `sources.toml`, change the version in `url` to `v2026.10.0` and `vintage` to
`"PUDL v2026.10.0, DOI 10.5281/zenodo.23375698"`. Fetch again, compare the logs, and
release this version as `v2`:

```sh
sourceledger fetch
cp data/raw/pudl-generators.parquet v2026.10.0.parquet
sourceledger revisions before.jsonl
sourceledger build
sourceledger release v2
```

```text
pudl-generators  new        10,643,130 B  30160046dfa2  PUDL v2026.10.0, DOI 10.5281/zenodo.23375698  https://s3.us-west-2.amazonaws.com/pudl.catalyst.coop/v2026.10.0/out_eia__yearly_generators.parquet
- changed `pudl-generators`: 048faf5314ba -> 30160046dfa2, 10,643,130 bytes, fetched 2026-11-10T17:06:49Z from <https://s3.us-west-2.amazonaws.com/pudl.catalyst.coop/v2026.10.0/out_eia__yearly_generators.parquet>
```

That is what sourceledger knows: the bytes differ, and the log ties each version to a
release and its DOI.

Someone who holds only the two release folders has no fetch logs. They can still check each
folder and then compare the two:

```sh
sourceledger verify v1 && sourceledger verify v2 && sourceledger revisions v1 v2
```

```text
0 problems
0 problems
changed pudl-generators: raw_sha256 048faf5314ba -> 30160046dfa2; vintage PUDL v2026.9.0, DOI 10.5281/zenodo.22720286 -> PUDL v2026.10.0, DOI 10.5281/zenodo.23375698; hash 048faf5314ba -> 30160046dfa2
compared metadata only; run `sourceledger verify` on each folder to check its files
```

`revisions` reads only each folder's `datapackage.json`. The `&&` chain matters:
`verify` hashes the files, so a folder that passes it holds the bytes its package states,
and `revisions` then says how the two packages differ. Here the output hash equals the raw
hash because a `format = "file"` source is copied as it is. Neither command reads rows.
[`compare.py`](https://github.com/simonvanlierde/sourceledger/blob/main/docs/examples/pudl-revisions/compare.py)
is a plain script, outside sourceledger, that diffs the two files and carries the change
into one number:

```sh
uv run --no-project --with pyarrow python compare.py v2026.9.0.parquet v2026.10.0.parquet
```

```text
columns 112 -> 114 | added: ['county_id_fips', 'state_id_fips']
keys added 534 | removed 30
net_generation_mwh: 2897 changed, in report years 2001-2025
total_mmbtu: 137 changed, in report years 2008-2025
old 2025 data_maturity: {'provisional': 36118, None: 1}
new 2025 data_maturity: {'final': 36585}

year  old kt      new kt      change
2023   1,323,691   1,323,691  +0.00%
2024   1,322,734   1,322,734  +0.00%
2025   1,352,820   1,364,631  +0.87%
```

Rows are matched on `plant_id_eia`, `generator_id` and `report_date`, which are unique in
both files. `plant_id_pudl` is not a stable key: it differs on most overlapping rows.

The last table is the direct operational CO2 of US plants, in kilotonnes: fuel burned
(`total_mmbtu`) times a fixed emission factor per fuel, from 40 CFR 98 Table C-1, rounded.
It counts coal, gas and oil only. It is not a life-cycle figure: it leaves out fuel
supply, construction and any other fuel. Report years 2023 and 2024 are identical in both
releases, and the 2025 estimate rises by 0.87%.

This recipe does not say why. The 2025 rows moved from `provisional` to `final` data, and
the [release notes](https://github.com/catalyst-cooperative/pudl/releases/tag/v2026.10.0)
also name a fix to PUDL's generator fuel allocation, so the two releases differ in
more than one way. Separating those causes takes the release notes and the
upstream code, not this comparison.

### Package a downstream result from both releases

Use the same two releases to produce a small dataset that someone else can check offline.
PUDL publishes the generator tables and their versioned DOIs. This example records which
of those files produced each annual total.

Save [generation.py](examples/pudl-revisions/generation.py) and
[generation-sources.toml](examples/pudl-revisions/generation-sources.toml)
in an empty folder. Then run:

```sh
uv run --script generation.py fetch &&
  uv run --script generation.py build &&
  uv run --script generation.py release release
```

The manifest pins the SHA-256 of each PUDL file. The example reader uses PyArrow to sum
the [generator table's net generation values](https://docs.catalyst.coop/pudl/en/v2026.10.0/data_dictionaries/pudl_db.html#out-eia-yearly-generators)
for 2023–2025, including values PUDL allocated to generators. It skips missing values
and rounds each annual total to the nearest MWh. The 2025 sum goes from 4.369 to 4.412 billion MWh across the
two releases. sourceledger adds the source URL, release vintage, and raw checksum to
every output row. The release folder contains the two derived CSV files,
`datapackage.json`, and `SHA256SUMS`.

The source tables are from Catalyst Cooperative's [PUDL data releases](https://docs.catalyst.coop/pudl/en/v2026.10.0/data_access.html)
under CC-BY-4.0.

From a directory with only the extracted release and sourceledger installed, run:

```sh
sourceledger verify release && sourceledger release --check release
```

The first command checks the CSVs against the Data Package descriptor. The second
checks the release inventory and checksums, including the checksum of the descriptor
that holds the provenance fields.

Open either CSV and compare its `vintage` and `raw_sha256` with the resource's
`sourceledger` entry in `datapackage.json`. The vintage contains the PUDL version DOI.
If your own workflow already downloads PUDL data, use
[`record`](#record-a-file-another-tool-downloaded) to keep that downloader and replace
the example reader with your calculation.
