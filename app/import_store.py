"""Run·dere — an uploaded file waiting for its owner to confirm the import
(SPEC-13 §7.7).

Between the preview and the confirmation the file stays on disk, beside the
person's archives: `<TX_EXPORT_DIR>/<user id>/import-<kind>-<token>.zip`, for
the server's user only. Being in that folder, it goes with the account
(app/account_purge.py) with nothing more to remember.

- **Own-only.** It is found by looking in the person's own folder for a file
  with the token's name. Text from a request is compared, never joined to a path.
- **One per person and kind.** A new upload replaces the last.
- **Short-lived.** It can be used for an hour. It is removed when the import is
  confirmed or cancelled, and an expired one by the next upload to this server or
  the daily job, whichever comes first.
"""
from __future__ import annotations

import os
import re
import secrets
import time
from pathlib import Path

from app.archive_jobs import _private_folder, _remove, folder_for, root
from app.config import settings

UPLOAD_PATH = "/trips/import"            # the one path with TX_IMPORT_MAX_MB (app/main.py)
TTL = 60 * 60
_NAME = re.compile(r"import-([a-z]+)-([0-9a-f]{32})\.(zip|taken)")


class TooLarge(ValueError):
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


def save(user_id: str, kind: str, source) -> str:
    """Keep an uploaded file (a binary file object) and return its token.
    Raises TooLarge past TX_IMPORT_MAX_MB, whatever the request declared."""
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
        earlier = _own(user_id, kind)
        os.replace(part, final)
    except BaseException:
        _remove(part)
        raise
    for path in earlier.values():
        _remove(path)
    return token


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
    try:
        os.replace(taken, taken.with_suffix(".zip"))
    except FileNotFoundError:
        pass


def discard(path: Path) -> None:
    _remove(path)


def sweep(*, dry_run: bool = False) -> int:
    """Remove every expired file, whoever's. Returns how many."""
    base, count = root(), 0
    if not base.is_dir():
        return 0
    for path in base.glob("*/import-*"):
        if _NAME.fullmatch(path.name) and _expired(path):
            count += 1
            if not dry_run:
                _remove(path)
    return count
