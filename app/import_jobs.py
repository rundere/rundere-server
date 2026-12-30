"""Run·dere — importing an account in the background (SPEC-13 §7, D-275).

An account with 300 trips takes longer than a request may, so it runs like an
archive's build (app/archive_jobs.py): one import at a time per person, and one server
process (SPEC-13 §2.5). One works at a time on the server too, and between two steps it
gives another person's import a turn, so 5,000 files to scan don't keep everyone waiting.

**How far it is** is a file, `import-run.json`, beside the person's archives and for
the server's user only. It is written after every step and holds what they chose, what
was made and what wasn't, so the summary can be read later. Being in that folder it
goes with the account, with no table to remember. It is deleted when the person says
they're done with it, by the next import, or after 30 days.

**Stopped half-way** (a restart, a full disk): what was made is there, and "Carry on"
does the rest. `origins` says which rows are done, so nothing doubles.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import traceback
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path

from sqlalchemy import func
from sqlalchemy.orm import Session

from app import archive_import, archive_rows, import_store
from app.archive_jobs import SPACE_MARGIN, _free_bytes, _remove, folder_for, root
from app.archive_read import DAMAGED, BadArchive
from app.db import SessionLocal
from app.models import (TripActivity, TripBudgetItem, TripExpense, TripExpenseComment, User)

log = logging.getLogger("rundere.import")

KIND = "account"
KEEP_SECONDS = 30 * 24 * 60 * 60          # D-295
RUNNING, STOPPED, DONE = "running", "stopped", "done"
_FILE = "import-run.json"
NAMED = 50                               # left-out trips the summary names; the rest are a number

WORKERS = 3                              # imports under way: each has its plan in memory
_EXECUTOR = ThreadPoolExecutor(max_workers=WORKERS, thread_name_prefix="tx-import")
_LOCK = threading.Lock()
_LIVE: set[str] = set()                  # user ids importing in THIS process


_CHECKING = threading.Lock()             # one archive is checked at a time: it costs a core
CHECK_WAIT = 30


class _Turns:
    """A lock that is handed on in the order people asked for it."""

    def __init__(self):
        self._changed, self._queue = threading.Condition(), deque()

    def take(self) -> None:
        me = object()
        with self._changed:
            self._queue.append(me)
            self._changed.wait_for(lambda: self._queue[0] is me)

    def give(self) -> None:
        with self._changed:
            self._queue.popleft()
            self._changed.notify_all()

    def pass_on(self) -> None:
        """Let whoever waits go first. Never called with a transaction open."""
        if len(self._queue) > 1:
            self.give()
            self.take()


_TURNS = _Turns()


class Busy(RuntimeError):
    """This person's last import is still running."""


class ServerBusy(RuntimeError):
    """Someone else's archive is being checked right now."""


def check(user_id: str, path: Path) -> import_store.Found:
    """What app/import_store.py runs on an upload before it keeps it. The preview is
    made here, once: its page is opened as often as someone likes."""
    if not _CHECKING.acquire(timeout=CHECK_WAIT):
        raise ServerBusy
    try:
        plan = archive_rows.check(path, import_store.max_bytes())
        with SessionLocal() as session:
            return import_store.Found(
                archive_import.preview(session, session.get(User, user_id), plan), plan)
    except Exception as ex:
        if isinstance(ex, BadArchive) or archive_import.outage(ex):
            raise
        # Only a file could do this, and its page would do it again each time.
        log.error("import: an archive couldn't be checked (%s)\n%s", type(ex).__name__,
                  "".join(traceback.format_tb(ex.__traceback__)))
        raise BadArchive(DAMAGED) from None
    finally:
        _CHECKING.release()


def no_room(declared: str | None) -> bool:
    """Is the disk too full for this upload? It is on it twice for a moment."""
    size = int(declared) if declared and declared.isdigit() else import_store.max_bytes()
    try:
        return _free_bytes() < 2 * min(size, import_store.max_bytes()) + SPACE_MARGIN
    except OSError:
        return True


# --------------------------------------------------------------------------- how far it is
def _path(user_id: str) -> Path:
    return folder_for(user_id) / _FILE


def state(user_id: str) -> dict | None:
    """The person's last import, or None. One that says it is running, when
    nothing here runs it, was stopped by a restart."""
    try:
        doc = json.loads(_path(user_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    with _LOCK:
        live = user_id in _LIVE
    if doc["status"] == RUNNING and not live:
        doc["status"] = STOPPED
    doc["can_go_on"] = doc["status"] != RUNNING and _waiting(user_id, doc["token"]) is not None
    return doc


def _waiting(user_id: str, token: str) -> Path | None:
    """The archive of a stopped import, wherever the stop left it."""
    path = import_store.find(user_id, KIND, token)
    if path is not None:
        return path
    taken = folder_for(user_id) / f"import-{KIND}-{token}.taken"         # the state's own token
    return taken if taken.is_file() else None


def forget(user_id: str) -> None:
    """The person is done with the summary, and with a file they won't carry on with."""
    doc = state(user_id)
    if doc is None or doc["status"] == RUNNING:
        return
    if (path := _waiting(user_id, doc["token"])) is not None:
        import_store.discard(path)
    _remove(_path(user_id))


def sweep(*, dry_run: bool = False) -> int:
    """Delete summaries nobody has looked after for 30 days (the daily job)."""
    base, count = root(), 0
    if not base.is_dir():
        return 0
    for path in base.glob(f"*/{_FILE}"):
        with _LOCK:
            live = path.parent.name in _LIVE
        if not live and time.time() - path.stat().st_mtime > KEEP_SECONDS:
            count += 1
            if not dry_run:
                _remove(path)
    return count


# --------------------------------------------------------------------------- starting
def launch(user_id: str, token: str, choices: archive_import.Choices, *,
           proven: bool = False) -> bool:
    """Start the import of the file waiting as `token`. False when it isn't there
    any more. Raises Busy. `proven`: whether the session that starts it showed more than
    the password (`second_step.proven_session`), for whom it brings into a household
    (SPEC-17 §3.2). Kept with the import: whoever carries it on can't make it surer."""
    with _LOCK:
        if user_id in _LIVE:
            raise Busy
        _LIVE.add(user_id)
    try:
        path = import_store.find(user_id, KIND, token)
        notes = import_store.notes(path) if path is not None else None
        taken = import_store.take(user_id, KIND, token) if notes is not None else None
        if taken is None:
            _done_with(user_id)
            return False
        doc = {"token": token, "status": RUNNING, "choices": choices.dump(), "proven": proven,
               "started": int(time.time()), "trips_to_do": len(choices.trips | choices.copies), "did": {},
               "people": {}, "trips": [], "failed": [], "notes": [], "totals": {}, "values": [],
               "from": {k: notes[k] for k in ("username", "exported_at")}}
        import_store.hold(token)
        _save(user_id, doc)
        _EXECUTOR.submit(_execute, user_id, taken, doc)
    except BaseException as ex:
        import_store.release(token)
        _done_with(user_id)
        if isinstance(ex, archive_import.Stopped):
            return False
        raise
    return True


def carry_on(user_id: str) -> bool:
    """Go on with an import that stopped, or try the trips that failed again."""
    doc = state(user_id)
    if doc is None or not doc.pop("can_go_on"):
        return False
    with _LOCK:
        if user_id in _LIVE:
            raise Busy
        _LIVE.add(user_id)
    try:
        path = _waiting(user_id, doc["token"])
        if path is None or import_store.notes(path) is None:
            _done_with(user_id)
            return False
        taken = path.with_suffix(".taken")
        os.replace(path, taken)
        import_store.hold(doc["token"])
        doc.update(status=RUNNING, failed=[], notes=[],
                   # What was made stays counted. Everything else is looked at again.
                   did={kind: {k: n for k, n in row.items()
                               if kind == "in_trips" or k in ("added", "matched", "household", "copied")}
                        for kind, row in doc["did"].items()})
        _save(user_id, doc)
        _EXECUTOR.submit(_execute, user_id, taken, doc)
    except BaseException as ex:
        import_store.release(doc["token"])
        _done_with(user_id)
        if isinstance(ex, archive_import.Stopped):
            return False
        raise
    return True


def _done_with(user_id: str) -> None:
    with _LOCK:
        _LIVE.discard(user_id)


def _save(user_id: str, doc: dict) -> None:
    """The upload made the folder. Without one the account was deleted meanwhile, and
    making it again would keep the names of its trips for good (§3.5)."""
    try:
        import_store.write_private(_path(user_id), doc)
    except FileNotFoundError:
        raise archive_import.Stopped from None


# --------------------------------------------------------------------------- the worker
def _execute(user_id: str, taken: Path, doc: dict) -> None:
    """The worker body, in its own session. Directly callable in tests."""
    _TURNS.take()
    try:
        _run(user_id, taken, doc)
    finally:
        _TURNS.give()
        import_store.release(doc["token"])
        _done_with(user_id)


def _run(user_id: str, taken: Path, doc: dict) -> None:
    def step() -> None:
        _save(user_id, doc)
        import_store.touch(taken)        # a restart finds it recent, and can go on
        _TURNS.pass_on()
    try:
        plan = import_store.plan(taken)
        if plan is None:
            raise BadArchive(DAMAGED)
        with SessionLocal() as session, archive_rows.open_archive(
                taken, import_store.max_bytes()) as reader:
            archive_import.Import(session, user_id, reader, plan,
                                  archive_import.Choices.load(doc["choices"]), doc, step).run()
            session.expunge_all()
            doc["counts"] = tally(session, session.get(User, user_id), plan, doc)
            session.rollback()
        doc["status"] = DONE
        _save(user_id, doc)
        if doc["failed"]:                # they can try those again for an hour
            import_store.touch(taken)
            import_store.put_back(taken)
        else:
            import_store.discard(taken)
        log.info("import: finished (%d trips, %d failed)", len(doc["trips"]), len(doc["failed"]))
    except archive_import.Stopped:       # the account is gone, or about to be
        import_store.discard(taken)
        _remove(_path(user_id))
        try:
            folder_for(user_id).rmdir()  # only if empty
        except OSError:
            pass
    except Exception as ex:
        # Where, never what: an error's text can hold the values it was given (§7.7).
        log.error("import: stopped (%s)\n%s", type(ex).__name__,
                  "".join(traceback.format_tb(ex.__traceback__)))
        if isinstance(ex, BadArchive):   # it passed once; the disk changed it
            import_store.discard(taken)
        try:
            doc["status"] = STOPPED
            _save(user_id, doc)
        except (OSError, archive_import.Stopped):    # a full disk: the old state reads as stopped
            pass


# --------------------------------------------------------------------------- the counts, both sides (§7.5)
def tally(session: Session, user: User, plan: dict, doc: dict) -> dict:
    """What the archive holds and what of it is here now, asked of the database
    and not of what the import thinks it did."""
    here = archive_import.Here(session, user, plan)
    # Where they have a second copy, that is the one made from this archive (D-295).
    trips = {local: t for t in plan["trips"]
             if (local := here.copy("trip", t["id"]) or here.find("trip", t["id"])[0])}
    ids = list(trips)
    here_now = {t["id"] for t in trips.values()}
    unfit = [{"name": t["name"], "why": t["problem"]} for t in plan["trips"]
             if t["problem"] and t["id"] not in here_now]

    def count(model, *where) -> int:
        return sum(session.query(func.count()).select_from(model)
                   .filter(model.trip_id.in_(ids[at:at + 500]), *where).scalar()
                   for at in range(0, len(ids), 500))
    rows = [("Trips you own", len(plan["trips"]), len(trips)),
            ("Timeline items", sum(t["items"] for t in plan["trips"]), count(TripActivity)),
            ("Expenses", sum(t["expenses"] for t in plan["trips"]),
             count(TripExpense, TripExpense.owner_id == user.id)),
            ("Planned costs", sum(t["planned_costs"] for t in plan["trips"]),
             count(TripBudgetItem, TripBudgetItem.owner_id == user.id)),
            ("Your comments on costs", sum(t["comments"] for t in plan["trips"]),
             count(TripExpenseComment, TripExpenseComment.author_id == user.id))]
    for kind, label in (("journal", "Journal entries"), ("place", "Saved places"),
                        ("list", "Place lists"), ("document", "Files"),
                        ("capture", "Captures in review"), ("inventory", "Packing inventory"),
                        ("template", "Packing templates"), ("bag", "Bags")):
        ids_there = plan["ids"][kind]
        # A file already removed there has only its name in the archive.
        there = plan["count"]["stored"] if kind == "document" else len(ids_there)
        rows.append((label, there, sum(1 for i in ids_there if here.find(kind, i)[0])))
    totals: dict[str, list[Decimal]] = {}
    for t in trips.values():
        for currency, amount in t["totals"].items():
            totals.setdefault(currency, [Decimal(0), Decimal(0)])[0] += Decimal(amount)
    for at in range(0, len(ids), 500):
        for currency, amount in session.query(TripExpense.currency, TripExpense.amount).filter(
                TripExpense.trip_id.in_(ids[at:at + 500]), TripExpense.kind == "expense",
                TripExpense.owner_id == user.id):
            totals.setdefault(currency, [Decimal(0), Decimal(0)])[1] += Decimal(amount)
    return {"rows": [list(r) for r in rows if r[1] or r[2]],
            "leaving": archive_import.leaving(session, plan, here),
            "unfit": unfit[:NAMED], "unfit_more": len(unfit[NAMED:]),
            "totals": [[c, str(a), str(b)] for c, (a, b) in sorted(totals.items())],
            "hidden": sum(t["hidden"] for t in trips.values()),
            "shared": plan["shared"], "not_read": plan["count"]["not_read"]}
