"""`revisions OLD NEW`: two releases compared by their datapackage.json, and nothing else."""

import hashlib
import json
import re
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator
from support import REPORT_SCHEMA, _report

import sourceledger
from sourceledger.cli import main
from sourceledger.report import compare_releases, comparison_lines

A, B = "a" * 64, "b" * 64


def _resource(
    name: str, raw: str | None = A, vintage: str | None = "v1", digest: str = A, schema: object = None
) -> dict[str, Any]:
    stamp = {k: v for k, v in {"raw_sha256": raw, "vintage": vintage}.items() if v is not None}
    resource = {"name": name, "hash": f"sha256:{digest}", "sourceledger": stamp}
    return resource if schema is None else resource | {"schema": schema}


def _digest(schema: object) -> str:
    return "sha256:" + hashlib.sha256(json.dumps(schema, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


FIELDS = {"fields": [{"name": "year", "type": "integer", "description": "Count"}]}
RENAMED = {"fields": [{"name": "year", "type": "integer", "description": "Total"}]}


def _release(root: Path, resources: list[dict[str, Any]], excluded: object = None) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    package: dict[str, Any] = {"resources": resources}
    if excluded is not None:
        package["excluded_inputs"] = excluded
    (root / "datapackage.json").write_text(json.dumps(package), encoding="utf-8")
    return root


def _fingerprint(digest: str = A, size: int = 10) -> dict[str, Any]:
    return {"sha256": digest, "bytes": size}


RESOURCE_CASES = [
    ("same", _resource("t"), _resource("t"), "unchanged", {}),
    ("added", None, _resource("t"), "added", {}),
    ("removed", _resource("t"), None, "removed", {}),
    ("input", _resource("t"), _resource("t", raw=B), "changed", {"raw_sha256": (A, B)}),
    ("vintage", _resource("t"), _resource("t", vintage="v2"), "changed", {"vintage": ("v1", "v2")}),
    ("output", _resource("t"), _resource("t", digest=B), "changed", {"hash": (f"sha256:{A}", f"sha256:{B}")}),
    ("unstated", _resource("t", vintage=None), _resource("t"), "changed", {"vintage": (None, "v1")}),
    (
        "declared fields",
        _resource("t", schema=FIELDS),
        _resource("t", schema=RENAMED),
        "changed",
        {"schema": (_digest(FIELDS), _digest(RENAMED))},
    ),
    (
        "key order",
        _resource("t", schema={"fields": [], "x": 1}),
        _resource("t", schema={"x": 1, "fields": []}),
        "unchanged",
        {},
    ),
    ("schema added", _resource("t"), _resource("t", schema=FIELDS), "changed", {"schema": (None, _digest(FIELDS))}),
    (
        "all three",
        _resource("t"),
        _resource("t", raw=B, vintage="v2", digest=B),
        "changed",
        {"raw_sha256": (A, B), "vintage": ("v1", "v2"), "hash": (f"sha256:{A}", f"sha256:{B}")},
    ),
]
EXCLUDED_CASES = [
    ("same", _fingerprint(), _fingerprint(), "unchanged", {}),
    ("added", None, _fingerprint(), "added", {}),
    ("removed", _fingerprint(), None, "removed", {}),
    ("sha256", _fingerprint(), _fingerprint(B), "changed", {"sha256": (A, B)}),
    ("bytes", _fingerprint(), _fingerprint(size=11), "changed", {"bytes": (10, 11)}),
    ("both", _fingerprint(), _fingerprint(B, 11), "changed", {"sha256": (A, B), "bytes": (10, 11)}),
]


@pytest.mark.parametrize("kind", ["resources", "excluded_inputs"])
def test_each_status_and_changed_field(kind: str, tmp_path: Path) -> None:
    cases = RESOURCE_CASES if kind == "resources" else EXCLUDED_CASES
    for label, old, new, status, changes in cases:
        sides = []
        for side, entry in (("old", old), ("new", new)):
            if kind == "resources":
                sides.append(_release(tmp_path / label / side, [] if entry is None else [entry]))
            else:
                excluded = {} if entry is None else {"x": entry}
                sides.append(_release(tmp_path / label / side, [], excluded))
        (found,) = compare_releases(*sides)[kind]
        assert found == {
            ("name" if kind == "resources" else "id"): "t" if kind == "resources" else "x",
            "status": status,
            "changes": {field: {"old": o, "new": n} for field, (o, n) in changes.items()},
        }, label


def test_entries_follow_the_new_release_then_the_removed_ones(tmp_path: Path) -> None:
    old = _release(
        tmp_path / "old",
        [_resource("z"), _resource("gone"), _resource("a")],
        {"q": _fingerprint(), "gone": _fingerprint(), "b": _fingerprint()},
    )
    new = _release(
        tmp_path / "new",
        [_resource("a"), _resource("fresh"), _resource("z")],
        {"b": _fingerprint(), "new": _fingerprint(), "q": _fingerprint()},
    )
    result = compare_releases(old, new)
    assert [(e["name"], e["status"]) for e in result["resources"]] == [
        ("a", "unchanged"),
        ("fresh", "added"),
        ("z", "unchanged"),
        ("gone", "removed"),
    ]
    assert [(e["id"], e["status"]) for e in result["excluded_inputs"]] == [
        ("b", "unchanged"),
        ("new", "added"),
        ("q", "unchanged"),
        ("gone", "removed"),
    ]


def test_a_folder_and_its_datapackage_json_are_the_same_release(tmp_path: Path) -> None:
    old = _release(tmp_path / "old", [_resource("t")])
    new = _release(tmp_path / "new", [_resource("t", raw=B)])
    assert compare_releases(old, new) == compare_releases(old / "datapackage.json", new / "datapackage.json")
    assert compare_releases(old, new / "datapackage.json")["resources"][0]["status"] == "changed"


def test_the_messages_name_the_file_and_the_fault(tmp_path: Path) -> None:
    good = _release(tmp_path / "good", [_resource("t")])
    bad = _release(tmp_path / "bad", [], [])
    with pytest.raises(ValueError, match=rf"^{re.escape(bad.as_posix())}: excluded_inputs must be an object$"):
        compare_releases(good, bad)
    repeated = _release(tmp_path / "repeated", [_resource("t"), _resource("t")])
    with pytest.raises(
        ValueError, match=rf"^{re.escape(repeated.as_posix())}: resource name 't' is missing or repeated$"
    ):
        compare_releases(good, repeated)


@pytest.mark.parametrize("fingerprint", [None, "not an object", []])
def test_an_excluded_input_that_is_not_an_object_is_refused(fingerprint: object, tmp_path: Path) -> None:
    good = _release(tmp_path / "good", [], {"p": _fingerprint()})
    bad = _release(tmp_path / "bad", [], {"p": fingerprint})
    with pytest.raises(ValueError, match=rf"^{re.escape(bad.as_posix())}: excluded input 'p' must be an object$"):
        compare_releases(good, bad)


def test_a_package_nested_too_deeply_is_a_value_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The depth the JSON decoder reaches before RecursionError depends on the machine, so raise it directly."""
    good = _release(tmp_path / "good", [_resource("t")])

    def too_deep(_: str) -> object:
        raise RecursionError

    monkeypatch.setattr(json, "loads", too_deep)
    with pytest.raises(ValueError, match=r"datapackage\.json is nested too deeply$"):
        compare_releases(good, good)


def test_one_excluded_input_is_counted_in_the_singular(tmp_path: Path) -> None:
    old = _release(tmp_path / "old", [], {"p": _fingerprint()})
    new = _release(tmp_path / "new", [], {"p": _fingerprint(B)})
    assert comparison_lines(compare_releases(old, new))[-2:] == [
        "1 excluded input: 1 changed",
        f"  changed p: sha256 {A[:12]} -> {B[:12]}",
    ]


@pytest.mark.parametrize(("before", "shown"), [(None, "none"), ("sha256:2026", "sha256:2026")])
def test_text_shows_short_hashes_whole_vintages_and_missing_values(
    before: str | None, shown: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    vintage = "PUDL v2026.10.0, DOI 10.5281/zenodo.23375698"
    old = _release(tmp_path / "old", [_resource("t", vintage=before)])
    new = _release(tmp_path / "new", [_resource("t", raw=B, vintage=vintage, digest=B)])
    assert main(["revisions", str(old), str(new)]) == 0
    assert capsys.readouterr().out.splitlines()[0] == (
        f"changed t: raw_sha256 {A[:12]} -> {B[:12]}; vintage {shown} -> {vintage}; hash {A[:12]} -> {B[:12]}"
    )


def test_the_function_is_public() -> None:
    assert sourceledger.compare_releases is compare_releases
    assert "compare_releases" in sourceledger.__all__


def test_text_output_and_exit_code(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    same = {f"id{n}": _fingerprint() for n in range(1301)}
    old = _release(
        tmp_path / "old",
        [_resource("kept"), _resource("moved"), _resource("gone")],
        {**same, "p": _fingerprint(), "q": _fingerprint(), "dropped": _fingerprint()},
    )
    new = _release(
        tmp_path / "new",
        [_resource("kept"), _resource("moved", raw=B, vintage="v2"), _resource("fresh")],
        {**same, "p": _fingerprint(B), "q": _fingerprint(size=1_234), "fresh": _fingerprint()},
    )
    assert main(["revisions", str(old), str(new)]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out == (
        f"changed moved: raw_sha256 {A[:12]} -> {B[:12]}; vintage v1 -> v2\n"
        "added fresh\n"
        "removed gone\n"
        "1,305 excluded inputs: 1,301 unchanged, 2 changed, 1 added, 1 removed\n"
        f"  changed p: sha256 {A[:12]} -> {B[:12]}\n"
        "  changed q: bytes 10 -> 1,234\n"
        "  added fresh\n"
        "  removed dropped\n"
        "compared metadata only; run `sourceledger verify` on each folder to check its files\n"
    )


def test_nothing_changed_still_exits_0_and_says_so(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    old = _release(tmp_path / "old", [_resource("t")])
    assert main(["revisions", str(old), str(old / "datapackage.json")]) == 0
    assert capsys.readouterr().out == (
        "no resource changed\ncompared metadata only; run `sourceledger verify` on each folder to check its files\n"
    )


def test_names_with_control_characters_are_escaped(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    old = _release(tmp_path / "old", [], {})
    new = _release(tmp_path / "new", [_resource("a\x1b[2Jb")])
    assert main(["revisions", str(old), str(new)]) == 0
    assert "added a\\x1b[2Jb\n" in capsys.readouterr().out


def test_json_lists_every_entry_and_matches_the_schema(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    old = _release(
        tmp_path / "old", [_resource("kept"), _resource("moved")], {"p": _fingerprint(), "q": _fingerprint()}
    )
    new = _release(
        tmp_path / "new",
        [_resource("moved", vintage="v2"), _resource("kept")],
        {"p": _fingerprint(size=0), "q": _fingerprint()},
    )
    report = _report(capsys, ["revisions", str(old), str(new), "--json"], 0)
    assert report == {
        "schema_version": 1,
        "stage": "revisions",
        "resources": [
            {"name": "moved", "status": "changed", "changes": {"vintage": {"old": "v1", "new": "v2"}}},
            {"name": "kept", "status": "unchanged", "changes": {}},
        ],
        "excluded_inputs": [
            {"id": "p", "status": "changed", "changes": {"bytes": {"old": 10, "new": 0}}},
            {"id": "q", "status": "unchanged", "changes": {}},
        ],
        "errors": [],
    }
    assert "revisions" not in report


@pytest.mark.parametrize(
    ("section", "key", "status", "field"),
    [
        ("resources", "name", "added", "hash"),
        ("resources", "name", "changed", None),
        ("resources", "name", "changed", "bytes"),
        ("excluded_inputs", "id", "changed", "vintage"),
    ],
)
def test_json_schema_rejects_invalid_changes(section: str, key: str, status: str, field: str | None) -> None:
    report: dict[str, Any] = {
        "schema_version": 1,
        "stage": "revisions",
        "errors": [],
        "resources": [],
        "excluded_inputs": [],
    }
    changes = {field: {"old": None, "new": "value"}} if field is not None else {}
    report[section].append({key: "x", "status": status, "changes": changes})
    assert not Draft202012Validator(REPORT_SCHEMA).is_valid(report)


@pytest.mark.parametrize(
    "release_fields", [{"resources": []}, {"excluded_inputs": []}, {"resources": [], "excluded_inputs": []}]
)
def test_json_schema_rejects_mixed_revision_modes(release_fields: dict[str, list[Any]]) -> None:
    report = {"schema_version": 1, "stage": "revisions", "errors": [], "revisions": [], **release_fields}
    assert not Draft202012Validator(REPORT_SCHEMA).is_valid(report)


@pytest.mark.parametrize(
    ("package", "field"),
    [
        ('{"resources": [{"name": "t", "hash": 1e999}]}', "hash"),
        ('{"resources": [{"name": "t", "sourceledger": {"raw_sha256": false}}]}', "raw_sha256"),
        ('{"resources": [{"name": "t", "sourceledger": {"vintage": {"year": 2026}}}]}', "vintage"),
        ('{"resources": [], "excluded_inputs": {"p": {"sha256": 7}}}', "sha256"),
        ('{"resources": [], "excluded_inputs": {"p": {"bytes": 1e999}}}', "bytes"),
        ('{"resources": [], "excluded_inputs": {"p": {"bytes": -1}}}', "bytes"),
        ('{"resources": [], "excluded_inputs": {"p": {"bytes": true}}}', "bytes"),
    ],
)
@pytest.mark.parametrize("invalid_side", ["old", "new"])
def test_json_rejects_invalid_comparison_fields(
    package: str, field: str, invalid_side: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    good = _release(tmp_path / "good", [_resource("t")], {"p": _fingerprint()})
    bad = tmp_path / "bad.json"
    bad.write_text(package, encoding="utf-8")
    paths = (bad, good) if invalid_side == "old" else (good, bad)
    report = _report(capsys, ["revisions", *map(str, paths), "--json"], 3)
    message = report["errors"][0]["message"]
    assert bad.as_posix() in message
    assert f"{field} must be" in message
    assert "resources" not in report


def test_a_release_given_alone_is_a_usage_error(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    release = _release(tmp_path / "rel", [_resource("t")])
    for argument in (release, release / "datapackage.json"):
        with pytest.raises(SystemExit) as exit_:
            main(["revisions", str(argument)])
        assert exit_.value.code == 2
        err = capsys.readouterr().err
        assert "is a release, not a fetch log; pass the old and the new release" in err


def test_a_release_given_alone_under_json_is_the_failure_envelope(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    release = _release(tmp_path / "rel", [_resource("t")])
    with pytest.raises(SystemExit) as exit_:
        main(["revisions", str(release), "--json"])
    assert exit_.value.code == 2
    (error,) = json.loads(capsys.readouterr().out)["errors"]
    assert "pass the old and the new release" in error["message"]


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (None, "is missing"),
        ("{", "is not valid JSON"),
        ("[]", "has no list of resources"),
        ('{"resources": {}}', "has no list of resources"),
        ('{"resources": [1]}', "resource name None is missing or repeated"),
        ('{"resources": [{"name": "t"}, {"name": "t"}]}', "resource name 't' is missing or repeated"),
        ('{"resources": [], "excluded_inputs": []}', "excluded_inputs must be an object"),
        ('{"resources": [{"name": "t", "sourceledger": "x"}]}', "resource 't': sourceledger must be an object"),
        ("\xff", "is not UTF-8 text"),
    ],
)
@pytest.mark.parametrize("which", [0, 1])
def test_an_unreadable_release_could_not_run(
    content: str | None, message: str, which: int, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    good = _release(tmp_path / "good", [_resource("t")])
    bad = tmp_path / "bad"
    bad.mkdir()
    if content is not None:
        (bad / "datapackage.json").write_bytes(content.encode("latin-1"))
    argv = [str(bad), str(good)][:: 1 if which == 0 else -1]
    assert main(["revisions", *argv]) == 3
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("error: ")
    assert message in captured.err
    if content is None:
        assert captured.err.endswith("help: pass a release folder, or the path of its datapackage.json\n")


def test_a_failure_under_json_is_one_document(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    good = _release(tmp_path / "good", [_resource("t")])
    report = _report(capsys, ["revisions", str(good), str(tmp_path / "none"), "--json"], 3)
    assert report["errors"][0]["message"].endswith("none is missing")
    assert "resources" not in report


def test_a_third_argument_is_a_usage_error() -> None:
    with pytest.raises(SystemExit) as exit_:
        main(["revisions", "a", "b", "c"])
    assert exit_.value.code == 2
