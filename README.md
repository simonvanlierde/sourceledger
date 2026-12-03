# sourceledger

Build a dataset from published files and trace each row back to its download.

[![python](https://github.com/simonvanlierde/sourceledger/actions/workflows/python.yml/badge.svg)](https://github.com/simonvanlierde/sourceledger/actions/workflows/python.yml)
[![license](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![DOI](https://zenodo.org/badge/DOI/10.5281/zenodo.23460694.svg)](https://doi.org/10.5281/zenodo.23460694)
[![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/simonvanlierde/sourceledger/badge)](https://scorecard.dev/viewer/?uri=github.com/simonvanlierde/sourceledger)
[![OpenSSF Best Practices](https://www.bestpractices.dev/projects/16545/badge)](https://www.bestpractices.dev/projects/16545)
[![CodSpeed](https://img.shields.io/endpoint?url=https://codspeed.io/badge.json)](https://app.codspeed.io/simonvanlierde/sourceledger)

If a publisher corrects a CO₂ figure at the same URL, fetch the file again.
`sourceledger validate` tells you if your table still uses the old file.
Each row carries a checksum that identifies the download it came from.

![The 2023 row in the built table carries the same checksum as the downloaded CSV.](docs/assets/row-provenance.svg)

[Try the revision tutorial](docs/getting-started.md) with the fictional file shown here.

## Install

Requires Python 3.12 or later on Linux, macOS or Windows. Install with [uv](https://docs.astral.sh/uv/).

```sh
uv tool install sourceledger
```

Use `pipx install sourceledger` or `pip install sourceledger` without uv.
For a Python project, run `uv add sourceledger`.

The default install reads CSV (plain or gzip) and JSON. Use
`uv tool install 'sourceledger[xlsx]'` for Excel. Substitute `parquet` to write Parquet
or `release` to check [RO-Crate and Croissant metadata](docs/reference.md#release-formats).
The same extras work with `uv add` and `pip install`.

## Quick start

Save this as `sources.toml` in a new directory.

```toml
[[source]]
id = "co2"
status = "implemented"
url = "https://raw.githubusercontent.com/datasets/co2-ppm/main/data/co2-annmean-mlo.csv"
vintage = "main branch, unversioned"
terms = "ODC-PDDL-1.0 (datasets/co2-ppm package; original data from NOAA GML)"
terms_url = "https://opendatacommons.org/licenses/pddl/"
license = "PDDL-1.0"
redistribute = true
```

Run these commands in the same directory.

```sh
sourceledger fetch &&
sourceledger build &&
sourceledger validate
```

Open `data/processed/co2.csv`. Each row includes the source URL, download date and
`raw_sha256` checksum. Search for that checksum in `data/fetches.jsonl` to find the download in the log.

### Share the dataset

Check the source terms before publishing. The release leaves out files from sources marked
`redistribute = false` and lists them as excluded in its metadata.

```sh
sourceledger release release-v1 &&
sourceledger release --check release-v1
```

Anyone with the folder can [check it offline](docs/secure-use.md#check-a-dataset-you-downloaded)
with `sourceledger verify release-v1`. Replace `release-v1` with the folder's name.

### What to commit

Commit `sources.toml` and `data/fetches.jsonl`. Keep `data/raw/` and `data/processed/`
out of git. A local build can contain files you can't redistribute.

In a fresh clone, run `fetch` before `build`. Fetching again may get newer data from
the same URL. To rebuild an old release, keep the exact source files, not just the log.

## Documentation

[Full documentation](https://simonvanlierde.com/sourceledger/)

- Use [Python](docs/getting-started.md#in-python), [keep your downloader](docs/recipes.md#record-a-file-another-tool-downloaded)
  or [bring your own reader](docs/recipes.md#write-a-custom-reader).
- [Match rows across versions](docs/recipes.md#compare-two-versions-by-row-key) or [compare releases](docs/reference.md#comparing-releases).
- Look up [commands, manifest options and reports](docs/reference.md), or see [what SourceLedger checks](docs/assurance-case.md).

## Project status

### Stability

Until 1.0, breaking changes come only in minor versions. The [changelog](CHANGELOG.md)
lists them, with advance warning where practical. This covers `sourceledger.__all__`, manifest
keys, fetch record and log formats, CLI commands, options, exit codes and JSON reports.

Older fetch logs stay readable. Version 0.4.0 cannot read a record written by `record()` or a
record with `parameters`. If you downgrade to 0.4.0, run `fetch` again.

This README follows `main`, including [unreleased changes](CHANGELOG.md#unreleased).

### Roadmap

See the [roadmap](docs/roadmap.md) or [open an issue](https://github.com/simonvanlierde/sourceledger/issues).

## Development

Run the checks from a checkout with uv and [just](https://just.systems/).

```sh
uv sync &&
just check
```

See [contributing](.github/CONTRIBUTING.md), [governance](GOVERNANCE.md) and [security](.github/SECURITY.md).

## Citation

Cite SourceLedger using [CITATION.cff](CITATION.cff). [MIT license](LICENSE).
