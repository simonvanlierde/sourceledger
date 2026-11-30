"""Compare one complete mutation run with the union of two shards."""

# ruff: noqa: INP001, T201

from pathlib import Path

UNCHECKED = "not checked"
MISSED = {"survived", "no tests"}
COMPLETE = MISSED | {"killed", "timeout", "caught by type check"}
PARTS = ("control", "shard-1", "shard-2")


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


def combine(control: dict[str, str], first: dict[str, str], second: dict[str, str]) -> dict[str, str]:
    """Require an identical roster and exactly one completed shard per mutant."""
    if control.keys() != first.keys() or control.keys() != second.keys():
        msg = "the control and both shards must enumerate the same mutant IDs"
        raise ValueError(msg)
    combined = {}
    for name, status in control.items():
        if status == UNCHECKED:
            msg = f"control did not check {name}"
            raise ValueError(msg)
        checked = [result for result in (first[name], second[name]) if result != UNCHECKED]
        if len(checked) != 1:
            msg = f"{name}: checked by {len(checked)} shards, expected exactly one"
            raise ValueError(msg)
        combined[name] = checked[0]
    return combined


def check_baseline(label: str, results: dict[str, str], baseline: set[str]) -> bool:
    """Report both additions to and removals from the survivor baseline."""
    survivors = {name for name, status in results.items() if status in MISSED}
    unexpected, obsolete = survivors - baseline, baseline - survivors
    print(f"{label}: {len(survivors)} survivors.")
    for title, names in (("Unexpected survivors", unexpected), ("Baseline entries no longer surviving", obsolete)):
        print(f"{title}: {', '.join(sorted(names)) or 'none'}")
    return not (unexpected or obsolete)


def main() -> int:
    """Compare the downloaded artifacts and report the outcome to CI."""
    root = Path("mutation-pilot")
    paths = [root / f"mutation-pilot-{part}" for part in PARTS]
    control, first, second = (read_results(path / "results.txt") for path in paths)
    combined = combine(control, first, second)
    baseline = {
        fields[0]
        for line in Path("tests/mutation-baseline.txt").read_text(encoding="utf-8").splitlines()
        if (fields := line.split()) and not fields[0].startswith("#")
    }
    control_green = check_baseline("Single runner", control, baseline)
    shards_green = check_baseline("Two shards", combined, baseline)
    differences = sum(control[name] != result for name, result in combined.items())
    (start, end), (first_start, first_end), (second_start, second_end) = (
        tuple(map(int, (path / "timing.txt").read_text(encoding="utf-8").split())) for path in paths
    )
    elapsed = max(first_end, second_end) - min(first_start, second_start)
    runner_time = first_end - first_start + second_end - second_start
    print(f"\nCompared {len(control):,} mutants. Individual verdict differences: {differences}.")
    print(f"Single runner: {(end - start) / 60:.1f} min.")
    print(f"Two shards: {elapsed / 60:.1f} min elapsed, {runner_time / 60:.1f} combined runner min.")
    return int(not (control_green and shards_green))


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError) as error:
        raise SystemExit(str(error)) from error
