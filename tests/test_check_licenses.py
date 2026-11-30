"""The licence check reads the installed metadata before using a fallback."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_licenses.py"


@pytest.mark.parametrize(
    ("version", "license_metadata", "expression", "exit_code"),
    [
        ("1.1.1", "", "Apache-2.0", 0),
        ("1.1.1", "License-Expression: GPL-3.0-only\n", "GPL-3.0-only", 1),
        ("1.1.1", "License: GPL-3.0-only\n", "GPL-3.0-only", 1),
        ("1.1.2", "License-Expression: GPL-3.0-only\n", "GPL-3.0-only", 1),
        ("1.1.2", "", "UNKNOWN", 1),
    ],
)
def test_mlcroissant_license_fallback(
    tmp_path: Path, version: str, license_metadata: str, expression: str, exit_code: int
) -> None:
    dist_info = tmp_path / f"mlcroissant-{version}.dist-info"
    dist_info.mkdir()
    (dist_info / "METADATA").write_text(
        f"Metadata-Version: 2.4\nName: mlcroissant\nVersion: {version}\n{license_metadata}", encoding="utf-8"
    )

    run = subprocess.run(  # noqa: S603  # runs the local checker with controlled metadata
        [sys.executable, "-S", str(SCRIPT)],
        cwd=SCRIPT.parents[1],
        env={**os.environ, "PYTHONPATH": str(tmp_path)},
        check=False,
        capture_output=True,
        encoding="utf-8",
    )
    assert run.returncode == exit_code
    assert run.stdout.rstrip().endswith(f"mlcroissant=={version}: {expression}")
