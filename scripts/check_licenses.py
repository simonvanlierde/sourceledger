"""List the license of each dependency that ships and fail on one MIT cannot take.

`just py-check` and CI run it in an environment that holds only what ships: the locked
dependencies with every extra and workspace member, no dependency groups. For each of Linux,
macOS and Windows that it does not run on, uv installs the same selection into a throwaway
environment, so a dependency that only one platform installs is checked too. With arguments
it checks those SPDX expressions instead: `python scripts/check_licenses.py 'MIT OR GPL-2.0-only'`.
"""

import os
import re
import subprocess
import sys
import sysconfig
import tempfile
import tomllib
from importlib import metadata
from pathlib import Path

# SPDX ids, matched without regard to case. Widen it only for a license that MIT
# can take; for one package, use KNOWN.
ALLOWED = frozenset(
    spdx.lower()
    for spdx in (
        "0BSD",
        "Apache-2.0",
        "BlueOak-1.0.0",
        "BSD-2-Clause",
        "BSD-3-Clause",
        "BSL-1.0",
        "CC0-1.0",
        "CDLA-Permissive-2.0",
        "ISC",
        # enum-tools, via roc-validator in the release extra: LGPL lets an MIT project import it.
        "LGPL-3.0-or-later",
        "MIT",
        "MIT-0",
        "MIT-CMU",
        "MPL-2.0",
        "W3C-20150513",  # owlrl: the W3C Software Notice, permissive and MIT-compatible
        "PSF-2.0",
        "Python-2.0",
        "Unicode-3.0",
        "Unlicense",
        "Zlib",
    )
)

# Packages whose metadata names no license this check can read, by normalized
# `name==version`, so a new release is checked again. Read the package's license file, then
# record its SPDX expression here.
KNOWN = {"mlcroissant==1.1.1": "Apache-2.0"}

# What a package without a License-Expression field says instead, in its classifiers or
# its License field. Names that fit several licenses map to the strictest that is common.
LEGACY = {
    "3-Clause BSD License": "BSD-3-Clause",
    "Apache 2.0": "Apache-2.0",
    "Apache License 2.0": "Apache-2.0",
    "Apache License, Version 2.0": "Apache-2.0",
    "Apache Software License": "Apache-2.0",
    "BSD": "BSD-3-Clause",
    "BSD 2-Clause License": "BSD-2-Clause",
    "BSD 3-Clause License": "BSD-3-Clause",
    "BSD License": "BSD-3-Clause",
    "Boost Software License 1.0 (BSL-1.0)": "BSL-1.0",
    "CC0 1.0 Universal (CC0 1.0) Public Domain Dedication": "CC0-1.0",
    "GNU Affero General Public License v3": "AGPL-3.0-only",
    "GNU Affero General Public License v3 or later (AGPLv3+)": "AGPL-3.0-or-later",
    "GNU General Public License v2 or later (GPLv2+)": "GPL-2.0-or-later",
    "GNU General Public License v3 (GPLv3)": "GPL-3.0-only",
    "GNU General Public License v3 or later (GPLv3+)": "GPL-3.0-or-later",
    # LGPL-2.0-or-later: the licensee may take a later version, so 2.1-or-later holds.
    "GNU Lesser General Public License v2 or later (LGPLv2+)": "LGPL-2.1-or-later",
    "GNU Lesser General Public License v3 (LGPLv3)": "LGPL-3.0-only",
    "GNU Lesser General Public License v3 or later (LGPLv3+)": "LGPL-3.0-or-later",
    "ISC License (ISCL)": "ISC",
    "MIT License": "MIT",
    "MIT No Attribution License (MIT-0)": "MIT-0",
    "Mozilla Public License 2.0 (MPL 2.0)": "MPL-2.0",
    "Python Software Foundation License": "PSF-2.0",
    "The Unlicense (Unlicense)": "Unlicense",
    "Zero-Clause BSD (0BSD)": "0BSD",
    "zlib/libpng License": "Zlib",
}

OPERATORS = frozenset({"AND", "OR", "WITH", "(", ")"})

# sys.platform to uv's --python-platform, for the platforms the check covers.
PLATFORMS = {"linux": "linux", "darwin": "macos", "win32": "windows"}


def allowed(expression: str) -> bool:  # noqa: C901 one recursive-descent parser, kept whole
    """Whether an SPDX expression is allowed.

    An OR needs one side allowed, an AND both. AND binds tighter than OR, and parentheses
    group. Operators are upper case, as SPDX spells them: `MIT with restrictions` is prose.
    An exception (`WITH`) only adds permissions, so the license it qualifies
    decides. A malformed expression is refused.
    """
    rest = re.findall(r"[()]|[^\s()]+", expression)[::-1]

    def take(word: str) -> bool:
        found = bool(rest) and rest[-1] == word
        if found:
            rest.pop()
        return found

    def name() -> str:
        token = rest.pop() if rest else ")"
        if token in OPERATORS:
            raise ValueError(token)
        return token

    def term() -> bool:
        if take("("):
            ok = any_of()
            if not take(")"):
                raise ValueError(expression)
            return ok
        ok = name().lower() in ALLOWED
        if take("WITH"):
            name()
        return ok

    def all_of() -> bool:
        ok = term()
        while take("AND"):
            # term() runs first, so it consumes its tokens even when ok is already False.
            ok = term() and ok
        return ok

    def any_of() -> bool:
        ok = all_of()
        while take("OR"):
            ok = all_of() or ok
        return ok

    try:
        return any_of() and not rest
    except ValueError:
        return False


def license_of(dist: metadata.Distribution) -> str:
    """The SPDX expression a distribution's metadata gives, or what it says instead."""
    meta = dist.metadata
    if expression := meta.get("License-Expression"):
        return expression
    classifiers = [
        c.rsplit(" :: ", 1)[-1]
        for c in meta.get_all("Classifier", [])
        if c.startswith("License :: ") and not c.endswith(":: OSI Approved")
    ]
    if classifiers:
        # A package may list every license it holds parts under, so all must be allowed.
        return " AND ".join(LEGACY.get(c, c) for c in classifiers)
    # Some packages put the whole license text here. Its first line counts only as a known title,
    # so text further down cannot hide another license; other text is shown cut, and refused.
    license_text = (meta.get("License") or "").strip()
    if not license_text:
        return KNOWN.get(f"{canonical(dist.name)}=={dist.version}", "UNKNOWN")
    first, _, more = license_text.partition("\n")
    first = first.strip()
    return LEGACY.get(first) or (f"{first} ..." if more.strip() else first)


def canonical(name: str) -> str:
    """A package name normalized as PyPI compares names."""
    return re.sub(r"[-_.]+", "-", name).lower()


def own() -> set[str]:
    """This project and its uv workspace members, which are not dependencies.

    Matched by name, not by install path: a dependency installed from a local path is checked.
    """
    names = {tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))["project"]["name"]}
    if Path("uv.lock").exists():
        lock = tomllib.loads(Path("uv.lock").read_text(encoding="utf-8"))
        names.update(lock.get("manifest", {}).get("members", []))
    return {canonical(name) for name in names}


def shipped() -> set[tuple[str, str]]:
    """The distinct license expressions for each `name==version` across platforms.

    This environment gives the platform it runs on. uv installs the same locked selection for
    each other platform into a throwaway environment, with this interpreter so that
    python_version markers match. A failed install (no uv, offline, an sdist that does not
    build) raises: a platform it could not install is never passed unchecked.
    """
    # NOTE: Resolves only this interpreter's Python version, run the check per version when
    # a dependency that only another supported Python installs matters.
    skip = own()
    licenses: set[tuple[str, str]] = set()
    with tempfile.TemporaryDirectory() as tmp:
        paths = [sys.path]
        for platform in sorted(set(PLATFORMS.values()) - {PLATFORMS.get(sys.platform)}):
            env = str(Path(tmp, platform))
            # uv run sets UV to its own binary.
            uv = [os.environ.get("UV", "uv"), "sync", "--quiet", "--locked", "--no-default-groups"]
            uv += ["--all-extras", "--all-packages", "--no-install-workspace", "--python", sys.executable]
            uv += ["--python-platform", platform]
            subprocess.run(uv, check=True, env=os.environ | {"UV_PROJECT_ENVIRONMENT": env})  # noqa: S603 fixed arguments
            # uv lays the environment out for this interpreter, whatever the target platform.
            paths.append([sysconfig.get_path("purelib", "venv", vars={"base": env, "platbase": env})])
        for path in paths:
            # Wheels for the same version can declare different licenses.
            licenses |= {
                (f"{d.name}=={d.version}", license_of(d))
                for d in metadata.distributions(path=path)
                if canonical(d.name) not in skip
            }
    return licenses


def main() -> int:
    """Print one line per distinct license and return 1 when one is not allowed."""
    licenses = {(expression, expression) for expression in sys.argv[1:]} or shipped()
    refused = 0
    for name, expression in sorted(licenses):
        ok = allowed(expression)
        refused += not ok
        print(f"{'ok' if ok else 'NOT ALLOWED'}  {name}: {expression}", flush=True)
    if refused:
        print(
            "A dependency's license is not allowed. Add it to ALLOWED in scripts/check_licenses.py only if"
            " MIT can take it; for a package whose metadata names no license, record it under KNOWN"
            " as name==version.",
            file=sys.stderr,
        )
    return int(refused > 0)


if __name__ == "__main__":
    sys.exit(main())
