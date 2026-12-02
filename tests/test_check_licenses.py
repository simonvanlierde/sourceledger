"""The licence check reads the installed metadata before using a fallback."""

import runpy
import subprocess
import sys
import sysconfig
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


@pytest.mark.parametrize("foreign_license", ["MIT", "GPL-3.0-only"])
def test_scans_every_platform_and_returns_the_licence_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], foreign_license: str
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", [str(SCRIPT)])
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "sourceledger"\n', encoding="utf-8")
    native = tmp_path / "native"
    targets = {"linux": "linux", "darwin": "macos", "win32": "windows"}
    other_platforms = set(targets.values()) - {targets.get(sys.platform, "")}

    def write_metadata(path: Path, name: str, expression: str) -> None:
        dist_info = path / f"{name}-1.0.dist-info"
        dist_info.mkdir(parents=True)
        (dist_info / "METADATA").write_text(
            f"Name: {name}\nVersion: 1.0\nLicense-Expression: {expression}\n", encoding="utf-8"
        )

    write_metadata(native, "native-wheel", "MIT")
    distributions = metadata.distributions
    monkeypatch.setattr(
        metadata, "distributions", lambda *, path: distributions(path=[str(native)] if path is sys.path else path)
    )

    def install(args: list[str], *, check: bool, env: dict[str, str]) -> None:
        assert check is True
        assert "--locked" in args
        platform = args[args.index("--python-platform") + 1]
        prefix = env["UV_PROJECT_ENVIRONMENT"]
        site_packages = sysconfig.get_path("purelib", "venv", vars={"base": prefix, "platbase": prefix})
        write_metadata(Path(site_packages), f"{platform}-wheel", foreign_license)

    monkeypatch.setattr(subprocess, "run", install)
    assert runpy.run_path(str(SCRIPT))["main"]() == int(foreign_license != "MIT")

    output = capsys.readouterr().out
    assert "ok  native-wheel==1.0: MIT" in output
    verdict = "ok" if foreign_license == "MIT" else "NOT ALLOWED"
    for platform in other_platforms:
        assert f"{verdict}  {platform}-wheel==1.0: {foreign_license}" in output
