"""What an attack review of the archive import found (SPEC-13 §7.7, D-275), one test
each. A value the schemas allow and Run·dere never wrote may cost its own row or trip,
never a page, the job or the server.

The helpers are tests/test_archive_import.py's. Run: pytest tests/test_archive_import_attack.py
"""
import json
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

pytest.importorskip("fastapi")

from sqlalchemy.exc import OperationalError  # noqa: E402

from app import (account_purge, archive_import, authn, documents, import_jobs,  # noqa: E402
                 import_store, retention, trip_file)
from app import models as m  # noqa: E402
from app.db import SessionLocal  # noqa: E402
from test_archive_import import (THERE, _change, _counts, _files, _import, _lofoten, _offer,  # noqa: E402,F401
                                 _trip, _upload, _user, _web, env, sent)

HUGE = 10 ** 400                         # no float holds it


def _all(s, model, user):
    return s.query(model).filter_by(owner_id=user.id).all()


def _problem(c, data) -> str:
    """What the preview says is wrong with the one trip that was changed."""
    page = _offer(c, data)[1]
    assert page.count("Can't be brought over") == 1
    return page


# --------------------------------------------------------------------------- 1. a price of 250 MB
def test_a_price_tier_is_one_to_four(sent):
    def dear(d):
        d["discover"]["findings"][0]["items"][0]["price_tier"] = 250_000_000
    ada = _user()
    c = _web(ada)
    _problem(c, _change(sent["zip"], edit=_lofoten(dear)))
    # A row that got there some other way is no 250 MB page either.
    _import(ada, sent["zip"], c)
    from app.trips.routes import _item_view
    with SessionLocal() as s:
        item = s.query(m.DiscoveryItem).filter_by(user_id=ada.id).first()
        item.price_tier = 250_000_000
        assert _item_view(item, {})["price"] == "$$$$"
        item.price_tier = -3
        assert _item_view(item, {})["price"] == ""


# --------------------------------------------------------------------------- 2. how long a file is kept
def _long_ago(d):
    d["start_date"], d["end_date"] = "2021-05-01", "2021-05-09"


def _stored(user):
    with SessionLocal() as s:
        return [(d.id, documents.removal_date(s, d)) for d in _all(s, m.Document, user)
                if d.purged_at is None]


def test_a_file_of_an_old_trip_is_named_with_its_date_and_kept_for_30_days(sent):
    ada = _user()
    c = _web(ada)
    data = _change(sent["zip"], edit=_lofoten(_long_ago))
    until = datetime.now(timezone.utc).date() + timedelta(days=30)
    from app.trips.routes import fmt_date
    _, page, _ = _offer(c, data)
    index = json.loads(_files(data)["documents/index.json"])["documents"]
    stored = next(d["filename"] for d in index if d["path"])
    assert stored in page and fmt_date(until.isoformat()) in page
    _import(ada, data, c)
    summary = c.get("/account/import").text
    assert stored in summary and fmt_date(until.isoformat()) in summary
    assert _stored(ada) and all(day >= until for _, day in _stored(ada))
    with SessionLocal() as s:
        retention.purge_files(s, datetime.now(timezone.utc).date(), retention.Report(), dry_run=False)
    assert _stored(ada)                                  # the same night
    with SessionLocal() as s:
        retention.purge_files(s, until + timedelta(days=1), retention.Report(), dry_run=False)
    assert not _stored(ada)
    # The bytes are gone, so the summary may not count it as here.
    doc = _import(ada, data, c)
    assert next(r for r in doc["counts"]["rows"] if r[0] == "Files")[1:] == [1, 0]


def test_a_trip_that_comes_later_never_shortens_the_time_of_a_file(sent):
    ada = _user()
    c = _web(ada)
    now = datetime.now(timezone.utc)
    data = _change(sent["zip"], edit={**_lofoten(_long_ago), "documents/index.json": lambda d: [
        x.update(uploaded_at=now.strftime("%Y-%m-%dT%H:%M:%SZ")) for x in d["documents"]]})
    form = _offer(c, data)[2]
    _import(ada, data, c, drop=[k for k in form if k.startswith("trip-")])
    before = dict(_stored(ada))
    assert before and all(day > now.date() + timedelta(days=360) for day in before.values())
    _import(ada, data, c)
    with SessionLocal() as s:
        assert any(d.trip_id for d in _all(s, m.Document, ada))
    assert dict(_stored(ada)) == before


# --------------------------------------------------------------------------- 3. numbers no column holds
def _place(d):
    return {"lat": 1.0, "lon": 2.0, "label": "Here", "accuracy_m": HUGE}


def test_a_number_too_large_for_a_float_costs_its_trip_only(sent):
    c = _web(_user())
    _problem(c, _change(sent["zip"], edit=_lofoten(
        lambda d: d["expenses"][0].update(place=_place(d)))))


@pytest.mark.parametrize("path,edit,kind,model", [
    ("profile/packing.json", lambda d: d["inventory"][0].update(volume_l=HUGE), "inventory",
     m.InventoryItem),
    ("journal.json", lambda d: d["entries"][0].update(place=_place(d)), "journal", m.JournalEntry),
])
def test_a_number_too_large_for_a_float_costs_its_row_only(sent, path, edit, kind, model):
    ada = _user()
    doc = _import(ada, _change(sent["zip"], edit={path: edit}))
    assert doc["status"] == "done" and doc["did"][kind]["unfit"] == 1
    assert _trip(ada) is not None


def test_a_home_that_cannot_be_right_leaves_the_rest(sent):
    ada = _user()
    data = _change(sent["zip"], edit={
        "profile/traveller.json": lambda d: d["homes"][0].update(radius_km=HUGE)})
    doc = _import(ada, data)
    assert doc["status"] == "done" and doc["notes"]


def test_a_row_the_database_refuses_costs_only_itself(monkeypatch, sent):
    """Whatever the checks don't know of: the job must not stop there each time."""
    ada, real = _user(), archive_import.make

    def odd(model, **values):
        row = real(model, **values)
        if model is m.JournalEntry and values["body"] == "Cake for Ines":
            row.body = object()                          # nothing binds this
        return row
    monkeypatch.setattr(archive_import, "make", odd)
    doc = _import(ada, sent["zip"])
    assert doc["status"] == "done" and doc["did"]["journal"]["unfit"] == 1
    with SessionLocal() as s:
        assert len(_all(s, m.JournalEntry, ada)) == doc["did"]["journal"]["added"] > 0


def test_an_error_while_making_a_row_costs_only_that_row(monkeypatch, sent):
    ada, real = _user(), archive_import.when
    seen = []

    def odd(text):
        seen.append(text)
        if len(seen) == 1:
            raise ZeroDivisionError
        return real(text)
    c = _web(ada)
    at, _, form = _offer(c, sent["zip"])
    monkeypatch.setattr(archive_import, "when", odd)
    c.post(at, data=form)
    doc = import_jobs.state(ada.id)
    assert doc["status"] == "done"
    assert sum(row.get("unfit", 0) for row in doc["did"].values()) == 1


# --------------------------------------------------------------------------- 4. JSON of another shape
def test_journal_values_of_another_shape_leave_the_journal_open(sent):
    ada = _user()
    c = _web(ada)
    doc = _import(ada, _change(sent["zip"], edit={"journal.json": lambda d: [
        e.update(values={"tags": 5, "mood": {"a": [1]}}) for e in d["entries"]]}), c)
    assert doc["did"]["journal"]["added"] and c.get("/journal").status_code == 200


@pytest.mark.parametrize("topic,data", [
    ("research", {"summary": 3}), ("food", {"summary": {"a": 1}, "places": 4, "local_dishes": 2}),
    ("currency", {"currency": 5, "rates": {"NOK": 3}, "bases": 7, "date": 20}),
    ("currency", {"currency": "NOK", "rates": {"NOK": {"per_EUR": "x", "per_USD": [1]}}}),
    ("weather", {"high_c": "hot", "low_c": [1], "days": {}}), ("language", {"languages": 5}),
    ("language", {"languages": ["en", {"code": {}}]}),
    ("safety", {"safety": {"summary": 5, "advisories": [{"text": 5}]}, "transport": [1]}),
    ("research", {"history": [{"generated_at": 5, "body_md": 6, "sources": 7}], "agent": [1]}),
])
def test_a_finding_of_another_shape_leaves_its_trip_open(sent, topic, data):
    ada = _user()
    c = _web(ada)
    _import(ada, _change(sent["zip"], edit=_lofoten(lambda d: d["discover"]["findings"][0].update(
        topic=topic, data=data))), c)
    trip = _trip(ada)
    with SessionLocal() as s:
        fid = s.query(m.DiscoveryFinding).filter_by(user_id=ada.id, topic=topic).first().id
    for page in ("", "/costs", f"/finding/{fid}/edit", f"/finding/{fid}/calculator"):
        assert c.get(f"/trips/{trip.id}{page}").status_code == 200, page
    from app import api_v1
    with SessionLocal() as s:
        api_v1._finding_out(s.get(m.DiscoveryFinding, fid))


# --------------------------------------------------------------------------- 5. shares
@pytest.mark.parametrize("shares", [
    lambda e: e["shares"][0].update(amount="999.99"), lambda e: e.update(shares=[])])
def test_a_cost_whose_shares_do_not_add_up_is_refused(sent, shares):
    def edit(d):
        shares(next(e for e in d["expenses"] if e["kind"] == "expense"))
    _problem(_web(_user()), _change(sent["zip"], edit=_lofoten(edit)))


# --------------------------------------------------------------------------- 6. a small upload, a large plan
def test_looking_at_a_preview_reads_a_small_file(sent):
    def grow(d):
        first = d["entries"][0]
        d["entries"] = [{**first, "id": f"entry-{n:050d}", "origins": [
            {"server_id": THERE, "id": f"{n:020d}-{k}" + "x" * 40} for k in range(10)]}
            for n in range(6000)]
    ada = _user()
    c = _web(ada)
    at, page, _ = _offer(c, _change(sent["zip"], edit={"journal.json": grow}))
    assert "Journal entries: 6000" in page
    waiting = import_store.find(ada.id, "account", at.rsplit("/", 1)[1])
    assert waiting.with_suffix(".json").stat().st_size < 50_000


def test_one_preview_at_a_time_per_person(monkeypatch, sent):
    from app import import_routes
    ada, bea = _user(), _user("bea")
    c, other = _web(ada), _web(bea)
    at, _, _ = _offer(c, sent["zip"])
    theirs, _, _ = _offer(other, sent["zip"])
    monkeypatch.setattr(import_routes, "LOOK_WAIT", 0.05)
    with import_store.looking(ada.id, 1):
        assert c.get(at).status_code == 503
        assert other.get(theirs).status_code == 200
    assert c.get(at).status_code == 200


# --------------------------------------------------------------------------- 7. while a file is scanned
@pytest.mark.parametrize("gone", ["purged", "disabled", "deleting"])
def test_an_account_that_goes_during_a_scan_keeps_no_file(monkeypatch, sent, gone):
    ada = _user()

    def scan(*a):
        with SessionLocal() as s:
            if gone == "purged":
                account_purge.purge(s, ada.id)
            elif gone == "disabled":
                s.get(m.User, ada.id).is_active = False
            else:
                monkeypatch.setattr(authn, "deletion_pending", lambda user: True)
            s.commit()
    c = _web(ada)
    at, _, form = _offer(c, sent["zip"])
    monkeypatch.setattr(documents, "_scan", scan)
    c.post(at, data=form)
    folder = Path(documents.settings.documents_dir) / ada.id
    assert not folder.exists() or not list(folder.iterdir())
    with SessionLocal() as s:
        assert not _all(s, m.Document, ada)


def test_another_persons_import_gets_a_turn_between_steps(monkeypatch, sent):
    pool = ThreadPoolExecutor(getattr(import_jobs, "WORKERS", 1))
    monkeypatch.setattr(import_jobs._EXECUTOR, "submit", pool.submit)
    ada, bea = _user(), _user("bea")
    one, two = _web(ada), _web(bea)
    at, _, form = _offer(one, sent["zip"])
    theirs, _, their_form = _offer(two, sent["zip"])
    scanning, go = threading.Event(), threading.Event()

    def scan(*a):
        scanning.set()
        assert go.wait(20)
    monkeypatch.setattr(documents, "_scan", scan)
    order = []
    real = import_jobs._save
    monkeypatch.setattr(import_jobs, "_save", lambda uid, doc: (order.append(uid), real(uid, doc)))
    one.post(at, data=form)
    assert scanning.wait(20)
    two.post(theirs, data=their_form)                    # waits: one works at a time
    go.set()
    pool.shutdown(wait=True)
    for user in (ada, bea):
        assert import_jobs.state(user.id)["status"] == "done"
    # Bea's steps came between ada's, not after the last of them.
    last = len(order) - 1 - order[::-1].index(ada.id)
    assert sum(1 for uid in order[:last] if uid == bea.id) > 1


# --------------------------------------------------------------------------- 9. what else can happen meanwhile
def test_an_account_disabled_during_the_import_gets_nothing_more(monkeypatch, sent):
    ada, real = _user(), archive_import.Import._journal

    def disabled(self):
        with SessionLocal() as s:
            s.get(m.User, ada.id).is_active = False
            s.commit()
        real(self)
    monkeypatch.setattr(archive_import.Import, "_journal", disabled)
    c = _web(ada)
    at, _, form = _offer(c, sent["zip"])
    c.post(at, data=form)
    with SessionLocal() as s:
        assert not _all(s, m.JournalEntry, ada) and _all(s, m.SavedPlace, ada)
    assert import_jobs.state(ada.id) is None


def test_starts_at_the_same_moment_start_one_import(monkeypatch, sent):
    started = []
    monkeypatch.setattr(import_jobs._EXECUTOR, "submit", lambda fn, *a: started.append((fn, a)))
    ada = _user()
    c = _web(ada)
    at, _, form = _offer(c, sent["zip"])
    clients = [_web(ada) for _ in range(6)]
    ready, codes = threading.Barrier(6), []

    def press(client):
        ready.wait()
        codes.append(client.post(at, data=form).status_code)
    threads = [threading.Thread(target=press, args=(x,)) for x in clients]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(started) == 1 and codes.count(303) == 1, codes
    fn, args = started[0]
    fn(*args)
    assert import_jobs.state(ada.id)["status"] == "done"


def test_a_trip_file_that_arrives_meanwhile_is_not_doubled(monkeypatch, sent):
    ada, real = _user(), archive_import.trip_rows

    def meanwhile(doc, *a):
        with SessionLocal() as s:                        # what app/trip_file.py leaves behind
            if not s.query(m.Origin).filter_by(user_id=ada.id, origin_id=doc["id"]).count():
                trip = m.Trip(name="Came as a file", owner_id=ada.id)
                s.add(trip)
                s.flush()
                s.add(m.Origin(user_id=ada.id, via=trip_file.VIA, server_id=THERE, kind="trip",
                               origin_id=doc["id"], local_id=trip.id))
                s.commit()
        return real(doc, *a)
    monkeypatch.setattr(archive_import, "trip_rows", meanwhile)
    doc = _import(ada, sent["zip"])
    assert doc["status"] == "done" and not doc["trips"] and not doc["failed"]
    with SessionLocal() as s:
        assert {t.name for t in _all(s, m.Trip, ada)} == {"Came as a file"}


@pytest.mark.parametrize("where", ["database", "state", "documents"])
def test_a_disk_that_fills_up_stops_it_and_carry_on_does_the_rest(monkeypatch, sent, where):
    ada, full = _user(), {"on": True}
    c = _web(ada)
    at, _, form = _offer(c, sent["zip"])
    if where == "database":
        real = archive_import.Import._write_trip

        def write(self, *a):
            if full["on"]:
                raise OperationalError("INSERT", {}, Exception("database or disk is full"))
            return real(self, *a)
        monkeypatch.setattr(archive_import.Import, "_write_trip", write)
    elif where == "state":
        save, calls = import_store.write_private, []

        def state(path, doc):
            calls.append(path)
            if full["on"] and len(calls) > 4:
                raise OSError(28, "No space left on device")
            save(path, doc)
        monkeypatch.setattr(import_store, "write_private", state)
    else:
        mk = tempfile.mkstemp

        def temp(*a, **kw):
            if full["on"]:
                raise OSError(28, "No space left on device")
            return mk(*a, **kw)
        monkeypatch.setattr(documents.tempfile, "mkstemp", temp)
    c.post(at, data=form)
    assert import_jobs.state(ada.id)["status"] == "stopped"
    assert "Carry on" in c.get("/account/import").text
    full["on"] = False
    assert c.post("/account/import/carry-on").status_code == 303
    doc = import_jobs.state(ada.id)
    assert doc["status"] == "done" and not doc["failed"]
    assert {r[0]: r[1:] for r in doc["counts"]["rows"]}["Files"] == [1, 1]
    assert _trip(ada) is not None
    before = _counts()
    _import(ada, sent["zip"], c)
    assert _counts() == before


# --------------------------------------------------------------------------- coming with unlinked accounts
def test_an_archive_whose_traveller_has_no_name(sent):
    ada = _user()
    data = _change(sent["zip"], edit={
        "profile/traveller.json": lambda d: d["traveller"].update(name=None)})
    assert _import(ada, data)["status"] == "done"
