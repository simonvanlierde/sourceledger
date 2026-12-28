---
title: Check a dataset you received
description: Check a released dataset's files offline, read what each problem line means, and find the source terms.
---

# Check a dataset you received

A dataset released with sourceledger lists every file with its size and SHA-256 checksum.
This page shows how to check your copy against that list, offline, without the producer's
code or environment. It takes about five minutes.

## Get the folder

A Zenodo deposit holds the release as one zip, because Zenodo keeps no folders.
Download the zip from the record page, or with
[zenodo_get](https://gitlab.com/dvolgyes/zenodo_get), which also checks Zenodo's own MD5 sums.
Replace `10.5281/zenodo.N` with the DOI and `release-v1` with the name of the zip:

```sh
uvx zenodo_get 10.5281/zenodo.N
python -m zipfile -e release-v1.zip .
```

The zip unpacks to a folder such as `release-v1`, with `datapackage.json`, `SHA256SUMS`
and a `data/` folder inside it.

## Check the files

Run `verify` on the folder. `uvx` comes with [uv](https://docs.astral.sh/uv/), and
`pipx run sourceledger verify release-v1` works the same way:

```sh
uvx sourceledger verify release-v1
```

`verify` checks each file in `datapackage.json` against its size and SHA-256. It then
checks every file in the folder against `SHA256SUMS`, so a file added after the release
is a problem too. It needs no network and no `sources.toml`. It refuses a path that leads
out of the folder, including through a symlink.

Without sourceledger, run `sha256sum -c SHA256SUMS` inside the folder (on macOS,
`shasum -a 256 -c SHA256SUMS`). It checks the same sums, but it misses a file added
after the release.

## What a pass looks like

```text { .wrap .no-copy }
0 problems
```

The exit code is 0. A folder without `SHA256SUMS` also passes, after the line
`no SHA256SUMS: checked only the files datapackage.json lists`. Then an added file
goes unnoticed, so ask the producer for the missing `SHA256SUMS`.

## What a problem means

`verify` prints one line per problem, then the count, and exits 1.

```text { .wrap .no-copy }
release-v1/data/co2.csv hashes to sha256:bf80e4fe67ff, not the hash the package lists
release-v1/data/co2.csv does not match its SHA-256 in SHA256SUMS
2 problems
```

The file changed after the release. Download the zip again. If it still fails, tell the producer.

```text { .wrap .no-copy }
release-v1/data/raw.csv is not listed in SHA256SUMS
1 problem
```

A file was added after the release. It may be a source file that the producer may not share.
Don't use or pass on that file, and tell the producer.

```text { .wrap .no-copy }
release-v1: resource 'data/co2.csv' is missing
release-v1/data/co2.csv is listed in SHA256SUMS but missing
release-v1/co2.csv is not listed in SHA256SUMS
3 problems
help: the missing files are at the top of the folder, not in data/, as a file-by-file upload leaves them; upload the release as one zip
```

The files were uploaded one by one, so the `data/` folder was lost. Move the data files into
`data/` and run `verify` again. Ask the producer to upload the release as one zip.

An exit code of 3 means `verify` could not check the folder, for example
`error: release-v1/datapackage.json is missing`. Pass the folder that holds `datapackage.json`.

`sourceledger release --check DIR` is not an offline check. Its metadata validators fetch or
open the addresses that the folder's RO-Crate and Croissant files name, so the folder's author
chooses what they read. On a folder you received, use `verify`.

## Find the sources and their terms

Each resource in `datapackage.json` lists the files it was built from (`sources`) and the
terms they come under (`licenses`). Open the file in a text editor, or print both with
[jq](https://jqlang.org/):

```sh
jq '.resources[] | {path, sources, licenses}' release-v1/datapackage.json
```

If the producer shipped an HTML provenance report, it shows the same sources and terms with
the download date and checksum of each file.

## Compare two versions

Check both folders first, then compare them:

```sh
uvx sourceledger verify release-v1 &&
uvx sourceledger verify release-v2 &&
uvx sourceledger revisions release-v1 release-v2
```

It prints one line for each resource that changed, such as
`changed co2: raw_sha256 e50d986c3bed -> 86207c9c0750; hash 1d532186c93a -> 1d24ef1e2f5e`:
the source file and the output both changed. [Comparing releases](reference.md#comparing-releases)
lists every field it compares.

## What the check does not show

A pass shows that your files match the list the producer published. It does not show that the
list itself is genuine: a checksum is not a signature. [What sourceledger's checks establish](assurance-case.md)
says what you still have to trust.

## For producers: a data availability statement

Give readers the DOI and the command. Replace the DOI and folder name with your own:

> The dataset is available at <https://doi.org/10.5281/zenodo.N>. To check the downloaded
> files offline, unzip the archive and run `uvx sourceledger verify release-v1`; see
> <https://simonvanlierde.com/sourceledger/check-a-dataset.html>.
