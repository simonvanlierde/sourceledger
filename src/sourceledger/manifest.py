"""Read `sources.toml`: its source tables, the checks on them and the names derived from them."""

from __future__ import annotations

import difflib
import posixpath
import re
import sys
import tomllib
from collections import Counter
from importlib.metadata import version
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, SupportsIndex, overload
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Iterator


MANIFEST = Path("sources.toml")


# A manifest's first line names it, for an editor to check the file. The copy at this
# version's tag, not the $id on main: main can accept or refuse keys this version doesn't.
_SCHEMA_URL = (
    f"https://raw.githubusercontent.com/simonvanlierde/sourceledger/v{version('sourceledger')}"
    "/src/sourceledger/sources.schema.json"
)


_STARTER = f"""#:schema {_SCHEMA_URL}

# One [[source]] table per input. Uncomment the example and point it at your own source.
# Every key: https://simonvanlierde.com/sourceledger/reference.html#sourcestoml

# [[source]]
# id = "co2"
# status = "implemented"
# url = "https://raw.githubusercontent.com/datasets/co2-ppm/main/data/co2-annmean-mlo.csv"
# vintage = "main branch, unversioned"
# terms = "ODC-PDDL-1.0 (datasets/co2-ppm package; original data from NOAA GML)"
# terms_url = "https://opendatacommons.org/licenses/pddl/"
# license = "PDDL-1.0"
# redistribute = true
"""


IMPLEMENTED = "implemented"


UNIMPLEMENTED = "unimplemented"


FILE_FORMAT = "file"

FILE_TABLE_MEDIA_TYPES = {"csv": "text/csv", "parquet": "application/vnd.apache.parquet"}

# The field types in Table Schema v2.
_TABLE_FIELD_TYPES = (
    "any",
    "array",
    "boolean",
    "date",
    "datetime",
    "duration",
    "geojson",
    "geopoint",
    "integer",
    "list",
    "number",
    "object",
    "string",
    "time",
    "year",
    "yearmonth",
)


# One source's download budget includes attempts and waits. DNS lookup and HTTP header
# parsing can exceed it.
_BUDGET_S = 300


# A runaway or wrong URL fails the fetch instead of filling the disk. A big source sets
# its own `max_bytes` in sources.toml.
_MAX_BYTES = 200 * 1024 * 1024


_SHA256 = re.compile(r"[0-9a-f]{64}")


_ENV_REF = re.compile(r"env:([A-Za-z_][A-Za-z0-9_]*)")
# C0 except tab, LF and CR, then DEL and C1.
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
_USERINFO_END = "@"  # in a url, ends the user name or password
# Names Windows opens as a device, whatever the case or extension: CON.csv is the console.
_DEVICE = re.compile(r"CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9]", re.IGNORECASE)
# What `printable` escapes: the refused characters, plus the line breaks, tab and bidirectional controls that
# sources.toml may hold but that a one-line terminal message must not, since they can overwrite or reorder it.
_UNPRINTABLE = re.compile(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")


# Headers a manifest may not set: the fetch's own.
_RESERVED_HEADERS = frozenset({"user-agent", "accept-encoding", "if-none-match", "if-modified-since"})


type Source = dict[str, Any]


# Marks a Manifest setting the caller left out, so None can still be passed as a name.
_UNSET: Any = object()
_DEFAULT_SETTINGS: dict[str, Any] = {"name": None, "output_format": "csv", "release_formats": ()}


class Manifest(list[Source]):
    """The `[[source]]` tables of sources.toml, with the project settings above them.

    `build`, `validate` and `release` use these settings for an argument the caller leaves out.
    `Manifest(manifest)`, `.copy()` and a slice keep the settings; an argument given to
    `Manifest(...)` wins over the one it copies. Any other new list, such as a comprehension,
    `list(manifest)`, `sorted` or `+`, is a plain list without them: pass `only=` to `build` or
    `validate`, or wrap the list in `Manifest(...)` with the settings.
    """

    name: str | None
    output_format: str
    release_formats: tuple[str, ...]

    def __init__(
        self,
        sources: Iterable[Source],
        *,
        name: str | None = _UNSET,
        output_format: str = _UNSET,
        release_formats: tuple[str, ...] = _UNSET,
    ) -> None:
        super().__init__(sources)
        for key, given in (("name", name), ("output_format", output_format), ("release_formats", release_formats)):
            inherited = getattr(sources, key) if isinstance(sources, Manifest) else _DEFAULT_SETTINGS[key]
            setattr(self, key, inherited if given is _UNSET else given)

    def copy(self) -> Manifest:
        """A shallow copy with the same settings."""
        return Manifest(self)

    @overload
    def __getitem__(self, index: SupportsIndex) -> Source: ...
    @overload
    def __getitem__(self, index: slice) -> Manifest: ...
    def __getitem__(self, index: SupportsIndex | slice) -> Source | Manifest:
        if isinstance(index, slice):
            return Manifest(super().__getitem__(index), **{k: getattr(self, k) for k in _DEFAULT_SETTINGS})
        return super().__getitem__(index)


def setting[T](sources: list[Source], key: str, given: T | None, default: T) -> T:
    """`given`, else the setting `key` when `sources` is a Manifest, else `default`."""
    if given is not None:
        return given
    return getattr(sources, key) if isinstance(sources, Manifest) else default


# The formats `build._PARSERS` reads; a test keeps the two in step.
_FORMATS = ("csv", "json", "xlsx")
_MANIFEST_KEYS = frozenset({"name", "output_format", "release_formats", "source"})
# The keys of a [[source]] the schema lists, those refused in one included; a test keeps the two in step.
_SOURCE_KEYS = frozenset(
    {
        "archive",
        "format",
        "headers",
        "id",
        "license",
        "max_bytes",
        "name",
        "output_format",
        "reason",
        "redistribute",
        "release",
        "release_formats",
        "sha256",
        "sheet",
        "status",
        "table_fields",
        "terms",
        "terms_url",
        "timeout_s",
        "url",
        "vintage",
    }
)
# The keys a typo silently disables: a misspelt required key is refused as missing, a misspelt name
# falls back to the id. Matching the short ones too would refuse a project's own uid, urls or rename.
_NEAR_MISS_KEYS = _SOURCE_KEYS - {"id", "url", "status", "name", "reason"}
# What Data Package v2 asks of a package name.
_PACKAGE_NAME = re.compile(r"[a-z0-9._-]+")
# The optional metadata files `release` writes when `release_formats` asks for them.
RELEASE_FORMATS = ("ro-crate", "croissant")


def load_manifest(path: Path = MANIFEST) -> Manifest:
    """sources.toml's `[[source]]` tables and project settings, after checking ids, URLs, caps, timeouts and pins."""
    with path.open("rb") as fh:
        manifest = tomllib.load(fh)
    # A typo such as [[sources]] must not read as an empty manifest: build would then write
    # an empty datapackage.json over a good one.
    for key in sorted(manifest.keys() - _MANIFEST_KEYS):
        close = difflib.get_close_matches(key.lower().replace("-", "_"), _MANIFEST_KEYS, n=1, cutoff=0.6)
        hint = f"; did you mean {close[0]}?" if close else ""
        msg = f"{path.as_posix()}: {key!r} is not a sources.toml key{hint}"
        raise ValueError(msg)
    _check_output_format(manifest.get("output_format", "csv"))
    _check_release_formats(manifest.get("release_formats", []))
    _check_name(manifest.get("name"))
    sources = manifest.get("source", [])
    if not isinstance(sources, list) or not all(isinstance(s, dict) and isinstance(s.get("id"), str) for s in sources):
        msg = f"{path.as_posix()}: every [[source]] needs a string id"
        raise ValueError(msg)
    # The starter's example is commented out: fetch would do nothing and build an empty package.
    if not sources:
        msg = f"{path.as_posix()} has no [[source]]; uncomment the example [[source]] in it, or add your own"
        raise ValueError(msg)
    _check_ids([s["id"] for s in sources])
    if no_url := [s["id"] for s in implemented(sources) if not isinstance(s.get("url"), str)]:
        msg = f"implemented sources {no_url} in {path.as_posix()} have no url"
        raise ValueError(msg)
    # Not isinstance: bool is an int subclass, so `max_bytes = true` would pass as a 1-byte cap.
    caps = {s["id"]: s.get("max_bytes", _MAX_BYTES) for s in sources}
    if bad_cap := [i for i, cap in caps.items() if type(cap) is not int or cap < 1]:
        msg = f"sources {bad_cap} in {path.as_posix()} need max_bytes to be a positive whole number"
        raise ValueError(msg)
    if bad_archive := [s["id"] for s in sources if not isinstance(s.get("archive", False), bool)]:
        msg = f"sources {bad_archive} in {path.as_posix()} need archive to be true or false"
        raise ValueError(msg)
    if bad_timeout := [
        s["id"]
        for s in sources
        if type(timeout := s.get("timeout_s", _BUDGET_S)) not in (int, float) or not 0 < timeout <= sys.float_info.max
    ]:
        msg = f"sources {bad_timeout} in {path.as_posix()} need timeout_s to be a positive finite number"
        raise ValueError(msg)
    for source in sources:
        _check_keys(source)
        _check_placement(source)
        _check_text(source)
        _check_url(source)
        _check_pin(source)
        _check_vintage(source)
        _check_format(source)
        _check_table_fields(source)
        _check_headers(source)
    return Manifest(
        sources,
        name=manifest.get("name"),
        output_format=manifest.get("output_format", "csv"),
        release_formats=tuple(manifest.get("release_formats", [])),
    )


def _check_ids(ids: list[str]) -> None:
    """Refuse ids that could not name their own file on every system."""
    # ASCII only: an id names files, and must mean the same file on every system.
    if bad := [i for i in ids if not re.fullmatch(r"[\w-]+", i, re.ASCII)]:
        msg = f"ids {bad} in sources.toml may hold only ASCII letters, digits, _ and -"
        raise ValueError(msg)
    if dupes := sorted(i for i, n in Counter(ids).items() if n > 1):
        msg = f"ids {dupes} appear more than once in sources.toml"
        raise ValueError(msg)
    # Windows and macOS file systems ignore case: Pudl.csv and pudl.csv are one file there.
    seen: dict[str, str] = {}
    for i in ids:
        if (first := seen.setdefault(i.casefold(), i)) != i:
            msg = (
                f"{first}: the id {i!r} in sources.toml differs from it only in case, "
                "so both name one file on Windows and macOS; rename one of them"
            )
            raise ValueError(msg)
        if _DEVICE.fullmatch(i):
            msg = f"{i}: the id names a device on Windows, not a file; rename it, as {i}_data"
            raise ValueError(msg)


def _check_keys(source: Source) -> None:
    """Refuse an unknown key close to an optional one, such as `sha265`: as typed, the source is silently unpinned.

    Other unknown keys are kept, for a project's own reader.
    """
    for key in sorted(source.keys() - _SOURCE_KEYS):
        if close := difflib.get_close_matches(key.lower(), _NEAR_MISS_KEYS, n=1, cutoff=0.8):
            msg = f"{source['id']}: {key!r} is not a sources.toml key; did you mean {close[0]}?"
            raise ValueError(msg)


def _check_placement(source: Source) -> None:
    """Refuse a project-wide key that an appended line put in the last [[source]] table, where it does nothing."""
    for key in ("output_format", "release_formats"):
        if key in source:
            msg = f"source {source['id']!r} in sources.toml sets {key}; put it above the first [[source]]"
            raise ValueError(msg)


def _check_text(source: Source) -> None:
    """Refuse a control character: manifest text reaches the terminal, where an ESC could rewrite the screen."""
    if _CONTROL.search("\n".join(_texts(source))):  # one search: a line break is allowed text
        msg = f"{source['id']}: sources.toml text may not hold a control character other than a tab or line break"
        raise ValueError(msg)


def _texts(value: object) -> Iterator[str]:
    """Every string in `value`, a key of a table or an item of an array as well."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from _texts(item)
    elif isinstance(value, list):
        for item in value:
            yield from _texts(item)


def printable(text: str) -> str:
    r"""`text` on one line, with each control character shown as an escape, such as `\x1b` or `\r`."""
    return _UNPRINTABLE.sub(lambda match: match[0].encode("unicode_escape").decode(), text)


def _check_url(source: Source) -> None:
    """Refuse a user name or password in a url, and non-ASCII outside the host of the url fetch sends.

    url is logged and terms_url published with the dataset.
    """
    for key, fix in (
        ("url", 'send it in a header from an environment variable, as headers = { Authorization = "env:NAME" }'),
        ("terms_url", "remove it"),
    ):
        url = source.get(key)
        # The "@" first: urlsplit on every url is most of a large manifest's load time.
        if not isinstance(url, str) or _USERINFO_END not in url or urlsplit(url).username is None:
            continue
        msg = f"{source['id']}: the {key} in sources.toml holds a user name or password; {fix}"
        raise ValueError(msg)
    url = source.get("url")
    # The request line is ASCII; only the host is IDNA-encoded by the fetch.
    if isinstance(url, str) and not url.isascii() and not "".join(urlsplit(url)[2:]).isascii():
        msg = (
            f"{source['id']}: the url in sources.toml holds a character that is not ASCII outside its host; "
            "percent-encode it as UTF-8, as d%C3%A4.csv for dä.csv"
        )
        raise ValueError(msg)


def _check_output_format(output_format: str) -> None:
    """Refuse unsupported table output formats before writing any files."""
    if output_format not in ("csv", "parquet"):
        msg = "output_format must be 'csv' or 'parquet'"
        raise ValueError(msg)


def _check_name(name: object) -> None:
    """Refuse a package `name` Data Package readers would not accept; None is unset."""
    if name is not None and not (isinstance(name, str) and _PACKAGE_NAME.fullmatch(name)):
        msg = f"name in sources.toml must be lower case letters, digits, '.', '_' or '-', as 'co2-annual', not {name!r}"
        raise ValueError(msg)


def _check_release_formats(formats: object) -> None:
    """Refuse a `release_formats` that is not a list of known formats, each named once."""
    if not (
        isinstance(formats, list) and all(f in RELEASE_FORMATS for f in formats) and len(set(formats)) == len(formats)
    ):
        msg = f"release_formats in sources.toml must list each of {list(RELEASE_FORMATS)} at most once"
        raise ValueError(msg)


def init(path: Path = MANIFEST) -> None:
    """Write a starter sources.toml at `path`: the schema line and one commented example source.

    Raises FileExistsError when `path` exists, which is never overwritten.
    """
    try:
        with path.open("x", encoding="utf-8") as fh:
            fh.write(_STARTER)
    except FileExistsError as error:
        msg = f"{path.as_posix()} already exists; not overwriting it"
        raise FileExistsError(msg) from error


def select(sources: list[Source], only: Collection[str] | None) -> list[Source]:
    """The sources whose ids are in `only`, in manifest order, or all of them when `only` is None.

    Raises ValueError for an id the manifest does not have.
    """
    if only is None:
        return sources
    if isinstance(only, str):  # a str is a Collection of its characters
        msg = f"only takes a list of ids, not the string {only!r}"
        raise TypeError(msg)
    if unknown := sorted(set(only) - {s["id"] for s in sources}):
        msg = f"ids {unknown} are not in sources.toml"
        raise ValueError(msg)
    return [s for s in sources if s["id"] in only]


def runnable(sources: list[Source], only: Collection[str] | None) -> list[Source]:
    """The implemented sources of `select(sources, only)`, for fetch and build.

    Raises ValueError when `only` names an unimplemented source, which would otherwise be skipped
    without a word.
    """
    chosen = select(sources, only)
    if only is not None and (idle := [s["id"] for s in chosen if s.get("status") != IMPLEMENTED]):
        msg = f'ids {idle} are unimplemented; set status = "implemented" to fetch or build them'
        raise ValueError(msg)
    return implemented(chosen)


def _check_format(source: Source) -> None:
    if (fmt := source.get("format")) is not None and fmt not in (*_FORMATS, FILE_FORMAT):
        msg = f"{source['id']}: format in sources.toml must be one of {sorted([*_FORMATS, FILE_FORMAT])}, not {fmt!r}"
        raise ValueError(msg)


def _check_table_fields(source: Source) -> None:
    if (fields := source.get("table_fields")) is None:
        return
    sid = source["id"]
    url = source.get("url")
    if source.get("format") != FILE_FORMAT or (
        isinstance(url, str) and posixpath.splitext(urlsplit(url).path)[1][1:].lower() not in FILE_TABLE_MEDIA_TYPES
    ):
        msg = f'{sid}: table_fields needs format = "file" and a .csv or .parquet URL'
        raise ValueError(msg)
    if not isinstance(fields, list) or not fields:
        msg = f"{sid}: table_fields must be a nonempty array of fields"
        raise ValueError(msg)
    seen: set[str] = set()
    for field in fields:
        if not (
            isinstance(field, dict)
            and not field.keys() - {"name", "type", "description"}
            and isinstance(field.get("name"), str)
            and field["name"]
            and field.get("type") in _TABLE_FIELD_TYPES
            and isinstance(description := field.get("description", ""), str)
        ):
            msg = f"{sid}: table_fields entry {field!r} needs a name, a Table Schema type and optional text description"
            raise ValueError(msg)
        name = field["name"]
        try:
            name.encode()
            description.encode()
        except UnicodeEncodeError as error:
            msg = f"{sid}: table_fields name and description must be valid UTF-8 text"
            raise ValueError(msg) from error
        if name in seen:
            msg = f"{sid}: table_fields repeats column {name!r}"
            raise ValueError(msg)
        seen.add(name)


def _check_headers(source: Source) -> None:
    """Each extra request header takes its value from an environment variable, never a literal, and goes over https."""
    headers = source.get("headers", {})
    if not isinstance(headers, dict):
        msg = f"{source['id']}: headers in sources.toml must be a table"
        raise ValueError(msg)  # noqa: TRY004  # a manifest error: the CLI reports ValueError as one line
    url = source.get("url")
    # The same test as the schema's pattern, so the two accept the same manifests.
    if source.get("headers") is not None and isinstance(url, str) and not url.lower().startswith("https:"):
        msg = f"{source['id']}: headers in sources.toml need an https url, so the values are never sent in clear text"
        raise ValueError(msg)
    for name, value in headers.items():
        if name.lower() in _RESERVED_HEADERS:
            msg = f"{source['id']}: sourceledger sets the {name} header itself"
            raise ValueError(msg)
        if not (isinstance(value, str) and _ENV_REF.fullmatch(value)):
            msg = (
                f'{source["id"]}: header {name} must name an environment variable, as "env:NAME"; '
                "never write a secret into sources.toml"
            )
            raise ValueError(msg)


def _check_pin(source: Source) -> None:
    """Normalize a `sha256` pin to lower case, as `sha256sum` prints it, and reject one that is not a SHA-256."""
    if (pin := source.get("sha256")) is None:
        return
    if not (isinstance(pin, str) and _SHA256.fullmatch(pin.lower())):
        msg = f"{source['id']}: sha256 in sources.toml must be 64 hexadecimal characters"
        raise ValueError(msg)
    source["sha256"] = pin.lower()


def _check_vintage(source: Source) -> None:
    """Refuse the old key `release`: kept as an unknown key, it would leave the vintage "not stated"."""
    if source.get("release") is not None:
        msg = f"{source['id']}: `release` in sources.toml is now `vintage`; rename it"
        raise ValueError(msg)


def _vintage(source: Source) -> str:
    # str(): a TOML date (`vintage = 2024-06-01`) loads as a datetime.date.
    return str(source.get("vintage", "not stated"))


def implemented(sources: list[Source]) -> list[Source]:
    """The sources the pipeline reads."""
    return [s for s in sources if s.get("status") == IMPLEMENTED]


def raw_name(source: Source) -> str:
    """The raw file's name: the source id plus the URL's extension, e.g. `example-co2.csv`."""
    return source["id"] + PurePosixPath(urlsplit(source["url"]).path).suffix


def output_name(source: Source, output_format: str) -> str:
    """The built file's name; an unimplemented source may have no URL yet."""
    return (
        raw_name(source)
        if source.get("format") == FILE_FORMAT and source.get("url")
        else f"{source['id']}.{output_format}"
    )
