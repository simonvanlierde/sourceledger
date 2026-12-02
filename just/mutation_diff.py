# ruff: noqa: INP001, S603, S607, T201
"""Print the mutmut patterns for the functions a diff changes, one per line.

Used by `just py-mutation-diff`. Takes the git ref to diff against (default origin/main)
and reads [tool.mutmut] from pyproject.toml in the current directory. Only functions and
methods in the mutated modules count: mutmut names a function `<module>.x_<name>__mutmut_<n>`
and a method `<module>.xǁ<Class>ǁ<name>__mutmut_<n>`. A changed function that mutmut makes no
mutant for (a decorated one, a `pass` body) prints nothing: given only such patterns, `mutmut
run` stops with "Filtered for specific mutants, but nothing matches".
"""

import ast
import fnmatch
import re
import subprocess
import sys
import tomllib
from pathlib import Path

from mutmut.mutation.file_mutation import mutate_file_contents

HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)


def changed_lines(path: str, base: str, *, untracked: bool) -> tuple[set[int], set[int]]:
    """New lines for additions and replacements, and old lines for pure deletions."""
    if untracked:
        return set(range(1, len(Path(path).read_text(encoding="utf-8").splitlines()) + 1)), set()
    diff = subprocess.run(
        ["git", "diff", "-U0", "--relative", base, "--", path],
        check=True,
        capture_output=True,
        encoding="utf-8",
    ).stdout
    added: set[int] = set()
    deleted: set[int] = set()
    for old_start, old_count, new_start, new_count in HUNK.findall(diff):
        size = int(new_count or 1)
        if size == 0:
            first = int(old_start)
            deleted.update(range(first, first + int(old_count or 1)))
        else:
            first = int(new_start)
            added.update(range(first, first + size))
    return added, deleted


def functions(tree: ast.Module) -> list[tuple[range, str]]:
    """Line range and mutmut name (`x_f`, `xǁCǁm`) of each top-level function and method."""
    found: list[tuple[range, str]] = []
    funcs = (ast.FunctionDef, ast.AsyncFunctionDef)
    for node in tree.body:
        members = [(None, node)] if isinstance(node, funcs) else []
        if isinstance(node, ast.ClassDef):
            members = [(node.name, m) for m in node.body if isinstance(m, funcs)]
        for owner, func in members:
            first = min([func.lineno, *(d.lineno for d in func.decorator_list)])
            lines = range(first, (func.end_lineno or func.lineno) + 1)
            found.append((lines, f"xǁ{owner}ǁ{func.name}" if owner else f"x_{func.name}"))
    return found


def main(base: str) -> None:
    """Print one pattern per changed function."""
    config = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8")).get("tool", {}).get("mutmut", {})
    roots = config.get("source_paths") or ["src", "lib"]
    only = config.get("only_mutate")
    skip = config.get("do_not_mutate", [])
    names = subprocess.run(
        ["git", "diff", "-z", "--relative", "--name-only", base, "--", "*.py"],
        check=True,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
    ).stdout.split("\0")
    untracked = subprocess.run(
        ["git", "ls-files", "-z", "--others", "--exclude-standard", "--", "*.py"],
        check=True,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
    ).stdout.split("\0")
    # -z: git quotes a non-ASCII path otherwise, which then names no file. A name that is
    # not UTF-8 decodes with U+FFFD, names no file either, and is skipped below.
    for name in filter(None, [*names, *untracked]):
        path = Path(name)
        if not path.exists() or not any(path.is_relative_to(r) for r in roots):
            continue
        # mutmut matches both lists as globs on the path.
        if only and not any(fnmatch.fnmatch(name, p) for p in only):
            continue
        if any(fnmatch.fnmatch(name, p) for p in skip):
            continue
        # src/pkg/mod.py is module pkg.mod; so is pkg/mod.py with source_paths = ["pkg"].
        # mutmut strips only a leading "src".
        parts = path.with_suffix("").parts
        module = ".".join(parts[1:] if parts[:1] == ("src",) else parts).removesuffix(".__init__")
        added, deleted = changed_lines(name, base, untracked=name in untracked)
        deleted_from: set[str] = set()
        if deleted:
            old_code = subprocess.run(
                ["git", "show", f"{base}:./{name}"],
                check=True,
                capture_output=True,
                encoding="utf-8",
            ).stdout
            deleted_from = {func for lines, func in functions(ast.parse(old_code)) if deleted.intersection(lines)}
        code = path.read_text(encoding="utf-8")
        mutated = {m.rsplit("__mutmut_", 1)[0] for m in mutate_file_contents(name, code).mutant_names}
        for lines, func in functions(ast.parse(code)):
            if func not in deleted_from and not added.intersection(lines):
                continue
            if func in mutated:
                print(f"{module}.{func}__mutmut_*")
            else:
                print(f"no mutants: {module}.{func}", file=sys.stderr)


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "origin/main")
