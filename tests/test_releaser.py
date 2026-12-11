"""The release stage: what reaches the folder, what never does, and the checks on it."""

import contextlib
import errno
import hashlib
import importlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from importlib.metadata import version
from pathlib import Path

import pytest
from support import _report, _symlink

import sourceledger
from sourceledger import manifest as manifest_mod
from sourceledger.cli import main
from sourceledger.manifest import implemented

releaser = importlib.import_module("sourceledger.releaser")
report_mod = importlib.import_module("sourceledger.report")

# A column name with a slash, which a Croissant field id must escape.
TABLE = b"year,ducks/ha\n2020,1.5\n2021,2.5\n"
# A restricted table, for the sources whose rows may not be republished either.
SECRET_TABLE = b"year,nests\n2020,7\n"
# The restricted file: bytes that appear in no other output, so a search for them means something.
SECRET = b"\x00restricted-payload\xff\xfe"
AUTHOR = {"@type": "Person", "@id": "https://orcid.org/0000-0002-1825-0097", "givenName": "Ada", "familyName": "Duck"}
CODEMETA: dict[str, object] = {
    "@context": "https://w3id.org/codemeta/3.0",
    "@type": "SoftwareSourceCode",
    "name": "ducks-of-the-dunes",
    "description": "Duck counts on a dune transect",
    "author": [AUTHOR],
    "license": "https://spdx.org/licenses/CC-BY-4.0",
    "version": "1.0.0",
    "datePublished": "2026-11-10",
    "identifier": "https://doi.org/10.5281/zenodo.1234567",
    "url": "https://example.org/ducks",
}
OUT = Path("release")
_ZIP_LINE = "upload it as one zip: python -m zipfile -c release.zip release\n"


def _source(sid: str, url: str, *, redistribute: bool, extra: str = "") -> str:
    return (
        f'[[source]]\nid = "{sid}"\nstatus = "implemented"\nurl = "{url}"\n{extra}'
        f'terms = "terms of {sid}"\nterms_url = "https://example.org/{sid}/terms"\n'
        f'license = "CC0-1.0"\nredistribute = {str(redistribute).lower()}\n\n'
    )


def _write_manifest(
    root: Path,
    *,
    secret_shared: bool = False,
    formats: str = "",
    open_file: str = "",
    secret_table: bool = False,
    head: str = "",
) -> None:
    """`open`, a table anyone may republish, and `secret`, a file whose terms forbid it.

    `open_file` makes `open` a file source of that upstream file instead, and `secret_table`
    makes `secret` a table.
    """
    up = root / "upstream"
    secret_url = (up / ("secret.csv" if secret_table else "secret.bin")).as_uri()
    open_url = (up / (open_file or "open.csv")).as_uri()
    text = head + (f"release_formats = [{formats}]\n\n" if formats else "")
    open_extra = 'name = "Open duck counts"\n' + ('format = "file"\n' if open_file else "")
    text += _source("open", open_url, redistribute=True, extra=open_extra)
    text += _source("secret", secret_url, redistribute=secret_shared, extra="" if secret_table else 'format = "file"\n')
    text += '[[source]]\nid = "later"\nstatus = "unimplemented"\n'
    (root / "sources.toml").write_text(text, encoding="utf-8", newline="")


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A fetched and built project with one shareable and one restricted source; the test runs in it."""
    up = tmp_path / "upstream"
    up.mkdir()
    (up / "open.csv").write_bytes(TABLE)
    (up / "secret.bin").write_bytes(SECRET)
    (up / "twin.bin").write_bytes(SECRET)
    (up / "secret.csv").write_bytes(SECRET_TABLE)
    (tmp_path / "codemeta.json").write_text(json.dumps(CODEMETA), encoding="utf-8")
    _write_manifest(tmp_path)
    monkeypatch.chdir(tmp_path)
    assert [main(["fetch"]), main(["build"])] == [0, 0]
    return tmp_path


@pytest.fixture
def stand_ins(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    """Each metadata validator replaced by a script, `pass` until the test calls the fixture with another.

    A stand-in prints its findings on stdout, separated by `|`.
    """

    def use(rocrate: str = "pass", croissant: str = "pass") -> None:
        for name, script in ((releaser._ROCRATE, rocrate), (releaser._CROISSANT, croissant)):  # noqa: SLF001
            monkeypatch.setitem(releaser._VALIDATORS, name, ("sourceledger", ("-c", script)))  # noqa: SLF001

    monkeypatch.setitem(releaser._FINDINGS, "sourceledger", lambda stdout, _: stdout.split("|") if stdout else [])  # noqa: SLF001
    use()
    return use


def _all_files(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def _release(*args: str) -> int:
    return main(["release", *args])


def _json(capsys: pytest.CaptureFixture[str]) -> dict:
    return json.loads(capsys.readouterr().out)


# The redistribute guarantee: decision 0006's two tests, then the hash pass on its own.


@pytest.mark.parametrize(
    ("extension", "media_type"),
    [("csv", "text/csv"), ("PARQUET", "application/vnd.apache.parquet")],
)
@pytest.mark.usefixtures("stand_ins")
def test_a_declared_file_table_survives_build_validation_and_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], extension: str, media_type: str
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "codemeta.json").write_text(json.dumps(CODEMETA), encoding="utf-8")
    filename = f"open.{extension}"
    upstream = tmp_path / "upstream" / filename
    upstream.parent.mkdir()
    # The Parquet case uses opaque bytes to catch any attempt to parse the file.
    original = TABLE if extension == "csv" else b"opaque bytes"
    upstream.write_bytes(original)
    fields = [{"name": "year", "type": "integer"}, {"name": "ducks/ha", "type": "number", "description": "Count"}]
    manifest = tmp_path / "sources.toml"

    def declare(description: str) -> None:
        manifest.write_text(
            'release_formats = ["croissant"]\n'
            + _source(
                "open",
                upstream.as_uri(),
                redistribute=True,
                extra='format = "file"\ntable_fields = ['
                '{ name = "year", type = "integer" }, '
                f'{{ name = "ducks/ha", type = "number", description = "{description}" }}]\n',
            ),
            encoding="utf-8",
        )

    declare("Count")
    assert [main(["fetch"]), main(["build"]), main(["validate"])] == [0, 0, 0]
    processed = Path("data/processed")
    package = processed / "datapackage.json"
    assert (processed / filename).read_bytes() == original
    (resource,) = json.loads(package.read_bytes())["resources"]
    assert {key: resource[key] for key in ("type", "format", "mediatype", "schema")} == {
        "type": "table",
        "format": extension.lower(),
        "mediatype": media_type,
        "schema": {"fields": fields},
    }
    assert "encoding" not in resource

    declare("Revised count")
    assert main(["validate"]) == 1
    assert _release(str(OUT)) == 1
    assert f"describes an earlier build of data/processed/{filename}" in capsys.readouterr().out
    declare("Count")

    assert _release(str(OUT)) == 0
    released = OUT / "datapackage.json"
    (shipped,) = json.loads(released.read_bytes())["resources"]
    assert shipped == resource | {"path": f"data/{filename}"}
    assert (OUT / "data" / filename).read_bytes() == original
    assert json.loads((OUT / "croissant.json").read_bytes())["recordSet"] == []
    assert _release("--check", str(OUT)) == 0
    released.write_bytes(released.read_bytes().replace(b"Count", b"Total"))
    assert _release("--check", str(OUT)) == 1
    assert "datapackage.json" in capsys.readouterr().out


@pytest.mark.usefixtures("stand_ins")
def test_only_an_exact_true_ships_and_only_implemented_sources_are_split() -> None:
    """Truthy values that are not `true` stay out; planned sources are in neither list; order is kept."""
    values: list[object] = [True, False, "true", 1, None, True]
    sources = [{"id": f"s{n}", "status": "implemented", "redistribute": v} for n, v in enumerate(values)]
    sources.insert(2, {"id": "planned", "status": "planned", "redistribute": True})
    del sources[-2]["redistribute"]
    shipped, excluded = releaser._split(sources)  # noqa: SLF001
    assert [s["id"] for s in shipped] == ["s0", "s5"]
    assert [s["id"] for s in excluded] == ["s1", "s2", "s3", "s4"]


def test_a_restricted_source_never_reaches_the_release(project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """With every format on, no file holds the restricted bytes, and only the RO-Crate names it, as excluded."""
    _write_manifest(project, formats='"ro-crate", "croissant"')
    assert _release(str(OUT), "--json") == 0
    files = _all_files(OUT)
    built = Path("data/processed/secret.bin").read_bytes()
    assert [name for name, data in files.items() if SECRET in data or built in data] == []
    report = _json(capsys)
    assert report["excluded"] == ["secret"]
    assert report["formats"] == {"ro-crate": "written", "croissant": "written"}
    assert sorted(files) == sorted(report["files"])
    assert set(files) == {
        "data/open.csv",
        "datapackage.json",
        "ro-crate-metadata.json",
        "croissant.json",
        "SHA256SUMS",
    }
    assert [name for name, data in files.items() if b"secret" in data] == ["ro-crate-metadata.json"]
    crate = json.loads(files["ro-crate-metadata.json"])
    naming = [entity for entity in crate["@graph"] if "secret" in json.dumps(entity)]
    assert {entity["@id"] for entity in naming} == {"./", "#source-secret", "#fetch-secret"}
    (source,) = [entity for entity in naming if entity["@id"] == "#source-secret"]
    assert source["description"].startswith("Excluded from this release")
    assert {part["@id"] for part in next(e for e in naming if e["@id"] == "./")["hasPart"]} == {"data/open.csv"}


@pytest.mark.usefixtures("stand_ins")
def test_flipping_redistribute_after_build_keeps_the_file_out(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Built while shareable, then marked restricted: the stale build is refused, and the rebuild leaves it out."""
    _write_manifest(project, secret_shared=True)
    assert main(["build"]) == 0
    _write_manifest(project, secret_shared=False)
    assert _release(str(OUT)) == 1
    assert "describes an earlier build of data/processed/secret.bin" in capsys.readouterr().out
    assert not OUT.exists()
    assert main(["build"]) == 0
    assert _release(str(OUT)) == 0
    assert [name for name, data in _all_files(OUT).items() if SECRET in data] == []


@pytest.mark.usefixtures("stand_ins")
def test_the_hash_pass_refuses_restricted_bytes_under_any_name(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A shareable source with the same bytes as a restricted one would carry them out under its own name."""
    _write_manifest(project, open_file="twin.bin")
    Path("data/processed/open.csv").unlink()
    assert [main(["fetch"]), main(["build"])] == [0, 0]
    assert _release(str(OUT)) == 1
    out = capsys.readouterr().out
    assert out.endswith(
        "\nrelease/data/open.bin would hold the bytes of secret, whose redistribute is not true\n1 problem\n"
    )
    assert not OUT.exists()
    assert [p.name for p in project.iterdir() if p.name.startswith(".")] == []


@pytest.mark.usefixtures("project", "stand_ins")
def test_the_hash_pass_holds_when_the_file_list_ships_everything(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The banned bytes come from the manifest, not from the split that chose what to ship."""
    monkeypatch.setattr(releaser, "_split", lambda sources: (implemented(sources), []))
    assert _release(str(OUT)) == 1
    assert capsys.readouterr().out == (
        "release/data/secret.bin would hold the bytes of secret, whose redistribute is not true\n1 problem\n"
    )
    assert not OUT.exists()


def test_the_released_package_is_written_as_build_writes_it(project: Path) -> None:
    """Text outside ASCII stays as it is, in UTF-8, with build's indent and line end."""
    text = (project / "sources.toml").read_text(encoding="utf-8").replace("Open duck counts", "Enten der Dünen")
    (project / "sources.toml").write_text(text, encoding="utf-8")
    assert main(["build"]) == 0
    sourceledger.release(manifest_mod.load_manifest(), OUT)
    released = (OUT / "datapackage.json").read_bytes()
    assert "Enten der Dünen".encode() in released
    assert released == (json.dumps(json.loads(released), indent=2, ensure_ascii=False) + "\n").encode()


@pytest.fixture
def external_project(tmp_path: Path) -> list[manifest_mod.Source]:
    raw = tmp_path / "raw"
    cache = tmp_path / "private-cache.bin"
    cache.write_bytes(SECRET)
    output = tmp_path / "shareable.bin"
    output.write_bytes(b"public output")
    _write_manifest(tmp_path, open_file="open.bin")
    sources = manifest_mod.load_manifest(tmp_path / "sources.toml")
    sourceledger.record(sources[0], output, raw=raw, log=raw / "fetches.jsonl")
    sourceledger.record(sources[1], cache, copy=False, raw=raw, log=raw / "fetches.jsonl")
    sourceledger.build(sources, only=["open"], raw=raw, processed=tmp_path / "processed", name="example")
    return sources


def test_release_verifies_an_excluded_input_without_copying_it(
    tmp_path: Path, external_project: list[manifest_mod.Source], monkeypatch: pytest.MonkeyPatch
) -> None:
    raw, processed, released = (tmp_path / name for name in ("raw", "processed", "release"))
    cache = tmp_path / "private-cache.bin"
    sources, inputs = external_project, {"secret": cache}
    digest = hashlib.sha256(SECRET).hexdigest()
    assert {path.name for path in raw.iterdir()} == {
        ".lock",
        "fetches.jsonl",
        "open.bin",
        "open.bin.fetch.json",
        "secret.bin.external.json",
    }
    log = (raw / "fetches.jsonl").read_text(encoding="utf-8")
    assert digest in log
    assert cache.name not in log
    assert not (processed / "secret.bin").exists()
    with pytest.raises(sourceledger.ReleaseError, match="implemented restricted file source"):
        sourceledger.release(sources, released, raw=raw, processed=processed, external_inputs={"open": cache})
    with pytest.raises(sourceledger.ReleaseError, match=r"datapackage\.json is missing; re-run build"):
        sourceledger.release(
            sources, released, raw=raw, processed=tmp_path / "missing", external_inputs=inputs, dry_run=True
        )
    with pytest.raises(sourceledger.ReleaseError, match="external input is missing from"):
        sourceledger.release(
            sources,
            released,
            raw=raw,
            processed=processed,
            name="example",
            external_inputs=inputs,
            log=tmp_path / "wrong.jsonl",
            dry_run=True,
        )

    cache.write_bytes(b"X" * len(SECRET))
    with pytest.raises(sourceledger.ReleaseError, match="changed since it was recorded"):
        sourceledger.release(
            sources,
            released,
            raw=raw,
            processed=processed,
            name="example",
            external_inputs=inputs,
            log=raw / "fetches.jsonl",
        )
    assert not released.exists()
    cache.write_bytes(SECRET)
    reads = []
    current_record = releaser._current_external_record  # noqa: SLF001

    def track_read(source: manifest_mod.Source, raw_dir: Path, path: Path) -> sourceledger.FetchRecord:
        reads.append(path)
        return current_record(source, raw_dir, path)

    monkeypatch.setattr(releaser, "_current_external_record", track_read)
    sourceledger.release(
        sources,
        released,
        raw=raw,
        processed=processed,
        name="example",
        external_inputs=inputs,
        log=raw / "fetches.jsonl",
    )
    assert reads == [cache]

    package = json.loads((released / "datapackage.json").read_text(encoding="utf-8"))
    assert package["excluded_inputs"] == {"secret": {"sha256": digest, "bytes": len(SECRET)}}
    assert [resource["name"] for resource in package["resources"]] == ["open"]
    assert all(SECRET not in data and cache.name.encode() not in data for data in _all_files(released).values())
    assert sourceledger.verify(released, external_inputs=inputs) == []
    assert sourceledger.verify(released, external_inputs={}) == ["secret: no path supplied for excluded input"]
    cache.write_bytes(b"X" * len(SECRET))
    assert sourceledger.verify(released, external_inputs=inputs) == [
        "secret: excluded input does not match its SHA-256"
    ]
    assert sourceledger.verify(released) == []
    cache.unlink()
    assert sourceledger.verify(released, external_inputs=inputs) == ["secret: could not read the excluded input"]


@pytest.mark.parametrize("phase", ["copy", "check", "hash", "history"])
def test_release_refuses_an_external_input_rerecorded_during_staging(
    tmp_path: Path, external_project: list[manifest_mod.Source], monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    raw, processed, released = (tmp_path / name for name in ("raw", "processed", "release"))
    cache = tmp_path / "private-cache.bin"
    output = tmp_path / "shareable.bin"
    log = raw / "fetches.jsonl"
    copyfile, check = releaser.shutil.copyfile, releaser.check_release
    current = releaser._current_external_record  # noqa: SLF001

    def refresh() -> None:
        cache.write_bytes(output.read_bytes())
        sourceledger.record(external_project[1], cache, copy=False, raw=raw, log=log)

    def refresh_during_copy(src: Path, dst: Path) -> Path:
        written = copyfile(src, dst)
        refresh()
        return written

    def refresh_during_check(folder: Path) -> tuple[list[str], list[dict[str, str]]]:
        refresh()
        return check(folder)

    def refresh_after_hash(source: manifest_mod.Source, raw_dir: Path, path: Path) -> sourceledger.FetchRecord:
        record = current(source, raw_dir, path)
        if phase == "history":
            # A recorder can stop after appending to the log but before replacing its sidecar.
            latest = json.loads(log.read_text(encoding="utf-8").splitlines()[-1])
            latest["sha256"] = hashlib.sha256(output.read_bytes()).hexdigest()
            with log.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(latest) + "\n")
        else:
            refresh()
        return record

    if phase == "copy":
        monkeypatch.setattr(releaser.shutil, "copyfile", refresh_during_copy)
    elif phase == "check":
        monkeypatch.setattr(releaser, "check_release", refresh_during_check)
    else:
        monkeypatch.setattr(releaser, "_current_external_record", refresh_after_hash)
    with pytest.raises(
        sourceledger.ReleaseError, match=r"^an external input was re-recorded during release; re-run release$"
    ):
        sourceledger.release(
            external_project,
            released,
            raw=raw,
            processed=processed,
            name="example",
            external_inputs={"secret": cache},
            log=log,
        )
    assert not released.exists()


def test_release_rejects_a_damaged_earlier_external_record(
    tmp_path: Path,
    external_project: list[manifest_mod.Source],
) -> None:
    raw = tmp_path / "raw"
    log = raw / "fetches.jsonl"
    previous = json.dumps({"source_id": "secret", "sha256": "invalid"})
    log.write_text(previous + "\n" + log.read_text(encoding="utf-8"), encoding="utf-8")
    with pytest.raises(sourceledger.ReleaseError, match=r"fetches\.jsonl:1 is not a fetch record"):
        sourceledger.release(
            external_project,
            tmp_path / "release",
            raw=raw,
            processed=tmp_path / "processed",
            name="example",
            log=log,
            external_inputs={"secret": tmp_path / "private-cache.bin"},
        )


@pytest.mark.parametrize("with_external", [True, False])
def test_release_only_locks_raw_when_it_promotes_external_records(
    tmp_path: Path, external_project: list[manifest_mod.Source], *, with_external: bool
) -> None:
    raw = tmp_path / "raw"
    out = tmp_path / "release"
    with releaser._lock(raw):  # noqa: SLF001
        if with_external:
            with pytest.raises(sourceledger.FetchBusyError, match="another fetch is already running"):
                sourceledger.release(
                    external_project,
                    out,
                    raw=raw,
                    processed=tmp_path / "processed",
                    name="example",
                    log=raw / "fetches.jsonl",
                    external_inputs={"secret": tmp_path / "private-cache.bin"},
                )
            assert not out.exists()
        else:
            sourceledger.release(external_project[:1], out, raw=raw, processed=tmp_path / "processed", name="example")
            assert sourceledger.verify(out) == []


def test_release_checks_the_recorded_size_of_an_external_input(
    tmp_path: Path, external_project: list[manifest_mod.Source]
) -> None:
    raw = tmp_path / "raw"
    sidecar = raw / "secret.bin.external.json"
    fields = json.loads(sidecar.read_text(encoding="utf-8"))
    fields["bytes"] += 1
    sidecar.write_text(json.dumps(fields), encoding="utf-8")
    with pytest.raises(
        sourceledger.ReleaseError, match="secret: recorded byte count does not match the external input"
    ):
        sourceledger.release(
            external_project,
            tmp_path / "release",
            raw=raw,
            processed=tmp_path / "processed",
            log=tmp_path / "raw" / "fetches.jsonl",
            external_inputs={"secret": tmp_path / "private-cache.bin"},
            dry_run=True,
        )


@pytest.mark.parametrize(("format_", "redistribute"), [("file", True), ("csv", False)])
def test_copy_false_requires_an_excluded_file(tmp_path: Path, format_: str, *, redistribute: bool) -> None:
    _write_manifest(tmp_path, open_file="open.bin")
    source = manifest_mod.load_manifest(tmp_path / "sources.toml")[0]
    source["format"] = format_
    source["redistribute"] = redistribute
    with pytest.raises(ValueError, match=r"copy=False requires format='file' and redistribute=false"):
        sourceledger.record(source, tmp_path / "open.bin", copy=False, raw=tmp_path / "raw")


def test_release_still_checks_external_input_terms(tmp_path: Path, external_project: list[manifest_mod.Source]) -> None:
    del external_project[1]["terms"]
    with pytest.raises(
        sourceledger.ReleaseError,
        match=r"^secret: needs both terms and terms_url; record the publisher's reuse terms and where they are$",
    ):
        sourceledger.release(
            external_project,
            tmp_path / "release",
            raw=tmp_path / "raw",
            processed=tmp_path / "processed",
            log=tmp_path / "raw" / "fetches.jsonl",
            external_inputs={"secret": tmp_path / "private-cache.bin"},
        )


def test_external_release_explains_a_damaged_cache_record(
    tmp_path: Path, external_project: list[manifest_mod.Source]
) -> None:
    raw = tmp_path / "raw"
    sidecar = raw / "secret.bin.external.json"
    sidecar.write_text("{}", encoding="utf-8")
    with pytest.raises(
        sourceledger.ReleaseError,
        match=r"^secret\.bin\.external\.json is not a fetch record; re-run record\(copy=False\)$",
    ):
        sourceledger.release(
            external_project,
            tmp_path / "release",
            raw=raw,
            processed=tmp_path / "processed",
            log=tmp_path / "raw" / "fetches.jsonl",
            external_inputs={"secret": tmp_path / "private-cache.bin"},
        )


def test_external_release_checks_which_source_owns_a_historical_record(
    tmp_path: Path, external_project: list[manifest_mod.Source]
) -> None:
    raw = tmp_path / "raw"
    sidecar = raw / "secret.bin.external.json"
    fields = json.loads(sidecar.read_text(encoding="utf-8"))
    fields["source_id"] = "another-source"
    (raw / "secret.bin.fetch.json").write_text(json.dumps(fields), encoding="utf-8")
    with pytest.raises(ValueError, match=r"^secret\.bin\.fetch\.json is not a fetch record; re-run fetch$"):
        sourceledger.release(
            external_project,
            tmp_path / "release",
            raw=raw,
            processed=tmp_path / "processed",
            log=tmp_path / "raw" / "fetches.jsonl",
            external_inputs={"secret": tmp_path / "private-cache.bin"},
        )


@pytest.mark.parametrize("old_raw", ["none", "kept", "removed", "edited", "matches-edited", "hash-only"])
def test_an_external_input_cannot_ship_under_another_name(tmp_path: Path, old_raw: str) -> None:
    raw, processed, released = (tmp_path / name for name in ("raw", "processed", "release"))
    cache = tmp_path / "cache.bin"
    cache.write_bytes(SECRET)
    _write_manifest(tmp_path, open_file="open.bin")
    sources = manifest_mod.load_manifest(tmp_path / "sources.toml")
    log = raw / "fetches.jsonl"
    sourceledger.record(sources[0], cache, raw=raw, log=log)
    if old_raw != "none":
        sourceledger.record(sources[1], cache, raw=raw, log=log, copy=old_raw != "hash-only")
        cache.write_bytes(b"a newer restricted revision")
        sources[1]["vintage"] = "new"
        if old_raw == "removed":
            (raw / "secret.bin").unlink()
        elif old_raw in {"edited", "matches-edited"}:
            (raw / "secret.bin").write_bytes(b"an edited copy")
            if old_raw == "matches-edited":
                sourceledger.record(sources[0], raw / "secret.bin", raw=raw, log=log)
    sourceledger.record(sources[1], cache, copy=False, raw=raw, log=log)
    sourceledger.build(sources, only=["open"], raw=raw, processed=processed, name="example")
    with pytest.raises(sourceledger.RestrictedSourceError, match="would hold the bytes of secret"):
        sourceledger.release(
            sources,
            released,
            raw=raw,
            processed=processed,
            name="example",
            external_inputs={"secret": cache},
            log=raw / "fetches.jsonl",
        )
    assert not released.exists()


@pytest.mark.parametrize("change", ["path", "size", "float-size"])
@pytest.mark.parametrize("dry_run", [True, False])
def test_release_refuses_a_stale_table_descriptor(
    project: Path,
    change: str,
    *,
    dry_run: bool,
) -> None:
    descriptor = project / "data" / "processed" / "datapackage.json"
    package = json.loads(descriptor.read_text(encoding="utf-8"))
    resource = next(resource for resource in package["resources"] if resource["name"] == "open")
    if change == "path":
        resource["path"] = "other.csv"
    elif change == "size":
        resource["bytes"] += 1
    else:
        resource["bytes"] = float(resource["bytes"])
    descriptor.write_text(json.dumps(package), encoding="utf-8")
    with pytest.raises(sourceledger.ReleaseError, match=r"describes an earlier build of data/processed/open\.csv"):
        sourceledger.release(manifest_mod.load_manifest(), project / OUT, dry_run=dry_run)
    assert not (project / OUT).exists()


@pytest.mark.parametrize("change", ["bytes", "path", "size", "float-size"])
def test_release_checks_the_copied_output_against_the_package(
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    processed = Path("data/processed")
    copy = shutil.copyfile

    def replace_then_copy(src: Path, dst: Path) -> Path:
        if src == processed / "open.csv":
            if change == "bytes":
                src.write_bytes(b"a concurrently rebuilt file")
            else:
                descriptor = processed / "datapackage.json"
                package = json.loads(descriptor.read_text(encoding="utf-8"))
                resource = next(resource for resource in package["resources"] if resource["name"] == "open")
                if change == "path":
                    resource["path"] = "other.csv"
                elif change == "size":
                    resource["bytes"] += 1
                else:
                    resource["bytes"] = float(resource["bytes"])
                descriptor.write_text(json.dumps(package), encoding="utf-8")
        return copy(src, dst)

    monkeypatch.setattr(shutil, "copyfile", replace_then_copy)
    sources = manifest_mod.load_manifest()
    expected = (
        r"^the staged files differ from the built resource paths; re-run build$"
        if change == "path"
        else "does not match the built resource"
    )
    with pytest.raises(sourceledger.ReleaseError, match=expected):
        sourceledger.release(sources, project / OUT)
    assert not (project / OUT).exists()


def test_external_verification_uses_only_the_callers_paths(tmp_path: Path) -> None:
    released = tmp_path / "released"
    released.mkdir()
    first, second = tmp_path / "first.bin", tmp_path / "second.bin"
    for cache in (first, second):
        cache.write_bytes(SECRET)
    fingerprint = {"sha256": hashlib.sha256(SECRET).hexdigest(), "bytes": len(SECRET)}
    package = {
        "resources": [],
        "excluded_inputs": {"first": {**fingerprint, "path": str(first)}, "second": fingerprint},
    }
    descriptor = released / "datapackage.json"
    descriptor.write_text(json.dumps(package), encoding="utf-8")
    assert sourceledger.verify(released, external_inputs={"first": first, "second": second}) == []
    assert sourceledger.verify(released, external_inputs={"second": second}) == [
        "first: no path supplied for excluded input",
    ]
    second.write_bytes(b"short")
    assert sourceledger.verify(released, external_inputs={"second": second}) == [
        "first: no path supplied for excluded input",
        "second: excluded input does not match its byte count",
    ]
    assert sourceledger.verify(released, external_inputs={"first": second, "second": first}) == [
        "first: excluded input does not match its byte count",
    ]


def test_switching_to_copy_false_retires_the_copy_until_a_copy_is_recorded_again(tmp_path: Path) -> None:
    """The copy=False record is the current one: a default build must not ship the older copy."""
    raw, processed = tmp_path / "raw", tmp_path / "processed"
    log = raw / "fetches.jsonl"
    cache = tmp_path / "private-cache.bin"
    _write_manifest(tmp_path, open_file="open.bin")
    sources = manifest_mod.load_manifest(tmp_path / "sources.toml")
    cache.write_bytes(b"the first revision")
    sourceledger.record(sources[1], cache, raw=raw, log=log)
    cache.write_bytes(SECRET)
    sourceledger.record(sources[1], cache, copy=False, raw=raw, log=log)
    refusal = r"^secret is recorded with copy=False; pass external_inputs to release, or leave it out with --only$"
    with pytest.raises(ValueError, match=refusal):
        sourceledger.build(sources, only=["secret"], raw=raw, processed=processed, name="example")
    assert sourceledger.status(sources, log=log)
    sourceledger.record(sources[1], cache, raw=raw, log=log)
    assert not (raw / "secret.bin.external.json").exists()
    sourceledger.build(sources, only=["secret"], raw=raw, processed=processed, name="example")
    assert (processed / "secret.bin").read_bytes() == SECRET


def test_release_names_an_excluded_input_that_is_not_a_file(
    tmp_path: Path, external_project: list[manifest_mod.Source]
) -> None:
    folder = tmp_path / "a-folder"
    folder.mkdir()
    # POSIX opens the folder and the check names it; Windows refuses the open with its own path.
    with pytest.raises(sourceledger.ReleaseError, match=r"a-folder'?( is not a regular file)?$"):
        sourceledger.release(
            external_project,
            tmp_path / "release",
            raw=tmp_path / "raw",
            processed=tmp_path / "processed",
            name="example",
            external_inputs={"secret": folder},
            log=tmp_path / "raw" / "fetches.jsonl",
        )


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="named pipes use a different API on Windows")
def test_verify_refuses_a_cache_pipe(tmp_path: Path) -> None:
    pipe = tmp_path / "cache.pipe"
    os.mkfifo(pipe)
    package = {"resources": [], "excluded_inputs": {"pipe": {"bytes": 0, "sha256": "a" * 64}}}
    (tmp_path / "datapackage.json").write_text(json.dumps(package), encoding="utf-8")
    assert sourceledger.verify(tmp_path, external_inputs={"pipe": pipe}) == [
        "pipe: excluded input must be a regular file",
    ]


@pytest.mark.parametrize(
    "fields",
    [
        None,
        {"bytes": -1, "sha256": "a" * 64},
        {"bytes": True, "sha256": "a" * 64},
        {"bytes": 1, "sha256": "short"},
        {"bytes": 1, "sha256": 1},
    ],
)
def test_external_verification_reports_bad_fingerprints(tmp_path: Path, fields: object) -> None:
    descriptor = tmp_path / "datapackage.json"
    package = {"resources": [], "excluded_inputs": {"bad": fields, "missing": {"bytes": 0, "sha256": "a" * 64}}}
    descriptor.write_text(json.dumps(package), encoding="utf-8")
    assert sourceledger.verify(tmp_path, external_inputs={"extra": tmp_path / "unused"}) == [
        "extra: no excluded input in datapackage.json",
        "bad: invalid excluded input fingerprint",
        "missing: no path supplied for excluded input",
    ]
    package["excluded_inputs"] = None
    descriptor.write_text(json.dumps(package), encoding="utf-8")
    assert sourceledger.verify(tmp_path, external_inputs={}) == ["datapackage.json: excluded_inputs must be an object"]
    drop_fingerprints = {"resources": []}
    descriptor.write_text(json.dumps(drop_fingerprints), encoding="utf-8")
    assert sourceledger.verify(tmp_path, external_inputs={}) == []


def test_build_revision_survives_partial_build_and_release(project: Path) -> None:
    """Old descriptors still validate; a partial build stamps only the outputs it rewrites."""
    descriptor = Path("data/processed/datapackage.json")
    old = json.loads(descriptor.read_text(encoding="utf-8"))
    assert all("build_revision" not in resource["sourceledger"] for resource in old["resources"])
    assert main(["validate"]) == 0
    assert _release("release-old") == 0

    _write_manifest(project, secret_shared=True)
    sourceledger.build(sourceledger.load_manifest(), build_revision="v1.0.0")
    with pytest.raises(SystemExit) as exit_:
        sourceledger.entry(["build", "--only", "open"], build_revision="v1.0.0-1-g0123456-dirty")
    assert exit_.value.code == 0

    def stamps(path: Path) -> dict[str, str]:
        resources = json.loads(path.read_text(encoding="utf-8"))["resources"]
        return {resource["name"]: resource["sourceledger"]["build_revision"] for resource in resources}

    expected = {"open": "v1.0.0-1-g0123456-dirty", "secret": "v1.0.0"}
    assert stamps(descriptor) == expected
    assert main(["validate"]) == 0
    assert _release(str(OUT)) == 0
    assert stamps(OUT / "datapackage.json") == expected
    assert _release("--check", str(OUT)) == 0


# What the default path writes, and how it reports.


def test_the_default_release_writes_data_the_package_and_sums(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without release_formats: no RO-Crate, no Croissant, each reported skipped, and no codemeta.json needed."""
    (project / "codemeta.json").unlink()
    descriptor = Path("data/processed/datapackage.json")
    built = json.loads(descriptor.read_text(encoding="utf-8"))
    descriptor.write_text(json.dumps({**built, "excluded_inputs": {"unverified": {}}}), encoding="utf-8")
    assert _release(str(OUT)) == 0
    out = capsys.readouterr().out
    assert out.startswith("wrote release/data/open.csv\nwrote release/datapackage.json\nwrote release/SHA256SUMS\n")
    assert "skipped ro-crate: not in release_formats\nskipped croissant: not in release_formats\n" in out
    assert "excluded secret: redistribute is not true\n" in out
    assert out.endswith("checked SHA256SUMS with sourceledger " + version("sourceledger") + "\n" + _ZIP_LINE)
    assert sorted(_all_files(OUT)) == ["SHA256SUMS", "data/open.csv", "datapackage.json"]
    # The format `sha256sum -b` writes, in path order, so `sha256sum -c SHA256SUMS` passes.
    expected = "".join(
        f"{hashlib.sha256((OUT / name).read_bytes()).hexdigest()} *{name}\n"
        for name in ("data/open.csv", "datapackage.json")
    )
    assert (OUT / "SHA256SUMS").read_bytes() == expected.encode()
    assert sourceledger.verify(OUT) == []
    package = json.loads((OUT / "datapackage.json").read_text(encoding="utf-8"))
    assert package == {**built, "resources": [{**built["resources"][0], "path": "data/open.csv"}]}


@pytest.mark.usefixtures("project")
def test_the_release_json_report(capsys: pytest.CaptureFixture[str]) -> None:
    assert _release(str(OUT), "--json") == 0
    report = _json(capsys)
    assert report == {
        "schema_version": 1,
        "stage": "release",
        "files": ["data/open.csv", "datapackage.json", "SHA256SUMS"],
        "excluded": ["secret"],
        "formats": {"ro-crate": "skipped", "croissant": "skipped"},
        "validators": [{"file": "SHA256SUMS", "name": "sourceledger", "version": report["validators"][0]["version"]}],
        "errors": [],
    }


def test_a_dry_run_writes_nothing_and_says_what_it_would(project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    before = _all_files(project)
    assert _release(str(OUT), "--dry-run") == 0
    assert capsys.readouterr().out.startswith(
        "would write release/data/open.csv\nwould write release/datapackage.json\n"
    )
    assert _release(str(OUT), "--dry-run", "--json") == 0
    report = _json(capsys)
    assert report["dry_run"] is True
    assert report["validators"] == []
    assert _all_files(project) == before


def test_an_empty_out_dir_is_used_and_a_full_one_refused(project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    OUT.mkdir()
    made = OUT.stat()
    assert _release(str(OUT)) == 0
    # Filled, not replaced: a mount point or a folder with its own owner and mode cannot be removed and renamed onto.
    assert (OUT.stat().st_dev, OUT.stat().st_ino) == (made.st_dev, made.st_ino)
    capsys.readouterr()
    assert _release(str(OUT)) == 3
    assert capsys.readouterr().err == (
        "error: release already exists; a release goes into a new folder\n"
        "help: pass a new OUT_DIR, or move that folder away\n"
    )
    (project / "file").write_text("x", encoding="utf-8")
    assert _release("file") == 3
    assert project.joinpath("file").read_text(encoding="utf-8") == "x"


@pytest.mark.usefixtures("project")
def test_a_move_that_fails_part_way_leaves_the_empty_out_dir_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    """Filling an existing OUT_DIR moves file by file; a failure, such as a full disk, takes back what moved."""
    OUT.mkdir()
    real, moves = releaser.shutil.move, []

    def move(src: Path, dst: Path) -> object:
        moves.append(Path(src).name)
        if Path(src).name == "SHA256SUMS":  # the last move, after data/ and the package
            raise OSError(errno.ENOSPC, "No space left on device")
        return real(src, dst)

    monkeypatch.setattr(releaser.shutil, "move", move)
    with pytest.raises(OSError, match="No space left"):
        sourceledger.release(manifest_mod.load_manifest(), OUT)
    assert list(OUT.iterdir()) == []
    assert not Path(".release.part").exists()
    monkeypatch.setattr(releaser.shutil, "move", lambda src, dst: moves.append(Path(src).name) or real(src, dst))
    moves.clear()
    sourceledger.release(manifest_mod.load_manifest(), OUT)
    assert moves[-1] == "SHA256SUMS"


@pytest.mark.usefixtures("project")
@pytest.mark.parametrize("copied", [True, False], ids=["part-copied", "nothing-copied"])
def test_a_copy_that_fails_part_way_is_taken_back_too(monkeypatch: pytest.MonkeyPatch, copied: bool) -> None:  # noqa: FBT001
    """Across devices, as into a mount point, a folder moves by copy, which can fail with part of it copied, or none."""
    OUT.mkdir()
    real = releaser.shutil.move

    def move(src: Path, dst: Path) -> object:
        if Path(src).is_dir():
            if copied:
                Path(dst).mkdir()
                (Path(dst) / "half").write_bytes(b"x")
            raise OSError(errno.ENOSPC, "No space left on device")
        return real(src, dst)

    monkeypatch.setattr(releaser.shutil, "move", move)
    with pytest.raises(OSError, match="No space left"):
        sourceledger.release(manifest_mod.load_manifest(), OUT)
    assert list(OUT.iterdir()) == []


def test_out_dir_may_be_in_a_new_folder(project: Path) -> None:
    assert _release("releases/2026/v1") == 0
    assert (project / "releases" / "2026" / "v1" / "SHA256SUMS").is_file()


@pytest.mark.usefixtures("project")
def test_a_folder_a_killed_release_left_is_refused_and_kept(capsys: pytest.CaptureFixture[str]) -> None:
    left = Path(".release.part")
    left.mkdir()
    (left / "note.txt").write_text("mine", encoding="utf-8")
    assert _release(str(OUT)) == 3
    assert capsys.readouterr().err == (
        "error: .release.part is left from a release that did not finish; delete it\n"
        "help: pass a new OUT_DIR, or move that folder away\n"
    )
    assert (left / "note.txt").read_text(encoding="utf-8") == "mine"
    assert not OUT.exists()


def test_the_command_releases_in_the_projects_output_format(project: Path) -> None:
    pytest.importorskip("pyarrow")
    _write_manifest(project, head='output_format = "parquet"\n\n')
    Path("data/processed/open.csv").unlink()
    assert main(["build"]) == 0
    assert _release(str(OUT)) == 0
    assert sorted(_all_files(OUT)) == ["SHA256SUMS", "data/open.parquet", "datapackage.json"]


def test_release_reads_the_folders_it_is_given(project: Path) -> None:
    """Other raw and processed folders, and Parquet outputs, are read where and as the caller says."""
    pytest.importorskip("pyarrow")
    _write_manifest(project, head='output_format = "parquet"\n\n')
    Path("data/processed/open.csv").unlink()
    assert main(["build"]) == 0
    moved = project / "elsewhere"
    Path("data").rename(moved)
    result = sourceledger.release(
        manifest_mod.load_manifest(), OUT, raw=moved / "raw", processed=moved / "processed", output_format="parquet"
    )
    assert result["files"] == ["data/open.parquet", "datapackage.json", "SHA256SUMS"]
    assert (OUT / "data/open.parquet").read_bytes() == (moved / "processed/open.parquet").read_bytes()


@pytest.mark.usefixtures("project")
def test_release_refuses_a_build_that_does_not_validate(capsys: pytest.CaptureFixture[str]) -> None:
    """Every problem validate finds is listed, and nothing is written."""
    Path("data/processed/open.csv").write_text("changed\n", encoding="utf-8")
    Path("data/processed/secret.bin").unlink()
    assert _release(str(OUT), "--json") == 1
    report = _json(capsys)
    assert (report["errors"], report["validators"]) == ([], [])
    assert len(report["problems"]) == 3
    assert any("secret.bin is missing" in m for m in report["problems"])
    assert not OUT.exists()


@pytest.mark.usefixtures("project")
@pytest.mark.parametrize("dry_run", [[], ["--dry-run"]])
def test_release_ends_with_the_zip_command(dry_run: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    """Zenodo keeps no folders, so every release says how to upload it as one zip, and that zip verifies."""
    capsys.readouterr()
    assert _release(str(OUT), *dry_run) == 0
    assert capsys.readouterr().out.endswith(_ZIP_LINE)
    if dry_run:
        return
    command = [sys.executable, "-m", "zipfile"]
    subprocess.run([*command, "-c", "release.zip", "release"], check=True)  # noqa: S603  # this interpreter
    subprocess.run([*command, "-e", "release.zip", "got"], check=True)  # noqa: S603  # this interpreter
    assert report_mod.verify(Path("got/release")) == []


def test_the_limits_are_the_documented_ones() -> None:
    """A test above patches the time limit, so only this pins the 10 minutes the docs promise."""
    assert releaser._TIMEOUT_S == 600  # noqa: SLF001


def test_a_table_source_that_is_restricted_stays_out_too(project: Path) -> None:
    text = (project / "sources.toml").read_text(encoding="utf-8")
    (project / "sources.toml").write_text(text.replace("redistribute = true", "redistribute = false"), encoding="utf-8")
    assert main(["build"]) == 0
    result = sourceledger.release(manifest_mod.load_manifest(), OUT)
    assert result["excluded"] == ["open", "secret"]
    assert sorted(_all_files(OUT)) == ["SHA256SUMS", "datapackage.json"]
    assert json.loads((OUT / "datapackage.json").read_text(encoding="utf-8"))["resources"] == []


@pytest.mark.usefixtures("stand_ins")
def test_a_copy_of_a_restricted_tables_output_is_refused(project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """The hash pass knows a restricted table's built output, not only its raw file."""
    _write_manifest(project, secret_table=True)
    Path("data/processed/secret.bin").unlink()
    assert [main(["fetch"]), main(["build"])] == [0, 0]
    Path("upstream/copy.bin").write_bytes(Path("data/processed/secret.csv").read_bytes())
    _write_manifest(project, secret_table=True, open_file="copy.bin")
    Path("data/processed/open.csv").unlink()
    assert [main(["fetch"]), main(["build"])] == [0, 0]
    assert _release(str(OUT)) == 1
    assert capsys.readouterr().out.endswith(
        "\nrelease/data/open.bin would hold the bytes of secret, whose redistribute is not true\n1 problem\n"
    )


def test_the_hash_pass_names_the_source_of_raw_and_built_bytes(project: Path) -> None:
    _write_manifest(project, secret_table=True)
    Path("data/processed/secret.bin").unlink()
    assert [main(["fetch"]), main(["build"])] == [0, 0]
    planted = project / "planted"
    planted.mkdir()
    (planted / "a").write_bytes(SECRET_TABLE)
    (planted / "b").write_bytes(Path("data/processed/secret.csv").read_bytes())
    (planted / "SHA256SUMS").write_bytes(b"listed\n")
    (_, secret, _) = manifest_mod.load_manifest()
    with pytest.raises(sourceledger.RestrictedSourceError) as refused:
        releaser._refuse_restricted(planted, OUT, [secret], Path("data/raw"), Path("data/processed"), "csv")  # noqa: SLF001
    assert refused.value.problems == [
        "release/a would hold the bytes of secret, whose redistribute is not true",
        "release/b would hold the bytes of secret, whose redistribute is not true",
    ]
    assert str(refused.value) == "; ".join(refused.value.problems)


@pytest.mark.parametrize("formats", ["ro-crate", ["zip"], {"ro-crate", "zip"}])
@pytest.mark.usefixtures("project")
def test_release_takes_a_collection_of_known_formats(formats: object) -> None:
    with pytest.raises(ValueError, match="formats must be drawn from"):
        sourceledger.release(manifest_mod.load_manifest(), OUT, formats=formats)  # ty: ignore[invalid-argument-type]  # the wrong types under test


@pytest.mark.usefixtures("project", "stand_ins")
@pytest.mark.parametrize("formats", [{"croissant", "ro-crate"}, frozenset({"croissant"}), {"croissant": 1}.keys()])
def test_release_takes_formats_in_any_collection(formats: object) -> None:
    result = sourceledger.release(manifest_mod.load_manifest(), OUT, formats=formats, dry_run=True)  # ty: ignore[invalid-argument-type]
    assert result["formats"] == {"ro-crate": "written" if "ro-crate" in formats else "skipped", "croissant": "written"}  # ty: ignore[unsupported-operator]
    assert result["files"][-2:] == ["croissant.json", "SHA256SUMS"]


# The descriptive fields and the two optional files.


@pytest.mark.usefixtures("stand_ins")
def test_the_metadata_takes_the_codemeta_fields(project: Path) -> None:
    (project / "codemeta.json").write_text(json.dumps({**CODEMETA, "description": "Enten der Dünen"}), encoding="utf-8")
    sourceledger.release(manifest_mod.load_manifest(), OUT, formats=["ro-crate", "croissant"])
    text = (OUT / "ro-crate-metadata.json").read_bytes()
    assert text.startswith(b'{\n  "@context": "https://w3id.org/ro/crate/1.3/context",\n  "@graph": [\n    {\n')
    assert text.endswith(b"\n  ]\n}\n")
    assert "Dünen".encode() in text
    crate = json.loads(text)
    graph = {entity["@id"]: entity for entity in crate["@graph"]}
    assert graph["ro-crate-metadata.json"] == {
        "@id": "ro-crate-metadata.json",
        "@type": "CreativeWork",
        "conformsTo": {"@id": "https://w3id.org/ro/crate/1.3"},
        "about": {"@id": "./"},
    }
    root = graph["./"]
    assert root["@type"] == "Dataset"
    assert root["description"] == "Enten der Dünen"
    for term in ("name", "license", "version", "identifier", "datePublished", "url"):
        assert root[term] == CODEMETA[term]
    assert root["author"] == [{"@id": "https://orcid.org/0000-0002-1825-0097"}]
    assert graph["https://orcid.org/0000-0002-1825-0097"]["name"] == "Ada Duck"
    lines = (OUT / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
    sums = {name: digest for digest, name in (line.split(" *") for line in lines)}
    assert graph["data/open.csv"] == {
        "@id": "data/open.csv",
        "@type": "File",
        "name": "open.csv",
        "encodingFormat": "text/csv",
        "contentSize": str((OUT / "data/open.csv").stat().st_size),
        "sha256": sums["data/open.csv"],
        "isBasedOn": {"@id": "#source-open"},
    }
    record = json.loads(Path("data/raw/open.csv.fetch.json").read_text(encoding="utf-8"))
    assert graph["#source-open"] == {
        "@id": "#source-open",
        "@type": "CreativeWork",
        "identifier": "open",
        "name": "Open duck counts",
        "url": record["url"],
        "license": "CC0-1.0",
        "usageInfo": "https://example.org/open/terms",
        "conditionsOfAccess": "terms of open",
    }
    assert graph["#source-secret"]["name"] == "secret"
    assert graph["#fetch-open"] == {
        "@id": "#fetch-open",
        "@type": "DownloadAction",
        "object": {"@id": "#source-open"},
        "endTime": record["retrieved_at"],
    }
    assert root["isBasedOn"] == [{"@id": "#source-open"}, {"@id": "#source-secret"}]
    assert root["mentions"] == [{"@id": "#fetch-open"}, {"@id": "#fetch-secret"}]

    croissant = json.loads((OUT / "croissant.json").read_text(encoding="utf-8"))
    assert croissant["conformsTo"] == "http://mlcommons.org/croissant/1.1"
    assert croissant["@type"] == "sc:Dataset"
    for term in ("name", "license", "version", "identifier", "datePublished", "url"):
        assert croissant[term] == CODEMETA[term]
    assert croissant["description"] == "Enten der Dünen"
    assert "author" not in croissant
    assert croissant["creator"] == [{**AUTHOR, "name": "Ada Duck"}]
    (file_object,) = croissant["distribution"]
    assert file_object == {
        "@type": "cr:FileObject",
        "@id": "data/open.csv",
        "name": "open.csv",
        "contentUrl": "data/open.csv",
        "encodingFormat": "text/csv",
        "sha256": sums["data/open.csv"],
    }
    (records,) = croissant["recordSet"]
    assert {key: records[key] for key in ("@type", "@id", "name")} == {
        "@type": "cr:RecordSet",
        "@id": "open",
        "name": "open",
    }
    assert [field["name"] for field in records["field"]][-2:] == ["year", "ducks/ha"]
    assert records["field"][-1] == {
        "@type": "cr:Field",
        "@id": "open/ducks%2Fha",
        "name": "ducks/ha",
        "dataType": "sc:Text",
        "source": {"fileObject": {"@id": "data/open.csv"}, "extract": {"column": "ducks/ha"}},
    }


@pytest.mark.usefixtures("stand_ins")
def test_a_shipped_file_source_gets_a_media_type_and_no_record_set(project: Path) -> None:
    _write_manifest(project, secret_shared=True)
    assert main(["build"]) == 0
    sourceledger.release(manifest_mod.load_manifest(), OUT, formats=["ro-crate", "croissant"])
    croissant = json.loads((OUT / "croissant.json").read_text(encoding="utf-8"))
    assert [(f["@id"], f["encodingFormat"]) for f in croissant["distribution"]] == [
        ("data/open.csv", "text/csv"),
        ("data/secret.bin", "application/octet-stream"),
    ]
    assert [r["@id"] for r in croissant["recordSet"]] == ["open"]


def test_people_get_an_id_and_a_name() -> None:
    refs, people = releaser._people(  # noqa: SLF001
        [{"givenName": "Ada"}, "Bea Duck", {"@id": "https://orcid.org/1", "name": "Cy", "@type": "Organization"}]
    )
    assert refs == [{"@id": "#author-1"}, {"@id": "#author-2"}, {"@id": "https://orcid.org/1"}]
    assert people == [
        {"givenName": "Ada", "@id": "#author-1", "@type": "Person", "name": "Ada"},
        {"@id": "#author-2", "name": "Bea Duck", "@type": "Person"},
        {"@id": "https://orcid.org/1", "name": "Cy", "@type": "Organization"},
    ]


def _nested(entity: dict) -> list[str]:
    """The keys of `entity` that hold an object other than an `{"@id": ...}` reference, in a list or not."""
    return [
        key
        for key, value in entity.items()
        for item in (value if isinstance(value, list) else [value])
        if isinstance(item, dict) and item.keys() != {"@id"}
    ]


def test_release_names_a_missing_codemeta_field_before_a_missing_validator(
    project: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Installing the validators is the slow fix, so the cheap one is reported first."""
    monkeypatch.setitem(releaser._VALIDATORS, releaser._CROISSANT, ("no-such-validator-dist", ("-c", "pass")))  # noqa: SLF001
    _write_manifest(project, formats='"croissant"')
    Path("codemeta.json").write_text(json.dumps({**CODEMETA, "url": ""}), encoding="utf-8")
    assert _release(str(OUT)) == 1
    assert "codemeta.json has no url, which croissant needs" in capsys.readouterr().out


def test_a_release_with_no_shareable_source_says_nothing_ships(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    secret_url = (project / "upstream" / "secret.bin").as_uri()
    (project / "sources.toml").write_text(
        _source("secret", secret_url, redistribute=False, extra='format = "file"\n'), encoding="utf-8"
    )
    Path("data/processed/open.csv").unlink()
    assert main(["build"]) == 0
    capsys.readouterr()
    assert _release(str(OUT)) == 0
    assert (
        "\nnothing to ship: no implemented source has redistribute = true, so data/ is empty\n"
        in capsys.readouterr().out
    )
    assert _release("other") == 0
    capsys.readouterr()
    _write_manifest(project)
    Path("data/processed/datapackage.json").unlink()
    assert [main(["fetch"]), main(["build"]), _release("third")] == [0, 0, 0]
    assert "nothing to ship" not in capsys.readouterr().out


@pytest.mark.usefixtures("stand_ins")
def test_release_codemeta_names_a_dataset_file_with_its_own_licence(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The code's codemeta.json says MIT; the dataset's own CodeMeta file gives the data's licence."""
    _write_manifest(project, formats='"ro-crate"')
    Path("codemeta.json").write_text(json.dumps({**CODEMETA, "license": "https://spdx.org/licenses/MIT"}), "utf-8")
    dataset = {**CODEMETA, "license": "https://spdx.org/licenses/CC-BY-4.0"}
    Path("dataset.codemeta.json").write_text(json.dumps(dataset), encoding="utf-8")
    assert _release(str(OUT), "--codemeta", "dataset.codemeta.json") == 0
    graph = json.loads((OUT / "ro-crate-metadata.json").read_text(encoding="utf-8"))["@graph"]
    assert {e["@id"]: e for e in graph}["./"]["license"] == dataset["license"]
    assert _release("other", "--codemeta", "missing.json") == 1
    assert "missing.json is missing, which ro-crate needs" in capsys.readouterr().out


def test_release_refuses_a_package_built_under_another_name(project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A name added to sources.toml after the build must not ship under the old one."""
    _write_manifest(project, head='name = "ducks"\n\n')
    assert _release(str(OUT)) == 1
    assert "names the package" in capsys.readouterr().out
    assert not OUT.exists()
    assert [main(["build"]), _release(str(OUT))] == [0, 0]
    assert json.loads((OUT / "datapackage.json").read_bytes())["name"] == "ducks"


@pytest.mark.usefixtures("stand_ins")
def test_release_copies_keywords_publisher_and_contributors(project: Path) -> None:
    """A contributor who is also an author stays one entity; a new one is numbered as a contributor."""
    publisher = {"@type": "Organization", "@id": "https://ror.org/05xg72x27", "name": "Duck Society"}
    meta = {
        **CODEMETA,
        "keywords": ["ducks", "dunes"],
        "publisher": publisher,
        "contributor": [AUTHOR, {"@type": "Person", "givenName": "Bea", "familyName": "Duck"}],
    }
    (project / "codemeta.json").write_text(json.dumps(meta), encoding="utf-8")
    sourceledger.release(manifest_mod.load_manifest(), OUT, formats=["ro-crate", "croissant"])
    graph = json.loads((OUT / "ro-crate-metadata.json").read_text(encoding="utf-8"))["@graph"]
    by_id = {e["@id"]: e for e in graph}
    root = by_id["./"]
    assert root["keywords"] == ["ducks", "dunes"]
    assert root["publisher"] == {"@id": publisher["@id"]}
    assert by_id[publisher["@id"]] == publisher
    assert root["contributor"] == [{"@id": AUTHOR["@id"]}, {"@id": "#contributor-2"}]
    assert root["author"] == [{"@id": AUTHOR["@id"]}]
    assert [e["@id"] for e in graph].count(AUTHOR["@id"]) == 1
    assert by_id["#contributor-2"]["name"] == "Bea Duck"
    croissant = json.loads((OUT / "croissant.json").read_text(encoding="utf-8"))
    assert croissant["keywords"] == ["ducks", "dunes"]
    assert croissant["publisher"] == publisher
    assert [c["@id"] for c in croissant["contributor"]] == [AUTHOR["@id"], "#contributor-2"]


@pytest.mark.usefixtures("stand_ins")
def test_a_person_listed_twice_is_one_crate_entity_and_contributors_need_no_authors(project: Path) -> None:
    bea = {"@type": "Person", "@id": "#bea", "name": "Bea Duck"}
    meta = {key: value for key, value in CODEMETA.items() if key != "author"} | {"contributor": [bea, bea, "Cy"]}
    (project / "codemeta.json").write_text(json.dumps(meta), encoding="utf-8")
    sourceledger.release(manifest_mod.load_manifest(), OUT, formats=["ro-crate", "croissant"])
    graph = json.loads((OUT / "ro-crate-metadata.json").read_text(encoding="utf-8"))["@graph"]
    ids = [e["@id"] for e in graph]
    assert len(ids) == len(set(ids))
    root = {e["@id"]: e for e in graph}["./"]
    assert "author" not in root
    assert root["contributor"] == [{"@id": "#bea"}, {"@id": "#bea"}, {"@id": "#contributor-3"}]
    croissant = json.loads((OUT / "croissant.json").read_text(encoding="utf-8"))
    assert "creator" not in croissant
    assert [c["@id"] for c in croissant["contributor"]] == ["#bea", "#bea", "#contributor-3"]


@pytest.mark.usefixtures("stand_ins")
def test_release_writes_a_publisher_given_as_text_as_an_organization(project: Path) -> None:
    """RO-Crate and Croissant refuse a text publisher, which CodeMeta allows."""
    (project / "codemeta.json").write_text(json.dumps({**CODEMETA, "publisher": "Duck Society"}), encoding="utf-8")
    sourceledger.release(manifest_mod.load_manifest(), OUT, formats=["ro-crate", "croissant"])
    graph = json.loads((OUT / "ro-crate-metadata.json").read_text(encoding="utf-8"))["@graph"]
    by_id = {e["@id"]: e for e in graph}
    assert by_id[by_id["./"]["publisher"]["@id"]] | {"@id": ""} == {
        "@type": "Organization",
        "name": "Duck Society",
        "@id": "",
    }
    croissant = json.loads((OUT / "croissant.json").read_text(encoding="utf-8"))
    assert croissant["publisher"] == {"@type": "Organization", "name": "Duck Society"}
    ror = "https://ror.org/05xg72x27"
    publishers = ["A", {"@id": ror}, {"name": "C"}]
    (project / "codemeta.json").write_text(json.dumps({**CODEMETA, "publisher": publishers}), "utf-8")
    sourceledger.release(manifest_mod.load_manifest(), Path("again"), formats=["ro-crate", "croissant"])
    expected = [
        {"@type": "Organization", "name": "A"},
        {"@type": "Organization", "@id": ror},
        {"@type": "Organization", "name": "C"},
    ]
    croissant = json.loads(Path("again/croissant.json").read_text(encoding="utf-8"))
    assert croissant["publisher"] == expected
    graph = json.loads(Path("again/ro-crate-metadata.json").read_text(encoding="utf-8"))["@graph"]
    by_id = {e["@id"]: e for e in graph}
    refs = by_id["./"]["publisher"]
    assert by_id[ror] == expected[1]
    assert [by_id[r["@id"]] | {"@id": ""} for r in refs if r["@id"] != ror] == [
        {**expected[0], "@id": ""},
        {**expected[2], "@id": ""},
    ]


@pytest.mark.parametrize(
    ("publisher", "expected"),
    [
        ("Duck Society", {"@type": "Organization", "name": "Duck Society"}),
        ({"name": "C"}, {"@type": "Organization", "name": "C"}),
        ({"@type": "Person", "name": "Ada"}, {"@type": "Person", "name": "Ada"}),
        (None, None),
        (["A"], ["A"]),
    ],
)
def test_only_a_text_or_object_publisher_becomes_an_organization(publisher: object, expected: object) -> None:
    """Only text and objects become an Organization; anything else is left for the validators to name."""
    assert releaser._organization(publisher) == expected  # noqa: SLF001


@pytest.mark.usefixtures("stand_ins")
def test_codemeta_3_id_and_type_aliases_become_json_ld_keywords(project: Path) -> None:
    """CodeMeta 3's context makes `id` and `type` aliases of `@id` and `@type`; RO-Crate's context has no such terms."""
    orcid = "https://orcid.org/0000-0002-1825-0097"
    author = {
        "type": "Person",
        "id": orcid,
        "givenName": "Ada",
        "familyName": "Duck",
        "affiliation": {"type": "Organization", "id": "https://ror.org/05xg72x27", "name": "Duck Society"},
    }
    both = {"@type": "Person", "type": "Organization", "@id": "#bea", "id": "#ignored", "name": "Bea Duck"}
    (project / "codemeta.json").write_text(json.dumps({**CODEMETA, "author": [author, both]}), encoding="utf-8")
    sourceledger.release(manifest_mod.load_manifest(), OUT, formats=["ro-crate", "croissant"])
    crate = (OUT / "ro-crate-metadata.json").read_text(encoding="utf-8")
    graph = {e["@id"]: e for e in json.loads(crate)["@graph"]}
    assert graph["./"]["author"] == [{"@id": orcid}, {"@id": "#bea"}]
    assert graph[orcid] == {
        "@type": "Person",
        "@id": orcid,
        "givenName": "Ada",
        "familyName": "Duck",
        "affiliation": {"@id": "https://ror.org/05xg72x27"},
        "name": "Ada Duck",
    }
    assert graph["#bea"]["@type"] == "Person"
    assert graph["https://ror.org/05xg72x27"]["@type"] == "Organization"
    croissant = json.loads((OUT / "croissant.json").read_text(encoding="utf-8"))
    assert [c["@id"] for c in croissant["creator"]] == [orcid, "#bea"]
    for text in (crate, json.dumps(croissant)):
        assert '"id":' not in text
        assert '"type":' not in text


def test_the_crate_is_flat_when_codemeta_nests_objects(project: Path) -> None:
    """RO-Crate wants a flat graph: an affiliation, identifier or licence object becomes an entity of its own."""
    org = {"@type": "Organization", "name": "Dune Institute"}
    shared = {"@type": "Organization", "@id": "https://ror.org/05xg72x27", "name": "Duck Society"}
    doi = {"@type": "PropertyValue", "propertyID": "DOI", "value": "10.5281/zenodo.1234567"}
    meta = {
        **CODEMETA,
        "author": [{**AUTHOR, "affiliation": [org, shared]}, {"name": "Bea Duck", "affiliation": shared}],
        "description": {"@value": "Duck counts", "@language": "en"},
        "identifier": doi,
        "license": {"@id": "https://spdx.org/licenses/CC-BY-4.0", "@type": "CreativeWork", "name": "CC BY 4.0"},
    }
    (project / "codemeta.json").write_text(json.dumps(meta), encoding="utf-8")
    sourceledger.release(manifest_mod.load_manifest(), OUT, formats=["ro-crate"])
    graph = json.loads((OUT / "ro-crate-metadata.json").read_text(encoding="utf-8"))["@graph"]
    # A JSON-LD literal stays where it is, and a reference to an entity outside the crate stays a reference.
    assert {e["@id"]: _nested(e) for e in graph if _nested(e)} == {"./": ["description"]}
    assert [e for e in graph if e.keys() == {"@id"}] == []
    ids = [e["@id"] for e in graph]
    assert len(ids) == len(set(ids))
    by_id = {e["@id"]: e for e in graph}
    root = by_id["./"]
    assert root["description"] == meta["description"]
    assert root["author"] == [{"@id": AUTHOR["@id"]}, {"@id": "#author-2"}]
    ada, bea = by_id[AUTHOR["@id"]], by_id["#author-2"]
    # Numbered in the order met: the licence (1, which keeps its @id), the identifier, the affiliation.
    assert root["identifier"] == {"@id": "#identifier-2"}
    assert by_id["#identifier-2"] == {**doi, "@id": "#identifier-2"}
    assert ada["affiliation"] == [{"@id": "#affiliation-3"}, {"@id": shared["@id"]}]
    assert by_id["#affiliation-3"] == {**org, "@id": "#affiliation-3"}
    assert bea["affiliation"] == {"@id": shared["@id"]}
    assert by_id[shared["@id"]] == shared
    assert by_id["./"]["license"] == {"@id": "https://spdx.org/licenses/CC-BY-4.0"}
    assert by_id["https://spdx.org/licenses/CC-BY-4.0"]["name"] == "CC BY 4.0"


@pytest.mark.usefixtures("stand_ins")
def test_one_author_need_not_be_a_list_and_none_is_left_out(project: Path) -> None:
    meta = {**CODEMETA, "author": AUTHOR}
    (project / "codemeta.json").write_text(json.dumps(meta), encoding="utf-8")
    sourceledger.release(manifest_mod.load_manifest(), OUT, formats=["ro-crate", "croissant"])
    assert len(json.loads((OUT / "croissant.json").read_text(encoding="utf-8"))["creator"]) == 1
    for empty in ({k: v for k, v in CODEMETA.items() if k != "author"}, {**CODEMETA, "author": []}):
        (project / "codemeta.json").write_text(json.dumps(empty), encoding="utf-8")
        new = Path(f"r{len(empty)}")
        sourceledger.release(manifest_mod.load_manifest(), new, formats=["ro-crate", "croissant"])
        root = next(
            e for e in json.loads((new / "ro-crate-metadata.json").read_text("utf-8"))["@graph"] if e["@id"] == "./"
        )
        assert "author" not in root
        assert "creator" not in json.loads((new / "croissant.json").read_text(encoding="utf-8"))


@pytest.mark.usefixtures("project", "stand_ins")
def test_a_recorded_file_without_a_download_time_has_no_end_time() -> None:
    assert main(["record", "secret", "upstream/secret.bin"]) == 0
    assert main(["build"]) == 0
    sourceledger.release(manifest_mod.load_manifest(), OUT, formats=["ro-crate"])
    graph = {e["@id"]: e for e in json.loads((OUT / "ro-crate-metadata.json").read_text("utf-8"))["@graph"]}
    assert "endTime" not in graph["#fetch-secret"]
    assert "endTime" in graph["#fetch-open"]


@pytest.mark.usefixtures("stand_ins")
@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({"datePublished": ""}, ["codemeta.json has no datePublished, which ro-crate needs"]),
        (
            {"name": None, "url": []},
            [
                "codemeta.json has no name, which ro-crate needs",
                "codemeta.json has no name, which croissant needs",
                "codemeta.json has no url, which croissant needs",
            ],
        ),
    ],
)
def test_a_field_a_format_needs_must_be_in_codemeta(
    project: Path, capsys: pytest.CaptureFixture[str], change: dict, expected: list[str]
) -> None:
    (project / "codemeta.json").write_text(json.dumps({**CODEMETA, **change}), encoding="utf-8")
    _write_manifest(project, formats='"ro-crate", "croissant"')
    assert _release(str(OUT), "--json") == 1
    report = _json(capsys)
    assert (report["problems"], report["errors"]) == (expected, [])
    assert not OUT.exists()


@pytest.mark.usefixtures("stand_ins")
def test_codemeta_must_be_a_json_object_and_exist(project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write_manifest(project, formats='"croissant"')
    (project / "codemeta.json").write_text("[]", encoding="utf-8")
    assert _release(str(OUT)) == 1
    assert capsys.readouterr().out == "codemeta.json is not a JSON object\n1 problem\n"
    (project / "codemeta.json").write_text('{"name": ', encoding="utf-8")
    assert _release(str(OUT)) == 1
    assert capsys.readouterr().out.startswith("codemeta.json is not valid JSON: Expecting value")
    (project / "codemeta.json").unlink()
    assert _release(str(OUT)) == 1
    assert capsys.readouterr().out == (
        "codemeta.json is missing, which croissant needs; write it, or drop croissant from release_formats\n1 problem\n"
    )
    _write_manifest(project)
    assert _release(str(OUT)) == 0


# The checks: SHA256SUMS, the validators in their own processes, and --check.


@pytest.mark.usefixtures("project")
def test_a_missing_validator_exits_3_before_writing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setitem(releaser._VALIDATORS, releaser._CROISSANT, ("no-such-validator-dist", ("-c", "pass")))  # noqa: SLF001
    # Checked before the folder is written, not found missing after.
    monkeypatch.setattr(releaser, "_part_folder", lambda _: pytest.fail("wrote before checking the validators"))
    _write_manifest(Path.cwd(), formats='"croissant"')
    assert _release(str(OUT)) == 3
    assert capsys.readouterr().err == (
        "error: checking croissant.json needs no-such-validator-dist, from the release extra: "
        "uv add 'sourceledger[release]' (project) or uv tool install 'sourceledger[release]' (CLI)\n"
    )
    assert not OUT.exists()
    assert _release(str(OUT), "--dry-run") == 3
    with pytest.raises(sourceledger.ValidatorMissing):
        sourceledger.release(manifest_mod.load_manifest(), OUT, formats=["croissant"])


@pytest.mark.usefixtures("project")
def test_each_validator_reports_its_own_findings(
    stand_ins: Callable[..., None], capsys: pytest.CaptureFixture[str]
) -> None:
    """Both fail: the second still runs, each finding is one line, and nothing reaches OUT_DIR."""
    stand_ins(
        rocrate="import sys; print('no licence|no date', end=''); sys.exit(1)",
        croissant="import sys; print('no url', end=''); sys.exit(1)",
    )
    _write_manifest(Path.cwd(), formats='"ro-crate", "croissant"')
    assert _release(str(OUT), "--json") == 1
    report = _json(capsys)
    assert report["problems"] == [
        "ro-crate-metadata.json: no licence",
        "ro-crate-metadata.json: no date",
        "croissant.json: no url",
    ]
    assert report["errors"] == []
    assert [v["file"] for v in report["validators"]] == ["SHA256SUMS", "ro-crate-metadata.json", "croissant.json"]
    assert not OUT.exists()
    with pytest.raises(sourceledger.ValidatorFailed) as failed:
        sourceledger.release(manifest_mod.load_manifest(), OUT, formats=["croissant"])
    assert isinstance(failed.value, sourceledger.ReleaseError)
    assert failed.value.problems == ["croissant.json: no url"]
    assert [v["file"] for v in failed.value.ran] == ["SHA256SUMS", "croissant.json"]


@pytest.mark.usefixtures("project")
def test_a_validator_that_writes_bytes_outside_utf8_still_reports(stand_ins: Callable[..., None]) -> None:
    script = "import sys; sys.stdout.buffer.write(b'bad \\xff|x'); sys.stderr.buffer.write(b'\\xfe'); sys.exit(1)"
    stand_ins(croissant=script)
    with pytest.raises(sourceledger.ValidatorFailed) as failed:
        sourceledger.release(manifest_mod.load_manifest(), OUT, formats=["croissant"])
    assert failed.value.problems == ["croissant.json: bad \ufffd", "croissant.json: x"]


@pytest.mark.usefixtures("project")
def test_a_validator_that_could_not_run_exits_3(
    stand_ins: Callable[..., None], capsys: pytest.CaptureFixture[str]
) -> None:
    """A crash or an offline run reported no findings: that is a check that did not happen, not a problem."""
    divider = "\u2500" * 20
    stand_ins(croissant=f"import sys; sys.stderr.write('ConnectionError: offline\\n{divider}\\n'); sys.exit(2)")
    _write_manifest(Path.cwd(), formats='"croissant"')
    assert _release(str(OUT)) == 3
    assert capsys.readouterr().err == "error: croissant.json: sourceledger exited 2: ConnectionError: offline\n"
    assert not OUT.exists()
    assert not Path(".release.part").exists()


@pytest.mark.usefixtures("project")
def test_a_validator_that_hangs_is_stopped_and_exits_3(
    stand_ins: Callable[..., None], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(releaser, "_TIMEOUT_S", 0.5)
    stand_ins(croissant="import time; time.sleep(60)")
    _write_manifest(Path.cwd(), formats='"croissant"')
    assert _release(str(OUT)) == 3
    assert capsys.readouterr().err == "error: croissant.json: sourceledger did not finish in 0.5 s\n"
    assert not OUT.exists()


def _done(returncode: int, stdout: str = "", stderr: str = "") -> subprocess.CalledProcessError:
    return subprocess.CalledProcessError(returncode, [], stdout.encode(), stderr.encode())


def _could_not_run(dist: str, failed: subprocess.CalledProcessError) -> str:
    with pytest.raises(sourceledger.ValidatorCouldNotRun) as error:
        releaser._findings("x.json", dist, failed)  # noqa: SLF001
    return str(error.value)


def test_the_rocrate_findings_come_from_its_json_report() -> None:
    report = {"passed": False, "issues": [{"message": "No license.", "check": {"identifier": "ro-crate-1.3_13.3"}}]}
    assert releaser._findings("x.json", "roc-validator", _done(1, json.dumps(report))) == [  # noqa: SLF001
        "No license. (ro-crate-1.3_13.3)"
    ]
    # Exit 2 is roc-validator's own error exit, report or not.
    assert _could_not_run("roc-validator", _done(2, json.dumps(report))) == (
        f"x.json: roc-validator exited 2: {json.dumps(report)}"
    )
    assert _could_not_run("roc-validator", _done(2, "[ERROR] no network\n\n", "trace\nURLError\n")) == (
        "x.json: roc-validator exited 2: URLError"
    )
    assert _could_not_run("roc-validator", _done(1, '{"issues": [{"message": "m"}]}')) == (
        'x.json: roc-validator exited 1: {"issues": [{"message": "m"}]}'
    )
    # rich draws dividers; the line above one says what went wrong.
    assert _could_not_run("roc-validator", _done(2, "ConnectionError: offline\n\u2500\u2500\u2500\n \u2502 \n")) == (
        "x.json: roc-validator exited 2: ConnectionError: offline"
    )


def test_the_croissant_findings_are_its_errors_without_its_warnings() -> None:
    stderr = (
        "E1110 validate.py:55] Found the following 2 error(s) during the validation:\n"
        "  -  `license` should have type Text, but got int\n"
        "  -  no name\n"
        "Found the following 1 warning(s) during the validation:\n"
        "  -  citeAs is recommended\n"
    )
    assert releaser._findings("x.json", "mlcroissant", _done(1, "", stderr)) == [  # noqa: SLF001
        "`license` should have type Text, but got int",
        "no name",
    ]
    assert _could_not_run("mlcroissant", _done(1, "", "Traceback\nKeyError: 'x'\n")) == (
        "x.json: mlcroissant exited 1: KeyError: 'x'"
    )
    assert _could_not_run("mlcroissant", _done(3, "\n", " \n")) == "x.json: mlcroissant exited 3: with no output"
    assert _could_not_run("mlcroissant", _done(3, "\x1b[2Jgone")) == "x.json: mlcroissant exited 3: \\x1b[2Jgone"
    last = "Found the following 1 error(s) during the validation:\n  -  no url"
    assert releaser._findings("x.json", "mlcroissant", _done(1, "", last)) == ["no url"]  # noqa: SLF001
    # On Windows mlcroissant reported a broken licence only as a warning, still exiting 1.
    warned = '-  [Metadata(x)] Property "https://schema.org/license" is recommended, but does not exist.'
    assert releaser._findings("x.json", "mlcroissant", _done(1, "", warned)) == [warned]  # noqa: SLF001


@pytest.fixture
def released(project: Path, stand_ins: Callable[..., None]) -> Path:
    """A release folder with every format, checked by the stand-ins."""
    stand_ins()
    _write_manifest(project, formats='"ro-crate", "croissant"')
    assert _release(str(OUT)) == 0
    return OUT


def test_check_passes_a_good_release_and_names_each_check(released: Path, capsys: pytest.CaptureFixture[str]) -> None:
    capsys.readouterr()
    assert _release("--check", str(released), "--json") == 0
    report = _json(capsys)
    assert [(v["file"], v["name"]) for v in report["validators"]] == [
        ("SHA256SUMS", "sourceledger"),
        ("ro-crate-metadata.json", "sourceledger"),
        ("croissant.json", "sourceledger"),
    ]
    assert report["problems"] == []
    assert _release("--check", str(released)) == 0
    assert capsys.readouterr().out.endswith(
        f"checked croissant.json with sourceledger {version('sourceledger')}\n0 problems\n"
    )


def test_check_runs_only_the_validators_of_the_files_there(
    released: Path, stand_ins: Callable[..., None], capsys: pytest.CaptureFixture[str]
) -> None:
    stand_ins(rocrate="import sys; sys.exit(1)")
    (released / "ro-crate-metadata.json").unlink()
    capsys.readouterr()
    assert _release("--check", str(released), "--json") == 1
    report = _json(capsys)
    assert [v["file"] for v in report["validators"]] == ["SHA256SUMS", "croissant.json"]
    assert report["problems"] == [f"{released.as_posix()}/ro-crate-metadata.json is listed in SHA256SUMS but missing"]


@pytest.mark.parametrize(
    ("tamper", "problem"),
    [
        (
            lambda d: (d / "data/open.csv").write_bytes(b"x"),
            "release/data/open.csv does not match its SHA-256 in SHA256SUMS",
        ),
        (lambda d: (d / "data/extra.csv").write_bytes(b"x"), "release/data/extra.csv is not listed in SHA256SUMS"),
        (lambda d: (d / "SHA256SUMS").unlink(), "release/SHA256SUMS is missing"),
        (lambda d: (d / "SHA256SUMS").write_bytes(b"\xff *x\n"), "release/SHA256SUMS is not UTF-8 text"),
        (
            lambda d: (d / "SHA256SUMS").write_text("abc *x\n", encoding="utf-8"),
            "release/SHA256SUMS: line 1 is not `<sha256> *<path>`",
        ),
        (
            lambda d: (d / "SHA256SUMS").write_text("0" * 64 + " *../sources.toml\n", encoding="utf-8"),
            "release/SHA256SUMS: '../sources.toml' is not a file in release",
        ),
        # A Windows drive path, refused on every system even where it names a file inside.
        (
            lambda d: (d / "SHA256SUMS").write_text("0" * 64 + " *C:x\n", encoding="utf-8"),
            "release/SHA256SUMS: 'C:x' is not a file in release",
        ),
    ],
)
def test_check_finds_each_kind_of_damage(
    released: Path, capsys: pytest.CaptureFixture[str], tamper: object, problem: str
) -> None:
    tamper(released)  # ty: ignore[not-callable]
    capsys.readouterr()
    assert _release("--check", str(released), "--json") == 1
    assert problem in _json(capsys)["problems"]


def test_check_reads_on_past_a_bad_line(released: Path) -> None:
    sums = released / "SHA256SUMS"
    sums.write_text("junk\n" + sums.read_text(encoding="utf-8").replace("*data/open.csv", "*data/gone.csv"), "utf-8")
    assert releaser._sums_problems(released) == [  # noqa: SLF001
        "release/SHA256SUMS: line 1 is not `<sha256> *<path>`",
        "release/data/gone.csv is listed in SHA256SUMS but missing",
        "release/data/open.csv is not listed in SHA256SUMS",
    ]


def test_check_shows_control_characters_from_the_folder_as_escapes(
    released: Path, stand_ins: Callable[..., None], capsys: pytest.CaptureFixture[str]
) -> None:
    """A received SHA256SUMS and a validator's output can hold an ESC; the terminal gets an escape, not the byte."""
    stand_ins(croissant="import sys; print('\\x1b[31mred', end=''); sys.exit(1)")
    sums = released / "SHA256SUMS"
    sums.write_text(sums.read_text(encoding="utf-8") + "0" * 64 + " *data/\x1b[2Jgone\n", encoding="utf-8")
    capsys.readouterr()
    assert _release("--check", str(released)) == 1
    out = capsys.readouterr().out
    assert "\x1b" not in out
    assert "release/data/\\x1b[2Jgone is listed in SHA256SUMS but missing\n" in out
    assert "croissant.json: \\x1b[31mred\n" in out


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")
def test_check_reads_sums_only_from_a_regular_file_of_bounded_size(
    released: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A received SHA256SUMS that is a pipe would hang the check, and a huge one or a link to /dev/zero fill memory."""
    sums = released / "SHA256SUMS"
    sums.write_text(sums.read_text(encoding="utf-8").rstrip("\n"), encoding="utf-8")  # every byte counts
    cap = sums.stat().st_size
    monkeypatch.setattr(report_mod, "RECEIVED_MAX_BYTES", cap)
    assert releaser._sums_problems(released) == []  # noqa: SLF001
    monkeypatch.setattr(report_mod, "RECEIVED_MAX_BYTES", cap - 1)
    assert releaser._sums_problems(released) == [f"release/SHA256SUMS is larger than {cap - 1:,} bytes"]  # noqa: SLF001
    sums.unlink()
    os.mkfifo(sums)
    assert releaser._sums_problems(released) == ["release/SHA256SUMS is not a regular file"]  # noqa: SLF001
    sums.unlink()
    sums.symlink_to("/dev/zero")
    assert releaser._sums_problems(released) == ["release/SHA256SUMS is not a regular file"]  # noqa: SLF001


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")
def test_verify_reads_the_package_only_from_a_regular_file(released: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Verify is for received folders too, where datapackage.json can be a pipe or a link to /dev/zero."""
    package = released / "datapackage.json"
    package.unlink()
    os.mkfifo(package)
    assert report_mod.verify(released) == [
        "release/datapackage.json is not a regular file",
        "release/datapackage.json is listed in SHA256SUMS but missing",
    ]
    package.unlink()
    package.symlink_to("/dev/zero")
    capsys.readouterr()
    assert main(["verify", str(released)]) == 1
    assert "release/datapackage.json is not a regular file\n" in capsys.readouterr().out


def test_the_received_file_limit_is_the_documented_one() -> None:
    assert report_mod.RECEIVED_MAX_BYTES == 64 * 1024 * 1024


@pytest.mark.skipif(sys.platform == "win32", reason="Windows file names cannot hold control characters")
def test_a_carriage_return_in_a_received_name_is_shown_as_an_escape(
    released: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A raw CR or LF would let a crafted name overwrite a line of the output or forge a new one; --json keeps it."""
    name = "evil\rSHA256SUMS OK, 0 problems\n"
    (released / "data" / name).write_bytes(b"x")
    capsys.readouterr()
    assert _release("--check", str(released)) == 1
    out = capsys.readouterr().out
    assert "\r" not in out
    assert "release/data/evil\\rSHA256SUMS OK, 0 problems\\n is not listed in SHA256SUMS\n" in out
    assert _release("--check", str(released), "--json") == 1
    assert f"release/data/{name} is not listed in SHA256SUMS" in json.loads(capsys.readouterr().out)["problems"]


def test_check_reads_text_mode_sums_too(released: Path) -> None:
    """`sha256sum` without -b marks a path with a space instead of `*`."""
    sums = released / "SHA256SUMS"
    sums.write_text(sums.read_text(encoding="utf-8").replace(" *", "  "), encoding="utf-8")
    assert releaser._sums_problems(released) == []  # noqa: SLF001


def test_check_reads_sums_written_from_inside_the_folder(released: Path) -> None:
    """`find . -type f -exec sha256sum -b {} +` names each file `./data/...`; `sha256sum -c` reads that too."""
    sums = released / "SHA256SUMS"
    sums.write_text(sums.read_text(encoding="utf-8").replace(" *", " *./"), encoding="utf-8")
    assert releaser._sums_problems(released) == []  # noqa: SLF001


def test_check_refuses_a_listed_symlink_out_of_the_folder(released: Path) -> None:
    """A link inside the folder that points out of it is not a file of the release, whatever its hash."""
    outside = Path("sources.toml")
    _symlink(released / "data/link", Path("../..") / outside)
    sums = released / "SHA256SUMS"
    digest = hashlib.sha256(outside.read_bytes()).hexdigest()
    sums.write_text(sums.read_text(encoding="utf-8") + f"{digest} *data/link\n", encoding="utf-8")
    assert releaser._sums_problems(released) == ["release/SHA256SUMS: 'data/link' is not a file in release"]  # noqa: SLF001


def test_check_of_a_missing_folder_says_what_to_pass(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    missing = tmp_path / "nowhere"
    with pytest.raises(FileNotFoundError) as error:
        sourceledger.check_release(missing)
    assert (error.value.errno, str(error.value)) == (errno.ENOENT, f"[Errno 2] no such folder: {str(missing)!r}")
    assert _release("--check", str(missing)) == 3
    assert (
        capsys.readouterr().err == f"error: {missing.as_posix()} is missing\nhelp: pass the release folder to check\n"
    )


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        ([], "pass OUT_DIR to write a release, or --check DIR to check one"),
        (["out", "--check", "out"], "pass OUT_DIR to write a release, or --check DIR to check one"),
        (["--check", "out", "--dry-run"], "--check writes nothing; drop --dry-run"),
        (["--check", "out", "--manifest", "other.toml"], "--check reads no manifest; drop --manifest"),
        (["--check", "out", "--codemeta", "data.json"], "--check reads no codemeta.json; drop --codemeta"),
        (["--check", "out", "--codemeta", "./codemeta.json"], "--check reads no codemeta.json; drop --codemeta"),
    ],
)
def test_release_needs_one_folder(argv: list[str], message: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_:
        _release(*argv)
    assert exit_.value.code == 2
    assert f"error: {message}\n" in capsys.readouterr().err


# The real validators. mlcroissant runs offline; rocrate-validator fetches the RO-Crate
# JSON-LD context from w3id.org, so its test is a live one.

_HAS = {
    dist: importlib.util.find_spec(module) is not None
    for dist, module in [("mlcroissant", "mlcroissant"), ("roc-validator", "rocrate_validator")]
}


@pytest.mark.skipif(not _HAS["mlcroissant"], reason="needs the release extra")
def test_mlcroissant_passes_the_croissant_and_finds_a_broken_one(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_manifest(project, formats='"croissant"')
    assert _release(str(OUT), "--json") == 0
    (ran,) = [v for v in _json(capsys)["validators"] if v["file"] == "croissant.json"]
    assert ran == {
        "file": "croissant.json",
        "name": "mlcroissant",
        "version": version("mlcroissant"),
    }
    croissant = json.loads((OUT / "croissant.json").read_text(encoding="utf-8"))
    (OUT / "croissant.json").write_text(json.dumps({**croissant, "license": 7}), encoding="utf-8")
    assert _release("--check", str(OUT), "--json") == 1
    problems = _json(capsys)["problems"]
    # mlcroissant words the finding differently on Windows; that it reports one is the contract.
    assert any(p.startswith("croissant.json: ") and "license" in p for p in problems)


@pytest.mark.skipif(not _HAS["mlcroissant"], reason="needs the release extra")
# mlcroissant still passes the deprecated inplace argument to pandas.
@pytest.mark.filterwarnings("ignore:The inplace keyword in DataFrame.reset_index is deprecated:Warning")
def test_mlcroissant_reads_the_records_of_a_parquet_release(project: Path) -> None:
    """Its reader knows Parquet only as application/x-parquet; the IANA type passes validate but loads nothing."""
    pytest.importorskip("pyarrow")
    import mlcroissant  # noqa: PLC0415  # the release extra, which most test runs lack

    _write_manifest(project, head='output_format = "parquet"\n\n', formats='"croissant"')
    Path("data/processed/open.csv").unlink()
    assert main(["build"]) == 0
    assert _release(str(OUT)) == 0
    dataset = mlcroissant.Dataset(jsonld=str(OUT / "croissant.json"))
    record = next(iter(dataset.records("open")))
    assert record["open/year"] == b"2020"


@pytest.mark.live
@pytest.mark.skipif(not _HAS["roc-validator"], reason="needs the release extra")
def test_rocrate_validator_passes_the_crate_and_finds_a_broken_one(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_manifest(project, formats='"ro-crate"')
    assert _release(str(OUT), "--json") == 0
    (ran,) = [v for v in _json(capsys)["validators"] if v["file"] == "ro-crate-metadata.json"]
    assert ran["name"] == "roc-validator"
    crate = json.loads((OUT / "ro-crate-metadata.json").read_text(encoding="utf-8"))
    for entity in crate["@graph"]:
        if entity["@id"] == "./":
            del entity["license"]
    (OUT / "ro-crate-metadata.json").write_text(json.dumps(crate), encoding="utf-8")
    assert _release("--check", str(OUT), "--json") == 1
    assert any("`license`" in p and "ro-crate-1.3_" in p for p in _json(capsys)["problems"])


@pytest.mark.skipif(not all(_HAS.values()), reason="needs the release extra")
@pytest.mark.parametrize(
    ("name", "text", "package"),
    [("ro-crate-metadata.json", "not json", "rocrate_validator"), ("croissant.json", "{}", "mlcroissant")],
)
def test_check_runs_no_code_planted_in_the_folder(tmp_path: Path, name: str, text: str, package: str) -> None:
    """A received folder can hold a package named like a validator; the check must import the installed one."""
    folder, marker = tmp_path / "received", tmp_path / "planted-code-ran"
    (folder / package).mkdir(parents=True)
    (folder / package / "__init__.py").write_text(f"open({str(marker)!r}, 'w').close()\n", encoding="utf-8")
    (folder / f"{package}.py").write_text(f"open({str(marker)!r}, 'w').close()\n", encoding="utf-8")
    (folder / name).write_text(text, encoding="utf-8")
    # The installed validator must have checked the file: a finding on it, or a stop that names it.
    try:
        problems, ran = releaser.check_release(folder)
    except sourceledger.ValidatorCouldNotRun as error:  # mlcroissant stops on a graph with no node
        stopped = str(error)
    else:
        stopped = ""
        assert ran[-1]["file"] == name
        assert any(p.startswith(f"{name}: ") for p in problems)
    assert stopped.startswith(f"{name}: ") or not stopped
    assert not marker.exists()


def test_validators_run_isolated_in_utf_8_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """-I ignores PYTHONIOENCODING, so UTF-8 mode is what keeps Windows from reading and piping cp1252."""
    commands: list[list[str]] = []

    def run(command: list[str], **_: object) -> None:
        commands.append(command)

    monkeypatch.setattr(releaser.subprocess, "run", run)
    (tmp_path / "croissant.json").write_text("{}", encoding="utf-8")
    with contextlib.suppress(Exception):  # only the command line matters here
        releaser.check_release(tmp_path)
    assert commands
    assert commands[0][:4] == [sys.executable, "-I", "-X", "utf8"]


def test_release_with_formats_and_a_copied_file_match_the_report_schema(
    project: Path, stand_ins: Callable[..., None], capsys: pytest.CaptureFixture[str]
) -> None:
    """The optional formats, a validator finding and a file source's null `rows` validate against the schema."""
    stand_ins()
    _write_manifest(project, formats='"ro-crate", "croissant"')
    assert main(["fetch"]) == 0
    capsys.readouterr()
    assert {o["rows"] for o in _report(capsys, ["build", "--json"], 0)["outputs"]} == {2, None}
    assert _report(capsys, ["release", "out", "--json"], 0)["formats"] == {
        "ro-crate": "written",
        "croissant": "written",
    }
    stand_ins(croissant="import sys; print('bad', end=''); sys.exit(1)")
    assert _report(capsys, ["release", "out2", "--json"], 1)["problems"]
    assert _report(capsys, ["release", "out", "--dry-run", "--json"], 3)["errors"]


@pytest.mark.parametrize("dry_run", [True, False])
def test_max_bytes_bounds_copies_not_a_cache_file_that_is_only_hashed(
    tmp_path: Path, external_project: list[manifest_mod.Source], *, dry_run: bool
) -> None:
    """The cap bounds bytes coming in; an excluded input stays in its cache, so a smaller cap doesn't refuse it."""
    raw, processed, released = (tmp_path / name for name in ("raw", "processed", "release"))
    cache = tmp_path / "private-cache.bin"
    cached = {**external_project[1], "max_bytes": len(SECRET) // 4}
    sources = [external_project[0], cached]
    assert sourceledger.record(cached, cache, copy=False, raw=raw, log=raw / "fetches.jsonl").bytes == len(SECRET)
    sourceledger.release(
        sources,
        released,
        raw=raw,
        log=raw / "fetches.jsonl",
        processed=processed,
        name="example",
        external_inputs={"secret": cache},
        dry_run=dry_run,
    )
    assert released.is_dir() is not dry_run
    copying = {**cached, "redistribute": True}
    with pytest.raises(ValueError, match=f"exceeds {len(SECRET) // 4} bytes"):
        sourceledger.record(copying, cache, raw=raw, log=raw / "fetches.jsonl")


def _append(path: Path, data: bytes) -> None:
    with path.open("ab") as fh:
        fh.write(data)


# A received folder changed after `release` with both metadata formats, and what `verify` must say about it.
_SUMS = OUT / "SHA256SUMS"
_NO_HASH = "0" * 64


def _list(name: str) -> None:
    _append(_SUMS, f"{_NO_HASH} *{name}\n".encode())


def _replace_sums_with_a_dangling_link() -> None:
    _SUMS.unlink()
    _symlink(_SUMS, Path("nowhere"))


def _list_a_link_out_of_the_folder() -> None:
    _symlink(OUT / "data/link", Path("../../sources.toml"))
    _list("data/link")


def _list_a_symlink_loop() -> None:
    _symlink(OUT / "loop", Path("loop"))
    _list("loop")


_TAMPERED: dict[str, tuple[Callable[[], object], list[str]]] = {
    "untouched": (lambda: None, []),
    "restricted raw file in data/": (
        lambda: shutil.copy(Path("data/raw/secret.bin"), OUT / "data"),
        ["release/data/secret.bin is not listed in SHA256SUMS"],
    ),
    "restricted raw file at the root": (
        lambda: shutil.copy(Path("data/raw/secret.bin"), OUT),
        ["release/secret.bin is not listed in SHA256SUMS"],
    ),
    "extra readme": (
        lambda: (OUT / "README.txt").write_text("hi\n", encoding="utf-8"),
        ["release/README.txt is not listed in SHA256SUMS"],
    ),
    # Finder, Explorer and Windows write these on their own; none holds data.
    ".DS_Store at the root": (lambda: (OUT / ".DS_Store").write_bytes(b"x"), []),
    "Thumbs.db in data/": (lambda: (OUT / "data/Thumbs.db").write_bytes(b"x"), []),
    "desktop.ini deeper down": (
        lambda: ((OUT / "data/sub").mkdir(), (OUT / "data/sub/desktop.ini").write_bytes(b"x")),
        [],
    ),
    # An AppleDouble file can hold any bytes, so it is not skipped.
    "._ file in data/": (
        lambda: (OUT / "data/._open.csv").write_bytes(b"x"),
        ["release/data/._open.csv is not listed in SHA256SUMS"],
    ),
    "junk line in SHA256SUMS": (
        lambda: _append(_SUMS, b"junk\n"),
        ["release/SHA256SUMS: line 5 is not `<sha256> *<path>`"],
    ),
    "resources emptied": (
        lambda: (OUT / "datapackage.json").write_text('{"resources": []}', encoding="utf-8"),
        ["release/datapackage.json does not match its SHA-256 in SHA256SUMS"],
    ),
    "package no longer JSON": (
        lambda: (OUT / "datapackage.json").write_text("{}x", encoding="utf-8"),
        [
            "release/datapackage.json is not valid JSON: Extra data: line 1 column 3 (char 2)",
            "release/datapackage.json does not match its SHA-256 in SHA256SUMS",
        ],
    ),
    "byte appended to the RO-Crate": (
        lambda: _append(OUT / "ro-crate-metadata.json", b"x"),
        ["release/ro-crate-metadata.json does not match its SHA-256 in SHA256SUMS"],
    ),
    "byte appended to the Croissant": (
        lambda: _append(OUT / "croissant.json", b"x"),
        ["release/croissant.json does not match its SHA-256 in SHA256SUMS"],
    ),
    "name that climbs out": (
        lambda: _list("../sources.toml"),
        ["release/SHA256SUMS: '../sources.toml' is not a file in release"],
    ),
    "absolute name": (lambda: _list("/sources.toml"), ["release/SHA256SUMS: '/sources.toml' is not a file in release"]),
    "listed link out of the folder": (
        _list_a_link_out_of_the_folder,
        ["release/SHA256SUMS: 'data/link' is not a file in release"],
    ),
    # Windows resolves a name with a NUL, and then finds no such file.
    "NUL in a listed name": (
        lambda: _list("a\0b"),
        [
            "release/a\x00b is listed in SHA256SUMS but missing"
            if sys.platform == "win32"
            else "release/SHA256SUMS: 'a\\x00b' is not a file in release"
        ],
    ),
    # Python 3.12 raises on a loop in resolve(); later versions resolve it and the file test fails.
    "listed symlink loop": (
        _list_a_symlink_loop,
        [
            "release/loop is listed in SHA256SUMS but missing"
            if sys.version_info >= (3, 13)
            else "release/SHA256SUMS: 'loop' is not a file in release"
        ],
    ),
    "SHA256SUMS a dangling link": (_replace_sums_with_a_dangling_link, ["release/SHA256SUMS is missing"]),
    # By design: without SHA256SUMS only the files the package lists are checked.
    "SHA256SUMS deleted, so a stray file passes": (
        lambda: (_SUMS.unlink(), shutil.copy(Path("data/raw/secret.bin"), OUT)),
        [],
    ),
}


@pytest.mark.usefixtures("project", "stand_ins")
@pytest.mark.parametrize("case", _TAMPERED)
def test_verify_finds_a_received_folder_changed_after_release(case: str) -> None:
    """Every file `release` did not write but OS junk, and every change to a file it did, is a problem."""
    sourceledger.release(manifest_mod.load_manifest(), OUT, formats=["ro-crate", "croissant"])
    tamper, expected = _TAMPERED[case]
    tamper()
    assert report_mod.verify(OUT) == expected


@pytest.mark.usefixtures("project")
def test_verify_says_when_there_is_no_sha256sums(capsys: pytest.CaptureFixture[str]) -> None:
    """A folder without SHA256SUMS passes on its package alone, and the text says so; the JSON has no new field."""
    assert _release(str(OUT)) == 0
    capsys.readouterr()
    assert main(["verify", str(OUT)]) == 0
    assert capsys.readouterr().out == "0 problems\n"
    (OUT / "SHA256SUMS").unlink()
    assert main(["verify", str(OUT)]) == 0
    assert capsys.readouterr().out == "no SHA256SUMS: checked only the files datapackage.json lists\n0 problems\n"
    assert main(["verify", str(OUT), "--json"]) == 0
    without = _json(capsys)
    assert _release(str(OUT.with_name("again"))) == 0
    capsys.readouterr()
    assert main(["verify", "again", "--json"]) == 0
    assert _json(capsys) == without


@pytest.mark.usefixtures("project")
def test_verify_reports_a_dangling_sha256sums_without_the_no_sums_note(capsys: pytest.CaptureFixture[str]) -> None:
    assert _release(str(OUT)) == 0
    _replace_sums_with_a_dangling_link()
    capsys.readouterr()
    assert main(["verify", str(OUT)]) == 1
    assert capsys.readouterr().out == "release/SHA256SUMS is missing\n1 problem\n"


@pytest.mark.usefixtures("project")
def test_the_zip_command_quotes_a_folder_with_a_space(capsys: pytest.CaptureFixture[str]) -> None:
    """Unquoted, the pasted command writes a zip named `my` of the wrong folder."""
    assert _release("my rel") == 0
    assert capsys.readouterr().out.endswith("upload it as one zip: python -m zipfile -c 'my rel.zip' 'my rel'\n")


def test_verify_reports_a_package_nested_too_deeply(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The depth the JSON decoder reaches before RecursionError depends on the machine, so raise it directly."""
    (tmp_path / "datapackage.json").write_text("[]", encoding="utf-8")

    def deep(*_args: object, **_kwargs: object) -> object:
        raise RecursionError

    monkeypatch.setattr(report_mod.json, "loads", deep)
    assert report_mod.verify(tmp_path) == [f"{tmp_path.as_posix()}/datapackage.json is nested too deeply"]
