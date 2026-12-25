"""Run·dere — an uploaded file waiting for its owner to confirm the import
(SPEC-13 §7.7).

Between the preview and the confirmation the file stays on disk, beside the
person's archives: `<TX_EXPORT_DIR>/<user id>/import-<kind>-<token>.zip`, for
the server's user only. Being in that folder, it goes with the account
(app/account_purge.py) with nothing more to remember.

- **What the check found** can wait beside it, so a preview of a whole account doesn't
  read all of it again: `import-<kind>-<token>.json` is what the page shows, and small;
  `.plan` is the rest, which only the import reads. Both go when the file does.
- **Own-only.** It is found by looking in the person's own folder for a file
  with the token's name. Text from a request is compared, never joined to a path.
- **One per person and kind.** A new upload replaces the last, once it has passed
  its checks. One upload at a time (`uploading`), from the first byte.
- **Short-lived.** It can be used for an hour. It is removed when the import is
  confirmed or cancelled, and an expired one by the next upload to this server or
  the daily job, whichever comes first.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from app.archive_jobs import _private_folder, _remove, folder_for, root
from app.config import settings

UPLOAD_PATH = "/trips/import"            # a trip file (D-276)
ACCOUNT_PATH = "/account/import"         # a whole account's archive (D-275)
UPLOAD_PATHS = (UPLOAD_PATH, ACCOUNT_PATH)           # the ones with TX_IMPORT_MAX_MB (app/main.py)
TTL = 60 * 60
_NAME = re.compile(r"import-([a-z]+)-([0-9a-f]{32})\.(zip|taken|json|plan)")
_BESIDE = (".json", ".plan")


class TooLarge(ValueError):
    pass


class Busy(RuntimeError):
    """This person is already sending a file, or looking at one."""


@dataclass
class Found:
    """What a check can return, to be kept beside the file."""
    notes: dict                          # for the page
    plan: dict                           # for the import; can be many times the upload


_uploading: set[str] = set()             # user ids; one server process (Dockerfile)
_in_use: set[str] = set()                # tokens a background import is reading
_lock = threading.Lock()
_looking: set[str] = set()               # user ids whose preview is being made
_looked = threading.Condition()


@contextmanager
def uploading(user_id: str) -> Iterator[None]:
    """Hold the person's one upload, or raise Busy. It doesn't wait: waiting
    requests would each keep a worker and a file."""
    with _lock:
        if user_id in _uploading:
            raise Busy
        _uploading.add(user_id)
    try:
        yield
    finally:
        with _lock:
            _uploading.discard(user_id)


@contextmanager
def looking(user_id: str, wait: float) -> Iterator[None]:
    """Hold the person's one preview, or raise Busy after `wait` seconds."""
    with _looked:
        if not _looked.wait_for(lambda: user_id not in _looking, timeout=wait):
            raise Busy
        _looking.add(user_id)
    try:
        yield
    finally:
        with _looked:
            _looking.discard(user_id)
            _looked.notify_all()


def hold(token: str) -> None:
    """Keep `sweep` away from a file that a background import waits for or reads."""
    _in_use.add(token)


def release(token: str) -> None:
    _in_use.discard(token)


def touch(path: Path) -> None:
    """Start the file's hour again. It may be gone, with its account."""
    for p in (path, *map(path.with_suffix, _BESIDE)):
        try:
            os.utime(p)
        except FileNotFoundError:
            pass


def max_bytes() -> int:
    return settings.import_max_mb * 1024 * 1024


def _expired(path: Path) -> bool:
    try:
        return time.time() - path.stat().st_mtime > TTL
    except FileNotFoundError:
        return True


def _own(user_id: str, kind: str) -> dict[str, Path]:
    """token -> file, for this person's waiting files of a kind."""
    folder = folder_for(user_id)
    out = {}
    if folder.is_dir():
        for path in folder.iterdir():
            m = _NAME.fullmatch(path.name)
            if m and m[1] == kind and m[3] == "zip":
                out[m[2]] = path
    return out


def save(user_id: str, kind: str, source, check: Callable[[Path], object]) -> str:
    """Keep an uploaded file (a binary file object) and return its token.
    Raises TooLarge past TX_IMPORT_MAX_MB, whatever the request declared, and
    whatever `check(path)` raises. Until it passes, nobody can find the file and
    the one before it stays. A `Found` that `check` returns is kept beside it."""
    sweep()
    folder = _private_folder(user_id)
    token = secrets.token_hex(16)
    final = folder / f"import-{kind}-{token}.zip"
    part = final.with_suffix(".part")    # a stray one is swept by archive_jobs
    size = 0
    try:
        with os.fdopen(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as out:
            while chunk := source.read(1024 * 1024):
                size += len(chunk)
                if size > max_bytes():
                    raise TooLarge
                out.write(chunk)
        found = check(part)
        if isinstance(found, Found):
            write_private(final.with_suffix(".plan"), found.plan)
            write_private(final.with_suffix(".json"), found.notes)
        os.replace(part, final)
    except BaseException:
        discard(part)
        raise
    for other, path in _own(user_id, kind).items():
        if other != token:
            discard(path)
    return token


def write_private(path: Path, doc: dict) -> None:
    """Write `doc` as JSON for the server's user only, whole or not at all."""
    part = path.with_name(path.name + ".part")       # not the upload's own .part
    with os.fdopen(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w",
                   encoding="utf-8") as out:
        json.dump(doc, out, ensure_ascii=False)
    os.replace(part, path)


def notes(path: Path) -> dict | None:
    """What the check found in this file, for its page, or None when that is gone."""
    return _beside(path, ".json")


def plan(path: Path) -> dict | None:
    """All that the check found, for the import."""
    return _beside(path, ".plan")


def _beside(path: Path, suffix: str) -> dict | None:
    try:
        return json.loads(path.with_suffix(suffix).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def find(user_id: str, kind: str, token: str) -> Path | None:
    path = _own(user_id, kind).get(token)
    return path if path is not None and not _expired(path) else None


def waiting(user_id: str, kind: str) -> str | None:
    """The token of the person's file still waiting, or None."""
    return next((t for t, p in _own(user_id, kind).items() if not _expired(p)), None)


def take(user_id: str, kind: str, token: str) -> Path | None:
    """Claim the file for one import: a second confirmation of it finds nothing.
    Then `discard` it, or `put_back` if the import failed."""
    path = find(user_id, kind, token)
    if path is None:
        return None
    taken = path.with_suffix(".taken")
    try:
        os.replace(path, taken)
    except FileNotFoundError:            # the other request was first
        return None
    return taken


def put_back(taken: Path) -> None:
    """Let the person try again, unless they have sent another file since."""
    back = taken.with_suffix(".zip")
    try:
        os.replace(taken, back)
    except FileNotFoundError:
        return
    m = _NAME.fullmatch(back.name)
    if m and set(_own(back.parent.name, m[1])) - {m[2]}:
        discard(back)


def discard(path: Path) -> None:
    for p in (path, *map(path.with_suffix, _BESIDE)):
        _remove(p)


def sweep(*, dry_run: bool = False) -> int:
    """Remove every expired file, whoever's. Returns how many."""
    base, count = root(), 0
    if not base.is_dir():
        return 0
    for path in base.glob("*/import-*"):
        m = _NAME.fullmatch(path.name)
        if m and m[2] not in _in_use and _expired(path):
            count += m[3] in ("zip", "taken")            # the others are what was found in it
            if not dry_run:
                _remove(path)
    return count
