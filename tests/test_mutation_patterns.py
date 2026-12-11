"""just/mutation_patterns.py: which mutmut patterns a diff or a shard selects."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

# just/ sits at the repository root, which is above a nested package; mutmut's copy has it only
# for a package at the root, and the test then skips.
SCRIPT = Path(__file__).resolve().parents[1] / "just" / "mutation_patterns.py"

MODULE = """\
# File comment
def plain(a):
    return a + 1


def stub():
    pass


@property
def decorated():
    return 2


def below():
    return 3


class Duck:
    def quack(self):
        return "quack" * 2
"""

pytestmark = pytest.mark.skipif(shutil.which("git") is None or not SCRIPT.exists(), reason="needs git and the script")


def _git(repo: Path, *args: str) -> None:
    git = ["git", "-c", "user.name=Ada", "-c", "user.email=ada@example.org", *args]
    subprocess.run(git, cwd=repo, check=True)  # noqa: S603  # fixed arguments, git from PATH


def _repo(root: Path, config: str = "", module: str = "mod.py") -> Path:
    """A git repo with one committed module under src/pkg/, and ``config`` added to [tool.mutmut]."""
    (root / "pyproject.toml").write_text(f'[tool.mutmut]\nsource_paths = ["src"]\n{config}', encoding="utf-8")
    (root / "src" / "pkg").mkdir(parents=True)
    (root / "src" / "pkg" / module).write_text(MODULE, encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "base", "--no-verify")
    return root


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A git repo with one committed module under src/, mutated as pkg.mod."""
    return _repo(tmp_path)


def _run(repo: Path, *args: str) -> list[str]:
    run = subprocess.run(  # noqa: S603  # fixed arguments
        [sys.executable, str(SCRIPT), *args],
        cwd=repo,
        check=True,
        capture_output=True,
        encoding="utf-8",
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    return run.stdout.split()


def _patterns(repo: Path, edit: str, new: str, module: str = "mod.py") -> list[str]:
    mod = repo / "src" / "pkg" / module
    text = mod.read_text(encoding="utf-8")
    assert edit in text
    mod.write_text(text.replace(edit, new), encoding="utf-8")
    return _run(repo, "--since", "HEAD")


def test_a_changed_function_selects_its_mutants(repo: Path) -> None:
    assert _patterns(repo, "a + 1", "a + 2") == ["pkg.mod.x_plain__mutmut_*"]


def test_a_changed_method_selects_its_mutants(repo: Path) -> None:
    assert _patterns(repo, '"quack" * 2', '"quack" * 3') == ["pkg.mod.xǁDuckǁquack__mutmut_*"]


def test_a_function_without_mutants_selects_nothing(repo: Path) -> None:
    # Given only such a pattern, mutmut run stops with "nothing matches".
    assert _patterns(repo, "    pass\n", "    ...\n") == []
    assert _patterns(repo, "return 2", "return 4") == []


def test_deleting_a_decorator_selects_the_function_below(repo: Path) -> None:
    assert _patterns(repo, "@property\n", "") == ["pkg.mod.x_decorated__mutmut_*"]


def test_deleting_a_file_comment_selects_nothing(repo: Path) -> None:
    assert _patterns(repo, "# File comment\n", "") == []


@pytest.mark.parametrize(
    "config",
    ['do_not_mutate = ["src/pkg/mod.py"]\n', 'do_not_mutate = ["*/mod.py"]\n', 'only_mutate = ["src/pkg/other*"]\n'],
)
def test_a_module_mutmut_leaves_out_selects_nothing(tmp_path: Path, config: str) -> None:
    assert _patterns(_repo(tmp_path, config), "a + 1", "a + 2") == []


def test_a_non_ascii_module_path_is_selected(tmp_path: Path) -> None:
    # Without -z, git prints this path quoted and octal-escaped, which names no file.
    assert _patterns(_repo(tmp_path, module="möd.py"), "a + 1", "a + 2", "möd.py") == ["pkg.möd.x_plain__mutmut_*"]


@pytest.mark.skipif(sys.platform in {"darwin", "win32"}, reason="APFS and NTFS refuse file names that are not UTF-8")
def test_a_file_name_that_is_not_utf8_is_skipped(repo: Path) -> None:
    (repo / "src" / "pkg" / os.fsdecode(b"m\xff.py")).write_text(MODULE, encoding="utf-8")
    assert _patterns(repo, "a + 1", "a + 2") == ["pkg.mod.x_plain__mutmut_*"]


def test_the_shards_cover_every_function_once(repo: Path) -> None:
    """Without --since every function with mutants is selected, and N shards split them without overlap."""
    every = _run(repo)
    assert sorted(every) == ["pkg.mod.x_below__mutmut_*", "pkg.mod.x_plain__mutmut_*", "pkg.mod.xǁDuckǁquack__mutmut_*"]
    shards = [_run(repo, "--shard", f"{k}/2") for k in (1, 2)]
    assert sorted(shards[0] + shards[1]) == sorted(every)
    assert all(shards)  # balanced: neither group is empty


def test_a_single_file_source_is_sharded(repo: Path) -> None:
    (repo / "pyproject.toml").write_text('[tool.mutmut]\nsource_paths = ["src/pkg/mod.py"]\n', encoding="utf-8")
    assert "pkg.mod.x_plain__mutmut_*" in _run(repo, "--shard", "1/1")


def test_coverage_filtering_runs_once_without_sharding(tmp_path: Path) -> None:
    repo = _repo(tmp_path, "mutate_only_covered_lines = true\n")
    assert _run(repo, "--shard", "1/2") == ["*"]
    assert _run(repo, "--shard", "2/2") == []


@pytest.mark.parametrize("shard", ["0/2", "3/2", "1", "a/b"])
def test_a_bad_shard_is_a_usage_error(repo: Path, shard: str) -> None:
    run = subprocess.run(  # noqa: S603  # fixed arguments
        [sys.executable, str(SCRIPT), "--shard", shard], cwd=repo, capture_output=True, encoding="utf-8", check=False
    )
    assert (run.returncode, "--shard must be K/N" in run.stderr) == (2, True)


def test_orphans_are_listed_mutants_no_function_matches(repo: Path) -> None:
    (repo / "baseline.txt").write_text(
        "# comment\n\npkg.mod.x_plain__mutmut_1  kept\npkg.mod.x_gone__mutmut_3  renamed away\n", encoding="utf-8"
    )
    assert _run(repo, "--orphans", "baseline.txt") == ["pkg.mod.x_gone__mutmut_3"]
