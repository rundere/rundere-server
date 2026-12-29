"""Run·dere — reading an uploaded archive or trip file (SPEC-13 §7.7).

The file is hostile until proven otherwise. This module opens a zip, decides
what in it may be looked at, and hands back plain JSON that has passed every
check that doesn't need the database. It writes nothing and knows nothing about
trips: the trip file (D-276, app/trip_file.py) and the account import (D-275)
give it their own paths, schemas and limits.

The order, every time (`Reader`):

1. **The zip.** At most `max_entries` entries, counted from the bytes of the
   file and not from its own figures. No duplicate, encrypted or oddly
   compressed entries, and no name that points outside the zip. Only paths the
   caller knows are ever read, and no name in the zip is ever a path on disk.
2. **The manifest.** The format, then its version, so a file from a newer
   Run·dere gets a useful answer rather than a schema error.
3. **Checksums** of every known file, before any of them is parsed. Unpacked
   bytes are counted as they come out, against a total and a ratio.
4. **JSON**, with limits on size, number of values and depth; then the schema.

A field or a file this server doesn't know is left out and counted, because
adding one keeps the format's version (§2.3). Everything else wrong with a file
is a `BadArchive`, whose message is ours, for the person, and never quotes the
file.
"""
from __future__ import annotations

import hashlib
import io
import json
import math
import re
import struct
import zipfile
import zlib
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import jsonschema

from app.archive import FORMAT, FORMAT_VERSION

MB = 1024 * 1024
MANIFEST = "manifest.json"
_SCHEMAS = Path(__file__).resolve().parent.parent / "schemas" / "archive" / "v1"
_CHUNK = 16 * 1024                       # also the most an entry can overstate its size by
# Each entry in a zip's directory starts with this, or zipfile refuses it.
_ENTRY_SIGNATURE = b"PK\x01\x02"
# The formats a Run·dere server writes. bzip2 and LZMA can ask for far more
# memory than the data they hold.
_METHODS = (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
# What zipfile and zlib raise on bytes that aren't what they claim to be.
_ZIP_ERRORS = (zipfile.BadZipFile, zlib.error, struct.error, EOFError, ValueError,
               NotImplementedError, RuntimeError, OverflowError, IndexError, KeyError,
               OSError)
_RELEASE = re.compile(r"[0-9]{1,4}(\.[0-9]{1,4}){1,2}")

NOT_OURS = "This isn't a file from Run·dere."
DAMAGED = "This file is damaged or was changed after it was made. Ask for a new one."
TOO_BIG = "This file holds more than this server accepts."


class BadArchive(ValueError):
    """The file can't be used. The message is for the person."""


@dataclass(frozen=True)
class Limits:
    max_entries: int = 10_000
    max_unpacked: int = 2048 * MB        # every file together, unpacked
    # Unpacked against the packed size of the entries we read, so padding or a
    # file we ignore buys nothing. Deflate reaches 1032; real JSON stays under
    # 30. A small file may unpack to `ratio_floor` regardless. This only turns the
    # plain bomb away early: deflate can hold blocks that say nothing, so a file
    # can be made to look less packed than it is. What bounds the work is
    # `max_unpacked`, `max_json` and `max_values`.
    max_ratio: int = 100
    ratio_floor: int = 1 * MB
    max_manifest: int = 8 * MB
    max_json: int = 64 * MB              # one JSON file
    max_values: int = 3_000_000          # values in one JSON file; each costs memory
    max_depth: int = 32


# --------------------------------------------------------------------------- JSON
def _no_repeats(pairs: list[tuple[str, object]]) -> dict:
    out = dict(pairs)
    if len(out) != len(pairs):           # two readers could each pick a different one
        raise ValueError("repeated key")
    return out


def _no_constants(name: str):
    raise ValueError(name)               # NaN and Infinity aren't JSON


def count_values(data: bytes) -> int:
    """At least as many values as JSON `data` holds: each follows one of these."""
    return sum(data.count(c) for c in (b",", b"[", b"{"))


def parse_json(data: bytes, limits: Limits, *, max_bytes: int | None = None):
    """`data` as JSON whose every string can be stored and every number is one."""
    if len(data) > (max_bytes or limits.max_json):
        raise BadArchive(TOO_BIG)
    # Before parsing: `[[],[],…]` would otherwise take 30 times its size in memory.
    if count_values(data) > limits.max_values:
        raise BadArchive(TOO_BIG)
    try:
        doc = json.loads(data.decode("utf-8"), object_pairs_hook=_no_repeats,
                         parse_constant=_no_constants)
    except (ValueError, RecursionError):
        raise BadArchive(DAMAGED) from None
    todo = [(doc, 1)]
    while todo:
        value, depth = todo.pop()
        if isinstance(value, (dict, list)):
            if depth > limits.max_depth:
                raise BadArchive(DAMAGED)
            if isinstance(value, dict):
                todo.extend((k, depth) for k in value)
                value = value.values()
            todo.extend((v, depth + 1) for v in value)
        elif isinstance(value, str):
            # Postgres stores neither a NUL nor half a surrogate pair.
            if "\x00" in value or not _encodes(value):
                raise BadArchive(DAMAGED)
        elif isinstance(value, float) and not math.isfinite(value):      # 1e999
            raise BadArchive(DAMAGED)
    return doc


def _encodes(text: str) -> bool:
    try:
        text.encode("utf-8")
        return True
    except UnicodeEncodeError:
        return False


# --------------------------------------------------------------------------- schemas
@lru_cache
def schema(name: str) -> dict:
    """`schemas/archive/v1/<name>.schema.json`. `name` is one of ours, never the file's."""
    return json.loads((_SCHEMAS / f"{name}.schema.json").read_text(encoding="utf-8"))


def _whole_pattern(validator, pattern, value, _schema):
    """`pattern` as JSON Schema means it. Python's `$` also matches before a
    final newline, and its `\\d` takes any script's digits."""
    if not validator.is_type(value, "string"):
        return
    if pattern.endswith("$"):
        pattern = pattern[:-1] + r"\Z"
    if not re.search(pattern, value, re.ASCII):
        yield jsonschema.ValidationError("not in the right form")


_Validator = jsonschema.validators.extend(jsonschema.Draft202012Validator,
                                          {"pattern": _whole_pattern})


def prune(doc, rules: dict) -> int:
    """Drop, in place, every field a strict schema doesn't name (§2.3: a reader
    ignores what it doesn't know). Returns how many. The archive's schemas nest
    with `properties` and `items` only, which is all this follows."""
    dropped = 0
    if isinstance(doc, dict):
        known = rules.get("properties", {})
        if rules.get("additionalProperties") is False:
            for key in [k for k in doc if k not in known]:
                del doc[key]
                dropped += 1
        for key, value in doc.items():
            if key in known:
                dropped += prune(value, known[key])
    elif isinstance(doc, list) and isinstance(rules.get("items"), dict):
        for value in doc:
            dropped += prune(value, rules["items"])
    return dropped


def check(doc, name: str) -> int:
    """Prune `doc` and hold it to the schema `name`. Returns how many fields
    this server didn't know. The error says where, never what was there."""
    rules = schema(name)
    dropped = prune(doc, rules)
    error = next(_Validator(rules).iter_errors(doc), None)
    if error is not None:
        where = "".join(f"[{p}]" if isinstance(p, int) else f".{p}"
                        for p in error.absolute_path).lstrip(".")
        raise BadArchive("Something in this file isn't in the form Run·dere uses"
                         + (f" ({where})." if where else "."))
    return dropped


# --------------------------------------------------------------------------- the zip
def _count_entries(path: Path, stop: int) -> int:
    """At least as many entries as zipfile would load, without loading them."""
    count, tail = 0, b""
    with open(path, "rb") as fh:
        while chunk := fh.read(MB):
            count += (tail + chunk).count(_ENTRY_SIGNATURE)
            if count > stop:
                break
            tail = chunk[-(len(_ENTRY_SIGNATURE) - 1):]
    return count


class _Counted(io.BufferedReader):
    """A file that knows how many bytes were read from it."""
    taken = 0

    def read(self, size=-1, /):
        data = super().read(size)
        self.taken += len(data)
        return data


def _unsafe(name: str) -> bool:
    return (not name or name.startswith("/") or "\\" in name or ":" in name
            or not name.isprintable() or any(p in ("", ".", "..") for p in name.split("/")))


class Reader:
    """An uploaded zip, open for reading. Use as a context manager.

    `upgrade(schema name, document)` may fill in what an older file lacks, before
    the schema is held to it (§7.4); it sees anything at all.
    `known(path)` says which paths the format names. `scope` is what the
    manifest must say it is (`"trip"`, or None for a whole account), and
    `manifest_schema` its schema."""

    def __init__(self, path: Path, *, known: Callable[[str], bool], scope: str | None,
                 manifest_schema: str, limits: Limits = Limits(),
                 upgrade: Callable[[str, object], None] = lambda name, doc: None):
        self._path, self._known, self._limits = path, known, limits
        self._scope, self._manifest_schema = scope, manifest_schema
        self._upgrade = upgrade
        self._unpacked: dict[str, int] = {}
        self.unknown = 0                 # files and fields this server doesn't know
        self.manifest: dict = {}
        self.files: dict[str, dict] = {}             # path -> its line in the manifest

    def __enter__(self) -> Reader:
        if _count_entries(self._path, self._limits.max_entries) > self._limits.max_entries:
            raise BadArchive(TOO_BIG)
        self._file = _Counted(io.FileIO(self._path))
        try:
            self._zip = zipfile.ZipFile(self._file)
        except _ZIP_ERRORS:
            self._file.close()
            raise BadArchive(NOT_OURS) from None
        try:
            self._entries = self._list()
            self._size = sum(i.compress_size for i in self._entries.values())
            self._read_manifest()
            self._verify()
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *exc) -> None:
        self._zip.close()
        self._file.close()               # zipfile leaves a file it was handed open

    def _list(self) -> dict[str, zipfile.ZipInfo]:
        out: dict[str, zipfile.ZipInfo] = {}
        seen: set[str] = set()
        for info in self._zip.infolist():
            # orig_filename: zipfile cuts a name at a NUL, and hides the rest.
            folder = info.orig_filename.endswith("/") and info.file_size == 0
            if (info.orig_filename in seen or info.filename in seen
                    or _unsafe(info.orig_filename[:-1] if folder else info.orig_filename)):
                raise BadArchive(DAMAGED)
            seen |= {info.orig_filename, info.filename}
            if folder:
                continue                 # what a zip tool adds; there is nothing in it
            if info.flag_bits & 0x1 or info.compress_type not in _METHODS:
                raise BadArchive(DAMAGED)
            if info.filename == MANIFEST or self._known(info.filename):
                out[info.filename] = info
            else:
                self.unknown += 1
        return out

    def _chunks(self, path: str, limit: int) -> Iterator[bytes]:
        """The entry's bytes as they unpack, counted against `limit` and against
        the whole file's total and ratio. A second read of an entry isn't
        counted twice. An entry must be as large packed as it says: the ratio
        is worked out from that."""
        seen = 0
        others = sum(n for p, n in self._unpacked.items() if p != path)
        allowed = min(self._limits.max_unpacked,
                      max(self._size * self._limits.max_ratio, self._limits.ratio_floor))
        try:
            with self._zip.open(self._entries[path]) as src:
                began = self._file.taken
                while chunk := src.read(_CHUNK):
                    seen += len(chunk)
                    if seen > limit or others + seen > allowed:
                        raise BadArchive(TOO_BIG)
                    yield chunk
                if self._file.taken - began < self._entries[path].compress_size:
                    raise BadArchive(DAMAGED)
        except BadArchive:
            raise
        except _ZIP_ERRORS:
            raise BadArchive(DAMAGED) from None
        self._unpacked[path] = max(seen, self._unpacked.get(path, 0))

    def _read_manifest(self) -> None:
        if MANIFEST not in self._entries:
            raise BadArchive(NOT_OURS)
        doc = parse_json(b"".join(self._chunks(MANIFEST, self._limits.max_manifest)),
                         self._limits, max_bytes=self._limits.max_manifest)
        if not isinstance(doc, dict) or doc.get("format") != FORMAT:
            raise BadArchive(NOT_OURS)
        version = doc.get("format_version")
        if type(version) is int and version > FORMAT_VERSION:
            made_by = doc.get("server_version")
            newer = (f"Run·dere {made_by}" if isinstance(made_by, str)
                     and _RELEASE.fullmatch(made_by) else "a newer Run·dere")
            raise BadArchive(f"This file was made by {newer}, in a format this server doesn't "
                             f"know yet. Update this server to "
                             + (f"{made_by} or later" if newer != "a newer Run·dere"
                                else "the latest release") + ", then try again.")
        if doc.get("scope") != self._scope:
            raise BadArchive(
                "This is a whole account's archive, not a trip file." if self._scope == "trip"
                else "This file holds one trip, not a whole account. Import it from Trips.")
        files = doc.get("files")
        if isinstance(files, list):
            # Before the schema: a newer server may list a kind of file we don't know.
            doc["files"] = [f for f in files if not isinstance(f, dict)
                            or not isinstance(f.get("path"), str) or self._known(f["path"])]
        self._upgrade(self._manifest_schema, doc)
        self.unknown += check(doc, self._manifest_schema)
        self.manifest = doc
        self.files = {f["path"]: f for f in doc["files"]}
        if (len(self.files) != len(doc["files"])
                or set(self.files) != set(self._entries) - {MANIFEST}):
            raise BadArchive(DAMAGED)                # listed twice, missing, or not listed

    def chunks(self, path: str) -> Iterator[bytes]:
        """A listed file's bytes. Raises at the end if they aren't the ones the
        manifest names, so use nothing before the iterator is exhausted."""
        listed = self.files[path]
        digest, size = hashlib.sha256(), 0
        for chunk in self._chunks(path, listed["bytes"]):
            digest.update(chunk)
            size += len(chunk)
            yield chunk
        if size != listed["bytes"] or digest.hexdigest() != listed["sha256"]:
            raise BadArchive(DAMAGED)

    def _verify(self) -> None:
        for path in self.files:
            for _ in self.chunks(path):
                pass

    def json(self, path: str, schema_name: str) -> dict:
        """A listed JSON file, held to its schema."""
        if self.files[path]["bytes"] > self._limits.max_json:
            raise BadArchive(TOO_BIG)
        doc = parse_json(b"".join(self.chunks(path)), self._limits)
        self._upgrade(schema_name, doc)
        self.unknown += check(doc, schema_name)
        return doc
