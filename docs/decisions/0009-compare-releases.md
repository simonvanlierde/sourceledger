# 0009. Compare two releases from their metadata

- Status: accepted
- Date: 2026-12-01

## Context

`revisions OLD_LOG` compares two copies of the fetch log. A recipient of two published releases has no
log: a release holds `datapackage.json`, the data and `SHA256SUMS`. They can check each folder with
`verify`, but nothing tells them which resources changed between the two folders, or whether the input
bytes, the vintage or only the output moved.

We tried what exists, on 2026-12-01, against the two PUDL releases from the
[recipe](../recipes.md#follow-a-publishers-revision-across-two-releases):

- **Hand-diffing `datapackage.json` with `jq`.** `diff <(jq -S . v1/datapackage.json) <(jq -S . v2/datapackage.json)`
  gave 20 lines for one resource. It mixes the fields that matter (`raw_sha256`, `vintage`, `hash`) with
  `retrieved_at`, source URLs and sizes. It cannot pair resources that moved position, and it says nothing
  of an added or removed one.
- **Frictionless tooling.** The [console commands](https://framework.frictionlessdata.io/docs/console/index.html)
  are describe, convert, explore, extract, index, list, publish, query, script and validate. None
  compares two packages. A web search for a diff of two `datapackage.json` files found no tool either.
- **[pudl-diff](https://github.com/catalyst-cooperative/pudl-diff).** It compares the data of two sets of
  Parquet outputs that carry a Data Package descriptor, table by table, row by row and column by column.
  That answers "what changed in the rows", which is the policy question [0007](0007-align-rows-without-comparison-policy.md)
  leaves to each project. It does not answer "which input did this release come from".

## Decision

`sourceledger revisions OLD NEW` compares two releases, each a release folder or a `datapackage.json`, and
`compare_releases()` does the same from Python. It pairs `resources` by `name` and `excluded_inputs`
([0008](0008-excluded-cache-inputs.md)) by ID. Each entry is added, removed, unchanged or changed, and a
changed one names the field and gives both values: the input bytes (`sourceledger.raw_sha256`, or the
excluded input's `sha256` and `bytes`), the `vintage`, or the output `hash`. The command reads the two
descriptors only. It does not compare package-level metadata such as licence, version or authors, and it
does not guess that a renamed resource is the same one.

This stays inside [0005](0005-provenance-core.md) and [0007](0007-align-rows-without-comparison-policy.md):
it reads hash and provenance fields that sourceledger already writes, never rows. Which row changes matter, and
how to align them, stays with each project and `align_rows`.

## Consequences

A recipient can see which resources came from other input bytes with no log and no network. The check is
metadata only: it trusts each `datapackage.json` to describe its folder. That trust is what `verify`
removes, so the chain is `sourceledger verify v1 && sourceledger verify v2 && sourceledger revisions v1 v2`.
The text output says so on its last line.

`revisions` exits 0 when both packages parse, with or without changes, as the log form does. A path that
is no release, or a package that is not JSON or lists no `resources`, exits 3, the code for a missing or
invalid file. One release given alone is a usage error, exit 2.

The `--json` shape is additive: `resources` and `excluded_inputs` lists in place of `revisions`, defined in
`docs/report.schema.json`. A release made before a field existed reports that field as `null` on its side.
A later field in the descriptor means a later field to compare, in the same command.
