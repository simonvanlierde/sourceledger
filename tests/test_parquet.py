"""Parquet keeps the table contract, provenance and package checks of CSV outputs."""

import json
import subprocess
import sys
import tracemalloc
from pathlib import Path

import polars as pl
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from support import builder_mod, report_mod

import sourceledger
from sourceledger import ledger
from sourceledger import manifest as manifest_mod
from sourceledger.cli import main


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "input.csv"
    source.write_text('code,value\n001,1.10\n002,""\n', encoding="utf-8", newline="")
    Path("sources.toml").write_text(
        f"""output_format = "parquet"
[[source]]
id = "example"
status = "implemented"
url = "{source.as_uri()}"
terms = "CC0-1.0"
terms_url = "https://example.org/terms"
license = "CC0-1.0"
redistribute = true
""",
        encoding="utf-8",
    )
    return source


def test_parquet_build_and_validate(project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert [main([stage]) for stage in ("fetch", "build", "validate")] == [0, 0, 0]
    out = Path("data/processed/example.parquet")
    assert "2 rows -> data/processed/example.parquet" in capsys.readouterr().out
    table = pl.read_parquet(out)
    metadata = pq.read_metadata(out)
    assert {metadata.row_group(0).column(i).compression for i in range(metadata.num_columns)} == {"ZSTD"}
    assert table.schema == dict.fromkeys(
        ["source_id", "source_url", "retrieved_at", "vintage", "raw_sha256", "code", "value"], pl.String
    )
    rows = list(builder_mod.read_output(out))
    assert [(row["code"], row["value"]) for row in rows] == [("001", "1.10"), ("002", "")]
    assert {row["source_id"] for row in rows} == {"example"}
    package_path = Path("data/processed/datapackage.json")
    resource = json.loads(package_path.read_text(encoding="utf-8"))["resources"][0]
    assert resource["format"] == "parquet"
    assert resource["mediatype"] == "application/vnd.apache.parquet"
    assert "encoding" not in resource
    assert resource["path"] == out.name
    assert resource["schema"]["fields"] == [{"name": name, "type": "string"} for name in table.columns]
    before = out.read_bytes(), package_path.read_bytes()
    assert main(["build"]) == 0
    assert (out.read_bytes(), package_path.read_bytes()) == before
    assert main(["verify", "data/processed"]) == 0
    assert main(["report"]) == 0
    assert main(["validate", "--json", "--only", "example"]) == 0
    project.write_text("code,value\n003,2.0\n", encoding="utf-8", newline="")
    assert main(["fetch"]) == 0
    assert main(["validate"]) == 1
    assert "earlier fetch" in capsys.readouterr().out


@pytest.mark.parametrize("damage", [b"broken", b"", None])
@pytest.mark.usefixtures("project")
def test_parquet_damage_is_a_validation_problem(damage: bytes | None) -> None:
    assert main(["fetch"]) == main(["build"]) == 0
    out = Path("data/processed/example.parquet")
    if damage is None:
        table = pl.read_parquet(out).with_columns(pl.lit("wrong").alias("raw_sha256"))
        table.write_parquet(out)
    else:
        out.write_bytes(damage)
        with pytest.raises(ValueError, match=r"data/processed/example.parquet: not a readable Parquet table"):
            list(builder_mod.read_output(out))
    assert main(["validate", "--json"]) == 1


@pytest.mark.parametrize("value", ['"xml"', "true", "123", "[]"])
@pytest.mark.usefixtures("project")
def test_unknown_output_format_fails(value: str) -> None:
    manifest = Path("sources.toml")
    manifest.write_text(manifest.read_text(encoding="utf-8").replace('"parquet"', value), encoding="utf-8", newline="")
    with pytest.raises(ValueError, match=r"^output_format must be 'csv' or 'parquet'$"):
        manifest_mod.load_manifest()


@pytest.mark.usefixtures("project")
def test_the_library_reads_the_projects_output_format() -> None:
    """Build and validate use the manifest's format; a caller's own format still wins, and a plain list is CSV."""
    assert main(["fetch"]) == 0
    sources = sourceledger.load_manifest()
    assert sources.output_format == "parquet"
    assert all(p.suffix in {".parquet", ".json"} for p in sourceledger.build(sources))
    assert sourceledger.validate(sources) == []
    for problems in (sourceledger.validate(sources, output_format="csv"), sourceledger.validate(list(sources))):
        assert problems
        assert all("output_format is 'csv'; build again" in p for p in problems if ".parquet:" in p)
        assert not any("delete it" in p for p in problems)
    assert [p.name for p in sourceledger.build(list(sources))] == ["example.csv"]


@pytest.mark.usefixtures("project")
def test_the_library_and_the_cli_use_the_same_project_settings(capsys: pytest.CaptureFixture[str]) -> None:
    """A manifest that sets all three settings: build, validate and release agree with the CLI."""
    manifest = Path("sources.toml")
    head = 'name = "co2-annual"\nrelease_formats = ["ro-crate"]\n'
    manifest.write_text(head + manifest.read_text(encoding="utf-8"), encoding="utf-8")
    # ro-crate needs fields this codemeta.json lacks: a release that honours release_formats is refused.
    Path("codemeta.json").write_text(json.dumps({"name": "co2", "url": "https://example.org/co2"}), encoding="utf-8")
    assert main(["fetch"]) == 0
    sources = sourceledger.load_manifest()
    assert (sources.name, sources.output_format, sources.release_formats) == ("co2-annual", "parquet", ("ro-crate",))
    assert [p.name for p in sourceledger.build(sources)] == ["example.parquet"]
    package = Path("data/processed/datapackage.json")
    library = package.read_bytes(), Path("data/processed/example.parquet").read_bytes()
    assert json.loads(library[0])["name"] == "co2-annual"
    assert sourceledger.validate(sources) == []
    assert main(["build"]) == main(["validate"]) == 0
    assert (package.read_bytes(), Path("data/processed/example.parquet").read_bytes()) == library
    with pytest.raises(sourceledger.ReleaseError) as refused:
        sourceledger.release(sources, Path("out"), dry_run=True)
    assert "codemeta.json has no datePublished, which ro-crate needs" in refused.value.problems
    capsys.readouterr()
    assert main(["release", "out", "--dry-run", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["problems"] == refused.value.problems
    # The caller's own arguments still win over the manifest's.
    assert sourceledger.release(sources, Path("out"), formats=(), dry_run=True)["formats"]["ro-crate"] == "skipped"


@pytest.mark.usefixtures("project")
def test_release_ships_the_parquet_output_the_manifest_asks_for() -> None:
    assert main(["fetch"]) == 0
    sources = sourceledger.load_manifest()
    sourceledger.build(sources)
    result = sourceledger.release(sources, Path("out"))
    assert result["files"][0] == "data/example.parquet"
    assert pl.read_parquet("out/data/example.parquet")["code"].to_list() == ["001", "002"]


@pytest.mark.usefixtures("project")
def test_missing_extra_has_an_install_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    assert main(["fetch"]) == 0
    monkeypatch.setitem(sys.modules, "pyarrow", None)
    hint = (
        "Parquet needs the parquet extra: uv tool install 'sourceledger[parquet]' (CLI) "
        "or uv add 'sourceledger[parquet]' (project)"
    )
    with pytest.raises(ValueError, match="Parquet needs the parquet extra") as caught:
        builder_mod.build(manifest_mod.load_manifest(), output_format="parquet")
    assert str(caught.value) == hint
    assert not Path("data/processed/example.parquet").exists()


@pytest.mark.usefixtures("project")
def test_parquet_checks_the_package_hash_even_when_provenance_is_current() -> None:
    assert main(["fetch"]) == main(["build"]) == 0
    out = Path("data/processed/example.parquet")
    pl.read_parquet(out).with_columns(pl.lit("changed").alias("value")).write_parquet(out)
    expected = (
        "data/processed/datapackage.json describes an earlier build of data/processed/example.parquet; re-run build"
    )
    assert report_mod.validate(manifest_mod.load_manifest(), output_format="parquet") == [expected]
    assert report_mod.validate(manifest_mod.load_manifest(), output_format="parquet", only=["example"]) == [expected]


def test_core_import_keeps_parquet_backends_unloaded() -> None:
    subprocess.run(
        [sys.executable, "-c", "import sourceledger, sys; assert not {'polars', 'pyarrow'} & sys.modules.keys()"],
        check=True,
    )


@pytest.mark.usefixtures("project")
def test_parquet_partial_build_and_file_sources() -> None:
    assert main(["fetch"]) == main(["build"]) == 0
    sources = manifest_mod.load_manifest()
    package = Path("data/processed/datapackage.json")
    before = package.read_bytes()
    assert builder_mod.build(sources, only=[], output_format="parquet") == []
    assert package.read_bytes() == before
    assert report_mod.validate(sources, output_format="parquet") == []
    sources[0]["format"] = "file"
    builder_mod.build(sources, processed=Path("files"), output_format="parquet")
    assert Path("files/example.csv").read_bytes() == Path("input.csv").read_bytes()
    assert report_mod.validate(sources, processed=Path("files"), output_format="parquet") == []


@pytest.mark.usefixtures("project")
def test_parquet_empty_table_has_an_explicit_schema() -> None:
    Path("input.csv").write_text("code,value\n", encoding="utf-8", newline="")
    assert main(["fetch"]) == main(["build"]) == 0
    frame = pl.read_parquet("data/processed/example.parquet")
    assert frame.height == 0
    assert report_mod._scan(Path("data/processed/example.parquet"), {"source_id": "example"}) == (False, False)  # noqa: SLF001
    assert frame.schema == dict.fromkeys(
        ["source_id", "source_url", "retrieved_at", "vintage", "raw_sha256", "code", "value"], pl.String
    )
    assert main(["validate"]) == 1


def test_parquet_refuses_extra_row_fields_without_overwriting(tmp_path: Path) -> None:
    out = tmp_path / "table.parquet"
    out.write_bytes(b"previous build")
    with pytest.raises(ValueError, match="not in the header"):
        builder_mod._write_rows({"id": "test"}, out, {}, ["x"], [{"x": "1", "extra": "2"}])  # noqa: SLF001
    assert out.read_bytes() == b"previous build"


def test_parquet_fills_missing_cells_and_protects_the_stamp(tmp_path: Path) -> None:
    out = tmp_path / "table.parquet"
    builder_mod._write_rows(  # noqa: SLF001
        {"id": "test"}, out, {"source_id": "test"}, ["x"], [{}, {"x": "1", "source_id": "wrong"}]
    )
    assert list(builder_mod.read_output(out)) == [{"source_id": "test", "x": ""}, {"source_id": "test", "x": "1"}]


def test_parquet_does_not_keep_all_python_rows_beside_the_frame(tmp_path: Path) -> None:
    stamp = dict.fromkeys(["source_id", "source_url", "retrieved_at", "vintage", "raw_sha256"], "test")
    rows = ({"code": str(i), "value": "001.2300", "description": "test", "category": "group"} for i in range(300_000))
    tracemalloc.start()
    try:
        builder_mod._write_rows(  # noqa: SLF001
            {"id": "test"}, tmp_path / "table.parquet", stamp, ["code", "value", "description", "category"], rows
        )
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    # Native frame storage is outside tracemalloc; retaining these Python rows exceeds this budget.
    assert peak < 80 * 1024 * 1024


@pytest.mark.parametrize("output_format", ["csv", "parquet", "xml", True, []])
def test_output_format_schema_matches_manifest(tmp_path: Path, output_format: object) -> None:
    import jsonschema  # noqa: PLC0415

    manifest = tmp_path / "sources.toml"
    manifest.write_text(f"output_format = {json.dumps(output_format)}\n", encoding="utf-8", newline="")
    schema = json.loads(Path(ledger.__file__).with_name("sources.schema.json").read_text(encoding="utf-8"))
    accepted = jsonschema.Draft202012Validator(schema).is_valid({"output_format": output_format})
    try:
        manifest_mod.load_manifest(manifest)
    except ValueError:
        assert not accepted
    else:
        assert accepted


@settings(deadline=None, max_examples=25)
@given(values=st.lists(st.text(alphabet=st.characters(codec="utf-8"), max_size=30), max_size=8))
def test_parquet_round_trips_text(values: list[str], tmp_path_factory: pytest.TempPathFactory) -> None:
    out = tmp_path_factory.mktemp("parquet") / "table.parquet"
    rows = [{"value": value} for value in values]
    builder_mod._write_rows({"id": "test"}, out, {"source_id": "test"}, ["value"], rows)  # noqa: SLF001
    assert list(builder_mod.read_output(out)) == [{"source_id": "test", **row} for row in rows]


@pytest.mark.skipif(sys.platform != "linux", reason="VmHWM is a Linux process counter")
@pytest.mark.parametrize("operation", ["write", "validate"])
def test_parquet_native_memory_is_batched(tmp_path: Path, operation: str) -> None:
    peaks = []
    for size in (10_000, 1_000_000):
        out = tmp_path / f"{size}.parquet"
        code = """
import sys
from pathlib import Path
import importlib
builder_mod = importlib.import_module("sourceledger.builder")
report_mod = importlib.import_module("sourceledger.report")
size, out, operation = int(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
stamp = dict.fromkeys(["source_id", "source_url", "retrieved_at", "vintage", "raw_sha256"], "test")
if operation == "write":
    rows = (dict(code=str(i), value="001.2300", description="test description", category="group") for i in range(size))
    written = builder_mod._write_rows({"id": "test"}, out, stamp, ["code", "value", "description", "category"], rows)
    assert written == size
else:
    assert report_mod._scan(out, stamp) == (True, False)
print(next(line.split()[1] for line in Path("/proc/self/status").read_text().splitlines() if line.startswith("VmHWM:")))
"""
        command = [sys.executable, "-c", code, str(size), str(out)]
        written = subprocess.run([*command, "write"], check=True, capture_output=True, text=True)  # noqa: S603
        measured = (
            written
            if operation == "write"
            else subprocess.run([*command, "validate"], check=True, capture_output=True, text=True)  # noqa: S603
        )
        peaks.append(int(measured.stdout))
    # Increasing row count 100-fold must not retain a complete table in native memory.
    assert peaks[1] - peaks[0] < 48 * 1024


def test_parquet_batches_preserve_order_values_and_determinism(tmp_path: Path) -> None:
    out = tmp_path / "table.parquet"
    values = ["", "001.2300", "a\nb", '"quoted", comma', "\x00", "é", "\r\n"]
    expected = [{"source_id": "test", "value": values[i % len(values)]} for i in range(20_001)]
    snapshots = []
    for _ in range(2):
        count = builder_mod._write_rows({"id": "test"}, out, {"source_id": "test"}, ["value"], iter(expected))  # noqa: SLF001
        assert count == len(expected)
        assert list(builder_mod.read_output(out)) == expected
        assert pl.read_parquet(out).to_dicts() == expected
        metadata = pq.read_metadata(out)
        assert [metadata.row_group(i).num_rows for i in range(metadata.num_row_groups)] == [10_000, 10_000, 1]
        assert [batch.num_rows for batch in builder_mod._parquet_batches(out)] == [10_000, 10_000, 1]  # noqa: SLF001
        snapshots.append(out.read_bytes())
    assert snapshots[0] == snapshots[1]


def test_parquet_late_row_error_cleans_temporary_output(tmp_path: Path) -> None:
    out = tmp_path / "table.parquet"
    out.write_bytes(b"previous build")
    rows = ({"x": "1"} if i < 10_000 else {"extra": "2"} for i in range(10_001))
    with pytest.raises(ValueError, match="not in the header"):
        builder_mod._write_rows({"id": "test"}, out, {}, ["x"], rows)  # noqa: SLF001
    assert out.read_bytes() == b"previous build"
    assert list(tmp_path.iterdir()) == [out]


@pytest.mark.parametrize("provenance", [None, "old"])
def test_parquet_validation_reads_damaged_non_provenance_pages(tmp_path: Path, provenance: str | None) -> None:
    out = tmp_path / "table.parquet"
    pl.DataFrame({"source_id": [provenance] * 20_001, "value": ["test"] * 20_001}).write_parquet(
        out, row_group_size=10_000, compression="zstd"
    )
    metadata = pq.read_metadata(out)
    column = metadata.row_group(metadata.num_row_groups - 1).column(1)
    offset = column.dictionary_page_offset or column.data_page_offset
    with out.open("r+b") as target:
        target.seek(offset)
        target.write(b"\xff" * column.total_compressed_size)
    # Even when provenance is already stale, later ordinary columns must still decode.
    with pytest.raises(ValueError, match="not a readable Parquet table"):
        report_mod._scan(out, {"source_id": "test"})  # noqa: SLF001


@pytest.mark.parametrize("columns", [{"value": ["1"]}, {"source_id": [None], "value": ["1"]}])
def test_parquet_missing_or_null_provenance_is_stale(tmp_path: Path, columns: dict[str, list[str | None]]) -> None:
    out = tmp_path / "table.parquet"
    pl.DataFrame(columns).write_parquet(out)
    assert report_mod._scan(out, {"source_id": "test"}) == (True, True)  # noqa: SLF001


def test_parquet_validation_rejects_invalid_utf8_after_stale_batch(tmp_path: Path) -> None:
    out = tmp_path / "table.parquet"
    schema = pa.schema([("source_id", pa.string()), ("value", pa.string())])
    with pq.ParquetWriter(out, schema, compression="zstd") as writer:
        writer.write_table(
            pa.Table.from_pydict({"source_id": ["old"] * 10_000, "value": ["valid"] * 10_000}, schema=schema)
        )
        invalid = pa.array([b"\xff"]).cast(pa.string(), safe=False)
        writer.write_table(pa.Table.from_arrays([pa.array(["test"]), invalid], schema=schema))
    with pytest.raises(ValueError, match="not a readable Parquet table"):
        report_mod._scan(out, {"source_id": "test"})  # noqa: SLF001


@pytest.mark.usefixtures("project")
@pytest.mark.parametrize("output_format", ["csv", "parquet"])
def test_parquet_writes_parser_cells_as_csv_does(output_format: str) -> None:
    """A parser returning None or numbers gets the same cells whichever format is written."""
    assert main(["fetch"]) == 0

    def loose(_source: manifest_mod.Source, _data: bytes) -> tuple[list[str], list[dict]]:
        return ["code", "value"], [{"code": 7, "value": None}]

    sources = manifest_mod.load_manifest()
    builder_mod.build(sources, parse=loose, output_format=output_format)
    row = next(builder_mod.read_output(Path(f"data/processed/example.{output_format}")))
    assert (row["code"], row["value"]) == ("7", "")


def test_parquet_refuses_rows_of_unequal_width(tmp_path: Path) -> None:
    """A row longer than the others is an error, not cells dropped silently."""
    with pytest.raises(ValueError, match="zip"):
        builder_mod._write_cells({"id": "x"}, tmp_path / "x.parquet", {}, ["a"], [["1"], ["2", "3"]])  # noqa: SLF001
