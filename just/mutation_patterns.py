# ruff: noqa: INP001, S603, S607, T201
"""Print mutmut patterns, one per function, for `just py-mutation-shard` and `just py-mutation-diff`.

    mutation_patterns.py [--since REF] [--shard K/N]
    mutation_patterns.py --orphans BASELINE

Reads [tool.mutmut] from pyproject.toml in the current directory. Only functions and methods in
the mutated modules count: mutmut names a function `<module>.x_<name>__mutmut_<n>` and a method
`<module>.xǁ<Class>ǁ<name>__mutmut_<n>`. With --since, only the functions the diff from REF
changes; without it, all of them. --shard K/N prints the K-th of N groups, balanced by mutant
count, so N CI jobs can share one run. --orphans prints the baseline's mutants that no function's
pattern matches, which no shard would check. A function that mutmut makes no mutant for (a decorated
one, a `pass` body) prints nothing: given only such patterns, `mutmut run` stops with "Filtered
for specific mutants, but nothing matches". With mutmut coverage filtering enabled, a lone
`*` tells the recipe to run mutmut without a pattern filter on shard one.
"""

import argparse
import ast
import fnmatch
import re
import subprocess
import sys
from pathlib import Path

from mutmut.configuration import config
from mutmut.mutation.file_mutation import mutate_file_contents
from mutmut.utils.file_utils import walk_mutatable_files
from mutmut.utils.format_utils import get_mutant_name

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


def changed_functions(name: str, code: str, base: str, *, untracked: bool) -> list[str]:
    """The functions in ``code`` whose lines the diff from ``base`` adds, changes or deletes."""
    added, deleted = changed_lines(name, base, untracked=untracked)
    deleted_from: set[str] = set()
    if deleted:
        old_code = subprocess.run(
            ["git", "show", f"{base}:./{name}"],
            check=True,
            capture_output=True,
            encoding="utf-8",
        ).stdout
        deleted_from = {func for lines, func in functions(ast.parse(old_code)) if deleted.intersection(lines)}
    return [func for lines, func in functions(ast.parse(code)) if func in deleted_from or added.intersection(lines)]


def _git_paths(*args: str) -> list[str]:
    # -z: git quotes a non-ASCII path otherwise, which then names no file. A name that is
    # not UTF-8 decodes with U+FFFD, names no file either, and is skipped in selected().
    out = subprocess.run(
        ["git", *args, "-z", "--", "*.py"],
        check=True,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
    ).stdout
    return list(filter(None, out.split("\0")))


def selected(since: str | None) -> list[tuple[str, int]]:
    """Each selected function's pattern and its number of mutants."""
    paths = {path.as_posix(): path for path in walk_mutatable_files()}
    if since:
        names = _git_paths("diff", "--relative", "--name-only", since)
        untracked = _git_paths("ls-files", "--others", "--exclude-standard")
    else:
        names = sorted(paths)
        untracked = []
    found: list[tuple[str, int]] = []
    for name in [*names, *untracked]:
        if (path := paths.get(name)) is None:
            continue
        code = path.read_text(encoding="utf-8")
        counts: dict[str, int] = {}
        for mutant in mutate_file_contents(name, code).mutant_names:
            func = mutant.rsplit("__mutmut_", 1)[0]
            counts[func] = counts.get(func, 0) + 1
        if not since:  # every mutant mutmut makes, nested functions included
            found += [(get_mutant_name(path, f"{func}__mutmut_*"), count) for func, count in counts.items()]
            continue
        for func in changed_functions(name, code, since, untracked=name in untracked):
            if func in counts:
                found.append((get_mutant_name(path, f"{func}__mutmut_*"), counts[func]))
            else:
                print(f"no mutants: {get_mutant_name(path, func)}", file=sys.stderr)
    return found


def shard(found: list[tuple[str, int]], k: int, n: int) -> list[str]:
    """The K-th of N groups: largest function first, each to the group with the fewest mutants so far."""
    groups: list[list[str]] = [[] for _ in range(n)]
    sizes = [0] * n
    for pattern, count in sorted(found, key=lambda item: (-item[1], item[0])):
        smallest = sizes.index(min(sizes))
        groups[smallest].append(pattern)
        sizes[smallest] += count
    return sorted(groups[k - 1])


def orphans(baseline: Path) -> list[str]:
    """Listed mutants (first word of each line) that match no function's pattern."""
    patterns = [pattern for pattern, _ in selected(None)]
    lines = baseline.read_text(encoding="utf-8").splitlines()
    listed = [line.split()[0] for line in lines if line.strip() and not line.startswith("#")]
    return [name for name in listed if not any(fnmatch.fnmatchcase(name, p) for p in patterns)]


def main() -> None:
    """Print the patterns, or the orphans, one per line."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--since", help="only the functions changed since this git ref")
    parser.add_argument("--shard", default="1/1", help="K/N: the K-th of N balanced groups (default 1/1)")
    parser.add_argument("--orphans", type=Path, metavar="BASELINE", help="print listed mutants no pattern matches")
    args = parser.parse_args()
    if args.orphans:
        if not config().mutate_only_covered_lines:
            for name in orphans(args.orphans):
                print(name)
        return
    k, _, n = args.shard.partition("/")
    if not (k.isdigit() and n.isdigit() and 1 <= int(k) <= int(n)):
        parser.error(f"--shard must be K/N with 1 <= K <= N, got {args.shard!r}")
    # Without the test coverage run, an entire function's predicted mutants may be absent.
    # Run all mutants on shard one and leave the other shards empty in that configuration.
    if config().mutate_only_covered_lines:
        if int(k) == 1:
            print("*")
        return
    for pattern in shard(selected(args.since), int(k), int(n)):
        print(pattern)


if __name__ == "__main__":
    main()
