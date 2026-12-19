"""The fetch log, the sidecar records and `record()`: what a raw file is checked against."""

import contextlib
import copy
import errno
import hashlib
import io
import json
import logging
import os
import pickle
import re
import sys
import tempfile
import time
from collections.abc import Callable, Generator
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path

import jsonschema
import pytest
from support import (
    _DATA,
    _SNAPSHOT,
    FIXTURE,
    LOG,
    RAW,
    REPORT_SCHEMA,
    TERMS,
    WHEN,
    _http_error,
    _lines,
    _manifest,
    _peak,
    _record,
    _Response,
    _run,
    _serve,
    _source,
    _symlink,
    fetcher_mod,
    report_mod,
)

from sourceledger import fetcher, ledger
from sourceledger import manifest as manifest_mod
from sourceledger.cli import main


def test_revisions_names_a_source_whose_bytes_changed(
    upstream: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The weekly report lists a revised source and one new to the log, but not an unchanged one."""
    _run("fetch")
    before = tmp_path / "before.jsonl"
    before.write_text(LOG.read_text(encoding="utf-8"), encoding="utf-8")
    with pytest.raises(SystemExit):
        main(["revisions"])
    capsys.readouterr()
    assert main(["revisions", str(before)]) == 0
    assert capsys.readouterr().out == "no revisions\n"

    upstream.write_text(FIXTURE + "2022,3.5\n", encoding="utf-8", newline="")
    _run("fetch")
    capsys.readouterr()
    assert main(["revisions", str(before)]) == 0
    (line,) = capsys.readouterr().out.splitlines()
    old, new = (hashlib.sha256(t.encode()).hexdigest()[:12] for t in (FIXTURE, FIXTURE + "2022,3.5\n"))
    assert line.startswith(f"- changed `example`: {old} -> {new}, ")

    before.write_text("", encoding="utf-8", newline="")
    capsys.readouterr()
    assert main(["revisions", str(before)]) == 0
    (line,) = capsys.readouterr().out.splitlines()
    assert line.startswith(f"- added `example`: {new}, ")


def test_a_cut_off_last_log_line_is_dropped_not_fatal(upstream: Path, tmp_path: Path) -> None:
    """An interrupted append leaves half a line; the next fetch drops it and carries on."""
    _run("fetch")
    with LOG.open("a", encoding="utf-8") as fh:
        fh.write('{"source_id": "exa')
    upstream.write_text(FIXTURE + "2022,3.5\n", encoding="utf-8", newline="")
    before = tmp_path / "before.jsonl"
    before.write_text(LOG.read_text(encoding="utf-8"), encoding="utf-8")
    assert main(["revisions", str(before)]) == 0
    assert _run("fetch") == [0]
    lines = [json.loads(line) for line in LOG.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 2


def test_a_whole_last_log_line_without_its_newline_is_kept(
    upstream: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """An editor or a merge can drop the final newline; the record is history, not a cut-off append."""
    monkeypatch.setattr(ledger, "_CHUNK_BYTES", 4)  # find the line start across several reads
    _run("fetch")
    first = LOG.read_text(encoding="utf-8")
    LOG.write_text(first.removesuffix("\n"), encoding="utf-8", newline="")
    upstream.write_text(FIXTURE + "2022,3.5\n", encoding="utf-8", newline="")
    assert _run("fetch") == [0]
    lines = LOG.read_text(encoding="utf-8").splitlines(keepends=True)
    assert len(lines) == 2
    assert lines[0] == first
    assert "dropping" not in caplog.text


@pytest.mark.parametrize(
    "fields",
    [
        {"url": "u", "retrieved_at": "t", "sha256": "0" * 64, "bytes": 1},
        {"source_id": "a", "retrieved_at": "t", "sha256": "0" * 64, "bytes": 1},
        {"source_id": "a", "url": "u", "sha256": "0" * 64, "bytes": 1},
        {"source_id": "a", "url": "u", "retrieved_at": "t", "sha256": "0", "bytes": 1},
        {"source_id": "a", "url": "u", "retrieved_at": "t", "sha256": 123, "bytes": 1},
        {"source_id": "a", "url": "u", "retrieved_at": "t", "sha256": "0" * 64},
        {"source_id": "a", "url": "u", "retrieved_at": "t", "sha256": "0" * 64, "bytes": True},
        {"source_id": "a", "url": "u", "retrieved_at": "t", "sha256": "0" * 64, "bytes": "1"},
    ],
)
def test_a_log_line_missing_a_field_or_of_the_wrong_type_is_not_a_record(
    tmp_path: Path, fields: dict[str, object]
) -> None:
    """Revisions print the size, time and URL, so a line without them is reported, not a KeyError."""
    before, log = tmp_path / "before.jsonl", tmp_path / "log.jsonl"
    before.write_text(_record("a", "1") + "\n", encoding="utf-8", newline="")
    log.write_text(json.dumps(fields) + "\n", encoding="utf-8", newline="")
    with pytest.raises(ValueError, match=r"log\.jsonl:1 is not a fetch record$"):
        ledger.revisions(before, log=log)
    # status reads the last record per source, as fetch and build do, and checks it the same way.
    with pytest.raises(ValueError, match=r"log\.jsonl:1 is not a fetch record$"):
        report_mod.status_records([], log=log)


@pytest.mark.usefixtures("upstream")
def test_a_bad_line_inside_the_log_is_an_error_that_names_it(capsys: pytest.CaptureFixture[str]) -> None:
    """Only a cut-off last line is forgiven: damage earlier in the history is reported."""
    LOG.parent.mkdir(parents=True)
    LOG.write_text('not json\n{"source_id": "x", "sha256": "0"}\n', encoding="utf-8", newline="")
    assert _run("fetch") == [3]
    assert "fetches.jsonl:1 is not a fetch record" in capsys.readouterr().err


def test_revisions_needs_the_earlier_log_to_exist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A missing copy is an error, not an empty report; and revisions needs no sources.toml."""
    monkeypatch.chdir(tmp_path)
    assert main(["revisions", "missing.jsonl"]) == 3
    assert "missing.jsonl is missing" in capsys.readouterr().err
    (tmp_path / "before.jsonl").write_text("", encoding="utf-8", newline="")
    assert main(["revisions", "before.jsonl"]) == 3
    assert capsys.readouterr().err == (
        "error: data/fetches.jsonl is missing\nhelp: run `sourceledger fetch` first; it writes the log\n"
    )
    LOG.parent.mkdir()
    LOG.write_text("", encoding="utf-8", newline="")
    assert main(["revisions", "before.jsonl"]) == 0


@pytest.mark.usefixtures("upstream")
def test_a_symlink_where_the_temp_file_would_go_is_not_followed(tmp_path: Path) -> None:
    """Temp files get fresh names, so a planted link can't redirect a write."""
    victim = tmp_path / "victim.txt"
    victim.write_text("keep me", encoding="utf-8", newline="")
    RAW.parent.mkdir(parents=True)
    _symlink(RAW.with_name(RAW.name + ".part"), victim)
    assert _run("fetch") == [0]
    assert victim.read_text(encoding="utf-8") == "keep me"
    assert RAW.read_text(encoding="utf-8") == FIXTURE


@pytest.mark.usefixtures("upstream")
def test_a_symlinked_lock_file_leaves_its_target_alone(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A checkout can carry a symlink at data/raw/.lock; taking the lock must not empty the file it points at."""
    victim = tmp_path / "victim.txt"
    victim.write_text("keep me", encoding="utf-8", newline="")
    RAW.parent.mkdir(parents=True)
    _symlink(RAW.parent / ".lock", victim)
    assert _run("fetch") == [3]
    assert "data/raw/.lock" in capsys.readouterr().err
    assert victim.read_text(encoding="utf-8") == "keep me"
    (RAW.parent / ".lock").unlink()
    (RAW.parent / ".lock").write_text("held before", encoding="utf-8", newline="")
    assert _run("fetch") == [0]
    assert (RAW.parent / ".lock").read_text(encoding="utf-8") == "held before"


@pytest.mark.skipif(sys.platform == "win32", reason="patches fcntl")
def test_another_lock_error_is_not_reported_as_a_running_fetch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*_: object) -> None:
        raise OSError(errno.ENOLCK, "no locks available")

    monkeypatch.setattr(ledger.fcntl, "flock", fail)
    with pytest.raises(OSError, match="no locks available") as caught, ledger._lock(tmp_path):  # noqa: SLF001
        pass
    assert "already running" not in str(caught.value)


@pytest.mark.usefixtures("upstream")
def test_a_second_fetch_at_once_is_refused(capsys: pytest.CaptureFixture[str]) -> None:
    """Two runs interleaving their writes could pair one run's raw file with the other's record."""
    RAW.parent.mkdir(parents=True)
    with ledger._lock(RAW.parent):  # noqa: SLF001
        assert _run("fetch") == [3]
    assert "another fetch is already running" in capsys.readouterr().err
    assert _run("fetch") == [0]


@pytest.mark.usefixtures("upstream")
def test_temp_files_a_killed_run_left_are_swept_under_the_lock(tmp_path: Path) -> None:
    """A SIGKILL mid-download or mid-record leaves its temp file; the next run that holds the lock removes it."""
    RAW.parent.mkdir(parents=True)
    stale = [RAW.parent / ".example.abc123.part", RAW.parent / ".example.csv.fetch.json.def456.part"]
    for path in stale:
        path.write_bytes(b"half a file")
    kept = RAW.parent / "notes.part"  # not a temp file sourceledger names
    kept.write_text("mine", encoding="utf-8")
    assert _run("fetch") == [0]
    assert not any(path.exists() for path in stale)
    assert kept.read_text(encoding="utf-8") == "mine"
    (RAW.parent / ".example.ghi789.part").write_bytes(b"half a file")
    download = tmp_path / "download.csv"
    download.write_text(FIXTURE, encoding="utf-8")
    ledger.record(manifest_mod.load_manifest()[0], download)
    assert not list(RAW.parent.glob(".*.part"))


@pytest.mark.usefixtures("upstream")
def test_a_refused_fetch_leaves_temp_files_alone(capsys: pytest.CaptureFixture[str]) -> None:
    """Another run holds the lock, so its temp file may still be in use: only the lock holder sweeps."""
    RAW.parent.mkdir(parents=True)
    other = RAW.parent / ".x.part"
    with ledger._lock(RAW.parent):  # noqa: SLF001
        other.write_bytes(b"being written")
        assert _run("fetch") == [3]
    assert "another fetch is already running" in capsys.readouterr().err
    assert other.exists()


def test_fetch_error_reads_as_its_failures() -> None:
    """A library caller that prints the error sees one line per failed source."""
    error = ledger.FetchError([], ["a: down", "b: gone"])  # positional, as outside projects build it
    assert str(error) == "a: down\nb: gone"
    assert error.errors == []


def _with_note(error: Exception) -> Exception:
    error.add_note("seen in a worker")
    return error


@pytest.mark.parametrize("copier", [copy.copy, copy.deepcopy, lambda e: pickle.loads(pickle.dumps(e))])  # noqa: S301
@pytest.mark.parametrize(
    "error",
    [
        ledger.PinMismatchError("b", "a" * 64),
        ledger.FetchError(
            [], ["a: down", "b: changed"], errors=[OSError("down"), ledger.PinMismatchError("b", "c" * 64)]
        ),
        ledger.FetchBusyError("another fetch is already running"),
    ],
    ids=["pin", "fetch", "busy"],
)
def test_fetch_errors_survive_pickle_and_copy(error: Exception, copier: Callable[[Exception], Exception]) -> None:
    """A worker process or a copy gets back the same error, its fields and its notes."""
    error = _with_note(error)
    back = copier(error)
    assert type(back) is type(error)
    assert str(back) == str(error)
    assert repr(vars(back)) == repr(vars(error))


def test_fetch_error_refuses_errors_that_do_not_line_up() -> None:
    """The CLI pairs each failure with the exception at the same place, so the lists must match."""
    with pytest.raises(ValueError, match="line up"):
        ledger.FetchError([], ["a: down", "b: gone"], errors=[OSError("down")])
    assert ledger.FetchError([], [], errors=[]).errors == []


@pytest.mark.usefixtures("upstream")
def test_a_cut_off_line_after_several_records_drops_only_itself(caplog: pytest.LogCaptureFixture) -> None:
    """The log is truncated at its last newline, so every complete record before it stays."""
    LOG.parent.mkdir(parents=True)
    old = [_record(s, "0") for s in ("x", "y")]
    LOG.write_text("\n".join(old) + '\n{"source_id": "exa', encoding="utf-8", newline="")
    assert _run("fetch") == [0]
    lines = LOG.read_text(encoding="utf-8").splitlines()
    assert lines[:2] == old
    assert len(lines) == 3
    assert "dropping a last line" in caplog.text


def _hashes(log: Path) -> dict[str, str]:
    return {sid: r["sha256"] for sid, r in ledger._last_records(log).items()}  # noqa: SLF001


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (f"{_record('a', '1')}\n\n{_record('b', '2')}\n", {"a": "1" * 64, "b": "2" * 64}),
        (f'{_record("a", "1")}\n{{"source_id": "a"', {"a": "1" * 64}),
        (f"not json\n{_record('a', '1')}", "log.jsonl:1 is not a fetch record"),
        (f"{_record('a', '1')}\nnot json\n", "log.jsonl:2 is not a fetch record"),
        (f"{_record('a', '1')}\rnot json\r", {"a": "1" * 64}),
    ],
)
def test_the_log_reader_skips_blank_lines_and_forgives_only_a_cut_off_end(
    tmp_path: Path, text: str, expected: dict[str, str] | str
) -> None:
    """A blank line is skipped, a cut-off last line is dropped, and junk anywhere else is an error."""
    log = tmp_path / "log.jsonl"
    log.write_text(text, encoding="utf-8", newline="")
    if isinstance(expected, dict):
        assert _hashes(log) == expected
    else:
        with pytest.raises(ValueError, match=expected):
            _hashes(log)


@pytest.mark.usefixtures("upstream")
def test_verified_gives_the_record_and_bytes_and_refuses_an_edited_raw_file() -> None:
    (record,) = fetcher_mod.fetch(manifest_mod.load_manifest())
    source = manifest_mod.load_manifest()[0]
    assert ledger.verified(source) == (record, FIXTURE.encode())
    assert ledger.verified(source, raw=RAW.parent) == (record, FIXTURE.encode())
    RAW.write_text("edited\n", encoding="utf-8", newline="")
    with pytest.raises(ValueError, match=r"^example\.csv changed since it was fetched; re-run fetch, or record"):
        ledger.verified(source)


@pytest.mark.usefixtures("upstream")
def test_temp_files_go_beside_their_target(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never in the system temp folder: a rename from another disk is not atomic, or fails."""
    monkeypatch.setattr(tempfile, "tempdir", "/nonexistent-temp-folder")
    assert _run("fetch", "build", "validate") == [0, 0, 0]


def test_a_failed_write_raises_its_own_error_and_leaves_no_temp_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(_fd: int) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "fsync", full)
    with pytest.raises(OSError, match="No space left"):
        ledger._write_atomic(tmp_path / "out.csv", b"x")  # noqa: SLF001
    assert list(tmp_path.iterdir()) == []


def test_revisions_raises_a_standard_file_not_found(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError) as error:
        ledger.revisions(tmp_path / "missing.jsonl")
    assert (error.value.errno, error.value.strerror) == (errno.ENOENT, os.strerror(errno.ENOENT))


@pytest.mark.usefixtures("upstream")
def test_record_keeps_the_snapshot_of_the_same_bytes_and_asks_for_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As fetch does for bytes it downloads again; record makes no request, so new bytes get no snapshot."""
    _manifest(tmp_path, _DATA, terms=f"{TERMS}\narchive = true")
    calls = _serve(monkeypatch, _Response(FIXTURE.encode()), _Response(b"", url=_SNAPSHOT))
    assert _run("fetch") == [0]
    download = tmp_path / "download.csv"
    download.write_text(FIXTURE, encoding="utf-8", newline="")
    source = manifest_mod.load_manifest()[0]
    assert ledger.record(source, download).archive_url == _SNAPSHOT
    download.write_text(FIXTURE + "2022,3.5\n", encoding="utf-8", newline="")
    assert ledger.record(source, download).archive_url == ""
    assert len(calls) == 2
    assert [json.loads(line)["archive_url"] for line in LOG.read_text(encoding="utf-8").splitlines()] == [
        _SNAPSHOT,
        _SNAPSHOT,
        "",
    ]


@pytest.mark.usefixtures("upstream")
@pytest.mark.parametrize("count", [100, 1000])
def test_cli_fetch_reads_history_once(count: int, monkeypatch: pytest.MonkeyPatch) -> None:
    assert main(["fetch"]) == 0
    LOG.write_text((_record("example", "0") + "\n") * count, encoding="utf-8", newline="")
    reads: list[Path] = []
    original = ledger._last_records  # noqa: SLF001
    monkeypatch.setattr(fetcher_mod, "_last_records", lambda log: reads.append(log) or original(log))
    assert main(["fetch"]) == 0
    assert reads == [LOG]


@pytest.mark.parametrize("count", [1000, 10000])
def test_history_memory_tracks_sources_instead_of_versions(count: int, tmp_path: Path) -> None:
    log = tmp_path / "history.jsonl"
    line = _record("example", "0") + "\n"
    log.write_text(line * count, encoding="utf-8", newline="")
    assert _peak(lambda: _hashes(log)) < 512 * 1024
    assert _hashes(log) == {"example": "0" * 64}


def test_a_bad_cr_terminated_history_batch_is_not_an_interrupted_tail(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    log = tmp_path / "history.jsonl"
    log.write_bytes((" " * 32_768 + "{\r" + _record("a", "1") + "\n").encode())
    with pytest.raises(ValueError, match=r":1 is not a fetch record"):
        ledger._last_records(log)  # noqa: SLF001
    assert "skipping" not in caplog.text


def test_history_keeps_latest_records_across_batches(tmp_path: Path) -> None:
    log = tmp_path / "history.jsonl"
    log.write_text(
        (_record("a", "1") + "\n") * 1000 + _record("a", "2") + "\n" + _record("b", "3") + "\n", encoding="utf-8"
    )
    assert ledger._last_records(log) == {"a": json.loads(_record("a", "2")), "b": json.loads(_record("b", "3"))}  # noqa: SLF001


def test_history_replaces_invalid_utf8_in_a_record(tmp_path: Path) -> None:
    log = tmp_path / "history.jsonl"
    log.write_bytes((_record("a", "1") + "\n").encode().replace(b'"url": "u"', b'"url": "\xff"'))
    record = json.loads(_record("a", "1"))
    record["url"] = "\ufffd"
    assert ledger._last_records(log) == {"a": record}  # noqa: SLF001


def test_record_takes_a_download_time_up_to_the_clock_skew_ahead(upstream: Path, frozen_clock: datetime) -> None:
    """A tool's clock may run a little ahead of this host's: five minutes is accepted, a second more is not."""
    ahead = frozen_clock + timedelta(minutes=5)
    assert ledger.record(_source(), upstream, retrieved_at=ahead).retrieved_at == f"{ahead:%Y-%m-%dT%H:%M:%SZ}"
    with pytest.raises(ValueError, match="in the future"):
        ledger.record(_source(), upstream, retrieved_at=ahead + timedelta(seconds=1))


def test_record_file_takes_a_stream_in_and_removes_its_spool(
    upstream: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In process, so mutmut sees it; the CLI tests pipe real stdin."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "spool"))
    (tmp_path / "spool").mkdir()

    def take_in(stream: io.BytesIO) -> ledger.FetchRecord:
        return ledger.record_file(
            _source(),
            stream,
            retrieved_at=None,
            url=None,
            etag="",
            last_modified="",
            parameters=None,
            raw=RAW.parent,
            log=LOG,
        )

    data = upstream.read_bytes()
    assert take_in(io.BytesIO(data)).sha256 == hashlib.sha256(data).hexdigest()
    assert RAW.read_bytes() == data
    with pytest.raises(ValueError, match="stdin is empty"):
        take_in(io.BytesIO())
    with pytest.raises(ValueError, match=r": stdin hashes to [0-9a-f]{64}, not the sha256 in sources.toml$"):
        ledger.record_file(
            {**_source(), "sha256": "0" * 64},
            io.BytesIO(data),
            retrieved_at=None,
            url=None,
            etag="",
            last_modified="",
            parameters=None,
            raw=RAW.parent,
            log=LOG,
        )
    assert not any((tmp_path / "spool").iterdir())


def test_record_takes_a_timezone_aware_datetime(upstream: Path) -> None:
    when = datetime(2026, 11, 5, 10, 30, tzinfo=UTC) + timedelta(microseconds=5)
    assert ledger.record(_source(), upstream, retrieved_at=when).retrieved_at == "2026-11-05T10:30:00Z"


def test_the_last_log_line_and_the_sidecar_agree_on_how_the_bytes_came_in(upstream: Path) -> None:
    """The same bytes fetched after a record, or recorded after a fetch, add a line; repeating either adds none."""
    sidecar = Path(f"{RAW}.fetch.json")
    ledger.record(_source(), upstream, retrieved_at=WHEN)
    ledger.record(_source(), upstream, retrieved_at=WHEN)
    assert len(_lines()) == 1
    (fetched,) = fetcher_mod.fetch(manifest_mod.load_manifest())
    assert "recorded_at" not in _lines()[-1]
    assert json.loads(sidecar.read_text(encoding="utf-8")) == ledger.log_fields(fetched)
    fetcher_mod.fetch(manifest_mod.load_manifest())
    assert len(_lines()) == 2
    ledger.record(_source(), upstream, parameters={"country": "NL"})
    ledger.record(_source(), upstream, parameters={"country": "BE"})
    assert [line.get("parameters") for line in _lines()] == [None, None, {"country": "NL"}, {"country": "BE"}]
    assert json.loads(sidecar.read_text(encoding="utf-8"))["parameters"] == {"country": "BE"}
    assert "recorded" in report_mod.status(manifest_mod.load_manifest())[0]


def test_record_keeps_another_url_as_the_final_url_without_its_validators(
    upstream: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """An ETag from a mirror must never be sent to the source's own URL on a later fetch."""
    result = ledger.record(_source(), upstream, retrieved_at=WHEN, url="https://mirror.example/x.csv", etag='"m"')
    assert (result.url, result.final_url, result.etag) == (upstream.as_uri(), "https://mirror.example/x.csv", "")
    assert "not the source URL's; not kept" in caplog.text


class _NoOffset(tzinfo):
    """A tzinfo that does not know its offset: Python then treats the time as naive."""

    def utcoffset(self, _: datetime | None) -> None:
        return None

    def dst(self, _: datetime | None) -> None:
        return None

    def tzname(self, _: datetime | None) -> None:
        return None


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"retrieved_at": "2026-11-05T10:30:00"}, "needs a time zone"),
        ({"retrieved_at": datetime(2026, 11, 5)}, "needs a time zone"),  # noqa: DTZ001  # the naive time refused
        ({"retrieved_at": datetime(2026, 1, 1, tzinfo=_NoOffset())}, "needs a time zone"),
        ({"retrieved_at": "yesterday"}, "is not an ISO 8601 time"),
        ({"retrieved_at": 1762335000}, "is not an ISO 8601 time"),
        ({"url": "https://user:secret@example.org/x.csv"}, "user name or password"),
        ({"url": "https://token@example.org/x.csv"}, "user name or password"),
        ({"parameters": {"flag": True}}, "str or int values"),
        ({"parameters": {"ratio": 1.5}}, "str or int values"),
        ({"parameters": {"nested": {"a": 1}}}, "str or int values"),
        ({"parameters": {1: "a"}}, "str or int values"),
        ({"parameters": {"": "a"}}, "str or int values"),
        ({"parameters": {"api_key": "a"}}, r"\['api_key'\] look like credentials"),
        ({"parameters": {"Authorization": "a"}}, "look like credentials"),
        ({"retrieved_at": "2999-01-01T00:00:00Z"}, "is in the future"),
    ],
)
def test_record_refuses_what_it_cannot_record_honestly(upstream: Path, change: dict[str, object], message: str) -> None:
    """Each refusal names the source and comes before anything is written."""
    with pytest.raises(ValueError, match=f"^example: .*{message}"):
        ledger.record(_source(), upstream, **change)  # ty: ignore[invalid-argument-type]
    assert not Path("data").exists()


def test_record_refuses_bytes_that_miss_the_pin(upstream: Path, tmp_path: Path) -> None:
    """A pinned source takes only its pinned bytes, and leaves no temp file behind."""
    _manifest(tmp_path, upstream.as_uri(), terms=f'sha256 = "{"0" * 64}"')
    with pytest.raises(ValueError, match=r"not the sha256 in sources\.toml"):
        ledger.record(_source(), upstream, retrieved_at=WHEN)
    assert [p.name for p in Path("data/raw").iterdir()] == [".lock"]
    assert not LOG.exists()


def test_record_keeps_another_url_without_its_query(upstream: Path, caplog: pytest.LogCaptureFixture) -> None:
    """A signed download URL carries its secret in the query, which would go into the published records."""
    signed = "https://bucket.example.org/x.csv?X-Amz-Signature=abc#part"
    assert ledger.record(_source(), upstream, url=signed).final_url == "https://bucket.example.org/x.csv"
    assert "abc" not in LOG.read_text(encoding="utf-8")
    assert "without its query and fragment" in caplog.text


@pytest.mark.skipif(sys.platform == "win32", reason="no FIFOs on Windows")
@pytest.mark.usefixtures("upstream")
def test_record_refuses_what_is_not_a_regular_file(tmp_path: Path) -> None:
    """A named pipe is refused before it is opened, which would wait for a writer with the lock held."""
    fifo = tmp_path / "pipe"
    os.mkfifo(fifo)
    for path in (fifo, tmp_path):
        with pytest.raises(ValueError, match=f"{re.escape(path.as_posix())} is not a regular file"):
            ledger.record(_source(), path)
    assert not RAW.parent.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="no FIFOs on Windows")
@pytest.mark.usefixtures("upstream")
def test_a_pipe_swapped_in_after_the_check_is_refused_without_waiting(tmp_path: Path) -> None:
    """The copy opens without blocking, so a pipe that replaced the file cannot hold the lock."""
    fifo = tmp_path / "pipe"
    os.mkfifo(fifo)
    raw = tmp_path / "raw"
    raw.mkdir()
    with pytest.raises(ValueError, match=f"^{re.escape(fifo.as_posix())} is not a regular file$"):
        ledger._take_in(_source(), fifo, raw)  # noqa: SLF001
    assert list(raw.iterdir()) == []


def test_record_refuses_an_unimplemented_source(upstream: Path) -> None:
    with pytest.raises(ValueError, match="only an implemented source"):
        ledger.record(manifest_mod.load_manifest()[1], upstream, retrieved_at=WHEN)


def test_a_missing_file_leaves_nothing_behind(upstream: Path) -> None:
    with pytest.raises(FileNotFoundError):
        ledger.record(_source(), upstream.with_name("missing.csv"))
    assert not RAW.parent.exists()


def test_record_waits_for_no_fetch(upstream: Path) -> None:
    """Record and fetch share the raw lock, so they never interleave their writes."""
    RAW.parent.mkdir(parents=True)
    with (
        ledger._lock(RAW.parent),  # noqa: SLF001
        pytest.raises(ledger.FetchBusyError, match="another fetch is already running"),
    ):
        ledger.record(_source(), upstream, retrieved_at=WHEN)


def test_the_record_stage_reads_the_log_under_the_lock(
    upstream: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A fetch that logs these bytes while record waits for the lock makes them unchanged, not new."""
    real = ledger._lock  # noqa: SLF001
    raced: list[bool] = []

    @contextlib.contextmanager
    def racing(raw: Path) -> Generator[None]:
        if not raced:
            raced.append(True)
            ledger.record(_source(), upstream)  # the other process, first to the lock
        with real(raw):
            yield

    monkeypatch.setattr(ledger, "_lock", racing)
    assert main(["record", "example", str(upstream)]) == 0
    assert capsys.readouterr().out.startswith("example  unchanged")


def test_record_writes_empty_validators_and_creates_the_log_folder(upstream: Path, tmp_path: Path) -> None:
    """Defaults stay empty strings, as a fetch writes them, and a log in a new folder is made."""
    log = tmp_path / "logs" / "nested" / "fetches.jsonl"
    result = ledger.record(_source(), upstream, log=log)
    assert (result.etag, result.last_modified, result.final_url) == ("", "", "")
    assert json.loads(log.read_text(encoding="utf-8"))["last_modified"] == ""


def test_record_keeps_the_query_of_the_source_url_itself(
    tmp_path: Path, upstream: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Only another URL loses its query: the manifest's own URL is reviewed and kept as it is."""
    _manifest(tmp_path, "https://example.org/data.csv?format=csv")
    result = ledger.record(_source(), upstream)
    assert (result.url, result.final_url) == ("https://example.org/data.csv?format=csv", "")
    assert "without its query" not in caplog.text


def test_record_copies_through_a_temp_file_beside_the_raw_file(upstream: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The temp file sits in data/raw/, so moving it into place is one rename on one file system."""
    made: list[Path] = []
    real_open = os.open

    def spy(path: Path, *args: int) -> int:
        made.append(Path(path))
        return real_open(path, *args)

    monkeypatch.setattr(os, "open", spy)
    ledger.record(_source(), upstream)
    temp = next(p for p in made if p.suffix == ".part")  # the copy; the sidecar's own temp file comes after it
    assert temp.parent.resolve() == RAW.parent.resolve()
    assert temp.name.startswith(".example.")
    assert temp.name.endswith(".part")
    assert not temp.exists()


@pytest.mark.parametrize(("cap", "chunk", "ok"), [(len(FIXTURE), 4, True), (len(FIXTURE) - 1, 4, False)])
def test_record_counts_every_chunk_against_the_cap(
    upstream: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cap: int, chunk: int, *, ok: bool
) -> None:
    """A file of exactly max_bytes is taken; one byte more is refused, however it is chunked."""
    monkeypatch.setattr(ledger, "_CHUNK_BYTES", chunk)
    _manifest(tmp_path, upstream.as_uri(), terms=f"{TERMS}\nmax_bytes = {cap}")
    if ok:
        assert ledger.record(_source(), upstream).bytes == cap
    else:
        with pytest.raises(ValueError, match=f"exceeds {cap} bytes"):
            ledger.record(_source(), upstream)
        assert not list(Path("data/raw").glob("*.part"))


def test_recording_the_same_request_again_adds_no_line(upstream: Path) -> None:
    for _ in range(2):
        ledger.record(_source(), upstream, parameters={"country": "NL"})
    assert len(_lines()) == 1


@pytest.mark.parametrize("value", ["a=", "a=b=c"])
def test_a_parameter_value_may_be_empty_or_hold_an_equals_sign(upstream: Path, value: str) -> None:
    assert main(["record", "example", str(upstream), "--parameter", value]) == 0
    name, _, rest = value.partition("=")
    assert json.loads(LOG.read_text(encoding="utf-8"))["parameters"] == {name: rest}


def test_record_treats_the_source_url_with_a_query_as_another_url(upstream: Path, tmp_path: Path) -> None:
    """Validators from a variant of the source URL are not the source URL's, even once its query is gone."""
    _manifest(tmp_path, "https://example.org/data.csv")
    result = ledger.record(_source(), upstream, url="https://example.org/data.csv?format=csv", etag='"v9"')
    assert (result.final_url, result.etag) == ("", "")


def test_record_logs_no_query_it_drops(upstream: Path, caplog: pytest.LogCaptureFixture) -> None:
    """The warning about a dropped query names the URL without it, so the key never reaches a CI log."""
    with caplog.at_level(logging.WARNING, logger="sourceledger"):
        ledger.record(_source(), upstream, url="https://cdn.example.org/a.csv?X-Amz-Signature=s3cr3t", etag='"v1"')
    assert "https://cdn.example.org/a.csv without its query" in caplog.text
    assert "s3cr3t" not in caplog.text


@pytest.mark.parametrize(
    ("name", "refused"),
    [
        ("api_key", True),
        ("x-api-key", True),
        ("key", True),
        ("sig", True),
        ("X-Amz-Credential", True),
        ("client_secret", True),
        ("accessToken", True),
        ("pwd", True),
        ("session", True),
        ("authKey", True),
        ("authCode", True),
        ("oauth", True),
        ("oauth_code", True),
        ("sessionid", True),
        ("PHPSESSID", True),
        ("userKey", True),
        ("auth_code", True),
        ("apiKey", True),
        ("accessKeyId", True),
        ("session_date", True),
        ("pass_word", True),
        ("pass-word", True),
        ("mySig", True),
        ("author", False),
        ("authors", False),
        ("year", False),
        ("format", False),
        ("keyword", False),
        ("country", False),
    ],
)
def test_record_refuses_a_parameter_named_like_a_credential(upstream: Path, name: str, *, refused: bool) -> None:
    if refused:
        with pytest.raises(ValueError, match="look like credentials"):
            ledger.record(_source(), upstream, parameters={name: "x"})
    else:
        assert ledger.record(_source(), upstream, parameters={name: "x"}).parameters == {name: "x"}


def test_record_stores_parameters_as_text_in_name_order(upstream: Path) -> None:
    """The CLI's text and the library's int give one request, so recording it again adds no line."""
    first = ledger.record(_source(), upstream, parameters={"year": 2024, "country": "NL"})
    assert list(first.parameters.items()) == [("country", "NL"), ("year", "2024")]
    ledger.record(_source(), upstream, parameters={"country": "NL", "year": "2024"})
    assert len(LOG.read_text(encoding="utf-8").splitlines()) == 1


def test_record_refuses_a_time_before_utc_can_hold_it(upstream: Path) -> None:
    with pytest.raises(ValueError, match="out of range"):
        ledger.record(_source(), upstream, retrieved_at="0001-01-01T00:00:00+05:00")


@pytest.mark.parametrize(("when", "url"), [("2026-11-05T10:00:00Z", None), (WHEN, "https://mirror.example.org/a.csv")])
def test_recording_the_same_bytes_from_elsewhere_or_another_time_adds_a_line(
    upstream: Path, when: str, url: str | None
) -> None:
    """The log's last line names where and when the sidecar says the bytes came from."""
    ledger.record(_source(), upstream, retrieved_at=WHEN)
    ledger.record(_source(), upstream, retrieved_at=when, url=url)
    last = json.loads(LOG.read_text(encoding="utf-8").splitlines()[-1])
    assert last == json.loads(Path("data/raw/example.csv.fetch.json").read_text(encoding="utf-8"))
    assert len(LOG.read_text(encoding="utf-8").splitlines()) == 2


def test_validate_sees_a_package_built_before_the_same_bytes_were_recorded_again(upstream: Path) -> None:
    """Rows stamp the bytes, not the request; the package's provenance block names both."""
    ledger.record(_source(), upstream, parameters={"country": "NL"})
    assert _run("build", "validate") == [0, 0]
    ledger.record(_source(), upstream, parameters={"country": "BE"})
    assert any("describes an earlier fetch" in p for p in report_mod.validate(manifest_mod.load_manifest()))


def test_recording_the_same_bytes_again_leaves_the_sidecar_as_logged(
    upstream: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A no-op record keeps the logged time, so the package built after the first stays current."""
    ticks = iter(range(10, 60))
    monkeypatch.setattr(ledger, "_timestamp", lambda _when: f"2026-11-05T09:30:{next(ticks)}Z")
    ledger.record(_source(), upstream)
    assert _run("build") == [0]
    ledger.record(_source(), upstream)
    assert report_mod.validate(manifest_mod.load_manifest()) == []
    assert _lines()[-1] == json.loads(Path("data/raw/example.csv.fetch.json").read_text(encoding="utf-8"))


def test_a_record_with_parameters_that_are_not_text_is_not_a_record() -> None:
    fields = json.loads(_record("a", "1"))
    assert ledger._is_record(fields)  # noqa: SLF001
    for damaged in ({"parameters": []}, {"parameters": {"n": 3}}, {"recorded_at": None}):
        assert not ledger._is_record({**fields, **damaged})  # noqa: SLF001


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="needs time.tzset")
def test_record_takes_the_earliest_utc_time_whatever_the_local_zone(
    upstream: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The range check is against UTC: a local zone west of it would put this time before year 1."""
    monkeypatch.setenv("TZ", "Etc/GMT+12")
    time.tzset()
    try:
        result = ledger.record(_source(), upstream, retrieved_at="0001-01-01T00:00:00Z")
    finally:
        monkeypatch.undo()
        time.tzset()
    assert result.retrieved_at.endswith("-01-01T00:00:00Z")


@pytest.mark.skipif(sys.platform == "win32", reason="Windows cannot delete a file that is still open")
def test_a_failed_copy_raises_its_own_error_even_if_the_temp_file_is_gone(
    upstream: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def vanish(*_args: object) -> None:
        for part in Path("data/raw").glob(".example.*.part"):
            part.unlink()
        raise OSError(errno.EIO, "disk gone")

    monkeypatch.setattr(ledger, "_copy", vanish)
    with pytest.raises(OSError, match="disk gone"):
        ledger.record(_source(), upstream)


def test_record_gives_no_snapshot_when_the_log_holds_none(upstream: Path, tmp_path: Path) -> None:
    """No log line, or a line from before archive_url, leaves archive_url empty."""
    _manifest(tmp_path, upstream.as_uri(), terms=f"{TERMS}\narchive = true")
    assert ledger.record(_source(), upstream).archive_url == ""
    line = json.loads(LOG.read_text(encoding="utf-8"))
    del line["archive_url"]
    LOG.write_text(json.dumps(line) + "\n", encoding="utf-8", newline="")
    assert ledger.record(_source(), upstream, retrieved_at=WHEN).archive_url == ""


@pytest.mark.parametrize("field", ["etag", "last_modified"])
def test_recording_the_same_bytes_with_another_validator_adds_a_line(upstream: Path, field: str) -> None:
    for value in ("a", "b"):
        ledger.record(
            _source(),
            upstream,
            etag=value if field == "etag" else "",
            last_modified=value if field == "last_modified" else "",
        )
    assert len(LOG.read_text(encoding="utf-8").splitlines()) == 2


def test_a_log_line_with_empty_parameters_reads_as_having_none(upstream: Path) -> None:
    ledger.record(_source(), upstream)
    line = json.loads(LOG.read_text(encoding="utf-8"))
    LOG.write_text(json.dumps({**line, "parameters": {}}) + "\n", encoding="utf-8", newline="")
    ledger.record(_source(), upstream)
    assert len(LOG.read_text(encoding="utf-8").splitlines()) == 1


@pytest.mark.parametrize(
    ("url", "kept"),
    [
        ("https://u:pw@cdn.example/x.csv?sig=1#f", "https://cdn.example/x.csv"),
        ("https://token@cdn.example:8443/x.csv", "https://cdn.example:8443/x.csv"),
        ("https://cdn.example/a@2x.csv", "https://cdn.example/a@2x.csv"),
    ],
)
def test_a_served_url_is_logged_without_its_query_or_user_name(url: str, kept: str) -> None:
    """A redirect target or another tool's url goes into the published log; its user name or password must not."""
    assert ledger.without_query(url) == kept


class _Body:
    """The part of a response `fetcher._download` reads."""

    headers: dict[str, str] = {}  # noqa: RUF012  # read-only

    def __init__(self) -> None:
        self._data = io.BytesIO(FIXTURE.encode())

    def read1(self, size: int) -> bytes:
        return self._data.read1(size)


def _temp_users(work: Path, upstream: Path) -> dict[str, Callable[[], object]]:
    """Each code path that makes a temp file in `work`, called so that it would finish if not interrupted."""
    return {
        "replacing": lambda: ledger._replacing(work / "out.bin").__enter__(),  # noqa: SLF001
        "take_in": lambda: ledger._take_in(_source(), upstream, work),  # noqa: SLF001
        "spooled": lambda: ledger._spooled(_source(), io.BytesIO(b"x")).__enter__(),  # noqa: SLF001
        "download": lambda: fetcher._download(_Body(), _source(), time.monotonic() + 60, work),  # noqa: SLF001  # ty: ignore[invalid-argument-type]
    }


@pytest.fixture
def umask() -> Generator[int]:
    """A umask of 022 for the test, as most systems set it."""
    before = os.umask(0o022)
    yield 0o022
    os.umask(before)


@pytest.mark.parametrize("user", ["replacing", "take_in", "spooled", "download"])
def test_ctrl_c_just_after_a_temp_file_is_made_leaves_it_nowhere(
    user: str, upstream: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, umask: int
) -> None:
    """A signal can land between the file's creation and the code that would remove it: the removal is armed first."""
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(work))
    real_open = os.open

    made: list[tuple[str, int]] = []

    def interrupted(path: Path, *args: int) -> int:
        fd = real_open(path, *args)
        if Path(path).suffix in {".part", ".stdin"}:
            made.append((Path(path).name, os.fstat(fd).st_mode & 0o777))
            os.close(fd)
            raise KeyboardInterrupt
        return fd

    monkeypatch.setattr(os, "open", interrupted)
    with pytest.raises(KeyboardInterrupt):
        _temp_users(work, upstream)[user]()
    assert [p.name for p in work.iterdir()] == []
    [(name, mode)] = made
    # In raw, a lock holder sweeps `.*.part`; the stdin spool is named for the source in the system temp folder.
    assert name.startswith("sourceledger-example." if user == "spooled" else ".")
    if os.name == "posix":
        # Only the stdin spool, in a shared temp folder, is private whatever the source's terms.
        assert mode == (0o600 if user == "spooled" else 0o666 & ~umask)


@pytest.mark.skipif(os.name != "posix", reason="Windows has no group or other permission bits")
@pytest.mark.parametrize("output", ["csv", "parquet", "file"])
@pytest.mark.parametrize("redistribute", ["true", "false"])
@pytest.mark.usefixtures("upstream")
def test_written_files_follow_the_umask_except_restricted_bytes(redistribute: str, output: str, umask: int) -> None:
    """Colleagues sharing a project folder can read its outputs; bytes that may not be passed on stay private.

    The raw file and the processed copy or table of a restricted source hold its bytes; sidecars and
    datapackage.json hold only metadata.
    """
    manifest = Path("sources.toml")
    terms = f"redistribute = {redistribute}" + ('\nformat = "file"' if output == "file" else "")
    text = manifest.read_text(encoding="utf-8").replace("redistribute = true", terms)
    if output == "parquet":
        text = f'output_format = "parquet"\n{text}'
    manifest.write_text(text, encoding="utf-8")
    assert main(["fetch"]) == 0
    assert main(["build"]) == 0
    shared = 0o666 & ~umask
    modes = {path.as_posix(): path.stat().st_mode & 0o777 for path in Path("data").rglob("*") if path.is_file()}
    restricted = shared if redistribute == "true" else 0o600
    built = "data/processed/example." + ("parquet" if output == "parquet" else "csv")
    assert (modes.pop(RAW.as_posix()), modes.pop(built)) == (restricted, restricted)
    modes.pop("data/raw/.lock")
    assert modes == dict.fromkeys(modes, shared)
    assert {"data/processed/datapackage.json", "data/raw/example.csv.fetch.json"} <= modes.keys()


@pytest.mark.skipif(os.name != "posix", reason="Windows has no group or other permission bits")
@pytest.mark.usefixtures("upstream", "umask")
def test_a_source_made_restricted_gets_a_private_raw_file_on_a_304(monkeypatch: pytest.MonkeyPatch) -> None:
    """The raw file written while the source was open is made private, though the server sends nothing new."""
    _serve(monkeypatch, _Response(FIXTURE.encode(), ETag='"a"'), _http_error(304))
    assert main(["fetch"]) == 0
    assert RAW.stat().st_mode & 0o777 == 0o644
    manifest = Path("sources.toml")
    text = manifest.read_text(encoding="utf-8")
    manifest.write_text(text.replace("redistribute = true", "redistribute = false"), encoding="utf-8")
    assert main(["fetch"]) == 0
    assert RAW.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("user", ["replacing", "take_in", "spooled", "download"])
def test_a_temp_name_taken_by_another_file_is_left_alone(
    user: str, upstream: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A clash on the random temp name refuses to write and keeps the file that was there first."""
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(work))
    real_open = os.open

    def taken(path: Path, *args: int) -> int:
        if Path(path).suffix in {".part", ".stdin"}:
            Path(path).write_bytes(b"not ours")
        return real_open(path, *args)

    monkeypatch.setattr(os, "open", taken)
    with pytest.raises(FileExistsError):
        _temp_users(work, upstream)[user]()
    assert [p.read_bytes() for p in work.iterdir() if p.suffix in {".part", ".stdin"}] == [b"not ours"]


@pytest.mark.parametrize("user", ["replacing", "take_in", "spooled", "download"])
def test_a_file_exists_error_inside_the_block_still_removes_the_temp_file(
    user: str, upstream: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the clash on the temp name is kept: the same error from the work on the open file is cleaned up."""
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(work))

    def clash(*_args: object) -> object:
        raise FileExistsError

    monkeypatch.setattr(ledger, "_copy", clash)
    monkeypatch.setattr(fetcher, "_copy", clash)

    def run() -> None:
        if user == "replacing":
            with ledger._replacing(work / "out.bin"):  # noqa: SLF001
                clash()
        elif user == "spooled":
            with ledger._spooled(_source(), io.BytesIO(b"x")):  # noqa: SLF001
                pass
        else:
            _temp_users(work, upstream)[user]()

    with pytest.raises(FileExistsError):
        run()
    assert list(work.iterdir()) == []


def test_create_closes_the_descriptor_when_fdopen_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A failure between os.open and the file object must not leak the descriptor."""
    opened: list[int] = []
    closed: list[int] = []
    real_open, real_close = os.open, os.close

    def spy_open(path: Path, *args: int) -> int:
        opened.append(real_open(path, *args))
        return opened[-1]

    def spy_close(fd: int) -> None:
        closed.append(fd)
        real_close(fd)

    def failing(*_args: object, **_kwargs: object) -> object:
        raise MemoryError

    monkeypatch.setattr(os, "open", spy_open)
    monkeypatch.setattr(os, "close", spy_close)
    monkeypatch.setattr(os, "fdopen", failing)
    with pytest.raises(MemoryError):
        ledger._create(tmp_path / "x", 0o600)  # noqa: SLF001
    assert closed == opened
    assert len(opened) == 1


@pytest.mark.parametrize(
    ("tail", "kept"),
    [
        (b"\r", b"\r"),  # a whole record ended by a CR: the new line follows it directly
        (b"\rnot json\r", b"\r"),  # a piece the reader skips is dropped, and only that piece
        (b'\r{"source_id": "cut\xff', b"\r"),  # cut off inside a character that is not UTF-8
    ],
)
def test_an_append_drops_only_the_last_piece_the_reader_would_skip(tmp_path: Path, tail: bytes, kept: bytes) -> None:
    """The writer splits the log's end as the reader does, so it never removes a record the reader sees."""
    log = tmp_path / "fetches.jsonl"
    first = _record("a", "1").encode()
    log.write_bytes(first + tail)
    added = ledger.FetchRecord(source_id="b", url="u", retrieved_at="t", sha256="2" * 64, bytes=1, vintage="")
    ledger._append(log, added)  # noqa: SLF001
    assert log.read_bytes() == first + kept + json.dumps(ledger.log_fields(added)).encode() + b"\n"
    assert set(ledger._last_records(log)) == {"a", "b"}  # noqa: SLF001


def _request(digit: str, file: str) -> dict[str, object]:
    """A logged record of source `wdi` for `file`, whose SHA-256 is `digit` 64 times."""
    return {
        "source_id": "wdi",
        "url": "u",
        "retrieved_at": "t",
        "sha256": digit * 64,
        "bytes": 1,
        **dict.fromkeys(("vintage", "last_modified", "etag", "final_url", "archive_url"), ""),
        "env_headers": [],
        "parameters": {"file": file},
    }


_A1, _B2 = _request("1", "a.json"), _request("2", "b.json")


@pytest.mark.parametrize(
    ("earlier", "later", "expected"),
    [
        pytest.param(
            [_A1, _B2], [_A1, _B2, _request("3", "a.json"), _B2], [("changed", "a.json", "1", "3")], id="changed-first"
        ),
        pytest.param(
            [_A1, _B2], [_A1, _B2, _B2, _request("3", "a.json")], [("changed", "a.json", "1", "3")], id="changed-last"
        ),
        pytest.param([_A1, _B2], [_A1, _B2, _B2, _A1], [], id="reorder-only"),
        pytest.param([_A1], [_A1, _request("4", "c.json")], [("added", "c.json", None, "4")], id="added"),
        pytest.param([_A1, _B2], [_A1], [("removed", "b.json", "2", None)], id="removed"),
        # A request with new parameters, such as a new date, is appended; the earlier one stays in the log.
        pytest.param(
            [_request("4", "a.json")],
            [_request("4", "a.json"), _request("4", "a2.json")],
            [("added", "a2.json", None, "4")],
            id="new-parameters-same-bytes",
        ),
        pytest.param([_A1], [_A1, _request("4", "a2.json")], [("added", "a2.json", None, "4")], id="new-parameters"),
        pytest.param(
            [_A1, _B2],
            [_request("4", "c.json"), _request("3", "a.json")],
            [("added", "c.json", None, "4"), ("changed", "a.json", "1", "3"), ("removed", "b.json", "2", None)],
            id="all-three",
        ),
    ],
)
def test_revisions_compare_each_request_of_a_source(
    tmp_path: Path,
    earlier: list[dict[str, object]],
    later: list[dict[str, object]],
    expected: list[tuple[str, str, str | None, str | None]],
) -> None:
    """Records pair by source id and parameters, so log order neither hides nor invents a revision."""
    before, log = tmp_path / "before.jsonl", tmp_path / "log.jsonl"
    for path, records in ((before, earlier), (log, later)):
        path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8", newline="")
    got = ledger.revision_records(before, log=log)
    want = []
    for status, file, old, new in expected:
        entry: dict[str, object] = {"source_id": "wdi", "parameters": {"file": file}, "status": status}
        if old is not None:
            entry["before_sha256"] = old * 64
        if new is not None:
            entry["after"] = _request(new, file)
        want.append(entry)
    assert got == want
    jsonschema.Draft202012Validator(REPORT_SCHEMA).validate(
        {"schema_version": 1, "stage": "revisions", "errors": [], "revisions": got}
    )
    lines = ledger.revisions(before, log=log)
    assert [line.split(":")[0] for line in lines] == [f"- {s} `wdi` (file={f})" for s, f, _, _ in expected]
    shown = {
        "changed": "111111111111 -> 333333333333, 1 bytes",
        "added": "444444444444, 1 bytes",
        "removed": "was 222222222222",
    }
    assert all(shown[s] in line for line, (s, *_) in zip(lines, expected, strict=True))
    assert all(line.endswith(shown["removed"]) for line in lines if line.startswith("- removed"))


@pytest.mark.parametrize(
    ("earlier", "later", "shown"),
    [
        ({"file": "a.json", "v": "1"}, {"v": "1", "file": "a.json"}, " (file=a.json, v=1)"),
        (None, {}, ""),
        ({}, None, ""),
    ],
    ids=["key-order", "absent-then-empty", "empty-then-absent"],
)
def test_revisions_pair_requests_by_parameter_values_not_their_spelling(
    tmp_path: Path, earlier: dict[str, str] | None, later: dict[str, str] | None, shown: str
) -> None:
    """A hand-edited log, or another tool's, can order parameters otherwise or leave out an empty set."""
    before, log = tmp_path / "before.jsonl", tmp_path / "log.jsonl"
    for path, digit, parameters in ((before, "1", earlier), (log, "3", later)):
        record = {k: v for k, v in _request(digit, "").items() if k != "parameters"}
        if parameters is not None:
            record["parameters"] = parameters
        path.write_text(json.dumps(record) + "\n", encoding="utf-8", newline="")
    (line,) = ledger.revisions(before, log=log)
    assert line.startswith(f"- changed `wdi`{shown}: 111111111111 -> 333333333333, ")


@pytest.mark.parametrize(
    ("parameters", "shown"),
    [
        ({"a": "1, b=2"}, '(a="1, b=2")'),
        ({"a": "1", "b": "2"}, "(a=1, b=2)"),
        ({"y": "2", "x": "1"}, "(x=1, y=2)"),
        ({"a": ""}, '(a="")'),
        ({"a": "f(x)"}, '(a="f(x)")'),
        ({"a": "x)"}, '(a="x)")'),
        ({"a": "b=c"}, '(a="b=c")'),
        ({"a": "XLSX y.json"}, "(a=XLSX y.json)"),
    ],
)
def test_a_revision_line_shows_parameters_sorted_and_quotes_ambiguous_values(
    parameters: dict[str, str], shown: str
) -> None:
    """Two requests never print the same line, and the same request prints the same line in either log."""
    entry = {"source_id": "wdi", "parameters": parameters, "status": "removed", "before_sha256": "1" * 64}
    assert ledger._revision_line(entry) == f"- removed `wdi` {shown}: was 111111111111"  # noqa: SLF001


def test_revisions_refuses_a_damaged_line_that_other_readers_replace(tmp_path: Path) -> None:
    """A line whose parameters are not strings is a request of its own, so no later line hides the damage."""
    before, log = tmp_path / "before.jsonl", tmp_path / "log.jsonl"
    for path, records in ((before, [_A1]), (log, [{**_A1, "parameters": {"y": 5}}, _A1])):
        path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8", newline="")
    assert set(ledger._last_records(log)) == {"wdi"}  # noqa: SLF001
    with pytest.raises(ValueError, match=r"log\.jsonl:1 is not a fetch record$"):
        ledger.revision_records(before, log=log)


@pytest.mark.parametrize(
    ("status", "drop"),
    [("added", "after"), ("changed", "after"), ("changed", "before_sha256"), ("removed", "before_sha256")],
)
def test_the_schema_refuses_a_revision_without_what_its_status_needs(status: str, drop: str) -> None:
    """Added entries carry `after`, removed ones `before_sha256`, and changed ones both; none carries the other."""
    full = {"source_id": "wdi", "parameters": {}, "status": status, "before_sha256": "1" * 64, "after": _A1}
    validator = jsonschema.Draft202012Validator(REPORT_SCHEMA)
    report = {"schema_version": 1, "stage": "revisions", "errors": []}
    assert not validator.is_valid({**report, "revisions": [{k: v for k, v in full.items() if k != drop}]})
    if status != "changed":
        assert not validator.is_valid({**report, "revisions": [full]})
