"""Check the hosted pilot's partition, baseline, verdict changes and timing."""

import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / ".github" / "scripts" / "compare-mutation-pilot.py"
FIRST = "sample.x_one__mutmut_1"
SECOND = "sample.x_two__mutmut_1"


def run_pilot(tmp_path: Path, mode: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603  # fixed interpreter and script in this checkout
        [sys.executable, str(SCRIPT), mode], cwd=tmp_path, capture_output=True, text=True, check=False
    )


def write_results(path: Path, results: dict[str, str], *, duplicate: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = "".join(f"    {name}: {status}\n" for name, status in results.items())
    if duplicate:
        rows += f"    {FIRST}: killed\n"
    path.write_text(rows, encoding="utf-8")


def artifact(tmp_path: Path, part: str) -> Path:
    attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "1")
    return tmp_path / "mutation-pilot" / f"mutation-pilot-{attempt}-{part}" / "results.txt"


@pytest.fixture
def baseline(tmp_path: Path) -> None:
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "mutation-baseline.txt").write_text(f"{SECOND}  equivalent\n", encoding="utf-8")


@pytest.mark.usefixtures("baseline")
@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ("none", "Two shards: 1 survivors."),
        ("missing", f"{FIRST}: checked by 0 shards"),
        ("overlap", f"{FIRST}: checked by 2 shards"),
        ("different roster", "must enumerate the same mutant IDs"),
        ("bad status", "invalid or incomplete mutation result"),
        ("duplicate", f"duplicate mutant {FIRST}"),
        ("baseline drift", f"Unexpected survivors: {FIRST}"),
    ],
)
def test_sharded_verdict(tmp_path: Path, change: str, expected: str) -> None:
    first = {FIRST: "timeout", SECOND: "not checked"}
    second = {FIRST: "not checked", SECOND: "no tests"}
    first.update(
        {
            "missing": {FIRST: "not checked"},
            "bad status": {FIRST: "suspicious"},
            "baseline drift": {FIRST: "survived"},
        }.get(change, {})
    )
    second.update({"overlap": {FIRST: "killed"}, "baseline drift": {SECOND: "killed"}}.get(change, {}))
    if change == "different roster":
        second.pop(FIRST)
    write_results(artifact(tmp_path, "shard-1"), first, duplicate=change == "duplicate")
    write_results(artifact(tmp_path, "shard-2"), second)

    result = run_pilot(tmp_path, "shards")
    assert result.returncode == (0 if change == "none" else 1)
    assert expected in result.stdout + result.stderr
    if change == "none":
        assert (tmp_path / "mutation-result" / "results.txt").read_text(encoding="utf-8") == (
            f"{FIRST}: timeout\n{SECOND}: no tests\n"
        )
    if change == "baseline drift":
        assert f"Baseline entries no longer surviving: {SECOND}" in result.stdout


@pytest.mark.usefixtures("baseline")
@pytest.mark.parametrize("status", ["killed", "not checked"])
def test_control_checks_entire_roster(tmp_path: Path, status: str) -> None:
    write_results(tmp_path / "mutation-result" / "results.txt", {FIRST: status, SECOND: "no tests"})
    result = run_pilot(tmp_path, "control")
    assert result.returncode == (0 if status == "killed" else 1)
    if status == "not checked":
        assert f"Single runner did not check {FIRST}" in result.stderr


def write_jobs(tmp_path: Path, intervals: dict[str, tuple[int, int]]) -> None:
    origin = datetime(2026, 11, 30, tzinfo=UTC)
    jobs = [
        {
            "name": f"mutation pilot: {name}",
            "conclusion": "success",
            "started_at": (origin + timedelta(seconds=start)).isoformat(),
            "completed_at": (origin + timedelta(seconds=end)).isoformat(),
        }
        for name, (start, end) in intervals.items()
    ]
    (tmp_path / "mutation-pilot" / "jobs.json").write_text(json.dumps(jobs), encoding="utf-8")


@pytest.mark.parametrize(("before", "after"), [("killed", "timeout"), ("timeout", "killed")])
def test_comparison_includes_verdict_job_and_timeout_direction(tmp_path: Path, before: str, after: str) -> None:
    write_results(artifact(tmp_path, "control"), {FIRST: before, SECOND: "no tests"})
    write_results(artifact(tmp_path, "combined"), {FIRST: after, SECOND: "no tests"})
    write_jobs(tmp_path, {"control": (0, 120), "shard-1": (10, 70), "shard-2": (15, 75), "sharded verdict": (95, 115)})

    result = run_pilot(tmp_path, "compare")
    assert result.returncode == 0, result.stderr
    assert "Single runner: 2.0 min elapsed and runner min." in result.stdout
    assert "Two shards through verdict: 1.8 min elapsed, 2.3 combined runner min." in result.stdout
    assert (
        f"Timeouts: {int(before == 'timeout')} on one runner, {int(after == 'timeout')} across two shards."
        in result.stdout
    )
    assert f"{before} → {after}: 1" in result.stdout


def test_comparison_rejects_different_rosters(tmp_path: Path) -> None:
    write_results(artifact(tmp_path, "control"), {FIRST: "killed"})
    write_results(artifact(tmp_path, "combined"), {SECOND: "killed"})
    result = run_pilot(tmp_path, "compare")
    assert result.returncode == 1
    assert "the control and shards must enumerate the same mutant IDs" in result.stderr


@pytest.mark.parametrize(
    ("part", "interval", "expected"),
    [
        ("control", (120, 0), "job end precedes its start"),
        ("sharded verdict", (70, 95), "verdict began before both shards ended"),
        ("shard-1", None, "Run all pilot jobs in one attempt."),
    ],
)
def test_comparison_rejects_inconsistent_timings(
    tmp_path: Path, part: str, interval: tuple[int, int] | None, expected: str
) -> None:
    for name in ("control", "combined"):
        write_results(artifact(tmp_path, name), {FIRST: "killed"})
    intervals = {"control": (0, 120), "shard-1": (10, 70), "shard-2": (15, 75), "sharded verdict": (95, 115)}
    if interval is None:
        del intervals[part]
    else:
        intervals[part] = interval
    write_jobs(tmp_path, intervals)
    result = run_pilot(tmp_path, "compare")
    assert result.returncode == 1
    assert expected in result.stderr
