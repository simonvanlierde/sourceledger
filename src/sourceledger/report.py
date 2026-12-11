"""Validate, summarise and report on a built dataset: checks, status, attribution, verify and the offline HTML view."""

from __future__ import annotations

import csv
import hashlib
import json
import os
import re
from html import escape
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from sourceledger.builder import (
    _PARQUET_SUFFIX,
    DATAPACKAGE,
    PROCESSED,
    _by_name,
    _listed,
    _parquet_batches,
    _provenance,
    _resource,
    _stamp,
)
from sourceledger.ledger import (
    FETCH_LOG,
    RAW,
    _digest,
    _is_record,
    _last_records,
    _open_regular,
    _sha256,
    current_record,
    without_query,
)
from sourceledger.manifest import (
    _SHA256,
    FILE_FORMAT,
    IMPLEMENTED,
    UNIMPLEMENTED,
    Source,
    _check_output_format,
    _check_table_fields,
    _vintage,
    implemented,
    output_name,
    printable,
    raw_name,
    select,
)

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping


def _terms_problems(source: Source) -> list[str]:
    """What an implemented source is missing of its reuse terms: in the publisher's words, and machine-readable."""
    sid, problems = source["id"], []
    if not (source.get("terms") and source.get("terms_url")):
        problems.append(f"{sid}: needs both terms and terms_url; record the publisher's reuse terms and where they are")
    license_ = source.get("license")
    if not (isinstance(license_, str) and license_.strip()):
        problems.append(f"{sid}: no license; give the SPDX id of the terms, or LicenseRef-<name> for custom ones")
    if not isinstance(source.get("redistribute"), bool):
        problems.append(f"{sid}: redistribute must be true or false: may the raw file be republished?")
    return problems


def validate(
    sources: list[Source],
    *,
    raw: Path = RAW,
    processed: Path = PROCESSED,
    only: Collection[str] | None = None,
    output_format: str = "csv",
    name: str | None = None,
) -> list[str]:
    """Check the published output against the manifest and the fetch records, and return one string per problem.

    `only` restricts the checks to those source ids, and skips the two that concern the whole
    output: files no source owns, and the package's list of sources. Raises ValueError for an
    id the manifest does not have.
    `output_format` must match the build: CSV by default, or Parquet (needs the parquet extra).
    `name`, the package name sources.toml sets, must be the one datapackage.json has; None skips
    that check, since the fallback names differ between checkouts.
    """
    _check_output_format(output_format)
    selected = select(sources, only)
    problems = []
    listed = _listed(processed / DATAPACKAGE)
    outputs = {output_name(source, output_format) for source in sources}
    # Output of a source since removed or renamed would otherwise pass as published data.
    # A `.NAME.<random>.part` is the temp file of a build that was killed or is still running.
    if only is None:
        ids = {source["id"] for source in sources}
        problems += [
            f"{out.as_posix()}: output_format is {output_format!r}; "
            "build again, or validate with the format it was built in"
            if out.stem in ids and out.suffix in (".csv", ".parquet")
            else f"{out.as_posix()}: no source {out.stem!r} in sources.toml, and {processed.as_posix()}/ holds "
            "only build outputs; delete it, or keep the file elsewhere, as data/extra/"
            for out in sorted(processed.glob("*"))
            if out.is_file() and out.name != DATAPACKAGE and out.name not in outputs and not out.match(".*.part")
        ]
    for source in selected:
        sid, status = source["id"], source.get("status")
        out = processed / output_name(source, output_format)
        if status == UNIMPLEMENTED:
            if out.name.lower() != DATAPACKAGE and out.exists():
                problems.append(f"{sid}: status is unimplemented, but {out.as_posix()} exists")
            continue
        if status != IMPLEMENTED:
            problems.append(f"{sid}: status must be {IMPLEMENTED!r} or {UNIMPLEMENTED!r}, not {status!r}")
            continue
        problems += _terms_problems(source)
        problems += _output_problems(source, raw, out, listed.get(sid))
    return problems + _package_problems(sources, processed, only, output_format, name)


def _built_from(stamp: dict[str, Any], fields: dict[str, Any]) -> bool:
    """Whether a resource's `sourceledger` block names this log line: its bytes and how they came in."""
    logged = {
        "raw_sha256": fields.get("sha256"),
        "retrieved_at": fields.get("retrieved_at"),
        "final_url": fields.get("final_url", ""),
        "recorded_at": fields.get("recorded_at") or None,  # the block leaves both out when empty
        "parameters": fields.get("parameters") or None,
    }
    return all(stamp.get(key) == value for key, value in logged.items())


def _output_problems(source: Source, raw: Path, out: Path, resource: dict[str, Any] | None) -> list[str]:
    """Whether one built file and its metadata still match the current fetch."""
    provenance = resource.get("sourceledger") if resource is not None else None
    revision = provenance.get("build_revision") if isinstance(provenance, dict) else None
    build_revision = revision if isinstance(revision, str) and revision.strip() else None
    try:
        _check_table_fields(source)
        record = current_record(source, raw)
        if source.get("format") == FILE_FORMAT:
            expected = _resource(source, record, [], out, build_revision=build_revision)
            problems = []
            if expected["hash"] != f"sha256:{record.sha256}":
                problems.append(f"{out.as_posix()}: differs from the fetched file; re-run build")
            if resource is not None and (type(resource.get("bytes")) is not int or resource != expected):
                package = (out.parent / DATAPACKAGE).as_posix()
                problems.append(f"{package} describes an earlier build of {out.as_posix()}; re-run build")
            return problems
        rows, stale = _scan(out, _stamp(record))
    except (OSError, ValueError, csv.Error) as error:
        return [one_line(error)]
    problems = []
    if not rows:
        problems.append(f"{out.as_posix()}: no rows")
    if stale:
        problems.append(f"{out.as_posix()}: rows come from an earlier fetch than {raw_name(source)}; re-run build")
    # The rows' stamp misses a record of the same bytes for another request; the package's block does not.
    elif resource is not None and provenance != _provenance(source, record, build_revision=build_revision):
        problems.append(
            f"{(out.parent / DATAPACKAGE).as_posix()} describes an earlier fetch of {raw_name(source)}; re-run build"
        )
    return problems


def _scan(out: Path, stamp: dict[str, str]) -> tuple[bool, bool]:
    """Whether an output has rows, and whether any of them has another stamp."""
    rows = stale = False
    if out.suffix == _PARQUET_SUFFIX:
        for batch in _parquet_batches(out):
            rows = rows or bool(batch.num_rows)
            if not stale:
                stale = any(
                    column not in batch.schema.names
                    or any(value != expected for value in batch.column(column).to_pylist())
                    for column, expected in stamp.items()
                )
        return rows, stale
    with out.open(newline="", encoding="utf-8") as fh:
        reader = csv.reader(fh)
        header = next(reader, [])
        where = {name: i for i, name in enumerate(header)}  # a repeated name keeps its last column, as in DictReader
        wanted = [(where.get(column), expected) for column, expected in stamp.items()]
        # Read to the end even once stale, so damage anywhere in the table is reported.
        for row in reader:
            if not row:  # a blank line, which DictReader skips too
                continue
            rows = True
            stale = stale or any(i is None or i >= len(row) or row[i] != expected for i, expected in wanted)
    return rows, stale


def _package_problems(
    sources: list[Source], processed: Path, only: Collection[str] | None, output_format: str, name: str | None
) -> list[str]:
    """Whether datapackage.json lists exactly the implemented sources, each with its current output.

    With `only`, whether it lists those of them, each with its current output.
    """
    path = processed / DATAPACKAGE
    expected = {source["id"]: source for source in implemented(sources)}
    checked = expected.keys() if only is None else expected.keys() & set(only)
    try:
        package = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return [f"{path.as_posix()} is missing; re-run build"] if checked else []
    except ValueError as error:
        return [f"{path.as_posix()} is not JSON ({error}); re-run build"]
    if not isinstance(package, dict) or not isinstance(package.get("resources"), list):
        return [f"{path.as_posix()} has no list of resources; re-run build"]
    listed = _by_name(package)
    problems = []
    if name is not None and package.get("name") != name:
        problems.append(f"{path.as_posix()} names the package {package.get('name')!r}, not {name!r}; re-run build")
    if only is None and listed.keys() != expected.keys():
        names = sorted(map(str, listed))
        return [
            *problems,
            f"{path.as_posix()} lists {names}, not the implemented sources {sorted(expected)}; re-run build",
        ]
    for sid in sorted(checked):
        out = processed / output_name(expected[sid], output_format)
        if sid not in listed:
            problems.append(f"{path.as_posix()} does not list {sid}; re-run build")
        # File outputs already have their full resource checked by _output_problems.
        elif (
            expected[sid].get("format") != FILE_FORMAT
            and out.exists()
            and (
                listed[sid].get("path"),
                type(listed[sid].get("bytes")),
                listed[sid].get("bytes"),
                listed[sid].get("hash"),
            )
            != (out.name, int, out.stat().st_size, f"sha256:{_digest(out)}")
        ):
            problems.append(f"{path.as_posix()} describes an earlier build of {out.as_posix()}; re-run build")
    return problems


def _yes_no(value: object, unknown: str = "?") -> str:
    """`redistribute` as yes or no, or `unknown` when it is neither true nor false.

    A damaged package can hold any JSON there.
    """
    if not isinstance(value, bool):
        return unknown
    return "yes" if value else "no"


def status(sources: list[Source], *, log: Path = FETCH_LOG) -> list[str]:
    """One line per source, from the manifest and the fetch log only: no network, no raw files.

    Each line gives the id, the status, the vintage, when the version last logged was fetched
    (or `never`; `recorded <time>` for a file `record()` took in with no download time), the
    start of its SHA-256, the licence, and whether the raw file may be republished.
    """
    width = max((len(s["id"]) for s in sources), default=0)
    return [
        "  ".join(
            [
                f"{r['source_id']:<{width}}",
                f"{r['status']!s:<13}",
                r["vintage"],
                "never" if r["retrieved_at"] is None else r["retrieved_at"] or f"recorded {r['recorded_at']}",
                (r["sha256"] or "-")[:12],
                str(r["license"] or "-"),
                f"redistribute={_yes_no(r['redistribute'])}",
            ]
        )
        for r in status_records(sources, log=log)
    ]


def status_records(sources: list[Source], *, log: Path = FETCH_LOG) -> list[dict[str, Any]]:
    """Manifest status and the last logged fetch, with nulls for missing information."""
    last = _last_records(log)
    return [
        {
            "source_id": source["id"],
            "status": str(source["status"]) if source.get("status") is not None else None,
            "vintage": _vintage(source),
            "retrieved_at": last.get(source["id"], {}).get("retrieved_at"),
            "recorded_at": last.get(source["id"], {}).get("recorded_at"),
            "sha256": last.get(source["id"], {}).get("sha256"),
            "license": str(source["license"]) if source.get("license") else None,
            "redistribute": source.get("redistribute") if isinstance(source.get("redistribute"), bool) else None,
        }
        for source in sources
    ]


# Only ASCII whitespace: a no-break space, as in "10 000 €", is part of the publisher's words.
_MD_SPACE = re.compile(r"[\t\n\v\f\r ]+")


def _md_cell(value: object) -> str:
    """A value as one Markdown table cell: on one line, with its pipes escaped."""
    return _MD_SPACE.sub(" ", str(value)).strip(" ").replace("|", "\\|")


def attribution(sources: list[Source]) -> list[str]:
    """The implemented sources as the lines of a Markdown table, in manifest order.

    One row per source: its name (or id), the terms in the publisher's words, the licence,
    where the terms are stated, and whether the raw file may be republished. For a
    dataset's README or release notes.
    """
    lines = ["| Source | Terms | Licence | Terms URL | Redistribute |", "| --- | --- | --- | --- | --- |"]
    for source in implemented(sources):
        values = [
            source.get("name", source["id"]),
            source.get("terms", ""),
            source.get("license", ""),
            source.get("terms_url", ""),
            _yes_no(source.get("redistribute")),
        ]
        lines.append("| " + " | ".join(map(_md_cell, values)) + " |")
    return lines


# A received folder's SHA256SUMS or datapackage.json is read whole; a larger one is refused, not loaded.
RECEIVED_MAX_BYTES = 64 * 1024 * 1024


# A SHA256SUMS line is about 100 bytes, so under RECEIVED_MAX_BYTES it lists over half a million files.
SUMS = "SHA256SUMS"


def read_received(path: Path) -> bytes:
    """The bytes of a metadata file in someone else's folder; ValueError when it is not a regular file of bounded size.

    Checked on the open file, not the name, so a pipe swapped in after a check cannot hang the read,
    and a link to /dev/zero cannot fill memory. FileNotFoundError when it is missing.
    """
    with _open_regular(path) as (fh, _):
        data = fh.read(RECEIVED_MAX_BYTES + 1)
    if len(data) > RECEIVED_MAX_BYTES:
        msg = f"{path.as_posix()} is larger than {RECEIVED_MAX_BYTES:,} bytes"
        raise ValueError(msg)
    return data


# Written by Finder, Explorer and Windows when someone opens the folder; none holds data. An AppleDouble
# `._*` file can hold any bytes, so it is not here.
_OS_JUNK = frozenset({".DS_Store", "Thumbs.db", "desktop.ini"})


def _files(folder: Path) -> list[str]:
    """Every file under `folder` but SHA256SUMS and OS junk, as sorted paths with `/`."""
    return sorted(
        p.relative_to(folder).as_posix()
        for p in folder.rglob("*")
        if p.is_file() and p != folder / SUMS and p.name not in _OS_JUNK
    )


def has_sums(folder: Path) -> bool:
    """Whether `folder` has a SHA256SUMS to check; a dangling link counts, so it is reported, not skipped."""
    return os.path.lexists(folder / SUMS)


def _inside(file: Path, folder: Path) -> bool:
    """Whether `file` resolves to a path in `folder`; False when it cannot be resolved."""
    try:
        return file.resolve().is_relative_to(folder.resolve())
    except (OSError, ValueError, RuntimeError):  # ValueError: a NUL in the name; RuntimeError: a loop, on Python 3.12
        return False


def _sums_problems(folder: Path) -> list[str]:
    """Whether SHA256SUMS lists every other file in `folder`, each with its current SHA-256."""
    path = folder / SUMS
    try:
        text = read_received(path).decode()
    except FileNotFoundError:
        return [f"{path.as_posix()} is missing"]
    except UnicodeDecodeError:
        return [f"{path.as_posix()} is not UTF-8 text"]
    except ValueError as refused:
        return [str(refused)]
    problems, listed = [], set()
    for number, line in enumerate(text.splitlines(), 1):
        match = re.fullmatch(r"([0-9a-f]{64}) [ *](.+)", line)
        if not match:
            problems.append(f"{path.as_posix()}: line {number} is not `<sha256> *<path>`")
            continue
        digest, name = match.groups()
        name = re.sub(r"^(?:\./)+", "", name)  # as `find . -exec sha256sum` writes it
        listed.add(name)
        file = folder / name
        if leaves_folder(name) or not _inside(file, folder):
            problems.append(f"{path.as_posix()}: {name!r} is not a file in {folder.as_posix()}")
        elif not file.is_file():
            problems.append(f"{file.as_posix()} is listed in {SUMS} but missing")
        elif _digest(file) != digest:
            problems.append(f"{file.as_posix()} does not match its SHA-256 in {SUMS}")
    problems += [
        f"{(folder / name).as_posix()} is not listed in {SUMS}" for name in _files(folder) if name not in listed
    ]
    return problems


def verify(folder: Path, *, external_inputs: Mapping[str, Path] | None = None) -> list[str]:
    """Check a published dataset against its datapackage.json, offline, and return one string per problem.

    Each resource's file must be inside `folder` and match the `bytes` (when given) and the
    `hash` (`sha256:<hex>`) the package lists. When the folder has a SHA256SUMS, as `release`
    writes, every file in the folder must be listed there with its current SHA-256, so a file
    added after the release is a problem; without one, only the listed files are checked.
    Raises OSError when the package is missing; a package that is not JSON is a problem.
    The problems hold names from the folder as they are: pass each through `printable` before
    it goes to a terminal.

    With `external_inputs`, map each excluded source id to a local file to check against
    its published fingerprint. Without it, verify only the files shipped in the folder.
    """
    sums = _sums_problems(folder) if has_sums(folder) else []
    try:
        package = _read_package(folder / DATAPACKAGE)
    except ValueError as refused:
        return [str(refused), *sums]
    problems = [p for r in package["resources"] for p in _file_problems(folder, r if isinstance(r, dict) else {})]
    if external_inputs is not None:
        problems.extend(_excluded_input_problems(package.get("excluded_inputs", {}), external_inputs))
    return problems + sums


def flattened(folder: Path) -> bool:
    """Whether `folder` has no `data/` and each resource file missing from it is a `data/` file at its top instead.

    Zenodo keeps no folders, so a release uploaded file by file rather than as one zip loses `data/`.
    """
    if (folder / "data").is_dir():
        return False
    try:
        resources = _read_package(folder)["resources"]
    except (OSError, ValueError):
        return False
    names = [r.get("path") for r in resources if isinstance(r, dict)]
    missing = [
        PurePosixPath(n) for n in names if isinstance(n, str) and not leaves_folder(n) and not (folder / n).is_file()
    ]
    return bool(missing) and all(p.parent == PurePosixPath("data") and (folder / p.name).is_file() for p in missing)


def compare_releases(old: Path, new: Path) -> dict[str, list[dict[str, Any]]]:
    """Compare two releases by their metadata: which resources and excluded inputs were added, removed or changed.

    `old` and `new` are each a release folder or a `datapackage.json`. Resources pair by `name` and
    compare `sourceledger.raw_sha256`, `sourceledger.vintage`, `hash` and a hash of `schema`, which
    changes with declared `table_fields` even when a copied file's bytes do not. Excluded inputs pair by
    id and compare `sha256` and `bytes`. Entries come in `new` order, then the removed ones in `old` order. Each
    entry has `status` (added, removed, unchanged or changed) and `changes`: `{field: {"old", "new"}}`,
    empty unless changed. No file is read except the two packages, so run `verify` on each folder to
    check its files. Raises OSError when a package cannot be read, and ValueError for invalid JSON or
    comparison metadata.
    """
    before, after = _read_package(old), _read_package(new)
    return {
        "resources": _compare(_by_resource(before, old), _by_resource(after, new), "name"),
        "excluded_inputs": _compare(_excluded(before, old), _excluded(after, new), "id"),
    }


def is_release(path: Path) -> bool:
    """Recognize a release folder or descriptor while allowing any filename for a fetch log."""
    try:
        if (path / DATAPACKAGE).is_file():
            return True
        return path.name == DATAPACKAGE and not _is_record(_read_package(path))
    except (OSError, ValueError, RecursionError):
        return False


def _read_package(path: Path) -> dict[str, Any]:
    """The parsed datapackage.json of a release folder or at `path`, with a list of resources."""
    file = path / DATAPACKAGE if path.is_dir() else path
    package = _parsed(file)
    if not isinstance(package, dict) or not isinstance(package.get("resources"), list):
        msg = f"{file.as_posix()} has no list of resources"
        raise ValueError(msg)  # noqa: TRY004  # a bad value in the file, not a bad argument type
    return package


def _parsed(file: Path) -> object:
    """The JSON in `file`, read as `read_received` does; ValueError when it is not UTF-8 JSON of a readable depth."""
    try:
        return json.loads(read_received(file).decode())
    except UnicodeDecodeError as error:
        msg = f"{file.as_posix()} is not UTF-8 text"
        raise ValueError(msg) from error
    except json.JSONDecodeError as error:
        msg = f"{file.as_posix()} is not valid JSON: {error}"
        raise ValueError(msg) from error
    except RecursionError as error:
        msg = f"{file.as_posix()} is nested too deeply"
        raise ValueError(msg) from error


def _comparison_text(value: object, field: str, label: str) -> str | None:
    """A comparison field as text or null. Raise ValueError for another type."""
    if value is None or isinstance(value, str):
        return value
    msg = f"{label}: {field} must be a string or null"
    raise ValueError(msg)


def _by_resource(package: dict[str, Any], path: Path) -> dict[str, dict[str, Any]]:
    """Each resource's compared fields by name. Raise ValueError for invalid fields or duplicate names."""
    found: dict[str, dict[str, Any]] = {}
    for resource in package["resources"]:
        name = resource.get("name") if isinstance(resource, dict) else None
        if not isinstance(name, str) or name in found:
            msg = f"{path.as_posix()}: resource name {name!r} is missing or repeated"
            raise ValueError(msg)
        label = f"{path.as_posix()}: resource {name!r}"
        stamp = resource.get("sourceledger", {})  # absent in a package sourceledger did not build
        if not isinstance(stamp, dict):
            msg = f"{label}: sourceledger must be an object"
            raise ValueError(msg)  # noqa: TRY004  # a bad value in the file, not a bad argument type
        found[name] = {
            "raw_sha256": _comparison_text(stamp.get("raw_sha256"), "raw_sha256", label),
            "vintage": _comparison_text(stamp.get("vintage"), "vintage", label),
            "hash": _comparison_text(resource.get("hash"), "hash", label),
            "schema": _schema_digest(resource.get("schema")),
        }
    return found


def _schema_digest(schema: object) -> str | None:
    """`sha256:` and the hash of the schema as sorted, compact JSON, or None without one."""
    if schema is None:
        return None
    text = json.dumps(schema, sort_keys=True, separators=(",", ":"))
    return f"sha256:{hashlib.sha256(text.encode()).hexdigest()}"


def _excluded(package: dict[str, Any], path: Path) -> dict[str, dict[str, Any]]:
    """Each excluded input's `sha256` and `bytes` by id. Raise ValueError for invalid fields."""
    listed = package.get("excluded_inputs", {})
    if not isinstance(listed, dict):
        msg = f"{path.as_posix()}: excluded_inputs must be an object"
        raise ValueError(msg)  # noqa: TRY004  # a bad value in the file, not a bad argument type
    found = {}
    for sid, fingerprint in listed.items():
        label = f"{path.as_posix()}: excluded input {sid!r}"
        if not isinstance(fingerprint, dict):
            msg = f"{label} must be an object"
            raise ValueError(msg)  # noqa: TRY004  # a bad value in the file, not a bad argument type
        fields = fingerprint
        size = fields.get("bytes")
        if size is not None and (type(size) is not int or size < 0):
            msg = f"{label}: bytes must be a non-negative integer or null"
            raise ValueError(msg)
        found[sid] = {"sha256": _comparison_text(fields.get("sha256"), "sha256", label), "bytes": size}
    return found


def _compare(old: dict[str, dict[str, Any]], new: dict[str, dict[str, Any]], key: str) -> list[dict[str, Any]]:
    """One entry per name in `new`, then per name only in `old`."""
    entries = []
    for name in [*new, *(n for n in old if n not in new)]:
        if name not in old:
            entries.append({key: name, "status": "added", "changes": {}})
        elif name not in new:
            entries.append({key: name, "status": "removed", "changes": {}})
        else:
            fields = {**old[name], **new[name]}
            changes = {
                f: {"old": old[name].get(f), "new": new[name].get(f)}
                for f in fields
                if old[name].get(f) != new[name].get(f)
            }
            entries.append({key: name, "status": _CHANGED if changes else _UNCHANGED, "changes": changes})
    return entries


_HASHES = ("raw_sha256", "sha256", "hash", "schema")
_CHANGED, _UNCHANGED = "changed", "unchanged"


def _shown(field: str, value: object) -> str:
    """A changed value for one text line: a hash cut to 12 characters, a size with commas."""
    if value is None:
        return "none"
    if isinstance(value, int) and not isinstance(value, bool):
        return f"{value:,}"
    text = printable(str(value))
    return text.removeprefix("sha256:")[:12] if field in _HASHES else text


def _entry_line(entry: dict[str, Any], key: str) -> str:
    """`added NAME`, `removed NAME` or `changed NAME: field old -> new; ...`."""
    name = printable(entry[key])
    if entry["status"] != _CHANGED:
        return f"{entry['status']} {name}"
    moves = "; ".join(
        f"{field} {_shown(field, c['old'])} -> {_shown(field, c['new'])}" for field, c in entry["changes"].items()
    )
    return f"changed {name}: {moves}"


def comparison_lines(result: dict[str, list[dict[str, Any]]]) -> list[str]:
    """The text of `compare_releases`: each changed resource, then the excluded inputs."""
    resources = [e for e in result["resources"] if e["status"] != _UNCHANGED]
    lines = [_entry_line(e, "name") for e in resources] or ["no resource changed"]
    excluded = result["excluded_inputs"]
    if excluded:
        counts = {s: sum(e["status"] == s for e in excluded) for s in (_UNCHANGED, _CHANGED, "added", "removed")}
        said = ", ".join(f"{n:,} {s}" for s, n in counts.items() if n)
        noun = "excluded input" if len(excluded) == 1 else "excluded inputs"
        lines.append(f"{len(excluded):,} {noun}: {said}")
        lines.extend(f"  {_entry_line(e, 'id')}" for e in excluded if e["status"] != _UNCHANGED)
    return lines


def _excluded_input_problems(records: object, inputs: Mapping[str, Path]) -> list[str]:
    """Check only paths supplied by the caller. A received package supplies fingerprints and ids."""
    if not isinstance(records, dict):
        return ["datapackage.json: excluded_inputs must be an object"]
    problems = [f"{sid}: no excluded input in datapackage.json" for sid in sorted(inputs.keys() - records.keys())]
    for sid, fields in records.items():
        if not isinstance(fields, dict):
            problems.append(f"{sid}: invalid excluded input fingerprint")
            continue
        digest, size = fields.get("sha256"), fields.get("bytes")
        if not isinstance(digest, str) or not _SHA256.fullmatch(digest) or type(size) is not int or size < 0:
            problems.append(f"{sid}: invalid excluded input fingerprint")
            continue
        path = inputs.get(sid)
        if path is None:
            problems.append(f"{sid}: no path supplied for excluded input")
            continue
        try:
            with _open_regular(path) as (stream, info):
                if info.st_size != size:
                    problems.append(f"{sid}: excluded input does not match its byte count")
                elif _sha256(stream) != digest:
                    problems.append(f"{sid}: excluded input does not match its SHA-256")
        except ValueError:
            problems.append(f"{sid}: excluded input must be a regular file")
        except OSError:
            problems.append(f"{sid}: could not read the excluded input")
    return problems


def leaves_folder(name: str) -> bool:
    """Whether a package's resource path is a URL, absolute, or climbs out, on any platform's reading of it."""
    windows = PureWindowsPath(name)  # also splits on "/"
    absolute = PurePosixPath(name).is_absolute() or bool(windows.anchor)  # also "C:x" and "\\x"
    return bool(urlsplit(name).scheme) or absolute or os.pardir in windows.parts


def _file_problems(folder: Path, resource: dict[str, Any]) -> list[str]:
    """Whether one resource's file is in `folder`, with the size and SHA-256 the package lists."""
    name = resource.get("path")
    # The package comes from someone else, so a path may not point outside the folder.
    if not isinstance(name, str) or leaves_folder(name):
        return [f"{(folder / DATAPACKAGE).as_posix()}: resource path {name!r} is not a file in {folder.as_posix()}"]
    file = folder / name
    if not file.is_file():
        return [f"{folder.as_posix()}: resource {name!r} is missing"]
    # A symlink inside the folder can still lead out of it.
    if not file.resolve().is_relative_to(folder.resolve()):
        return [f"{(folder / DATAPACKAGE).as_posix()}: resource path {name!r} is not a file in {folder.as_posix()}"]
    problems = []
    size = file.stat().st_size
    # Not isinstance: bool is an int subclass, so `"bytes": true` would pass for a 1-byte file.
    if (listed := resource.get("bytes")) is not None and (type(listed) is not int or listed != size):
        shown = f"{listed:,}" if type(listed) is int else repr(listed)  # from someone else's file
        problems.append(f"{file.as_posix()} is {size:,} bytes, not the {shown} the package lists")
    expected = resource.get("hash")
    if not (isinstance(expected, str) and expected.lower().startswith("sha256:")):
        problems.append(f"{file.as_posix()}: the package lists no sha256 hash to check it against")
        return problems
    digest = _digest(file)
    if f"sha256:{digest}" != expected.lower():
        problems.append(f"{file.as_posix()} hashes to sha256:{digest[:12]}, not the hash the package lists")
    return problems


def one_line(error: Exception) -> str:
    """One line for an expected failure: a missing file by name, anything else as raised."""
    if isinstance(error, FileNotFoundError) and error.filename:
        return f"{Path(error.filename).as_posix()} is missing"
    return str(error)


def _url(value: object, empty: str) -> str:
    """Display HTTP URLs without user information, query parameters or fragments; `empty` when there is none."""
    if value in ("", None):
        return empty
    try:
        url = urlsplit(str(value))
        if url.scheme in ("http", "https") and url.hostname:
            return without_query(str(value))
    except ValueError:
        pass
    return "omitted: not an HTTP URL"


def _times(stamp: dict[str, object]) -> dict[str, object]:
    """When the bytes were fetched; for a file another tool downloaded, when it says it did and when it was recorded."""
    if not stamp.get("recorded_at"):
        return {"Fetched at": stamp.get("retrieved_at", "not stated")}
    return {
        "Downloaded by another tool at": stamp.get("retrieved_at") or "not stated by that tool",
        "Recorded at": stamp["recorded_at"],
    }


def _parameters(stamp: dict[str, object]) -> dict[str, object]:
    """The request a recorded file answered, one `name=value` each; nothing for a fetched file."""
    parameters = stamp.get("parameters")
    if not isinstance(parameters, dict) or not parameters:
        return {}
    return {
        "Request parameters": _Markup(" ".join(f"<code>{escape(f'{k}={v}')}</code>" for k, v in parameters.items()))
    }


class _Markup(str):
    """A value already escaped into HTML."""

    __slots__ = ()


# For what the manifest leaves out: says where to add it.
_UNSTATED = "not stated in sources.toml"


# Fields that hold free text from the manifest, which may be right-to-left or hold a bidi control.
_FREE_TEXT = frozenset({"Vintage", "Licence", "Terms"})


def _fields(values: dict[str, object]) -> str:
    return (
        "<dl>"
        + "".join(
            f"<dt>{escape(key)}</dt><dd{' dir="auto"' if key in _FREE_TEXT else ''}>"
            f"{value if isinstance(value, _Markup) else escape(str(value))}</dd>"
            for key, value in values.items()
        )
        + "</dl>"
    )


def report(sources: list[Source], *, processed: Path = PROCESSED, log: Path = FETCH_LOG) -> str:
    """Return standalone HTML describing built outputs, their sources and integrity checks.

    Reads the package, its files and the fetch log without network access or including raw
    data. Metadata is escaped; URLs omit user information, queries and fragments. Header
    names and values are omitted. Free-text names, request parameters and terms must be reviewed before sharing.
    Expected input errors raise OSError or ValueError before any HTML is returned.
    Missing fetch records and stale or changed outputs are described in the report.
    """
    package = _parsed(processed / DATAPACKAGE)
    resources = package.get("resources") if isinstance(package, dict) else None
    if not isinstance(resources, list) or not all(isinstance(r, dict) for r in resources):
        msg = "datapackage.json needs a list of resource objects; re-run build"
        raise ValueError(msg)
    for resource in resources:
        name = resource.get("path")
        if not isinstance(name, str) or leaves_folder(name):
            msg = "datapackage.json resource paths must be relative files inside the dataset"
            raise ValueError(msg)
    records = _last_records(log)
    problems = verify(processed)
    listed = sorted(str(resource.get("name")) for resource in resources)
    expected = sorted(source["id"] for source in implemented(sources))
    if listed != expected:
        problems.append(f"The package lists {listed}, not the implemented sources {expected}; re-run build")
    by_id = {source["id"]: source for source in sources}
    sections, index = [], []
    for number, resource in enumerate(resources):
        sid = str(resource.get("name", "unnamed"))
        source = by_id.get(sid, {})
        stamp = resource.get("sourceledger")
        stamp = stamp if isinstance(stamp, dict) else {}
        latest = records.get(sid)
        if not source:
            problems.append(f"{sid}: source is missing from the manifest")
        if latest is None:
            problems.append(f"{sid}: no fetch record in the log")
        elif not _built_from(stamp, latest):
            problems.append(f"{sid}: output was built from an earlier fetch; re-run build")
        origins = resource.get("sources")
        built_url = (
            origins[0].get("path") if isinstance(origins, list) and origins and isinstance(origins[0], dict) else None
        )
        if source and (
            built_url != source.get("url") or stamp.get("vintage") != str(source.get("vintage", "not stated"))
        ):
            problems.append(f"{sid}: manifest differs from the last build; re-run fetch and build")
        file_fields = {
            "File": resource.get("path", "not stated"),
            "Size in bytes": resource.get("bytes", "not stated"),
            "SHA-256 of the output": resource.get("hash", "not stated"),
        }
        source_fields = {
            "URL": _url(source.get("url", ""), _UNSTATED),
            **_times(stamp),
            **_parameters(stamp),
            "Vintage": stamp.get("vintage", "not stated"),
            "SHA-256 of the downloaded file": stamp.get("raw_sha256", "not stated"),
            "Served from": _url(stamp.get("final_url", ""), "the URL above"),
            "Licence": source.get("license", _UNSTATED),
            "Terms": source.get("terms", _UNSTATED),
            "Terms URL": _url(source.get("terms_url", ""), _UNSTATED),
            "Raw redistribution allowed": _yes_no(stamp.get("redistribute"), _UNSTATED),
        }
        sections.append(
            f'<section><h3 id="output-{number}">{escape(sid)}</h3>{_fields(file_fields)}'
            f'<p><a href="#source-{number}">Source of this output</a></p>'
            f'<h4 id="source-{number}" dir="auto">{escape(str(source.get("name", sid)))}</h4>'
            f'{_fields(source_fields)}<p><a href="#outputs">Back to the outputs</a></p></section>'
        )
        index.append(f'<li><a href="#output-{number}">{escape(sid)}</a></li>')
    result = (
        '<div class="result failed"><h2>Integrity problems</h2><ul>'
        + "".join(f"<li>{escape(p)}</li>" for p in problems)
        + "</ul></div>"
        if problems
        else '<div class="result"><h2>Integrity checks passed</h2>'
        "<p>Listed files match their package hashes and sizes.</p></div>"
    )
    return (
        """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy"
content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>Dataset provenance</title>
<style>
:root { color-scheme: light dark; --ink: #243346; --page: #fcfbf8; --link: #215e96; --rule: #ccc;
--ok: #2f6b3a; --bad: #a3281e; }
@media (prefers-color-scheme: dark) { :root { --ink: #e4e8ee; --page: #182231; --link: #9cc7f0; --rule: #4a5a70;
--ok: #8fd19e; --bad: #f2a39b; } }
body { max-width: 72ch; margin: 2rem auto; padding: 0 1rem; color: var(--ink); background: var(--page);
font: 1rem/1.6 Georgia, serif; }
a { color: var(--link); } section { border-top: 1px solid var(--rule); margin-top: 2rem; }
.result { border: 2px solid var(--ok); padding: 0 1rem; } .result.failed { border-color: var(--bad); }
dt { font-weight: bold; } dd { margin: 0 0 1rem; } h1, h2, h3, h4, li, dd { overflow-wrap: anywhere; }
@media (min-width: 40rem) { dl { display: grid; grid-template-columns: 14rem 1fr; gap: 0 1rem; } }
:focus-visible { outline: 2px solid var(--link); outline-offset: 3px; }
@media print { :root { color-scheme: light; --ink: #000; --page: #fff; } section { break-inside: avoid; }
a[href^="#"] { display: none; } }
</style></head><body><main><h1>Dataset provenance</h1>
<p>This report checks file integrity and records where outputs came from.
It does not grant permission to publish data,
prove scientific correctness, or authenticate the package.
Obtain the package and this report from a source you trust.</p>
<p>Source details come from the current manifest; fetch stamps describe the last build.
No raw values or header credentials are included. URLs omit user information, query parameters and fragments.
Review names, request parameters and reuse terms before sharing this report.
URLs that are not HTTP or HTTPS are omitted.</p>
"""
        + result
        + '<h2 id="outputs">Outputs</h2><ul class="outputs">'
        + "".join(index)
        + "</ul>"
        + "".join(sections)
        + "</main></body></html>\n"
    )
