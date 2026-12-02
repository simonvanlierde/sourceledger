"""The licence check reads the installed metadata before using a fallback."""

import runpy
from importlib import metadata
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_licenses.py"


@pytest.mark.parametrize(
    ("version", "license_metadata", "expression", "allowed"),
    [
        ("1.1.1", "", "Apache-2.0", True),
        ("1.1.1", "License-Expression: GPL-3.0-only\n", "GPL-3.0-only", False),
        ("1.1.1", "License: GPL-3.0-only\n", "GPL-3.0-only", False),
        ("1.1.2", "License-Expression: GPL-3.0-only\n", "GPL-3.0-only", False),
        ("1.1.2", "", "UNKNOWN", False),
    ],
)
def test_mlcroissant_license_fallback(
    tmp_path: Path, version: str, license_metadata: str, expression: str, *, allowed: bool
) -> None:
    dist_info = tmp_path / f"mlcroissant-{version}.dist-info"
    dist_info.mkdir()
    (dist_info / "METADATA").write_text(
        f"Metadata-Version: 2.4\nName: mlcroissant\nVersion: {version}\n{license_metadata}", encoding="utf-8"
    )

    check = runpy.run_path(str(SCRIPT))
    (dist,) = metadata.distributions(path=[str(tmp_path)])
    actual = check["license_of"](dist)
    assert actual == expression
    assert check["allowed"](actual) is allowed
