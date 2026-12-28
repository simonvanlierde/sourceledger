"""The examples in the README and the docs page, run as written, with a local file for the publisher."""

import ast
import json
import re
import runpy
import shlex
import shutil
import signal
import subprocess
import sys
from datetime import date
from importlib.metadata import version
from pathlib import Path

import jsonschema
import pytest
from support import builder_mod, fetcher_mod, report_mod

from sourceledger import cli, ledger
from sourceledger import manifest as manifest_mod
from sourceledger.cli import main

ROOT = Path(__file__).parents[1]
README = (ROOT / "README.md").read_text(encoding="utf-8")
REFERENCE = (ROOT / "docs" / "reference.md").read_text(encoding="utf-8")
RECIPES = (ROOT / "docs" / "recipes.md").read_text(encoding="utf-8")
SCHEMA = json.loads((Path(ledger.__file__).parent / "sources.schema.json").read_text(encoding="utf-8"))
FIXTURE = "year,mean,unc\n2022,418.53,0.12\n2023,421.08,0.12\n"


def _block(text: str, heading: str, lang: str) -> str:
    """The first fenced `lang` block in the section under `heading`."""
    assert f"\n{heading}\n" in text, f"no heading {heading!r}"
    section = text.split(f"\n{heading}\n", 1)[1].split("\n## ", 1)[0]
    match = re.search(rf"```{lang}\n(.*?)```", section, re.DOTALL)
    assert match, f"no {lang} block under {heading}"
    return match.group(1)


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The quick start's sources.toml, its URL pointed at a local copy; the test runs in the project."""
    upstream = tmp_path / "upstream" / "co2-annmean-mlo.csv"
    upstream.parent.mkdir()
    upstream.write_text(FIXTURE, encoding="utf-8", newline="")
    manifest, count = re.subn(
        r'^url = ".*"$', f'url = "{upstream.as_uri()}"', _block(README, "## Quick start", "toml"), flags=re.MULTILINE
    )
    assert count == 1
    (tmp_path / "sources.toml").write_text(manifest, encoding="utf-8", newline="")
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.mark.usefixtures("project")
def test_the_quick_start_runs() -> None:
    """The manifest the README starts with fetches, builds and validates."""
    assert [main([stage]) for stage in ("fetch", "build", "validate")] == [0, 0, 0]
    assert [row["mean"] for row in builder_mod.read_output(Path("data/processed/co2.csv"))] == ["418.53", "421.08"]


def test_the_own_reader_example_runs(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The project entry point in "Your own readers" runs every stage with its reader."""
    module = project / "pipeline.py"
    module.write_text(_block(RECIPES, "## Write a custom reader", "python"), encoding="utf-8", newline="")
    entry = runpy.run_path(str(module))["main"]
    codes = []
    for stage in ("fetch", "build", "validate"):
        monkeypatch.setattr(sys, "argv", ["my-dataset", stage])
        monkeypatch.setattr(signal, "signal", lambda *_: None)
        with pytest.raises(SystemExit) as exit_:
            entry()
        codes.append(exit_.value.code)
    assert codes == [0, 0, 0]


def test_every_schema_line_names_the_published_schema() -> None:
    """The docs show the line `init` writes: the schema at this version's tag. A release bumps both."""
    docs = [README, *[p.read_text(encoding="utf-8") for p in (ROOT / "docs").rglob("*.md")]]
    urls = [url for text in docs for url in re.findall(r"^#:schema (\S+)$", text, re.MULTILINE)]
    assert urls
    assert set(urls) == {SCHEMA["$id"].replace("/main/", f"/v{version('sourceledger')}/")}


def test_the_pudl_example_pins_this_version() -> None:
    """A release bumps the example's inline pin with the schema links, so readers run what the docs describe."""
    script = (ROOT / "docs" / "examples" / "pudl-revisions" / "generation.py").read_text(encoding="utf-8")
    assert re.findall(r'"sourceledger==([^"]+)"', script) == [version("sourceledger")]


def test_the_starter_example_is_the_quick_start_one() -> None:
    """`init` writes the README's example, commented out, so running the quick start covers both."""
    example = manifest_mod._STARTER[manifest_mod._STARTER.index("# [[source]]") :]  # noqa: SLF001
    assert "".join(line.removeprefix("# ") + "\n" for line in example.splitlines()) == _block(
        README, "## Quick start", "toml"
    )


def test_the_reference_names_every_stage_and_key() -> None:
    """A stage or manifest key added without docs fails here."""
    names = [*cli._STAGES, *SCHEMA["properties"], *SCHEMA["$defs"]["source"]["properties"]]  # noqa: SLF001
    # A table key is named as a table: `[[source]]`.
    assert [name for name in names if not re.search(rf"`(\[\[)?{name}[`\] ]", REFERENCE)] == []


def test_the_pudl_comparison_runs_on_two_small_releases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """compare.py, from the PUDL recipe, on two made-up tables with the PUDL column names."""
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    dates = [date(year, 1, 1) for year in (2023, 2024, 2025)] * 2
    old = {
        "plant_id_eia": [1, 1, 1, 2, 2, 2],
        "generator_id": ["a"] * 3 + ["b"] * 3,
        "report_date": dates,
        "net_generation_mwh": [10.0, 11.0, 12.0, 20.0, 21.0, 22.0],
        "total_mmbtu": [100.0, 110.0, 120.0, 200.0, 210.0, 220.0],
        "data_maturity": ["final", "final", "provisional"] * 2,
        "fuel_type_code_pudl": ["coal"] * 3 + ["gas"] * 3,
    }
    new = {**old, "total_mmbtu": [100.0, 110.0, 130.0, 200.0, 210.0, 220.0], "data_maturity": ["final"] * 6}
    for name, columns in (("old", old), ("new", new)):
        pq.write_table(pa.table(columns), tmp_path / f"{name}.parquet")
    monkeypatch.setattr(sys, "argv", ["compare.py", str(tmp_path / "old.parquet"), str(tmp_path / "new.parquet")])
    runpy.run_path(str(ROOT / "docs" / "examples" / "pudl-revisions" / "compare.py"))
    out = capsys.readouterr().out
    assert "keys added 0 | removed 0" in out
    assert "total_mmbtu: 1 changed, in report years 2025-2025" in out
    assert "new 2025 data_maturity: {'final': 2}" in out
    # Coal at 95 and gas at 53.06 kg/MMBtu: 2025 goes from 23,073 to 24,023 kg, under one kt.
    assert out.endswith("\n2025           0           0  +4.12%\n")


def test_pudl_downstream_release_names_the_input_for_each_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    example = ROOT / "docs" / "examples" / "pudl-revisions"
    parse = runpy.run_path(str(example / "generation.py"))["annual_generation"]
    manifest = (example / "generation-sources.toml").read_text(encoding="utf-8")
    manifest = re.sub(r"^sha256 *=.+\n", "", manifest, flags=re.MULTILINE)
    (tmp_path / "sources.toml").write_text(manifest, encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    years = [date(year, 1, 1) for year in (2023, 2024, 2025)]
    for identifier, values in (("generation-2026-09", [10, 20, 30]), ("generation-2026-10", [10, 20, 40])):
        path = tmp_path / f"{identifier}.parquet"
        pq.write_table(pa.table({"report_date": years, "net_generation_mwh": values}), path)
        assert main(["record", identifier, str(path)]) == 0

    assert main(["build"], parse=parse) == 0
    assert main(["release", "release"]) == 0
    assert main(["verify", "release"]) == 0
    assert main(["release", "--check", "release"]) == 0
    package = json.loads(Path("release/datapackage.json").read_text(encoding="utf-8"))
    for resource, value, vintage in zip(package["resources"], (30, 40), ("v2026.9.0", "v2026.10.0"), strict=True):
        provenance = resource["sourceledger"]
        assert vintage in provenance["vintage"]
        csv = (Path("release") / resource["path"]).read_text(encoding="utf-8")
        assert provenance["raw_sha256"] in csv
        assert csv.splitlines()[-1].endswith(f",2025,{value}")


def test_the_website_revision_example_matches_the_pipeline(project: Path) -> None:
    """The browser's recorded example must agree with real fetch/build/validate results."""
    example = json.loads((ROOT / "docs" / "_data" / "revision.json").read_text(encoding="utf-8"))
    guide = (ROOT / "docs" / "getting-started.md").read_text(encoding="utf-8")
    assert example["before_sha256"][:12] in guide
    home = (ROOT / "docs" / "index.md").read_text(encoding="utf-8")
    assert example["before_sha256"] in home
    assert example["after_sha256"] in home
    assert example["problem"] in home
    assert "| 2023 | 419.31 | <mark>**419.32**</mark> |" in home
    assert example["after_sha256"] in guide
    upstream = project / "upstream" / "co2-annmean-mlo.csv"
    sources = manifest_mod.load_manifest()
    upstream.write_text(example["before"], encoding="utf-8", newline="")
    (before,) = fetcher_mod.fetch(sources)
    builder_mod.build(sources)
    assert report_mod.validate(sources) == []
    assert before.sha256 == example["before_sha256"]
    upstream.write_text(example["after"], encoding="utf-8", newline="")
    (after,) = fetcher_mod.fetch(sources)
    assert after.sha256 == example["after_sha256"]
    assert before.sha256 != after.sha256
    assert report_mod.validate(sources) == [example["problem"]]
    builder_mod.build(sources)
    assert report_mod.validate(sources) == []


def test_the_publisher_revision_tutorial_runs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The tutorial creates its own input and manifest, then rebuilds after an edit."""
    guide = (ROOT / "docs" / "getting-started.md").read_text(encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    for heading in ("## Create a small source", "## Revise the publisher's file"):
        script = tmp_path / "example.py"
        script.write_text(_block(guide, heading, "python"), encoding="utf-8")
        if "Revise" in heading:
            (tmp_path / "before.jsonl").write_bytes(Path("data/fetches.jsonl").read_bytes())
        runpy.run_path(str(script))
        if "Create" in heading:
            assert [main([stage]) for stage in ("fetch", "build", "validate")] == [0, 0, 0]
        else:
            assert [main([stage]) for stage in ("fetch", "validate")] == [0, 1]
            assert main(["revisions", "before.jsonl"]) == 0
            assert [main([stage]) for stage in ("build", "validate")] == [0, 0]
    assert list(builder_mod.read_output(Path("data/processed/co2.csv")))[-1]["co2_ppm"] == "419.32"
    assert _shell(_block(guide, "## Record a file another tool downloaded", "sh")) == [0] * 5
    rows = list(builder_mod.read_output(Path("data/processed/co2.csv")))
    assert {row["retrieved_at"] for row in rows} == {"2026-11-05T09:30:00Z"}
    assert _shell(_block(guide, "## Release the dataset", "sh")) == [0, 0]
    assert sorted(p.relative_to("release-v1").as_posix() for p in Path("release-v1").rglob("*.*")) == [
        "data/co2.csv",
        "datapackage.json",
    ]
    assert report_mod.verify(Path("release-v1")) == []
    capsys.readouterr()
    run_script = tmp_path / "run.py"
    run_script.write_text(_block(guide, "## In Python", "python"), encoding="utf-8")
    runpy.run_path(str(run_script))
    out_lines = capsys.readouterr().out.splitlines()
    assert out_lines[:2] == ["[]", "2022 417.06 b5e4e235da30"]


def _shell(script: str) -> list[int]:
    """Run a docs shell block's mkdir, cp, `python -m zipfile` and sourceledger commands in-process.

    The exit code of each command; `&&` separates commands as a newline does, and `uvx` is dropped.
    """
    codes = []
    for command_line in re.split(r"\s*&&\s*|\n", script.strip()):
        command, *args = shlex.split(command_line.removeprefix("uvx "))
        if command == "mkdir":
            Path(*args).mkdir()
            codes.append(0)
        elif command == "cp":
            shutil.copy(*args)
            codes.append(0)
        elif command == "python" and args[:2] == ["-m", "zipfile"]:
            codes.append(subprocess.run([sys.executable, *args], check=False).returncode)  # noqa: S603  # a docs command
        else:
            assert command == "sourceledger", command_line
            codes.append(main(args))
    return codes


def _hashes(text: str) -> str:
    """`text` with each 12-digit hash prefix masked, since a release's hashes vary with its path and time."""
    return re.sub(r"\b[0-9a-f]{12}\b", "<hash>", text)


def test_the_check_a_dataset_page_matches_verify(project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """The recipient page's commands run on a real release, and each line it quotes is one verify prints."""
    page = (ROOT / "docs" / "check-a-dataset.md").read_text(encoding="utf-8")
    assert [main(["fetch"]), main(["build"]), main(["release", "release-v1"])] == [0, 0, 0]
    assert _shell("python -m zipfile -c release-v1.zip release-v1") == [0]
    shutil.rmtree("release-v1")
    download, unzip = _block(page, "## Get the folder", "sh").strip().splitlines()
    assert download.startswith("uvx zenodo_get 10.5281/zenodo.N")
    assert _shell(unzip) == [0]
    outputs = re.findall(r"```text \{[^}]*\}\n(.*?)```", page, re.DOTALL)
    assert len(outputs) == 4
    capsys.readouterr()
    assert _shell(_block(page, "## Check the files", "sh")) == [0]
    assert capsys.readouterr().out == outputs[0]
    shutil.copytree("release-v1", "pristine")

    for change, shown in zip(("tamper", "add", "flatten", "no sums"), [*outputs[1:], None], strict=True):
        shutil.rmtree("release-v1")
        shutil.copytree("pristine", "release-v1")
        data = Path("release-v1/data")
        if change == "tamper":
            (data / "co2.csv").write_bytes((data / "co2.csv").read_bytes().replace(b"418.53", b"418.54"))
        elif change == "add":
            (data / "raw.csv").write_text(FIXTURE, encoding="utf-8")
        elif change == "flatten":
            for file in list(data.iterdir()):
                file.rename(f"release-v1/{file.name}")
            data.rmdir()  # Zenodo keeps no folders
        else:
            Path("release-v1/SHA256SUMS").unlink()
        assert main(["verify", "release-v1"]) == (0 if shown is None else 1)
        captured = capsys.readouterr()
        printed = captured.out + captured.err  # a terminal shows the help line after the report
        if shown is None:
            assert f"`{printed.splitlines()[0]}`" in page
        else:
            assert _hashes(printed) == _hashes(shown)

    shutil.rmtree("release-v1")
    shutil.copytree("pristine", "release-v1")
    package = json.loads(Path("release-v1/datapackage.json").read_text(encoding="utf-8"))
    assert all(resource["sources"] and resource["licenses"] for resource in package["resources"])
    (project / "upstream" / "co2-annmean-mlo.csv").write_text(FIXTURE.replace("421.08", "421.09"), encoding="utf-8")
    assert [main(["fetch"]), main(["build"]), main(["release", "release-v2"])] == [0, 0, 0]
    capsys.readouterr()
    assert _shell(_block(page, "## Compare two versions", "sh")) == [0, 0, 0]
    example = re.search(r"`(changed co2: [^`]+)`", page)
    assert example
    assert _hashes(example.group(1)) in _hashes(capsys.readouterr().out)


def test_the_old_recipient_anchor_still_exists() -> None:
    """READMEs on PyPI and deposits link `secure-use.html#check-a-dataset-you-downloaded`."""
    secure_use = (ROOT / "docs" / "secure-use.md").read_text(encoding="utf-8")
    assert "\n## Check a dataset you downloaded\n" in secure_use
    assert "(check-a-dataset.md)" in secure_use


def test_every_recipe_is_python_that_parses() -> None:
    """The recipes for tools the tests do not install must at least be valid Python."""
    blocks = re.findall(r"```python\n(.*?)```", RECIPES, re.DOTALL)
    assert blocks
    for block in blocks:
        ast.parse(block)


def test_row_alignment_recipe_uses_project_comparison_rules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    Path("before.csv").write_text(
        "country,year,value\nNLD,2020,100\nDEU,2020,0\nBRA,2020,3\nIND,2020,20\n", encoding="utf-8"
    )
    Path("after.csv").write_text(
        "country,year,value\nIND,2020,20\nDEU,2020,100\nNLD,2020,101\nKEN,2020,1\n", encoding="utf-8"
    )
    code = _block(RECIPES, "## Compare two versions by row key", "python")
    exec(code, {})  # noqa: S102  # run the documented recipe against local tables
    assert capsys.readouterr().out == "{'change_n': 2, 'change_share_changed': 0.5}\n"
    Path("before.csv").write_text("country,year,value\nNLD,2020,NaN\n", encoding="utf-8")
    with pytest.raises(ValueError, match="comparison needs finite values"):
        exec(code, {})  # noqa: S102  # the project recipe, not alignment, rejects nonfinite values


def test_the_own_fetcher_recipe_records_each_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The loop downloads with urllib, here from local files, and records one source per country."""
    monkeypatch.chdir(tmp_path)
    entries = []
    for country in ("nl", "be"):
        upstream = tmp_path / "upstream" / f"{country}.csv"
        upstream.parent.mkdir(exist_ok=True)
        upstream.write_text(f"year,people\n2024,{len(country)}\n", encoding="utf-8", newline="")
        entries.append(
            f'[[source]]\nid = "population-{country}"\nstatus = "implemented"\nurl = "{upstream.as_uri()}"\n'
            'terms = "CC0"\nterms_url = "https://example.org"\nlicense = "CC0-1.0"\nredistribute = true\n'
        )
    Path("sources.toml").write_text("\n".join(entries), encoding="utf-8", newline="")
    exec(_block(RECIPES, "### Your own fetcher", "python"), {})  # noqa: S102  # the recipe, run as written
    records = [json.loads(line) for line in Path("data/fetches.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [r["parameters"] for r in records] == [{"country": "nl"}, {"country": "be"}]
    assert all(r["recorded_at"] and r["retrieved_at"] for r in records)

    exec(_block(RECIPES, "## Publish a build only when it validates", "python"), {})  # noqa: S102
    assert sorted(p.name for p in Path("data/published").iterdir()) == [
        "datapackage.json",
        "population-be.csv",
        "population-nl.csv",
    ]
    assert report_mod.verify(Path("data/published")) == []


def test_project_stage_recipe_parses_before_loading(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    guide = (ROOT / "docs" / "recipes.md").read_text(encoding="utf-8")
    namespace = {}
    exec(_block(guide, "## Add a project-specific stage", "python"), namespace)  # noqa: S102
    calls = []
    monkeypatch.setattr(namespace["sourceledger"], "load_manifest", lambda: calls.append("load") or [{"id": "co2"}])
    monkeypatch.setattr(namespace["sourceledger"], "entry", lambda argv, **_kwargs: calls.append(argv))
    for args, code in [(["inventory", "--help"], 0), (["inventory", "--unknown"], 2)]:
        with pytest.raises(SystemExit) as exited:
            namespace["main"](args)
        assert exited.value.code == code
        assert calls == []
    namespace["main"](["inventory"])
    assert calls == ["load"]
    assert capsys.readouterr().out.endswith("co2\n")
    namespace["main"](["status", "--json"])
    assert calls[-1] == ["status", "--json"]


@pytest.mark.usefixtures("project")
def test_validate_recipe_uses_the_selected_manifests_name_and_format(monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = Path("alternate.toml")
    source = Path("sources.toml")
    manifest.write_text(
        'name = "recipe-example"\noutput_format = "parquet"\n' + source.read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    source.unlink()
    for stage in ("fetch", "build"):
        assert main([stage, "--manifest", str(manifest)]) == 0
    namespace = {}
    exec(_block(RECIPES, "### Call a stage from your own CLI", "python"), namespace)  # noqa: S102
    monkeypatch.setattr(sys, "argv", ["validate", "--manifest", str(manifest)])
    assert namespace["main"]() == 0
    Path("data/processed/co2.parquet").unlink()
    assert namespace["main"]() == 1


def test_the_report_schema_link_names_the_current_tag() -> None:
    """The reference links the report schema at this version's tag, and the schema's $id is the same file on main."""
    report = json.loads((ROOT / "docs" / "report.schema.json").read_text(encoding="utf-8"))
    link = f"({report['$id'].replace('/main/', f'/v{version("sourceledger")}/')})"
    assert link in (ROOT / "docs" / "reference.md").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "result",
    [
        {"dry_run": True, "outputs": [], "package": "datapackage.json"},
        {"outputs": [], "package": "datapackage.json", "would_write": ["datapackage.json"]},
        {"dry_run": True, "would_write": ["datapackage.json"], "outputs": [], "package": "datapackage.json"},
    ],
)
def test_build_report_schema_separates_a_plan_from_written_outputs(result: dict[str, object]) -> None:
    schema = json.loads((ROOT / "docs" / "report.schema.json").read_text(encoding="utf-8"))
    report = {"schema_version": 1, "stage": "build", "errors": [], **result}
    assert not jsonschema.Draft202012Validator(schema).is_valid(report)
