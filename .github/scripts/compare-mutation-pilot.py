"""Compare one complete mutation run with the union of two shards."""

# ruff: noqa: INP001, T201

import json
import os
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

UNCHECKED = "not checked"
TIMEOUT = "timeout"
SUCCESS = "success"
MISSED = {"survived", "no tests"}
COMPLETE = MISSED | {"killed", TIMEOUT, "caught by type check"}
PILOT = Path("mutation-pilot")
RESULTS = Path("mutation-result/results.txt")
SHARD_JOBS = ("shard-1", "shard-2", "sharded verdict")


def read_results(path: Path) -> dict[str, str]:
    """Read all mutant IDs, including those outside the shard."""
    results: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        name, _, status = line.strip().partition(": ")
        if not name or status not in COMPLETE | {UNCHECKED}:
            msg = f"{path}: invalid or incomplete mutation result {line.strip()!r}"
            raise ValueError(msg)
        if name in results:
            msg = f"{path}: duplicate mutant {name}"
            raise ValueError(msg)
        results[name] = status
    if not results:
        msg = f"{path}: no mutation results"
        raise ValueError(msg)
    return results


def combine(first: dict[str, str], second: dict[str, str]) -> dict[str, str]:
    """Require an identical roster and exactly one completed shard per mutant."""
    if first.keys() != second.keys():
        msg = "both shards must enumerate the same mutant IDs"
        raise ValueError(msg)
    combined = {}
    for name, status in first.items():
        checked = [result for result in (status, second[name]) if result != UNCHECKED]
        if len(checked) != 1:
            msg = f"{name}: checked by {len(checked)} shards, expected exactly one"
            raise ValueError(msg)
        combined[name] = checked[0]
    return combined


def artifact(part: str) -> Path:
    """Read result artifacts from the current GitHub workflow attempt."""
    attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "1")
    return PILOT / f"mutation-pilot-{attempt}-{part}" / "results.txt"


def check_baseline(label: str, results: dict[str, str]) -> bool:
    """Report both additions to and removals from the survivor baseline."""
    if unchecked := [name for name, status in results.items() if status == UNCHECKED]:
        msg = f"{label} did not check {unchecked[0]}"
        raise ValueError(msg)
    baseline = {
        fields[0]
        for line in Path("tests/mutation-baseline.txt").read_text(encoding="utf-8").splitlines()
        if (fields := line.split()) and not fields[0].startswith("#")
    }
    survivors = {name for name, status in results.items() if status in MISSED}
    unexpected, obsolete = survivors - baseline, baseline - survivors
    print(f"{label}: {len(survivors)} survivors.")
    for title, names in (("Unexpected survivors", unexpected), ("Baseline entries no longer surviving", obsolete)):
        print(f"{title}: {', '.join(sorted(names)) or 'none'}")
    return not (unexpected or obsolete)


def job_times() -> None:
    """Report elapsed time and runner minutes through the independent verdicts."""
    jobs = {job["name"]: job for job in json.loads((PILOT / "jobs.json").read_text(encoding="utf-8"))}
    intervals = {}
    for part in ("control", *SHARD_JOBS):
        name = f"mutation pilot: {part}"
        if name not in jobs or jobs[name]["conclusion"] != SUCCESS:
            msg = f"Missing successful job {name!r}. Run all pilot jobs in one attempt."
            raise ValueError(msg)
        start = datetime.fromisoformat(jobs[name]["started_at"])
        end = datetime.fromisoformat(jobs[name]["completed_at"])
        if end < start:
            msg = f"{name}: job end precedes its start"
            raise ValueError(msg)
        intervals[part] = start, end

    control_start, control_end = intervals["control"]
    first_start = min(intervals[part][0] for part in SHARD_JOBS)
    verdict_start, verdict_end = intervals["sharded verdict"]
    if any(intervals[part][1] > verdict_start for part in SHARD_JOBS[:-1]):
        msg = "the sharded verdict began before both shards ended"
        raise ValueError(msg)
    control_minutes = (control_end - control_start).total_seconds() / 60
    elapsed = (verdict_end - first_start).total_seconds() / 60
    runner_minutes = sum((intervals[part][1] - intervals[part][0]).total_seconds() for part in SHARD_JOBS) / 60
    print(f"Single runner: {control_minutes:.1f} min elapsed and runner min.")
    print(f"Two shards through verdict: {elapsed:.1f} min elapsed, {runner_minutes:.1f} combined runner min.")


def compare() -> None:
    """Compare successful verdict artifacts and their job runtimes."""
    control, combined = (read_results(artifact(part)) for part in ("control", "combined"))
    if control.keys() != combined.keys():
        msg = "the control and shards must enumerate the same mutant IDs"
        raise ValueError(msg)
    job_times()
    changes = Counter((control[name], result) for name, result in combined.items() if control[name] != result)
    print(f"Compared {len(control):,} mutants. Individual verdict differences: {changes.total()}.")
    print(
        f"Timeouts: {list(control.values()).count('timeout')} on one runner, "
        f"{list(combined.values()).count('timeout')} across two shards."
    )
    for (before, after), count in sorted(changes.items()):
        print(f"- {before} → {after}: {count}")
    if any(TIMEOUT in change for change in changes):
        print("Timeout verdicts changed. Repeat the comparison before deciding on runner count.")


def main() -> int:
    """Check each arm independently, then compare successful arms."""
    match sys.argv[1:]:
        case ["control"]:
            return int(not check_baseline("Single runner", read_results(RESULTS)))
        case ["shards"]:
            combined = combine(*(read_results(artifact(part)) for part in ("shard-1", "shard-2")))
            if not check_baseline("Two shards", combined):
                return 1
            RESULTS.parent.mkdir()
            RESULTS.write_text("".join(f"{name}: {result}\n" for name, result in combined.items()), encoding="utf-8")
        case ["compare"]:
            compare()
        case _:
            msg = "expected control, shards or compare"
            raise ValueError(msg)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError) as error:
        raise SystemExit(str(error)) from error
