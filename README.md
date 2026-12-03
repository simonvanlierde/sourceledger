# sourceledger

[![python](https://github.com/simonvanlierde/sourceledger/actions/workflows/python.yml/badge.svg)](https://github.com/simonvanlierde/sourceledger/actions/workflows/python.yml)
[![license](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![DOI](https://zenodo.org/badge/DOI/10.5281/zenodo.23460694.svg)](https://doi.org/10.5281/zenodo.23460694)
[![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/simonvanlierde/sourceledger/badge)](https://scorecard.dev/viewer/?uri=github.com/simonvanlierde/sourceledger)
[![OpenSSF Best Practices](https://www.bestpractices.dev/projects/16545/badge)](https://www.bestpractices.dev/projects/16545)
[![CodSpeed](https://img.shields.io/endpoint?url=https://codspeed.io/badge.json)](https://app.codspeed.io/simonvanlierde/sourceledger)

Build a dataset from published files and trace each row back to the exact download it came from.

Suppose a publisher corrects last year's CO₂ figure without changing the download URL.
Can you tell which version your table used? SourceLedger records a checksum (a fingerprint of
the downloaded file) and writes it into each row it builds. When you fetch the revised file,
`validate` flags tables built from the earlier download.

![The 2023 row in the built table carries the same checksum as the downloaded CSV.](docs/assets/row-provenance.svg)

The [revision tutorial](docs/getting-started.md) uses this fictional source. Change the
file and see what validation reports.

Use the command line or [Python](docs/getting-started.md#in-python). SourceLedger reads CSV
(including gzip), JSON and Excel, and can copy files such as rasters or archives unchanged.
Already have a pipeline? [Record files from your downloader](docs/recipes.md#record-a-file-another-tool-downloaded)
or [build with your own reader](docs/recipes.md#write-a-custom-reader).

## Install

SourceLedger needs Python 3.12 or later and runs on Linux, macOS and Windows.
Install the command with [uv](https://docs.astral.sh/uv/), a Python package manager.

```sh
uv tool install sourceledger
```

Without uv, use `pipx install sourceledger` or `pip install sourceledger`.
To use the library in a Python project, run `uv add sourceledger`.

| Extra | Adds | Install |
| --- | --- | --- |
| `xlsx` | Reading Excel files | `uv tool install 'sourceledger[xlsx]'` |
| `parquet` | Writing Parquet outputs | `uv tool install 'sourceledger[parquet]'` |
| `release` | Checking [RO-Crate](https://w3id.org/ro/crate/1.3) and [Croissant](https://docs.mlcommons.org/croissant/) release metadata | `uv tool install 'sourceledger[release]'` |

To add an extra to a Python project, use its name in `uv add 'sourceledger[xlsx]'` or `pip install 'sourceledger[xlsx]'`.
This README follows `main`, including [unreleased features](CHANGELOG.md#unreleased).

## Quick start

In a new directory, save the following as `sources.toml`. It lists one CO₂ source and its reuse terms.
`sourceledger init` also writes a starter file.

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

From that directory, download the source, build the table and check that it matches the download.

```sh
sourceledger fetch &&
sourceledger build &&
sourceledger validate
```

Open `data/processed/co2.csv`. Match a row's `raw_sha256` value to the `sha256` in
`data/fetches.jsonl` to find the URL and date of its download.
`data/processed/datapackage.json` describes the table in [Data Package](https://datapackage.org/) format.

When you're ready to share the dataset, make a release folder. You decide what the terms
allow. SourceLedger lists sources marked `redistribute = false` as excluded in the
release metadata and leaves their files out of the folder.

```sh
sourceledger release release-v1 &&
sourceledger release --check release-v1
```

If someone sent you a release folder, use `sourceledger verify release-v1` to
[check its files offline](docs/secure-use.md#check-a-dataset-you-downloaded).
Use your folder's name in place of `release-v1`.

### What to commit

Commit `sources.toml` and `data/fetches.jsonl`. The log records your downloads without
storing the data. In a fresh clone, run `fetch` before `build` and `validate`.
Fetching again can get newer data from the same URL. Keep a copy of the exact source
files if you need to rebuild an earlier release.

Keep `data/raw/` and `data/processed/` out of git. A local build can contain files
you can't redistribute. [Check the reuse terms before you publish](docs/secure-use.md#check-redistribute-before-you-publish-raw-files).

## Documentation

[Read the documentation](https://simonvanlierde.com/sourceledger/) or start with your task.

- [Share a source history](docs/reference.md#html-provenance-report). Generate an HTML report of the downloads behind the dataset.
- [Match rows across versions](docs/recipes.md#compare-two-versions-by-row-key). Choose the keys and decide which differences matter.
- [Compare two releases](docs/reference.md#comparing-releases). Find which files and excluded inputs changed.
- [Look up a setting or command](docs/reference.md), including [options and exit codes](docs/reference.md#options-output-and-exit-codes).
- [See what the checks prove](docs/assurance-case.md) and [where SourceLedger fits](docs/where-it-fits.md).

## Project status

### Stability

Until 1.0, breaking changes come only in minor versions. They appear in the
[changelog](CHANGELOG.md), with advance warning where practical. This covers `sourceledger`'s
`__all__`, the manifest keys, the fetch records and log formats, and the commands, options,
exit codes and `--json` reports.

Older fetch logs stay readable. Version 0.4.0 cannot read a record written by `record()` or a
record with `parameters`. If you downgrade to 0.4.0, run `fetch` again.

### Roadmap

- An error class per kind of failure in the other stages, under `ValueError` and `OSError`,
  once a caller needs to tell them apart. This will not break code that catches the base classes.
- A review by [pyOpenSci](https://www.pyopensci.org) once the project has users besides
  its own template.

SourceLedger leaves templated, paginated and parallel downloads to other tools.
See the [design decision](docs/decisions/0005-provenance-core.md).

Ideas and requests are welcome as [issues](https://github.com/simonvanlierde/sourceledger/issues).

## Development

From a checkout, use [uv](https://docs.astral.sh/uv/) and [just](https://just.systems/) to run the checks.

```sh
uv sync &&
just check
```

See [Contributing](.github/CONTRIBUTING.md) for git hooks, tests and the docs build.
See [governance](GOVERNANCE.md) for project decisions and [security](.github/SECURITY.md) to report a vulnerability.

## Citation

See [CITATION.cff](CITATION.cff) for how to cite SourceLedger.

## License

MIT. See [LICENSE](LICENSE).
