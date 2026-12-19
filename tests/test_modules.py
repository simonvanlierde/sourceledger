"""The package's modules depend downward only, and only `fetch` touches the network."""

import ast
from pathlib import Path

import pytest
from support import builder_mod

from sourceledger import manifest

SRC = Path(manifest.__file__).parent
# A module imports only from a lower level. `fetch` and `build` do not import each other.
LEVEL = {"comparison": 0, "manifest": 0, "ledger": 1, "fetcher": 2, "builder": 2, "report": 3, "releaser": 4, "cli": 5}
NETWORK = {"socket", "ssl", "http", "urllib.request", "urllib.error", "urllib.response"}


def _imports(module: str) -> list[ast.Import | ast.ImportFrom]:
    tree = ast.parse((SRC / f"{module}.py").read_text(encoding="utf-8"))
    return [node for node in ast.walk(tree) if isinstance(node, ast.Import | ast.ImportFrom)]


def _modules(node: ast.Import | ast.ImportFrom) -> list[str]:
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    # `from urllib import request` imports urllib.request.
    return [node.module or "", *(f"{node.module}.{alias.name}" for alias in node.names)]


@pytest.mark.parametrize("module", LEVEL)
def test_a_module_imports_only_from_a_lower_level(module: str) -> None:
    for node in _imports(module):
        for name in _modules(node):
            _, _, sibling = name.partition("sourceledger.")
            if name.startswith("sourceledger.") and sibling.split(".")[0] in LEVEL:
                assert LEVEL[sibling.split(".")[0]] < LEVEL[module], f"{module} imports {name}"


@pytest.mark.parametrize("module", ["comparison", "manifest", "ledger", "builder", "report", "releaser"])
def test_only_fetch_and_the_cli_reach_the_network(module: str) -> None:
    for node in _imports(module):
        for name in _modules(node):
            assert name not in NETWORK, f"{module} imports {name}"


def test_the_cli_uses_only_public_names_of_the_package() -> None:
    for node in _imports("cli"):
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("sourceledger."):
            private = [alias.name for alias in node.names if alias.name.startswith("_")]
            assert not private, f"cli imports {private} from {node.module}"


def test_every_module_has_a_level_and_a_line_in_the_code_map() -> None:
    code_map = (SRC.parents[1] / "docs" / "architecture.md").read_text(encoding="utf-8")
    for path in SRC.glob("*.py"):
        if path.stem != "__init__":
            assert path.stem in LEVEL, f"{path.name} has no level"
        assert f"`src/sourceledger/{path.name}`" in code_map, f"{path.name} is missing from docs/architecture.md"


def test_no_module_is_named_after_a_public_name() -> None:
    """A module named like a function it exports, such as `release`, hides the function behind the module."""
    import sourceledger  # noqa: PLC0415

    # report.py predates the rule: until it is renamed, `sourceledger.report` is the function, not the module.
    assert set(LEVEL) & set(sourceledger.__all__) == {"report"}


def test_the_manifest_knows_the_formats_build_reads() -> None:
    assert set(manifest._FORMATS) == set(builder_mod._PARSERS)  # noqa: SLF001


# Where the mode and the encoding sit among the positional arguments.
TEXT_CALLS = {"read_text": (None, 0), "write_text": (None, 1), "open": (0, 2)}


def _missing_encoding(call: ast.Call) -> bool:
    """A text read or write that leaves the encoding to the locale.

    `open(path)` and `Path.open()` count; `os.open` and `opener.open(request)` don't: their
    first argument is not a mode string.
    """
    func = call.func
    if isinstance(func, ast.Name) and func.id == "open":
        mode_at, encoding_at = 1, 3
    elif isinstance(func, ast.Attribute) and func.attr in TEXT_CALLS:
        mode_at, encoding_at = TEXT_CALLS[func.attr]
    else:
        return False
    keywords = {keyword.arg: keyword.value for keyword in call.keywords}
    if "encoding" in keywords or None in keywords or len(call.args) > encoding_at:
        return False
    if mode_at is None:
        return True
    mode = keywords.get("mode", call.args[mode_at] if len(call.args) > mode_at else ast.Constant("r"))
    return isinstance(mode, ast.Constant) and isinstance(mode.value, str) and "b" not in mode.value


@pytest.mark.parametrize(
    "path", sorted([*SRC.rglob("*.py"), *Path(__file__).parent.rglob("*.py")]), ids=lambda p: p.name
)
def test_text_files_are_opened_as_utf_8(path: Path) -> None:
    """Windows on Python 3.14 decodes text in the locale code page (cp1252) unless told otherwise."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    missing = [node.lineno for node in ast.walk(tree) if isinstance(node, ast.Call) and _missing_encoding(node)]
    assert not missing, f"{path.name}: no encoding= at lines {missing}"
