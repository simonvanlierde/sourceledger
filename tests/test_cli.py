"""The command line's contract: per-stage help, error shape, exit codes, JSON, dry runs and progress."""

import gzip
import hashlib
import io
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
from collections.abc import Callable
from pathlib import Path

import jsonschema
import pytest
from support import (
    FIXTURE,
    OUT,
    RAW,
    REPORT_SCHEMA,
    WHEN,
    _headers,
    _http_error,
    _manifest,
    _report,
    _Response,
    _run,
    _serve,
    _two_sources,
    builder_mod,
    fetcher_mod,
    report_mod,
)

import sourceledger
from sourceledger import cli, ledger
from sourceledger import manifest as manifest_mod
from sourceledger.cli import main

TERMS = 'terms = "CC0-1.0"\nterms_url = "https://example.org/terms"\nlicense = "CC0-1.0"\nredistribute = true'
LOG = Path("data/fetches.jsonl")


@pytest.fixture(autouse=True)
def no_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fetch retries return at once instead of sleeping between attempts."""
    monkeypatch.setattr(time, "sleep", lambda _: None)


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A project with one implemented source served from a local file; the test runs inside it."""
    upstream = tmp_path / "upstream" / "example.csv"
    upstream.parent.mkdir()
    upstream.write_text("year,value\n2020,1.5\n", encoding="utf-8", newline="")
    (tmp_path / "sources.toml").write_text(
        f'[[source]]\nid = "example"\nstatus = "implemented"\nurl = "{upstream.as_uri()}"\n{TERMS}\n',
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    return upstream


def _files(root: Path) -> dict[str, str]:
    """Every file under `root` with its SHA-256, and every folder, so a dry run that writes shows."""
    return {
        p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else "folder"
        for p in root.rglob("*")
    }


# argparse before 3.13 aligns the help columns differently; the goldens hold the 3.13+ layout.
@pytest.mark.skipif(sys.version_info < (3, 13), reason="help layout differs before 3.13")
@pytest.mark.parametrize("stage", ["", *cli._STAGES])  # noqa: SLF001
def test_each_stage_has_its_own_help(
    stage: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], golden: Callable[[str, str], None]
) -> None:
    """`sourceledger STAGE --help` lists only that stage's options; the text is part of the contract."""
    monkeypatch.setenv("COLUMNS", "80")
    monkeypatch.setenv("NO_COLOR", "1")
    with pytest.raises(SystemExit) as exit_:
        main([stage, "--help"] if stage else ["--help"])
    assert exit_.value.code == 0
    golden(f"help/{stage or 'sourceledger'}.txt", capsys.readouterr().out)


def test_an_error_names_what_failed_and_what_to_do(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    assert main(["status"]) == 3
    assert capsys.readouterr().err == (
        "error: sources.toml is missing\nhelp: run `sourceledger init` to write one, or pass --manifest PATH\n"
    )


def test_a_usage_error_has_the_same_shape_and_exit_2(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as help_exit:
        main(["fetch", "--help"])
    assert help_exit.value.code == 0
    usage, _, _ = capsys.readouterr().out.partition("\n\n")

    with pytest.raises(SystemExit) as exit_:
        main(["fetch", "extra"])
    assert exit_.value.code == 2
    err = capsys.readouterr().err
    assert err == (
        f"{usage}\nerror: unrecognized arguments: extra\nhelp: run `sourceledger fetch --help` for its options\n"
    )


@pytest.mark.parametrize(
    ("argv", "option"),
    [
        (["validate", "--j"], "--j"),
        (["fetch", "--dry"], "--dry"),
        (["release", "--ch", "x"], "--ch"),
        (["--vers"], "--vers"),
    ],
)
def test_an_abbreviated_option_is_a_usage_error(
    argv: list[str], option: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """A prefix that names one option today would name two once another option starts the same way."""
    with pytest.raises(SystemExit) as exit_:
        main(argv)
    assert exit_.value.code == 2
    assert option in capsys.readouterr().err


@pytest.mark.usefixtures("project")
def test_an_unknown_only_id_is_a_usage_error(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["fetch", "--only", "zz"]) == 2
    assert capsys.readouterr().err == (
        "error: ids ['zz'] are not in sources.toml\nhelp: run `sourceledger status` to list the source ids\n"
    )
    assert main(["validate", "--json", "--only", "zz"]) == 2
    assert json.loads(capsys.readouterr().out)["errors"] == [
        {"message": "ids ['zz'] are not in sources.toml", "help": "run `sourceledger status` to list the source ids"}
    ]
    assert not Path("data").exists()


_LATER = '[[source]]\nid = "later"\nstatus = "unimplemented"\n'
_UNIMPLEMENTED = "ids ['later'] are unimplemented; set status = \"implemented\" to fetch or build them"


@pytest.mark.parametrize("argv", [["fetch"], ["fetch", "--dry-run"], ["build"], ["build", "--dry-run"]])
@pytest.mark.usefixtures("project")
def test_only_an_unimplemented_source_is_a_usage_error(argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    """Asked for one source by name, the stage must not succeed having done nothing."""
    manifest = Path("sources.toml")
    manifest.write_text(manifest.read_text(encoding="utf-8") + _LATER, encoding="utf-8")
    assert main([*argv, "--only", "later"]) == 2
    # The id is valid, so "run status to list the source ids" would send the user the wrong way.
    assert capsys.readouterr().err == f"error: {_UNIMPLEMENTED}\n"
    assert not Path("data").exists()


@pytest.mark.parametrize(
    ("text", "argv"),
    [
        ("[[source]]\nid = 1\n", []),
        ('[[source]]\nid = "a"\nstatus = "implemented"\n', []),
        ('[[source]]\nid = "a"\nstatus = "unimplemented"\nmax_bytes = 0\n', []),
        ('[[source]]\nid = "a"\nstatus = "unimplemented"\ntimeout_s = 0\n', []),
        ('[[source]]\nid = "a"\nstatus = "unimplemented"\narchive = 1\n', []),
        (_LATER, ["--only", "later"]),
    ],
)
def test_a_manifest_error_names_the_manifest_given(
    text: str, argv: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """With --manifest other.toml, an error that says "sources.toml" sends the user to the wrong file."""
    monkeypatch.chdir(tmp_path)
    Path("other.toml").write_text(text, encoding="utf-8")
    assert main(["fetch", "--manifest", "other.toml", *argv]) in {2, 3}
    err = capsys.readouterr().err
    assert "sources.toml" not in err
    assert "other.toml" in err or argv


@pytest.mark.parametrize("stage", [fetcher_mod.fetch_sources, builder_mod.build_sources])
def test_the_library_refuses_only_an_unimplemented_source(
    stage: Callable[..., object], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    Path("sources.toml").write_text(_LATER, encoding="utf-8")
    with pytest.raises(ValueError, match=re.escape(_UNIMPLEMENTED)):
        stage(manifest_mod.load_manifest(), only=["later"])
    assert not Path("data").exists()


_ESCAPES = "\x1b]8;;https://evil.example\x07click\x1b]8;;\x07\x1b[2J"


def _bad_reason(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """A server whose 404 reason phrase holds terminal escapes."""
    _manifest(Path.cwd(), "https://example.org/a.csv")
    _serve(monkeypatch, urllib.error.HTTPError("https://example.org/a.csv", 404, _ESCAPES, _headers(), None))
    return ["fetch"]


def _bad_log_field(_: pytest.MonkeyPatch) -> list[str]:
    """A fetch log, committed and so editable by anyone, with escapes in a field status prints."""
    assert main(["fetch"]) == 0
    record = json.loads(LOG.read_text(encoding="utf-8"))
    LOG.write_text(json.dumps({**record, "retrieved_at": _ESCAPES}) + "\n", encoding="utf-8")
    return ["status"]


def _bad_revision_url(_: pytest.MonkeyPatch) -> list[str]:
    """A newer log line, with escapes in the url revisions prints."""
    assert main(["fetch"]) == 0
    record = json.loads(LOG.read_text(encoding="utf-8"))
    Path("before.jsonl").write_bytes(LOG.read_bytes())
    with LOG.open("a", encoding="utf-8") as log:
        log.write(json.dumps({**record, "sha256": "0" * 64, "url": f"https://example.org/{_ESCAPES}"}) + "\n")
    return ["revisions", "before.jsonl"]


@pytest.mark.parametrize("setup", [_bad_reason, _bad_log_field, _bad_revision_url])
@pytest.mark.usefixtures("project")
def test_terminal_escapes_from_a_server_or_a_log_are_shown_as_text(
    setup: Callable[[pytest.MonkeyPatch], list[str]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An ESC or BEL that reached the terminal could clear the screen or plant a link."""
    argv = setup(monkeypatch)
    capsys.readouterr()
    main(argv)
    out, err = capsys.readouterr()
    assert "\\x1b]8;;https://evil.example\\x07click" in out + err
    assert not re.search(r"[\x07\x1b]", out + err)


def test_a_warning_shows_terminal_escapes_as_text_and_keeps_its_line_breaks() -> None:
    """The retry warning quotes the server's reason phrase; a recovered-log warning can quote the log."""
    code = (
        "import logging; from sourceledger import cli; "
        "cli._HANDLERS['status'] = lambda run: logging.getLogger('sourceledger').warning('a\\x1b[2Jb\\nc') or []; "
        "cli.entry(['status'])"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, check=False)  # noqa: S603
    # Windows ends stderr lines with CRLF.
    assert (result.returncode, result.stderr.replace(b"\r\n", b"\n")) == (0, b"sourceledger: a\\x1b[2Jb\nc\n")


@pytest.mark.parametrize(
    ("text", "shown"),
    [("a\nb", "a\nb"), ("a\r\nb", "a\nb"), ("a\rb\x1b", "a\\rb\\x1b"), ("a\r\n", "a\n")],
)
def test_an_error_keeps_its_line_breaks_lf_or_crlf(text: str, shown: str) -> None:
    r"""A reason read from a Windows file ends its lines with CRLF; a literal \r before each break is noise."""
    assert cli._shown(text) == shown  # noqa: SLF001


@pytest.mark.usefixtures("project")
def test_problems_and_their_count_go_to_stdout(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["validate"]) == 1
    out, err = capsys.readouterr()
    assert err == ""
    assert out.splitlines()[-1] == f"{len(out.splitlines()) - 1} problems"


@pytest.mark.parametrize(("resources", "count"), [(1, "1 problem"), (2, "2 problems")])
def test_the_count_reads_problem_or_problems(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], resources: int, count: str
) -> None:
    listed = [{"name": f"x{i}", "path": f"x{i}.csv", "hash": "sha256:" + "0" * 64} for i in range(resources)]
    (tmp_path / "datapackage.json").write_text(json.dumps({"resources": listed}), encoding="utf-8")
    assert main(["verify", str(tmp_path)]) == 1
    assert capsys.readouterr().out.splitlines()[-1] == count


@pytest.mark.usefixtures("project")
def test_a_failed_json_run_reports_its_errors_and_exit_3(capsys: pytest.CaptureFixture[str]) -> None:
    manifest = Path("sources.toml")
    manifest.write_text(manifest.read_text(encoding="utf-8").replace("file://", "bogus://"), encoding="utf-8")
    assert main(["fetch", "--json"]) == 3
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert report["records"] == []
    assert report["errors"][-1]["help"] is None  # nothing else was fetched
    assert captured.err == ""


def test_verify_json_lists_its_problems(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "datapackage.json").write_text(
        json.dumps({"resources": [{"name": "x", "path": "x.csv", "bytes": 1, "hash": "sha256:" + "0" * 64}]}),
        encoding="utf-8",
    )
    assert main(["verify", str(tmp_path), "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["problems"] == report_mod.verify(tmp_path)
    assert report["problems"]


def test_verify_hints_at_a_zip_on_stderr_and_not_in_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A file-by-file upload leaves data/ files at the top; the hint joins the other help lines on stderr."""
    data = b"a,b\n1,2\n"
    resource = {
        "name": "x",
        "path": "data/x.csv",
        "bytes": len(data),
        "hash": "sha256:" + hashlib.sha256(data).hexdigest(),
    }
    (tmp_path / "datapackage.json").write_text(json.dumps({"resources": [resource]}), encoding="utf-8")
    (tmp_path / "x.csv").write_bytes(data)
    problems = report_mod.verify(tmp_path)
    assert main(["verify", str(tmp_path)]) == 1
    captured = capsys.readouterr()
    assert captured.out.splitlines() == [
        "no SHA256SUMS: checked only the files datapackage.json lists",
        *problems,
        "1 problem",
    ]
    assert captured.err == (
        "help: the missing files are at the top of the folder, not in data/, as a file-by-file upload leaves them; "
        "upload the release as one zip\n"
    )
    assert main(["verify", str(tmp_path), "--json"]) == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out)["problems"] == problems
    assert captured.err == ""


@pytest.mark.usefixtures("project")
def test_progress_shows_on_a_terminal_only(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["fetch"]) == 0
    assert capsys.readouterr().err == ""
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    assert main(["fetch"]) == 0
    assert capsys.readouterr().err == "fetching example (1 of 1)\n"
    assert main(["fetch", "--json"]) == 0
    assert capsys.readouterr().err == ""


def test_fetch_dry_run_writes_nothing(project: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    before = _files(tmp_path)
    assert main(["fetch", "--dry-run"]) == 0
    assert capsys.readouterr().out == f"would fetch example from {project.as_uri()}\n"
    assert _files(tmp_path) == before


def test_record_dry_run_checks_everything_and_writes_nothing(
    project: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    before = _files(tmp_path)
    assert main(["record", "example", str(project), "--dry-run"]) == 0
    assert capsys.readouterr().out.startswith(f"would record example from {project.as_posix()}: new, 20 B, sha256 ")
    assert _files(tmp_path) == before
    assert main(["record", "example", str(project), "--dry-run", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert (report["dry_run"], report["records"][0]["new"]) == (True, True)
    assert _files(tmp_path) == before


def test_record_dry_run_keeps_the_size_cap(project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """The dry run refuses an over-cap file with the same message as the real record."""
    manifest = Path("sources.toml")
    manifest.write_text(manifest.read_text(encoding="utf-8") + "max_bytes = 5\n", encoding="utf-8")
    assert main(["record", "example", str(project), "--dry-run"]) == 3
    dry = capsys.readouterr().err
    assert not Path("data").exists()
    assert main(["record", "example", str(project)]) == 3
    expected = "error: example: download exceeds 5 bytes; raise max_bytes in sources.toml if expected\n"
    assert capsys.readouterr().err == dry == expected


def test_dry_runs_write_nothing_after_a_full_run(project: Path, tmp_path: Path) -> None:
    assert main(["fetch"]) == 0
    assert main(["build"]) == 0
    before = _files(tmp_path)
    assert main(["fetch", "--dry-run"]) == 0
    assert main(["record", "example", str(project), "--dry-run"]) == 0
    assert main(["build", "--dry-run"]) == 0
    assert _files(tmp_path) == before


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("yesterday", "'yesterday' is not an ISO 8601 time, such as 2026-11-05T09:30:00Z"),
        ("2026-11-05", "'2026-11-05' needs a time zone, such as 2026-11-05T09:30:00Z"),
    ],
)
def test_a_bad_retrieved_at_is_a_usage_error(
    project: Path, capsys: pytest.CaptureFixture[str], value: str, message: str
) -> None:
    with pytest.raises(SystemExit) as exit_:
        main(["record", "example", str(project), "--retrieved-at", value])
    assert exit_.value.code == 2
    assert capsys.readouterr().err.endswith(
        f"error: argument --retrieved-at: {message}\nhelp: run `sourceledger record --help` for its options\n"
    )


@pytest.mark.usefixtures("project")
def test_build_dry_run_names_the_outputs_and_writes_nothing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["build", "--dry-run"]) == 3
    assert "example.csv.fetch.json is missing" in capsys.readouterr().err
    assert main(["fetch"]) == 0
    before = _files(tmp_path)
    capsys.readouterr()
    assert main(["build", "--dry-run"]) == 0
    assert capsys.readouterr().out == (
        "would write data/processed/example.csv\nwould write data/processed/datapackage.json\n"
    )
    assert _files(tmp_path) == before


@pytest.mark.usefixtures("project")
def test_ctrl_c_exits_130_with_one_error(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def interrupted(*_: object, **__: object) -> list[ledger.FetchRecord]:
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "fetch_sources", interrupted)
    assert main(["fetch"]) == 130
    assert capsys.readouterr().err == (
        "error: fetch was interrupted\nhelp: what finished before is kept; run `sourceledger fetch` to finish\n"
    )


@pytest.mark.parametrize(
    "url", ["https://example.org/a.csv?X-Amz-Signature=SECRET", "https://example.org/a.csv#SECRET"]
)
@pytest.mark.parametrize("form", [["--url", "{}"], ["--url={}"]])
def test_an_interrupted_record_prints_no_signed_url(
    url: str, form: list[str], project: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`record` logs a URL without its query, so its suggested rerun must not print the signature either."""

    def interrupted(*_: object, **__: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "record_file", interrupted)
    assert main(["record", "example", str(project), *(part.format(url) for part in form), "--json"]) == 130
    out, err = capsys.readouterr()
    assert "SECRET" not in out + err
    assert "https://example.org/a.csv" in out


def test_an_interrupted_record_from_stdin_asks_for_the_pipe_again(
    project: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    write_atomic = ledger._write_atomic  # noqa: SLF001

    def interrupted(path: Path, data: bytes) -> None:
        write_atomic(path, data)
        raise KeyboardInterrupt

    monkeypatch.setattr(ledger, "_write_atomic", interrupted)
    # A regular file, not the runner's stdin or os.devnull: Windows reports NUL as a terminal.
    with project.open(encoding="utf-8") as piped:
        monkeypatch.setattr(sys, "stdin", piped)
        assert main(["record", "example", "-"]) == 130
    assert RAW.read_bytes() == project.read_bytes()
    assert LOG.is_file()
    assert capsys.readouterr().err.endswith(
        "help: check the recorded file and fetch log, then pipe the file in again if needed\n"
    )


@pytest.mark.usefixtures("project")
def test_ctrl_c_under_json_prints_the_report_so_far(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The second source is interrupted; the first one's record is in the report, and the rerun repeats the options."""
    manifest = Path("sources.toml")
    text = manifest.read_text(encoding="utf-8")
    manifest.write_text(text + text.replace('"example"', '"other"'), encoding="utf-8")
    fetch_one = fetcher_mod._fetch_one  # noqa: SLF001
    done: list[str] = []

    def once(source: manifest_mod.Source, *args: object) -> ledger.FetchRecord:
        if done:
            raise KeyboardInterrupt
        done.append(source["id"])
        return fetch_one(source, *args)  # ty: ignore[invalid-argument-type]

    monkeypatch.setattr(fetcher_mod, "_fetch_one", once)
    argv = ["fetch", "--json", "--manifest", "sources.toml", "--only", "example", "--only", "other"]
    assert main(argv) == 130
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert [r["source_id"] for r in report["records"]] == ["example"]
    assert report["errors"] == [
        {
            "message": "fetch was interrupted",
            "help": f"what finished before is kept; run `sourceledger {' '.join(argv)}` to finish",
        }
    ]
    assert captured.err == ""


@pytest.mark.usefixtures("project")
def test_an_unexpected_error_exits_3_without_a_traceback(capsys: pytest.CaptureFixture[str]) -> None:
    def parse(*_: object) -> tuple[list[str], list[dict[str, str]]]:
        raise KeyError("year")  # noqa: EM101

    assert main(["fetch"]) == 0
    capsys.readouterr()
    assert main(["build"], parse=parse) == 3
    assert capsys.readouterr().err == "error: KeyError: 'year'\n"


@pytest.mark.usefixtures("project")
def test_a_held_lock_has_help(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def locked(*_: object, **__: object) -> list[ledger.FetchRecord]:
        msg = "another fetch is already running in data/raw"
        raise ledger.FetchBusyError(msg)

    monkeypatch.setattr(cli, "fetch_sources", locked)
    assert main(["fetch"]) == 3
    assert capsys.readouterr().err.endswith("help: wait for the other fetch or record to finish, then run this again\n")


@pytest.mark.usefixtures("project")
def test_a_fetch_error_without_causes_prints_each_failure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A FetchError built positionally, as code outside sourceledger does, still reports every line."""

    def failing(*_: object, **__: object) -> list[ledger.FetchRecord]:
        raise ledger.FetchError([], ["a: down", "b: gone"])

    monkeypatch.setattr(cli, "fetch_sources", failing)
    assert main(["fetch"]) == 3
    assert capsys.readouterr().err == "error: a: down\nerror: b: gone\n"


@pytest.mark.usefixtures("project")
def test_a_toml_syntax_error_names_the_manifest_and_line(capsys: pytest.CaptureFixture[str]) -> None:
    Path("sub").mkdir()
    Path("sub/sources.toml").write_text("[[source]]\nid = \n", encoding="utf-8")
    assert main(["status", "--manifest", "sub/sources.toml"]) == 3
    err = capsys.readouterr().err
    assert err.startswith("error: sub/sources.toml: ")
    assert err.endswith("(at line 2, column 6)\nhelp: fix the TOML syntax at line 2 of sub/sources.toml\n")


@pytest.mark.usefixtures("project")
@pytest.mark.parametrize(
    ("argv", "error"),
    [  # openssl from PATH
        (
            ["verify", "."],
            "error: datapackage.json is missing\nhelp: pass the folder that holds the dataset's datapackage.json\n",
        ),
        (
            ["verify", "data"],
            (
                "error: data/datapackage.json is missing\n"
                "help: pass the folder that holds the dataset's datapackage.json\n"
            ),
        ),
        (["revisions", "old.jsonl"], "error: old.jsonl is missing\nhelp: pass an earlier copy of data/fetches.jsonl\n"),
        (
            ["record", "example", "gone.csv"],
            "error: gone.csv is missing\nhelp: pass the file another tool downloaded\n",
        ),
    ],
)
def test_a_missing_path_says_what_to_pass(argv: list[str], error: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["fetch"]) == 0  # so revisions finds the current log
    capsys.readouterr()
    assert main(argv) == 3
    assert capsys.readouterr().err == error


def test_a_missing_path_named_like_the_manifest_asks_for_the_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    assert main(["revisions", "sources.toml"]) == 3
    assert capsys.readouterr().err.endswith("help: pass an earlier copy of data/fetches.jsonl\n")


@pytest.mark.usefixtures("project")
def test_build_and_revisions_say_what_they_did(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["fetch"]) == 0
    Path("before.jsonl").write_bytes(LOG.read_bytes())
    capsys.readouterr()
    assert main(["build"]) == 0
    assert capsys.readouterr().out == (
        "1 row -> data/processed/example.csv\npackage -> data/processed/datapackage.json\n"
    )
    assert main(["revisions", "before.jsonl"]) == 0
    assert capsys.readouterr().out == "no revisions\n"


def test_version_names_the_project(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_:
        main(["--version"], prog="example-data")
    assert exit_.value.code == 0
    assert capsys.readouterr().out == f"example-data (sourceledger {cli.version('sourceledger')})\n"


@pytest.mark.usefixtures("project")
def test_output_is_utf8_with_lf_in_any_locale(tmp_path: Path) -> None:
    """Guards Windows, where redirected stdout is in the locale's code page with CRLF.

    On Linux the C locale with coercion and UTF-8 mode off gives ASCII stdout, the same failure.
    """
    manifest = Path("sources.toml")
    manifest.write_text(manifest.read_text(encoding="utf-8") + 'name = "Łódź ☃ data"\n', encoding="utf-8")
    assert main(["fetch"]) == 0
    assert main(["build"]) == 0
    env = {k: v for k, v in os.environ.items() if k not in {"PYTHONIOENCODING", "LANG", "LC_CTYPE"}}
    env |= {"PYTHONUTF8": "0", "LC_ALL": "C", "PYTHONCOERCECLOCALE": "0"}
    out = tmp_path / "provenance.html"
    with out.open("wb") as fh:
        subprocess.run(  # fixed arguments
            [sys.executable, "-c", "from sourceledger.cli import entry; entry()", "report"],
            stdout=fh,
            env=env,
            check=True,
        )
    html = cli.report(manifest_mod.load_manifest(manifest))
    assert "Łódź ☃ data" in html
    assert out.read_bytes() == html.encode("utf-8")


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no death by signal")
def test_the_command_dies_of_sigint_after_ctrl_c() -> None:
    """A shell loop stops on Ctrl-C only when the command died of SIGINT, not when it exited 130."""
    result = subprocess.run(
        [sys.executable, "-c", "from sourceledger import cli; cli.main = lambda *_, **__: 130; cli.entry()"],
        check=False,
    )
    assert result.returncode == -2  # SIGINT


def test_the_command_exits_with_mains_code() -> None:
    result = subprocess.run(
        [sys.executable, "-c", "from sourceledger import cli; cli.main = lambda *_, **__: 3; cli.entry()"], check=False
    )
    assert result.returncode == 3


def _add_second_source() -> None:
    manifest = Path("sources.toml")
    text = manifest.read_text(encoding="utf-8")
    manifest.write_text(text + text.replace('"example"', '"other"'), encoding="utf-8")


def test_fetch_dry_run_json_lists_what_it_would_fetch(project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _add_second_source()
    assert main(["fetch", "--dry-run", "--json", "--only", "example"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["dry_run"] is True
    assert report["would_fetch"] == [{"source_id": "example", "url": project.as_uri()}]


@pytest.mark.usefixtures("project")
def test_build_dry_run_honours_only(capsys: pytest.CaptureFixture[str]) -> None:
    _add_second_source()
    assert main(["fetch", "--only", "example"]) == 0
    capsys.readouterr()
    assert main(["build", "--dry-run", "--only", "example"]) == 0
    assert capsys.readouterr().out == (
        "would write data/processed/example.csv\nwould write data/processed/datapackage.json\n"
    )


@pytest.mark.usefixtures("project")
def test_record_dry_run_names_the_marker_the_record_prints(capsys: pytest.CaptureFixture[str]) -> None:
    """Recording fetched bytes logs them again, as recorded, so both say `relogged`."""
    assert main(["fetch"]) == 0
    capsys.readouterr()
    assert main(["record", "example", "data/raw/example.csv", "--dry-run"]) == 0
    assert capsys.readouterr().out.startswith("would record example from data/raw/example.csv: relogged, 20 B, ")
    assert main(["record", "example", "data/raw/example.csv"]) == 0
    assert capsys.readouterr().out.startswith("example  relogged")


def test_a_missing_stage_is_a_usage_error(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_:
        main([])
    assert exit_.value.code == 2
    assert "error: the following arguments are required: STAGE" in capsys.readouterr().err


def test_version_of_the_default_project_is_the_bare_release(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        main(["--version"])
    assert capsys.readouterr().out == f"sourceledger {cli.version('sourceledger')}\n"


@pytest.mark.usefixtures("project")
def test_main_reads_sys_argv_by_default(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """Also checks the rerun hint, which repeats the arguments the run was given."""
    monkeypatch.setattr(sys, "argv", ["sourceledger", "status", "--json"])
    assert main() == 0
    assert json.loads(capsys.readouterr().out)["stage"] == "status"

    def interrupted(*_: object, **__: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "fetch_sources", interrupted)
    monkeypatch.setattr(sys, "argv", ["sourceledger", "fetch"])
    assert main() == 130
    assert "run `sourceledger fetch` to finish" in capsys.readouterr().err


class _Stream(io.StringIO):
    """A text stream that records how main reconfigures it."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[dict[str, str]] = []

    def reconfigure(self, **kwargs: str) -> None:
        self.calls.append(kwargs)


@pytest.mark.usefixtures("project")
def test_entry_makes_both_streams_utf8_and_stdout_lf_and_main_leaves_them(monkeypatch: pytest.MonkeyPatch) -> None:
    """The command owns its streams; a process that calls main() keeps its own."""
    out, err = _Stream(), _Stream()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    assert main(["status"]) == 0
    assert (out.calls, err.calls) == ([], [])
    monkeypatch.setattr(sys, "argv", ["sourceledger", "status"])
    monkeypatch.setattr(signal, "signal", lambda *_: None)
    with pytest.raises(SystemExit) as exit_:
        cli.entry()
    assert exit_.value.code == 0
    assert out.calls == [{"encoding": "utf-8", "newline": "\n"}]
    assert err.calls == [{"encoding": "utf-8"}]
    # A stream with nothing to reconfigure, such as a StringIO a caller put there, is left as it is.
    monkeypatch.setattr(sys, "stdout", io.StringIO())
    with pytest.raises(SystemExit) as exit_:
        cli.entry()
    assert exit_.value.code == 0
    # argv given beats sys.argv, so a project's tests need not patch it.
    with pytest.raises(SystemExit) as exit_:
        cli.entry(["status", "--bogus"])
    assert exit_.value.code == 2


def test_entry_writes_a_stream_the_shell_closed_to_devnull(monkeypatch: pytest.MonkeyPatch) -> None:
    """In process, so mutmut sees it: `>&-` and `2>&-` leave the stream None."""
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)

    def fake_main(**_: object) -> int:
        sys.stdout.write("out")
        sys.stderr.write("err")
        return 0

    monkeypatch.setattr(cli, "main", fake_main)
    monkeypatch.setattr(signal, "signal", lambda *_: None)
    with pytest.raises(SystemExit) as exit_:
        cli.entry()
    streams = [(str(s.name), s.mode, s.encoding) for s in (sys.stdout, sys.stderr)]
    sys.stdout.close()
    sys.stderr.close()
    assert exit_.value.code == 0
    assert streams == [(os.devnull, "w", "utf-8")] * 2


@pytest.mark.parametrize(
    ("code", "platform", "kills"), [(130, "linux", True), (3, "linux", False), (130, "win32", False)]
)
def test_entry_re_raises_sigint_only_after_ctrl_c_off_windows(
    code: int, platform: str, monkeypatch: pytest.MonkeyPatch, *, kills: bool
) -> None:
    """In process, so mutmut sees it: the signal calls are recorded, not sent."""
    calls: list[tuple[object, ...]] = []
    monkeypatch.setattr(cli, "main", lambda **_: code)
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(signal, "signal", lambda *args: calls.append(("signal", *args)))
    monkeypatch.setattr(os, "kill", lambda *args: calls.append(("kill", *args)))
    with pytest.raises(SystemExit) as exit_:
        cli.entry()
    assert exit_.value.code == code
    pipe = [("signal", signal.SIGPIPE, signal.SIG_DFL)] if hasattr(signal, "SIGPIPE") else []
    kill = [("signal", signal.SIGINT, signal.SIG_DFL), ("kill", os.getpid(), signal.SIGINT)] if kills else []
    assert calls == pipe + kill


def test_entry_runs_the_sourceledger_command_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}
    monkeypatch.setattr(cli, "main", lambda **kwargs: seen.update(kwargs) or 0)
    monkeypatch.setattr(signal, "signal", lambda *_: None)
    with pytest.raises(SystemExit):
        cli.entry()
    assert seen == {
        "argv": None,
        "parse": builder_mod.parse_source,
        "prog": "sourceledger",
        "user_agent": sourceledger.USER_AGENT,
        "manifest": Path("sources.toml"),
        "build_revision": None,
    }


def test_entry_passes_a_projects_arguments_to_main(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    seen: dict[str, object] = {}
    monkeypatch.setattr(cli, "main", lambda **kwargs: seen.update(kwargs) or 0)
    monkeypatch.setattr(signal, "signal", lambda *_: None)
    with pytest.raises(SystemExit) as exit_:
        cli.entry(
            ["status"],
            prog="my-dataset",
            user_agent="my-dataset/1",
            manifest=tmp_path / "s.toml",
            build_revision="v1.0.0",
        )
    assert exit_.value.code == 0
    assert seen == {
        "argv": ["status"],
        "parse": builder_mod.parse_source,
        "prog": "my-dataset",
        "user_agent": "my-dataset/1",
        "manifest": tmp_path / "s.toml",
        "build_revision": "v1.0.0",
    }


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no SIGPIPE")
def test_a_closed_pipe_ends_the_command_quietly() -> None:
    """`sourceledger status | head -1`: no BrokenPipeError traceback, death by SIGPIPE as for other tools."""
    read, write = os.pipe()
    os.close(read)
    code = "from sourceledger import cli; cli.main = lambda **_: print('x' * 1_000_000) or 0; cli.entry()"
    result = subprocess.run([sys.executable, "-c", code], stdout=write, stderr=subprocess.PIPE, check=False)  # noqa: S603
    os.close(write)
    assert (result.returncode, result.stderr) == (-signal.SIGPIPE, b"")


# Past the stdout buffer, so the write itself fails, not only the flush at the end.
_LARGE = 1_000_000
_STAGE_OUTPUT = {
    "small text": (["status"], "run.say('x') or []"),
    "large text": (["status"], f"run.say('x' * {_LARGE}) or []"),
    "small json": (["status", "--json"], "run.say('x') or []"),
    "large json": (["status", "--json"], f"run.result.update(x='x' * {_LARGE}) or []"),
}


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no /dev/full")
@pytest.mark.parametrize(("argv", "handler"), _STAGE_OUTPUT.values(), ids=_STAGE_OUTPUT)
def test_a_full_disk_on_stdout_is_one_error_line_and_exit_3(argv: list[str], handler: str) -> None:
    """`sourceledger status > /dev/full` exited 120 with a traceback; large output gave two error lines."""
    program = f"from sourceledger import cli; cli._HANDLERS['status'] = lambda run: {handler}; cli.entry({argv!r})"
    with Path("/dev/full").open("w", encoding="utf-8") as full:
        result = subprocess.run(  # noqa: S603
            [sys.executable, "-c", program], stdout=full, stderr=subprocess.PIPE, check=False
        )
    assert (result.returncode, result.stderr) == (
        3,
        b"error: could not write the output: [Errno 28] No space left on device\n",
    )


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell redirections")
@pytest.mark.parametrize(
    ("redirect", "handler", "code"),
    [
        (">&-", "run.say('x') or []", 0),
        (">&-", "(_ for _ in ()).throw(ValueError('bad'))", 3),
        ("2>&-", "(_ for _ in ()).throw(ValueError('bad'))", 3),
        ("2>&-", "run.say('x') or []", 0),
    ],
)
def test_a_stream_the_shell_closed_changes_no_exit_code(redirect: str, handler: str, code: int) -> None:
    """A closed stdout gave exit 1 with a traceback; a closed stderr sent the error to stdout."""
    program = f"from sourceledger import cli; cli._HANDLERS['status'] = lambda run: {handler}; cli.entry(['status'])"
    result = subprocess.run(  # noqa: S603
        ["/bin/sh", "-c", f'"$@" {redirect}', "_", sys.executable, "-c", program], capture_output=True, check=False
    )
    assert result.returncode == code
    assert b"Traceback" not in result.stderr
    if redirect == ">&-":
        assert result.stderr == (b"error: bad\n" if code else b"")
    if redirect == "2>&-":
        assert result.stdout == (b"x\n" if code == 0 else b"")


class _FailingStdout(io.StringIO):
    """A stdout that fails on flush, as a small report does, or on write, as one past the buffer does."""

    def __init__(self, error: OSError, *, on_write: bool) -> None:
        super().__init__()
        self.error, self.on_write = error, on_write

    def write(self, text: str) -> int:
        if self.on_write:
            raise self.error
        return super().write(text)

    def flush(self) -> None:
        raise self.error


@pytest.mark.parametrize("on_write", [False, True])
@pytest.mark.parametrize(("argv", "handler"), _STAGE_OUTPUT.values(), ids=_STAGE_OUTPUT)
@pytest.mark.parametrize(
    ("error", "stderr"),
    [
        (
            OSError(28, "No space left on device"),
            "error: could not write the output: [Errno 28] No space left on device\n",
        ),
        (BrokenPipeError(32, "Broken pipe"), ""),
    ],
)
def test_main_returns_3_when_stdout_cannot_be_written(
    error: OSError,
    stderr: str,
    argv: list[str],
    handler: str,
    on_write: bool,  # noqa: FBT001
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A project calling `main` gets the exit code, not an exception; a reader that went away is not an error.

    Windows has no SIGPIPE, so a closed pipe there is a BrokenPipeError from the write.
    """
    monkeypatch.setitem(cli._HANDLERS, "status", eval(f"lambda run: {handler}"))  # noqa: S307, SLF001
    monkeypatch.setattr(sys, "stdout", _FailingStdout(error, on_write=on_write))
    assert main(argv) == 3
    assert sys.stdout.write("ab") == 2  # the stand-in that drops the rest of the output
    assert capsys.readouterr().err == stderr


@pytest.mark.parametrize(
    ("stage", "path", "text", "expected"),
    [
        ("fetch", "sources.toml", '[[source]]\nid = "x"\nstatus = "implemented"\n', "no url"),
        ("fetch", "sources.toml", "[[source]]\nid = 1\n", "needs a string id"),
        ("build", "data/raw/example.csv.fetch.json", "{}", "not a fetch record"),
    ],
)
@pytest.mark.usefixtures("upstream")
def test_a_hand_edited_file_is_one_line_and_a_failed_exit(
    stage: str, path: str, text: str, expected: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """Expected mistakes in the manifest or a fetch record are reported, not raised as a traceback."""
    _run("fetch")
    Path(path).write_text(text, encoding="utf-8", newline="")
    capsys.readouterr()
    assert _run(stage) == [3]
    err = capsys.readouterr().err
    assert expected in err
    assert len(err.strip().splitlines()) == 1


@pytest.mark.usefixtures("upstream")
def test_a_missing_input_is_one_line_and_a_failed_exit(capsys: pytest.CaptureFixture[str]) -> None:
    """Building before fetching names the missing file instead of printing a traceback."""
    assert _run("build") == [3]
    err = capsys.readouterr().err
    assert err == (
        "error: data/raw/example.csv.fetch.json is missing\n"
        "help: run `sourceledger fetch` first, or `sourceledger record` for a file you fetch yourself\n"
    )


def test_a_failed_download_is_one_line_and_a_failed_exit(
    upstream: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A dead URL is reported like any other expected failure, not as a traceback."""
    _manifest(tmp_path, upstream.with_name("gone.csv").as_uri())
    assert _run("fetch") == [3]
    err = capsys.readouterr().err
    assert err.startswith("error: example: fetching ")
    assert len(err.strip().splitlines()) == 1  # no help: nothing else was fetched


def test_only_fetches_builds_and_validates_the_named_sources(
    upstream: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The other sources are left alone, and the package keeps their entries from the last build."""
    other = upstream.with_name("b.csv")
    other.write_text(FIXTURE, encoding="utf-8", newline="")
    _two_sources(tmp_path, upstream.as_uri(), other.as_uri())
    assert main(["fetch", "--only", "a"]) == 0
    assert Path("data/raw/a.csv").exists()
    assert not Path("data/raw/b.csv").exists()
    assert main(["build", "--only", "a"]) == 0
    assert main(["validate", "--only", "a"]) == 0
    capsys.readouterr()
    assert main(["validate"]) == 1
    out, err = capsys.readouterr()
    assert "not the implemented sources" in out
    assert err == ""

    assert _run("fetch", "build") == [0, 0]
    package = Path("data/processed/datapackage.json")
    b_entry = json.loads(package.read_text(encoding="utf-8"))["resources"][1]
    upstream.write_text(FIXTURE + "2022,3.5\n", encoding="utf-8", newline="")
    assert main(["fetch", "--only", "a", "--only", "a"]) == 0
    assert main(["build", "--only", "a"]) == 0
    assert json.loads(package.read_text(encoding="utf-8"))["resources"][1] == b_entry
    assert _run("validate") == [0]


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["fetch", "--only", "zz"], "error: ids ['zz'] are not in sources.toml"),
        (["build", "--only", "zz"], "error: ids ['zz'] are not in sources.toml"),
        (["validate", "--only", "zz"], "error: ids ['zz'] are not in sources.toml"),
    ],
)
@pytest.mark.usefixtures("upstream")
def test_only_refuses_an_unknown_id(argv: list[str], expected: str, capsys: pytest.CaptureFixture[str]) -> None:
    """A mistyped id is a usage error before anything is written, instead of quietly doing nothing."""
    assert main(argv) == 2
    assert capsys.readouterr().err == expected + "\nhelp: run `sourceledger status` to list the source ids\n"
    assert not Path("data").exists()


@pytest.mark.usefixtures("upstream")
def test_only_and_paths_go_with_their_stages(capsys: pytest.CaptureFixture[str]) -> None:
    """--only is for fetch, build and validate; verify, like revisions, needs its path."""
    with pytest.raises(SystemExit):
        main(["status", "--only", "example"])
    assert "error: unrecognized arguments: --only example" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        main(["verify"])
    assert "error: the following arguments are required: DIR" in capsys.readouterr().err


def test_an_unknown_stage_is_a_usage_error(capsys: pytest.CaptureFixture[str]) -> None:
    """Not a silent validate: argparse names the program and the choices."""
    with pytest.raises(SystemExit) as exit_:
        main(["publish"])
    assert exit_.value.code == 2
    assert capsys.readouterr().err.startswith("usage: sourceledger ")


def test_a_cut_off_gzip_fails_build_with_one_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A truncated download that still starts like a gzip is a source error, not a traceback."""
    upstream = tmp_path / "upstream" / "example.csv.gz"
    upstream.parent.mkdir()
    upstream.write_bytes(gzip.compress(FIXTURE.encode() * 50)[:40])
    _manifest(tmp_path, upstream.as_uri())
    monkeypatch.chdir(tmp_path)
    assert _run("fetch") == [0]
    capsys.readouterr()
    assert _run("build") == [3]
    err = capsys.readouterr().err
    assert err.startswith("error: example: not a readable gzip file (")
    assert err.count("\n") == 1


@pytest.mark.usefixtures("upstream")
def test_warnings_name_the_program(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """A retry warning on stderr starts with the program's name, as the CLI's other messages do."""
    monkeypatch.setattr(logging.root, "handlers", [])
    _serve(monkeypatch, _http_error(503), _Response(FIXTURE.encode()))
    try:
        assert main(["fetch"], prog="my-dataset") == 0
    finally:
        for handler in logging.root.handlers:
            handler.close()
    assert capsys.readouterr().err.startswith("my-dataset: example: attempt 1 of 4 failed")


@pytest.mark.usefixtures("upstream")
def test_json_status_keeps_types_and_full_hashes(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["status", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report == {
        "schema_version": 1,
        "stage": "status",
        "errors": [],
        "sources": [
            {
                "source_id": "example",
                "status": "implemented",
                "vintage": "not stated",
                "retrieved_at": None,
                "recorded_at": None,
                "sha256": None,
                "license": "CC0-1.0",
                "redistribute": True,
            },
            {
                "source_id": "later",
                "status": "unimplemented",
                "vintage": "not stated",
                "retrieved_at": None,
                "recorded_at": None,
                "sha256": None,
                "license": None,
                "redistribute": None,
            },
        ],
    }
    assert _run("fetch") == [0]
    capsys.readouterr()
    assert main(["status", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    record = json.loads(Path("data/raw/example.csv.fetch.json").read_text(encoding="utf-8"))
    assert report["sources"][0]["sha256"] == record["sha256"]
    assert report["sources"][0]["retrieved_at"] == record["retrieved_at"]


@pytest.mark.parametrize(
    "args",
    [
        ["revisions", "before.jsonl", "--json"],
        ["revisions", "--json", "before.jsonl"],
        ["revisions", "datapackage.json", "--json"],
    ],
)
def test_json_revisions_describes_changed_bytes(
    upstream: Path, capsys: pytest.CaptureFixture[str], args: list[str]
) -> None:
    assert _run("fetch") == [0]
    before = Path(next(arg for arg in args[1:] if arg != "--json"))
    shutil.copyfile(LOG, before)
    old = json.loads(before.read_text(encoding="utf-8"))
    upstream.write_text(FIXTURE + "2022,3.5\n", encoding="utf-8")
    assert _run("fetch") == [0]
    new = json.loads(LOG.read_text(encoding="utf-8").splitlines()[-1])
    capsys.readouterr()
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out) == {
        "schema_version": 1,
        "stage": "revisions",
        "errors": [],
        "revisions": [{"source_id": "example", "before_sha256": old["sha256"], "after": new}],
    }
    assert main(["revisions", str(LOG), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["revisions"] == []


@pytest.mark.parametrize("stage", ["status", "validate", "revisions"])
def test_json_runtime_errors_are_one_document(
    stage: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    args = [stage, "--json"] + (["missing.jsonl"] if stage == "revisions" else [])
    assert main(args) == 3
    captured = capsys.readouterr()
    assert captured.err == ""
    message, help_ = (
        ("missing.jsonl is missing", "pass an earlier copy of data/fetches.jsonl")
        if stage == "revisions"
        else ("sources.toml is missing", "run `sourceledger init` to write one, or pass --manifest PATH")
    )
    assert json.loads(captured.out) == {
        "schema_version": 1,
        "stage": stage,
        "errors": [{"message": message, "help": help_}],
    }


@pytest.mark.parametrize("stage", ["init", "attribution", "report"])
def test_json_is_rejected_for_unsupported_stages(stage: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit, match="2"):
        main([stage, "--json"])
    assert "error: unrecognized arguments: --json" in capsys.readouterr().err


@pytest.mark.usefixtures("upstream")
def test_json_reports_honor_manifest_and_report_bad_input(capsys: pytest.CaptureFixture[str]) -> None:
    Path("sources.toml").rename("alternate.toml")
    assert main(["status", "--json", "--manifest", "alternate.toml"]) == 0
    assert json.loads(capsys.readouterr().out)["sources"][0]["source_id"] == "example"
    assert main(["validate", "--json", "--manifest", "alternate.toml", "--only", "missing"]) == 2
    assert "not in sources.toml" in json.loads(capsys.readouterr().out)["errors"][0]["message"]
    Path("alternate.toml").write_text("bad toml [", encoding="utf-8")
    assert main(["status", "--json", "--manifest", "alternate.toml"]) == 3
    assert json.loads(capsys.readouterr().out)["errors"]


@pytest.mark.usefixtures("upstream")
@pytest.mark.parametrize("name", [[], {}, None])
def test_json_validate_reports_a_malformed_resource_name(capsys: pytest.CaptureFixture[str], name: object) -> None:
    """A damaged package remains a validation report, without an uncaught TypeError."""
    assert main(["fetch"]) == 0
    assert main(["build"]) == 0
    path = Path("data/processed/datapackage.json")
    package = json.loads(path.read_text(encoding="utf-8"))
    package["resources"][0]["name"] = name
    path.write_text(json.dumps(package), encoding="utf-8")
    capsys.readouterr()
    assert main(["validate", "--json"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["problems"]


@pytest.mark.parametrize("count", [0, 10, 100])
def test_cli_build_does_not_reopen_outputs_to_count_rows(
    count: int, upstream: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    upstream.write_text("value,note\n" + '1,"two\nlines"\n' * count, encoding="utf-8", newline="")
    assert main(["fetch"]) == 0
    capsys.readouterr()
    opened: list[str] = []
    original_open = Path.open

    def tracking_open(path: Path, mode: str = "r", *args: object, **kwargs: object):  # noqa: ANN202
        # Keep the probe on the real writer and descriptor paths.
        if path == OUT:
            opened.append(mode)
        return original_open(path, mode, *args, **kwargs)  # ty: ignore[no-matching-overload]

    monkeypatch.setattr(Path, "open", tracking_open)
    assert main(["build"]) == 0
    assert f"{count} rows -> {OUT.as_posix()}" in capsys.readouterr().out
    assert opened == ["rb"]  # the descriptor hashes the completed output once


def test_the_record_stage_records_one_file(upstream: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """`record ID PATH` prints a fetch-style line and passes every option on."""
    argv = [
        "record", "example", str(upstream), "--retrieved-at", WHEN,
        "--parameter", "country=NL", "--parameter", "query=a=b", "--last-modified", "x",
    ]  # fmt: skip
    assert main(argv) == 0
    assert capsys.readouterr().out.startswith("example  new")
    line = json.loads(LOG.read_text(encoding="utf-8"))
    assert (line["parameters"], line["last_modified"]) == ({"country": "NL", "query": "a=b"}, "x")
    assert line["retrieved_at"] == "2026-11-05T09:30:00Z"
    assert main(["record", "example", str(upstream)]) == 0
    assert capsys.readouterr().out.startswith("example  relogged")
    assert main(["record", "example", str(upstream), "--retrieved-at", WHEN, "--json"]) == 0
    (recorded,) = json.loads(capsys.readouterr().out)["records"]
    assert (recorded["new"], recorded["relogged"]) == (False, True)
    assert main(["record", "example", str(upstream), "--dry-run"]) == 0
    assert capsys.readouterr().out.startswith(f"would record example from {upstream.as_posix()}: relogged, ")
    assert main(["record", "example", str(upstream), "--dry-run", "--json"]) == 0
    (would,) = json.loads(capsys.readouterr().out)["records"]
    assert (would["new"], would["relogged"]) == (False, True)


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["record", "example"], "error: the following arguments are required: PATH"),
        (["fetch", "extra"], "error: unrecognized arguments: extra"),
        (["fetch", "--url", "x"], "error: unrecognized arguments: --url x"),
        (["status", "--parameter", "a=b"], "error: unrecognized arguments: --parameter a=b"),
        (["record", "example", "f", "--parameter", "novalue"], "--parameter takes NAME=VALUE, not 'novalue'"),
        (["record", "example", "f", "--parameter", "=v"], "--parameter takes NAME=VALUE, not '=v'"),
        (["record", "example", "f", "--parameter", "=a=b"], "--parameter takes NAME=VALUE, not '=a=b'"),
        (["record", "example", "f", "--parameter", "q=a=b", "--parameter", "q=c"], "--parameter names ['q']"),
        (
            ["record", "example", "f", "--parameter", "a=1", "--parameter", "a=2"],
            "--parameter names ['a'] more than once",
        ),
    ],
)
@pytest.mark.usefixtures("upstream")
def test_the_record_options_are_checked(argv: list[str], message: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_:
        main(argv)
    assert exit_.value.code == 2
    assert message in capsys.readouterr().err


@pytest.mark.parametrize(
    ("argv", "code", "message"),
    [
        (
            ["record", "missing", "f"],
            2,
            "error: ids ['missing'] are not in sources.toml\nhelp: run `sourceledger status` to list the source ids",
        ),
        (["record", "later", "f"], 3, "error: later: only an implemented source can be recorded"),
    ],
)
@pytest.mark.usefixtures("upstream")
def test_the_record_stage_reports_a_failure_in_one_line(
    argv: list[str], code: int, message: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(argv) == code
    assert capsys.readouterr().err == message + "\n"


def test_the_record_stage_passes_url_and_validators_on(upstream: Path) -> None:
    """--etag, --last-modified and --url reach the record; left out, they stay empty strings."""
    assert main(["record", "example", str(upstream)]) == 0
    line = json.loads(LOG.read_text(encoding="utf-8"))
    assert (line["etag"], line["last_modified"]) == ("", "")
    assert main(["record", "example", str(upstream), "--etag", '"e1"', "--last-modified", "lm"]) == 0
    assert json.loads(Path(f"{RAW}.fetch.json").read_text(encoding="utf-8"))["etag"] == '"e1"'
    assert main(["record", "example", str(upstream), "--url", "https://mirror.example.org/x.csv"]) == 0
    assert json.loads(Path(f"{RAW}.fetch.json").read_text(encoding="utf-8"))["final_url"] == (
        "https://mirror.example.org/x.csv"
    )


def test_version_names_the_package(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_:
        main(["--version"])
    assert exit_.value.code == 0
    assert capsys.readouterr().out.startswith("sourceledger ")


@pytest.mark.parametrize(("count", "text"), [(0, "0 problems"), (1, "1 problem"), (2, "2 problems")])
def test_a_problem_count_reads_as_english(count: int, text: str) -> None:
    from sourceledger.cli import _problems  # noqa: PLC0415  # private, tested alone

    assert _problems(count) == text


def test_a_fetch_after_a_record_of_the_same_bytes_says_to_rebuild(
    upstream: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The fetch replaces the record in the log, so the outputs built from the record are stale."""
    assert main(["record", "example", str(upstream)]) == 0
    assert _run("build", "validate") == [0, 0]
    capsys.readouterr()
    assert main(["fetch"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("example  relogged")
    assert "run build: the outputs of example name the earlier log line" in out
    assert main(["fetch", "--json"]) == 0
    (fetched,) = json.loads(capsys.readouterr().out)["records"]
    assert (fetched["new"], fetched["relogged"]) == (False, False)
    assert _run("validate", "build", "validate") == [1, 0, 0]


def test_the_rebuild_hint_names_every_relogged_source(
    upstream: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    other = upstream.with_name("b.csv")
    other.write_text(FIXTURE, encoding="utf-8", newline="")
    _two_sources(tmp_path, upstream.as_uri(), other.as_uri())
    assert main(["record", "a", str(upstream)]) == 0
    assert main(["record", "b", str(other)]) == 0
    capsys.readouterr()
    assert main(["fetch"]) == 0
    assert "run build: the outputs of a, b name the earlier log line" in capsys.readouterr().out


def test_recording_the_same_file_again_returns_the_kept_log_line(
    upstream: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The log and sidecar keep the first record, so `--json` must show its `recorded_at`, not a new one."""
    assert main(["record", "example", str(upstream)]) == 0
    sidecar = Path("data/raw/example.csv.fetch.json")
    for path in (LOG, sidecar):
        text = path.read_text(encoding="utf-8")
        stamp = json.loads(text.splitlines()[-1] if path == LOG else text)["recorded_at"]
        path.write_text(text.replace(stamp, "2026-01-01T00:00:00Z"), encoding="utf-8")
    capsys.readouterr()
    assert main(["record", "example", str(upstream), "--json"]) == 0
    (recorded,) = json.loads(capsys.readouterr().out)["records"]
    assert recorded["recorded_at"] == "2026-01-01T00:00:00Z"
    assert json.loads(sidecar.read_text(encoding="utf-8")) == {
        k: v for k, v in recorded.items() if k not in ("new", "relogged")
    }


@pytest.mark.usefixtures("project")
def test_a_file_in_the_way_of_a_folder_has_no_help_line(capsys: pytest.CaptureFixture[str]) -> None:
    """The help for a file a stage will not overwrite belongs to init and release, not to fetch."""
    Path("data").mkdir()
    Path("data/raw").write_text("not a folder", encoding="utf-8")
    assert main(["fetch"]) == 3
    err = capsys.readouterr().err
    # The OS error text differs on Windows (WinError 183); only its one line matters here.
    assert err.startswith("error: ")
    assert err.count("\n") == 1


@pytest.mark.usefixtures("project")
def test_every_stage_report_matches_the_published_schema(capsys: pytest.CaptureFixture[str]) -> None:
    """Real output of each --json stage, dry runs and failures included, validates against docs/report.schema.json."""
    assert _report(capsys, ["fetch", "--dry-run", "--json"], 0)["would_fetch"]
    (fetched,) = _report(capsys, ["fetch", "--json"], 0)["records"]
    assert fetched["new"] is True
    assert json.loads(LOG.read_text(encoding="utf-8"))["sha256"] == fetched["sha256"]
    Path("before.jsonl").write_bytes(LOG.read_bytes())
    assert _report(capsys, ["record", "example", "data/raw/example.csv", "--dry-run", "--json"], 0)["records"]
    # A recorded file with other bytes, parameters and a download time: a revision, with recorded_at and parameters.
    other = Path("other.csv")
    other.write_text("year,value\n2021,9\n", encoding="utf-8")
    recorded = _report(
        capsys,
        ["record", "example", str(other), "--parameter", "a=b", "--retrieved-at", "2026-01-01T00:00:00Z", "--json"],
        0,
    )["records"][0]
    assert (recorded["parameters"], recorded["retrieved_at"]) == ({"a": "b"}, "2026-01-01T00:00:00Z")
    assert _report(capsys, ["build", "--dry-run", "--json"], 0)["would_write"][-1] == "data/processed/datapackage.json"
    built = _report(capsys, ["build", "--json"], 0)
    assert built["outputs"] == [{"path": "data/processed/example.csv", "rows": 1}]
    assert built["package"] == "data/processed/datapackage.json"
    assert _report(capsys, ["validate", "--json"], 0)["problems"] == []
    assert _report(capsys, ["status", "--json"], 0)["sources"]
    (revision,) = _report(capsys, ["revisions", "before.jsonl", "--json"], 0)["revisions"]
    assert revision["after"]["parameters"] == {"a": "b"}
    assert _report(capsys, ["verify", "data/processed", "--json"], 0)["problems"] == []
    assert _report(capsys, ["release", "out", "--dry-run", "--json"], 0)["files"]
    assert _report(capsys, ["release", "out", "--json"], 0)["validators"]
    assert _report(capsys, ["release", "--check", "out", "--json"], 0)["problems"] == []
    # Exit 1: problems are a result, not errors.
    Path("data/processed/example.csv").write_text("x\n", encoding="utf-8")
    assert _report(capsys, ["validate", "--json"], 1)["problems"]
    assert _report(capsys, ["verify", "data/processed", "--json"], 1)["problems"]
    # Exit 2 and 3: the failure envelope, with no result field except fetch's list.
    assert _report(capsys, ["validate", "--only", "zz", "--json"], 2)["errors"]
    Path("sources.toml").unlink()
    for argv in (["status", "--json"], ["build", "--json"], ["build", "--dry-run", "--json"], ["fetch", "--json"]):
        assert _report(capsys, argv, 3)["errors"]


@pytest.mark.parametrize(
    "argv",
    [
        ["record", "example", "x.csv", "--parameter", "nope", "--json"],
        ["record", "example", "x.csv", "--retrieved-at", "yesterday", "--json"],
        ["fetch", "--bogus", "--json"],
        ["revisions", "--json"],
        ["release", "--json"],
        ["verify", "--json", "a", "b"],
    ],
)
def test_a_usage_error_under_json_is_the_failure_envelope(argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_:
        main(argv)
    captured = capsys.readouterr()
    assert exit_.value.code == 2
    assert captured.err == ""
    report = json.loads(captured.out)
    jsonschema.Draft202012Validator(REPORT_SCHEMA).validate(report)
    assert (report["stage"], len(report["errors"])) == (argv[0], 1)
    assert report["errors"][0]["help"].startswith(f"run `sourceledger {argv[0]} --help`")


@pytest.mark.parametrize(
    ("argv", "expected_error"),
    [
        (["record", "example", "x.csv", "--parameter", "nope"], "--parameter takes NAME=VALUE, not 'nope'"),
        (["record", "example", "--parameter", "nope", "--", "--json"], "--parameter takes NAME=VALUE, not 'nope'"),
        (
            ["record", "example", "--retrieved-at", "yesterday", "--", "--json"],
            "argument --retrieved-at: 'yesterday' is not an ISO 8601 time, such as 2026-11-05T09:30:00Z",
        ),
        (["--json", "record", "example", "x.csv"], "unrecognized arguments: --json"),
        (
            ["--json", "record", "example", "x.csv", "--retrieved-at", "yesterday"],
            "argument --retrieved-at: 'yesterday' is not an ISO 8601 time, such as 2026-11-05T09:30:00Z",
        ),
    ],
)
def test_a_usage_error_without_json_stays_text(
    argv: list[str], expected_error: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit):
        main(argv)
    captured = capsys.readouterr()
    assert captured.out == ""
    usage, _, error = captured.err.partition("error: ")
    assert usage.startswith("usage: sourceledger record")
    assert usage.endswith(" ID PATH\n")
    assert error == f"{expected_error}\nhelp: run `sourceledger record --help` for its options\n"


def test_the_schema_refuses_a_report_that_lacks_its_result_or_has_another_stages() -> None:
    validator = jsonschema.Draft202012Validator(REPORT_SCHEMA)
    base = {"schema_version": 1, "stage": "build", "errors": []}
    assert not validator.is_valid(base)
    assert not validator.is_valid({**base, "outputs": [{"path": "x", "rows": "1"}], "package": "p"})
    assert not validator.is_valid({**base, "outputs": [], "package": "p", "problems": []})


@pytest.mark.usefixtures("project")
def test_build_dry_run_refuses_an_invalid_revision(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["fetch"]) == 0
    capsys.readouterr()
    assert main(["build", "--dry-run", "--json"], build_revision=chr(0xD800)) == 3
    result = json.loads(capsys.readouterr().out)
    assert result["errors"][0]["message"] == "build_revision must be valid UTF-8 text"
    assert "would_write" not in result


_RECORD = [sys.executable, "-c", "from sourceledger.cli import entry; entry()", "record", "example"]


def _spool_env() -> dict[str, str]:
    """An environment that puts the stdin spool file in `./spool`, so a test sees it and its removal."""
    Path("spool").mkdir(exist_ok=True)
    return {**os.environ, "TMPDIR": str(Path("spool").absolute())}


def _record_piped(data: bytes, *args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run([*_RECORD, *args], input=data, capture_output=True, check=False, env=_spool_env())  # noqa: S603  # fixed arguments


def _left_behind() -> list[str]:
    return [p.name for p in [*Path("spool").iterdir(), *Path("data/raw").glob(".*.part")]]


def _reading_stdin() -> bool:
    """`record ID -` is in its read: the spool file is there. It is made before the lock is taken."""
    return any(Path("spool").iterdir())


def _wait_for(ready: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 10
    while not ready():
        assert time.monotonic() < deadline, "timed out"
        threading.Event().wait(0.02)  # time.sleep is patched out here


def _sidecar() -> dict[str, object]:
    fields = json.loads(Path("data/raw/example.csv.fetch.json").read_text(encoding="utf-8"))
    del fields["recorded_at"]
    return fields


def test_record_reads_stdin_and_logs_what_the_file_form_logs(project: Path) -> None:
    data = project.read_bytes()
    dry = _record_piped(data, "-", "--dry-run", "--json")
    assert dry.returncode == 0, dry.stderr
    (record,) = json.loads(dry.stdout)["records"]
    assert (record["sha256"], record["bytes"]) == (hashlib.sha256(data).hexdigest(), len(data))
    assert not Path("data").exists()
    when = ["--retrieved-at", "2026-11-05T09:30:00Z"]
    assert main(["record", "example", str(project), *when]) == 0
    by_file = (_sidecar(), Path("data/raw/example.csv").read_bytes())
    shutil.rmtree("data")
    result = _record_piped(data, "-", *when)
    assert result.returncode == 0, result.stderr
    assert (_sidecar(), Path("data/raw/example.csv").read_bytes()) == by_file
    assert _left_behind() == []


def test_record_reads_stdin_in_process(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Mutmut sees only this process; the tests above pipe into a child."""
    with project.open("rb") as piped:
        monkeypatch.setattr(sys, "stdin", piped)
        assert main(["record", "example", "-"]) == 0
    assert Path("data/raw/example.csv").read_bytes() == project.read_bytes()


def test_record_reads_a_file_named_dash_given_as_dot_slash(project: Path) -> None:
    Path("-").write_bytes(project.read_bytes())
    result = _record_piped(b"other,bytes\n", "./-")
    assert result.returncode == 0, result.stderr
    assert _sidecar()["sha256"] == hashlib.sha256(project.read_bytes()).hexdigest()


@pytest.mark.parametrize("as_json", [False, True])
@pytest.mark.parametrize(
    ("data", "message"),
    [(b"", "example: stdin is empty"), (b"x" * 200_000, "example: download exceeds 70000 bytes")],
)
@pytest.mark.usefixtures("project")
def test_record_refuses_empty_or_oversized_stdin(data: bytes, message: str, *, as_json: bool) -> None:
    manifest = Path("sources.toml")
    manifest.write_text(manifest.read_text(encoding="utf-8") + "max_bytes = 70000\n", encoding="utf-8")
    result = _record_piped(data, "-", *(["--json"] if as_json else []))
    assert result.returncode == 3
    if as_json:
        assert result.stderr == b""
        assert json.loads(result.stdout)["errors"][0]["message"].startswith(message)
    else:
        assert result.stderr.decode().startswith(f"error: {message}")
    assert _left_behind() == []


@pytest.mark.usefixtures("project")
def test_record_stdin_keeps_the_sha256_pin() -> None:
    manifest = Path("sources.toml")
    manifest.write_text(manifest.read_text(encoding="utf-8") + f'sha256 = "{"0" * 64}"\n', encoding="utf-8")
    data = b"year,value\n"
    result = _record_piped(data, "-")
    assert result.returncode == 3
    assert result.stderr.decode().startswith(f"error: example: stdin hashes to {hashlib.sha256(data).hexdigest()}")
    assert _left_behind() == []


def test_a_slow_pipe_into_record_keeps_no_fetch_waiting(project: Path) -> None:
    """Stdin is read before the lock is taken, so a fetch can run while a download still streams in."""
    with subprocess.Popen([*_RECORD, "-"], stdin=subprocess.PIPE, stderr=subprocess.PIPE, env=_spool_env()) as proc:  # noqa: S603  # fixed arguments
        assert proc.stdin
        proc.stdin.write(project.read_bytes())
        proc.stdin.flush()
        _wait_for(_reading_stdin)
        assert main(["fetch"]) == 0
        _, err = proc.communicate()
    assert proc.returncode == 0, err
    assert _left_behind() == []


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no death by signal")
def test_ctrl_c_while_record_reads_stdin_leaves_nothing(project: Path) -> None:
    with subprocess.Popen([*_RECORD, "-"], stdin=subprocess.PIPE, stderr=subprocess.PIPE, env=_spool_env()) as proc:  # noqa: S603  # fixed arguments
        assert proc.stdin
        proc.stdin.write(project.read_bytes())
        proc.stdin.flush()
        _wait_for(_reading_stdin)
        proc.send_signal(signal.SIGINT)
        _, err = proc.communicate()
    assert proc.returncode == -signal.SIGINT
    assert "pipe the file in again if needed" in err.decode()
    assert _left_behind() == []


class _Terminal(io.StringIO):
    def isatty(self) -> bool:
        return True


@pytest.mark.parametrize(
    ("stdin", "why"), [(_Terminal(), "stdin is a terminal; pipe the file in"), (None, "there is no stdin")]
)
@pytest.mark.usefixtures("project")
def test_record_dash_without_a_pipe_is_a_usage_error(
    stdin: io.StringIO | None, why: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "stdin", stdin)
    with pytest.raises(SystemExit) as exit_:
        main(["record", "example", "-"])
    assert exit_.value.code == 2
    assert f"PATH is -, but {why}" in capsys.readouterr().err
    with pytest.raises(SystemExit) as exit_:
        main(["record", "example", "-", "--json"])
    assert exit_.value.code == 2
    assert json.loads(capsys.readouterr().out)["errors"][0]["message"] == f"PATH is -, but {why}"
    assert not Path("data").exists()


def test_fresh_http_download_with_committed_history_says_fetched(
    publisher: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _manifest(tmp_path, f"{publisher}/data.csv")
    assert main(["fetch"]) == 0
    original_log = LOG.read_bytes()
    capsys.readouterr()
    assert main(["fetch"]) == 0
    assert capsys.readouterr().out.startswith("example  unchanged")
    shutil.rmtree(RAW.parent)
    assert main(["fetch"]) == 0
    assert capsys.readouterr().out.startswith("example  fetched")
    assert RAW.read_bytes() == FIXTURE.encode()
    assert LOG.read_bytes() == original_log
    shutil.rmtree(RAW.parent)
    assert main(["fetch", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["errors"] == []
    assert (report["records"][0]["new"], report["records"][0]["relogged"]) == (False, False)
    assert LOG.read_bytes() == original_log


@pytest.mark.parametrize("as_json", [False, True])
def test_pin_failure_explains_changed_bytes_without_retry(
    project: Path, capsys: pytest.CaptureFixture[str], *, as_json: bool
) -> None:
    _two_sources(Path.cwd(), project.as_uri(), project.as_uri())
    with Path("sources.toml").open("a", encoding="utf-8") as manifest:
        manifest.write(f'sha256 = "{"0" * 64}"\n')
    assert main(["fetch", *(["--json"] if as_json else [])]) == 3
    captured = capsys.readouterr()
    text = captured.out if as_json else captured.err
    if as_json:
        report = json.loads(text)
        assert len(report["records"]) == 1
        assert report["errors"][0]["message"].startswith("b:")
        text = json.dumps(report["errors"])
    else:
        assert text.startswith("error: b:")
    assert "bytes changed" in text
    assert "retry" not in text
    digest = hashlib.sha256(project.read_bytes()).hexdigest()
    if as_json:
        assert f'sha256 = "{digest}"' in report["errors"][0]["help"]
    else:
        assert f'sha256 = "{digest}"' in text.splitlines()
    assert not Path("data/raw/b.csv").exists()


def test_partial_fetch_prints_success_before_final_error(project: Path) -> None:
    _two_sources(Path.cwd(), project.as_uri(), project.with_name("missing.csv").as_uri())
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import time; time.sleep = lambda _: None; from sourceledger.cli import entry; entry()",
            "fetch",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        encoding="utf-8",  # entry() writes UTF-8; Windows would decode with its code page
        check=False,
    )
    assert result.returncode == 3
    assert result.stdout.index("a  new") < result.stdout.index("error: b:")
    assert "retry" in result.stdout


@pytest.mark.parametrize("as_json", [False, True])
def test_partial_download_failure_keeps_the_named_retry_hint(
    project: Path, capsys: pytest.CaptureFixture[str], *, as_json: bool
) -> None:
    _two_sources(Path.cwd(), project.as_uri(), project.with_name("missing.csv").as_uri())
    assert main(["fetch", *(["--json"] if as_json else [])], prog="example-data") == 3
    captured = capsys.readouterr()
    if as_json:
        report = json.loads(captured.out)
        assert report["records"][0]["source_id"] == "a"
        help_ = report["errors"][0]["help"]
    else:
        help_ = captured.err.split("help: ", 1)[1].rstrip("\n")
    assert help_ == "the other sources were fetched and logged; run `example-data fetch` again to retry"


def test_partial_fetch_validation_failure_does_not_suggest_retry(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _two_sources(Path.cwd(), project.as_uri(), project.as_uri())
    with Path("sources.toml").open("a", encoding="utf-8") as manifest:
        manifest.write("max_bytes = 1\n")
    assert main(["fetch"]) == 3
    err = capsys.readouterr().err
    assert err.endswith("\nhelp: the other sources were fetched and logged\n")
    assert "retry" not in err
