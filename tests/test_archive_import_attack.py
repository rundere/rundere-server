"""What an attack review of the archive import found (SPEC-13 §7.7, D-275), one test
each. A value the schemas allow and Run·dere never wrote may cost its own row or trip,
never a page, the job or the server.

The helpers are tests/test_archive_import.py's. Run: pytest tests/test_archive_import_attack.py
"""
import hashlib
import io
import json
import re
import sys
import tempfile
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

pytest.importorskip("fastapi")

from sqlalchemy.exc import OperationalError  # noqa: E402

from app import (account_purge, archive_import, authn, documents, import_jobs,  # noqa: E402
                 import_store, retention, server_identity, trip_file)
from app import models as m  # noqa: E402
from app.trips import who  # noqa: E402
from app.db import SessionLocal  # noqa: E402
from test_archive_import import (THERE, _change, _counts, _export, _files, _import, _lofoten, _offer,  # noqa: E402,F401
                                 _trip, _upload, _user, _web, env, sent)

HUGE = 10 ** 400                         # no float holds it

pytestmark = pytest.mark.usefixtures("no_travellers_left")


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


@pytest.mark.parametrize("ends,kept,stays", [(-3000, None, 30), (10, 3, 10), (-3000, 3, 3)])
def test_a_file_that_gets_its_old_trip_stays_as_long_as_the_preview_says(sent, ends, kept, stays):
    """The file came before without its trip and is due in 3 days. `ends`: the day the
    rule gives it with its trip. `kept`: the day an earlier import gave it."""
    ada = _user()
    c = _web(ada)
    today = datetime.now(timezone.utc).date()

    def on(days):                        # what the rule counts 12 months from
        return documents.add_months(today + timedelta(days=days), -documents.settings.retention_months)
    data = _change(sent["zip"], edit=_lofoten(
        lambda d: d.update(start_date=on(ends).isoformat(), end_date=on(ends).isoformat())))
    form = _offer(c, data)[2]
    _import(ada, data, c, drop=[k for k in form if k.startswith("trip-")])
    with SessionLocal() as s:
        for d in _all(s, m.Document, ada):
            d.created_at = datetime.combine(on(3), datetime.min.time(), timezone.utc)
            d.kept_until = kept and today + timedelta(days=kept)
        s.commit()
        filed = {d.id for d in _all(s, m.Document, ada) if d.purged_at is None}
    page = _offer(c, data)[1]
    _import(ada, data, c)
    with SessionLocal() as s:
        mine = {d.id for d in _all(s, m.Document, ada) if d.trip_id and d.id in filed}
    due = {i: day for i, day in _stored(ada) if i in mine}
    assert due and set(due.values()) == {today + timedelta(days=stays)}
    from app.trips.routes import fmt_date
    assert fmt_date((today + timedelta(days=stays)).isoformat()) in page
    _import(ada, data, c)                # and once more gives no more days
    assert {i: day for i, day in _stored(ada) if i in mine} == due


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


@pytest.mark.parametrize("edit", [
    lambda d: d["rates"][0].update(rate_date=""),
    lambda d: next(p for p in d["travellers"] if not p["is_me"]).update(name=" ")])
def test_a_trip_without_what_every_trip_has_is_named_in_the_preview(sent, edit):
    ada = _user()
    c = _web(ada)
    data = _change(sent["zip"], edit=_lofoten(edit))
    _problem(c, data)
    doc = _import(ada, data, c)
    assert doc["status"] == "done" and not doc["failed"] and _trip(ada) is None


def test_a_count_the_file_only_tells_cannot_stop_the_summary(sent):
    data = _change(sent["zip"], edit={**_lofoten(lambda d: d["hidden_costs"].update(expenses=HUGE)),
                                      "captures.json": lambda d: d.update(not_read=HUGE)})
    assert _import(_user(), data)["counts"]["hidden"] == 0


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


def test_an_account_deleted_during_the_last_count_leaves_no_summary(monkeypatch, sent):
    ada, real = _user(), import_jobs.tally
    c = _web(ada)
    at, _, form = _offer(c, sent["zip"])

    def tally(*a):
        out = real(*a)
        with SessionLocal() as s:
            gone = account_purge.purge(s, ada.id)
            s.commit()
        account_purge.remove_files(gone)
        return out
    monkeypatch.setattr(import_jobs, "tally", tally)
    c.post(at, data=form)
    assert not import_jobs.folder_for(ada.id).exists()


def test_a_second_place_of_a_key_never_points_at_one_that_was_refused(monkeypatch, sent):
    ada = _user()

    def twice(d):
        d["places"].append({**d["places"][0], "id": "the-twin"})
    first = json.loads(_files(sent["zip"])["places.json"])["places"][0]["id"]
    real = archive_import.Import._add
    monkeypatch.setattr(archive_import.Import, "_add", lambda self, kind, some: (
        False if first in [i for i, _ in some] else real(self, kind, some)))
    doc = _import(ada, _change(sent["zip"], edit={"places.json": twice}))
    assert doc["status"] == "done" and doc["did"]["place"]["unfit"] == 2
    with SessionLocal() as s:
        here = {p.id for p in _all(s, m.SavedPlace, ada)}
        assert {o.local_id for o in s.query(m.Origin).filter_by(user_id=ada.id, kind="place")} <= here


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


# --------------------------------------------------------------------------- trips they joined (SPEC-14 §6.2)
JOINED = "99999999-2222-4333-8444-555555555555"      # the server of the trip's owner


def _joined(user, trip_id: str, names=("Petra Example",)) -> None:
    """A trip on another server that `user` joined, as app/linked_trips.py keeps it,
    with a journal entry of theirs about it."""
    with SessionLocal() as s:
        link = m.LinkedTrip(user_id=user.id, trip_id=trip_id, host_url="https://host.test",
                            host_server_id=JOINED, state="ok", name="Joined elsewhere")
        s.add_all([link, m.Trip(id=trip_id, name="Joined elsewhere", source="linked",
                                owner_id=user.id, start_date="2031-05-01")])
        s.flush()
        act = m.TripActivity(id=_uuid(1), trip_id=trip_id, type="tour", starts_at="2031-05-02",
                             values={"name": "Joined walk"})
        s.add(act)
        said = [("trip", "host-trip", trip_id), ("activity", "host-act", act.id)]
        for n, name in enumerate(names):
            person = m.TravelerIdentity(display_name=name, kind="guest", owner_id=user.id,
                                        link_id=link.id)
            s.add(person)
            s.flush()
            s.add(m.TripTraveler(trip_id=trip_id, traveler_id=person.id))
            said.append(("person", f"host-person-{n}", str(person.id)))
        s.add_all([m.Origin(user_id=user.id, via="link", server_id=JOINED, kind=k, origin_id=o,
                            local_id=i) for k, o, i in said])
        s.add(m.JournalEntry(owner_id=user.id, entry_date="2031-05-02", body="About the joined one",
                             captured_at=datetime(2031, 5, 2, tzinfo=timezone.utc),
                             trip_id=trip_id, source="web"))
        s.commit()


def _uuid(n: int) -> str:
    return f"{n:08d}-aaaa-4aaa-8aaa-aaaaaaaaaaaa"


def _of_the_link(user) -> list:
    """Every row of the joined trip, with every value."""
    def rows(s, model, *where):
        return sorted(repr(tuple(r)) for r in s.query(*model.__table__.columns).filter(*where))
    with SessionLocal() as s:
        links = [i for (i,) in s.query(m.LinkedTrip.trip_id).filter_by(user_id=user.id)]
        return [rows(s, m.LinkedTrip, m.LinkedTrip.user_id == user.id),
                rows(s, m.Trip, m.Trip.id.in_(links)),
                rows(s, m.TripActivity, m.TripActivity.trip_id.in_(links)),
                rows(s, m.TripTraveler, m.TripTraveler.trip_id.in_(links)),
                rows(s, m.TripExpense, m.TripExpense.trip_id.in_(links)),
                rows(s, m.TravelerIdentity, m.TravelerIdentity.owner_id == user.id,
                     m.TravelerIdentity.link_id.isnot(None)),
                rows(s, m.Origin, m.Origin.user_id == user.id, m.Origin.via == "link")]


@pytest.fixture
def _no_links():
    yield
    with SessionLocal() as s:
        for model in (m.LinkedTrip, m.Trip, m.TripActivity):
            s.query(model).filter(model.id.in_([_uuid(1), _uuid(2)])).delete()
        s.query(m.LinkedTrip).filter_by(host_server_id=JOINED).delete()
        s.commit()


def test_a_joined_trip_is_not_exported_and_its_journal_entry_comes_without_it(env, sent, _no_links):
    ada, bea = _user(), _user("bea")
    _joined(ada, _uuid(2))
    files = _files(_export(ada, env))
    text = b"".join(files.values())
    for never in (b"Petra Example", b"Joined walk", b"host.test", b"host-", JOINED.encode()):
        assert never not in text
    assert not [n for n in files if n.startswith("trips/")]
    assert all(row["origins"] == [] for row in json.loads(files["journal.json"])["entries"])
    # On another server, and again on this one where the joined trip still is.
    doc = _import(bea, _change(_export(ada, env), manifest={"server_id": THERE}))
    assert doc["did"]["journal"] == {"added": 1, "loose": 1}
    with SessionLocal() as s:
        entry, = _all(s, m.JournalEntry, bea)
        assert entry.body == "About the joined one" and entry.trip_id is None
        assert not _all(s, m.Trip, bea)


def test_an_import_never_finds_or_changes_a_joined_trip(sent, _no_links):
    """The file names the joined trip, its item and its person every way it can."""
    ada = _user()
    head = json.loads(_files(sent["zip"])["people.json"])["people"][0]
    _joined(ada, _uuid(2), names=(head["name"], "Petra Example"))
    before = _of_the_link(ada)

    def claim(d):
        d["origins"] = [{"server_id": JOINED, "id": "host-trip"}]
        d["timeline"][0].update(id=_uuid(1), origins=[{"server_id": JOINED, "id": "host-act"}])
        for e in d["expenses"] + d["planned_costs"]:
            e["activity_id"] = _uuid(1)
    data = _change(sent["zip"], edit={
        **_lofoten(claim),
        "people.json": lambda d: d["people"][0].update(
            origins=[{"server_id": JOINED, "id": "host-person-0"}]),
        "journal.json": lambda d: d["entries"][0].update(trip_id=_uuid(2)),
        "documents/index.json": lambda d: [x.update(trip_id=_uuid(2)) for x in d["documents"]],
        "places.json": lambda d: [f.update(trip_id=_uuid(2))
                                  for p in d["places"] for f in p["filed_to"]]})
    c = _web(ada)
    _, page, _ = _offer(c, data)
    assert "The same person as" not in page and "Already here" not in page
    # Nor with an archive that says it is from this very server.
    home = _change(data, manifest={"server_id": server_identity.server_id()})
    assert "The same person as" not in _offer(c, home)[1]
    doc = _import(ada, data, c, again="1")
    assert doc["status"] == "done" and not doc["failed"]
    assert _of_the_link(ada) == before
    with SessionLocal() as s:
        # A person of that name of their own, and nothing filed under the joined trip.
        assert s.query(m.TravelerIdentity).filter_by(
            owner_id=ada.id, display_name=head["name"], link_id=None).count() == 1
        assert not s.query(m.SavedPlaceFiling).filter_by(trip_id=_uuid(2)).count()
        assert not s.query(m.Document).filter_by(owner_id=ada.id, trip_id=_uuid(2)).count()
        assert [e.body for e in _all(s, m.JournalEntry, ada) if e.trip_id == _uuid(2)] \
            == ["About the joined one"]
    assert _trip(ada) is not None


def test_an_archive_whose_trip_has_the_joined_ones_id_is_a_trip_of_its_own(sent, _no_links):
    ada = _user()
    _joined(ada, _uuid(2))
    before = _of_the_link(ada)
    old = next(json.loads(b)["id"] for n, b in _files(sent["zip"]).items()
               if n.startswith("trips/") and json.loads(b)["name"] == "Lofoten by ferry")
    data = _renamed(sent["zip"], old, _uuid(2))
    assert _import(ada, data)["status"] == "done"
    mine = _trip(ada)
    assert mine is not None and mine.id != _uuid(2) and _of_the_link(ada) == before


def _renamed(data: bytes, old: str, new: str) -> bytes:
    """The archive with one id for another, in the names of its files too."""
    return _packed({n.replace(old, new): b.replace(old.encode(), new.encode())
                    for n, b in _files(data).items()})


def _packed(files: dict[str, bytes], manifest: dict | None = None) -> bytes:
    """An archive of these files, with a manifest that says so."""
    files = dict(files)
    said = json.loads(files.pop("manifest.json"))
    if manifest is None:
        said["files"] = [{"path": n, "section": "trip" if n.startswith("trips/") else "journal",
                          "bytes": len(b), "sha256": hashlib.sha256(b).hexdigest(), "count": None}
                         for n, b in files.items()]
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for n, b in {**files, "manifest.json": json.dumps(manifest or said).encode()}.items():
            zf.writestr(n, b)
    return out.getvalue()


# --------------------------------------------------------------------------- what an account left (D-294)
_LEFT = (m.HomeProfile, m.DiscoveryProfile, m.PackingProfile)


def _left(traveler_id: int, name: str = "bo") -> str:
    """Another account entered everything for this traveller and isn't linked any more."""
    other = _user(name, person=False)
    with SessionLocal() as s:
        t = s.get(m.TravelerIdentity, traveler_id)
        t.nationality, t.notes = "NZ", "zz-left-note"
        for column in who.PARTS.values():
            setattr(t, column, other.id)
        s.add_all([m.HomeProfile(kind="home_airport", label="zz-left-house", iata="LHR", traveler_id=t.id),
                   m.DiscoveryProfile(values={"allergies": "zz-left-nut"}, traveler_id=t.id),
                   m.PackingProfile(values={"style": "zz-left"}, traveler_id=t.id)])
        s.commit()
    return other.id


def _held_by(traveler_id: int) -> tuple:
    """Everything a traveller holds, and whose each part is."""
    with SessionLocal() as s:
        t = s.get(m.TravelerIdentity, traveler_id)
        rows = [[{c.key: getattr(r, c.key) for c in r.__table__.columns
                  if c.key not in ("id", "created_at", "updated_at")}
                 for r in s.query(model).filter_by(traveler_id=t.id).order_by(model.id)] for model in _LEFT]
        return {k: getattr(t, k) for k in who.DETAILS}, rows, {getattr(t, c) for c in who.PARTS.values()}


def _full(d):
    d["traveller"].update(nationality="CA", base_currency="CAD", timezone="America/Toronto", aliases=[],
                          notes=None)


def _filled(sent):
    """The archive with every part filled in."""
    return _change(sent["zip"], edit={
        "profile/traveller.json": _full,
        "profile/packing.json": lambda d: d.update(profile={
            "values": {"packing_style": "one_bag"}, "created_at": "2030-01-01T00:00:00Z",
            "updated_at": "2030-01-01T00:00:00Z"})})


def test_what_another_account_left_is_told_and_not_ticked(sent):
    ada = _user()
    bo = _left(ada.traveler_id)
    before = _held_by(ada.traveler_id)
    c, data = _web(ada), _filled(sent)
    _, page, form = _offer(c, data)
    assert "zz-left" not in page and "Another account kept the homes" in page
    for key in ("nationality", "homes", "discovery", "packing"):
        assert form[f"value-{key}"] == "mine"
    _import(ada, data, c)
    assert _held_by(ada.traveler_id) == before and before[2] == {bo}


def test_taking_the_archives_replaces_all_that_was_left_and_is_the_importers(sent):
    ada = _user()
    _left(ada.traveler_id)
    data = _filled(sent)
    doc = _import(ada, data, value_nationality="archive", value_homes="archive",
                  value_discovery="archive", value_packing="archive")
    assert doc["status"] == "done"
    details, rows, whose = _held_by(ada.traveler_id)
    assert "zz-left" not in json.dumps([details, rows], default=str)
    assert details["nationality"] == "CA" and details["notes"] is None      # none of it is merged
    assert all(rows) and whose == {ada.id}


def test_one_part_taken_leaves_the_others_that_accounts(sent):
    ada = _user()
    bo = _left(ada.traveler_id)
    _import(ada, _filled(sent), value_homes="archive")
    with SessionLocal() as s:
        t = s.get(m.TravelerIdentity, ada.traveler_id)
        assert (t.homes_user_id, t.details_user_id, t.packing_user_id, t.profile_user_id) == (
            ada.id, bo, bo, bo)
        assert t.notes == "zz-left-note"


def test_what_came_in_is_the_importers_when_they_are_unlinked(sent):
    ada = _user()
    _import(ada, _filled(sent))
    assert _held_by(ada.traveler_id)[2] >= {ada.id}
    with SessionLocal() as s:
        t = s.get(m.TravelerIdentity, ada.traveler_id)
        for part in who.PARTS:
            assert who.profile_hidden(t, None, part), part


def test_a_person_an_account_left_something_on_gets_nothing_from_the_archive(sent):
    """Nobody chose to delete it, so it is neither filled up nor replaced, also where
    that account had saved nothing: a page mustn't show the difference."""
    ada, bo = _user(), _user("bo", person=False)
    with SessionLocal() as s:
        t = m.TravelerIdentity(display_name="Wren Vale", owner_id=ada.id, kind="guest",
                               **dict.fromkeys(who.PARTS.values(), bo.id))
        s.add(t)
        s.commit()
        tid = t.id
    before = _held_by(tid)
    c = _web(ada)
    n = re.search(r'name="same-(\d+)"', _offer(c, sent["zip"])[1])[1]
    doc = _import(ada, sent["zip"], c, **{f"same_{n}": "1"})
    assert _held_by(tid) == before and not any(before[1])
    assert any("Another account kept" in note and "Wren Vale" in note for note in doc["notes"])


def test_an_unlinked_accounts_archive_comes_in_whole_and_shows_no_name(sent, tmp_path):
    ada = _user()
    _import(ada, _filled(sent))
    with SessionLocal() as s:
        who.relinked(s, ada.id, ada.traveler_id, None)
        s.get(m.User, ada.id).traveler_id = None
        s.commit()
    data = _change(_export(ada, tmp_path), manifest={"server_id": THERE})
    doc = json.loads(_files(data)["profile/traveller.json"])
    assert doc["traveller"]["name"] is None and doc["traveller"]["nationality"] == "CA" and doc["homes"]
    cy = _user("cy")
    assert _import(cy, data)["status"] == "done"
    details, rows, whose = _held_by(cy.traveler_id)
    assert details["nationality"] == "CA" and all(rows) and whose == {cy.id}


# --------------------------------------------------------------------------- what the page showed
def _fills_in(ada) -> None:
    """Everything about them, entered here after the upload."""
    with SessionLocal() as s:
        t = s.get(m.TravelerIdentity, ada.traveler_id)
        t.nationality, t.notes = "NZ", "zz-here-note"
        s.add_all([m.HomeProfile(kind="home_airport", label="zz-here-house", iata="LHR", traveler_id=t.id),
                   m.DiscoveryProfile(values={"allergies": "zz-here-nut"}, traveler_id=t.id),
                   m.PackingProfile(values={"packing_style": "zz-here"}, traveler_id=t.id)])
        s.get(m.User, ada.id).ui_theme = "random"
        s.commit()


_ASKED = ("nationality", "homes", "discovery", "packing")


def test_the_preview_shows_what_is_here_now(sent):
    ada = _user()
    c = _web(ada)
    at, _, form = _offer(c, _filled(sent))
    assert all(form[f"value-{k}"] == "archive" for k in _ASKED)
    _fills_in(ada)
    page = c.get(at).text
    assert "Keep mine: NZ" in page and "Keep mine: 1 home" in page
    for key in _ASKED:
        assert re.search(rf'name="value-{key}" value="mine" checked', page), key


@pytest.mark.parametrize("change", [_fills_in, lambda ada: _left(ada.traveler_id)])
def test_what_changed_after_the_page_was_shown_stays(sent, change):
    """Also what another account left there, which that page didn't mention (D-294)."""
    ada = _user()
    c = _web(ada)
    at, _, form = _offer(c, _filled(sent))
    change(ada)
    before = _held_by(ada.traveler_id)
    c.post(at, data={**form, **{f"value-{k}": "archive" for k in (*_ASKED, "base_currency", "look")}})
    after = _held_by(ada.traveler_id)
    # What they hadn't filled in here is still theirs to take, unless it was hidden.
    assert after[1] == before[1] and after[0]["nationality"] == "NZ"
    assert after == before or change is _fills_in and after[0]["notes"] == "zz-here-note"
    assert any("changed after the preview" in n and "Homes" in n
               for n in import_jobs.state(ada.id)["notes"])


@pytest.mark.parametrize("sent_back", [None, "0" * 64])
def test_without_a_word_on_what_was_shown_nothing_is_replaced(sent, sent_back):
    ada = _user()
    _fills_in(ada)
    before = _held_by(ada.traveler_id)
    c = _web(ada)
    at, _, form = _offer(c, _filled(sent))
    form = {k: v for k, v in form.items() if not k.startswith("seen-")}
    form |= {f"seen-{k}": sent_back for k in _ASKED if sent_back}
    c.post(at, data={**form, **{f"value-{k}": "archive" for k in _ASKED}})
    assert _held_by(ada.traveler_id) == before


def test_trying_a_failed_trip_again_leaves_the_values_that_were_taken(monkeypatch, sent):
    ada, real = _user(), archive_import.trip_rows
    c = _web(ada)

    def broken(doc, *a):
        if doc["name"] == "Lofoten by ferry":
            raise RuntimeError
        return real(doc, *a)
    monkeypatch.setattr(archive_import, "trip_rows", broken)
    assert _import(ada, _filled(sent), c)["failed"]
    before = _held_by(ada.traveler_id)
    monkeypatch.setattr(archive_import, "trip_rows", real)
    assert c.post("/account/import/carry-on").status_code == 303
    doc = import_jobs.state(ada.id)
    assert _trip(ada) and not doc["notes"] and "Nationality" in doc["values"]
    assert _held_by(ada.traveler_id) == before
