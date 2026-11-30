"""The hosted pilot compares an exhaustive partition and applies the full baseline."""

import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / ".github" / "scripts" / "compare-mutation-pilot.py"
FIRST = "sample.x_one__mutmut_1"
SECOND = "sample.x_two__mutmut_1"


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ("none", "Compared 2 mutants. Individual verdict differences: 1."),
        ("missing", f"{FIRST}: checked by 0 shards"),
        ("overlap", f"{FIRST}: checked by 2 shards"),
        ("different roster", "must enumerate the same mutant IDs"),
        ("control unchecked", f"control did not check {FIRST}"),
        ("bad status", "invalid or incomplete mutation result"),
        ("duplicate", f"duplicate mutant {FIRST}"),
        ("baseline drift", f"Unexpected survivors: {FIRST}"),
    ],
)
def test_mutation_pilot(tmp_path: Path, change: str, expected: str) -> None:
    control = {FIRST: "killed", SECOND: "no tests"}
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
    elif change == "control unchecked":
        control[FIRST] = "not checked"

    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "mutation-baseline.txt").write_text(f"{SECOND}  equivalent\n", encoding="utf-8")
    for part, results, timing in (
        ("control", control, "0 120"),
        ("shard-1", first, "10 70"),
        ("shard-2", second, "15 75"),
    ):
        folder = tmp_path / "mutation-pilot" / f"mutation-pilot-{part}"
        folder.mkdir(parents=True)
        rows = "".join(f"    {name}: {status}\n" for name, status in results.items())
        if part == "shard-1" and change == "duplicate":
            rows += f"    {FIRST}: killed\n"
        (folder / "results.txt").write_text(rows, encoding="utf-8")
        (folder / "timing.txt").write_text(timing, encoding="utf-8")

    result = subprocess.run(  # noqa: S603  # fixed interpreter and script in this checkout
        [sys.executable, str(SCRIPT)], cwd=tmp_path, capture_output=True, text=True, check=False
    )
    assert result.returncode == (0 if change == "none" else 1)
    assert expected in result.stdout + result.stderr
    if change == "none":
        assert "Two shards: 1.1 min elapsed, 2.0 combined runner min." in result.stdout
    if change == "baseline drift":
        assert f"Baseline entries no longer surviving: {SECOND}" in result.stdout
